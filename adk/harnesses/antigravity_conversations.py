"""Official Antigravity ConversationService client + Aither auto-triage / auto-archive.

Uses the documented Connect HTTP+JSON ``product.v1.ConversationService`` endpoint
exposed by the running Antigravity language server (``ANTIGRAVITY_LS_ADDRESS`` +
``ANTIGRAVITY_CSRF_TOKEN``) to:

- list and inspect local Antigravity conversations,
- give automated background sessions clear, scannable titles (instead of
  ``Six Pillars Reasoning Framework Guidelines``), and
- triage and auto-archive single-turn, completed/idle automated sessions while
  keeping human chats, active runs, pinned/starred items, and anything needing
  owner action unarchived and clearly prefixed (``[ACTION]`` / ``[FAIL]``).

Stdlib-only by design so ``antigravity_hooks.py`` can import this module under
``python3 -S`` with zero third-party dependencies.
"""

from __future__ import annotations

import datetime as _dt
import http.client
import json
import os
import re
import sqlite3
import urllib.parse
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

_SERVICE_PREFIX = "/product.v1.ConversationService"
_CONNECT_HEADERS = {
    "Content-Type": "application/json",
    "Connect-Protocol-Version": "1",
    "Connection": "close",
}

_FLAG_ON = frozenset({"1", "true", "yes", "on"})
_FLAG_OFF = frozenset({"0", "false", "no", "off"})
_AUTO_TAGS = frozenset({"automated", "awrise", "sidecar", "auto-triaged"})

_SESSION_CTX_RE = re.compile(r"<session-context>.*?</session-context>", re.S)
_USER_REQ_RE = re.compile(r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)[^>]*>", re.S)
_META_BLOCK_RE = re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.S)
_SETTINGS_BLOCK_RE = re.compile(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", re.S)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_TRIAGE_PREFIX_RE = re.compile(r"^\[(?:OK|IDLE|ACTION|FAIL|AUTO|awrise:[^\]]+)\]\s*", re.IGNORECASE)
_AWRISE_TAG_RE = re.compile(r"\[awrise:([A-Za-z0-9._-]+)\]", re.IGNORECASE)
_AUTO_TITLE_RE = re.compile(r"^\[(?:Auto|Sidecar)\]\s*(.+)$", re.IGNORECASE)
_AGENT_LEAD_RE = re.compile(
    r"^(aither|atlas|demi|demiurge|vera|hera|iris|saga|lyra|plutus|themis|athena|chaos|apollo)\b[:\s-]+",
    re.IGNORECASE,
)
_BOILERPLATE_RE = re.compile(
    r"(?:"
    r"\[local-first[^\]]*\]\s*"
    r"|IMPORTANT:\s*(?:Use\s+)?shell_exec\s+[^.\n]*\.\s*"
    r"|Use\s+shell_exec\s+[^.\n]*\.\s*"
    r"|Never\s+call\s+[^.\n]*:\s*"
    r"|Work\s+in\s+/\S+\.\s*"
    r"|1\)\s*"
    r")",
    re.IGNORECASE,
)

