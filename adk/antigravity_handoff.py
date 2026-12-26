"""Antigravity cross-node session handoff & fleet version-skew detection.

Provides:
  * ``generate_handoff(...)`` — read-only local or SSH (``ssh -o BatchMode=yes``)
    inspection of an Antigravity brain directory (``~/.gemini/antigravity/brain/<conv_id>``
    or ``/root/.gemini/antigravity/brain/<conv_id>``), extracting ``swarm/board.jsonl``,
    ``swarm/plan.json``, ``swarm/members.json``, recent ``transcript.jsonl`` turns, and
    the artifact list into a clean, self-contained Markdown handoff brief so another
    machine or account can resume a quota-stalled session without raw ``.db`` copying.
  * ``detect_local_antigravity_version(...)`` & ``probe_mesh_antigravity_versions(...)``
    & ``evaluate_version_skew(...)`` — detects Antigravity Desktop (Electron ``app.asar``
    ``package.json``) and CLI (``agy --version``) versions locally and across reachable
    AitherMesh peers so ``adk antigravity doctor`` (``AGD008``) flags fleet skew.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,127}$")
_PEER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._:-]{0,127}$")
_SEMVER_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?)\b")

# Defense-in-depth scrubbing so handoff briefs never leak tokens/keys into Markdown.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[^\s\"'`]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{16,}"), r"\1[REDACTED]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GH_PAT]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
)

# Non-interactive infrastructure peers that never run Antigravity Desktop/CLI.
_SKIP_MESH_PEER_PREFIXES = (
    "aitheros-fleet-subnet",
    "aitheros-mesh-core",
)


def validate_conv_id(conv_id: str) -> str:
    """Validate conversation UUID or unambiguous prefix (no traversal/metachars)."""
    cleaned = (conv_id or "").strip()
    if not cleaned or not _CONV_ID_RE.match(cleaned):
        raise ValueError(
            f"Invalid conversation ID {conv_id!r}: expected 4-128 chars of [A-Za-z0-9_-]"
        )
    return cleaned


def validate_peer_name(peer: Optional[str]) -> str:
    """Validate an SSH/mesh peer name (or normalize empty/'local' -> 'local')."""
    cleaned = (peer or "").strip()
    if not cleaned or cleaned.lower() == "local":
        return "local"
    if cleaned.startswith("-") or not _PEER_NAME_RE.match(cleaned):
        raise ValueError(
            f"Invalid peer name {peer!r}: must start with alphanumeric "
            "and contain only [A-Za-z0-9@._:-]"
        )
    return cleaned


def redact_secrets(text: str) -> str:
    """Scrub common secret/token formats before emitting handoff prose."""
    if not text:
        return ""
    out = text
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _truncate(text: str, limit: int) -> str:
    s = text.strip()
    if len(s) <= limit:
        return s
    return f"{s[:limit].rstrip()}\n… [truncated, {len(s)} chars total]"


def _strip_user_request_tags(text: str) -> str:
    s = text.strip()
    s = re.sub(r"^<USER_REQUEST>\s*", "", s)
    s = re.sub(r"\s*</USER_REQUEST>$", "", s)
    return s.strip()


def _iso_mtime(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        return ""


def _resolve_brain_roots(brain_dir: Optional[Path] = None) -> list[Path]:
    if brain_dir is not None:
        return [Path(brain_dir).expanduser()]
    roots: list[Path] = []
    env_dir = os.environ.get("ANTIGRAVITY_BRAIN_DIR", "").strip()
    if env_dir:
        roots.append(Path(env_dir).expanduser())
    home_brain = Path.home() / ".gemini" / "antigravity" / "brain"
    roots.append(home_brain)
    root_brain = Path("/root/.gemini/antigravity/brain")
    if root_brain not in roots:
        roots.append(root_brain)
    # WSL fallback for Windows user profiles
    for base in (Path("/mnt/c/Users"), Path("/var/mnt/c/Users")):
        if base.is_dir():
            try:
                for udir in sorted(base.iterdir()):
                    cand = udir / ".gemini" / "antigravity" / "brain"
                    if cand.is_dir() and cand not in roots:
                        roots.append(cand)
            except OSError as exc:
                logger.debug("Skipping unreadable Windows users dir %s: %s", base, exc)
    return roots


def _resolve_conv_dir(conv_id: str, roots: list[Path]) -> tuple[Optional[Path], str, list[str]]:
    """Find exact match or unique prefix match across candidate brain roots."""
    searched: list[str] = []
    prefix_matches: list[Path] = []
    for root in roots:
        searched.append(str(root))
        if not root.is_dir():
            continue
        exact = root / conv_id
        if exact.is_dir():
            return exact, exact.name, searched
        try:
            for child in sorted(root.iterdir()):
                if child.is_dir() and child.name.startswith(conv_id):
                    prefix_matches.append(child)
        except OSError:
            continue
    if len(prefix_matches) == 1:
        return prefix_matches[0], prefix_matches[0].name, searched
    if len(prefix_matches) > 1:
        names = ", ".join(p.name for p in prefix_matches[:6])
        raise ValueError(f"Ambiguous conversation prefix {conv_id!r}; matches: {names}")
    return None, conv_id, searched


def _find_swarm_dir(conv_dir: Path) -> Optional[Path]:
    for rel in (Path(".system_generated") / "swarm", Path("swarm")):
        cand = conv_dir / rel
        if cand.is_dir():
            return cand
    return None


def _find_transcript_file(conv_dir: Path) -> Optional[Path]:
    for rel in (
        Path(".system_generated") / "logs" / "transcript.jsonl",
        Path("logs") / "transcript.jsonl",
        Path("transcript.jsonl"),
    ):
        cand = conv_dir / rel
        if cand.is_file():
            return cand
    return None


def _read_json_safe(path: Path) -> Optional[dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def _read_jsonl_safe(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        rows.append(obj)
                except ValueError:
                    continue
    except OSError:
        return []
    return rows


def _collect_artifacts(conv_dir: Path, *, max_files: int = 80) -> list[dict[str, Any]]:
    artifacts: list[dict[str, Any]] = []
    try:
        entries = sorted(conv_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for item in entries:
        if item.name == ".system_generated":
            continue
        if item.is_file() and not item.name.startswith("."):
            try:
                st = item.stat()
                artifacts.append(
                    {
                        "path": item.name,
                        "size_bytes": st.st_size,
                        "mtime": _iso_mtime(item),
                    }
                )
            except OSError:
                continue
        elif item.is_dir() and item.name in ("scratch", ".user_uploaded"):
            try:
                for sub in sorted(item.rglob("*")):
                    if sub.is_file():
                        rel = sub.relative_to(conv_dir).as_posix()
                        try:
                            st = sub.stat()
                            artifacts.append(
                                {
                                    "path": rel,
                                    "size_bytes": st.st_size,
                                    "mtime": _iso_mtime(sub),
                                }
                            )
                        except OSError:
                            continue
                        if len(artifacts) >= max_files:
                            return artifacts
            except OSError:
                continue
        if len(artifacts) >= max_files:
            break
    return artifacts


def _extract_transcript_summary(
    transcript_rows: list[dict[str, Any]], *, max_messages: int
) -> dict[str, Any]:
    initial_request = ""
    meaningful: list[dict[str, Any]] = []
    fallback: list[dict[str, Any]] = []

    for row in transcript_rows:
        content = row.get("content")
        if not isinstance(content, str) or not content.strip():
            # Also support generic message schemas: {"role": ..., "text": ...}
            alt = row.get("text") or row.get("message")
            if isinstance(alt, str) and alt.strip():
                content = alt
            else:
                continue

        source = str(row.get("source") or row.get("role") or "")
        etype = str(row.get("type") or "")
        step_index = row.get("step_index")
        created_at = str(row.get("created_at") or row.get("time") or "")
        model = str(row.get("model") or "")

        is_user = etype == "USER_INPUT" or source.upper() in ("USER_EXPLICIT", "USER")
        is_assistant = etype == "PLANNER_RESPONSE" or source.upper() in ("ASSISTANT",)

        cleaned = _strip_user_request_tags(content) if is_user else content.strip()
        if not cleaned:
            continue

        if is_user:
            role_lbl = "user"
        elif is_assistant:
            role_lbl = "assistant"
        else:
            role_lbl = source.lower() or "event"
        entry = {
            "step_index": step_index,
            "role": role_lbl,
            "type": etype,
            "model": model,
            "created_at": created_at,
            "content": cleaned,
        }

        if is_user and not initial_request:
            initial_request = cleaned

        if is_user or is_assistant:
            meaningful.append(entry)
        elif etype != "SYSTEM_MESSAGE":
            fallback.append(entry)

    selected_pool = meaningful if meaningful else fallback
    recent = selected_pool[-max_messages:] if max_messages > 0 else []
    return {
        "total_entries": len(transcript_rows),
        "meaningful_total": len(selected_pool),
        "initial_request": initial_request,
        "recent_turns": recent,
    }


def collect_local_handoff_data(
    conv_id: str,
    *,
    max_messages: int = 20,
    brain_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Read a local Antigravity conversation brain directory (read-only)."""
    cid = validate_conv_id(conv_id)
    limit = max(1, int(max_messages))
    roots = _resolve_brain_roots(brain_dir)
    conv_dir, resolved_id, searched = _resolve_conv_dir(cid, roots)
    if conv_dir is None:
        return {
            "ok": False,
            "error": f"Conversation {cid!r} not found in {', '.join(searched)}",
            "source": "local",
            "host": socket.gethostname(),
            "requested_conv_id": cid,
        }

    swarm_dir = _find_swarm_dir(conv_dir)
    swarm_meta = _read_json_safe(swarm_dir / "swarm.json") if swarm_dir else None
    swarm_plan = _read_json_safe(swarm_dir / "plan.json") if swarm_dir else None
    swarm_members = _read_json_safe(swarm_dir / "members.json") if swarm_dir else None
    board_rows = _read_jsonl_safe(swarm_dir / "board.jsonl") if swarm_dir else []
    recent_board = board_rows[-limit:] if board_rows else []
    latest_seq = int(board_rows[-1].get("seq", len(board_rows))) if board_rows else 0
    latest_agent = str(board_rows[-1].get("agent") or "") if board_rows else ""

    transcript_path = _find_transcript_file(conv_dir)
    transcript_rows = _read_jsonl_safe(transcript_path) if transcript_path else []
    transcript_summary = _extract_transcript_summary(transcript_rows, max_messages=limit)

    artifacts = _collect_artifacts(conv_dir)

    return {
        "ok": True,
        "source": "local",
        "host": socket.gethostname(),
        "conv_id": resolved_id,
        "requested_conv_id": cid,
        "brain_dir": str(conv_dir),
        "generated_at": datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "max_messages": limit,
        "swarm": {
            "present": swarm_dir is not None,
            "meta": swarm_meta or {},
            "plan": swarm_plan or {},
            "members": swarm_members or {},
            "board_total": len(board_rows),
            "board_latest_seq": latest_seq,
            "board_latest_agent": latest_agent,
            "board_messages": recent_board,
        },
        "transcript": transcript_summary,
        "artifacts": artifacts,
    }


