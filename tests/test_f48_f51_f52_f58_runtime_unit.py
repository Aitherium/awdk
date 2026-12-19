"""Unit tests for M5 Iteration 4 F48/F51/F52 runtime behaviors."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

AWDK_ROOT = Path(__file__).resolve().parents[1]


def test_f48_gateway_attach_policy_expands_awnix_hub_port(monkeypatch) -> None:
    """_gateway_attach_policy expands ${AWNIX_HUB_PORT} and keeps attach allowed offline."""
    import adk.server as srv

    monkeypatch.setenv("AWNIX_HUB_PORT", "10003")
    monkeypatch.setenv("AITHER_OFFLINE", "1")
    monkeypatch.setenv("AITHER_MCP_GATEWAY_TRUSTED", "1")
    pol = srv._gateway_attach_policy("http://127.0.0.1:${AWNIX_HUB_PORT}")
    assert pol["url"] == "http://127.0.0.1:10003"
    assert pol["refuse"] == ""
    assert pol["host"] == "127.0.0.1"


def test_f48_gateway_mcp_client_hub_token_no_origin_live_loopback(
    tmp_path: Path, monkeypatch
) -> None:
    """GatewayMCPClient reads AW_HUB_HOME/token, sends X-Aw-Hub-Token, omits Origin."""
    from adk.client._gateway_mcp import GatewayMCPClient

    hub_dir = tmp_path / "aw-hub"
    hub_dir.mkdir(parents=True)
    secret = "hub-secret-token-f48"
    (hub_dir / "token").write_text(secret + "\n", encoding="utf-8")

    seen_headers: list[dict[str, str]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            if self.path == "/health":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            seen_headers.append(hdrs)
            if hdrs.get("origin"):
                self.send_response(403)
                self.end_headers()
                return
            if hdrs.get("x-aw-hub-token") != secret:
                self.send_response(401)
                self.end_headers()
                return
            length = int(hdrs.get("content-length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            method = body.get("method")
            req_id = body.get("id")
            if method == "initialize":
                self.send_response(200)
                self.send_header("Mcp-Session-Id", "sess-f48-1")
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}).encode()
                )
                return
            if method == "notifications/initialized":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")
                return
            if method == "tools/list":
                res = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [{"name": "ping_hub", "description": "ok", "inputSchema": {}}]
                    },
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(res).encode())
                return
            if method == "tools/call":
                res = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": "pong-f48"}]},
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(res).encode())
                return
            self.send_response(400)
            self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    thr = threading.Thread(target=httpd.serve_forever, daemon=True)
    thr.start()
    try:
        monkeypatch.setenv("AW_HUB_HOME", str(hub_dir))
        monkeypatch.setenv("AITHER_API_KEY", "")
        monkeypatch.setenv("AITHER_MCP_KEY", "")
        with patch("adk.client._gateway_mcp._read_session_bearer", return_value=""):
            client = GatewayMCPClient(gateway_url=f"http://127.0.0.1:{port}", api_key="")
            assert client._has_auth() is True
            hdrs = client._headers()
            assert hdrs.get("X-Aw-Hub-Token") == secret
            assert "Origin" not in hdrs and "Authorization" not in hdrs
            assert asyncio.run(client.connect()) is True
            tools = asyncio.run(client.list_tools())
            assert [t["name"] for t in tools] == ["ping_hub"]
            out = asyncio.run(client.call_tool("ping_hub", {}))
            assert out.get("success") is True
            assert out.get("text") == "pong-f48"
            assert all("origin" not in h for h in seen_headers)
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_f48_loopback_hub_ignores_real_session_bearer_on_disk(
    tmp_path: Path, monkeypatch
) -> None:
    """Loopback hub clients never send ~/.aither/session-bearer even when it exists on disk."""
    import adk.client._gateway_mcp as gw_mod
    from adk.client._gateway_mcp import GatewayMCPClient, create_gateway_mcp_client

    hub_dir = tmp_path / "aw-hub"
    hub_dir.mkdir(parents=True)
    secret = "hub-secret-token-real-bearer"
    (hub_dir / "token").write_text(secret + "\n", encoding="utf-8")

    aither_dir = tmp_path / ".aither"
    aither_dir.mkdir(parents=True)
    bearer_file = aither_dir / "session-bearer"
    bearer_file.write_text("real-session-bearer-must-not-leak\n", encoding="utf-8")

    seen_headers: list[dict[str, str]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            seen_headers.append(hdrs)
            if hdrs.get("authorization") or hdrs.get("origin"):
                self.send_response(401)
                self.end_headers()
                return
            if self.path == "/health":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            seen_headers.append(hdrs)
            if hdrs.get("origin"):
                self.send_response(403)
                self.end_headers()
                return
            if hdrs.get("authorization") or hdrs.get("x-aw-hub-token") != secret:
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"missing or wrong X-Aw-Hub-Token"}')
                return
            length = int(hdrs.get("content-length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            method = body.get("method")
            req_id = body.get("id")
            if method == "initialize":
                self.send_response(200)
                self.send_header("Mcp-Session-Id", "sess-f48-real-bearer")
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}).encode()
                )
                return
            if method == "notifications/initialized":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")
                return
            if method == "tools/list":
                res = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [{"name": "ping_hub", "description": "ok", "inputSchema": {}}]
                    },
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(res).encode())
                return
            self.send_response(400)
            self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    thr = threading.Thread(target=httpd.serve_forever, daemon=True)
    thr.start()
    try:
        monkeypatch.setattr(gw_mod, "SESSION_BEARER_FILE", str(bearer_file))
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("AW_HUB_HOME", str(hub_dir))
        monkeypatch.setenv("AITHER_API_KEY", "aither_sk_live_must_not_leak")
        monkeypatch.delenv("AITHER_MCP_KEY", raising=False)
        monkeypatch.delenv("AITHER_INTERNAL_KEY", raising=False)

        assert gw_mod._read_session_bearer() == "real-session-bearer-must-not-leak"

        url = f"http://127.0.0.1:{port}"
        direct = GatewayMCPClient(gateway_url=url, api_key="")
        assert direct.api_key == ""
        hdrs = direct._headers()
        assert hdrs.get("X-Aw-Hub-Token") == secret
        assert "Authorization" not in hdrs and "Origin" not in hdrs
        assert [t["name"] for t in asyncio.run(direct.list_tools())] == ["ping_hub"]

        created = asyncio.run(create_gateway_mcp_client(gateway_url=url, api_key=""))
        assert created is not None
        assert created.api_key == ""
        c_hdrs = created._headers()
        assert c_hdrs.get("X-Aw-Hub-Token") == secret
        assert "Authorization" not in c_hdrs and "Origin" not in c_hdrs
        assert [t["name"] for t in asyncio.run(created.list_tools())] == ["ping_hub"]

        omitted = GatewayMCPClient(gateway_url=url)
        assert omitted.api_key == ""
        assert [t["name"] for t in asyncio.run(omitted.list_tools())] == ["ping_hub"]

        assert all("authorization" not in h and "origin" not in h for h in seen_headers)
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_f48_max_tokens_defaults_at_least_2048() -> None:
    """awzeal and picolm chat/chat_stream default max_tokens to >= 2048 (4096)."""
    from adk.llm.awzeal import AwzealZeroLibcProvider
    from adk.llm.picolm import PicoLMProvider

    for cls in (AwzealZeroLibcProvider, PicoLMProvider):
        for fn_name in ("chat", "chat_stream"):
            sig = inspect.signature(getattr(cls, fn_name))
            default = sig.parameters["max_tokens"].default
            assert isinstance(default, int) and default >= 2048, (cls, fn_name, default)


def test_f52_tool_pack_loader_default_dirs_include_awnix_paths(
    tmp_path: Path, monkeypatch
) -> None:
    """_default_dirs() includes ~/.aither/packs and ~/.aither/toolpacks when present."""
    from adk.tool_pack_loader import _default_dirs

    (tmp_path / ".aither" / "packs").mkdir(parents=True)
    (tmp_path / ".aither" / "toolpacks").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_TOOLPACK_DIRS", raising=False)
    dirs = [str(d) for d in _default_dirs(None)]
    assert str((tmp_path / ".aither" / "packs").resolve()) in dirs
    assert str((tmp_path / ".aither" / "toolpacks").resolve()) in dirs


def test_f52_pack_mcp_loads_pack_and_speaks_stdio(tmp_path: Path, monkeypatch) -> None:
    """adk.pack_mcp loads enabled local packs and serves initialize/tools/list/tools/call."""
    from adk.pack_mcp import load_enabled_pack_tools
    from adk.tools import ToolRegistry

    pack_dir = tmp_path / "demo-pack"
    pack_dir.mkdir(parents=True)
    (pack_dir / "__init__.py").write_text(
        "def register(registry) -> int:\n"
        "    def echo_pack(msg: str = 'hi') -> dict:\n"
        "        return {'echo': msg}\n"
        "    registry.register(\n"
        "        echo_pack,\n"
        "        name='demo_echo',\n"
        "        description='Echo test tool',\n"
        "    )\n"
        "    return 1\n",
        encoding="utf-8",
    )
    (pack_dir / ".toolpack.yaml").write_text(
        "id: demo-pack\n"
        "name: demo-pack\n"
        "version: 0.1.0\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("AITHER_TOOLPACK_DIRS", str(tmp_path))
    monkeypatch.setenv("AITHER_TOOL_PACKS", "demo-pack")
    reg = ToolRegistry()
    counts = load_enabled_pack_tools(reg, packs_dir=tmp_path)
    assert counts.get("demo-pack", 0) >= 1
    assert reg.get("demo_echo") is not None

    env = dict(os.environ)
    env["PYTHONPATH"] = str(AWDK_ROOT)
    env["AITHER_TOOLPACK_DIRS"] = str(tmp_path)
    env["AITHER_TOOL_PACKS"] = "demo-pack"
    reqs = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "demo_echo", "arguments": {"msg": "f52-live"}},
                }
            ),
        ]
    ) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "adk.pack_mcp"],
        input=reqs,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        env=env,
        timeout=20,
        check=True,
    )
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
    assert [row["id"] for row in lines] == [1, 2, 3]
    assert "demo_echo" in [t["name"] for t in lines[1]["result"]["tools"]]
    assert "f52-live" in lines[2]["result"]["content"][0]["text"]


def test_f52_harness_daemon_resolves_hub_port() -> None:
    """adk.harnesses.daemon._resolve_hub_port honors AW_HUB_PORT and AWNIX_HUB_PORT."""
    from adk.harnesses.daemon import _resolve_hub_port

    assert _resolve_hub_port({"AW_HUB_PORT": "10011", "AWNIX_HUB_PORT": "10003"}) == 10011
    assert _resolve_hub_port({"AWNIX_HUB_PORT": "10003"}) == 10003
    assert _resolve_hub_port({}) == 47933


def test_f52_pack_mcp_non_dict_params_returns_32602_and_stays_alive(
    tmp_path: Path, monkeypatch
) -> None:
    """GAP-12-2: adk.pack_mcp rejects non-dict params with -32602 and survives to answer ping."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(AWDK_ROOT)
    env["HOME"] = str(tmp_path)
    env["AITHER_HOME"] = str(tmp_path / ".aither")
    reqs = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": None}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": [1, 2]}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": [1, 2]}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": "bad"}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": 123}),
            json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": True}),
            json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}),
        ]
    ) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "adk.pack_mcp"],
        input=reqs,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        env=env,
        timeout=20,
        check=True,
    )
    rows = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
    by_id = {row["id"]: row for row in rows}
    assert sorted(by_id) == [1, 2, 3, 4, 5, 6, 99]
    assert "result" in by_id[1]
    for err_id in (2, 3, 4, 5, 6):
        assert by_id[err_id]["error"]["code"] == -32602, by_id[err_id]
    assert by_id[99]["result"] == {}

    # Also verify _serve_stdio survives an unexpected exception inside _handle_message.
    import asyncio
    import io

    import adk.pack_mcp as pack_mcp_mod
    import adk.stdio_compat as stdio_compat

    async def _boom(_msg, _state):
        raise RuntimeError("injected handler boom")

    in_bytes = (json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}) + "\n").encode("utf-8")
    out_buf = io.BytesIO()

    class _FakeStdin:
        def __init__(self, data: bytes) -> None:
            self._lines = data.splitlines(keepends=True)

        async def readline(self) -> bytes:
            return self._lines.pop(0) if self._lines else b""

    class _FakeStdout:
        def write(self, data: bytes) -> None:
            out_buf.write(data)

        async def drain(self) -> None:
            return None

    monkeypatch.setattr(pack_mcp_mod, "_handle_message", _boom)
    monkeypatch.setattr(stdio_compat, "ThreadStdinReader", lambda _b: _FakeStdin(in_bytes))
    monkeypatch.setattr(stdio_compat, "ThreadStdoutWriter", lambda _b: _FakeStdout())
    rc = asyncio.run(pack_mcp_mod._serve_stdio())
    assert rc == 0
    err_row = json.loads(out_buf.getvalue().decode("utf-8").strip())
    assert err_row["id"] == 7 and err_row["error"]["code"] == -32603
