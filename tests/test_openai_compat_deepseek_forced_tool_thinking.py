"""DeepSeek's API refuses a forced tool call in thinking mode; ADK turns thinking off
for exactly that request.

2026-11-19: turn-1 tool steering sends ``tool_choice="required"``; api.deepseek.com
answers 400 "Thinking mode does not support this tool_choice" and the deepseek-flash
twin returned 500 on 26/65 AitherBench items. ``thinking: {"type": "disabled"}`` on the
same request is a 200. Scheduler pool models keep ``required`` untouched.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from adk.llm.base import Message
from adk.llm.openai_compat import OpenAIProvider

DEEPSEEK = "https://api.deepseek.com/v1"
SCHEDULER = "https://127.0.0.1:8150/v1"
TOOLS = [{"type": "function", "function": {
    "name": "time_now", "description": "now", "parameters": {"type": "object", "properties": {}}}}]


def _body_sent(base_url: str, tool_choice, *, stream: bool = False) -> dict:
    """Run one chat/chat_stream call against a fake server; return the JSON body it got."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        if stream:
            sse = 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, text=sse)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": {}})

    prov = OpenAIProvider(base_url=base_url, api_key="test", default_model="deepseek-flash")
    transport = httpx.MockTransport(handler)
    prov._client = lambda: httpx.AsyncClient(transport=transport)  # type: ignore[method-assign]
    msgs = [Message(role="user", content="what time is it")]

    async def go() -> None:
        if stream:
            async for _ in prov.chat_stream(msgs, tools=TOOLS, tool_choice=tool_choice):
                pass
        else:
            await prov.chat(msgs, tools=TOOLS, tool_choice=tool_choice)

    asyncio.run(go())
    return seen


NAMED = {"type": "function", "function": {"name": "time_now"}}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("forced", ["required", NAMED])
def test_forced_tool_on_deepseek_api_disables_thinking(forced, stream):
    body = _body_sent(DEEPSEEK, forced, stream=stream)
    assert body["tool_choice"] == forced
    assert body["thinking"] == {"type": "disabled"}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("choice", [None, "auto", "none"])
def test_unforced_deepseek_request_keeps_thinking(choice, stream):
    assert "thinking" not in _body_sent(DEEPSEEK, choice, stream=stream)


@pytest.mark.parametrize("stream", [False, True])
def test_scheduler_pool_models_keep_required_untouched(stream):
    """deepseek-*-pool through the scheduler keeps tool_choice=required as-is."""
    body = _body_sent(SCHEDULER, "required", stream=stream)
    assert body["tool_choice"] == "required"
    assert "thinking" not in body