# Self-contained read-only collector run over `ssh -o BatchMode=yes <peer> python3 - ...`.
_REMOTE_COLLECT_SCRIPT = r"""
import json, os, re, socket, sys
from datetime import datetime, timezone
from pathlib import Path

cid = sys.argv[1]
limit = max(1, int(sys.argv[2]))
brain_override = sys.argv[3] if len(sys.argv) > 3 else ""

roots = []
if brain_override:
    roots.append(Path(brain_override).expanduser())
else:
    env_dir = os.environ.get("ANTIGRAVITY_BRAIN_DIR", "").strip()
    if env_dir:
        roots.append(Path(env_dir).expanduser())
    hb = Path.home() / ".gemini" / "antigravity" / "brain"
    roots.append(hb)
    rb = Path("/root/.gemini/antigravity/brain")
    if rb not in roots:
        roots.append(rb)
    for base in (Path("/mnt/c/Users"), Path("/var/mnt/c/Users")):
        if base.is_dir():
            try:
                for u in sorted(base.iterdir()):
                    c = u / ".gemini" / "antigravity" / "brain"
                    if c.is_dir() and c not in roots:
                        roots.append(c)
            except OSError:
                continue

conv_dir = None
resolved_id = cid
searched = []
matches = []
for root in roots:
    searched.append(str(root))
    if not root.is_dir():
        continue
    exact = root / cid
    if exact.is_dir():
        conv_dir = exact
        resolved_id = exact.name
        break
    try:
        for ch in sorted(root.iterdir()):
            if ch.is_dir() and ch.name.startswith(cid):
                matches.append(ch)
    except OSError:
        continue

if conv_dir is None:
    if len(matches) == 1:
        conv_dir = matches[0]
        resolved_id = conv_dir.name
    elif len(matches) > 1:
        mnames = ", ".join(p.name for p in matches[:6])
        print(json.dumps({
            "ok": False,
            "error": "Ambiguous conversation prefix %r; matches: %s" % (cid, mnames),
            "host": socket.gethostname(),
            "requested_conv_id": cid,
        }))
        sys.exit(0)
    else:
        print(json.dumps({
            "ok": False,
            "error": "Conversation %r not found in %s" % (cid, ", ".join(searched)),
            "host": socket.gethostname(),
            "requested_conv_id": cid,
        }))
        sys.exit(0)

def rjson(p):
    if not p.is_file():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}

def rjsonl(p):
    if not p.is_file():
        return []
    out = []
    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    o = json.loads(ln)
                    if isinstance(o, dict):
                        out.append(o)
                except Exception:
                    continue
    except Exception:
        return []
    return out

def iso_mtime(p):
    try:
        dt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        return ""

swarm_dir = None
for rel in (Path(".system_generated") / "swarm", Path("swarm")):
    if (conv_dir / rel).is_dir():
        swarm_dir = conv_dir / rel
        break

board_rows = rjsonl(swarm_dir / "board.jsonl") if swarm_dir else []
recent_board = board_rows[-limit:] if board_rows else []
latest_seq = int(board_rows[-1].get("seq", len(board_rows))) if board_rows else 0
latest_agent = str(board_rows[-1].get("agent") or "") if board_rows else ""

tpath = None
t_cands = (
    Path(".system_generated") / "logs" / "transcript.jsonl",
    Path("logs") / "transcript.jsonl",
    Path("transcript.jsonl"),
)
for rel in t_cands:
    if (conv_dir / rel).is_file():
        tpath = conv_dir / rel
        break
trows = rjsonl(tpath) if tpath else []

initial_req = ""
meaningful = []
fallback = []
for row in trows:
    content = row.get("content")
    if not isinstance(content, str) or not content.strip():
        alt = row.get("text") or row.get("message")
        if isinstance(alt, str) and alt.strip():
            content = alt
        else:
            continue
    src = str(row.get("source") or row.get("role") or "")
    et = str(row.get("type") or "")
    is_u = et == "USER_INPUT" or src.upper() in ("USER_EXPLICIT", "USER")
    is_a = et == "PLANNER_RESPONSE" or src.upper() in ("ASSISTANT",)
    cleaned = content.strip()
    if is_u:
        cleaned = re.sub(r"^<USER_REQUEST>\s*", "", cleaned)
        cleaned = re.sub(r"\s*</USER_REQUEST>$", "", cleaned).strip()
    if not cleaned:
        continue
    if len(cleaned) > 4000:
        cleaned = cleaned[:4000] + "\n... [trimmed on remote, %d chars total]" % len(cleaned)
    ent = {
        "step_index": row.get("step_index"),
        "role": "user" if is_u else ("assistant" if is_a else (src.lower() or "event")),
        "type": et,
        "model": str(row.get("model") or ""),
        "created_at": str(row.get("created_at") or row.get("time") or ""),
        "content": cleaned,
    }
    if is_u and not initial_req:
        initial_req = cleaned
    if is_u or is_a:
        meaningful.append(ent)
    elif et != "SYSTEM_MESSAGE":
        fallback.append(ent)

pool = meaningful if meaningful else fallback
artifacts = []
try:
    for item in sorted(conv_dir.iterdir(), key=lambda p: p.name):
        if item.name == ".system_generated":
            continue
        if item.is_file() and not item.name.startswith("."):
            try:
                artifacts.append({
                    "path": item.name,
                    "size_bytes": item.stat().st_size,
                    "mtime": iso_mtime(item),
                })
            except OSError:
                continue
        elif item.is_dir() and item.name in ("scratch", ".user_uploaded"):
            try:
                for sub in sorted(item.rglob("*")):
                    if sub.is_file():
                        try:
                            rel_p = sub.relative_to(conv_dir).as_posix()
                            artifacts.append({
                                "path": rel_p,
                                "size_bytes": sub.stat().st_size,
                                "mtime": iso_mtime(sub),
                            })
                        except OSError:
                            continue
                        if len(artifacts) >= 80:
                            break
            except OSError:
                continue
        if len(artifacts) >= 80:
            break
except OSError:
    artifacts = []

print(json.dumps({
    "ok": True,
    "host": socket.gethostname(),
    "conv_id": resolved_id,
    "requested_conv_id": cid,
    "brain_dir": str(conv_dir),
    "generated_at": datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "max_messages": limit,
    "swarm": {
        "present": swarm_dir is not None,
        "meta": rjson(swarm_dir / "swarm.json") if swarm_dir else {},
        "plan": rjson(swarm_dir / "plan.json") if swarm_dir else {},
        "members": rjson(swarm_dir / "members.json") if swarm_dir else {},
        "board_total": len(board_rows),
        "board_latest_seq": latest_seq,
        "board_latest_agent": latest_agent,
        "board_messages": recent_board,
    },
    "transcript": {
        "total_entries": len(trows),
        "meaningful_total": len(pool),
        "initial_request": initial_req,
        "recent_turns": pool[-limit:],
    },
    "artifacts": artifacts,
}))
"""


