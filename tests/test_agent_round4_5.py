"""Unit tests for Round 4-5 own-models audit fixes (N3, N29, N30, N31, N34, N35, N27)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest


class _RecordingLLM:
    """Stub LLM that records messages, tools, and kwargs."""

    provider_name = "llamacpp"
    model = "aithercore-8b"

    def __init__(self, reply: str = "42") -> None:
        self.reply = reply
        self.calls: list[dict] = []

    async def chat(self, messages, tools=None, **kwargs):
        from adk.llm.base import LLMResponse

        self.calls.append({
            "messages": [
                {"role": getattr(m, "role", ""), "content": getattr(m, "content", "")}
                for m in messages
            ],
            "tool_names": [
                (t.get("function") or {}).get("name", "")
                for t in (tools or [])
                if isinstance(t, dict)
            ],
            "kwargs": dict(kwargs),
        })
        return LLMResponse(
            content=self.reply,
            model=self.model,
            tokens_used=5,
            prompt_tokens=3,
            completion_tokens=2,
        )


# ── N3: First-run custom @agent.tool reliability & lean prompt ──────────────


@pytest.mark.asyncio
async def test_n3_builtin_tools_false_offers_custom_tool_directly_without_load_tools(
    tmp_path, monkeypatch
):
    """N3: AitherAgent(..., builtin_tools=False) with @agent.tool offers it on Turn 1."""
    from adk.agent import AitherAgent
    from adk.memory import Memory
    from adk.tool_selection import LOAD_TOOLS_NAME

    monkeypatch.delenv("ADK_TOOL_SELECTION", raising=False)
    monkeypatch.setenv("AITHER_DATA_DIR", str(tmp_path))

    llm = _RecordingLLM(reply="Result is 14.")
    agent = AitherAgent(
        name="my-agent",
        llm=llm,
        memory=Memory(agent_name="my-agent", db_path=str(tmp_path / "m.db")),
        builtin_tools=False,
        user_mcp=False,
        sandbox_only=True,
    )

    @agent.tool
    def double_number(x: int) -> str:
        """Double an integer."""
        return str(x * 2)

    await agent.chat("What is double 7?", session_id="s-n3-bare")
    assert 1 <= len(llm.calls) <= 2
    offered = llm.calls[0]["tool_names"]
    assert "double_number" in offered
    assert LOAD_TOOLS_NAME not in offered
    if len(llm.calls) == 2:
        assert llm.calls[1]["kwargs"].get("tool_choice") == "required"

    # Default system prompt stays lean (no built-in Six Pillars / awkno bloat).
    sys_msg = llm.calls[0]["messages"][0]["content"]
    assert "awkno" not in sys_msg
    assert "How to reason (the Six Pillars" not in sys_msg
    assert len(sys_msg) < 1200


def test_n3_tool_selection_small_set_and_explicit_core_override(monkeypatch):
    """N3: <=12 tools or builtin_tools=False disables load_tools unless env=core."""
    from adk.agent import _filter_tools_by_intent
    from adk.tool_selection import LOAD_TOOLS_NAME, TurnToolSelection
    from adk.tools import ToolRegistry

    monkeypatch.delenv("ADK_TOOL_SELECTION", raising=False)

    reg_small = ToolRegistry()
    for idx in range(5):
        def _make(n: int):
            def _fn(x: str) -> str:
                """Custom helper."""
                return f"{n}:{x}"
            _fn.__name__ = f"custom_tool_{n}"
            return _fn
        reg_small.register(_make(idx))

    sel_small = TurnToolSelection(
        reg_small.list_tools(), None, _filter_tools_by_intent
    )
    assert sel_small.active is False
    names = [s["function"]["name"] for s in sel_small.schemas(reg_small.to_openai_format)]
    assert LOAD_TOOLS_NAME not in names
    assert len(names) == 5

    # Explicit ADK_TOOL_SELECTION=core still compacts, while keeping always_include.
    monkeypatch.setenv("ADK_TOOL_SELECTION", "core")
    sel_core = TurnToolSelection(
        reg_small.list_tools(),
        None,
        _filter_tools_by_intent,
        always_include=["custom_tool_0"],
    )
    assert sel_core.active is True
    core_names = [s["function"]["name"] for s in sel_core.schemas(reg_small.to_openai_format)]
    assert "custom_tool_0" in core_names
    assert LOAD_TOOLS_NAME in core_names


def test_n3_large_builtin_set_still_includes_user_tools_and_builtin_false_offers_all(
    monkeypatch,
):
    """N3: 40+ builtin tools still offer user tools on Turn 1; builtin_tools=False offers all."""
    from adk.agent import _filter_tools_by_intent
    from adk.tool_selection import LOAD_TOOLS_NAME, TurnToolSelection

    monkeypatch.delenv("ADK_TOOL_SELECTION", raising=False)

    class _TD:
        def __init__(self, name: str):
            self.name = name
            self.intent_categories: list[str] = []

    large_tools = [_TD("file_read"), _TD("my_user_tool")] + [
        _TD(f"builtin_{i}") for i in range(45)
    ]

    # builtin_tools=True with 47 tools activates compaction, yet offers my_user_tool directly.
    sel_large = TurnToolSelection(
        large_tools,
        None,
        _filter_tools_by_intent,
        always_include=["my_user_tool"],
        builtin_tools=True,
    )
    assert sel_large.active is True
    offered_names = {t.name for t in sel_large.offered}
    assert "my_user_tool" in offered_names
    assert "file_read" in offered_names

    # builtin_tools=False with 20 tools offers all directly with zero load_tools.
    custom_20 = [_TD(f"user_op_{i}") for i in range(20)]
    sel_custom = TurnToolSelection(
        custom_20,
        None,
        _filter_tools_by_intent,
        builtin_tools=False,
    )
    assert sel_custom.active is False
    assert len(sel_custom.offered) == 20
    assert LOAD_TOOLS_NAME not in {t.name for t in sel_custom.offered}


# ── N29: Memory grounding header scoped to recalled prior facts only ────────


@pytest.mark.asyncio
async def test_n29_memory_graph_headers_never_refuse_new_tasks(tmp_path, monkeypatch):
    """N29: Both turn_memory.graph_block and agent.chat scope grounding to recalled facts."""
    from adk.agent import AitherAgent
    from adk.memory import Memory
    from adk.turn_memory import graph_block

    monkeypatch.setenv("AITHER_DATA_DIR", str(tmp_path))

    fake_node = SimpleNamespace(
        label="preference",
        content="User prefers dark mode.",
        metadata={},
    )

    class _FakeGraph:
        async def search(self, query, limit=5, **_kw):
            return [fake_node]

        async def recall_with_activation(self, query, limit=5, **_kw):
            return [fake_node]

        async def ingest_conversation(self, sid, messages):
            return 1

    llm = _RecordingLLM(reply="4")
    agent = AitherAgent(
        name="worker-n29",
        llm=llm,
        memory=Memory(agent_name="worker-n29", db_path=str(tmp_path / "m.db")),
        builtin_tools=False,
        user_mcp=False,
        sandbox_only=True,
    )
    agent._graph = _FakeGraph()

    block = await graph_block(agent, "Calculate 2 + 2", session_id="s-n29")
    assert "[MEMORY GRAPH]" in block
    assert "only" in block.lower()
    assert "never refuse" in block.lower()
    assert "tool call" in block.lower()

    await agent.chat("Calculate 2 + 2", session_id="s-n29")
    all_prompt = "\n".join(str(m["content"]) for m in llm.calls[0]["messages"])
    assert "[MEMORY GRAPH]" in all_prompt
    assert "applies only" in all_prompt.lower()
    assert "never refuse a new task, calculation, or tool call" in all_prompt.lower()


# ── N30: Local/loopback HTTP timeout defaults to 300s ───────────────────────


def test_n30_local_and_backend_timeouts_default_to_300s_with_overrides(monkeypatch):
    """N30: Local/loopback backends default to 300s; ADK/AITHER env & caller args override."""
    from adk.llm.awzeal import AwzealZeroLibcProvider
    from adk.llm.openai_compat import OpenAIProvider, _resolve_timeout

    monkeypatch.delenv("ADK_LLM_TIMEOUT", raising=False)
    monkeypatch.delenv("AITHER_LLM_TIMEOUT", raising=False)

    # Loopback URLs default to 300.0s
    assert _resolve_timeout(None, base_url="http://127.0.0.1:8209/v1") == 300.0
    assert _resolve_timeout(None, base_url="http://localhost:8000/v1") == 300.0
    assert _resolve_timeout(None, base_url="http://[::1]:11434/v1") == 300.0

    # Local backend names default to 300.0s even without a loopback URL
    for b in ("llamacpp", "bonsai-local", "awzeal", "ollama"):
        assert _resolve_timeout(None, base_url="", backend=b) == 300.0

    # Remote cloud URLs keep 120.0s default
    assert _resolve_timeout(None, base_url="https://api.openai.com/v1") == 120.0

    # OpenAIProvider wires read timeout to 300.0s on local endpoint
    local_prov = OpenAIProvider(base_url="http://127.0.0.1:8209/v1", backend="llamacpp")
    client = local_prov._client()
    assert client.timeout.read == 300.0

    # AwzealZeroLibcProvider defaults to 300.0s
    awz = AwzealZeroLibcProvider(endpoint="http://127.0.0.1:8126")
    assert awz.timeout == 300.0

    # ADK_LLM_TIMEOUT and AITHER_LLM_TIMEOUT overrides respected
    monkeypatch.setenv("AITHER_LLM_TIMEOUT", "240")
    assert _resolve_timeout(None, base_url="http://127.0.0.1:8209/v1") == 240.0
    monkeypatch.setenv("ADK_LLM_TIMEOUT", "420")
    assert _resolve_timeout(None, base_url="http://127.0.0.1:8209/v1") == 420.0

    # Explicit caller timeout always wins
    assert _resolve_timeout(75.0, base_url="http://127.0.0.1:8209/v1") == 75.0
    assert (
        AwzealZeroLibcProvider(endpoint="http://127.0.0.1:8126", timeout=90.0).timeout
        == 90.0
    )


# ── N31: quickstart-local avoids private GHCR pull without credentials ──────


@pytest.mark.parametrize(
    "accel_kind,vram_gb",
    [
        ("cpu", 0.0),
        ("cuda", 8.0),
    ],
)
def test_n31_quickstart_local_avoids_private_ghcr_without_credentials(
    accel_kind, vram_gb, tmp_path, monkeypatch, capsys
):
    """N31: Auto quickstart-local with Docker running and no GHCR creds picks native llamacpp."""
    from adk import cli, llamacpp_setup, local_backends, local_model_server

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / ".docker"))
    for k in ("GHCR_TOKEN", "GITHUB_TOKEN", "AITHER_GHCR_TOKEN"):
        monkeypatch.delenv(k, raising=False)

    accel = llamacpp_setup.AccelInfo(
        os_family="linux",
        arch="x64",
        kind=accel_kind,
        name="TestDevice",
        vram_gb=vram_gb,
        ram_gb=16.0,
    )
    monkeypatch.setattr(llamacpp_setup, "detect_accel", lambda: accel)
    monkeypatch.setattr(local_backends, "docker_available", lambda: True)
    monkeypatch.setattr(local_backends, "bonsai_available", lambda: False)
    monkeypatch.setattr(local_model_server, "find_local_model_server", lambda: None)

    def _fail_container(*_a, **_kw):
        pytest.fail("must not pull private GHCR container without credentials")

    monkeypatch.setattr(cli, "cmd_bonsai_local", _fail_container)
    monkeypatch.setattr(
        "adk.aithercore_local.start_aithercore_local", _fail_container
    )

    install_calls: list[dict] = []

    def _fake_install(**kw):
        install_calls.append(kw)
        return SimpleNamespace(
            success=True,
            port=kw.get("port", 8209),
            quant="Q4_K_M",
            accel=accel,
        )

    monkeypatch.setattr(llamacpp_setup, "install", _fake_install)

    args = SimpleNamespace(
        backend="auto",
        model=None,
        port=8209,
        dry_run=True,
        api_key="",
    )
    rc = cli.cmd_quickstart_local(args)
    assert rc == 0
    assert len(install_calls) == 1
    assert install_calls[0]["port"] == 8209
    out = capsys.readouterr().out
    assert "Backend: llamacpp" in out
    assert "default_model: aither-orchestrator" in out


def test_n31_register_config_persists_llamacpp_and_orchestrator_model(
    tmp_path, monkeypatch
):
    """N31: register_config saves llamacpp, endpoint URL, and aither-orchestrator."""
    from adk import llamacpp_setup

    cfg_dir = tmp_path / ".aither"
    cfg_path = cfg_dir / "config.json"
    monkeypatch.setattr(llamacpp_setup, "AITHER_HOME", cfg_dir)
    monkeypatch.setattr(llamacpp_setup, "CONFIG_PATH", cfg_path)

    accel = llamacpp_setup.AccelInfo(
        os_family="linux", arch="x64", kind="cpu", name="CPU", vram_gb=0.0, ram_gb=16.0
    )
    llamacpp_setup.register_config(8209, Path("/tmp/model.gguf"), "Q4_K_M", accel)

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["default_backend"] == "llamacpp"
    assert saved["setup_backend"] == "llamacpp"
    assert saved["inference_url"] == "http://localhost:8209/v1"
    assert saved["orchestrator_model"] == "aither-orchestrator"
    assert saved["default_model"] == "aither-orchestrator"
    assert saved["inference_model"] == "aither-orchestrator"


# ── N34 + N35 + N27: adk backend test truthfulness & gibberish detection ────


def test_n34_backend_test_gateway_fails_loudly_without_local_fallback(
    monkeypatch, capsys
):
    """N34: When backend is gateway, `adk backend test` hits gateway directly, never local."""
    from adk import cli
    from adk.llm.openai_compat import OpenAIProvider

    monkeypatch.setenv("AITHER_LLM_BACKEND", "gateway")
    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    monkeypatch.setattr(
        cli,
        "load_saved_config",
        lambda: {
            "default_backend": "gateway",
            "gateway_inference_url": "https://gateway.example.test/v1",
        },
    )

    # If LLMRouter.get_provider were called, it might auto-detect a running local server.
    async def _fail_router_detect(self):
        pytest.fail("gateway test must NOT fall back via LLMRouter.get_provider()")

    monkeypatch.setattr("adk.llm.LLMRouter.get_provider", _fail_router_detect)

    seen_urls: list[str] = []

    async def _fake_chat(self, messages, **kwargs):
        seen_urls.append(self.base_url)
        req = httpx.Request("POST", f"{self.base_url}/chat/completions")
        resp = httpx.Response(401, request=req, text="Unauthorized")
        raise httpx.HTTPStatusError("401 Unauthorized", request=req, response=resp)

    monkeypatch.setattr(OpenAIProvider, "chat", _fake_chat)

    rc = cli.cmd_backend(SimpleNamespace(backend_command="test"))
    assert rc == 1
    assert seen_urls == ["https://gateway.example.test/v1"]
    out = capsys.readouterr().out
    assert "Provider: gateway" in out
    assert "FAILED:" in out
    assert "Status: OK" not in out


def test_n35_n27_backend_test_uses_pong_prompt_and_detects_garbled_replies(
    monkeypatch, capsys
):
    """N35/N27: Deterministic PONG prompt + enable_thinking=False + garbled reply rejection."""
    from adk import cli
    from adk.llm.base import LLMResponse
    from adk.llm.openai_compat import OpenAIProvider

    monkeypatch.setenv("AITHER_LLM_BACKEND", "llamacpp")
    monkeypatch.setattr(
        cli,
        "load_saved_config",
        lambda: {
            "default_backend": "llamacpp",
            "inference_url": "http://127.0.0.1:8209/v1",
        },
    )

    # Verify OpenAIProvider._build_chat_payload keeps explicit chat_template_kwargs
    # even when effort=3 is passed on a local endpoint.
    prov = OpenAIProvider(base_url="http://127.0.0.1:8209/v1", backend="llamacpp")
    payload = prov._build_chat_payload(
        [SimpleNamespace(role="user", content="Reply with the single word: PONG",
                         tool_calls=None, tool_call_id=None, name=None, reasoning=None)],
        model="aither-orchestrator",
        temperature=None,
        max_tokens=32,
        tools=None,
        tool_choice=None,
        top_p=None,
        repetition_penalty=None,
        presence_penalty=None,
        reasoning_budget=None,
        call_priority=None,
        call_effort=3,
        top_k=None,
        min_p=None,
        reasoning_effort=None,
        metadata=None,
        stream=False,
        chat_template_kwargs={"enable_thinking": False},
    )
    assert payload["max_tokens"] == 32
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}

    # Check healthy PONG reply
    captured_calls: list[dict] = []

    class _FakeRouter:
        provider_name = "llamacpp"

        def __init__(self, reply: str) -> None:
            self._reply = reply

        async def get_provider(self):
            return MagicMock()

        async def chat(self, messages, **kwargs):
            captured_calls.append({
                "prompt": messages[0].content,
                "kwargs": dict(kwargs),
            })
            return LLMResponse(content=self._reply, model="aither-orchestrator", tokens_used=3)

    monkeypatch.setattr("adk.llm.LLMRouter", lambda config=None: _FakeRouter("PONG"))
    rc_ok = cli.cmd_backend(SimpleNamespace(backend_command="test"))
    assert rc_ok == 0
    assert captured_calls[0]["prompt"] == "Reply with the single word: PONG"
    assert captured_calls[0]["kwargs"]["max_tokens"] == 32
    assert captured_calls[0]["kwargs"]["chat_template_kwargs"] == {
        "enable_thinking": False
    }
    assert "Status: OK" in capsys.readouterr().out

    # Check garbled / nonsense replies fail non-zero with DEGRADED message
    for garbled in ("", "Owensay", "Oo", "!!!!!!!!!!", "!@#$%^&*()", "pong pong pong pong"):
        monkeypatch.setattr(
            "adk.llm.LLMRouter", lambda config=None, _g=garbled: _FakeRouter(_g)
        )
        rc_bad = cli.cmd_backend(SimpleNamespace(backend_command="test"))
        out = capsys.readouterr().out
        assert rc_bad == 1, f"Expected failure for garbled reply {garbled!r}, got {out}"
        assert (
            "Status: DEGRADED (garbled reply — check model/engine compatibility)" in out
        ), f"Missing DEGRADED status for {garbled!r}: {out}"
