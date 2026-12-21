"""One live harness session: a process, an event stream, and a mailbox.

A session owns exactly one harness. It normalizes three very different process
shapes behind one interface:

- ``STRUCTURED_BIDI``  one long-lived process, JSON lines both ways (Claude Code)
- ``ONESHOT_PER_TURN`` a fresh process per turn (Gemini CLI, Codex, Aider)
- ``RAW_STREAM``       a long-lived process with byte stdio (a container shell)

Concurrency model
-----------------
Process I/O happens on plain threads, never on an event loop. The daemon is
async, and a blocking ``readline()`` inside a coroutine would stall every other
session on the same loop — a known failure mode when blocking primitives
enter the async event loop. Threads publish into a lock-guarded buffer;
async consumers poll that buffer. No blocking primitive ever touches the loop.

Durability
----------
Every event is appended to a JSONL transcript before it is fanned out, so a
session survives a client disconnect, a portal reload, or a phone dropping off
the tunnel. ``events_since(seq)`` replays from memory; the transcript is the
audit record and the thing Workforce/Strata can ingest later.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from adk.connectors import ConnectorEnvError
from adk.harnesses import focus as _focus
from adk.harnesses.events import EventKind, HarnessEvent, error, notice
from adk.harnesses.mod import apply_to_launch as apply_mod_to_launch
from adk.harnesses.models import ModelBinding, apply_binding
from adk.harnesses.registry import (
    HarnessSpec,
    LaunchSpec,
    Transport,
    prompt_on_argv_forced,
    resolve_binary,
)

#: Events kept in memory for reconnecting clients. The transcript on disk is
#: complete; this only bounds RAM for a long-running session.
MAX_BUFFERED_EVENTS = 5000

#: Hard ceiling on one positional page of ``events.jsonl`` (``read_events_page``).
MAX_EVENTS_PAGE = 1000

#: Character budget of the resume context a woken session is handed.
WAKE_CONTEXT_CHARS = int(os.environ.get("AITHER_HARNESS_WAKE_CONTEXT_CHARS", "6000"))


def session_root(root: Optional[Path] = None) -> Path:
    """The directory every session's ``<id>/events.jsonl`` lives under."""
    return Path(root) if root else Path(
        os.environ.get("AITHER_HARNESS_ROOT", Path.home() / ".aither" / "harness-sessions")
    )


def read_events_page(path: Path, after: int = 0, limit: int = 0) -> tuple[list[dict], bool]:
    """Events with ``seq > after`` from a transcript, oldest first: ``(page, more)``.

    The positional read of a session log: ``after`` is the last seq the caller holds,
    ``limit`` bounds the page (0 = up to ``MAX_EVENTS_PAGE``) and ``more`` says another
    page is waiting. A line that is not a JSON object with an int ``seq`` is skipped,
    never fatal: a torn last line from a crashed writer must not hide the rest.
    """
    cap = min(limit, MAX_EVENTS_PAGE) if limit > 0 else MAX_EVENTS_PAGE
    page: list[dict] = []
    more = False
    try:
        handle = Path(path).open("r", encoding="utf-8", errors="replace")
    except OSError:
        return [], False
    with handle:
        for line in handle:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            seq = obj.get("seq") if isinstance(obj, dict) else None
            if not isinstance(seq, int) or seq <= after:
                continue
            if len(page) >= cap:
                more = True
                break
            page.append(obj)
    return page, more


def resume_context(events: list[dict], budget: int = WAKE_CONTEXT_CHARS) -> str:
    """The tail of a session log as plain text a re-spawned harness can read.

    Turns become ``user:`` / ``assistant:`` lines, tool calls ``tool:`` and errors
    ``error:``; deltas of one turn are joined. Kept from the END within ``budget``
    characters, because the most recent turns are what a resume needs.
    """
    lines: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        text = "".join(buf).strip()
        if text:
            lines.append(f"assistant: {text}")
        buf.clear()

    for ev in events:
        kind = str(ev.get("kind") or "")
        if kind == EventKind.TEXT_DELTA.value:
            buf.append(str(ev.get("text") or ""))
            continue
        flush()
        if kind == EventKind.TURN_STARTED.value and ev.get("text"):
            lines.append(f"user: {str(ev['text']).strip()}")
        elif kind == EventKind.TOOL_CALL.value:
            lines.append(f"tool: {ev.get('tool') or '?'}")
        elif kind == EventKind.ERROR.value and ev.get("text"):
            lines.append(f"error: {str(ev['text']).strip()}")
    flush()
    out: list[str] = []
    used = 0
    for line in reversed(lines):
        if used + len(line) + 1 > budget:
            if not out:
                out.append(line[-budget:])
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(reversed(out))


