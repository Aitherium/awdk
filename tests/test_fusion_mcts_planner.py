"""Comprehensive unit & integration tests for ``adk.mcts_planner`` and ``FusionCenter`` P3 MCTS.

Covers:
1. UCB1 tree selection, prior tie-breaking, cost-weighting, and canonical
   ``adk.reasoning.mcts.MCTSNode`` projection.
2. Multi-runner verifier signal parsing (pytest, go test, jest, mocha, cargo,
   unittest, Ignis verdicts, timeouts, and regression detection).
3. Live ``awpredict`` (``WorldModel`` protocol / ``MLPWorldModel``) online
   learning + deterministic & LLM fast-critic fallback + degraded-model safety.
4. Canonical ``awm`` scoped tabular dynamics (``RECALLED`` / ``GENERALIZED``)
   and durable cross-run lesson memory.
5. Canonical ``awrecurse`` lossless chunked context distillation with
   ``slices_read`` provenance (finding buried middle failures).
6. Canonical ``awrepl`` persistent stateful Python hypothesis probes.
7. Real git-repo checkpoint save, branch pruning, backpropagation, and
   automatic checkpoint rollback on regression.
8. End-to-end ``FusionCenter`` integration emitting all 5 Six Pillars
   ``P3_MCTS`` events (``mcts_prospect``, ``mcts_select``, ``mcts_backprop``,
   ``mcts_prune``, ``mcts_checkpoint_restore``).
9. Zero-collision ``Hard51MCTSHook`` adapter for ``coding_agent_index``.
"""

from __future__ import annotations

import asyncio
import json
import math
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from adk.fusion import FusionCenter, FusionTeamConfig, HostWorkspaceTarget
from adk.mcts_planner import (
    EVENT_BACKPROP,
    EVENT_CHECKPOINT_RESTORE,
    EVENT_PROSPECT,
    EVENT_PRUNE,
    EVENT_REPL_PROBE,
    EVENT_SELECT,
    PILLAR_TAG,
    REWARD_FULL_PASS,
    REWARD_REGRESSION_OR_TIMEOUT,
    AwmDynamicsBridge,
    CandidateApproach,
    FusionMCTSPlanner,
    Hard51MCTSHook,
    MCTSTrajectoryNode,
    WorldModelOutcomePredictor,
    distill_context_via_awrecurse,
    parse_verifier_signal,
)


def _init_git_repo(repo_dir: Path, initial_files: Dict[str, str]) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in initial_files.items():
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "mcts-test@aitherium.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "MCTS Test"], cwd=repo_dir, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=repo_dir, check=True)
    return repo_dir


# ---------------------------------------------------------------------------
# 1. UCB1 selection & tree node contract
# ---------------------------------------------------------------------------


