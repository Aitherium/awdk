"""Unix-first client for the per-UID ``aitherd user`` session daemon.

Resolution order:
  1. ``$AITHERD_USER_SOCK`` or ``$XDG_RUNTIME_DIR/aither/user.sock`` — MUST pass
     strict ``os.lstat`` validation: non-symlink, ``S_ISSOCK``, mode ``0600``
     (``(mode & 0o077) == 0``), and owned by the current UID (or ``expected_uid``).
     A socket that exists on disk but fails security validation is NEVER dialed
     and raises ``PermissionError`` (fail-closed).
  2. Clean loopback-only fallback to ``127.0.0.1:${AWNIX_USER_PORT}`` (or
     ``AWNIX_AGENT_PORT`` / explicit loopback ``fallback_url``) ONLY when
     ``user.sock`` is absent or stale (``ConnectionRefusedError``). Non-loopback
     fallback URLs are refused with ``PermissionError``.

Outbound requests never emit an ``Origin`` header (which ``aitherd user``
unconditionally rejects with HTTP 403 on ``/agent/*``, ``/hub/mcp``, and
``/context/*``). Stdlib only; Python 3.10+.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import socket
import stat
import tempfile
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple, Union

USER_SOCK_ENV = "AITHERD_USER_SOCK"
USER_PORT_ENV = "AWNIX_USER_PORT"
AGENT_PORT_ENV = "AWNIX_AGENT_PORT"
LOOPBACK_HOST = "127.0.0.1"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def default_user_sock_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the per-UID ``user.sock`` path from env or ``$XDG_RUNTIME_DIR``."""
    env_map = os.environ if env is None else env
    explicit = (env_map.get(USER_SOCK_ENV) or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    runtime_dir = (env_map.get("XDG_RUNTIME_DIR") or "").strip()
    if runtime_dir:
        return Path(runtime_dir) / "aither" / "user.sock"
    getuid = getattr(os, "getuid", None)
    if getuid is not None:
        return Path(f"/run/user/{getuid()}") / "aither" / "user.sock"
    return Path(tempfile.gettempdir()) / "aither" / "user.sock"


def validate_user_sock(
    sock_path: Union[str, Path],
    *,
    expected_uid: Optional[int] = None,
) -> Tuple[bool, str]:
    """Validate ``user.sock`` and its parent directory strictly via ``os.lstat``.

    Returns ``(True, "ok")`` iff the path is a real Unix socket owned by
    ``expected_uid`` (default ``os.getuid()``) with zero group/other mode bits
    (``(mode & 0o077) == 0``), and its parent directory is a real non-symlink
    directory owned by ``expected_uid`` without group/other write bits
    (``(parent_mode & 0o022) == 0``). Returns ``(False, "missing")`` when
    absent, or ``(False, reason)`` for unsafe/tampered targets.
    """
    path = Path(sock_path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False, "missing"
    except OSError as exc:
        return False, f"stat_failed:{exc}"

    if stat.S_ISLNK(st.st_mode):
        return False, "symlink_refused"
    if not stat.S_ISSOCK(st.st_mode):
        return False, "not_a_socket"

    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o077) != 0:
        return False, f"unsafe_mode:{oct(mode)}"

    getuid = getattr(os, "getuid", None)
    want_uid = (
        int(expected_uid)
        if expected_uid is not None
        else (int(getuid()) if getuid is not None else None)
    )
    if want_uid is not None and st.st_uid != want_uid:
        return False, f"wrong_uid:{st.st_uid}!=expected:{want_uid}"

    try:
        pst = os.lstat(path.parent)
    except OSError as exc:
        return False, f"unsafe_parent:stat_failed:{exc}"
    if stat.S_ISLNK(pst.st_mode):
        return False, "unsafe_parent:symlink_refused"
    if not stat.S_ISDIR(pst.st_mode):
        return False, "unsafe_parent:not_a_dir"
    pmode = stat.S_IMODE(pst.st_mode)
    if (pmode & 0o022) != 0:
        return False, f"unsafe_parent:mode:{oct(pmode)}"
    if want_uid is not None and pst.st_uid != want_uid:
        return False, f"unsafe_parent:wrong_uid:{pst.st_uid}!=expected:{want_uid}"
    return True, "ok"


def is_unsafe_sock_reason(reason: str) -> bool:
    """True when ``validate_user_sock`` rejected a present but untrusted path."""
    return (
        reason in ("symlink_refused", "not_a_socket")
        or reason.startswith("unsafe_mode:")
        or reason.startswith("wrong_uid:")
        or reason.startswith("unsafe_parent:")
    )


def _format_host_port(host: str, port: int) -> str:
    """Format ``host:port`` for HTTP Host/URL, bracketing IPv6 literals."""
    clean = host.strip().strip("[]")
    if ":" in clean:
        return f"[{clean}]:{port}"
    return f"{clean}:{port}"


def is_loopback_host(host: str) -> bool:
    """True iff ``host`` is strictly loopback (``127.0.0.0/8``, ``::1``, or ``localhost``)."""
    clean = (host or "").strip().strip("[]").lower()
    if clean in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def is_loopback_url(url: str) -> bool:
    """True iff ``url`` is an ``http``/``https`` URL targeting a loopback host."""
    parts = urllib.parse.urlsplit((url or "").strip())
    if parts.scheme not in ("http", "https"):
        return False
    return is_loopback_host(parts.hostname or "")


def _parse_port(raw: str) -> Optional[int]:
    s = (raw or "").strip()
    if s.isdigit():
        val = int(s)
        if 1 <= val <= 65535:
            return val
    return None


def resolve_user_loopback_port(env: Optional[Mapping[str, str]] = None) -> Optional[int]:
    """Resolve the single per-UID loopback port for ``aitherd user``.

    Precedence: ``AWNIX_USER_PORT`` -> ``AWNIX_AGENT_PORT`` -> loopback
    ``ADK_DAEMON_URL`` port. Returns ``None`` if no valid loopback port is set.
    """
    env_map = os.environ if env is None else env
    for key in (USER_PORT_ENV, AGENT_PORT_ENV):
        port = _parse_port(env_map.get(key) or "")
        if port is not None:
            return port
    raw_url = (env_map.get("ADK_DAEMON_URL") or "").strip()
    if raw_url and is_loopback_url(raw_url):
        parts = urllib.parse.urlsplit(raw_url)
        if parts.port is not None and 1 <= parts.port <= 65535:
            return int(parts.port)
    return None


class UnixHTTPConnection(http.client.HTTPConnection):
    """Stdlib ``HTTPConnection`` communicating over an ``AF_UNIX`` stream socket."""

    def __init__(self, socket_path: Union[str, Path], timeout: float = 15.0) -> None:
        self._socket_path = str(socket_path)
        super().__init__("localhost", 80, timeout=timeout)

    def connect(self) -> None:
        if not hasattr(socket, "AF_UNIX"):
            raise OSError("AF_UNIX sockets are unavailable on this platform")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._socket_path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


@dataclass(frozen=True)
class UserClientResponse:
    """Response from ``UserDaemonClient`` including transport metadata."""

    status: int
    headers: Dict[str, str]
    body: bytes
    transport: str  # "uds" | "tcp"
    target: str

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        if not self.body.strip():
            return {}
        return json.loads(self.text)


def _sanitize_headers(headers: Optional[Mapping[str, str]]) -> Dict[str, str]:
    """Copy headers while stripping any ``Origin`` header (never sent to user daemon)."""
    out: Dict[str, str] = {}
    if not headers:
        return out
    for k, v in headers.items():
        if k.strip().lower() == "origin":
            continue
        out[str(k)] = str(v)
    return out


class UserDaemonClient:
    """Unix-first HTTP client for ``aitherd user`` with strict socket validation."""

    def __init__(
        self,
        *,
        socket_path: Optional[Union[str, Path]] = None,
        fallback_url: Optional[str] = None,
        fallback_port: Optional[int] = None,
        expected_uid: Optional[int] = None,
        env: Optional[Mapping[str, str]] = None,
        allow_tcp_fallback: bool = True,
        fail_closed_on_unsafe: bool = True,
        timeout: float = 15.0,
    ) -> None:
        self._env: Dict[str, str] = dict(os.environ if env is None else env)
        self.socket_path: Path = (
            Path(socket_path).expanduser()
            if socket_path is not None
            else default_user_sock_path(self._env)
        )
        self.fallback_url: Optional[str] = (
            fallback_url.strip().rstrip("/") if fallback_url else None
        )
        self.fallback_port: Optional[int] = int(fallback_port) if fallback_port else None
        self.expected_uid: Optional[int] = expected_uid
        self.allow_tcp_fallback: bool = bool(allow_tcp_fallback)
        self.fail_closed_on_unsafe: bool = bool(fail_closed_on_unsafe)
        self.timeout: float = float(timeout)

    def _resolve_tcp_target(self) -> Tuple[str, int, str]:
        if self.fallback_url:
            if not is_loopback_url(self.fallback_url):
                raise PermissionError(
                    f"refusing non-loopback fallback URL: {self.fallback_url}"
                )
            parts = urllib.parse.urlsplit(self.fallback_url)
            if parts.scheme != "http":
                raise PermissionError(
                    f"refusing {parts.scheme}:// fallback URL for plaintext aitherd user "
                    f"loopback listener: {self.fallback_url}"
                )
            host = parts.hostname or LOOPBACK_HOST
            if host == "localhost":
                host = LOOPBACK_HOST
            port = parts.port or 80
            base_path = parts.path.rstrip("/")
            return host, int(port), base_path
        port = (
            self.fallback_port
            if self.fallback_port is not None
            else resolve_user_loopback_port(self._env)
        )
        if port is None or not (1 <= port <= 65535):
            raise ConnectionError(
                f"aitherd user unreachable: socket {self.socket_path} unavailable "
                "and no loopback fallback port configured"
            )
        return LOOPBACK_HOST, int(port), ""

    def _send_over_conn(
        self,
        conn: http.client.HTTPConnection,
        method: str,
        req_path: str,
        body_bytes: Optional[bytes],
        headers: Dict[str, str],
        *,
        transport: str,
        target: str,
    ) -> UserClientResponse:
        try:
            conn.request(method.upper(), req_path, body=body_bytes, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return UserClientResponse(
                status=int(resp.status),
                headers=resp_headers,
                body=raw,
                transport=transport,
                target=target,
            )
        finally:
            conn.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Optional[bytes] = None,
        json_body: Any = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> UserClientResponse:
        """Issue one HTTP request, preferring validated ``user.sock`` over loopback TCP."""
        eff_timeout = self.timeout if timeout is None else float(timeout)
        req_path = path if path.startswith("/") else f"/{path}"
        hdrs = _sanitize_headers(headers)
        if json_body is not None:
            body_bytes: Optional[bytes] = json.dumps(json_body).encode("utf-8")
            if not any(k.lower() == "content-type" for k in hdrs):
                hdrs["Content-Type"] = "application/json"
        else:
            body_bytes = body

        # 1. Unix-first: validate user.sock via lstat before dialing.
        valid, reason = validate_user_sock(self.socket_path, expected_uid=self.expected_uid)
        if valid:
            uds_hdrs = {"Host": "localhost", **hdrs}
            conn = UnixHTTPConnection(self.socket_path, timeout=eff_timeout)
            try:
                return self._send_over_conn(
                    conn,
                    method,
                    req_path,
                    body_bytes,
                    uds_hdrs,
                    transport="uds",
                    target=str(self.socket_path),
                )
            except (ConnectionRefusedError, FileNotFoundError) as exc:
                if not self.allow_tcp_fallback:
                    raise ConnectionError(
                        f"aitherd user socket refused connection at {self.socket_path}: {exc}"
                    ) from exc
        elif is_unsafe_sock_reason(reason):
            if self.fail_closed_on_unsafe:
                raise PermissionError(
                    f"refusing unsafe user.sock {self.socket_path}: {reason}"
                )
            if not self.allow_tcp_fallback:
                raise PermissionError(
                    f"refusing unsafe user.sock {self.socket_path}: {reason}"
                )
        elif not self.allow_tcp_fallback:
            raise ConnectionError(
                f"aitherd user socket unavailable at {self.socket_path}: {reason}"
            )

        # 2. Clean loopback-only fallback when user.sock is absent or stale.
        host, port, base_path = self._resolve_tcp_target()
        tcp_path = f"{base_path}{req_path}" if base_path else req_path
        host_port = _format_host_port(host, port)
        tcp_hdrs = {"Host": host_port, **hdrs}
        tcp_conn = http.client.HTTPConnection(host, port, timeout=eff_timeout)
        return self._send_over_conn(
            tcp_conn,
            method,
            tcp_path,
            body_bytes,
            tcp_hdrs,
            transport="tcp",
            target=f"http://{host_port}",
        )

    def health(self, *, timeout: float = 2.0) -> UserClientResponse:
        """Probe ``GET /health`` on ``aitherd user``."""
        return self.request("GET", "/health", timeout=timeout)

    def probe_uds(self, *, timeout: float = 1.5) -> bool:
        """Return True iff validated ``user.sock`` answers ``GET /health`` (< 500)."""
        valid, _reason = validate_user_sock(self.socket_path, expected_uid=self.expected_uid)
        if not valid:
            return False
        try:
            resp = self.request("GET", "/health", timeout=timeout)
            return resp.transport == "uds" and 200 <= resp.status < 500
        except (OSError, http.client.HTTPException, ConnectionError, PermissionError):
            return False


def request_user_daemon(
    method: str,
    path: str,
    *,
    body: Optional[bytes] = None,
    json_body: Any = None,
    headers: Optional[Mapping[str, str]] = None,
    socket_path: Optional[Union[str, Path]] = None,
    fallback_url: Optional[str] = None,
    fallback_port: Optional[int] = None,
    expected_uid: Optional[int] = None,
    env: Optional[Mapping[str, str]] = None,
    allow_tcp_fallback: bool = True,
    fail_closed_on_unsafe: bool = True,
    timeout: float = 15.0,
) -> UserClientResponse:
    """One-shot Unix-first HTTP request helper for ``aitherd user``."""
    client = UserDaemonClient(
        socket_path=socket_path,
        fallback_url=fallback_url,
        fallback_port=fallback_port,
        expected_uid=expected_uid,
        env=env,
        allow_tcp_fallback=allow_tcp_fallback,
        fail_closed_on_unsafe=fail_closed_on_unsafe,
        timeout=timeout,
    )
    return client.request(
        method,
        path,
        body=body,
        json_body=json_body,
        headers=headers,
        timeout=timeout,
    )
