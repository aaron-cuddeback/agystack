#!/usr/bin/env python3
"""Pre-baked c2d-standard-16 Spot lifecycle manager for heavy monolithic sweeps.

Enforces strict Spot-only execution (zero On-Demand fallback), multi-zone failover,
OverlayFS (volatile) ephemeral worktrees over immutable read-only lowerdir,
5-minute systemd idle self-delete, --boot-disk-auto-delete, and hard run duration caps.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

DEFAULT_SPOT_ZONES: tuple[str, ...] = (
    "us-central1-a",
    "us-central1-b",
    "us-central1-c",
    "us-central1-f",
)
DEFAULT_MACHINE_TYPE: str = "c2d-standard-16"
DEFAULT_IDLE_TIMEOUT_S: int = 300
DEFAULT_MAX_RUN_DURATION_S: int = 1800
DEFAULT_BOOT_DISK_GB: int = 20
DEFAULT_BASE_IMAGE_FAMILY: str = "debian-12"
DEFAULT_BASE_IMAGE_PROJECT: str = "debian-cloud"
PRODUCTION_IMAGE_NAME: str = "agystack-spot-c2d16-prod"

_ZONE_EXHAUSTION_MARKERS: tuple[str, ...] = (
    "zone_resource_pool_exhausted",
    "resource_pool_exhausted",
    "stockout",
    "preempted",
    "does not have enough resources available",
)
_SAFE_GCE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,61}[a-z0-9]$")
_SAFE_GCP_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_SAFE_GCE_ZONE_RE = re.compile(r"^[a-z]+-[a-z0-9]+[0-9]-[a-z]$")
_INSTANCE_NOT_FOUND_RE = re.compile(
    r"(?:the resource ['\"]projects/[^'\"]+/zones/[^'\"]+/instances/[^'\"]+['\"] was not found"
    r"|instances/[a-z][a-z0-9-]+['\"]? was not found)"
)


@dataclass(frozen=True)
class SpotBootConfig:
    project_id: str
    instance_name: str
    image_name: str
    zones: tuple[str, ...] = DEFAULT_SPOT_ZONES
    machine_type: str = DEFAULT_MACHINE_TYPE
    idle_timeout_s: int = DEFAULT_IDLE_TIMEOUT_S
    max_run_duration_s: int = DEFAULT_MAX_RUN_DURATION_S
    boot_disk_gb: int = DEFAULT_BOOT_DISK_GB
    service_account: Optional[str] = None
    scopes: str = "https://www.googleapis.com/auth/cloud-platform"

    def validate(self) -> None:
        if _SAFE_GCP_PROJECT_RE.fullmatch(self.project_id) is None:
            raise ValueError(f"invalid GCP project_id: {self.project_id!r}")
        if _SAFE_GCE_NAME_RE.fullmatch(self.instance_name) is None:
            raise ValueError(f"invalid GCE instance name: {self.instance_name!r}")
        if _SAFE_GCE_NAME_RE.fullmatch(self.image_name) is None:
            raise ValueError(f"invalid GCE image name: {self.image_name!r}")
        if not self.zones:
            raise ValueError("zones must contain at least one GCE zone")
        for z in self.zones:
            if _SAFE_GCE_ZONE_RE.fullmatch(z) is None:
                raise ValueError(f"invalid GCE zone: {z!r}")
        if self.idle_timeout_s < 15 or self.idle_timeout_s > 1800:
            raise ValueError(f"idle_timeout_s must be in [15, 1800], got {self.idle_timeout_s}")
        if self.max_run_duration_s < 60 or self.max_run_duration_s > 7200:
            raise ValueError(
                f"max_run_duration_s must be in [60, 7200], got {self.max_run_duration_s}"
            )


@dataclass(frozen=True)
class SpotBootResult:
    ok: bool
    instance_name: str
    zone: Optional[str]
    attempted_zones: tuple[str, ...]
    on_demand_fallback_attempted: bool
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["attempted_zones"] = list(self.attempted_zones)
        return data


def _with_billing_project(
    cmd: Sequence[str],
    project_id: str,
    environ: Optional[Mapping[str, str]] = None,
) -> list[str]:
    cmd_list = list(cmd)
    env = os.environ if environ is None else environ
    remote_auth = bool(
        (env.get("CLOUDSDK_AUTH_ACCESS_TOKEN") or "").strip()
        or (env.get("CLOUDSDK_AUTH_ACCESS_TOKEN_FILE") or "").strip()
    )
    if not remote_auth:
        return cmd_list
    if any(a == "--billing-project" or a.startswith("--billing-project=") for a in cmd_list):
        return cmd_list
    if cmd_list and Path(str(cmd_list[0]).replace("\\", "/")).stem.lower() == "gcloud":
        cmd_list.append(f"--billing-project={project_id}")
    return cmd_list


def _default_run_cmd(cmd: Sequence[str], *, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def build_overlayfs_and_watchdog_startup_script(
    *,
    idle_timeout_s: int = DEFAULT_IDLE_TIMEOUT_S,
    lower_dir: str = "/opt/agystack/lower",
    mount_dir: str = "/mnt/work",
) -> str:
    """Return a boot startup script that mounts OverlayFS (volatile) and arms systemd idle self-delete."""
    if idle_timeout_s < 15 or idle_timeout_s > 1800:
        raise ValueError(f"idle_timeout_s must be in [15, 1800], got {idle_timeout_s}")
    return f"""#!/usr/bin/env bash
