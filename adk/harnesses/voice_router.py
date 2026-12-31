"""Contextual voice & command session router — ONE decision point for all surfaces.

Why this lives in ``awdk`` (next to ``session_directory`` and ``session_verbs``):
``awdesk``, ``awsh``, ``awconnect``, and ``awvoice`` all capture the owner's voice or
natural-language instructions. Previously each surface either dropped unaddressed speech
(``awsh /listen``), sent everything to a single chat thread (``awconnect``), or spawned a
brand-new headless ``claude -p`` subprocess (``awdesk``) regardless of what sessions were
already running.

This module decides ONCE, deterministically and in milliseconds (no LLM round-trip):

1. Pending clarification reply (e.g. "two" after "Did you mean 1, A, or 2, B?").
2. Open decision-card reply (e.g. "approve it", "option two"), fail-closed on ambient mic.
3. Instant status / overview queries ("what's running?", "what needs me?", "what's blocked?").
4. Active target switching & window focus ("switch to awdesk", "focus the auth session").
5. Interrupt / stop a running daemon session ("stop session 2").
6. Spawn a new managed session ("start a new codex session to fix the lint errors").
7. Explicitly addressed steer ("tell the antigravity session to run tests").
8. Contextual follow-up to the active pinned session or a single waiting/blocked session.
9. Clean fallback (``kind="delegate"``) for general chat or fleet verbs.

All side effects are injected so the router is 100% unit-testable with no daemon, no
Electron, and no microphone. Python 3.10-compatible, stdlib-only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

_log = logging.getLogger(__name__)

#: Minimum LLM classifier confidence required to act on a natural-language paraphrase.
DEFAULT_LLM_CONFIDENCE = 0.72

#: Tight budget for local MicroScheduler intent classification (never stall voice turns).
DEFAULT_LLM_TIMEOUT_S = 2.5

#: Default local MicroScheduler base URL and fast routing model.
DEFAULT_MICROSCS_URL = "https://127.0.0.1:8150"
DEFAULT_LLM_MODEL = "aither-orchestrator"

#: Known internal CA bundle locations (never verify=False).
_CA_CANDIDATES = (
    Path.home() / ".aither" / "aithernet-ca-bundle.pem",
    Path.home() / ".aither" / "ca.pem",
    Path("/usr/local/share/aither/ca-chain.pem"),
)

#: Active voice target TTL (seconds). After this long without activity, an implicit
#: utterance delegates to the general assistant rather than silently steering an old tab.
DEFAULT_TARGET_TTL_S = 30 * 60.0

#: Pending disambiguation prompt TTL (seconds).
DEFAULT_CLARIFY_TTL_S = 60.0

#: Statuses indicating a session is actively waiting on the human.
WAITING_STATUSES = frozenset({"waiting-input", "waiting-permission", "blocked?"})

#: Statuses indicating a session is no longer running.
ENDED_STATUSES = frozenset({"exited", "failed", "dead"})

#: Harnesses that can be named when spawning a new session by voice.
KNOWN_HARNESSES = frozenset(
    {
        "claude",
        "codex",
        "gemini",
        "aither",
        "opencode",
        "aider",
        "terminal",
        "awdk",
        "group",
    }
)

#: Ordinal words -> 1-based index.
_ORDINALS: dict[str, int] = {
    "1": 1,
    "one": 1,
    "first": 1,
    "1st": 1,
    "2": 2,
    "two": 2,
    "second": 2,
    "2nd": 2,
    "3": 3,
    "three": 3,
    "third": 3,
    "3rd": 3,
    "4": 4,
    "four": 4,
    "fourth": 4,
    "4th": 4,
    "5": 5,
    "five": 5,
    "fifth": 5,
    "5th": 5,
    "6": 6,
    "six": 6,
    "sixth": 6,
    "6th": 6,
}

#: Spoken numbers for concise TTS disambiguation prompts.
_SPOKEN_NUMS = ("one", "two", "three", "four", "five", "six")

#: Words ignored when matching natural target descriptions against session metadata.
_STOP_WORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "my",
        "our",
        "this",
        "that",
        "session",
        "tab",
        "window",
        "agent",
        "chat",
        "conversation",
        "one",
        "in",
        "on",
        "to",
        "for",
        "of",
        "running",
        "active",
        "current",
        "please",
    }
)

#: Phrases that explicitly escape session routing into general assistant / fleet verbs.
_DELEGATE_RE = re.compile(
    r"^(?:"
    r"(?:ask|hey|hi|ok(?:ay)?)\s+aither\b|"
    r"(?:general|command|new\s+chat)\s*[:,-]\s*|"
    r"(?:fleet|gpu|arc)\s+(?:sleep|wake|down|up|status|quiet|resume|quiesce|critical|start|stop|now|run)\b|"
    r"game\s+(?:on|off)\b|"
    r"shut\s+the\s+fleet\s+down\b|bring\s+the\s+fleet\s+up\b"
    r")",
    re.I,
)

#: Overview / status queries answered instantly without invoking an LLM.
_STATUS_RE = re.compile(
    r"^(?:"
    r"(?:what(?:'s| is)\s+"
    r"(?:running|going\s+on|happening|active|blocked|waiting|stuck|pending|open))|"
    r"(?:what\s+(?:needs?\s+me|sessions?\s+are\s+(?:running|active|open|blocked|waiting)))|"
    r"(?:which\s+sessions?\s+(?:need|are\s+(?:running|blocked|waiting|active)))|"
    r"(?:(?:list|show|check|get)\s+(?:all\s+|my\s+|active\s+)?(?:sessions?|agents?|decisions?|cards?))|"
    r"(?:(?:session|sessions|agent|agents)\s+(?:status|overview|summary|list))|"
    r"(?:any\s+(?:open\s+)?(?:decisions?|cards?|approvals?|sessions?\s+waiting))|"
    r"(?:status(?:\s+of\s+(?:my\s+|all\s+)?sessions?)?)"
    r")\??$",
    re.I,
)

#: Unpin / clear active session target.
_CLEAR_TARGET_RE = re.compile(
    r"^(?:unpin|clear\s+(?:active\s+)?(?:session|target|focus)|"
    r"stop\s+(?:targeting|focusing)|back\s+to\s+(?:general|default|aither))\.?$",
    re.I,
)

#: Switch / focus / open / pin a session.
_SWITCH_RE = re.compile(
    r"^(?P<verb>switch\s+to|focus(?:\s+on)?|use|select|pin|open|show|talk\s+to|jump\s+to|go\s+to)"
    r"\s+(?P<target>.+?)\.?$",
    re.I,
)

#: Interrupt / stop a session.
_INTERRUPT_RE = re.compile(
    r"^(?P<verb>stop|interrupt|abort|cancel|halt)(?:\s+(?P<target>.+?))?\.?$",
    re.I,
)

#: Spawn a new managed session.
_SPAWN_RE = re.compile(
    r"^(?:start|launch|create|open|spin\s+up)\s+(?:a\s+)?(?:new\s+)?"
    r"(?:(?P<harness>claude|codex|gemini|aither|opencode|aider|terminal|awdk)\s+)?"
    r"session(?:\s+(?:in|on)\s+(?P<cwd>[^\s,:]+))?"
    r"(?:\s*(?:to|for|about|:)\s*(?P<prompt>.+))?\.?$",
    re.I,
)

#: Explicitly addressed session steering.
_STEER_PATTERNS = (
    # "tell <target> to <msg>" / "ask <target> to <msg>" / "tell <target>: <msg>"
    re.compile(
        r"^(?:tell|ask|message|steer|ping)\s+(?P<target>.+?)\s*(?::|,|\bto)\s+(?P<msg>.+)$",
        re.I,
    ),
    # "send to <target>: <msg>" / "send <target>: <msg>"
    re.compile(
        r"^send\s+(?:to\s+)?(?P<target>.+?)\s*(?::|,|\bthat\b|\bto\b)\s*(?P<msg>.+)$",
        re.I,
    ),
    # "in the <target> session, <msg>" / "in <target>: <msg>"
    re.compile(
        r"^(?:in|on)\s+(?:the\s+)?(?P<target>.+?)\s+(?:session|tab|window)\s*[:,]?\s+(?P<msg>.+)$",
        re.I,
    ),
    # "session 2: <msg>" / "session 2, <msg>" / "antigravity: <msg>"
    re.compile(
        r"^(?P<target>(?:session|tab)\s+\S+|antigravity|claude|codex|gemini|opencode|aider)"
        r"\s*[:,]\s+(?P<msg>.+)$",
        re.I,
    ),
)

#: Decision-card affirmative / negative / explicit answer phrases.
_DECISION_AFFIRM_RE = re.compile(
    r"^(?:approve(?:\s+(?:it|that|the\s+card|this))?|yes\s*,?\s*approve|"
    r"accept(?:\s+(?:it|that))?|yes\s+do\s+it|go\s+ahead(?:\s+with\s+(?:it|that))?|"
    r"pick\s+(?:the\s+)?recommended(?:\s+one)?)\.?$",
    re.I,
)
_DECISION_DENY_RE = re.compile(
    r"^(?:deny(?:\s+(?:it|that|the\s+card|this))?|reject(?:\s+(?:it|that))?|"
    r"decline(?:\s+(?:it|that))?|no\s*,?\s*(?:deny|reject|don'?t))\.?$",
    re.I,
)
_DECISION_OPTION_RE = re.compile(
    r"^(?:(?:pick|choose|select|answer(?:\s+(?:the\s+)?card(?:\s+with)?)?)\s+)?"
    r"(?:option\s+|choice\s+|number\s+)?(?P<ord>1|2|3|4|5|6|one|two|three|four|five|six|"
    r"first|second|third|fourth|fifth|sixth)(?:\s+one)?\.?$",
    re.I,
)

#: Cancel a pending clarification prompt.
_CANCEL_CLARIFY_RE = re.compile(r"^(?:cancel|never\s*mind|forget\s+it|neither|none|stop)\.?$", re.I)

#: Persona-to-device placement status queries ("where are my agents?", "persona homes").
_PERSONA_HOMES_ALL_RE = re.compile(
    r"^(?:"
    r"where\s+are\s+(?:all\s+)?(?:my\s+|the\s+)?(?:agents?|personas?)(?:\s+(?:running|homed|placed|assigned|hosted))?|"
    r"(?:(?:show|list|check|get|what(?:'s| is| are))\s+(?:the\s+|my\s+|all\s+)?)?"
    r"(?:persona|agent|device)\s+(?:homes?|placements?)(?:\s+(?:status|summary|list))?"
    r")\??\.?$",
    re.I,
)

#: Single-persona home query ("where is lyra?", "which device is aither on?").
_PERSONA_WHERE_ONE_RE = re.compile(
    r"^(?:"
    r"where(?:'s|\s+is)\s+(?:(?:persona|agent)\s+)?(?P<persona_a>[a-z0-9][a-z0-9_-]{0,40})(?:\s+(?:running|homed|placed|assigned|hosted|living|on))?|"
    r"(?:which|what)\s+(?:device|node|machine|host|box|gpu|server)\s+is\s+(?:(?:persona|agent)\s+)?(?P<persona_b>[a-z0-9][a-z0-9_-]{0,40})(?:\s+(?:running|homed|placed|assigned|hosted))?\s+on"
    r")\??\.?$",
    re.I,
)

#: Persona fleet rebalance commands (owner-only + verified capture).
_PERSONA_REBALANCE_RE = re.compile(
    r"^(?:"
    r"(?:auto[-\s]?)?(?:rebalance|redistribute)\s+(?:all\s+|my\s+|the\s+)?(?:personas?|agents?)(?:\s+homes?)?(?:\s+(?:across\s+(?:the\s+)?mesh|now))?|"
    r"(?:move|migrate|evacuate|offload|shift)\s+(?:all\s+|my\s+|the\s+)?(?:personas?|agents?)\s+(?:off|from|away\s+from)\s+(?:the\s+)?(?P<avoid>.+?)"
    r")\.?$",
    re.I,
)

#: Deterministic OS configuration / control / hotbar / context / model-route utterances.
_OS_CONTROL_RE = re.compile(
    r"^(?:please\s+)?(?:"
    r"(?:mute|unmute)\s+(?:the\s+)?(?:mic|microphone|audio|volume|sound|speakers?)|"
    r"(?:set\s+(?:the\s+)?(?:audio\s+)?volume|volume)\s+(?:to\s+)?\d{1,3}\s*%?|"
    r"(?:set\s+(?:the\s+)?(?:screen\s+|display\s+)?brightness|brightness)\s+(?:to\s+)?\d{1,3}\s*%?|"
    r"(?:enable|disable|turn\s+on|turn\s+off|toggle)\s+(?:the\s+)?night\s*light|"
    r"set\s+(?:the\s+)?(?:display\s+|screen\s+)?scale\s+(?:to\s+)?(?:1\.0|1\.25|1\.33|1\.5|1\.75|2\.0)|"
    r"set\s+(?:the\s+)?top\s*bar\s*(?:mode\s+)?(?:to\s+)?(?:single|dual)|"
    r"(?:enable|disable|turn\s+on|turn\s+off|connect|disconnect|toggle)\s+(?:the\s+)?(?:wi-?fi|bluetooth|tailscale|aithermesh|firewall)|"
    r"(?:set|switch)\s+(?:the\s+)?power\s*(?:mode|profile)?\s+(?:to\s+)?(?:performance|balanced|power-?saver)|"
    r"(?:switch(?:\s+(?:os\s+)?tier|\s+shell)?\s+(?:to\s+)?|set\s+(?:os\s+)?tier\s+(?:to\s+)?|enter\s+|activate\s+)(?:homeos|home\s*os|hearth|aitheros|aither\s*os|uprizeos|upriseos|uprize|enterprise|fairies(?:\s*os|\.space)?)(?:\s+(?:mode|tier|shell))?|"
    r"(?:set|switch)\s+(?:the\s+)?layout(?:\s+mode)?\s+(?:to\s+)?(?:command|desktop|zen|minimal)|"
    r"(?:set|switch|use)\s+(?:the\s+)?theme\s+(?:to\s+)?[a-z0-9_-]{2,40}|"
    r"(?:trigger|activate|press|run|invoke)\s+(?:the\s+)?(?:hotbar\s+|action\s*bar\s+)?slot\s+(?:[1-9]|1[0-2])(?:\s+(?:for|with)\s+[a-z0-9_.-]+)?|"
    r"bind\s+(?:hotbar\s+)?slot\s+(?:[1-9]|1[0-2])\s+to\s+[a-z0-9_.-]{1,40}|"
    r"(?:switch|select|set)\s+(?:the\s+)?(?:hotbar\s+|action\s*bar\s+)?deck\s+(?:to\s+)?[a-z0-9_.-]{2,40}|"
    r"pin\s+(?:this\s+|current\s+)?context(?:\s+(?:as|to|label))?\s+.+|"
    r"(?:clear|reset)\s+(?:the\s+)?(?:pinned\s+)?context|"
    r"(?:use\s+local[- ]only(?:\s+mode)?|"
    r"switch\s+(?:model\s+route\s+)?to\s+local[- ]only|"
    r"enable\s+local[- ]only(?:\s+mode)?)|"
    r"(?:switch|set|use)\s+(?:the\s+)?(?:active\s+)?(?:model|model\s+route)\s+(?:to\s+)?[a-z0-9_.:/-]{2,64}|"
    r"(?:set|route)\s+task(?:\s+class)?\s+[a-z_]+\s+(?:to|via)\s+[a-z0-9_.:/-]{2,64}|"
    r"set\s+gpu\s+posture\s+(?:to\s+)?[a-z0-9_.-]{2,32}"
    r")\.?$",
    re.I,
)


def active_target_path() -> Path:
    """Path to the persisted active voice target file (``AITHER_VOICE_TARGET_FILE`` overrides)."""
    env = os.environ.get("AITHER_VOICE_TARGET_FILE", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".aither" / "voice-active-target.json"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9._/#-]+", " ", (text or "").lower())).strip()


def _tokens(text: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", (text or "").lower()) if t and t not in _STOP_WORDS]


def parse_ordinal(text: str) -> Optional[int]:
    """Return a 1-based ordinal from a short phrase like 'two', 'session 2', 'the second one'."""
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    if not words or len(words) > 5:
        return None
    hits: list[int] = []
    for w in words:
        if w in _ORDINALS:
            n = _ORDINALS[w]
            if n not in hits:
                hits.append(n)
    if len(hits) > 1 and 1 in hits and "one" in words and "first" not in words and "1" not in words:
        # "the second one": "one" is a pronoun, not ordinal 1.
        hits = [h for h in hits if h != 1]
    return hits[0] if len(hits) == 1 else None


def _short_label(row: dict[str, Any]) -> str:
    """Concise, speakable session label without noise."""
    title = str(row.get("title") or row.get("name") or "").strip()
    if title:
        # Strip trailing status suffixes already appended by session_display_title.
        clean = re.sub(
            r"\s+-\s+(?:waiting for you|waiting for approval|maybe blocked)\b.*$", "", title
        )
        clean = clean.strip()
        if clean:
            return clean[:64]
    harness = str(row.get("harness_label") or row.get("harness") or "session").strip()
    sid = str(row.get("id") or "")[:8]
    return f"{harness} {sid}".strip()


def _cwd_basename(cwd: str) -> str:
    s = (cwd or "").replace("\\", "/").rstrip("/")
    return s.rsplit("/", 1)[-1] if "/" in s else s


def _session_summary_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row.get("id") or ""),
        "title": str(row.get("title") or row.get("name") or _short_label(row)),
        "label": _short_label(row),
        "harness": str(row.get("harness") or ""),
        "harness_label": str(row.get("harness_label") or row.get("harness") or ""),
        "status": str(row.get("status") or ""),
        "origin": str(row.get("origin") or ""),
        "cwd": str(row.get("cwd") or ""),
        "branch": str(row.get("branch") or ""),
        "actions": row.get("actions") if isinstance(row.get("actions"), dict) else {},
    }


def _status_priority(status: str) -> int:
    if status == "waiting-permission":
        return 0
    if status == "waiting-input":
        return 1
    if status == "blocked?":
        return 2
    if status in ("working", "busy"):
        return 3
    if status in ("idle", "ready", "starting"):
        return 4
    return 5


def order_sessions(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deterministic ordering shared across status summaries and ordinal matching."""
    return sorted(
        sessions,
        key=lambda r: (
            _status_priority(str(r.get("status") or "")),
            -float(r.get("last_activity_at") or 0.0),
            str(r.get("id") or ""),
        ),
    )


