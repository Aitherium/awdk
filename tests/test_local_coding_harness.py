"""Regression tests for local-coding harness reliability in awdk.

Covers two production bugs measured on local reasoning models (DeepSeek V4 Flash,
PrismML/Bonsai 2.5 27B on :8267):

1. OpenAIProvider streaming accumulation + per-chunk idle timeout:
   - Local OpenAI-compatible endpoints stream ``/v1/chat/completions`` and
     reassemble ``delta.tool_calls``, ``delta.content``, ``delta.reasoning_content``
     / ``delta.reasoning``, ``finish_reason``, and trailing ``usage``.
   - Active token generation that exceeds the per-chunk timeout in total wall
     time completes cleanly, while stalled/dead sockets still raise
     ``httpx.ReadTimeout`` promptly.

2. Elimination of mid-turn ``role: "system"`` injection:
   - Strict local Jinja templates (Bonsai/Qwen on llama.cpp / vLLM) reject any
     ``system`` message at index > 0 with HTTP 500.
   - Neither ``AitherAgent.chat()`` (including tool-loop exhaustion, final-turn
     warning, diminishing returns, steering hints, turn-1 steering, finish_reason
     mismatch nudges, and LoopGuard nudges), nor ``AitherAgent.stream_react()``,
     nor ``OpenAIProvider`` message normalization ever emits a non-index-0
     ``system`` message.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from pathlib import Path
from typing import AsyncIterator

import httpx
import pytest
import respx

from adk.agent import AitherAgent, _normalize_messages_for_llm
from adk.llm.base import LLMResponse, Message, StreamChunk, ToolCall
from adk.llm.openai_compat import (
    OpenAIProvider,
    _ToolCallDeltaAccumulator,
    _demote_nonleading_system,
    _is_local_endpoint,
)
from adk.memory import Memory
from adk.steering import queue_steering_message


# ── Helpers ────────────────────────────────────────────────────────────────


class _DelayedSSEStream(httpx.AsyncByteStream):
    """Async byte stream yielding encoded SSE lines with per-line delays."""

    def __init__(self, events: list[tuple[float, str]]):
        self._events = events

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for delay_s, payload in self._events:
            if delay_s > 0:
                await asyncio.sleep(delay_s)
            yield payload.encode("utf-8")


def _sse_chunk(obj: dict) -> str:
    return f"data: {json.dumps(obj)}\n\n"


def _assert_no_nonleading_system(messages: list, label: str = "") -> None:
    """Assert that no message at index >= 1 carries role == 'system'."""
    bad = []
    for idx, m in enumerate(messages):
        role = m["role"] if isinstance(m, dict) else getattr(m, "role", None)
        if idx > 0 and role == "system":
            bad.append((idx, role))
    assert not bad, f"{label}: found non-index-0 system messages: {bad}"


# ── 1. Local endpoint detection & timeout config ───────────────────────────


@pytest.mark.parametrize("url,expected", [
    ("http://127.0.0.1:8267/v1", True),
    ("https://127.0.0.1:8150/v1", True),
    ("http://localhost:8080/v1", True),
    ("http://[::1]:8287/v1", True),
    ("http://192.168.1.112:8000/v1", True),
    ("http://10.0.0.5:8000/v1", True),
    ("http://172.16.4.10:8000/v1", True),
    ("https://aitheros-microscheduler:8150/v1", True),
    ("http://dgx-spark.local:8000/v1", True),
    ("https://api.openai.com/v1", False),
    ("https://api.deepseek.com/v1", False),
    ("https://openrouter.ai/api/v1", False),
    ("https://mcp.aitherium.com/v1", False),
])
def test_is_local_endpoint_classification(url: str, expected: bool):
    assert _is_local_endpoint(url) is expected


def test_client_uses_bounded_connect_timeout_even_when_read_timeout_is_large():
    prov = OpenAIProvider(base_url="http://127.0.0.1:8267/v1", timeout=600.0)
    client = prov._client()
    assert prov._timeout == 600.0
    assert client.timeout.connect == 15.0
    assert client.timeout.read == 600.0


def test_stream_chat_env_and_kwarg_overrides(monkeypatch):
    local = OpenAIProvider(base_url="http://127.0.0.1:8267/v1")
    cloud = OpenAIProvider(base_url="https://api.openai.com/v1")
    monkeypatch.delenv("ADK_OPENAI_STREAM_CHAT", raising=False)
    assert local._should_stream_chat() is True
    assert cloud._should_stream_chat() is False

    monkeypatch.setenv("ADK_OPENAI_STREAM_CHAT", "0")
    assert local._should_stream_chat() is False
    monkeypatch.setenv("ADK_OPENAI_STREAM_CHAT", "1")
    assert cloud._should_stream_chat() is True

    # Explicit constructor kwarg beats env var
    explicit_off = OpenAIProvider(base_url="http://127.0.0.1:8267/v1", stream_chat=False)
    explicit_on = OpenAIProvider(base_url="https://api.openai.com/v1", stream_chat=True)
    assert explicit_off._should_stream_chat() is False
    monkeypatch.setenv("ADK_OPENAI_STREAM_CHAT", "0")
    assert explicit_on._should_stream_chat() is True


# ── 2. Streaming tool-call delta accumulation & per-chunk idle timeout ─────


def test_tool_call_delta_accumulator_merges_multiple_fragmented_calls():
    acc = _ToolCallDeltaAccumulator()
    acc.feed([
        {"index": 0, "id": "call_1", "type": "function", "function": {"name": "file_", "arguments": ""}},
    ])
    acc.feed([
        {"index": 0, "function": {"name": "write", "arguments": '{"path": "a.py",'}},
        {"index": 1, "id": "call_2", "type": "function", "function": {"name": "shell_exec", "arguments": '{"cmd":'}},
    ])
    acc.feed([
        {"index": 0, "function": {"arguments": ' "content": "print(1)"}'}},
        {"index": 1, "function": {"arguments": ' "pytest -q"}'}},
    ])
    calls = acc.as_tool_calls()
    assert len(calls) == 2
    assert calls[0] == ToolCall(id="call_1", name="file_write", arguments={"path": "a.py", "content": "print(1)"})
    assert calls[1] == ToolCall(id="call_2", name="shell_exec", arguments={"cmd": "pytest -q"})


@respx.mock
@pytest.mark.asyncio
async def test_local_chat_streams_and_accumulates_tool_calls_reasoning_and_usage():
    captured_payload: dict = {}
    sse = "".join([
        _sse_chunk({"model": "deepseek-v4-flash", "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "Let me inspect "}, "finish_reason": None}]}),
        _sse_chunk({"model": "deepseek-v4-flash", "choices": [{"index": 0, "delta": {"reasoning_content": "app.py first."}, "finish_reason": None}]}),
        _sse_chunk({"model": "deepseek-v4-flash", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_abc", "type": "function", "function": {"name": "file_write", "arguments": "{\"path\":"}}]}, "finish_reason": None}]}),
        _sse_chunk({"model": "deepseek-v4-flash", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"app.py\",\"content\":\"x=1\"}"}}]}, "finish_reason": None}]}),
        _sse_chunk({"model": "deepseek-v4-flash", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}),
        _sse_chunk({"model": "deepseek-v4-flash", "choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165, "prompt_tokens_details": {"cached_tokens": 80}}}),
        "data: [DONE]\n\n",
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        captured_payload.update(json.loads(request.content))
        return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})

    respx.post("http://127.0.0.1:8267/v1/chat/completions").mock(side_effect=handler)

    prov = OpenAIProvider(base_url="http://127.0.0.1:8267/v1", default_model="deepseek-v4-flash")
    resp = await prov.chat(
        [Message(role="user", content="write app.py")],
        tools=[{"type": "function", "function": {"name": "file_write", "parameters": {}}}],
    )

    assert captured_payload["stream"] is True
    assert captured_payload["stream_options"] == {"include_usage": True}
    assert resp.model == "deepseek-v4-flash"
    assert resp.finish_reason == "tool_calls"
    assert resp.reasoning == "Let me inspect app.py first."
    assert resp.content == ""
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].id == "call_abc"
    assert resp.tool_calls[0].name == "file_write"
    assert resp.tool_calls[0].arguments == {"path": "app.py", "content": "x=1"}
    assert resp.prompt_tokens == 120
    assert resp.completion_tokens == 45
    assert resp.tokens_used == 165
    assert resp.cache_read_tokens == 80
    assert resp.cache_status == "hit"


@pytest.mark.asyncio
async def test_active_streaming_exceeding_idle_timeout_in_total_time_succeeds(monkeypatch):
    """Total generation (~180ms) > chunk_idle_timeout (60ms), but every chunk
    arrives within 25ms, so active generation MUST NOT time out."""
    events = [
        (0.025, _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {"reasoning_content": "step 1; "}, "finish_reason": None}]})),
        (0.025, _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {"reasoning_content": "step 2; "}, "finish_reason": None}]})),
        (0.025, _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "tc1", "type": "function", "function": {"name": "file_edit", "arguments": "{\"path\":"}}]}, "finish_reason": None}]})),
        (0.025, _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"main.py\"}"}}]}, "finish_reason": None}]})),
        (0.025, _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})),
        (0.025, _sse_chunk({"model": "bonsai-2.5-27b", "choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 30, "total_tokens": 80}})),
        (0.025, "data: [DONE]\n\n"),
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_DelayedSSEStream(events),
        )

    prov = OpenAIProvider(
        base_url="http://127.0.0.1:8267/v1",
        default_model="bonsai-2.5-27b",
        chunk_idle_timeout=0.08,
    )
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(prov, "_client", lambda: httpx.AsyncClient(transport=transport))

    t0 = time.monotonic()
    resp = await prov.chat([Message(role="user", content="edit main.py")])
    elapsed = time.monotonic() - t0

    assert elapsed > 0.12, f"expected total stream > chunk_idle_timeout, got {elapsed:.3f}s"
    assert resp.tool_calls == [ToolCall(id="tc1", name="file_edit", arguments={"path": "main.py"})]
    assert resp.reasoning == "step 1; step 2; "
    assert resp.tokens_used == 80


@pytest.mark.asyncio
async def test_stalled_stream_raises_read_timeout_promptly(monkeypatch):
    """A stalled socket that emits one chunk and then goes silent MUST raise
    httpx.ReadTimeout promptly instead of hanging."""
    monkeypatch.setenv("ADK_LLM_MAX_RETRIES", "1")
    events = [
        (0.01, _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {"content": "hel"}, "finish_reason": None}]})),
        (0.50, _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {"content": "lo"}, "finish_reason": "stop"}]})),
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_DelayedSSEStream(events),
        )

    prov = OpenAIProvider(
        base_url="http://127.0.0.1:8267/v1",
        default_model="bonsai-2.5-27b",
        chunk_idle_timeout=0.06,
    )
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(prov, "_client", lambda: httpx.AsyncClient(transport=transport))

    t0 = time.monotonic()
    with pytest.raises(httpx.ReadTimeout, match="idle timeout"):
        await prov.chat([Message(role="user", content="hi")])
    elapsed = time.monotonic() - t0
    assert elapsed < 0.35, f"stalled stream took too long to time out: {elapsed:.3f}s"


@respx.mock
@pytest.mark.asyncio
async def test_local_chat_strips_stream_options_on_400_and_succeeds():
    """Servers that reject unknown ``stream_options`` with 400 retry cleanly once."""
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_payloads.append(body)
        if "stream_options" in body:
            return httpx.Response(400, json={"error": "unknown field: stream_options"})
        sse = (
            _sse_chunk({"model": "local", "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]})
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})

    respx.post("http://127.0.0.1:8080/v1/chat/completions").mock(side_effect=handler)
    prov = OpenAIProvider(base_url="http://127.0.0.1:8080/v1", default_model="local")
    resp = await prov.chat([Message(role="user", content="ping")])

    assert resp.content == "ok"
    assert len(seen_payloads) == 2
    assert "stream_options" in seen_payloads[0]
    assert "stream_options" not in seen_payloads[1]


@respx.mock
@pytest.mark.asyncio
async def test_local_chat_handles_non_sse_json_fallback():
    """If a local endpoint ignores stream=True and answers application/json, chat() still works."""
    respx.post("http://127.0.0.1:8080/v1/chat/completions").mock(
        return_value=httpx.Response(200, json={
            "model": "local",
            "choices": [{"message": {"role": "assistant", "content": "plain json"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        })
    )
    prov = OpenAIProvider(base_url="http://127.0.0.1:8080/v1", default_model="local")
    resp = await prov.chat([Message(role="user", content="hi")])
    assert resp.content == "plain json"
    assert resp.tokens_used == 7


@respx.mock
@pytest.mark.asyncio
async def test_local_chat_supports_aitheros_typed_sse_on_microscheduler():
    sse = (
        'event: thinking\n'
        'data: {"type":"thinking","t":"checking..."}\n\n'
        'event: token\n'
        'data: {"type":"token","t":"Hello "}\n\n'
        'event: token\n'
        'data: {"type":"token","t":"world"}\n\n'
        'event: complete\n'
        'data: {"type":"complete","model":"bonsai2-27b"}\n\n'
    )
    respx.post("http://127.0.0.1:8150/v1/chat/completions").mock(
        return_value=httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})
    )
    prov = OpenAIProvider(base_url="http://127.0.0.1:8150/v1", default_model="bonsai2-27b")
    resp = await prov.chat([Message(role="user", content="hi")])
    assert resp.content == "Hello world"
    assert resp.reasoning == "checking..."


@respx.mock
@pytest.mark.asyncio
async def test_chat_stream_accumulates_tool_calls_and_handles_empty_usage_choices():
    sse = "".join([
        _sse_chunk({"model": "bonsai", "choices": [{"index": 0, "delta": {"reasoning_content": "plan"}, "finish_reason": None}]}),
        _sse_chunk({"model": "bonsai", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "file_read", "arguments": "{\"path\":"}}]}, "finish_reason": None}]}),
        _sse_chunk({"model": "bonsai", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"a.py\"}"}}]}, "finish_reason": None}]}),
        _sse_chunk({"model": "bonsai", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}),
        _sse_chunk({"model": "bonsai", "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18}}),
        "data: [DONE]\n\n",
    ])
    respx.post("http://127.0.0.1:8267/v1/chat/completions").mock(
        return_value=httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})
    )
    prov = OpenAIProvider(base_url="http://127.0.0.1:8267/v1", default_model="bonsai")
    chunks = [c async for c in prov.chat_stream([Message(role="user", content="read a.py")])]

    # Reasoning must NOT be promoted to content when a tool call was emitted
    assert "".join(c.content for c in chunks) == ""
    call_chunks = [c for c in chunks if c.tool_calls]
    assert len(call_chunks) == 1
    assert call_chunks[0].done is True
    assert call_chunks[0].finish_reason == "tool_calls"
    assert call_chunks[0].tool_calls == [ToolCall(id="c1", name="file_read", arguments={"path": "a.py"})]


# ── 3. Zero non-index-0 system messages (agent.py + openai_compat.py) ──────


def test_demote_nonleading_system_handles_none_and_multimodal_leading_systems():
    out = _demote_nonleading_system([
        {"role": "system", "content": None},
        {"role": "system", "content": "base instructions"},
        {"role": "system", "content": [{"type": "text", "text": "extra"}]},
        {"role": "user", "content": "hi"},
        {"role": "system", "content": "mid-turn guidance"},
    ])
    _assert_no_nonleading_system(out, "_demote_nonleading_system")
    assert out[0]["role"] == "system"
    assert out[-1]["role"] == "user"
    assert out[-1]["content"] == "mid-turn guidance"


def test_normalize_messages_for_llm_eliminates_all_nonleading_systems():
    msgs = [
        Message(role="system", content="base"),
        Message(role="system", content="extra context"),
        Message(role="user", content="start"),
        Message(role="assistant", content="working"),
        Message(role="system", content="[STEERING HINT]\ncheck tests"),
        Message(role="user", content="[TOOL BUDGET EXHAUSTED] wrap up"),
    ]
    out = _normalize_messages_for_llm(msgs)
    _assert_no_nonleading_system(out, "_normalize_messages_for_llm")
    assert out[0].role == "system"
    assert "base" in out[0].content and "extra context" in out[0].content
    # Mid-turn system demoted to user and merged with adjacent user guidance
    assert [m.role for m in out] == ["system", "user", "assistant", "user"]
    assert "[STEERING HINT]" in out[-1].content
    assert "[TOOL BUDGET EXHAUSTED]" in out[-1].content


class _RecordingLLM:
    provider_name = "recording"
    model = "bonsai-2.5-27b"

    def __init__(self, replies: list[LLMResponse], default: LLMResponse):
        self._replies = list(replies)
        self._default = default
        self.calls: list[list[Message]] = []

    async def chat(self, messages: list[Message], **kwargs) -> LLMResponse:
        # Snapshot roles & content immediately (the loop mutates the list later)
        snap = [Message(role=m.role, content=m.content, tool_calls=m.tool_calls, tool_call_id=m.tool_call_id)
                for m in messages]
        self.calls.append(snap)
        if self._replies:
            return self._replies.pop(0)
        return self._default


@pytest.mark.asyncio
async def test_agent_react_loop_never_emits_nonleading_system_through_ceiling_and_nudges(tmp_path):
    """Exercise turn-1 steering, diminishing returns, steering hints, LoopGuard
    nudges, FINAL TOOL ITERATION, and TOOL BUDGET EXHAUSTED forced synthesis."""
    sid = f"local-coding-{uuid.uuid4().hex}"
    call_n = {"n": 0}

    # Turn 1: prose-only on an action prompt -> triggers _TOOL_STEERING_MSG
    # Turns 2..5: repeated/distinct tool calls -> triggers diminishing returns,
    #             LoopGuard WARN/BLOCK, FINAL TOOL ITERATION, and TOOL BUDGET EXHAUSTED
    replies = [
        LLMResponse(content="I will read the file soon.", model="bonsai", tokens_used=20, completion_tokens=10, finish_reason="stop"),
        LLMResponse(content="", model="bonsai", tokens_used=20, completion_tokens=10, finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="c1", name="probe", arguments={"q": "same"})]),
        LLMResponse(content="", model="bonsai", tokens_used=20, completion_tokens=10, finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="c2", name="probe", arguments={"q": "same"})]),
        LLMResponse(content="", model="bonsai", tokens_used=20, completion_tokens=10, finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="c3", name="probe", arguments={"q": "same"})]),
        LLMResponse(content="", model="bonsai", tokens_used=20, completion_tokens=10, finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="c4", name="probe", arguments={"q": "other"})]),
        LLMResponse(content="", model="bonsai", tokens_used=20, completion_tokens=10, finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="c5", name="probe", arguments={"q": "five"})]),
        LLMResponse(content="", model="bonsai", tokens_used=20, completion_tokens=10, finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="c6", name="probe", arguments={"q": "six"})]),
        LLMResponse(content="", model="bonsai", tokens_used=20, completion_tokens=10, finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="c7", name="probe", arguments={"q": "seven"})]),
        LLMResponse(content="", model="bonsai", tokens_used=20, completion_tokens=10, finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="c8", name="probe", arguments={"q": "eight"})]),
        LLMResponse(content="Final synthesis after budget.", model="bonsai", tokens_used=40, completion_tokens=20, finish_reason="stop"),
    ]
    llm = _RecordingLLM(replies, default=replies[-1])
    memory = Memory(db_path=tmp_path / "mem.db", agent_name="coder")
    agent = AitherAgent("coder", llm=llm, memory=memory, builtin_tools=False, system_prompt="You are a coder.")
    agent._graph = None
    agent._safety = None

    @agent.tool(name="probe", description="Inspect a file")
    async def _probe(q: str = "") -> str:
        call_n["n"] += 1
        if call_n["n"] == 1:
            await queue_steering_message(sid, "hint", "Focus on tests.")
        return json.dumps({"ok": True, "q": q})

    # Include a stray mid-conversation system message in explicit history too!
    history = [
        {"role": "user", "content": "earlier question"},
        {"role": "system", "content": "stray mid-history system"},
        {"role": "assistant", "content": "earlier answer"},
    ]
    resp = await agent.chat("read and fix the file", history=history, session_id=sid, effort=1)

    assert resp.finish_reason == "max_tool_loops"
    assert len(llm.calls) == 9  # 8 loop iterations (effort=1 ceiling) + 1 forced synthesis
    for idx, call_msgs in enumerate(llm.calls):
        _assert_no_nonleading_system(call_msgs, f"LLM call #{idx + 1}")
        assert call_msgs[0].role == "system"

    all_user_text = "\n".join(
        str(m.content) for call in llm.calls for m in call if m.role == "user"
    )
    assert "You have tools available." in all_user_text
    assert "[STEERING HINT]" in all_user_text
    assert "[DIMINISHING RETURNS]" in all_user_text
    assert "[FINAL TOOL ITERATION]" in all_user_text
    assert "[TOOL BUDGET EXHAUSTED]" in all_user_text


@pytest.mark.asyncio
async def test_agent_finish_reason_mismatch_nudge_uses_user_role(tmp_path):
    """finish_reason='tool_calls' with prose-only text must nudge with role='user'."""
    replies = [
        LLMResponse(content="I'll run probe now.", model="bonsai", tokens_used=15, finish_reason="tool_calls", tool_calls=[]),
        LLMResponse(content="Done.", model="bonsai", tokens_used=15, finish_reason="stop", tool_calls=[]),
    ]
    llm = _RecordingLLM(replies, default=replies[-1])
    memory = Memory(db_path=tmp_path / "m2.db", agent_name="coder2")
    agent = AitherAgent("coder2", llm=llm, memory=memory, builtin_tools=False, system_prompt="Coder")
    agent._graph = None
    agent._safety = None

    @agent.tool(name="probe", description="Probe")
    async def _probe(q: str = "") -> str:
        return "ok"

    resp = await agent.chat("check status", effort=1)
    assert resp.content == "Done."
    assert len(llm.calls) == 2
    for idx, call_msgs in enumerate(llm.calls):
        _assert_no_nonleading_system(call_msgs, f"mismatch call #{idx + 1}")
    assert any(
        m.role == "user" and "structured tool call" in str(m.content)
        for m in llm.calls[1]
    )


@pytest.mark.asyncio
async def test_stream_react_merges_leading_context_blocks_into_single_index0_system():
    seen: list[list[Message]] = []

    async def _stream(messages, *a, **k):
        seen.append([Message(role=m.role, content=m.content) for m in messages])
        yield StreamChunk(content="FINAL: all good", done=True, model="bonsai")

    class _FakeCrystal:
        telemetry = {"degraded": []}
        last_recall = {}

        async def recall_block(self, message, exclude=(), max_chars=None):
            return "[FACTS]\n- unrelated archived fact about servers"

        async def crystallize(self, text):
            return None

    class _FakeNeurons:
        last_fired = []

        async def gather_context(self, message, **kw):
            return "[NEURONS] uptime 10h"

    llm = _RecordingLLM([], default=LLMResponse(content="ok", model="bonsai"))
    llm.chat_stream = _stream  # type: ignore[attr-defined]
    agent = AitherAgent("sr", llm=llm, builtin_tools=False, system_prompt="IDENTITY")
    agent.crystal = _FakeCrystal()
    agent._auto_neurons = _FakeNeurons()

    resp = await agent.stream_react("hello there", on_event=lambda e: None, max_steps=2)
    assert resp.content == "all good"
    assert seen
    _assert_no_nonleading_system(seen[0], "stream_react")
    assert seen[0][0].role == "system"
    assert "IDENTITY" in seen[0][0].content
    assert "[NEURONS]" in "\n".join(str(m.content) for m in seen[0])


@respx.mock
@pytest.mark.asyncio
async def test_end_to_end_strict_bonsai_jinja_server_accepts_full_tool_ceiling_synthesis(tmp_path):
    """End-to-end proof: real AitherAgent + real OpenAIProvider(:8267) against
    a strict Bonsai/Qwen Jinja server that returns HTTP 500 on ANY non-index-0
    system message, driven past its tool ceiling into forced synthesis."""
    turn = {"n": 0}
    seen_roles_per_request: list[list[str]] = []

    def strict_bonsai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        msgs = body.get("messages", [])
        roles = [m.get("role") for m in msgs]
        seen_roles_per_request.append(roles)
        # Replicate Bonsai/Qwen llama.cpp Jinja template check verbatim:
        for idx, role in enumerate(roles):
            if idx > 0 and role == "system":
                return httpx.Response(
                    500,
                    json={"error": {"message": "System message must be at the beginning", "type": "server_error"}},
                )
        turn["n"] += 1
        assert body.get("stream") is True, "local :8267 endpoint should stream"
        if turn["n"] <= 8:
            sse = "".join([
                _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": f"tc_{turn['n']}", "type": "function", "function": {"name": "read_step", "arguments": json.dumps({"n": turn["n"]})}}]}, "finish_reason": None}]}),
                _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}),
                _sse_chunk({"model": "bonsai-2.5-27b", "choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 12, "total_tokens": 62}}),
                "data: [DONE]\n\n",
            ])
        else:
            sse = "".join([
                _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {"content": "Completed 8 steps; synthesis complete."}, "finish_reason": None}]}),
                _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
                _sse_chunk({"model": "bonsai-2.5-27b", "choices": [], "usage": {"prompt_tokens": 80, "completion_tokens": 10, "total_tokens": 90}}),
                "data: [DONE]\n\n",
            ])
        return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})

    respx.post("http://127.0.0.1:8267/v1/chat/completions").mock(side_effect=strict_bonsai_handler)

    prov = OpenAIProvider(base_url="http://127.0.0.1:8267/v1", default_model="bonsai-2.5-27b")
    memory = Memory(db_path=tmp_path / "e2e.db", agent_name="bonsai-coder")
    agent = AitherAgent("bonsai-coder", llm=prov, memory=memory, builtin_tools=False, system_prompt="You are a coder.")
    agent._graph = None
    agent._safety = None

    @agent.tool(name="read_step", description="Read step")
    async def _read_step(n: int = 0) -> str:
        return json.dumps({"step": n, "status": "ok"})

    resp = await agent.chat("run all steps", effort=1)

    assert resp.finish_reason == "max_tool_loops"
    assert "synthesis complete" in resp.content
    assert len(seen_roles_per_request) == 9  # 8 tool turns + 1 forced synthesis
    for roles in seen_roles_per_request:
        assert roles[0] == "system"
        assert "system" not in roles[1:], f"non-index-0 system reached wire: {roles}"


def test_agent_source_has_no_midturn_append_system_message():
    """Source regression guard: agent.py must never append a mid-turn system message."""
    agent_py = Path(__file__).resolve().parents[1] / "adk" / "agent.py"
    src = agent_py.read_text(encoding="utf-8")
    matches = re.findall(r"messages\.append\(\s*Message\(\s*role\s*=\s*['\"]system['\"]", src)
    assert not matches, f"Found mid-turn messages.append(Message(role='system', ...)) in agent.py: {matches}"


# ── 4. Generous tool-turn max_tokens, HTTP-200 SSE error frames, priority headers ──


@respx.mock
@pytest.mark.asyncio
async def test_openai_provider_default_max_tokens_scales_for_tool_turns(monkeypatch):
    """Plain chat keeps 4096 default; tool-calling turns default to 8192 (overridable)."""
    monkeypatch.delenv("ADK_LLM_MAX_TOKENS", raising=False)
    seen_max_tokens: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_max_tokens.append(body["max_tokens"])
        return httpx.Response(200, json={
            "model": "m",
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {},
        })

    respx.post("https://api.openai.com/v1/chat/completions").mock(side_effect=handler)
    prov = OpenAIProvider(api_key="sk-test", default_model="m")

    await prov.chat([Message(role="user", content="hi")])
    await prov.chat(
        [Message(role="user", content="write code")],
        tools=[{"type": "function", "function": {"name": "write_file", "parameters": {}}}],
    )
    await prov.chat(
        [Message(role="user", content="short")],
        tools=[{"type": "function", "function": {"name": "write_file", "parameters": {}}}],
        max_tokens=2048,
    )
    monkeypatch.setenv("ADK_LLM_MAX_TOKENS", "12288")
    await prov.chat([Message(role="user", content="env override")])

    assert seen_max_tokens == [4096, 8192, 2048, 12288]


@pytest.mark.asyncio
async def test_agent_passes_8192_max_tokens_for_tool_turns_and_honors_overrides(tmp_path, monkeypatch):
    monkeypatch.delenv("ADK_TOOL_MAX_TOKENS", raising=False)
    monkeypatch.delenv("ADK_LLM_MAX_TOKENS", raising=False)
    seen_kwargs: list[dict] = []

    class _KwargSpyLLM:
        provider_name = "spy"
        model = "deepseek-v4-flash"

        async def chat(self, messages, **kwargs):
            seen_kwargs.append(dict(kwargs))
            return LLMResponse(content="done", model="deepseek-v4-flash", finish_reason="stop")

    memory = Memory(db_path=tmp_path / "mt.db", agent_name="mt")
    agent = AitherAgent("mt", llm=_KwargSpyLLM(), memory=memory, builtin_tools=False, system_prompt="Coder")
    agent._graph = None
    agent._safety = None

    @agent.tool(name="write_file", description="Write a file")
    def _write_file(path: str, content: str) -> str:
        return "ok"

    await agent.chat("hello", effort=5)
    assert seen_kwargs[-1]["max_tokens"] == 16384

    monkeypatch.setenv("ADK_TOOL_MAX_TOKENS", "24576")
    await agent.chat("hello", effort=5)
    assert seen_kwargs[-1]["max_tokens"] == 24576

    await agent.chat("hello", effort=5, max_tokens=3072)
    assert seen_kwargs[-1]["max_tokens"] == 3072


@respx.mock
@pytest.mark.asyncio
async def test_sse_http_200_error_frame_without_type_raises_in_chat_and_chat_stream():
    """HTTP-200 SSE frames like {"error": {...}, "object": "error"} (no "type")
    must raise instead of silently returning empty content + finish_reason="stop"."""
    err_sse = 'data: {"error": {"message": "All slots busy", "code": 503}, "object": "error"}\n\n'
    respx.post("http://127.0.0.1:8150/v1/chat/completions").mock(
        return_value=httpx.Response(200, text=err_sse, headers={"Content-Type": "text/event-stream"})
    )
    prov = OpenAIProvider(base_url="http://127.0.0.1:8150/v1", default_model="bonsai2-27b")

    with pytest.raises(RuntimeError, match="All slots busy"):
        await prov.chat([Message(role="user", content="hi")])

    with pytest.raises(RuntimeError, match="All slots busy"):
        _ = [c async for c in prov.chat_stream([Message(role="user", content="hi")])]


@respx.mock
@pytest.mark.asyncio
async def test_sse_http_200_context_overflow_frame_raises_context_overflow_error():
    from adk.llm.openai_compat import ContextOverflowError

    err_sse = (
        'data: {"error": {"message": "request (18000 tokens) exceeds the available context size (16384 tokens)"}, '
        '"object": "error"}\n\n'
    )
    respx.post("http://127.0.0.1:8098/v1/chat/completions").mock(
        return_value=httpx.Response(200, text=err_sse, headers={"Content-Type": "text/event-stream"})
    )
    prov = OpenAIProvider(base_url="http://127.0.0.1:8098/v1", default_model="aither-zeal-27b-5090")

    with pytest.raises(ContextOverflowError) as ei:
        await prov.chat([Message(role="user", content="huge prompt")])
    assert ei.value.requested_tokens == 18000
    assert ei.value.limit_tokens == 16384


@respx.mock
@pytest.mark.asyncio
async def test_priority_headers_sent_on_local_endpoints_only_and_configurable(monkeypatch):
    monkeypatch.delenv("ADK_LLM_PRIORITY", raising=False)
    monkeypatch.delenv("ADK_SCHEDULER_METADATA", raising=False)

    local_caps: list[tuple[dict[str, str], dict]] = []

    def local_handler(request: httpx.Request) -> httpx.Response:
        local_caps.append((dict(request.headers), json.loads(request.content)))
        sse = (
            _sse_chunk({"model": "m", "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]})
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})

    respx.post("http://127.0.0.1:8098/v1/chat/completions").mock(side_effect=local_handler)
    respx.post("http://127.0.0.1:8150/v1/chat/completions").mock(side_effect=local_handler)

    # Default on local :8098 -> interactive + caller priority 0
    prov_zeal = OpenAIProvider(base_url="http://127.0.0.1:8098/v1", default_model="m")
    await prov_zeal.chat([Message(role="user", content="hi")])
    hdrs, body = local_caps[-1]
    assert hdrs.get("x-priority") == "interactive"
    assert hdrs.get("x-caller-priority") == "0"
    assert "metadata" not in body  # non-8150 does not get scheduler metadata

    # Default on MicroScheduler :8150 -> interactive headers + metadata.priority="user"
    prov_sched = OpenAIProvider(base_url="http://127.0.0.1:8150/v1", default_model="m")
    await prov_sched.chat([Message(role="user", content="hi")])
    hdrs, body = local_caps[-1]
    assert hdrs.get("x-priority") == "interactive"
    assert hdrs.get("x-caller-priority") == "0"
    assert body.get("metadata", {}).get("priority") == "user"

    # Per-call priority override -> background (caller 2)
    await prov_zeal.chat([Message(role="user", content="bg")], priority="background")
    hdrs, _ = local_caps[-1]
    assert hdrs.get("x-priority") == "background"
    assert hdrs.get("x-caller-priority") == "2"

    # Env ADK_LLM_PRIORITY=off suppresses priority headers
    monkeypatch.setenv("ADK_LLM_PRIORITY", "off")
    await prov_zeal.chat([Message(role="user", content="no prio")])
    hdrs, _ = local_caps[-1]
    assert "x-priority" not in hdrs
    assert "x-caller-priority" not in hdrs

    # Cloud endpoints NEVER get X-Priority / X-Caller-Priority even with ADK_LLM_PRIORITY=interactive
    monkeypatch.setenv("ADK_LLM_PRIORITY", "interactive")
    cloud_hdrs: dict[str, str] = {}

    def cloud_handler(request: httpx.Request) -> httpx.Response:
        cloud_hdrs.update(dict(request.headers))
        return httpx.Response(200, json={
            "model": "gpt-4o-mini",
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {},
        })

    respx.post("https://api.openai.com/v1/chat/completions").mock(side_effect=cloud_handler)
    prov_cloud = OpenAIProvider(base_url="https://api.openai.com/v1", api_key="sk-test", priority="interactive")
    await prov_cloud.chat([Message(role="user", content="hi")])
    assert "x-priority" not in cloud_hdrs
    assert "x-caller-priority" not in cloud_hdrs


# ── 5. Read-only dedup, graph/neuron dedup, sampling/reasoning_budget, reasoning recovery ──


@pytest.mark.asyncio
async def test_chat_caches_unchanged_readonly_tool_calls_and_invalidates_on_write(tmp_path):
    """Exact repeated read-only tool calls return a short pointer until a write/exec
    tool runs; writes invalidate the cache so subsequent reads see fresh data."""
    file_state = {"content": "v1: " + ("x" * 600)}
    read_execs = {"n": 0}

    replies = [
        LLMResponse(content="", model="m", finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="c1", name="read_file", arguments={"path": "cache.py"})]),
        # Exact repeat with no intervening write -> must be served from cache!
        LLMResponse(content="", model="m", finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="c2", name="read_file", arguments={"path": "cache.py"})]),
        # State-changing write -> invalidates read cache
        LLMResponse(content="", model="m", finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="c3", name="write_file", arguments={"path": "cache.py", "content": "v2: fixed"})]),
        # Read after write -> must re-execute and see v2!
        LLMResponse(content="", model="m", finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="c4", name="read_file", arguments={"path": "cache.py"})]),
        LLMResponse(content="Fixed cache.py.", model="m", finish_reason="stop"),
    ]
    llm = _RecordingLLM(replies, default=replies[-1])
    memory = Memory(db_path=tmp_path / "rc.db", agent_name="rc")
    agent = AitherAgent("rc", llm=llm, memory=memory, builtin_tools=False, system_prompt="Coder")
    agent._graph = None
    agent._safety = None

    @agent.tool(name="read_file", description="Read file")
    def _read_file(path: str) -> str:
        read_execs["n"] += 1
        return file_state["content"]

    @agent.tool(name="write_file", description="Write file")
    def _write_file(path: str, content: str) -> str:
        file_state["content"] = content
        return "ok"

    resp = await agent.chat("fix cache.py", effort=5)

    assert resp.content == "Fixed cache.py."
    assert read_execs["n"] == 2, f"expected 2 real reads (initial + post-write), got {read_execs['n']}"
    assert "read_file[cached]" in resp.tool_calls_made
    # Inspect the tool result message for c2 (cached) vs c4 (fresh post-write)
    final_msgs = llm.calls[-1]
    tool_msgs = {m.tool_call_id: m.content for m in final_msgs if m.role == "tool"}
    assert "[CACHED" in str(tool_msgs["c2"])
    assert "v1:" not in str(tool_msgs["c2"])
    assert tool_msgs["c4"] == "v2: fixed"


@pytest.mark.asyncio
async def test_chat_deduplicates_memory_graph_and_knowledge_graph_blocks(tmp_path):
    """Repeated task prompts recalled from GraphMemory + AutoNeuronFire must be
    deduplicated across both blocks so Turn 1 isn't bloated with 6-12 copies."""
    from types import SimpleNamespace

    repeated_prompt = (
        "Complete the following task. Use available tools as needed.\n\n"
        "Task: Fix the bugs in cache.py and store.py in this workspace. "
        "Ensure TTL expiration updates size accurately."
    )

    class _FakeGraph:
        async def search(self, query, limit=6, intent_type=None):
            return [
                SimpleNamespace(label=f"session:{i}", content=repeated_prompt, metadata={})
                for i in range(5)
            ] + [SimpleNamespace(label="fact:1", content="Use monotonic clock for TTL tests.", metadata={})]

        async def ingest_conversation(self, sid, msgs):
            return None

    class _FakeNeurons:
        async def gather_context(self, message):
            return (
                "[KNOWLEDGE GRAPH]\n"
                f"- session:a: {repeated_prompt[:110]}\n"
                f"- session:b: {repeated_prompt[:110]}\n"
                "[LIVE STATUS]\n"
                "- workspace: clean"
            )

    llm = _RecordingLLM([LLMResponse(content="done", model="m", finish_reason="stop")],
                        default=LLMResponse(content="done", model="m", finish_reason="stop"))
    memory = Memory(db_path=tmp_path / "gd.db", agent_name="gd")
    agent = AitherAgent("gd", llm=llm, memory=memory, builtin_tools=False, system_prompt="Coder")
    agent._graph = _FakeGraph()
    agent._auto_neurons = _FakeNeurons()
    agent._safety = None

    await agent.chat("fix cache.py", effort=5)
    turn_content = "\n".join(str(m.content) for m in llm.calls[0])
    assert turn_content.count("Fix the bugs in cache.py and store.py") == 1
    assert "Use monotonic clock for TTL tests." in turn_content
    assert "[KNOWLEDGE GRAPH]" not in turn_content  # all its bullets were duplicates -> header dropped
    assert "[LIVE STATUS]" in turn_content
    assert "workspace: clean" in turn_content


