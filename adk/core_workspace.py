"""Unified first-party Core-8 Workspace client, write-gate, tool registry, and CLI.

Gives ``awdk``, ``awsh``, ``awcopilot``, and MCP agents one plain-and-simple,
pure-stdlib, fail-soft interface over all 8 AitherOS Core Pillars plus the
Virtual Phone Twin:

1. OS / Desk         — ``awdesk`` loopback bridge (``:47931``) + ``adk`` harness (``:8362``)
2. Browser           — ``Obscura`` MCP (``:3000``) / ``AitherBrowser`` (``:8132``)
3. Docs              — ``AitherOne`` local-first Office (``:8224``)
4. Files & Sync      — ``AitherStrata`` (``:9445``) + ``~/AitherDrive/`` + ``AitherOne`` sync
5. Calendar & Time   — ``awnix_calendar_store`` (SQLite ``calendar.sqlite`` or JSON ``calendar.json``)
6. Mail              — ``AitherMail`` (``:8205``) — outbound send strictly Decision-Card gated
7. Messenger / Room  — ``AitherRoom`` (``:8350`` / ``:8001`` / relay) — shared/broadcast writes gated
8. Native AI & Brain — ``AitherNexus`` (``:8225``) + ``awbrain`` + ``awm`` (``personal`` vs ``company:<tenant>``)
9. Phone Twin        — delegates cleanly to ``adk.desk_bridge.DeskBridgeClient``

Safety invariant (NON-NEGOTIABLE):
    All mutating external / destructive actions (sending outbound mail, posting
    to shared/company/broadcast rooms, deleting files, writing to shared company
    brain) enforce a fail-closed ``awbac`` / Decision-Card approval gate. They
    NEVER silently fire external writes without an explicitly verified approved
    ``confirm_decision_id``.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

DEFAULT_TIMEOUT_S = 2.0
MIN_TIMEOUT_S = 0.2
MAX_TIMEOUT_S = 10.0

DEFAULT_AWDESK_URL = "http://127.0.0.1:47931"
DEFAULT_ADK_URL = "http://127.0.0.1:8362"
DEFAULT_OBSCURA_URL = "http://127.0.0.1:3000"
DEFAULT_BROWSER_URL = "http://127.0.0.1:8132"
DEFAULT_AITHERONE_URL = "http://127.0.0.1:8224"
DEFAULT_STRATA_URL = "http://127.0.0.1:9445"
DEFAULT_AITHERMAIL_URL = "https://127.0.0.1:8202"
DEFAULT_ROOM_URL = "http://127.0.0.1:8350"
DEFAULT_ROOM_FALLBACK_URL = "http://127.0.0.1:8001"
DEFAULT_NEXUS_URL = "http://127.0.0.1:8225"

_EVENT_COLORS = ("#00E5FF", "#10B981", "#F59E0B", "#A78BFA", "#F472B6", "#FB7185")
_APPROVED_STATUSES = frozenset({"answered", "approved", "resolved"})
_APPROVED_ANSWERS = frozenset({"approve", "approve_once", "approve_send", "send", "allow", "yes"})
_PERSONAL_CHANNELS = frozenset({"personal", "self", "local-notes", "scratchpad"})
_TENANT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
_TIME_RE = re.compile(r"^\d{2}:\d{2}$")
_SSL_LOOPBACK = ssl._create_unverified_context()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clamp_timeout(raw: Optional[float], default: float = DEFAULT_TIMEOUT_S) -> float:
    try:
        val = float(default if raw is None else raw)
    except (TypeError, ValueError):
        val = default
    return max(MIN_TIMEOUT_S, min(MAX_TIMEOUT_S, val))


def _first_url(raw: str, default: str) -> str:
    for item in str(raw or "").split(","):
        cleaned = item.strip().rstrip("/")
        if cleaned:
            return cleaned
    return default.rstrip("/")


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def _harness_token() -> str:
    env_tok = (os.environ.get("AITHER_HARNESS_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    try:
        tok_path = Path.home() / ".aither" / "harness_token"
        if tok_path.is_file():
            return tok_path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        pass
    return ""


def _room_auth_token() -> str:
    env_tok = (os.environ.get("AITHER_ROOM_AUTH_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    try:
        auth_override = (os.environ.get("AITHER_ROOM_AUTH_FILE") or "").strip()
        auth_path = Path(auth_override).expanduser() if auth_override else (Path.home() / ".aither" / "room_auth.txt")
        if auth_path.is_file():
            return auth_path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        pass
    return ""


def _default_calendar_path() -> Path:
    override = (os.environ.get("AITHER_CALENDAR_PATH") or os.environ.get("AWNIX_CALENDAR_PATH") or "").strip()
    if override:
        return Path(override).expanduser()
    sqlite_path = Path.home() / ".local" / "state" / "awnix" / "calendar.sqlite"
    if sqlite_path.is_file():
        return sqlite_path
    json_path = Path.home() / ".local" / "share" / "awnix" / "calendar.json"
    if json_path.is_file():
        return json_path
    return sqlite_path


def _parse_brain_scope(scope: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Parse ``personal`` | ``company`` | ``company:<tenant>``.

    Returns ``(nexus_scope, tenant_id, error_message)``.
    """
    raw = str(scope or "personal").strip()
    if not raw:
        return "personal", None, None
    low = raw.lower()
    if low == "personal":
        return "personal", None, None
    if low == "company":
        return "company", None, None
    if low.startswith("company:"):
        tenant = raw.split(":", 1)[1].strip()
        if not tenant or not _TENANT_RE.match(tenant):
            return None, None, f"invalid company tenant slug {tenant!r}"
        return "company", tenant, None
    return None, None, f"invalid scope {raw!r} (expected 'personal', 'company', or 'company:<tenant>')"


@dataclass
class CoreWorkspaceConfig:
    """Endpoint and local-store configuration for Core-8 Workspace."""

    awdesk_url: str = field(
        default_factory=lambda: _first_url(
            os.environ.get("AWDESK_BRIDGE_URL") or os.environ.get("AWDESK_URL") or "",
            DEFAULT_AWDESK_URL,
        )
    )
    adk_url: str = field(
        default_factory=lambda: _first_url(
            os.environ.get("AITHER_HARNESS_URL") or "",
            DEFAULT_ADK_URL,
        )
    )
    obscura_url: str = field(
        default_factory=lambda: _first_url(
            os.environ.get("AITHER_OBSCURA_URL") or "",
            DEFAULT_OBSCURA_URL,
        )
    )
    browser_url: str = field(
        default_factory=lambda: _first_url(
            os.environ.get("AITHER_BROWSER_URL") or "",
            DEFAULT_BROWSER_URL,
        )
    )
    aitherone_url: str = field(
        default_factory=lambda: _first_url(
            os.environ.get("AITHERONE_URL") or "",
            DEFAULT_AITHERONE_URL,
        )
    )
    strata_url: str = field(
        default_factory=lambda: _first_url(
            os.environ.get("AITHER_STRATA_URL") or "",
            DEFAULT_STRATA_URL,
        )
    )
    aithermail_url: str = field(
        default_factory=lambda: _first_url(
            os.environ.get("AITHERMAIL_URL") or "",
            DEFAULT_AITHERMAIL_URL,
        )
    )
    room_url: str = field(
        default_factory=lambda: _first_url(
            os.environ.get("AITHER_ROOM_URL") or "",
            DEFAULT_ROOM_URL,
        )
    )
    room_fallback_url: str = field(
        default_factory=lambda: _first_url(
            os.environ.get("AITHER_NODE_URL") or "",
            DEFAULT_ROOM_FALLBACK_URL,
        )
    )
    nexus_url: str = field(
        default_factory=lambda: _first_url(
            os.environ.get("AITHER_NEXUS_URL") or "",
            DEFAULT_NEXUS_URL,
        )
    )
    decisions_url: str = field(
        default_factory=lambda: _first_url(
            os.environ.get("AITHER_DECISIONS_URL") or "",
            f"{DEFAULT_AWDESK_URL}/decisions",
        )
    )
    calendar_path: Path = field(default_factory=_default_calendar_path)
    drive_dir: Path = field(
        default_factory=lambda: Path(
            os.environ.get("AITHER_DRIVE_DIR") or str(Path.home() / "AitherDrive")
        ).expanduser()
    )
    timeout: float = field(
        default_factory=lambda: _clamp_timeout(
            os.environ.get("AITHER_CORE_TIMEOUT"),  # type: ignore[arg-type]
            DEFAULT_TIMEOUT_S,
        )
    )

    def __post_init__(self) -> None:
        self.calendar_path = Path(self.calendar_path).expanduser()
        self.drive_dir = Path(self.drive_dir).expanduser()
        self.timeout = _clamp_timeout(self.timeout, DEFAULT_TIMEOUT_S)
        for attr in (
            "awdesk_url",
            "adk_url",
            "obscura_url",
            "browser_url",
            "aitherone_url",
            "strata_url",
            "aithermail_url",
            "room_url",
            "room_fallback_url",
            "nexus_url",
            "decisions_url",
        ):
            setattr(self, attr, str(getattr(self, attr) or "").strip().rstrip("/"))


class _CalendarBackend:
    """Pure-stdlib calendar store supporting both ``awnix_calendar_store`` SQLite and JSON."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path).expanduser()

    @property
    def kind(self) -> str:
        return "json" if self.path.suffix.lower() == ".json" else "sqlite"

    # -- SQLite (matches awnix_calendar_store.py schema) ----------------------

    def _connect_sqlite(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=3.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=3000")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                date TEXT NOT NULL,
                start_time TEXT NOT NULL DEFAULT '',
                end_time TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                color TEXT NOT NULL DEFAULT '#00E5FF',
                remind_min INTEGER NOT NULL DEFAULT 10,
                reminded_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_date ON events(date, start_time);

            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                due_date TEXT NOT NULL DEFAULT '',
                priority TEXT NOT NULL DEFAULT 'med',
                done INTEGER NOT NULL DEFAULT 0,
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                completed_at TEXT NOT NULL DEFAULT ''
            );
            """
        )
        return conn

    # -- JSON (atomic read/write with identical event/task fields) ------------

    def _read_json_doc(self) -> Dict[str, Any]:
        if not self.path.is_file():
            return {"events": [], "tasks": []}
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return {"events": [e for e in raw if isinstance(e, dict)], "tasks": []}
        if not isinstance(raw, dict):
            return {"events": [], "tasks": []}
        events = raw.get("events")
        tasks = raw.get("tasks")
        return {
            "events": [e for e in events if isinstance(e, dict)] if isinstance(events, list) else [],
            "tasks": [t for t in tasks if isinstance(t, dict)] if isinstance(tasks, list) else [],
        }

    def _write_json_doc(self, doc: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, indent=2, sort_keys=False)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # -- Public store operations ----------------------------------------------

    def list_events(self, *, date: str = "", month: str = "", include_tasks: bool = False) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        clean_date = str(date or "").strip()
        clean_month = str(month or "").strip()
        if clean_date and not _DATE_RE.match(clean_date):
            raise ValueError("date must be YYYY-MM-DD")
        if clean_month and not _MONTH_RE.match(clean_month):
            raise ValueError("month must be YYYY-MM")

        if self.kind == "json":
            doc = self._read_json_doc()
            events = list(doc["events"])
            if clean_date:
                events = [e for e in events if str(e.get("date") or "") == clean_date]
            elif clean_month:
                events = [e for e in events if str(e.get("date") or "").startswith(clean_month)]
            events.sort(key=lambda e: (str(e.get("date") or ""), str(e.get("start_time") or ""), str(e.get("created_at") or "")))
            tasks = list(doc["tasks"]) if include_tasks else []
            return events, tasks

        with self._connect_sqlite() as conn:
            if clean_date:
                rows = conn.execute(
                    "SELECT * FROM events WHERE date = ? ORDER BY start_time ASC, created_at ASC",
                    (clean_date,),
                ).fetchall()
            elif clean_month:
                rows = conn.execute(
                    "SELECT * FROM events WHERE date LIKE ? ORDER BY date ASC, start_time ASC",
                    (f"{clean_month}%",),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events ORDER BY date ASC, start_time ASC, created_at ASC"
                ).fetchall()
            events = [dict(r) for r in rows]
            tasks: List[Dict[str, Any]] = []
            if include_tasks:
                trows = conn.execute(
                    "SELECT * FROM tasks ORDER BY done ASC, due_date ASC, created_at ASC"
                ).fetchall()
                tasks = [dict(r) for r in trows]
            return events, tasks

    def add_event(
        self,
        title: str,
        date: str,
        *,
        start_time: str = "",
        end_time: str = "",
        notes: str = "",
        color: str = "#00E5FF",
        remind_min: int = 10,
    ) -> Dict[str, Any]:
        clean_title = str(title or "").strip()
        clean_date = str(date or "").strip()
        if not clean_title:
            raise ValueError("Event title is required")
        if not _DATE_RE.match(clean_date):
            raise ValueError("Event date must be YYYY-MM-DD")
        datetime.strptime(clean_date, "%Y-%m-%d")

        st = str(start_time or "").strip()
        et = str(end_time or "").strip()
        for label, val in (("start_time", st), ("end_time", et)):
            if val:
                if not _TIME_RE.match(val):
                    raise ValueError(f"{label} must be HH:MM")
                hh, mm = int(val[:2]), int(val[3:5])
                if not (0 <= hh <= 23 and 0 <= mm <= 59):
                    raise ValueError(f"{label} out of range: {val}")

        col = color if color in _EVENT_COLORS else "#00E5FF"
        rmin = max(-1, min(1440, int(remind_min)))
        eid = f"ev_{uuid.uuid4().hex[:10]}"
        now_s = _now_iso()
        event = {
            "id": eid,
            "title": clean_title,
            "date": clean_date,
            "start_time": st,
            "end_time": et,
            "notes": str(notes or "").strip(),
            "color": col,
            "remind_min": rmin,
            "reminded_at": "",
            "created_at": now_s,
        }

        if self.kind == "json":
            doc = self._read_json_doc()
            doc["events"].append(event)
            self._write_json_doc(doc)
            return event

        with self._connect_sqlite() as conn:
            conn.execute(
                "INSERT INTO events (id, title, date, start_time, end_time, notes, color, remind_min, reminded_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?)",
                (
                    event["id"],
                    event["title"],
                    event["date"],
                    event["start_time"],
                    event["end_time"],
                    event["notes"],
                    event["color"],
                    event["remind_min"],
                    event["created_at"],
                ),
            )
            row = conn.execute("SELECT * FROM events WHERE id = ?", (eid,)).fetchone()
            return dict(row) if row is not None else event

    def summary(self) -> Dict[str, Any]:
        events, tasks = self.list_events(include_tasks=True)
        return {
            "exists": self.path.is_file(),
            "store_kind": self.kind,
            "store_path": str(self.path),
            "event_count": len(events),
            "task_count": len(tasks),
        }


