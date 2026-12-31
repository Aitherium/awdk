"""Regression tests for Cycle-2 dogfood findings and aw* reasoning brick stack.

Covers:
  - N53: Custom @agent.tool with builtin_tools=True skips platform doctrine,
         omits load_tools / aw_pack_* clutter, excludes daemon deep_reasoning,
         and preserves tool name on Message(role="tool").
  - N44: Multi-turn tool trace replay covers >5 turns (up to 20) and steers
         reused sessions back to their user tool if skipped.
  - N49 / N50 / N51 / N54 / R2 / R3 / R4 / R7:
         default_cpu_threads(), AWZEAL_CORE_PINNED_COMMIT, fp16 default KV quant,
         build-win/ + libawzeal_*.dll discovery, --cuda-lib + --threads,
         MoTE dispatch to awzeal_qwen4_v2_serve.py, stop_ours/stop_all_ours +
         adk models stop, and sync_tui_config().
  - R1:  awzeal start --model <missing> refuses with exit code 1 instead of substituting.
  - R5:  bonsai_native.override_placement falls back to PTQ1_0 when PQ2_0 unavailable.
  - G9 / G11 / G14 / N2:
         probe._nvidia parses free_mb, catalogue.rows() hides unshipped runtimes
         (superintelligence-1-*) unless --all, aitherzeal-35b purpose says >=16 GB GPUs,
         and OpenAI-compat 401 appends adk quickstart-local next step.
  - aw* reasoning bricks:
         TOOLPACK_ALIASES ("reasoning", "awbricks", "coding", "research") and
         IDENTITY_DEFAULTS wire instruments (awrepl/awrecurse/awpredict), graph,
         and git cleanly while keeping CORE_TOOL_NAMES <= 14.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from adk import AitherAgent
from adk.llm.base import LLMResponse, ToolCall


def test_n53_custom_tool_with_builtins_skips_doctrine_and_pack_clutter(monkeypatch):
    """N53: Developer @agent.tool + builtin_tools=True stays focused on the user's tool."""
    monkeypatch.delenv("ADK_TOOL_SELECTION", raising=False)
    captured: list[dict] = []

    replies = [
        LLMResponse(
            content="",
            model="orchestrator-v18",
            tool_calls=[ToolCall(id="call_1", name="order_status", arguments={"order_id": "42"})],
        ),
        LLMResponse(content="Order 42 left the warehouse on Tuesday.", model="orchestrator-v18"),
    ]

    async def _chat(messages, tools=None, **_kw):
        captured.append({"messages": list(messages), "tools": list(tools or [])})
        return replies[len(captured) - 1]

    llm = MagicMock()
    llm.chat = AsyncMock(side_effect=_chat)
    llm.provider_name = "mock"

    agent = AitherAgent(
        "support-bot",
        system_prompt="You are a concise order support assistant.",
        llm=llm,
        builtin_tools=True,
    )
    agent._graph = None
    agent._typed = None
    agent._skills = None
    agent._auto_neurons = None

    @agent.tool
    def order_status(order_id: str) -> str:
        """Look up order status."""
        return f"Order {order_id} left the warehouse on Tuesday."

    resp = asyncio.run(agent.chat("Where is order 42?", session_id="s-n53"))
    assert "left the warehouse" in resp.content
    assert "order_status" in resp.tool_calls_made

    # Turn 1 system prompt must NOT inject AitherOS platform doctrine ("disposable" / Six Pillars)
    sys_msg = captured[0]["messages"][0].content
    assert "Platform first" not in sys_msg
    assert "order_status" in [t["function"]["name"] for t in captured[0]["tools"]]
    tool_names = {t["function"]["name"] for t in captured[0]["tools"]}
    assert "load_tools" not in tool_names
    assert not any(n.startswith("aw_pack_") for n in tool_names)
    assert "skill_search" not in tool_names
    assert "load_pack_skill" not in tool_names

    # Turn 2 must carry Message(role="tool", name="order_status")
    tool_msgs = [m for m in captured[1]["messages"] if getattr(m, "role", "") == "tool"]
    assert tool_msgs
    assert tool_msgs[-1].name == "order_status"


def test_n53_server_omits_deep_reasoning_for_user_agents():
    """N53 / N37: adk.server never injects daemon deep_reasoning onto non-daemon agents."""
    from adk.server import _register_daemon_reasoning_tool

    llm = MagicMock()
    user_agent = AitherAgent("support-bot", llm=llm, builtin_tools=True)
    _register_daemon_reasoning_tool(user_agent)
    assert user_agent._tools.get("deep_reasoning") is None

    daemon_agent = AitherAgent("adk-daemon", llm=llm, builtin_tools=False)
    _register_daemon_reasoning_tool(daemon_agent)
    assert daemon_agent._tools.get("deep_reasoning") is not None