#: Wall-clock ceiling on a ONESHOT_PER_TURN turn, in seconds.
#:
#: This exists because of a measured failure: an UNAUTHENTICATED Gemini CLI
#: hangs forever with no output and no exit. Without a ceiling the turn emitted
#: `turn.started` and then NOTHING — no text, no error, no completion — which
#: is indistinguishable from a model that is still thinking. The UI spins
#: forever and the operator debugs the wrong layer.
#:
#: A structured (bidi) harness does not need this: it streams events, so
#: silence there is already visible. A one-shot turn is one opaque process.
TURN_TIMEOUT_SECONDS = float(os.environ.get("AITHER_HARNESS_TURN_TIMEOUT", "600"))

#: How long a one-shot turn may produce NO output before we say so. Not a
#: failure — just the difference between "working" and "possibly wedged".
TURN_QUIET_NOTICE_SECONDS = float(os.environ.get("AITHER_HARNESS_TURN_QUIET", "45"))

#: Windows: never allocate a console for a child process. A scheduled or
#: background-spawned console window TAKES FOCUS on the logged-on desktop —
#: a known problem that CREATE_NO_WINDOW prevents.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


#: Environment markers Claude Code sets for ITS OWN children. A harness the daemon spawns
#: is a fresh top-level session, never a child of whatever launched the daemon.
NESTED_CLAUDE_MARKERS = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT",
                         "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE")
NESTED_CLAUDE_PREFIX = "CLAUDE_CODE_"
KEEP_CLAUDE_VARS = ("CLAUDE_CONFIG_DIR",)


def scrub_nested_claude_markers(env: dict) -> dict:
    """Drop every nested-session marker from ``env`` in place; return it."""
    for key in list(env):
        if key in KEEP_CLAUDE_VARS:
            continue
        if key in NESTED_CLAUDE_MARKERS or key.startswith(NESTED_CLAUDE_PREFIX):
            env.pop(key, None)
    return env


#: Tool names (lower-cased substrings) whose input names a file the agent changed.
_EDIT_TOOL_MARKERS = ("edit", "write", "patch", "file_change", "create")


def _feed_stdin(proc: "subprocess.Popen[str]", prompt: str) -> None:
    """Write a per-turn prompt to the child's stdin and close it (prompt_on_stdin).

    A child that exits before reading raises BrokenPipe here; that is the child's
    verdict on the turn, reported through its exit code, not a second error.
    Returns False when the prompt could not be fully delivered."""
    stdin = proc.stdin
    if stdin is None:
        return False
    try:
        stdin.write(prompt)
        stdin.flush()
        return True
    except (OSError, ValueError) as exc:
        logging.getLogger(__name__).debug("prompt not delivered on stdin: %s", exc)
        return False
    finally:
        try:
            stdin.close()
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).debug("closing the child's stdin: %s", exc)
        # Clear proc.stdin so a subsequent proc.communicate() does not try to flush
        # an already-closed pipe (ValueError on Python 3.12+).
        proc.stdin = None


