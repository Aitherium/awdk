"""In-process Executive Assistant subsystem (``user_execd``) inside ``aitherd-user``.

Absorbs standalone ``aither-execd.service``:
  - Subscribes directly in-process to :class:`adk.aitherd.user_context.ContextBus`
    (zero HTTP self-polling against retired ``:9447``).
  - Persists deduplication, deferred cards, and artifacts in SQLite WAL at
    ``~/.local/state/awnix/execd-state.sqlite`` (overridable via ``db_path`` /
    ``AITHER_EXECD_DB``).
  - Polls mail via ``AITHER_MAIL_URL`` defaulting to ``https://127.0.0.1:8202``
    (matching Phase 0 ``MailCore :8202``; never collides with ``:8205`` or ``:8206``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import ssl
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from adk.aitherd.user_context import ContextBus

logger = logging.getLogger("adk.aitherd.user_execd")

#: Canonical Phase 0 MailCore port (:8202).
DEFAULT_MAIL_URL = "https://127.0.0.1:8202"


def default_execd_db_path(home: Optional[Path] = None) -> Path:
    explicit = (os.environ.get("AITHER_EXECD_DB") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    base = Path(home) if home is not None else Path.home()
    return base / ".local" / "state" / "awnix" / "execd-state.sqlite"


def resolve_mail_url(env: Optional[Dict[str, str]] = None) -> str:
    src = os.environ if env is None else env
    raw = (src.get("AITHER_MAIL_URL") or "").strip()
    return (raw or DEFAULT_MAIL_URL).rstrip("/")


def _resolve_ca_context() -> Optional[ssl.SSLContext]:
    """Build CA-verified SSLContext for internal/local HTTPS calls (never blind -k)."""
    for cand in (
        os.environ.get("SSL_CERT_FILE", "").strip(),
        "/etc/aither/tls/ca-bundle-with-fleet.pem",
        "/etc/aither/tls/combined-ca-bundle.pem",
        "/etc/aither/tls/ca-chain.pem",
    ):
        if cand and os.path.isfile(cand):
            return ssl.create_default_context(cafile=cand)
    return ssl.create_default_context()


class ExecStateStore:
    """SQLite WAL state store for execd message dedupe, deferred cards, and artifacts."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_execd_db_path()
        parent = self.db_path.parent
        parent_existed = parent.exists()
        if not parent_existed:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.name == "posix":
                with suppress(OSError):
                    os.chmod(parent, 0o700)
        if os.name == "posix" and not self.db_path.exists():
            with suppress(OSError):
                fd = os.open(str(self.db_path), os.O_CREAT | os.O_RDWR, 0o600)
                os.close(fd)
        self._init_db()

    def _lock_down_sqlite_files(self) -> None:
        """Restrict DB file and SQLite ``-wal``/``-shm`` sidecars to ``0600``."""
        if os.name != "posix":
            return
        for cand in (
            self.db_path,
            Path(f"{self.db_path}-wal"),
            Path(f"{self.db_path}-shm"),
        ):
            try:
                st = cand.stat()
                if (st.st_mode & 0o077) != 0:
                    os.chmod(cand, 0o600)
            except OSError:
                continue

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        self._lock_down_sqlite_files()
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS seen_messages (
                        message_id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        sender TEXT NOT NULL,
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS deferred_cards (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        message_id TEXT NOT NULL,
                        card_json TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        flushed_at TEXT
                    );
                    CREATE TABLE IF NOT EXISTS artifacts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        message_id TEXT NOT NULL,
                        title TEXT NOT NULL,
                        artifact_path TEXT NOT NULL,
                        decision TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    """
                )
            self._lock_down_sqlite_files()
        self._lock_down_sqlite_files()

    def journal_mode(self) -> str:
        with closing(self._connect()) as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def has_seen(self, message_id: str) -> bool:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM seen_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            return row is not None

    def mark_seen(self, message_id: str, title: str, sender: str, status: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO seen_messages
                        (message_id, title, sender, status, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (message_id, title, sender, status, now),
                )
            self._lock_down_sqlite_files()

    def seen_count(self) -> int:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT COUNT(*) FROM seen_messages").fetchone()
            return int(row[0]) if row else 0

    def enqueue_deferred_card(self, message_id: str, card: Dict[str, Any], reason: str) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as conn:
            with conn:
                cur = conn.execute(
                    """
                    INSERT INTO deferred_cards (message_id, card_json, reason, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (message_id, json.dumps(card, separators=(",", ":")), reason, now),
                )
                row_id = int(cur.lastrowid or 0)
            self._lock_down_sqlite_files()
            return row_id

    def pending_deferred_cards(self) -> List[Dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT id, message_id, card_json, reason, created_at
                FROM deferred_cards
                WHERE flushed_at IS NULL
                ORDER BY id ASC
                """
            ).fetchall()
        return [
            {
                "id": int(r[0]),
                "message_id": r[1],
                "card": json.loads(r[2]),
                "reason": r[3],
                "created_at": r[4],
            }
            for r in rows
        ]

    def mark_deferred_flushed(self, row_id: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    "UPDATE deferred_cards SET flushed_at = ? WHERE id = ?",
                    (now, int(row_id)),
                )
            self._lock_down_sqlite_files()

    def record_artifact(
        self,
        message_id: str,
        title: str,
        artifact_path: Path,
        decision: str,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO artifacts (message_id, title, artifact_path, decision, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (message_id, title, str(artifact_path), decision, now),
                )
            self._lock_down_sqlite_files()

    def list_artifacts(self) -> List[Dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT message_id, title, artifact_path, decision, created_at "
                "FROM artifacts ORDER BY id DESC"
            ).fetchall()
        return [
            {
                "message_id": r[0],
                "title": r[1],
                "artifact_path": r[2],
                "decision": r[3],
                "created_at": r[4],
            }
            for r in rows
        ]


def _derive_message_id(payload: Dict[str, Any]) -> str:
    explicit = str(payload.get("message_id") or payload.get("uid") or "").strip()
    if explicit:
        return explicit
    basis = json.dumps(
        {
            "title": str(payload.get("title") or payload.get("subject") or ""),
            "sender": str(payload.get("sender") or payload.get("from") or ""),
            "start": str(payload.get("start") or ""),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return "msg_" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


MailFetcher = Callable[[str], List[Dict[str, Any]]]


def _default_mail_fetcher(mail_url: str) -> List[Dict[str, Any]]:
    """Fetch unread meeting-invite candidates from ``MailCore :8202`` (fail-soft)."""
    url = f"{mail_url.rstrip('/')}/mail/messages?limit=10"
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    ctx = _resolve_ca_context() if url.startswith("https://") else None
    try:
        with urllib.request.urlopen(req, timeout=2.5, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            doc = json.loads(raw) if raw else {}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return []
    if isinstance(doc, list):
        return [m for m in doc if isinstance(m, dict)]
    if isinstance(doc, dict):
        items = doc.get("messages") or doc.get("items") or []
        if isinstance(items, list):
            return [m for m in items if isinstance(m, dict)]
    return []


class UserExecd:
    """In-process Executive Assistant subscribing directly to :class:`ContextBus`."""

    def __init__(
        self,
        context_bus: ContextBus,
        *,
        db_path: Optional[Path] = None,
        mail_url: Optional[str] = None,
        mail_poll_interval_s: float = 120.0,
        mail_fetcher: Optional[MailFetcher] = None,
        offline: Optional[bool] = None,
    ) -> None:
        self.context_bus = context_bus
        self.store = ExecStateStore(db_path=db_path)
        self.mail_url = (mail_url or resolve_mail_url()).rstrip("/")
        self.mail_poll_interval_s = float(mail_poll_interval_s)
        self._mail_fetcher = mail_fetcher or _default_mail_fetcher
        if offline is None:
            raw_off = (os.environ.get("AITHER_OFFLINE") or "").strip().lower()
            self.offline = raw_off in ("1", "true", "yes", "on")
        else:
            self.offline = bool(offline)
        self.subscribed: bool = False
        self.events_received: int = 0
        self.cards_delivered: List[Dict[str, Any]] = []
        self._poll_task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()

    def start(self, *, enable_mail_poll: bool = True) -> None:
        """Subscribe directly in-process to ``ContextBus`` (zero HTTP self-polling)."""
        self._stop_event.clear()
        if not self.subscribed:
            self.context_bus.subscribe_callback(self.on_context_event)
            self.subscribed = True
        if enable_mail_poll and self.mail_poll_interval_s > 0:
            with suppress(RuntimeError):
                loop = asyncio.get_running_loop()
                self._poll_task = loop.create_task(
                    self._mail_poll_loop(),
                    name="aitherd-user-execd-mail-poll",
                )

    async def stop(self) -> None:
        self._stop_event.set()
        if self.subscribed:
            self.context_bus.unsubscribe_callback(self.on_context_event)
            self.subscribed = False
        if self._poll_task is not None:
            self._poll_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None

    def on_context_event(self, event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Direct in-process handler for ContextBus events (no HTTP round-trip)."""
        evt_type = str(event.get("type") or "").strip()
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if evt_type in ("mail.meeting_invite", "exec.meeting_invite"):
            self.events_received += 1
            return self.process_meeting_invite(payload)
        if evt_type in ("exec.flush_deferred", "hypr.fullscreen", "context.state_updated"):
            # When fullscreen clears or state changes, flush deferred cards if attention clears
            if evt_type == "hypr.fullscreen" and str(payload.get("raw") or "").strip() != "0":
                return None
            flushed = self.flush_deferred_cards()
            return {"flushed": len(flushed)}
        return None

    def _ingest_meeting_invite_sync(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Run SQLite WAL dedupe + persistence off the event loop (returns event metadata)."""
        msg_id = _derive_message_id(payload)
        if self.store.has_seen(msg_id):
            return {"ok": True, "message_id": msg_id, "action": "duplicate_skipped"}

        title = str(payload.get("title") or payload.get("subject") or "Untitled Meeting").strip()
        sender = str(payload.get("sender") or payload.get("from") or "unknown").strip()
        urgency = str(payload.get("urgency") or "normal").strip().lower()

        attention = self.context_bus.evaluate_attention(urgency=urgency, consume=True)
        card = {
            "message_id": msg_id,
            "title": title,
            "sender": sender,
            "urgency": urgency,
            "source": "aitherd-user.execd",
        }
        if not attention.get("can_interrupt", True):
            reason = str(attention.get("reason") or "attention_deferred")
            self.store.mark_seen(msg_id, title, sender, "deferred")
            row_id = self.store.enqueue_deferred_card(msg_id, card, reason)
            return {
                "ok": True,
                "message_id": msg_id,
                "action": "deferred",
                "reason": reason,
                "deferred_id": row_id,
            }

        self.store.mark_seen(msg_id, title, sender, "delivered")
        self.cards_delivered.append(card)
        return {"ok": True, "message_id": msg_id, "action": "delivered", "card": card}

    def _emit_ingest_event(self, res: Dict[str, Any]) -> Dict[str, Any]:
        action = res.get("action")
        if action == "deferred":
            self.context_bus.publish(
                "exec.card_deferred",
                {
                    "message_id": res["message_id"],
                    "deferred_id": res.get("deferred_id"),
                    "reason": res.get("reason"),
                },
                source="user_execd",
            )
            return {
                "ok": True,
                "message_id": res["message_id"],
                "action": "deferred",
                "reason": res.get("reason"),
            }
        if action == "delivered":
            card = res["card"]
            self.context_bus.publish(
                "exec.card_ready",
                {"message_id": res["message_id"], "title": card["title"], "sender": card["sender"]},
                source="user_execd",
            )
        return res

    def process_meeting_invite(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Deduplicate in SQLite WAL, consult AttentionGovernor in-process, deliver or defer."""
        return self._emit_ingest_event(self._ingest_meeting_invite_sync(payload))

    def flush_deferred_cards(self) -> List[Dict[str, Any]]:
        """Flush queued SQLite WAL deferred cards once AttentionGovernor clears."""
        pending = self.store.pending_deferred_cards()
        if not pending:
            return []
        flushed: List[Dict[str, Any]] = []
        for item in pending:
            card = item["card"]
            urgency = str(card.get("urgency") or "normal")
            att = self.context_bus.evaluate_attention(urgency=urgency, consume=True)
            if not att.get("can_interrupt", True):
                break
            self.store.mark_deferred_flushed(item["id"])
            self.cards_delivered.append(card)
            flushed.append(card)
            self.context_bus.publish(
                "exec.card_ready",
                {"message_id": item["message_id"], "flushed_from_deferred": True},
                source="user_execd",
            )
        return flushed

    async def poll_mail_once(self) -> List[Dict[str, Any]]:
        """Poll ``MailCore :8202`` and ingest invites off-loop (zero SQLite I/O on asyncio loop)."""
        if self.offline:
            host = (urllib.parse.urlparse(self.mail_url).hostname or "").strip().lower()
            if host not in ("127.0.0.1", "localhost", "::1"):
                return []
        messages = await asyncio.to_thread(self._mail_fetcher, self.mail_url)
        results: List[Dict[str, Any]] = []
        for msg in messages:
            raw_res = await asyncio.to_thread(self._ingest_meeting_invite_sync, msg)
            results.append(self._emit_ingest_event(raw_res))
        return results

    async def _mail_poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.mail_poll_interval_s)
                return
            except asyncio.TimeoutError:
                try:
                    await self.poll_mail_once()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("execd mail poll skipped: %s", exc)

    def status(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "subscribed_in_process": self.subscribed,
            "db_path": str(self.store.db_path),
            "journal_mode": self.store.journal_mode(),
            "mail_url": self.mail_url,
            "seen_count": self.store.seen_count(),
            "deferred_pending": len(self.store.pending_deferred_cards()),
            "delivered_count": len(self.cards_delivered),
            "events_received": self.events_received,
        }
