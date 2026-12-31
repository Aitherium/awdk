"""Autonomous AitherDesk Additive Mirror Sync Ops Lane (Plane-3 Ops).

Deterministic, zero-LLM loopback HTTP endpoint on ``adk.harnesses.daemon``
(``127.0.0.1:8362``) so ``awrise --executor http`` keeps the local desk
mirror synchronized from ``aitheros-ui/apps/desk`` every 15 minutes.

Design guarantees:
* **Strictly additive-and-update-only:** NEVER deletes untracked or runtime
  artifacts in the desk target directory (``characters/``, ``_staging-shorts/``,
  ``desk-start.cmd``, ``.git/``, ``node_modules/``, ``*.vrm``, ``*.glb``,
  ``*.log``, etc.).
* **SHA-256 content comparison + atomic ``os.replace``:** only writes files
  that are missing or differ by SHA-256 digest, preserving exact bytes.
* **Read-only legacy telemetry:** optionally reports ``/opt/aitheros/awdesk``
  and ``aither-awdesk.service`` status, NEVER restarting or mutating either.
* **Fail-closed observability:** returns HTTP 503 if the source or target
  directory is missing or any file write fails (triggers ``awrise --card-after 3``).

Routes mounted onto ``adk.harnesses.daemon`` (``127.0.0.1:8362``):
* ``GET  /ops/awdesk/status``          (authenticated)
* ``POST /ops/awdesk/sync``            (owner-only, fail-closed 200/503)
* ``POST /ops/awdesk/ensure-schedule`` (owner-only)
"""

from __future__ import annotations

__all__ = [
    "AWRISE_JOB_NAME",
    "EXCLUDED_DIRS",
    "EXCLUDED_FILES",
    "EXCLUDED_SUFFIXES",
    "receipt_path_default",
    "resolve_source_dir",
    "resolve_target_dir",
    "collect_status",
    "run_awdesk_sync",
    "build_awrise_job_command",
    "ensure_awrise_schedule",
    "mount",
]

import asyncio
import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("adk.harnesses.awdesk_sync_ops")

AWRISE_JOB_NAME = "awdesk-auto-sync"
DEFAULT_SOURCE_DIR = (
    Path(os.environ.get("AITHER_UI_REPO_DIR", "/var/lib/aither/aitheros-ui")).expanduser()
    / "apps"
    / "desk"
)
DEFAULT_TARGET_DIR = Path(
    os.environ.get("AITHER_DESK_DIR", str(Path.home() / ".aither" / "desk"))
).expanduser()
DEFAULT_OPT_AWDESK_DIR = Path("/opt/aitheros/awdesk")

EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        "dist",
        "release",
        ".worktrees",
        "__pycache__",
        ".ruff_cache",
        "_staging-shorts",
        "characters",
        "fairy-click-swarm",
        "dist.abandoned-src-build",
        ".orphaned-session-work-2026-08-24",
    }
)

EXCLUDED_FILES: frozenset[str] = frozenset(
    {
        ".active-character",
        ".recent-characters",
        "desk-start.cmd",
    }
)

EXCLUDED_SUFFIXES: tuple[str, ...] = (".log", ".vrm", ".glb", ".pyc")

_SYNC_LOCK = threading.Lock()


def _aither_dir() -> Path:
    return Path.home() / ".aither"


def receipt_path_default() -> Path:
    override = (os.environ.get("AITHER_AWDESK_SYNC_RECEIPT") or "").strip()
    if override:
        return Path(override).expanduser()
    return _aither_dir() / "awdesk_sync_receipt.json"


FALLBACK_SOURCE_DIRS: tuple[Path, ...] = (
    Path("/var/lib/aither/aitheros-ui/apps/desk"),
    Path("/var/mnt/d/aitheros-ui/apps/desk"),
    Path("/mnt/d/aitheros-ui/apps/desk"),
)