def _write_prompt_file(directory: Path, turn: int, prompt: str) -> Path:
    """Write a oneshot turn prompt to a private (0600) temp file under *directory*.

    Keeping prompts off argv prevents local process-table snooping (`ps`,
    `/proc/<pid>/cmdline`). The caller always unlinks the file in ``finally``.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f".prompt-turn-{turn}-{uuid.uuid4().hex[:8]}.txt"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(str(path), flags, 0o600)
    try:
        if os.name != "nt":
            try:
                os.chmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(prompt)
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _edited_paths(event: HarnessEvent) -> list[str]:
    """File paths an edit-like TOOL_CALL carries, if any (best effort per harness)."""
    tool = (event.tool or "").lower()
    if not any(m in tool for m in _EDIT_TOOL_MARKERS):
        return []
    inp = event.data.get("input") if isinstance(event.data, dict) else None
    if not isinstance(inp, dict):
        return []
    out = []
    for key in ("file_path", "path", "notebook_path", "filename"):
        val = inp.get(key)
        if isinstance(val, str) and val:
            out.append(val)
    changes = inp.get("changes")
    if isinstance(changes, list):
        out += [c["path"] for c in changes
                if isinstance(c, dict) and isinstance(c.get("path"), str) and c["path"]]
    elif isinstance(changes, dict):
        out += [k for k in changes if isinstance(k, str) and k]
    return out


class SessionState(str):
    STARTING = "starting"
    READY = "ready"
    BUSY = "busy"
    IDLE = "idle"
    EXITED = "exited"
    FAILED = "failed"


@dataclass
class SessionConfig:
    """Everything needed to create a session."""

    harness: str = "claude"
    cwd: str = ""
    model_profile: str = ""
    model: str = ""
    permission_mode: str = ""
    resume_session_id: str = ""
    system_prompt_append: str = ""
    add_dirs: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=list)
    mcp_config: str = ""
    target: str = ""
    extra_args: list[str] = field(default_factory=list)
    title: str = ""
    #: Free-form owner tag (portal user id, workforce agent id) for attribution.
    owner: str = ""
    #: Sovereign agent id for a relay session (``aither``, ``atlas``, ``lyra``…).
    agent: str = ""
    #: Agent ids sharing a group-chat room.
    participants: list[str] = field(default_factory=list)
    #: Genesis base URL override for relay/group sessions.
    base_url: str = ""
    #: Per-session ceiling on a one-shot turn, in seconds (0 = module default).
    turn_timeout: float = 0.0
    #: Opt-in: may a PEER agent's steer be typed straight into this session's pty
    #: (tier 1)? Default off; the owner still lands immediately either way. A peer's
    #: text arrives framed with its provenance whichever tier carries it.
    allow_peer_input: bool = False
    #: The daemon principal that started this session (``owner``, ``agent:<label>``).
    #: Set by the daemon from the AUTHENTICATED caller at ``POST /sessions`` and never
    #: read from the request body: it is what lets a spawner prompt and end the
    #: session it started without that session opting in to every peer.
    spawned_by: str = ""
    #: Opt-in connector env for this child. Only ``["github"]`` is accepted: the
    #: connected GitHub account reaches git and gh (``adk.connectors.resolve_git_env``,
    #: held server-side to the agent's ``git`` grant). Default empty: the child gets
    #: NO connector token, and none inherited from the daemon either.
    connectors: list[str] = field(default_factory=list)
    #: Optional Antigravity multi-account selector (``agy-swap-rs --use-account``):
    #: a slot number, alias, email, or ``"auto"`` to route to the healthiest pool.
    account: str = ""


#: How long a resolved GitHub git env is reused across one session's spawns
#: (a one-shot harness spawns per turn; a revoked grant shows within this).
CONNECTOR_ENV_TTL_S = 300.0


class HarnessSession:
    """A live harness process plus its normalized event stream."""

    def __init__(
        self,
        spec: HarnessSpec,
        config: SessionConfig,
        binding: Optional[ModelBinding] = None,
        *,
        root: Optional[Path] = None,
        session_id: str = "",
    ) -> None:
        self.id = session_id or uuid.uuid4().hex[:16]
        self.spec = spec
        self.config = config
        self.binding = binding
        self.state: str = SessionState.STARTING
        self.created_at = time.time()
        self.last_activity = self.created_at
        self.exit_code: Optional[int] = None
        self.turn = 0
        #: The harness's OWN session id, learned from its init event. This is
        #: what --resume takes, and is not the same as self.id.
        self.harness_session_id = ""
        self.reported_model = ""

        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.RLock()
        self._events: list[HarnessEvent] = []
        self._seq = 0
        self._threads: list[threading.Thread] = []
        self._closed = threading.Event()

        self.dir = session_root(root) / self.id
        self.dir.mkdir(parents=True, exist_ok=True)
        self._transcript = self.dir / "events.jsonl"
        #: The config a later ``wake`` re-spawns from. ``SessionManager.wake`` points
        #: this at the ORIGINAL config so a resume block is never stacked twice.
        self.persist_config: SessionConfig = config

        # Session-focus record state (non-Claude harnesses only; see _track_focus).
        self._focus_asks: list[str] = []
        self._focus_files: list[str] = []
        self._focus_turn_text: list[str] = []
        self._focus_report = ""

        #: (resolved_at, env) for the opted-in connector env; see _connector_env.
        self._connector_env_cache: Optional[tuple[float, dict[str, str]]] = None

    # ── event plumbing ──────────────────────────────────────────────────────

    def _emit(self, event: HarnessEvent) -> HarnessEvent:
        """Stamp, persist and buffer one event. Safe from any thread."""
        with self._lock:
            self._seq += 1
            event.seq = self._seq
            event.session_id = self.id
            self.last_activity = time.time()
            if not event.turn:
                event.turn = self.turn
            self._events.append(event)
            if len(self._events) > MAX_BUFFERED_EVENTS:
                del self._events[: len(self._events) - MAX_BUFFERED_EVENTS]
            payload = event.to_dict()
        # Transcript write is outside the lock: it is I/O, and a slow disk must
        # not serialize the reader threads. A failed append is reported inline
        # rather than swallowed — losing the audit record silently is worse
        # than a noisy session.
        try:
            with self._transcript.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload) + "\n")
        except OSError as exc:
            sys.stderr.write(f"[harness {self.id}] transcript write failed: {exc}\n")
        self._track_focus(event)
        return event

    @property
    def writes_focus_record(self) -> bool:
        """True for harnesses whose focus record this session must write itself.

        Claude Code writes its own from the session-focus Stop hook; a raw pty
        (terminal, sandbox, claude-tty) has no turn structure to summarize.
        """
        return not self.spec.id.startswith("claude") and self.spec.transport != Transport.PTY_STREAM

    def _track_focus(self, event: HarnessEvent) -> None:
        """Fold one event into the session-focus record; write it on turn end.

        Fail-open: a focus record is a convenience, never a reason to break a turn.
        """
        try:
            if not self.writes_focus_record:
                return
            kind = event.kind
            with self._lock:
                if kind == EventKind.TURN_STARTED:
                    ask = _focus.clean(event.text, _focus.MAX_ASK)
                    if ask:
                        self._focus_asks.append(ask)
                    self._focus_turn_text = []
                    return
                if kind == EventKind.TEXT_DELTA:
                    self._focus_turn_text.append(event.text or "")
                    return
                if kind == EventKind.TOOL_CALL:
                    for path in _edited_paths(event):
                        if path not in self._focus_files:
                            self._focus_files.append(path)
                    return
                if kind != EventKind.TURN_COMPLETED:
                    return
                prose = "".join(self._focus_turn_text).strip()
                if prose:
                    self._focus_report = prose
                self._focus_turn_text = []
                asks, files = list(self._focus_asks), list(self._focus_files)
                report = self._focus_report
            # File I/O outside the lock, like the transcript append above.
            _focus.write_record(
                session_id=self.id,
                project=os.path.abspath(self.config.cwd or os.getcwd()),
                asks=asks,
                files=files,
                report=report,
                transcript=str(self._transcript),
            )
        except Exception as exc:  # noqa: BLE001 -- fail-open, but say so
            sys.stderr.write(f"[harness {self.id}] focus record not written: {exc!r}\n")

    def events_since(self, seq: int = 0, limit: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            out = [e.to_dict() for e in self._events if e.seq > seq]
        return out[-limit:] if limit else out

    def events_page(self, after: int = 0, limit: int = 0) -> tuple[list[dict[str, Any]], bool]:
        """The positional read: events with ``seq > after``, oldest first, ``(page, more)``.

        Served from memory when the buffer still holds ``after + 1``; otherwise from
        ``events.jsonl``, which is complete where the buffer is bounded. ``limit=0``
        from memory answers every buffered event after the cursor (the shape the
        ``?since=`` readers already depend on); from disk it is ``MAX_EVENTS_PAGE``.
        """
        with self._lock:
            covered = not self._events or self._events[0].seq <= after + 1
            if covered:
                rest = [e.to_dict() for e in self._events if e.seq > after]
        if covered:
            if limit <= 0:
                return rest, False
            cap = min(limit, MAX_EVENTS_PAGE)
            return rest[:cap], len(rest) > cap
        return read_events_page(self._transcript, after, limit)

    def resume_from(self, last_seq: int, harness_session_id: str = "") -> None:
        """Continue an existing log: the next event is ``last_seq + 1``. Before start()."""
        with self._lock:
            self._seq = max(self._seq, int(last_seq))
        if harness_session_id and not self.harness_session_id:
            self.harness_session_id = harness_session_id

    def persist_session_file(self) -> None:
        """Write ``session.json`` beside the log so a dead session can be woken."""
        try:
            (self.dir / "session.json").write_text(
                json.dumps({"id": self.id, "config": asdict(self.persist_config)}),
                encoding="utf-8",
            )
        except OSError as exc:
            sys.stderr.write(f"[harness {self.id}] session.json not written: {exc}\n")

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    # ── lifecycle ───────────────────────────────────────────────────────────

    def _connector_env(self) -> dict[str, str]:
        """The opted-in connector env (GitHub for git/gh), or ``{}`` when not opted in.

        Raises :class:`adk.connectors.ConnectorEnvError` -- the spawn refuses -- on
        any failure: a child that asked for GitHub must not start without it and
        fail later at ``git push`` for a reason nobody can see.
        """
        wanted = [str(c).strip().lower() for c in (self.config.connectors or [])
                  if str(c).strip()]
        if not wanted:
            return {}
        from adk import connectors as adk_connectors

        refused = sorted(set(wanted) - set(adk_connectors.ENV_INJECTABLE))
        if refused:
            raise ConnectorEnvError(
                f"connectors {refused} are never env-injected into a harness child "
                f"(only {list(adk_connectors.ENV_INJECTABLE)}); agents reach them "
                "through server-side tools")
        cached = self._connector_env_cache
        if cached and time.time() - cached[0] < CONNECTOR_ENV_TTL_S:
            return dict(cached[1])
        env = adk_connectors.resolve_git_env(self.config.agent or self.config.owner,
                                             bearer=adk_connectors.daemon_bearer())
        self._connector_env_cache = (time.time(), dict(env))
        return env

    def _child_env(self) -> dict[str, str]:
        from adk.connectors import git_child_env, strip_inherited_connector_env

        # Resolve FIRST: a refusal raises before any env is built.
        granted = self._connector_env()
        env = dict(os.environ)
        # No connector or GitHub token is inherited from the daemon's own
        # environment: a stale CONNECTOR_GMAIL_TOKEN / GH_TOKEN there would otherwise
        # reach every child whatever was granted. Only an opted-in resolve adds one.
        strip_inherited_connector_env(env)
        if self.binding is not None:
            env = apply_binding(env, self.binding)
        # A child harness must never inherit our own stream-json wiring -- nor the
        # markers that say "you are INSIDE a Claude Code session". Measured 2026-09-19:
        # a daemon started from a Claude Code shell (which is how awsh reaches it) carried
        # CLAUDECODE, CLAUDE_CODE_SESSION_ID, CLAUDE_CODE_MESSAGING_* and CLAUDE_PID; a
        # claude-tty spawned under them rendered NOTHING (23 bytes of pty output, no
        # banner) while a plain shell in the same daemon worked. CLAUDE_CONFIG_DIR is the
        # owner's own setting and stays.
        scrub_nested_claude_markers(env)
        env["AITHER_HARNESS_SESSION"] = self.id
        token = granted.get("CONNECTOR_GITHUB_TOKEN", "")
        if token:
            git_child_env(token, env)
        # After the scrub, which removes the very variable this sets.
        apply_mod_to_launch(self.spec.id, self.config.owner, env, [])
        # Propagate the local aw-hub & toolpack wiring into spawned harness sessions.
        hub_port = (
            env.get("AW_HUB_PORT")
            or env.get("AWNIX_HUB_PORT")
            or ""
        ).strip()
        if not hub_port and env.get("AWNIX_HARNESS_PORT", "").strip().isdigit():
            hub_port = str(int(env["AWNIX_HARNESS_PORT"].strip()) + 1)
        if hub_port:
            env.setdefault("AW_HUB_PORT", hub_port)
            env.setdefault("AWNIX_HUB_PORT", hub_port)
            env.setdefault("AITHER_MCP_GATEWAY", f"http://127.0.0.1:{hub_port}")
            env.setdefault("AITHER_MCP_GATEWAY_TRUSTED", "1")
        env.setdefault("AW_HUB_HOME", str(Path.home() / ".aither" / "aw-hub"))
        if self.spec.child_env is not None:
            self.spec.child_env(env)
        return env

    def _launch_spec(self, prompt: str = "", prompt_file: str = "") -> LaunchSpec:
        return LaunchSpec(
            cwd=self.config.cwd,
            model=self.config.model,
            setting_sources=(
                self.binding.claude_setting_sources() if self.binding is not None else ""
            ),
            permission_mode=self.config.permission_mode,
            resume_session_id=self.config.resume_session_id or self.harness_session_id,
            system_prompt_append=self.config.system_prompt_append,
            add_dirs=list(self.config.add_dirs),
            allowed_tools=list(self.config.allowed_tools),
            mcp_config=self.config.mcp_config,
            prompt=prompt,
            prompt_file=prompt_file,
            target=self.config.target,
            extra_args=apply_mod_to_launch(
                self.spec.id, self.config.owner, {}, list(self.config.extra_args)
            ),
            title=self.config.title,
            account=self.config.account,
        )

    def start(self) -> None:
        """Start the session. Non-blocking: readers run on their own threads."""
        self._emit(
            HarnessEvent(
                kind=EventKind.SESSION_STARTING,
                text=f"{self.spec.label}",
                data={
                    "harness": self.spec.id,
                    "transport": self.spec.transport.value,
                    "cwd": self.config.cwd,
                    "model_binding": self.binding.redacted() if self.binding else None,
                },
            )
        )

        if self.spec.transport == Transport.HTTP_STREAM:
            # Nothing to spawn — turns are relayed by the manager.
            self.state = SessionState.READY
            self._emit(
                HarnessEvent(kind=EventKind.SESSION_READY, text="relay", data={"relay": True})
            )
            return

        if self.spec.transport == Transport.ONESHOT_PER_TURN:
            # Nothing runs until the first turn arrives.
            self.state = SessionState.IDLE
            self._emit(
                HarnessEvent(
                    kind=EventKind.SESSION_READY,
                    text="idle (process starts per turn)",
                    data={"per_turn": True},
                )
            )
            return

        self._spawn_persistent()

    def _spawn_persistent(self) -> None:
        path = resolve_binary(self.spec)
        if not path:
            self.state = SessionState.FAILED
            self._emit(
                error(
                    f"{self.spec.label} is not installed on this host.",
                    harness=self.spec.id,
                    install_hint=self.spec.install_hint,
                )
            )
            self._emit(HarnessEvent(kind=EventKind.SESSION_EXITED, data={"exit_code": None}))
            return

        argv = self.spec.argv(self._launch_spec())
        argv[0] = path
        cwd = self.config.cwd or os.getcwd()
        try:
            self._proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                env=self._child_env(),
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=_NO_WINDOW,
            )
        except ConnectorEnvError as exc:
            self.state = SessionState.FAILED
            self._emit(error(f"{self.spec.label} not started: {exc}", connector_env=True))
            self._emit(HarnessEvent(kind=EventKind.SESSION_EXITED, data={"exit_code": None}))
            return
        except (OSError, ValueError) as exc:
            self.state = SessionState.FAILED
            self._emit(error(f"failed to start {self.spec.label}: {exc}", argv=argv[:2]))
            self._emit(HarnessEvent(kind=EventKind.SESSION_EXITED, data={"exit_code": None}))
            return

        self._start_reader(self._proc.stdout, stream="stdout")
        self._start_reader(self._proc.stderr, stream="stderr")
        self._start_waiter(self._proc)
        self.state = SessionState.READY

    def _start_reader(self, handle: Any, *, stream: str = "stdout") -> None:
        thread = threading.Thread(
            target=self._pump,
            args=(handle, stream),
            name=f"harness-{stream}-{self.id}",
            daemon=True,
        )
        thread.start()
        self._threads.append(thread)

    def _pump(self, handle: Any, stream: str) -> None:
        """Read one output stream to EOF, translating each line into events.

        Runs on a thread. Every line produces at least one event: an
        unclassifiable line becomes RAW rather than vanishing, because a
        silently dropped line is how a harness protocol change gets
        misdiagnosed as "the model stopped responding".
        """
        if handle is None:
            return
        try:
            for line in handle:
                line = line.rstrip("\r\n")
                if not line:
                    continue
                if stream == "stderr":
                    # stderr is diagnostics, not model output. Surfaced as a
                    # notice so it is visible without polluting the transcript
                    # as assistant text.
                    self._emit(notice(line, stream="stderr"))
                    continue
                for event in self._translate_line(line):
                    self._observe(event)
                    self._emit(event)
        except (OSError, ValueError) as exc:
            self._emit(error(f"{stream} reader failed: {exc}"))
        finally:
            try:
                handle.close()
            except OSError as exc:
                # The stream is already gone. Nothing to recover, but say so —
                # a silently swallowed close is indistinguishable from a reader
                # that exited cleanly, and that difference matters when a
                # session ends for no visible reason.
                sys.stderr.write(
                    f"[harness {self.id}] {stream} close failed: {exc}\n"
                )

    def _translate_line(self, line: str) -> list[HarnessEvent]:
        if not self.spec.json_lines:
            return self.spec.translate(line)
        try:
            obj = json.loads(line)
        except ValueError:
            from adk.harnesses.events import raw as _raw

            return [_raw(line, reason="not json")]
        return self.spec.translate(obj)

    def _observe(self, event: HarnessEvent) -> None:
        """Learn session facts from outgoing events, and assert the model.

        The model assertion is the point: a per-session binding that silently
        did not take (because a global settings.json overrode it) would
        otherwise run an entire task on the wrong provider while the UI label
        says what you asked for.
        """
        if event.kind == EventKind.SESSION_READY:
            self.harness_session_id = str(event.data.get("harness_session_id") or "")
            self.reported_model = str(event.data.get("model") or "")
            self.state = SessionState.IDLE
            expected = self.binding.expected_model if self.binding else ""
            if expected and self.reported_model and self.reported_model != expected:
                self._emit(
                    notice(
                        f"model mismatch: asked for {expected!r}, harness reports "
                        f"{self.reported_model!r} — a global settings.json env block "
                        "may be overriding this session",
                        expected=expected,
                        reported=self.reported_model,
                        severity="warning",
                    )
                )
        elif event.kind == EventKind.TURN_COMPLETED:
            self.state = SessionState.IDLE
            harness_sid = str(event.data.get("harness_session_id") or "")
            if harness_sid:
                self.harness_session_id = harness_sid

    def _start_waiter(self, proc: subprocess.Popen) -> None:
        def wait() -> None:
            code = proc.wait()
            self.exit_code = code
            if self.state != SessionState.FAILED:
                self.state = SessionState.EXITED
            self._emit(
                HarnessEvent(
                    kind=EventKind.SESSION_EXITED,
                    text=f"exit {code}",
                    data={"exit_code": code},
                )
            )
            self._closed.set()

        thread = threading.Thread(target=wait, name=f"harness-wait-{self.id}", daemon=True)
        thread.start()
        self._threads.append(thread)

    # ── turns ───────────────────────────────────────────────────────────────

    def submit(self, text: str) -> bool:
        """Deliver ``text`` as a COMPLETE turn.

        For a structured or one-shot harness that is exactly :meth:`send`. A pty
        harness overrides it to add the Enter a terminal needs. Dispatchers call THIS,
        never ``send``: measured 2026-09-19, the steer dispatcher's tier 1 called
        ``send(text)`` on a pty and then reported ``landed_now=True`` / "the agent has
        it now" -- for a terminal that would have been a line sitting unsubmitted in
        the input box, a receipt lying by one keystroke.
        """
        return self.send(text)

    def send(self, text: str) -> bool:
        """Deliver one user turn. Returns False when the session cannot take it."""
        if self.spec.transport == Transport.ONESHOT_PER_TURN:
            return self._send_oneshot(text)
        if self.spec.transport == Transport.HTTP_STREAM:
            self._emit(error("relay harness turns are delivered by the manager"))
            return False

        proc = self._proc
        if proc is None or proc.poll() is not None:
            self._emit(error("session is not running"))
            return False

        with self._lock:
            self.turn += 1
            turn = self.turn
        self._emit(HarnessEvent(kind=EventKind.TURN_STARTED, text=text, turn=turn))
        self.state = SessionState.BUSY

        # PTY sessions never reach here — PtyHarnessSession.send() owns raw
        # keystroke delivery. Everything that DOES reach here is a structured
        # harness and must encode its turn.
        encode = self.spec.encode_input
        if encode is None:
            self._emit(error(f"harness '{self.spec.id}' cannot encode input"))
            return False
        line = encode(text) + "\n"

        try:
            assert proc.stdin is not None
            proc.stdin.write(line)
            proc.stdin.flush()
        except (OSError, ValueError, AssertionError) as exc:
            self._emit(error(f"write to harness failed: {exc}"))
            return False
        return True

    def _prompt_with_context(self, text: str) -> str:
        """The turn prompt, carrying the session context when argv cannot.

        A harness that resumes its own session has the context from turn one, so it
        is sent once; a fresh process per turn (codex exec, aider --message) needs
        it every turn or it forgets the doctrine and the memory by turn two.

        Antigravity uses the opening line of the initial prompt for ``state.summary``
        and auto-title generation, so placing ``<session-context>`` first caused
        sidebar titles like "Six Pillars Reasoning Framework Guidelines". Place the
        actual task first for Antigravity and append ``<session-context>`` after it.
        """
        ctx = (self.config.system_prompt_append or "").strip()
        if not ctx or not getattr(self.spec, "prompt_carries_context", False):
            return text
        if self.spec.supports_resume and self.harness_session_id:
            return text
        if self.spec.id == "antigravity":
            return f"{text}\n\n<session-context>\n{ctx}\n</session-context>"
        return f"<session-context>\n{ctx}\n</session-context>\n\n{text}"

    def _send_oneshot(self, text: str) -> bool:
        with self._lock:
            self.turn += 1
            turn = self.turn
        self._emit(HarnessEvent(kind=EventKind.TURN_STARTED, text=text, turn=turn))

        if self.spec.id == "antigravity" and self.config.account:
            from adk.harnesses.agy_swap import INSTALL_HINT as _AGY_SWAP_HINT
            from adk.harnesses.agy_swap import find_agy_swap_binary

            path = find_agy_swap_binary()
            if not path:
                self._emit(
                    error(
                        "agy-swap-rs is not installed on this host (required for account isolation).",
                        install_hint=_AGY_SWAP_HINT,
                    )
                )
                return False
        else:
            path = resolve_binary(self.spec)
            if not path:
                self._emit(
                    error(
                        f"{self.spec.label} is not installed on this host.",
                        install_hint=self.spec.install_hint,
                    )
                )
                return False

        prompt = self._prompt_with_context(text)
        legacy_argv = prompt_on_argv_forced()
        on_stdin = bool(getattr(self.spec, "prompt_on_stdin", False)) and not legacy_argv
        via_file = (
            bool(getattr(self.spec, "prompt_via_file", False))
            and not legacy_argv
            and not on_stdin
        )
        prompt_path: Optional[Path] = None
        if via_file:
            try:
                prompt_path = _write_prompt_file(self.dir, turn, prompt)
            except OSError as exc:
                self._emit(error(f"failed to stage prompt file for {self.spec.label}: {exc}"))
                return False
            argv = self.spec.argv(self._launch_spec(prompt="", prompt_file=str(prompt_path)))
        elif on_stdin:
            argv = self.spec.argv(self._launch_spec(prompt=""))
        else:
            argv = self.spec.argv(self._launch_spec(prompt=prompt))
        argv[0] = path
        self.state = SessionState.BUSY
        seq_at_start = self.last_seq

        def run() -> None:
            try:
                try:
                    proc = subprocess.Popen(
                        argv,
                        stdin=subprocess.PIPE if on_stdin else subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        cwd=self.config.cwd or os.getcwd(),
                        env=self._child_env(),
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        bufsize=1,
                        creationflags=_NO_WINDOW,
                    )
                except ConnectorEnvError as exc:
                    self._emit(error(f"turn not started: {exc}", connector_env=True))
                    self.state = SessionState.IDLE
                    return
                except (OSError, ValueError) as exc:
                    self._emit(error(f"failed to start {self.spec.label}: {exc}"))
                    self.state = SessionState.IDLE
                    return
                self._proc = proc
                out = threading.Thread(
                    target=self._pump, args=(proc.stdout, "stdout"), daemon=True
                )
                err = threading.Thread(
                    target=self._pump, args=(proc.stderr, "stderr"), daemon=True
                )
                out.start()
                err.start()
                if on_stdin:
                    # After the pumps start, so a child that writes before it reads
                    # cannot deadlock against a full stdout pipe.
                    threading.Thread(
                        target=_feed_stdin, args=(proc, prompt), daemon=True
                    ).start()

                timeout = self.config.turn_timeout or TURN_TIMEOUT_SECONDS
                started = time.time()
                timed_out = False
                quiet_warned = False
                code: Optional[int] = None
                while True:
                    try:
                        code = proc.wait(timeout=1.0)
                        break
                    except subprocess.TimeoutExpired:
                        elapsed = time.time() - started
                        if not quiet_warned and elapsed >= TURN_QUIET_NOTICE_SECONDS:
                            # Only say "quiet" if it really has produced nothing.
                            if self.last_seq <= seq_at_start:
                                quiet_warned = True
                                self._emit(
                                    notice(
                                        f"{self.spec.label} has produced no output in "
                                        f"{int(elapsed)}s",
                                        quiet_seconds=int(elapsed),
                                    )
                                )
                        if elapsed >= timeout:
                            timed_out = True
                            proc.kill()
                            code = proc.wait(timeout=10)
                            break

                out.join(timeout=5)
                err.join(timeout=5)
                if timed_out:
                    # Loud, and it names the likely cause. A one-shot harness that
                    # hangs with no output is almost always waiting on auth.
                    self._emit(
                        error(
                            f"{self.spec.label} turn exceeded {int(timeout)}s and was killed. "
                            "A one-shot harness that produces no output is usually "
                            "unauthenticated — run it once interactively to sign in.",
                            timeout_seconds=int(timeout),
                            harness=self.spec.id,
                        )
                    )
                self._emit(
                    HarnessEvent(
                        kind=EventKind.TURN_COMPLETED,
                        text="",
                        data={
                            "is_error": timed_out or code != 0,
                            "exit_code": code,
                            "timed_out": timed_out,
                        },
                        turn=turn,
                    )
                )
                self.state = SessionState.IDLE
            finally:
                if prompt_path is not None:
                    try:
                        prompt_path.unlink(missing_ok=True)
                    except OSError as exc:
                        sys.stderr.write(
                            f"[harness {self.id}] prompt file cleanup failed: {exc}\n"
                        )

        thread = threading.Thread(target=run, name=f"harness-turn-{self.id}", daemon=True)
        thread.start()
        self._threads.append(thread)
        return True

    def interrupt(self) -> bool:
        """Cancel the in-flight turn without killing a persistent session."""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return False
        if self.spec.transport == Transport.ONESHOT_PER_TURN:
            proc.terminate()
            self._emit(notice("turn interrupted"))
            return True
        # Structured harnesses have no interrupt channel on stdin; the honest
        # answer is that we cannot, rather than pretending it worked.
        self._emit(notice("interrupt not supported by this harness transport"))
        return False

    def stop(self, timeout: float = 8.0) -> None:
        """Stop the session and do not return until the exit is RECORDED.

        Setting the closed flag here rather than waiting for the waiter thread
        would let a caller observe ``exit_code is None`` and no SESSION_EXITED
        event on a session that had in fact exited cleanly — a stop that
        reports less than it achieved.
        """
        proc = self._proc
        if proc is None:
            self.state = SessionState.EXITED
            self._emit(HarnessEvent(kind=EventKind.SESSION_EXITED, data={"exit_code": None}))
            self._closed.set()
            return
        if proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except (OSError, ValueError) as exc:
                sys.stderr.write(f"[harness {self.id}] stdin close failed: {exc}\n")
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=timeout)
        # The waiter thread owns exit_code and the SESSION_EXITED event; give it
        # a bounded moment to publish before we declare the session closed.
        if not self._closed.wait(timeout=min(timeout, 5.0)):
            self.state = SessionState.EXITED
            self.exit_code = proc.returncode
            self._emit(
                HarnessEvent(
                    kind=EventKind.SESSION_EXITED,
                    text=f"exit {proc.returncode}",
                    data={"exit_code": proc.returncode, "note": "recorded by stop()"},
                )
            )
            self._closed.set()

    def wait_closed(self, timeout: Optional[float] = None) -> bool:
        return self._closed.wait(timeout)

    # ── introspection ───────────────────────────────────────────────────────

    def info(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "harness": self.spec.id,
            "harness_label": self.spec.label,
            "transport": self.spec.transport.value,
            "state": self.state,
            "title": self.config.title or self.spec.label,
            "cwd": self.config.cwd,
            "owner": self.config.owner,
            # Echoed so a caller can see which tabs opted in to peer input at spawn.
            "allow_peer_input": bool(self.config.allow_peer_input),
            "spawned_by": str(getattr(self.config, "spawned_by", "") or ""),
            "created_at": self.created_at,
            "last_activity": self.last_activity,
            "turn": self.turn,
            "last_seq": self.last_seq,
            "exit_code": self.exit_code,
            "harness_session_id": self.harness_session_id,
            "reported_model": self.reported_model,
            "account": str(getattr(self.config, "account", "") or ""),
            "model_binding": self.binding.redacted() if self.binding else None,
            "transcript": str(self._transcript),
        }