class CoreWorkspaceClient:
    """Unified fail-soft pure-stdlib client over all 8 Core Pillars + Phone Twin."""

    def __init__(self, config: Optional[CoreWorkspaceConfig] = None) -> None:
        self.config = config or CoreWorkspaceConfig()

    # -- Pure-stdlib HTTP transport -------------------------------------------

    def _http_request(
        self,
        method: str,
        url: str,
        *,
        payload: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> Tuple[int, Any, str, float]:
        """Execute an HTTP request with strict timeout; NEVER raises.

        Returns ``(http_status, parsed_json_or_none, raw_text_or_error, latency_ms)``.
        ``http_status == 0`` indicates a network/connection/timeout error.
        """
        t0 = time.monotonic()
        eff_timeout = _clamp_timeout(timeout, self.config.timeout)
        hdrs: Dict[str, str] = {"Accept": "application/json"}
        data: Optional[bytes] = None
        if payload is not None:
            hdrs["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        if headers:
            hdrs.update(headers)

        req = urllib.request.Request(url, data=data, method=method.upper(), headers=hdrs)
        ctx = _SSL_LOOPBACK if (url.lower().startswith("https://") and _is_loopback_url(url)) else None

        try:
            with urllib.request.urlopen(req, timeout=eff_timeout, context=ctx) as resp:  # noqa: S310
                status = int(getattr(resp, "status", 200) or 200)
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, "code", 500) or 500)
            try:
                raw = exc.read().decode("utf-8", errors="replace")
            except Exception:
                raw = str(exc)
        except Exception as exc:
            ms = round((time.monotonic() - t0) * 1000.0, 1)
            return 0, None, f"{exc.__class__.__name__}: {exc}", ms

        ms = round((time.monotonic() - t0) * 1000.0, 1)
        parsed: Any = None
        if raw.strip():
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
        return status, parsed, raw, ms

    def _desk_bridge_transport(
        self,
        method: str,
        url: str,
        body: Optional[str],
        timeout: float,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, str]:
        """Stdlib transport passed to ``adk.desk_bridge.DeskBridgeClient``."""
        hdrs: Dict[str, str] = {"Accept": "application/json"}
        data: Optional[bytes] = None
        if body is not None:
            hdrs["Content-Type"] = "application/json"
            data = body.encode("utf-8")
        if method.upper() == "POST":
            tok = _harness_token()
            if tok:
                hdrs["Authorization"] = f"Bearer {tok}"
        if extra_headers:
            hdrs.update(extra_headers)
        req = urllib.request.Request(url, data=data, method=method.upper(), headers=hdrs)
        ctx = _SSL_LOOPBACK if (url.lower().startswith("https://") and _is_loopback_url(url)) else None
        eff_timeout = _clamp_timeout(min(timeout, self.config.timeout), self.config.timeout)
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout, context=ctx) as resp:  # noqa: S310
                return int(getattr(resp, "status", 200) or 200), resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read().decode("utf-8", errors="replace")
            except Exception:
                raw = str(exc)
            return int(getattr(exc, "code", 500) or 500), raw

    # -- Fail-closed awbac / Decision Card write gate -------------------------

    def _build_decision_card(
        self,
        *,
        action: str,
        pillar: str,
        title: str,
        summary: str,
        facts: List[str],
        urgency: str = "high",
        approve_label: str = "Approve Action",
        approve_consequence: str = "Execute the requested external write once",
    ) -> Dict[str, Any]:
        seed = f"{action}|{pillar}|{title}|{'|'.join(facts)}"
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        return {
            "id": f"dc-core8-{digest}",
            "title": title[:140],
            "kind": "decision",
            "urgency": urgency,
            "summary": summary[:400],
            "facts": facts[:12],
            "options": [
                {
                    "key": "deny",
                    "label": "Cancel / Deny",
                    "consequence": "Block the write and keep state unchanged",
                },
                {
                    "key": "approve",
                    "label": approve_label,
                    "consequence": approve_consequence,
                },
            ],
            "default": "deny",
            "dedupe_key": f"core8:{action}:{digest}",
            "subject": f"core-workspace:{pillar}",
            "agent": "core-workspace",
            "raised_by": "core-workspace",
            "via": "core-workspace",
            "action": action,
            "pillar": pillar,
            "created_at": _now_iso(),
        }

    def _verify_decision_approval(
        self,
        decision_id: str,
        *,
        expected_action: str = "",
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Fail-closed check that ``decision_id`` was explicitly approved for ``expected_action``."""
        clean_id = str(decision_id or "").strip()
        if not clean_id:
            return False, "missing confirm_decision_id", None

        quoted = urllib.parse.quote(clean_id, safe="")
        tok = _harness_token()
        auth_hdrs = {"Authorization": f"Bearer {tok}"} if tok else {}

        candidates: List[Tuple[str, Dict[str, str]]] = [
            (f"{self.config.decisions_url}/{quoted}", auth_hdrs),
        ]
        harness_dec = f"{self.config.adk_url}/decisions/{quoted}"
        if harness_dec != candidates[0][0]:
            candidates.append((harness_dec, auth_hdrs))

        card: Optional[Dict[str, Any]] = None
        for url, hdrs in candidates:
            st, parsed, _raw, _ms = self._http_request("GET", url, headers=hdrs)
            if st == 200 and isinstance(parsed, dict):
                cand = parsed.get("decision") if isinstance(parsed.get("decision"), dict) else parsed
                if isinstance(cand, dict) and (cand.get("id") == clean_id or "status" in cand or "answer" in cand):
                    card = cand
                    break

        # Fallback: GET /decisions list endpoint (e.g. awdesk read-only bridge)
        if card is None:
            st, parsed, _raw, _ms = self._http_request("GET", self.config.decisions_url, headers=auth_hdrs)
            if st == 200 and isinstance(parsed, dict) and isinstance(parsed.get("decisions"), list):
                for item in parsed["decisions"]:
                    if isinstance(item, dict) and str(item.get("id") or "") == clean_id:
                        card = item
                        break

        if card is None:
            return False, f"decision card {clean_id!r} could not be verified (not found or decision service unreachable)", None

        want_action = str(expected_action or "").strip()
        if want_action:
            card_action = str(card.get("action") or "").strip()
            if card_action and card_action != want_action:
                return (
                    False,
                    f"decision card {clean_id!r} action mismatch (card={card_action!r} != expected={want_action!r})",
                    card,
                )
            dedupe_key = str(card.get("dedupe_key") or "").strip()
            if dedupe_key.startswith("core8:"):
                parts = dedupe_key.split(":", 2)
                if len(parts) >= 2 and parts[1] and parts[1] != want_action:
                    return (
                        False,
                        f"decision card {clean_id!r} dedupe_key action mismatch (card={parts[1]!r} != expected={want_action!r})",
                        card,
                    )

        status_val = str(card.get("status") or "").strip().lower()
        answer_val = str(
            card.get("answer")
            or card.get("decision")
            or card.get("selected_option")
            or card.get("choice")
            or ""
        ).strip().lower()

        if status_val in _APPROVED_STATUSES and answer_val in _APPROVED_ANSWERS:
            return True, f"approved via decision card {clean_id} ({answer_val})", card
        if status_val in _APPROVED_STATUSES:
            return False, f"decision card {clean_id!r} was not approved (answer={answer_val!r})", card
        return False, f"decision card {clean_id!r} is not approved yet (status={status_val or 'unknown'})", card

    def _submit_decision_card(self, card: Dict[str, Any]) -> Tuple[bool, Dict[str, Any], str]:
        """Best-effort submission of a Decision Card to the configured decisions endpoint."""
        tok = _harness_token()
        hdrs = {"Authorization": f"Bearer {tok}"} if tok else {}
        st, parsed, raw, _ms = self._http_request(
            "POST", self.config.decisions_url, payload=card, headers=hdrs
        )
        if 200 <= st < 300:
            merged = dict(card)
            if isinstance(parsed, dict):
                remote = parsed.get("decision") if isinstance(parsed.get("decision"), dict) else parsed
                if isinstance(remote, dict) and remote.get("id"):
                    merged["id"] = str(remote["id"])
            return True, merged, f"submitted to {self.config.decisions_url} (HTTP {st})"
        note = f"{self.config.decisions_url} returned HTTP {st}" if st else raw
        return False, card, note

    def _enforce_write_gate(
        self,
        *,
        action: str,
        pillar: str,
        title: str,
        summary: str,
        facts: List[str],
        confirm_decision_id: str = "",
        approve_label: str = "Approve Action",
        approve_consequence: str = "Execute the requested external write once",
    ) -> Optional[Dict[str, Any]]:
        """Return ``None`` iff approved; otherwise return a fail-closed refusal payload."""
        clean_id = str(confirm_decision_id or "").strip()
        if clean_id:
            approved, why, _card = self._verify_decision_approval(clean_id, expected_action=action)
            if approved:
                return None
            card = self._build_decision_card(
                action=action,
                pillar=pillar,
                title=title,
                summary=summary,
                facts=facts,
                approve_label=approve_label,
                approve_consequence=approve_consequence,
            )
            return {
                "ok": False,
                "pillar": pillar,
                "status": "approval_required",
                "requires_approval": True,
                "action": action,
                "confirm_decision_id": clean_id,
                "reason": why,
                "decision_card": card,
            }

        card = self._build_decision_card(
            action=action,
            pillar=pillar,
            title=title,
            summary=summary,
            facts=facts,
            approve_label=approve_label,
            approve_consequence=approve_consequence,
        )
        submitted, final_card, note = self._submit_decision_card(card)
        final_card["submitted"] = submitted
        final_card["submission_note"] = note
        return {
            "ok": False,
            "pillar": pillar,
            "status": "approval_required",
            "requires_approval": True,
            "action": action,
            "reason": f"{action} requires explicit owner Decision Card approval (awbac write gate).",
            "decision_card": final_card,
            "next_step": f"Approve Decision Card {final_card['id']}, then retry with confirm_decision_id={final_card['id']!r}.",
        }

    # -- Pillar 1: OS / Desk + Full Core-8 Status -----------------------------

    def _probe_awdesk(self) -> Dict[str, Any]:
        url = f"{self.config.awdesk_url}/health"
        st, parsed, raw, ms = self._http_request("GET", url)
        ok = 200 <= st < 300
        return {
            "ok": ok,
            "pillar": "os",
            "service": "awdesk",
            "status": "online" if ok else "offline",
            "http_status": st,
            "url": url,
            "latency_ms": ms,
            "detail": parsed if isinstance(parsed, dict) else ({"error": raw[:200]} if not ok else {}),
        }

    def _probe_adk_harness(self) -> Dict[str, Any]:
        url = f"{self.config.adk_url}/health"
        st, parsed, raw, ms = self._http_request("GET", url)
        ok = 200 <= st < 300
        return {
            "ok": ok,
            "pillar": "os",
            "service": "adk-harness",
            "status": "online" if ok else "offline",
            "http_status": st,
            "url": url,
            "latency_ms": ms,
            "detail": parsed if isinstance(parsed, dict) else ({"error": raw[:200]} if not ok else {}),
        }

    def core_browser_status(self) -> Dict[str, Any]:
        """Pillar 2 (Browser): check local Obscura (:3000) and AitherBrowser (:8132) readiness."""
        obscura_mcp = f"{self.config.obscura_url}/mcp"
        st_o, parsed_o, raw_o, ms_o = self._http_request(
            "POST",
            obscura_mcp,
            payload={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "adk-core-workspace", "version": "0.1.0"},
                },
            },
        )
        obscura_ok = 200 <= st_o < 300
        obscura_url_used = obscura_mcp
        if not obscura_ok:
            st_h, parsed_h, raw_h, ms_h = self._http_request("GET", f"{self.config.obscura_url}/health")
            if 200 <= st_h < 300:
                obscura_ok = True
                st_o, parsed_o, raw_o, ms_o = st_h, parsed_h, raw_h, ms_h
                obscura_url_used = f"{self.config.obscura_url}/health"

        server_info: Dict[str, Any] = {}
        if isinstance(parsed_o, dict):
            res = parsed_o.get("result")
            if isinstance(res, dict) and isinstance(res.get("serverInfo"), dict):
                server_info = res["serverInfo"]

        obscura_doc = {
            "ok": obscura_ok,
            "service": "obscura",
            "status": "online" if obscura_ok else "offline",
            "http_status": st_o,
            "url": obscura_url_used,
            "latency_ms": ms_o,
            "server_info": server_info,
            "error": "" if obscura_ok else raw_o[:200],
        }

        ab_url = f"{self.config.browser_url}/health"
        st_b, parsed_b, raw_b, ms_b = self._http_request("GET", ab_url)
        ab_ok = 200 <= st_b < 300
        ab_doc = {
            "ok": ab_ok,
            "service": "aitherbrowser",
            "status": "online" if ab_ok else "offline",
            "http_status": st_b,
            "url": ab_url,
            "latency_ms": ms_b,
            "detail": parsed_b if isinstance(parsed_b, dict) else {},
            "error": "" if ab_ok else raw_b[:200],
        }

        active = "obscura" if obscura_ok else ("aitherbrowser" if ab_ok else "none")
        any_ok = obscura_ok or ab_ok
        return {
            "ok": any_ok,
            "pillar": "browser",
            "service": active if active != "none" else "obscura",
            "status": "online" if any_ok else "offline",
            "http_status": st_o if obscura_ok else (st_b if ab_ok else (st_o or st_b)),
            "url": obscura_url_used if obscura_ok else ab_url,
            "latency_ms": ms_o if obscura_ok else ms_b,
            "active_engine": active,
            "obscura": obscura_doc,
            "aitherbrowser": ab_doc,
        }

    def _probe_aitherone(self) -> Dict[str, Any]:
        for path in ("/api/health", "/api/one/status"):
            url = f"{self.config.aitherone_url}{path}"
            st, parsed, raw, ms = self._http_request("GET", url)
            if 200 <= st < 300:
                return {
                    "ok": True,
                    "pillar": "docs",
                    "service": "aitherone",
                    "status": "online",
                    "http_status": st,
                    "url": url,
                    "latency_ms": ms,
                    "detail": parsed if isinstance(parsed, dict) else {},
                }
        url = f"{self.config.aitherone_url}/api/health"
        return {
            "ok": False,
            "pillar": "docs",
            "service": "aitherone",
            "status": "offline",
            "http_status": st,
            "url": url,
            "latency_ms": ms,
            "error": raw[:200],
        }

    def _probe_strata(self) -> Dict[str, Any]:
        for path in ("/health", "/api/sync/status"):
            url = f"{self.config.strata_url}{path}"
            st, parsed, raw, ms = self._http_request("GET", url)
            if 200 <= st < 300:
                return {
                    "ok": True,
                    "pillar": "files",
                    "service": "strata",
                    "status": "online",
                    "http_status": st,
                    "url": url,
                    "latency_ms": ms,
                    "drive_dir": str(self.config.drive_dir),
                    "drive_exists": self.config.drive_dir.is_dir(),
                    "detail": parsed if isinstance(parsed, dict) else {},
                }
        return {
            "ok": False,
            "pillar": "files",
            "service": "strata",
            "status": "offline",
            "http_status": st,
            "url": f"{self.config.strata_url}/health",
            "latency_ms": ms,
            "drive_dir": str(self.config.drive_dir),
            "drive_exists": self.config.drive_dir.is_dir(),
            "error": raw[:200],
        }

    def _probe_calendar(self) -> Dict[str, Any]:
        t0 = time.monotonic()
        try:
            store = _CalendarBackend(self.config.calendar_path)
            info = store.summary()
            ms = round((time.monotonic() - t0) * 1000.0, 1)
            return {
                "ok": True,
                "pillar": "calendar",
                "service": "awnix-calendar",
                "status": "online",
                "http_status": 200,
                "url": f"file://{info['store_path']}",
                "latency_ms": ms,
                **info,
            }
        except Exception as exc:
            ms = round((time.monotonic() - t0) * 1000.0, 1)
            return {
                "ok": False,
                "pillar": "calendar",
                "service": "awnix-calendar",
                "status": "error",
                "http_status": 0,
                "url": f"file://{self.config.calendar_path}",
                "latency_ms": ms,
                "error": str(exc),
            }

    def _probe_mail(self) -> Dict[str, Any]:
        url = f"{self.config.aithermail_url}/health"
        st, parsed, raw, ms = self._http_request("GET", url)
        ok = 200 <= st < 300
        return {
            "ok": ok,
            "pillar": "mail",
            "service": "aithermail",
            "status": "online" if ok else "offline",
            "http_status": st,
            "url": url,
            "latency_ms": ms,
            "detail": parsed if isinstance(parsed, dict) else ({"error": raw[:200]} if not ok else {}),
        }

    def _probe_room(self) -> Dict[str, Any]:
        probes = [
            (f"{self.config.room_url}/healthz", "aitherroom", False),
            (f"{self.config.room_url}/health", "aitherroom", False),
        ]
        if self.config.room_fallback_url and self.config.room_fallback_url != self.config.room_url:
            probes.append((f"{self.config.room_fallback_url}/health", "aithernode-relay", True))
        last_st, last_raw, last_ms = 0, "unreachable", 0.0
        for url, svc, is_fallback in probes:
            st, parsed, raw, ms = self._http_request("GET", url)
            last_st, last_raw, last_ms = st, raw, ms
            if 200 <= st < 300:
                return {
                    "ok": True,
                    "pillar": "messenger",
                    "service": svc,
                    "status": "online",
                    "http_status": st,
                    "url": url,
                    "latency_ms": ms,
                    "fallback": is_fallback,
                    "detail": parsed if isinstance(parsed, dict) else {},
                }
        return {
            "ok": False,
            "pillar": "messenger",
            "service": "aitherroom",
            "status": "offline",
            "http_status": last_st,
            "url": f"{self.config.room_url}/healthz",
            "latency_ms": last_ms,
            "error": last_raw[:200],
        }

    def _probe_nexus(self) -> Dict[str, Any]:
        url = f"{self.config.nexus_url}/health"
        st, parsed, raw, ms = self._http_request("GET", url)
        ok = 200 <= st < 300
        return {
            "ok": ok,
            "pillar": "brain",
            "service": "aithernexus",
            "status": "online" if ok else "offline",
            "http_status": st,
            "url": url,
            "latency_ms": ms,
            "detail": parsed if isinstance(parsed, dict) else ({"error": raw[:200]} if not ok else {}),
        }

    def _probe_phone_twin_summary(self) -> Dict[str, Any]:
        """Compact Phone Twin readiness for ``core_status`` (omits large base64 QR SVGs)."""
        doc = self.core_phone_status()
        out = {
            "ok": bool(doc.get("ok")),
            "pillar": "phone_twin",
            "service": "phone-twin",
            "status": str(doc.get("status") or "offline"),
            "http_status": int(doc.get("http_status") or 0),
            "url": str(doc.get("url") or f"{self.config.awdesk_url}/phone/status"),
            "paired": bool(doc.get("paired")),
            "model": str(doc.get("model") or ""),
            "deviceId": str(doc.get("deviceId") or ""),
            "mirrorState": str(doc.get("mirrorState") or "stopped"),
            "appsCount": int(doc.get("appsCount") or 0),
            "notificationsCount": int(doc.get("notificationsCount") or 0),
            "via": str(doc.get("via") or "adk.desk_bridge"),
            "latency_ms": float(doc.get("latency_ms") or 0.0),
        }
        if not out["ok"] and doc.get("error"):
            out["error"] = str(doc["error"])
        return out

    def core_status(self) -> Dict[str, Any]:
        """Return a live health/readiness snapshot across all 8 Core Pillars + ADK + Phone Twin."""
        tasks: Dict[str, Callable[[], Dict[str, Any]]] = {
            "awdesk": self._probe_awdesk,
            "obscura": self.core_browser_status,
            "aitherone": self._probe_aitherone,
            "strata": self._probe_strata,
            "calendar": self._probe_calendar,
            "mail": self._probe_mail,
            "room": self._probe_room,
            "nexus": self._probe_nexus,
            "adk_harness": self._probe_adk_harness,
            "phone_twin": self._probe_phone_twin_summary,
        }
        services: Dict[str, Dict[str, Any]] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            futs = {name: pool.submit(fn) for name, fn in tasks.items()}
            for name, fut in futs.items():
                try:
                    services[name] = fut.result(timeout=self.config.timeout + 1.0)
                except Exception as exc:
                    services[name] = {
                        "ok": False,
                        "service": name,
                        "status": "error",
                        "http_status": 0,
                        "error": str(exc),
                    }

        pillars: Dict[str, Dict[str, Any]] = {
            "os": services["awdesk"],
            "browser": services["obscura"],
            "docs": services["aitherone"],
            "files": services["strata"],
            "calendar": services["calendar"],
            "mail": services["mail"],
            "messenger": services["room"],
            "brain": services["nexus"],
        }
        core8_online = sum(1 for v in pillars.values() if v.get("ok"))
        total_online = sum(1 for v in services.values() if v.get("ok"))
        overall = "ready" if core8_online == 8 else ("degraded" if core8_online > 0 else "offline")
        return {
            "ok": core8_online > 0,
            "pillar": "core",
            "status": overall,
            "checked_at": _now_iso(),
            "summary": {
                "core8_online": core8_online,
                "core8_total": 8,
                "services_online": total_online,
                "services_total": len(services),
            },
            "pillars": pillars,
            "services": services,
        }

    # -- Pillar 3: Docs (AitherOne :8224) -------------------------------------

    def core_docs_list(self, project: str = "aitherium", limit: int = 50) -> Dict[str, Any]:
        """List documents in AitherOne (:8224)."""
        proj = str(project or "aitherium").strip() or "aitherium"
        cap = max(1, min(200, int(limit)))
        url = f"{self.config.aitherone_url}/api/one/docs?project={urllib.parse.quote(proj, safe='')}"
        st, parsed, raw, ms = self._http_request("GET", url)
        if not (200 <= st < 300) or not isinstance(parsed, dict):
            return {
                "ok": False,
                "pillar": "docs",
                "status": "offline" if st == 0 else "error",
                "http_status": st,
                "project": proj,
                "docs": [],
                "count": 0,
                "latency_ms": ms,
                "error": (parsed.get("error") if isinstance(parsed, dict) else raw[:200]) or f"HTTP {st}",
            }
        docs = parsed.get("docs") if isinstance(parsed.get("docs"), list) else []
        docs = docs[:cap]
        return {
            "ok": True,
            "pillar": "docs",
            "status": "ok",
            "http_status": st,
            "project": str(parsed.get("project") or proj),
            "docs": docs,
            "count": len(docs),
            "latency_ms": ms,
        }

    def core_docs_read(self, doc_id: str) -> Dict[str, Any]:
        """Read one document (by id or slug) from AitherOne (:8224)."""
        clean_id = str(doc_id or "").strip()
        if not clean_id:
            return {"ok": False, "pillar": "docs", "status": "error", "error": "doc_id is required"}
        url = f"{self.config.aitherone_url}/api/one/docs/{urllib.parse.quote(clean_id, safe='')}"
        st, parsed, raw, ms = self._http_request("GET", url)
        if not (200 <= st < 300) or not isinstance(parsed, dict):
            return {
                "ok": False,
                "pillar": "docs",
                "status": "offline" if st == 0 else ("not_found" if st == 404 else "error"),
                "http_status": st,
                "doc_id": clean_id,
                "latency_ms": ms,
                "error": (parsed.get("error") if isinstance(parsed, dict) else raw[:200]) or f"HTTP {st}",
            }
        return {
            "ok": True,
            "pillar": "docs",
            "status": "ok",
            "http_status": st,
            "doc": parsed.get("doc") or parsed,
            "revisions": parsed.get("revisions") if isinstance(parsed.get("revisions"), list) else [],
            "latency_ms": ms,
        }

    def core_docs_save(
        self,
        title: str,
        content_md: str,
        *,
        doc_id: str = "",
        project: str = "aitherium",
        summary: str = "",
    ) -> Dict[str, Any]:
        """Create a new AitherOne document or update an existing one by ``doc_id``."""
        clean_title = str(title or "").strip()
        clean_id = str(doc_id or "").strip()
        if not clean_title and not clean_id:
            return {"ok": False, "pillar": "docs", "status": "error", "error": "title or doc_id is required"}
        if clean_id:
            url = f"{self.config.aitherone_url}/api/one/docs/{urllib.parse.quote(clean_id, safe='')}"
            payload: Dict[str, Any] = {"content_md": str(content_md)}
            if clean_title:
                payload["title"] = clean_title
            if summary:
                payload["summary"] = str(summary).strip()[:200]
            st, parsed, raw, ms = self._http_request("PATCH", url, payload=payload)
            action = "updated"
        else:
            url = f"{self.config.aitherone_url}/api/one/docs"
            payload = {
                "project": str(project or "aitherium").strip() or "aitherium",
                "title": clean_title,
                "content_md": str(content_md),
            }
            st, parsed, raw, ms = self._http_request("POST", url, payload=payload)
            action = "created"

        if not (200 <= st < 300) or not isinstance(parsed, dict):
            return {
                "ok": False,
                "pillar": "docs",
                "status": "offline" if st == 0 else "error",
                "http_status": st,
                "latency_ms": ms,
                "error": (parsed.get("error") if isinstance(parsed, dict) else raw[:200]) or f"HTTP {st}",
            }
        return {
            "ok": True,
            "pillar": "docs",
            "status": action,
            "http_status": st,
            "doc": parsed.get("doc") or parsed,
            "latency_ms": ms,
        }

    # -- Pillar 4: Files & Sync (AitherStrata :9445 + AitherOne + AitherDrive) -

    def core_files_list(self, path: str = "", limit: int = 100) -> Dict[str, Any]:
        """List files through AitherStrata (:9445/api/ls)."""
        target = str(path or "").strip()
        if not target:
            target = str(self.config.drive_dir if self.config.drive_dir.is_dir() else Path.home())
        cap = max(1, min(500, int(limit)))
        url = f"{self.config.strata_url}/api/ls?path={urllib.parse.quote(target, safe='/')}"
        st, parsed, raw, ms = self._http_request("GET", url)
        if not (200 <= st < 300) or not isinstance(parsed, dict):
            return {
                "ok": False,
                "pillar": "files",
                "status": "offline" if st == 0 else "error",
                "http_status": st,
                "path": target,
                "entries": [],
                "count": 0,
                "latency_ms": ms,
                "error": (parsed.get("error") if isinstance(parsed, dict) else raw[:200]) or f"HTTP {st}",
            }
        entries = parsed.get("entries") or parsed.get("items") or parsed.get("files") or []
        if not isinstance(entries, list):
            entries = []
        entries = entries[:cap]
        return {
            "ok": True,
            "pillar": "files",
            "status": "ok",
            "http_status": st,
            "path": str(parsed.get("path") or target),
            "parent": str(parsed.get("parent") or ""),
            "entries": entries,
            "count": len(entries),
            "latency_ms": ms,
        }

    def core_files_sync_status(self) -> Dict[str, Any]:
        """Query local-first sync state across AitherStrata (:9445), AitherOne (:8224), and ~/AitherDrive/."""
        st_s, parsed_s, raw_s, ms_s = self._http_request("GET", f"{self.config.strata_url}/api/sync/status")
        strata_ok = 200 <= st_s < 300
        if not strata_ok:
            st_sh, parsed_sh, _raw_sh, ms_sh = self._http_request("GET", f"{self.config.strata_url}/health")
            strata_doc: Dict[str, Any] = {
                "ok": 200 <= st_sh < 300,
                "http_status": st_s or st_sh,
                "sync_endpoint_ready": False,
                "health": parsed_sh if isinstance(parsed_sh, dict) else {},
                "latency_ms": ms_s,
                "note": raw_s[:160] if st_s else "strata unreachable",
            }
        else:
            strata_doc = {
                "ok": True,
                "http_status": st_s,
                "sync_endpoint_ready": True,
                "latency_ms": ms_s,
                "data": parsed_s if isinstance(parsed_s, dict) else {},
            }

        st_a, parsed_a, raw_a, ms_a = self._http_request("GET", f"{self.config.aitherone_url}/api/sync/status")
        if 200 <= st_a < 300 and isinstance(parsed_a, dict):
            aitherone_doc: Dict[str, Any] = {
                "ok": True,
                "http_status": st_a,
                "endpoint": "/api/sync/status",
                "latency_ms": ms_a,
                "data": parsed_a,
            }
        else:
            st_a2, parsed_a2, raw_a2, ms_a2 = self._http_request("GET", f"{self.config.aitherone_url}/api/one/sync/status")
            aitherone_doc = {
                "ok": 200 <= st_a2 < 300,
                "http_status": st_a2 or st_a,
                "endpoint": "/api/one/sync/status" if (200 <= st_a2 < 300) else "/api/sync/status",
                "latency_ms": ms_a2 if st_a2 else ms_a,
                "data": parsed_a2 if isinstance(parsed_a2, dict) else {},
                "error": "" if (200 <= st_a2 < 300) else (raw_a2 or raw_a)[:200],
            }

        drive_exists = self.config.drive_dir.is_dir()
        drive_files = 0
        if drive_exists:
            try:
                for _root, _dirs, files in os.walk(self.config.drive_dir):
                    drive_files += len(files)
                    if drive_files >= 5000:
                        break
            except OSError:
                pass

        any_ok = bool(strata_doc.get("ok") or aitherone_doc.get("ok") or drive_exists)
        return {
            "ok": any_ok,
            "pillar": "files",
            "status": "ok" if any_ok else "offline",
            "drive_dir": str(self.config.drive_dir),
            "drive_exists": drive_exists,
            "drive_file_count": drive_files,
            "strata": strata_doc,
            "aitherone": aitherone_doc,
        }

    def core_files_sync_now(self, scope: str = "") -> Dict[str, Any]:
        """Trigger a Core-8 local-first sync run via AitherOne ``POST /api/sync/run``.

        When ``scope`` is empty (default), omits ``scope`` from the request body so
        ``awnix-aitherone-server`` preserves each workspace's natural scope
        (``personal`` vs ``company:<tenant>``) and keeps O(changed) idempotency.
        """
        raw_scope = str(scope or "").strip()
        scope_label = ""
        payload: Dict[str, Any] = {}
        if raw_scope:
            norm_scope, tenant, err = _parse_brain_scope(raw_scope)
            if err:
                return {"ok": False, "pillar": "files", "status": "error", "error": err}
            scope_label = f"company:{tenant}" if (norm_scope == "company" and tenant) else (norm_scope or "personal")
            payload["scope"] = scope_label
        url = f"{self.config.aitherone_url}/api/sync/run"
        st, parsed, raw, ms = self._http_request(
            "POST",
            url,
            payload=payload,
            timeout=min(MAX_TIMEOUT_S, max(self.config.timeout, 3.0)),
        )
        if 200 <= st < 300:
            return {
                "ok": True,
                "pillar": "files",
                "status": "synced",
                "http_status": st,
                "scope": scope_label or "auto",
                "drive_dir": str(self.config.drive_dir),
                "result": parsed if isinstance(parsed, dict) else {"raw": raw[:300]},
                "latency_ms": ms,
            }
        return {
            "ok": False,
            "pillar": "files",
            "status": "offline" if st == 0 else ("not_available" if st == 404 else "error"),
            "http_status": st,
            "scope": scope_label or "auto",
            "url": url,
            "drive_dir": str(self.config.drive_dir),
            "latency_ms": ms,
            "error": (parsed.get("error") if isinstance(parsed, dict) else raw[:200]) or f"HTTP {st}",
        }

    def core_files_delete(
        self,
        path: str,
        *,
        confirm_decision_id: str = "",
        reason: str = "",
    ) -> Dict[str, Any]:
        """Delete/trash a file via AitherStrata — STRICTLY Decision-Card gated."""
        raw_path = str(path or "").strip()
        if not raw_path:
            return {"ok": False, "pillar": "files", "status": "error", "error": "path is required"}
        resolved = Path(raw_path).expanduser().resolve()
        home_res = Path.home().resolve()
        if resolved in (Path("/"), home_res):
            return {
                "ok": False,
                "pillar": "files",
                "status": "refused",
                "deleted": False,
                "error": f"refusing to delete protected root path: {resolved}",
            }

        gate = self._enforce_write_gate(
            action="files.delete",
            pillar="files",
            title=f"Delete file: {resolved.name}",
            summary=f"Move {resolved} to trash via AitherStrata.",
            facts=[
                f"Path: {resolved}",
                f"Reason: {str(reason or 'requested by agent').strip()[:200]}",
            ],
            confirm_decision_id=confirm_decision_id,
            approve_label="Approve File Delete",
            approve_consequence=f"Trash/delete {resolved}",
        )
        if gate is not None:
            gate["deleted"] = False
            gate["path"] = str(resolved)
            return gate

        url = f"{self.config.strata_url}/api/trash"
        st, parsed, raw, ms = self._http_request("POST", url, payload={"path": str(resolved)})
        if 200 <= st < 300:
            return {
                "ok": True,
                "pillar": "files",
                "status": "deleted",
                "deleted": True,
                "http_status": st,
                "path": str(resolved),
                "decision_id": confirm_decision_id,
                "response": parsed if isinstance(parsed, dict) else {"raw": raw[:200]},
                "latency_ms": ms,
            }
        return {
            "ok": False,
            "pillar": "files",
            "status": "offline" if st == 0 else "error",
            "deleted": False,
            "http_status": st,
            "path": str(resolved),
            "decision_id": confirm_decision_id,
            "latency_ms": ms,
            "error": (parsed.get("error") if isinstance(parsed, dict) else raw[:200]) or f"HTTP {st}",
        }

    # -- Pillar 5: Calendar & Time (awnix_calendar_store) ---------------------

    def core_calendar_list(
        self,
        *,
        date: str = "",
        month: str = "",
        include_tasks: bool = False,
    ) -> Dict[str, Any]:
        """List local calendar events (and optional tasks) from ``awnix_calendar_store``."""
        try:
            store = _CalendarBackend(self.config.calendar_path)
            events, tasks = store.list_events(date=date, month=month, include_tasks=include_tasks)
            out: Dict[str, Any] = {
                "ok": True,
                "pillar": "calendar",
                "status": "ok",
                "store_kind": store.kind,
                "store_path": str(store.path),
                "events": events,
                "count": len(events),
            }
            if include_tasks:
                out["tasks"] = tasks
                out["task_count"] = len(tasks)
            return out
        except Exception as exc:
            return {
                "ok": False,
                "pillar": "calendar",
                "status": "error",
                "store_path": str(self.config.calendar_path),
                "events": [],
                "count": 0,
                "error": str(exc),
            }

    def core_calendar_add_event(
        self,
        title: str,
        date: str,
        *,
        start_time: str = "",
        end_time: str = "",
        notes: str = "",
        color: str = "#00E5FF",
        remind_min: int = 10,
    ) -> Dict[str, Any]:
        """Add an event to the local ``awnix_calendar_store`` (SQLite or JSON)."""
        try:
            store = _CalendarBackend(self.config.calendar_path)
            ev = store.add_event(
                title=title,
                date=date,
                start_time=start_time,
                end_time=end_time,
                notes=notes,
                color=color,
                remind_min=remind_min,
            )
            return {
                "ok": True,
                "pillar": "calendar",
                "status": "created",
                "store_kind": store.kind,
                "store_path": str(store.path),
                "event": ev,
            }
        except Exception as exc:
            return {
                "ok": False,
                "pillar": "calendar",
                "status": "error",
                "store_path": str(self.config.calendar_path),
                "error": str(exc),
            }

    # -- Pillar 6: Mail (AitherMail :8205 — outbound send strictly gated) -----

    def core_mail_status(self) -> Dict[str, Any]:
        """Check AitherMail (:8205) health and inbox stats."""
        health = self._probe_mail()
        st, parsed, _raw, _ms = self._http_request("GET", f"{self.config.aithermail_url}/mail/stats")
        health["stats"] = parsed if (200 <= st < 300 and isinstance(parsed, dict)) else {}
        return health

    def core_mail_inbox(
        self,
        *,
        limit: int = 20,
        unread_only: bool = False,
        category: str = "",
    ) -> Dict[str, Any]:
        """Read inbox messages from AitherMail (:8205/mail/inbox)."""
        cap = max(1, min(200, int(limit)))
        params = [f"limit={cap}"]
        if unread_only:
            params.append("unread_only=true")
        if str(category or "").strip():
            params.append(f"category={urllib.parse.quote(str(category).strip(), safe='')}")
        url = f"{self.config.aithermail_url}/mail/inbox?{'&'.join(params)}"
        st, parsed, raw, ms = self._http_request("GET", url)
        if not (200 <= st < 300) or not isinstance(parsed, dict):
            return {
                "ok": False,
                "pillar": "mail",
                "status": "offline" if st == 0 else "error",
                "http_status": st,
                "messages": [],
                "count": 0,
                "latency_ms": ms,
                "error": (parsed.get("error") if isinstance(parsed, dict) else raw[:200]) or f"HTTP {st}",
            }
        msgs = parsed.get("messages") if isinstance(parsed.get("messages"), list) else []
        return {
            "ok": True,
            "pillar": "mail",
            "status": "ok",
            "http_status": st,
            "messages": msgs,
            "count": len(msgs),
            "latency_ms": ms,
        }

    def core_mail_search(self, query: str, *, limit: int = 20) -> Dict[str, Any]:
        """Search local AitherMail inbox messages (case-insensitive substring match)."""
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "pillar": "mail", "status": "error", "messages": [], "count": 0, "error": "query is required"}
        inbox = self.core_mail_inbox(limit=200)
        if not inbox.get("ok"):
            return {
                "ok": False,
                "pillar": "mail",
                "status": inbox.get("status", "offline"),
                "query": q,
                "messages": [],
                "count": 0,
                "error": inbox.get("error", "mail offline"),
            }
        needle = q.lower()
        cap = max(1, min(200, int(limit)))
        hits: List[Dict[str, Any]] = []
        for msg in inbox.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            hay = " ".join(
                str(msg.get(k) or "")
                for k in ("subject", "body", "sender", "from", "to", "category", "sender_agent")
            ).lower()
            tags = " ".join(str(t) for t in (msg.get("tags") or [])).lower() if isinstance(msg.get("tags"), list) else ""
            if needle in hay or needle in tags:
                hits.append(msg)
                if len(hits) >= cap:
                    break
        return {
            "ok": True,
            "pillar": "mail",
            "status": "ok",
            "query": q,
            "messages": hits,
            "count": len(hits),
        }

    def core_mail_draft(
        self,
        to: str,
        subject: str,
        body: str,
        *,
        category: str = "outbound",
        priority: str = "normal",
    ) -> Dict[str, Any]:
        """Prepare a safe unsent email draft + Decision Card proposal (NEVER sends mail)."""
        clean_to = str(to or "").strip()
        clean_subj = str(subject or "").strip()
        clean_body = str(body or "")
        if not clean_to:
            return {"ok": False, "pillar": "mail", "status": "error", "sent": False, "error": "recipient 'to' is required"}
        if not clean_subj:
            return {"ok": False, "pillar": "mail", "status": "error", "sent": False, "error": "subject is required"}

        digest = hashlib.sha256(f"{clean_to}|{clean_subj}|{clean_body}".encode("utf-8")).hexdigest()[:12]
        draft_id = f"draft_{digest}"
        preview = " ".join(clean_body.split())[:220]
        card = self._build_decision_card(
            action="mail.send",
            pillar="mail",
            title=f"Send email to {clean_to}: {clean_subj[:60]}",
            summary=f"Approve outbound email via AitherMail to {clean_to}.",
            facts=[
                f"To: {clean_to}",
                f"Subject: {clean_subj[:140]}",
                f"Category: {category} | Priority: {priority}",
                f"Preview: {preview}",
                f"Draft ID: {draft_id}",
            ],
            approve_label="Approve & Send Email",
            approve_consequence=f"Deliver outbound email to {clean_to} via AitherMail",
        )
        return {
            "ok": True,
            "pillar": "mail",
            "status": "draft_created",
            "sent": False,
            "requires_approval_to_send": True,
            "draft": {
                "id": draft_id,
                "to": clean_to,
                "subject": clean_subj,
                "body": clean_body,
                "category": category,
                "priority": priority,
                "created_at": _now_iso(),
            },
            "decision_card": card,
        }

    def core_mail_send(
        self,
        to: str,
        subject: str,
        body: str,
        *,
        confirm_decision_id: str = "",
        category: str = "outbound",
        priority: str = "normal",
        channels: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Send email via AitherMail — STRICTLY fail-closed Decision Card gated.

        NEVER sends mail without a verified approved ``confirm_decision_id``.
        """
        clean_to = str(to or "").strip()
        clean_subj = str(subject or "").strip()
        clean_body = str(body or "")
        if not clean_to:
            return {"ok": False, "pillar": "mail", "status": "error", "sent": False, "error": "recipient 'to' is required"}
        if not clean_subj:
            return {"ok": False, "pillar": "mail", "status": "error", "sent": False, "error": "subject is required"}

        preview = " ".join(clean_body.split())[:220]
        gate = self._enforce_write_gate(
            action="mail.send",
            pillar="mail",
            title=f"Send email to {clean_to}: {clean_subj[:60]}",
            summary=f"Outbound email to {clean_to} requires explicit approval before delivery.",
            facts=[
                f"To: {clean_to}",
                f"Subject: {clean_subj[:140]}",
                f"Category: {category} | Priority: {priority}",
                f"Preview: {preview}",
            ],
            confirm_decision_id=confirm_decision_id,
            approve_label="Approve & Send Email",
            approve_consequence=f"Deliver outbound email to {clean_to} via AitherMail",
        )
        if gate is not None:
            gate["sent"] = False
            gate["to"] = clean_to
            gate["subject"] = clean_subj
            return gate

        payload: Dict[str, Any] = {
            "to": clean_to,
            "subject": clean_subj,
            "body": clean_body,
            "category": category,
            "priority": priority,
            "metadata": {"approved_decision_id": confirm_decision_id, "via": "core-workspace"},
        }
        if channels is not None:
            payload["channels"] = list(channels)

        url = f"{self.config.aithermail_url}/mail/send"
        st, parsed, raw, ms = self._http_request("POST", url, payload=payload)
        if 200 <= st < 300:
            return {
                "ok": True,
                "pillar": "mail",
                "status": "sent",
                "sent": True,
                "http_status": st,
                "to": clean_to,
                "subject": clean_subj,
                "decision_id": confirm_decision_id,
                "response": parsed if isinstance(parsed, dict) else {"raw": raw[:200]},
                "latency_ms": ms,
            }
        return {
            "ok": False,
            "pillar": "mail",
            "status": "offline" if st == 0 else "error",
            "sent": False,
            "http_status": st,
            "to": clean_to,
            "subject": clean_subj,
            "decision_id": confirm_decision_id,
            "latency_ms": ms,
            "error": (parsed.get("error") if isinstance(parsed, dict) else raw[:200]) or f"HTTP {st}",
        }

    # -- Pillar 7: Messenger / Room (:8350 / :8001 / Relay) -------------------

    def core_room_messages(self, channel: str = "general", limit: int = 30) -> Dict[str, Any]:
        """Read messages from local Sovereign Family/Company Room."""
        ch = str(channel or "general").strip() or "general"
        cap = max(1, min(200, int(limit)))
        tok = _room_auth_token()
        hdrs = {"Authorization": f"Bearer {tok}"} if tok else {}

        endpoints = [
            f"{self.config.room_url}/family/room/messages?limit={cap}",
            f"{self.config.room_url}/api/messages?channel={urllib.parse.quote(ch, safe='')}&limit={cap}",
            f"{self.config.aitherone_url}/api/relay/messages?channel={urllib.parse.quote(ch, safe='')}&limit={cap}",
        ]
        last_st, last_raw, last_ms = 0, "room service offline", 0.0
        for url in endpoints:
            st, parsed, raw, ms = self._http_request("GET", url, headers=hdrs)
            last_st, last_raw, last_ms = st, raw, ms
            if 200 <= st < 300 and isinstance(parsed, dict):
                msgs = parsed.get("messages") or parsed.get("items") or []
                if not isinstance(msgs, list):
                    msgs = []
                return {
                    "ok": True,
                    "pillar": "messenger",
                    "status": "ok",
                    "http_status": st,
                    "channel": ch,
                    "endpoint": url,
                    "messages": msgs[:cap],
                    "count": len(msgs[:cap]),
                    "latency_ms": ms,
                }
        return {
            "ok": False,
            "pillar": "messenger",
            "status": "offline" if last_st == 0 else "error",
            "http_status": last_st,
            "channel": ch,
            "messages": [],
            "count": 0,
            "latency_ms": last_ms,
            "error": last_raw[:200],
        }

    def core_room_post(
        self,
        message: str,
        *,
        channel: str = "general",
        scope: str = "company",
        broadcast: bool = False,
        confirm_decision_id: str = "",
    ) -> Dict[str, Any]:
        """Post a message to Sovereign Family/Company Room (shared/external/broadcast gated)."""
        text = str(message or "").strip()
        if not text:
            return {"ok": False, "pillar": "messenger", "status": "error", "posted": False, "error": "message is required"}
        ch = str(channel or "general").strip() or "general"
        sc = str(scope or "company").strip().lower() or "company"

        needs_gate = bool(
            broadcast
            or sc != "personal"
            or ch.lower() not in _PERSONAL_CHANNELS
        )
        if needs_gate:
            gate = self._enforce_write_gate(
                action="room.post",
                pillar="messenger",
                title=f"Post to room #{ch} ({sc})",
                summary=f"Posting to shared/broadcast room #{ch} requires owner Decision Card approval.",
                facts=[
                    f"Channel: #{ch}",
                    f"Scope: {sc} | Broadcast: {bool(broadcast)}",
                    f"Message: {text[:220]}",
                ],
                confirm_decision_id=confirm_decision_id,
                approve_label=f"Approve Post to #{ch}",
                approve_consequence=f"Publish message to shared room #{ch}",
            )
            if gate is not None:
                gate["posted"] = False
                gate["channel"] = ch
                return gate

        tok = _room_auth_token()
        hdrs = {"Authorization": f"Bearer {tok}"} if tok else {}
        payload = {"text": text, "message": text, "channel": ch, "scope": sc, "broadcast": bool(broadcast)}
        endpoints = [
            f"{self.config.room_url}/family/room/messages",
            f"{self.config.room_url}/api/messages",
            f"{self.config.aitherone_url}/api/relay/messages",
        ]
        last_st, last_raw, last_ms = 0, "room service offline", 0.0
        for url in endpoints:
            st, parsed, raw, ms = self._http_request("POST", url, payload=payload, headers=hdrs)
            last_st, last_raw, last_ms = st, raw, ms
            if 200 <= st < 300:
                return {
                    "ok": True,
                    "pillar": "messenger",
                    "status": "posted",
                    "posted": True,
                    "http_status": st,
                    "channel": ch,
                    "scope": sc,
                    "endpoint": url,
                    "decision_id": confirm_decision_id,
                    "response": parsed if isinstance(parsed, dict) else {"raw": raw[:200]},
                    "latency_ms": ms,
                }
        return {
            "ok": False,
            "pillar": "messenger",
            "status": "offline" if last_st == 0 else "error",
            "posted": False,
            "http_status": last_st,
            "channel": ch,
            "scope": sc,
            "latency_ms": last_ms,
            "error": last_raw[:200],
        }

    # -- Pillar 8: Native AI & Company Brain / Ontology (Nexus + awbrain + awm)

    def _fallback_awm_search(self, query: str, limit: int) -> List[Dict[str, Any]]:
        """Optional fail-soft local fallback to ``awm`` CLI if Nexus is offline."""
        exe = shutil.which("awm")
        if not exe:
            return []
        try:
            proc = subprocess.run(
                [exe, "recall", query, "--limit", str(limit), "--json"],
                capture_output=True,
                text=True,
                timeout=min(1.5, self.config.timeout),
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return []
            doc = json.loads(proc.stdout)
            items = doc.get("results") or doc.get("items") or (doc if isinstance(doc, list) else [])
            return [x for x in items if isinstance(x, dict)][:limit]
        except Exception:
            return []

    def core_brain_search(
        self,
        query: str,
        *,
        scope: str = "personal",
        limit: int = 10,
        sources: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Unified search across AitherNexus (:8225) + awbrain + awm with explicit scope."""
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "pillar": "brain", "status": "error", "hits": [], "count": 0, "error": "query is required"}
        nexus_scope, tenant, err = _parse_brain_scope(scope)
        if err or nexus_scope is None:
            return {"ok": False, "pillar": "brain", "status": "error", "hits": [], "count": 0, "error": err or "invalid scope"}

        cap = max(1, min(100, int(limit)))
        eff_sources = list(sources) if sources else ["nexus", "awm", "awgraph"]
        payload: Dict[str, Any] = {
            "query": q,
            "scopes": [nexus_scope],
            "limit": cap,
            "sources": eff_sources,
        }
        if tenant:
            payload["workspace_id"] = tenant

        url = f"{self.config.nexus_url}/api/search/unified"
        st, parsed, raw, ms = self._http_request("POST", url, payload=payload)
        if not (200 <= st < 300) or not isinstance(parsed, dict):
            # Fallback to direct /api/nexus/search (e.g. lightweight mock or older server)
            st2, parsed2, raw2, ms2 = self._http_request(
                "POST",
                f"{self.config.nexus_url}/api/nexus/search",
                payload={"query": q, "scopes": [nexus_scope], "limit": cap, **({"workspace_id": tenant} if tenant else {})},
            )
            if 200 <= st2 < 300 and isinstance(parsed2, dict):
                st, parsed, raw, ms = st2, parsed2, raw2, ms2
            else:
                local_hits = self._fallback_awm_search(q, cap)
                if local_hits:
                    return {
                        "ok": True,
                        "pillar": "brain",
                        "status": "fallback_awm",
                        "query": q,
                        "scope": scope,
                        "nexus_scope": nexus_scope,
                        "tenant": tenant,
                        "sources_used": ["awm"],
                        "hits": local_hits,
                        "count": len(local_hits),
                        "latency_ms": ms,
                    }
                return {
                    "ok": False,
                    "pillar": "brain",
                    "status": "offline" if (st == 0 and st2 == 0) else "error",
                    "http_status": st2 or st,
                    "query": q,
                    "scope": scope,
                    "nexus_scope": nexus_scope,
                    "tenant": tenant,
                    "hits": [],
                    "count": 0,
                    "latency_ms": ms2 or ms,
                    "error": raw2[:200] if st2 else raw[:200],
                }

        hits: List[Dict[str, Any]] = []
        by_source = parsed.get("by_source") if isinstance(parsed.get("by_source"), dict) else {}
        if isinstance(parsed.get("results"), list):
            hits = [h for h in parsed["results"] if isinstance(h, dict)]
        elif isinstance(parsed.get("hits"), list):
            hits = [h for h in parsed["hits"] if isinstance(h, dict)]
        elif by_source:
            for src_name, items in by_source.items():
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict):
                            entry = dict(item)
                            entry.setdefault("source", src_name)
                            hits.append(entry)
        hits = hits[:cap]
        return {
            "ok": True,
            "pillar": "brain",
            "status": "ok",
            "http_status": st,
            "query": q,
            "scope": scope,
            "nexus_scope": nexus_scope,
            "tenant": tenant,
            "sources_used": parsed.get("sources_used") or list(by_source.keys()) or ["nexus"],
            "by_source": by_source,
            "hits": hits,
            "count": len(hits),
            "latency_ms": ms,
        }

    def core_brain_ingest(
        self,
        title: str,
        content: str,
        *,
        scope: str = "personal",
        tags: Optional[List[str]] = None,
        source_pillar: str = "docs",
        collection: str = "general",
        tier: str = "L3",
        confirm_decision_id: str = "",
    ) -> Dict[str, Any]:
        """Ingest a memory/document into AitherNexus (:8225/api/nexus/ingest).

        ``personal`` scope writes locally; ``company`` / ``company:<tenant>``
        enforces the fail-closed Decision Card gate unless approved.
        """
        clean_title = str(title or "").strip()
        clean_content = str(content or "").strip()
        if not clean_title and not clean_content:
            return {"ok": False, "pillar": "brain", "status": "error", "error": "title or content is required"}
        nexus_scope, tenant, err = _parse_brain_scope(scope)
        if err or nexus_scope is None:
            return {"ok": False, "pillar": "brain", "status": "error", "error": err or "invalid scope"}

        if nexus_scope == "company":
            gate = self._enforce_write_gate(
                action="brain.ingest",
                pillar="brain",
                title=f"Ingest into Company Brain ({tenant or 'default'}): {clean_title[:60]}",
                summary=f"Writing shared memory into company scope ({scope}) requires owner approval.",
                facts=[
                    f"Scope: {scope}",
                    f"Title: {clean_title[:140]}",
                    f"Source pillar: {source_pillar} | Collection: {collection} | Tier: {tier}",
                    f"Preview: {' '.join(clean_content.split())[:200]}",
                ],
                confirm_decision_id=confirm_decision_id,
                approve_label="Approve Company Brain Write",
                approve_consequence=f"Publish entry into shared Company Brain ({scope})",
            )
            if gate is not None:
                gate["ingested"] = False
                gate["scope"] = scope
                return gate

        payload: Dict[str, Any] = {
            "title": clean_title or clean_content[:80],
            "content": clean_content or clean_title,
            "scope": nexus_scope,
            "collection": str(collection or "general").strip() or "general",
            "tier": str(tier or "L3").strip() or "L3",
            "tags": [str(t).strip() for t in (tags or []) if str(t).strip()],
            "source_pillar": str(source_pillar or "docs").strip() or "docs",
            "metadata": {
                "source_pillar": str(source_pillar or "docs").strip() or "docs",
                "scope_label": scope,
                "via": "core-workspace",
            },
        }
        if tenant:
            payload["workspace_id"] = tenant
        if confirm_decision_id:
            payload["confirm_decision_id"] = confirm_decision_id

        url = f"{self.config.nexus_url}/api/nexus/ingest"
        st, parsed, raw, ms = self._http_request("POST", url, payload=payload)
        if 200 <= st < 300:
            return {
                "ok": True,
                "pillar": "brain",
                "status": "ingested",
                "ingested": True,
                "http_status": st,
                "scope": scope,
                "nexus_scope": nexus_scope,
                "tenant": tenant,
                "response": parsed if isinstance(parsed, dict) else {"raw": raw[:200]},
                "latency_ms": ms,
            }
        return {
            "ok": False,
            "pillar": "brain",
            "status": "offline" if st == 0 else "error",
            "ingested": False,
            "http_status": st,
            "scope": scope,
            "latency_ms": ms,
            "error": (parsed.get("error") if isinstance(parsed, dict) else raw[:200]) or f"HTTP {st}",
        }

    def core_brain_ontology(self, scope: str = "") -> Dict[str, Any]:
        """Return Company Brain & Ontology summary from AitherNexus (:8225)."""
        qs = f"?scope={urllib.parse.quote(scope.strip(), safe='')}" if str(scope or "").strip() else ""
        ont_url = f"{self.config.nexus_url}/api/ontology/summary{qs}"
        st_ont, parsed_ont, raw_ont, ms_ont = self._http_request("GET", ont_url)
        st_sc, parsed_sc, _raw_sc, _ms_sc = self._http_request("GET", f"{self.config.nexus_url}/api/nexus/scopes")
        st_gr, parsed_gr, _raw_gr, _ms_gr = self._http_request("GET", f"{self.config.nexus_url}/api/graph/stats")

        ont_ok = 200 <= st_ont < 300 and isinstance(parsed_ont, dict)
        scopes_ok = 200 <= st_sc < 300 and isinstance(parsed_sc, dict)
        if not ont_ok and not scopes_ok:
            return {
                "ok": False,
                "pillar": "brain",
                "status": "offline" if (st_ont == 0 and st_sc == 0) else "error",
                "http_status": st_ont or st_sc,
                "scope": scope or "all",
                "ontology": {},
                "scopes": {},
                "workspaces": [],
                "latency_ms": ms_ont,
                "error": raw_ont[:200],
            }

        scopes_counts = parsed_sc.get("counts", {}) if scopes_ok else {}
        workspaces = parsed_sc.get("workspaces", []) if scopes_ok else []
        graph_stats = parsed_gr if (200 <= st_gr < 300 and isinstance(parsed_gr, dict)) else {}
        return {
            "ok": True,
            "pillar": "brain",
            "status": "ok",
            "http_status": st_ont if ont_ok else st_sc,
            "scope": scope or "all",
            "ontology_endpoint_live": ont_ok,
            "ontology": parsed_ont if ont_ok else {"counts": scopes_counts, "workspaces": workspaces},
            "scopes": scopes_counts,
            "workspaces": workspaces,
            "graph": graph_stats,
            "latency_ms": ms_ont,
        }

    # -- Pillar 9: Virtual Phone Twin (delegates cleanly to adk.desk_bridge) --

    def _desk_bridge_client(self) -> Any:
        try:
            from adk.desk_bridge import DeskBridgeClient  # noqa: PLC0415
            return DeskBridgeClient(
                url=self.config.awdesk_url,
                transport=self._desk_bridge_transport,
            )
        except Exception:
            return None

    def core_phone_status(self) -> Dict[str, Any]:
        """Get Virtual Phone Twin readiness via ``adk.desk_bridge`` (:47931/phone/status)."""
        t0 = time.monotonic()
        bridge = self._desk_bridge_client()
        if bridge is not None:
            doc = bridge.phone_status()
            ms = round((time.monotonic() - t0) * 1000.0, 1)
            ok = bool(doc.get("ok"))
            return {
                **doc,
                "ok": ok,
                "pillar": "phone_twin",
                "service": "phone-twin",
                "http_status": 200 if ok else int(doc.get("httpStatus") or 0),
                "url": f"{self.config.awdesk_url}/phone/status",
                "paired": bool(doc.get("deviceId") or doc.get("serial")),
                "via": "adk.desk_bridge",
                "latency_ms": ms,
            }

        url = f"{self.config.awdesk_url}/phone/status"
        st, parsed, raw, ms = self._http_request("GET", url)
        ok = 200 <= st < 300 and isinstance(parsed, dict) and bool(parsed.get("ok", True))
        return {
            "ok": ok,
            "pillar": "phone_twin",
            "service": "phone-twin",
            "status": str((parsed or {}).get("status") or ("ready" if ok else "offline")),
            "http_status": st,
            "url": url,
            "paired": bool((parsed or {}).get("deviceId") or (parsed or {}).get("serial")),
            "via": "stdlib-fallback",
            "latency_ms": ms,
            **(parsed if isinstance(parsed, dict) else {"error": raw[:200]}),
        }

    def core_phone_apps(self, *, refresh: bool = False) -> Dict[str, Any]:
        """List synced Android apps from Virtual Phone Twin via ``adk.desk_bridge``."""
        bridge = self._desk_bridge_client()
        if bridge is not None:
            doc = bridge.phone_apps(refresh=refresh)
            return {
                **doc,
                "ok": bool(doc.get("ok")),
                "pillar": "phone_twin",
                "via": "adk.desk_bridge",
            }
        suffix = "?refresh=1" if refresh else ""
        st, parsed, raw, ms = self._http_request("GET", f"{self.config.awdesk_url}/phone/apps{suffix}")
        ok = 200 <= st < 300 and isinstance(parsed, dict)
        apps = parsed.get("apps", []) if (ok and isinstance(parsed.get("apps"), list)) else []
        return {
            "ok": ok,
            "pillar": "phone_twin",
            "status": "ok" if ok else "offline",
            "apps": apps,
            "count": len(apps),
            "via": "stdlib-fallback",
            "latency_ms": ms,
            **({} if ok else {"error": raw[:200]}),
        }

    def core_phone_open_app(self, pkg: str, *, open_panel: bool = True, serial: str = "") -> Dict[str, Any]:
        """Launch an Android app in Virtual Phone Twin via ``adk.desk_bridge``."""
        clean_pkg = str(pkg or "").strip()
        if not clean_pkg:
            return {"ok": False, "pillar": "phone_twin", "status": "error", "error": "pkg is required"}
        bridge = self._desk_bridge_client()
        if bridge is not None:
            doc = bridge.phone_open_app(clean_pkg, open_panel=open_panel, serial=serial)
            return {
                **doc,
                "ok": bool(doc.get("ok")),
                "pillar": "phone_twin",
                "pkg": clean_pkg,
                "via": "adk.desk_bridge",
            }
        payload: Dict[str, Any] = {"pkg": clean_pkg, "openPanel": bool(open_panel)}
        if serial:
            payload["serial"] = serial
        tok = _harness_token()
        hdrs = {"Authorization": f"Bearer {tok}"} if tok else {}
        st, parsed, raw, ms = self._http_request(
            "POST", f"{self.config.awdesk_url}/phone/app/open", payload=payload, headers=hdrs
        )
        ok = 200 <= st < 300
        return {
            "ok": ok,
            "pillar": "phone_twin",
            "status": "ok" if ok else ("offline" if st == 0 else "error"),
            "pkg": clean_pkg,
            "via": "stdlib-fallback",
            "latency_ms": ms,
            **(parsed if isinstance(parsed, dict) else {"error": raw[:200]}),
        }

    # -- Unified Cross-Pillar Search ------------------------------------------

    def core_search(self, query: str, *, scope: str = "personal", limit: int = 10) -> Dict[str, Any]:
        """Search across Brain (Nexus/awm), Docs (AitherOne), and Mail (AitherMail) in parallel."""
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "pillar": "core", "status": "error", "error": "query is required"}

        def _search_docs() -> Dict[str, Any]:
            res = self.core_docs_list(limit=100)
            if not res.get("ok"):
                return res
            needle = q.lower()
            matched = [
                d for d in (res.get("docs") or [])
                if isinstance(d, dict)
                and needle in (f"{d.get('title', '')} {d.get('excerpt', '')} {d.get('content_md', '')}".lower())
            ][:limit]
            return {"ok": True, "pillar": "docs", "status": "ok", "docs": matched, "count": len(matched)}

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            f_brain = pool.submit(self.core_brain_search, q, scope=scope, limit=limit)
            f_docs = pool.submit(_search_docs)
            f_mail = pool.submit(self.core_mail_search, q, limit=limit)
            brain_res = f_brain.result()
            docs_res = f_docs.result()
            mail_res = f_mail.result()

        total_hits = int(brain_res.get("count") or 0) + int(docs_res.get("count") or 0) + int(mail_res.get("count") or 0)
        any_ok = bool(brain_res.get("ok") or docs_res.get("ok") or mail_res.get("ok"))
        return {
            "ok": any_ok,
            "pillar": "core",
            "status": "ok" if any_ok else "offline",
            "query": q,
            "scope": scope,
            "total_hits": total_hits,
            "results": {
                "brain": brain_res,
                "docs": docs_res,
                "mail": mail_res,
            },
        }


# ── Module-level convenience API (default client from env) ────────────────────


def get_client(config: Optional[CoreWorkspaceConfig] = None) -> CoreWorkspaceClient:
    return CoreWorkspaceClient(config=config)


def core_status() -> Dict[str, Any]:
    return get_client().core_status()


def core_browser_status() -> Dict[str, Any]:
    return get_client().core_browser_status()


def core_docs_list(project: str = "aitherium", limit: int = 50) -> Dict[str, Any]:
    return get_client().core_docs_list(project=project, limit=limit)


def core_docs_read(doc_id: str) -> Dict[str, Any]:
    return get_client().core_docs_read(doc_id)


def core_docs_save(
    title: str,
    content_md: str,
    doc_id: str = "",
    project: str = "aitherium",
    summary: str = "",
) -> Dict[str, Any]:
    return get_client().core_docs_save(title, content_md, doc_id=doc_id, project=project, summary=summary)


def core_files_list(path: str = "", limit: int = 100) -> Dict[str, Any]:
    return get_client().core_files_list(path=path, limit=limit)


def core_files_sync_status() -> Dict[str, Any]:
    return get_client().core_files_sync_status()


def core_files_sync_now(scope: str = "") -> Dict[str, Any]:
    return get_client().core_files_sync_now(scope=scope)


def core_files_delete(path: str, confirm_decision_id: str = "", reason: str = "") -> Dict[str, Any]:
    return get_client().core_files_delete(path, confirm_decision_id=confirm_decision_id, reason=reason)


def core_calendar_list(date: str = "", month: str = "", include_tasks: bool = False) -> Dict[str, Any]:
    return get_client().core_calendar_list(date=date, month=month, include_tasks=include_tasks)


def core_calendar_add_event(
    title: str,
    date: str,
    start_time: str = "",
    end_time: str = "",
    notes: str = "",
    color: str = "#00E5FF",
    remind_min: int = 10,
) -> Dict[str, Any]:
    return get_client().core_calendar_add_event(
        title,
        date,
        start_time=start_time,
        end_time=end_time,
        notes=notes,
        color=color,
        remind_min=remind_min,
    )


def core_mail_status() -> Dict[str, Any]:
    return get_client().core_mail_status()


def core_mail_inbox(limit: int = 20, unread_only: bool = False, category: str = "") -> Dict[str, Any]:
    return get_client().core_mail_inbox(limit=limit, unread_only=unread_only, category=category)


def core_mail_search(query: str, limit: int = 20) -> Dict[str, Any]:
    return get_client().core_mail_search(query, limit=limit)


def core_mail_draft(
    to: str,
    subject: str,
    body: str,
    category: str = "outbound",
    priority: str = "normal",
) -> Dict[str, Any]:
    return get_client().core_mail_draft(to, subject, body, category=category, priority=priority)


def core_mail_send(
    to: str,
    subject: str,
    body: str,
    confirm_decision_id: str = "",
    category: str = "outbound",
    priority: str = "normal",
    channels: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return get_client().core_mail_send(
        to,
        subject,
        body,
        confirm_decision_id=confirm_decision_id,
        category=category,
        priority=priority,
        channels=channels,
    )


def core_room_messages(channel: str = "general", limit: int = 30) -> Dict[str, Any]:
    return get_client().core_room_messages(channel=channel, limit=limit)


def core_room_post(
    message: str,
    channel: str = "general",
    scope: str = "company",
    broadcast: bool = False,
    confirm_decision_id: str = "",
) -> Dict[str, Any]:
    return get_client().core_room_post(
        message,
        channel=channel,
        scope=scope,
        broadcast=broadcast,
        confirm_decision_id=confirm_decision_id,
    )


def core_brain_search(
    query: str,
    scope: str = "personal",
    limit: int = 10,
    sources: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return get_client().core_brain_search(query, scope=scope, limit=limit, sources=sources)


def core_brain_ingest(
    title: str,
    content: str,
    scope: str = "personal",
    tags: Optional[List[str]] = None,
    source_pillar: str = "docs",
    collection: str = "general",
    tier: str = "L3",
    confirm_decision_id: str = "",
) -> Dict[str, Any]:
    return get_client().core_brain_ingest(
        title,
        content,
        scope=scope,
        tags=tags,
        source_pillar=source_pillar,
        collection=collection,
        tier=tier,
        confirm_decision_id=confirm_decision_id,
    )


def core_brain_ontology(scope: str = "") -> Dict[str, Any]:
    return get_client().core_brain_ontology(scope=scope)


def core_phone_status() -> Dict[str, Any]:
    return get_client().core_phone_status()


def core_phone_apps(refresh: bool = False) -> Dict[str, Any]:
    return get_client().core_phone_apps(refresh=refresh)


def core_phone_open_app(pkg: str, open_panel: bool = True, serial: str = "") -> Dict[str, Any]:
    return get_client().core_phone_open_app(pkg, open_panel=open_panel, serial=serial)


def core_search(query: str, scope: str = "personal", limit: int = 10) -> Dict[str, Any]:
    return get_client().core_search(query, scope=scope, limit=limit)


# ── Tool registry helper (JSON-string tool wrappers for awdk / MCP) ───────────


def _make_json_tool(fn: Callable[..., Dict[str, Any]]) -> Callable[..., str]:
    def _wrapped(*args: Any, **kwargs: Any) -> str:
        try:
            return json.dumps(fn(*args, **kwargs), indent=2, sort_keys=True)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"ok": False, "status": "error", "error": str(exc)}, indent=2, sort_keys=True)

    _wrapped.__name__ = fn.__name__
    _wrapped.__doc__ = fn.__doc__ or f"Core-8 Workspace tool: {fn.__name__}"
    _wrapped.__annotations__ = dict(getattr(fn, "__annotations__", {}))
    _wrapped.__annotations__["return"] = str
    return _wrapped


CORE_WORKSPACE_FUNCTIONS: Tuple[Callable[..., Dict[str, Any]], ...] = (
    core_status,
    core_search,
    core_browser_status,
    core_docs_list,
    core_docs_read,
    core_docs_save,
    core_files_list,
    core_files_sync_status,
    core_files_sync_now,
    core_files_delete,
    core_calendar_list,
    core_calendar_add_event,
    core_mail_status,
    core_mail_inbox,
    core_mail_search,
    core_mail_draft,
    core_mail_send,
    core_room_messages,
    core_room_post,
    core_brain_search,
    core_brain_ingest,
    core_brain_ontology,
    core_phone_status,
    core_phone_apps,
    core_phone_open_app,
)


def register_core_workspace_tools(registry: Any) -> int:
    """Register all Core-8 Workspace tools onto an ``adk.tools.ToolRegistry``."""
    count = 0
    for fn in CORE_WORKSPACE_FUNCTIONS:
        wrapped = _make_json_tool(fn)
        try:
            if hasattr(registry, "register_function"):
                registry.register_function(wrapped)
            elif hasattr(registry, "register"):
                registry.register(wrapped)
            elif callable(registry):
                registry(wrapped)
            else:
                continue
            count += 1
        except Exception:  # noqa: BLE001
            continue
    return count


# ── Standalone CLI (python3 -m adk.core_workspace ...) ────────────────────────


def _print_result(doc: Dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(doc, indent=2, sort_keys=True))
        return
    if doc.get("pillar") == "core" and "services" in doc:
        summ = doc.get("summary", {})
        print(
            f"Core-8 Workspace: {doc.get('status', 'unknown').upper()} "
            f"({summ.get('core8_online', 0)}/{summ.get('core8_total', 8)} Core-8 pillars, "
            f"{summ.get('services_online', 0)}/{summ.get('services_total', 0)} services)"
        )
        for name, info in doc.get("services", {}).items():
            mark = "OK  " if info.get("ok") else "DOWN"
            http_s = info.get("http_status", 0)
            ms = info.get("latency_ms", 0)
            print(f"  [{mark}] {name:12s} status={str(info.get('status', 'unknown')):10s} http={http_s:<3} {ms}ms")
        return
    print(json.dumps(doc, indent=2, sort_keys=True))


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python3 -m adk.core_workspace",
        description="Unified AitherOS Core-8 Workspace CLI (OS, Browser, Docs, Files, Calendar, Mail, Room, Brain, Phone).",
    )
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    p.add_argument("--timeout", type=float, default=None, help="HTTP request timeout in seconds (0.2-10.0)")
    sub = p.add_subparsers(dest="cmd", required=True)

    # status
    sp_status = sub.add_parser("status", help="Live readiness snapshot of all 8 Core Pillars + ADK + Phone Twin")
    sp_status.add_argument("--json", action="store_true", dest="as_json")

    # search
    sp_search = sub.add_parser("search", help="Unified search across Brain, Docs, and Mail")
    sp_search.add_argument("query")
    sp_search.add_argument("--scope", default="personal", help="personal | company | company:<tenant>")
    sp_search.add_argument("--limit", type=int, default=10)
    sp_search.add_argument("--json", action="store_true", dest="as_json")

    # sync
    sp_sync = sub.add_parser("sync", help="Run Core-8 local-first sync (or inspect --status)")
    sp_sync.add_argument("--scope", default="", help="Optional scope override (default: auto / preserve workspace scopes)")
    sp_sync.add_argument("--status", action="store_true", dest="status_only")
    sp_sync.add_argument("--json", action="store_true", dest="as_json")

    # docs / doc
    sp_docs = sub.add_parser("docs", aliases=["doc"], help="AitherOne Docs operations")
    sp_docs.add_argument("--json", action="store_true", dest="as_json")
    docs_sub = sp_docs.add_subparsers(dest="subcmd", required=True)
    d_list = docs_sub.add_parser("list")
    d_list.add_argument("--project", default="aitherium")
    d_list.add_argument("--limit", type=int, default=50)
    d_list.add_argument("--json", action="store_true", dest="as_json")
    d_read = docs_sub.add_parser("read")
    d_read.add_argument("doc_id")
    d_read.add_argument("--json", action="store_true", dest="as_json")
    d_save = docs_sub.add_parser("save")
    d_save.add_argument("--title", default="")
    d_save.add_argument("--content", required=True)
    d_save.add_argument("--id", dest="doc_id", default="")
    d_save.add_argument("--project", default="aitherium")
    d_save.add_argument("--json", action="store_true", dest="as_json")

    # files / file
    sp_files = sub.add_parser("files", aliases=["file"], help="AitherStrata Files & Sync operations")
    sp_files.add_argument("--json", action="store_true", dest="as_json")
    files_sub = sp_files.add_subparsers(dest="subcmd", required=True)
    f_list = files_sub.add_parser("list")
    f_list.add_argument("path", nargs="?", default="")
    f_list.add_argument("--limit", type=int, default=100)
    f_list.add_argument("--json", action="store_true", dest="as_json")
    f_ss = files_sub.add_parser("sync-status")
    f_ss.add_argument("--json", action="store_true", dest="as_json")
    f_sn = files_sub.add_parser("sync-now")
    f_sn.add_argument("--scope", default="", help="Optional scope override (default: auto)")
    f_sn.add_argument("--json", action="store_true", dest="as_json")
    f_del = files_sub.add_parser("delete")
    f_del.add_argument("path")
    f_del.add_argument("--confirm-decision-id", default="")
    f_del.add_argument("--reason", default="")
    f_del.add_argument("--json", action="store_true", dest="as_json")

    # calendar
    sp_cal = sub.add_parser("calendar", help="Local Calendar & Time operations")
    sp_cal.add_argument("--json", action="store_true", dest="as_json")
    cal_sub = sp_cal.add_subparsers(dest="subcmd", required=True)
    c_list = cal_sub.add_parser("list")
    c_list.add_argument("--date", default="")
    c_list.add_argument("--month", default="")
    c_list.add_argument("--tasks", action="store_true")
    c_list.add_argument("--json", action="store_true", dest="as_json")
    c_add = cal_sub.add_parser("add")
    c_add.add_argument("--title", required=True)
    c_add.add_argument("--date", required=True)
    c_add.add_argument("--start", default="")
    c_add.add_argument("--end", default="")
    c_add.add_argument("--notes", default="")
    c_add.add_argument("--json", action="store_true", dest="as_json")

    # mail
    sp_mail = sub.add_parser("mail", help="AitherMail operations (outbound send strictly gated)")
    sp_mail.add_argument("--json", action="store_true", dest="as_json")
    mail_sub = sp_mail.add_subparsers(dest="subcmd", required=True)
    m_st = mail_sub.add_parser("status")
    m_st.add_argument("--json", action="store_true", dest="as_json")
    m_in = mail_sub.add_parser("inbox")
    m_in.add_argument("--limit", type=int, default=20)
    m_in.add_argument("--unread", action="store_true")
    m_in.add_argument("--json", action="store_true", dest="as_json")
    m_s = mail_sub.add_parser("search")
    m_s.add_argument("query")
    m_s.add_argument("--limit", type=int, default=20)
    m_s.add_argument("--json", action="store_true", dest="as_json")
    m_d = mail_sub.add_parser("draft")
    m_d.add_argument("--to", required=True)
    m_d.add_argument("--subject", required=True)
    m_d.add_argument("--body", required=True)
    m_d.add_argument("--json", action="store_true", dest="as_json")
    m_send = mail_sub.add_parser("send")
    m_send.add_argument("--to", required=True)
    m_send.add_argument("--subject", required=True)
    m_send.add_argument("--body", required=True)
    m_send.add_argument("--confirm-decision-id", default="")
    m_send.add_argument("--json", action="store_true", dest="as_json")

    # room
    sp_room = sub.add_parser("room", help="Sovereign Family/Company Room operations")
    sp_room.add_argument("--json", action="store_true", dest="as_json")
    room_sub = sp_room.add_subparsers(dest="subcmd", required=True)
    r_m = room_sub.add_parser("messages")
    r_m.add_argument("--channel", default="general")
    r_m.add_argument("--limit", type=int, default=30)
    r_m.add_argument("--json", action="store_true", dest="as_json")
    r_p = room_sub.add_parser("post")
    r_p.add_argument("--message", required=True)
    r_p.add_argument("--channel", default="general")
    r_p.add_argument("--scope", default="company")
    r_p.add_argument("--broadcast", action="store_true")
    r_p.add_argument("--confirm-decision-id", default="")
    r_p.add_argument("--json", action="store_true", dest="as_json")

    # browser
    sp_br = sub.add_parser("browser", help="Obscura / AitherBrowser readiness")
    sp_br.add_argument("--json", action="store_true", dest="as_json")
    br_sub = sp_br.add_subparsers(dest="subcmd", required=True)
    b_st = br_sub.add_parser("status")
    b_st.add_argument("--json", action="store_true", dest="as_json")

    # brain
    sp_brain = sub.add_parser("brain", help="AitherNexus Company Brain & Ontology operations")
    sp_brain.add_argument("--json", action="store_true", dest="as_json")
    brain_sub = sp_brain.add_subparsers(dest="subcmd", required=True)
    br_ont = brain_sub.add_parser("ontology")
    br_ont.add_argument("--scope", default="")
    br_ont.add_argument("--json", action="store_true", dest="as_json")
    br_srch = brain_sub.add_parser("search")
    br_srch.add_argument("query")
    br_srch.add_argument("--scope", default="personal")
    br_srch.add_argument("--limit", type=int, default=10)
    br_srch.add_argument("--json", action="store_true", dest="as_json")
    br_ing = brain_sub.add_parser("ingest")
    br_ing.add_argument("--title", required=True)
    br_ing.add_argument("--content", required=True)
    br_ing.add_argument("--scope", default="personal")
    br_ing.add_argument("--tags", default="")
    br_ing.add_argument("--confirm-decision-id", default="")
    br_ing.add_argument("--json", action="store_true", dest="as_json")

    # phone
    sp_phone = sub.add_parser("phone", help="Virtual Phone Twin (via adk.desk_bridge)")
    sp_phone.add_argument("--json", action="store_true", dest="as_json")
    phone_sub = sp_phone.add_subparsers(dest="subcmd", required=True)
    ph_st = phone_sub.add_parser("status")
    ph_st.add_argument("--json", action="store_true", dest="as_json")
    ph_ap = phone_sub.add_parser("apps")
    ph_ap.add_argument("--refresh", action="store_true")
    ph_ap.add_argument("--json", action="store_true", dest="as_json")
    ph_op = phone_sub.add_parser("open-app")
    ph_op.add_argument("pkg")
    ph_op.add_argument("--no-panel", action="store_true")
    ph_op.add_argument("--serial", default="")
    ph_op.add_argument("--json", action="store_true", dest="as_json")

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    cfg = CoreWorkspaceConfig()
    if args.timeout is not None:
        cfg.timeout = _clamp_timeout(args.timeout)
    client = CoreWorkspaceClient(cfg)

    cmd = args.cmd
    subcmd = getattr(args, "subcmd", "")
    as_json = bool(getattr(args, "as_json", False))

    if cmd == "status":
        doc = client.core_status()
    elif cmd == "search":
        doc = client.core_search(args.query, scope=args.scope, limit=args.limit)
    elif cmd == "sync":
        doc = client.core_files_sync_status() if args.status_only else client.core_files_sync_now(scope=args.scope)
    elif cmd in ("docs", "doc"):
        if subcmd == "list":
            doc = client.core_docs_list(project=args.project, limit=args.limit)
        elif subcmd == "read":
            doc = client.core_docs_read(args.doc_id)
        else:
            doc = client.core_docs_save(args.title, args.content, doc_id=args.doc_id, project=args.project)
    elif cmd in ("files", "file"):
        if subcmd == "list":
            doc = client.core_files_list(path=args.path, limit=args.limit)
        elif subcmd == "sync-status":
            doc = client.core_files_sync_status()
        elif subcmd == "sync-now":
            doc = client.core_files_sync_now(scope=args.scope)
        else:
            doc = client.core_files_delete(args.path, confirm_decision_id=args.confirm_decision_id, reason=args.reason)
    elif cmd == "calendar":
        if subcmd == "list":
            doc = client.core_calendar_list(date=args.date, month=args.month, include_tasks=args.tasks)
        else:
            doc = client.core_calendar_add_event(
                args.title, args.date, start_time=args.start, end_time=args.end, notes=args.notes
            )
    elif cmd == "mail":
        if subcmd == "status":
            doc = client.core_mail_status()
        elif subcmd == "inbox":
            doc = client.core_mail_inbox(limit=args.limit, unread_only=args.unread)
        elif subcmd == "search":
            doc = client.core_mail_search(args.query, limit=args.limit)
        elif subcmd == "draft":
            doc = client.core_mail_draft(args.to, args.subject, args.body)
        else:
            doc = client.core_mail_send(
                args.to, args.subject, args.body, confirm_decision_id=args.confirm_decision_id
            )
    elif cmd == "room":
        if subcmd == "messages":
            doc = client.core_room_messages(channel=args.channel, limit=args.limit)
        else:
            doc = client.core_room_post(
                args.message,
                channel=args.channel,
                scope=args.scope,
                broadcast=args.broadcast,
                confirm_decision_id=args.confirm_decision_id,
            )
    elif cmd == "browser":
        doc = client.core_browser_status()
    elif cmd == "brain":
        if subcmd == "ontology":
            doc = client.core_brain_ontology(scope=args.scope)
        elif subcmd == "search":
            doc = client.core_brain_search(args.query, scope=args.scope, limit=args.limit)
        else:
            tags = [t.strip() for t in str(args.tags or "").split(",") if t.strip()]
            doc = client.core_brain_ingest(
                args.title,
                args.content,
                scope=args.scope,
                tags=tags,
                confirm_decision_id=args.confirm_decision_id,
            )
    elif cmd == "phone":
        if subcmd == "status":
            doc = client.core_phone_status()
        elif subcmd == "apps":
            doc = client.core_phone_apps(refresh=args.refresh)
        else:
            doc = client.core_phone_open_app(args.pkg, open_panel=not args.no_panel, serial=args.serial)
    else:
        doc = {"ok": False, "status": "error", "error": f"unknown command: {cmd}"}

    _print_result(doc, as_json=as_json)
    return 0 if doc.get("ok") else 1


__all__ = [
    "CORE_WORKSPACE_FUNCTIONS",
    "CoreWorkspaceClient",
    "CoreWorkspaceConfig",
    "core_brain_ingest",
    "core_brain_ontology",
    "core_brain_search",
    "core_browser_status",
    "core_calendar_add_event",
    "core_calendar_list",
    "core_docs_list",
    "core_docs_read",
    "core_docs_save",
    "core_files_delete",
    "core_files_list",
    "core_files_sync_now",
    "core_files_sync_status",
    "core_mail_draft",
    "core_mail_inbox",
    "core_mail_search",
    "core_mail_send",
    "core_mail_status",
    "core_phone_apps",
    "core_phone_open_app",
    "core_phone_status",
    "core_room_messages",
    "core_room_post",
    "core_search",
    "core_status",
    "get_client",
    "main",
    "register_core_workspace_tools",
]

if __name__ == "__main__":
    sys.exit(main())