def test_ucb1_selection_prior_tiebreak_and_exploration_balance(tmp_path: Path) -> None:
    planner = FusionMCTSPlanner(
        state_dir=str(tmp_path / "state"),
        enable_awm=False,
        enable_awpredict=False,
        exploration_c=1.4142,
        cost_weight=0.10,
    )
    try:
        n_low = MCTSTrajectoryNode(
            node_id="b1_low",
            approach=CandidateApproach(name="broad_rewrite", hypothesis="Rewrite whole subsystem"),
            parent=planner.root,
            depth=1,
            predicted_pass_prob=0.35,
            blast_radius=0.80,
            horizon_risk=0.75,
            estimated_cost=0.30,
        )
        n_high = MCTSTrajectoryNode(
            node_id="b1_high",
            approach=CandidateApproach(name="surgical_fix", hypothesis="Fix exact boundary guard"),
            parent=planner.root,
            depth=1,
            predicted_pass_prob=0.88,
            blast_radius=0.10,
            horizon_risk=0.12,
            estimated_cost=0.01,
        )
        n_mid = MCTSTrajectoryNode(
            node_id="b1_mid",
            approach=CandidateApproach(name="tdd_hardening", hypothesis="Add edge tests then patch"),
            parent=planner.root,
            depth=1,
            predicted_pass_prob=0.70,
            blast_radius=0.25,
            horizon_risk=0.25,
            estimated_cost=0.05,
        )
        for n in (n_low, n_high, n_mid):
            planner.root.children.append(n)
            planner.nodes_by_id[n.node_id] = n

        # Unvisited nodes have infinite UCB1; tie-breaking picks highest world-model prior_utility first
        assert math.isinf(n_high.ucb1_score)
        first = planner.select_next()
        assert first is n_high

        # Backprop partial reward on n_high; unvisited n_mid should be explored next
        planner.backpropagate(n_high, 0.70, auto_prune=False)
        assert n_high.visits == 1
        assert planner.root.visits == 1
        assert math.isfinite(n_high.ucb1_score)
        second = planner.select_next()
        assert second is n_mid

        # Backprop weak reward on n_mid and prune n_low -> all remaining visited, n_high dominates UCB1
        planner.backpropagate(n_mid, 0.20, auto_prune=False)
        planner.prune_branch(n_low, reason="too_risky")
        assert n_low.pruned is True
        assert n_low.ucb1_score == -math.inf

        third = planner.select_next()
        assert third is n_high
        assert n_high.ucb1_score > n_mid.ucb1_score

        # Verify canonical adk.reasoning.mcts.MCTSNode projection
        mcts_node = n_high.to_unified_mcts_node()
        assert mcts_node.visits == 1
        assert mcts_node.value_sum == pytest.approx(0.70)
        assert mcts_node.metadata["predicted_pass_prob"] == pytest.approx(0.88)
    finally:
        planner.close()


# ---------------------------------------------------------------------------
# 2. Multi-runner verifier signal parsing & regression detection
# ---------------------------------------------------------------------------


def test_verifier_signal_parsing_all_runners_and_regression() -> None:
    # Full passes
    s_ignis = parse_verifier_signal("All checks green.\nVERDICT: PASS", ignis_passed=True)
    assert s_ignis.passed is True and s_ignis.reward == REWARD_FULL_PASS

    s_pytest_ok = parse_verifier_signal("14 passed in 0.42s")
    assert s_pytest_ok.passed is True and s_pytest_ok.reward == REWARD_FULL_PASS and s_pytest_ok.runner == "pytest"

    s_cargo_ok = parse_verifier_signal("test result: ok. 12 passed; 0 failed; 0 ignored")
    assert s_cargo_ok.passed is True and s_cargo_ok.reward == REWARD_FULL_PASS and s_cargo_ok.runner == "cargo"

    # Partial progress ratios
    s_pytest_part = parse_verifier_signal("7 passed, 3 failed in 1.1s", exit_code=1)
    assert s_pytest_part.passed is False
    assert s_pytest_part.reward == pytest.approx(0.7, abs=1e-4)
    assert s_pytest_part.passed_count == 7 and s_pytest_part.failed_count == 3

    s_go_part = parse_verifier_signal(
        "--- PASS: TestA (0.01s)\n--- PASS: TestB (0.01s)\n--- PASS: TestC (0.01s)\n--- FAIL: TestD (0.02s)\nFAIL\tpkg/foo\n",
        exit_code=1,
    )
    assert s_go_part.runner == "go_test"
    assert s_go_part.reward == pytest.approx(0.75, abs=1e-4)

    s_jest_part = parse_verifier_signal("Tests:       2 failed, 8 passed, 10 total\n", exit_code=1)
    assert s_jest_part.runner == "jest"
    assert s_jest_part.reward == pytest.approx(0.8, abs=1e-4)

    s_unittest_part = parse_verifier_signal("Ran 10 tests in 0.05s\n\nFAILED (failures=2, errors=1)", exit_code=1)
    assert s_unittest_part.runner == "unittest"
    assert s_unittest_part.reward == pytest.approx(0.7, abs=1e-4)

    # Regression vs prev_best_ratio -> -0.5
    s_reg = parse_verifier_signal("3 passed, 7 failed in 0.9s", exit_code=1, prev_best_ratio=0.7)
    assert s_reg.regressed is True and s_reg.reward == REWARD_REGRESSION_OR_TIMEOUT

    # Timeout -> -0.5
    s_to = parse_verifier_signal("command timed out after 120s", exit_code=124)
    assert s_to.timed_out is True and s_to.reward == REWARD_REGRESSION_OR_TIMEOUT

    # Build/syntax crash -> -0.5
    s_crash = parse_verifier_signal("SyntaxError: invalid syntax in parser.py", exit_code=2)
    assert s_crash.regressed is True and s_crash.reward == REWARD_REGRESSION_OR_TIMEOUT