def test_n44_reused_session_replays_over_5_turns_and_steers():
    """N44: Reused session preserves >5 tool traces and steers back if model skips tool."""
    call_count = 0
    captured_msgs: list[list] = []

    async def _chat(messages, tools=None, **_kw):
        nonlocal call_count
        call_count += 1
        captured_msgs.append(list(messages))
        if call_count == 1:
            # Model tries to answer turn 6 from memory without calling order_status
            return LLMResponse(content="Order 600 left the warehouse on Tuesday.", model="bonsai")
        if call_count == 2:
            # After N44 steering prompt, model calls the user tool
            return LLMResponse(
                content="",
                model="bonsai",
                tool_calls=[ToolCall(id="c6", name="order_status", arguments={"order_id": "600"})],
            )
        return LLMResponse(content="Order 600 is out for delivery.", model="bonsai")

    llm = MagicMock()
    llm.chat = AsyncMock(side_effect=_chat)
    llm.provider_name = "mock"

    agent = AitherAgent("order-bot", llm=llm, builtin_tools=False)
    agent._graph = None
    agent._typed = None
    agent._skills = None
    agent._auto_neurons = None

    @agent.tool
    def order_status(order_id: str) -> str:
        """Look up order status."""
        return f"Order {order_id} is out for delivery."

    # Seed 6 prior turns of history + tool traces via the agent's real memory & recorder
    sid = "s-n44"
    for i in range(1, 7):
        asyncio.run(agent.memory.add_message(sid, "user", f"Where is order {i}?"))
        asyncio.run(agent.memory.add_message(sid, "assistant", f"Order {i} shipped."))
        agent._record_turn_tool_trace(
            sid,
            f"Order {i} shipped.",
            [
                {
                    "id": f"c{i}",
                    "name": "order_status",
                    "arguments": json.dumps({"order_id": str(i)}),
                    "result": f"Order {i} shipped.",
                }
            ],
        )

    resp = asyncio.run(agent.chat("Where is order 600?", session_id=sid))
    assert "out for delivery" in resp.content
    assert "order_status" in resp.tool_calls_made
    # All 6 prior tool traces must have been replayed into Turn 1 (not capped at 3)
    replayed_tool_msgs = [m for m in captured_msgs[0] if getattr(m, "role", "") == "tool"]
    assert len(replayed_tool_msgs) == 6
    assert all(m.name == "order_status" for m in replayed_tool_msgs)


