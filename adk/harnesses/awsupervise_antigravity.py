"""awsupervise_antigravity -- external stall & silent-task watchdog for Antigravity.

WHY THIS EXISTS
---------------
``awsupervise`` already catches Claude Code tabs (``~/.claude/projects``) and adk
daemon sessions (``--awdk-sessions``). Antigravity sessions run in their own process
tree (recording presence in ``~/.aither/antigravity_sessions/<id>.json``, transcripts
in ``<artifactDir>/.system_generated/logs/transcript.jsonl``, and background command
logs in ``<artifactDir>/.system_generated/tasks/*.log``).

When a background ``run_command`` (e.g. a wedged ``podman build`` or ``npm install``)
hangs silently with zero new output for hours, Antigravity's one-shot timeout fires
once and the session can stay parked indefinitely. This module folds Antigravity
sessions into the SAME ``awsupervise`` records and ladder, and adds detector ``h``
(``silent_task``):

- Detects background task logs (``.system_generated/tasks/*.log``) whose mtime has
  not advanced for ``silent_task_minutes`` (default 10m) while a matching child
  process is still running, OR a live ``status == "busy"`` session whose transcript
  has gone silent for ``silent_task_minutes``.
- L1 writes a PEER-authority stall diagnosis (naming the task log, silence duration,
  and tail lines) into ``~/.aither/steer/<sid>/``.
- When ``silent_task_nudge`` is enabled (and not ``--dry-run``), terminates ONLY the
  verified wedged child process (never the Antigravity server PID), which immediately
  triggers Antigravity's reactive task-exit wakeup so the agent recovers automatically.

CLI
---
    python adk/harnesses/awsupervise.py --antigravity --once
    python adk/harnesses/awsupervise.py --antigravity --dry-run
    python adk/harnesses/awsupervise.py --antigravity --awdk-sessions --watch --interval 60
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional


def _load_by_path(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_sup():
    here = Path(__file__).resolve().parent
    try:
        from adk.harnesses import awsupervise as candidate
    except ImportError:
        candidate = None
    if candidate is not None:
        found = Path(getattr(candidate, "__file__", "") or "").resolve().parent
        if found == here:
            return candidate
    return _load_by_path("_awsupervise_sibling", here / "awsupervise.py")


sup = _load_sup()

_TOOL_NAME_RE = re.compile(r"\b(run_command|edit_file|write_file|read_file|manage_task|invoke_subagent)\b")
_AG_PROGRESS_RE = re.compile(
    r"(Made \d+ replacement|Created file\.|all passed|ALL_[A-Z0-9_]*PASSED|Command exited with code 0|Deployed .* triggers)",
    re.I,
)
_ERROR_LINE_RE = re.compile(r"(Command exited with code [1-9]|Traceback \(most recent|Error:|ERROR:)", re.I)


# --------------------------------------------------------------------------- paths


def antigravity_session_dirs(extra_dir: Optional[Path] = None) -> list[Path]:
    """Candidate directories holding ``<conversationId>.json`` presence files."""
    if extra_dir is not None:
        return [Path(extra_dir)]
    out: list[Path] = []
    env = os.environ.get("AITHER_ANTIGRAVITY_SESSIONS_DIR", "").strip()
    if env:
        out.append(Path(env))
    out.append(Path.home() / ".aither" / "antigravity_sessions")
    for users_root in (Path("/mnt/c/Users"), Path("/var/mnt/c/Users")):
        if users_root.is_dir():
            try:
                for child in users_root.iterdir():
                    cand = child / ".aither" / "antigravity_sessions"
                    if cand.is_dir():
                        out.append(cand)
            except OSError:
                pass
    dedup: list[Path] = []
    seen: set[str] = set()
    for p in out:
        key = str(p)
        if key not in seen:
            seen.add(key)
            dedup.append(p)
    return dedup


# --------------------------------------------------------------------------- process lookup (Linux /proc)


def _find_pids_holding_path(target_path: Path, *, exclude_pids: Optional[set[int]] = None) -> list[int]:
    """Return live PIDs on Linux that currently have ``target_path`` open (via /proc/*/fd)."""
    proc = Path("/proc")
    if not proc.is_dir():
        return []
    exclude = set(exclude_pids or ())
    exclude.add(os.getpid())
    try:
        want = str(target_path.resolve())
    except OSError:
        want = str(target_path)
    hits: list[int] = []
    try:
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid in exclude:
                continue
            fd_dir = entry / "fd"
            try:
                for fd in fd_dir.iterdir():
                    try:
                        link = os.readlink(fd)
                    except OSError:
                        continue
                    if link == want or link == str(target_path):
                        hits.append(pid)
                        break
            except OSError:
                continue
    except OSError:
        return []
    return sorted(set(hits))


def _tail_lines(path: Path, max_lines: int = 5, max_bytes: int = 8192) -> list[str]:
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read().decode("utf-8", errors="replace")
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        return [sup.clip(sup.redact(ln), 180) for ln in lines[-max_lines:]]
    except OSError:
        return []


def _parse_iso_ts(raw: Any) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw or "").strip()
    if not text:
        return 0.0
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


# --------------------------------------------------------------------------- reader


def load_antigravity_sessions(cfg: dict, now: float,
                              extra_dir: Optional[Path] = None) -> list[dict]:
    """Load deduplicated Antigravity session records, newest ``updatedTs`` wins."""
    by_sid: dict[str, dict] = {}
    horizon_s = float(cfg.get("horizon_hours", 12)) * 3600.0
    for sdir in antigravity_session_dirs(extra_dir):
        if not sdir.is_dir():
            continue
        try:
            files = list(sdir.glob("*.json"))
        except OSError:
            continue
        for fp in files:
            try:
                raw = json.loads(fp.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
            sid = str(raw.get("sessionId") or raw.get("id") or fp.stem).strip()
            if not sid or not sup.SESSION_RE.match(sid):
                continue
            updated = float(raw.get("updatedTs") or 0.0) or _parse_iso_ts(raw.get("updatedAt"))
            if not updated:
                try:
                    updated = fp.stat().st_mtime
                except OSError:
                    updated = 0.0
            if now - updated > horizon_s:
                continue
            raw["_updated_ts"] = updated
            raw["_source_file"] = str(fp)
            prev = by_sid.get(sid)
            if prev is None or updated > float(prev.get("_updated_ts", 0.0)):
                by_sid[sid] = raw
    return list(by_sid.values())


def fold_antigravity_agent(rec: dict, cfg: dict, now: float) -> sup.Agent:
    """Fold one Antigravity session record + transcript into ``sup.Agent``."""
    sid = str(rec.get("sessionId") or rec.get("id") or "")
    tx_raw = str(rec.get("transcriptPath") or "").strip()
    art_raw = str(rec.get("artifactDirectoryPath") or "").strip()
    tx_path = Path(tx_raw) if tx_raw else (Path(art_raw) / ".system_generated" / "logs" / "transcript.jsonl" if art_raw else Path(""))
    # Prefer compact transcript.jsonl when transcript_full.jsonl is huge
    if tx_path.name == "transcript_full.jsonl" and tx_path.with_name("transcript.jsonl").is_file():
        tx_path = tx_path.with_name("transcript.jsonl")

    started = _parse_iso_ts(rec.get("startedAt"))
    last_write = float(rec.get("_updated_ts") or 0.0)
    if tx_path.is_file():
        try:
            st = tx_path.stat()
            last_write = max(last_write, st.st_mtime)
        except OSError:
            pass

    status = str(rec.get("status") or "").lower()
    finished = "" if status in ("busy", "running", "working", "waiting_approval") else (status or "idle")
    agent = sup.Agent(
        key=f"ag:{sid}",
        session_id=sid,
        agent_id="",
        kind="main",
        agent_type="antigravity",
        description=str(rec.get("title") or "")[:120],
        cwd=str(rec.get("cwd") or ""),
        model=str(rec.get("modelName") or ""),
        path=tx_path,
        started=started,
        last_write=last_write,
        finished=finished,
    )

    if not tx_path.is_file():
        return agent

    tail_bytes = int(cfg.get("tail_bytes", 3 * 1024 * 1024))
    max_line = int(cfg.get("max_line_bytes", 2 * 1024 * 1024))
    try:
        size = tx_path.stat().st_size
        with open(tx_path, "rb") as fh:
            if size > tail_bytes:
                fh.seek(size - tail_bytes)
                fh.readline()
            lines = fh.read().splitlines()
    except OSError:
        return agent

    turn_idx = 0
    for raw_line in lines:
        if len(raw_line) > max_line:
            continue
        try:
            row = json.loads(raw_line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        ts = _parse_iso_ts(row.get("created_at") or row.get("timestamp")) or last_write
        if not agent.started or (ts and ts < agent.started):
            agent.started = ts
        if ts > agent.last_write:
            agent.last_write = ts
        source = str(row.get("source") or "")
        content = str(row.get("content") or "")
        step_idx = row.get("step_index")
        if source == "MODEL":
            turn_idx += 1
            agent.turns.append(sup.Turn(
                mid=f"ag-{step_idx or turn_idx}",
                ts=ts,
                seq=turn_idx,
                stop="end_turn" if row.get("status") == "DONE" else "tool_use",
                text=bool(content.strip()),
            ))
            if _AG_PROGRESS_RE.search(content):
                agent.progress.append((turn_idx, "edit", "antigravity progress", ts))
            m = _TOOL_NAME_RE.search(content)
            if m:
                tname = m.group(1)
                cid = f"ag-call-{step_idx or turn_idx}"
                agent.calls.append(sup.Call(id=cid, name=tname, input={"snippet": content[:160]},
                                            ts=ts, seq=turn_idx))
                if tname in ("edit_file", "write_file"):
                    agent.progress.append((turn_idx, "edit", f"antigravity {tname}", ts))
                if _ERROR_LINE_RE.search(content):
                    err_line = next((ln.strip() for ln in content.splitlines()
                                     if _ERROR_LINE_RE.search(ln)), content[:180])
                    agent.results[cid] = sup.Result(call_id=cid, is_error=True,
                                                    text=err_line[:300], tur=None,
                                                    ts=ts, seq=turn_idx)
    return agent


# --------------------------------------------------------------------------- detector h: silent_task


def detect_silent_tasks(
    records: list[dict],
    agents_by_sid: dict[str, sup.Agent],
    cfg: dict,
    now: float,
    *,
    pid_finder: Optional[Callable[[Path, set[int]], list[int]]] = None,
) -> list[dict]:
    """Detector h (``silent_task``): find background tasks or busy sessions gone silent.

    Returns a list of dicts: ``{"finding": sup.Finding, "pids": [int], "task_log": str, "silence_s": float}``.
    """
    stall_s = max(60.0, float(cfg.get("silent_task_minutes", 10.0)) * 60.0)
    active_s = float(cfg.get("active_minutes", 45.0)) * 60.0
    find_pids = pid_finder or (lambda p, ex: _find_pids_holding_path(p, exclude_pids=ex))
    hits: list[dict] = []

    for rec in records:
        sid = str(rec.get("sessionId") or rec.get("id") or "")
        agent = agents_by_sid.get(sid)
        if agent is None:
            continue
        art_raw = str(rec.get("artifactDirectoryPath") or "").strip()
        if not art_raw and agent.path.is_file():
            # <art>/.system_generated/logs/transcript.jsonl -> <art>
            art_raw = str(agent.path.parents[2]) if len(agent.path.parents) >= 3 else ""
        session_pid = int(rec.get("pid") or 0)
        exclude = {session_pid} if session_pid > 0 else set()

        found_task_for_session = False
        if art_raw:
            tasks_dir = Path(art_raw) / ".system_generated" / "tasks"
            if tasks_dir.is_dir():
                try:
                    logs = sorted(tasks_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
                except OSError:
                    logs = []
                for log_path in logs[:12]:
                    try:
                        st = log_path.stat()
                    except OSError:
                        continue
                    silence_s = now - st.st_mtime
                    if silence_s < stall_s:
                        continue
                    # Only flag logs that still have a live process holding them open
                    pids = find_pids(log_path, exclude)
                    if not pids:
                        continue
                    found_task_for_session = True
                    tail = _tail_lines(log_path, max_lines=4)
                    waited = sup._mins(silence_s)
                    summary = (
                        f"background task {log_path.name} has had 0 bytes of output for {waited} "
                        f"while PID(s) {pids} remain alive"
                    )
                    steer = (
                        f"Your background task {log_path.name} (PID {pids}) produced no output for {waited} "
                        f"(threshold {int(stall_s // 60)}m). Last lines: "
                        + (" | ".join(tail[-2:]) if tail else "(empty log)")
                        + ". Inspect why it wedged, fix the hanging step (add timeout/cache), and retry."
                    )
                    evidence = [f"task_log={log_path}", f"pids={pids}", f"silent_for={waited}"] + tail
                    finding = sup.Finding(agent, "silent_task", summary, steer, evidence)
                    hits.append({
                        "finding": finding,
                        "pids": pids,
                        "task_log": str(log_path),
                        "silence_s": silence_s,
                    })

        # Also catch a session marked "busy" whose transcript + session file went silent
        status = str(rec.get("status") or "").lower()
        updated = float(rec.get("_updated_ts") or 0.0)
        if (not found_task_for_session) and status == "busy":
            silence_s = now - max(updated, agent.last_write)
            if stall_s <= silence_s <= active_s * 6:
                waited = sup._mins(silence_s)
                summary = f"Antigravity session marked busy with no transcript/hook activity for {waited}"
                steer = (
                    f"Session {sid[:12]} has been marked busy with zero activity for {waited}. "
                    "Check for a hung command or unanswered wait, kill/recover any stuck task, and continue."
                )
                finding = sup.Finding(agent, "silent_task", summary, steer,
                                      [f"status={status}", f"silent_for={waited}"])
                hits.append({
                    "finding": finding,
                    "pids": [],
                    "task_log": "",
                    "silence_s": silence_s,
                })
    return hits


def _terminate_pid(pid: int) -> str:
    """Best-effort SIGTERM to a wedged background child process (never PID <= 1)."""
    if pid <= 1 or pid == os.getpid():
        return "refused"
    try:
        os.kill(pid, signal.SIGTERM)
        return "sigterm_sent"
    except ProcessLookupError:
        return "already_exited"
    except PermissionError:
        return "permission_denied"
    except OSError as exc:
        return f"error:{exc}"


# --------------------------------------------------------------------------- one pass


def scan_antigravity_once(
    cfg: dict,
    now: Optional[float] = None,
    dry: bool = False,
    extra_dir: Optional[Path] = None,
    paths: Optional[sup.Paths] = None,
    runner: Optional[Callable] = None,
    pid_finder: Optional[Callable[[Path, set[int]], list[int]]] = None,
    pid_killer: Optional[Callable[[int], str]] = None,
    include_finished: bool = False,
) -> dict:
    """One watchdog pass over Antigravity sessions + silent background tasks."""
    now = time.time() if now is None else now
    paths = paths or sup.Paths.default()
    records = load_antigravity_sessions(cfg, now, extra_dir=extra_dir)
    scan = sup.Scan(sessions={}, agents=[], router={}, now=now)
    agents_by_sid: dict[str, sup.Agent] = {}
    for rec in records:
        agent = fold_antigravity_agent(rec, cfg, now)
        if agent.finished and not include_finished:
            scan.skipped["finished"] += 1
            # Still keep in map in case a background task log is actively wedged
            agents_by_sid[agent.session_id] = agent
            continue
        scan.agents.append(agent)
        agents_by_sid[agent.session_id] = agent

    findings: list[sup.Finding] = []
    for agent in scan.agents:
        findings += sup.detect(agent, cfg, now, {})

    silent_hits = detect_silent_tasks(records, agents_by_sid, cfg, now, pid_finder=pid_finder)
    for hit in silent_hits:
        findings.append(hit["finding"])

    state = sup.load_state(paths)
    if dry:
        state = copy.deepcopy(state)
    events: list[dict] = []
    sup.poll_cards(paths, state, cfg, now, events)
    planned = sup.plan(findings, state, cfg, now, events)
    actuator = sup.Actuator(paths, cfg, state, now, {}, dry=dry, runner=runner,
                            steer_where="Antigravity session/task monitor")
    actions = sup.execute(planned, state, actuator, now)

    # Active reactive wakeup: terminate verified wedged child PIDs AFTER steer note is written
    nudge_enabled = bool(cfg.get("silent_task_nudge", True))
    killer = pid_killer or _terminate_pid
    nudges: list[dict] = []
    for hit in silent_hits:
        pids = hit["pids"]
        if not pids or not nudge_enabled:
            continue
        sid = hit["finding"].agent.session_id
        for pid in pids:
            if dry:
                nudges.append({"action": "nudge_kill_child", "session": sid, "pid": pid,
                               "task_log": hit["task_log"], "dry": True, "result": "would_sigterm"})
            else:
                res = killer(pid)
                nudges.append({"action": "nudge_kill_child", "session": sid, "pid": pid,
                               "task_log": hit["task_log"], "dry": False, "result": res})

    if not dry:
        for record in events + actions + nudges:
            sup.log_event(paths, {"ts": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                                  **record})
        sup.save_state(paths, state)

    return {
        "now": now,
        "scan": scan,
        "records_count": len(records),
        "findings": findings,
        "events": events,
        "actions": actions,
        "nudges": nudges,
        "state": state,
    }


def render_antigravity(result: dict, verbose: bool = False) -> str:
    now = result["now"]
    findings = result["findings"]
    by_sid: dict[str, list[sup.Finding]] = {}
    for f in findings:
        by_sid.setdefault(f.agent.session_id, []).append(f)
    out = [
        f"awsupervise antigravity {datetime.fromtimestamp(now):%Y-%m-%d %H:%M:%S}  "
        f"sessions={result['records_count']} live={len(result['scan'].agents)} | "
        f"{len(findings)} finding(s) on {len(by_sid)} session(s)"
    ]
    for sid, fs in sorted(by_sid.items()):
        out.append(f"  [{sid[:12]} antigravity]")
        for f in fs:
            code = sup.DETECTOR_CODE.get(f.detector, "?")
            out.append(f"    {code} {f.detector:<16} {sup.redact(f.summary)}")
            if verbose:
                for ev in f.evidence[:6]:
                    out.append(f"        {sup.redact(ev)}")
    for n in result.get("nudges", []):
        out.append(f"  NUDGE {n['session'][:12]} pid={n['pid']} -> {n['result']}")
    return "\n".join(out)


def as_json_antigravity(result: dict) -> dict:
    return {
        "now": result["now"],
        "sessions_scanned": result["records_count"],
        "live_sessions": len(result["scan"].agents),
        "findings": [
            {
                "session": f.agent.session_id,
                "harness": "antigravity",
                "model": f.agent.model,
                "detector": f.detector,
                "code": sup.DETECTOR_CODE.get(f.detector, "?"),
                "summary": sup.redact(f.summary),
                "evidence": [sup.redact(e) for e in f.evidence],
            }
            for f in result["findings"]
        ],
        "actions": result["actions"],
        "nudges": result.get("nudges", []),
        "events": result["events"],
    }