# ---------------------------------------------------------------------------
# 3. Live awpredict WorldModel + online learning + degraded fallback
# ---------------------------------------------------------------------------


def test_world_model_prospecting_awpredict_online_learning_and_fallback() -> None:
    awpredict_contracts = pytest.importorskip("awpredict.contracts")
    awpredict_mlp = pytest.importorskip("awpredict.core.mlp")

    wm = awpredict_mlp.MLPWorldModel()
    assert wm.ok is True
    assert awpredict_contracts.conforms(wm, awpredict_contracts.WorldModel) == []

    predictor = WorldModelOutcomePredictor(world_model=wm, enable_awpredict=True)
    assert predictor.world_model is wm
    assert "MLPWorldModel" in predictor.world_model_status

    surgical = CandidateApproach(
        name="surgical_guard",
        hypothesis="Minimal surgical boundary guard for parser.py empty input edge case.",
        target_files=["src/parser.py"],
        steps=["Add empty-input guard in parser.py", "Run pytest tests/test_parser.py"],
        verification_plan="pytest tests/test_parser.py",
    )
    risky = CandidateApproach(
        name="full_rewrite",
        hypothesis="Rewrite entire auth and security config subsystem and disable test checks.",
        target_files=["src/auth/core.py", "src/security/crypto.py", "config/schema.yaml", "pyproject.toml"],
        steps=["Rewrite auth", "Replace all config loaders", "Skip failing checks", "Modify schema", "Patch callers"],
        verification_plan="",
    )

    p_surg = asyncio.run(predictor.predict_outcome(surgical, task="Fix parser.py empty input bug", state_desc="s0"))
    p_risk = asyncio.run(predictor.predict_outcome(risky, task="Fix parser.py empty input bug", state_desc="s0"))
    assert p_surg.predicted_pass_prob > p_risk.predicted_pass_prob
    assert p_surg.blast_radius < p_risk.blast_radius
    assert p_surg.horizon_risk < p_risk.horizon_risk

    # Record a real regression failure for surgical in s0 -> awpredict learns online and downgrades it
    predictor.observe_transition("s0", surgical.action_key(), "s0_regressed", REWARD_REGRESSION_OR_TIMEOUT, False)
    p_after = asyncio.run(predictor.predict_outcome(surgical, task="Fix parser.py empty input bug", state_desc="s0"))
    assert "awpredict:MLPWorldModel" in p_after.source
    assert p_after.predicted_pass_prob < p_surg.predicted_pass_prob
    assert p_after.horizon_risk > p_surg.horizon_risk

    # Degraded world model (ok=False) must fail soft without raising
    class _BrokenWM:
        ok = False
        def observe(self, *a, **kw): ...
        def encode(self, *a, **kw): return None
        def predict(self, *a, **kw): return None
        def surprise(self, *a, **kw): return None
        def train_step(self, *a, **kw): return None
        def plan(self, *a, **kw): return None
        def save(self, *a, **kw): return False
        def load(self, *a, **kw): return None

    fb_pred = WorldModelOutcomePredictor(world_model=_BrokenWM(), enable_awpredict=False)
    assert fb_pred.world_model is None
    assert "degraded_ok_false" in fb_pred.world_model_status
    p_fb = asyncio.run(fb_pred.predict_outcome(surgical, task="Fix parser.py"))
    assert p_fb.source == "deterministic_heuristic"
    assert 0.0 < p_fb.predicted_pass_prob < 1.0


