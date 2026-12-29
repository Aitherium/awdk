"""A restarted MCP gateway forgets every session: the client must re-initialize.

2026-11-19: after a gateway restart every twin got 404 "Session not found" on each
request until the twin itself restarted, because the client kept the stale
Mcp-Session-Id forever. Both streamable-HTTP clients now drop the id on a 404 for a
request that carried one, send ``initialize`` once, and replay the request once.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from adk.client._gateway_mcp import GatewayMCPClient
from adk.mcp import MCPBridge

GW = "https://gw.test"


class FakeGateway:
    """Issues s1, s2, ... on initialize; ``restart()`` forgets every live session."""

    def __init__(self) -> None:
        self.sessions: set[str] = set()
        self.issued = 0
        self.log: list[tuple[str, str]] = []  # (method, session id sent)
        self.reject_all = False  # 404 every session, even freshly issued ones

    def restart(self) -> None:
        self.sessions.clear()

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method", "")
        sid = request.headers.get("mcp-session-id", "")
        self.log.append((method, sid))
        if method == "initialize":
            self.issued += 1
            new = f"s{self.issued}"
            self.sessions.add(new)
            return httpx.Response(200, headers={"Mcp-Session-Id": new},
                                  json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}})
        if self.reject_all or sid not in self.sessions:
            return httpx.Response(404, json={"error": "Session not found"})
        if method.startswith("notifications/"):
            return httpx.Response(202)
        if method == "tools/list":
            result = {"tools": [{"name": "time_now", "inputSchema": {}}]}
        else:
            result = {"content": [{"type": "text", "text": f"ok via {sid}"}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": result})


@pytest.fixture
def gateway(monkeypatch):
    gw = FakeGateway()
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("verify", None)
        kwargs["transport"] = httpx.MockTransport(gw.handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return gw


def _calls(gw: FakeGateway, method: str) -> list[str]:
    return [sid for m, sid in gw.log if m == method]


def test_gateway_client_reinitializes_once_after_restart(gateway):
    c = GatewayMCPClient(gateway_url=GW, api_key="k")

    async def go():
        first = await c.call_tool("time_now")
        gateway.restart()
        second = await c.call_tool("time_now")
        tools = await c.list_tools()
        return first, second, tools

    first, second, tools = asyncio.run(go())
    assert first["text"] == "ok via s1"
    assert second.get("success") and second["text"] == "ok via s2"
    assert [t["name"] for t in tools] == ["time_now"]
    # stale s1 -> 404, then exactly one re-initialize, then the replay on s2
    assert _calls(gateway, "tools/call") == ["s1", "s1", "s2"]
    assert len(_calls(gateway, "initialize")) == 2


def test_gateway_client_replays_only_once(gateway):
    c = GatewayMCPClient(gateway_url=GW, api_key="k")
    asyncio.run(c.call_tool("time_now"))
    # A gateway that 404s EVERY session: one re-init + one replay, then give up.
    gateway.reject_all = True
    out = asyncio.run(c.call_tool("time_now"))
    assert out == {"error": "gateway_error", "status": 404}
    assert len(_calls(gateway, "tools/call")) == 3
    assert len(_calls(gateway, "initialize")) == 2


def test_no_session_404_is_not_retried(gateway):
    """A 404 on a request with NO session id is a real 404, not a stale session."""
    c = GatewayMCPClient(gateway_url=GW, api_key="k")
    c._session_id = ""

    async def go():
        async with httpx.AsyncClient() as client:
            return await c._post_mcp(client, {"jsonrpc": "2.0", "method": "ping", "id": 1})

    assert asyncio.run(go()).status_code == 404
    assert _calls(gateway, "initialize") == []


def test_mcp_bridge_reinitializes_once_after_restart(gateway):
    b = MCPBridge(mcp_url=GW, api_key="k")

    async def go():
        first = await b.call_tool("time_now")
        gateway.restart()
        second = await b.call_tool("time_now")
        return first, second

    first, second = asyncio.run(go())
    assert first == "ok via s1"
    assert second == "ok via s2"
    assert _calls(gateway, "tools/call") == ["s1", "s1", "s2"]
