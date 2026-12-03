"""Regression tests for awsh local-model defaults, slash commands, and self_update -P."""
from __future__ import annotations

import asyncio
import sys
from unittest.mock import AsyncMock, patch

import pytest

from adk.harnesses.agents import AgentRelaySession
from adk.harnesses.events import EventKind
from adk.harnesses.session import SessionConfig, SessionState
from adk.llm import LLMRouter
from adk.llm.openai_compat import OpenAIProvider
from adk.self_update import relaunch_argv
from adk.shell.llm_client import DirectLLMClient, auto_detect_backend


def test_vllm_and_lmstudio_never_default_to_gpt4o_mini():
    router_vllm = LLMRouter(provider="vllm", base_url="http://127.0.0.1:10000/v1")
    prov_vllm = router_vllm._create_provider("vllm", base_url="http://127.0.0.1:10000/v1")
    assert prov_vllm.default_model == "default"
    assert "gpt-4o" not in prov_vllm.default_model

    router_lm = LLMRouter(provider="lmstudio", base_url="http://127.0.0.1:1234/v1")
    prov_lm = router_lm._create_provider("lmstudio", base_url="http://127.0.0.1:1234/v1")
    assert prov_lm.default_model == "default"

    # Public OpenAI still defaults to gpt-4o-mini when no model is supplied
    prov_openai = OpenAIProvider(base_url="https://api.openai.com/v1")
    assert prov_openai.default_model == "gpt-4o-mini"

    # Any non-OpenAI URL defaults to "default", never "gpt-4o-mini"
    prov_local = OpenAIProvider(base_url="http://127.0.0.1:8098/v1")
    assert prov_local.default_model == "default"


def test_auto_detect_backend_prefers_local_over_openai_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-should-not-win")
    monkeypatch.delenv("AITHER_VLLM_URL", raising=False)
    monkeypatch.delenv("VLLM_URL", raising=False)
    monkeypatch.delenv("AITHER_LLM_URL", raising=False)
    monkeypatch.delenv("AITHER_LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("AITHER_LLAMACPP_URL", raising=False)

    async def fake_health(self: DirectLLMClient) -> bool:
        return self.base_url.startswith("http://127.0.0.1:8098")

    with patch.object(DirectLLMClient, "health_check", fake_health), patch.object(
        DirectLLMClient, "close", AsyncMock()
    ):
        client = asyncio.run(auto_detect_backend())

    assert client is not None
    assert client.base_url.startswith("http://127.0.0.1:8098")
    assert client.model != "gpt-4o-mini"


def test_relaunch_argv_injects_safe_path_flag(monkeypatch):
    monkeypatch.setattr(sys, "orig_argv", [sys.executable, "-m", "adk.cli", "harness", "serve"])
    argv = relaunch_argv()
    if sys.version_info >= (3, 11):
        assert argv[:3] == [sys.executable, "-P", "-m"]
    # Does not duplicate -P when already present
    monkeypatch.setattr(sys, "orig_argv", [sys.executable, "-P", "-m", "adk.cli", "harness", "serve"])
    argv2 = relaunch_argv()
    assert argv2.count("-P") == 1


def test_agent_relay_slash_commands_handled_locally(tmp_path):
    cfg = SessionConfig(harness="aither", cwd=".")
    sess = AgentRelaySession(
        "sess-slash-1", cfg, agent="aither", base_url="http://127.0.0.1:10001", root=tmp_path
    )
    sess.start()
    cursor = sess.last_seq

    # /help
    assert sess.send("/help") is True
    assert sess.state == SessionState.IDLE
    evts = sess.events_since(cursor)
    cursor = sess.last_seq
    notices = [e["text"] for e in evts if e["kind"] == EventKind.NOTICE.value]
    assert any("/model" in n and "/clear" in n for n in notices)
    assert any(e["kind"] == EventKind.TURN_COMPLETED.value for e in evts)

    # /model sets config.model live
    assert sess.send("/model bonsai-selfhost") is True
    assert sess.config.model == "bonsai-selfhost"
    evts = sess.events_since(cursor)
    cursor = sess.last_seq
    assert any("bonsai-selfhost" in e["text"] for e in evts if e["kind"] == EventKind.NOTICE.value)

    # /status reports updated model
    assert sess.send("/status") is True
    evts = sess.events_since(cursor)
    cursor = sess.last_seq
    assert any("bonsai-selfhost" in e["text"] for e in evts if e["kind"] == EventKind.NOTICE.value)

    # /clear resets harness_session_id
    sess.harness_session_id = "sess-123"
    assert sess.send("/clear") is True
    assert sess.harness_session_id == ""
    cursor = sess.last_seq

    # /stop while idle reports cleanly
    assert sess.send("/stop") is True
    evts = sess.events_since(cursor)
    assert any("no turn" in e["text"] for e in evts if e["kind"] == EventKind.NOTICE.value)
