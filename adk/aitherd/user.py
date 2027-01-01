"""``aitherd user`` — Per-UID Unix-first user session daemon (Python >=3.10, public-safe).

Consolidates the per-user session surfaces behind ONE primary Unix domain socket
(``$XDG_RUNTIME_DIR/aither/user.sock``, mode ``0600``, kernel ``SO_PEERCRED``
verified) plus optional Phase-1 compatibility loopback listeners strictly on
``127.0.0.1`` (``AWNIX_USER_PORT``, ``AWNIX_AGENT_PORT``, ``AWNIX_HARNESS_PORT``,
``AWNIX_HUB_PORT``).

Strict Domain-Separated Auth (NEVER collapsed into one shared token):
  - ``/agent/*`` (+ legacy ``/chat``, ``/cli/*``): ``X-Aither-Local-Token``
    (``~/.aither/daemon-token``), never admitted in CORS.
  - ``/harness/*``: ``Authorization: Bearer`` (``~/.aither/harness_token``) OR
    scoped ``awconnect`` token restricted strictly to ``AWCONNECT_PATHS``.
  - ``/hub/mcp``: ``X-Aw-Hub-Token`` (``~/.aither/aw-hub/token``) + hard HTTP
    ``403`` on ANY ``Origin`` header + strict loopback ``Host`` check; spawns
    external MCP stdio bricks (``awm``, ``awgit``, ``awrelay``, ``awgraph``,
    ``awdecide``, ``awfind``, ``awprism``, ``awfocus``) lazily as isolated child
    processes with idle TTL reap.
  - ``/context/*`` & ``/events``: ``user.sock`` (``0600`` + ``SO_PEERCRED``) OR
    ``X-Aither-Local-Token`` + hard HTTP ``403`` on ANY ``Origin`` header;
    lazily attaches Hyprland ``socket2`` ONLY when ``$XDG_RUNTIME_DIR/hypr``
    exists (headless SSH/linger safe).
  - ``/desktop-ux/*``: ``user.sock`` (``0600`` + ``SO_PEERCRED``) ONLY — NEVER
    reachable over TCP loopback even with a valid token.
  - ``/a2a/*``: enforces ``AITHER_A2A_REQUIRE_TRUST=true`` Ed25519 peer
    signature + trust-list + replay verification (fail-closed).
  - ``/rc/*`` (``/rc/status``, ``/rc/off``): opt-in Remote Control lifecycle
    (starts ONLY when ``AITHER_OFFLINE != 1`` and non-empty ``auth.json``
    exists); ``GET /rc/status`` allows ``user.sock``, owner harness bearer, or
    scoped ``awconnect`` token; ``POST /rc/off`` is strictly owner-only.
  - ``/ui/*`` (``/ui/console/*``, ``/ui/strata/*``, ``/ui/mission/*``):
    consolidated RC1 UIs retiring ``:9444``/``:9445``/``:9446``; requires
    ``user.sock`` or ``X-Aither-Local-Token``, hard HTTP ``403`` on ANY
    ``Origin`` header + loopback ``Host`` check, and strictly preserves
    ``Set-Cookie`` ``Secure`` flags verbatim.

Phase 2 Track B in-process subsystems:
  - :mod:`adk.aitherd.user_context`: ContextBus + AttentionGovernor (retires ``:9447``)
  - :mod:`adk.aitherd.user_execd`: Executive Assistant + SQLite WAL + ``MailCore :8202``
  - :mod:`adk.aitherd.user_awrise`: Drift-free monotonic 60s detached wake clock
  - :mod:`adk.aitherd.user_rc`: Opt-in Remote Control supervisor
  - :mod:`adk.aitherd.user_ui`: Consolidated ``/ui/console/*``, ``/ui/strata/*``, ``/ui/mission/*``

Also provides ``aitherd user a2a-tailnet``: a narrowed Tailnet-only forwarder
that binds strictly to the live ``100.64.0.0/10`` Tailscale IPv4 and forwards
ONLY ``/a2a/*`` requests to ``$XDG_RUNTIME_DIR/aither/user.sock``.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from adk.aitherd.user_awrise import AwriseClock, WakeSpec
from adk.aitherd.user_context import ContextBus as ContextBus
from adk.aitherd.user_context import validate_context_state_updates
from adk.aitherd.user_execd import DEFAULT_MAIL_URL, UserExecd
from adk.aitherd.user_rc import UserRCManager
from adk.aitherd.user_ui import (
    UserUIRouter,
    _NoRedirectHandler,
    _resolve_console_tls_context,
    preserve_set_cookie_headers,
    validate_loopback_console_backend,
)

logger = logging.getLogger("adk.aitherd.user")

#: Scoped paths permitted for paired ``awconnect`` extension tokens under ``/harness/*``.
#: Mirrors ``adk.harnesses.pairing.AWCONNECT_PATHS`` so this module stays self-contained.
DEFAULT_AWCONNECT_PATHS: Tuple[str, ...] = (
    "/decisions",
    "GET /sessions",
    "GET /rooms",
    "POST /voice/route",
    "/voice/active-target",
    "GET /personas/homes",
    "GET /swarms",
    "POST /swarms",
    "GET /rc/status",
    "/context",
    "GET /shell",
    "/desk/phone",
)

#: Allowed action enum for ``/desktop-ux/*`` (matches ``aitherd-broker`` ``desktop.ux_forward``).
DESKTOP_UX_ACTIONS: frozenset[str] = frozenset({"scroll", "voice", "posture", "display"})

#: External MCP stdio bricks spawned lazily as isolated child processes by ``/hub/mcp``.
DEFAULT_MCP_BRICKS: Dict[str, Tuple[str, ...]] = {
    "awm": ("awm", "mcp"),
    "awgit": (sys.executable, "-m", "awgit.mcp_server"),
    "awrelay": ("awrelay", "mcp"),
    "awgraph": ("awgraph", "mcp"),
    "awdecide": ("awdecide", "mcp"),
    "awfind": ("awfind", "mcp"),
    "awprism": ("awprism", "mcp"),
    "awfocus": ("awfocus", "mcp"),
}

#: RFC 6598 CGNAT range used by Tailscale/Headscale Tailnets.
TAILNET_NET = ipaddress.IPv4Network("100.64.0.0/10")

_MAX_HEADER_BYTES = 64 * 1024
_MAX_BODY_BYTES = 4 * 1024 * 1024

# ``SO_PEERCRED`` constant on Linux (17 on x86_64/arm64/riscv64).
_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)


# ── systemd sd_notify helper ─────────────────────────────────────────────────


def sd_notify(state: str, notify_socket: Optional[str] = None) -> bool:
    """Send a systemd ``sd_notify`` datagram to ``$NOTIFY_SOCKET``."""
    addr = notify_socket if notify_socket is not None else os.environ.get("NOTIFY_SOCKET", "")
    addr = (addr or "").strip()
    if not addr:
        return False
    sock_addr: Any = (b"\0" + addr[1:].encode("utf-8")) if addr.startswith("@") else addr
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        sock.connect(sock_addr)
        sock.sendall(state.encode("utf-8"))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _watchdog_interval_s() -> Optional[float]:
    raw = (os.environ.get("WATCHDOG_USEC") or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        return None
    return max(0.5, (int(raw) / 1_000_000.0) / 2.0)


# ── Host / Loopback / Token / PeerCred helpers ───────────────────────────────


def is_loopback_host(host: str) -> bool:
    """True iff an HTTP ``Host`` header strictly names loopback (DNS-rebinding guard)."""
    h = (host or "").strip().lower()
    if not h:
        return False
    if h.startswith("["):
        h = h[1:].split("]", 1)[0]
    elif h.count(":") == 1:
        h = h.split(":", 1)[0]
    return h in ("127.0.0.1", "localhost", "::1")


def is_loopback_bind_addr(host: str) -> bool:
    """True iff a listen address is strictly loopback (never ``0.0.0.0`` or ``::``)."""
    h = (host or "").strip().lower().strip("[]")
    return h in ("127.0.0.1", "localhost", "::1")


def default_runtime_dir() -> Path:
    raw = (os.environ.get("XDG_RUNTIME_DIR") or "").strip()
    if raw:
        return Path(raw)
    return Path(f"/run/user/{os.getuid()}")


def default_socket_path() -> Path:
    explicit = (os.environ.get("AITHERD_USER_SOCK") or "").strip()
    if explicit:
        return Path(explicit)
    return default_runtime_dir() / "aither" / "user.sock"


def _ensure_token_file(path: Path) -> str:
    """Read or atomically mint a 0600 token file (rotating if group/other-readable)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path.parent, 0o700)
        with suppress(FileNotFoundError):
            st = path.stat()
            if stat.S_IMODE(st.st_mode) & 0o077:
                path.unlink()
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        logger.debug("reusing existing token file %s", path)
    else:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(secrets.token_urlsafe(32) + "\n")
    if os.name == "posix":
        os.chmod(path, 0o600)
    val = path.read_text(encoding="utf-8").strip()
    if not val:
        raise OSError(f"token file {path} is empty")
    return val


def _read_token_file(path: Path) -> Optional[str]:
    try:
        val = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return val or None


def _ct_equal(given: str, expected: Optional[str]) -> bool:
    if not given or not expected:
        return False
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def get_peer_credentials(sock: Any) -> Optional[Tuple[int, int, int]]:
    """Extract kernel ``(pid, uid, gid)`` via ``SO_PEERCRED`` on a Unix domain socket."""
    if sock is None or not hasattr(sock, "getsockopt"):
        return None
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, struct.calcsize("3i"))
        pid, uid, gid = struct.unpack("3i", raw)
        return (int(pid), int(uid), int(gid))
    except OSError:
        return None


def _load_awconnect_paths() -> Tuple[str, ...]:
    try:
        from adk.harnesses.pairing import AWCONNECT_PATHS

        return tuple(AWCONNECT_PATHS)
    except Exception:  # noqa: BLE001
        return DEFAULT_AWCONNECT_PATHS


def _normalize_http_path(raw_path: str) -> Optional[str]:
    """Normalize an HTTP path and return None if traversal/control chars are present."""
    if not raw_path or any(ch in raw_path for ch in ("\x00", "\r", "\n", "\\")):
        return None
    # Decode twice to catch double-encoded traversal (%252e%252e)
    decoded = urllib.parse.unquote(raw_path)
    decoded2 = urllib.parse.unquote(decoded)
    for candidate in (raw_path, decoded, decoded2):
        if "\x00" in candidate or "\\" in candidate:
            return None
        segs = candidate.split("/")
        if any(s in ("..", ".") for s in segs if s):
            return None
    # Collapse duplicate slashes safely after rejecting dot-segments
    collapsed = "/" + "/".join(s for s in decoded.split("/") if s)
    return collapsed


def awconnect_path_allowed(
    sub_path: str,
    method: str,
    allowed_paths: Sequence[str] = DEFAULT_AWCONNECT_PATHS,
) -> bool:
    """Return True iff ``method sub_path`` matches an allowlisted ``AWCONNECT_PATHS`` entry."""
    if not method or not sub_path:
        return False
    norm_path = _normalize_http_path(sub_path)
    if norm_path is None:
        return False
    norm_method = method.upper()
    for entry in allowed_paths:
        text = entry.strip()
        if not text:
            continue
        if " " in text:
            verb, _, prefix = text.partition(" ")
            if norm_method != verb.upper():
                continue
        else:
            prefix = text
        prefix = "/" + prefix.lstrip("/")
        if norm_path == prefix or norm_path.startswith(prefix + "/"):
            return True
    return False