def resolve_source_dir(explicit: Optional[Path] = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    env_dir = (os.environ.get("AITHER_AWDESK_SOURCE_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    ui_repo = (os.environ.get("AITHER_UI_REPO_DIR") or "").strip()
    if ui_repo:
        return Path(ui_repo).expanduser() / "apps" / "desk"
    for cand in FALLBACK_SOURCE_DIRS:
        if cand.is_dir():
            return cand
    return DEFAULT_SOURCE_DIR


def resolve_target_dir(explicit: Optional[Path] = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    env_dir = (os.environ.get("AITHER_AWDESK_TARGET_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    return DEFAULT_TARGET_DIR


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_bytes(dst: Path, data: bytes) -> None:
    if dst.is_symlink():
        raise OSError(f"symlink_traversal_refused:{dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dst)


def _target_path_escapes_root(dst_root: Path, dst_root_resolved: Path, rel_posix: str) -> Optional[str]:
    """Fail-closed symlink & containment check on target path and all intermediate ancestors."""
    cur = dst_root
    for part in Path(rel_posix).parts:
        cur = cur / part
        if cur.is_symlink():
            return f"symlink_traversal_refused:{cur}"
    try:
        parent_resolved = (dst_root / rel_posix).parent.resolve()
        if not parent_resolved.is_relative_to(dst_root_resolved):
            return f"path_escape_refused:{parent_resolved}"
    except OSError as exc:
        return f"target_resolve_error:{exc}"
    return None


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError):
        return {}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_excluded_rel(rel_parts: tuple[str, ...], filename: str) -> bool:
    if any(part in EXCLUDED_DIRS for part in rel_parts[:-1]):
        return True
    if filename in EXCLUDED_FILES:
        return True
    low = filename.lower()
    return any(low.endswith(sfx) for sfx in EXCLUDED_SUFFIXES)


def _walk_sync_sources(source_dir: Path) -> list[tuple[str, Path]]:
    """Collect eligible relative file paths under ``source_dir`` deterministically."""
    items: list[tuple[str, Path]] = []
    for root, dirs, files in os.walk(source_dir, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS)
        root_path = Path(root)
        for fname in sorted(files):
            fpath = root_path / fname
            if fpath.is_symlink():
                continue
            rel = fpath.relative_to(source_dir)
            if _is_excluded_rel(rel.parts, fname):
                continue
            items.append((rel.as_posix(), fpath))
    return items


def _read_only_opt_telemetry(opt_dir: Path = DEFAULT_OPT_AWDESK_DIR) -> dict[str, Any]:
    """Read-only status for legacy ``/opt/aitheros/awdesk`` and ``aither-awdesk.service``."""
    info: dict[str, Any] = {
        "opt_dir": str(opt_dir),
        "opt_exists": False,
        "opt_head": None,
        "service": "aither-awdesk.service",
        "service_state": "unknown",
    }
    try:
        info["opt_exists"] = opt_dir.is_dir()
        if info["opt_exists"] and (opt_dir / ".git").exists():
            proc = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(opt_dir), "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0:
                info["opt_head"] = proc.stdout.strip() or None
    except Exception:  # noqa: BLE001 - optional read-only telemetry
        pass

    try:
        proc = subprocess.run(
            ["systemctl", "is-active", "aither-awdesk.service"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        state = (proc.stdout or proc.stderr or "").strip()
        if state:
            info["service_state"] = state
    except Exception:  # noqa: BLE001 - optional read-only telemetry
        pass
    return info


def run_awdesk_sync(
    *,
    source_dir: Optional[Path] = None,
    target_dir: Optional[Path] = None,
    receipt_path: Optional[Path] = None,
    dry_run: bool = False,
    opt_dir: Path = DEFAULT_OPT_AWDESK_DIR,
) -> dict[str, Any]:
    """Run one additive SHA-256 sync from ``aitheros-ui/apps/desk`` to the target desk dir."""
    src = resolve_source_dir(source_dir)
    dst = resolve_target_dir(target_dir)
    rpath = receipt_path or receipt_path_default()
    now_iso = datetime.now(timezone.utc).isoformat()

    if not _SYNC_LOCK.acquire(blocking=False):
        return {
            "ok": True,
            "action": "busy",
            "http_status": 200,
            "checked_at": now_iso,
            "source_dir": str(src),
            "target_dir": str(dst),
        }

    try:
        if not src.is_dir():
            receipt = {
                "ok": False,
                "action": "error",
                "http_status": 503,
                "checked_at": now_iso,
                "source_dir": str(src),
                "target_dir": str(dst),
                "error": f"source_dir_missing:{src}",
            }
            if not dry_run:
                _atomic_write_json(rpath, receipt)
            return receipt

        if not dst.is_dir():
            receipt = {
                "ok": False,
                "action": "error",
                "http_status": 503,
                "checked_at": now_iso,
                "source_dir": str(src),
                "target_dir": str(dst),
                "error": f"target_dir_missing:{dst}",
            }
            if not dry_run:
                _atomic_write_json(rpath, receipt)
            return receipt

        candidates = _walk_sync_sources(src)
        dst_resolved = dst.resolve()
        added: list[str] = []
        updated: list[str] = []
        unchanged_count = 0
        failed: dict[str, str] = {}

        for rel_posix, src_file in candidates:
            dst_file = dst / rel_posix
            # Also honor excluded dir/file rules if a target path collides with an excluded artifact.
            rel_parts = Path(rel_posix).parts
            if _is_excluded_rel(rel_parts, src_file.name):
                continue

            traversal_err = _target_path_escapes_root(dst, dst_resolved, rel_posix)
            if traversal_err:
                failed[rel_posix] = traversal_err
                continue

            try:
                src_bytes = src_file.read_bytes()
            except OSError as exc:
                failed[rel_posix] = f"read_error:{exc}"
                continue

            src_sha = _sha256_bytes(src_bytes)
            existed = dst_file.exists()
            if existed:
                try:
                    dst_bytes = dst_file.read_bytes()
                    if _sha256_bytes(dst_bytes) == src_sha:
                        unchanged_count += 1
                        continue
                except OSError as exc:
                    failed[rel_posix] = f"target_read_error:{exc}"
                    continue

            if not dry_run:
                try:
                    _atomic_write_bytes(dst_file, src_bytes)
                except OSError as exc:
                    failed[rel_posix] = f"write_error:{exc}"
                    continue

            if existed:
                updated.append(rel_posix)
            else:
                added.append(rel_posix)

        ok = len(failed) == 0
        changed_total = len(added) + len(updated)
        if not ok:
            action = "partial_failure"
        elif dry_run:
            action = "dry_run"
        elif changed_total > 0:
            action = "synced"
        else:
            action = "up_to_date"

        receipt = {
            "ok": ok,
            "action": action,
            "http_status": 200 if ok else 503,
            "checked_at": now_iso,
            "dry_run": dry_run,
            "source_dir": str(src),
            "target_dir": str(dst),
            "counts": {
                "scanned": len(candidates),
                "added": len(added),
                "updated": len(updated),
                "unchanged": unchanged_count,
                "failed": len(failed),
            },
            "added_files": added[:200],
            "updated_files": updated[:200],
            "failed_files": failed,
            "legacy_telemetry": _read_only_opt_telemetry(opt_dir),
        }
        if not ok:
            receipt["error"] = f"awdesk_sync_write_failures:{len(failed)}"
        if not dry_run:
            _atomic_write_json(rpath, receipt)
        return receipt
    except Exception as exc:  # noqa: BLE001 - fail closed with HTTP 503
        log.exception("awdesk_sync_ops: sync failed")
        receipt = {
            "ok": False,
            "action": "error",
            "http_status": 503,
            "checked_at": now_iso,
            "source_dir": str(src),
            "target_dir": str(dst),
            "error": f"{type(exc).__name__}: {exc}",
        }
        if not dry_run:
            try:
                _atomic_write_json(rpath, receipt)
            except OSError:
                pass
        return receipt
    finally:
        _SYNC_LOCK.release()


def collect_status(
    *,
    source_dir: Optional[Path] = None,
    target_dir: Optional[Path] = None,
    receipt_path: Optional[Path] = None,
    opt_dir: Path = DEFAULT_OPT_AWDESK_DIR,
) -> dict[str, Any]:
    src = resolve_source_dir(source_dir)
    dst = resolve_target_dir(target_dir)
    rpath = receipt_path or receipt_path_default()
    return {
        "ok": src.is_dir() and dst.is_dir(),
        "job_name": AWRISE_JOB_NAME,
        "source_dir": str(src),
        "source_exists": src.is_dir(),
        "target_dir": str(dst),
        "target_exists": dst.is_dir(),
        "excluded_dirs": sorted(EXCLUDED_DIRS),
        "excluded_files": sorted(EXCLUDED_FILES),
        "excluded_suffixes": list(EXCLUDED_SUFFIXES),
        "last_receipt": _read_json(rpath) or None,
        "legacy_telemetry": _read_only_opt_telemetry(opt_dir),
    }


def build_awrise_job_command(
    *,
    every: str = "15m",
    daemon_url: str = "http://127.0.0.1:8362",
    bearer_file: Optional[Path] = None,
    relay_channel: str = "#decisions",
    card_after: int = 3,
    timeout_s: int = 180,
) -> list[str]:
    token_path = bearer_file or (_aither_dir() / "harness_token")
    awrise_bin = shutil.which("awrise") or "awrise"
    return [
        awrise_bin,
        "add",
        "--name",
        AWRISE_JOB_NAME,
        "--every",
        every,
        "--executor",
        "http",
        "--run",
        f"POST {daemon_url.rstrip('/')}/ops/awdesk/sync {{}}",
        "--bearer-file",
        str(token_path),
        "--timeout",
        str(timeout_s),
        "--report-relay",
        relay_channel,
        "--card-after",
        str(card_after),
    ]


def _default_run_cmd(argv: list[str], timeout_s: int = 20) -> tuple[int, str, str]:
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, check=False)
    return proc.returncode, proc.stdout, proc.stderr


def ensure_awrise_schedule(
    *,
    every: str = "15m",
    daemon_url: str = "http://127.0.0.1:8362",
    bearer_file: Optional[Path] = None,
    dry_run: bool = False,
    run_cmd: Callable[..., tuple[int, str, str]] = _default_run_cmd,
) -> dict[str, Any]:
    cmd = build_awrise_job_command(
        every=every,
        daemon_url=daemon_url,
        bearer_file=bearer_file,
    )
    if dry_run:
        return {"ok": True, "dry_run": True, "job": AWRISE_JOB_NAME, "command": cmd}

    awrise_bin = cmd[0]
    rc_ls, out_ls, _ = run_cmd([awrise_bin, "list"], 15)
    already_exists = (
        rc_ls == 0
        and isinstance(out_ls, str)
        and any(ln.split()[:1] == [AWRISE_JOB_NAME] for ln in out_ls.splitlines())
    )
    if already_exists:
        token_path = bearer_file or (_aither_dir() / "harness_token")
        set_cmd = [
            awrise_bin,
            "set",
            "--name",
            AWRISE_JOB_NAME,
            f"every={every}",
            "executor=http",
            f"run=POST {daemon_url.rstrip('/')}/ops/awdesk/sync {{}}",
            f"bearer_file={token_path}",
            "timeout_s=180",
            "report.relay=#decisions",
            "report.card_after=3",
        ]
        rc_set, out_set, err_set = run_cmd(set_cmd, 15)
        if rc_set != 0:
            return {
                "ok": False,
                "action": "update_failed",
                "job": AWRISE_JOB_NAME,
                "returncode": rc_set,
                "command": set_cmd,
                "stdout": out_set.strip(),
                "stderr": err_set.strip(),
            }
        run_cmd([awrise_bin, "reset-failures", "--name", AWRISE_JOB_NAME, "--reason", "migrated to http"], 15)
        rc_en, out_en, err_en = run_cmd([awrise_bin, "enable", "--name", AWRISE_JOB_NAME], 15)
        return {
            "ok": rc_en == 0,
            "action": "migrated_and_enabled",
            "job": AWRISE_JOB_NAME,
            "returncode": rc_en,
            "command": set_cmd,
            "stdout": out_en.strip(),
            "stderr": err_en.strip(),
        }

    rc, out, err = run_cmd(cmd, 20)
    return {
        "ok": rc == 0,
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
    source_dir: Optional[Path] = None,
    target_dir: Optional[Path] = None,
    receipt_path: Optional[Path] = None,
    opt_dir: Path = DEFAULT_OPT_AWDESK_DIR,
    run_cmd: Callable[..., tuple[int, str, str]] = _default_run_cmd,
) -> None:
    """Register ``/ops/awdesk/{status,sync,ensure-schedule}`` onto the daemon."""
    from fastapi import Body, Depends
    from fastapi.responses import JSONResponse

    @app.get("/ops/awdesk/status", dependencies=[Depends(auth)])
    async def awdesk_status() -> dict[str, Any]:
        return await asyncio.to_thread(
            collect_status,
            source_dir=source_dir,
            target_dir=target_dir,
            receipt_path=receipt_path,
            opt_dir=opt_dir,
        )

    @app.post("/ops/awdesk/sync", dependencies=[Depends(require_owner)])
    async def awdesk_sync(body: Optional[dict[str, Any]] = Body(default=None)) -> JSONResponse:
        payload = body if isinstance(body, dict) else {}
        dry_run = bool(payload.get("dry_run", False))
        explicit_src = Path(payload["source_dir"]) if payload.get("source_dir") else source_dir
        explicit_dst = Path(payload["target_dir"]) if payload.get("target_dir") else target_dir
        res = await asyncio.to_thread(
            run_awdesk_sync,
            source_dir=explicit_src,
            target_dir=explicit_dst,
            receipt_path=receipt_path,
            dry_run=dry_run,
            opt_dir=opt_dir,
        )
        return JSONResponse(content=res, status_code=int(res.get("http_status", 200)))

    @app.post("/ops/awdesk/ensure-schedule", dependencies=[Depends(require_owner)])
    async def awdesk_ensure_schedule(body: Optional[dict[str, Any]] = Body(default=None)) -> JSONResponse:
        payload = body if isinstance(body, dict) else {}
        every = str(payload.get("every") or "15m")
        dry_run = bool(payload.get("dry_run", False))
        res = await asyncio.to_thread(
            ensure_awrise_schedule,
            every=every,
            dry_run=dry_run,
            run_cmd=run_cmd,
        )
        return JSONResponse(content=res, status_code=200 if res.get("ok") else 503)
