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
    assert len(llm.calls) == 5  # 4 loop iterations (1 steered + 3 tool calls) + 1 forced synthesis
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
    assert "[NEURONS]" in seen[0][0].content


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
        if turn["n"] <= 4:
            sse = "".join([
                _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": f"tc_{turn['n']}", "type": "function", "function": {"name": "read_step", "arguments": json.dumps({"n": turn["n"]})}}]}, "finish_reason": None}]}),
                _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}),
                _sse_chunk({"model": "bonsai-2.5-27b", "choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 12, "total_tokens": 62}}),
                "data: [DONE]\n\n",
            ])
        else:
            sse = "".join([
                _sse_chunk({"model": "bonsai-2.5-27b", "choices": [{"index": 0, "delta": {"content": "Completed 4 steps; synthesis complete."}, "finish_reason": None}]}),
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
    assert len(seen_roles_per_request) == 5  # 4 tool turns + 1 forced synthesis
    for roles in seen_roles_per_request:
        assert roles[0] == "system"
        assert "system" not in roles[1:], f"non-index-0 system reached wire: {roles}"


def test_agent_source_has_no_midturn_append_system_message():
    """Source regression guard: agent.py must never append a mid-turn system message."""
    agent_py = Path(__file__).resolve().parents[1] / "adk" / "agent.py"
    src = agent_py.read_text(encoding="utf-8")
    matches = re.findall(r"messages\.append\(\s*Message\(\s*role\s*=\s*['\"]system['\"]", src)
    assert not matches, f"Found mid-turn messages.append(Message(role='system', ...)) in agent.py: {matches}"