# ---------------------------------------------------------------------------
# 4. Canonical awm scoped tabular dynamics (RECALLED) & durable lessons
# ---------------------------------------------------------------------------


def test_awm_scoped_dynamics_recall_and_cross_run_lessons(tmp_path: Path) -> None:
    awm = pytest.importorskip("awm")
    db_path = tmp_path / "mcts_awm.db"

    # Run 1: observe a winning branch and a regressed/pruned branch in awm
    p1 = FusionMCTSPlanner(
        state_dir=str(tmp_path / "run1"),
        enable_awpredict=False,
        enable_awm=True,
        awm_store=awm.MemoryStore(db_path),
        awm_scope=awm.Scope("fusion", "repo_alpha", "bug_42"),
    )
    try:
        nodes1 = asyncio.run(p1.prospect("Fix parser.py null handling", spec="REQ-1: handle null", k=2))
        assert len(nodes1) == 2
        good_n, bad_n = nodes1[0], nodes1[1]
        p1.backpropagate(good_n, parse_verifier_signal("5 passed in 0.1s", exit_code=0))
        p1.backpropagate(
            bad_n,
            parse_verifier_signal("SyntaxError: broken", exit_code=2),
        )
        lessons = p1.awm_bridge.recall_lessons() if p1.awm_bridge else []
        assert any("WIN:" in l for l in lessons)
        assert any("PRUNED:" in l for l in lessons)
    finally:
        if p1.awm_bridge and p1.awm_bridge._store is not None:
            p1.awm_bridge._store.close()
        p1.close()

    # Run 2: reopen same awm DB & scope -> exact (state, action) is RECALLED by awm!
    store2 = awm.MemoryStore(db_path)
    p2 = FusionMCTSPlanner(
        state_dir=str(tmp_path / "run2"),
        enable_awpredict=False,
        enable_awm=True,
        awm_store=store2,
        awm_scope=awm.Scope("fusion", "repo_alpha", "bug_42"),
    )
    try:
        nodes2 = asyncio.run(p2.prospect("Fix parser.py null handling", spec="REQ-1: handle null", k=2))
        by_name = {n.approach.name: n for n in nodes2}
        assert good_n.approach.name in by_name
        assert bad_n.approach.name in by_name
        assert "awm:RECALLED" in (by_name[good_n.approach.name].world_model_prediction.source or "")
        assert "awm:RECALLED" in (by_name[bad_n.approach.name].world_model_prediction.source or "")
        # The recalled winner must outrank the recalled regressed branch cleanly!
        assert by_name[good_n.approach.name].predicted_pass_prob > by_name[bad_n.approach.name].predicted_pass_prob
        assert by_name[bad_n.approach.name].horizon_risk > by_name[good_n.approach.name].horizon_risk
    finally:
        store2.close()
        p2.close()


# ---------------------------------------------------------------------------
# 5. Canonical awrecurse lossless chunked context distillation
# ---------------------------------------------------------------------------


def test_awrecurse_oversized_context_distillation_preserves_slices(tmp_path: Path) -> None:
    pytest.importorskip("awrecurse")

    # Bury a critical failure strictly in the middle of a 14 KB log
    filler = ("INFO: routine step completed without incident.\n" * 140)
    buried = "AssertionError: REQ-7 token expiry clock skew failed at auth/session.py:219\n"
    huge_log = filler + buried + filler
    assert len(huge_log) > 10_000

    res = distill_context_via_awrecurse(
        huge_log,
        "Find exact assertion failure and file path",
        threshold_chars=2000,
        chunk_size=1800,
        max_iterations=12,
    )
    assert res.used_awrecurse is True
    assert len(res.slices_read) >= 1
    assert "REQ-7" in res.answer or "auth/session.py:219" in res.answer

    # Verify FusionMCTSPlanner records awrecurse_traces in mcts_prospect event
    planner = FusionMCTSPlanner(
        state_dir=str(tmp_path / "rec_state"),
        enable_awm=False,
        enable_awpredict=False,
        enable_awrecurse=True,
        recurse_threshold_chars=2000,
    )
    try:
        asyncio.run(planner.prospect("Fix auth expiry bug", failure_context=huge_log, k=2))
        prospect_evs = [e for e in planner.events if e["kind"] == EVENT_PROSPECT]
        assert prospect_evs
        assert prospect_evs[-1]["pillar"] == PILLAR_TAG
        traces = prospect_evs[-1]["awrecurse_traces"]
        assert traces and traces[0]["field"] == "failure_context"
        assert traces[0]["used_awrecurse"] is True
        assert len(traces[0]["slices_read"]) >= 1
    finally:
        planner.close()


