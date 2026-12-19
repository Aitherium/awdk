"""F27 — Multi-turn ``system`` message normalization tests.

Bonsai 2.5 27B's Jinja template raises HTTP 500:
``System message must be at the beginning`` whenever ``role == "system"`` appears
at index > 0 (including Turn 2+ steering nudges, consecutive leading system
blocks, or caller-supplied mid-turn system items).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from adk.agent import AitherAgent
from adk.llm.base import (
    LLMResponse,
    Message,
    StreamChunk,
    normalize_message_objects,
    normalize_system_messages,
)
from adk.steering import queue_steering_message, register_steering_queue, unregister_steering_queue


def _assert_system_only_at_zero(roles: list[str]) -> None:
    assert all(r != "system" for r in roles[1:]), f"non-leading system role found: {roles}"


def test_normalize_system_messages_merges_leading_str_and_demotes_late():
    raw = [
        {"role": "system", "content": "Base prompt."},
        {"role": "system", "content": "Recall block."},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "system", "content": "[STEERING HINT]\ncheck time"},
        {"role": "user", "content": "what time is it?"},
    ]
    out = normalize_system_messages(raw)
    assert [m["role"] for m in out] == ["system", "user", "assistant", "user", "user"]
    assert out[0]["content"] == "Base prompt.\n\nRecall block."
    assert out[3]["content"] == "[STEERING HINT]\ncheck time"
    # Input list is not mutated
    assert raw[1]["role"] == "system"
    assert raw[4]["role"] == "system"


def test_normalize_system_messages_handles_multimodal_list_content():
    raw = [
        {"role": "system", "content": "Base prompt."},
        {"role": "system", "content": [{"type": "text", "text": "Vision instructions."}]},
        {"role": "user", "content": "hi"},
    ]
    out = normalize_system_messages(raw)
    assert [m["role"] for m in out] == ["system", "user"]
    assert out[0]["content"] == [
        {"type": "text", "text": "Base prompt."},
        {"type": "text", "text": "Vision instructions."},
    ]


def test_normalize_message_objects_merges_leading_and_demotes_late():
    msgs = [
        Message(role="system", content="P1"),
        Message(role="system", content="P2"),
        Message(role="user", content="Turn 1"),
        Message(role="assistant", content="Ans 1"),
        Message(role="system", content="[STEERING HINT]"),
        Message(role="user", content="Turn 2"),
    ]
    out = normalize_message_objects(msgs)
    assert [m.role for m in out] == ["system", "user", "assistant", "user", "user"]
    assert out[0].content == "P1\n\nP2"
    assert out[3].content == "[STEERING HINT]"


@pytest.mark.asyncio
async def test_agent_chat_turn2_with_steering_hint_never_sends_nonleading_system():
    recorded_payloads: list[list[Message]] = []

    async def fake_chat(messages, **kwargs):
        recorded_payloads.append(list(messages))
        return LLMResponse(content="It is 12:00.", model="bonsai-2.5", tokens_used=5)

    mock_llm = MagicMock()
    mock_llm.provider_name = "mock"
    mock_llm.chat = AsyncMock(side_effect=fake_chat)

    agent = AitherAgent(name="aither", system_prompt="You are Aither.", llm=mock_llm)
    sid = "f27-turn2-chat"

    # Turn 1
    r1 = await agent.chat("hi", session_id=sid)
    assert r1.content == "It is 12:00."

    # Turn 2 with a mid-turn steering hint injected (which agent.py appends as role="system")
    await register_steering_queue(sid)
    try:
        await queue_steering_message(sid, "hint", "Always use exact clock")
        r2 = await agent.chat("what time is it?", session_id=sid)
        assert r2.content == "It is 12:00."
    finally:
        unregister_steering_queue(sid)

    assert len(recorded_payloads) == 2
    for payload in recorded_payloads:
        roles = [m.role for m in payload]
        _assert_system_only_at_zero(roles)


@pytest.mark.asyncio
async def test_agent_chat_stream_normalizes_history_system_messages():
    recorded_streams: list[list[Message]] = []

    async def fake_stream(messages, **kwargs):
        recorded_streams.append(list(messages))
        yield StreamChunk(content="Streamed answer", done=True, model="bonsai-2.5")

    mock_llm = MagicMock()
    mock_llm.provider_name = "mock"
    mock_llm.chat = AsyncMock(return_value=LLMResponse(content="ok", model="bonsai-2.5", tokens_used=1))
    mock_llm.chat_stream = fake_stream

    agent = AitherAgent(name="aither", system_prompt="You are Aither.", llm=mock_llm, tools=[])
    agent._tools._tools.clear()
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "system", "content": "mid-turn system note"},
    ]
    chunks = []
    async for ch in agent.chat_stream("what time is it?", session_id="f27-stream", history=history):
        chunks.append(ch)
    assert "".join(chunks) == "Streamed answer"
    assert len(recorded_streams) == 1
    _assert_system_only_at_zero([m.role for m in recorded_streams[0]])


@pytest.mark.asyncio
async def test_agent_stream_react_turn2_sends_only_index0_system():
    recorded: list[list[Message]] = []

    async def fake_stream(messages, **kwargs):
        recorded.append(list(messages))
        yield StreamChunk(content="FINAL: Turn 2 ok.", done=True, model="bonsai-2.5")

    mock_llm = MagicMock()
    mock_llm.provider_name = "mock"
    mock_llm.chat = AsyncMock(return_value=LLMResponse(content="ok", model="bonsai-2.5", tokens_used=1))
    mock_llm.chat_stream = fake_stream

    agent = AitherAgent(name="aither", system_prompt="You are Aither.", llm=mock_llm, tools=[])
    agent._tools._tools.clear()
    sid = "f27-react-turn2"
    await agent.memory.add_message(sid, "user", "hi")
    await agent.memory.add_message(sid, "assistant", "hello there")

    events = []

    async def on_ev(ev):
        events.append(ev)

    await agent.stream_react("what time is it?", session_id=sid, on_event=on_ev)

    assert recorded, "expected stream_react to call llm.chat_stream"
    for payload in recorded:
        roles = [m.role for m in payload]
        _assert_system_only_at_zero(roles)
        assert roles[0] == "system"


@pytest.mark.asyncio
async def test_server_v1_chat_completions_plain_normalizes_multiturn_system(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from adk import server as adk_server

    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))

    captured: list[list[Message]] = []

    async def fake_chat(messages, **kwargs):
        captured.append(list(messages))
        return LLMResponse(content="plain ok", model="bonsai-2.5", prompt_tokens=10, completion_tokens=2)

    mock_llm = MagicMock()
    mock_llm.provider_name = "mock"
    mock_llm.chat = AsyncMock(side_effect=fake_chat)
    agent = AitherAgent(name="aither", system_prompt="You are Aither.", llm=mock_llm)

    app = adk_server.create_app(agent=agent)
    client = TestClient(app)
    resp = client.post(
        "/v1/chat/completions",
        json={
            "plain": True,
            "messages": [
                {"role": "system", "content": "Sys 1"},
                {"role": "system", "content": "Sys 2"},
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"},
                {"role": "system", "content": "Late nudge"},
                {"role": "user", "content": "what time is it?"},
            ],
        },
    )
    assert resp.status_code == 200
    assert len(captured) == 1
    roles = [m.role for m in captured[0]]
    _assert_system_only_at_zero(roles)
    assert roles == ["system", "user", "assistant", "user", "user"]
    assert captured[0][0].content == "Sys 1\n\nSys 2"


@pytest.mark.asyncio
async def test_awzeal_provider_normalizes_multiturn_system_messages():
    import json
    import httpx
    from adk.llm.awzeal import AwzealZeroLibcProvider, _build_chatml

    msgs = [
        Message(role="system", content="Sys 1"),
        Message(role="system", content="Sys 2"),
        Message(role="user", content="hi"),
        Message(role="assistant", content="hello"),
        Message(role="system", content="[STEERING HINT]"),
        Message(role="user", content="what time is it?"),
    ]
    chatml = _build_chatml(msgs)
    assert chatml.count("<|im_start|>system\n") == 1
    assert "Sys 1\n\nSys 2" in chatml
    assert "<|im_start|>user\n[STEERING HINT]<|im_end|>" in chatml

    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            seen.append(body)
            return httpx.Response(
                200,
                json={
                    "model": "bonsai2-27b",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                },
            )
        return httpx.Response(404)

    prov = AwzealZeroLibcProvider(
        model="bonsai2-27b",
        endpoint="http://127.0.0.1:8091",
        transport=httpx.MockTransport(handler),
    )
    resp = await prov.chat(msgs)
    assert resp.content == "ok"
    assert len(seen) == 1
    roles = [m["role"] for m in seen[0]["messages"]]
    _assert_system_only_at_zero(roles)
    assert roles == ["system", "user", "assistant", "user", "user"]
    assert seen[0]["messages"][0]["content"] == "Sys 1\n\nSys 2"