@respx.mock
@pytest.mark.asyncio
async def test_local_sampling_and_reasoning_budget_forwarding_and_cloud_isolation(monkeypatch):
    monkeypatch.setenv("ADK_LLM_TEMPERATURE", "0.2")
    monkeypatch.setenv("ADK_LLM_PRESENCE_PENALTY", "0.6")
    monkeypatch.setenv("ADK_LLM_REASONING_BUDGET", "2048")

    local_payloads: list[dict] = []

    def local_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        local_payloads.append(body)
        sse = (
            _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]})
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})

    respx.post("http://127.0.0.1:8098/v1/chat/completions").mock(side_effect=local_handler)
    prov_local = OpenAIProvider(
        base_url="http://127.0.0.1:8098/v1",
        default_model="bonsai-2.5-27b",
        ctk_by_model={"bonsai": {"enable_thinking": False}},
    )
    await prov_local.chat([Message(role="user", content="code")])
    p0 = local_payloads[-1]
    assert p0["temperature"] == 0.2
    assert p0["presence_penalty"] == 0.6
    assert p0["reasoning_budget"] == 2048
    # Positive reasoning_budget must not be contradicted by static enable_thinking=False
    assert "chat_template_kwargs" not in p0

    # Cloud endpoint NEVER receives reasoning_budget
    cloud_payloads: list[dict] = []

    def cloud_handler(request: httpx.Request) -> httpx.Response:
        cloud_payloads.append(json.loads(request.content))
        return httpx.Response(200, json={
            "model": "gpt-4o-mini",
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {},
        })

    respx.post("https://api.openai.com/v1/chat/completions").mock(side_effect=cloud_handler)
    prov_cloud = OpenAIProvider(base_url="https://api.openai.com/v1", api_key="sk-test")
    await prov_cloud.chat([Message(role="user", content="hi")])
    assert "reasoning_budget" not in cloud_payloads[-1]
    assert cloud_payloads[-1]["temperature"] == 0.2
    assert cloud_payloads[-1]["presence_penalty"] == 0.6