# ---------------------------------------------------------------------------
# 6. Canonical awrepl persistent stateful Python hypothesis probe
# ---------------------------------------------------------------------------


def test_awrepl_persistent_session_hypothesis_probe(tmp_path: Path) -> None:
    pytest.importorskip("awrepl")

    planner = FusionMCTSPlanner(
        state_dir=str(tmp_path / "repl_state"),
        enable_awm=False,
        enable_awpredict=False,
    )
    try:
        nodes = asyncio.run(planner.prospect("Fix calculator overflow", k=2))
        n0, n1 = nodes[0], nodes[1]
        p0_before = n0.predicted_pass_prob
        r1_before = n1.horizon_risk

        # State persists across execute calls inside awrepl.ReplSession
        res1 = planner.probe_with_awrepl("seed_val = 21", node=n0)
        res2 = planner.probe_with_awrepl("assert seed_val * 2 == 42\nprint('ok', seed_val * 2)", node=n0)
        assert res1["ok"] is True and res2["ok"] is True
        assert "ok 42" in res2["stdout"]
        assert n0.predicted_pass_prob > p0_before

        # Failing probe raises horizon_risk and lowers predicted_pass_prob
        res_fail = planner.probe_with_awrepl("raise ValueError('edge case broke')", node=n1)
        assert res_fail["ok"] is False
        assert "ValueError" in str(res_fail["exception"])
        assert n1.horizon_risk > r1_before

        probe_evs = [e for e in planner.events if e["kind"] == EVENT_REPL_PROBE]
        assert len(probe_evs) == 3
        assert all(e["pillar"] == PILLAR_TAG for e in probe_evs)
    finally:
        planner.close()


# ---------------------------------------------------------------------------
# 7. Real git checkpoint branching, pruning, backpropagation, & rollback
# ---------------------------------------------------------------------------


