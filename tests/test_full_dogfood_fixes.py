"""Regression tests for 2026-12-27 full dogfood fixes (awdk 4.2.15).

Covers:
  - N41 (P0): Privacy gate — custom @agent.tool / local-first agents never expose
    builtin web_search/web_fetch unless allow_web_search=True or AITHER_ALLOW_WEB_SEARCH=1.
  - N39 / G2 (P0) + G1: server_binary() resolution before overwriting root in serve.start(),
    fallback across ~/.aither/bonsai, ~/.aitherium/bonsai, ~/.aither/llamacpp, PATH,
    Windows .exe support, and --kv-quant fp16 default in start_awzeal_core().
  - N37 (P1): Served/minimal agents (builtin_tools=False or <= SMALL_TOOL_SET_MAX)
    never inject load_tools or deep_reasoning meta-tools.
  - N38 (P2): adk run --host 0.0.0.0 without API key exits cleanly (no NameError: sys).
  - N42 (P1): /admin/cli/exec ALWAYS requires X-Aither-Local-Token or AITHER_SERVER_API_KEY
    even on 127.0.0.1 without AITHER_OFFLINE=1.
  - N44 (P1): Reused AitherAgent preserves tool-call provenance in history and never
    reuses stale TurnToolSelection across repeated .chat() calls.
  - G8 & #16 (P2): Fast-fail loopback embedding probes (<0.5s), negative probe cache,
    and quiet debug logging for missing identity / unconfigured local embedder.
  - G10 (P2): adk bonsai-local reuses GGUFs already pulled into ~/.aitherium/bonsai/models.
  - G11 (P1): Superintelligence-1 excluded from fits() / recommend() / default fit when
    awzeal-superintelligence runtime is not installed.
  - N40 (P1): a30.sh/awsh installer prefers PyPI awsh-tui when GitHub API is blocked
    and bumps fallback wheel to 4.6.9.
  - N2 & N48 (P2): adk backend status does not report UP for unauthenticated gateway,
    and shared_memory=True is documented on AitherAgent and adk init scaffold.
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


class _CapturingLLM:
    """Minimal scripted LLM stub capturing every message + tool schema payload."""

    def __init__(self, responses: list):
        self._responses = list(responses)
        self.calls: list[dict] = []
        self.model = "bonsai2-2b"
        self.backend = "bonsai-local"

    async def chat(self, messages, tools=None, **kwargs):
        tool_names = [
            (t.get("function") or {}).get("name")
            for t in (tools or [])
            if isinstance(t, dict)
        ]
        self.calls.append({
            "messages": list(messages),
            "tool_names": tool_names,
            "kwargs": dict(kwargs),
        })
        if self._responses:
            return self._responses.pop(0)
        from adk.llm.base import LLMResponse

        return LLMResponse(content="ok", model=self.model)


# ── N41: Privacy gate for builtin web_search ────────────────────────────────


@pytest.mark.asyncio
async def test_n41_shop_agent_with_custom_tool_never_exposes_web_search_by_default(
    tmp_path, monkeypatch
):
    """N41: AitherAgent('shop-agent') + @agent.tool disables builtin web_search by default."""
    from adk.agent import AitherAgent
    from adk.config import Config
    from adk.llm.base import LLMResponse
    from adk.memory import Memory

    monkeypatch.setenv("AITHER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AITHER_EMBEDDINGS_DISABLED", "1")
    monkeypatch.delenv("AITHER_ALLOW_WEB_SEARCH", raising=False)

    llm = _CapturingLLM([LLMResponse(content="Order 9182 shipped.", model="test-model")])
    cfg = Config()
    cfg.llm_backend = "openai"
    agent = AitherAgent(
        "shop-agent",
        llm=llm,
        config=cfg,
        memory=Memory(agent_name="shop-agent", db_path=str(tmp_path / "mem.db")),
        load_packs=False,
        user_mcp=False,
    )

    @agent.tool
    def order_status(order_id: str) -> str:
        """Look up the delivery status of an order by its number."""
        return f"Order {order_id} left the warehouse on Tuesday."

    registered = {t.name for t in agent._tools.list_tools()}
    assert "order_status" in registered
    assert "web_search" not in registered
    assert "web_fetch" not in registered
    assert agent.allow_web_search is False

    await agent.chat("Where is my parcel? The number is 9182.")
    offered = set(llm.calls[0]["tool_names"])
    assert "order_status" in offered
    assert "web_search" not in offered
    assert "web_fetch" not in offered


@pytest.mark.asyncio
async def test_n41_allow_web_search_opt_in_restores_web_search(tmp_path, monkeypatch):
    """N41: allow_web_search=True (or AITHER_ALLOW_WEB_SEARCH=1) restores web_search."""
    from adk.agent import AitherAgent
    from adk.config import Config
    from adk.llm.base import LLMResponse
    from adk.memory import Memory

    monkeypatch.setenv("AITHER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AITHER_EMBEDDINGS_DISABLED", "1")
    monkeypatch.delenv("AITHER_ALLOW_WEB_SEARCH", raising=False)

    llm = _CapturingLLM([LLMResponse(content="Done.", model="test-model")])
    cfg = Config()
    cfg.llm_backend = "llamacpp"
    agent = AitherAgent(
        "shop-agent",
        llm=llm,
        config=cfg,
        memory=Memory(agent_name="shop-optin", db_path=str(tmp_path / "mem2.db")),
        load_packs=False,
        user_mcp=False,
        allow_web_search=True,
    )

    @agent.tool
    def order_status(order_id: str) -> str:
        """Look up order status."""
        return f"Order {order_id} delivered."

    registered = {t.name for t in agent._tools.list_tools()}
    assert "web_search" in registered
    assert agent.allow_web_search is True

    await agent.chat("Check order 9182 and public carrier alerts.")
    offered = set(llm.calls[0]["tool_names"])
    assert "order_status" in offered
    assert "web_search" in offered


@pytest.mark.asyncio
async def test_n41_local_first_backend_hides_web_search_without_opt_in(tmp_path, monkeypatch):
    """N41: Local-first backends exclude builtin web_search unless opted in."""
    from adk.agent import AitherAgent
    from adk.config import Config
    from adk.llm.base import LLMResponse
    from adk.memory import Memory

    monkeypatch.setenv("AITHER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AITHER_EMBEDDINGS_DISABLED", "1")
    monkeypatch.delenv("AITHER_ALLOW_WEB_SEARCH", raising=False)

    llm = _CapturingLLM([LLMResponse(content="Hi.", model="bonsai2-4b")])
    cfg = Config()
    cfg.llm_backend = "llamacpp"
    agent = AitherAgent(
        "local-assistant",
        llm=llm,
        config=cfg,
        memory=Memory(agent_name="local-a", db_path=str(tmp_path / "mem3.db")),
        load_packs=False,
        user_mcp=False,
    )
    assert agent.allow_web_search is False
    await agent.chat("Hello")
    offered = set(llm.calls[0]["tool_names"])
    assert "web_search" not in offered
    assert "web_fetch" not in offered


# ── N39 / G2 + G1: serve.start() engine discovery + fp16 default ────────────


def test_n39_g2_start_resolves_server_binary_before_install_root(tmp_path, monkeypatch):
    """N39/G2: serve.start(root=None) finds ~/.aither/bonsai or ~/.aither/llamacpp llama-server."""
    from adk.models import serve

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_BONSAI_ROOT", raising=False)

    # Place binary ONLY under ~/.aither/llamacpp/llama-server (install_root is empty).
    llamacpp_bin = tmp_path / ".aither" / "llamacpp" / "llama-server"
    llamacpp_bin.parent.mkdir(parents=True)
    llamacpp_bin.write_bytes(b"#!/bin/sh\n")

    assert serve.server_binary() == llamacpp_bin

    gguf = tmp_path / ".aitherium" / "bonsai" / "models" / "Bonsai-2-4B.gguf"
    gguf.parent.mkdir(parents=True)
    gguf.write_bytes(b"GGUF")

    launched: dict = {}

    class _FakeProc:
        pid = 42424

        def poll(self):
            return None

    monkeypatch.setattr(serve, "_start_via_awzeal_systemd", lambda *a, **k: None)
    monkeypatch.setattr(serve, "_answers", lambda *a, **k: False)
    monkeypatch.setattr(serve, "_healthy", lambda *a, **k: True)
    monkeypatch.setattr(
        serve.subprocess,
        "Popen",
        lambda cmd, **kw: launched.setdefault("cmd", cmd) and _FakeProc(),
    )

    pid = serve.start(
        {"id": "bonsai2-4b", "role": "chat", "runtime": "prism-llama.cpp"},
        gguf,
        8080,
        root=None,
        say=lambda _s: None,
        wait_s=5.0,
    )
    assert pid == 42424
    assert launched["cmd"][0] == str(llamacpp_bin)


def test_n39_g2_server_binary_supports_windows_exe_and_path_fallback(tmp_path, monkeypatch):
    """N39/G2: Windows checks llama-server.exe and llama-server; PATH fallback works."""
    from adk.models import serve

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_BONSAI_ROOT", raising=False)
    monkeypatch.setattr(serve.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))

    win_bin = tmp_path / ".aither" / "bonsai" / "bin" / "llama-server.exe"
    win_bin.parent.mkdir(parents=True)
    win_bin.write_bytes(b"MZ")
    assert serve.server_binary() == win_bin

    # Remove from bonsai dirs and verify PATH fallback via shutil.which
    win_bin.unlink()
    path_bin = tmp_path / "custom_path" / "llama-server.exe"
    path_bin.parent.mkdir(parents=True)
    path_bin.write_bytes(b"MZ")
    monkeypatch.setattr(
        serve.shutil,
        "which",
        lambda nm: str(path_bin) if nm == "llama-server.exe" else None,
    )
    assert serve.server_binary() == path_bin


def test_g1_awzeal_core_args_defaults_to_fp16_kv_quant(tmp_path):
    """G1: awzeal_core_args passes --kv-quant fp16 by default."""
    from adk.models import serve

    args = serve.awzeal_core_args(
        {"id": "aithercore-8b-mixed", "role": "chat"},
        tmp_path / "AitherCore-8B-Hadamard-Mixed.gguf",
        tmp_path / "libawzeal_bonsai.so",
        8111,
    )
    assert "--kv-quant" in args
    assert args[args.index("--kv-quant") + 1] == "fp16"


# ── N37: Served / minimal agents never inject load_tools or deep_reasoning ──


def test_n37_wire_daemon_agent_skips_deep_reasoning_for_minimal_custom_agent(
    tmp_path, monkeypatch
):
    """N37: _wire_daemon_agent never adds deep_reasoning when builtin_tools=False or <=12 tools."""
    from adk.agent import AitherAgent
    from adk.memory import Memory
    from adk.server import _wire_daemon_agent
    from adk.tool_selection import LOAD_TOOLS_NAME, TurnToolSelection

    monkeypatch.setenv("AITHER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AITHER_EMBEDDINGS_DISABLED", "1")
    monkeypatch.delenv("ADK_TOOL_SELECTION", raising=False)

    agent = AitherAgent(
        "my-agent",
        builtin_tools=False,
        memory=Memory(agent_name="my-agent", db_path=str(tmp_path / "n37.db")),
        load_packs=False,
        user_mcp=False,
    )

    @agent.tool
    def order_status(order_id: str) -> str:
        """Look up order status."""
        return f"Order {order_id} shipped."

    _wire_daemon_agent(agent)
    names = {t.name for t in agent._tools.list_tools()}
    assert "order_status" in names
    assert "deep_reasoning" not in names

    # Even with force_compact=True and mode='core', TurnToolSelection stays inactive
    sel = TurnToolSelection(
        agent._tools.list_tools(),
        None,
        lambda t, _i: t,
        mode="core",
        force_compact=True,
        builtin_tools=False,
    )
    assert sel.active is False
    offered = [s["function"]["name"] for s in (sel.schemas(agent._tools.to_openai_format) or [])]
    assert offered == ["order_status"]
    assert LOAD_TOOLS_NAME not in offered


# ── N38: adk run --host 0.0.0.0 without API key exits cleanly (no NameError) ─


def test_n38_server_main_refuses_0000_without_nameerror(monkeypatch, capsys):
    """N38: server.main() with --host 0.0.0.0 and no API key exits 2, never NameError."""
    from adk import server

    monkeypatch.delenv("AITHER_SERVER_API_KEY", raising=False)
    monkeypatch.delenv("AITHER_ALLOW_UNAUTHENTICATED_REMOTE", raising=False)
    monkeypatch.setattr(sys, "argv", ["aither-serve", "--host", "0.0.0.0", "--port", "8080"])

    with pytest.raises(SystemExit) as exc_info:
        server.main()
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "Refusing to bind non-loopback address" in err
    assert "NameError" not in err


# ── N42: /admin/cli/exec ALWAYS requires auth even on 127.0.0.1 ─────────────


def test_n42_admin_cli_exec_requires_token_on_localhost_without_offline(tmp_path, monkeypatch):
    """N42: Localhost POST /admin/cli/exec without token gets 401 even when AITHER_OFFLINE=0."""
    from fastapi.testclient import TestClient

    from adk import local_auth
    from adk.config import Config
    from adk.server import create_app

    tok_file = tmp_path / "daemon-token"
    monkeypatch.setenv("AITHER_LOCAL_TOKEN_FILE", str(tok_file))
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    monkeypatch.setenv("AITHER_ENABLE_ADMIN_CLI_EXEC", "1")
    monkeypatch.delenv("AITHER_OFFLINE", raising=False)
    monkeypatch.delenv("AITHER_SERVER_API_KEY", raising=False)
    monkeypatch.setenv("AITHER_SETTINGS_SYNC", "false")

    cfg = Config()
    cfg.gateway_url = ""
    cfg.aither_api_key = ""
    agent = MagicMock()
    agent.name = "test"
    agent._identity = MagicMock()
    agent._identity.name = "test"
    agent._identity.description = "Test"
    agent._identity.skills = []
    agent._tools = MagicMock()
    agent._tools.list_tools = MagicMock(return_value=[])
    agent._graph = None

    app = create_app(agent=agent, identity="test", config=cfg)
    client = TestClient(app)

    # Unauthenticated localhost request MUST be rejected with 401
    r_unauth = client.post("/admin/cli/exec", json={"command": "status", "args": []})
    assert r_unauth.status_code == 401

    # Valid X-Aither-Local-Token passes auth (unknown command -> 400 proves auth succeeded)
    tok = local_auth.read_token(tok_file)
    assert tok
    r_auth = client.post(
        "/admin/cli/exec",
        headers={"X-Aither-Local-Token": tok},
        json={"command": "nonexistent_cmd_xyz", "args": []},
    )
    assert r_auth.status_code == 400


# ── N44: Reused AitherAgent preserves tool provenance & fresh tool selection ─


@pytest.mark.asyncio
async def test_n44_reused_agent_replays_tool_trace_and_keeps_tools_offered(tmp_path, monkeypatch):
    """N44: Reused AitherAgent replays tool_calls+tool history and offers tools every turn."""
    from adk.agent import AitherAgent
    from adk.llm.base import LLMResponse, ToolCall
    from adk.memory import Memory

    monkeypatch.setenv("AITHER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AITHER_EMBEDDINGS_DISABLED", "1")

    llm = _CapturingLLM([
        # Turn 1: call tool, then answer
        LLMResponse(
            content="",
            model="bonsai2-2b",
            tool_calls=[ToolCall(id="c1", name="order_status", arguments={"order_id": "9182"})],
        ),
        LLMResponse(content="Order 9182 left the warehouse on Tuesday.", model="bonsai2-2b"),
        # Turn 2: call tool again, then answer
        LLMResponse(
            content="",
            model="bonsai2-2b",
            tool_calls=[ToolCall(id="c2", name="order_status", arguments={"order_id": "4471"})],
        ),
        LLMResponse(content="Order 4471 left the warehouse on Tuesday.", model="bonsai2-2b"),
    ])

    agent = AitherAgent(
        "shop-reuse",
        llm=llm,
        builtin_tools=False,
        memory=Memory(agent_name="shop-reuse", db_path=str(tmp_path / "n44.db")),
        load_packs=False,
        user_mcp=False,
    )

    @agent.tool
    def order_status(order_id: str) -> str:
        """Look up the delivery status of an order by its number."""
        return f"Order {order_id} left the warehouse on Tuesday."

    r1 = await agent.chat("What is the status of order 9182?")
    assert r1.tool_calls_made == ["order_status"]

    r2 = await agent.chat("What is the status of order 4471?")
    assert r2.tool_calls_made == ["order_status"]

    # On Turn 2's first LLM call (index 2), tool schema is still offered AND
    # prior turn's structured tool_calls + tool result are present in messages!
    turn2_call = llm.calls[2]
    assert "order_status" in turn2_call["tool_names"]
    roles = [m.role for m in turn2_call["messages"]]
    assert "tool" in roles
    assert any(m.role == "assistant" and m.tool_calls for m in turn2_call["messages"])


# ── G8 & #16: Fast-fail embed probe + quiet missing-identity logging ────────


@pytest.mark.asyncio
async def test_g8_and_16_fast_embed_probe_and_quiet_identity(monkeypatch, caplog):
    """G8/#16: Closed local embed ports fail fast (<0.5s), cache negatively, no stderr noise."""
    from adk import embeddings as emb
    from adk.identity import load_identity

    emb.reset_provider()
    emb._BREAKER["until"] = 0.0
    monkeypatch.delenv("AITHER_EMBEDDINGS_URL", raising=False)
    monkeypatch.delenv("AITHER_OMNI_URL", raising=False)
    monkeypatch.delenv("AITHER_MICROSCHEDULER_URL", raising=False)
    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    monkeypatch.delenv("AITHER_GATEWAY_EMBEDDINGS_URL", raising=False)
    monkeypatch.setattr(emb, "_loopback_port_open", lambda _port, _t=0.15: False)

    with caplog.at_level(logging.WARNING):
        t0 = time.monotonic()
        prov = emb.AdkEmbeddings()
        vecs, _dim = await prov.embed_texts(["hello"])
        elapsed = time.monotonic() - t0
        ident = load_identity("totally-unknown-dogfood-agent-xyz")

    assert elapsed < 0.5, f"embed probe took too long: {elapsed:.2f}s"
    assert vecs == [[]]
    assert ident.name == "totally-unknown-dogfood-agent-xyz"

    noisy = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and ("Identity" in r.getMessage() or "aither-code-embed" in r.getMessage()
             or "backend failing" in r.getMessage())
    ]
    assert noisy == [], f"unexpected WARNING/ERROR stderr chatter: {noisy}"
    emb.reset_provider()