# Fail-closed action/failure indicators (checked against final assistant reply).
_FAIL_CI_RE = re.compile(
    r"(?:"
    r"\bCI\s+Status\b[^\n]*\bfailed\b"
    r"|\b[1-9]\d*\s+failed\b"
    r"|runner\s+image\s+drift"
    r"|Traceback\s*\(most\s+recent"
    r"|\bexit[_ ]code[:=\s]+[1-9]"
    r")",
    re.IGNORECASE,
)
_ACTION_RE = re.compile(
    r"(?:"
    r"owner\s+choice\s+required"
    r"|Decision\s+Card\s+`?d-[a-z0-9]+`?[^\n]*\bopen\b"
    r"|Active\s+Alerts\s+Recurring\s+2\+"
    r"|fleet\s+roll\s+REFUSED"
    r"|Action\s+required"
    r"|needs\s+(?:your|owner)\s+(?:approval|input|review|decision)"
    r"|\bunauthenticated\b"
    r"|\bBLOCKED\b"
    r")",
    re.IGNORECASE,
)
_IDLE_RE = re.compile(
    r"(?:"
    r"^\s*Idle\b"
    r"|status\*{0,2}(?:\s*[:=]\s*|\s+is\s+)[`\"']?idle[`\"']?"
    r"|No\s+users\s+or\s+roles\s+changed"
    r"|No\s+changes\s+and\s+no\s+errors"
    r"|^\s*No\s+changes\b"
    r"|no\s+PR\s+to\s+review"
    r"|no\s+PR\s+review\s+was\s+needed"
    r"|0\s+open\s+PRs\b[^\n]*(?:no\s+pending|0\s+`?claimable)"
    r"|nothing\s+to\s+do"
    r")",
    re.IGNORECASE,
)
_CLEAN_RE = re.compile(
    r"(?:"
    r"^\s*Done\s*[—–-]"
    r"|Editorial\s+cycle\s+complete"
    r"|^\s*Sent\s+the\s+3-bullet"
    r"|^\s*Created\s+\S+"
    r"|^\s*Updated\s+\S+"
    r"|^\s*Synthesized\s+\S+"
    r"|^\s*Open\s+PRs\s*\([^)]+\):\s*0\s+open\s+PRs"
    r"|^\s*Executed\s+[^\n]+Status\*\*:\s*`?idle"
    r")",
    re.IGNORECASE,
)


def _aither_home() -> Path:
    raw = os.environ.get("AITHER_HOME", "").strip()
    return Path(raw) if raw else Path.home() / ".aither"


def _antigravity_data_dir() -> Path:
    raw = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if raw:
        return Path(raw)
    return Path.home() / ".gemini" / "antigravity"


def triage_settings_path() -> Path:
    return _aither_home() / "settings" / "antigravity-triage.json"


def load_triage_settings() -> dict[str, Any]:
    """Load persisted auto-triage/auto-archive settings with env overrides."""
    settings: dict[str, Any] = {
        "auto_archive_clean": True,
        "retitle_automated": True,
        "keep_action_unarchived": True,
    }
    path = triage_settings_path()
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for key in list(settings):
                    if key in loaded and isinstance(loaded[key], bool):
                        settings[key] = loaded[key]
        except (OSError, ValueError):
            pass
    env_arch = os.environ.get("AITHER_ANTIGRAVITY_AUTO_ARCHIVE", "").strip().lower()
    if env_arch in _FLAG_ON:
        settings["auto_archive_clean"] = True
    elif env_arch in _FLAG_OFF:
        settings["auto_archive_clean"] = False
    env_title = os.environ.get("AITHER_ANTIGRAVITY_AUTO_RETITLE", "").strip().lower()
    if env_title in _FLAG_ON:
        settings["retitle_automated"] = True
    elif env_title in _FLAG_OFF:
        settings["retitle_automated"] = False
    return settings


def save_triage_settings(updates: dict[str, Any]) -> dict[str, Any]:
    """Persist auto-triage settings atomically under ~/.aither/settings/."""
    current = load_triage_settings()
    for key in ("auto_archive_clean", "retitle_automated", "keep_action_unarchived"):
        if key in updates and isinstance(updates[key], bool):
            current[key] = updates[key]
    path = triage_settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return current


# ------------------------------------------------------- ConversationService RPC


class ConversationServiceError(RuntimeError):
    """Raised when a ConversationService HTTP+JSON call fails."""


def _parse_host_port(address: str) -> tuple[str, int]:
    addr = (address or "").strip()
    if not addr:
        raise ConversationServiceError("ANTIGRAVITY_LS_ADDRESS is not set")
    if "://" not in addr:
        addr = f"http://{addr}"
    parsed = urllib.parse.urlsplit(addr)
    host = parsed.hostname or "127.0.0.1"
    if host == "localhost":
        host = "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return host, port