def test_n49_n50_n51_r2_r3_r4_r7_n54_serve_and_catalogue(tmp_path, monkeypatch):
    """Verify awzeal-core serve args, Windows build-win discovery, fp16, stop, and TUI sync."""
    from adk.models import catalogue, serve

    # N51: fp16 default everywhere
    assert catalogue.DEFAULT_KV_QUANT == "fp16"
    assert serve.DEFAULT_KV_QUANT == "fp16"

    # N50 / v1.8.0: pinned commit includes FP16 TC prefill, Ada-safe MoEC,
    # V4 server fixes, MTP, and prebuilt Windows DLLs
    assert serve.AWZEAL_CORE_PINNED_COMMIT == "1038a38433a2a44026702bee2964f071409becd0"

    # N49: default_cpu_threads respects 4-core CPU (never oversubscribes to 8)
    monkeypatch.delenv("AWZEAL_THREADS", raising=False)
    monkeypatch.setattr(serve.os, "sched_getaffinity", lambda _pid: {0, 1, 2, 3}, raising=False)
    assert serve.default_cpu_threads() == 4

    # R2 / R3 / R4: Windows build-win/ DLL discovery (CPU, CUDA, Qwen4 MoTE)
    core = tmp_path / "awzeal-core"
    (core / "python").mkdir(parents=True)
    (core / "build-win").mkdir(parents=True)
    (core / "python" / "awzeal_serve.py").write_text("# serve\n", encoding="utf-8")
    (core / "python" / "awzeal_qwen4_v2_serve.py").write_text("# qwen4\n", encoding="utf-8")
    (core / "python" / "awzeal_superintelligence_serve.py").write_text("# si\n", encoding="utf-8")
    (core / "build-win" / "libawzeal_bonsai.dll").write_bytes(b"MZ")
    (core / "build-win" / "libawzeal_cuda.dll").write_bytes(b"MZ")
    (core / "build-win" / "libawzeal_qwen4_v2.dll").write_bytes(b"MZ")
    (core / "build-win" / "libawzeal_superintelligence.dll").write_bytes(b"MZ")

    found_cpu = serve.find_awzeal_core(core)
    assert found_cpu is not None and found_cpu[1].name == "libawzeal_bonsai.dll"
    found_cuda = serve.find_awzeal_cuda_lib(core)
    assert found_cuda is not None and found_cuda.name == "libawzeal_cuda.dll"
    found_q4 = serve.find_awzeal_qwen4_v2(core)
    assert found_q4 is not None and found_q4[1].name == "libawzeal_qwen4_v2.dll"
    found_si = serve.find_awzeal_superintelligence(core)
    assert found_si is not None and found_si[1].name == "libawzeal_superintelligence.dll"
    assert serve.is_superintelligence_model(
        {"id": "superintelligence-1-q8", "runtime": "awzeal-superintelligence"}
    ) is True

    # R2 in catalogue.awzeal_runtime_available()
    monkeypatch.delenv("AITHER_AWZEAL_AVAILABLE", raising=False)
    monkeypatch.setenv("AITHER_AWZEAL_CORE_DIR", str(core))
    assert catalogue.awzeal_runtime_available() is True

    # awzeal_core_args passes --kv-quant fp16, --threads, and --cuda-lib
    gguf = tmp_path / "AitherCore-8B.gguf"
    gguf.write_bytes(b"GGUF")
    argv = serve.awzeal_core_args(
        {"id": "aithercore-8b-mixed"},
        gguf,
        found_cpu[1],
        8199,
        cuda_lib=found_cuda,
    )
    assert "--kv-quant" in argv and argv[argv.index("--kv-quant") + 1] == "fp16"
    assert "--threads" in argv and argv[argv.index("--threads") + 1] == "4"
    assert "--cuda-lib" in argv and argv[argv.index("--cuda-lib") + 1] == str(found_cuda)

    # R4: is_qwen4_v2_model identifies AitherZeal 35B MoTE
    assert serve.is_qwen4_v2_model({"id": "aitherzeal-35b", "runtime": "awzeal-qwen4-v2"}) is True
    assert serve.is_qwen4_v2_model({"id": "aithercore-8b-mixed", "runtime": "awzeal"}) is False
    q4_argv = serve.awzeal_qwen4_v2_args({"id": "aitherzeal-35b"}, gguf, found_q4[1], 8199)
    assert "--gguf" in q4_argv and "--kv-quant" in q4_argv
    assert "--ple-mode" in q4_argv and q4_argv[q4_argv.index("--ple-mode") + 1] == "auto"
    si_argv = serve.awzeal_superintelligence_args(
        {"id": "superintelligence-1-q8", "max_ctx": 2048}, gguf, found_si[1], 8135
    )
    assert "--model" in si_argv and "--threads" in si_argv and "--ctx" in si_argv

    # N54: sync_tui_config updates ~/.aither/tui/config.yaml when tui dir exists
    aither_home = tmp_path / ".aither"
    (aither_home / "tui").mkdir(parents=True)
    monkeypatch.setenv("AITHER_HOME", str(aither_home))
    serve.sync_tui_config("aithercore-8b-mixed", "http://127.0.0.1:8199/v1")
    tui_text = (aither_home / "tui" / "config.yaml").read_text(encoding="utf-8")
    assert "aithercore-8b-mixed" in tui_text
    assert "http://127.0.0.1:8199/v1" in tui_text


def test_r1_awzeal_start_refuses_missing_explicit_model(tmp_path, monkeypatch, capsys):
    """R1: awzeal start --model <missing> exits 1 instead of silently picking another GGUF."""
    import argparse

    from adk import awzeal_cli

    # Put an unrelated GGUF on disk to prove it is NOT silently substituted
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "AitherCore-14B-v2.1-PTQ2_A32.gguf").write_bytes(b"GGUF")

    args = argparse.Namespace(
        model_dir=str(models_dir),
        host="127.0.0.1",
        port=8199,
        model="aitherbits-4b-v2",
        dry_run=False,
        json=True,
        pull=False,
        upstream="",
    )
    rc = awzeal_cli.cmd_start(args)
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert "aitherbits-4b-v2" in out["error"]


def test_r5_bonsai_native_falls_back_to_ptq1_0_on_cuda():
    """R5: override_placement never selects PQ2_0 for a model that only ships PTQ1_0."""
    from adk import bonsai_native as bn
    from adk import llamacpp_setup as lcs

    accel = lcs.AccelInfo(
        os_family="windows",
        arch="x64",
        kind="cuda",
        name="RTX 4070 Ti SUPER",
        vram_gb=16.0,
        ram_gb=32.0,
    )
    s4 = bn.BONSAI_SIZES["bonsai2-4b"]
    base_plan = bn.plan_size(s4, accel)
    plan = bn.override_placement(base_plan, s4, accel, backend="cuda")
    assert plan.quant == "PTQ1_0"

    s27 = bn.BONSAI_SIZES["bonsai2-27b"]
    base27 = bn.plan_size(s27, accel)
    plan2 = bn.override_placement(base27, s27, accel, backend="cuda")
    assert plan2.quant in ("PTQ1_0", "PQ2_0")