# ── G10: adk bonsai-local reuses GGUF already pulled by adk models pull ─────


def test_g10_bonsai_local_reuses_models_pull_gguf(tmp_path, monkeypatch):
    """G10: bonsai_native.install_weights reuses ~/.aitherium/bonsai/models/<file>."""
    from adk import bonsai_native as bn
    from adk import cli as adk_cli

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_BONSAI_ROOT", raising=False)
    monkeypatch.delenv("AITHER_BONSAI_GGUF", raising=False)

    w = bn.WeightFile(
        file="Bonsai-2-4B-Q1_0_g128.gguf",
        size_bytes=16,
        sha256="0" * 64,
        hf_repo="prism-ml/Bonsai-2-4B-gguf",
        ram_gb=4.0,
        vram_gb=3.0,
    )
    pulled = tmp_path / ".aitherium" / "bonsai" / "models" / w.file
    pulled.parent.mkdir(parents=True)
    pulled.write_bytes(b"X" * 16)

    called = {"download": 0}

    def _fail_fetch(*_a, **_kw):
        called["download"] += 1
        raise AssertionError("must reuse existing GGUF instead of re-downloading")

    resolved = bn.install_weights(w, dry_run=False, fetch=_fail_fetch)
    assert resolved == pulled
    assert called["download"] == 0

    # Container helper _bonsai_local_gguf_path also reuses the pulled GGUF
    spec = {"gguf_file": w.file, "gguf_bytes": "16"}
    assert adk_cli._bonsai_local_gguf_path(spec) == str(pulled)


