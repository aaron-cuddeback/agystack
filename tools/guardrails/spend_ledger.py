#!/usr/bin/env python3
"""Pure-stdlib append-only cloud spend ledger (schema v2) with zero shadow totals."""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.guardrails.win_compat import atomic_write_bytes

SCHEMA_VERSION = 2
ALLOWED_TOP_KEYS = frozenset({"schema_version", "currency", "cap_usd", "runs"})
FORBIDDEN_SHADOW_KEYS = frozenset(
    {
        "total_usd",
        "total_spend_usd",
        "spent_usd",
        "remaining_usd",
        "remaining_budget_usd",
        "vertex_baseline_est_usd",
        "summary",
    }
)
ALLOWED_RUN_KEYS = frozenset({"id", "ts", "category", "cost_usd", "description", "receipt", "supersedes"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_finite_nonneg_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value)) and float(value) >= 0.0


def _validate_iso_utc(raw: object) -> bool:
    if not isinstance(raw, str) or not raw.endswith("Z"):
        return False
    try:
        datetime.fromisoformat(raw[:-1] + "+00:00")
    except ValueError:
        return False
    return True


def validate_ledger(doc: object) -> tuple[bool, list[str]]:
    errors: list[str] = []
    if not isinstance(doc, Mapping):
        return False, ["ledger root must be a JSON object"]

    for shadow in sorted(FORBIDDEN_SHADOW_KEYS & set(doc.keys())):
        errors.append(f"forbidden shadow summary key {shadow!r}; totals must be derived from runs[]")

    extra_top = sorted(set(doc.keys()) - ALLOWED_TOP_KEYS - FORBIDDEN_SHADOW_KEYS)
    if extra_top:
        errors.append(f"unexpected top-level key(s): {extra_top}")

    if doc.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION}, got {doc.get('schema_version')!r}")

    currency = doc.get("currency")
    if not isinstance(currency, str) or not currency.strip():
        errors.append("currency must be a non-empty string")

    cap_usd = doc.get("cap_usd")
    if not _is_finite_nonneg_number(cap_usd):
        errors.append(f"cap_usd must be a finite number >= 0, got {cap_usd!r}")

    runs = doc.get("runs")
    if not isinstance(runs, list):
        errors.append("runs must be a list")
        return False, errors

    seen_ids: set[str] = set()
    for idx, entry in enumerate(runs):
        if not isinstance(entry, Mapping):
            errors.append(f"runs[{idx}] must be an object")
            continue
        extra_run = sorted(set(entry.keys()) - ALLOWED_RUN_KEYS)
        if extra_run:
            errors.append(f"runs[{idx}] unexpected key(s): {extra_run}")
        rid = entry.get("id")
        if not isinstance(rid, str) or not rid.strip():
            errors.append(f"runs[{idx}].id must be a non-empty string")
        elif rid in seen_ids:
            errors.append(f"duplicate run id {rid!r}")
        else:
            seen_ids.add(rid)
        if not _validate_iso_utc(entry.get("ts")):
            errors.append(f"runs[{idx}].ts must be UTC ISO-8601 ending in 'Z'")
        cat = entry.get("category")
        if not isinstance(cat, str) or not cat.strip():
            errors.append(f"runs[{idx}].category must be a non-empty string")
        cost = entry.get("cost_usd")
        if not _is_finite_nonneg_number(cost):
            errors.append(f"runs[{idx}].cost_usd must be a finite number >= 0, got {cost!r}")
        desc = entry.get("description")
        if not isinstance(desc, str) or not desc.strip():
            errors.append(f"runs[{idx}].description must be a non-empty string")
        if "receipt" in entry and not isinstance(entry["receipt"], str):
            errors.append(f"runs[{idx}].receipt must be a string")
        if "supersedes" in entry:
            sup = entry["supersedes"]
            if not isinstance(sup, str) or not sup.strip() or sup == rid:
                errors.append(f"runs[{idx}].supersedes must reference a different run id")

    for idx, entry in enumerate(runs):
        if isinstance(entry, Mapping) and "supersedes" in entry:
            sup = entry["supersedes"]
            if isinstance(sup, str) and sup.strip() and sup != entry.get("id") and sup not in seen_ids:
                errors.append(f"runs[{idx}].supersedes references unknown run id {sup!r}")

    return len(errors) == 0, errors


