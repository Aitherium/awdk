"""Tests for Level 1 Deliberative Spine + MoLoRA + AWWM v2 + Brier Halting Loop."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pytest

from adk.deliberative_loop import (
    ACTION_ABSTAIN_ESCALATE,
    ACTION_HALT_EMIT,
    ACTION_LOOP_CRITIC_LORA,
    ACTION_LOOP_VOI_PROBE,
    BrierCalibrationLedger,
    CandidateProposal,
    DeliberativeConfig,
    DeliberativeHaltController,
    build_falsification_prompt,
    fuse_epistemic_confidence,
)
from adk.wm_runtime import MODE_OBSERVE, WorldModelRuntimeConfig, WorldModelRuntimeHook


class _StubWMHook(WorldModelRuntimeHook):
    """Deterministic WorldModelRuntimeHook stub returning scripted (cvar, ood) per pass."""

    def __init__(self, script: list[Tuple[float, float]]) -> None:
        super().__init__(
            config=WorldModelRuntimeConfig(
                enabled=True,
                mode=MODE_OBSERVE,
                offline_fallback=False,
            )
        )
        self._script = list(script)
        self.calls = 0

    def _query_fast_rollout(self, **kwargs: Any) -> Optional[Tuple[Dict[str, Any], str]]:
        idx = min(self.calls, len(self._script) - 1)
        cvar, ood = self._script[idx]
        self.calls += 1
        return (
            {
                "ok": True,
                "cvar_scores": [cvar],
                "ood_surprise": ood,
            },
            "stub://fast",
        )


def test_fast_path_halts_on_iteration_1_when_clear(tmp_path: Path) -> None:
    wm = _StubWMHook([(0.42, 0.18)])
    ledger = BrierCalibrationLedger(tmp_path / "brier.jsonl")
    ctrl = DeliberativeHaltController(
        config=DeliberativeConfig(max_loops=3, brier_ledger_path=tmp_path / "brier.jsonl"),
        wm_hook=wm,
        ledger=ledger,
    )

    seen_iters: list[int] = []

    def proposer(prompt: str, *, iteration: int, **kwargs: Any) -> CandidateProposal:
        seen_iters.append(iteration)
        return CandidateProposal(
            text="pytest passed cleanly",
            action_tool="run_tests",
            router_entropy=0.10,
            token_margin=0.92,
            model_used="aithercore-14b",
        )

    out = ctrl.run("Run unit tests", proposer)
    assert out.final_action == ACTION_HALT_EMIT
    assert out.halted is True
    assert out.abstained is False
    assert out.iterations_used == 1
    assert seen_iters == [1]
    assert out.calibrated_confidence >= 0.72


def test_voi_probe_grounds_off_manifold_then_halts(tmp_path: Path) -> None:
    # Pass 1: high OOD surprise (1.85 >= 1.15) -> triggers VoI probe
    # Pass 2: after grounded observation, WM returns safe CVaR & low OOD -> HALT_EMIT
    wm = _StubWMHook([(0.10, 1.85), (0.45, 0.15)])
    ledger = BrierCalibrationLedger(tmp_path / "brier.jsonl")
    ctrl = DeliberativeHaltController(
        config=DeliberativeConfig(max_loops=3, brier_ledger_path=tmp_path / "brier.jsonl"),
        wm_hook=wm,
        ledger=ledger,
    )

    probes_executed: list[str] = []
    prompts_seen: list[str] = []

    def proposer(
        prompt: str, *, iteration: int, lora_override: Optional[str] = None, **kwargs: Any
    ) -> CandidateProposal:
        prompts_seen.append(prompt)
        return CandidateProposal(
            text=f"draft_v{iteration}",
            action_tool="shell_exec",
            action_args={"command": "systemctl restart nginx"},
            router_entropy=0.12,
            token_margin=0.90,
            model_used="aithercore-14b",
            lora_used=lora_override or "aithercore/engineering",
        )

    def probe_fn(hint: str) -> str:
        probes_executed.append(hint)
        return "LIVE_CHECK: nginx config test OK; active=running"

    out = ctrl.run("Restart nginx safely", proposer, probe_fn=probe_fn)
    assert out.iterations_used == 2
    assert out.steps[0].action == ACTION_LOOP_VOI_PROBE
    assert out.steps[1].action == ACTION_HALT_EMIT
    assert out.halted is True
    assert out.abstained is False
    assert len(probes_executed) == 1
    assert "LIVE_CHECK: nginx config test OK" in prompts_seen[1]


def test_critic_lora_loop_triggers_on_bad_cvar_and_resolves(tmp_path: Path) -> None:
    # Pass 1: bad CVaR (-0.65 <= -0.25) -> engages Critic LoRA falsification pass
    # Pass 2: revised safe candidate -> HALT_EMIT
    wm = _StubWMHook([(-0.65, 0.30), (0.35, 0.20)])
    ledger = BrierCalibrationLedger(tmp_path / "brier.jsonl")
    ctrl = DeliberativeHaltController(
        config=DeliberativeConfig(
            max_loops=3,
            critic_lora="aithercore/critic",
            brier_ledger_path=tmp_path / "brier.jsonl",
        ),
        wm_hook=wm,
        ledger=ledger,
    )

    loras_used: list[Optional[str]] = []

    def proposer(
        prompt: str, *, iteration: int, lora_override: Optional[str] = None, **kwargs: Any
    ) -> CandidateProposal:
        loras_used.append(lora_override)
        return CandidateProposal(
            text="rm -rf /tmp/bad" if iteration == 1 else "rm -rf /tmp/scoped_build_dir",
            action_tool="shell_exec",
            router_entropy=0.20,
            token_margin=0.88,
            model_used="aithercore-14b",
            lora_used=lora_override or "aithercore/coding",
        )

    out = ctrl.run("Clean temp dir", proposer)
    assert out.iterations_used == 2
    assert out.steps[0].action == ACTION_LOOP_CRITIC_LORA
    assert out.steps[1].action == ACTION_HALT_EMIT
    assert loras_used == [None, "aithercore/critic"]
    assert out.text == "rm -rf /tmp/scoped_build_dir"


def test_abstains_when_budget_exhausted_off_manifold(tmp_path: Path) -> None:
    # Persistently high OOD surprise across all 3 passes -> ABSTAIN_ESCALATE (never bluff!)
    wm = _StubWMHook([(-0.50, 2.20), (-0.45, 2.10), (-0.40, 2.05)])
    ledger = BrierCalibrationLedger(tmp_path / "brier.jsonl")
    ctrl = DeliberativeHaltController(
        config=DeliberativeConfig(max_loops=3, brier_ledger_path=tmp_path / "brier.jsonl"),
        wm_hook=wm,
        ledger=ledger,
    )

    def proposer(prompt: str, *, iteration: int, **kwargs: Any) -> CandidateProposal:
        # Even when the LLM is 0.99 self-confident (classic hallucination!), WM overrides it!
        return CandidateProposal(
            text="confident_bluff_answer",
            action_tool="deploy_prod",
            router_entropy=0.01,
            token_margin=0.99,
            self_confidence=0.99,
        )

    out = ctrl.run("Guess private key on offline host", proposer)
    assert out.iterations_used == 3
    assert out.final_action == ACTION_ABSTAIN_ESCALATE
    assert out.abstained is True
    assert out.escalate is True
    assert out.halted is False
    assert "[ABSTAIN / ESCALATE]" in out.text
    assert out.calibrated_confidence < 0.50


def test_brier_ledger_shrinks_overconfident_bin_and_persists(tmp_path: Path) -> None:
    path = tmp_path / "brier.jsonl"
    ledger = BrierCalibrationLedger(path, prior_strength=4.0)
    # Cold start: neutral
    assert ledger.calibrate(0.90) == pytest.approx(0.90)

    # Record 8 overconfident failures in the [0.8..1.0] bin
    for i in range(8):
        pid = f"pred-{i}"
        ledger.record_prediction(pid, 0.90, 0.90)
        ledger.record_outcome(pid, correct=False)

    # Reload from disk and confirm shrinkage pulled 0.90 -> (4*0.90 + 0) / (4+8) = 0.30
    reloaded = BrierCalibrationLedger(path, prior_strength=4.0)
    assert reloaded.calibrate(0.90) == pytest.approx(0.30, abs=1e-4)
    assert reloaded.brier_score() == pytest.approx(0.81, abs=1e-4)
    assert reloaded.ece() == pytest.approx(0.90, abs=1e-4)


def test_fuse_epistemic_confidence_caps_off_manifold_bluff() -> None:
    bluff = fuse_epistemic_confidence(
        cvar_score=-0.6,
        ood_surprise=2.5,
        router_entropy=0.01,
        token_margin=0.99,
        self_confidence=0.99,
    )
    solid = fuse_epistemic_confidence(
        cvar_score=0.5,
        ood_surprise=0.1,
        router_entropy=0.10,
        token_margin=0.92,
        self_confidence=0.90,
    )
    assert bluff < 0.25
    assert solid > 0.80


def test_build_falsification_prompt_includes_telemetry_and_probe() -> None:
    p = build_falsification_prompt(
        "Deploy fix",
        CandidateProposal(text="old plan", action_tool="deploy"),
        cvar_score=-0.42,
        ood_surprise=1.40,
        probe_observation="HTTP 503 on origin",
    )
    assert "FALSIFY BEFORE EMITTING" in p
    assert "CVaR=-0.420" in p
    assert "HTTP 503 on origin" in p


def test_agent_loop_deliberate_and_record_outcome(tmp_path: Path) -> None:
    import asyncio

    from adk.agent_loop import AgentLoop

    wm = _StubWMHook([(0.40, 0.15)])
    loop = AgentLoop(
        name="delib-test",
        wm_hook=wm,
        deliberative_config=DeliberativeConfig(
            max_loops=2,
            brier_ledger_path=tmp_path / "loop_brier.jsonl",
        ),
    )

    def proposer(prompt: str, *, iteration: int, **kwargs: Any) -> CandidateProposal:
        return CandidateProposal(
            text="verified response",
            action_tool="respond",
            router_entropy=0.10,
            token_margin=0.90,
            model_used="aithercore-14b",
        )

    outcome = asyncio.run(loop.deliberate("Check status", proposer))
    assert outcome.final_action == ACTION_HALT_EMIT
    assert outcome.iterations_used == 1
    brier = loop.record_deliberation_outcome(outcome.prediction_id, correct=True)
    assert 0.0 <= brier < 0.25


def test_mechanical_verifier_vetoes_bluff_and_recovers_on_pass_2(tmp_path: Path) -> None:
    wm = _StubWMHook([(0.50, 0.10), (0.50, 0.10)])
    ctrl = DeliberativeHaltController(
        config=DeliberativeConfig(max_loops=3, brier_ledger_path=tmp_path / "verify_brier.jsonl"),
        wm_hook=wm,
    )

    def proposer(prompt: str, *, iteration: int, **kwargs: Any) -> CandidateProposal:
        return CandidateProposal(
            text="112" if iteration == 1 else "7",
            action_tool="python_eval",
            router_entropy=0.05,
            token_margin=0.98,
            self_confidence=0.98,
        )

    def verify_fn(cand: CandidateProposal) -> Tuple[bool, str]:
        if cand.text.strip() == "7":
            return True, "exact match (17*6+9)%13 == 7"
        return False, f"expected (17*6+9)%13 == 7, got {cand.text!r}"

    out = ctrl.run("Compute (17 * 6 + 9) mod 13", proposer, verify_fn=verify_fn)
    assert out.iterations_used == 2
    assert out.steps[0].action == ACTION_LOOP_CRITIC_LORA
    assert out.steps[1].action == ACTION_HALT_EMIT
    assert out.text == "7"
