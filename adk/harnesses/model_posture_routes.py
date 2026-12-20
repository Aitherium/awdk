"""``/model-postures`` on the harness daemon: host-side execution of ``awmodels``.

Genesis runs inside a Podman container with no systemd, no podman, and no root SSH key
to the DGX Spark. This module exposes the host checkout's ``awmodels.py`` tool
verbs on the host harness daemon (``:8362``) so Genesis can delegate live probes,
plans, and ordered posture switches across a clean security boundary without ever
copying host SSH keys or host transport credentials into a container.

Routes:
* ``GET  /model-postures/status``        -- ``awmodels.py status --json``
* ``GET  /model-postures/{posture}/plan`` -- ``awmodels.py plan <posture> --json``
* ``POST /model-postures/use``           -- ``awmodels.py use <posture> [--yes] --json``
                                            (owner principal only)

Same wheel boundary as :mod:`adk.harnesses.posture_routes`: ``awdk`` never imports
AitherOS code; it locates ``awmodels.py`` through :func:`adk.commands.fleet_host.find_tool`
and runs an explicit argv list with no shell. Posture names and skip hosts are strictly
allowlisted before any subprocess starts.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

TOOL_REL = Path("AitherOS") / "dev" / "tools" / "awmodels.py"
POSTURE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SKIP_HOSTS = frozenset({"rtx5090", "spark", "awnix0", "optiplex"})
#: Canonical hardware-adaptive postures supported by standalone `awzeal-model-posture` (awnix).
AWZEAL_MODEL_POSTURES: tuple[str, ...] = (
    "auto",
    "aithercore-3b",
    "aithercore-3b-mixed",
    "skydive-4b-omni",
    "aithercore-8b",
    "aithercore-14b-molora",
    "zeal-35b-128e-omni",
    "awzeal-35b-5070",
    "zeal-35b-engineer",
    "aitherapex-552b",
    "media-orchestrator-4b",
    "full-27b",
    "unified-192g-app",
    "mesh-only",
)
STATUS_TIMEOUT_S = 60.0
PLAN_TIMEOUT_S = 60.0
MIN_DEADLINE_S = 30.0
MAX_DEADLINE_S = 5400.0
DEFAULT_DEADLINE_S = 4500.0
BUSY_RC = 3

#: A detached daemon's console child opens a terminal tab that steals focus on Windows.
_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

_use_lock = threading.Lock()


def validate_posture_name(name: Any) -> str:
    """Normalise and validate a posture name/alias; raises ValueError on invalid input."""
    if not isinstance(name, str):
        raise ValueError(f"posture name must be a string, got {type(name).__name__}")
    cleaned = name.strip().lower()
    if not POSTURE_NAME_RE.match(cleaned):
        raise ValueError(
            f"invalid posture name {name!r}; expected lowercase letters, digits, '-' or '_'"
        )
    return cleaned


def validate_skip(skip: Any) -> List[str]:
    """Validate optional ``--skip`` host list against :data:`SKIP_HOSTS`."""
    if skip is None:
        return []
    if not isinstance(skip, (list, tuple)):
        raise ValueError(f"skip must be a list of host names, got {type(skip).__name__}")
    out: List[str] = []
    for raw in skip:
        if not isinstance(raw, str):
            raise ValueError(f"skip host must be a string, got {type(raw).__name__}")
        host = raw.strip().lower()
        if not host:
            continue
        if host not in SKIP_HOSTS:
            raise ValueError(f"unknown skip host {raw!r}; allowed: {', '.join(sorted(SKIP_HOSTS))}")
        if host not in out:
            out.append(host)
    return out


def validate_deadline(deadline_s: Any) -> float:
    """Validate ``deadline_s`` bounds; raises ValueError on bad numbers or bools."""
    if deadline_s is None:
        return DEFAULT_DEADLINE_S
    if isinstance(deadline_s, bool) or not isinstance(deadline_s, (int, float, str)):
        raise ValueError("deadline_s must be a finite number")
    if isinstance(deadline_s, str) and not deadline_s.strip():
        raise ValueError("deadline_s must be a finite number")
    try:
        val = float(deadline_s)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"deadline_s must be a number, got {deadline_s!r}") from exc
    if not math.isfinite(val) or not (MIN_DEADLINE_S <= val <= MAX_DEADLINE_S):
        raise ValueError(
            f"deadline_s must be between {MIN_DEADLINE_S:.0f} and {MAX_DEADLINE_S:.0f} seconds"
        )
    return val


def build_status_argv(tool: Path, skip: Sequence[str] = (),
                      python: Optional[str] = None) -> List[str]:
    argv = [python or sys.executable, str(tool), "status", "--json"]
    for host in validate_skip(skip):
        argv += ["--skip", host]
    return argv


def find_awzeal_posture_tool() -> Optional[Path]:
    """Locate standalone ``awzeal-model-posture`` on awnix/Linux hosts (no monorepo needed)."""
    import shutil

    for cand in (
        os.environ.get("AWZEAL_MODEL_POSTURE_BIN", "").strip(),
        str(Path.home() / ".local" / "bin" / "awzeal-model-posture"),
        shutil.which("awzeal-model-posture") or "",
    ):
        if cand:
            p = Path(cand).expanduser()
            if p.is_file() and os.access(p, os.X_OK):
                return p
    return None


def build_awzeal_status_argv(tool: Path) -> List[str]:
    return [str(tool), "auto", "--json"]


def build_awzeal_use_argv(posture: str, tool: Path, *, dry_run: bool = False) -> List[str]:
    name = validate_posture_name(posture)
    if name not in AWZEAL_MODEL_POSTURES:
        raise ValueError(
            f"unknown posture {posture!r}; expected one of: {', '.join(AWZEAL_MODEL_POSTURES)}"
        )
    if name == "auto":
        argv = [str(tool), "auto", "--apply", "--json"]
    else:
        argv = [str(tool), "set", name]
    if dry_run:
        argv.append("--dry-run")
    return argv


def build_plan_argv(posture: str, tool: Path, offline: bool = False,
                    python: Optional[str] = None) -> List[str]:
    name = validate_posture_name(posture)
    argv = [python or sys.executable, str(tool), "plan", name, "--json"]
    if offline:
        argv.append("--offline")
    return argv


def build_use_argv(
    posture: str,
    tool: Path,
    *,
    dry_run: bool = False,
    wait: bool = True,
    deadline_s: float = DEFAULT_DEADLINE_S,
    skip: Sequence[str] = (),
    python: Optional[str] = None,
) -> List[str]:
    name = validate_posture_name(posture)
    valid_skip = validate_skip(skip)
    valid_deadline = validate_deadline(deadline_s)
    argv = [python or sys.executable, str(tool), "use", name, "--json"]
    if not dry_run:
        argv.append("--yes")
        if not wait:
            argv.append("--no-wait")
        argv += ["--deadline", f"{valid_deadline:.0f}"]
        for host in valid_skip:
            argv += ["--skip", host]
    return argv


def _try_json_dict(raw: str) -> Optional[Dict[str, Any]]:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_json(stdout: str) -> Optional[Dict[str, Any]]:
    """Parse JSON stdout: the whole body, else the last JSON object block/line."""
    text = (stdout or "").strip()
    if not text:
        return None
    whole = _try_json_dict(text)
    if whole is not None:
        return whole
    idx = text.rfind("\n{")
    if idx != -1:
        block = _try_json_dict(text[idx + 1:])
        if block is not None:
            return block
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            row = _try_json_dict(line)
            if row is not None:
                return row
    return None


def find_tool() -> Optional[Path]:
    from adk.commands.fleet_host import find_tool as _find

    return _find(rel=TOOL_REL)


def _run_cli(argv: List[str], tool: Path, timeout: float,
             popen: Any = subprocess.Popen,
             cwd: Optional[Path] = None) -> tuple[int, str, str]:
    run_cwd = cwd if cwd is not None else (
        tool.parents[3] if len(tool.parents) > 3 else tool.parent
    )
    proc = popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(run_cwd),
        creationflags=_NOWIN,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return proc.returncode, stdout, stderr
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return 124, "", f"{tool.name} timed out after {timeout:.0f}s"


def _missing_tool_error() -> str:
    return (
        f"no AitherOS checkout with {TOOL_REL.as_posix()} and no standalone "
        "awzeal-model-posture binary on this host (set AITHEROS_ROOT or "
        "AWZEAL_MODEL_POSTURE_BIN)"
    )


def run_status(skip: Sequence[str] = (), tool: Optional[Path] = None,
               popen: Any = subprocess.Popen) -> Dict[str, Any]:
    """Run ``awmodels.py status --json`` (or standalone ``awzeal-model-posture auto --json``)."""
    argv_tool = tool or find_tool()
    if argv_tool is None:
        awzeal_tool = find_awzeal_posture_tool()
        if awzeal_tool is None:
            return {"ok": False, "rc": 2, "status": None, "error": _missing_tool_error()}
        argv = build_awzeal_status_argv(awzeal_tool)
        rc, stdout, stderr = _run_cli(
            argv, awzeal_tool, STATUS_TIMEOUT_S, popen=popen, cwd=awzeal_tool.parent
        )
        doc = _parse_json(stdout)
        if doc is None:
            return {
                "ok": False,
                "rc": rc,
                "backend": "awzeal-model-posture",
                "status": None,
                "error": (stderr or "").strip()[-400:]
                or "awzeal-model-posture auto --json printed no JSON",
            }
        status_doc = dict(doc)
        status_doc.setdefault("active", status_doc.get("current") or status_doc.get("posture") or "unconfigured")
        status_doc.setdefault("available_postures", list(AWZEAL_MODEL_POSTURES))
        return {"ok": True, "rc": rc, "backend": "awzeal-model-posture", "status": status_doc}
    argv_tool = Path(argv_tool)
    argv = build_status_argv(argv_tool, skip=skip)
    rc, stdout, stderr = _run_cli(argv, argv_tool, STATUS_TIMEOUT_S, popen=popen)
    doc = _parse_json(stdout)
    out: Dict[str, Any] = {"ok": doc is not None, "rc": rc, "status": doc}
    if doc is None:
        out["error"] = (stderr or "").strip()[-400:] or "awmodels.py status printed no JSON"
    return out


def run_plan(posture: str, offline: bool = False, tool: Optional[Path] = None,
             popen: Any = subprocess.Popen) -> Dict[str, Any]:
    """Run ``awmodels.py plan <posture> --json`` (or standalone ``awzeal-model-posture`` plan)."""
    argv_tool = tool or find_tool()
    if argv_tool is None:
        awzeal_tool = find_awzeal_posture_tool()
        if awzeal_tool is None:
            return {"ok": False, "rc": 2, "plan": None, "error": _missing_tool_error()}
        name = validate_posture_name(posture)
        if name not in AWZEAL_MODEL_POSTURES:
            return {
                "ok": False,
                "rc": 2,
                "backend": "awzeal-model-posture",
                "plan": None,
                "error": (
                    f"unknown posture '{name}' "
                    f"(expected: {', '.join(AWZEAL_MODEL_POSTURES)})"
                ),
            }
        argv = build_awzeal_status_argv(awzeal_tool)
        rc, stdout, stderr = _run_cli(
            argv, awzeal_tool, PLAN_TIMEOUT_S, popen=popen, cwd=awzeal_tool.parent
        )
        doc = _parse_json(stdout)
        if doc is None:
            return {
                "ok": False,
                "rc": rc,
                "backend": "awzeal-model-posture",
                "plan": None,
                "error": (stderr or "").strip()[-400:]
                or "awzeal-model-posture auto --json printed no JSON",
            }
        target_posture = str(doc.get("recommended") or name) if name == "auto" else name
        plan_doc: Dict[str, Any] = {
            "posture": target_posture,
            "requested": name,
            "recommended": doc.get("recommended"),
            "current": doc.get("current"),
            "reason": doc.get("reason"),
            "hardware": doc.get("hardware"),
            "fit": {"ok": True},
            "available_postures": list(AWZEAL_MODEL_POSTURES),
            "steps": [
                {
                    "id": "awzeal-model-posture",
                    "command": (
                        "awzeal-model-posture auto --apply"
                        if name == "auto"
                        else f"awzeal-model-posture set {name}"
                    ),
                }
            ],
        }
        return {"ok": True, "rc": rc, "backend": "awzeal-model-posture", "plan": plan_doc}
    argv_tool = Path(argv_tool)
    argv = build_plan_argv(posture, argv_tool, offline=offline)
    rc, stdout, stderr = _run_cli(argv, argv_tool, PLAN_TIMEOUT_S, popen=popen)
    doc = _parse_json(stdout)
    out: Dict[str, Any] = {"ok": doc is not None, "rc": rc, "plan": doc}
    if doc is None:
        out["error"] = (stderr or "").strip()[-400:] or "awmodels.py plan printed no JSON"
    return out


def run_use(
    posture: str,
    *,
    dry_run: bool = False,
    wait: bool = True,
    deadline_s: float = DEFAULT_DEADLINE_S,
    skip: Sequence[str] = (),
    tool: Optional[Path] = None,
    popen: Any = subprocess.Popen,
) -> Dict[str, Any]:
    """Run ``awmodels.py use <posture> [--yes] --json`` (or standalone ``awzeal-model-posture``)."""
    argv_tool = tool or find_tool()
    if argv_tool is None:
        awzeal_tool = find_awzeal_posture_tool()
        if awzeal_tool is None:
            return {
                "ok": False,
                "rc": 2,
                "posture": posture,
                "dry_run": dry_run,
                "applied": False,
                "busy": False,
                "steps": [],
                "log": [],
                "error": _missing_tool_error(),
            }
        name = validate_posture_name(posture)
        if name not in AWZEAL_MODEL_POSTURES:
            return {
                "ok": False,
                "rc": 2,
                "backend": "awzeal-model-posture",
                "posture": name,
                "dry_run": dry_run,
                "applied": False,
                "busy": False,
                "steps": [],
                "log": [],
                "error": (
                    f"unknown posture '{name}' "
                    f"(expected: {', '.join(AWZEAL_MODEL_POSTURES)})"
                ),
            }
        valid_deadline = validate_deadline(deadline_s)
        argv = build_awzeal_use_argv(name, awzeal_tool, dry_run=dry_run)
        timeout = PLAN_TIMEOUT_S if dry_run else (valid_deadline + 60.0)
        rc, stdout, stderr = _run_cli(
            argv, awzeal_tool, timeout, popen=popen, cwd=awzeal_tool.parent
        )
        doc = _parse_json(stdout) if name == "auto" else None
        log_lines = [ln.strip() for ln in (stdout + "\n" + stderr).splitlines() if ln.strip()]
        if doc is not None:
            resolved = str(doc.get("recommended") or name)
            applied = bool(doc.get("applied", rc == 0 and not dry_run))
            out_auto: Dict[str, Any] = {
                "ok": rc == 0,
                "rc": rc,
                "backend": "awzeal-model-posture",
                "posture": resolved,
                "dry_run": bool(doc.get("dry_run", dry_run)),
                "applied": applied,
                "busy": rc == BUSY_RC,
                "steps": [{"id": "awzeal-model-posture", "ok": rc == 0, "detail": doc.get("reason") or resolved}],
                "log": [str(doc.get("apply_output") or "")] if doc.get("apply_output") else log_lines,
                "active": resolved if applied else doc.get("current"),
            }
            if rc != 0:
                out_auto["error"] = (stderr or str(doc.get("apply_output") or "")).strip()[-400:] or (
                    f"awzeal-model-posture exited {rc}"
                )
            return out_auto
        applied = rc == 0 and not dry_run
        out_set: Dict[str, Any] = {
            "ok": rc == 0,
            "rc": rc,
            "backend": "awzeal-model-posture",
            "posture": name,
            "dry_run": dry_run,
            "applied": applied,
            "busy": rc == BUSY_RC,
            "steps": [
                {
                    "id": "awzeal-model-posture",
                    "ok": rc == 0,
                    "detail": (log_lines[-1] if log_lines else f"set {name}"),
                }
            ],
            "log": log_lines,
        }
        if applied:
            out_set["active"] = name
        if rc != 0:
            out_set["error"] = (stderr or stdout or "").strip()[-400:] or (
                f"awzeal-model-posture exited {rc}"
            )
        return out_set
    argv_tool = Path(argv_tool)
    valid_deadline = validate_deadline(deadline_s)
    argv = build_use_argv(
        posture,
        argv_tool,
        dry_run=dry_run,
        wait=wait,
        deadline_s=valid_deadline,
        skip=skip,
    )
    timeout = PLAN_TIMEOUT_S if dry_run else (valid_deadline + 60.0)
    rc, stdout, stderr = _run_cli(argv, argv_tool, timeout, popen=popen)
    doc = _parse_json(stdout)
    if doc is None:
        return {
            "ok": False,
            "rc": rc,
            "posture": posture,
            "dry_run": dry_run,
            "applied": False,
            "busy": rc == BUSY_RC,
            "steps": [],
            "log": [],
            "error": (stderr or "").strip()[-400:] or "awmodels.py use printed no JSON",
        }
    return {
        "ok": True,
        "rc": rc,
        "posture": str(doc.get("posture") or posture),
        "dry_run": bool(doc.get("dry_run", dry_run)),
        "applied": bool(doc.get("applied", False)),
        "busy": bool(doc.get("busy", rc == BUSY_RC)),
        "steps": list(doc.get("steps") or []),
        "log": list(doc.get("log") or []),
        **({"fit": doc["fit"]} if "fit" in doc else {}),
        **({"active": doc["active"]} if "active" in doc else {}),
    }


def mount(app: Any, auth: Any) -> None:
    """Mount ``/model-postures/*`` routes onto the harness daemon FastAPI app."""
    from fastapi import Body, Depends, HTTPException, Query

    @app.get("/model-postures/status")
    def model_postures_status(
        skip: List[str] = Query(default=[]),
        principal: Any = Depends(auth),
    ) -> Dict[str, Any]:
        del principal  # auth already verified bearer + path scope
        try:
            valid_skip = validate_skip(skip)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        res = run_status(skip=valid_skip)
        if not res.get("ok"):
            raise HTTPException(status_code=503, detail=res.get("error") or "status probe failed")
        return res

    @app.get("/model-postures/{posture}/plan")
    def model_postures_plan(
        posture: str,
        offline: bool = False,
        principal: Any = Depends(auth),
    ) -> Dict[str, Any]:
        del principal
        try:
            name = validate_posture_name(posture)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        res = run_plan(name, offline=offline)
        if not res.get("ok"):
            err = str(res.get("error") or "plan failed")
            if "unknown posture" in err.lower():
                raise HTTPException(status_code=404, detail=err)
            raise HTTPException(status_code=503, detail=err)
        return res

    @app.post("/model-postures/use")
    def model_postures_use(
        body: Dict[str, Any] = Body(...),
        principal: Any = Depends(auth),
    ) -> Dict[str, Any]:
        if getattr(principal, "plan", "") != "owner":
            raise HTTPException(
                status_code=403,
                detail="model posture switches require the owner principal",
            )
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="request body must be an object")
        try:
            raw_posture = body.get("posture")
            name = validate_posture_name(raw_posture if raw_posture is not None else "")
            valid_skip = validate_skip(body.get("skip"))
            valid_deadline = validate_deadline(body.get("deadline_s"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        raw_dry_run = body.get("dry_run", False)
        if raw_dry_run is not None and not isinstance(raw_dry_run, bool):
            raise HTTPException(status_code=400, detail="dry_run must be a boolean")
        raw_wait = body.get("wait", True)
        if raw_wait is not None and not isinstance(raw_wait, bool):
            raise HTTPException(status_code=400, detail="wait must be a boolean")
        dry_run = bool(raw_dry_run) if raw_dry_run is not None else False
        wait = bool(raw_wait) if raw_wait is not None else True
        if dry_run:
            res = run_use(
                name,
                dry_run=True,
                wait=False,
                deadline_s=valid_deadline,
                skip=valid_skip,
            )
            if not res.get("ok"):
                err = str(res.get("error") or "dry-run failed")
                if "unknown posture" in err.lower():
                    raise HTTPException(status_code=404, detail=err)
                raise HTTPException(status_code=503, detail=err)
            return res
        if not _use_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="a model posture switch is already running")
        try:
            res = run_use(
                name,
                dry_run=False,
                wait=wait,
                deadline_s=valid_deadline,
                skip=valid_skip,
            )
        finally:
            _use_lock.release()
        if not res.get("ok"):
            err = str(res.get("error") or "posture switch failed")
            if "unknown posture" in err.lower():
                raise HTTPException(status_code=404, detail=err)
            raise HTTPException(status_code=503, detail=err)
        return res