set -euo pipefail

LOWER_DIR={shlex.quote(lower_dir)}
MOUNT_DIR={shlex.quote(mount_dir)}
TMPFS_ROOT="/run/agystack-overlay"

mkdir -p "${{LOWER_DIR}}" "${{MOUNT_DIR}}" "${{TMPFS_ROOT}}"
if ! mountpoint -q "${{TMPFS_ROOT}}"; then
  mount -t tmpfs -o size=60% tmpfs "${{TMPFS_ROOT}}"
fi
mkdir -p "${{TMPFS_ROOT}}/upper" "${{TMPFS_ROOT}}/work"
if ! mountpoint -q "${{MOUNT_DIR}}"; then
  mount -t overlay overlay -o "lowerdir=${{LOWER_DIR}},upperdir=${{TMPFS_ROOT}}/upper,workdir=${{TMPFS_ROOT}}/work,volatile" "${{MOUNT_DIR}}"
fi
touch /run/agystack-last-activity

cat >/usr/local/bin/agystack-idle-self-delete.sh <<'WATCHDOG'
#!/usr/bin/env bash
set -euo pipefail
IDLE_LIMIT="{idle_timeout_s}"
STAMP="/run/agystack-last-activity"
NOW=$(date +%s)
LAST=$(stat -c %Y "${{STAMP}}" 2>/dev/null || echo "${{NOW}}")
if (( NOW - LAST < IDLE_LIMIT )); then
  exit 0
fi
META="http://metadata.google.internal/computeMetadata/v1"
HDR="Metadata-Flavor: Google"
TOKEN=$(curl -fsS -H "${{HDR}}" "${{META}}/instance/service-accounts/default/token" | python3 -c "import json,sys; print(json.load(sys.stdin)['access_token'])")
PROJ=$(curl -fsS -H "${{HDR}}" "${{META}}/project/project-id")
ZONE_FULL=$(curl -fsS -H "${{HDR}}" "${{META}}/instance/zone")
ZONE="${{ZONE_FULL##*/}}"
NAME=$(curl -fsS -H "${{HDR}}" "${{META}}/instance/name")
curl -fsS -X DELETE -H "Authorization: Bearer ${{TOKEN}}" \\
  "https://compute.googleapis.com/compute/v1/projects/${{PROJ}}/zones/${{ZONE}}/instances/${{NAME}}" >/dev/null
WATCHDOG
chmod 0755 /usr/local/bin/agystack-idle-self-delete.sh