def test_branch_pruning_backpropagation_and_real_git_checkpoint_rollback(tmp_path: Path) -> None:
    repo = _init_git_repo(
        tmp_path / "repo",
        {"calc.py": "def divide(a, b):\n    return a / b\n"},
    )
    target = HostWorkspaceTarget(repo)
    planner = FusionMCTSPlanner(
        state_dir=str(tmp_path / "mcts_state"),
        prospect_k=3,
        enable_awm=False,
    )
    try:
        asyncio.run(planner.save_baseline_checkpoint(target))
        nodes = asyncio.run(planner.prospect("Handle divide-by-zero in calc.py", spec="REQ-1: return None on b==0", k=3))
        assert len(nodes) == 3

        # Branch 1: partial fix (8/10 pass) -> saved as best checkpoint
        b1 = planner.select_next()
        assert b1 is not None
        good_code = "def divide(a, b):\n    if b == 0:\n        return None\n    return a / b\n"
        (repo / "calc.py").write_text(good_code, encoding="utf-8")
        patch_ref, patch_bytes = asyncio.run(planner.save_checkpoint(target, b1, stage="branch1", also_update_best_patch=True))
        assert patch_ref and patch_bytes > 0
        assert b1.git_patch_ref == patch_ref

        sig1 = parse_verifier_signal("8 passed, 2 failed in 0.2s", exit_code=1)
        out1 = asyncio.run(planner.evaluate_and_maybe_rollback(target, b1, sig1))
        assert out1["is_new_best"] is True
        assert out1["pruned"] is False
        assert out1["rolled_back"] is False
        assert planner.best_checkpoint_node is b1
        assert planner.root.visits == 1

        # Branch 2: destructive mutation causes regression (2/10 pass < 0.8) -> pruned + rolled back to Branch 1!
        b2 = planner.select_next()
        assert b2 is not None and b2 is not b1
        broken_code = "def divide(a, b):\n    raise RuntimeError('broken')\n"
        (repo / "calc.py").write_text(broken_code, encoding="utf-8")
        asyncio.run(planner.save_checkpoint(target, b2, stage="branch2"))

        sig2 = parse_verifier_signal(
            "2 passed, 8 failed in 0.2s",
            exit_code=1,
            prev_best_ratio=planner.best_pass_ratio,
        )
        assert sig2.regressed is True and sig2.reward == REWARD_REGRESSION_OR_TIMEOUT
        out2 = asyncio.run(planner.evaluate_and_maybe_rollback(target, b2, sig2))
        assert out2["pruned"] is True
        assert out2["rolled_back"] is True
        assert out2["restored_node_id"] == b1.node_id
        assert b2.pruned is True

        # On-disk file MUST be restored cleanly to Branch 1's exact code!
        assert (repo / "calc.py").read_text(encoding="utf-8") == good_code

        # Next selection skips pruned b2 and selects unvisited b3!
        b3 = planner.select_next()
        assert b3 is not None and b3 is not b1 and b3 is not b2

        kinds = {e["kind"] for e in planner.events}
        assert {EVENT_PROSPECT, EVENT_SELECT, EVENT_BACKPROP, EVENT_PRUNE, EVENT_CHECKPOINT_RESTORE} <= kinds
        assert all(e["pillar"] == PILLAR_TAG for e in planner.events)
    finally:
        planner.close()


# ---------------------------------------------------------------------------
# 8. End-to-end FusionCenter integration with P3_MCTS events & rollback
# ---------------------------------------------------------------------------