@respx.mock
@pytest.mark.asyncio
async def test_local_chat_strips_reasoning_budget_on_400_and_retries():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if "reasoning_budget" in body:
            return httpx.Response(400, json={"error": "unknown field: reasoning_budget"})
        sse = (
            _sse_chunk({"model": "local", "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]})
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})

    respx.post("http://127.0.0.1:8080/v1/chat/completions").mock(side_effect=handler)
    prov = OpenAIProvider(base_url="http://127.0.0.1:8080/v1", default_model="local")
    resp = await prov.chat([Message(role="user", content="hi")], reasoning_budget=1024)
    assert resp.content == "ok"
    assert len(seen) == 2
    assert seen[0]["reasoning_budget"] == 1024
    assert "reasoning_budget" not in seen[1]


@pytest.mark.asyncio
async def test_agent_recovers_from_reasoning_only_length_exhaustion_with_user_nudge(tmp_path):
    """When a reasoning model spends its entire max_tokens inside reasoning_content
    (finish_reason='length', tool_calls=[], content==reasoning), AitherAgent must
    nudge once with role='user' so it invokes its tool instead of exiting with writes=0."""
    thought = "Let me analyze cron expressions step by step... " * 10
    wrote = {"done": False}
    replies = [
        LLMResponse(content=thought, reasoning=thought, model="deepseek-v4-flash",
                    tokens_used=4096, completion_tokens=4096, finish_reason="length", tool_calls=[]),
        LLMResponse(content="", reasoning="writing cron.py", model="deepseek-v4-flash",
                    tokens_used=200, completion_tokens=80, finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="w1", name="write_file", arguments={"path": "cron.py", "content": "ok"})]),
        LLMResponse(content="Updated cron.py.", model="deepseek-v4-flash",
                    tokens_used=50, completion_tokens=20, finish_reason="stop"),
    ]
    llm = _RecordingLLM(replies, default=replies[-1])
    memory = Memory(db_path=tmp_path / "rr.db", agent_name="rr")
    agent = AitherAgent("rr", llm=llm, memory=memory, builtin_tools=False, system_prompt="Coder")
    agent._graph = None
    agent._safety = None

    @agent.tool(name="write_file", description="Write a file")
    def _write_file(path: str, content: str) -> str:
        wrote["done"] = True
        return "ok"

    resp = await agent.chat("fix cron.py", effort=5)
    assert wrote["done"] is True
    assert resp.content == "Updated cron.py."
    assert len(llm.calls) == 3
    for idx, call_msgs in enumerate(llm.calls):
        _assert_no_nonleading_system(call_msgs, f"reasoning recovery call #{idx + 1}")
    assert any(
        m.role == "user" and "[REASONING BUDGET EXHAUSTED]" in str(m.content)
        for m in llm.calls[1]
    )