cat >/etc/systemd/system/agystack-idle-self-delete.service <<'UNIT'
[Unit]
Description=Auto-delete idle agystack Spot VM

[Service]
Type=oneshot
ExecStart=/usr/local/bin/agystack-idle-self-delete.sh
UNIT

cat >/etc/systemd/system/agystack-idle-self-delete.timer <<'TIMER'
[Unit]
Description=Check idle timeout every 15s for agystack Spot VM

[Timer]
OnBootSec=15s
OnUnitActiveSec=15s

[Install]
WantedBy=timers.target
TIMER

systemctl daemon-reload
systemctl enable --now agystack-idle-self-delete.timer
touch /run/agystack-overlay-ready
"""


def build_spot_create_command(
    config: SpotBootConfig,
    *,
    zone: str,
    startup_script_file: Path | str,
    gcloud_bin: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> list[str]:
    config.validate()
    path_str = str(startup_script_file)
    if not path_str.strip():
        raise ValueError("startup_script_file must not be empty")
    if any(ch in path_str for ch in (",", "\n", "\r")):
        raise ValueError(f"startup_script_file contains forbidden delimiter characters: {path_str!r}")
    script_path = Path(path_str)
    if script_path.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(script_path)):
        raise ValueError(f"startup_script_file must not be a symlink or junction: {path_str!r}")
    exe = gcloud_bin or shutil.which("gcloud") or "gcloud"
    cmd = [
        exe,
        "compute",
        "instances",
        "create",
        config.instance_name,
        f"--project={config.project_id}",
        f"--zone={zone}",
        f"--machine-type={config.machine_type}",
        "--provisioning-model=SPOT",
        "--instance-termination-action=DELETE",
        f"--max-run-duration={config.max_run_duration_s}s",
        f"--image={config.image_name}",
        f"--image-project={config.project_id}",
        f"--boot-disk-size={config.boot_disk_gb}GB",
        "--boot-disk-type=pd-balanced",
        "--boot-disk-auto-delete",
        f"--scopes={config.scopes}",
        f"--metadata-from-file=startup-script={path_str}",
        "--labels=managed-by=agystack-spot-runner,spot-only=true",
        "--format=json",
    ]
    if config.service_account:
        cmd.append(f"--service-account={config.service_account}")
    return _with_billing_project(cmd, config.project_id, environ=environ)


def is_zone_pool_exhausted(stderr: str, stdout: str = "") -> bool:
    combined = f"{stderr}\n{stdout}".lower()
    return any(marker in combined for marker in _ZONE_EXHAUSTION_MARKERS)


def boot_spot_instance(
    config: SpotBootConfig,
    *,
    run_cmd_fn: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
    dry_run: bool = False,
    startup_script: Optional[str] = None,
    gcloud_bin: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> SpotBootResult:
    """Boot a Spot-only instance across zones with zero On-Demand fallback."""
    config.validate()
    runner = run_cmd_fn or _default_run_cmd
    script = (
        startup_script
        if startup_script is not None
        else build_overlayfs_and_watchdog_startup_script(idle_timeout_s=config.idle_timeout_s)
    )
    normalized_script = script.replace("\r\n", "\n").replace("\r", "\n")
    attempted: list[str] = []
    last_err = ""
    script_path: Optional[Path] = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="agystack-spot-startup-",
            suffix=".sh",
            newline="\n",
            delete=False,
        ) as handle:
            script_path = Path(handle.name)
            handle.write(normalized_script)

        for zone in config.zones:
            attempted.append(zone)
            cmd = build_spot_create_command(
                config,
                zone=zone,
                startup_script_file=script_path,
                gcloud_bin=gcloud_bin,
                environ=environ,
            )
            if (
                "--provisioning-model=SPOT" not in cmd
                or "--boot-disk-auto-delete" not in cmd
                or not any(a.startswith("--metadata-from-file=startup-script=") for a in cmd)
                or any(a == "--metadata" or a.startswith("--metadata=") for a in cmd)
            ):
                raise RuntimeError(
                    "Invariant violation: Spot command missing SPOT, boot-disk-auto-delete, "
                    "or --metadata-from-file=startup-script"
                )
            if dry_run:
                return SpotBootResult(
                    ok=True,
                    instance_name=config.instance_name,
                    zone=zone,
                    attempted_zones=tuple(attempted),
                    on_demand_fallback_attempted=False,
                    error=None,
                )
            proc = runner(cmd)
            if proc.returncode == 0:
                return SpotBootResult(
                    ok=True,
                    instance_name=config.instance_name,
                    zone=zone,
                    attempted_zones=tuple(attempted),
                    on_demand_fallback_attempted=False,
                    error=None,
                )
            last_err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            if is_zone_pool_exhausted(proc.stderr or "", proc.stdout or ""):
                continue
            return SpotBootResult(
                ok=False,
                instance_name=config.instance_name,
                zone=None,
                attempted_zones=tuple(attempted),
                on_demand_fallback_attempted=False,
                error=last_err,
            )

        return SpotBootResult(
            ok=False,
            instance_name=config.instance_name,
            zone=None,
            attempted_zones=tuple(attempted),
            on_demand_fallback_attempted=False,
            error=f"All Spot zones exhausted ({', '.join(attempted)}); On-Demand fallback forbidden: {last_err}",
        )
    finally:
        if script_path is not None:
            script_path.unlink(missing_ok=True)


def delete_spot_instance(
    project_id: str,
    instance_name: str,
    zone: str,
    *,
    run_cmd_fn: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
    gcloud_bin: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> bool:
    if _SAFE_GCP_PROJECT_RE.fullmatch(project_id) is None:
        raise ValueError(f"invalid GCP project_id: {project_id!r}")
    if _SAFE_GCE_NAME_RE.fullmatch(instance_name) is None:
        raise ValueError(f"invalid GCE instance name: {instance_name!r}")
    if _SAFE_GCE_ZONE_RE.fullmatch(zone) is None:
        raise ValueError(f"invalid GCE zone: {zone!r}")
    exe = gcloud_bin or shutil.which("gcloud") or "gcloud"
    cmd = _with_billing_project(
        [
            exe,
            "compute",
            "instances",
            "delete",
            instance_name,
            f"--project={project_id}",
            f"--zone={zone}",
            "--delete-disks=all",
            "--quiet",
        ],
        project_id,
        environ=environ,
    )
    runner = run_cmd_fn or _default_run_cmd
    proc = runner(cmd)
    if proc.returncode == 0:
        return True
    err = (proc.stderr or "").lower()
    return _INSTANCE_NOT_FOUND_RE.search(err) is not None


def build_image_create_command(
    project_id: str,
    image_name: str,
    source_disk: str,
    source_zone: str,
    *,
    allow_production_overwrite: bool = False,
    gcloud_bin: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> list[str]:
    if _SAFE_GCP_PROJECT_RE.fullmatch(project_id) is None:
        raise ValueError(f"invalid GCP project_id: {project_id!r}")
    if _SAFE_GCE_NAME_RE.fullmatch(image_name) is None:
        raise ValueError(f"invalid GCE image name: {image_name!r}")
    if _SAFE_GCE_ZONE_RE.fullmatch(source_zone) is None:
        raise ValueError(f"invalid GCE zone: {source_zone!r}")
    if image_name == PRODUCTION_IMAGE_NAME and not allow_production_overwrite:
        raise ValueError(
            f"Refusing to overwrite production image {PRODUCTION_IMAGE_NAME!r} without --allow-production-overwrite; "
            f"use a preview image name instead."
        )
    exe = gcloud_bin or shutil.which("gcloud") or "gcloud"
    return _with_billing_project(
        [
            exe,
            "compute",
            "images",
            "create",
            image_name,
            f"--project={project_id}",
            f"--source-disk={source_disk}",
            f"--source-disk-zone={source_zone}",
            "--storage-location=us-central1",
            "--labels=managed-by=agystack-spot-runner",
            "--format=json",
        ],
        project_id,
        environ=environ,
    )


def audit_spot_residue(
    project_id: str,
    *,
    run_cmd_fn: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
    gcloud_bin: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    if _SAFE_GCP_PROJECT_RE.fullmatch(project_id) is None:
        raise ValueError(f"invalid GCP project_id: {project_id!r}")
    exe = gcloud_bin or shutil.which("gcloud") or "gcloud"
    runner = run_cmd_fn or _default_run_cmd
    results: dict[str, Any] = {"project_id": project_id, "instances": [], "disks": [], "images": [], "clean": True}
    queries = (
        ("instances", ["compute", "instances", "list", "--filter=labels.managed-by=agystack-spot-runner"]),
        ("disks", ["compute", "disks", "list", "--filter=labels.managed-by=agystack-spot-runner"]),
        ("images", ["compute", "images", "list", "--no-standard-images", "--filter=labels.managed-by=agystack-spot-runner"]),
    )
    for key, subcmd in queries:
        cmd = _with_billing_project(
            [exe, *subcmd, f"--project={project_id}", "--format=json"],
            project_id,
            environ=environ,
        )
        proc = runner(cmd)
        if proc.returncode != 0:
            results["clean"] = False
            results[f"{key}_error"] = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            continue
        try:
            parsed = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            results["clean"] = False
            results[f"{key}_error"] = f"invalid JSON from gcloud: {exc}"
            continue
        if not isinstance(parsed, list):
            results["clean"] = False
            results[f"{key}_error"] = f"unexpected JSON payload type: {type(parsed).__name__}"
            continue
        names = [item.get("name", "") for item in parsed if isinstance(item, dict)]
        results[key] = names
        if names:
            results["clean"] = False
    return results


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Pre-baked c2d-standard-16 Spot lifecycle manager.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_boot = sub.add_parser("boot", help="Boot a Spot-only instance with multi-zone failover.")
    p_boot.add_argument("--project", required=True)
    p_boot.add_argument("--instance", required=True)
    p_boot.add_argument("--image", required=True)
    p_boot.add_argument("--zones", default=",".join(DEFAULT_SPOT_ZONES))
    p_boot.add_argument("--machine-type", default=DEFAULT_MACHINE_TYPE)
    p_boot.add_argument("--idle-timeout-s", type=int, default=DEFAULT_IDLE_TIMEOUT_S)
    p_boot.add_argument("--max-run-duration-s", type=int, default=DEFAULT_MAX_RUN_DURATION_S)
    p_boot.add_argument("--service-account", default=None)
    p_boot.add_argument("--dry-run", action="store_true")

    p_del = sub.add_parser("teardown", help="Delete a Spot instance and its boot disk.")
    p_del.add_argument("--project", required=True)
    p_del.add_argument("--instance", required=True)
    p_del.add_argument("--zone", required=True)

    p_audit = sub.add_parser("audit-residue", help="Verify zero lingering managed Spot VMs/disks/images.")
    p_audit.add_argument("--project", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "boot":
        zones = tuple(z.strip() for z in args.zones.split(",") if z.strip())
        cfg = SpotBootConfig(
            project_id=args.project,
            instance_name=args.instance,
            image_name=args.image,
            zones=zones,
            machine_type=args.machine_type,
            idle_timeout_s=args.idle_timeout_s,
            max_run_duration_s=args.max_run_duration_s,
            service_account=args.service_account,
        )
        res = boot_spot_instance(cfg, dry_run=args.dry_run)
        print(json.dumps(res.to_dict(), indent=2))
        return 0 if res.ok else 1

    if args.cmd == "teardown":
        ok = delete_spot_instance(args.project, args.instance, args.zone)
        print(json.dumps({"ok": ok, "instance": args.instance, "zone": args.zone}))
        return 0 if ok else 1

    if args.cmd == "audit-residue":
        res = audit_spot_residue(args.project)
        print(json.dumps(res, indent=2))
        return 0 if res["clean"] else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
