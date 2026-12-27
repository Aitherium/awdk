"""Regression tests for Final Report P0/P1/P2 findings (N3, N8, N9, N17, N18, N22, N24, N25)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient


class _RecordingLLM:
    """Stub LLM that records every messages/tools payload it receives."""

    provider_name = "llamacpp"
    model = "stub-model"

    def __init__(self, reply: str = "Understood, noted.") -> None:
        self.reply = reply
        self.calls: list[dict] = []

    async def chat(self, messages, tools=None, **kwargs):
        from adk.llm.base import LLMResponse

        serialized_msgs = [
            {"role": getattr(m, "role", ""), "content": getattr(m, "content", "")}
            for m in messages
        ]
        tool_names = [
            (t.get("function") or {}).get("name", "")
            for t in (tools or [])
            if isinstance(t, dict)
        ]
        self.calls.append({
            "messages": serialized_msgs,
            "tool_names": tool_names,
            "kwargs": dict(kwargs),
        })
        return LLMResponse(
            content=self.reply,
            model=self.model,
            tokens_used=2,
            prompt_tokens=1,
            completion_tokens=1,
        )


@pytest.mark.asyncio
async def test_n8_cross_session_memory_graph_isolated(tmp_path, monkeypatch):
    """N8 (P0): Alice's memory graph facts must NEVER leak into Bob's prompt."""
    from adk.agent import AitherAgent
    from adk.graph_memory import GraphMemory
    from adk.memory import Memory
    from adk.turn_memory import graph_block

    monkeypatch.delenv("AITHER_CROSS_SESSION_MEMORY", raising=False)
    monkeypatch.setenv("AITHER_DATA_DIR", str(tmp_path))

    llm = _RecordingLLM()
    mem = Memory(agent_name="n8_test", db_path=str(tmp_path / "mem.db"))
    graph = GraphMemory(agent_name="n8_test", db_path=str(tmp_path / "graph.db"))

    agent = AitherAgent(
        name="n8_test",
        llm=llm,
        memory=mem,
        builtin_tools=False,
        user_mcp=False,
        sandbox_only=True,
    )
    agent._graph = graph

    # Reproduce v-session-leak.log verbatim:
    await agent.chat("My locker number 1 is LIME-401.", session_id="alice-1")
    await agent.chat("What is my locker number 1?", session_id="bob-1")

    assert len(llm.calls) == 2
    bob_prompt = "\n".join(str(m["content"]) for m in llm.calls[1]["messages"])
    assert "LIME-401" not in bob_prompt, f"Cross-session leak into bob-1: {bob_prompt}"
    assert "session:alice-1" not in bob_prompt

    # Streaming helper graph_block must also isolate sessions
    bob_block = await graph_block(agent, "What is my locker number 1?", session_id="bob-1")
    assert "LIME-401" not in bob_block

    # Alice's own session CAN still recall her own locker fact
    alice_block = await graph_block(agent, "What is my locker number 1?", session_id="alice-1")
    assert "LIME-401" in alice_block

    # Explicit opt-in via AITHER_CROSS_SESSION_MEMORY=1 enables cross-session recall
    monkeypatch.setenv("AITHER_CROSS_SESSION_MEMORY", "1")
    shared_block = await graph_block(agent, "What is my locker number 1?", session_id="bob-1")
    assert "LIME-401" in shared_block

    # Anonymous/default session resolver never hands out a shared "default" session ID
    agent._session_id = "default"
    s1 = agent._resolve_session_id(None)
    s2 = agent._resolve_session_id("")
    assert s1.startswith("anon-") and s2.startswith("anon-") and s1 != s2


@pytest.mark.asyncio
async def test_n9_register_config_never_writes_openai_and_routes_locally(tmp_path, monkeypatch):
    """N9 (P0): register_config writes default_backend='llamacpp' and routes locally."""
    from adk import llamacpp_setup
    from adk.config import Config
    from adk.llm import LLMRouter
    from tests.conftest import _real_load_saved_config

    cfg_dir = tmp_path / ".aither"
    cfg_path = cfg_dir / "config.json"
    monkeypatch.setattr(llamacpp_setup, "AITHER_HOME", cfg_dir)
    monkeypatch.setattr(llamacpp_setup, "CONFIG_PATH", cfg_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_DATA_DIR", str(cfg_dir))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-dummy-must-not-be-used")
    monkeypatch.delenv("AITHER_LLM_BACKEND", raising=False)
    monkeypatch.delenv("AITHER_LLM_BASE_URL", raising=False)
    monkeypatch.setattr(
        "adk.config.load_saved_config",
        lambda p=None: _real_load_saved_config(p or cfg_path),
    )

    accel = llamacpp_setup.AccelInfo(
        os_family="linux", arch="x64", kind="cpu", name="CPU", vram_gb=0.0, ram_gb=16.0
    )
    llamacpp_setup.register_config(8209, Path("/tmp/x.gguf"), "Q4_K_M", accel)

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["default_backend"] != "openai"
    assert saved["default_backend"] == "llamacpp"
    assert saved["inference_url"] == "http://localhost:8209/v1"

    cfg = Config.from_env()
    assert cfg.llm_backend == "llamacpp"
    assert cfg.llm_base_url == "http://localhost:8209/v1"

    router = LLMRouter(config=cfg)
    provider = await router.get_provider()
    assert router.provider_name == "llamacpp"
    base_url = str(getattr(provider, "base_url", "") or getattr(provider, "_base_url", ""))
    assert "localhost:8209" in base_url
    assert "api.openai.com" not in base_url


def test_n25_quickstart_local_bonsai_honors_model_without_llamacpp_fallback(monkeypatch):
    """N25: --backend bonsai --model bonsai2-4b plans native bonsai-local, not llama.cpp."""
    from adk import cli, llamacpp_setup, local_backends, local_model_server

    accel = llamacpp_setup.AccelInfo(
        os_family="linux", arch="x64", kind="cpu", name="CPU", vram_gb=0.0, ram_gb=16.0
    )
    monkeypatch.setattr(llamacpp_setup, "detect_accel", lambda: accel)
    monkeypatch.setattr(local_backends, "docker_available", lambda: False)
    monkeypatch.setattr(local_model_server, "find_local_model_server", lambda: None)

    def _fail_llamacpp(*_a, **_kw):
        pytest.fail("must not fall back to llamacpp_setup.install when --backend bonsai")

    monkeypatch.setattr(llamacpp_setup, "install", _fail_llamacpp)

    captured: dict = {}

    def _fake_bonsai_local(bargs):
        captured["model"] = bargs.model
        captured["container"] = bargs.container
        captured["dry_run"] = bargs.dry_run
        captured["port"] = bargs.port
        return 0

    monkeypatch.setattr(cli, "cmd_bonsai_local", _fake_bonsai_local)

    args = SimpleNamespace(
        backend="bonsai",
        model="bonsai2-4b",
        port=8090,
        dry_run=True,
        api_key="",
    )
    rc = cli.cmd_quickstart_local(args)
    assert rc == 0
    assert captured["model"] == "bonsai2-4b"
    assert captured["container"] is False
    assert captured["dry_run"] is True


@pytest.mark.asyncio
async def test_n3_tools_registry_and_callable_always_offered_on_turn_1(tmp_path, monkeypatch):
    """N3: Custom tools via tools=[registry] or tools=[fn] are never dropped on ordinary asks."""
    from adk.agent import AitherAgent
    from adk.memory import Memory
    from adk.tools import ToolRegistry

    monkeypatch.setenv("ADK_TOOL_SELECTION", "core")
    monkeypatch.setenv("AITHER_DATA_DIR", str(tmp_path))

    reg = ToolRegistry()

    def get_order_status(order_id: str) -> str:
        """Look up the status of an order."""
        return f"order {order_id}: shipped"

    reg.register(get_order_status)

    def check_inventory(sku: str) -> str:
        """Check inventory for a SKU."""
        return f"sku {sku}: 42"

    llm_reg = _RecordingLLM(reply="Order 9182 is shipped.")
    agent_reg = AitherAgent(
        name="n3_reg",
        llm=llm_reg,
        tools=[reg],
        memory=Memory(agent_name="n3_reg", db_path=str(tmp_path / "m1.db")),
        user_mcp=False,
    )
    assert "get_order_status" in agent_reg._user_tool_names
    await agent_reg.chat("What is the status of order 9182?", session_id="s-reg")
    assert "get_order_status" in llm_reg.calls[0]["tool_names"]

    llm_fn = _RecordingLLM(reply="42 in stock.")
    agent_fn = AitherAgent(
        name="n3_fn",
        llm=llm_fn,
        tools=[check_inventory],
        memory=Memory(agent_name="n3_fn", db_path=str(tmp_path / "m2.db")),
        user_mcp=False,
    )
    assert "check_inventory" in agent_fn._user_tool_names
    await agent_fn.chat("What is the status of order 9182?", session_id="s-fn")
    assert "check_inventory" in llm_fn.calls[0]["tool_names"]


def test_n17_free_tier_fleet_or_pack_license_error_returns_clean_402_not_500(monkeypatch):
    """N17: LicenseError from fleet.py / pack gate returns clean 402 JSON, never 500."""
    from adk.licensing import Entitlements, License, LicenseManager, Tier
    from adk.server import create_app

    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    monkeypatch.setenv("AITHER_LICENSE_ENFORCE", "1")
    monkeypatch.setenv("AITHER_NO_MCP_AUTO", "1")

    free_lm = LicenseManager(
        license=License(
            tier=Tier.COMMUNITY,
            entitlements=Entitlements.for_tier(Tier.COMMUNITY),
        )
    )
    monkeypatch.setattr("adk.licensing.get_license_manager", lambda: free_lm)

    app = create_app(fleet_agents=["aither", "lyra"])
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.post("/chat", json={"message": "hello fleet", "session_id": "s-lic"})
        assert resp.status_code in (402, 403), (resp.status_code, resp.text)
        data = resp.json()
        assert data.get("error") == "entitlement_required"
        msg = data.get("message", "").lower()
        assert "tier" in msg or "fleet" in msg or "pack" in msg


@pytest.mark.asyncio
async def test_n18_interrupted_turn_abandoned_on_boot_unless_opted_in(tmp_path, monkeypatch):
    """N18: Orphaned turns are NOT silently executed on boot unless AITHER_RESUME_INTERRUPTED=1."""
    from adk import turn_journal as tj
    from adk.agent import AitherAgent
    from adk.memory import Memory

    monkeypatch.delenv("AITHER_RESUME_INTERRUPTED", raising=False)
    assert tj.auto_resume_enabled() is False

    db_path = str(tmp_path / "tj.db")
    llm = _RecordingLLM()
    agent = AitherAgent(
        name="n18_agent",
        llm=llm,
        memory=Memory(agent_name="n18_agent", db_path=db_path),
        builtin_tools=False,
        user_mcp=False,
        sandbox_only=True,
    )

    journal = tj.journal_at(db_path)
    # Seed an orphaned in-flight turn from a dead PID and prior boot ID
    turn_id = journal.accept(
        session_id="sess-crash",
        agent="n18_agent",
        mode="chat",
        message="expensive prompt that died mid-flight",
        kwargs={},
        auth_bound=False,
        cwd=str(tmp_path),
    )
    # Mark owner as dead PID + different boot so turn.orphaned() is True
    with journal._connect() as conn:
        rows = conn.execute(
            "SELECT id, payload FROM turn_journal WHERE turn_id = ? AND kind = 'turn_accepted'",
            (turn_id,),
        ).fetchall()
        for row_id, raw_payload in rows:
            payload = json.loads(raw_payload)
            payload["pid"] = 99999999
            payload["boot"] = "deadboot0000"
            conn.execute(
                "UPDATE turn_journal SET payload = ? WHERE id = ?",
                (json.dumps(payload), row_id),
            )

    async def _get_agent(_name=None):
        return agent

    report = await tj.resume_open_turns(
        _get_agent, wait=True, auto_resume=tj.auto_resume_enabled()
    )
    assert report["resumed"] == []
    assert report["tasks"] == 0
    assert len(report["abandoned"]) == 1
    assert len(llm.calls) == 0, "Interrupted turn must NOT silently call the LLM on boot"
    assert journal.open_turns() == []

    # Opt-in check
    monkeypatch.setenv("AITHER_RESUME_INTERRUPTED", "1")
    assert tj.auto_resume_enabled() is True


def test_n22_import_get_global_registry_from_adk():
    """N22: `from adk import get_global_registry` works cleanly."""
    from adk import get_global_registry
    from adk.tools import ToolRegistry

    reg = get_global_registry()
    assert isinstance(reg, ToolRegistry)


@pytest.mark.asyncio
async def test_n24_workspace_scan_and_awgraph_exclude_home_kit_dirs(tmp_path):
    """N24: `adk start` from $HOME excludes ~/.aither, ~/.local, ~/.cache, etc."""
    from awgraph.graph import discover_files
    from awgraph.multilang import DEFAULT_EXCLUDE_DIRS

    from adk.cli import _WORKSPACE_SCAN_EXCLUDE_DIRS

    required = {
        ".aither", ".aitherium", ".local", ".cache", ".venv",
        "venv", "node_modules", ".git", "__pycache__", ".npm",
        ".cargo", ".rustup",
    }
    assert required.issubset(_WORKSPACE_SCAN_EXCLUDE_DIRS)
    assert required.issubset(set(DEFAULT_EXCLUDE_DIRS))

    # Build a simulated $HOME tree with kit/cache dirs and one real project file
    for excluded in (".aither", ".aitherium", ".local", ".cache", ".venv", ".npm", ".cargo"):
        d = tmp_path / excluded
        d.mkdir(parents=True, exist_ok=True)
        (d / "noise.py").write_text("x = 1\n", encoding="utf-8")
    real_file = tmp_path / "my_app.py"
    real_file.write_text("def hello():\n    return 'ok'\n", encoding="utf-8")

    files, _elapsed = await discover_files(tmp_path, extensions={".py"})
    rel = {p.relative_to(tmp_path).as_posix() for p in files}
    assert "my_app.py" in rel
    assert not any(p.startswith(".") for p in rel), f"Indexed hidden kit dirs: {rel}"