def test_fusion_center_e2e_mcts_prospect_prune_rollback_and_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_git_repo(
        tmp_path / "fusion_repo",
        {"app.py": "def parse_val(s):\n    return int(s)\n"},
    )
    target = HostWorkspaceTarget(repo)
    audit_script = tmp_path / "ignis_audit.py"
    closer_round = {"n": 0}
    captured_prompts: List[Tuple[str, str]] = []

    good_v1 = "def parse_val(s):\n    return 0 if not s else int(s)\n"
    broken_v2 = "def parse_val(s):\n    return 1 / 0\n"
    final_v3 = "def parse_val(s):\n    return 0 if not s or not str(s).strip() else int(str(s).strip())\n"

    async def fake_one_shot(self: Any, lane: str, model: str, system: str, user: str, **kw: Any) -> str:
        if lane == "mcts_prospector":
            if "risk critic" in system.lower():
                return json.dumps({
                    "predicted_pass_prob": 0.78,
                    "blast_radius": 0.15,
                    "horizon_risk": 0.18,
                    "rationale": "Focused single-file fix",
                })
            return json.dumps([
                {
                    "name": "surgical_strip_guard",
                    "hypothesis": "Guard empty and whitespace inputs directly in app.py.",
                    "target_files": ["app.py"],
                    "steps": ["Handle empty/whitespace string in parse_val", "Run pytest"],
                    "verification_plan": "pytest",
                },
                {
                    "name": "regex_parser_rewrite",
                    "hypothesis": "Replace int() with custom regex tokenizer in app.py.",
                    "target_files": ["app.py"],
                    "steps": ["Write regex tokenizer", "Run pytest"],
                    "verification_plan": "pytest",
                },
                {
                    "name": "defensive_tdd_patch",
                    "hypothesis": "Add strip + fallback guard and cover whitespace edge cases.",
                    "target_files": ["app.py"],
                    "steps": ["Strip input before int()", "Run audit checks"],
                    "verification_plan": "python3 /tmp/ignis_audit.py",
                },
            ])
        return "REQ-1: Return 0 on empty input.\nREQ-2: Strip whitespace before int().\n" * 3

    async def fake_specialist(self: Any, *, lane: str, persona: str, model: str, prompt: str, target: Any, **kw: Any):
        captured_prompts.append((lane, prompt))
        if lane == "lyra_recon":
            return "Found app.py with parse_val()", {"calls": 1, "writes": 0, "trace": []}
        if lane == "demiurge_builder":
            # Partial progress: handles empty string, misses whitespace
            (repo / "app.py").write_text(good_v1, encoding="utf-8")
            return "Implemented empty check in app.py", {"calls": 2, "writes": 1, "trace": []}
        if lane == "ignis_verifier":
            cur = (repo / "app.py").read_text(encoding="utf-8")
            if "1 / 0" in cur:
                return "1 passed, 9 failed in 0.1s\nVERDICT: FAIL\nZeroDivisionError", {"calls": 1, "writes": 0, "trace": []}
            if "strip()" in cur:
                return "10 passed in 0.1s\nVERDICT: PASS", {"calls": 1, "writes": 0, "trace": []}
            return "7 passed, 3 failed in 0.1s\nVERDICT: FAIL\nWhitespace failed", {"calls": 1, "writes": 0, "trace": []}
        if lane == "aither_closer":
            closer_round["n"] += 1
            if closer_round["n"] == 1:
                # Round 1 Closer regresses the repo!
                (repo / "app.py").write_text(broken_v2, encoding="utf-8")
                return "Attempted rewrite", {"calls": 2, "writes": 1, "trace": []}
            # Round 2 Closer finishes cleanly on Branch 3!
            (repo / "app.py").write_text(final_v3, encoding="utf-8")
            return "Fixed whitespace handling cleanly", {"calls": 2, "writes": 1, "trace": []}
        return "", {"calls": 0, "writes": 0, "trace": []}

    async def fake_audit(self: Any, target: Any):
        cur = (repo / "app.py").read_text(encoding="utf-8")
        if "1 / 0" in cur:
            self._last_audit_rc = 1
            self._last_audit_output = "1 passed, 9 failed\nZeroDivisionError"
            return False
        if "strip()" in cur:
            self._last_audit_rc = 0
            self._last_audit_output = "10 passed in 0.05s"
            return True
        self._last_audit_rc = 1
        self._last_audit_output = "7 passed, 3 failed"
        return False

    monkeypatch.setattr(FusionCenter, "_one_shot", fake_one_shot)
    monkeypatch.setattr(FusionCenter, "_run_specialist", fake_specialist)
    monkeypatch.setattr(FusionCenter, "_verify_ignis_audit_script", fake_audit)
    assert not audit_script.exists()

    cfg = FusionTeamConfig(
        state_dir=str(tmp_path / "fusion_state"),
        local_first_builder=True,
        require_fairy_approval_for_cloud=False,
        max_redteam_rounds=2,
        enable_mcts_planning=True,
        enable_mcts_checkpoints=True,
        mcts_prospect_k=3,
    )
    res = asyncio.run(FusionCenter(cfg).run("Fix parse_val in app.py for empty and whitespace inputs", target))

    assert res.ignis_passed is True
    assert (repo / "app.py").read_text(encoding="utf-8") == final_v3

    # Verify MCTS guidance was injected into Demiurge and Closer prompts
    demi_prompts = [p for lane, p in captured_prompts if lane == "demiurge_builder"]
    closer_prompts = [p for lane, p in captured_prompts if lane == "aither_closer"]
    assert demi_prompts and "MCTS SELECTED BRANCH" in demi_prompts[0]
    assert len(closer_prompts) == 2
    assert "Pruned dead-ends (DO NOT repeat):" in closer_prompts[1]

    # Verify all 5 structured Six Pillars P3_MCTS event types were emitted!
    p3_events = [e for e in res.events if e.get("pillar") == PILLAR_TAG]
    p3_kinds = {e["kind"] for e in p3_events}
    assert {
        EVENT_PROSPECT,
        EVENT_SELECT,
        EVENT_BACKPROP,
        EVENT_PRUNE,
        EVENT_CHECKPOINT_RESTORE,
    } <= p3_kinds

    assert res.mcts_summary["pillar"] == PILLAR_TAG
    assert res.mcts_summary["total_branches"] >= 3
    assert res.mcts_summary["pruned_branches"] >= 1
    assert res.mcts_summary["best_reward"] >= 0.7
    assert res.checkpoint_path