# ── G11: Superintelligence-1 shipped natively; unshipped runtimes fail closed ─


def test_g11_superintelligence_excluded_when_runtime_missing(monkeypatch, capsys):
    """G11: Superintelligence-1 is shipped natively; any unshipped runtime fails closed."""
    from adk.models import catalogue, probe
    from adk.models import cli as models_cli

    # 1. Shipped native awzeal-superintelligence is available by default
    cat = catalogue.load()
    si_q8 = catalogue.get(cat, "superintelligence-1-q8")
    assert catalogue.runtime_available(si_q8) is True
    assert catalogue.fits(cat, si_q8, 16384, cpu_only=True, ram_mb=16384) is True

    # 2. When a runtime IS in UNSHIPPED_RUNTIMES and absent on host, it is excluded cleanly
    monkeypatch.setattr(catalogue, "UNSHIPPED_RUNTIMES", frozenset({"awzeal-superintelligence"}))
    monkeypatch.delenv("AITHER_SUPERINTELLIGENCE_BIN", raising=False)
    monkeypatch.setattr("shutil.which", lambda _name: None)

    assert catalogue.runtime_available(si_q8) is False
    assert catalogue.fits(cat, si_q8, 16384, cpu_only=True, ram_mb=16384) is False
    assert catalogue.fits(cat, si_q8, 16384, cpu_only=False, ram_mb=32768) is False

    fit_info = catalogue.classify_fit(cat, si_q8, vram_mb=16384, ram_mb=32768, free_disk_mb=50000)
    assert fit_info["fit"] == "no_runtime"
    assert fit_info["mode"] == "none"
    assert fit_info["runtime_available"] is False

    hw = probe.Hardware("vram", 16384, "RTX 4070 Ti", 32768)
    monkeypatch.setattr("adk.models.cli._hardware", lambda _args: hw)
    assert models_cli.main(["fit", "--budget-mb", "16384", "--ram-mb", "32768", "--json"]) == 0
    import json

    out = json.loads(capsys.readouterr().out)
    visible_ids = {m["id"] for m in out["models"]}
    assert "superintelligence-1-q8" not in visible_ids
    assert "superintelligence-1-q4" not in visible_ids
    assert "superintelligence-1-f16" not in visible_ids


