"""Local Sovereign SRE Self-Maintenance & Observability Ops Lane (Plane-3 Ops).

Deterministic, zero-LLM loopback HTTP endpoints mounted on ``adk.harnesses.daemon``
(``127.0.0.1:8362``) so ``awrise --executor http``, desktop overlays, HomeOS,
and local agents share one uniform observability and self-maintenance surface.

Routes mounted onto ``adk.harnesses.daemon``:
* ``GET  /ops/sre/status``              (authenticated)
* ``POST /ops/sre/triage``              (authenticated, read-only)
* ``POST /ops/sre/self-heal``           (owner-only, dry-run by default, prod-gated)
* ``GET  /ops/sre/aitherzero/scripts``  (authenticated)
* ``POST /ops/sre/aitherzero/run``      (owner-only, dry-run by default, allowlisted)
* ``POST /ops/sre/ensure-schedule``     (owner-only)
"""

from __future__ import annotations

__all__ = [
    "AWRISE_JOB_NAME",
    "ALLOWED_SELF_HEAL_ACTIONS",
    "collect_sre_status",
    "run_sre_triage",
    "run_sre_self_heal",
    "list_aitherzero_catalog",
    "run_aitherzero_endpoint",
    "build_awrise_job_command",
    "ensure_awrise_schedule",
    "mount",
]

import asyncio
import hashlib
import importlib
import importlib.util
import json
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("adk.harnesses.sre_ops")

AWRISE_JOB_NAME = "sre-local-observability"
ALLOWED_SELF_HEAL_ACTIONS: frozenset[str] = frozenset(
    {
        "auto",
        "awsvc_restart",
        "awcert_sync",
        "awpatch_apply",
        "aitherzero_script",
    }
)

_PROD_TARGET_RE = re.compile(r"(?:^|[-_.:/])prod(?:uction)?(?:$|[-_.:/0-9])", re.IGNORECASE)
_SCRIPT_NUM_RE = re.compile(r"^\d{4}$")
_SAFE_SERVICE_RE = re.compile(r"^[A-Za-z0-9@._:-]{1,128}$")
_SAFE_EVERY_RE = re.compile(r"^[0-9]{1,4}[smhd]$")
_SAFE_RELAY_RE = re.compile(r"^[#A-Za-z0-9._-]{1,64}$")

_MIN_FREE_BYTES = 536_870_912  # 512 MiB
_MIN_FREE_PERCENT = 5.0

CommandRunner = Callable[[list[str], float], tuple[int, str, str]]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _aither_dir() -> Path:
    return Path.home() / ".aither"


def receipt_path_default() -> Path:
    override = (os.environ.get("AITHER_SRE_OPS_RECEIPT") or "").strip()
    if override:
        return Path(override).expanduser()
    return _aither_dir() / "sre_ops_receipt.json"


def audit_log_default() -> Path:
    override = (os.environ.get("AITHER_SRE_AUDIT_LOG") or "").strip()
    if override:
        return Path(override).expanduser()
    return _aither_dir() / "sre_ops_audit.jsonl"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError):
        return {}


def _default_run_cmd(argv: list[str], timeout_s: float = 20.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            shell=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"binary not found: {argv[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {timeout_s:.1f}s"
    except OSError as exc:
        return 1, "", str(exc)


def _try_import_brick(name: str) -> Any | None:
    """Import an optional SRE brick dynamically without hard wheel dependencies."""
    try:
        return importlib.import_module(name)
    except Exception:  # noqa: BLE001 - optional brick degrades gracefully
        return None


def _brick_version(mod: Any) -> str | None:
    if mod is None:
        return None
    ver = getattr(mod, "__version__", None)
    return str(ver) if ver else "installed"


def _load_aitherzero_bridge(explicit_path: Optional[Path] = None) -> Any | None:
    """Load the AitherZero pwsh bridge module if present on disk."""
    candidates: list[Path] = []
    if explicit_path is not None:
        candidates.append(Path(explicit_path))
    env_path = (os.environ.get("AITHERZERO_BRIDGE_PATH") or "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())

    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "AitherOS" / "lib" / "sysadmin" / "aitherzero_pwsh.py"
        if cand.is_file():
            candidates.append(cand)
            break

    for cand in candidates:
        if not cand.is_file():
            continue
        mod_name = "_sre_ops_aitherzero_pwsh"
        cached = sys.modules.get(mod_name)
        if cached is not None and getattr(cached, "__file__", None) == str(cand):
            return cached
        try:
            spec = importlib.util.spec_from_file_location(mod_name, str(cand))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)
                return mod
        except Exception as exc:  # noqa: BLE001 - degrade gracefully
            sys.modules.pop(mod_name, None)
            log.debug("sre_ops: failed to load aitherzero bridge %s: %s", cand, exc)
    return None


def _is_prod_target(target: str) -> bool:
    return bool(_PROD_TARGET_RE.search(str(target or "").strip()))


def _stdlib_disk_headroom(
    path: Path,
    *,
    disk_usage_fn: Optional[Callable[[str | Path], Any]] = None,
) -> dict[str, Any]:
    probe = path if path.exists() else Path("/")
    usage_fn = disk_usage_fn or shutil.disk_usage
    try:
        usage = usage_fn(str(probe))
        total = int(getattr(usage, "total", usage[0]))
        used = int(getattr(usage, "used", usage[1]))
        free = int(getattr(usage, "free", usage[2]))
    except OSError as exc:
        return {"ok": False, "path": str(probe), "error": str(exc)}
    free_pct = (100.0 * free / total) if total > 0 else 0.0
    ok = free >= _MIN_FREE_BYTES and free_pct >= _MIN_FREE_PERCENT
    return {
        "ok": ok,
        "path": str(probe),
        "total_bytes": total,
        "used_bytes": used,
        "free_bytes": free,
        "free_percent": round(free_pct, 2),
    }


def _emit_local_receipt(event: dict[str, Any], audit_log_path: Path) -> dict[str, Any]:
    ts = _utc_now()
    prev_hash = "0" * 64
    if audit_log_path.is_file():
        try:
            raw_text = audit_log_path.read_text(encoding="utf-8", errors="replace")
            lines = [ln for ln in raw_text.splitlines() if ln.strip()]
            if lines:
                last = json.loads(lines[-1])
                if isinstance(last, dict) and isinstance(last.get("sha256"), str):
                    prev_hash = last["sha256"]
        except (OSError, ValueError) as exc:
            log.debug("sre_ops: could not read previous audit hash: %s", exc)
    body = {"timestamp_utc": ts, "prev_hash": prev_hash, "event": event}
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    receipt = {
        "receipt_id": f"sre-{digest[:12]}",
        "timestamp_utc": ts,
        "prev_hash": prev_hash,
        "sha256": digest,
        "event": event,
        "logged": False,
        "path": str(audit_log_path),
    }
    try:
        audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        with audit_log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(receipt, sort_keys=True, default=str) + "\n")
        receipt["logged"] = True
    except OSError as exc:
        receipt["log_error"] = str(exc)
    return receipt


