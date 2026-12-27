"""Phase 3 Track 3B public-safe tests for Unix-first ``aitherd user`` clients.

Verifies:
  - ``adk.aitherd.client.UserDaemonClient`` Unix-first round-trips over live
    ``user.sock``, strict ``0600`` + owner UID + non-symlink validation
    (refusing ``0666``, ``0640``, symlinks, regular files, and wrong UIDs
    fail-closed), clean loopback fallback when absent or stale, non-loopback
    fallback refusal, and outbound ``Origin`` stripping.
  - ``aitherd user`` Phase 3 single-port default (``AWNIX_COMPAT_LISTENERS=0``
    drops ``base+2``/``base+3``, ``AWNIX_COMPAT_LISTENERS=1`` or
    ``--compat-listeners`` re-enables legacy compat listeners) while keeping
    all 6 domain-separated auth namespaces and unconditional ``Origin`` 403.
  - ``adk.daemon_endpoint``, ``adk.awconnect_setup``, ``adk.harnesses.mcp_stdio``,
    ``adk.rc``, and ``adk.aitherd.user_rc`` Unix-first and ``AWNIX_USER_PORT``
    integration.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import stat
import tempfile
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Tuple

import pytest

from adk import awconnect_setup, daemon_endpoint, local_auth, rc
from adk.aitherd import client as user_client
from adk.aitherd import user as user_mod
from adk.aitherd.user_rc import UserRCManager
from adk.harnesses import mcp_stdio


def _free_loopback_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def _short_sock_dir() -> Tuple[tempfile.TemporaryDirectory[str], Path]:
    td = tempfile.TemporaryDirectory(prefix="adk-p3-")
    return td, Path(td.name)


def _setup_home_creds(base: Path) -> Tuple[Path, user_mod.DomainCredentials]:
    home = base / "home"
    aither_dir = home / ".aither"
    hub_dir = aither_dir / "aw-hub"
    aither_dir.mkdir(parents=True, exist_ok=True)
    hub_dir.mkdir(parents=True, exist_ok=True)
    for rel, val in (
        (aither_dir / "daemon-token", "tok-agent-p3\n"),
        (aither_dir / "harness_token", "tok-harness-p3\n"),
        (hub_dir / "token", "tok-hub-p3\n"),
    ):
        rel.write_text(val, encoding="utf-8")
        os.chmod(rel, 0o600)
    creds = user_mod.DomainCredentials.from_home(home=home, env={})
    return home, creds


class _RunningUserDaemon:
    """Run ``UserSessionDaemon`` on a background event-loop thread for sync clients."""

    def __init__(
        self,
        base: Path,
        *,
        compat_ports: Tuple[int, ...] = (),
        bind_host: str = "127.0.0.1",
    ) -> None:
        self.base = base
        self.home, self.creds = _setup_home_creds(base)
        self.runtime_dir = base / "rt"
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.sock_path = self.runtime_dir / "aither" / "user.sock"
        self.compat_ports = compat_ports
        self.bind_host = bind_host
        self.daemon: user_mod.UserSessionDaemon | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None

    def start(self) -> user_mod.UserSessionDaemon:
        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                daemon = user_mod.UserSessionDaemon(
                    socket_path=self.sock_path,
                    compat_ports=self.compat_ports,
                    bind_host=self.bind_host,
                    creds=self.creds,
                    home=self.home,
                    runtime_dir=self.runtime_dir,
                    enable_execd=False,
                    enable_awrise=False,
                    enable_rc=False,
                    env={"AITHER_OFFLINE": "1"},
                )
                self.daemon = daemon
                loop.run_until_complete(daemon.start())
                self._ready.set()
                loop.run_until_complete(daemon.wait_until_stopped())
                loop.run_until_complete(daemon.stop())
            except BaseException as exc:  # noqa: BLE001
                self._error = exc
                self._ready.set()
            finally:
                loop.close()

        self._thread = threading.Thread(target=_runner, daemon=True)
        self._thread.start()
        assert self._ready.wait(timeout=10.0), "UserSessionDaemon failed to start"
        if self._error is not None:
            raise self._error
        assert self.daemon is not None
        return self.daemon

    def stop(self) -> None:
        if self._loop is not None and self.daemon is not None:
            with suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self.daemon.request_stop)
        if self._thread is not None:
            self._thread.join(timeout=5.0)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required")
def test_user_daemon_client_unix_first_round_trip_and_domain_auth() -> None:
    td, base = _short_sock_dir()
    tcp_port = _free_loopback_port()
    runner = _RunningUserDaemon(base, compat_ports=(tcp_port,))
    try:
        runner.start()
        assert stat.S_IMODE(os.lstat(runner.sock_path).st_mode) == 0o600

        cli = user_client.UserDaemonClient(
            socket_path=runner.sock_path,
            fallback_port=tcp_port,
        )
        # 1. /health prefers UDS even though loopback TCP is also listening.
        resp = cli.health()
        assert resp.status == 200
        assert resp.transport == "uds"
        assert resp.target == str(runner.sock_path)
        assert resp.json()["service"] == "aitherd-user"
        assert cli.probe_uds() is True

        # 2. Domain-separated auth works over UDS and strips accidental Origin headers.
        r_agent = cli.request(
            "GET",
            "/agent/status",
            headers={
                "X-Aither-Local-Token": "tok-agent-p3",
                "Origin": "https://evil.example",
            },
        )
        assert r_agent.status == 200
        assert r_agent.transport == "uds"
        assert r_agent.json()["namespace"] == "agent"

        r_harness = cli.request(
            "GET",
            "/harness/sessions",
            headers={"Authorization": "Bearer tok-harness-p3"},
        )
        assert r_harness.status == 200
        assert r_harness.transport == "uds"

        r_ctx = cli.request("GET", "/context/state")
        assert r_ctx.status == 200
        assert r_ctx.transport == "uds"

        r_ux = cli.request("POST", "/desktop-ux/posture", json_body={"mode": "focus"})
        assert r_ux.status == 200
        assert r_ux.transport == "uds"

        # 3. Raw Origin header sent directly over UDS still hits hard 403 on agent/hub/context.
        for path, hdrs in (
            ("/agent/status", {"X-Aither-Local-Token": "tok-agent-p3"}),
            ("/hub/mcp", {"X-Aw-Hub-Token": "tok-hub-p3"}),
            ("/context/state", {"X-Aither-Local-Token": "tok-agent-p3"}),
        ):
            raw_conn = user_client.UnixHTTPConnection(runner.sock_path, timeout=5.0)
            try:
                raw_conn.request(
                    "GET" if path != "/hub/mcp" else "POST",
                    path,
                    body=b"{}" if path == "/hub/mcp" else None,
                    headers={"Host": "localhost", "Origin": "https://evil.example", **hdrs},
                )
                raw_resp = raw_conn.getresponse()
                raw_resp.read()
                assert raw_resp.status == 403, f"{path} allowed Origin header"
            finally:
                raw_conn.close()
    finally:
        runner.stop()
        td.cleanup()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required")
def test_user_daemon_client_refuses_unsafe_sockets_fail_closed() -> None:
    td, base = _short_sock_dir()
    tcp_port = _free_loopback_port()
    runner = _RunningUserDaemon(base, compat_ports=(tcp_port,))
    try:
        runner.start()

        # 1. Symlink pointing to valid 0600 socket is refused without dialing.
        sym = base / "symlink-user.sock"
        sym.symlink_to(runner.sock_path)
        valid, reason = user_client.validate_user_sock(sym)
        assert valid is False and reason == "symlink_refused"
        with pytest.raises(PermissionError, match="symlink_refused"):
            user_client.UserDaemonClient(
                socket_path=sym, fallback_port=tcp_port
            ).health()

        # 2. Regular file at socket path is refused fail-closed.
        reg = base / "not-a-sock"
        reg.write_text("hi", encoding="utf-8")
        os.chmod(reg, 0o600)
        valid_r, reason_r = user_client.validate_user_sock(reg)
        assert valid_r is False and reason_r == "not_a_socket"
        with pytest.raises(PermissionError, match="not_a_socket"):
            user_client.UserDaemonClient(
                socket_path=reg, fallback_port=tcp_port
            ).health()

        # 3. Wrong expected UID is refused fail-closed.
        other_uid = os.getuid() + 1
        valid_u, reason_u = user_client.validate_user_sock(
            runner.sock_path, expected_uid=other_uid
        )
        assert valid_u is False and reason_u.startswith("wrong_uid:")
        with pytest.raises(PermissionError, match="wrong_uid"):
            user_client.UserDaemonClient(
                socket_path=runner.sock_path,
                fallback_port=tcp_port,
                expected_uid=other_uid,
            ).health()

        # 4. World-accessible 0666 and group-readable 0640 sockets are refused fail-closed.
        for bad_mode in (0o666, 0o640):
            os.chmod(runner.sock_path, bad_mode)
            valid_m, reason_m = user_client.validate_user_sock(runner.sock_path)
            assert valid_m is False and reason_m.startswith("unsafe_mode:")
            with pytest.raises(PermissionError, match="unsafe_mode"):
                user_client.UserDaemonClient(
                    socket_path=runner.sock_path, fallback_port=tcp_port
                ).health()
            assert user_client.UserDaemonClient(
                socket_path=runner.sock_path, fallback_port=tcp_port
            ).probe_uds() is False
        os.chmod(runner.sock_path, 0o600)
    finally:
        runner.stop()
        td.cleanup()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required")
def test_user_daemon_client_fallback_when_absent_or_stale_and_refuses_non_loopback() -> None:
    td, base = _short_sock_dir()
    tcp_port = _free_loopback_port()
    runner = _RunningUserDaemon(base, compat_ports=(tcp_port,))
    try:
        runner.start()
        missing_sock = base / "absent" / "user.sock"

        # 1. Absent socket cleanly falls back to 127.0.0.1:${AWNIX_USER_PORT}.
        resp = user_client.request_user_daemon(
            "GET",
            "/health",
            socket_path=missing_sock,
            env={"AWNIX_USER_PORT": str(tcp_port)},
        )
        assert resp.status == 200
        assert resp.transport == "tcp"
        assert resp.target == f"http://127.0.0.1:{tcp_port}"

        # 2. Stale owned 0600 socket file (no listener) falls back cleanly to TCP.
        stale_sock = base / "stale.sock"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.bind(str(stale_sock))
            os.chmod(stale_sock, 0o600)
        finally:
            s.close()
        resp_stale = user_client.UserDaemonClient(
            socket_path=stale_sock,
            env={"AWNIX_USER_PORT": str(tcp_port)},
        ).health()
        assert resp_stale.status == 200
        assert resp_stale.transport == "tcp"

        # 3. Non-loopback fallback URL is strictly refused with PermissionError.
        for bad_url in (
            "http://203.0.113.7:10001",
            "https://example.com:10001",
            "http://100.64.0.2:10001",
        ):
            with pytest.raises(PermissionError, match="non-loopback"):
                user_client.UserDaemonClient(
                    socket_path=missing_sock, fallback_url=bad_url
                ).health()
    finally:
        runner.stop()
        td.cleanup()


def test_aitherd_user_compat_listeners_default_off_and_opt_in() -> None:
    ns_default = argparse.Namespace(
        port=0, agent_port=0, harness_port=0, hub_port=0, compat_listeners=False
    )
    full_env = {
        "AWNIX_USER_PORT": "10001",
        "AWNIX_AGENT_PORT": "10001",
        "AWNIX_HARNESS_PORT": "10002",
        "AWNIX_HUB_PORT": "10003",
    }

    # Phase 3 default (AWNIX_COMPAT_LISTENERS unset or 0): ONLY single AWNIX_USER_PORT.
    assert user_mod._collect_compat_ports(ns_default, env=full_env) == [10001]
    assert user_mod._collect_compat_ports(
        ns_default, env={**full_env, "AWNIX_COMPAT_LISTENERS": "0"}
    ) == [10001]

    # When only legacy AWNIX_AGENT_PORT/HARNESS_PORT/HUB_PORT exist, still drops +2/+3.
    legacy_env = {
        "AWNIX_AGENT_PORT": "10001",
        "AWNIX_HARNESS_PORT": "10002",
        "AWNIX_HUB_PORT": "10003",
    }
    assert user_mod._collect_compat_ports(ns_default, env=legacy_env) == [10001]

    # Opt-in rollback via AWNIX_COMPAT_LISTENERS=1 re-enables base+2 / base+3.
    assert user_mod._collect_compat_ports(
        ns_default, env={**full_env, "AWNIX_COMPAT_LISTENERS": "1"}
    ) == [10001, 10002, 10003]

    # Opt-in via CLI --compat-listeners flag also re-enables base+2 / base+3.
    ns_flag = argparse.Namespace(
        port=0, agent_port=0, harness_port=0, hub_port=0, compat_listeners=True
    )
    assert user_mod._collect_compat_ports(ns_flag, env=full_env) == [10001, 10002, 10003]

    # Live daemon started with default _collect_compat_ports binds ONLY 1 loopback port.
    if hasattr(socket, "AF_UNIX"):
        td, base = _short_sock_dir()
        p_user = _free_loopback_port()
        p_harness = _free_loopback_port()
        p_hub = _free_loopback_port()
        chosen = user_mod._collect_compat_ports(
            ns_default,
            env={
                "AWNIX_USER_PORT": str(p_user),
                "AWNIX_HARNESS_PORT": str(p_harness),
                "AWNIX_HUB_PORT": str(p_hub),
            },
        )
        assert chosen == [p_user]
        runner = _RunningUserDaemon(base, compat_ports=tuple(chosen))
        try:
            daemon = runner.start()
            assert daemon.bound_tcp_ports == [p_user]
            # Confirm base+2/+3 are NOT listening.
            for dropped in (p_harness, p_hub):
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    assert s.connect_ex(("127.0.0.1", dropped)) != 0
                finally:
                    s.close()
        finally:
            runner.stop()
            td.cleanup()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required")
def test_wired_awdk_callers_prefer_user_sock_and_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    td, base = _short_sock_dir()
    tcp_port = _free_loopback_port()
    runner = _RunningUserDaemon(base, compat_ports=(tcp_port,))
    try:
        runner.start()
        monkeypatch.setenv("AITHERD_USER_SOCK", str(runner.sock_path))
        monkeypatch.setenv("AWNIX_USER_PORT", str(tcp_port))
        monkeypatch.delenv("ADK_DAEMON_URL", raising=False)
        monkeypatch.delenv("AWNIX_AGENT_PORT", raising=False)
        monkeypatch.setattr(daemon_endpoint, "ENDPOINT_FILE", base / "no-daemon.json")
        monkeypatch.setattr(
            local_auth, "token_path", lambda: runner.home / ".aither" / "daemon-token"
        )

        # 1. daemon_endpoint honors AWNIX_USER_PORT and resolves validated user.sock.
        assert daemon_endpoint.resolve_daemon_url() == f"http://127.0.0.1:{tcp_port}"
        assert daemon_endpoint.resolve_user_socket() == runner.sock_path

        # 2. awconnect native host ping advertises UDS + _pair_daemon_request uses user.sock.
        ping = awconnect_setup.handle_native_host_message({"op": "ping"})
        assert ping["ok"] is True
        assert ping["transport"] == "uds"
        assert ping["user_sock"] == str(runner.sock_path)

        status, payload = awconnect_setup._pair_daemon_request("/agent/status", "GET")
        assert status == 200
        assert payload["namespace"] == "agent"

        # 3. mcp_stdio._req prefers user.sock (routing /sessions -> /harness/sessions)
        #    and _aw_hub_health reports transport == "uds".
        monkeypatch.setattr(mcp_stdio, "_EXPLICIT_HARNESS_PORT", False)
        monkeypatch.setattr(mcp_stdio, "HOST", "127.0.0.1")
        monkeypatch.setattr(mcp_stdio, "PORT", _free_loopback_port())
        monkeypatch.setattr(
            mcp_stdio, "TOKEN_PATH", runner.home / ".aither" / "harness_token"
        )
        monkeypatch.setattr(mcp_stdio, "_SCOPED_DISABLED", True)
        res_h = mcp_stdio._req("GET", "/sessions")
        assert res_h.get("ok") is True
        assert res_h.get("namespace") == "harness"

        hub_h = mcp_stdio._aw_hub_health({})
        assert hub_h.get("transport") == "uds"
        assert hub_h.get("service") == "aitherd-user"

        # 4. Unsafe 0666 socket is refused by daemon_endpoint, awconnect_setup, and mcp_stdio.
        os.chmod(runner.sock_path, 0o666)
        with pytest.raises(PermissionError, match="unsafe_mode"):
            daemon_endpoint.resolve_user_socket()
        bad_st, bad_msg = awconnect_setup._pair_daemon_request("/agent/status", "GET")
        assert bad_st == 0 and "unsafe" in str(bad_msg)
        bad_mcp = mcp_stdio._req("GET", "/sessions")
        assert "unsafe" in str(bad_mcp.get("error", ""))
        os.chmod(runner.sock_path, 0o600)

        # 5. When user.sock is absent, awconnect_setup and mcp_stdio fall back to loopback HTTP.
        monkeypatch.setenv("AITHERD_USER_SOCK", str(base / "missing.sock"))
        ping_tcp = awconnect_setup.handle_native_host_message({"op": "ping"})
        assert ping_tcp["transport"] == "tcp"
        assert ping_tcp["user_sock"] == ""

        hits: list[str] = []

        class _Stub(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def do_GET(self) -> None:
                hits.append(self.path)
                raw = json.dumps({"ok": True, "via": "tcp-fallback"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        stub = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
        stub_port = int(stub.server_address[1])
        t = threading.Thread(target=stub.serve_forever, daemon=True)
        t.start()
        try:
            monkeypatch.setenv("AWNIX_USER_PORT", str(stub_port))
            monkeypatch.setattr(mcp_stdio, "PORT", stub_port)
            st_fb, pl_fb = awconnect_setup._pair_daemon_request("/agent/status", "GET")
            assert st_fb == 200 and pl_fb["via"] == "tcp-fallback"
            res_fb = mcp_stdio._req("GET", "/sessions")
            assert res_fb.get("via") == "tcp-fallback"
            assert "/agent/status" in hits and "/harness/sessions" in hits
        finally:
            stub.shutdown()
            stub.server_close()
            t.join(timeout=3.0)
    finally:
        runner.stop()
        td.cleanup()


def test_rc_and_user_rc_honor_awnix_user_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AITHER_HARNESS_URL", raising=False)
    monkeypatch.delenv("AITHER_HARNESS_PORT", raising=False)
    monkeypatch.delenv("AWNIX_HARNESS_PORT", raising=False)
    monkeypatch.setenv("AWNIX_USER_PORT", "10001")
    assert rc.default_harness_url() == "http://127.0.0.1:10001/harness"

    mgr = UserRCManager(home=tmp_path, env={"AWNIX_USER_PORT": "10003"})
    assert mgr.harness_url == "http://127.0.0.1:10003/harness"
    mgr_default = UserRCManager(home=tmp_path, env={})
    assert mgr_default.harness_url == "http://127.0.0.1:10001/harness"
    mgr_legacy = UserRCManager(home=tmp_path, env={"AWNIX_HARNESS_PORT": "10002"})
    assert mgr_legacy.harness_url == "http://127.0.0.1:10002"


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required")
def test_regression_https_refusal_ipv6_host_bracketing_and_parent_dir_validation() -> None:
    td, base = _short_sock_dir()
    tcp_port = _free_loopback_port()
    runner = _RunningUserDaemon(base, compat_ports=(tcp_port,))
    try:
        runner.start()
        missing = base / "missing.sock"

        # 1. https:// loopback fallback URL fails closed (never dials plaintext HTTP).
        for https_url in ("https://127.0.0.1:9443", "https://[::1]:9443"):
            with pytest.raises(PermissionError, match="https://"):
                user_client.UserDaemonClient(
                    socket_path=missing, fallback_url=https_url
                ).health()

        # 2. IPv6 Host header bracketing matches user.is_loopback_host() and works live on ::1.
        assert user_client._format_host_port("::1", 10001) == "[::1]:10001"
        assert user_mod.is_loopback_host("[::1]:10001") is True
        assert user_mod.is_loopback_host("::1:10001") is False

        v6_sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        v6_port = 0
        try:
            v6_sock.bind(("::1", 0))
            v6_port = int(v6_sock.getsockname()[1])
        except OSError:
            v6_port = 0
        finally:
            v6_sock.close()

        if v6_port:
            td6, base6 = _short_sock_dir()
            runner6 = _RunningUserDaemon(base6, compat_ports=(v6_port,), bind_host="::1")
            try:
                runner6.start()
                resp6 = user_client.UserDaemonClient(
                    socket_path=base6 / "absent.sock",
                    fallback_url=f"http://[::1]:{v6_port}",
                ).request(
                    "GET",
                    "/context/state",
                    headers={"X-Aither-Local-Token": "tok-agent-p3"},
                )
                assert resp6.status == 200, resp6.text
                assert resp6.transport == "tcp"
                assert resp6.target == f"http://[::1]:{v6_port}"
            finally:
                runner6.stop()
                td6.cleanup()

        # 3. Parent directory lstat rejects symlink and group/world-writable parents.
        sym_parent = base / "sym-parent"
        sym_parent.symlink_to(runner.sock_path.parent)
        ok_sp, reason_sp = user_client.validate_user_sock(sym_parent / "user.sock")
        assert ok_sp is False and reason_sp == "unsafe_parent:symlink_refused"
        with pytest.raises(PermissionError, match="unsafe_parent:symlink_refused"):
            user_client.UserDaemonClient(
                socket_path=sym_parent / "user.sock", fallback_port=tcp_port
            ).health()

        orig_pmode = stat.S_IMODE(os.lstat(runner.sock_path.parent).st_mode)
        os.chmod(runner.sock_path.parent, 0o777)
        try:
            ok_wm, reason_wm = user_client.validate_user_sock(runner.sock_path)
            assert ok_wm is False and reason_wm.startswith("unsafe_parent:mode:")
            with pytest.raises(PermissionError, match="unsafe_parent:mode"):
                user_client.UserDaemonClient(
                    socket_path=runner.sock_path, fallback_port=tcp_port
                ).health()
        finally:
            os.chmod(runner.sock_path.parent, orig_pmode)
    finally:
        runner.stop()
        td.cleanup()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required")
def test_regression_tcp_fallback_against_real_user_daemon_and_pair_404_fallthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove TCP fallback hits /harness/* on real UserSessionDaemon (not 404)
    and /local/extension-pair/* falls through when unmounted on user.sock."""
    td, base = _short_sock_dir()
    user_port = _free_loopback_port()
    runner = _RunningUserDaemon(base, compat_ports=(user_port,))
    try:
        runner.start()
        missing_sock = base / "absent-user.sock"

        # 1. mcp_stdio._req TCP fallback against REAL UserSessionDaemon on AWNIX_USER_PORT.
        monkeypatch.setenv("AITHERD_USER_SOCK", str(missing_sock))
        monkeypatch.setenv("AWNIX_USER_PORT", str(user_port))
        monkeypatch.delenv("AITHER_HARNESS_URL", raising=False)
        monkeypatch.delenv("AITHER_HARNESS_PORT", raising=False)
        monkeypatch.setattr(mcp_stdio, "_EXPLICIT_HARNESS_PORT", False)
        monkeypatch.setattr(mcp_stdio, "HOST", "127.0.0.1")
        monkeypatch.setattr(mcp_stdio, "PORT", user_port)
        monkeypatch.setattr(
            mcp_stdio, "TOKEN_PATH", runner.home / ".aither" / "harness_token"
        )
        monkeypatch.setattr(mcp_stdio, "_SCOPED_DISABLED", True)

        res = mcp_stdio._req("GET", "/sessions")
        assert res.get("ok") is True, res
        assert res.get("namespace") == "harness"

        # 2. rc.default_harness_url + rc.probe_harness succeed live against UserSessionDaemon.
        harness_base = rc.default_harness_url()
        assert harness_base == f"http://127.0.0.1:{user_port}/harness"
        ready, detail = rc.probe_harness(harness_base, token="tok-harness-p3")
        assert ready is True, detail

        # 3. awconnect_setup._pair_daemon_request falls through to legacy agent on user.sock 404.
        class _LegacyPairAgent(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/local/extension-pair/pending":
                    raw = json.dumps({"pending": [{"code": "ABCD-1234"}]}).encode("utf-8")
                    self.send_response(200)
                else:
                    raw = b'{"detail":"not found"}'
                    self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        legacy = ThreadingHTTPServer(("127.0.0.1", 0), _LegacyPairAgent)
        legacy_port = int(legacy.server_address[1])
        lt = threading.Thread(target=legacy.serve_forever, daemon=True)
        lt.start()
        try:
            monkeypatch.setenv("AITHERD_USER_SOCK", str(runner.sock_path))
            monkeypatch.setenv("AWNIX_USER_PORT", str(legacy_port))
            monkeypatch.delenv("ADK_DAEMON_URL", raising=False)
            monkeypatch.setattr(daemon_endpoint, "ENDPOINT_FILE", base / "no-daemon.json")
            monkeypatch.setattr(
                local_auth, "token_path", lambda: runner.home / ".aither" / "daemon-token"
            )
            st, pl = awconnect_setup._pair_daemon_request("/local/extension-pair/pending", "GET")
            assert st == 200, (st, pl)
            assert pl == {"pending": [{"code": "ABCD-1234"}]}
        finally:
            legacy.shutdown()
            legacy.server_close()
            lt.join(timeout=3.0)
    finally:
        runner.stop()
        td.cleanup()