def test_g9_g11_g14_n2_probe_catalogue_and_401(monkeypatch):
    """G9 free VRAM, G11 hide unshipped superintelligence, G14 16 GB copy, N2 401 guidance."""
    import httpx

    from adk.llm.openai_compat import _ensure_ok
    from adk.models import catalogue, probe

    # G9: probe._nvidia parses memory.total and memory.free
    fake_run = MagicMock(returncode=0, stdout="NVIDIA GeForce RTX 4070 Ti SUPER, 16376, 14800\n")
    monkeypatch.setattr(
        probe.shutil, "which", lambda name: "/usr/bin/nvidia-smi" if name == "nvidia-smi" else None
    )
    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **kw: fake_run)
    gpu, total_mb, free_mb = probe._nvidia()
    assert "4070 Ti SUPER" in gpu
    assert total_mb == 16376
    assert free_mb == 14800
    hw = probe.Hardware(
        kind="nvidia", budget_mb=total_mb, detail=gpu, ram_mb=32768, free_mb=free_mb
    )
    assert "free" in hw.describe()

    # G11 & G14: native awzeal-superintelligence is now shipped and visible; aitherzeal >=16 GB
    cat = catalogue.load()
    default_ids = {
        r["id"]
        for r in catalogue.rows(
            cat, 16384, include_refused=False, include_local_only=False, include_deprecated=False
        )
    }
    assert "superintelligence-1-q8" in default_ids
    assert "superintelligence-1-q4" in default_ids
    az35 = cat["models"]["aitherzeal-35b-v2"]
    assert ">=16 GB GPUs" in az35["purpose"]

    # N2: 401 message gives actionable $0 local quickstart next step
    req = httpx.Request("POST", "https://mcp.aitherium.com/v1/chat/completions")
    resp = httpx.Response(401, text='{"detail":"Missing bearer token"}', request=req)
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        _ensure_ok(resp)
    msg = str(exc_info.value)
    assert "adk quickstart-local" in msg
    assert "adk login" in msg


def test_awbricks_reasoning_stack_wired():
    """aw* reasoning bricks (awrepl/awrecurse/awpredict/awgraph/awgit) wired cleanly."""
    from adk import builtin_tools as bt
    from adk.tool_selection import CORE_TOOL_NAMES

    assert len(CORE_TOOL_NAMES) <= 14
    assert "reasoning" in bt.TOOLPACK_ALIASES
    assert "awbricks" in bt.TOOLPACK_ALIASES
    for pack_name in ("coding", "research", "reasoning", "awbricks"):
        cats = bt.TOOLPACK_ALIASES[pack_name]
        assert "graph" in cats and "instruments" in cats
    for ident in ("aither", "demiurge", "atlas", "lyra", "analyst", "hydra", "apollo"):
        assert "instruments" in bt.IDENTITY_DEFAULTS[ident]
        assert "graph" in bt.IDENTITY_DEFAULTS[ident]
    assert "git" in bt.IDENTITY_DEFAULTS["aither"]


def test_aitherzeal_35b_tool_turn_keeps_brief_thinking_enabled():
    """AitherZeal 35B keeps brief thinking (budget=160) on low-effort tool turns (Wesyn)."""
    from adk.llm.base import Message
    from adk.llm.openai_compat import OpenAIProvider, resolve_model_family_profile

    prof = resolve_model_family_profile("aitherzeal-35b-v2")
    assert prof is not None and prof.family == "aitherzeal"
    assert prof.disable_thinking_on_low_effort is False

    prov = OpenAIProvider(api_key="none", base_url="http://127.0.0.1:8199/v1")
    payload = prov._build_chat_payload(
        [Message(role="user", content="Remind me tomorrow at 9am to call the dentist.")],
        model="aitherzeal-35b",
        temperature=None,
        max_tokens=None,
        tools=[{"type": "function", "function": {"name": "remind_me", "parameters": {}}}],
        tool_choice=None,
        top_p=None,
        repetition_penalty=None,
        presence_penalty=None,
        reasoning_budget=None,
        call_priority=None,
        call_effort=2,
        top_k=None,
        min_p=None,
        reasoning_effort=None,
        metadata=None,
    )
    assert payload.get("chat_template_kwargs", {}).get("enable_thinking") is True
    assert payload.get("reasoning_budget") == 160