def score_session(
    row: dict[str, Any],
    query: str,
    *,
    index_1based: int = 0,
    active_id: str = "",
    focused_id: str = "",
    cwd_hint: str = "",
) -> tuple[float, list[str]]:
    """Score how strongly ``row`` matches a natural-language session reference ``query``."""
    reasons: list[str] = []
    q_raw = (query or "").strip()
    if not q_raw:
        return 0.0, reasons

    sid = str(row.get("id") or "")
    hsid = str(row.get("harness_session_id") or "")
    title = str(row.get("title") or row.get("name") or "")
    harness = str(row.get("harness") or "")
    harness_label = str(row.get("harness_label") or "")
    cwd = str(row.get("cwd") or "")
    repo = _cwd_basename(cwd)
    branch = str(row.get("branch") or "")
    summary = str(row.get("last_activity_summary") or "")
    focus = row.get("focus") if isinstance(row.get("focus"), dict) else {}
    goal = str(focus.get("goal") or focus.get("latest") or "")

    score = 0.0

    # 1. Explicit ordinal match ("session 2", "second", "number 1")
    ord_num = parse_ordinal(q_raw)
    if ord_num is not None and index_1based > 0 and ord_num == index_1based:
        score += 100.0
        reasons.append(f"ordinal:{ord_num}")

    # 2. Session id exact or prefix match
    q_id = q_raw.lower().lstrip("#")
    if len(q_id) >= 4:
        if sid.lower() == q_id or (hsid and hsid.lower() == q_id):
            score += 120.0
            reasons.append("id:exact")
        elif sid.lower().startswith(q_id) or (hsid and hsid.lower().startswith(q_id)):
            score += 95.0
            reasons.append("id:prefix")

    q_tokens = _tokens(q_raw)
    if q_tokens:
        q_norm = " ".join(q_tokens)
        harness_l = harness.lower()
        harness_lbl_l = harness_label.lower()
        repo_l = repo.lower()
        branch_l = branch.lower()
        title_l = title.lower()
        summary_l = f"{summary} {goal}".lower()

        # 3. Direct harness name match ("antigravity", "claude", "codex", "gemini")
        if harness_l and (q_norm == harness_l or harness_l in q_tokens):
            score += 45.0
            reasons.append(f"harness:{harness_l}")
        elif harness_lbl_l and q_norm == harness_lbl_l:
            score += 45.0
            reasons.append(f"harness_label:{harness_lbl_l}")

        # 4. Repo / cwd basename match
        repo_tokens = set(_tokens(repo))
        if repo_l and q_norm == repo_l:
            score += 60.0
            reasons.append(f"repo:{repo}")
        elif repo_tokens and any(t in repo_tokens for t in q_tokens):
            hits = sum(1 for t in q_tokens if t in repo_tokens)
            score += 35.0 * (hits / len(q_tokens))
            reasons.append(f"repo_tok:{repo}")

        # 5. Title / label match
        title_tokens = set(_tokens(title))
        if q_norm and q_norm in title_l:
            score += 55.0
            reasons.append("title:substring")
        elif title_tokens:
            hits = sum(
                1
                for t in q_tokens
                if t in title_tokens or any(tt.startswith(t) and len(t) >= 3 for tt in title_tokens)
            )
            if hits:
                score += 40.0 * (hits / len(q_tokens))
                reasons.append(f"title_tok:{hits}/{len(q_tokens)}")

        # 6. Branch match
        branch_tokens = set(_tokens(branch))
        if branch_l and q_norm in branch_l:
            score += 35.0
            reasons.append(f"branch:{branch}")
        elif branch_tokens:
            hits = sum(1 for t in q_tokens if t in branch_tokens)
            if hits:
                score += 25.0 * (hits / len(q_tokens))
                reasons.append("branch_tok")

        # 7. Activity summary / focus goal overlap (lower weight)
        sum_tokens = set(_tokens(summary_l))
        if sum_tokens:
            hits = sum(1 for t in q_tokens if t in sum_tokens)
            if hits:
                score += 18.0 * (hits / len(q_tokens))
                reasons.append("summary_tok")

    if score <= 0.0:
        return 0.0, reasons

    # Contextual tie-breakers (only boost already-matched sessions)
    status = str(row.get("status") or "")
    if status in ENDED_STATUSES:
        score *= 0.35
        reasons.append("ended_penalty")
    elif status in WAITING_STATUSES:
        score += 6.0
        reasons.append("waiting_boost")
    elif status in ("working", "busy"):
        score += 3.0

    if sid and sid == focused_id:
        score += 8.0
        reasons.append("focused_boost")
    elif sid and sid == active_id:
        score += 5.0
        reasons.append("active_boost")

    if cwd_hint and cwd and _cwd_basename(cwd).lower() == _cwd_basename(cwd_hint).lower():
        score += 4.0
        reasons.append("cwd_boost")

    return score, reasons