class ConversationServiceClient:
    """Thin stdlib client for Antigravity's official ``product.v1.ConversationService``."""

    def __init__(
        self,
        ls_address: Optional[str] = None,
        csrf_token: Optional[str] = None,
        *,
        timeout: float = 5.0,
    ) -> None:
        self.ls_address = (
            ls_address if ls_address is not None else os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
        ).strip()
        self.csrf_token = (
            csrf_token if csrf_token is not None else os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
        ).strip()
        self.timeout = float(timeout)

    @property
    def configured(self) -> bool:
        return bool(self.ls_address and self.csrf_token)

    def _call(self, method: str, payload: dict[str, Any], *, timeout: Optional[float] = None) -> dict[str, Any]:
        if not self.configured:
            raise ConversationServiceError(
                "ConversationService requires ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN"
            )
        host, port = _parse_host_port(self.ls_address)
        body = json.dumps(payload).encode("utf-8")
        headers = {
            **_CONNECT_HEADERS,
            "x-antigravity-csrf-token": self.csrf_token,
            "Content-Length": str(len(body)),
        }
        conn = http.client.HTTPConnection(host, port, timeout=timeout or self.timeout)
        try:
            conn.request("POST", f"{_SERVICE_PREFIX}/{method}", body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
        except OSError as exc:
            raise ConversationServiceError(f"{method} failed: {exc}") from exc
        finally:
            conn.close()
        if resp.status >= 400:
            snippet = raw.decode("utf-8", errors="replace")[:300]
            raise ConversationServiceError(f"{method} HTTP {resp.status}: {snippet}")
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise ConversationServiceError(f"{method} returned non-JSON: {exc}") from exc
        return data if isinstance(data, dict) else {}

    def get_conversation(self, conversation_id: str, *, timeout: Optional[float] = None) -> dict[str, Any]:
        return self._call("GetConversation", {"conversationId": conversation_id}, timeout=timeout)

    def list_conversations(
        self,
        *,
        page_size: int = 20,
        page_token: str = "",
        include_archived: bool = False,
        project_id: str = "",
        parent_conversation_id: Optional[str] = None,
        tags: Optional[list[str]] = None,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        req: dict[str, Any] = {
            "pageSize": max(1, min(int(page_size), 100)),
            "includeArchived": bool(include_archived),
        }
        if page_token:
            req["pageToken"] = page_token
        if project_id:
            req["projectId"] = project_id
        if parent_conversation_id is not None:
            req["parentConversationId"] = parent_conversation_id
        if tags:
            req["tags"] = list(tags)
        return self._call("ListConversations", req, timeout=timeout)

    def update_conversation(
        self,
        conversation_id: str,
        *,
        title: Optional[str] = None,
        archived: Optional[bool] = None,
        pinned: Optional[bool] = None,
        starred: Optional[bool] = None,
        tags: Optional[list[str]] = None,
        conversation_group_id: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        annotations: dict[str, Any] = {}
        if title is not None:
            annotations["title"] = title
        if archived is not None:
            annotations["archived"] = bool(archived)
        if pinned is not None:
            annotations["pinned"] = bool(pinned)
        if starred is not None:
            annotations["starred"] = bool(starred)
        if tags is not None:
            annotations["tags"] = list(tags)
        if conversation_group_id is not None:
            annotations["conversationGroupId"] = conversation_group_id
        if not annotations:
            return self.get_conversation(conversation_id, timeout=timeout)
        return self._call(
            "UpdateConversation",
            {"conversationId": conversation_id, "annotations": annotations},
            timeout=timeout,
        )


# ----------------------------------------------------------- transcript & triage


def clean_prompt_text(raw: str) -> str:
    """Strip Antigravity envelope tags, ``<session-context>``, and boilerplate."""
    text = _META_BLOCK_RE.sub("", raw or "")
    text = _SETTINGS_BLOCK_RE.sub("", text)
    text = _SESSION_CTX_RE.sub("", text)
    text = _USER_REQ_RE.sub("", text)
    text = " ".join(text.split()).strip()
    return text


def strip_markdown_summary(raw: str, max_len: int = 80) -> str:
    """Turn a markdown assistant reply into a single crisp summary fragment."""
    text = _MD_LINK_RE.sub(r"\1", raw or "")
    text = text.replace("`", "").replace("**", "").replace("### ", "").replace("## ", "")
    lines = [ln.strip(" -*•\t") for ln in text.splitlines() if ln.strip()]
    joined = " — ".join(lines[:2]) if lines else ""
    joined = " ".join(joined.split()).strip()
    if len(joined) <= max_len:
        return joined
    return joined[: max_len - 1].rstrip(" ,;:-") + "…"


def extract_job_label(task_text: str, current_title: str = "") -> str:
    """Infer a concise, consistent job/owner label for an automated session."""
    for src in (current_title, task_text):
        m = _AWRISE_TAG_RE.search(src or "")
        if m:
            return m.group(1)
    m_auto = _AUTO_TITLE_RE.match((current_title or "").strip())
    if m_auto:
        slug = re.sub(r"[^a-z0-9]+", "-", m_auto.group(1).lower()).strip("-")
        if slug:
            return slug[:28]

    low = (task_text or "").lower()
    agent = ""
    m_ag = _AGENT_LEAD_RE.match((task_text or "").strip())
    if m_ag:
        agent = m_ag.group(1).lower()
        if agent == "demiurge":
            agent = "demi"

    if "zeroauthy_sync_salescompel" in low:
        return "zeroauthy-sync"
    if "dispatch.next_pr" in low:
        return "aither-core-pr"
    if "dispatch.next_issue" in low:
        return "aither-core-issue"
    if "aither_core_swarm_triage.py" in low:
        return "aither-core-swarm"
    if "gh run list -r aitherium/aither-core" in low:
        return "aither-core-ci"
    if "gh pr list -r aitherium/aither-core" in low:
        return "aither-core-backlog"
    if "recent alert messages in relay #agents" in low:
        return "agents-alert-triage"
    if "editorial_calendar" in low or "plan_week" in low:
        return "editorial-social"
    if "tech/release wire digest" in low or ("git -c /opt/aither-core log" in low and "awrelay" in low):
        return "hera-wire"
    if "occupy saas" in low or "occupysaas" in low:
        return f"occupysaas-{agent}" if agent else "occupysaas"
    if "mirror_kalshi" in low:
        return "plutus-kalshi"
    if "competitive intel" in low and "aitherium/aitheros" in low:
        return "intel-triage"
    if agent:
        return f"{agent}-wake"
    return "auto"


def read_transcript_signals(transcript_path: Path) -> dict[str, Any]:
    """Extract step-0 prompt, user turn count, and final model response from transcript.jsonl."""
    result: dict[str, Any] = {
        "exists": False,
        "has_session_context": False,
        "user_turns": 0,
        "first_user_raw": "",
        "first_user_clean": "",
        "last_model_text": "",
    }
    if not transcript_path.is_file():
        return result
    result["exists"] = True
    try:
        lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return result

    for idx, ln in enumerate(lines):
        if not ln.strip():
            continue
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("type") == "USER_INPUT" and row.get("source") == "USER_EXPLICIT":
            result["user_turns"] += 1
            if result["user_turns"] == 1:
                raw = str(row.get("content") or "")
                result["first_user_raw"] = raw
                result["has_session_context"] = "<session-context>" in raw
                result["first_user_clean"] = clean_prompt_text(raw)
        if row.get("source") == "MODEL":
            txt = str(row.get("content") or "").strip()
            if txt:
                result["last_model_text"] = txt
    return result


@dataclass
class TriageDecision:
    conversation_id: str
    current_title: str
    proposed_title: str
    verdict: str  # idle | clean | action_needed | fail | running | human | unknown
    is_automated: bool
    human_touched: bool
    should_archive: bool
    should_retitle: bool
    job_label: str
    reason: str
    tags: list[str] = field(default_factory=list)
    user_turns: int = 0
    run_state: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_triaged_title(
    verdict: str,
    job_label: str,
    outcome_text: str,
    task_text: str,
    *,
    max_len: int = 96,
) -> str:
    """Format a scannable title like ``[OK · zeroauthy-sync] No changes (3 users)``."""
    badge_map = {
        "idle": "IDLE",
        "clean": "OK",
        "fail": "FAIL",
        "action_needed": "ACTION",
        "running": "AUTO",
        "unknown": "AUTO",
    }
    badge = badge_map.get(verdict, "AUTO")
    prefix = f"[{badge} · {job_label}]"
    budget = max(18, max_len - len(prefix) - 1)
    basis = outcome_text if verdict in ("idle", "clean", "fail", "action_needed", "unknown") and outcome_text else task_text
    # Strip boilerplate when falling back to task text.
    if basis == task_text:
        cleaned = _AGENT_LEAD_RE.sub("", basis.strip())
        for _ in range(4):
            nxt = _BOILERPLATE_RE.sub("", cleaned, count=1).strip()
            if nxt == cleaned:
                break
            cleaned = nxt
        snippet = strip_markdown_summary(cleaned, max_len=budget)
    else:
        snippet = strip_markdown_summary(basis, max_len=budget)
    return f"{prefix} {snippet}".strip() if snippet else prefix


def classify_conversation(
    conversation_id: str,
    *,
    conv: Optional[dict[str, Any]] = None,
    transcript_path: Optional[Path] = None,
    first_user_raw: Optional[str] = None,
    last_model_text: Optional[str] = None,
    user_turns: Optional[int] = None,
    self_conversation_id: str = "",
) -> TriageDecision:
    """Classify one Antigravity conversation with fail-closed safety guards."""
    conv = conv or {}
    ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
    st = conv.get("state") if isinstance(conv.get("state"), dict) else {}
    md = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}

    current_title = str(ann.get("title") or st.get("summary") or "").strip()
    run_state = str(st.get("runState") or "").strip()
    pinned = bool(ann.get("pinned"))
    starred = bool(ann.get("starred"))
    all_tags = {
        str(t).strip().lower()
        for t in (list(md.get("tags") or []) + list(ann.get("tags") or []))
        if str(t).strip()
    }

    if transcript_path is None:
        transcript_path = (
            _antigravity_data_dir()
            / "brain"
            / conversation_id
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )

    signals = read_transcript_signals(transcript_path) if first_user_raw is None else {
        "exists": True,
        "has_session_context": "<session-context>" in (first_user_raw or ""),
        "user_turns": 1 if user_turns is None else int(user_turns),
        "first_user_raw": first_user_raw or "",
        "first_user_clean": clean_prompt_text(first_user_raw or ""),
        "last_model_text": (last_model_text or "").strip(),
    }
    if user_turns is not None:
        signals["user_turns"] = int(user_turns)
    if last_model_text is not None and not signals["last_model_text"]:
        signals["last_model_text"] = last_model_text.strip()

    turns = int(signals.get("user_turns") or 0)
    task_clean = str(signals.get("first_user_clean") or "")
    final_reply = str(signals.get("last_model_text") or "")

    is_automated = bool(
        signals.get("has_session_context")
        or (all_tags & _AUTO_TAGS)
        or _AWRISE_TAG_RE.search(task_clean)
        or _AWRISE_TAG_RE.search(current_title)
        or _AUTO_TITLE_RE.match(current_title)
    )
    human_touched = bool(turns > 1 or pinned or starred or (self_conversation_id and conversation_id == self_conversation_id))
    job_label = extract_job_label(task_clean, current_title)

    if not is_automated:
        return TriageDecision(
            conversation_id=conversation_id,
            current_title=current_title,
            proposed_title=current_title,
            verdict="human",
            is_automated=False,
            human_touched=True,
            should_archive=False,
            should_retitle=False,
            job_label="",
            reason="human conversation",
            user_turns=turns,
            run_state=run_state,
        )

    if run_state and run_state != "RUN_STATE_IDLE":
        proposed = build_triaged_title("running", job_label, "", task_clean)
        needs_retitle = (
            not current_title
            or "six pillars" in current_title.lower()
            or "<session-context>" in current_title.lower()
        )
        return TriageDecision(
            conversation_id=conversation_id,
            current_title=current_title,
            proposed_title=proposed,
            verdict="running",
            is_automated=True,
            human_touched=human_touched,
            should_archive=False,
            should_retitle=needs_retitle and proposed != current_title,
            job_label=job_label,
            reason=f"active ({run_state})",
            tags=["automated"],
            user_turns=turns,
            run_state=run_state,
        )

    if human_touched:
        return TriageDecision(
            conversation_id=conversation_id,
            current_title=current_title,
            proposed_title=current_title,
            verdict="human",
            is_automated=True,
            human_touched=True,
            should_archive=False,
            should_retitle=False,
            job_label=job_label,
            reason=f"owner interacted (user_turns={turns}, pinned={pinned}, starred={starred})",
            user_turns=turns,
            run_state=run_state,
        )

    # Single-turn idle automated conversation: classify outcome fail-closed.
    if _FAIL_CI_RE.search(final_reply):
        verdict = "fail"
        reason = "detected CI/test failure or drift"
        should_archive = False
        tags = ["automated", "auto-triaged", "action-needed"]
    elif _ACTION_RE.search(final_reply):
        verdict = "action_needed"
        reason = "detected unresolved alert, block, or open decision"
        should_archive = False
        tags = ["automated", "auto-triaged", "action-needed"]
    elif _IDLE_RE.search(final_reply):
        verdict = "idle"
        reason = "clean no-op / idle wake"
        should_archive = True
        tags = ["automated", "auto-triaged", "idle"]
    elif _CLEAN_RE.search(final_reply):
        verdict = "clean"
        reason = "completed routine cleanly with no escalation"
        should_archive = True
        tags = ["automated", "auto-triaged", "clean"]
    else:
        verdict = "unknown"
        reason = "unclassified outcome (fail-closed: kept unarchived)"
        should_archive = False
        tags = ["automated", "auto-triaged"]

    proposed = build_triaged_title(verdict, job_label, final_reply, task_clean)
    return TriageDecision(
        conversation_id=conversation_id,
        current_title=current_title,
        proposed_title=proposed,
        verdict=verdict,
        is_automated=True,
        human_touched=False,
        should_archive=should_archive,
        should_retitle=bool(proposed and proposed != current_title),
        job_label=job_label,
        reason=reason,
        tags=tags,
        user_turns=turns,
        run_state=run_state or "RUN_STATE_IDLE",
    )


def discover_recent_conversation_ids(
    *,
    hours: float = 48.0,
    limit: int = 80,
    client: Optional[ConversationServiceClient] = None,
    include_archived: bool = False,
) -> list[str]:
    """Return top-level conversation IDs modified within ``hours`` (newest first).

    Reads the local ``conversation_summaries.db`` read-only when available so
    scanning dozens of conversations never stalls on huge-step threads, then
    falls back to ``ListConversations(pageSize=20)`` otherwise.
    """
    db_path = _antigravity_data_dir() / "conversation_summaries.db"
    if db_path.is_file():
        cutoff = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=float(hours))).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
            try:
                rows = conn.execute(
                    """
                    SELECT conversation_id
                    FROM conversation_summaries
                    WHERE parent_conversation_id = ''
                      AND last_modified_time >= ?
                    ORDER BY last_modified_time DESC
                    LIMIT ?
                    """,
                    (cutoff, int(limit)),
                ).fetchall()
                return [str(r[0]) for r in rows if r and r[0]]
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    if client is not None and client.configured:
        out: list[str] = []
        tok = ""
        while len(out) < limit:
            page = client.list_conversations(
                page_size=min(20, limit - len(out)),
                page_token=tok,
                include_archived=include_archived,
            )
            batch = page.get("conversations") or []
            for item in batch:
                cid = str(item.get("id") or "").strip()
                if cid:
                    out.append(cid)
            tok = str(page.get("nextPageToken") or "")
            if not tok or not batch:
                break
        return out
    return []


