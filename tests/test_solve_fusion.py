"""Tests for M2: `adk solve --fusion --preset` and `AitherAgent.solve_with_fusion`."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_AWDK = _ROOT / "awdk"
if str(_AWDK) not in sys.path:
    sys.path.insert(0, str(_AWDK))


def test_adk_solve_help_lists_fusion_and_resume_flags() -> None:
    import os
    import subprocess

    env = dict(os.environ)
    env["PYTHONPATH"] = str(_AWDK)
    proc = subprocess.run(
        [sys.executable, "-m", "adk", "solve", "--help"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--fusion" in proc.stdout
    assert "--preset" in proc.stdout
    assert "--work-dir" in proc.stdout
    assert "--resume-flow" in proc.stdout


@pytest.mark.parametrize("preset", ["sovereign", "balanced", "max"])
def test_cmd_solve_fusion_delegates_to_fusion_center(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preset: str
) -> None:
    import adk.fusion as fusion_mod
    from adk.commands.solve import cmd_solve

    recorded: dict[str, Any] = {}

    class _FakeCenter:
        def __init__(self, config: Any, **kwargs: Any) -> None:
            recorded["config"] = config
            recorded["kwargs"] = kwargs

        async def run(self, task: str, target: Any) -> Any:
            recorded["task"] = task
            recorded["target"] = target
            return fusion_mod.FusionResult(
                final_reply=f"solved via {preset}",
                spec="spec",
                ignis_passed=True,
                rounds=1,
                tool_calls=2,
                writes=1,
                wall_seconds=0.1,
            )

    monkeypatch.setattr(fusion_mod, "FusionCenter", _FakeCenter)

    args = SimpleNamespace(
        prompt="fix failing module",
        goal=None,
        fusion=True,
        preset=preset,
        work_dir=str(tmp_path),
        resume_flow=None,
        flow_script=None,
        flow_entrypoint="main",
        journal_dir=None,
        env="counter",
        mode="base",
        prism=False,
        door=False,
        target=5,
        steps=10,
        json=True,
    )
    rc = cmd_solve(args)
    assert rc == 0
    assert recorded["task"] == "fix failing module"
    assert str(recorded["target"].work_dir) == str(tmp_path.resolve())
    cfg = recorded["config"]
    assert cfg.preset == preset
    if preset == "sovereign":
        assert cfg.effective_allow_cloud_egress() is False
        assert cfg.max_trial_cost_usd == 0.0


def test_cmd_solve_without_fusion_keeps_legacy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import adk.commands.solve as solve_mod
    import adk.fusion as fusion_mod
    from adk.commands.solve import cmd_solve

    called = {"fusion": 0, "play": 0}

    class _ExplodingCenter:
        def __init__(self, *a: Any, **kw: Any) -> None:
            called["fusion"] += 1
            raise AssertionError("FusionCenter should not be called when --fusion is False")

    import dataclasses as _dc

    @_dc.dataclass
    class _FakeSolveResult:
        exit_code: int = 0
        won: bool = True
        reason: str = "ok"
        steps: int = 1
        llm_calls: int = 1
        actions: int = 1
        wall_s: float = 0.01

    async def _fake_play(env: Any, model: Any, cfg: Any, goal: Any, tee: Any) -> Any:
        called["play"] += 1
        return _FakeSolveResult()

    monkeypatch.setattr(fusion_mod, "FusionCenter", _ExplodingCenter)
    monkeypatch.setattr(solve_mod, "_play", _fake_play)
    monkeypatch.setitem(solve_mod.ENVIRONMENTS, "counter", lambda _a: object())
    monkeypatch.setattr(solve_mod, "_config", lambda _a: SimpleNamespace(budget=SimpleNamespace(max_llm_calls=5, max_actions=5, max_wall_s=10)))
    monkeypatch.setattr(solve_mod, "build_backend", lambda _a: object())
    monkeypatch.setattr(solve_mod, "resolve_label", lambda _m: "fake-model")

    args = SimpleNamespace(
        prompt=None,
        goal=None,
        fusion=False,
        preset="balanced",
        work_dir=".",
        resume_flow=None,
        flow_script=None,
        flow_entrypoint="main",
        journal_dir=None,
        env="counter",
        mode="base",
        prism="off",
        door="off",
        rollout="single",
        rollout_k=1,
        target=2,
        steps=5,
        json=True,
    )
    rc = cmd_solve(args)
    assert rc == 0
    assert called["fusion"] == 0
    assert called["play"] == 1


def test_aither_agent_solve_with_fusion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import adk.fusion as fusion_mod
    from adk.agent import AitherAgent

    recorded: dict[str, Any] = {}

    class _FakeCenter:
        def __init__(self, config: Any, **kwargs: Any) -> None:
            recorded["config"] = config

        async def run(self, task: str, target: Any) -> Any:
            recorded["task"] = task
            recorded["target"] = target
            return fusion_mod.FusionResult(
                final_reply="agent-fusion-ok",
                spec="spec",
                ignis_passed=True,
                rounds=1,
                tool_calls=1,
                writes=0,
                wall_seconds=0.1,
            )

    monkeypatch.setattr(fusion_mod, "FusionCenter", _FakeCenter)

    agent = AitherAgent(name="t", builtin_tools=False, fusion_preset="sovereign")
    assert agent.fusion_preset == "sovereign"
    assert agent.prefix_cache_stable is True

    res = asyncio.run(agent.solve_with_fusion("patch bug", work_dir=str(tmp_path)))
    assert res.ignis_passed is True
    assert res.final_reply == "agent-fusion-ok"
    assert recorded["config"].preset == "sovereign"
    assert recorded["config"].effective_allow_cloud_egress() is False
    assert str(recorded["target"].work_dir) == str(tmp_path.resolve())


def test_cai_agents_fusion_center_delegation_and_presets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _CAI_ROOT = _ROOT / "AitherOS" / "dev" / "bench"
    if str(_CAI_ROOT) not in sys.path:
        sys.path.insert(0, str(_CAI_ROOT))
    pytest.importorskip("coding_agent_index", reason="coding_agent_index lives in the monorepo")

    import adk.fusion as fusion_mod
    from coding_agent_index.agents import AitherOSFusionAgent, AwdkAgent, AwshAgent

    # AwdkAgent & AwshAgent support fusion=True + preset=...
    awdk_f = AwdkAgent(tmp_path / "awdk", fusion=True, preset="sovereign")
    assert awdk_f.opts["fusion"] is True
    assert awdk_f.opts["preset"] == "sovereign"
    assert awdk_f.opts["worker_model"] == "aither-fusion-sovereign"

    awsh_f = AwshAgent(tmp_path / "awsh", fusion=True, preset="balanced")
    assert awsh_f.opts["fusion"] is True
    assert awsh_f.opts["preset"] == "balanced"
    assert awsh_f.opts["worker_model"] == "aither-fusion-balanced"

    # AitherOSFusionAgent delegates to FusionCenter when use_fusion_center=True or patched
    recorded: dict[str, Any] = {}

    class _FakeCenter:
        def __init__(self, cfg: Any, *, on_usage=None, on_event=None, session_runner=None, chat_runner=None) -> None:
            recorded["cfg"] = cfg
            recorded["on_usage"] = on_usage
            recorded["on_event"] = on_event

        async def run(self, task: str, target: Any) -> Any:
            recorded["task"] = task
            recorded["target"] = target
            if recorded["on_event"]:
                recorded["on_event"]({"t": 1.0, "kind": "fusion_delegated", "round": 1})
            if recorded["on_usage"]:
                recorded["on_usage"]("fast_worker", "aitherzeal-35b", 120, 40, 30)
            return fusion_mod.FusionResult(
                final_reply="delegated-ok",
                spec="spec",
                ignis_passed=True,
                rounds=1,
                tool_calls=1,
                writes=0,
                wall_seconds=0.1,
            )

    monkeypatch.setattr(fusion_mod, "FusionCenter", _FakeCenter)
    agent = AitherOSFusionAgent(tmp_path / "fusion", preset="sovereign", use_fusion_center=True)
    ctx = type("Ctx", (), {"metadata": {}, "cost_usd": 0.0, "n_input_tokens": 0, "n_cache_tokens": 0, "n_output_tokens": 0})()
    env = object()
    asyncio.run(agent.run("fix bug", env, ctx))

    assert recorded["task"] == "fix bug"
    assert recorded["cfg"].preset == "sovereign"
    assert agent._extra_meta["fusion_center_delegated"] is True
    assert agent._extra_meta["ignis_passed"] is True
    assert ctx.n_input_tokens == 120
    assert ctx.n_cache_tokens == 40
    assert ctx.n_output_tokens == 30
    assert any(ev["kind"] == "fusion_delegated" for ev in agent.events)


def test_fusion_endpoint_flags_balanced_local_dgx_and_closer(tmp_path: Path) -> None:
    _CAI_ROOT = _ROOT / "AitherOS" / "dev" / "bench"
    if str(_CAI_ROOT) not in sys.path:
        sys.path.insert(0, str(_CAI_ROOT))
    pytest.importorskip("coding_agent_index", reason="coding_agent_index lives in the monorepo")

    from coding_agent_index.agents import AitherOSFusionAgent

    agent = AitherOSFusionAgent(
        tmp_path / "bal",
        preset="balanced",
        fast_scheduler_url="http://127.0.0.1:8126/v1",
        atlas_scheduler_url="http://100.64.0.1:8124/v1",
        strong_scheduler_url="https://api.deepseek.com/v1",
        closer_scheduler_url="https://generativelanguage.googleapis.com/v1beta/openai",
        ignis_verifier_model="aitherzeal-35b",
    )

    # 1. Local model in ignis_verifier must route to fast local :8126, NEVER strong cloud DeepSeek
    assert agent._fusion_endpoint_flags("ignis_verifier", "aitherzeal-35b") == {
        "use_fast_endpoint": True,
        "use_atlas_endpoint": False,
        "use_strong_endpoint": False,
        "use_closer_endpoint": False,
    }
    # 2. aither_closer with closer model routes to closer endpoint; local model avoids cloud closer
    assert agent._fusion_endpoint_flags("aither_closer", "gemini-4-neon") == {
        "use_fast_endpoint": False,
        "use_atlas_endpoint": False,
        "use_strong_endpoint": False,
        "use_closer_endpoint": True,
    }
    assert agent._fusion_endpoint_flags("aither_closer", "aitherzeal-35b") == {
        "use_fast_endpoint": True,
        "use_atlas_endpoint": False,
        "use_strong_endpoint": False,
        "use_closer_endpoint": False,
    }
    # 3. aitherzeal-35b-dgx with prefer_local=True still routes to atlas :8124 BEFORE prefer_local
    assert agent._fusion_endpoint_flags("atlas_architect", "aitherzeal-35b-dgx", prefer_local=True) == {
        "use_fast_endpoint": False,
        "use_atlas_endpoint": True,
        "use_strong_endpoint": False,
        "use_closer_endpoint": False,
    }
    assert agent._fusion_endpoint_flags("lyra_recon", "aitherzeal-35b-dgx", prefer_local=True) == {
        "use_fast_endpoint": False,
        "use_atlas_endpoint": True,
        "use_strong_endpoint": False,
        "use_closer_endpoint": False,
    }
    # 4. Cloud builder model in demiurge_flash routes to strong endpoint
    assert agent._fusion_endpoint_flags("demiurge_flash", "deepseek-reasoner") == {
        "use_fast_endpoint": False,
        "use_atlas_endpoint": False,
        "use_strong_endpoint": True,
        "use_closer_endpoint": False,
    }

    # Verify _build_fusion_center bridges also invoke _fusion_endpoint_flags cleanly
    recorded_flags: list[dict[str, Any]] = []

    async def _fake_session(env_arg: Any, **kw: Any):
        recorded_flags.append({
            "kind": "session",
            "lane": kw["lane"],
            "use_fast_endpoint": kw["use_fast_endpoint"],
            "use_atlas_endpoint": kw["use_atlas_endpoint"],
            "use_strong_endpoint": kw["use_strong_endpoint"],
            "use_closer_endpoint": kw["use_closer_endpoint"],
        })
        return "ok", {"calls": 1, "writes": 0}

    async def _fake_chat(lane: str, model: str, sys_p: str, user_p: str, **kw: Any) -> str:
        recorded_flags.append({
            "kind": "chat",
            "lane": lane,
            "use_fast_endpoint": kw["use_fast_endpoint"],
            "use_atlas_endpoint": kw["use_atlas_endpoint"],
            "use_strong_endpoint": kw["use_strong_endpoint"],
            "use_closer_endpoint": kw["use_closer_endpoint"],
        })
        return "ok"

    agent._run_awdk_session = _fake_session  # type: ignore[method-assign]
    agent._chat_completion = _fake_chat  # type: ignore[method-assign]
    center, target, _ = agent._build_fusion_center(object(), mode="code_edit", budget_s=120.0)
    asyncio.run(center._session_runner(lane="ignis_verifier", persona="ignis", model="aitherzeal-35b", prompt="check", target=target, tool_loops=4, budget_s=30.0))
    asyncio.run(center._chat_runner("atlas_architect", "aitherzeal-35b-dgx", "sys", "usr", prefer_local=True))
    asyncio.run(center._session_runner(lane="aither_closer", persona="aither", model="gemini-4-neon", prompt="close", target=target, tool_loops=4, budget_s=30.0))

    assert recorded_flags[0]["use_fast_endpoint"] is True and recorded_flags[0]["use_strong_endpoint"] is False
    assert recorded_flags[1]["use_atlas_endpoint"] is True and recorded_flags[1]["use_fast_endpoint"] is False
    assert recorded_flags[2]["use_closer_endpoint"] is True and recorded_flags[2]["use_strong_endpoint"] is False


def test_cai_hermes_agent_install_and_version_command(tmp_path: Path) -> None:
    _CAI_ROOT = _ROOT / "AitherOS" / "dev" / "bench"
    if str(_CAI_ROOT) not in sys.path:
        sys.path.insert(0, str(_CAI_ROOT))
    pytest.importorskip("coding_agent_index", reason="coding_agent_index lives in the monorepo")

    from coding_agent_index import CAIHermesAgent

    agent = CAIHermesAgent(tmp_path / "hermes-logs")
    vcmd = agent.get_version_command()
    assert vcmd is not None
    assert "HERMES_HOME" in vcmd
    assert "hermes --version" in vcmd
    assert "hermes version" not in vcmd

    seen: dict[str, Any] = {}

    async def _fake_deps(env: Any, pkgs: Any) -> None:
        seen["pkgs"] = tuple(pkgs)

    async def _fake_exec(env: Any, *, command: str, **kw: Any) -> None:
        seen["cmd"] = command

    agent.ensure_system_dependencies = _fake_deps  # type: ignore[method-assign]
    agent.exec_as_agent = _fake_exec  # type: ignore[method-assign]
    asyncio.run(agent.install(object()))

    assert seen["pkgs"] == ("curl", "git", "ripgrep", "xz")
    assert 'export UV_INDEX_URL="${UV_INDEX_URL:-https://pypi.org/simple}"' in seen["cmd"]
    assert seen["cmd"].index('export HERMES_HOME="${HERMES_HOME:-/tmp/hermes}"') < seen["cmd"].index("install.sh")
    assert '--skip-setup --skip-browser --skip-computer-use --no-gateway-service --non-interactive --hermes-home "$HERMES_HOME"' in seen["cmd"]
    assert "--channel main --commit 84447581ed38" in seen["cmd"]
    assert "hermes --version" in seen["cmd"]

    pinned = CAIHermesAgent(tmp_path / "hermes-pinned", version="v1.0.1")
    pinned_seen: dict[str, Any] = {}

    async def _fake_exec_pinned(env: Any, *, command: str, **kw: Any) -> None:
        pinned_seen["cmd"] = command

    pinned.ensure_system_dependencies = _fake_deps  # type: ignore[method-assign]
    pinned.exec_as_agent = _fake_exec_pinned  # type: ignore[method-assign]
    asyncio.run(pinned.install(object()))
    assert "--branch v1.0.1" in pinned_seen["cmd"]
    assert "hermes --version" in pinned_seen["cmd"]


def test_fusion_agent_balanced_preserves_allow_cloud_egress(tmp_path: Path) -> None:
    _CAI_ROOT = _ROOT / "AitherOS" / "dev" / "bench"
    if str(_CAI_ROOT) not in sys.path:
        sys.path.insert(0, str(_CAI_ROOT))
    pytest.importorskip("coding_agent_index", reason="coding_agent_index lives in the monorepo")

    from coding_agent_index.agents import AitherOSFusionAgent

    agent = AitherOSFusionAgent(
        tmp_path / "bal-cloud",
        preset="balanced",
        allow_cloud_egress=True,
    )
    assert agent.opts["allow_cloud_egress"] is True
    center, _target, _ = agent._build_fusion_center(object(), mode="code_edit", budget_s=120.0)
    assert center is not None
    assert center.cfg.allow_cloud_egress is True
    assert center.cfg.effective_allow_cloud_egress() is True


def test_aither_agent_sandbox_only_skips_host_graph_skills_wm_neurons_and_spirit(tmp_path: Path) -> None:
    from adk.agent import AitherAgent
    from adk.memory import Memory

    mem = Memory(db_path=tmp_path / "sandbox-mem.db", agent_name="lyra")
    agent = AitherAgent(
        "lyra",
        memory=mem,
        sandbox_only=True,
        builtin_tools=False,
        user_mcp=False,
        load_packs=False,
    )
    assert agent._graph is None
    assert agent._skills is None
    assert agent._wm is None
    assert agent._auto_neurons is None
    assert agent.memory._spirit_enabled is False
    assert agent.memory._fleet_enabled is False


def test_fusion_pinned_preset_locks_all_5_agents_to_single_endpoint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from adk.fusion import FusionCenter, FusionTeamConfig

    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:41234/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sandbox-meter-dummy")

    cfg = FusionTeamConfig.from_preset("pinned", model="deepseek-ai/DeepSeek-V4.1-Flash", reasoning_effort="high")
    assert cfg.preset == "pinned"
    assert cfg.max_trial_cost_usd == 0.0
    assert cfg.local_first_builder is False
    assert cfg.require_fairy_approval_for_cloud is False
    assert cfg.allow_antigravity_escalation is False
    assert cfg.reasoning_effort == "high"
    assert cfg.mcts_prospect_k == 3
    assert cfg.require_go_race is True
    assert cfg.require_contract_schema_gate is True
    for role_model in (
        cfg.scout_model,
        cfg.fast_model,
        cfg.architect_model,
        cfg.builder_model,
        cfg.verifier_model,
        cfg.closer_model,
    ):
        assert role_model == "deepseek-ai/DeepSeek-V4.1-Flash"

    center = FusionCenter(cfg)
    for probe_model in ("deepseek-ai/DeepSeek-V4.1-Flash", "aitherzeal-35b", "gemini-4-neon"):
        url, key = center._endpoint_for(probe_model)
        assert url == "http://127.0.0.1:41234/v1"
        assert key == "sandbox-meter-dummy"
    assert center._has_real_cloud_key("deepseek-ai/DeepSeek-V4.1-Flash") is True


def test_solve_cli_accepts_pinned_preset_and_string_effort(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import argparse
    from adk.commands import solve as solve_mod

    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd")
    solve_mod.register_parser(sub)
    args = p.parse_args([
        "solve",
        "--fusion",
        "--preset", "pinned",
        "--model", "zai-org/GLM-5.3-Flash",
        "--base-url", "http://127.0.0.1:45555/v1",
        "--effort", "low",
        "--work-dir", str(tmp_path),
        "fix failing unit test",
    ])
    assert args.fusion is True
    assert args.preset == "pinned"
    assert args.model == "zai-org/GLM-5.3-Flash"
    assert args.base_url == "http://127.0.0.1:45555/v1"
    assert args.effort == "low"
    assert solve_mod._rollout_effort(args, None) == 3