def _detect_pwsh_fallback(runner: CommandRunner) -> dict[str, Any]:
    exe = shutil.which("pwsh")
    if not exe:
        return {
            "available": False,
            "executable": None,
            "version": None,
            "meets_min_version": False,
            "error": "pwsh binary not found",
        }
    rc, stdout, stderr = runner(
        [
            exe,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "$PSVersionTable.PSVersion.ToString()",
        ],
        10.0,
    )
    if rc != 0:
        return {
            "available": False,
            "executable": exe,
            "version": None,
            "meets_min_version": False,
            "error": (stderr or stdout).strip() or f"exit code {rc}",
        }
    raw = stdout.strip().splitlines()[-1].strip() if stdout.strip() else ""
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", raw)
    if not m:
        return {
            "available": False,
            "executable": exe,
            "version": raw or None,
            "meets_min_version": False,
            "error": f"unparseable version: {raw!r}",
        }
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    meets = major >= 7
    return {
        "available": meets,
        "executable": exe,
        "version": f"{major}.{minor}.{patch}",
        "major": major,
        "minor": minor,
        "patch": patch,
        "meets_min_version": meets,
        "error": None if meets else f"pwsh {major}.{minor}.{patch} < 7.0",
    }


def list_aitherzero_catalog(
    *,
    aitherzero_root: Optional[Path] = None,
    category: Optional[str] = None,
    include_playbooks: bool = True,
    runner: CommandRunner = _default_run_cmd,
    bridge_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Return pwsh 7 readiness plus discovered AitherZero allowlisted scripts and playbooks."""
    bridge = _load_aitherzero_bridge(bridge_path)
    if bridge is None:
        pwsh_info = _detect_pwsh_fallback(runner)
        return {
            "ok": True,
            "bridge_available": False,
            "pwsh": pwsh_info,
            "aitherzero_root": str(aitherzero_root) if aitherzero_root else None,
            "script_count": 0,
            "scripts": [],
            "playbook_count": 0,
            "playbooks": [],
            "checked_at": _utc_now(),
        }

    resolved_root = bridge.resolve_aitherzero_root(aitherzero_root)
    pwsh_info = bridge.detect_pwsh7(runner=runner).to_dict()
    scripts = [
        s.to_dict()
        for s in bridge.discover_scripts(
            resolved_root,
            category=category,
            allowed_categories=bridge.DEFAULT_ALLOWED_CATEGORIES,
        )
    ]
    playbooks = (
        [p.to_dict() for p in bridge.discover_playbooks(resolved_root)]
        if include_playbooks
        else []
    )
    return {
        "ok": True,
        "bridge_available": True,
        "pwsh": pwsh_info,
        "aitherzero_root": str(resolved_root) if resolved_root else None,
        "script_count": len(scripts),
        "scripts": scripts,
        "playbook_count": len(playbooks),
        "playbooks": playbooks,
        "checked_at": _utc_now(),
    }


def collect_sre_status(
    *,
    target_path: Optional[Path] = None,
    aitherzero_root: Optional[Path] = None,
    receipt_path: Optional[Path] = None,
    runner: CommandRunner = _default_run_cmd,
    disk_usage_fn: Optional[Callable[[str | Path], Any]] = None,
    bridge_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Aggregate unified local health & observability across SRE bricks and pwsh7/AitherZero."""
    now_iso = _utc_now()
    probe_path = Path(target_path) if target_path else Path.cwd()
    disk = _stdlib_disk_headroom(probe_path, disk_usage_fn=disk_usage_fn)
    anomalies: list[dict[str, Any]] = []

    if not disk.get("ok"):
        anomalies.append(
            {
                "id": "disk-headroom-low",
                "source": "awstorage",
                "severity": "critical" if float(disk.get("free_percent", 0.0)) < 2.0 else "warning",
                "title": "Low disk headroom",
                "detail": (
                    f"{disk.get('path')} free={disk.get('free_percent')}% "
                    f"({disk.get('free_bytes')} bytes)"
                ),
                "recommended_action": "free disk space or run cleanup before applying patches",
            }
        )

    bricks: dict[str, dict[str, Any]] = {}

    # 1. awlog
    awlog_mod = _try_import_brick("awlog")
    bricks["awlog"] = {
        "installed": awlog_mod is not None,
        "version": _brick_version(awlog_mod),
        "status": "ok" if awlog_mod is not None else "unavailable",
        "summary": (
            "structured log clustering & regression oracle ready"
            if awlog_mod
            else "awlog not installed"
        ),
    }

    # 2. awsvc
    awsvc_mod = _try_import_brick("awsvc")
    awsvc_info: dict[str, Any] = {
        "installed": awsvc_mod is not None,
        "version": _brick_version(awsvc_mod),
        "status": "ok" if awsvc_mod is not None else "unavailable",
        "summary": (
            "service & container control plane ready"
            if awsvc_mod
            else "awsvc not installed"
        ),
        "crash_loops": 0,
        "oom_cgroups": 0,
    }
    if awsvc_mod is not None and hasattr(awsvc_mod, "scan_cgroup_ooms"):
        try:
            ooms = awsvc_mod.scan_cgroup_ooms()
            oom_count = sum(1 for item in ooms if getattr(item, "oom_kill", 0) > 0)
            awsvc_info["oom_cgroups"] = oom_count
            if oom_count > 0:
                awsvc_info["status"] = "degraded"
                anomalies.append(
                    {
                        "id": "awsvc-cgroup-oom",
                        "source": "awsvc",
                        "severity": "critical",
                        "title": f"{oom_count} cgroup(s) recorded OOM kills",
                        "detail": "kernel OOM events observed in cgroup memory.events",
                        "recommended_action": "inspect service memory limits via /ops/sre/triage",
                    }
                )
        except Exception as exc:  # noqa: BLE001 - degrade gracefully on non-cgroup hosts
            log.debug("sre_ops: cgroup OOM scan unavailable: %s", exc)
    bricks["awsvc"] = awsvc_info

    # 3. awnetdiag
    awnet_mod = _try_import_brick("awnetdiag")
    bricks["awnetdiag"] = {
        "installed": awnet_mod is not None,
        "version": _brick_version(awnet_mod),
        "status": "ok" if awnet_mod is not None else "unavailable",
        "summary": "network & TLS diagnostics ready" if awnet_mod else "awnetdiag not installed",
    }

    # 4. awcert
    awcert_mod = _try_import_brick("awcert")
    bricks["awcert"] = {
        "installed": awcert_mod is not None,
        "version": _brick_version(awcert_mod),
        "status": "ok" if awcert_mod is not None else "unavailable",
        "summary": "certificate expiry & CA audit ready" if awcert_mod else "awcert not installed",
        "expiring_soon": 0,
    }

    # 5. awstorage (always backed by stdlib disk_usage telemetry)
    awstorage_mod = _try_import_brick("awstorage")
    bricks["awstorage"] = {
        "installed": awstorage_mod is not None,
        "version": _brick_version(awstorage_mod),
        "status": "ok" if disk.get("ok") else "degraded",
        "summary": (
            f"{disk.get('free_percent')}% free on {disk.get('path')}"
            if "free_percent" in disk
            else "disk telemetry unavailable"
        ),
        "disk": disk,
    }

    # 6. awdrift
    awdrift_mod = _try_import_brick("awdrift")
    bricks["awdrift"] = {
        "installed": awdrift_mod is not None,
        "version": _brick_version(awdrift_mod),
        "status": "ok" if awdrift_mod is not None else "unavailable",
        "summary": (
            "host posture snapshot & drift reconciliation ready"
            if awdrift_mod
            else "awdrift not installed"
        ),
        "drift_score": None,
    }

    # 7. awpatch
    awpatch_mod = _try_import_brick("awpatch")
    drivers_list: list[str] = []
    if awpatch_mod is not None:
        awpatch_drivers = _try_import_brick("awpatch.drivers")
        if awpatch_drivers is not None and hasattr(awpatch_drivers, "list_drivers"):
            try:
                drivers_list = [
                    d["name"]
                    for d in awpatch_drivers.list_drivers()
                    if isinstance(d, dict) and d.get("name")
                ]
            except Exception as exc:  # noqa: BLE001
                log.debug("sre_ops: awpatch driver listing failed: %s", exc)
    bricks["awpatch"] = {
        "installed": awpatch_mod is not None,
        "version": _brick_version(awpatch_mod),
        "status": "ok" if awpatch_mod is not None else "unavailable",
        "drivers": drivers_list,
        "summary": (
            f"signed patch engine ready ({len(drivers_list)} drivers)"
            if awpatch_mod
            else "awpatch not installed"
        ),
    }

    # 8. pwsh 7 + AitherZero
    az_catalog = list_aitherzero_catalog(
        aitherzero_root=aitherzero_root,
        include_playbooks=True,
        runner=runner,
        bridge_path=bridge_path,
    )
    pwsh_info = az_catalog["pwsh"]
    pwsh_ready = bool(pwsh_info.get("available"))
    bricks["aitherzero_pwsh"] = {
        "installed": bool(az_catalog.get("bridge_available")),
        "pwsh7_available": pwsh_ready,
        "pwsh_version": pwsh_info.get("version"),
        "aitherzero_root": az_catalog.get("aitherzero_root"),
        "script_count": az_catalog.get("script_count", 0),
        "playbook_count": az_catalog.get("playbook_count", 0),
        "status": "ok" if (pwsh_ready and az_catalog.get("aitherzero_root")) else "degraded",
        "summary": (
            f"pwsh {pwsh_info.get('version')} + "
            f"{az_catalog.get('script_count', 0)} allowlisted script(s)"
            if pwsh_ready
            else (pwsh_info.get("error") or "pwsh 7 not available")
        ),
    }

    severities = {a["severity"] for a in anomalies}
    if "critical" in severities:
        overall = "critical"
    elif "warning" in severities or any(b["status"] == "degraded" for b in bricks.values()):
        overall = "degraded"
    else:
        overall = "ok"

    installed_count = sum(
        1 for k, b in bricks.items() if k != "aitherzero_pwsh" and b.get("installed")
    )
    rpath = receipt_path or receipt_path_default()
    return {
        "ok": overall != "critical",
        "status": overall,
        "checked_at": now_iso,
        "host": socket.gethostname(),
        "platform": platform.system(),
        "bricks": bricks,
        "anomalies": anomalies,
        "summary": (
            f"{overall.upper()}: {installed_count}/7 SRE bricks installed, "
            f"pwsh7={'ready' if pwsh_ready else 'missing'}, {len(anomalies)} anomaly(ies)"
        ),
        "last_receipt": _read_json(rpath) or None,
    }


def run_sre_triage(
    payload: Optional[dict[str, Any]] = None,
    *,
    aitherzero_root: Optional[Path] = None,
    runner: CommandRunner = _default_run_cmd,
    disk_usage_fn: Optional[Callable[[str | Path], Any]] = None,
    bridge_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Run structured local incident triage across awlog, awsvc, awnetdiag, awstorage, awdrift."""
    req = payload if isinstance(payload, dict) else {}
    now_iso = _utc_now()
    findings: list[dict[str, Any]] = []
    sections: dict[str, Any] = {}
    recommended_playbooks: list[str] = []

    # 1. Storage headroom
    target_path = Path(str(req.get("target_path") or Path.cwd()))
    disk = _stdlib_disk_headroom(target_path, disk_usage_fn=disk_usage_fn)
    sections["awstorage"] = {"status": "ok" if disk.get("ok") else "degraded", "disk": disk}
    if not disk.get("ok"):
        findings.append(
            {
                "severity": "critical" if float(disk.get("free_percent", 0.0)) < 2.0 else "high",
                "source": "awstorage",
                "title": "Low disk headroom",
                "detail": (
                    f"{disk.get('path')} free={disk.get('free_percent')}% "
                    f"({disk.get('free_bytes')} bytes)"
                ),
                "recommended_action": (
                    "run AitherZero maintenance cleanup or reclaim disk before patching"
                ),
            }
        )
        recommended_playbooks.append("7001")

    # 2. Log triage via awlog
    awlog_mod = _try_import_brick("awlog")
    if awlog_mod is not None and hasattr(awlog_mod, "what_broke"):
        files = [
            str(p)
            for p in (req.get("files") or [])
            if isinstance(p, str) and "\x00" not in p
        ]
        log_dirs = [
            str(p)
            for p in (req.get("log_dirs") or [])
            if isinstance(p, str) and "\x00" not in p
        ]
        units = [
            str(u)
            for u in (req.get("journald_units") or [])
            if isinstance(u, str) and _SAFE_SERVICE_RE.match(u)
        ]
        containers = [
            str(c)
            for c in (req.get("containers") or [])
            if isinstance(c, str) and _SAFE_SERVICE_RE.match(c)
        ]
        top = max(1, min(int(req.get("top", 10)), 50))
        if files or log_dirs or units or containers:
            try:
                report = awlog_mod.what_broke(
                    files=files or None,
                    log_dirs=log_dirs or None,
                    journald_units=units or None,
                    containers=containers or None,
                    top=top,
                )
                rdict = report.to_dict()
                sections["awlog"] = rdict
                for cl in rdict.get("top_clusters", [])[:5]:
                    findings.append(
                        {
                            "severity": "critical" if cl.get("level") == "CRITICAL" else "high",
                            "source": "awlog",
                            "title": f"[{cl.get('unit')}] {cl.get('template', '')[:80]}",
                            "detail": f"x{cl.get('count')} occurrences ({cl.get('fingerprint')})",
                            "recommended_action": (
                                "inspect correlated trace or roll back recent change"
                            ),
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                sections["awlog"] = {"status": "error", "error": str(exc)}
        else:
            sections["awlog"] = {
                "status": "ok",
                "note": "no log sources specified in triage request",
            }
    else:
        sections["awlog"] = {"status": "unavailable", "note": "awlog not installed"}

    # 3. Service / container health via awsvc
    awsvc_mod = _try_import_brick("awsvc")
    if awsvc_mod is not None and hasattr(awsvc_mod, "list_services"):
        try:
            services = awsvc_mod.list_services()
            crash_loops = (
                awsvc_mod.detect_crash_loops(services)
                if hasattr(awsvc_mod, "detect_crash_loops")
                else []
            )
            sections["awsvc"] = {
                "status": "degraded" if crash_loops else "ok",
                "service_count": len(services),
                "crash_loops": [c.to_dict() for c in crash_loops],
            }
            for cl in crash_loops:
                cdict = cl.to_dict()
                findings.append(
                    {
                        "severity": "critical",
                        "source": "awsvc",
                        "title": f"Service crash-loop: {cdict.get('service', 'unknown')}",
                        "detail": str(cdict.get("reason") or "rapid restarts detected"),
                        "recommended_action": (
                            "inspect logs and gate restart behind circuit breaker"
                        ),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            sections["awsvc"] = {"status": "error", "error": str(exc)}
    else:
        sections["awsvc"] = {"status": "unavailable", "note": "awsvc not installed"}

    # 4. Network & drift availability checks (non-destructive)
    awnet_mod = _try_import_brick("awnetdiag")
    sections["awnetdiag"] = (
        {"status": "ok", "version": _brick_version(awnet_mod)}
        if awnet_mod is not None
        else {"status": "unavailable", "note": "awnetdiag not installed"}
    )

    awdrift_mod = _try_import_brick("awdrift")
    sections["awdrift"] = (
        {"status": "ok", "version": _brick_version(awdrift_mod)}
        if awdrift_mod is not None
        else {"status": "unavailable", "note": "awdrift not installed"}
    )

    # 5. Rank findings critical -> high -> medium -> low
    sev_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    findings.sort(key=lambda f: sev_rank.get(str(f.get("severity", "low")), 9))

    az_catalog = list_aitherzero_catalog(
        aitherzero_root=aitherzero_root,
        include_playbooks=False,
        runner=runner,
        bridge_path=bridge_path,
    )
    available_nums = {s["number"] for s in az_catalog.get("scripts", [])}
    if "7002" in available_nums and "7002" not in recommended_playbooks:
        recommended_playbooks.append("7002")

    status = "critical" if any(f["severity"] == "critical" for f in findings) else (
        "degraded" if findings else "ok"
    )
    return {
        "ok": True,
        "status": status,
        "checked_at": now_iso,
        "finding_count": len(findings),
        "findings": findings,
        "recommended_playbooks": recommended_playbooks,
        "sections": sections,
        "summary": (
            f"TRIAGE {status.upper()}: {len(findings)} finding(s) across local SRE sensors"
        ),
    }


def run_sre_aitherzero(
    payload: Optional[dict[str, Any]] = None,
    *,
    aitherzero_root: Optional[Path] = None,
    audit_log_path: Optional[Path] = None,
    runner: CommandRunner = _default_run_cmd,
    disk_usage_fn: Optional[Callable[[str | Path], Any]] = None,
    bridge_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Execute or dry-run an allowlisted AitherZero numbered script via pwsh 7."""
    req = payload if isinstance(payload, dict) else {}
    script_number = str(req.get("script_number") or "").strip()
    if not _SCRIPT_NUM_RE.match(script_number):
        return {
            "ok": False,
            "status": "invalid_request",
            "http_status": 400,
            "error": "script_number must be a 4-digit AitherZero script ID (e.g. '7002')",
            "checked_at": _utc_now(),
        }

    bridge = _load_aitherzero_bridge(bridge_path)
    if bridge is None:
        return {
            "ok": False,
            "status": "bridge_unavailable",
            "http_status": 503,
            "error": "AitherZero bridge module is not available on this host",
            "checked_at": _utc_now(),
        }

    apply = bool(req.get("apply", False))
    target = str(req.get("target") or "local").strip() or "local"
    prod_approved = bool(req.get("prod_approved", False))
    approval_card_id = str(req.get("approval_card_id") or "").strip()
    params = req.get("params") if isinstance(req.get("params"), dict) else {}
    timeout_s = max(5.0, min(float(req.get("timeout_s", 120.0)), 600.0))

    return bridge.run_aitherzero_script(
        script_number,
        root=aitherzero_root,
        params=params,
        apply=apply,
        target=target,
        prod_approved=prod_approved,
        approval_card_id=approval_card_id,
        audit_log_path=audit_log_path or audit_log_default(),
        runner=runner,
        timeout=timeout_s,
        disk_usage_fn=disk_usage_fn,
    )


def run_aitherzero_endpoint(
    payload: Optional[dict[str, Any]] = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Alias for ``run_sre_aitherzero`` exported for HTTP route handlers and tests."""
    return run_sre_aitherzero(payload, **kwargs)


def run_sre_self_heal(
    payload: Optional[dict[str, Any]] = None,
    *,
    aitherzero_root: Optional[Path] = None,
    receipt_path: Optional[Path] = None,
    audit_log_path: Optional[Path] = None,
    runner: CommandRunner = _default_run_cmd,
    disk_usage_fn: Optional[Callable[[str | Path], Any]] = None,
    bridge_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Run dry-run-by-default local SRE self-maintenance with prod approval guard."""
    req = payload if isinstance(payload, dict) else {}
    now_iso = _utc_now()
    action = str(req.get("action") or "auto").strip()
    apply = bool(req.get("apply", False))
    target = str(req.get("target") or "local").strip() or "local"
    prod_approved = bool(req.get("prod_approved", False))
    approval_card_id = str(req.get("approval_card_id") or "").strip()
    rpath = receipt_path or receipt_path_default()
    alog = audit_log_path or audit_log_default()

    if action not in ALLOWED_SELF_HEAL_ACTIONS:
        return {
            "ok": False,
            "status": "invalid_request",
            "http_status": 400,
            "error": (
                f"unsupported self-heal action {action!r}; "
                f"allowed: {sorted(ALLOWED_SELF_HEAL_ACTIONS)}"
            ),
            "checked_at": now_iso,
        }

    # Prod gate BEFORE any mutating branch
    if apply and _is_prod_target(target) and not (prod_approved and approval_card_id):
        receipt = _emit_local_receipt(
            {
                "kind": "sre_self_heal",
                "action": action,
                "target": target,
                "apply": True,
                "outcome": "blocked",
                "blocked_reason": "prod_approval_required",
            },
            alog,
        )
        return {
            "ok": False,
            "status": "blocked",
            "http_status": 403,
            "blocked_reason": "prod_approval_required",
            "action": action,
            "dry_run": False,
            "apply": True,
            "target": target,
            "error": (
                f"production target {target!r} requires prod_approved=true and a non-empty "
                "approval_card_id before self-heal apply"
            ),
            "receipt": receipt,
            "checked_at": now_iso,
        }

    # Storage headroom preflight before mutating actions
    headroom = _stdlib_disk_headroom(
        Path(str(req.get("target_path") or Path.cwd())),
        disk_usage_fn=disk_usage_fn,
    )
    if apply and not headroom.get("ok"):
        receipt = _emit_local_receipt(
            {
                "kind": "sre_self_heal",
                "action": action,
                "target": target,
                "apply": True,
                "outcome": "blocked",
                "blocked_reason": "insufficient_disk_headroom",
            },
            alog,
        )
        return {
            "ok": False,
            "status": "blocked",
            "http_status": 503,
            "blocked_reason": "insufficient_disk_headroom",
            "action": action,
            "dry_run": False,
            "apply": True,
            "target": target,
            "preflight": {"ok": False, "headroom": headroom},
            "error": "insufficient disk headroom for mutating self-heal action",
            "receipt": receipt,
            "checked_at": now_iso,
        }

    if action == "aitherzero_script":
        res = run_sre_aitherzero(
            req,
            aitherzero_root=aitherzero_root,
            audit_log_path=alog,
            runner=runner,
            disk_usage_fn=disk_usage_fn,
            bridge_path=bridge_path,
        )
        if not res.get("dry_run"):
            try:
                _atomic_write_json(rpath, res)
            except OSError as exc:
                log.debug("sre_ops: failed to persist aitherzero receipt: %s", exc)
        return res

    result_detail: dict[str, Any] = {}
    ok = True
    http_status = 200
    status = "dry_run" if not apply else "applied"

    if action == "awsvc_restart":
        service = str(req.get("service") or "").strip()
        if not service or not _SAFE_SERVICE_RE.match(service):
            return {
                "ok": False,
                "status": "invalid_request",
                "http_status": 400,
                "error": "valid 'service' identifier is required for awsvc_restart",
                "checked_at": now_iso,
            }
        awsvc_mod = _try_import_brick("awsvc")
        if awsvc_mod is not None and hasattr(awsvc_mod, "safe_restart"):
            rec = awsvc_mod.safe_restart(service, dry_run=not apply, runner=runner)
            result_detail = rec.to_dict() if hasattr(rec, "to_dict") else {"result": rec}
            rec_status = str(result_detail.get("status", ""))
            ok = rec_status in {"succeeded", "dry_run"}
            status = rec_status or status
            http_status = 200 if ok else (429 if rec_status == "blocked" else 503)
        else:
            ok = not apply
            status = "dry_run_unavailable" if not apply else "unavailable"
            http_status = 200 if not apply else 503
            result_detail = {
                "service": service,
                "brick": "awsvc",
                "installed": False,
                "note": "awsvc brick not installed; restart not executed",
            }

    elif action == "awcert_sync":
        awcert_mod = _try_import_brick("awcert")
        if awcert_mod is not None and hasattr(awcert_mod, "sync_ca_bundle"):
            result_detail = awcert_mod.sync_ca_bundle(dry_run=not apply)
            ok = bool(result_detail.get("ok", True))
            http_status = 200 if ok else 503
        else:
            ok = not apply
            status = "dry_run_unavailable" if not apply else "unavailable"
            http_status = 200 if not apply else 503
            result_detail = {
                "brick": "awcert",
                "installed": False,
                "note": "awcert brick not installed; CA bundle sync not executed",
            }

    elif action == "awpatch_apply":
        driver = str(req.get("patch_driver") or "config-dropin").strip()
        spec = req.get("patch_spec") if isinstance(req.get("patch_spec"), dict) else {}
        awpatch_drivers = _try_import_brick("awpatch.drivers")
        if awpatch_drivers is not None and hasattr(awpatch_drivers, "plan_change"):
            if not apply:
                result_detail = awpatch_drivers.plan_change(driver, spec)
                ok = bool(result_detail.get("ok", True))
            else:
                result_detail = awpatch_drivers.apply_change(driver, spec)
                ok = bool(result_detail.get("ok", False))
            http_status = 200 if ok else 503
        else:
            ok = not apply
            status = "dry_run_unavailable" if not apply else "unavailable"
            http_status = 200 if not apply else 503
            result_detail = {
                "brick": "awpatch",
                "driver": driver,
                "installed": False,
                "note": "awpatch.drivers not installed; patch not executed",
            }

    else:  # action == "auto"
        triage = run_sre_triage(
            req,
            aitherzero_root=aitherzero_root,
            runner=runner,
            disk_usage_fn=disk_usage_fn,
            bridge_path=bridge_path,
        )
        result_detail = {
            "triage_status": triage["status"],
            "finding_count": triage["finding_count"],
            "findings": triage["findings"],
            "recommended_playbooks": triage["recommended_playbooks"],
        }
        status = "dry_run" if not apply else "checked"
        ok = triage["status"] != "critical"
        http_status = 200 if ok else 503

    receipt = _emit_local_receipt(
        {
            "kind": "sre_self_heal",
            "action": action,
            "target": target,
            "apply": apply,
            "status": status,
            "ok": ok,
        },
        alog,
    )
    response = {
        "ok": ok,
        "status": status,
        "http_status": http_status,
        "action": action,
        "dry_run": not apply,
        "apply": apply,
        "target": target,
        "preflight": {"ok": True, "headroom": headroom},
        "result": result_detail,
        "receipt": receipt,
        "checked_at": now_iso,
    }
    try:
        _atomic_write_json(rpath, response)
    except OSError as exc:
        log.debug("sre_ops: failed to persist self-heal receipt: %s", exc)
    return response


def build_awrise_job_command(
    *,
    every: str = "15m",
    daemon_url: str = "http://127.0.0.1:8362",
    bearer_file: Optional[Path] = None,
    relay_channel: str = "#decisions",
    card_after: int = 3,
    timeout_s: int = 180,
) -> list[str]:
    """Build deterministic ``awrise --executor http`` schedule registration command."""
    if not _SAFE_EVERY_RE.match(str(every)):
        raise ValueError(f"invalid schedule interval: {every!r}")
    if not _SAFE_RELAY_RE.match(str(relay_channel)):
        raise ValueError(f"invalid relay channel: {relay_channel!r}")
    token_path = bearer_file or (_aither_dir() / "harness_token")
    awrise_bin = shutil.which("awrise") or "awrise"
    body_json = json.dumps({"action": "auto", "apply": False}, separators=(",", ":"))
    return [
        awrise_bin,
        "add",
        "--name",
        AWRISE_JOB_NAME,
        "--every",
        str(every),
        "--executor",
        "http",
        "--run",
        f"POST {daemon_url.rstrip('/')}/ops/sre/self-heal {body_json}",
        "--bearer-file",
        str(token_path),
        "--timeout",
        str(max(10, int(timeout_s))),
        "--report-relay",
        str(relay_channel),
        "--card-after",
        str(max(1, int(card_after))),
    ]


def ensure_awrise_schedule(
    *,
    every: str = "15m",
    daemon_url: str = "http://127.0.0.1:8362",
    bearer_file: Optional[Path] = None,
    relay_channel: str = "#decisions",
    card_after: int = 3,
    dry_run: bool = False,
    run_cmd: CommandRunner = _default_run_cmd,
) -> dict[str, Any]:
    """Register or update the deterministic ``awrise --executor http`` SRE wake."""
    try:
        cmd = build_awrise_job_command(
            every=every,
            daemon_url=daemon_url,
            bearer_file=bearer_file,
            relay_channel=relay_channel,
            card_after=card_after,
        )
    except ValueError as exc:
        return {"ok": False, "http_status": 400, "job": AWRISE_JOB_NAME, "error": str(exc)}

    if dry_run:
        return {
            "ok": True,
            "http_status": 200,
            "dry_run": True,
            "job": AWRISE_JOB_NAME,
            "command": cmd,
        }

    awrise_bin = cmd[0]
    rc_ls, out_ls, _ = run_cmd([awrise_bin, "list"], 15.0)
    already_exists = (
        rc_ls == 0
        and isinstance(out_ls, str)
        and any(ln.split()[:1] == [AWRISE_JOB_NAME] for ln in out_ls.splitlines())
    )
    if already_exists:
        token_path = bearer_file or (_aither_dir() / "harness_token")
        body_json = json.dumps({"action": "auto", "apply": False}, separators=(",", ":"))
        set_cmd = [
            awrise_bin,
            "set",
            "--name",
            AWRISE_JOB_NAME,
            f"every={every}",
            "executor=http",
            f"run=POST {daemon_url.rstrip('/')}/ops/sre/self-heal {body_json}",
            f"bearer_file={token_path}",
            "timeout_s=180",
            f"report.relay={relay_channel}",
            f"report.card_after={max(1, int(card_after))}",
        ]
        rc_set, out_set, err_set = run_cmd(set_cmd, 15.0)
        if rc_set != 0:
            return {
                "ok": False,
                "http_status": 503,
                "action": "update_failed",
                "job": AWRISE_JOB_NAME,
                "returncode": rc_set,
                "command": set_cmd,
                "stdout": out_set.strip(),
                "stderr": err_set.strip(),
            }
        rc_en, out_en, err_en = run_cmd([awrise_bin, "enable", "--name", AWRISE_JOB_NAME], 15.0)
        return {
            "ok": rc_en == 0,
            "http_status": 200 if rc_en == 0 else 503,
            "action": "updated_and_enabled",
            "job": AWRISE_JOB_NAME,
            "returncode": rc_en,
            "command": set_cmd,
            "stdout": out_en.strip(),
            "stderr": err_en.strip(),
        }

    rc, out, err = run_cmd(cmd, 20.0)
    return {
        "ok": rc == 0,
        "http_status": 200 if rc == 0 else 503,
        "action": "added",
        "job": AWRISE_JOB_NAME,
        "returncode": rc,
        "command": cmd,
        "stdout": out.strip(),
        "stderr": err.strip(),
    }


def mount(
    app: Any,
    auth: Any,
    require_owner: Any,
    *,
    target_path: Optional[Path] = None,
    aitherzero_root: Optional[Path] = None,
    receipt_path: Optional[Path] = None,
    audit_log_path: Optional[Path] = None,
    run_cmd: CommandRunner = _default_run_cmd,
    disk_usage_fn: Optional[Callable[[str | Path], Any]] = None,
    bridge_path: Optional[Path] = None,
) -> None:
    """Register ``/ops/sre/*`` routes onto the local harness daemon."""
    from fastapi import Body, Depends, Query
    from fastapi.responses import JSONResponse

    @app.get("/ops/sre/status", dependencies=[Depends(auth)])
    async def sre_status() -> dict[str, Any]:
        return await asyncio.to_thread(
            collect_sre_status,
            target_path=target_path,
            aitherzero_root=aitherzero_root,
            receipt_path=receipt_path,
            runner=run_cmd,
            disk_usage_fn=disk_usage_fn,
            bridge_path=bridge_path,
        )

    @app.post("/ops/sre/triage", dependencies=[Depends(auth)])
    async def sre_triage(body: Optional[dict[str, Any]] = Body(default=None)) -> dict[str, Any]:
        return await asyncio.to_thread(
            run_sre_triage,
            body,
            aitherzero_root=aitherzero_root,
            runner=run_cmd,
            disk_usage_fn=disk_usage_fn,
            bridge_path=bridge_path,
        )

    @app.post("/ops/sre/self-heal", dependencies=[Depends(require_owner)])
    async def sre_self_heal(body: Optional[dict[str, Any]] = Body(default=None)) -> JSONResponse:
        res = await asyncio.to_thread(
            run_sre_self_heal,
            body,
            aitherzero_root=aitherzero_root,
            receipt_path=receipt_path,
            audit_log_path=audit_log_path,
            runner=run_cmd,
            disk_usage_fn=disk_usage_fn,
            bridge_path=bridge_path,
        )
        return JSONResponse(content=res, status_code=int(res.get("http_status", 200)))

    @app.get("/ops/sre/aitherzero/scripts", dependencies=[Depends(auth)])
    async def sre_aitherzero_scripts(
        category: Optional[str] = Query(default=None),
        include_playbooks: bool = Query(default=True),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            list_aitherzero_catalog,
            aitherzero_root=aitherzero_root,
            category=category,
            include_playbooks=include_playbooks,
            runner=run_cmd,
            bridge_path=bridge_path,
        )

    @app.post("/ops/sre/aitherzero/run", dependencies=[Depends(require_owner)])
    async def sre_aitherzero_run(
        body: Optional[dict[str, Any]] = Body(default=None),
    ) -> JSONResponse:
        res = await asyncio.to_thread(
            run_sre_aitherzero,
            body,
            aitherzero_root=aitherzero_root,
            audit_log_path=audit_log_path,
            runner=run_cmd,
            disk_usage_fn=disk_usage_fn,
            bridge_path=bridge_path,
        )
        return JSONResponse(content=res, status_code=int(res.get("http_status", 200)))

    @app.post("/ops/sre/ensure-schedule", dependencies=[Depends(require_owner)])
    async def sre_ensure_schedule(
        body: Optional[dict[str, Any]] = Body(default=None),
    ) -> JSONResponse:
        payload = body if isinstance(body, dict) else {}
        every = str(payload.get("every") or "15m")
        relay = str(payload.get("relay_channel") or "#decisions")
        card_after = int(payload.get("card_after", 3))
        dry_run = bool(payload.get("dry_run", False))
        res = await asyncio.to_thread(
            ensure_awrise_schedule,
            every=every,
            relay_channel=relay,
            card_after=card_after,
            dry_run=dry_run,
            run_cmd=run_cmd,
        )
        default_code = 200 if res.get("ok") else 503
        return JSONResponse(content=res, status_code=int(res.get("http_status", default_code)))