class ActiveTargetStore:
    """Thread-safe, disk-persisted active voice session target + pending clarification.

    Shared by ``awdesk``, ``awsh``, ``awconnect``, and ``awvoice`` via the daemon so
    switching focus on one surface carries cleanly to every other surface.
    """

    def __init__(
        self,
        path: Optional[Path] = None,
        *,
        target_ttl_s: float = DEFAULT_TARGET_TTL_S,
        clarify_ttl_s: float = DEFAULT_CLARIFY_TTL_S,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._path = path
        self._target_ttl_s = max(10.0, float(target_ttl_s))
        self._clarify_ttl_s = max(5.0, float(clarify_ttl_s))
        self._now = now
        self._lock = threading.Lock()
        self._state: dict[str, Any] = self._load()

    def _file(self) -> Path:
        return self._path or active_target_path()

    def _load(self) -> dict[str, Any]:
        p = self._file()
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            return {"target": None, "pending_clarification": None}  # nothing pinned yet
        except (OSError, ValueError):
            _log.warning("voice_router: unreadable active-target file %s", p, exc_info=True)
        return {"target": None, "pending_clarification": None}

    def _save(self) -> None:
        p = self._file()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._state, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, p)
        except OSError:
            _log.warning("voice_router: could not persist active target to %s", p, exc_info=True)

    def get(self) -> Optional[dict[str, Any]]:
        with self._lock:
            target = self._state.get("target")
            if not isinstance(target, dict) or not target.get("session_id"):
                return None
            updated = float(target.get("updated_at") or 0.0)
            if updated and (self._now() - updated) > self._target_ttl_s:
                self._state["target"] = None
                self._save()
                return None
            return dict(target)

    def set(
        self,
        session_id: str,
        *,
        title: str = "",
        harness: str = "",
        cwd: str = "",
        surface: str = "voice",
    ) -> dict[str, Any]:
        entry = {
            "session_id": str(session_id),
            "title": str(title),
            "harness": str(harness),
            "cwd": str(cwd),
            "surface": str(surface or "voice"),
            "updated_at": self._now(),
        }
        with self._lock:
            self._state["target"] = entry
            self._save()
        return dict(entry)

    def clear(self) -> None:
        with self._lock:
            self._state["target"] = None
            self._state["pending_clarification"] = None
            self._save()

    def get_clarification(self) -> Optional[dict[str, Any]]:
        with self._lock:
            pending = self._state.get("pending_clarification")
            if not isinstance(pending, dict):
                return None
            created = float(pending.get("created_at") or 0.0)
            if created and (self._now() - created) > self._clarify_ttl_s:
                self._state["pending_clarification"] = None
                self._save()
                return None
            return dict(pending)

    def set_clarification(self, payload: dict[str, Any]) -> None:
        record = {**payload, "created_at": self._now()}
        with self._lock:
            self._state["pending_clarification"] = record
            self._save()

    def clear_clarification(self) -> None:
        with self._lock:
            if self._state.get("pending_clarification") is not None:
                self._state["pending_clarification"] = None
                self._save()


def _capture_verified(
    capture: str, speaker_verified: bool, media_playing: bool
) -> tuple[bool, str]:
    """Fail-closed ambient-mic gate matching ``awdesk/electron/voice-card.cjs``."""
    if speaker_verified:
        return True, "speaker-match"
    if media_playing:
        return False, "media-playing"
    mode = (capture or "push-to-talk").strip().lower()
    if mode in ("push-to-talk", "ptt", "typed", "explicit", "ui", "cli"):
        return True, "explicit"
    return False, "ambient-open-mic"


def _ca_ssl_context() -> Optional[ssl.SSLContext]:
    """TLS context trusting the internal CA bundle (never verify=False)."""
    env_ca = os.environ.get("AITHER_CA_BUNDLE", "").strip()
    candidates = ([Path(env_ca)] if env_ca else []) + list(_CA_CANDIDATES)
    for path in candidates:
        try:
            if path.is_file():
                return ssl.create_default_context(cafile=str(path))
        except OSError:
            continue
    return ssl.create_default_context()


