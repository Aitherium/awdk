"""Comprehensive unit, ASGI/TestClient, and bidirectional WebSocket tests for Virtual Phone Twin.

Covers:
  - Canonical shared UI (`adk/webui/phone_twin.html`, `adk/webui/index.html`, `load_phone_twin_html`)
  - JS syntax verification (`node --check` on extracted `<script>`)
  - `DeskBridge` / `DeskBridgeClient` `phone_*` helpers + fail-soft offline behavior
  - `python3 -m adk.phone_twin` standalone CLI
  - `adk.harnesses.daemon` (:8362) `/phone-twin`, `/desk/phone/*`, `WS /desk/phone/stream`,
    loopback/bearer/scoped auth, evil-Origin CSRF rejection, CORS/iframe headers, no upstream Origin leak
  - `adk.server` (`adk serve` / console) `/phone-twin`, `/api/phone/*`, `WS /api/phone/stream`
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import socket
import struct
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from adk import desk_bridge as db
from adk import phone_twin as pt

TOKEN = "test-phone-twin-bearer-token"


# ── Fake upstream awdesk HTTP + WebSocket server fixtures ─────────────────────


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _FakeAwdeskHttp:
    """In-process loopback HTTP server imitating awdesk :47931 /phone/* routes."""

    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.snapshot_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01FAKEJPEG\xff\xd9"
        self.has_snapshot = True
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:  # noqa: ARG002
                return

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("content-length") or 0)
                raw_body = self.rfile.read(length) if length > 0 else b""
                parsed_body = None
                if raw_body:
                    try:
                        parsed_body = json.loads(raw_body.decode("utf-8"))
                    except ValueError:
                        parsed_body = raw_body.decode("utf-8", "replace")
                parent.received.append({
                    "method": method,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": parsed_body,
                })
                path_only, _, query_str = self.path.partition("?")
                if path_only == "/phone/status":
                    self._send_json(200, {
                        "ok": True,
                        "status": "unplugged",
                        "headline": "Scan QR with the Aither app",
                        "model": "your phone",
                        "lanAddrs": ["192.168.1.241"],
                        "meshAddr": "",
                        "port": 47938,
                        "meshListening": True,
                        "mirrorState": "stopped",
                        "appsCount": 1,
                        "notificationsCount": 1,
                        "network": {"listening": True, "port": 47938, "lanAddrs": ["192.168.1.241"], "meshAddr": ""},
                    })
                elif path_only == "/phone/qr":
                    refreshed = method == "POST" or "refresh=1" in query_str
                    self._send_json(200, {
                        "ok": True,
                        "code": "freshcode999" if refreshed else "code123456",
                        "expiresAt": 1999999999000,
                        "uri": "aither://pair?v=1&a=192.168.1.241&p=47938&c=code123456",
                        "qrDataUrl": "data:image/svg+xml;base64,PHN2Zy8+",
                        "lanAddrs": ["192.168.1.241"],
                        "port": 47938,
                        "meshListening": True,
                    })
                elif path_only == "/phone/open":
                    self._send_json(200, {"ok": True, "opened": True, "status": "unplugged"})
                elif path_only == "/phone/apps":
                    self._send_json(200, {
                        "ok": True,
                        "apps": [{"pkg": "com.whatsapp", "label": "WhatsApp", "category": "social", "iconB64": ""}],
                        "count": 1,
                    })
                elif path_only == "/phone/app/open":
                    pkg = (parsed_body or {}).get("pkg", "")
                    if not pkg:
                        self._send_json(400, {"ok": False, "error": "valid Android package name required"})
                    else:
                        self._send_json(200, {"ok": True, "pkg": pkg, "launched": True})
                elif path_only == "/phone/notifications":
                    self._send_json(200, {
                        "ok": True,
                        "notifications": [{"key": "n1", "app": "Signal", "title": "Alex", "text": "Hey!", "canReply": True}],
                        "count": 1,
                    })
                elif path_only == "/phone/action":
                    act = (parsed_body or {}).get("action", "")
                    if not act:
                        self._send_json(400, {"ok": False, "error": "missing phone action"})
                    else:
                        self._send_json(200, {"ok": True, "action": act, "echo": parsed_body})
                elif path_only == "/phone/pin-desktop":
                    pkg = (parsed_body or {}).get("pkg", "")
                    if not pkg:
                        self._send_json(400, {"ok": False, "error": "valid Android package name required"})
                    else:
                        self._send_json(200, {
                            "ok": True,
                            "pkg": pkg,
                            "path": f"/home/test/.local/share/applications/aither-phone-{pkg}.desktop",
                        })
                elif path_only == "/phone/snapshot":
                    if "raw=1" in query_str:
                        if not parent.has_snapshot:
                            self._send_json(404, {"ok": False, "error": "no raster snapshot available yet"})
                            return
                        self.send_response(200)
                        self.send_header("Content-Type", "image/jpeg")
                        self.send_header("Content-Length", str(len(parent.snapshot_jpeg)))
                        self.end_headers()
                        self.wfile.write(parent.snapshot_jpeg)
                    else:
                        self._send_json(200, {
                            "ok": True,
                            "available": parent.has_snapshot,
                            "width": 1080,
                            "height": 2340,
                            "mime": "image/jpeg",
                        })
                else:
                    self._send_json(404, {"ok": False, "error": f"unknown route {path_only}"})

            def _send_json(self, code: int, doc: dict[str, Any]) -> None:
                raw = json.dumps(doc).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class _FakeAwdeskWs:
    """Real RFC 6455 WebSocket server imitating awdesk /phone/stream."""

    def __init__(self) -> None:
        self.received_from_client: list[Any] = []
        self.seen_origins: list[Any] = []
        self.port = 0
        self.url = ""
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_fut: asyncio.Future[Any] | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        assert self._ready.wait(timeout=5.0), "fake awdesk WS server did not start"

    def _run(self) -> None:
        import websockets

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        stop_ev = asyncio.Event()

        async def _handler(ws: Any) -> None:
            hdrs = getattr(ws, "request", None)
            origin = hdrs.headers.get("Origin") if hdrs is not None else None
            self.seen_origins.append(origin)
            # 1) Initial session JSON state (exact awdesk /phone/stream behavior)
            await ws.send(json.dumps({
                "kind": "session",
                "connected": True,
                "state": "live",
                "width": 1080,
                "height": 2340,
                "model": "Pixel 9 Pro",
            }))
            # 2) Binary 13-byte header + H.264 SPS/IDR NAL payload
            hdr = struct.pack(">BQHH", 0x03, 123456, 1080, 2340)
            nal = b"\x00\x00\x00\x01\x67\x42\xe0\x1f\x00\x00\x00\x01\x65\x88"
            await ws.send(hdr + nal)
            # 3) Echo back any control JSON message sent by client
            try:
                async for msg in ws:
                    self.received_from_client.append(msg)
                    if isinstance(msg, str):
                        parsed = json.loads(msg)
                        await ws.send(json.dumps({"kind": "ack", "echo": parsed}))
            except Exception:  # noqa: BLE001
                pass

        async def _serve() -> None:
            async with websockets.serve(_handler, "127.0.0.1", 0) as srv:
                sock = next(iter(srv.sockets))
                self.port = sock.getsockname()[1]
                self.url = f"http://127.0.0.1:{self.port}"
                self._ready.set()
                await stop_ev.wait()

        self._stop_ev = stop_ev
        try:
            loop.run_until_complete(_serve())
        finally:
            loop.close()

    def close(self) -> None:
        if self._loop and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._stop_ev.set)
        self._thread.join(timeout=3.0)


@pytest.fixture
def fake_awdesk():
    srv = _FakeAwdeskHttp()
    try:
        yield srv
    finally:
        srv.close()


@pytest.fixture
def fake_awdesk_ws():
    srv = _FakeAwdeskWs()
    try:
        yield srv
    finally:
        srv.close()


@pytest.fixture
def daemon_app(tmp_path, monkeypatch, fake_awdesk):
    monkeypatch.setenv("AITHER_HARNESS_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setenv("AITHER_STEER_DISPATCH_STATUS", str(tmp_path / "dispatch.json"))
    monkeypatch.setenv("AITHER_HARNESS_TOKEN", TOKEN)
    monkeypatch.setenv("AITHER_HARNESS_PRINCIPALS", str(tmp_path / "harness_tokens.json"))
    monkeypatch.setenv("AITHER_HOME_OVERRIDE", str(tmp_path / "nohome"))
    monkeypatch.setenv("AWDESK_BRIDGE_URL", fake_awdesk.url)

    import adk.harnesses.daemon as daemon
    from adk.harnesses import rooms as rooms_mod
    from adk.harnesses import session as session_mod
    from adk.harnesses import session_directory as directory_mod
    from adk.harnesses.manager import SessionManager

    monkeypatch.setattr(daemon, "PRINCIPALS_PATH", tmp_path / "harness_tokens.json")
    monkeypatch.setattr(rooms_mod, "_registry", None)
    monkeypatch.setattr(
        directory_mod,
        "_directory",
        directory_mod.SessionDirectory(discover_fn=lambda: []),
    )
    monkeypatch.setattr(session_mod.HarnessSession, "start", lambda self: None)
    monkeypatch.setattr(daemon, "get_bridge_url", lambda: fake_awdesk.url)

    app = daemon.create_app(manager=SessionManager(root=tmp_path / "sessions"), token=TOKEN)
    return {"app": app, "daemon": daemon, "tmp": tmp_path, "awdesk": fake_awdesk}


# ── 1. Canonical shared UI & JS syntax tests ──────────────────────────────────


def test_canonical_phone_twin_html_loads_and_passes_node_syntax_check(tmp_path):
    html = pt.load_phone_twin_html(fresh=True)
    assert "<!doctype html>" in html.lower()
    for needle in (
        "VideoDecoder",
        "EncodedVideoChunk",
        "VIDEO_HEADER_BYTES = 13",
        "detectAvcCodec",
        "/snapshot?raw=1",
        "qrDataUrl",
        "Refresh QR",
        "Pop out Desktop Window",
        "Pin to Desktop",
        "clipboard-push",
        "notif-reply",
        "notif-dismiss",
        "notif-open",
        'data-nav="back"',
        'data-nav="home"',
        'data-nav="recents"',
        'data-nav="notifications"',
        'data-nav="rotate"',
        'data-nav="power"',
        'data-ctab="phone"',
        'data-ctab="apps"',
        'data-ctab="alerts"',
        "apiBase",
        "wsBase",
        "/desk/phone",
        "/api/phone",
    ):
        assert needle in html, f"canonical phone_twin.html missing {needle!r}"

    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.DOTALL | re.IGNORECASE)
    assert scripts, "phone_twin.html must contain inline <script>"
    node = shutil.which("node")
    if node:
        js_file = tmp_path / "phone_twin_check.js"
        js_file.write_text("\n".join(scripts), encoding="utf-8")
        proc = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=10)
        assert proc.returncode == 0, f"JS syntax error: {proc.stderr}"


def test_adk_webui_index_embeds_canonical_phone_twin_tab():
    idx_path = Path(pt.__file__).resolve().parent / "webui" / "index.html"
    idx = idx_path.read_text(encoding="utf-8")
    assert 'data-tab="phone"' in idx
    assert 'id="tab-phone"' in idx
    assert "/phone-twin?apiBase=/api/phone" in idx


# ── 2. DeskBridge phone_* helpers ─────────────────────────────────────────────


def _mock_bridge(responses):
    calls = []

    def transport(method, url, body, timeout):
        calls.append((method, url, body, timeout))
        nxt = responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    return db.DeskBridge(url="http://127.0.0.1:47931", transport=transport), calls


def test_desk_bridge_phone_helpers_roundtrip():
    assert db.DeskBridge is db.DeskBridgeClient
    bridge, calls = _mock_bridge([
        (200, json.dumps({"ok": True, "status": "unplugged", "network": {"listening": True, "port": 47938, "lanAddrs": ["192.168.1.241"]}})),
        (200, json.dumps({"ok": True, "code": "abc", "qrDataUrl": "data:image/svg+xml;base64,AA=="})),
        (200, json.dumps({"ok": True, "code": "xyz", "qrDataUrl": "data:image/svg+xml;base64,BB=="})),
        (200, json.dumps({"ok": True, "opened": True})),
        (200, json.dumps({"ok": True, "apps": [{"pkg": "com.signal", "label": "Signal"}]})),
        (200, json.dumps({"ok": True, "pkg": "com.signal"})),
        (200, json.dumps({"ok": True, "notifications": [{"key": "k1", "title": "Hi"}]})),
        (200, json.dumps({"ok": True, "action": "clipboard-push"})),
        (200, json.dumps({"ok": True, "pkg": "com.signal", "path": "/tmp/aither-phone-com-signal.desktop"})),
    ])

    st = bridge.phone_status()
    assert st["ok"] is True and st["lanAddrs"] == ["192.168.1.241"] and st["meshListening"] is True

    qr1 = bridge.phone_qr()
    assert qr1["ok"] is True and qr1["code"] == "abc"
    assert calls[-1][0] == "GET" and calls[-1][1].endswith("/phone/qr")

    qr2 = bridge.phone_qr(refresh=True)
    assert qr2["ok"] is True and qr2["code"] == "xyz"
    assert calls[-1][0] == "POST" and json.loads(calls[-1][2]) == {"refresh": True}

    op = bridge.phone_open(pkg="com.signal")
    assert op["ok"] is True and json.loads(calls[-1][2]) == {"pkg": "com.signal"}

    apps = bridge.phone_apps(refresh=True)
    assert apps["ok"] is True and apps["count"] == 1 and calls[-1][1].endswith("/phone/apps?refresh=1")

    launched = bridge.phone_open_app("com.signal", open_panel=False)
    assert launched["ok"] is True and json.loads(calls[-1][2]) == {"pkg": "com.signal", "openPanel": False}

    notifs = bridge.phone_notifications()
    assert notifs["ok"] is True and notifs["count"] == 1

    act = bridge.phone_action("clipboard-push", {"text": "hello"})
    assert act["ok"] is True and json.loads(calls[-1][2]) == {"text": "hello", "action": "clipboard-push"}

    pinned = bridge.phone_pin_desktop("com.signal", label="Signal")
    assert pinned["ok"] is True and json.loads(calls[-1][2]) == {"pkg": "com.signal", "label": "Signal"}

    # Empty arg validation
    assert bridge.phone_open_app("  ")["ok"] is False
    assert bridge.phone_action("  ")["ok"] is False
    assert bridge.phone_pin_desktop("")["ok"] is False


def test_desk_bridge_phone_helpers_fail_soft_when_offline():
    bridge, _ = _mock_bridge([
        ConnectionError("refused"),
        ConnectionError("refused"),
        ConnectionError("refused"),
        ConnectionError("refused"),
    ])
    st = bridge.phone_status()
    assert st["ok"] is False and st["status"] == "offline" and st["lanAddrs"] == []
    qr = bridge.phone_qr()
    assert qr["ok"] is False and qr["status"] == "offline"
    apps = bridge.phone_apps()
    assert apps["ok"] is False and apps["apps"] == []
    notifs = bridge.phone_notifications()
    assert notifs["ok"] is False and notifs["notifications"] == []


# ── 3. Standalone CLI (`adk.phone_twin`) ──────────────────────────────────────


def test_phone_twin_cli_commands(fake_awdesk, capsys):
    rc = pt.main(["--bridge-url", fake_awdesk.url, "--json", "status"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["lanAddrs"] == ["192.168.1.241"] and out["port"] == 47938

    rc = pt.main(["--bridge-url", fake_awdesk.url, "--json", "qr", "--refresh"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["code"] == "freshcode999" and out["qrDataUrl"].startswith("data:image/svg+xml")

    rc = pt.main(["--bridge-url", fake_awdesk.url, "open"])
    assert rc == 0
    assert "opened: True" in capsys.readouterr().out

    rc = pt.main(["--bridge-url", fake_awdesk.url, "apps"])
    assert rc == 0
    assert "WhatsApp" in capsys.readouterr().out

    rc = pt.main(["--bridge-url", fake_awdesk.url, "launch", "com.whatsapp"])
    assert rc == 0
    assert "com.whatsapp: ok" in capsys.readouterr().out

    rc = pt.main(["url", "--compact"])
    assert rc == 0
    assert "/phone-twin?compact=1" in capsys.readouterr().out

    dead = _free_port()
    rc = pt.main(["--bridge-url", f"http://127.0.0.1:{dead}", "status"])
    assert rc == 2
    capsys.readouterr()


# ── 4. Harness Daemon (:8362) HTTP proxy, auth, CORS & iframe headers ─────────


def test_daemon_phone_twin_ui_iframe_friendly_and_cors(daemon_app):
    client = TestClient(daemon_app["app"], client=("127.0.0.1", 50000))
    resp = client.get("/phone-twin", headers={"Origin": "http://127.0.0.1:9446"})
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "x-frame-options" not in {k.lower() for k in resp.headers.keys()}
    assert resp.headers.get("access-control-allow-origin") == "http://127.0.0.1:9446"
    assert resp.text == pt.load_phone_twin_html()


def test_daemon_desk_phone_http_proxy_all_routes_and_no_upstream_origin(daemon_app):
    awdesk = daemon_app["awdesk"]
    client = TestClient(daemon_app["app"], client=("127.0.0.1", 50000))
    hdrs = {"Origin": "http://127.0.0.1:9446"}

    # Preflight CORS from awcopilot (:9446)
    opt = client.options("/desk/phone/status", headers={
        "Origin": "http://127.0.0.1:9446",
        "Access-Control-Request-Method": "GET",
    })
    assert opt.status_code == 204
    assert opt.headers.get("access-control-allow-origin") == "http://127.0.0.1:9446"

    r_st = client.get("/desk/phone/status", headers=hdrs)
    assert r_st.status_code == 200
    assert r_st.json()["lanAddrs"] == ["192.168.1.241"]
    assert r_st.json()["meshListening"] is True

    r_qr = client.get("/desk/phone/qr", headers=hdrs)
    assert r_qr.status_code == 200 and r_qr.json()["qrDataUrl"].startswith("data:image/svg+xml")

    r_qr2 = client.post("/desk/phone/qr", json={"refresh": True}, headers=hdrs)
    assert r_qr2.status_code == 200 and r_qr2.json()["code"] == "freshcode999"

    r_open = client.post("/desk/phone/open", json={}, headers=hdrs)
    assert r_open.status_code == 200 and r_open.json()["opened"] is True

    r_apps = client.get("/desk/phone/apps?refresh=1", headers=hdrs)
    assert r_apps.status_code == 200 and r_apps.json()["count"] == 1

    r_launch = client.post("/desk/phone/app/open", json={"pkg": "com.whatsapp", "openPanel": False}, headers=hdrs)
    assert r_launch.status_code == 200 and r_launch.json()["launched"] is True

    r_notifs = client.get("/desk/phone/notifications", headers=hdrs)
    assert r_notifs.status_code == 200 and r_notifs.json()["count"] == 1

    r_act = client.post("/desk/phone/action", json={"action": "input", "event": {"kind": "back"}}, headers=hdrs)
    assert r_act.status_code == 200 and r_act.json()["action"] == "input"

    r_pin = client.post("/desk/phone/pin-desktop", json={"pkg": "com.whatsapp", "label": "WhatsApp"}, headers=hdrs)
    assert r_pin.status_code == 200 and "aither-phone-com.whatsapp.desktop" in r_pin.json()["path"]

    r_snap_meta = client.get("/desk/phone/snapshot", headers=hdrs)
    assert r_snap_meta.status_code == 200 and r_snap_meta.json()["available"] is True

    r_snap_raw = client.get("/desk/phone/snapshot?raw=1", headers=hdrs)
    assert r_snap_raw.status_code == 200
    assert r_snap_raw.headers["content-type"].startswith("image/jpeg")
    assert r_snap_raw.content == awdesk.snapshot_jpeg

    # CRITICAL security invariant: NEVER forward browser Origin upstream to awdesk!
    assert len(awdesk.received) >= 10
    for req in awdesk.received:
        assert "origin" not in req["headers"], f"foreign Origin leaked to awdesk: {req}"


def test_daemon_desk_phone_auth_and_origin_gates(daemon_app):
    app = daemon_app["app"]
    daemon = daemon_app["daemon"]
    tmp = daemon_app["tmp"]

    # 1) Evil browser Origin rejected even on loopback (CSRF defense)
    local = TestClient(app, client=("127.0.0.1", 50000))
    assert local.get("/desk/phone/status", headers={"Origin": "https://evil.example"}).status_code == 403
    assert local.options("/desk/phone/status", headers={"Origin": "https://evil.example"}).status_code == 403
    assert local.get("/desk/phone/status", headers={"Origin": "chrome-extension://abcdefghijklmnop"}).status_code == 200

    # 2) Reverse-proxied loopback spoofing (X-Forwarded-For) MUST require bearer
    assert local.get("/desk/phone/status", headers={"X-Forwarded-For": "203.0.113.5"}).status_code == 401
    assert local.get(
        "/desk/phone/status",
        headers={"X-Forwarded-For": "203.0.113.5", "Authorization": f"Bearer {TOKEN}"},
    ).status_code == 200

    # 3) Non-loopback remote caller requires bearer (Header OR ?token=)
    remote = TestClient(app, client=("10.10.0.42", 50000))
    assert remote.get("/desk/phone/status").status_code == 401
    assert remote.get("/desk/phone/status", headers={"Authorization": "Bearer wrong-token"}).status_code == 403
    assert remote.get("/desk/phone/status", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
    assert remote.get(f"/desk/phone/status?token={TOKEN}").status_code == 200

    # 4) Scoped tokens respect Principal.may_reach()
    desk_tok = daemon.mint_scoped_token(
        "desk-viewer", paths=("/desk",), path=tmp / "harness_tokens.json"
    )
    sess_tok = daemon.mint_scoped_token(
        "sessions-only", paths=("/sessions",), path=tmp / "harness_tokens.json"
    )
    assert remote.get("/desk/phone/status", headers={"Authorization": f"Bearer {desk_tok}"}).status_code == 200
    assert remote.get("/desk/phone/status", headers={"Authorization": f"Bearer {sess_tok}"}).status_code == 403


def test_daemon_desk_phone_fail_soft_when_awdesk_offline(daemon_app, monkeypatch):
    dead = _free_port()
    monkeypatch.setenv("AWDESK_BRIDGE_URL", f"http://127.0.0.1:{dead}")
    client = TestClient(daemon_app["app"], client=("127.0.0.1", 50000))

    r_st = client.get("/desk/phone/status")
    assert r_st.status_code == 200
    body = r_st.json()
    assert body["ok"] is False and body["status"] == "offline"

    r_qr = client.get("/desk/phone/qr")
    assert r_qr.status_code == 200 and r_qr.json()["ok"] is False and r_qr.json()["status"] == "offline"

    r_raw = client.get("/desk/phone/snapshot?raw=1")
    assert r_raw.status_code == 503


# ── 5. Bidirectional WebSocket relay (`WS /desk/phone/stream`) ────────────────


def test_daemon_ws_phone_stream_bidirectional_binary_and_json_relay(daemon_app, fake_awdesk_ws, monkeypatch):
    monkeypatch.setenv("AWDESK_BRIDGE_URL", fake_awdesk_ws.url)
    app = daemon_app["app"]

    # Loopback client connects cleanly with allowed Origin, receives JSON + binary H.264, sends input back
    local = TestClient(app, client=("127.0.0.1", 50000))
    with local.websocket_connect(
        "/desk/phone/stream",
        headers={"Origin": "http://127.0.0.1:9446"},
    ) as ws:
        initial = json.loads(ws.receive_text())
        assert initial["kind"] == "session" and initial["state"] == "live" and initial["width"] == 1080

        video_pkt = ws.receive_bytes()
        flags, pts, w, h = struct.unpack(">BQHH", video_pkt[:13])
        assert flags == 0x03 and pts == 123456 and (w, h) == (1080, 2340)
        assert video_pkt[13:].startswith(b"\x00\x00\x00\x01\x67")

        # Send touch event upstream and verify echoed ACK
        touch_ev = {"kind": "touch", "action": 0, "x": 540, "y": 1170}
        ws.send_text(json.dumps(touch_ev))
        ack = json.loads(ws.receive_text())
        assert ack["kind"] == "ack" and ack["echo"] == touch_ev

    # Verify NO Origin header was forwarded to awdesk upstream!
    assert fake_awdesk_ws.seen_origins and fake_awdesk_ws.seen_origins[-1] is None

    # Remote caller without token is rejected; with ?token= is accepted; evil Origin rejected
    remote = TestClient(app, client=("10.10.0.42", 50000))
    with pytest.raises(Exception):  # noqa: B017
        with remote.websocket_connect("/desk/phone/stream"):
            pass

    with pytest.raises(Exception):  # noqa: B017
        with local.websocket_connect("/desk/phone/stream", headers={"Origin": "https://evil.example"}):
            pass

    with remote.websocket_connect(f"/desk/phone/stream?token={TOKEN}") as ws2:
        initial2 = json.loads(ws2.receive_text())
        assert initial2["kind"] == "session"


def test_daemon_ws_phone_stream_offline_degrades_gracefully(daemon_app, monkeypatch):
    dead = _free_port()
    monkeypatch.setenv("AWDESK_BRIDGE_URL", f"http://127.0.0.1:{dead}")
    local = TestClient(daemon_app["app"], client=("127.0.0.1", 50000))
    with local.websocket_connect("/desk/phone/stream") as ws:
        msg = json.loads(ws.receive_text())
        assert msg["kind"] == "session" and msg["connected"] is False and msg["state"] == "offline"


# ── 6. adk.server (`adk serve` / console) integration ─────────────────────────


def test_adk_server_serves_canonical_phone_twin_and_api_routes(fake_awdesk, fake_awdesk_ws, monkeypatch):
    from adk.server import create_app as create_server_app

    monkeypatch.setenv("AWDESK_BRIDGE_URL", fake_awdesk.url)
    monkeypatch.setenv("AITHER_SERVER_API_KEY", "server-secret-key")
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    app = create_server_app(identity="aither")
    client = TestClient(app, client=("127.0.0.1", 50000))

    # /phone-twin serves exact canonical UI even when AITHER_SERVER_API_KEY is set
    r_ui = client.get("/phone-twin")
    assert r_ui.status_code == 200
    assert "text/html" in r_ui.headers["content-type"]
    assert r_ui.text == pt.load_phone_twin_html()

    # Remote caller can load static /phone-twin shell, while /api/phone/status stays bearer-gated
    remote = TestClient(app, client=("10.10.0.99", 50000))
    assert remote.get("/phone-twin").status_code == 200
    assert remote.get("/api/phone/status").status_code == 401
    assert remote.get(
        "/api/phone/status", headers={"Authorization": "Bearer server-secret-key"}
    ).status_code == 200

    # /api/phone/* routes proxy cleanly on loopback
    r_st = client.get("/api/phone/status")
    assert r_st.status_code == 200 and r_st.json()["lanAddrs"] == ["192.168.1.241"]

    r_qr = client.get("/api/phone/qr")
    assert r_qr.status_code == 200 and r_qr.json()["qrDataUrl"].startswith("data:image/svg+xml")

    r_apps = client.get("/api/phone/apps")
    assert r_apps.status_code == 200 and r_apps.json()["count"] == 1

    r_notifs = client.get("/api/phone/notifications")
    assert r_notifs.status_code == 200 and r_notifs.json()["count"] == 1

    # WS /api/phone/stream also relays cleanly (P0-02 requires Bearer when AITHER_SERVER_API_KEY is set)
    monkeypatch.setenv("AWDESK_BRIDGE_URL", fake_awdesk_ws.url)
    with client.websocket_connect(
        "/api/phone/stream", headers={"Authorization": "Bearer server-secret-key"}
    ) as ws:
        initial = json.loads(ws.receive_text())
        assert initial["kind"] == "session" and initial["state"] == "live"