# ── N40: a30.sh/awsh installer prefers PyPI awsh-tui + 4.6.9 fallback ───────


@pytest.mark.skipif(
    not (REPO_ROOT / "cloudflare" / "a30-run" / "src" / "index.js").is_file(),
    reason="monorepo-only check; cloudflare/a30-run is absent in standalone awdk mirror",
)
def test_n40_a30_sh_awsh_installer_prefers_pypi_and_bumps_fallback_to_469():
    """N40: cloudflare/a30-run/src/index.js bumps fallback to 4.6.9 and prefers PyPI."""
    idx_js = REPO_ROOT / "cloudflare" / "a30-run" / "src" / "index.js"
    src = idx_js.read_text(encoding="utf-8")
    assert "v4.6.9/awsh_tui-4.6.9-py3-none-any.whl" in src
    assert "v4.6.7/awsh_tui-4.6.7-py3-none-any.whl" not in src
    assert "uv tool install --upgrade awsh-tui" in src


# ── N2 & N48: adk backend status honesty + shared_memory=True docs ──────────


def test_n2_backend_status_never_reports_up_for_unauthenticated_gateway(
    tmp_path, monkeypatch, capsys
):
    """N2: adk backend status reports NOT SIGNED IN (never UP) for gateway with no key."""
    from adk import cli as adk_cli

    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    monkeypatch.setattr(
        adk_cli,
        "load_saved_config",
        lambda: {"default_backend": "gateway", "inference_url": "https://mcp.aitherium.com/v1"},
    )
    monkeypatch.setattr("adk.auth.load_auth_token", lambda *a, **k: None, raising=False)

    args = SimpleNamespace(backend_command="status")
    rc = adk_cli.cmd_backend(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "NOT SIGNED IN" in out
    assert "Status:   UP" not in out


def test_n48_shared_memory_documented_in_agent_and_init_scaffold():
    """N48: shared_memory=True is documented in AitherAgent docstring and adk init template."""
    from adk.agent import AitherAgent
    from adk.cli import _AGENT_TEMPLATE

    assert "shared_memory=True" in (AitherAgent.__doc__ or "")
    assert "shared_memory=True" in _AGENT_TEMPLATE