def _extract_json_object(text: str) -> Optional[dict[str, Any]]:
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(raw[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def microscheduler_intent_classifier(
    utterance: str,
    sessions: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
    active_target: Optional[dict[str, Any]] = None,
    *,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    timeout_s: float = DEFAULT_LLM_TIMEOUT_S,
) -> Optional[dict[str, Any]]:
    """Classify a messy natural-language utterance via local MicroScheduler (:8150).

    Fail-open to ``None`` on timeout/outage/invalid JSON so voice turns never stall.
    Never executes any action itself — returns a structured hint that
    :class:`VoiceSessionRouter` still gates through its own authority & mic checks.
    """
    if os.environ.get("AITHER_VOICE_ROUTER_LLM", "1").strip().lower() in (
        "0",
        "false",
        "off",
        "no",
    ):
        return None
    if not sessions and not decisions:
        return None

    url_base = (base_url or os.environ.get("AITHER_MICROSCS_URL") or DEFAULT_MICROSCS_URL).rstrip(
        "/"
    )
    chosen_model = (
        model or os.environ.get("AITHER_VOICE_ROUTER_MODEL") or DEFAULT_LLM_MODEL
    ).strip()

    sess_rows = [
        {
            "id": str(r.get("id") or ""),
            "title": _short_label(r),
            "harness": str(r.get("harness") or ""),
            "status": str(r.get("status") or ""),
            "repo": _cwd_basename(str(r.get("cwd") or "")),
            "branch": str(r.get("branch") or ""),
        }
        for r in sessions[:12]
    ]
    card_rows = [
        {
            "id": str(d.get("id") or ""),
            "title": str(d.get("title") or "")[:80],
            "options": [str(o.get("key") or "") for o in (d.get("options") or [])[:6]],
        }
        for d in decisions[:6]
    ]
    sys_prompt = (
        "Classify the user's voice command against the active agent sessions "
        "and open decision cards. "
        "Reply with ONE JSON object ONLY, no prose:\n"
        '{"action":"steer|switch|focus|interrupt|status|decision_answer|spawn|delegate",'
        '"target_id":"exact session or card id or empty",'
        '"message":"instruction for steer/spawn or empty",'
        '"choice":"approve|deny|option key or empty",'
        '"harness":"claude|codex|gemini|aither or empty",'
        '"confidence":0.0}\n'
        "Use action='delegate' with high confidence for general questions "
        "or fleet commands not targeting a session."
    )
    user_payload = json.dumps(
        {
            "utterance": utterance[:600],
            "active_target": active_target.get("session_id")
            if isinstance(active_target, dict)
            else None,
            "sessions": sess_rows,
            "decisions": card_rows,
        },
        separators=(",", ":"),
    )
    body = json.dumps(
        {
            "model": chosen_model,
            "temperature": 0.0,
            "max_tokens": 180,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_payload},
            ],
        }
    ).encode("utf-8")

    headers = {"Content-Type": "application/json"}
    api_key = os.environ.get("AITHER_MICROSCS_TOKEN", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(
        f"{url_base}/v1/chat/completions", data=body, headers=headers, method="POST"
    )
    ctx = _ca_ssl_context() if url_base.startswith("https://") else None
    try:
        with urllib.request.urlopen(req, timeout=max(0.2, float(timeout_s)), context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None
    return _extract_json_object(str(content or ""))


class VoiceSessionRouter:
    """Contextual voice & command router shared by all Aither surfaces."""

    def __init__(
        self,
        *,
        list_sessions: Callable[[], list[dict[str, Any]]],
        list_decisions: Optional[Callable[[], list[dict[str, Any]]]] = None,
        send_input: Optional[Callable[[str, str], dict[str, Any]]] = None,
        send_message: Optional[Callable[[dict[str, Any], str, str, str], dict[str, Any]]] = None,
        focus_session_fn: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
        interrupt_session_fn: Optional[Callable[[str], dict[str, Any]]] = None,
        create_session_fn: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
        answer_decision_fn: Optional[Callable[[str, str, str, str], dict[str, Any]]] = None,
        persona_status_fn: Optional[Callable[[], dict[str, Any]]] = None,
        persona_rebalance_fn: Optional[Callable[[], dict[str, Any]]] = None,
        os_control_fn: Optional[Callable[[str, dict[str, Any]], Optional[dict[str, Any]]]] = None,
        llm_classifier: Optional[
            Callable[
                [str, list[dict[str, Any]], list[dict[str, Any]], Optional[dict[str, Any]]],
                Optional[dict[str, Any]],
            ]
        ] = None,
        min_llm_confidence: float = DEFAULT_LLM_CONFIDENCE,
        target_store: Optional[ActiveTargetStore] = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._list_sessions = list_sessions
        self._list_decisions = list_decisions or (lambda: [])
        self._send_input = send_input
        self._send_message = send_message
        self._focus_session = focus_session_fn
        self._interrupt_session = interrupt_session_fn
        self._create_session = create_session_fn
        self._answer_decision = answer_decision_fn
        self._persona_status = persona_status_fn
        self._persona_rebalance = persona_rebalance_fn
        self._os_control_fn = os_control_fn
        self._llm_classifier = llm_classifier
        self._min_llm_confidence = float(min_llm_confidence)
        self._targets = target_store or ActiveTargetStore(now=now)
        self._now = now

    @property
    def targets(self) -> ActiveTargetStore:
        return self._targets

    # ── public entry point ──────────────────────────────────────────────────

    def route(
        self,
        text: str,
        *,
        surface: str = "voice",
        capture: str = "push-to-talk",
        speaker_verified: bool = False,
        media_playing: bool = False,
        authority: str = "owner",
        sender: str = "owner",
        can_focus_local: bool = True,
        context: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Route one utterance across live sessions and open decision cards."""
        raw = " ".join(str(text or "").split()).strip()
        if not raw:
            return self._reply(
                ok=False,
                kind="error",
                spoken="I didn't hear anything.",
                display="Empty utterance.",
                reason="empty",
            )

        ctx = context if isinstance(context, dict) else {}
        sessions = order_sessions(list(self._safe_sessions()))
        decisions = list(self._safe_decisions())
        is_owner = authority == "owner"

        # 1. Pending clarification follow-up ("one", "two", "cancel", or candidate name)
        pending = self._targets.get_clarification()
        if pending is not None:
            resolved = self._try_resolve_clarification(
                raw,
                pending,
                sessions=sessions,
                decisions=decisions,
                surface=surface,
                capture=capture,
                speaker_verified=speaker_verified,
                media_playing=media_playing,
                is_owner=is_owner,
                sender=sender,
                can_focus_local=can_focus_local,
                ctx=ctx,
            )
            if resolved is not None:
                return resolved

        # 2. Explicit escape to general assistant or fleet verbs ("gpu sleep", "ask aither ...")
        if _DELEGATE_RE.match(raw):
            return self._reply(
                ok=True,
                kind="delegate",
                spoken="",
                display="",
                reason="explicit-delegate",
            )

        # 3. Clear / unpin active session focus
        if _CLEAR_TARGET_RE.match(raw):
            self._targets.clear()
            return self._reply(
                ok=True,
                kind="switched",
                spoken="Cleared active session focus.",
                display=(
                    "Cleared active session focus. "
                    "Future unaddressed voice turns will use general mode."
                ),
                reason="target-cleared",
            )

        # 4. Instant overview / status queries (zero LLM latency)
        if _STATUS_RE.match(raw):
            return self._handle_status(sessions, decisions)

        # 4b. Persona-to-device home queries (read-only: owner and paired awconnect)
        if _PERSONA_HOMES_ALL_RE.match(raw):
            return self._handle_persona_homes(None)
        m_where = _PERSONA_WHERE_ONE_RE.match(raw)
        if m_where:
            persona_q = (m_where.group("persona_a") or m_where.group("persona_b") or "").strip()
            if persona_q:
                return self._handle_persona_homes(persona_q)

        # 4c. Persona rebalance across AitherMesh (owner-only + verified capture)
        m_rebal = _PERSONA_REBALANCE_RE.match(raw)
        if m_rebal:
            return self._handle_persona_rebalance(
                avoid_hint=(m_rebal.group("avoid") or "").strip(),
                capture=capture,
                speaker_verified=speaker_verified,
                media_playing=media_playing,
                is_owner=is_owner,
            )

        # 4d. Deterministic OS control / hotbar / context / model_route intents
        if _OS_CONTROL_RE.match(raw):
            os_res = self._handle_os_control(
                raw,
                surface=surface,
                capture=capture,
                speaker_verified=speaker_verified,
                media_playing=media_playing,
                is_owner=is_owner,
                ctx=ctx,
            )
            if os_res is not None:
                return os_res

        # 5. Open decision-card answer ("approve", "deny", "option 2")
        if decisions:
            card_res = self._try_decision_reply(
                raw,
                decisions,
                surface=surface,
                capture=capture,
                speaker_verified=speaker_verified,
                media_playing=media_playing,
                is_owner=is_owner,
                sender=sender,
            )
            if card_res is not None:
                return card_res

        # 6. Spawn a new managed session
        m_spawn = _SPAWN_RE.match(raw)
        if m_spawn:
            return self._handle_spawn(
                m_spawn,
                surface=surface,
                capture=capture,
                speaker_verified=speaker_verified,
                media_playing=media_playing,
                is_owner=is_owner,
                ctx=ctx,
            )

        # 7. Switch / focus / open / pin a session
        m_switch = _SWITCH_RE.match(raw)
        if m_switch:
            return self._handle_switch_or_focus(
                m_switch.group("verb"),
                m_switch.group("target"),
                sessions=sessions,
                surface=surface,
                is_owner=is_owner,
                can_focus_local=can_focus_local,
                ctx=ctx,
            )

        # 8. Interrupt / stop a session
        m_int = _INTERRUPT_RE.match(raw)
        if m_int:
            return self._handle_interrupt(
                (m_int.group("target") or "").strip(),
                sessions=sessions,
                capture=capture,
                speaker_verified=speaker_verified,
                media_playing=media_playing,
                is_owner=is_owner,
                ctx=ctx,
            )

        # 9. Explicitly addressed steer ("tell <target> to <msg>")
        for pat in _STEER_PATTERNS:
            m_steer = pat.match(raw)
            if m_steer:
                target_q = m_steer.group("target").strip()
                msg = m_steer.group("msg").strip()
                if target_q and msg:
                    return self._handle_explicit_steer(
                        target_q,
                        msg,
                        sessions=sessions,
                        surface=surface,
                        capture=capture,
                        speaker_verified=speaker_verified,
                        media_playing=media_playing,
                        is_owner=is_owner,
                        sender=sender,
                        ctx=ctx,
                    )

        # 10. Contextual follow-up
        #     (explicit UI focus -> pinned active target -> single waiting session)
        implicit_row, implicit_reason = self._resolve_implicit_target(sessions, ctx)
        if implicit_row is not None:
            return self._deliver_to_session(
                implicit_row,
                raw,
                surface=surface,
                capture=capture,
                speaker_verified=speaker_verified,
                media_playing=media_playing,
                is_owner=is_owner,
                sender=sender,
                match_reason=implicit_reason,
            )

        # 11. Local LLM intent fallback for messy paraphrases when sessions/cards are open
        if self._llm_classifier is not None and (sessions or decisions):
            llm_res = self._try_llm_fallback(
                raw,
                sessions=sessions,
                decisions=decisions,
                surface=surface,
                capture=capture,
                speaker_verified=speaker_verified,
                media_playing=media_playing,
                is_owner=is_owner,
                sender=sender,
                can_focus_local=can_focus_local,
                ctx=ctx,
            )
            if llm_res is not None:
                return llm_res

        # 12. Nothing targeted a specific session — delegate cleanly to Command / Chat
        return self._reply(
            ok=True,
            kind="delegate",
            spoken="",
            display="",
            reason="no-active-session-target",
        )

    def _try_llm_fallback(
        self,
        raw: str,
        *,
        sessions: list[dict[str, Any]],
        decisions: list[dict[str, Any]],
        surface: str,
        capture: str,
        speaker_verified: bool,
        media_playing: bool,
        is_owner: bool,
        sender: str,
        can_focus_local: bool,
        ctx: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        try:
            verdict = self._llm_classifier(raw, sessions, decisions, self._targets.get())  # type: ignore[misc]
        except Exception:
            return None
        if not isinstance(verdict, dict):
            return None
        try:
            conf = float(verdict.get("confidence") or 0.0)
        except (TypeError, ValueError):
            return None
        action = str(verdict.get("action") or "").strip().lower()
        if conf < self._min_llm_confidence or action in ("", "delegate"):
            return None

        target_id = str(verdict.get("target_id") or "").strip()
        msg = str(verdict.get("message") or "").strip() or raw

        if action == "status":
            return self._handle_status(sessions, decisions)

        if action == "decision_answer" and decisions:
            verified, why_cap = _capture_verified(capture, speaker_verified, media_playing)
            if not verified:
                return self._reply(
                    ok=False,
                    kind="needs_confirmation",
                    spoken=(
                        "I heard a decision reply on the open mic, "
                        "but use push-to-talk or click the card to confirm."
                    ),
                    display=(
                        "Refused LLM-classified decision reply from unverified "
                        f"capture ({why_cap}): {raw!r}"
                    ),
                    reason=f"unverified-capture:{why_cap}",
                )
            card = next((d for d in decisions if str(d.get("id") or "") == target_id), None)
            if card is None and len(decisions) == 1:
                card = decisions[0]
            if card is None:
                return None
            choice = str(verdict.get("choice") or "").strip().lower()
            is_deny = choice in ("deny", "reject", "no", "cancel", "decline")
            is_affirm = not is_deny and choice in ("approve", "allow", "yes", "ok", "accept", "")
            ord_num = parse_ordinal(choice)
            if not (is_affirm or is_deny or ord_num):
                # Direct key match on card options
                opts = card.get("options") if isinstance(card.get("options"), list) else []
                idx = next(
                    (
                        i + 1
                        for i, o in enumerate(opts)
                        if str(o.get("key") or "").lower() == choice
                    ),
                    None,
                )
                ord_num = idx
            return self._apply_decision_answer(
                card,
                raw,
                is_affirm=is_affirm,
                is_deny=is_deny,
                ord_num=ord_num,
                surface=surface,
                is_owner=is_owner,
                sender=sender,
            )

        if action == "spawn":
            harness = str(verdict.get("harness") or "claude").strip().lower()
            spawn_harness = harness if harness in KNOWN_HARNESSES else "claude"
            fake_match = _SPAWN_RE.match(f"start a new {spawn_harness} session to {msg}")
            if fake_match:
                return self._handle_spawn(
                    fake_match,
                    surface=surface,
                    capture=capture,
                    speaker_verified=speaker_verified,
                    media_playing=media_playing,
                    is_owner=is_owner,
                    ctx=ctx,
                )
            return None

        row = next((r for r in sessions if str(r.get("id") or "") == target_id), None)
        if row is None:
            return None
        if action in ("switch", "focus"):
            return self._handle_switch_or_focus(
                action,
                str(row.get("id") or ""),
                sessions=sessions,
                surface=surface,
                is_owner=is_owner,
                can_focus_local=can_focus_local,
                ctx=ctx,
            )
        if action == "interrupt":
            return self._handle_interrupt(
                str(row.get("id") or ""),
                sessions=sessions,
                capture=capture,
                speaker_verified=speaker_verified,
                media_playing=media_playing,
                is_owner=is_owner,
                ctx=ctx,
            )
        if action == "steer":
            return self._deliver_to_session(
                row,
                msg,
                surface=surface,
                capture=capture,
                speaker_verified=speaker_verified,
                media_playing=media_playing,
                is_owner=is_owner,
                sender=sender,
                match_reason="llm-classified",
            )
        return None

    # ── helpers ─────────────────────────────────────────────────────────────

    def _safe_sessions(self) -> list[dict[str, Any]]:
        try:
            rows = self._list_sessions()
            return [r for r in rows if isinstance(r, dict)]
        except Exception:
            return []

    def _safe_decisions(self) -> list[dict[str, Any]]:
        try:
            rows = self._list_decisions()
            return [
                r for r in rows if isinstance(r, dict) and str(r.get("status") or "open") == "open"
            ]
        except Exception:
            return []

    def _reply(
        self,
        *,
        ok: bool,
        kind: str,
        spoken: str,
        display: str,
        target_session: Optional[dict[str, Any]] = None,
        candidates: Optional[list[dict[str, Any]]] = None,
        action_result: Optional[dict[str, Any]] = None,
        reason: str = "",
    ) -> dict[str, Any]:
        return {
            "ok": ok,
            "kind": kind,
            "spoken_reply": spoken,
            "display_reply": display,
            "target_session": target_session,
            "active_target": self._targets.get(),
            "candidates": candidates or [],
            "action_result": action_result,
            "reason": reason,
        }

    def _pin_row(self, row: dict[str, Any], surface: str) -> dict[str, Any]:
        return self._targets.set(
            str(row.get("id") or ""),
            title=_short_label(row),
            harness=str(row.get("harness") or ""),
            cwd=str(row.get("cwd") or ""),
            surface=surface,
        )

    def _match_sessions(
        self,
        query: str,
        sessions: list[dict[str, Any]],
        ctx: dict[str, Any],
    ) -> list[tuple[float, dict[str, Any], list[str]]]:
        active = self._targets.get()
        active_id = str(active.get("session_id") or "") if active else ""
        focused_id = str(ctx.get("focused_session_id") or ctx.get("session_id") or "")
        cwd_hint = str(ctx.get("cwd") or "")
        scored: list[tuple[float, dict[str, Any], list[str]]] = []
        for idx, row in enumerate(sessions, start=1):
            sc, reasons = score_session(
                row,
                query,
                index_1based=idx,
                active_id=active_id,
                focused_id=focused_id,
                cwd_hint=cwd_hint,
            )
            if sc > 0.0:
                scored.append((sc, row, reasons))
        scored.sort(key=lambda item: (-item[0], _status_priority(str(item[1].get("status") or ""))))
        return scored

    def _is_ambiguous(self, scored: list[tuple[float, dict[str, Any], list[str]]]) -> bool:
        if len(scored) < 2:
            return False
        top, second = scored[0][0], scored[1][0]
        # Clear winner if top leads by >= 15 points or >= 25%
        return (top - second) < 15.0 and second >= top * 0.78

    def _resolve_implicit_target(
        self,
        sessions: list[dict[str, Any]],
        ctx: dict[str, Any],
    ) -> tuple[Optional[dict[str, Any]], str]:
        live = [r for r in sessions if str(r.get("status") or "") not in ENDED_STATUSES]
        by_id = {str(r.get("id") or ""): r for r in live}

        # 1. Explicit UI-selected session passed in request context
        ctx_sid = str(ctx.get("session_id") or "").strip()
        if ctx_sid and ctx_sid in by_id:
            return by_id[ctx_sid], "context-session-id"

        # 2. Sticky active voice target (if still live)
        active = self._targets.get()
        if active and str(active.get("session_id") or "") in by_id:
            return by_id[str(active["session_id"])], "active-target"

        # 3. Exactly ONE session currently waiting on the owner
        waiting = [r for r in live if str(r.get("status") or "") in WAITING_STATUSES]
        if len(waiting) == 1:
            return waiting[0], "single-waiting-session"

        return None, ""

    # ── intent handlers ─────────────────────────────────────────────────────

    def _handle_os_control(
        self,
        raw: str,
        *,
        surface: str,
        capture: str,
        speaker_verified: bool,
        media_playing: bool,
        is_owner: bool,
        ctx: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        if not is_owner:
            return self._reply(
                ok=False,
                kind="needs_owner",
                spoken="OS control changes require owner authority.",
                display=f"Scoped caller cannot execute OS control: {raw!r}",
                reason="os-control-owner-only",
            )
        verified, why_cap = _capture_verified(capture, speaker_verified, media_playing)
        if not verified:
            return self._reply(
                ok=False,
                kind="needs_confirmation",
                spoken="Use push-to-talk to change OS settings or controls.",
                display=f"Refused OS control from unverified capture ({why_cap}): {raw!r}",
                reason=f"unverified-capture:{why_cap}",
            )

        res: Optional[dict[str, Any]] = None
        if self._os_control_fn is not None:
            try:
                res = self._os_control_fn(raw, {"surface": surface, **ctx})
            except Exception as exc:
                return self._reply(
                    ok=False,
                    kind="error",
                    spoken=f"OS control failed: {exc}",
                    display=f"OS control failed for {raw!r}: {exc}",
                    reason="os-control-error",
                )
        else:
            try:
                from lib.core.os_control_bridge import dispatch_utterance

                res = dispatch_utterance(
                    raw,
                    tier=ctx.get("os_tier") or ctx.get("tier"),
                    session_id=str(ctx.get("session_id") or "voice"),
                )
            except Exception:
                return None

        if not isinstance(res, dict):
            return None
        spoken = str(res.get("spoken_reply") or "Applied.")
        return self._reply(
            ok=bool(res.get("ok", True)),
            kind="os_control",
            spoken=spoken,
            display=spoken,
            action_result=res,
            reason=f"os-control:{res.get('control_id') or 'applied'}",
        )

    def _handle_status(
        self,
        sessions: list[dict[str, Any]],
        decisions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        live = [r for r in sessions if str(r.get("status") or "") not in ENDED_STATUSES]
        working = [r for r in live if str(r.get("status") or "") in ("working", "busy")]
        waiting = [r for r in live if str(r.get("status") or "") in WAITING_STATUSES]
        idle = [r for r in live if str(r.get("status") or "") in ("idle", "ready", "starting")]
        active = self._targets.get()

        parts: list[str] = []
        if not live and not decisions:
            spoken = "No active sessions and no open decision cards right now."
            return self._reply(
                ok=True, kind="status", spoken=spoken, display=spoken, reason="status-empty"
            )

        if live:
            counts: list[str] = []
            if working:
                counts.append(f"{len(working)} working")
            if waiting:
                counts.append(f"{len(waiting)} waiting on you")
            if idle:
                counts.append(f"{len(idle)} idle")
            parts.append(
                f"{len(live)} active session{'s' if len(live) != 1 else ''}: {', '.join(counts)}."
            )
        else:
            parts.append("No active sessions.")

        if decisions:
            top_titles = ", ".join(str(d.get("title") or "untitled")[:50] for d in decisions[:2])
            parts.append(
                f"{len(decisions)} decision card{'s' if len(decisions) != 1 else ''} "
                f"waiting: {top_titles}."
            )

        if waiting:
            names = ", ".join(_short_label(r) for r in waiting[:3])
            parts.append(f"Needs attention: {names}.")
        elif working:
            names = ", ".join(_short_label(r) for r in working[:3])
            parts.append(f"Working: {names}.")

        if active and active.get("title"):
            parts.append(f"Voice focus is on {active['title']}.")

        spoken = " ".join(parts)
        lines = [spoken]
        for idx, r in enumerate(live[:10], start=1):
            lines.append(
                f"  {idx}. [{r.get('status') or '?'}] {r.get('harness') or '?'} — {_short_label(r)}"
            )
        for d in decisions[:5]:
            lines.append(f"  [card] {d.get('title') or d.get('id')}")
        return self._reply(
            ok=True,
            kind="status",
            spoken=spoken,
            display="\n".join(lines),
            action_result={
                "live_count": len(live),
                "working_count": len(working),
                "waiting_count": len(waiting),
                "idle_count": len(idle),
                "open_decisions": len(decisions),
            },
            reason="status",
        )

    def _handle_persona_homes(self, persona_query: Optional[str]) -> dict[str, Any]:
        """Answer persona-to-device placement queries for both owner and paired awconnect."""
        if self._persona_status is None:
            return self._reply(
                ok=False,
                kind="error",
                spoken="Persona placement is not configured in this daemon.",
                display="persona_status_fn is not configured.",
                reason="unwired",
            )
        try:
            snap = self._persona_status()
        except Exception as exc:
            return self._reply(
                ok=False,
                kind="error",
                spoken=f"Could not read persona homes: {exc}",
                display=f"Failed reading persona homes: {exc}",
                reason="persona-status-error",
            )
        snap_dict = snap if isinstance(snap, dict) else {}
        raw_assignments = snap_dict.get("assignments")
        assignments: dict[str, dict[str, Any]] = (
            {str(k): dict(v) for k, v in raw_assignments.items() if isinstance(v, dict)}
            if isinstance(raw_assignments, dict)
            else {}
        )
        raw_unassigned = snap_dict.get("unassigned")
        unassigned: dict[str, str] = (
            {str(k): str(v) for k, v in raw_unassigned.items()}
            if isinstance(raw_unassigned, dict)
            else {}
        )

        if persona_query:
            q_low = persona_query.strip().lower()
            matched_id = next((pid for pid in assignments if pid.lower() == q_low), None)
            if matched_id is not None:
                rec = assignments[matched_id]
                node_id = str(rec.get("node_id") or "unknown")
                engine = str(rec.get("voice_engine") or "").strip()
                tier = str(rec.get("effective_voice_tier") or "").strip()
                degraded = bool(rec.get("degraded"))
                deg_reason = str(rec.get("degraded_reason") or "").strip()
                voice_desc = f" using {engine}" if engine else (f" on {tier} voice" if tier else "")
                deg_desc = " in fallback mode" if degraded else ""
                spoken = f"{matched_id} is on {node_id}{voice_desc}{deg_desc}."
                detail_parts = [f"{matched_id} -> {node_id}"]
                if tier or engine:
                    detail_parts.append(f"voice: {' / '.join(p for p in (tier, engine) if p)}")
                if degraded:
                    detail_parts.append(f"degraded: {deg_reason or 'fallback'}")
                return self._reply(
                    ok=True,
                    kind="persona_homes",
                    spoken=spoken,
                    display=" · ".join(detail_parts),
                    action_result={
                        "found": True,
                        "persona_id": matched_id,
                        "assignment": rec,
                        "status": snap_dict,
                    },
                    reason="persona-home-found",
                )

            unassigned_id = next((pid for pid in unassigned if pid.lower() == q_low), None)
            if unassigned_id is not None:
                why = unassigned[unassigned_id] or "no eligible device"
                spoken = f"{unassigned_id} is currently unassigned ({why})."
                return self._reply(
                    ok=True,
                    kind="persona_homes",
                    spoken=spoken,
                    display=spoken,
                    action_result={
                        "found": False,
                        "persona_id": unassigned_id,
                        "unassigned_reason": why,
                        "status": snap_dict,
                    },
                    reason="persona-unassigned",
                )

            if assignments:
                known = ", ".join(sorted(assignments.keys())[:6])
                spoken = f"I don't see a device home for {persona_query}. Placed personas: {known}."
            else:
                spoken = (
                    f"No persona homes are assigned yet, so {persona_query} has no device home."
                )
            return self._reply(
                ok=True,
                kind="persona_homes",
                spoken=spoken,
                display=spoken,
                action_result={
                    "found": False,
                    "persona_id": persona_query,
                    "status": snap_dict,
                },
                reason="persona-not-found",
            )

        if not assignments and not unassigned:
            spoken = "No persona homes are assigned yet."
            return self._reply(
                ok=True,
                kind="persona_homes",
                spoken=spoken,
                display=spoken,
                action_result={"status": snap_dict, "assigned_count": 0},
                reason="persona-homes-empty",
            )

        ordered_items = sorted(assignments.items(), key=lambda kv: kv[0].lower())
        parts: list[str] = []
        if ordered_items:
            listed = ", ".join(
                f"{pid} on {rec.get('node_id') or '?'}" for pid, rec in ordered_items[:8]
            )
            if len(ordered_items) > 8:
                listed += f", and {len(ordered_items) - 8} more"
            parts.append(
                f"{len(ordered_items)} persona home{'s' if len(ordered_items) != 1 else ''}: "
                f"{listed}."
            )
        degraded_count = sum(1 for _pid, rec in ordered_items if rec.get("degraded"))
        if degraded_count:
            parts.append(f"{degraded_count} in fallback mode.")
        if unassigned:
            parts.append(f"{len(unassigned)} unassigned.")

        spoken = " ".join(parts)
        lines = [spoken]
        for pid, rec in ordered_items:
            node_id = str(rec.get("node_id") or "?")
            tier = str(rec.get("effective_voice_tier") or "")
            engine = str(rec.get("voice_engine") or "")
            meta = " / ".join(p for p in (tier, engine) if p)
            deg = (
                f" [fallback: {rec.get('degraded_reason') or 'degraded'}]"
                if rec.get("degraded")
                else ""
            )
            lines.append(f"  - {pid} -> {node_id}" + (f" ({meta})" if meta else "") + deg)
        for pid, why in sorted(unassigned.items(), key=lambda kv: kv[0].lower()):
            lines.append(f"  - {pid} -> unassigned ({why})")
        return self._reply(
            ok=True,
            kind="persona_homes",
            spoken=spoken,
            display="\n".join(lines),
            action_result={
                "assigned_count": len(ordered_items),
                "degraded_count": degraded_count,
                "unassigned_count": len(unassigned),
                "status": snap_dict,
            },
            reason="persona-homes",
        )

    def _handle_persona_rebalance(
        self,
        *,
        avoid_hint: str,
        capture: str,
        speaker_verified: bool,
        media_playing: bool,
        is_owner: bool,
    ) -> dict[str, Any]:
        """Rebalance persona homes across AitherMesh (owner-only + verified capture)."""
        if not is_owner:
            return self._reply(
                ok=False,
                kind="needs_owner",
                spoken="Rebalancing persona homes requires awdesk or awsh on this machine.",
                display="Scoped callers cannot rebalance persona homes.",
                reason="owner-only",
            )
        verified, why_cap = _capture_verified(capture, speaker_verified, media_playing)
        if not verified:
            return self._reply(
                ok=False,
                kind="needs_confirmation",
                spoken="Use push-to-talk to rebalance persona homes.",
                display=f"Refused persona rebalance from unverified capture ({why_cap}).",
                reason=f"unverified-capture:{why_cap}",
            )
        if self._persona_rebalance is None:
            return self._reply(
                ok=False,
                kind="error",
                spoken="Persona rebalancing is not wired in this daemon.",
                display="persona_rebalance_fn is not configured.",
                reason="unwired",
            )

        try:
            raw_result = self._persona_rebalance()
        except Exception as exc:
            return self._reply(
                ok=False,
                kind="error",
                spoken=f"Could not rebalance personas: {exc}",
                display=f"Failed to rebalance personas: {exc}",
                reason="rebalance-error",
            )

        if hasattr(raw_result, "to_dict") and callable(raw_result.to_dict):
            result_dict: dict[str, Any] = dict(raw_result.to_dict())
        elif isinstance(raw_result, dict):
            result_dict = dict(raw_result)
        else:
            result_dict = {}

        plan_dict = (
            result_dict.get("plan") if isinstance(result_dict.get("plan"), dict) else result_dict
        )
        raw_migs = (
            plan_dict.get("migrations") if isinstance(plan_dict.get("migrations"), list) else []
        )
        migrations: list[dict[str, Any]] = [
            (m.to_dict() if hasattr(m, "to_dict") and callable(m.to_dict) else dict(m))
            for m in raw_migs
            if isinstance(m, dict) or (hasattr(m, "to_dict") and callable(m.to_dict))
        ]

        status_dict = (
            result_dict.get("status") if isinstance(result_dict.get("status"), dict) else {}
        )
        raw_assignments = (
            status_dict.get("assignments")
            if isinstance(status_dict.get("assignments"), dict)
            else plan_dict.get("assignments")
        )
        assignments: dict[str, dict[str, Any]] = {}
        if isinstance(raw_assignments, dict):
            for pid, rec in raw_assignments.items():
                if hasattr(rec, "to_dict") and callable(rec.to_dict):
                    assignments[str(pid)] = dict(rec.to_dict())
                elif isinstance(rec, dict):
                    assignments[str(pid)] = dict(rec)

        kept = list(plan_dict.get("kept") or []) if isinstance(plan_dict.get("kept"), list) else []
        unassigned = (
            dict(plan_dict.get("unassigned") or {})
            if isinstance(plan_dict.get("unassigned"), dict)
            else {}
        )

        mig_count = len(migrations)
        mig_word = "migration" if mig_count == 1 else "migrations"
        placed_items = [
            (pid, str(rec.get("node_id") or ""))
            for pid, rec in sorted(assignments.items(), key=lambda kv: kv[0].lower())
            if rec.get("node_id")
        ]
        if placed_items:
            homes_str = ", ".join(f"{pid} on {nid}" for pid, nid in placed_items[:8])
            if len(placed_items) > 8:
                homes_str += f", and {len(placed_items) - 8} more"
            spoken = f"Rebalanced personas with {mig_count} {mig_word}. Homes: {homes_str}."
        else:
            spoken = f"Rebalanced personas with {mig_count} {mig_word}; no persona homes assigned."

        lines = [spoken]
        for m in migrations:
            lines.append(
                f"  [moved] {m.get('persona_id') or '?'}: "
                f"{m.get('from_node_id') or 'unassigned'} -> {m.get('to_node_id') or 'unassigned'}"
                + (f" ({m.get('reason')})" if m.get("reason") else "")
            )
        for pid, nid in placed_items:
            lines.append(f"  - {pid} -> {nid}")

        return self._reply(
            ok=True,
            kind="persona_rebalanced",
            spoken=spoken,
            display="\n".join(lines),
            action_result={
                "migration_count": mig_count,
                "migrations": migrations,
                "assignments": assignments,
                "kept": kept,
                "unassigned": unassigned,
                "avoid_hint": avoid_hint,
            },
            reason="persona-rebalanced",
        )

    def _try_decision_reply(
        self,
        raw: str,
        decisions: list[dict[str, Any]],
        *,
        surface: str,
        capture: str,
        speaker_verified: bool,
        media_playing: bool,
        is_owner: bool,
        sender: str,
    ) -> Optional[dict[str, Any]]:
        is_affirm = bool(_DECISION_AFFIRM_RE.match(raw))
        is_deny = bool(_DECISION_DENY_RE.match(raw))
        m_opt = _DECISION_OPTION_RE.match(raw)
        if not (is_affirm or is_deny or m_opt):
            return None

        # Fail-closed ambient mic protection (mirrors awdesk/electron/voice-card.cjs).
        verified, why_cap = _capture_verified(capture, speaker_verified, media_playing)
        if not verified:
            return self._reply(
                ok=False,
                kind="needs_confirmation",
                spoken=(
                    "I heard a decision reply on the open mic, "
                    "but use push-to-talk or click the card to confirm."
                ),
                display=f"Refused decision reply from unverified capture ({why_cap}): {raw!r}",
                reason=f"unverified-capture:{why_cap}",
            )

        if len(decisions) > 1:
            cands = [
                {
                    "id": str(d.get("id") or ""),
                    "title": str(d.get("title") or "decision"),
                    "kind": "decision",
                }
                for d in decisions[:4]
            ]
            self._targets.set_clarification(
                {
                    "action": "decision_answer",
                    "text": raw,
                    "candidates": cands,
                }
            )
            listed = "; ".join(f"{_SPOKEN_NUMS[i]}, {c['title'][:50]}" for i, c in enumerate(cands))
            spoken = f"Multiple decision cards are open: {listed}. Which one?"
            return self._reply(
                ok=True,
                kind="clarify",
                spoken=spoken,
                display=spoken,
                candidates=cands,
                reason="ambiguous-decision",
            )

        return self._apply_decision_answer(
            decisions[0],
            raw,
            is_affirm=is_affirm,
            is_deny=is_deny,
            ord_num=_ORDINALS.get(m_opt.group("ord").lower()) if m_opt else None,
            surface=surface,
            is_owner=is_owner,
            sender=sender,
        )

    def _apply_decision_answer(
        self,
        card: dict[str, Any],
        raw: str,
        *,
        is_affirm: bool,
        is_deny: bool,
        ord_num: Optional[int],
        surface: str,
        is_owner: bool,
        sender: str,
    ) -> dict[str, Any]:
        card_id = str(card.get("id") or "")
        title = str(card.get("title") or card_id)
        kind = str(card.get("kind") or "").lower()
        dedupe = str(card.get("dedupe_key") or "")
        if kind == "credential":
            return self._reply(
                ok=False,
                kind="needs_confirmation",
                spoken=f"The credential card for {title} requires the masked desktop prompt.",
                display=(
                    f"Credential card {card_id} cannot be answered by voice; "
                    "use the masked prompt."
                ),
                reason="credential-card",
            )
        if not is_owner and dedupe.startswith("awconnect-pair:"):
            return self._reply(
                ok=False,
                kind="needs_owner",
                spoken="Pairing cards can only be approved from the desktop or CLI.",
                display=f"Pairing card {card_id} is owner-only.",
                reason="pairing-owner-only",
            )

        options = card.get("options") if isinstance(card.get("options"), list) else []
        chosen: Optional[dict[str, Any]] = None
        if ord_num is not None and 1 <= ord_num <= len(options):
            chosen = options[ord_num - 1]
        elif is_affirm and options:
            chosen = (
                next((o for o in options if o.get("recommended")), None)
                or next(
                    (
                        o
                        for o in options
                        if str(o.get("key") or "") == str(card.get("default_key") or "")
                    ),
                    None,
                )
                or next(
                    (
                        o
                        for o in options
                        if re.search(
                            r"allow|approve|yes|ok|confirm",
                            str(o.get("key") or "") + " " + str(o.get("label") or ""),
                            re.I,
                        )
                    ),
                    None,
                )
                or options[0]
            )
        elif is_deny and options:
            chosen = next(
                (
                    o
                    for o in options
                    if re.search(
                        r"deny|reject|cancel|no|block|decline",
                        str(o.get("key") or "") + " " + str(o.get("label") or ""),
                        re.I,
                    )
                ),
                None,
            ) or (options[-1] if len(options) > 1 else None)

        if chosen is None:
            return self._reply(
                ok=False,
                kind="error",
                spoken=f"I couldn't match an option on {title}.",
                display=f"No matching option on card {card_id} for {raw!r}.",
                reason="no-matching-option",
            )

        choice_key = str(chosen.get("key") or "")
        choice_label = str(chosen.get("label") or choice_key)
        if self._answer_decision is None:
            return self._reply(
                ok=False,
                kind="error",
                spoken="Decision answering is not wired in this daemon.",
                display="answer_decision_fn is not configured.",
                reason="unwired",
            )

        try:
            res = self._answer_decision(card_id, choice_key, "", f"voice:{surface}")
        except Exception as exc:
            return self._reply(
                ok=False,
                kind="error",
                spoken=f"Could not answer {title}: {exc}",
                display=f"Failed answering card {card_id}: {exc}",
                reason="answer-error",
            )
        spoken = f"Answered {title} with {choice_label}."
        return self._reply(
            ok=True,
            kind="decision_answered",
            spoken=spoken,
            display=spoken,
            action_result={
                "card_id": card_id,
                "choice": choice_key,
                "label": choice_label,
                **(res if isinstance(res, dict) else {}),
            },
            reason="decision-answered",
        )

    def _handle_switch_or_focus(
        self,
        verb: str,
        target_q: str,
        *,
        sessions: list[dict[str, Any]],
        surface: str,
        is_owner: bool,
        can_focus_local: bool,
        ctx: dict[str, Any],
    ) -> dict[str, Any]:
        scored = self._match_sessions(target_q, sessions, ctx)
        if not scored:
            return self._reply(
                ok=False,
                kind="error",
                spoken=f"I couldn't find a session matching {target_q}.",
                display=f"No session matched {target_q!r}.",
                reason="target-not-found",
            )
        if self._is_ambiguous(scored):
            return self._ask_clarification(
                "focus" if verb.lower().startswith(("focus", "open", "show")) else "switch",
                target_q,
                scored,
            )

        row = scored[0][1]
        self._pin_row(row, surface)
        label = _short_label(row)
        wants_window = verb.lower().startswith(("focus", "open", "show"))
        if wants_window and is_owner and can_focus_local and self._focus_session is not None:
            actions = row.get("actions") if isinstance(row.get("actions"), dict) else {}
            if actions.get("focus"):
                fres = self._focus_session(row)
                if fres.get("ok"):
                    spoken = f"Focused {label}."
                    return self._reply(
                        ok=True,
                        kind="focused",
                        spoken=spoken,
                        display=(
                            f"Focused {label} "
                            f"({fres.get('detail') or fres.get('mode') or 'ok'})."
                        ),
                        target_session=_session_summary_dict(row),
                        action_result=fres,
                        reason="focused",
                    )
        spoken = f"Switched voice focus to {label}."
        return self._reply(
            ok=True,
            kind="switched",
            spoken=spoken,
            display=(
                f"Active voice target set to {label} "
                f"({row.get('harness') or '?'} · {row.get('id')})."
            ),
            target_session=_session_summary_dict(row),
            reason="switched",
        )

    def _handle_interrupt(
        self,
        target_q: str,
        *,
        sessions: list[dict[str, Any]],
        capture: str,
        speaker_verified: bool,
        media_playing: bool,
        is_owner: bool,
        ctx: dict[str, Any],
    ) -> dict[str, Any]:
        row: Optional[dict[str, Any]] = None
        if target_q and target_q.lower() not in ("it", "that", "this", "current", "active"):
            scored = self._match_sessions(target_q, sessions, ctx)
            if not scored:
                return self._reply(
                    ok=False,
                    kind="error",
                    spoken=f"I couldn't find a session matching {target_q}.",
                    display=f"No session matched {target_q!r}.",
                    reason="target-not-found",
                )
            if self._is_ambiguous(scored):
                return self._ask_clarification("interrupt", "", scored)
            row = scored[0][1]
        else:
            row, _ = self._resolve_implicit_target(sessions, ctx)
            if row is None:
                return self._reply(
                    ok=False,
                    kind="error",
                    spoken="No active session is focused to stop.",
                    display="Specify which session to interrupt, or switch to one first.",
                    reason="no-target",
                )

        if not is_owner:
            return self._reply(
                ok=False,
                kind="needs_owner",
                spoken="Stopping a session requires awdesk or awsh on this machine.",
                display="Scoped callers cannot interrupt coding sessions.",
                target_session=_session_summary_dict(row),
                reason="owner-only",
            )
        verified, why_cap = _capture_verified(capture, speaker_verified, media_playing)
        if not verified:
            return self._reply(
                ok=False,
                kind="needs_confirmation",
                spoken="Use push-to-talk to stop a running session.",
                display=f"Refused interrupt from unverified capture ({why_cap}).",
                target_session=_session_summary_dict(row),
                reason=f"unverified-capture:{why_cap}",
            )

        label = _short_label(row)
        actions = row.get("actions") if isinstance(row.get("actions"), dict) else {}
        if not actions.get("interrupt") or self._interrupt_session is None:
            why = (actions.get("why_not") or {}).get(
                "interrupt"
            ) or "this session cannot be interrupted remotely"
            return self._reply(
                ok=False,
                kind="error",
                spoken=f"Cannot interrupt {label}: {why}",
                display=f"Cannot interrupt {label}: {why}",
                target_session=_session_summary_dict(row),
                reason="interrupt-unavailable",
            )
        res = self._interrupt_session(str(row["id"]))
        spoken = f"Interrupted {label}."
        return self._reply(
            ok=True,
            kind="interrupted",
            spoken=spoken,
            display=spoken,
            target_session=_session_summary_dict(row),
            action_result=res,
            reason="interrupted",
        )

    def _handle_spawn(
        self,
        match: re.Match[str],
        *,
        surface: str,
        capture: str,
        speaker_verified: bool,
        media_playing: bool,
        is_owner: bool,
        ctx: dict[str, Any],
    ) -> dict[str, Any]:
        if not is_owner:
            return self._reply(
                ok=False,
                kind="needs_owner",
                spoken="Starting a new coding session requires awdesk or awsh on this machine.",
                display="Scoped callers cannot spawn coding sessions.",
                reason="owner-only",
            )
        verified, why_cap = _capture_verified(capture, speaker_verified, media_playing)
        if not verified:
            return self._reply(
                ok=False,
                kind="needs_confirmation",
                spoken="Use push-to-talk to start a new session.",
                display=f"Refused spawn from unverified capture ({why_cap}).",
                reason=f"unverified-capture:{why_cap}",
            )
        if self._create_session is None:
            return self._reply(
                ok=False,
                kind="error",
                spoken="Session creation is not wired in this daemon.",
                display="create_session_fn is not configured.",
                reason="unwired",
            )
        harness = (match.group("harness") or "claude").strip().lower()
        if harness not in KNOWN_HARNESSES:
            harness = "claude"
        cwd = (match.group("cwd") or str(ctx.get("cwd") or "")).strip()
        prompt = (match.group("prompt") or "").strip()
        try:
            created = self._create_session({"harness": harness, "cwd": cwd, "prompt": prompt})
        except Exception as exc:
            return self._reply(
                ok=False,
                kind="error",
                spoken=f"Could not start a {harness} session: {exc}",
                display=f"Failed to start {harness} session: {exc}",
                reason="spawn-error",
            )
        sid = str((created or {}).get("id") or "")
        title = str((created or {}).get("title") or f"{harness} {sid[:8]}")
        if sid:
            self._targets.set(sid, title=title, harness=harness, cwd=cwd, surface=surface)
        spoken = f"Started a new {harness} session." + (" Sent your task." if prompt else "")
        return self._reply(
            ok=True,
            kind="spawned",
            spoken=spoken,
            display=f"Started {harness} session {sid} ({title}).",
            target_session={"id": sid, "title": title, "harness": harness, "cwd": cwd},
            action_result=created if isinstance(created, dict) else {"id": sid},
            reason="spawned",
        )

    def _handle_explicit_steer(
        self,
        target_q: str,
        msg: str,
        *,
        sessions: list[dict[str, Any]],
        surface: str,
        capture: str,
        speaker_verified: bool,
        media_playing: bool,
        is_owner: bool,
        sender: str,
        ctx: dict[str, Any],
    ) -> dict[str, Any]:
        scored = self._match_sessions(target_q, sessions, ctx)
        if not scored:
            return self._reply(
                ok=False,
                kind="error",
                spoken=f"I couldn't find a session matching {target_q}.",
                display=f"No session matched {target_q!r}.",
                reason="target-not-found",
            )
        if self._is_ambiguous(scored):
            return self._ask_clarification("steer", msg, scored)

        return self._deliver_to_session(
            scored[0][1],
            msg,
            surface=surface,
            capture=capture,
            speaker_verified=speaker_verified,
            media_playing=media_playing,
            is_owner=is_owner,
            sender=sender,
            match_reason="explicit-target",
        )

    def _deliver_to_session(
        self,
        row: dict[str, Any],
        msg: str,
        *,
        surface: str,
        capture: str,
        speaker_verified: bool,
        media_playing: bool,
        is_owner: bool,
        sender: str,
        match_reason: str,
    ) -> dict[str, Any]:
        label = _short_label(row)
        summary = _session_summary_dict(row)
        if not is_owner:
            return self._reply(
                ok=False,
                kind="needs_owner",
                spoken=(
                    f"Use awdesk or awsh to steer {label}; "
                    "browser voice can check status and answer decision cards."
                ),
                display=f"Scoped caller cannot steer session {row.get('id')}.",
                target_session=summary,
                reason="owner-only",
            )
        verified, why_cap = _capture_verified(capture, speaker_verified, media_playing)
        if not verified:
            return self._reply(
                ok=False,
                kind="needs_confirmation",
                spoken=f"I heard that on the open mic — use push-to-talk to send it to {label}.",
                display=f"Refused steering {label} from unverified capture ({why_cap}): {msg!r}",
                target_session=summary,
                reason=f"unverified-capture:{why_cap}",
            )

        actions = row.get("actions") if isinstance(row.get("actions"), dict) else {}
        sid = str(row.get("id") or "")

        # Prefer Tier 1 (daemon PTY) when available,
        # else Tier 2 (steering mailbox: Claude & Antigravity).
        if actions.get("input") and self._send_input is not None:
            res = self._send_input(sid, msg)
            self._pin_row(row, surface)
            spoken = f"Sent directly to {label}."
            return self._reply(
                ok=True,
                kind="steered",
                spoken=spoken,
                display=f"Delivered immediately to {label} (pty): {msg}",
                target_session=summary,
                action_result={
                    "channel": "pty",
                    "landed_now": True,
                    **(res if isinstance(res, dict) else {}),
                },
                reason=f"steered:{match_reason}:pty",
            )

        if actions.get("message") and self._send_message is not None:
            res = self._send_message(row, msg, "owner", sender)
            self._pin_row(row, surface)
            spoken = f"Queued for {label} at its next turn."
            return self._reply(
                ok=True,
                kind="steered",
                spoken=spoken,
                display=(
                    f"Queued in steering mailbox for {label} "
                    f"({row.get('harness') or '?'}): {msg}"
                ),
                target_session=summary,
                action_result={
                    "channel": "mailbox",
                    "landed_now": False,
                    **(res if isinstance(res, dict) else {}),
                },
                reason=f"steered:{match_reason}:mailbox",
            )

        why = (
            (actions.get("why_not") or {}).get("message")
            or (actions.get("why_not") or {}).get("input")
            or "no delivery channel available"
        )
        return self._reply(
            ok=False,
            kind="error",
            spoken=f"I can't send to {label}: {why}",
            display=f"Cannot steer {label}: {why}",
            target_session=summary,
            reason="undeliverable",
        )

    def _ask_clarification(
        self,
        action: str,
        payload_text: str,
        scored: list[tuple[float, dict[str, Any], list[str]]],
    ) -> dict[str, Any]:
        top_rows = [row for _sc, row, _r in scored[:4]]
        cands = [
            {
                "id": str(r.get("id") or ""),
                "title": _short_label(r),
                "harness": str(r.get("harness") or ""),
                "status": str(r.get("status") or ""),
                "kind": "session",
            }
            for r in top_rows
        ]
        self._targets.set_clarification(
            {
                "action": action,
                "text": payload_text,
                "candidates": cands,
            }
        )
        listed = "; ".join(f"{_SPOKEN_NUMS[i]}, {c['title']}" for i, c in enumerate(cands))
        spoken = f"Which session did you mean? {listed}. Say a number."
        return self._reply(
            ok=True,
            kind="clarify",
            spoken=spoken,
            display=spoken,
            candidates=cands,
            reason=f"ambiguous:{action}",
        )

    def _try_resolve_clarification(
        self,
        raw: str,
        pending: dict[str, Any],
        *,
        sessions: list[dict[str, Any]],
        decisions: list[dict[str, Any]],
        surface: str,
        capture: str,
        speaker_verified: bool,
        media_playing: bool,
        is_owner: bool,
        sender: str,
        can_focus_local: bool,
        ctx: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        if _CANCEL_CLARIFY_RE.match(raw):
            self._targets.clear_clarification()
            return self._reply(
                ok=True,
                kind="switched",
                spoken="Cancelled.",
                display="Cancelled pending selection.",
                reason="clarify-cancelled",
            )

        cands = pending.get("candidates") if isinstance(pending.get("candidates"), list) else []
        if not cands:
            self._targets.clear_clarification()
            return None

        chosen: Optional[dict[str, Any]] = None
        ord_num = parse_ordinal(raw)
        if ord_num is not None and 1 <= ord_num <= len(cands):
            chosen = cands[ord_num - 1]
        else:
            q_toks = _tokens(raw)
            if q_toks and len(q_toks) <= 4:
                hits = [
                    c
                    for c in cands
                    if all(
                        t in _norm(str(c.get("title") or "") + " " + str(c.get("harness") or ""))
                        for t in q_toks
                    )
                ]
                if len(hits) == 1:
                    chosen = hits[0]

        if chosen is None:
            # The user moved on to a different request — clear stale clarification and route fresh.
            self._targets.clear_clarification()
            return None

        self._targets.clear_clarification()
        action = str(pending.get("action") or "")
        orig_text = str(pending.get("text") or "")

        if action == "decision_answer":
            card = next(
                (d for d in decisions if str(d.get("id") or "") == str(chosen.get("id") or "")),
                None,
            )
            if card is None:
                return self._reply(
                    ok=False,
                    kind="error",
                    spoken="That decision card is no longer open.",
                    display=f"Decision card {chosen.get('id')} is no longer open.",
                    reason="card-gone",
                )
            m_opt = _DECISION_OPTION_RE.match(orig_text)
            return self._apply_decision_answer(
                card,
                orig_text,
                is_affirm=bool(_DECISION_AFFIRM_RE.match(orig_text)),
                is_deny=bool(_DECISION_DENY_RE.match(orig_text)),
                ord_num=_ORDINALS.get(m_opt.group("ord").lower()) if m_opt else None,
                surface=surface,
                is_owner=is_owner,
                sender=sender,
            )

        row = next(
            (r for r in sessions if str(r.get("id") or "") == str(chosen.get("id") or "")), None
        )
        if row is None:
            return self._reply(
                ok=False,
                kind="error",
                spoken="That session is no longer available.",
                display=f"Session {chosen.get('id')} is no longer listed.",
                reason="session-gone",
            )
        if action == "steer":
            return self._deliver_to_session(
                row,
                orig_text,
                surface=surface,
                capture=capture,
                speaker_verified=speaker_verified,
                media_playing=media_playing,
                is_owner=is_owner,
                sender=sender,
                match_reason="clarified",
            )
        if action in ("switch", "focus"):
            return self._handle_switch_or_focus(
                action,
                str(row.get("id") or ""),
                sessions=sessions,
                surface=surface,
                is_owner=is_owner,
                can_focus_local=can_focus_local,
                ctx=ctx,
            )
        if action == "interrupt":
            return self._handle_interrupt(
                str(row.get("id") or ""),
                sessions=sessions,
                capture=capture,
                speaker_verified=speaker_verified,
                media_playing=media_playing,
                is_owner=is_owner,
                ctx=ctx,
            )
        return None
