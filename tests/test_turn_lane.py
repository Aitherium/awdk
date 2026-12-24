"""A trivial AitherShell turn takes the interactive fast lane and names where it ran.

Measured 2026-12-05 on a live AitherShell: ``hi`` 23.1 s, ``what time is it?`` 30.3 s. The
scheduler saw ``queue=34ms priority=user`` -- the time was EXEC: the full ReAct prompt
(thousands of tokens) prefilled on a ~100 tok/s pool model. These pin the pure pieces
(``adk.turn_lane``) and the real ``stream_react`` path with a recording provider.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from adk import turn_lane as tl
from adk.agent import AitherAgent
from adk.intent import IntentDecision
from adk.llm import LLMRouter
from adk.llm.base import StreamChunk
from adk.llm.openai_compat import OpenAIProvider

_TRIVIAL = SimpleNamespace(agentic=False)


# ── is_trivial_turn ────────────────────────────────────────────────────────

@pytest.mark.parametrize("msg", ["hi", "what time is it?", "thanks!"])
def test_short_non_agentic_low_effort_turns_are_trivial(msg):
    assert tl.is_trivial_turn(msg, _TRIVIAL, 1) is True
    assert tl.is_trivial_turn(msg, _TRIVIAL, 2) is True


def test_anything_uncertain_keeps_the_full_prompt():
    t = tl.is_trivial_turn
    assert t("hi", None, 1) is False                      # no classifier verdict
    assert t("hi", _TRIVIAL, None) is False               # no effort
    assert t("hi", _TRIVIAL, 3) is False                  # above the trivial effort
    assert t("hi", SimpleNamespace(agentic=True), 1) is False
    assert t("hi", _TRIVIAL, 1, image="a.png") is False
    assert t("x" * (tl.TRIVIAL_MAX_CHARS + 1), _TRIVIAL, 1) is False
    assert t("line one\nline two", _TRIVIAL, 1) is False
    assert t("fleet status", _TRIVIAL, 1, live_state=True) is False
    assert t("write a script", _TRIVIAL, 1, wants_code=True) is False


def test_kill_switch(monkeypatch):
    monkeypatch.setenv("ADK_LEAN_TRIVIAL_TURNS", "0")
    assert tl.is_trivial_turn("hi", _TRIVIAL, 1) is False


def test_lean_prompt_has_no_tool_menu_or_protocol():
    p = tl.lean_system_prompt("You are Aither.", "\n\n[SITUATION] 12:00")
    assert p.startswith("You are Aither.")
    assert "[SITUATION] 12:00" in p
    for banned in ("ACTION:", "INPUT:", "Available tools", "<think>"):
        assert banned not in p


# ── fast lane model ────────────────────────────────────────────────────────

def test_fast_turn_model_defaults_to_the_5090_only_on_the_local_scheduler(monkeypatch):
    monkeypatch.delenv("ADK_FAST_TURN_MODEL", raising=False)
    assert tl.fast_turn_model("https://127.0.0.1:8150/v1") == "aitherzeal-35b"
    assert tl.fast_turn_model("https://api.openai.com/v1") is None
    assert tl.fast_turn_model("") is None


def test_fast_turn_model_env_override_and_off(monkeypatch):
    monkeypatch.setenv("ADK_FAST_TURN_MODEL", "my-small")
    assert tl.fast_turn_model("https://api.openai.com/v1") == "my-small"
    monkeypatch.setenv("ADK_FAST_TURN_MODEL", "off")
    assert tl.fast_turn_model("https://127.0.0.1:8150/v1") is None


# ── route telemetry ────────────────────────────────────────────────────────

def test_route_payload_names_the_real_model_and_backend(monkeypatch):
    monkeypatch.delenv("ADK_BACKEND_LABELS", raising=False)
    monkeypatch.setenv("ADK_SCHEDULER_METADATA", '{"priority":"user","source":"desk:awsh"}')
    r = tl.route_payload(requested="aither-orchestrator", served_by="aitherzeal-35b",
                         lane="trivial", effort=1, lean=True, ttft_ms=210, prompt_tokens=420)
    assert r["type"] == "route"
    assert (r["requested"], r["served_by"]) == ("aither-orchestrator", "aitherzeal-35b")
    assert r["backend_label"] == "RTX 5090"
    assert r["lane"] == "trivial" and r["priority"] == "interactive"
    assert r["thinking"].startswith("off")
    assert r["source"] == "desk:awsh" and r["ttft_ms"] == 210 and r["prompt_tokens"] == 420


def test_route_payload_falls_back_to_the_alias_when_nothing_was_served():
    r = tl.route_payload(requested="aither-orchestrator")
    assert r["served_by"] == "aither-orchestrator"


def test_backend_label_table_and_override(monkeypatch):
    monkeypatch.delenv("ADK_BACKEND_LABELS", raising=False)
    assert tl.backend_label("deepseek-v4-flash-pool") == "DGX pool"
    assert tl.backend_label("bonsai2.5-27b") == "local llama.cpp"
    assert tl.backend_label("mystery", "llamacpp_x") == "llamacpp_x"
    monkeypatch.setenv("ADK_BACKEND_LABELS", '{"mystery": "lab box"}')
    assert tl.backend_label("mystery") == "lab box"


def test_config_live_payload_shape(monkeypatch):
    monkeypatch.setenv("ADK_CHAT_TEMPLATE_KWARGS", '{"enable_thinking":false}')
    p = tl.config_live_payload(
        daemon_url="http://127.0.0.1:9001", identity="adk-daemon",
        model_alias="aither-orchestrator",
        last_route={"served_by": "aitherzeal-35b", "effort": 1, "ttft_ms": 200},
        tool_names=["b", "a"], hooks=[{"name": "safety.input_check", "on": True}],
        version="9.9.9", inference_url="https://127.0.0.1:8150/v1", fast_model="aitherzeal-35b")
    assert p["daemon_url"] == "http://127.0.0.1:9001"
    assert p["model_alias"] == "aither-orchestrator"
    assert p["resolved"]["served_by"] == "aitherzeal-35b"
    assert p["resolved"]["backend_label"] == "RTX 5090"
    assert p["thinking_mode"] == "off"
    assert p["lane"] == "interactive" and p["priority"] == "interactive"
    assert p["tools"] == {"count": 2, "names": ["a", "b"]}
    assert p["hooks"][0]["name"] == "safety.input_check"
    assert p["auto_effort"]["last_effort"] == 1


def test_config_live_payload_before_any_turn_has_no_resolution():
    p = tl.config_live_payload(daemon_url="u", identity="i", model_alias="m",
                               last_route={}, tool_names=[], hooks=[], version="v")
    assert p["resolved"]["served_by"] is None


# ── LLMRouter lane fields: local OpenAI-compat only ───────────────────────

def _prov(base_url):
    return OpenAIProvider(base_url=base_url, api_key="k", default_model="m")


def test_lane_kw_local_openai_gets_priority_and_trivial_gets_no_thinking():
    local = _prov("https://127.0.0.1:8150/v1")
    assert LLMRouter._lane_kw(local, "interactive") == {"priority": "interactive"}
    trivial = LLMRouter._lane_kw(local, "trivial")
    assert trivial["priority"] == "interactive"
    assert trivial["reasoning_budget"] == 0 and trivial["max_tokens"] > 0
    assert LLMRouter._lane_kw(local, None) == {}


def test_lane_kw_never_touches_a_remote_or_non_openai_provider():
    assert LLMRouter._lane_kw(_prov("https://api.openai.com/v1"), "trivial") == {}
    assert LLMRouter._lane_kw(object(), "trivial") == {}


# ── stream_react end to end (real LLMRouter, recording provider) ───────────

class _RecordingProvider(OpenAIProvider):
    """A local-looking OpenAI provider that records every call and replies from a script."""

    def __init__(self, replies):
        super().__init__(base_url="https://127.0.0.1:8150/v1", api_key="k", default_model="aither-orchestrator")
        self.replies = list(replies)
        self.calls: list[dict] = []

    async def chat_stream(self, messages, model=None, **kwargs):
        self.calls.append({"model": model, "kwargs": kwargs,
                           "system": str(messages[0].content),
                           "chars": sum(len(str(m.content)) for m in messages)})
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        served = "aitherzeal-35b" if model == "aitherzeal-35b" else "deepseek-v4-flash-pool"
        # The scheduler names the alias on early chunks and the real model on the last.
        for part in item:
            yield StreamChunk(content=part, model="aither-orchestrator")
        yield StreamChunk(done=True, model=served)


def _agent(provider, decision, monkeypatch, tmp_path):
    monkeypatch.setenv("ADK_CRYSTAL_DB", str(tmp_path / "awm.db"))
    monkeypatch.setenv("ADK_CRYSTAL_NO_EMBED", "1")
    monkeypatch.delenv("ADK_FAST_TURN_MODEL", raising=False)
    router = LLMRouter(provider="openai", base_url="https://127.0.0.1:8150/v1",
                       api_key="k", model="aither-orchestrator")

    async def _get_provider():
        return provider
    monkeypatch.setattr(router, "get_provider", _get_provider)
    agent = AitherAgent(name="t", llm=router, builtin_tools=False)

    @agent.tool
    def lookup(x: str = "") -> str:
        """a tool that must stay off a trivial prompt"""
        return "ok"

    async def _classify(message, history=None):
        return decision
    monkeypatch.setattr(agent, "classify_intent", _classify)
    return agent


def _run(agent, message, decision):
    events: list[dict] = []
    resp = asyncio.run(agent.stream_react(
        message, on_event=events.append, decision=decision, effort=decision.effort, max_steps=4))
    return resp, events


def test_hi_takes_the_lean_fast_lane_and_names_who_answered(monkeypatch, tmp_path):
    decision = IntentDecision(intent="conversation", effort=1, agentic=False, reasoning_depth="skip")
    prov = _RecordingProvider([["Hi! ", "How can I help?"]])
    agent = _agent(prov, decision, monkeypatch, tmp_path)
    resp, events = _run(agent, "hi", decision)

    call = prov.calls[0]
    assert call["model"] == "aitherzeal-35b", "trivial turn goes to the fast local lane"
    assert call["kwargs"]["priority"] == "interactive"
    assert call["kwargs"]["reasoning_budget"] == 0
    assert "Available tools" not in call["system"] and "ACTION:" not in call["system"]
    assert "lookup" not in call["system"]
    assert resp.content.strip() == "Hi! How can I help?"

    route = [e for e in events if e["type"] == "route"][-1]
    assert route["requested"] == "aither-orchestrator", "the configured alias, not the lane model"
    assert route["routed_to"] == "aitherzeal-35b"
    assert route["served_by"] == "aitherzeal-35b" and route["backend_label"] == "RTX 5090"
    assert route["lane"] == "trivial" and route["lean_prompt"] is True
    assert route["ttft_ms"] is not None

    phases = [e["phase"] for e in events if e["type"] == "phase"]
    assert phases[:3] == ["recalling", "prompting", "waiting_model"]
    assert "streaming" in phases
    # The answer streamed as tokens, not held to the end.
    assert "".join(e["text"] for e in events if e["type"] == "token").strip() == "Hi! How can I help?"


def test_a_non_trivial_turn_keeps_the_full_prompt_and_configured_model(monkeypatch, tmp_path):
    decision = IntentDecision(intent="command", effort=5, agentic=True, reasoning_depth="skip")
    prov = _RecordingProvider([["FINAL: done"]])
    agent = _agent(prov, decision, monkeypatch, tmp_path)
    _resp, events = _run(agent, "restart the fleet", decision)

    call = prov.calls[0]
    assert call["model"] is None, "no fast-lane model override"
    assert "lookup" in call["system"] and "ACTION:" in call["system"]
    assert call["kwargs"]["priority"] == "interactive"
    assert "reasoning_budget" not in call["kwargs"]
    route = [e for e in events if e["type"] == "route"][-1]
    assert route["lane"] == "interactive" and route["lean_prompt"] is False


def test_fast_lane_failure_retries_on_the_configured_model(monkeypatch, tmp_path):
    decision = IntentDecision(intent="conversation", effort=1, agentic=False, reasoning_depth="skip")
    prov = _RecordingProvider([RuntimeError("503 no stand-ins"), ["Hello there, friend."]])
    agent = _agent(prov, decision, monkeypatch, tmp_path)
    resp, events = _run(agent, "hi", decision)

    assert [c["model"] for c in prov.calls] == ["aitherzeal-35b", "aither-orchestrator"]
    assert resp.content.strip() == "Hello there, friend."
    assert any(e["type"] == "degraded" and e["stage"] == "fast_lane" for e in events)
    assert not any(e["type"] == "error" for e in events)


def test_kill_switch_restores_the_old_single_prompt(monkeypatch, tmp_path):
    monkeypatch.setenv("ADK_LEAN_TRIVIAL_TURNS", "0")
    decision = IntentDecision(intent="conversation", effort=1, agentic=False, reasoning_depth="skip")
    prov = _RecordingProvider([["FINAL: hi"]])
    agent = _agent(prov, decision, monkeypatch, tmp_path)
    _run(agent, "hi", decision)
    assert prov.calls[0]["model"] is None
    assert "ACTION:" in prov.calls[0]["system"]


def test_lean_identity_keeps_only_the_self_description():
    persona = "You are Aither, the orchestrator.\nBe brief.\n\n## Your approach\n1. COORDINATE\n" + "x" * 5000
    p = tl.lean_system_prompt(persona, "")
    assert p.startswith("You are Aither, the orchestrator.\nBe brief.")
    assert "COORDINATE" not in p and len(p) < 1000
    # A persona that is one long paragraph is capped, never dropped.
    assert tl.lean_system_prompt("y" * 5000, "").startswith("y" * 100)
    assert len(tl.lean_system_prompt("y" * 5000, "")) < 1000


def test_trivial_turn_tries_the_primary_before_a_forced_open_failover_ladder(monkeypatch, tmp_path):
    """ADK_DAEMON_FAST_FAILOVER forces the primary's circuit open so every turn starts on
    the Spark rung. A trivial turn must go to the primary (scheduler -> 5090) first."""
    decision = IntentDecision(intent="conversation", effort=1, agentic=False, reasoning_depth="skip")
    prov = _RecordingProvider([["Hi there!"]])
    agent = _agent(prov, decision, monkeypatch, tmp_path)
    spark = _RecordingProvider([["from spark"]])
    agent.llm._failover_providers = [("llamacpp_spark", spark)]
    monkeypatch.setattr(agent.llm, "_is_primary_circuit_open", lambda *_a, **_k: True)

    resp, events = _run(agent, "hi", decision)
    assert resp.content.strip() == "Hi there!"
    assert len(prov.calls) == 1 and spark.calls == []
    route = [e for e in events if e["type"] == "route"][-1]
    assert route["served_on"] == agent.llm._provider_name


def test_a_non_trivial_turn_still_starts_on_the_forced_ladder(monkeypatch, tmp_path):
    decision = IntentDecision(intent="command", effort=5, agentic=True, reasoning_depth="skip")
    prov = _RecordingProvider([["FINAL: primary"]])
    agent = _agent(prov, decision, monkeypatch, tmp_path)
    spark = _RecordingProvider([["FINAL: spark"]])
    agent.llm._failover_providers = [("llamacpp_spark", spark)]
    monkeypatch.setattr(agent.llm, "_is_primary_circuit_open", lambda *_a, **_k: True)

    _resp, events = _run(agent, "restart the fleet", decision)
    assert prov.calls == [] and len(spark.calls) == 1, "non-trivial turns keep the daemon's ladder"
    route = [e for e in events if e["type"] == "route"][-1]
    assert route["served_on"] == "llamacpp_spark" and route["backend_label"] == "DGX Spark :8124"


def test_backend_label_names_the_rung_hardware_over_the_model_id():
    assert tl.backend_label("deepseek-v4-flash", "llamacpp_spark") == "DGX Spark :8124"
    assert tl.backend_label("aither-zeal-27b-5090", "llamacpp_local") == "RTX 5090 :8098"
    assert tl.backend_label("deepseek-v4-flash-pool", "microscheduler_pool") == "DGX pool via :8150"
    assert tl.backend_label("aitherzeal-35b", "desktop") == "RTX 5090"


def test_short_non_agentic_lines_are_classified_by_keyword_without_the_llm():
    """A greeting must not wait on (or be lost to a timeout of) the LLM classifier."""
    from adk import server

    class _Mem:
        async def get_history(self, sid, limit=50):
            return []

    class _Agent:
        memory = _Mem()

        async def classify_intent(self, message, history=None):  # pragma: no cover
            raise AssertionError("the LLM classifier must not run for a greeting")

    d = asyncio.run(server._classify_turn(_Agent(), "hi", "s"))
    assert d is not None and d.agentic is False and d.effort <= tl.TRIVIAL_MAX_EFFORT


def test_control_only_input_is_never_a_trivial_turn():
    decision = IntentDecision(
        intent="conversation", effort=1, agentic=False, reasoning_depth="skip"
    )
    assert tl.is_trivial_turn("\x03", decision, 1) is False
    assert tl.is_trivial_turn("\x03\r\n", decision, 1) is False
    assert tl.is_trivial_turn(
        "Call shell_exec with 'python3 -m awmodel.mesh_sync --json' and summarize telemetry.",
        decision, 2,
    ) is False
    assert tl.is_trivial_turn("Run awmodel sync", decision, 2) is False
    assert tl.is_trivial_turn("hi", decision, 1) is True


def test_bare_command_dump_nudges_to_shell_exec(monkeypatch, tmp_path):
    """When a model echoes a bare shell command with zero tools called, stream_react
    must nudge it to execute via shell_exec instead of returning a silent no-op."""
    decision = IntentDecision(intent="command", effort=3, agentic=True, reasoning_depth="skip")
    prov = _RecordingProvider([
        ["python3 -m awmodel.mesh_sync --json"],
        ['ACTION: shell_exec\nINPUT: {"command": "python3 -m awmodel.mesh_sync --json"}'],
        ['FINAL: sync ok'],
    ])
    agent = _agent(prov, decision, monkeypatch, tmp_path)
    ran: list[str] = []

    @agent.tool
    def shell_exec(command: str = "") -> str:
        """run shell command"""
        ran.append(command)
        return '{"ok": true}'

    resp, _events = _run(
        agent,
        "Call shell_exec with 'python3 -m awmodel.mesh_sync --json' and summarize.",
        decision,
    )
    assert ran == ["python3 -m awmodel.mesh_sync --json"]
    assert "sync ok" in resp.content


def test_lean_stream_never_emits_raw_xml_tool_call_tokens(monkeypatch, tmp_path):
    """If a model emits `<tool_call><function=...>` on a lean turn, the scanner must
    route it to action recovery rather than streaming raw XML tokens to the user."""
    decision = IntentDecision(
        intent="conversation", effort=1, agentic=False, reasoning_depth="skip"
    )
    prov = _RecordingProvider([
        ["<tool_call", ">\n<function=ping", ">\n</function>\n</tool_call>"],
        ["FINAL: pong"],
    ])
    agent = _agent(prov, decision, monkeypatch, tmp_path)
    resp, events = _run(agent, "check status", decision)
    emitted_tokens = "".join(e.get("text", "") for e in events if e.get("type") == "token")
    assert "<tool_call" not in emitted_tokens
    assert "<function=" not in emitted_tokens
    assert "pong" in resp.content
