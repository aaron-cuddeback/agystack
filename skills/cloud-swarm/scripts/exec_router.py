#!/usr/bin/env python3
"""Calibrated threshold execution router for agystack.

Decouples collaboration skills (/swarm, /cloud-swarm) from compute placement:
  - Single checks under 120s stay on the free local VM ($0, 0s tail).
  - Parallel fan-out of 4..16+ tasks routes to Cloud Run Jobs (2c/2g LLM or 4c/8g micro-batch).
  - Monolithic sweeps over 120s route to pre-baked c2d-standard-16 Spot (40.5s boot, 5m idle self-delete).
  - Explicit --runtime overrides and direct /swarm or /cloud-swarm invocations are honored while
    continuing to enforce zero-PII repo classification, task caps, and spend ceilings.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import asdict, dataclass
from typing import Literal, Optional

RuntimeTarget = Literal["local", "cloud-run", "spot"]
WorkloadKind = Literal["verify", "sweep", "llm-fanout", "monolithic"]
RepoPrivacy = Literal["zero-pii", "restricted", "unknown"]
CloudRunProfile = Literal["none", "2c-2g-llm", "4c-8g-microbatch"]

DEFAULT_LOCAL_CUTOFF_S: float = 120.0
DEFAULT_CLOUD_RUN_MIN_PARALLEL_TASKS: int = 4
DEFAULT_MAX_CLOUD_TASKS: int = 32
DEFAULT_MAX_RUN_SPEND_USD: float = 15.0
SPOT_ESTIMATED_HOURLY_USD: float = 0.24
CLOUD_RUN_PER_TASK_ESTIMATE_USD: float = 0.004


@dataclass(frozen=True)
class RouterPolicy:
    local_cutoff_s: float = DEFAULT_LOCAL_CUTOFF_S
    cloud_run_min_parallel_tasks: int = DEFAULT_CLOUD_RUN_MIN_PARALLEL_TASKS
    max_cloud_tasks: int = DEFAULT_MAX_CLOUD_TASKS
    max_run_spend_usd: float = DEFAULT_MAX_RUN_SPEND_USD
    spot_only: bool = True
    spot_machine_type: str = "c2d-standard-16"
    spot_idle_timeout_s: int = 300


@dataclass(frozen=True)
class WorkloadSpec:
    kind: WorkloadKind = "verify"
    estimated_local_s: float = 60.0
    task_count: int = 1
    repo_privacy: RepoPrivacy = "unknown"
    skill: Optional[str] = None
    explicit_runtime: Optional[RuntimeTarget] = None
    cloud_auth_ready: bool = True
    remaining_budget_usd: Optional[float] = None
    estimated_run_usd: Optional[float] = None


@dataclass(frozen=True)
class RouteDecision:
    target: RuntimeTarget
    cloud_run_profile: CloudRunProfile
    machine_type: Optional[str]
    spot_only: bool
    override_applied: bool
    admitted: bool
    reason: str
    policy_violations: tuple[str, ...]
    skill_preserved: Optional[str]

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["policy_violations"] = list(self.policy_violations)
        return data


def _estimate_cloud_run_cost(task_count: int) -> float:
    return round(max(1, task_count) * CLOUD_RUN_PER_TASK_ESTIMATE_USD, 4)


def _estimate_spot_cost(estimated_local_s: float, idle_timeout_s: int) -> float:
    active_s = max(60.0, estimated_local_s / 3.0) + 45.0 + float(idle_timeout_s)
    return round((active_s / 3600.0) * SPOT_ESTIMATED_HOURLY_USD, 4)


def _select_cloud_run_profile(spec: WorkloadSpec) -> CloudRunProfile:
    if spec.kind == "llm-fanout":
        return "2c-2g-llm"
    return "4c-8g-microbatch"


def _evaluate_cloud_admission(
    target: RuntimeTarget,
    spec: WorkloadSpec,
    policy: RouterPolicy,
) -> list[str]:
    if target == "local":
        return []
    violations: list[str] = []
    if spec.repo_privacy != "zero-pii":
        violations.append(
            f"cloud placement '{target}' denied: repo_privacy={spec.repo_privacy!r} (only 'zero-pii' is admitted)"
        )
    if not spec.cloud_auth_ready:
        violations.append(
            f"cloud placement '{target}' denied: cloud authentication is not active"
        )
    if target == "cloud-run" and spec.task_count > policy.max_cloud_tasks:
        violations.append(
            f"task_count={spec.task_count} exceeds max_cloud_tasks={policy.max_cloud_tasks}"
        )
    est_usd = spec.estimated_run_usd
    if est_usd is None:
        est_usd = (
            _estimate_cloud_run_cost(spec.task_count)
            if target == "cloud-run"
            else _estimate_spot_cost(spec.estimated_local_s, policy.spot_idle_timeout_s)
        )
    if not math.isfinite(est_usd) or est_usd < 0:
        violations.append(f"invalid estimated_run_usd={est_usd!r} (must be finite and >= 0)")
    elif est_usd > policy.max_run_spend_usd:
        violations.append(
            f"estimated spend ${est_usd:.4f} exceeds max_run_spend_usd=${policy.max_run_spend_usd:.2f}"
        )
    if spec.remaining_budget_usd is not None:
        if not math.isfinite(spec.remaining_budget_usd) or spec.remaining_budget_usd < 0:
            violations.append(
                f"invalid remaining_budget_usd={spec.remaining_budget_usd!r} (must be finite and >= 0)"
            )
        elif math.isfinite(est_usd) and est_usd > spec.remaining_budget_usd:
            violations.append(
                f"estimated spend ${est_usd:.4f} exceeds remaining_budget_usd=${spec.remaining_budget_usd:.2f}"
            )
    return violations


DEFAULT_ROUTER_POLICY = RouterPolicy()


def route_workload(
    spec: WorkloadSpec,
    policy: RouterPolicy = DEFAULT_ROUTER_POLICY,
) -> RouteDecision:
    if isinstance(spec.task_count, bool) or spec.task_count < 1:
        raise ValueError(f"task_count must be >= 1, got {spec.task_count}")
    if (
        isinstance(spec.estimated_local_s, bool)
        or not math.isfinite(spec.estimated_local_s)
        or spec.estimated_local_s < 0
    ):
        raise ValueError(
            f"estimated_local_s must be finite and >= 0, got {spec.estimated_local_s!r}"
        )
    if spec.estimated_run_usd is not None and (
        isinstance(spec.estimated_run_usd, bool)
        or not math.isfinite(spec.estimated_run_usd)
        or spec.estimated_run_usd < 0
    ):
        raise ValueError(
            f"estimated_run_usd must be finite and >= 0, got {spec.estimated_run_usd!r}"
        )
    if spec.remaining_budget_usd is not None and (
        isinstance(spec.remaining_budget_usd, bool)
        or not math.isfinite(spec.remaining_budget_usd)
        or spec.remaining_budget_usd < 0
    ):
        raise ValueError(
            f"remaining_budget_usd must be finite and >= 0, got {spec.remaining_budget_usd!r}"
        )

    skill_norm = (spec.skill or "").strip().lstrip("/") or None

    if spec.explicit_runtime is not None:
        target: RuntimeTarget = spec.explicit_runtime
        violations = _evaluate_cloud_admission(target, spec, policy)
        admitted = len(violations) == 0
        profile: CloudRunProfile = _select_cloud_run_profile(spec) if target == "cloud-run" else "none"
        machine = policy.spot_machine_type if target == "spot" else None
        reason = (
            f"Explicit --runtime={target} honored"
            if admitted
            else f"Explicit --runtime={target} blocked by policy admission gates"
        )
        return RouteDecision(
            target=target,
            cloud_run_profile=profile,
            machine_type=machine,
            spot_only=policy.spot_only if target == "spot" else False,
            override_applied=True,
            admitted=admitted,
            reason=reason,
            policy_violations=tuple(violations),
            skill_preserved=skill_norm,
        )

    # Direct /cloud-swarm invocation always maps to Cloud Run fan-out unless blocked by admission gates.
    if skill_norm == "cloud-swarm":
        target = "cloud-run"
        violations = _evaluate_cloud_admission(target, spec, policy)
        if not violations:
            return RouteDecision(
                target="cloud-run",
                cloud_run_profile=_select_cloud_run_profile(spec),
                machine_type=None,
                spot_only=False,
                override_applied=False,
                admitted=True,
                reason="Direct /cloud-swarm invocation routed to Cloud Run Jobs fan-out",
                policy_violations=(),
                skill_preserved=skill_norm,
            )
        return RouteDecision(
            target="local",
            cloud_run_profile="none",
            machine_type=None,
            spot_only=False,
            override_applied=False,
            admitted=False,
            reason="Direct /cloud-swarm cloud admission denied; fail-closed fallback required",
            policy_violations=tuple(violations),
            skill_preserved=skill_norm,
        )

    # Adaptive calibrated thresholds (no racing):
    # 1. Parallel independent fan-out (N >= 4) -> Cloud Run Jobs
    # 2. Monolithic heavy sweep (> 120s) -> pre-baked c2d-standard-16 Spot
    # 3. Single check <= 120s -> local free VM ($0, 0s startup tail)
    desired: RuntimeTarget
    desired_reason: str
    if spec.task_count >= policy.cloud_run_min_parallel_tasks:
        desired = "cloud-run"
        desired_reason = (
            f"Parallel fan-out ({spec.task_count} tasks >= {policy.cloud_run_min_parallel_tasks}) "
            f"amortizes Cloud Run startup latency"
        )
    elif spec.estimated_local_s > policy.local_cutoff_s or (
        spec.kind == "monolithic" and spec.estimated_local_s >= policy.local_cutoff_s
    ):
        desired = "spot"
        desired_reason = (
            f"Monolithic workload ({spec.estimated_local_s:.1f}s > {policy.local_cutoff_s:.1f}s cutoff) "
            f"routed to pre-baked {policy.spot_machine_type} Spot"
        )
    else:
        return RouteDecision(
            target="local",
            cloud_run_profile="none",
            machine_type=None,
            spot_only=False,
            override_applied=False,
            admitted=True,
            reason=(
                f"Estimated {spec.estimated_local_s:.1f}s <= {policy.local_cutoff_s:.1f}s cutoff "
                f"with {spec.task_count} task(s); local free VM avoids cloud startup tail"
            ),
            policy_violations=(),
            skill_preserved=skill_norm,
        )

    violations = _evaluate_cloud_admission(desired, spec, policy)
    if not violations:
        return RouteDecision(
            target=desired,
            cloud_run_profile=_select_cloud_run_profile(spec) if desired == "cloud-run" else "none",
            machine_type=policy.spot_machine_type if desired == "spot" else None,
            spot_only=policy.spot_only if desired == "spot" else False,
            override_applied=False,
            admitted=True,
            reason=desired_reason,
            policy_violations=(),
            skill_preserved=skill_norm,
        )

    return RouteDecision(
        target="local",
        cloud_run_profile="none",
        machine_type=None,
        spot_only=False,
        override_applied=False,
        admitted=True,
        reason=(
            f"Auto-fallback to local VM because '{desired}' did not meet cloud admission gates: "
            + "; ".join(violations)
        ),
        policy_violations=tuple(violations),
        skill_preserved=skill_norm,
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Calibrated threshold execution router (local VM / Cloud Run / pre-baked Spot)."
    )
    parser.add_argument(
        "--workload-type",
        choices=("verify", "sweep", "llm-fanout", "monolithic"),
        default="verify",
    )
    parser.add_argument("--estimated-s", type=float, default=60.0)
    parser.add_argument("--tasks", type=int, default=1)
    parser.add_argument(
        "--repo-privacy",
        choices=("zero-pii", "restricted", "unknown"),
        default="unknown",
    )
    parser.add_argument("--skill", default=None, help="Invoked skill name (e.g. swarm, cloud-swarm).")
    parser.add_argument(
        "--runtime",
        choices=("local", "cloud-run", "spot"),
        default=None,
        help="Explicit placement override.",
    )
    parser.add_argument("--no-cloud-auth", action="store_true")
    parser.add_argument("--remaining-budget-usd", type=float, default=None)
    parser.add_argument("--estimated-run-usd", type=float, default=None)
    parser.add_argument("--local-cutoff-s", type=float, default=DEFAULT_LOCAL_CUTOFF_S)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    spec = WorkloadSpec(
        kind=args.workload_type,
        estimated_local_s=args.estimated_s,
        task_count=args.tasks,
        repo_privacy=args.repo_privacy,
        skill=args.skill,
        explicit_runtime=args.runtime,
        cloud_auth_ready=not args.no_cloud_auth,
        remaining_budget_usd=args.remaining_budget_usd,
        estimated_run_usd=args.estimated_run_usd,
    )
    policy = RouterPolicy(local_cutoff_s=args.local_cutoff_s)
    decision = route_workload(spec, policy)
    if args.json:
        print(json.dumps(decision.to_dict(), indent=2))
    else:
        print(f"target={decision.target} admitted={decision.admitted} reason={decision.reason}")
        for violation in decision.policy_violations:
            print(f"  policy_violation: {violation}", file=sys.stderr)
    return 0 if decision.admitted else 2


if __name__ == "__main__":
    raise SystemExit(main())