def collect_remote_handoff_data(
    conv_id: str,
    peer: str,
    *,
    max_messages: int = 20,
    brain_dir: Optional[str] = None,
    timeout: float = 15.0,
    runner: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Read an Antigravity conversation directory on a remote mesh peer over read-only SSH."""
    cid = validate_conv_id(conv_id)
    target_peer = validate_peer_name(peer)
    if target_peer == "local":
        return collect_local_handoff_data(
            cid,
            max_messages=max_messages,
            brain_dir=Path(brain_dir) if brain_dir else None,
        )
    limit = max(1, int(max_messages))
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "--",
        target_peer,
        "python3",
        "-",
        cid,
        str(limit),
        str(brain_dir or ""),
    ]
    run_fn = runner or subprocess.run
    try:
        proc = run_fn(
            cmd,
            input=_REMOTE_COLLECT_SCRIPT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "error": f"SSH handoff to {target_peer} failed: {exc}",
            "source": target_peer,
            "requested_conv_id": cid,
        }

    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:300]
        return {
            "ok": False,
            "error": f"SSH to {target_peer} exited {proc.returncode}: {err_msg}",
            "source": target_peer,
            "requested_conv_id": cid,
        }

    raw = (proc.stdout or "").strip()
    try:
        doc = json.loads(raw)
        if not isinstance(doc, dict):
            raise ValueError("expected JSON object")
    except ValueError as exc:
        return {
            "ok": False,
            "error": f"Remote collector on {target_peer} returned invalid JSON: {exc}",
            "source": target_peer,
            "requested_conv_id": cid,
        }
    doc["source"] = target_peer
    return doc


def render_handoff_markdown(data: dict[str, Any]) -> str:
    """Render structured handoff payload into a self-contained Markdown brief."""
    conv_id = str(data.get("conv_id") or data.get("requested_conv_id") or "unknown")
    source = str(data.get("source") or "local")
    host = str(data.get("host") or source)
    brain_dir = str(data.get("brain_dir") or "")
    generated_at = str(
        data.get("generated_at")
        or datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    swarm = data.get("swarm") if isinstance(data.get("swarm"), dict) else {}
    plan = swarm.get("plan") if isinstance(swarm.get("plan"), dict) else {}
    members_doc = swarm.get("members") if isinstance(swarm.get("members"), dict) else {}
    raw_board = swarm.get("board_messages")
    board_msgs = raw_board if isinstance(raw_board, list) else []
    board_total = int(swarm.get("board_total") or len(board_msgs))
    latest_seq = int(swarm.get("board_latest_seq") or 0)
    latest_agent = str(swarm.get("board_latest_agent") or "")

    transcript = data.get("transcript") if isinstance(data.get("transcript"), dict) else {}
    initial_req = str(transcript.get("initial_request") or "")
    raw_turns = transcript.get("recent_turns")
    recent_turns = raw_turns if isinstance(raw_turns, list) else []
    meaningful_total = int(transcript.get("meaningful_total") or len(recent_turns))
    total_entries = int(transcript.get("total_entries") or meaningful_total)

    artifacts = data.get("artifacts") if isinstance(data.get("artifacts"), list) else []

    goal = plan.get("goal") if isinstance(plan.get("goal"), dict) else {}
    title = (
        str(members_doc.get("title") or "").strip()
        or str(goal.get("title") or "").strip()
        or conv_id
    )

    latest_meta = f"`#{latest_seq}` by `{latest_agent or 'n/a'}`"
    board_summary = f"`{board_total}` messages (latest: {latest_meta})"
    transcript_summary = (
        f"`{meaningful_total}` user/assistant turns (`{total_entries}` total steps)"
    )
    lines: list[str] = [
        f"# Antigravity Session Handoff: {redact_secrets(title)}",
        "",
        "## Session Metadata",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Source Peer | `{source}` (host: `{host}`) |",
        f"| Conversation ID | `{conv_id}` |",
        f"| Brain Directory | `{brain_dir}` |",
        f"| Generated (UTC) | `{generated_at}` |",
        f"| Swarm Board | {board_summary} |",
        f"| Transcript | {transcript_summary} |",
        f"| Artifacts | `{len(artifacts)}` file(s) |",
        "",
        "## Resume Instructions",
        "",
        "> Paste this brief into a fresh Antigravity session (on another machine or account) "
        "to continue immediately without copying raw SQLite `.db` or protobuf state.",
        f"> To inspect additional source files read-only on `{source}`, use "
        + (
            f"`ssh -o BatchMode=yes {source} ls -la {brain_dir}`."
            if source != "local"
            else f"`ls -la {brain_dir}`."
        ),
        "",
    ]

    if initial_req:
        lines.extend(
            [
                "## Original User Request",
                "",
                redact_secrets(_truncate(initial_req, 1200)),
                "",
            ]
        )

    if plan:
        lines.append("## Swarm Plan (`plan.json`)")
        lines.append("")
        if goal.get("title"):
            lines.append(f"- **Goal**: {redact_secrets(str(goal['title']))}")
        if goal.get("line"):
            lines.append(f"- **Summary**: {redact_secrets(str(goal['line']))}")
        tasks = plan.get("tasks")
        if isinstance(tasks, dict) and tasks:
            lines.extend(["", "### Tasks", "", "| Owner / Task | Scope |", "|---|---|"])
            for tname, tdesc in tasks.items():
                clean_desc = redact_secrets(str(tdesc)).replace("\n", " ").replace("|", "\\|")
                lines.append(f"| `{tname}` | {clean_desc} |")
        threads = plan.get("threads")
        if isinstance(threads, list) and threads:
            lines.extend(["", "### Threads", ""])
            for th in threads:
                if not isinstance(th, dict):
                    continue
                tid = th.get("id") or ""
                ttitle = redact_secrets(str(th.get("title") or tid))
                tgoal = redact_secrets(str(th.get("goal") or ""))
                ttasks = ", ".join(f"`{t}`" for t in (th.get("tasks") or []))
                tasks_suffix = f" — tasks: {ttasks}" if ttasks else ""
                lines.append(f"- **{ttitle}** (`{tid}`): {tgoal}{tasks_suffix}")
        lines.append("")

    members_map = members_doc.get("members") if isinstance(members_doc.get("members"), dict) else {}
    if members_map:
        lines.extend(
            [
                "## Swarm Roster (`members.json`)",
                "",
                "| Member | Role | Model | Phase / State | Last Read Seq | Killed |",
                "|---|---|---|---|---|---|",
            ]
        )
        for mname, minfo in sorted(members_map.items()):
            if not isinstance(minfo, dict):
                continue
            role = str(minfo.get("role") or "")
            raw_model = (
                minfo.get("applied_model")
                or minfo.get("model")
                or minfo.get("desired_model")
                or ""
            )
            model = str(raw_model)
            phase = str(minfo.get("phase") or minfo.get("desired_state") or "")
            lrs = minfo.get("last_read_seq", "")
            killed = "yes" if minfo.get("killed") else "no"
            lines.append(f"| `{mname}` | {role} | `{model}` | {phase} | `#{lrs}` | {killed} |")
        lines.append("")

    if board_msgs:
        b_hdr = f"showing {len(board_msgs)} of {board_total}"
        lines.append(f"## Recent Swarm Board Messages (`board.jsonl`, {b_hdr})")
        lines.append("")
        n_msgs = len(board_msgs)
        for idx, msg in enumerate(board_msgs):
            if not isinstance(msg, dict):
                continue
            seq = msg.get("seq", "?")
            agent = str(msg.get("agent") or "unknown")
            mtime = str(msg.get("time") or "")
            kind = str(msg.get("kind") or "")
            hdr_meta = " · ".join(p for p in (mtime, kind) if p)
            lines.append(f"### #{seq} — `{agent}`" + (f" ({hdr_meta})" if hdr_meta else ""))
            lines.append("")
            char_cap = 2200 if idx >= n_msgs - 3 else 900
            body = redact_secrets(_truncate(str(msg.get("text") or ""), char_cap))
            lines.append(body or "_(empty)_")
            lines.append("")

    if recent_turns:
        t_hdr = f"showing {len(recent_turns)} of {meaningful_total}"
        lines.append(f"## Recent Transcript Turns (`transcript.jsonl`, {t_hdr})")
        lines.append("")
        n_turns = len(recent_turns)
        for idx, turn in enumerate(recent_turns):
            if not isinstance(turn, dict):
                continue
            step = turn.get("step_index")
            role = str(turn.get("role") or "event").capitalize()
            model = str(turn.get("model") or "")
            ts = str(turn.get("created_at") or "")
            step_lbl = f"Step {step}" if step is not None else f"Turn {idx + 1}"
            meta = ", ".join(p for p in (model, ts) if p)
            lines.append(f"### {step_lbl} — {role}" + (f" ({meta})" if meta else ""))
            lines.append("")
            char_cap = 1600 if idx == n_turns - 1 else 900
            lines.append(redact_secrets(_truncate(str(turn.get("content") or ""), char_cap)))
            lines.append("")

    lines.append("## Artifacts & Workspace Files")
    lines.append("")
    if artifacts:
        lines.extend(["| Path | Size (bytes) | Modified (UTC) |", "|---|---|---|"])
        for art in artifacts:
            if not isinstance(art, dict):
                continue
            apath = str(art.get("path") or "")
            asize = art.get("size_bytes", 0)
            amtime = str(art.get("mtime") or "")
            lines.append(f"| `{apath}` | {asize} | `{amtime}` |")
    else:
        lines.append("_No top-level artifacts or scratch files found._")
    lines.append("")

    active_members = [
        m for m, info in sorted(members_map.items())
        if isinstance(info, dict) and not info.get("killed")
    ]
    lines.extend(["## Resumption Checklist", ""])
    if latest_seq:
        agent_lbl = latest_agent or "unknown"
        lines.append(
            f"- Latest recorded board message is **#{latest_seq}** from `{agent_lbl}`."
        )
    if active_members:
        lines.append(
            "- Non-killed swarm roster at capture time: "
            + ", ".join(f"`{m}`" for m in active_members)
            + "."
        )
    from_flag = f" --from {source}" if source != "local" else ""
    refresh_cmd = f"adk antigravity handoff {conv_id}{from_flag}"
    lines.append(f"- Refresh this handoff brief anytime with `{refresh_cmd}`.")
    lines.append("")

    return "\n".join(lines)


def generate_handoff(
    conv_id: str,
    *,
    source_peer: str = "local",
    out_path: Optional[Path] = None,
    max_messages: int = 20,
    brain_dir: Optional[str] = None,
    timeout: float = 15.0,
    runner: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Collect a local or remote Antigravity conversation and render Markdown handoff brief."""
    try:
        cid = validate_conv_id(conv_id)
        peer = validate_peer_name(source_peer)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    if peer == "local":
        data = collect_local_handoff_data(
            cid,
            max_messages=max_messages,
            brain_dir=Path(brain_dir) if brain_dir else None,
        )
    else:
        data = collect_remote_handoff_data(
            cid,
            peer,
            max_messages=max_messages,
            brain_dir=brain_dir,
            timeout=timeout,
            runner=runner,
        )

    if not data.get("ok"):
        return data

    markdown = render_handoff_markdown(data)
    written_to = ""
    if out_path is not None:
        dest = Path(out_path).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(markdown, encoding="utf-8")
        written_to = str(dest)

    return {
        **data,
        "markdown": markdown,
        "out_path": written_to,
    }


# ------------------------------------------------ Version-skew detection


@dataclass
class AntigravityVersionInfo:
    host: str
    desktop_version: Optional[str] = None
    cli_version: Optional[str] = None
    desktop_path: str = ""
    cli_path: str = ""
    reachable: bool = True
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_semver(text: str) -> Optional[str]:
    m = _SEMVER_RE.search(text or "")
    return m.group(1) if m else None


def parse_semver_tuple(version: str) -> Optional[tuple[int, int, int]]:
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)", (version or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def read_asar_package_version(path: Path) -> Optional[str]:
    """Read ``version`` from an Electron ``app.asar`` archive or unpacked ``package.json``."""
    p = Path(path)
    if p.is_file() and p.name == "package.json":
        try:
            doc = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            v = str(doc.get("version") or "").strip()
            return _extract_semver(v) or (v or None)
        except (OSError, ValueError):
            return None

    if not p.is_file():
        return None
    try:
        with p.open("rb") as fh:
            hdr = fh.read(16)
            if len(hdr) < 16:
                return None
            _, header_size, _, json_len = struct.unpack("<IIII", hdr)
            if json_len <= 0 or json_len > 16 * 1024 * 1024:
                return None
            meta_raw = fh.read(json_len)
            meta = json.loads(meta_raw.decode("utf-8"))
            files = meta.get("files") if isinstance(meta, dict) else None
            if not isinstance(files, dict):
                return None
            pkg_info = files.get("package.json")
            if not isinstance(pkg_info, dict) or "offset" not in pkg_info or "size" not in pkg_info:
                return None
            offset = 8 + header_size + int(pkg_info["offset"])
            size = int(pkg_info["size"])
            if size <= 0 or size > 2 * 1024 * 1024:
                return None
            fh.seek(offset)
            pkg = json.loads(fh.read(size).decode("utf-8", errors="replace"))
            if isinstance(pkg, dict):
                v = str(pkg.get("version") or "").strip()
                return _extract_semver(v) or (v or None)
    except (OSError, ValueError, KeyError, struct.error):
        return None
    return None


