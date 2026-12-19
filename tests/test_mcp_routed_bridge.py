"""Unit tests for the standalone routed MCP stdio bridge (``adk.mcp_routed_bridge``)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from adk.mcp_routed_bridge import (
    CALL_TOOL_NAME,
    DEFAULT_LOCAL_GATEWAY,
    FIND_TOOLS_NAME,
    STATUS_TOOL_NAME,
    GatewayClient,
    RoutedMCPBridge,
    load_bearer_token,
    parse_sse_response,
    routed_meta_tools,
    search_tools,
)


class _FakeGateway:
    """In-memory Streamable-HTTP MCP gateway for httpx.MockTransport."""

    def __init__(
        self,
        tools: List[Dict[str, Any]] | None = None,
        *,
        require_token: str = "",
        use_sse: bool = False,
        fail_first_call_404: bool = False,
        paginate: bool = False,
    ) -> None:
        self.tools = tools or [
            {
                "name": "memory_search",
                "description": "Search scoped agent memory records.",
                "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
            },
            {
                "name": "memory_write",
                "description": "Store a new memory fact.",
                "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
            },
            {
                "name": "fleet_health",
                "description": "Check health of AitherOS fleet nodes.",
                "inputSchema": {"type": "object", "properties": {}},
            },
        ]
        self.require_token = require_token
        self.use_sse = use_sse
        self.fail_first_call_404 = fail_first_call_404
        self.paginate = paginate
        self.session_counter = 0
        self.active_session: str | None = None
        self.seen_requests: List[Dict[str, Any]] = []
        self.seen_auth: List[str] = []
        self._did_404 = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        self.seen_auth.append(auth)
        if self.require_token and auth != f"Bearer {self.require_token}":
            return httpx.Response(401, text="invalid_token")

        payload = json.loads(request.content.decode("utf-8"))
        self.seen_requests.append(payload)
        method = payload.get("method")
        req_id = payload.get("id")

        if method == "initialize":
            self.session_counter += 1
            self.active_session = f"sess-{self.session_counter}"
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": self.active_session},
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake-gateway", "version": "1.0"},
                    },
                },
            )

        if method == "notifications/initialized":
            return httpx.Response(202, headers={"Mcp-Session-Id": self.active_session or ""})

        if method == "tools/list":
            params = payload.get("params") or {}
            if self.paginate:
                if not params.get("cursor"):
                    body = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"tools": self.tools[:2], "nextCursor": "page-2"},
                    }
                else:
                    body = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"tools": self.tools[2:]},
                    }
            else:
                body = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.tools}}
            return httpx.Response(200, json=body)

        if method == "tools/call":
            if self.fail_first_call_404 and not self._did_404:
                self._did_404 = True
                return httpx.Response(404, text="session not found")
            params = payload.get("params") or {}
            result = {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps({"called": params.get("name"), "args": params.get("arguments")}),
                    }
                ],
                "isError": False,
            }
            rpc = {"jsonrpc": "2.0", "id": req_id, "result": result}
            if self.use_sse:
                sse = (
                    'event: message\n'
                    'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"progress":1}}\n\n'
                    f'event: message\ndata: {json.dumps(rpc)}\n\n'
                )
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=sse)
            return httpx.Response(200, json=rpc)

        return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown"}})


def _make_bridge(tmp_path: Path, fake: _FakeGateway, **kwargs: Any) -> RoutedMCPBridge:
    client = httpx.Client(transport=httpx.MockTransport(fake.handler))
    gw = GatewayClient(
        "http://127.0.0.1:8182/mcp",
        aither_dir=tmp_path,
        client=client,
        **kwargs,
    )
    return RoutedMCPBridge(
        "http://127.0.0.1:8182/mcp",
        routed=True,
        aither_dir=tmp_path,
        cache_dir=tmp_path / "cache",
        gateway_client=gw,
    )


def test_routed_tools_list_exposes_three_meta_tools(tmp_path: Path):
    fake = _FakeGateway()
    bridge = _make_bridge(tmp_path, fake)

    init_resp = bridge.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
    )
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "aither-routed-bridge"

    tools_resp = bridge.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert tools_resp is not None
    names = [t["name"] for t in tools_resp["result"]["tools"]]
    assert names == [FIND_TOOLS_NAME, CALL_TOOL_NAME, STATUS_TOOL_NAME]
    assert len(routed_meta_tools()) == 3


def test_load_bearer_token_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for var in ("AITHER_API_KEY", "AITHER_MCP_BEARER", "AITHER_MCP_KEY"):
        monkeypatch.delenv(var, raising=False)

    # Empty dir -> none
    tok, src = load_bearer_token(aither_dir=tmp_path)
    assert tok == ""
    assert src == "none"

    # session-bearer fallback
    (tmp_path / "session-bearer").write_text("sess_tok_1\n", encoding="utf-8")
    tok, src = load_bearer_token(aither_dir=tmp_path)
    assert tok == "sess_tok_1"
    assert "sess_tok_1" not in src

    # config.json beats session-bearer
    (tmp_path / "config.json").write_text(json.dumps({"api_key": "cfg_tok_2"}), encoding="utf-8")
    tok, src = load_bearer_token(aither_dir=tmp_path)
    assert tok == "cfg_tok_2"
    assert src.endswith("config.json")

    # auth.json beats config.json (flat and multi-profile)
    (tmp_path / "auth.json").write_text(
        json.dumps({"active_profile": "default", "profiles": {"default": {"access_token": "auth_tok_3"}}}),
        encoding="utf-8",
    )
    tok, src = load_bearer_token(aither_dir=tmp_path)
    assert tok == "auth_tok_3"
    assert src.endswith("auth.json")

    # AITHER_API_KEY env beats auth.json
    monkeypatch.setenv("AITHER_API_KEY", "env_tok_4")
    tok, src = load_bearer_token(aither_dir=tmp_path)
    assert tok == "env_tok_4"
    assert src == "env:AITHER_API_KEY"

    # Explicit beats everything
    tok, src = load_bearer_token(explicit_token="explicit_tok_5", aither_dir=tmp_path)
    assert tok == "explicit_tok_5"
    assert src == "explicit"


def test_search_tools_ranking_and_glob():
    catalog = [
        {"name": "memory_search", "description": "Search agent memory"},
        {"name": "memory_write", "description": "Write agent memory"},
        {"name": "fleet_health", "description": "Check fleet nodes"},
        {"name": STATUS_TOOL_NAME, "description": "Meta tool should be filtered out"},
    ]
    exact = search_tools(catalog, query="memory_search")
    assert exact["total_catalog"] == 3
    assert exact["tools"][0]["name"] == "memory_search"

    globbed = search_tools(catalog, query="memory_*")
    assert [t["name"] for t in globbed["tools"]] == ["memory_search", "memory_write"]

    desc_hit = search_tools(catalog, query="fleet nodes")
    assert desc_hit["tools"][0]["name"] == "fleet_health"

    limited = search_tools(catalog, query="", limit=2)
    assert limited["returned"] == 2


def test_aither_find_tools_paginates_sends_bearer_and_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AITHER_API_KEY", "secret_bearer_xyz")
    fake = _FakeGateway(require_token="secret_bearer_xyz", paginate=True)
    bridge = _make_bridge(tmp_path, fake)

    resp = bridge.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": FIND_TOOLS_NAME, "arguments": {"query": "fleet"}},
        }
    )
    assert resp is not None
    structured = resp["result"]["structuredContent"]
    assert structured["total_catalog"] == 3
    assert structured["tools"][0]["name"] == "fleet_health"
    assert structured["gateway_live"] is True
    assert bridge.cache_path.is_file()
    assert all(h == "Bearer secret_bearer_xyz" for h in fake.seen_auth)


def test_aither_call_forwards_and_parses_sse(tmp_path: Path):
    fake = _FakeGateway(use_sse=True)
    bridge = _make_bridge(tmp_path, fake)

    resp = bridge.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {
                "name": CALL_TOOL_NAME,
                "arguments": {"tool": "memory_search", "arguments": {"query": "hello"}},
            },
        }
    )
    assert resp is not None
    assert "result" in resp
    text = resp["result"]["content"][0]["text"]
    assert json.loads(text) == {"called": "memory_search", "args": {"query": "hello"}}

    # Missing tool name -> -32602
    bad = bridge.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {"name": CALL_TOOL_NAME, "arguments": {}},
        }
    )
    assert bad is not None
    assert bad["error"]["code"] == -32602


def test_aither_call_recovers_from_session_lost_404(tmp_path: Path):
    fake = _FakeGateway(fail_first_call_404=True)
    bridge = _make_bridge(tmp_path, fake)

    resp = bridge.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 30,
            "method": "tools/call",
            "params": {
                "name": CALL_TOOL_NAME,
                "arguments": {"tool": "fleet_health", "arguments": {}},
            },
        }
    )
    assert resp is not None
    assert "result" in resp
    assert fake.session_counter == 2  # re-handshook after 404


def test_aither_call_auth_error_does_not_leak_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AITHER_API_KEY", "wrong_secret_999")
    fake = _FakeGateway(require_token="expected_secret_111")
    bridge = _make_bridge(tmp_path, fake)

    resp = bridge.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 40,
            "method": "tools/call",
            "params": {"name": CALL_TOOL_NAME, "arguments": {"tool": "fleet_health"}},
        }
    )
    assert resp is not None
    assert resp["error"]["code"] == -32000
    assert "401" in resp["error"]["message"]
    assert "wrong_secret_999" not in resp["error"]["message"]


def test_aither_status_probe(tmp_path: Path):
    fake = _FakeGateway()
    bridge = _make_bridge(tmp_path, fake)

    before = bridge.handle_message(
        {"jsonrpc": "2.0", "id": 50, "method": "tools/call", "params": {"name": STATUS_TOOL_NAME, "arguments": {}}}
    )
    assert before is not None
    assert before["result"]["structuredContent"]["gateway_live"] is False
    assert before["result"]["structuredContent"]["routed"] is True

    after = bridge.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 51,
            "method": "tools/call",
            "params": {"name": STATUS_TOOL_NAME, "arguments": {"probe": True}},
        }
    )
    assert after is not None
    assert after["result"]["structuredContent"]["gateway_live"] is True
    assert after["result"]["structuredContent"]["session_active"] is True


def test_stdio_serve_loop_roundtrip_and_parse_error(tmp_path: Path):
    fake = _FakeGateway()
    bridge = _make_bridge(tmp_path, fake)

    lines = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        "{not valid json",
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}),
    ]
    stdin = io.BytesIO(("\n".join(lines) + "\n").encode("utf-8"))
    stdout = io.BytesIO()

    rc = bridge.serve(stdin=stdin, stdout=stdout)
    assert rc == 0

    replies = [json.loads(line) for line in stdout.getvalue().decode("utf-8").splitlines() if line.strip()]
    # 4 replies (notification produces no reply)
    assert len(replies) == 4
    assert replies[0]["id"] == 1
    assert [t["name"] for t in replies[1]["result"]["tools"]] == [
        FIND_TOOLS_NAME,
        CALL_TOOL_NAME,
        STATUS_TOOL_NAME,
    ]
    assert replies[2]["error"]["code"] == -32700
    assert replies[3] == {"jsonrpc": "2.0", "id": 3, "result": {}}


def test_parse_sse_response_ignores_notifications():
    sse = (
        'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"p":50}}\n\n'
        'data: {"jsonrpc":"2.0","id":7,"result":{"ok":true}}\n\n'
    )
    parsed = parse_sse_response(sse, want_id=7)
    assert parsed == {"jsonrpc": "2.0", "id": 7, "result": {"ok": True}}


def test_cli_module_invocation_smoke(tmp_path: Path):
    env = dict(os.environ)
    env["AITHER_HOME"] = str(tmp_path)
    awdk_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = awdk_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    input_payload = (
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": STATUS_TOOL_NAME}}) + "\n"
    )
    proc = subprocess.run(
        [sys.executable, "-m", "adk.mcp_routed_bridge", "--gateway", DEFAULT_LOCAL_GATEWAY, "--routed"],
        input=input_payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(replies) == 3
    assert [t["name"] for t in replies[1]["result"]["tools"]] == [
        FIND_TOOLS_NAME,
        CALL_TOOL_NAME,
        STATUS_TOOL_NAME,
    ]
    assert replies[2]["result"]["structuredContent"]["gateway_url"] == DEFAULT_LOCAL_GATEWAY