@dataclass
class DomainCredentials:
    """Strictly separated credentials for each ``aitherd user`` namespace."""

    daemon_token_path: Path
    harness_token_path: Path
    harness_principals_path: Path
    hub_token_path: Path
    awconnect_paths: Tuple[str, ...] = field(default_factory=_load_awconnect_paths)
    a2a_require_trust: bool = True
    a2a_trusted_keys: Set[str] = field(default_factory=set)
    a2a_replay_window_s: int = 300

    @classmethod
    def from_home(
        cls, home: Optional[Path] = None, env: Optional[Mapping[str, str]] = None
    ) -> "DomainCredentials":
        e = os.environ if env is None else env
        base_home = Path(home) if home is not None else Path.home()
        aither_dir = base_home / ".aither"
        daemon_tok = Path(e.get("AITHER_LOCAL_TOKEN_FILE") or (aither_dir / "daemon-token"))
        harness_tok = Path(e.get("AITHER_HARNESS_TOKEN_FILE") or (aither_dir / "harness_token"))
        principals = Path(
            e.get("AITHER_HARNESS_PRINCIPALS") or (aither_dir / "harness_tokens.json")
        )
        hub_home = Path(e.get("AW_HUB_HOME") or (aither_dir / "aw-hub"))
        hub_tok = hub_home / "token"

        # Fail-closed default: AITHER_A2A_REQUIRE_TRUST defaults to true for aitherd user.
        raw_trust = (e.get("AITHER_A2A_REQUIRE_TRUST") or "true").strip().lower()
        require_trust = raw_trust not in ("0", "false", "no", "off")
        keys_raw = (e.get("AITHER_A2A_TRUSTED_KEYS") or "").strip()
        trusted_keys = {k.strip().lower() for k in keys_raw.split(",") if k.strip()}
        return cls(
            daemon_token_path=daemon_tok,
            harness_token_path=harness_tok,
            harness_principals_path=principals,
            hub_token_path=hub_tok,
            a2a_require_trust=require_trust,
            a2a_trusted_keys=trusted_keys,
        )

    def ensure_all_tokens(self) -> None:
        """Mint any missing per-domain 0600 token files (distinct secrets per domain)."""
        _ensure_token_file(self.daemon_token_path)
        _ensure_token_file(self.harness_token_path)
        _ensure_token_file(self.hub_token_path)

    def daemon_token(self) -> Optional[str]:
        return _read_token_file(self.daemon_token_path)

    def harness_token(self) -> Optional[str]:
        return _read_token_file(self.harness_token_path)

    def hub_token(self) -> Optional[str]:
        return _read_token_file(self.hub_token_path)

    def lookup_awconnect_principal(
        self, token: str, now: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """Look up a SHA-256 hashed scoped ``awconnect`` token in ``harness_tokens.json``."""
        if not token or not self.harness_principals_path.is_file():
            return None
        try:
            reg = json.loads(self.harness_principals_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(reg, dict):
            return None
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        entry = reg.get(digest)
        if not isinstance(entry, dict):
            return None
        t = time.time() if now is None else now
        exp = entry.get("expires_at")
        if exp is not None and float(exp) > 0 and float(exp) <= t:
            return None
        label = str(entry.get("label") or "").strip().lower()
        principal = str(entry.get("principal") or "").strip()
        if label != "awconnect" and not principal.startswith("awconnect:"):
            return None
        return entry


# ── Ed25519 A2A verification (fail-closed) ───────────────────────────────────


class A2AVerifier:
    """Enforces Ed25519 signature + trusted-peer + replay protection on ``/a2a/*``."""

    def __init__(self, creds: DomainCredentials) -> None:
        self._creds = creds
        self._seen_nonces: Dict[str, int] = {}

    def _verify_ed25519(self, message: bytes, pubkey_hex: str, sig_hex: str) -> Tuple[bool, str]:
        if len(pubkey_hex) != 64:
            return False, "invalid X-Public-Key length (expected 64 hex chars)"
        if len(sig_hex) != 128:
            return False, "invalid X-Signature length (expected 128 hex chars)"
        try:
            pub_bytes = bytes.fromhex(pubkey_hex)
            sig_bytes = bytes.fromhex(sig_hex)
        except ValueError:
            return False, "malformed hex in X-Public-Key or X-Signature"
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric import ed25519

            pub = ed25519.Ed25519PublicKey.from_public_bytes(pub_bytes)
            pub.verify(sig_bytes, message)
            return True, "ok"
        except InvalidSignature:
            return False, "Ed25519 signature mismatch"
        except Exception as exc:  # noqa: BLE001
            return False, f"Ed25519 verification error: {exc}"

    def _check_replay(self, body: bytes) -> Tuple[bool, str]:
        if not body:
            return False, "empty A2A body missing ts/nonce replay protection"
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return False, "A2A body must be valid JSON"
        if not isinstance(parsed, dict):
            return False, "A2A body must be a JSON object"
        ts = parsed.get("ts")
        nonce = parsed.get("nonce")
        if ts is None or not nonce:
            return False, "missing ts/nonce for A2A replay protection"
        try:
            ts_int = int(ts)
        except (TypeError, ValueError):
            return False, "invalid ts integer"
        now = int(time.time())
        window = max(1, int(self._creds.a2a_replay_window_s))
        if abs(now - ts_int) > window:
            return False, "A2A timestamp outside replay window"
        for k in [n for n, exp in self._seen_nonces.items() if exp < now]:
            del self._seen_nonces[k]
        nonce_s = str(nonce)
        if nonce_s in self._seen_nonces:
            return False, "A2A replay detected: duplicate nonce"
        self._seen_nonces[nonce_s] = now + window
        return True, "ok"

    def verify(self, body: bytes, headers: Mapping[str, str]) -> Tuple[bool, str]:
        """Verify inbound ``/a2a/*`` request; returns ``(ok, reason)``."""
        if not self._creds.a2a_require_trust:
            return True, "trust disabled"
        sig = (headers.get("x-signature") or "").strip()
        pub = (headers.get("x-public-key") or "").strip().lower()
        if not sig or not pub:
            return False, "missing X-Signature or X-Public-Key (AITHER_A2A_REQUIRE_TRUST=true)"
        sig_ok, sig_reason = self._verify_ed25519(body, pub, sig)
        if not sig_ok:
            return False, sig_reason
        if pub not in self._creds.a2a_trusted_keys:
            return False, "untrusted A2A peer public key"
        rep_ok, rep_reason = self._check_replay(body)
        if not rep_ok:
            return False, rep_reason
        return True, "trusted"


# ── Lazy MCP stdio Brick Pool with Idle TTL Reap ─────────────────────────────


@dataclass
class _BrickChild:
    brick: str
    project_dir: str
    argv: Tuple[str, ...]
    process: asyncio.subprocess.Process
    started_at: float
    last_used: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def is_alive(self) -> bool:
        return self.process.returncode is None


class McpBrickPool:
    """Lazily spawns external MCP stdio bricks as isolated child processes with idle reap.

    Zero bricks are spawned at daemon startup. Each ``(brick, project_dir)`` child
    runs as its own isolated OS subprocess (``shell=False``, ``PYTHONUSERBASE=/nonexistent``)
    and is reaped automatically once idle longer than ``idle_ttl_s``.
    """

    def __init__(
        self,
        brick_commands: Optional[Mapping[str, Sequence[str]]] = None,
        *,
        idle_ttl_s: float = 300.0,
    ) -> None:
        self._commands: Dict[str, Tuple[str, ...]] = {
            k: tuple(v) for k, v in (brick_commands or DEFAULT_MCP_BRICKS).items()
        }
        self.idle_ttl_s = float(idle_ttl_s)
        self._children: Dict[Tuple[str, str], _BrickChild] = {}
        self._pool_lock = asyncio.Lock()

    @property
    def registered_bricks(self) -> Tuple[str, ...]:
        return tuple(sorted(self._commands.keys()))

    def active_children(self) -> Dict[Tuple[str, str], int]:
        """Return ``{(brick, project_dir): pid}`` for currently running child processes."""
        return {
            key: child.process.pid
            for key, child in self._children.items()
            if child.is_alive() and child.process.pid is not None
        }

    async def _ensure_child(self, brick: str, project_dir: str) -> _BrickChild:
        if brick not in self._commands:
            raise KeyError(f"unknown MCP brick {brick!r}")
        key = (brick, project_dir)
        async with self._pool_lock:
            existing = self._children.get(key)
            if existing is not None and existing.is_alive():
                existing.last_used = time.monotonic()
                return existing

            argv = self._commands[brick]
            env = dict(os.environ)
            env["PYTHONUSERBASE"] = "/nonexistent"
            env["AITHER_OFFLINE"] = env.get("AITHER_OFFLINE", "1")
            if project_dir:
                if any(ch in project_dir for ch in ("\x00", "\r", "\n")):
                    raise ValueError("invalid X-Aw-Project-Dir header")
                env["CLAUDE_PROJECT_DIR"] = project_dir
            cwd = project_dir if (project_dir and os.path.isdir(project_dir)) else None
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=4 * 1024 * 1024,
                env=env,
                cwd=cwd,
                start_new_session=True,
            )
            now = time.monotonic()
            child = _BrickChild(
                brick=brick,
                project_dir=project_dir,
                argv=argv,
                process=proc,
                started_at=now,
                last_used=now,
            )
            self._children[key] = child
            return child

    async def call_brick(
        self,
        brick: str,
        payload: Dict[str, Any],
        *,
        project_dir: str = "",
        timeout_s: float = 15.0,
    ) -> Dict[str, Any]:
        """Send one newline-delimited JSON-RPC request to a lazy stdio MCP child."""
        child = await self._ensure_child(brick, project_dir)
        async with child.lock:
            child.last_used = time.monotonic()
            assert child.process.stdin is not None
            assert child.process.stdout is not None
            wire = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
            child.process.stdin.write(wire)
            await child.process.stdin.drain()
            raw_line = await asyncio.wait_for(child.process.stdout.readline(), timeout=timeout_s)
            child.last_used = time.monotonic()
            if not raw_line:
                raise RuntimeError(f"MCP brick {brick!r} closed stdout unexpectedly")
            return json.loads(raw_line.decode("utf-8"))

    async def _terminate_child(self, child: _BrickChild, grace_s: float = 2.0) -> None:
        proc = child.process
        if proc.returncode is not None:
            return
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace_s)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()

    async def reap_idle(self, *, now: Optional[float] = None) -> List[Tuple[str, str]]:
        """Terminate and remove any child processes idle longer than ``idle_ttl_s``."""
        t = time.monotonic() if now is None else float(now)
        reaped: List[Tuple[str, str]] = []
        to_stop: List[Tuple[Tuple[str, str], _BrickChild]] = []
        async with self._pool_lock:
            for key, child in list(self._children.items()):
                if not child.is_alive() or (t - child.last_used) >= self.idle_ttl_s:
                    self._children.pop(key, None)
                    to_stop.append((key, child))
        for key, child in to_stop:
            await self._terminate_child(child)
            reaped.append(key)
        return reaped

    async def shutdown(self) -> None:
        async with self._pool_lock:
            items = list(self._children.values())
            self._children.clear()
        for child in items:
            await self._terminate_child(child)


# ── Minimal HTTP/1.1 Request/Response Model ──────────────────────────────────
# (ContextBus & AttentionGovernor are implemented in adk.aitherd.user_context
# and re-exported at module scope above.)


@dataclass
class HttpRequest:
    method: str
    path: str
    query: str
    headers: Dict[str, str]
    body: bytes
    transport: str  # "uds" | "tcp"
    peer_uid: Optional[int] = None
    peer_pid: Optional[int] = None
    peer_gid: Optional[int] = None


@dataclass
class HttpResponse:
    status: int
    body: bytes
    content_type: str = "application/json"
    headers: Dict[str, str] = field(default_factory=dict)
    extra_headers: List[Tuple[str, str]] = field(default_factory=list)

    @classmethod
    def json(
        cls,
        status: int,
        data: Any,
        headers: Optional[Dict[str, str]] = None,
        extra_headers: Optional[List[Tuple[str, str]]] = None,
    ) -> "HttpResponse":
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return cls(
            status=status,
            body=raw,
            content_type="application/json",
            headers=dict(headers or {}),
            extra_headers=list(extra_headers or []),
        )


_STATUS_REASON = {
    200: "OK",
    204: "No Content",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
}