def compute_summary(doc: Mapping[str, object]) -> dict[str, object]:
    ok, errors = validate_ledger(doc)
    if not ok:
        raise ValueError("Invalid spend ledger: " + "; ".join(errors))
    runs = doc["runs"]
    assert isinstance(runs, list)
    cap_usd = float(doc["cap_usd"])  # type: ignore[arg-type]
    superseded_ids = {
        str(entry["supersedes"])
        for entry in runs
        if isinstance(entry, Mapping) and "supersedes" in entry
    }
    by_category: dict[str, float] = {}
    total = 0.0
    active_run_count = 0
    for entry in runs:
        assert isinstance(entry, Mapping)
        if str(entry["id"]) in superseded_ids:
            continue
        active_run_count += 1
        cost = float(entry["cost_usd"])  # type: ignore[arg-type]
        cat = str(entry["category"])
        total += cost
        by_category[cat] = round(by_category.get(cat, 0.0) + cost, 6)
    total_rounded = round(total, 6)
    return {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "currency": str(doc["currency"]),
        "cap_usd": round(cap_usd, 6),
        "run_count": len(runs),
        "active_run_count": active_run_count,
        "total_spend_usd": total_rounded,
        "remaining_usd": round(cap_usd - total_rounded, 6),
        "by_category": dict(sorted(by_category.items())),
    }


def init_ledger(path: Path, *, cap_usd: float, currency: str = "USD") -> dict[str, object]:
    if not _is_finite_nonneg_number(cap_usd):
        raise ValueError(f"cap_usd must be finite and >= 0, got {cap_usd!r}")
    if not currency.strip():
        raise ValueError("currency must be non-empty")
    doc: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "currency": currency.strip().upper(),
        "cap_usd": round(float(cap_usd), 6),
        "runs": [],
    }
    atomic_write_bytes(path, (json.dumps(doc, indent=2) + "\n").encode("utf-8"))
    return doc


def record_run(
    path: Path,
    *,
    run_id: str,
    category: str,
    cost_usd: float,
    description: str,
    receipt: str | None = None,
    ts: str | None = None,
    supersedes: str | None = None,
) -> dict[str, object]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    ok, errors = validate_ledger(doc)
    if not ok:
        raise ValueError("Invalid spend ledger: " + "; ".join(errors))
    entry: dict[str, object] = {
        "id": run_id.strip(),
        "ts": (ts or _utc_now_iso()).strip(),
        "category": category.strip(),
        "cost_usd": round(float(cost_usd), 6),
        "description": description.strip(),
    }
    if receipt is not None:
        entry["receipt"] = receipt
    if supersedes is not None:
        entry["supersedes"] = supersedes.strip()
    doc["runs"].append(entry)
    ok_after, errors_after = validate_ledger(doc)
    if not ok_after:
        raise ValueError("Refusing invalid ledger update: " + "; ".join(errors_after))
    atomic_write_bytes(path, (json.dumps(doc, indent=2) + "\n").encode("utf-8"))
    return compute_summary(doc)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Append-only cloud spend ledger (schema v2).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Create a new schema v2 spend ledger.")
    p_init.add_argument("--file", type=Path, required=True)
    p_init.add_argument("--cap-usd", type=float, required=True)
    p_init.add_argument("--currency", default="USD")

    p_rec = sub.add_parser("record", help="Append one spend entry to the ledger.")
    p_rec.add_argument("--file", type=Path, required=True)
    p_rec.add_argument("--id", required=True)
    p_rec.add_argument("--category", required=True)
    p_rec.add_argument("--cost-usd", type=float, required=True)
    p_rec.add_argument("--description", required=True)
    p_rec.add_argument("--receipt", default=None)
    p_rec.add_argument("--ts", default=None)
    p_rec.add_argument("--supersedes", default=None)

    p_val = sub.add_parser("validate", help="Validate ledger schema and reject shadow totals.")
    p_val.add_argument("--file", type=Path, required=True)
    p_val.add_argument("--json", action="store_true", dest="json_output")

    p_sum = sub.add_parser("summary", help="Print derived spend totals from runs[].")
    p_sum.add_argument("--file", type=Path, required=True)
    p_sum.add_argument("--json", action="store_true", dest="json_output")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "init":
            init_ledger(args.file, cap_usd=args.cap_usd, currency=args.currency)
            sys.stdout.write(json.dumps({"ok": True, "file": str(args.file)}, indent=2) + "\n")
            return 0
        if args.cmd == "record":
            summary = record_run(
                args.file,
                run_id=args.id,
                category=args.category,
                cost_usd=args.cost_usd,
                description=args.description,
                receipt=args.receipt,
                ts=args.ts,
                supersedes=args.supersedes,
            )
            sys.stdout.write(json.dumps(summary, indent=2) + "\n")
            return 0
        raw_doc = json.loads(args.file.read_text(encoding="utf-8"))
        if args.cmd == "validate":
            ok, errors = validate_ledger(raw_doc)
            payload = {"ok": ok, "errors": errors}
            sys.stdout.write(json.dumps(payload, indent=2) + "\n")
            return 0 if ok else 1
        if args.cmd == "summary":
            summary = compute_summary(raw_doc)
            sys.stdout.write(json.dumps(summary, indent=2) + "\n")
            return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}, indent=2) + "\n")
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