# ---------------------------------------------------------------------------
# 9. Drop-in Hard51MCTSHook adapter for coding_agent_index
# ---------------------------------------------------------------------------


def test_hard51_mcts_hook_drop_in_adapter(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "hard51_repo", {"lib.py": "VAL = 1\n"})
    target = HostWorkspaceTarget(repo)
    cai_events: List[Tuple[str, Dict[str, Any]]] = []

    def fake_cai_event(kind: str, **payload: Any) -> None:
        cai_events.append((kind, payload))

    async def fake_chat(sys_p: str, user_p: str) -> str:
        if "risk critic" in sys_p.lower():
            return '{"predicted_pass_prob": 0.82, "blast_radius": 0.1, "horizon_risk": 0.15, "rationale": "clean"}'
        return json.dumps([
            {"name": "branch_alpha", "hypothesis": "Update VAL to 2 with guard", "target_files": ["lib.py"], "steps": ["Edit lib.py", "Run pytest"], "verification_plan": "pytest"},
            {"name": "branch_beta", "hypothesis": "Update VAL via helper", "target_files": ["lib.py"], "steps": ["Add helper", "Run pytest"], "verification_plan": "pytest"},
            {"name": "branch_gamma", "hypothesis": "Refactor config module", "target_files": ["lib.py", "cfg.py"], "steps": ["Refactor", "Run pytest"], "verification_plan": "pytest"},
        ])

    hook = Hard51MCTSHook(
        exec_fn=target.exec,
        work_dir=str(repo),
        chat_fn=fake_chat,
        on_event=fake_cai_event,
        state_dir=str(tmp_path / "cai_state"),
        prospect_k=3,
        enable_awm=False,
    )
    try:
        b1 = asyncio.run(hook.prospect_and_select(task="Set VAL=2 in lib.py", spec="REQ-1: VAL==2"))
        assert b1 is not None
        assert "MCTS SELECTED BRANCH" in hook.format_branch_guidance(b1)

        (repo / "lib.py").write_text("VAL = 2\n", encoding="utf-8")
        p1, sz1 = asyncio.run(hook.save_branch_checkpoint(b1, stage="demiurge"))
        assert p1 and sz1 > 0

        out1 = asyncio.run(hook.record_verification(b1, output="6 passed, 2 failed", exit_code=1))
        assert out1["is_new_best"] is True

        b2 = asyncio.run(hook.select_closer_branch(task="Set VAL=2", spec="REQ-1", failure_trace="2 failed"))
        assert b2 is not None and b2 is not b1

        # Simulate regression on b2 -> hook automatically restores b1's VAL = 2
        (repo / "lib.py").write_text("VAL = 'broken'\n", encoding="utf-8")
        asyncio.run(hook.save_branch_checkpoint(b2, stage="closer"))
        out2 = asyncio.run(hook.record_verification(b2, output="1 passed, 7 failed", exit_code=1))
        assert out2["pruned"] is True
        assert out2["rolled_back"] is True
        assert (repo / "lib.py").read_text(encoding="utf-8") == "VAL = 2\n"

        emitted_kinds = {k for k, _ in cai_events}
        assert {EVENT_PROSPECT, EVENT_SELECT, EVENT_BACKPROP, EVENT_PRUNE, EVENT_CHECKPOINT_RESTORE} <= emitted_kinds
        assert hook.summary()["pruned_branches"] == 1
    finally:
        hook.close()
