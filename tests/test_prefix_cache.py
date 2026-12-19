"""Tests for M2: prefix-cache stability across chat() and stream_react(), tool ordering & usage."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

_ROOT = Path(__file__).resolve().parents[2]
_AWDK = _ROOT / "awdk"
if str(_AWDK) not in sys.path:
    sys.path.insert(0, str(_AWDK))

from adk.agent import AitherAgent  # noqa: E402
from adk.llm.base import LLMResponse, Message, StreamChunk  # noqa: E402
from adk.llm.openai_compat import OpenAIProvider, _read_cached_tokens  # noqa: E402
from adk.situation import session_host_block  # noqa: E402
from adk.tools import ToolRegistry  # noqa: E402


def test_tool_registry_to_openai_format_is_deterministically_sorted() -> None:
    r1 = ToolRegistry()
    r2 = ToolRegistry()

    def fn_a(x: str = "") -> str:
        return x

    def fn_b(x: str = "") -> str:
        return x

    def fn_c(x: str = "") -> str:
        return x

    r1.register(fn_c, name="zeta_tool", description="z")
    r1.register(fn_a, name="alpha_tool", description="a")
    r1.register(fn_b, name="mid_tool", description="m")

    r2.register(fn_a, name="alpha_tool", description="a")
    r2.register(fn_b, name="mid_tool", description="m")
    r2.register(fn_c, name="zeta_tool", description="z")

    s1 = r1.to_openai_format()
    s2 = r2.to_openai_format()
    assert [t["function"]["name"] for t in s1] == ["alpha_tool", "mid_tool", "zeta_tool"]
    assert json.dumps(s1) == json.dumps(s2)


def test_session_host_block_is_frozen_per_session() -> None:
    b1 = session_host_block("sess-prefix-1", env={"AITHER_SITUATION": "1"}, reset=True)
    b2 = session_host_block("sess-prefix-1", env={"AITHER_SITUATION": "1"})
    assert b1 == b2
    assert "AGENT HOST" in b1


def test_chat_prefix_and_tools_stay_byte_identical_across_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADK_TOOL_SELECTION", "1")
    recorded_msgs: list[list[Message]] = []
    recorded_tools: list[list[dict]] = []
    turn_idx = {"n": 0}

    class _FakeLLM:
        model = "fake-local-model"
        supports_capability_routing = False

        async def chat(self, messages: list[Message], tools: list[dict] | None = None, **kwargs: Any) -> LLMResponse:
            turn_idx["n"] += 1
            recorded_msgs.append(list(messages))
            recorded_tools.append(list(tools or []))
            return LLMResponse(
                content=f"answer-{turn_idx['n']}",
                model="fake-local-model",
                tokens_used=100,
                prompt_tokens=80,
                completion_tokens=20,
                cache_read_tokens=64 if turn_idx["n"] > 1 else 0,
                cache_status="hit" if turn_idx["n"] > 1 else "",
            )

    class _FakeTyped:
        def __init__(self) -> None:
            self.n = 0

        async def context_block(self, message: str, limit: int = 5) -> str:
            self.n += 1
            return f"[TYPED MEMORY TURN {self.n}]"

        async def constraints_block(self) -> str:
            return "[PINNED CONSTRAINT]"

    class _FakeCrystal:
        def __init__(self) -> None:
            self.n = 0

        async def recall_block(self, message: str) -> str:
            self.n += 1
            return f"[CRYSTAL RECALL TURN {self.n}]"

    agent = AitherAgent(
        name="prefix_tester",
        system_prompt="You are a concise tester.",
        llm=_FakeLLM(),  # type: ignore[arg-type]
        builtin_tools=False,
        prefix_cache_stable=True,
    )
    agent._typed = _FakeTyped()
    agent.crystal = _FakeCrystal()
    agent._auto_neurons = None

    @agent.tool
    def zebra_lookup(q: str) -> str:
        """zebra lookup"""
        return q

    @agent.tool
    def alpha_run(cmd: str) -> str:
        """alpha run"""
        return cmd

    r1 = asyncio.run(
        agent.chat(
            "hello",
            session_id="s-chat-1",
            system_additions=["[USER'S SHELL] cwd=/app t=1"],
        )
    )
    r2 = asyncio.run(
        agent.chat(
            "now inspect git diff in the repo",
            session_id="s-chat-1",
            system_additions=["[USER'S SHELL] cwd=/app t=2"],
        )
    )

    assert len(recorded_msgs) == 2
    assert recorded_msgs[0][0].role == "system"
    assert recorded_msgs[1][0].role == "system"
    assert recorded_msgs[0][0].content == recorded_msgs[1][0].content
    assert json.dumps(recorded_tools[0]) == json.dumps(recorded_tools[1])

    # Dynamic Turn-2 additions + memory blocks were moved to latest user message ONLY
    assert "TYPED MEMORY TURN 2" in str(recorded_msgs[1][-1].content)
    assert "CRYSTAL RECALL TURN 2" in str(recorded_msgs[1][-1].content)
    assert "t=2" in str(recorded_msgs[1][-1].content)
    # Persisted memory must stay clean (no ephemeral injections stored)
    hist = asyncio.run(agent.memory.get_history("s-chat-1", limit=20))
    assert all("TYPED MEMORY TURN" not in str(m.get("content", "")) for m in hist)
    # Cache accounting surfaced
    assert r1.cache_read_tokens == 0
    assert r2.cache_read_tokens == 64
    assert r2.prompt_cache_hit_tokens == 64
    assert r2.cache_status == "hit"


def test_stream_react_prefix_stays_byte_identical_across_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded_msgs: list[list[Message]] = []

    class _StreamFakeLLM:
        model = "fake-local-model"
        last_cache_read_tokens = 0

        async def chat_stream(self, messages: list[Message], **kwargs: Any):
            recorded_msgs.append(list(messages))
            yield StreamChunk(content="FINAL: ok", model="fake-local-model")
            done = StreamChunk(done=True, model="fake-local-model", finish_reason="stop")
            done.cache_read_tokens = 42  # type: ignore[attr-defined]
            yield done

    class _FakeCrystal:
        def __init__(self) -> None:
            self.n = 0

        async def recall_block(self, message: str) -> str:
            self.n += 1
            return f"Fact {self.n} about app.py"

    agent = AitherAgent(
        name="react_prefix",
        system_prompt="You are a concise tester.",
        llm=_StreamFakeLLM(),  # type: ignore[arg-type]
        builtin_tools=False,
        prefix_cache_stable=True,
    )
    agent.crystal = _FakeCrystal()
    agent._auto_neurons = None

    @agent.tool
    def check_status(target: str = "") -> str:
        """check status"""
        return "ok"

    resp1 = asyncio.run(
        agent.stream_react(
            "inspect app.py status",
            on_event=lambda _e: None,
            session_id="s-react-1",
            system_additions=["[USER'S SHELL] clock=10:00"],
        )
    )
    resp2 = asyncio.run(
        agent.stream_react(
            "check app.py status again",
            on_event=lambda _e: None,
            session_id="s-react-1",
            system_additions=["[USER'S SHELL] clock=10:05"],
        )
    )

    assert len(recorded_msgs) == 2
    assert recorded_msgs[0][0].content == recorded_msgs[1][0].content
    assert "Fact 2 about app.py" in str(recorded_msgs[1][-1].content)
    assert "clock=10:05" in str(recorded_msgs[1][-1].content)
    assert resp1.cache_read_tokens == 42
    assert resp2.prompt_cache_hit_tokens == 42


def test_openai_compat_reads_cached_tokens_across_dialects() -> None:
    assert _read_cached_tokens({"prompt_tokens_details": {"cached_tokens": 128}}) == 128
    assert _read_cached_tokens({"prompt_cache_hit_tokens": 256}) == 256
    assert _read_cached_tokens({}, {"cache_n": 512}) == 512

    sse_body = (
        b'data: {"model":"aitherzeal-35b","choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n'
        b'data: {"model":"aitherzeal-35b","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":100,"completion_tokens":5,"prompt_cache_hit_tokens":90}}\n\n'
        b"data: [DONE]\n\n"
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_body, headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(_handler)
    prov = OpenAIProvider(base_url="http://127.0.0.1:8099/v1", api_key="k", default_model="aitherzeal-35b")
    orig_client = prov._client
    prov._client = lambda *a, **kw: httpx.AsyncClient(transport=transport)  # type: ignore[assignment]
    try:
        chunks: list[StreamChunk] = []

        async def _collect() -> None:
            async for ch in prov.chat_stream([Message(role="user", content="hi")]):
                chunks.append(ch)

        asyncio.run(_collect())
        assert prov.last_cache_read_tokens == 90
        assert any(getattr(c, "cache_read_tokens", 0) == 90 for c in chunks)
    finally:
        prov._client = orig_client  # type: ignore[assignment]