def _candidate_desktop_package_paths(
    *, home: Optional[Path] = None, app_dirs: Optional[list[Path]] = None
) -> list[Path]:
    h = Path(home) if home else Path.home()
    cands: list[Path] = []
    if app_dirs:
        for d in app_dirs:
            dp = Path(d).expanduser()
            cands.extend(
                [dp / "resources" / "app.asar", dp / "resources" / "app" / "package.json", dp]
            )
        return cands

    env_app = os.environ.get("ANTIGRAVITY_APP_DIR", "").strip()
    if env_app:
        ep = Path(env_app).expanduser()
        cands.extend([ep / "resources" / "app.asar", ep / "resources" / "app" / "package.json"])

    # Linux native installs
    for root in (
        h / ".local" / "opt" / "antigravity",
        Path("/opt/antigravity"),
        Path("/usr/share/antigravity"),
        Path("/usr/lib/antigravity"),
    ):
        cands.append(root / "resources" / "app.asar")
        cands.append(root / "resources" / "app" / "package.json")

    # Windows native install
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        win_root = Path(local_app_data) / "Programs" / "antigravity"
        cands.append(win_root / "resources" / "app.asar")
        cands.append(win_root / "resources" / "app" / "package.json")

    # WSL -> Windows host install
    for users_base in (Path("/mnt/c/Users"), Path("/var/mnt/c/Users")):
        if users_base.is_dir():
            try:
                for udir in sorted(users_base.iterdir()):
                    for app_name in ("antigravity", "Antigravity"):
                        aroot = udir / "AppData" / "Local" / "Programs" / app_name
                        cands.append(aroot / "resources" / "app.asar")
                        cands.append(aroot / "resources" / "app" / "package.json")
            except OSError as exc:
                logger.debug("Skipping unreadable Windows users dir %s: %s", users_base, exc)

    # macOS bundle
    mac_res = Path("/Applications/Antigravity.app/Contents/Resources")
    cands.append(mac_res / "app.asar")
    cands.append(mac_res / "app" / "package.json")
    return cands


