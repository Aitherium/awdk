"""Unit tests for ModelFamilyProfile registry & 2D (Intent × Effort) capability routing.

Pure offline tests (respx mocks + in-process stubs) — zero live GPU/network calls.
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from adk.agent import AitherAgent
from adk.intent import classify_capability_intent
from adk.llm import LLMRouter
from adk.llm.base import LLMProvider, LLMResponse, Message, StreamChunk
from adk.llm.openai_compat import (
    _CUSTOM_MODEL_FAMILY_PROFILES,
    ModelFamilyProfile,
    OpenAIProvider,
    register_model_family_profile,
    resolve_model_family_profile,
)
from adk.memory import Memory
from adk.reasoning import (
    LONG_CONTEXT_TOKEN_THRESHOLD,
    RouteDecision,
    route_capability_lane,
)


def _sse_chunk(obj: dict) -> str:
    return f"data: {json.dumps(obj)}\n\n"


def _simple_sse(model: str, text: str = "ok") -> httpx.Response:
    body = (
        _sse_chunk({
            "model": model,
            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": "stop"}],
        })
        + _sse_chunk({"model": model, "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
        + "data: [DONE]\n\n"
    )
    return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})


# ── 1. ModelFamilyProfile Registry ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("model_name", "expected_family", "temp", "pp", "supports_rb"),
    [
        ("bonsai-2.5-27b", "bonsai", 0.2, 1.0, True),
        ("aither-zeal-27b-5090", "bonsai", 0.2, 1.0, True),
        ("zeal-27b-pq2", "bonsai", 0.2, 1.0, True),
        ("Qwen35-27B-Instruct", "bonsai", 0.2, 1.0, True),
        ("qwen3.5-27b", "bonsai", 0.2, 1.0, True),
        ("deepseek-v4-flash", "deepseek", 0.7, 0.0, False),
        ("DeepSeek-R1-Distill", "deepseek", 0.7, 0.0, False),
        ("inkling-2-mini-maya-nvfp4", "inkling", 0.2, 0.5, False),
    ],
)
def test_resolve_model_family_profile_builtins(model_name, expected_family, temp, pp, supports_rb):
    prof = resolve_model_family_profile(model_name)
    assert prof is not None
    assert prof.family == expected_family
    assert prof.temperature == temp
    assert prof.presence_penalty == pp
    assert prof.supports_reasoning_budget is supports_rb
    if expected_family == "bonsai":
        assert prof.top_p == 0.95
        assert prof.top_k == 20
        assert prof.min_p == 0.05
    elif expected_family == "deepseek":
        assert prof.reasoning_effort_high_tiers is True
        assert prof.top_k is None
        assert prof.min_p is None


def test_resolve_model_family_profile_unknown_and_custom_override():
    assert resolve_model_family_profile("gpt-4o-mini") is None
    assert resolve_model_family_profile("") is None

    saved = list(_CUSTOM_MODEL_FAMILY_PROFILES)
    try:
        register_model_family_profile(
            ModelFamilyProfile(
                family="inkling",
                patterns=("inkling",),
                temperature=0.35,
                presence_penalty=0.25,
                supports_reasoning_budget=False,
            )
        )
        p = resolve_model_family_profile("inkling-2-mini-maya-nvfp4")
        assert p is not None
        assert p.temperature == 0.35
        assert p.presence_penalty == 0.25
    finally:
        _CUSTOM_MODEL_FAMILY_PROFILES[:] = saved


# ── 2. OpenAIProvider Local Sampling Profiles, Precedence & Cloud Isolation ──


@respx.mock
@pytest.mark.asyncio
async def test_bonsai_local_profile_sampling_and_effort_budgets(monkeypatch):
    for var in (
        "ADK_LLM_TEMPERATURE", "ADK_LLM_PRESENCE_PENALTY", "ADK_LLM_TOP_P",
        "ADK_LLM_TOP_K", "ADK_LLM_MIN_P", "ADK_LLM_REASONING_BUDGET",
        "ADK_CHAT_TEMPLATE_KWARGS",
    ):
        monkeypatch.delenv(var, raising=False)

    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return _simple_sse("aither-zeal-27b-5090")

    respx.post("http://127.0.0.1:8098/v1/chat/completions").mock(side_effect=handler)
    prov = OpenAIProvider(base_url="http://127.0.0.1:8098/v1", default_model="aither-zeal-27b-5090")
    tools = [{"type": "function", "function": {"name": "read_file", "parameters": {}}}]

    await prov.chat([Message(role="user", content="hi")], effort=2)
    p_low = seen[-1]
    assert p_low["temperature"] == 0.2
    assert p_low["top_p"] == 0.95
    assert p_low["top_k"] == 20
    assert p_low["min_p"] == 0.05
    assert p_low["presence_penalty"] == 1.0
    assert p_low["reasoning_budget"] == 0
    assert p_low["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning_effort" not in p_low

    await prov.chat([Message(role="user", content="solve")], tools=tools, effort=7)
    p_mid = seen[-1]
    assert p_mid["reasoning_budget"] == 1280
    assert "chat_template_kwargs" not in p_mid

    await prov.chat([Message(role="user", content="hard")], tools=tools, effort=10)
    assert seen[-1]["reasoning_budget"] == 2048


@respx.mock
@pytest.mark.asyncio
async def test_deepseek_local_profile_never_gets_qwen_pp_or_reasoning_budget(monkeypatch):
    for var in (
        "ADK_LLM_TEMPERATURE", "ADK_LLM_PRESENCE_PENALTY", "ADK_LLM_TOP_P",
        "ADK_LLM_TOP_K", "ADK_LLM_MIN_P", "ADK_LLM_REASONING_BUDGET",
        "ADK_CHAT_TEMPLATE_KWARGS",
    ):
        monkeypatch.delenv(var, raising=False)

    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return _simple_sse("deepseek-v4-flash")

    respx.post("http://192.168.1.112:8124/v1/chat/completions").mock(side_effect=handler)
    prov = OpenAIProvider(base_url="http://192.168.1.112:8124/v1", default_model="deepseek-v4-flash")

    # L2: disables thinking via chat_template_kwargs, never sends reasoning_budget or pp=1.0
    await prov.chat([Message(role="user", content="ping")], effort=2)
    p2 = seen[-1]
    assert p2["temperature"] == 0.7
    assert p2["presence_penalty"] == 0.0
    assert "reasoning_budget" not in p2
    assert "top_k" not in p2
    assert "min_p" not in p2
    assert "reasoning_effort" not in p2
    assert p2["chat_template_kwargs"] == {"enable_thinking": False}

    # L5: no reasoning_budget, no enable_thinking=False, no reasoning_effort
    await prov.chat([Message(role="user", content="fix bug")], effort=5)
    p5 = seen[-1]
    assert "reasoning_budget" not in p5
    assert "reasoning_effort" not in p5
    assert "chat_template_kwargs" not in p5

    # L7 -> reasoning_effort="medium", L9 -> reasoning_effort="high"
    await prov.chat([Message(role="user", content="refactor")], effort=7)
    assert seen[-1]["reasoning_effort"] == "medium"
    assert "reasoning_budget" not in seen[-1]

    await prov.chat([Message(role="user", content="architect")], effort=9)
    assert seen[-1]["reasoning_effort"] == "high"
    assert "reasoning_budget" not in seen[-1]


@respx.mock
@pytest.mark.asyncio
async def test_inkling_profile_and_precedence_overrides_and_cloud_isolation(monkeypatch):
    for var in (
        "ADK_LLM_TEMPERATURE", "ADK_LLM_PRESENCE_PENALTY", "ADK_LLM_TOP_P",
        "ADK_LLM_TOP_K", "ADK_LLM_MIN_P", "ADK_LLM_REASONING_BUDGET",
        "ADK_CHAT_TEMPLATE_KWARGS",
    ):
        monkeypatch.delenv(var, raising=False)

    ink_seen: list[dict] = []

    def ink_handler(req: httpx.Request) -> httpx.Response:
        ink_seen.append(json.loads(req.content))
        return _simple_sse("inkling-2-mini-maya-nvfp4")

    respx.post("http://127.0.0.1:8092/v1/chat/completions").mock(side_effect=ink_handler)
    ink = OpenAIProvider(base_url="http://127.0.0.1:8092/v1", default_model="inkling-2-mini-maya-nvfp4")

    # Default Inkling profile at L2
    await ink.chat([Message(role="user", content="hi")], effort=2)
    assert ink_seen[-1]["temperature"] == 0.2
    assert ink_seen[-1]["presence_penalty"] == 0.5
    assert ink_seen[-1]["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning_budget" not in ink_seen[-1]

    # Env vars override profile
    monkeypatch.setenv("ADK_LLM_TEMPERATURE", "0.55")
    monkeypatch.setenv("ADK_LLM_PRESENCE_PENALTY", "0.15")
    await ink.chat([Message(role="user", content="env")], effort=5)
    assert ink_seen[-1]["temperature"] == 0.55
    assert ink_seen[-1]["presence_penalty"] == 0.15

    # Explicit caller kwargs beat both env vars and profile
    await ink.chat(
        [Message(role="user", content="explicit")],
        temperature=0.9,
        presence_penalty=0.0,
        reasoning_budget=512,
        effort=5,
    )
    assert ink_seen[-1]["temperature"] == 0.9
    assert ink_seen[-1]["presence_penalty"] == 0.0
    assert ink_seen[-1]["reasoning_budget"] == 512

    # Cloud endpoint NEVER applies local ModelFamilyProfile defaults
    monkeypatch.delenv("ADK_LLM_TEMPERATURE", raising=False)
    monkeypatch.delenv("ADK_LLM_PRESENCE_PENALTY", raising=False)
    cloud_seen: list[dict] = []

    def cloud_handler(req: httpx.Request) -> httpx.Response:
        cloud_seen.append(json.loads(req.content))
        return httpx.Response(200, json={
            "model": "bonsai-cloud",
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {},
        })

    respx.post("https://api.openai.com/v1/chat/completions").mock(side_effect=cloud_handler)
    cloud = OpenAIProvider(base_url="https://api.openai.com/v1", api_key="sk-test", default_model="bonsai-cloud")
    await cloud.chat([Message(role="user", content="hi")], effort=2)
    cp = cloud_seen[-1]
    assert cp["temperature"] == 0.7
    assert "presence_penalty" not in cp
    assert "top_p" not in cp
    assert "top_k" not in cp
    assert "min_p" not in cp
    assert "reasoning_budget" not in cp
    assert "chat_template_kwargs" not in cp


@respx.mock
@pytest.mark.asyncio
async def test_local_chat_strips_rejected_optional_profile_fields_and_stream_parity(monkeypatch):
    for var in (
        "ADK_LLM_TEMPERATURE", "ADK_LLM_PRESENCE_PENALTY", "ADK_LLM_TOP_P",
        "ADK_LLM_TOP_K", "ADK_LLM_MIN_P", "ADK_LLM_REASONING_BUDGET",
        "ADK_CHAT_TEMPLATE_KWARGS",
    ):
        monkeypatch.delenv(var, raising=False)

    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        if "top_k" in body or "min_p" in body:
            return httpx.Response(400, json={"error": "unknown fields: top_k, min_p"})
        return _simple_sse("bonsai-2.5-27b", "repaired")

    respx.post("http://127.0.0.1:8098/v1/chat/completions").mock(side_effect=handler)
    prov = OpenAIProvider(base_url="http://127.0.0.1:8098/v1", default_model="bonsai-2.5-27b")
    resp = await prov.chat([Message(role="user", content="hello")], effort=4)
    assert resp.content == "repaired"
    assert len(seen) == 2
    assert seen[0]["top_k"] == 20 and seen[0]["min_p"] == 0.05
    assert "top_k" not in seen[1] and "min_p" not in seen[1]

    # chat_stream parity on DeepSeek
    ds_seen: list[dict] = []

    def ds_handler(req: httpx.Request) -> httpx.Response:
        ds_seen.append(json.loads(req.content))
        return _simple_sse("deepseek-v4-flash", "streamed")

    respx.post("http://192.168.1.112:8124/v1/chat/completions").mock(side_effect=ds_handler)
    ds = OpenAIProvider(base_url="http://192.168.1.112:8124/v1", default_model="deepseek-v4-flash")
    chunks = [c async for c in ds.chat_stream([Message(role="user", content="plan")], effort=9)]
    assert any(c.content == "streamed" for c in chunks)
    assert ds_seen[-1]["presence_penalty"] == 0.0
    assert ds_seen[-1]["reasoning_effort"] == "high"
    assert "reasoning_budget" not in ds_seen[-1]


# ── 3. 2D (Intent × Effort) Capability Router ────────────────────────────────


def test_route_capability_lane_all_matrix_cells():
    # L1-2 chat / voice / lookup -> fast_local direct no-think
    for intent in ("chat", "voice", "lookup"):
        d = route_capability_lane(intent, 2)
        assert isinstance(d, RouteDecision)
        assert d.lane == "fast_local"
        assert d.execution_mode == "direct"
        assert d.reasoning_budget == 0
        assert d.escalate_lane is None

    # Bonsai strength intents (planning/logic/workflow/world_model/context/vision) L3-7
    for intent in ("planning", "logic", "workflow", "world_model", "context", "vision"):
        d4 = route_capability_lane(intent, 4)
        assert d4.lane == "fast_local"
        assert d4.execution_mode == "behavior"
        assert d4.reasoning_budget == 384

        d7 = route_capability_lane(intent, 7)
        assert d7.lane == "fast_local"
        assert d7.execution_mode == "behavior"
        assert d7.reasoning_budget == 1280

    # Single-file coding/debug L4-6 (tool_count <= 4, not multi_file) -> fast_local w/ escalation
    for intent in ("coding", "debug"):
        d = route_capability_lane(intent, 5, tool_count=3, multi_file=False)
        assert d.lane == "fast_local"
        assert d.execution_mode == "behavior"
        assert d.reasoning_budget == 768
        assert d.escalate_lane == "deep_coding"

    # Multi-file refactor / greenfield / repl / aitherzero -> deep_coding DIRECT on Turn 1
    for intent in ("refactor", "greenfield", "repl", "aitherzero"):
        d5 = route_capability_lane(intent, 5)
        assert d5.lane == "deep_coding"
        assert d5.execution_mode == "behavior"
        assert d5.escalate_lane is None

        d9 = route_capability_lane(intent, 9)
        assert d9.lane == "deep_coding"
        assert d9.execution_mode == "solve_debug"
        assert d9.reasoning_budget == 2048

    # High-tool (tool_count > 4) routes directly to deep_coding even at L5
    d_tools = route_capability_lane("coding", 5, tool_count=5, multi_file=False)
    assert d_tools.lane == "deep_coding"
    assert d_tools.execution_mode == "behavior"

    # Multi-file coding at L5 routes directly to deep_coding
    d_mf = route_capability_lane("coding", 5, tool_count=2, multi_file=True)
    assert d_mf.lane == "deep_coding"

    # L7-10 coding routes directly to deep_coding (behavior at L7-8, solve_debug at L9-10)
    d_c7 = route_capability_lane("coding", 7, tool_count=2, multi_file=False)
    assert d_c7.lane == "deep_coding"
    assert d_c7.execution_mode == "behavior"
    d_c9 = route_capability_lane("debug", 9, tool_count=2, multi_file=False)
    assert d_c9.lane == "deep_coding"
    assert d_c9.execution_mode == "solve_debug"

    # Long-context (>32,768 tokens) -> long_ctx_local with deep_coding escalation
    d_ctx = route_capability_lane("context", 5, context_tokens=LONG_CONTEXT_TOKEN_THRESHOLD + 1)
    assert d_ctx.lane == "long_ctx_local"
    assert d_ctx.escalate_lane == "deep_coding"


def test_classify_capability_intent_zero_rtt():
    assert classify_capability_intent("hello there") == ("chat", False)
    assert classify_capability_intent("what is the capital of France?") == ("lookup", False)
    assert classify_capability_intent("solve this logic puzzle with knights and knaves") == ("logic", False)
    assert classify_capability_intent("create a milestone roadmap and plan for Q4") == ("planning", False)
    assert classify_capability_intent("fix the off-by-one bug in cache.py") == ("debug", False)
    assert classify_capability_intent("update cache.py and store.py to enforce TTL") == ("coding", True)
    assert classify_capability_intent("refactor pipeline.py into cleaner modules") == ("refactor", True)
    assert classify_capability_intent("build a complete sqlite CLI from scratch") == ("greenfield", True)
    assert classify_capability_intent("run an interactive python repl session") == ("repl", False)
    assert classify_capability_intent("execute the AitherZero playbook") == ("aitherzero", False)


# ── 4. End-to-End AitherAgent + LLMRouter 2D Routing Integration ─────────────


class _StubProvider(LLMProvider):
    accepts_effort = True

    def __init__(self, tag: str, model_id: str) -> None:
        self.tag = tag
        self.model_id = model_id
        self.calls: list[dict] = []

    async def chat(self, messages, model=None, effort=None, **kwargs) -> LLMResponse:
        self.calls.append({"model": model or self.model_id, "effort": effort, "kwargs": kwargs})
        return LLMResponse(content=f"reply-from-{self.tag}", model=model or self.model_id, finish_reason="stop")

    async def chat_stream(self, messages, model=None, effort=None, **kwargs):
        self.calls.append({"model": model or self.model_id, "effort": effort, "stream": True})
        yield StreamChunk(content=f"stream-from-{self.tag}", done=True, model=model or self.model_id, finish_reason="stop")

    async def list_models(self) -> list[str]:
        return [self.model_id]


def _make_routed_agent(tmp_path):
    primary = _StubProvider("fast_local", "aither-zeal-27b-5090")
    deep = _StubProvider("deep_coding", "deepseek-v4-flash")
    long_ctx = _StubProvider("long_ctx_local", "inkling-2-mini-maya-nvfp4")

    router = LLMRouter(provider="openai", base_url="http://127.0.0.1:8098/v1", api_key="local", model="aither-zeal-27b-5090")
    router._provider = primary
    router._provider_name = "fast_local"
    router._reasoning_provider = deep
    router._reasoning_provider_name = "deep_coding"
    router._reasoning_model = "deepseek-v4-flash"
    router._long_context_provider = long_ctx
    router._long_context_provider_name = "long_ctx_local"
    router._long_context_model = "inkling-2-mini-maya-nvfp4"

    memory = Memory(db_path=tmp_path / "route.db", agent_name="router-test")
    agent = AitherAgent("router-test", llm=router, memory=memory, builtin_tools=False, system_prompt="Assistant")
    agent._graph = None
    agent._safety = None
    return agent, router, primary, deep, long_ctx


@pytest.mark.asyncio
async def test_agent_2d_routing_keeps_l7_planning_fast_and_sends_multifile_direct_deep(tmp_path):
    agent, _router, primary, deep, _long_ctx = _make_routed_agent(tmp_path)

    # 1. Planning/logic at effort=7 stays on fast_local (Bonsai wins 4x faster — NOT naive effort>=7!)
    resp_plan = await agent.chat("create a step-by-step roadmap and plan for the launch", effort=7)
    assert resp_plan.content == "reply-from-fast_local"
    assert len(primary.calls) == 1
    assert len(deep.calls) == 0
    assert agent._last_route_decision.lane == "fast_local"

    # 2. Multi-file refactor at effort=5 goes DIRECT to deep_coding on Turn 1 (skips Bonsai cascade!)
    resp_ref = await agent.chat("refactor cache.py and store.py into clean layers", effort=5)
    assert resp_ref.content == "reply-from-deep_coding"
    assert len(deep.calls) == 1
    assert deep.calls[0]["effort"] == 5
    assert agent._last_route_decision.lane == "deep_coding"

    # 3. High-tool count (>4 tools) routes DIRECT to deep_coding even on simple coding at effort=5
    for idx in range(5):
        agent.tools.register(lambda x="", _i=idx: x, name=f"tool_{idx}", description=f"Tool {idx}")
    primary_before = len(primary.calls)
    deep_before = len(deep.calls)
    resp_tools = await agent.chat("fix cache.py", effort=5)
    assert resp_tools.content == "reply-from-deep_coding"
    assert len(primary.calls) == primary_before
    assert len(deep.calls) > deep_before
    assert agent._last_route_decision.lane == "deep_coding"


@pytest.mark.asyncio
async def test_agent_run_single_file_coding_escalates_to_deep_coding_on_verify_failure(tmp_path):
    agent, _router, primary, deep, _long_ctx = _make_routed_agent(tmp_path)

    checks = {"n": 0}

    def verify(_resp):
        checks["n"] += 1
        if checks["n"] == 1:
            return (False, "FAILED test_basic.py::test_ttl")
        return (True, "all tests passed")

    resp = await agent.run(
        "fix cache.py",
        effort=5,
        verify_fn=verify,
        max_verify_retries=2,
    )
    # Attempt 1 ran fast_local (L5); verify failed -> Attempt 2 escalated directly to deep_coding (L7)!
    assert checks["n"] == 2
    assert len(primary.calls) == 1
    assert primary.calls[0]["effort"] == 5
    assert len(deep.calls) == 1
    assert deep.calls[0]["effort"] == 7
    assert resp.content == "reply-from-deep_coding"


@pytest.mark.asyncio
async def test_long_context_lane_and_legacy_llm_router_backcompat(tmp_path):
    agent, router, primary, deep, long_ctx = _make_routed_agent(tmp_path)

    # Long context (>32,768 tokens -> >131k chars at ~4 chars/tok) routes to long_ctx_local
    huge_doc = "summarize this long transcript: " + ("word " * 35_000)
    resp = await agent.chat(huge_doc, effort=4)
    assert resp.content == "reply-from-long_ctx_local"
    assert len(long_ctx.calls) == 1
    assert agent._last_route_decision.lane == "long_ctx_local"

    # Without long_ctx backend configured, long_ctx_local falls back cleanly to deep_coding
    router._long_context_provider = None
    resp2 = await router.chat([Message(role="user", content="big")], effort=4, route_lane="long_ctx_local")
    assert resp2.content == "reply-from-deep_coding"
    assert len(deep.calls) == 1

    # Legacy direct LLMRouter.chat() without route_lane preserves effort >= 7 -> reasoning_provider
    resp_legacy = await router.chat([Message(role="user", content="hard")], effort=7)
    assert resp_legacy.content == "reply-from-deep_coding"
    assert len(deep.calls) == 2

    primary.calls.clear()
    resp_fast = await router.chat([Message(role="user", content="easy")], effort=4)
    assert resp_fast.content == "reply-from-fast_local"
    assert len(primary.calls) == 1


def test_route_capability_lane_integrates_mcts_capability_profiles(tmp_path):
    """When CapabilityProfileStore + lane_models are supplied, route_capability_lane()
    delegates to MCTSRoutePlanner + RouteWorldModel and auto-flips lanes."""
    from adk.reasoning.capability_profiles import (
        CapabilityProfileStore,
        ModelCapabilityProfile,
    )

    store = CapabilityProfileStore(path=tmp_path / "profiles.json")
    store.upsert(
        ModelCapabilityProfile(
            model_id="bonsai-2.5-27b",
            dimensions={
                "logic_traps": 0.93,
                "planning": 0.74,
                "coding_overall": 0.17,
                "retrieved_tool_calling": 0.30,
                "repl": 0.20,
                "coding_project": 0.15,
            },
            decode_tps=60.0,
            mean_ttft_s=0.4,
            observations=12,
        )
    )
    store.upsert(
        ModelCapabilityProfile(
            model_id="deepseek-v4-flash",
            dimensions={
                "logic_traps": 0.75,
                "planning": 0.65,
                "coding_overall": 0.92,
                "retrieved_tool_calling": 0.90,
                "repl": 0.88,
                "coding_project": 0.85,
            },
            decode_tps=24.0,
            mean_ttft_s=1.2,
            observations=12,
        )
    )
    lanes = {"fast_local": "bonsai-2.5-27b", "deep_coding": "deepseek-v4-flash"}

    d_logic = route_capability_lane("logic", 7, profile_store=store, lane_models=lanes)
    assert d_logic.lane == "fast_local"
    assert d_logic.reason.startswith("mcts(bonsai-2.5-27b")

    d_multi = route_capability_lane(
        "coding", 5, multi_file=True, profile_store=store, lane_models=lanes
    )
    assert d_multi.lane == "deep_coding"
    assert d_multi.reason.startswith("mcts(deepseek-v4-flash")