def triage_conversations(
    *,
    hours: float = 48.0,
    limit: int = 80,
    apply: bool = False,
    archive_clean: bool = True,
    retitle: bool = True,
    client: Optional[ConversationServiceClient] = None,
    conversation_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Triage recent unarchived Antigravity conversations via official ``ConversationService``.

    When ``apply=True``:
    - clean/idle single-turn automated runs are retitled (``[OK · ...]`` / ``[IDLE · ...]``),
      tagged, and archived (when ``archive_clean=True``);
    - failing/actionable automated runs are retitled (``[FAIL · ...]`` / ``[ACTION · ...]``)
      and kept UNARCHIVED so the owner sees them clearly;
    - human chats, multi-turn owner-steered sessions, active runs, and pinned/starred
      conversations are NEVER archived.
    """
    cli = client or ConversationServiceClient()
    if not cli.configured:
        return {
            "ok": False,
            "error": "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not set in this shell",
            "decisions": [],
        }

    self_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    ids = list(conversation_ids) if conversation_ids is not None else discover_recent_conversation_ids(
        hours=hours, limit=limit, client=cli
    )

    decisions: list[dict[str, Any]] = []
    archived_ids: list[str] = []
    retitled_ids: list[str] = []
    action_needed: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    skipped_archived = 0

    for cid in ids:
        try:
            conv = cli.get_conversation(cid)
        except ConversationServiceError as exc:
            errors.append({"conversation_id": cid, "error": str(exc)})
            continue
        ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
        if ann.get("archived"):
            skipped_archived += 1
            continue

        dec = classify_conversation(cid, conv=conv, self_conversation_id=self_cid)
        row = dec.to_dict()
        row["applied"] = False

        if dec.is_automated and not dec.human_touched and dec.verdict in ("idle", "clean", "fail", "action_needed", "unknown"):
            want_archive = bool(archive_clean and dec.should_archive)
            want_title = dec.proposed_title if (retitle and dec.should_retitle) else None
            if apply and (want_archive or want_title is not None):
                try:
                    cli.update_conversation(
                        cid,
                        title=want_title,
                        archived=True if want_archive else None,
                        tags=dec.tags or None,
                    )
                    row["applied"] = True
                    if want_archive:
                        archived_ids.append(cid)
                    if want_title is not None:
                        retitled_ids.append(cid)
                except ConversationServiceError as exc:
                    row["error"] = str(exc)
                    errors.append({"conversation_id": cid, "error": str(exc)})
            if dec.verdict in ("fail", "action_needed"):
                action_needed.append(row)
        decisions.append(row)

    return {
        "ok": True,
        "apply": bool(apply),
        "scanned": len(ids),
        "skipped_already_archived": skipped_archived,
        "unarchived_examined": len(decisions),
        "automated_count": sum(1 for d in decisions if d["is_automated"]),
        "archived_count": len(archived_ids),
        "retitled_count": len(retitled_ids),
        "action_needed_count": len(action_needed),
        "archived_ids": archived_ids,
        "retitled_ids": retitled_ids,
        "action_needed": action_needed,
        "decisions": decisions,
        "errors": errors,
    }


def auto_triage_single_conversation(
    conversation_id: str,
    *,
    event: str,
    prompt: str = "",
    report_text: str = "",
    transcript_path: Optional[Path] = None,
    fully_idle: bool = True,
    client: Optional[ConversationServiceClient] = None,
) -> dict[str, Any]:
    """Fail-soft hook helper called from ``antigravity_hooks.py`` on PreInvocation / Stop.

    - On ``PreInvocation``: if ``retitle_automated`` is enabled and the session is
      an automated prompt without a clean title, immediately sets a descriptive
      ``[AUTO · <label>] ...`` title via ``ConversationService``.
    - On ``Stop`` (when ``fully_idle=True``): classifies the completed single-turn
      automated session, sets a descriptive ``[OK]`` / ``[IDLE]`` / ``[ACTION]`` /
      ``[FAIL]`` title, and archives it when ``auto_archive_clean`` is enabled
      and the verdict is ``idle`` or ``clean``.
    """
    settings = load_triage_settings()
    cli = client or ConversationServiceClient(timeout=2.5)
    if not cli.configured or not conversation_id:
        return {"ok": False, "skipped": "unconfigured"}

    try:
        conv = cli.get_conversation(conversation_id, timeout=2.5)
    except ConversationServiceError as exc:
        return {"ok": False, "skipped": str(exc)}

    ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
    if ann.get("archived"):
        return {"ok": True, "skipped": "already_archived"}

    if event == "PreInvocation":
        if not settings.get("retitle_automated", True):
            return {"ok": True, "skipped": "retitle_disabled"}
        cur_title = str(ann.get("title") or "").strip()
        is_auto_prompt = bool(
            "<session-context>" in (prompt or "")
            or _AWRISE_TAG_RE.search(prompt or "")
            or _AUTO_TITLE_RE.match(cur_title)
        )
        if not is_auto_prompt:
            return {"ok": True, "skipped": "not_automated"}
        if cur_title and not cur_title.lower().startswith("six pillars") and "<session-context>" not in cur_title.lower():
            return {"ok": True, "skipped": "already_titled"}
        clean = clean_prompt_text(prompt)
        label = extract_job_label(clean, cur_title)
        proposed = build_triaged_title("running", label, "", clean)
        if not proposed:
            return {"ok": True, "skipped": "empty_title"}
        try:
            cli.update_conversation(conversation_id, title=proposed, tags=["automated"], timeout=2.5)
            return {"ok": True, "action": "retitled", "title": proposed}
        except ConversationServiceError as exc:
            return {"ok": False, "error": str(exc)}

    if event == "Stop":
        if not fully_idle:
            return {"ok": True, "skipped": "not_fully_idle"}
        # Force runState to IDLE for Stop evaluation since the LS transitions to IDLE right after Stop.
        conv_idle = {**conv, "state": {**(conv.get("state") or {}), "runState": "RUN_STATE_IDLE"}}
        dec = classify_conversation(
            conversation_id,
            conv=conv_idle,
            transcript_path=transcript_path,
            last_model_text=report_text or None,
        )
        if not dec.is_automated or dec.human_touched:
            return {"ok": True, "skipped": dec.reason, "verdict": dec.verdict}
        want_archive = bool(settings.get("auto_archive_clean", True) and dec.should_archive)
        want_title = dec.proposed_title if (settings.get("retitle_automated", True) and dec.should_retitle) else None
        if not want_archive and want_title is None:
            return {"ok": True, "skipped": "no_change", "verdict": dec.verdict}
        try:
            cli.update_conversation(
                conversation_id,
                title=want_title,
                archived=True if want_archive else None,
                tags=dec.tags or None,
                timeout=2.5,
            )
            return {
                "ok": True,
                "action": "archived" if want_archive else "retitled",
                "verdict": dec.verdict,
                "title": want_title or dec.current_title,
            }
        except ConversationServiceError as exc:
            return {"ok": False, "error": str(exc), "verdict": dec.verdict}

    return {"ok": True, "skipped": f"unhandled_event:{event}"}