def detect_local_antigravity_version(
    *,
    run_cli: bool = True,
    home: Optional[Path] = None,
    app_dirs: Optional[list[Path]] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> AntigravityVersionInfo:
    """Detect installed Antigravity Desktop and CLI (`agy`) versions on this machine."""
    h = Path(home) if home else Path.home()
    host = socket.gethostname()
    desktop_ver: Optional[str] = None
    desktop_path = ""
    for cand in _candidate_desktop_package_paths(home=h, app_dirs=app_dirs):
        if cand.is_file():
            ver = read_asar_package_version(cand)
            if ver:
                desktop_ver = ver
                desktop_path = str(cand)
                break

    cli_ver: Optional[str] = None
    cli_bin = shutil.which("agy") or ""
    if not cli_bin:
        cand_cli = h / ".local" / "bin" / "agy"
        if cand_cli.is_file() and os.access(cand_cli, os.X_OK):
            cli_bin = str(cand_cli)

    if run_cli and cli_bin:
        run_fn = runner or subprocess.run
        try:
            proc = run_fn(
                [cli_bin, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
                check=False,
            )
            if proc.returncode == 0:
                cli_ver = _extract_semver((proc.stdout or "") + " " + (proc.stderr or ""))
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("Unable to read local agy --version: %s", exc)

    return AntigravityVersionInfo(
        host=host,
        desktop_version=desktop_ver,
        cli_version=cli_ver,
        desktop_path=desktop_path,
        cli_path=cli_bin,
        reachable=True,
    )


def _parse_ssh_config_hosts(ssh_config_path: Optional[Path] = None) -> list[str]:
    cfg = Path(ssh_config_path) if ssh_config_path else (Path.home() / ".ssh" / "config")
    if not cfg.is_file():
        return []
    hosts: list[str] = []
    try:
        for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            m = re.match(r"(?i)^Host\s+(.+)$", s)
            if not m:
                continue
            for tok in m.group(1).split():
                if "*" in tok or "?" in tok or tok.startswith("!"):
                    continue
                if tok not in hosts:
                    hosts.append(tok)
    except OSError:
        return []
    return hosts


def discover_mesh_ssh_peers(
    *,
    runner: Optional[Callable[..., Any]] = None,
    ssh_config_path: Optional[Path] = None,
) -> list[str]:
    """Discover reachable non-self AitherMesh peers suitable for SSH version checks."""
    ssh_hosts = _parse_ssh_config_hosts(ssh_config_path)
    ssh_set = {h.lower(): h for h in ssh_hosts}
    local_names = {
        socket.gethostname().lower(),
        socket.gethostname().split(".")[0].lower(),
    }

    run_fn = runner or subprocess.run
    ts_online: list[tuple[str, str]] = []  # (hostname, os_name)
    try:
        proc = run_fn(
            ["tailscale", "status", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            doc = json.loads(proc.stdout)
            self_info = doc.get("Self") if isinstance(doc.get("Self"), dict) else {}
            if self_info.get("HostName"):
                local_names.add(str(self_info["HostName"]).lower())
            peers_map = doc.get("Peer") if isinstance(doc.get("Peer"), dict) else {}
            for pinfo in peers_map.values():
                if not isinstance(pinfo, dict) or not pinfo.get("Online"):
                    continue
                hname = str(pinfo.get("HostName") or "").strip()
                os_name = str(pinfo.get("OS") or "").strip().lower()
                if not hname or hname.lower() in local_names:
                    continue
                if any(hname.lower().startswith(pref) for pref in _SKIP_MESH_PEER_PREFIXES):
                    continue
                ts_online.append((hname, os_name))
    except (OSError, ValueError, subprocess.SubprocessError):
        ts_online = []

    selected: list[str] = []
    if ts_online:
        for hname, os_name in ts_online:
            low = hname.lower()
            if ssh_set:
                if low in ssh_set and ssh_set[low] not in selected:
                    selected.append(ssh_set[low])
            elif os_name in ("linux", "darwin", "macos"):
                if hname not in selected:
                    selected.append(hname)
    else:
        for h in ssh_hosts:
            if h.lower() not in local_names and not any(
                h.lower().startswith(pref) for pref in _SKIP_MESH_PEER_PREFIXES
            ):
                selected.append(h)

    return selected


_REMOTE_VERSION_PROBE_SCRIPT = r"""
import json, os, re, shutil, socket, struct, subprocess
from pathlib import Path

semver_re = re.compile(r"\b(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?)\b")

def read_ver(p):
    if p.name == "package.json":
        try:
            d = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            v = str(d.get("version") or "").strip()
            m = semver_re.search(v)
            return m.group(1) if m else (v or None)
        except Exception:
            return None
    try:
        with p.open("rb") as fh:
            hdr = fh.read(16)
            if len(hdr) < 16:
                return None
            _, hsz, _, jlen = struct.unpack("<IIII", hdr)
            if jlen <= 0 or jlen > 16 * 1024 * 1024:
                return None
            meta = json.loads(fh.read(jlen).decode("utf-8"))
            info = (meta.get("files") or {}).get("package.json")
            if not isinstance(info, dict):
                return None
            fh.seek(8 + hsz + int(info["offset"]))
            pkg = json.loads(fh.read(int(info["size"])).decode("utf-8", errors="replace"))
            v = str(pkg.get("version") or "").strip()
            m = semver_re.search(v)
            return m.group(1) if m else (v or None)
    except Exception:
        return None

cands = []
h = Path.home()
linux_roots = (
    h / ".local/opt/antigravity",
    Path("/opt/antigravity"),
    Path("/usr/share/antigravity"),
    Path("/usr/lib/antigravity"),
)
for root in linux_roots:
    cands.extend([root / "resources/app.asar", root / "resources/app/package.json"])
for base in (Path("/mnt/c/Users"), Path("/var/mnt/c/Users")):
    if base.is_dir():
        try:
            for u in sorted(base.iterdir()):
                for nm in ("antigravity", "Antigravity"):
                    r = u / "AppData/Local/Programs" / nm
                    cands.extend([r / "resources/app.asar", r / "resources/app/package.json"])
        except OSError:
            continue
mac_res = Path("/Applications/Antigravity.app/Contents/Resources")
cands.extend([mac_res / "app.asar", mac_res / "app/package.json"])

dver, dpath = None, ""
for c in cands:
    if c.is_file():
        v = read_ver(c)
        if v:
            dver, dpath = v, str(c)
            break

cver, cpath = None, ""
env_path = str(h / ".local/bin") + os.pathsep + os.environ.get("PATH", "")
agy = shutil.which("agy", path=env_path) or ""
if agy:
    cpath = agy
    try:
        pr = subprocess.run(
            [agy, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
        )
        if pr.returncode == 0:
            m = semver_re.search((pr.stdout or "") + " " + (pr.stderr or ""))
            if m:
                cver = m.group(1)
    except Exception:
        cver = None

print(json.dumps({
    "host": socket.gethostname(),
    "desktop_version": dver,
    "cli_version": cver,
    "desktop_path": dpath,
    "cli_path": cpath,
    "reachable": True,
}))
"""


def probe_peer_antigravity_version(
    peer: str,
    *,
    timeout: float = 5.0,
    runner: Optional[Callable[..., Any]] = None,
) -> AntigravityVersionInfo:
    """Probe Antigravity Desktop & CLI versions on a single mesh peer over read-only SSH."""
    try:
        target = validate_peer_name(peer)
    except ValueError as exc:
        return AntigravityVersionInfo(host=str(peer), reachable=False, error=str(exc))

    if target == "local":
        return detect_local_antigravity_version(runner=runner)

    run_fn = runner or subprocess.run
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=2",
        "--",
        target,
        "python3",
        "-",
    ]
    try:
        proc = run_fn(
            cmd,
            input=_REMOTE_VERSION_PROBE_SCRIPT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return AntigravityVersionInfo(host=target, reachable=False, error=str(exc)[:120])

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:120]
        return AntigravityVersionInfo(host=target, reachable=False, error=err)

    try:
        doc = json.loads((proc.stdout or "").strip())
        if not isinstance(doc, dict):
            raise ValueError("not an object")
    except ValueError as exc:
        return AntigravityVersionInfo(host=target, reachable=False, error=f"invalid JSON: {exc}")

    return AntigravityVersionInfo(
        host=target,
        desktop_version=doc.get("desktop_version"),
        cli_version=doc.get("cli_version"),
        desktop_path=str(doc.get("desktop_path") or ""),
        cli_path=str(doc.get("cli_path") or ""),
        reachable=True,
    )


def probe_mesh_antigravity_versions(
    peers: Optional[list[str]] = None,
    *,
    timeout: float = 5.0,
    runner: Optional[Callable[..., Any]] = None,
) -> list[AntigravityVersionInfo]:
    """Probe reachable mesh peers in parallel for installed Antigravity versions."""
    target_peers = list(peers) if peers is not None else discover_mesh_ssh_peers(runner=runner)
    if not target_peers:
        return []
    if len(target_peers) == 1:
        return [probe_peer_antigravity_version(target_peers[0], timeout=timeout, runner=runner)]
    with ThreadPoolExecutor(max_workers=min(4, len(target_peers))) as pool:
        futs = [
            pool.submit(probe_peer_antigravity_version, p, timeout=timeout, runner=runner)
            for p in target_peers
        ]
        return [f.result() for f in futs]


def _compare_versions(local_ver: str, peer_ver: str) -> str:
    lt = parse_semver_tuple(local_ver)
    pt = parse_semver_tuple(peer_ver)
    if lt is not None and pt is not None:
        if lt < pt:
            return "behind"
        if lt > pt:
            return "ahead"
        return "equal"
    return "equal" if local_ver == peer_ver else "different"


def evaluate_version_skew(
    local: AntigravityVersionInfo,
    peers: list[AntigravityVersionInfo],
) -> dict[str, Any]:
    """Compare local Antigravity Desktop & CLI versions against reachable mesh peers."""
    skews: list[dict[str, Any]] = []
    unreachable: list[str] = []
    matched_peers: list[str] = []

    for peer in peers:
        if not peer.reachable:
            unreachable.append(peer.host)
            continue
        peer_skewed = False
        has_desktop_skew = (
            bool(local.desktop_version)
            and bool(peer.desktop_version)
            and local.desktop_version != peer.desktop_version
        )
        if has_desktop_skew and local.desktop_version and peer.desktop_version:
            rel = _compare_versions(local.desktop_version, peer.desktop_version)
            advice = (
                f"update Antigravity Desktop on {local.host} to {peer.desktop_version}"
                if rel == "behind"
                else f"update Antigravity Desktop on {peer.host} to {local.desktop_version}"
            )
            skews.append(
                {
                    "component": "desktop",
                    "local_host": local.host,
                    "local_version": local.desktop_version,
                    "peer_host": peer.host,
                    "peer_version": peer.desktop_version,
                    "relation": rel,
                    "message": (
                        f"Antigravity Desktop version skew: local "
                        f"{local.host}={local.desktop_version} vs "
                        f"{peer.host}={peer.desktop_version} (local is {rel}; {advice})"
                    ),
                }
            )
            peer_skewed = True

        if local.cli_version and peer.cli_version and local.cli_version != peer.cli_version:
            rel = _compare_versions(local.cli_version, peer.cli_version)
            skews.append(
                {
                    "component": "cli",
                    "local_host": local.host,
                    "local_version": local.cli_version,
                    "peer_host": peer.host,
                    "peer_version": peer.cli_version,
                    "relation": rel,
                    "message": (
                        f"Antigravity CLI (agy) version skew: local "
                        f"{local.host}={local.cli_version} vs "
                        f"{peer.host}={peer.cli_version} (local is {rel})"
                    ),
                }
            )
            peer_skewed = True

        if not peer_skewed and (peer.desktop_version or peer.cli_version):
            matched_peers.append(peer.host)

    return {
        "local": local.to_dict(),
        "peers": [p.to_dict() for p in peers],
        "skews": skews,
        "matched_peers": matched_peers,
        "unreachable_peers": unreachable,
        "has_skew": bool(skews),
    }
