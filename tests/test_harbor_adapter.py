"""Tests for the standalone Artificial Analysis Harbor adapter (adk.harbor_adapter)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from adk.harbor_adapter import (
    AitherFusionHarborAgent,
    DEFAULT_CLOSER_MODEL,
    DEFAULT_STRONG_MODEL,
    FusionHarborConfig,
    TurnTelemetry,
    select_turn_route,
)


def test_config_from_env_cloud_zero_lan_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "AITHER_FUSION_MODE",
        "AITHER_FUSION_FAST_URL",
        "AITHER_FUSION_STRONG_URL",
        "AITHER_FUSION_CLOSER_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    cfg = FusionHarborConfig.from_env()
    assert cfg.fusion_mode == "auto"
    assert cfg.fast_url == cfg.strong_url
    assert cfg.fast_model == DEFAULT_STRONG_MODEL
    assert cfg.closer_model == DEFAULT_CLOSER_MODEL


def test_select_turn_route_tiers_and_budget_cap() -> None:
    cfg = FusionHarborConfig(
        fusion_mode="auto",
        fast_url="http://127.0.0.1:8126/v1",
        fast_model="aitherzeal-35b",
        strong_url="https://openrouter.ai/api/v1",
        strong_model=DEFAULT_STRONG_MODEL,
        closer_url="https://openrouter.ai/api/v1",
        closer_model=DEFAULT_CLOSER_MODEL,
        max_trial_cost_usd=2.0,
    )
    assert select_turn_route(cfg, turn_index=0, effort=3)[0] == "tier0_fast"
    assert select_turn_route(cfg, turn_index=2, effort=6)[0] == "tier1_strong"
    assert select_turn_route(cfg, turn_index=4, effort=9)[0] == "tier2_closer"
    assert select_turn_route(cfg, turn_index=4, effort=5, stuck_loops=2)[0] == "tier2_closer"
    assert select_turn_route(cfg, turn_index=5, effort=9, spent_usd=2.1)[0] == "tier0_budget_cap"


def test_select_turn_route_sovereign_never_escalates_cloud() -> None:
    cfg = FusionHarborConfig(
        fusion_mode="sovereign",
        fast_url="http://127.0.0.1:8126/v1",
        fast_model="aitherzeal-35b",
    )
    tier, url, model = select_turn_route(cfg, turn_index=10, effort=10, stuck_loops=5)
    assert tier == "tier0_local"
    assert url == "http://127.0.0.1:8126/v1"
    assert model == "aitherzeal-35b"


def test_agent_records_turn_telemetry_and_usage_summary(tmp_path: Path) -> None:
    agent = AitherFusionHarborAgent(logs_dir=tmp_path)
    agent.record_turn(
        TurnTelemetry(
            turn=0,
            model="aitherzeal-35b",
            tier="tier0_fast",
            effort=3,
            prompt_tokens=1200,
            completion_tokens=300,
            cached_tokens=800,
            cost_usd=0.0,
            action="grep",
        )
    )
    agent.record_turn(
        TurnTelemetry(
            turn=1,
            model=DEFAULT_CLOSER_MODEL,
            tier="tier2_closer",
            effort=9,
            prompt_tokens=4000,
            completion_tokens=900,
            cached_tokens=2000,
            cost_usd=0.14,
            action="patch",
        )
    )
    summary = agent.usage_summary()
    assert summary["turns"] == 2
    assert summary["n_input_tokens"] == 5200
    assert summary["n_output_tokens"] == 1200
    assert summary["n_cache_tokens"] == 2800
    assert summary["cost_usd"] == 0.14
    assert set(summary["models_used"]) == {"aitherzeal-35b", DEFAULT_CLOSER_MODEL}

    lines = (tmp_path / "fusion-turns.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["model"] == DEFAULT_CLOSER_MODEL


def test_agent_run_wires_fusion_center_usage_and_final_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import adk.fusion as fusion_mod

    written_cmds: list[str] = []

    class FakeEnv:
        async def exec(self, command: str, timeout_sec: int = 180):
            written_cmds.append(command)
            return SimpleNamespace(return_code=0, stdout="", stderr="")

    captured: dict[str, object] = {}

    class FakeFusionCenter:
        def __init__(self, config=None, *, on_usage=None, **_kwargs):
            captured["config"] = config
            self._on_usage = on_usage

        async def run(self, task: str, target=None):
            captured["task"] = task
            captured["target"] = target
            if self._on_usage is not None:
                self._on_usage("builder", DEFAULT_STRONG_MODEL, 1500, 400, 350)
            return fusion_mod.FusionResult(
                final_reply="VERIFIED ANSWER: 42",
                spec="",
                ignis_passed=True,
                rounds=1,
                tool_calls=2,
                writes=1,
                wall_seconds=1.2,
                cost_usd=0.02,
            )

    monkeypatch.setattr(fusion_mod, "FusionCenter", FakeFusionCenter)

    ctx = SimpleNamespace(
        n_input_tokens=0,
        n_output_tokens=0,
        n_cache_tokens=0,
        cost_usd=0.0,
        metadata={},
    )
    agent = AitherFusionHarborAgent(logs_dir=tmp_path, fusion_mode="auto")
    asyncio.run(
        agent.run(
            "Solve and write answer to /logs/agent/answer.txt",
            FakeEnv(),
            ctx,
        )
    )

    assert captured["config"].preset == "balanced"
    assert captured["target"] is not None
    assert ctx.n_input_tokens == 1500
    assert ctx.n_output_tokens == 350
    assert ctx.n_cache_tokens == 400
    assert ctx.metadata["aither_fusion"]["turns"] == 1
    assert any("/logs/agent/answer.txt" in cmd for cmd in written_cmds)