_HTTP_METHOD_RE = re.compile(r"^[A-Z]{1,16}$")
_HTTP_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+\-.^_`|~]+$")


def _has_ctl_or_newline(text: str, *, allow_tab: bool = False) -> bool:
    for ch in text:
        code = ord(ch)
        if ch in ("\r", "\n", "\x00"):
            return True
        if code < 0x20 and not (allow_tab and ch == "\t"):
            return True
        if code == 0x7F:
            return True
    return False


async def _read_http_request(
    reader: asyncio.StreamReader,
    *,
    transport: str,
    peer_cred: Optional[Tuple[int, int, int]],
) -> Optional[HttpRequest]:
    raw_head = await reader.readuntil(b"\r\n\r\n")
    if len(raw_head) > _MAX_HEADER_BYTES:
        raise ValueError("HTTP headers exceed maximum size")
    lines = raw_head[:-4].decode("iso-8859-1").split("\r\n")
    req_line = lines[0]
    if _has_ctl_or_newline(req_line):
        raise ValueError("bare CR/LF or control character in HTTP request line")
    parts = req_line.split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise ValueError("malformed HTTP request line")
    method = parts[0]
    if not _HTTP_METHOD_RE.match(method):
        raise ValueError(f"invalid HTTP method {method!r}")
    raw_target = parts[1]
    if not raw_target or _has_ctl_or_newline(raw_target):
        raise ValueError("invalid HTTP request target")
    path, _, query = raw_target.partition("?")
    if _has_ctl_or_newline(query):
        raise ValueError("invalid control character in query string")
    headers: Dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        if ":" not in line:
            raise ValueError("malformed HTTP header line")
        if "\r" in line or "\n" in line or "\x00" in line:
            raise ValueError("bare CR/LF or NUL in HTTP header line")
        k, v = line.split(":", 1)
        if not _HTTP_HEADER_NAME_RE.match(k):
            raise ValueError(f"invalid HTTP header name {k!r}")
        if _has_ctl_or_newline(v, allow_tab=True):
            raise ValueError(f"invalid control character in header {k!r}")
        lk = k.lower()
        lv = v.strip()
        if lk == "host" and "host" in headers:
            raise ValueError("duplicate Host header rejected")
        if lk == "content-length" and "content-length" in headers:
            raise ValueError("duplicate Content-Length header rejected")
        headers[lk] = lv

    cl_raw = headers.get("content-length", "").strip()
    if cl_raw:
        if not cl_raw.isdigit():
            raise ValueError("invalid Content-Length header")
        content_length = int(cl_raw)
    else:
        content_length = 0
    if content_length > _MAX_BODY_BYTES:
        raise OverflowError("request body too large")
    body = await reader.readexactly(content_length) if content_length > 0 else b""
    return HttpRequest(
        method=method,
        path=path,
        query=query,
        headers=headers,
        body=body,
        transport=transport,
        peer_pid=peer_cred[0] if peer_cred else None,
        peer_uid=peer_cred[1] if peer_cred else None,
        peer_gid=peer_cred[2] if peer_cred else None,
    )


def _format_http_response(resp: HttpResponse) -> bytes:
    reason = _STATUS_REASON.get(resp.status, "OK")
    hdrs = {
        "Content-Type": resp.content_type,
        "Content-Length": str(len(resp.body)),
        "Connection": "close",
        "X-Content-Type-Options": "nosniff",
    }
    hdrs.update(resp.headers)
    head_lines = [f"HTTP/1.1 {resp.status} {reason}"]
    for k, v in hdrs.items():
        head_lines.append(f"{k}: {v}")
    for k, v in resp.extra_headers:
        if _HTTP_HEADER_NAME_RE.match(k) and not _has_ctl_or_newline(v, allow_tab=True):
            head_lines.append(f"{k}: {v}")
    return ("\r\n".join(head_lines) + "\r\n\r\n").encode("iso-8859-1") + resp.body


# ── UserSessionDaemon (aitherd user) ─────────────────────────────────────────


_BLOCKED_PROXY_HEADERS: frozenset[str] = frozenset(
    {"content-length", "transfer-encoding", "connection", "content-type", "host"}
)


def _optional_loopback_backend(raw: Optional[str]) -> Optional[str]:
    text = (raw or "").strip()
    if not text:
        return None
    return validate_loopback_console_backend(text)


def _proxy_loopback_http(
    *,
    method: str,
    base_url: str,
    sub_path: str,
    query: str,
    headers: Mapping[str, str],
    body: bytes,
    timeout: float = 15.0,
) -> HttpResponse:
    """Proxy an HTTP request strictly to a validated loopback backend."""
    clean_base = validate_loopback_console_backend(base_url)
    rel = sub_path if sub_path.startswith("/") else f"/{sub_path}"
    if any(ch in rel for ch in ("\r", "\n", "\x00", "\\")) or ".." in rel.split("/"):
        return HttpResponse.json(400, {"error": "invalid_upstream_path"})
    url = f"{clean_base}{rel}"
    if query:
        url = f"{url}?{query}"

    fwd_headers: Dict[str, str] = {}
    for k, v in headers.items():
        lk = str(k or "").strip().lower()
        if not lk or lk in ("host", "origin", "connection", "content-length", "transfer-encoding"):
            continue
        if any(ch in v for ch in ("\r", "\n", "\x00")):
            continue
        fwd_headers[k] = v

    req = urllib.request.Request(
        url,
        data=body if body else None,
        headers=fwd_headers,
        method=method.upper(),
    )
    handlers: List[Any] = [_NoRedirectHandler()]
    if url.startswith("https://"):
        handlers.append(urllib.request.HTTPSHandler(context=_resolve_console_tls_context()))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type") or "application/json"
            extra: List[Tuple[str, str]] = []
            for k, v in resp.headers.items():
                lk = k.lower()
                if lk == "set-cookie":
                    continue
                if lk not in _BLOCKED_PROXY_HEADERS and not any(ch in v for ch in ("\r", "\n")):
                    extra.append((k, v))
            extra.extend(preserve_set_cookie_headers(resp.headers.get_all("Set-Cookie") or []))
            return HttpResponse(
                status=int(resp.status),
                body=raw,
                content_type=ctype,
                extra_headers=extra,
            )
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        ctype = (
            exc.headers.get("Content-Type") if exc.headers is not None else None
        ) or "application/json"
        extra_err: List[Tuple[str, str]] = []
        if exc.headers is not None:
            extra_err.extend(
                preserve_set_cookie_headers(exc.headers.get_all("Set-Cookie") or [])
            )
        return HttpResponse(
            status=int(exc.code),
            body=raw,
            content_type=ctype,
            extra_headers=extra_err,
        )
    except Exception as exc:  # noqa: BLE001
        return HttpResponse.json(502, {"error": "upstream_unreachable", "detail": str(exc)})


async def _dispatch_asgi(
    app: Any,
    *,
    method: str,
    path: str,
    query: str,
    headers: Mapping[str, str],
    body: bytes,
) -> HttpResponse:
    """Invoke an in-process ASGI 3.0 callable (e.g. FastAPI ``adk.server``) directly."""
    raw_headers: List[Tuple[bytes, bytes]] = []
    for k, v in headers.items():
        lk = str(k or "").strip().lower()
        if lk in ("host", "origin", "content-length", "transfer-encoding"):
            continue
        raw_headers.append((lk.encode("latin-1"), str(v).encode("latin-1")))
    raw_headers.append((b"host", b"127.0.0.1"))
    if body:
        raw_headers.append((b"content-length", str(len(body)).encode("ascii")))

    scope: Dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query.encode("utf-8"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 0),
        "server": ("127.0.0.1", 0),
    }
    body_sent = False

    async def _receive() -> Dict[str, Any]:
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 500
    resp_headers: List[Tuple[str, str]] = []
    chunks: List[bytes] = []

    async def _send(event: Dict[str, Any]) -> None:
        nonlocal status_code
        ev_type = event.get("type")
        if ev_type == "http.response.start":
            status_code = int(event.get("status", 200))
            for rk, rv in event.get("headers") or ():
                resp_headers.append((rk.decode("latin-1"), rv.decode("latin-1")))
        elif ev_type == "http.response.body":
            chunk = event.get("body") or b""
            if chunk:
                chunks.append(bytes(chunk))

    await app(scope, _receive, _send)
    ctype = "application/json"
    extra: List[Tuple[str, str]] = []
    raw_cookies: List[str] = []
    for k, v in resp_headers:
        lk = k.lower()
        if lk == "content-type":
            ctype = v
        elif lk == "set-cookie":
            raw_cookies.append(v)
        elif lk not in _BLOCKED_PROXY_HEADERS:
            extra.append((k, v))
    extra.extend(preserve_set_cookie_headers(raw_cookies))
    return HttpResponse(
        status=status_code,
        body=b"".join(chunks),
        content_type=ctype,
        extra_headers=extra,
    )


class DefaultDesktopUxDispatcher:
    """Default ``/desktop-ux/*`` dispatcher forwarding to the loopback shell contract bridge."""

    def __init__(
        self,
        context_bus: ContextBus,
        *,
        bridge_url: Optional[str] = None,
        timeout_s: float = 0.4,
    ) -> None:
        self._context_bus = context_bus
        self.bridge_url = _optional_loopback_backend(bridge_url)
        self.timeout_s = max(0.05, float(timeout_s))

    def _post_bridge(self, action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        assert self.bridge_url is not None
        req_body = json.dumps(
            {
                "action": action,
                "cmd": action,
                "source": "aitherd-user",
                "payload": payload,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self.bridge_url,
            data=req_body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        handlers: List[Any] = [_NoRedirectHandler()]
        if self.bridge_url.startswith("https://"):
            handlers.append(urllib.request.HTTPSHandler(context=_resolve_console_tls_context()))
        opener = urllib.request.build_opener(*handlers)
        try:
            with opener.open(req, timeout=self.timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    parsed: Any = json.loads(raw) if raw.strip() else {}
                except ValueError:
                    parsed = {"raw": raw[:300]}
                return {
                    "dispatched": 200 <= int(resp.status) < 300,
                    "bridge_status": int(resp.status),
                    "bridge_response": parsed,
                }
        except urllib.error.HTTPError as exc:
            return {
                "dispatched": False,
                "bridge_status": int(exc.code),
                "bridge_error": exc.read().decode("utf-8", errors="replace")[:200],
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "dispatched": False,
                "bridge_status": None,
                "bridge_error": str(exc),
            }

    async def dispatch(self, action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        ts = time.time()
        if action == "posture":
            mode = payload.get("mode") or payload.get("posture")
            if isinstance(mode, str) and mode.strip() and len(mode) <= 64:
                self._context_bus.update_state(posture=mode.strip())
        receipt: Dict[str, Any] = {
            "ok": True,
            "action": action,
            "accepted": True,
            "event_ts": ts,
            "bridge_url": self.bridge_url or "",
            "dispatched": False,
        }
        if self.bridge_url is not None:
            bridge_res = await asyncio.to_thread(self._post_bridge, action, payload)
            receipt.update(bridge_res)
        return receipt


class _LocalHarnessRuntime:
    """In-process session/decision/harness state store when no external harness app is attached."""

    def __init__(self, home: Path, context_bus: ContextBus) -> None:
        self._home = home
        self._context_bus = context_bus
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._decisions: List[Dict[str, Any]] = []

    def _read_disk_sessions(self) -> List[Dict[str, Any]]:
        path = self._home / ".aither" / "harness_sessions.json"
        if not path.is_file():
            return []
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if isinstance(doc, list):
            return [row for row in doc if isinstance(row, dict)]
        if isinstance(doc, dict) and isinstance(doc.get("sessions"), list):
            return [row for row in doc["sessions"] if isinstance(row, dict)]
        return []

    def _read_profiles(self) -> List[Dict[str, Any]]:
        cfg_path = self._home / ".aither" / "config.json"
        if not cfg_path.is_file():
            return []
        try:
            doc = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(doc, dict):
            return []
        return [
            {
                "name": str(doc.get("profile") or "default"),
                "signed_in": bool(str(doc.get("api_key") or "").strip()),
                "endpoint": str(doc.get("endpoint") or ""),
            }
        ]

    @staticmethod
    def _discover_harnesses() -> List[Dict[str, Any]]:
        found: List[Dict[str, Any]] = []
        for name in ("awsh", "claude", "codex", "gemini"):
            exe = shutil.which(name)
            found.append({"name": name, "available": bool(exe), "path": exe or ""})
        return found

    async def dispatch(
        self,
        *,
        method: str,
        sub_path: str,
        body: bytes,
        principal: str,
        scoped: bool,
    ) -> HttpResponse:
        base_meta: Dict[str, Any] = {
            "ok": True,
            "namespace": "harness",
            "principal": principal,
        }
        if scoped:
            base_meta["scoped"] = True

        if sub_path == "/health" and method == "GET":
            return HttpResponse.json(
                200,
                {
                    **base_meta,
                    "service": "aitherd-user-harness",
                    "sessions_count": len(self._sessions),
                    "decisions_count": len(self._decisions),
                },
            )

        if sub_path in ("/sessions", "/sessions/unified") and method == "GET":
            disk_rows = await asyncio.to_thread(self._read_disk_sessions)
            merged: Dict[str, Dict[str, Any]] = {}
            for row in disk_rows:
                sid = str(row.get("id") or "")
                if sid:
                    merged[sid] = row
            merged.update(self._sessions)
            return HttpResponse.json(
                200,
                {**base_meta, "sessions": list(merged.values()), "count": len(merged)},
            )

        if sub_path == "/sessions" and method == "POST":
            try:
                doc = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, ValueError) as exc:
                return HttpResponse.json(400, {"error": "invalid_json", "detail": str(exc)})
            if not isinstance(doc, dict):
                return HttpResponse.json(400, {"error": "invalid_json"})
            sid = str(doc.get("id") or f"sess-{secrets.token_hex(6)}")
            rec = {
                "id": sid,
                "harness": str(doc.get("harness") or "awsh"),
                "cwd": str(doc.get("cwd") or ""),
                "status": "running",
                "created_at": time.time(),
                "inputs": [],
            }
            self._sessions[sid] = rec
            self._context_bus.publish("harness.session_created", {"id": sid}, source="harness")
            return HttpResponse.json(200, {**base_meta, "session": rec})

        if sub_path.startswith("/sessions/") and sub_path.endswith("/input") and method == "POST":
            sid = sub_path[len("/sessions/") : -len("/input")].strip("/")
            try:
                doc = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, ValueError) as exc:
                return HttpResponse.json(400, {"error": "invalid_json", "detail": str(exc)})
            text_in = (
                str(doc.get("text") or doc.get("input") or "") if isinstance(doc, dict) else ""
            )
            sess = self._sessions.setdefault(
                sid,
                {"id": sid, "harness": "awsh", "status": "running", "inputs": []},
            )
            sess.setdefault("inputs", []).append({"text": text_in, "ts": time.time()})
            self._context_bus.publish(
                "harness.session_input", {"id": sid, "bytes": len(text_in)}, source="harness"
            )
            return HttpResponse.json(
                200,
                {**base_meta, "session_id": sid, "delivered": True, "bytes": len(text_in)},
            )

        if sub_path == "/decisions" and method == "GET":
            return HttpResponse.json(
                200,
                {**base_meta, "decisions": list(self._decisions), "count": len(self._decisions)},
            )

        if (sub_path == "/decisions" or sub_path.startswith("/decisions/")) and method == "POST":
            try:
                doc = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, ValueError) as exc:
                return HttpResponse.json(400, {"error": "invalid_json", "detail": str(exc)})
            if not isinstance(doc, dict):
                return HttpResponse.json(400, {"error": "invalid_json"})
            card_id = str(doc.get("id") or f"dec-{secrets.token_hex(6)}")
            entry = {"id": card_id, "ts": time.time(), **doc}
            self._decisions.append(entry)
            self._context_bus.publish("harness.decision", {"id": card_id}, source="harness")
            return HttpResponse.json(200, {**base_meta, "decision": entry})

        if sub_path == "/harnesses" and method == "GET":
            harnesses = await asyncio.to_thread(self._discover_harnesses)
            return HttpResponse.json(200, {**base_meta, "harnesses": harnesses})

        if sub_path == "/profiles" and method == "GET":
            profiles = await asyncio.to_thread(self._read_profiles)
            return HttpResponse.json(200, {**base_meta, "profiles": profiles})

        return HttpResponse.json(
            404, {"error": "harness_route_not_found", "sub_path": sub_path, "method": method}
        )


class UserSessionDaemon:
    """Per-UID Unix-first session daemon serving all domain-separated namespaces."""

    def __init__(
        self,
        *,
        socket_path: Optional[Path] = None,
        creds: Optional[DomainCredentials] = None,
        compat_ports: Optional[Sequence[int]] = None,
        bind_host: str = "127.0.0.1",
        allowed_uids: Optional[Iterable[int]] = None,
        runtime_dir: Optional[Path] = None,
        brick_commands: Optional[Mapping[str, Sequence[str]]] = None,
        idle_ttl_s: float = 300.0,
        notify_socket: Optional[str] = None,
        desktop_ux_handler: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
        shell_contract_url: Optional[str] = None,
        agent_app: Any = None,
        agent_backend: Optional[str] = None,
        harness_app: Any = None,
        harness_backend: Optional[str] = None,
        a2a_agent: Any = None,
        a2a_server: Any = None,
        home: Optional[Path] = None,
        env: Optional[Mapping[str, str]] = None,
        execd_db_path: Optional[Path] = None,
        mail_url: Optional[str] = None,
        mail_poll_interval_s: float = 120.0,
        mail_fetcher: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
        enable_execd: bool = True,
        enable_execd_mail_poll: bool = True,
        enable_awrise: bool = True,
        awrise_interval_s: float = 60.0,
        awrise_initial_delay_s: Optional[float] = None,
        awrise_wakes: Optional[Sequence[WakeSpec]] = None,
        awrise_jobs_file: Optional[Path] = None,
        awrise_bin: Optional[str] = None,
        enable_rc: bool = True,
        rc_command: Optional[Sequence[str]] = None,
        strata_root: Optional[Path] = None,
        console_backend: Optional[str] = None,
        strata_backend: Optional[str] = None,
        mission_backend: Optional[str] = None,
        console_ui_dir: Optional[Path] = None,
        strata_ui_dir: Optional[Path] = None,
        mission_ui_dir: Optional[Path] = None,
        intel_feeds_url: Optional[str] = None,
        console_proxy_fn: Optional[
            Callable[
                [str, str, bytes, Mapping[str, str]], Tuple[int, bytes, str, List[Tuple[str, str]]]
            ]
        ] = None,
        hypr_retry_interval_s: float = 2.0,
    ) -> None:
        if not is_loopback_bind_addr(bind_host):
            raise ValueError(f"aitherd user refuses non-loopback TCP bind_host={bind_host!r}")
        self.socket_path = Path(socket_path) if socket_path is not None else default_socket_path()
        self._env = dict(os.environ if env is None else env)
        if home is not None:
            self._home = Path(home)
        elif creds is not None and creds.daemon_token_path.parent.name == ".aither":
            self._home = creds.daemon_token_path.parent.parent
        else:
            self._home = Path.home()
        self.creds = creds or DomainCredentials.from_home(home=self._home, env=self._env)
        self.bind_host = bind_host
        self.compat_ports: Tuple[int, ...] = tuple(
            sorted({int(p) for p in (compat_ports or ()) if int(p) > 0})
        )
        self.allowed_uids: Set[int] = (
            {int(u) for u in allowed_uids} if allowed_uids is not None else {os.getuid()}
        )
        self._runtime_dir = runtime_dir or default_runtime_dir()
        self._notify_socket = notify_socket
        self.mcp_pool = McpBrickPool(brick_commands=brick_commands, idle_ttl_s=idle_ttl_s)
        self.context_bus = ContextBus(runtime_dir=self._runtime_dir)

        env_execd_db = (self._env.get("AITHER_EXECD_DB") or "").strip()
        eff_execd_db = (
            Path(execd_db_path)
            if execd_db_path is not None
            else (
                Path(env_execd_db).expanduser()
                if env_execd_db
                else self._home / ".local" / "state" / "awnix" / "execd-state.sqlite"
            )
        )
        eff_mail_url = (
            mail_url or (self._env.get("AITHER_MAIL_URL") or "").strip() or DEFAULT_MAIL_URL
        )
        self._enable_execd = bool(enable_execd)
        self._enable_execd_mail_poll = bool(enable_execd_mail_poll)
        self.execd = UserExecd(
            self.context_bus,
            db_path=eff_execd_db,
            mail_url=eff_mail_url,
            mail_poll_interval_s=mail_poll_interval_s,
            mail_fetcher=mail_fetcher,
            offline=(self._env.get("AITHER_OFFLINE") or "").strip().lower()
            in ("1", "true", "yes", "on"),
        )

        self._enable_awrise = bool(enable_awrise)
        self._awrise_initial_delay_s = awrise_initial_delay_s
        self.awrise = AwriseClock(
            tick_interval_s=awrise_interval_s,
            wakes=awrise_wakes,
            jobs_file=awrise_jobs_file,
            awrise_bin=awrise_bin,
            env_base=self._env,
            on_launch=lambda rec: self.context_bus.publish(
                "awrise.wake_launched",
                {"name": rec.name, "pid": rec.pid, "detached": rec.detached},
                source="user_awrise",
            ),
        )

        self._enable_rc = bool(enable_rc)
        self.rc = UserRCManager(
            home=self._home,
            env=self._env,
            command=rc_command,
            enabled=self._enable_rc,
            on_state_change=lambda st: self.context_bus.publish(
                "rc.state_changed",
                {"active": st.get("active"), "reason": st.get("reason")},
                source="user_rc",
            ),
        )

        self.ui = UserUIRouter(
            home=self._home,
            env=self._env,
            strata_root=strata_root if strata_root is not None else self._home,
            console_backend=console_backend,
            strata_backend=strata_backend,
            mission_backend=mission_backend,
            console_ui_dir=console_ui_dir,
            strata_ui_dir=strata_ui_dir,
            mission_ui_dir=mission_ui_dir,
            console_proxy_fn=console_proxy_fn,
            snapshot_provider=self._build_ui_snapshot,
        )

        self._agent_app = agent_app
        self._agent_backend = _optional_loopback_backend(
            agent_backend
            if agent_backend is not None
            else self._env.get("AWNIX_AGENT_BACKEND")
        )
        self._intel_feeds_backend = _optional_loopback_backend(
            intel_feeds_url
            if intel_feeds_url is not None
            else (
                self._env.get("AWNIX_INTEL_FEEDS_URL")
                or self._env.get("AITHER_INTEL_FEEDS_URL")
                or "http://127.0.0.1:8248"
            )
        )
        self._harness_app = harness_app
        self._harness_backend = _optional_loopback_backend(
            harness_backend
            if harness_backend is not None
            else self._env.get("AWNIX_HARNESS_BACKEND")
        )
        self._local_harness = _LocalHarnessRuntime(self._home, self.context_bus)
        self._a2a_agent = a2a_agent
        self._a2a_server = a2a_server

        eff_shell_url = (
            shell_contract_url
            if shell_contract_url is not None
            else (self._env.get("AWNIX_SHELL_CONTRACT_URL") or "").strip()
        )
        self._default_ux_dispatcher = DefaultDesktopUxDispatcher(
            self.context_bus,
            bridge_url=eff_shell_url or None,
        )

        self.a2a_verifier = A2AVerifier(self.creds)
        self._desktop_ux_handler = desktop_ux_handler
        self._desktop_ux_log: List[Dict[str, Any]] = []
        self._servers: List[asyncio.AbstractServer] = []
        self._active_writers: Set[asyncio.StreamWriter] = set()
        self.bound_tcp_ports: List[int] = []
        self._hypr_retry_interval_s: float = max(0.02, float(hypr_retry_interval_s))
        self._hypr_retry_task: Optional[asyncio.Task[None]] = None
        self._reaper_task: Optional[asyncio.Task[None]] = None
        self._watchdog_task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()
        self.ready_notified: bool = False

    def _build_ui_snapshot(self) -> Dict[str, Any]:
        """Safe runtime snapshot for ``/ui/console`` and ``/ui/mission`` (zero secrets)."""
        return {
            "context": self.context_bus.snapshot(),
            "execd": self.execd.status(),
            "awrise": self.awrise.status(),
            "rc": self.rc.status(),
            "mcp_bricks_active": len(self.mcp_pool.active_children()),
        }

    def _check_uds_peer(self, peer_cred: Optional[Tuple[int, int, int]]) -> bool:
        if peer_cred is None:
            return False
        return peer_cred[1] in self.allowed_uids

    # ── Strict Domain-Separated Authorization & Dispatch ─────────────────────

    async def handle_request(self, req: HttpRequest) -> HttpResponse:
        raw_path = req.path or "/"
        norm_path = _normalize_http_path(raw_path)
        if norm_path is None:
            return HttpResponse.json(
                400,
                {
                    "error": "invalid_path",
                    "detail": "path traversal or control bytes rejected",
                },
            )
        path = norm_path
        req.path = norm_path

        # Public local health probe (returns minimal liveness; zero secrets)
        if path == "/health" and req.method == "GET":
            return HttpResponse.json(
                200,
                {
                    "status": "healthy",
                    "service": "aitherd-user",
                    "socket": str(self.socket_path),
                    "hyprland_attached": self.context_bus.hyprland_attached,
                    "headless": not self.context_bus.hyprland_attached,
                    "mcp_bricks_active": len(self.mcp_pool.active_children()),
                    "execd_subscribed": self.execd.subscribed,
                    "awrise_running": self.awrise.status()["running"],
                    "rc_active": self.rc.active,
                    "ui_surfaces": ["console", "strata", "mission"],
                },
            )

        # Public A2A discovery card (/.well-known/agent.json) — strict loopback Host guard
        if path == "/.well-known/agent.json" and req.method == "GET":
            host_hdr = req.headers.get("host", "")
            if (req.transport == "tcp" and not is_loopback_host(host_hdr)) or (
                host_hdr and not is_loopback_host(host_hdr)
            ):
                return HttpResponse.json(
                    403,
                    {
                        "error": "host_forbidden",
                        "detail": f"non-loopback Host header {host_hdr!r} refused",
                    },
                )
            card = await asyncio.to_thread(self._build_a2a_card)
            return HttpResponse.json(200, card)

        # 1. /agent/* (+ legacy /chat, /chat/*, /cli/*, /identity/*)
        if (
            path == "/agent"
            or path.startswith("/agent/")
            or path == "/chat"
            or path.startswith("/chat/")
            or path == "/cli"
            or path.startswith("/cli/")
            or path == "/identity"
            or path.startswith("/identity/")
        ):
            return await self._handle_agent(req)

        # 2. /harness/*
        if path == "/harness" or path.startswith("/harness/"):
            return await self._handle_harness(req)

        # 3. /hub/mcp (+ /hub/mcp/*)
        if path == "/hub/mcp" or path.startswith("/hub/mcp/"):
            return await self._handle_hub_mcp(req)

        # 4. /context/* & /events
        if path == "/context" or path.startswith("/context/") or path == "/events":
            return await self._handle_context(req)

        # 5. /desktop-ux/*
        if path == "/desktop-ux" or path.startswith("/desktop-ux/"):
            return await self._handle_desktop_ux(req)

        # 6. /a2a/*
        if path == "/a2a" or path.startswith("/a2a/"):
            return await self._handle_a2a(req)

        # 7. /rc/* (/rc/status, /rc/off)
        if path == "/rc" or path.startswith("/rc/"):
            return await self._handle_rc(req)

        # 8. /ui/* (/ui/console/*, /ui/strata/*, /ui/mission/*)
        if path == "/ui" or path.startswith("/ui/"):
            return await self._handle_ui(req)

        return HttpResponse.json(404, {"error": "not_found", "path": path})

    def _read_local_identity_summary(self) -> Dict[str, Any]:
        """Read non-secret active identity metadata from ~/.aither/config.json or auth.json."""
        aither_dir = self._home / ".aither"
        for fname in ("auth.json", "config.json"):
            p = aither_dir / fname
            if not p.is_file():
                continue
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict):
                continue
            user_doc = doc.get("user") if isinstance(doc.get("user"), dict) else {}
            has_cred = bool(
                str(doc.get("access_token") or doc.get("api_key") or doc.get("token") or "").strip()
            )
            if has_cred or user_doc:
                return {
                    "ok": True,
                    "namespace": "agent",
                    "authenticated": has_cred,
                    "username": str(user_doc.get("username") or doc.get("username") or ""),
                    "email": str(user_doc.get("email") or doc.get("email") or ""),
                    "endpoint": str(doc.get("endpoint") or ""),
                }
        return {
            "ok": True,
            "namespace": "agent",
            "authenticated": False,
            "mode": "offline",
        }

    def _get_a2a_server(self) -> Any:
        if self._a2a_server is None:
            from adk.a2a import A2AServer

            port = self.bound_tcp_ports[0] if self.bound_tcp_ports else 10001
            self._a2a_server = A2AServer(
                agent=self._a2a_agent,
                base_url=f"http://127.0.0.1:{port}",
                server_name="aitherd-user",
                task_store_path=self._home / ".aither" / "a2a-tasks.jsonl",
            )
        return self._a2a_server

    def _build_a2a_card(self) -> Dict[str, Any]:
        srv = self._get_a2a_server()
        card = dict(srv.build_agent_card())
        card.setdefault("service", "aitherd-user")
        return card

    async def _handle_agent(self, req: HttpRequest) -> HttpResponse:
        """Namespace 1: ``/agent/*``, ``/chat``, ``/cli/*``, ``/identity/*``.

        Strictly requires ``X-Aither-Local-Token`` (``~/.aither/daemon-token``).
        NEVER admitted in CORS (any ``Origin`` header or OPTIONS preflight
        seeking ``X-Aither-Local-Token`` is refused with 403 and zero CORS headers).
        Dispatches to attached in-process ASGI ``adk.server`` app, validated
        loopback ``AWNIX_AGENT_BACKEND``, or in-process local runtime handlers.
        """
        if "origin" in req.headers:
            return HttpResponse.json(
                403,
                {
                    "error": "origin_forbidden",
                    "detail": "X-Aither-Local-Token is never admitted in CORS",
                },
            )
        presented = (req.headers.get("x-aither-local-token") or "").strip()
        expected = self.creds.daemon_token()
        if not presented:
            return HttpResponse.json(
                401, {"error": "unauthorized", "detail": "X-Aither-Local-Token required"}
            )
        if not _ct_equal(presented, expected):
            return HttpResponse.json(
                403, {"error": "forbidden", "detail": "invalid X-Aither-Local-Token"}
            )

        target_path = (
            req.path[len("/agent") :] or "/"
            if (req.path == "/agent" or req.path.startswith("/agent/"))
            else req.path
        )
        if self._agent_app is not None:
            return await _dispatch_asgi(
                self._agent_app,
                method=req.method,
                path=target_path,
                query=req.query,
                headers=req.headers,
                body=req.body,
            )
        if self._agent_backend is not None:
            raw_chat_to = (self._env.get("AITHERD_AGENT_CHAT_TIMEOUT_S") or "120").strip()
            try:
                chat_to = max(15.0, float(raw_chat_to))
            except ValueError:
                chat_to = 120.0
            req_timeout = (
                chat_to
                if target_path in ("/chat", "/v1/chat/completions")
                or target_path.startswith("/chat/")
                else 30.0
            )
            return await asyncio.to_thread(
                _proxy_loopback_http,
                method=req.method,
                base_url=self._agent_backend,
                sub_path=target_path,
                query=req.query,
                headers=req.headers,
                body=req.body,
                timeout=req_timeout,
            )

        if target_path in ("/health", "/status", "/") and req.method == "GET":
            raw_mport = (self._env.get("AWNIX_MODEL_PORT") or "10000").strip()
            model_port = int(raw_mport) if raw_mport.isdigit() else 10000
            return HttpResponse.json(
                200,
                {
                    "ok": True,
                    "namespace": "agent",
                    "service": "aitherd-user",
                    "path": req.path,
                    "mode": "inprocess",
                    "offline": self.execd.status().get("offline", True),
                    "model_port": model_port,
                    "mcp_bricks": list(self.mcp_pool.registered_bricks),
                    "context": self.context_bus.snapshot()["state"],
                },
            )
        if target_path == "/identity/whoami" and req.method == "GET":
            summary = await asyncio.to_thread(self._read_local_identity_summary)
            return HttpResponse.json(200, summary)
        if target_path == "/identity/handoff" and req.method == "POST":
            return HttpResponse.json(
                503,
                {
                    "ok": False,
                    "error": "agent_backend_unconfigured",
                    "detail": "configure AWNIX_AGENT_BACKEND or in-process agent_app for handoff",
                },
            )
        if target_path in ("/chat", "/v1/chat/completions") and req.method == "POST":
            try:
                doc = json.loads(req.body.decode("utf-8")) if req.body else {}
            except (UnicodeDecodeError, ValueError) as exc:
                return HttpResponse.json(400, {"error": "invalid_json", "detail": str(exc)})
            if not isinstance(doc, dict):
                return HttpResponse.json(400, {"error": "invalid_json"})
            msgs = doc.get("messages") if isinstance(doc.get("messages"), list) else []
            prompt = str(doc.get("message") or doc.get("prompt") or "")
            session_id = str(doc.get("session_id") or f"local-{secrets.token_hex(6)}")
            self.context_bus.publish(
                "agent.chat",
                {"session_id": session_id, "message_count": len(msgs) or (1 if prompt else 0)},
                source="agent",
            )
            mport = (self._env.get("AWNIX_MODEL_PORT") or "10000").strip()
            return HttpResponse.json(
                200,
                {
                    "ok": True,
                    "namespace": "agent",
                    "mode": "inprocess",
                    "session_id": session_id,
                    "received_messages": len(msgs) or (1 if prompt else 0),
                    "model_url": f"http://127.0.0.1:{mport}/v1",
                },
            )
        if target_path.startswith("/cli") and req.method == "POST":
            try:
                doc = json.loads(req.body.decode("utf-8")) if req.body else {}
            except (UnicodeDecodeError, ValueError) as exc:
                return HttpResponse.json(400, {"error": "invalid_json", "detail": str(exc)})
            if not isinstance(doc, dict):
                return HttpResponse.json(400, {"error": "invalid_json"})
            cmd = str(doc.get("command") or doc.get("cmd") or "").strip()
            self.context_bus.publish("agent.cli", {"command": cmd}, source="agent")
            return HttpResponse.json(
                200,
                {
                    "ok": True,
                    "namespace": "agent",
                    "mode": "inprocess",
                    "command": cmd,
                    "accepted": True,
                },
            )
        return HttpResponse.json(
            404, {"error": "agent_route_not_found", "path": req.path, "method": req.method}
        )

    async def _dispatch_harness_request(
        self, req: HttpRequest, *, sub_path: str, principal: str, scoped: bool
    ) -> HttpResponse:
        if self._harness_app is not None:
            return await _dispatch_asgi(
                self._harness_app,
                method=req.method,
                path=sub_path,
                query=req.query,
                headers=req.headers,
                body=req.body,
            )
        if self._harness_backend is not None:
            return await asyncio.to_thread(
                _proxy_loopback_http,
                method=req.method,
                base_url=self._harness_backend,
                sub_path=sub_path,
                query=req.query,
                headers=req.headers,
                body=req.body,
            )
        return await self._local_harness.dispatch(
            method=req.method,
            sub_path=sub_path,
            body=req.body,
            principal=principal,
            scoped=scoped,
        )

    async def _handle_harness(self, req: HttpRequest) -> HttpResponse:
        """Namespace 2: ``/harness/*``.

        Strictly requires ``Authorization: Bearer <token>`` matching EITHER
        ``~/.aither/harness_token`` (full access) OR a scoped ``awconnect``
        token restricted strictly to ``AWCONNECT_PATHS``.
        """
        auth = (req.headers.get("authorization") or "").strip()
        if not auth.startswith("Bearer "):
            return HttpResponse.json(
                401, {"error": "unauthorized", "detail": "Authorization: Bearer required"}
            )
        token = auth[len("Bearer ") :].strip()
        if not token:
            return HttpResponse.json(401, {"error": "unauthorized", "detail": "empty bearer token"})

        sub_path = req.path[len("/harness") :] or "/"
        if sub_path == "/rc/off" and "origin" in req.headers:
            return HttpResponse.json(
                403,
                {
                    "error": "origin_forbidden",
                    "detail": "Origin header is refused on /harness/rc/off",
                },
            )
        owner_tok = self.creds.harness_token()
        if _ct_equal(token, owner_tok):
            if sub_path == "/rc/status" and req.method == "GET":
                snap = self.rc.status()
                snap.update({"namespace": "harness", "principal": "owner"})
                return HttpResponse.json(200, snap)
            if sub_path == "/rc/off":
                if req.method != "POST":
                    return HttpResponse.json(405, {"error": "method_not_allowed"})
                snap = await self.rc.turn_off(reason="stopped_by_owner_harness")
                snap.update({"namespace": "harness", "principal": "owner"})
                return HttpResponse.json(200, snap)
            return await self._dispatch_harness_request(
                req, sub_path=sub_path, principal="owner", scoped=False
            )

        scoped = self.creds.lookup_awconnect_principal(token)
        if scoped is not None:
            if sub_path == "/rc/off":
                return HttpResponse.json(
                    403,
                    {
                        "error": "scope_forbidden",
                        "detail": "POST /rc/off requires owner privileges (awconnect denied)",
                    },
                )
            scoped_paths = scoped.get("paths")
            eff_paths = (
                tuple(str(p) for p in scoped_paths)
                if isinstance(scoped_paths, list) and scoped_paths
                else self.creds.awconnect_paths
            )
            if not awconnect_path_allowed(sub_path, req.method, eff_paths):
                return HttpResponse.json(
                    403,
                    {
                        "error": "scope_forbidden",
                        "detail": f"awconnect token not permitted for {req.method} {sub_path}",
                    },
                )
            principal = str(scoped.get("principal") or "awconnect")
            if sub_path == "/rc/status" and req.method == "GET":
                snap = self.rc.status()
                snap.update(
                    {
                        "namespace": "harness",
                        "principal": principal,
                        "scoped": True,
                    }
                )
                return HttpResponse.json(200, snap)
            return await self._dispatch_harness_request(
                req, sub_path=sub_path, principal=principal, scoped=True
            )

        return HttpResponse.json(
            403, {"error": "forbidden", "detail": "invalid harness bearer token"}
        )

    async def _handle_hub_mcp(self, req: HttpRequest) -> HttpResponse:
        """Namespace 3: ``/hub/mcp``.

        - Hard HTTP ``403`` on ANY ``Origin`` header (DNS-rebinding / CSRF kill-switch).
        - Strict loopback ``Host`` header check.
        - Requires ``X-Aw-Hub-Token`` matching ``~/.aither/aw-hub/token``.
        - Lazily spawns external MCP stdio bricks as isolated child processes.
        """
        if "origin" in req.headers:
            return HttpResponse.json(
                403,
                {
                    "error": "origin_forbidden",
                    "detail": "Origin header is unconditionally refused on /hub/mcp",
                },
            )
        host_hdr = req.headers.get("host", "")
        if req.transport == "tcp" and not is_loopback_host(host_hdr):
            return HttpResponse.json(
                403,
                {
                    "error": "host_forbidden",
                    "detail": f"non-loopback Host header {host_hdr!r} refused",
                },
            )
        if host_hdr and not is_loopback_host(host_hdr):
            return HttpResponse.json(
                403,
                {
                    "error": "host_forbidden",
                    "detail": f"non-loopback Host header {host_hdr!r} refused",
                },
            )

        presented = (req.headers.get("x-aw-hub-token") or "").strip()
        if not presented:
            return HttpResponse.json(
                401, {"error": "unauthorized", "detail": "X-Aw-Hub-Token required"}
            )
        if not _ct_equal(presented, self.creds.hub_token()):
            return HttpResponse.json(
                403, {"error": "forbidden", "detail": "invalid X-Aw-Hub-Token"}
            )

        if req.method == "GET":
            active = {f"{b}:{p}": pid for (b, p), pid in self.mcp_pool.active_children().items()}
            return HttpResponse.json(
                200,
                {
                    "ok": True,
                    "namespace": "hub",
                    "bricks": list(self.mcp_pool.registered_bricks),
                    "active": active,
                },
            )

        try:
            body_json = json.loads(req.body.decode("utf-8")) if req.body else {}
        except (UnicodeDecodeError, ValueError) as exc:
            return HttpResponse.json(400, {"error": "invalid_json", "detail": str(exc)})
        if not isinstance(body_json, dict):
            return HttpResponse.json(
                400, {"error": "invalid_json", "detail": "JSON object required"}
            )

        brick = str(
            body_json.get("brick") or (body_json.get("params") or {}).get("brick") or ""
        ).strip()
        project_dir = (req.headers.get("x-aw-project-dir") or "").strip()
        if not brick:
            # Hub-level meta response (does NOT spawn any brick eagerly!)
            return HttpResponse.json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": body_json.get("id"),
                    "result": {
                        "hub": "aitherd-user",
                        "bricks": list(self.mcp_pool.registered_bricks),
                        "active_count": len(self.mcp_pool.active_children()),
                    },
                },
            )

        try:
            rpc_req = dict(body_json)
            rpc_req.pop("brick", None)
            result = await self.mcp_pool.call_brick(brick, rpc_req, project_dir=project_dir)
            return HttpResponse.json(200, result)
        except KeyError as exc:
            return HttpResponse.json(404, {"error": "unknown_brick", "detail": str(exc)})
        except Exception as exc:  # noqa: BLE001
            return HttpResponse.json(502, {"error": "brick_error", "detail": str(exc)})

    async def _handle_context(self, req: HttpRequest) -> HttpResponse:
        """Namespace 4: ``/context/*`` & ``/events``.

        - Hard HTTP ``403`` on ANY ``Origin`` header.
        - Strict loopback ``Host`` header check (DNS-rebinding guard).
        - Auth: verified ``user.sock`` (``0600`` + ``SO_PEERCRED``) OR
          ``X-Aither-Local-Token`` (``~/.aither/daemon-token``).
        """
        if "origin" in req.headers:
            return HttpResponse.json(
                403,
                {
                    "error": "origin_forbidden",
                    "detail": "Origin header is unconditionally refused on /context/*",
                },
            )
        host_hdr = req.headers.get("host", "")
        if req.transport == "tcp" and not is_loopback_host(host_hdr):
            return HttpResponse.json(
                403,
                {
                    "error": "host_forbidden",
                    "detail": f"non-loopback Host header {host_hdr!r} refused",
                },
            )
        if host_hdr and not is_loopback_host(host_hdr):
            return HttpResponse.json(
                403,
                {
                    "error": "host_forbidden",
                    "detail": f"non-loopback Host header {host_hdr!r} refused",
                },
            )
        authed_via_uds = req.transport == "uds" and req.peer_uid in self.allowed_uids
        if not authed_via_uds:
            presented = (req.headers.get("x-aither-local-token") or "").strip()
            if not presented:
                return HttpResponse.json(
                    401,
                    {
                        "error": "unauthorized",
                        "detail": "user.sock or X-Aither-Local-Token required",
                    },
                )
            if not _ct_equal(presented, self.creds.daemon_token()):
                return HttpResponse.json(
                    403, {"error": "forbidden", "detail": "invalid X-Aither-Local-Token"}
                )

        if req.path == "/events":
            return HttpResponse(
                status=200,
                body=self.context_bus.format_sse_snapshot(),
                content_type="text/event-stream",
            )

        if req.path == "/context/attention" and req.method == "GET":
            qs = urllib.parse.parse_qs(req.query, keep_blank_values=False)
            urgency = (qs.get("urgency") or ["normal"])[0]
            consume_raw = ((qs.get("consume") or ["0"])[0] or "0").strip().lower()
            consume = consume_raw in ("1", "true", "yes")
            return HttpResponse.json(
                200,
                self.context_bus.evaluate_attention(urgency=urgency, consume=consume),
            )

        if req.path == "/context/state" and req.method == "POST":
            try:
                doc = json.loads(req.body.decode("utf-8")) if req.body else {}
            except (UnicodeDecodeError, ValueError) as exc:
                return HttpResponse.json(400, {"error": "invalid_json", "detail": str(exc)})
            if not isinstance(doc, dict):
                return HttpResponse.json(
                    400, {"error": "invalid_json", "detail": "JSON object required"}
                )
            try:
                updates = validate_context_state_updates(doc)
            except ValueError as exc:
                return HttpResponse.json(400, {"error": "invalid_state", "detail": str(exc)})
            new_state = self.context_bus.update_state(**updates)
            self.context_bus.publish("context.state_updated", updates, source="api")
            return HttpResponse.json(200, {"ok": True, "state": new_state})

        if req.path == "/context/execd" and req.method == "GET":
            return HttpResponse.json(200, self.execd.status())

        if req.path == "/context/execd/flush" and req.method == "POST":
            flushed = self.execd.flush_deferred_cards()
            return HttpResponse.json(200, {"ok": True, "flushed": flushed, "count": len(flushed)})

        if req.path == "/context/awrise" and req.method == "GET":
            return HttpResponse.json(200, self.awrise.status())

        if req.path == "/context/feeds" or req.path.startswith("/context/feeds/"):
            return await self._proxy_context_feeds(req)

        if req.method == "POST" and req.path in ("/context/event", "/context/events"):
            try:
                doc = json.loads(req.body.decode("utf-8")) if req.body else {}
            except (UnicodeDecodeError, ValueError) as exc:
                return HttpResponse.json(400, {"error": "invalid_json", "detail": str(exc)})
            evt = self.context_bus.publish(
                str(doc.get("type") or "custom"),
                doc.get("payload") if isinstance(doc.get("payload"), dict) else {},
                source=str(doc.get("source") or "api"),
            )
            return HttpResponse.json(200, {"ok": True, "event": evt})

        return HttpResponse.json(200, self.context_bus.snapshot())

    async def _proxy_context_feeds(self, req: HttpRequest) -> HttpResponse:
        """Read-only proxy from ``/context/feeds*`` to verified ``intel-feeds`` items ONLY.

        Never forwards mutations, never exposes raw quarantined items, strips
        operator-review query parameters/headers, and filters returned items to
        ``status == 'verified'`` and ``trust_tier == 'verified_knowledge'``.
        """
        if req.method != "GET":
            return HttpResponse.json(
                405,
                {
                    "error": "method_not_allowed",
                    "detail": "/context/feeds* is strictly read-only",
                },
            )
        if not self._intel_feeds_backend:
            return HttpResponse.json(
                503,
                {"error": "intel_feeds_unconfigured"},
            )
        tail = req.path[len("/context/feeds") :] or ""
        if tail in ("", "/", "/items"):
            upstream_path = "/feeds/items"
        elif tail == "/as-of":
            upstream_path = "/feeds/as-of"
        elif tail == "/health":
            upstream_path = "/feeds/health"
        else:
            return HttpResponse.json(
                404,
                {"error": "feeds_route_not_found", "path": req.path},
            )

        # Strip any quarantine/operator bypass query params and headers unconditionally.
        filtered_pairs = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(req.query, keep_blank_values=False)
            if k.strip().lower() not in ("include_quarantined", "operator_review")
        ]
        safe_query = urllib.parse.urlencode(filtered_pairs)
        safe_headers = {
            k: v
            for k, v in req.headers.items()
            if k.lower() not in ("x-operator-reviewer", "x-internal-key", "authorization")
        }
        resp = await asyncio.to_thread(
            _proxy_loopback_http,
            method="GET",
            base_url=self._intel_feeds_backend,
            sub_path=upstream_path,
            query=safe_query,
            headers=safe_headers,
            body=b"",
            timeout=5.0,
        )
        if resp.status == 200 and upstream_path == "/feeds/items":
            try:
                doc = json.loads(resp.body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return HttpResponse.json(502, {"error": "invalid_intel_feeds_response"})
            if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
                return HttpResponse.json(502, {"error": "unexpected_intel_feeds_shape"})
            verified_only = [
                it
                for it in doc["items"]
                if isinstance(it, dict)
                and it.get("status") == "verified"
                and it.get("trust_tier") == "verified_knowledge"
            ]
            doc["items"] = verified_only
            doc["count"] = len(verified_only)
            doc["include_quarantined"] = False
            return HttpResponse.json(200, doc)
        if resp.status == 200 and upstream_path == "/feeds/as-of":
            try:
                doc = json.loads(resp.body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return HttpResponse.json(502, {"error": "invalid_intel_feeds_response"})
            if not isinstance(doc, dict) or not isinstance(doc.get("records"), list):
                return HttpResponse.json(502, {"error": "unexpected_intel_feeds_shape"})
            verified_recs = [
                rec
                for rec in doc["records"]
                if isinstance(rec, dict)
                and rec.get("trust_tier") == "verified_knowledge"
            ]
            doc["records"] = verified_recs
            doc["count"] = len(verified_recs)
            return HttpResponse.json(200, doc)
        return resp

    async def _handle_desktop_ux(self, req: HttpRequest) -> HttpResponse:
        """Namespace 5: ``/desktop-ux/*`` — strictly ``user.sock`` (``0600``) ONLY.

        Serves ``aitherd-broker``'s ``desktop.ux_forward`` action forwarding.
        ANY TCP loopback request is unconditionally refused (403) regardless of tokens.
        """
        if req.transport != "uds" or req.peer_uid not in self.allowed_uids:
            return HttpResponse.json(
                403,
                {
                    "error": "uds_only",
                    "detail": (
                        "/desktop-ux/* is restricted strictly to user.sock (0600 + SO_PEERCRED)"
                    ),
                },
            )
        if "origin" in req.headers:
            return HttpResponse.json(403, {"error": "origin_forbidden"})

        action = req.path[len("/desktop-ux") :].strip("/").split("/", 1)[0].lower()
        try:
            payload = json.loads(req.body.decode("utf-8")) if req.body else {}
        except (UnicodeDecodeError, ValueError) as exc:
            return HttpResponse.json(400, {"error": "invalid_json", "detail": str(exc)})
        if not isinstance(payload, dict):
            return HttpResponse.json(
                400, {"error": "invalid_json", "detail": "JSON object required"}
            )
        if not action:
            action = str(payload.get("action") or "").strip().lower()
        if action not in DESKTOP_UX_ACTIONS:
            return HttpResponse.json(
                400,
                {
                    "error": "invalid_action",
                    "detail": f"action must be one of {sorted(DESKTOP_UX_ACTIONS)}, got {action!r}",
                },
            )
        record = {
            "action": action,
            "payload": payload,
            "peer_uid": req.peer_uid,
            "peer_pid": req.peer_pid,
            "ts": time.time(),
        }
        self._desktop_ux_log.append(record)
        self.context_bus.publish(f"desktop_ux.{action}", payload, source="desktop-ux")
        if self._desktop_ux_handler is not None:
            result = self._desktop_ux_handler(action, payload)
        else:
            result = await self._default_ux_dispatcher.dispatch(action, payload)
        return HttpResponse.json(200, result)

    async def _handle_a2a(self, req: HttpRequest) -> HttpResponse:
        """Namespace 6: ``/a2a/*`` — Ed25519 verification + real ``adk.a2a.A2AServer`` dispatch."""
        ok, reason = self.a2a_verifier.verify(req.body, req.headers)
        if not ok:
            return HttpResponse.json(403, {"error": "a2a_untrusted", "detail": reason})

        sub_path = req.path[len("/a2a") :] or "/"
        node_id = req.headers.get("x-node-id", "")
        caller_pk = req.headers.get("x-public-key", "")

        if sub_path in ("/.well-known/agent.json", "/card") and req.method == "GET":
            card = await asyncio.to_thread(self._build_a2a_card)
            return HttpResponse.json(
                200,
                {**card, "namespace": "a2a", "verified": True, "node_id": node_id},
            )

        if sub_path.startswith("/tasks/") and req.method == "GET":
            task_id = sub_path[len("/tasks/") :].strip("/")
            srv = await asyncio.to_thread(self._get_a2a_server)
            task = srv._tasks.get_task(task_id)
            if task is None:
                return HttpResponse.json(404, {"error": "task_not_found", "task_id": task_id})
            return HttpResponse.json(
                200,
                {
                    "ok": True,
                    "namespace": "a2a",
                    "verified": True,
                    "task": task.to_dict(),
                },
            )

        try:
            payload = json.loads(req.body.decode("utf-8")) if req.body else {}
        except (UnicodeDecodeError, ValueError) as exc:
            return HttpResponse.json(400, {"error": "invalid_json", "detail": str(exc)})
        if not isinstance(payload, dict):
            return HttpResponse.json(400, {"error": "invalid_json"})

        method = str(payload.get("method") or "").strip()
        srv = await asyncio.to_thread(self._get_a2a_server)
        if method == "agent/card":
            card = srv.build_agent_card()
            return HttpResponse.json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": payload.get("id"),
                    "verified": True,
                    "node_id": node_id,
                    "result": card,
                },
            )
        if method in ("ping", "hello"):
            card = srv.build_agent_card()
            return HttpResponse.json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": payload.get("id"),
                    "ok": True,
                    "namespace": "a2a",
                    "verified": True,
                    "node_id": node_id,
                    "method": method,
                    "card": {
                        "name": card.get("name"),
                        "version": card.get("version"),
                        "protocolVersion": card.get("protocolVersion"),
                    },
                },
            )

        rpc_reply = await srv.handle_jsonrpc(
            payload,
            caller_public_key=caller_pk or None,
            caller_trusted=True,
        )
        rpc_out = dict(rpc_reply)
        rpc_out.setdefault("verified", True)
        rpc_out.setdefault("node_id", node_id)
        rpc_out.setdefault("namespace", "a2a")
        return HttpResponse.json(200, rpc_out)

    async def _handle_rc(self, req: HttpRequest) -> HttpResponse:
        """Namespace 7: ``/rc/status`` and ``/rc/off`` (Phase 2 Track B).

        - ``GET /rc/status``: allowed for verified ``user.sock`` (``0600``),
          owner ``Authorization: Bearer <harness_token>``, OR scoped ``awconnect``
          token (``GET /rc/status`` is in ``AWCONNECT_PATHS``).
        - ``POST /rc/off``: strictly owner-only (verified ``user.sock`` or
          owner ``harness_token``); scoped ``awconnect`` tokens and any ``Origin``
          header are refused with HTTP ``403``.
        """
        host_hdr = req.headers.get("host", "")
        if req.transport == "tcp" and not is_loopback_host(host_hdr):
            return HttpResponse.json(
                403,
                {
                    "error": "host_forbidden",
                    "detail": f"non-loopback Host header {host_hdr!r} refused",
                },
            )
        if host_hdr and not is_loopback_host(host_hdr):
            return HttpResponse.json(
                403,
                {
                    "error": "host_forbidden",
                    "detail": f"non-loopback Host header {host_hdr!r} refused",
                },
            )

        if req.path == "/rc/off" and "origin" in req.headers:
            return HttpResponse.json(
                403,
                {"error": "origin_forbidden", "detail": "Origin header is refused on /rc/off"},
            )

        authed_via_uds = req.transport == "uds" and req.peer_uid in self.allowed_uids
        principal = "uds" if authed_via_uds else ""
        is_owner = authed_via_uds
        scoped_entry: Optional[Dict[str, Any]] = None

        if not authed_via_uds:
            auth = (req.headers.get("authorization") or "").strip()
            if not auth.startswith("Bearer "):
                return HttpResponse.json(
                    401,
                    {
                        "error": "unauthorized",
                        "detail": "user.sock or Authorization: Bearer required",
                    },
                )
            token = auth[len("Bearer ") :].strip()
            if not token:
                return HttpResponse.json(
                    401, {"error": "unauthorized", "detail": "empty bearer token"}
                )
            if _ct_equal(token, self.creds.harness_token()):
                is_owner = True
                principal = "owner"
            else:
                scoped_entry = self.creds.lookup_awconnect_principal(token)
                if scoped_entry is None:
                    return HttpResponse.json(
                        403,
                        {"error": "forbidden", "detail": "invalid harness bearer token"},
                    )
                principal = str(scoped_entry.get("principal") or "awconnect")

        if req.path == "/rc/status":
            if req.method != "GET":
                return HttpResponse.json(405, {"error": "method_not_allowed"})
            if not is_owner:
                assert scoped_entry is not None
                scoped_paths = scoped_entry.get("paths")
                eff_paths = (
                    tuple(str(p) for p in scoped_paths)
                    if isinstance(scoped_paths, list) and scoped_paths
                    else self.creds.awconnect_paths
                )
                if not awconnect_path_allowed("/rc/status", "GET", eff_paths):
                    return HttpResponse.json(
                        403,
                        {
                            "error": "scope_forbidden",
                            "detail": "token not permitted for GET /rc/status",
                        },
                    )
            snap = self.rc.status()
            snap["principal"] = principal
            if not is_owner:
                snap["scoped"] = True
            return HttpResponse.json(200, snap)

        if req.path == "/rc/off":
            if not is_owner:
                return HttpResponse.json(
                    403,
                    {
                        "error": "scope_forbidden",
                        "detail": "POST /rc/off requires owner privileges",
                    },
                )
            if req.method != "POST":
                return HttpResponse.json(405, {"error": "method_not_allowed"})
            snap = await self.rc.turn_off(reason="stopped_by_owner")
            snap["principal"] = principal
            return HttpResponse.json(200, snap)

        return HttpResponse.json(404, {"error": "not_found", "path": req.path})

    async def _handle_ui(self, req: HttpRequest) -> HttpResponse:
        """Namespace 8: ``/ui/console/*``, ``/ui/strata/*``, ``/ui/mission/*``.

        - Hard HTTP ``403`` on ANY ``Origin`` header (CSRF kill-switch).
        - Strict loopback ``Host`` header check (DNS-rebinding guard).
        - Auth: verified ``user.sock`` (``0600`` + ``SO_PEERCRED``) OR
          ``X-Aither-Local-Token`` (``~/.aither/daemon-token``).
        - Preserves ``Set-Cookie`` ``Secure`` flags verbatim across proxy replies.
        """
        if "origin" in req.headers:
            return HttpResponse.json(
                403,
                {
                    "error": "origin_forbidden",
                    "detail": "Origin header is unconditionally refused on /ui/*",
                },
            )
        host_hdr = req.headers.get("host", "")
        if req.transport == "tcp" and not is_loopback_host(host_hdr):
            return HttpResponse.json(
                403,
                {
                    "error": "host_forbidden",
                    "detail": f"non-loopback Host header {host_hdr!r} refused",
                },
            )
        if host_hdr and not is_loopback_host(host_hdr):
            return HttpResponse.json(
                403,
                {
                    "error": "host_forbidden",
                    "detail": f"non-loopback Host header {host_hdr!r} refused",
                },
            )

        authed_via_uds = req.transport == "uds" and req.peer_uid in self.allowed_uids
        if not authed_via_uds:
            presented = (req.headers.get("x-aither-local-token") or "").strip()
            if not presented:
                return HttpResponse.json(
                    401,
                    {
                        "error": "unauthorized",
                        "detail": "user.sock or X-Aither-Local-Token required",
                    },
                )
            if not _ct_equal(presented, self.creds.daemon_token()):
                return HttpResponse.json(
                    403, {"error": "forbidden", "detail": "invalid X-Aither-Local-Token"}
                )

        status, raw, ctype, extra_headers = await self.ui.handle(
            method=req.method,
            path=req.path,
            query=req.query,
            headers=req.headers,
            body=req.body,
        )
        return HttpResponse(
            status=status,
            body=raw,
            content_type=ctype,
            extra_headers=extra_headers,
        )

    # ── Connection Handlers & Lifecycle ──────────────────────────────────────

    async def _serve_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        transport: str,
    ) -> None:
        self._active_writers.add(writer)
        try:
            peer_cred: Optional[Tuple[int, int, int]] = None
            if transport == "uds":
                raw_sock = writer.get_extra_info("socket")
                peer_cred = get_peer_credentials(raw_sock)
                if not self._check_uds_peer(peer_cred):
                    resp = HttpResponse.json(
                        403,
                        {"error": "peercred_denied", "detail": "SO_PEERCRED UID mismatch"},
                    )
                    writer.write(_format_http_response(resp))
                    await writer.drain()
                    if writer.can_write_eof():
                        writer.write_eof()
                    # Drain any already-buffered client request line briefly so closing
                    # the socket does not emit ECONNRESET before the peer reads 403.
                    with suppress(asyncio.TimeoutError, OSError):
                        await asyncio.wait_for(reader.read(4096), timeout=0.05)
                    return

            try:
                req = await asyncio.wait_for(
                    _read_http_request(reader, transport=transport, peer_cred=peer_cred),
                    timeout=10.0,
                )
            except OverflowError as exc:
                resp = HttpResponse.json(413, {"error": "payload_too_large", "detail": str(exc)})
                writer.write(_format_http_response(resp))
                await writer.drain()
                return
            except (
                asyncio.IncompleteReadError,
                asyncio.LimitOverrunError,
                asyncio.TimeoutError,
                ValueError,
            ) as exc:
                resp = HttpResponse.json(400, {"error": "bad_request", "detail": str(exc)})
                writer.write(_format_http_response(resp))
                await writer.drain()
                return

            if req is None:
                return
            resp = await self.handle_request(req)
            writer.write(_format_http_response(resp))
            await writer.drain()
        except Exception as exc:  # noqa: BLE001
            logger.debug("connection error (%s): %s", transport, exc)
            with suppress(OSError):
                resp = HttpResponse.json(500, {"error": "internal_error"})
                writer.write(_format_http_response(resp))
                await writer.drain()
        finally:
            self._active_writers.discard(writer)
            with suppress(OSError, asyncio.TimeoutError):
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)

    async def start(self) -> None:
        """Bind primary ``user.sock`` (``0600``), compat loopback ports, and emit ``READY=1``."""
        self._stop_event.clear()
        self.creds.ensure_all_tokens()

        # Prepare primary UDS parent directory (0700) and unlink stale non-symlink socket
        sock_dir = self.socket_path.parent
        sock_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(sock_dir, 0o700)
        if self.socket_path.is_symlink():
            raise OSError(f"refusing to bind over symlink: {self.socket_path}")
        if self.socket_path.exists():
            self.socket_path.unlink()

        old_umask = os.umask(0o177)
        try:
            uds_server = await asyncio.start_unix_server(
                lambda r, w: self._serve_connection(r, w, transport="uds"),
                path=str(self.socket_path),
            )
        finally:
            os.umask(old_umask)
        os.chmod(self.socket_path, 0o600)
        self._servers.append(uds_server)

        # Bind Phase-1 compatibility loopback listeners strictly on 127.0.0.1
        self.bound_tcp_ports = []
        for port in list(self.compat_ports):
            srv = await asyncio.start_server(
                lambda r, w: self._serve_connection(r, w, transport="tcp"),
                host=self.bind_host,
                port=port,
            )
            self._servers.append(srv)
            for s in srv.sockets or ():
                self.bound_tcp_ports.append(int(s.getsockname()[1]))

        # Headless-safe lazy Hyprland sensor attachment + periodic retry when unattached
        await self.context_bus.maybe_attach_hyprland()
        self._hypr_retry_task = asyncio.create_task(
            self._hypr_retry_loop(self._hypr_retry_interval_s),
            name="aitherd-user-hypr-retry",
        )

        # Phase 2 Track B in-process subsystems
        if self._enable_execd:
            self.execd.start(enable_mail_poll=self._enable_execd_mail_poll)
        if self._enable_awrise:
            self.awrise.start(initial_delay_s=self._awrise_initial_delay_s)
        if self._enable_rc:
            await self.rc.maybe_start()

        # Background idle reaper for lazy MCP stdio child processes
        reap_interval = max(0.05, min(30.0, self.mcp_pool.idle_ttl_s / 2.0))
        self._reaper_task = asyncio.create_task(
            self._reaper_loop(reap_interval),
            name="aitherd-user-mcp-reaper",
        )

        sd_notify("STATUS=user.sock listening", notify_socket=self._notify_socket)
        sd_notify("READY=1", notify_socket=self._notify_socket)
        self.ready_notified = True

        wd = _watchdog_interval_s()
        if wd is not None:
            self._watchdog_task = asyncio.create_task(
                self._watchdog_loop(wd),
                name="aitherd-user-watchdog",
            )

    async def _hypr_retry_loop(self, interval_s: float) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval_s)
                return
            except asyncio.TimeoutError:
                if not self.context_bus.hyprland_attached:
                    await self.context_bus.maybe_attach_hyprland()

    async def _reaper_loop(self, interval_s: float) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval_s)
                return
            except asyncio.TimeoutError:
                await self.mcp_pool.reap_idle()

    async def _watchdog_loop(self, interval_s: float) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval_s)
                return
            except asyncio.TimeoutError:
                sd_notify("WATCHDOG=1", notify_socket=self._notify_socket)

    def request_stop(self) -> None:
        self._stop_event.set()

    async def wait_until_stopped(self) -> None:
        await self._stop_event.wait()

    async def stop(self) -> None:
        self._stop_event.set()
        sd_notify("STOPPING=1", notify_socket=self._notify_socket)
        for task in (self._watchdog_task, self._reaper_task, self._hypr_retry_task):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        self._watchdog_task = None
        self._reaper_task = None
        self._hypr_retry_task = None

        await self.rc.turn_off(reason="daemon_shutdown")
        await self.awrise.stop(terminate_children=False)
        await self.execd.stop()
        await self.context_bus.close()
        await self.mcp_pool.shutdown()

        for w in list(self._active_writers):
            with suppress(OSError):
                w.close()
        self._active_writers.clear()

        for srv in list(self._servers):
            srv.close()
            close_clients = getattr(srv, "close_clients", None)
            if callable(close_clients):
                with suppress(OSError):
                    close_clients()
            with suppress(asyncio.TimeoutError, OSError):
                await asyncio.wait_for(srv.wait_closed(), timeout=2.0)
        self._servers.clear()
        with suppress(OSError):
            if self.socket_path.exists() and not self.socket_path.is_symlink():
                self.socket_path.unlink()


# ── Narrowed Tailnet /a2a/*-Only Forwarder (aitherd-a2a-tailnet.service) ─────


def resolve_tailnet_ipv4() -> str:
    """Resolve live Tailscale IPv4 strictly within RFC 6598 ``100.64.0.0/10``."""
    ts_bin = shutil.which("tailscale") or "/usr/bin/tailscale"
    if not os.path.isfile(ts_bin):
        return ""
    try:
        proc = subprocess.run(
            [ts_bin, "ip", "-4"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
    except OSError:
        return ""
    if proc.returncode != 0:
        return ""
    for line in proc.stdout.splitlines():
        cand = line.strip()
        if not cand:
            continue
        try:
            addr = ipaddress.IPv4Address(cand)
        except ValueError:
            continue
        if addr in TAILNET_NET:
            return str(addr)
    return ""


class A2ATailnetForwarder:
    """Narrowed Tailnet HTTP proxy forwarding ONLY ``/a2a/*`` to ``user.sock``.

    Refuses every non-``/a2a/*`` path with HTTP ``403`` BEFORE touching
    ``user.sock`` so Tailnet peers can never reach ``/agent/*``, ``/harness/*``,
    ``/hub/mcp``, ``/context/*``, or ``/desktop-ux/*``. Also enforces a strict
    Tailnet/loopback bind-IP allowlist and strips every non-A2A header.
    """

    ALLOWED_FORWARD_HEADERS: frozenset[str] = frozenset(
        {
            "content-type",
            "x-signature",
            "x-public-key",
            "x-node-id",
            "x-request-id",
            "accept",
        }
    )

    def __init__(self, *, bind_ip: str, bind_port: int, user_sock: Path) -> None:
        self.bind_ip = self._validate_bind_ip(bind_ip)
        self.bind_port = int(bind_port)
        self.user_sock = Path(user_sock)
        self._server: Optional[asyncio.AbstractServer] = None
        self._active_writers: Set[asyncio.StreamWriter] = set()
        self.bound_port: int = 0

    @staticmethod
    def _validate_bind_ip(bind_ip: str) -> str:
        raw = (bind_ip or "").strip()
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError as exc:
            raise ValueError(f"A2ATailnetForwarder: invalid bind_ip {bind_ip!r}") from exc
        if addr.is_loopback:
            return str(addr)
        if isinstance(addr, ipaddress.IPv4Address) and addr in TAILNET_NET:
            return str(addr)
        raise ValueError(
            f"A2ATailnetForwarder refuses non-Tailnet/non-loopback bind_ip={bind_ip!r} "
            "(must be in 100.64.0.0/10 or loopback)"
        )

    @staticmethod
    def is_allowed_a2a_path(path: str) -> bool:
        norm = _normalize_http_path(path)
        if norm is None:
            return False
        return norm == "/a2a" or norm.startswith("/a2a/")

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._active_writers.add(writer)
        try:
            try:
                req = await asyncio.wait_for(
                    _read_http_request(reader, transport="tcp", peer_cred=None),
                    timeout=10.0,
                )
            except OverflowError as exc:
                resp = HttpResponse.json(413, {"error": "payload_too_large", "detail": str(exc)})
                writer.write(_format_http_response(resp))
                await writer.drain()
                return
            except (
                asyncio.IncompleteReadError,
                asyncio.LimitOverrunError,
                asyncio.TimeoutError,
                ValueError,
            ) as exc:
                resp = HttpResponse.json(400, {"error": "bad_request", "detail": str(exc)})
                writer.write(_format_http_response(resp))
                await writer.drain()
                return

            if req is None:
                return
            norm_path = _normalize_http_path(req.path)
            if norm_path is None or not (norm_path == "/a2a" or norm_path.startswith("/a2a/")):
                resp = HttpResponse.json(
                    403,
                    {
                        "error": "tailnet_path_forbidden",
                        "detail": "aitherd-a2a-tailnet forwards ONLY /a2a/* to user.sock",
                    },
                )
                writer.write(_format_http_response(resp))
                await writer.drain()
                return
            if req.query and (_has_ctl_or_newline(req.query) or " " in req.query):
                resp = HttpResponse.json(
                    400, {"error": "bad_request", "detail": "invalid query string"}
                )
                writer.write(_format_http_response(resp))
                await writer.drain()
                return

            # Forward normalized /a2a/* path + explicit A2A header allowlist ONLY onto user.sock
            up_r, up_w = await asyncio.open_unix_connection(str(self.user_sock))
            try:
                target = f"{norm_path}?{req.query}" if req.query else norm_path
                hdr_lines = [
                    f"{req.method} {target} HTTP/1.1",
                    "Host: localhost",
                    "Connection: close",
                ]
                for k, v in req.headers.items():
                    if k not in self.ALLOWED_FORWARD_HEADERS:
                        continue
                    if _has_ctl_or_newline(v, allow_tab=False):
                        continue
                    hdr_lines.append(f"{k}: {v}")
                hdr_lines.append(f"Content-Length: {len(req.body)}")
                up_w.write(("\r\n".join(hdr_lines) + "\r\n\r\n").encode("iso-8859-1") + req.body)
                await up_w.drain()
                upstream_raw = await asyncio.wait_for(up_r.read(), timeout=15.0)
                writer.write(upstream_raw)
                await writer.drain()
            finally:
                up_w.close()
                await up_w.wait_closed()
        except Exception as exc:  # noqa: BLE001
            with suppress(OSError):
                resp = HttpResponse.json(502, {"error": "a2a_forward_failed", "detail": str(exc)})
                writer.write(_format_http_response(resp))
                await writer.drain()
        finally:
            self._active_writers.discard(writer)
            with suppress(OSError, asyncio.TimeoutError):
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.bind_ip,
            port=self.bind_port,
        )
        if self._server.sockets:
            self.bound_port = int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        for w in list(self._active_writers):
            with suppress(OSError):
                w.close()
        self._active_writers.clear()
        if self._server is not None:
            self._server.close()
            close_clients = getattr(self._server, "close_clients", None)
            if callable(close_clients):
                with suppress(OSError):
                    close_clients()
            with suppress(asyncio.TimeoutError, OSError):
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
            self._server = None


# ── CLI Registration (matches awdk/adk/aitherd/cli.py plugin contract) ───────


def _compat_listeners_enabled(args: Any, env: Mapping[str, str]) -> bool:
    """True when legacy extra loopback listeners (base+2/+3) are explicitly enabled.

    Phase 3 defaults to Unix-first + single loopback port (``AWNIX_USER_PORT``):
    ``AWNIX_COMPAT_LISTENERS=0`` drops ``AWNIX_HARNESS_PORT`` and
    ``AWNIX_HUB_PORT`` from env unless ``AWNIX_COMPAT_LISTENERS=1`` or
    ``--compat-listeners`` is explicitly requested for rollback/transition.
    """
    if bool(getattr(args, "compat_listeners", False)):
        return True
    raw = (env.get("AWNIX_COMPAT_LISTENERS") or "0").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _parse_opt_port(
    explicit: int, env_key: str, env: Optional[Mapping[str, str]] = None
) -> int:
    if explicit and 1 <= int(explicit) <= 65535:
        return int(explicit)
    env_map = os.environ if env is None else env
    raw = (env_map.get(env_key) or "").strip()
    if raw.isdigit() and 1 <= int(raw) <= 65535:
        return int(raw)
    return 0


def _collect_compat_ports(
    args: argparse.Namespace, env: Optional[Mapping[str, str]] = None
) -> List[int]:
    """Collect loopback TCP ports for ``aitherd user``.

    Phase 3 default (``AWNIX_COMPAT_LISTENERS=0``): binds ONLY the single
    per-UID loopback port (``--port`` / ``AWNIX_USER_PORT``, falling back to
    ``--agent-port`` / ``AWNIX_AGENT_PORT``). Legacy ``AWNIX_HARNESS_PORT`` and
    ``AWNIX_HUB_PORT`` env vars are ignored unless ``AWNIX_COMPAT_LISTENERS=1``
    or ``--compat-listeners`` is set (explicit CLI flags always win).
    """
    env_map = os.environ if env is None else env
    ports: List[int] = []

    primary = _parse_opt_port(getattr(args, "port", 0), "AWNIX_USER_PORT", env_map)
    if not primary:
        primary = _parse_opt_port(getattr(args, "agent_port", 0), "AWNIX_AGENT_PORT", env_map)
    if primary:
        ports.append(primary)

    explicit_agent = int(getattr(args, "agent_port", 0) or 0)
    explicit_harness = int(getattr(args, "harness_port", 0) or 0)
    explicit_hub = int(getattr(args, "hub_port", 0) or 0)

    extras: List[int] = []
    if _compat_listeners_enabled(args, env_map):
        extras.extend(
            [
                _parse_opt_port(explicit_agent, "AWNIX_AGENT_PORT", env_map),
                _parse_opt_port(explicit_harness, "AWNIX_HARNESS_PORT", env_map),
                _parse_opt_port(explicit_hub, "AWNIX_HUB_PORT", env_map),
            ]
        )
    else:
        for exp in (explicit_agent, explicit_harness, explicit_hub):
            if 1 <= exp <= 65535:
                extras.append(exp)

    for p in extras:
        if p and p not in ports:
            ports.append(p)
    return ports


async def _run_serve(args: argparse.Namespace) -> int:
    shell_url = (
        os.environ.get("AWNIX_SHELL_CONTRACT_URL") or "http://127.0.0.1:47935/cmd"
    ).strip()
    daemon = UserSessionDaemon(
        socket_path=Path(args.socket) if args.socket else default_socket_path(),
        compat_ports=_collect_compat_ports(args),
        bind_host=args.host or "127.0.0.1",
        idle_ttl_s=float(args.idle_reap_s),
        shell_contract_url=shell_url,
    )
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, daemon.request_stop)
    await daemon.start()
    try:
        await daemon.wait_until_stopped()
    finally:
        await daemon.stop()
    return 0


def _probe_user_health(sock_path: Path) -> Tuple[int, Dict[str, Any]]:
    if not sock_path.exists():
        return 1, {"ok": False, "error": f"socket missing: {sock_path}"}
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2.0)
    try:
        s.connect(str(sock_path))
        s.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        raw = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            raw += chunk
    except OSError as exc:
        return 1, {"ok": False, "error": str(exc)}
    finally:
        s.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    if b" 200 " not in head:
        status_line = head.splitlines()[0].decode("iso-8859-1", "replace") if head else ""
        return 1, {"ok": False, "status_line": status_line}
    try:
        return 0, json.loads(body.decode("utf-8"))
    except ValueError:
        return 1, {"ok": False, "error": "invalid JSON from /health"}


async def _run_a2a_tailnet(args: argparse.Namespace) -> int:
    ip = await asyncio.to_thread(resolve_tailnet_ipv4)
    if getattr(args, "check", False):
        return 0 if ip else 1
    if not ip:
        print("aitherd user a2a-tailnet: no active 100.64.0.0/10 Tailnet IPv4", file=sys.stderr)
        return 1
    port_raw = str(
        getattr(args, "port", 0)
        or os.environ.get("AWNIX_USER_PORT")
        or os.environ.get("AWNIX_AGENT_PORT")
        or "10001"
    ).strip()
    port = int(port_raw)
    if not (1 <= port <= 65535):
        print(f"aitherd user a2a-tailnet: invalid port {port_raw!r}", file=sys.stderr)
        return 1
    sock_path = Path(args.socket) if getattr(args, "socket", "") else default_socket_path()
    fwd = A2ATailnetForwarder(bind_ip=ip, bind_port=port, user_sock=sock_path)
    stop_evt = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_evt.set)
    await fwd.start()
    try:
        await stop_evt.wait()
    finally:
        await fwd.stop()
    return 0


def cmd_user(args: argparse.Namespace) -> int:
    action = getattr(args, "user_action", None) or "serve"
    if action == "health":
        rc, doc = _probe_user_health(Path(args.socket) if args.socket else default_socket_path())
        print(json.dumps(doc, indent=2))
        return rc
    if action == "a2a-tailnet":
        return asyncio.run(_run_a2a_tailnet(args))
    return asyncio.run(_run_serve(args))


def register_subcommand(subparsers: Any) -> None:
    """Register the ``user`` subcommand onto ``aitherd``'s parser."""
    user_p = subparsers.add_parser(
        "user",
        help="Run the per-UID Unix-first user session daemon ($XDG_RUNTIME_DIR/aither/user.sock)",
    )
    user_p.add_argument(
        "--socket",
        default="",
        help="Unix socket path (default: $XDG_RUNTIME_DIR/aither/user.sock)",
    )
    user_p.add_argument(
        "--host",
        default="127.0.0.1",
        help="Compat loopback bind host (strictly 127.0.0.1)",
    )
    user_p.add_argument(
        "--port", type=int, default=0, help="Compat AWNIX_USER_PORT loopback listener"
    )
    user_p.add_argument(
        "--agent-port",
        type=int,
        default=0,
        help="Optional compat AWNIX_AGENT_PORT listener",
    )
    user_p.add_argument(
        "--harness-port",
        type=int,
        default=0,
        help="Optional compat AWNIX_HARNESS_PORT listener",
    )
    user_p.add_argument(
        "--hub-port",
        type=int,
        default=0,
        help="Optional compat AWNIX_HUB_PORT listener",
    )
    user_p.add_argument(
        "--compat-listeners",
        action="store_true",
        default=False,
        help="Also bind legacy AWNIX_HARNESS_PORT/AWNIX_HUB_PORT listeners "
        "(same as AWNIX_COMPAT_LISTENERS=1)",
    )
    user_p.add_argument(
        "--idle-reap-s",
        type=float,
        default=300.0,
        help="Idle TTL (s) before reaping MCP children",
    )
    user_p.set_defaults(func=cmd_user, user_action="serve")

    usub = user_p.add_subparsers(dest="user_action")

    serve_p = usub.add_parser("serve", help="Run the user session daemon")
    serve_p.add_argument("--socket", default="")
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=0)
    serve_p.add_argument("--agent-port", type=int, default=0)
    serve_p.add_argument("--harness-port", type=int, default=0)
    serve_p.add_argument("--hub-port", type=int, default=0)
    serve_p.add_argument("--compat-listeners", action="store_true", default=False)
    serve_p.add_argument("--idle-reap-s", type=float, default=300.0)
    serve_p.set_defaults(func=cmd_user, user_action="serve")

    health_p = usub.add_parser("health", help="Probe user.sock /health")
    health_p.add_argument("--socket", default="")
    health_p.set_defaults(func=cmd_user, user_action="health")

    a2a_p = usub.add_parser(
        "a2a-tailnet", help="Forward ONLY /a2a/* from Tailnet IPv4 to user.sock"
    )
    a2a_p.add_argument(
        "--check",
        action="store_true",
        help="Exit 0 iff an active 100.64.0.0/10 IPv4 exists",
    )
    a2a_p.add_argument("--socket", default="")
    a2a_p.add_argument("--port", type=int, default=0)
    a2a_p.set_defaults(func=cmd_user, user_action="a2a-tailnet")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="aitherd")
    sub = ap.add_subparsers(dest="cmd", required=True)
    register_subcommand(sub)
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] != "user":
        raw = ["user", *raw]
    args = ap.parse_args(raw)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