# ── 6. Effort-autoscaling bridge, auto-effort, and verify-fix escalation ──


def test_openai_provider_effort_to_reasoning_budget_and_output_reserve():
    from adk.llm import LLMRouter
    from adk.llm.openai_compat import _effort_to_reasoning_budget

    prov = OpenAIProvider(base_url="http://127.0.0.1:8098/v1", default_model="aither-zeal-27b-5090")
    assert prov.accepts_effort is True
    assert LLMRouter._effort_kw(prov, 8) == {"effort": 8}

    assert _effort_to_reasoning_budget(1, 8192) == 0
    assert _effort_to_reasoning_budget(2, 8192) == 0
    assert _effort_to_reasoning_budget(4, 8192) == 384
    assert _effort_to_reasoning_budget(6, 8192) == 768
    assert _effort_to_reasoning_budget(8, 8192) == 1280
    assert _effort_to_reasoning_budget(10, 8192) == 2048
    # Always reserves >= 2048 output tokens below max_tokens
    assert _effort_to_reasoning_budget(10, 4096) == 2048
    assert _effort_to_reasoning_budget(8, 3000) == 952
    assert _effort_to_reasoning_budget(10, 2500) == 452


@respx.mock
@pytest.mark.asyncio
async def test_effort_scales_local_reasoning_budget_and_never_leaks_to_cloud(monkeypatch):
    monkeypatch.delenv("ADK_LLM_REASONING_BUDGET", raising=False)
    monkeypatch.delenv("ADK_CHAT_TEMPLATE_KWARGS", raising=False)

    local_payloads: list[dict] = []

    def local_handler(request: httpx.Request) -> httpx.Response:
        local_payloads.append(json.loads(request.content))
        sse = (
            _sse_chunk({"model": "aither-zeal-27b-5090", "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]})
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})

    respx.post("http://127.0.0.1:8098/v1/chat/completions").mock(side_effect=local_handler)
    prov = OpenAIProvider(base_url="http://127.0.0.1:8098/v1", default_model="aither-zeal-27b-5090")
    tools = [{"type": "function", "function": {"name": "write_file", "parameters": {}}}]

    # L2 -> reasoning_budget=0 + enable_thinking=False
    await prov.chat([Message(role="user", content="hi")], effort=2)
    assert local_payloads[-1]["reasoning_budget"] == 0
    assert local_payloads[-1]["chat_template_kwargs"]["enable_thinking"] is False

    # L6 with tools (max_tokens=8192) -> reasoning_budget=768
    await prov.chat([Message(role="user", content="fix bug")], tools=tools, effort=6)
    assert local_payloads[-1]["reasoning_budget"] == 768

    # L8 with tools (max_tokens=8192) -> reasoning_budget=1280
    await prov.chat([Message(role="user", content="refactor")], tools=tools, effort=8)
    assert local_payloads[-1]["reasoning_budget"] == 1280

    # L10 with tools (max_tokens=8192) -> reasoning_budget=2048
    await prov.chat([Message(role="user", content="hard bug")], tools=tools, effort=10)
    assert local_payloads[-1]["reasoning_budget"] == 2048

    # Cloud endpoint with effort=9 NEVER sends reasoning_budget
    cloud_payloads: list[dict] = []

    def cloud_handler(request: httpx.Request) -> httpx.Response:
        cloud_payloads.append(json.loads(request.content))
        return httpx.Response(200, json={
            "model": "gpt-4o",
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {},
        })

    respx.post("https://api.openai.com/v1/chat/completions").mock(side_effect=cloud_handler)
    cloud = OpenAIProvider(base_url="https://api.openai.com/v1", api_key="sk-test")
    await cloud.chat([Message(role="user", content="hi")], effort=9)
    assert "reasoning_budget" not in cloud_payloads[-1]


@pytest.mark.asyncio
async def test_auto_effort_scales_in_agent_chat_and_respects_opt_out(tmp_path, monkeypatch):
    monkeypatch.delenv("ADK_AUTO_EFFORT", raising=False)
    seen_efforts: list[int | None] = []

    class _EffortSpyLLM:
        provider_name = "spy"
        model = "aither-zeal-27b-5090"

        async def chat(self, messages, effort=None, **kwargs):
            seen_efforts.append(effort)
            return LLMResponse(content="done", model="aither-zeal-27b-5090", finish_reason="stop")

    memory = Memory(db_path=tmp_path / "ae.db", agent_name="ae")
    agent = AitherAgent("ae", llm=_EffortSpyLLM(), memory=memory, builtin_tools=False, system_prompt="Coder")
    agent._graph = None
    agent._safety = None

    observed: list[int | None] = []
    for prompt in (
        "hello",
        "what is the capital of France?",
        "fix cache.py",
        "refactor the multi-file sqlite CLI package and debug failing tests",
    ):
        seen_efforts.clear()
        await agent.chat(prompt)
        observed.append(seen_efforts[0])
    assert observed == [1, 2, 6, 7]

    monkeypatch.setenv("ADK_AUTO_EFFORT", "0")
    seen_efforts.clear()
    await agent.chat("fix cache.py")
    assert seen_efforts[0] is None


@pytest.mark.asyncio
async def test_agent_run_verify_fix_escalates_effort_and_succeeds(tmp_path, monkeypatch):
    monkeypatch.delenv("ADK_AUTO_EFFORT", raising=False)
    attempt_efforts: list[int | None] = []
    attempt_prompts: list[str] = []

    class _VerifySpyLLM:
        provider_name = "spy"
        model = "aither-zeal-27b-5090"

        async def chat(self, messages, effort=None, **kwargs):
            _assert_no_nonleading_system(messages, f"verify attempt effort={effort}")
            # Record the first LLM call of each verify attempt (ignore turn-1 steering retry)
            if not attempt_efforts or attempt_efforts[-1] != effort:
                attempt_efforts.append(effort)
                attempt_prompts.append(str(messages[-1].content))
            return LLMResponse(content=f"attempt at L{effort}", model=self.model, finish_reason="stop")

    memory = Memory(db_path=tmp_path / "vf.db", agent_name="vf")
    agent = AitherAgent("vf", llm=_VerifySpyLLM(), memory=memory, builtin_tools=False, system_prompt="Coder")
    agent._graph = None
    agent._safety = None

    checks = {"n": 0}

    def _verify(resp):
        checks["n"] += 1
        if checks["n"] < 3:
            return (False, f"FAILED test_cron.py::test_step (run {checks['n']})")
        return (True, "6 passed")

    resp = await agent.run(
        "fix cron.py",
        effort=5,
        verify_fn=_verify,
        max_verify_retries=2,
    )
    assert checks["n"] == 3
    assert attempt_efforts == [5, 7, 9]
    assert "FAILED test_cron.py::test_step (run 1)" in attempt_prompts[1]
    assert "FAILED test_cron.py::test_step (run 2)" in attempt_prompts[2]
    assert resp.content == "attempt at L9"


@pytest.mark.asyncio
async def test_agent_run_auto_effort_verify_stops_immediately_without_turn_budget_loop(tmp_path, monkeypatch):
    """Regression for R4 T1/T6 300s timeout: auto-effort L7 inside run(..., verify_fn=...)
    must NOT trigger TurnBudget's continuation padding loop once the model finishes."""
    monkeypatch.delenv("ADK_AUTO_EFFORT", raising=False)
    monkeypatch.delenv("ADK_TURN_TOKEN_BUDGET", raising=False)

    replies = [
        LLMResponse(content="", model="bonsai", tokens_used=40, completion_tokens=20,
                    finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="w1", name="write_file", arguments={"path": "cache.py", "content": "ok"})]),
        LLMResponse(content="Fixed cache.py and all tests pass.", model="bonsai",
                    tokens_used=30, completion_tokens=15, finish_reason="stop"),
        # If TurnBudget mistakenly engaged, this 3rd reply would be consumed!
        LLMResponse(content="unwanted padding", model="bonsai",
                    tokens_used=30, completion_tokens=15, finish_reason="stop"),
    ]
    llm = _RecordingLLM(replies, default=replies[-1])
    memory = Memory(db_path=tmp_path / "stop_fast.db", agent_name="sf")
    agent = AitherAgent("sf", llm=llm, memory=memory, builtin_tools=False, system_prompt="Coder")
    agent._graph = None
    agent._safety = None

    @agent.tool(name="write_file", description="Write a file")
    def _write_file(path: str, content: str) -> str:
        return "ok"

    verify_calls = {"n": 0}

    def _verify(_resp):
        verify_calls["n"] += 1
        return (True, "6 passed")

    # Long coding prompt (>400 chars) -> auto-effort L7
    long_task = "Fix cache.py and store.py in this workspace. " + ("Ensure TTL semantics hold. " * 20)
    resp = await agent.run(long_task, verify_fn=_verify, max_verify_retries=2)

    assert verify_calls["n"] == 1
    assert len(llm.calls) == 2, f"TurnBudget nudged finished turn ({len(llm.calls)} calls)"
    assert resp.content == "Fixed cache.py and all tests pass."
