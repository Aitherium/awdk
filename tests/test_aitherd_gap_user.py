"""Gap-Closure Track G-B tests for ``aitherd user`` (real dispatch, 2-UID isolation, Py3.12 fix).

Covers:
  - ``G-P1-8``: Concurrent 2-UID session isolation (distinct ``user.sock``, ports, tokens,
    zero cross-UID token acceptance, isolated context/harness state, ``SO_PEERCRED`` guard).
  - ``G-P1-1``: Real runtime dispatch in ``user.py`` (ASGI + loopback proxy + in-process
    agent/harness runtimes, real ``adk.a2a.A2AServer`` card/JSON-RPC/task persistence,
    and ``/desktop-ux/*`` live loopback shell-contract bridge) and ``user_ui.py``
    (real static asset serving, traversal/symlink ``403`` containment, loopback proxy
    preserving ``; Secure`` cookies).
  - ``G-P0-12``: Bounded shutdown with idle client sockets (Python 3.12 ``wait_closed``
    deadlock regression) and ``awdk/server.json`` MCP Registry PyPI identifier ``awdk``.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.server
import json
import os
import socket
import stat
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from adk.aitherd.client import UserDaemonClient
from adk.aitherd.user import (
    DomainCredentials,
    HttpRequest,
    UserSessionDaemon,
)
from adk.aitherd.user_ui import UserUIRouter

# ── Helpers (sync disk setup & raw HTTP over UDS/TCP) ────────────────────────


async def _raw_uds_http(
    sock_path: Path,
    method: str,
    path: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    body: bytes = b"",
) -> Tuple[int, Dict[str, str], List[Tuple[str, str]], bytes]:
    reader, writer = await asyncio.open_unix_connection(str(sock_path))
    try:
        return await _exchange_http(reader, writer, method, path, headers=headers, body=body)
    finally:
        with suppress(OSError):
            writer.close()
            await asyncio.wait_for(writer.wait_closed(), timeout=0.5)


async def _raw_tcp_http(
    port: int,
    method: str,
    path: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    body: bytes = b"",
) -> Tuple[int, Dict[str, str], List[Tuple[str, str]], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        return await _exchange_http(reader, writer, method, path, headers=headers, body=body)
    finally:
        with suppress(OSError):
            writer.close()
            await asyncio.wait_for(writer.wait_closed(), timeout=0.5)


async def _exchange_http(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    method: str,
    path: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    body: bytes = b"",
) -> Tuple[int, Dict[str, str], List[Tuple[str, str]], bytes]:
    hdrs = {"Host": "127.0.0.1"}
    if headers:
        hdrs.update(headers)
    if body and "Content-Length" not in hdrs:
        hdrs["Content-Length"] = str(len(body))
    lines = [f"{method} {path} HTTP/1.1"]
    for k, v in hdrs.items():
        lines.append(f"{k}: {v}")
    raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body
    writer.write(raw_req)
    await writer.drain()

    status_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
    parts = status_line.decode("latin-1").strip().split(" ", 2)
    status = int(parts[1])
    resp_hdrs: Dict[str, str] = {}
    raw_hdr_pairs: List[Tuple[str, str]] = []
    while True:
        line = await asyncio.wait_for(reader.readline(), timeout=5.0)
        if line in (b"\r\n", b"\n", b""):
            break
        decoded = line.decode("latin-1").strip()
        if ":" in decoded:
            k, v = decoded.split(":", 1)
            raw_hdr_pairs.append((k.strip(), v.strip()))
            resp_hdrs[k.strip().lower()] = v.strip()
    clen = int(resp_hdrs.get("content-length") or "0")
    resp_body = await asyncio.wait_for(reader.readexactly(clen), timeout=5.0) if clen else b""
    return status, resp_hdrs, raw_hdr_pairs, resp_body


def _alloc_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_loopback_http_server(
    handler_cls: type[http.server.BaseHTTPRequestHandler],
) -> Tuple[http.server.ThreadingHTTPServer, int, threading.Thread]:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port, t


def _write_text_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _create_ui_fixtures(tmp_path: Path) -> Dict[str, Path]:
    outside = tmp_path / "outside-secret.txt"
    _write_text_file(outside, "TOP_SECRET_VALUE")

    console_dir = tmp_path / "console_dist"
    _write_text_file(console_dir / "index.html", "<html><body>REAL_CONSOLE_UI</body></html>")
    _write_text_file(console_dir / "assets" / "app.js", "console.log('real-console');")
    (console_dir / "leak.txt").symlink_to(outside)

    strata_dir = tmp_path / "strata_dist"
    _write_text_file(strata_dir / "index.html", "<html><body>REAL_STRATA_UI</body></html>")

    mission_dir = tmp_path / "mission_dist"
    _write_text_file(mission_dir / "index.html", "<html><body>REAL_MISSION_UI</body></html>")
    _write_text_file(mission_dir / "assets" / "style.css", "body { color: #fff; }")

    return {
        "outside": outside,
        "console": console_dir,
        "strata": strata_dir,
        "mission": mission_dir,
    }


def _make_ed25519_signer(tmp_path: Path) -> Tuple[Any, Path, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    pub_hex = pub_raw.hex()
    trust_file = tmp_path / "trusted_peers.json"
    _write_text_file(trust_file, json.dumps({"peers": {pub_hex: "peer-gap-test"}}))
    return priv, trust_file, pub_hex


# ── Test 1: G-P1-8 Concurrent 2-UID Session Isolation ────────────────────────


@pytest.mark.asyncio
async def test_two_uid_concurrent_session_isolation(tmp_path: Path) -> None:
    """Two concurrent user daemons (UID 1000 & UID 1001) isolate sockets, ports, tokens, state."""
    # Verify per-UID default port formula produces collision-free ports
    assert (10001 + (1000 % 10000)) != (10001 + (1001 % 10000))

    home_a = tmp_path / "home_1000"
    home_b = tmp_path / "home_1001"
    rt_a = tmp_path / "run_1000"
    rt_b = tmp_path / "run_1001"
    sock_a = rt_a / "aither" / "user.sock"
    sock_b = rt_b / "aither" / "user.sock"

    env_a = {"AITHER_OFFLINE": "1", "XDG_RUNTIME_DIR": str(rt_a), "HOME": str(home_a)}
    env_b = {"AITHER_OFFLINE": "1", "XDG_RUNTIME_DIR": str(rt_b), "HOME": str(home_b)}
    creds_a = DomainCredentials.from_home(home=home_a, env=env_a)
    creds_b = DomainCredentials.from_home(home=home_b, env=env_b)

    free_port_a = _alloc_free_port()
    free_port_b = _alloc_free_port()
    while free_port_b == free_port_a:
        free_port_b = _alloc_free_port()

    daemon_a = UserSessionDaemon(
        socket_path=sock_a,
        compat_ports=(free_port_a,),
        creds=creds_a,
        runtime_dir=rt_a,
        home=home_a,
        env=env_a,
        enable_awrise=False,
        enable_rc=False,
    )
    daemon_b = UserSessionDaemon(
        socket_path=sock_b,
        compat_ports=(free_port_b,),
        creds=creds_b,
        runtime_dir=rt_b,
        home=home_b,
        env=env_b,
        enable_awrise=False,
        enable_rc=False,
    )

    await daemon_a.start()
    await daemon_b.start()
    try:
        port_a = daemon_a.bound_tcp_ports[0]
        port_b = daemon_b.bound_tcp_ports[0]
        assert port_a != port_b
        assert sock_a != sock_b
        assert stat.S_IMODE(sock_a.stat().st_mode) == 0o600
        assert stat.S_IMODE(sock_b.stat().st_mode) == 0o600
        assert stat.S_IMODE(sock_a.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(sock_b.parent.stat().st_mode) == 0o700

        # Distinct per-UID tokens across every domain
        tok_a_agent = creds_a.daemon_token()
        tok_b_agent = creds_b.daemon_token()
        tok_a_harness = creds_a.harness_token()
        tok_b_harness = creds_b.harness_token()
        tok_a_hub = creds_a.hub_token()
        tok_b_hub = creds_b.hub_token()
        all_toks = {
            tok_a_agent,
            tok_b_agent,
            tok_a_harness,
            tok_b_harness,
            tok_a_hub,
            tok_b_hub,
        }
        assert len(all_toks) == 6

        # Zero cross-UID token acceptance across /agent/*, /harness/*, /hub/mcp, /context/*, /ui/*
        for port, wrong_agent, wrong_harness, wrong_hub in (
            (port_a, tok_b_agent, tok_b_harness, tok_b_hub),
            (port_b, tok_a_agent, tok_a_harness, tok_a_hub),
        ):
            st, _, _, _ = await _raw_tcp_http(
                port, "GET", "/agent/status", headers={"X-Aither-Local-Token": wrong_agent}
            )
            assert st == 403
            st, _, _, _ = await _raw_tcp_http(
                port,
                "GET",
                "/harness/sessions",
                headers={"Authorization": f"Bearer {wrong_harness}"},
            )
            assert st == 403
            st, _, _, _ = await _raw_tcp_http(
                port, "GET", "/hub/mcp", headers={"X-Aw-Hub-Token": wrong_hub}
            )
            assert st == 403
            st, _, _, _ = await _raw_tcp_http(
                port, "GET", "/context/snapshot", headers={"X-Aither-Local-Token": wrong_agent}
            )
            assert st == 403
            st, _, _, _ = await _raw_tcp_http(
                port, "GET", "/ui/console/health", headers={"X-Aither-Local-Token": wrong_agent}
            )
            assert st == 403

        # Own-UID tokens succeed & runtime state stays strictly isolated
        st, _, _, _ = await _raw_tcp_http(
            port_a,
            "POST",
            "/context/state",
            headers={"X-Aither-Local-Token": tok_a_agent, "Content-Type": "application/json"},
            body=json.dumps({"workspace": "uid-1000-ws"}).encode("utf-8"),
        )
        assert st == 200
        st, _, _, body_b = await _raw_tcp_http(
            port_b,
            "GET",
            "/context/snapshot",
            headers={"X-Aither-Local-Token": tok_b_agent},
        )
        assert st == 200
        assert json.loads(body_b)["state"].get("workspace") != "uid-1000-ws"

        st, _, _, _ = await _raw_tcp_http(
            port_a,
            "POST",
            "/harness/sessions",
            headers={
                "Authorization": f"Bearer {tok_a_harness}",
                "Content-Type": "application/json",
            },
            body=json.dumps({"id": "sess-uid-1000", "harness": "awsh"}).encode("utf-8"),
        )
        assert st == 200
        st, _, _, body_hb = await _raw_tcp_http(
            port_b,
            "GET",
            "/harness/sessions",
            headers={"Authorization": f"Bearer {tok_b_harness}"},
        )
        assert st == 200
        assert json.loads(body_hb)["sessions"] == []

        # SO_PEERCRED UID isolation check on simulated foreign UID on UDS request
        foreign_uid = os.getuid() + 1
        foreign_req = HttpRequest(
            method="POST",
            path="/desktop-ux/posture",
            query="",
            headers={},
            body=b'{"posture":"zen"}',
            transport="uds",
            peer_uid=foreign_uid,
            peer_pid=99999,
        )
        resp_ux = await daemon_a.handle_request(foreign_req)
        assert resp_ux.status == 403

        # Concurrent Unix-first clients talk cleanly to their own per-UID sockets
        client_a = UserDaemonClient(socket_path=sock_a, fallback_port=port_a, env=env_a)
        client_b = UserDaemonClient(socket_path=sock_b, fallback_port=port_b, env=env_b)
        ra, rb = await asyncio.gather(
            asyncio.to_thread(client_a.request, "GET", "/health"),
            asyncio.to_thread(client_b.request, "GET", "/health"),
        )
        assert ra.status == 200 and ra.transport == "uds"
        assert rb.status == 200 and rb.transport == "uds"
        assert json.loads(ra.body)["socket"] == str(sock_a)
        assert json.loads(rb.body)["socket"] == str(sock_b)
    finally:
        await daemon_a.stop()
        await daemon_b.stop()


# ── Test 2: G-P1-1 Real Agent Dispatch (ASGI + Loopback Proxy + In-Process) ──


@pytest.mark.asyncio
async def test_real_agent_dispatch_asgi_loopback_proxy_and_inprocess(tmp_path: Path) -> None:
    """``_handle_agent`` dispatches via ASGI app, loopback backend proxy, or in-process runtime."""
    # (a) Pure ASGI 3.0 app dispatch
    seen_asgi: List[Tuple[str, str, bytes]] = []

    async def _asgi_app(scope: Dict[str, Any], receive: Any, send: Any) -> None:
        assert scope["type"] == "http"
        msg = await receive()
        seen_asgi.append((scope["method"], scope["path"], msg.get("body", b"")))
        payload = json.dumps({"asgi": True, "path": scope["path"], "method": scope["method"]})
        raw = payload.encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"x-dispatch-source", b"asgi"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": raw, "more_body": False})

    home_asgi = tmp_path / "home_asgi"
    rt_asgi = tmp_path / "rt_asgi"
    env_asgi = {"AITHER_OFFLINE": "1"}
    creds_asgi = DomainCredentials.from_home(home=home_asgi, env=env_asgi)
    daemon_asgi = UserSessionDaemon(
        socket_path=rt_asgi / "aither" / "user.sock",
        creds=creds_asgi,
        runtime_dir=rt_asgi,
        home=home_asgi,
        env=env_asgi,
        agent_app=_asgi_app,
        enable_awrise=False,
        enable_rc=False,
    )
    await daemon_asgi.start()
    try:
        tok = creds_asgi.daemon_token()
        st, hdrs, _, body = await _raw_uds_http(
            daemon_asgi.socket_path,
            "POST",
            "/chat",
            headers={"X-Aither-Local-Token": tok, "Content-Type": "application/json"},
            body=b'{"prompt":"hi"}',
        )
        assert st == 200
        assert hdrs.get("x-dispatch-source") == "asgi"
        assert json.loads(body) == {"asgi": True, "path": "/chat", "method": "POST"}
        assert seen_asgi == [("POST", "/chat", b'{"prompt":"hi"}')]
    finally:
        await daemon_asgi.stop()

    # (b) Live loopback AWNIX_AGENT_BACKEND proxy + SSRF refusal
    backend_hits: List[Tuple[str, str]] = []

    class _AgentBackendHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            backend_hits.append(("GET", self.path))
            data = json.dumps({"proxied": True, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    srv, bport, _ = _start_loopback_http_server(_AgentBackendHandler)
    try:
        # Non-loopback AWNIX_AGENT_BACKEND must be rejected fail-closed
        with pytest.raises(ValueError, match="loopback"):
            UserSessionDaemon(
                socket_path=tmp_path / "rt_bad" / "aither" / "user.sock",
                home=tmp_path / "home_bad",
                runtime_dir=tmp_path / "rt_bad",
                env={"AITHER_OFFLINE": "1", "AWNIX_AGENT_BACKEND": "https://evil.example.com"},
            )

        home_p = tmp_path / "home_proxy"
        rt_p = tmp_path / "rt_proxy"
        env_p = {"AITHER_OFFLINE": "1", "AWNIX_AGENT_BACKEND": f"http://127.0.0.1:{bport}"}
        creds_p = DomainCredentials.from_home(home=home_p, env=env_p)
        daemon_p = UserSessionDaemon(
            socket_path=rt_p / "aither" / "user.sock",
            creds=creds_p,
            runtime_dir=rt_p,
            home=home_p,
            env=env_p,
            enable_awrise=False,
            enable_rc=False,
        )
        await daemon_p.start()
        try:
            st, _, _, body = await _raw_uds_http(
                daemon_p.socket_path,
                "GET",
                "/identity/whoami",
                headers={"X-Aither-Local-Token": creds_p.daemon_token()},
            )
            assert st == 200
            assert json.loads(body) == {"proxied": True, "path": "/identity/whoami"}
            assert ("GET", "/identity/whoami") in backend_hits
        finally:
            await daemon_p.stop()
    finally:
        srv.shutdown()
        srv.server_close()

    # (c) In-process fallback runtime (real /identity/whoami, /chat, /cli, and 404 on unknown)
    home_loc = tmp_path / "home_local"
    rt_loc = tmp_path / "rt_local"
    _write_text_file(
        home_loc / ".aither" / "auth.json",
        json.dumps({"username": "alice", "email": "alice@example.org", "access_token": "tok-x"}),
    )
    env_loc = {"AITHER_OFFLINE": "1"}
    creds_loc = DomainCredentials.from_home(home=home_loc, env=env_loc)
    daemon_loc = UserSessionDaemon(
        socket_path=rt_loc / "aither" / "user.sock",
        creds=creds_loc,
        runtime_dir=rt_loc,
        home=home_loc,
        env=env_loc,
        enable_awrise=False,
        enable_rc=False,
    )
    await daemon_loc.start()
    try:
        tok = creds_loc.daemon_token()
        st, _, _, body = await _raw_uds_http(
            daemon_loc.socket_path,
            "GET",
            "/identity/whoami",
            headers={"X-Aither-Local-Token": tok},
        )
        assert st == 200
        who = json.loads(body)
        assert who["authenticated"] is True
        assert who["username"] == "alice"
        assert "access_token" not in who

        st, _, _, body = await _raw_uds_http(
            daemon_loc.socket_path,
            "POST",
            "/chat",
            headers={"X-Aither-Local-Token": tok, "Content-Type": "application/json"},
            body=json.dumps({"prompt": "ping"}).encode("utf-8"),
        )
        assert st == 200
        assert json.loads(body)["mode"] == "inprocess"
        assert any(
            e["type"] == "agent.chat"
            for e in daemon_loc.context_bus.snapshot()["recent_events"]
        )

        # Unknown /agent/* route must return 404 (echo stub permanently removed)
        st, _, _, body = await _raw_uds_http(
            daemon_loc.socket_path,
            "GET",
            "/agent/does-not-exist",
            headers={"X-Aither-Local-Token": tok},
        )
        assert st == 404
        assert json.loads(body)["error"] == "agent_route_not_found"
    finally:
        await daemon_loc.stop()


# ── Test 3: G-P1-1 Real Harness Dispatch (In-Process + Scoped Auth + Proxy) ──


@pytest.mark.asyncio
async def test_real_harness_dispatch_inprocess_scoped_auth_and_proxy(tmp_path: Path) -> None:
    """``_handle_harness`` manages real sessions/input/decisions and preserves scoped auth."""
    home = tmp_path / "home_h"
    rt = tmp_path / "rt_h"
    env = {"AITHER_OFFLINE": "1"}
    creds = DomainCredentials.from_home(home=home, env=env)
    creds.ensure_all_tokens()
    scoped_tok = "awconnect-scoped-test-token-12345"
    scoped_hash = hashlib.sha256(scoped_tok.encode("utf-8")).hexdigest()
    _write_text_file(
        creds.harness_principals_path,
        json.dumps(
            {
                scoped_hash: {
                    "label": "awconnect",
                    "principal": "awconnect:mobile-companion",
                    "paths": ["GET /sessions", "POST /sessions/s-42/input"],
                }
            }
        ),
    )

    daemon = UserSessionDaemon(
        socket_path=rt / "aither" / "user.sock",
        creds=creds,
        runtime_dir=rt,
        home=home,
        env=env,
        enable_awrise=False,
        enable_rc=False,
    )
    await daemon.start()
    try:
        owner_tok = creds.harness_token()
        # Owner creates session
        st, _, _, body = await _raw_uds_http(
            daemon.socket_path,
            "POST",
            "/harness/sessions",
            headers={"Authorization": f"Bearer {owner_tok}", "Content-Type": "application/json"},
            body=json.dumps({"id": "s-42", "harness": "claude"}).encode("utf-8"),
        )
        assert st == 200
        assert json.loads(body)["session"]["id"] == "s-42"

        # Scoped awconnect token can list sessions & send input, NOT create sessions or /rc/off
        st, _, _, body = await _raw_uds_http(
            daemon.socket_path,
            "GET",
            "/harness/sessions",
            headers={"Authorization": f"Bearer {scoped_tok}"},
        )
        assert st == 200
        doc = json.loads(body)
        assert doc["scoped"] is True
        assert [s["id"] for s in doc["sessions"]] == ["s-42"]

        st, _, _, body = await _raw_uds_http(
            daemon.socket_path,
            "POST",
            "/harness/sessions/s-42/input",
            headers={"Authorization": f"Bearer {scoped_tok}", "Content-Type": "application/json"},
            body=json.dumps({"text": "run tests"}).encode("utf-8"),
        )
        assert st == 200
        assert json.loads(body)["delivered"] is True
        assert any(
            e["type"] == "harness.session_input"
            for e in daemon.context_bus.snapshot()["recent_events"]
        )

        st, _, _, _ = await _raw_uds_http(
            daemon.socket_path,
            "POST",
            "/harness/sessions",
            headers={"Authorization": f"Bearer {scoped_tok}", "Content-Type": "application/json"},
            body=json.dumps({"id": "forbidden"}).encode("utf-8"),
        )
        assert st == 403

        # Owner records & lists decisions
        st, _, _, body = await _raw_uds_http(
            daemon.socket_path,
            "POST",
            "/harness/decisions",
            headers={"Authorization": f"Bearer {owner_tok}", "Content-Type": "application/json"},
            body=json.dumps({"title": "Approve deploy"}).encode("utf-8"),
        )
        assert st == 200
        st, _, _, body = await _raw_uds_http(
            daemon.socket_path,
            "GET",
            "/harness/decisions",
            headers={"Authorization": f"Bearer {owner_tok}"},
        )
        assert st == 200
        assert len(json.loads(body)["decisions"]) == 1

        # Unknown /harness/* route returns 404 (echo stub removed)
        st, _, _, body = await _raw_uds_http(
            daemon.socket_path,
            "GET",
            "/harness/nonexistent-endpoint",
            headers={"Authorization": f"Bearer {owner_tok}"},
        )
        assert st == 404
        assert json.loads(body)["error"] == "harness_route_not_found"
    finally:
        await daemon.stop()


# ── Test 4: G-P1-1 Real adk.a2a.A2AServer Dispatch & Task Persistence ────────


@pytest.mark.asyncio
async def test_real_a2a_server_dispatch_card_rpc_and_task_persistence(tmp_path: Path) -> None:
    """``_handle_a2a`` dispatches signed JSON-RPC to real ``adk.a2a.A2AServer`` with task store."""

    class _FakeAgentResponse:
        def __init__(self, content: str) -> None:
            self.content = content
            self.artifacts: List[Dict[str, Any]] = []

    class _FakeAgent:
        name = "gap-a2a-agent"

        def __init__(self) -> None:
            self.received: List[str] = []

        async def chat(
            self, text: str, history: Any = None, **kwargs: Any
        ) -> _FakeAgentResponse:
            self.received.append(text)
            return _FakeAgentResponse(f"echo:{text}")

    priv, _trust_file, pub_hex = _make_ed25519_signer(tmp_path)
    home = tmp_path / "home_a2a"
    rt = tmp_path / "rt_a2a"
    env = {
        "AITHER_OFFLINE": "1",
        "AITHER_A2A_REQUIRE_TRUST": "true",
        "AITHER_A2A_TRUSTED_KEYS": pub_hex,
    }
    creds = DomainCredentials.from_home(home=home, env=env)
    fake_agent = _FakeAgent()
    daemon = UserSessionDaemon(
        socket_path=rt / "aither" / "user.sock",
        creds=creds,
        runtime_dir=rt,
        home=home,
        env=env,
        a2a_agent=fake_agent,
        enable_awrise=False,
        enable_rc=False,
    )
    await daemon.start()
    try:
        def _signed_headers(raw_body: bytes) -> Dict[str, str]:
            return {
                "Content-Type": "application/json",
                "X-Signature": priv.sign(raw_body).hex(),
                "X-Public-Key": pub_hex,
                "X-Node-Id": "peer-gap-test",
            }

        # 1. Public discovery card at /.well-known/agent.json
        st, _, _, body = await _raw_uds_http(daemon.socket_path, "GET", "/.well-known/agent.json")
        assert st == 200
        card = json.loads(body)
        assert card["protocolVersion"] == "0.3.0"
        assert card["preferredTransport"] == "JSONRPC"

        # 2. Unsigned /a2a/rpc is refused 403
        st, _, _, _ = await _raw_uds_http(
            daemon.socket_path,
            "POST",
            "/a2a/rpc",
            headers={"Content-Type": "application/json"},
            body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
        )
        assert st == 403

        # 3. Signed message/send executes real A2AServer + persists task
        now_ts = int(time.time())
        rpc_body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "ts": now_ts,
                "nonce": "nonce-msg-send-1",
                "method": "message/send",
                "params": {
                    "message": {
                        "role": "user",
                        "parts": [{"kind": "text", "text": "hello-mesh"}],
                    }
                },
            }
        ).encode("utf-8")
        st, _, _, body = await _raw_uds_http(
            daemon.socket_path,
            "POST",
            "/a2a/rpc",
            headers=_signed_headers(rpc_body),
            body=rpc_body,
        )
        assert st == 200
        rpc_res = json.loads(body)
        assert rpc_res["verified"] is True
        assert rpc_res["result"]["status"]["state"] == "completed"
        assert fake_agent.received == ["hello-mesh"]
        task_id = rpc_res["result"]["id"]
        assert (home / ".aither" / "a2a-tasks.jsonl").is_file()

        # 4. Replay of the exact same nonce is refused 403
        st_rep, _, _, _ = await _raw_uds_http(
            daemon.socket_path,
            "POST",
            "/a2a/rpc",
            headers=_signed_headers(rpc_body),
            body=rpc_body,
        )
        assert st_rep == 403

        # 5. Signed tasks/get retrieves the persisted task
        get_body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "ts": now_ts,
                "nonce": "nonce-tasks-get-2",
                "method": "tasks/get",
                "params": {"id": task_id},
            }
        ).encode("utf-8")
        st, _, _, body = await _raw_uds_http(
            daemon.socket_path,
            "POST",
            "/a2a/rpc",
            headers=_signed_headers(get_body),
            body=get_body,
        )
        assert st == 200
        assert json.loads(body)["result"]["task"]["id"] == task_id

        # 6. Signed agent/card returns real A2A card over JSON-RPC
        card_body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "ts": now_ts,
                "nonce": "nonce-agent-card-3",
                "method": "agent/card",
            }
        ).encode("utf-8")
        st, _, _, body = await _raw_uds_http(
            daemon.socket_path,
            "POST",
            "/a2a/rpc",
            headers=_signed_headers(card_body),
            body=card_body,
        )
        assert st == 200
        assert json.loads(body)["result"]["protocolVersion"] == "0.3.0"

        # 7. Signed unknown method returns real JSON-RPC -32601 (no stub echo!)
        unk_body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "ts": now_ts,
                "nonce": "nonce-unknown-4",
                "method": "no/such/method",
            }
        ).encode("utf-8")
        st, _, _, body = await _raw_uds_http(
            daemon.socket_path,
            "POST",
            "/a2a/rpc",
            headers=_signed_headers(unk_body),
            body=unk_body,
        )
        assert st == 200
        assert json.loads(body)["error"]["code"] == -32601
    finally:
        await daemon.stop()


# ── Test 5: G-P1-1 Real /desktop-ux/* Shell-Contract Bridge Dispatch ─────────


@pytest.mark.asyncio
async def test_real_desktop_ux_shell_contract_bridge_dispatch(tmp_path: Path) -> None:
    """``/desktop-ux/*`` posts to loopback shell-contract bridge and updates context bus."""
    received_cmds: List[Dict[str, Any]] = []

    class _BridgeHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            clen = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(clen) if clen else b"{}"
            received_cmds.append(json.loads(raw.decode("utf-8")))
            resp = json.dumps({"ok": True, "bridge": "shell-contract"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    srv, bport, _ = _start_loopback_http_server(_BridgeHandler)
    try:
        # Non-loopback AWNIX_SHELL_CONTRACT_URL must be refused fail-closed
        with pytest.raises(ValueError, match="loopback"):
            UserSessionDaemon(
                socket_path=tmp_path / "rt_badux" / "aither" / "user.sock",
                home=tmp_path / "home_badux",
                runtime_dir=tmp_path / "rt_badux",
                env={
                    "AITHER_OFFLINE": "1",
                    "AWNIX_SHELL_CONTRACT_URL": "http://169.254.169.254/cmd",
                },
            )

        home = tmp_path / "home_ux"
        rt = tmp_path / "rt_ux"
        env = {
            "AITHER_OFFLINE": "1",
            "AWNIX_SHELL_CONTRACT_URL": f"http://127.0.0.1:{bport}/cmd",
        }
        creds = DomainCredentials.from_home(home=home, env=env)
        daemon = UserSessionDaemon(
            socket_path=rt / "aither" / "user.sock",
            compat_ports=(_alloc_free_port(),),
            creds=creds,
            runtime_dir=rt,
            home=home,
            env=env,
            enable_awrise=False,
            enable_rc=False,
        )
        await daemon.start()
        try:
            # UDS call dispatches to live loopback bridge + updates context_bus posture
            st, _, _, body = await _raw_uds_http(
                daemon.socket_path,
                "POST",
                "/desktop-ux/posture",
                headers={"Content-Type": "application/json"},
                body=json.dumps({"posture": "zen"}).encode("utf-8"),
            )
            assert st == 200
            doc = json.loads(body)
            assert doc["ok"] is True
            assert doc["dispatched"] is True
            assert doc["bridge_status"] == 200
            assert doc["bridge_response"] == {"ok": True, "bridge": "shell-contract"}
            assert received_cmds == [
                {
                    "action": "posture",
                    "cmd": "posture",
                    "source": "aitherd-user",
                    "payload": {"posture": "zen"},
                }
            ]
            assert daemon.context_bus.snapshot()["state"]["posture"] == "zen"

            # TCP loopback call to /desktop-ux/* remains unconditionally refused 403
            st_tcp, _, _, _ = await _raw_tcp_http(
                daemon.bound_tcp_ports[0],
                "POST",
                "/desktop-ux/posture",
                headers={
                    "X-Aither-Local-Token": creds.daemon_token(),
                    "Content-Type": "application/json",
                },
                body=json.dumps({"posture": "zen"}).encode("utf-8"),
            )
            assert st_tcp == 403
        finally:
            await daemon.stop()
    finally:
        srv.shutdown()
        srv.server_close()


# ── Test 6: G-P1-1 Real UserUIRouter Static Asset Serving & Containment ──────


@pytest.mark.asyncio
async def test_real_user_ui_static_asset_serving_traversal_guard_and_proxy(tmp_path: Path) -> None:
    """``UserUIRouter`` serves real static assets, blocks traversal/symlinks, proxies Secure."""
    fixtures = _create_ui_fixtures(tmp_path)

    class _MissionProxyHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            data = json.dumps({"proxied_mission": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header(
                "Set-Cookie", "awnix_mission=tok123; Path=/; HttpOnly; Secure; SameSite=Lax"
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    srv, mport, _ = _start_loopback_http_server(_MissionProxyHandler)
    try:
        # Non-loopback strata/mission backend refused fail-closed
        with pytest.raises(ValueError, match="loopback"):
            UserUIRouter(home=tmp_path, strata_backend="https://evil.example.com")

        router = UserUIRouter(
            home=tmp_path,
            console_ui_dir=fixtures["console"],
            strata_ui_dir=fixtures["strata"],
            mission_ui_dir=fixtures["mission"],
            mission_backend=f"http://127.0.0.1:{mport}",
        )

        # Real static HTML / JS / CSS serving
        st, body, ctype, _ = await router.handle(
            method="GET", path="/ui/console/", query="", headers={}, body=b""
        )
        assert st == 200 and ctype == "text/html; charset=utf-8"
        assert b"REAL_CONSOLE_UI" in body

        st, body, ctype, _ = await router.handle(
            method="GET", path="/ui/console/assets/app.js", query="", headers={}, body=b""
        )
        assert st == 200 and ctype == "application/javascript; charset=utf-8"
        assert b"real-console" in body

        st, body, ctype, _ = await router.handle(
            method="GET", path="/ui/strata/", query="", headers={}, body=b""
        )
        assert st == 200 and b"REAL_STRATA_UI" in body

        st, body, ctype, _ = await router.handle(
            method="GET", path="/ui/mission/assets/style.css", query="", headers={}, body=b""
        )
        assert st == 200 and ctype == "text/css; charset=utf-8"

        # Symlink escape & path traversal refused 403 (never leaks outside-secret.txt)
        st, body, _, _ = await router.handle(
            method="GET", path="/ui/console/leak.txt", query="", headers={}, body=b""
        )
        assert st == 403 and b"TOP_SECRET_VALUE" not in body

        st, body, _, _ = await router.handle(
            method="GET", path="/ui/console/../outside-secret.txt", query="", headers={}, body=b""
        )
        assert st == 403 and b"TOP_SECRET_VALUE" not in body

        # Mission backend proxy forwards non-static API paths and preserves ; Secure verbatim
        st, body, _, extra = await router.handle(
            method="GET", path="/ui/mission/api/fleet", query="", headers={}, body=b""
        )
        assert st == 200
        assert json.loads(body) == {"proxied_mission": "/api/fleet"}
        cookies = [v for k, v in extra if k == "Set-Cookie"]
        assert any("Secure" in c and "awnix_mission=tok123" in c for c in cookies)
    finally:
        srv.shutdown()
        srv.server_close()


# ── Test 7: G-P0-12 Bounded Shutdown + awdk/server.json Registry Contract ────


@pytest.mark.asyncio
async def test_user_daemon_stop_closes_idle_clients_fast_and_server_json_identifier(
    tmp_path: Path,
) -> None:
    """``daemon.stop()`` finishes in <2s with an open idle client, and server.json uses ``awdk``."""
    home = tmp_path / "home_stop"
    rt = tmp_path / "rt_stop"
    env = {"AITHER_OFFLINE": "1"}
    creds = DomainCredentials.from_home(home=home, env=env)
    daemon = UserSessionDaemon(
        socket_path=rt / "aither" / "user.sock",
        compat_ports=(_alloc_free_port(),),
        creds=creds,
        runtime_dir=rt,
        home=home,
        env=env,
        enable_awrise=False,
        enable_rc=False,
    )
    await daemon.start()
    _idle_r, idle_w = await asyncio.open_connection("127.0.0.1", daemon.bound_tcp_ports[0])
    try:
        # Let server accept the connection and enter _serve_connection
        await asyncio.sleep(0.05)
        t0 = time.monotonic()
        await asyncio.wait_for(daemon.stop(), timeout=2.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, f"daemon.stop() took too long with idle client: {elapsed:.2f}s"
    finally:
        with suppress(OSError):
            idle_w.close()
            await asyncio.wait_for(idle_w.wait_closed(), timeout=0.5)

    # Verify awdk/server.json uses canonical PyPI identifier "awdk" (MCP Registry contract)
    awdk_root = Path(__file__).resolve().parents[1]
    server_json = awdk_root / "server.json"
    doc = json.loads(server_json.read_text(encoding="utf-8"))
    pkgs = doc.get("packages") or []
    pypi_pkgs = [p for p in pkgs if isinstance(p, dict) and p.get("registryType") == "pypi"]
    assert pypi_pkgs, "awdk/server.json must declare a pypi package"
    assert pypi_pkgs[0].get("identifier") == "awdk"
    assert doc.get("name") == "io.github.Aitherium/awdk"


# ── Test 8: Regression — /.well-known/agent.json Host Guard & HTTPS Loopback ─


def _make_loopback_tls_cert(tmp_path: Path) -> Tuple[Path, Path]:
    """Generate a short-lived self-signed 127.0.0.1 TLS cert + key for HTTPS loopback proxy."""
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")), x509.DNSName("localhost")]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "loopback-ca.pem"
    key_path = tmp_path / "loopback-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


@pytest.mark.asyncio
async def test_regression_agent_card_host_guard_and_https_internal_ca_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``/.well-known/agent.json`` refuses non-loopback Host; HTTPS proxy honors SSL_CERT_FILE."""
    import ssl

    cert_path, key_path = _make_loopback_tls_cert(tmp_path)

    class _TlsBackendHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            data = json.dumps({"tls_verified": True, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    tls_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TlsBackendHandler)
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    tls_srv.socket = srv_ctx.wrap_socket(tls_srv.socket, server_side=True)
    tls_port = int(tls_srv.server_address[1])
    t = threading.Thread(target=tls_srv.serve_forever, daemon=True)
    t.start()

    monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
    home = tmp_path / "home_reg"
    rt = tmp_path / "rt_reg"
    env = {
        "AITHER_OFFLINE": "1",
        "AWNIX_AGENT_BACKEND": f"https://127.0.0.1:{tls_port}",
    }
    creds = DomainCredentials.from_home(home=home, env=env)
    daemon = UserSessionDaemon(
        socket_path=rt / "aither" / "user.sock",
        compat_ports=(_alloc_free_port(),),
        creds=creds,
        runtime_dir=rt,
        home=home,
        env=env,
        enable_awrise=False,
        enable_rc=False,
    )
    await daemon.start()
    try:
        tport = daemon.bound_tcp_ports[0]
        # 1. DNS-rebinding Host refused 403 over TCP on /.well-known/agent.json
        st_evil, _, _, body_evil = await _raw_tcp_http(
            tport,
            "GET",
            "/.well-known/agent.json",
            headers={"Host": "evil.attacker.com:10001"},
        )
        assert st_evil == 403
        assert json.loads(body_evil)["error"] == "host_forbidden"

        # 2. Non-loopback Host also refused 403 over UDS on /.well-known/agent.json
        st_uds_evil, _, _, _ = await _raw_uds_http(
            daemon.socket_path,
            "GET",
            "/.well-known/agent.json",
            headers={"Host": "evil.attacker.com"},
        )
        assert st_uds_evil == 403

        # 3. Loopback Host succeeds 200 on /.well-known/agent.json
        st_ok, _, _, body_ok = await _raw_tcp_http(
            tport,
            "GET",
            "/.well-known/agent.json",
            headers={"Host": f"127.0.0.1:{tport}"},
        )
        assert st_ok == 200
        assert json.loads(body_ok)["protocolVersion"] == "0.3.0"

        # 4. HTTPS loopback backend verified via SSL_CERT_FILE internal CA succeeds 200
        st_tls, _, _, body_tls = await _raw_uds_http(
            daemon.socket_path,
            "GET",
            "/agent/status",
            headers={"X-Aither-Local-Token": creds.daemon_token()},
        )
        assert st_tls == 200
        assert json.loads(body_tls) == {"tls_verified": True, "path": "/status"}
    finally:
        await daemon.stop()
        tls_srv.shutdown()
        tls_srv.server_close()
