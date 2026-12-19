"""Unit & integration tests for M1 FusionCenter unification and HARD-51 gates."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

_AWDK_DIR = Path(__file__).resolve().parents[1]
if str(_AWDK_DIR) not in sys.path:
    sys.path.insert(0, str(_AWDK_DIR))

from adk.fusion import (  # noqa: E402
    FusionCenter,
    FusionResult,
    FusionTeamConfig,
    HostWorkspaceTarget,
)
from adk.fusion_gates import CLAUSE_MATRIX_TAG, QA_ANSWER_PATH, QA_TAG  # noqa: E402


class _MockTarget:
    """In-memory ExecutionTarget simulating git workspaces, /tmp scripts, and QA answers."""

    def __init__(
        self,
        work_dir: str = "/app",
        *,
        is_git: bool = True,
        workspace_files: Optional[List[str]] = None,
        touched_files: Optional[List[str]] = None,
        git_diff: str = "diff --git a/app.py b/app.py\n+return 1\n",
        script_rc: Optional[Dict[str, int]] = None,
    ) -> None:
        self.work_dir = work_dir
        self.is_git = is_git
        self.workspace_files = list(workspace_files or ["app.py", "tests/test_app.py"])
        self.touched_files = list(touched_files or ["app.py"])
        self.git_diff = git_diff
        self.script_rc = dict(script_rc or {})
        self.files: Dict[str, str] = {}
        self.commands: List[str] = []
        self.diff_wiped = False

    async def write_file(self, path: str, content: str) -> Tuple[int, str]:
        self.files[path] = content
        return 0, f"wrote {len(content)} chars to {path}"

    async def exec(self, command: str, *, timeout: int = 180) -> Tuple[int, str]:
        self.commands.append(command)
        if "=== __CAI_GIT_STATUS__ ===" in command:
            porcelain = "\n".join(f" M {p}" for p in self.touched_files)
            files_list = "\n".join(f"./{p.lstrip('./')}" for p in self.workspace_files)
            return (
                0,
                "=== __CAI_GIT_STATUS__ ===\n"
                + porcelain
                + "\n=== __CAI_GIT_DIFF__ ===\n"
                + "\n".join(self.touched_files)
                + "\n=== __CAI_FILES__ ===\n"
                + files_list
                + "\n=== __CAI_PKG_JSON__ ===\n\n=== __CAI_PYPROJECT__ ===\n",
            )
        if "__GIT__" in command:
            return (0, "__GIT__\n" if self.is_git else "")
        if "git rev-parse --is-inside-work-tree" in command:
            return (0 if self.is_git else 128, "true\n" if self.is_git else "")
        if "git rev-parse HEAD" in command:
            return (0 if self.is_git else 128, "deadbeef1234\n" if self.is_git else "")
        if "git status --porcelain" in command:
            return (0, "\n".join(f" M {p}" for p in self.touched_files))
        if "git checkout -- ." in command and "git apply" in command:
            self.diff_wiped = False
            return (0, "")
        if "git checkout -- ." in command:
            self.touched_files = []
            return (0, "")
        if "wc -c <" in command and ("mcts/" in command or "pre_ignis_r" in command or "best_demiurge.patch" in command):
            sz = 0 if "root.patch" in command else len(self.git_diff)
            return (0, f"{sz}\n")
        if "| wc -c" in command and "git diff" in command:
            sz = 0 if self.diff_wiped else len(self.git_diff)
            return (0, f"{sz}\n")
        for script_path, rc in self.script_rc.items():
            if script_path in command:
                return (rc, "ok" if rc == 0 else f"failed {script_path}")
        if "if [ -f " in command:
            return (127, "")
        return (0, "")


def _clause_reply(
    *,
    verdict: str = "VERDICT: PASS",
    clauses: Optional[List[Dict[str, Any]]] = None,
) -> str:
    payload = {
        "clauses": clauses
        or [
            {
                "id": "C1",
                "category": "empty_missing_state",
                "clause": "Handles empty input cleanly",
                "test_name": "tests/test_app.py::test_empty",
                "observed_result": "Passed in 0.02s (exit_code=0)",
                "status": "PASS",
            },
            {
                "id": "C2",
                "category": "core",
                "clause": "Handles standard input",
                "test_name": "tests/test_app.py::test_core",
                "observed_result": "Passed in 0.01s (exit_code=0)",
                "status": "PASS",
            },
        ],
        "native_tests_run": ["pytest -q"],
    }
    return f"Audit done.\n{CLAUSE_MATRIX_TAG}\n{json.dumps(payload)}\n{CLAUSE_MATRIX_TAG}\n{verdict}"


def test_fusion_team_config_presets_and_env_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AITHER_DGX_LLAMACPP_URL", "http://100.64.0.9:8124")
    monkeypatch.delenv("FUSION_ARCHITECT_URL", raising=False)
    cfg_default = FusionTeamConfig()
    assert cfg_default.architect_base_url == "http://100.64.0.9:8124/v1"
    assert cfg_default.architect_model == "aitherzeal-35b-dgx"
    assert cfg_default.scout_model == "aitherzeal-35b"
    assert cfg_default.effective_fast_loops() == 18
    assert cfg_default.fast_max_seconds == 360.0
    assert cfg_default.fast_budget_share == 0.25
    assert cfg_default.ignis_loops == 22
    assert cfg_default.critique_stage2_only is True
    assert cfg_default.mcts_prospect_k == 3
    assert FusionTeamConfig(fast_loops=4, tier1_containment=True).effective_fast_loops() == 12

    monkeypatch.delenv("AITHER_DGX_LLAMACPP_URL", raising=False)
    monkeypatch.setenv("FUSION_ARCHITECT_URL", "http://100.64.0.1:8124/v1")
    assert FusionTeamConfig().architect_base_url == "http://100.64.0.1:8124/v1"
    monkeypatch.delenv("FUSION_ARCHITECT_URL", raising=False)
    assert FusionTeamConfig().architect_base_url == "http://100.64.0.1:8124/v1"

    sov = FusionTeamConfig.from_preset("sovereign")
    assert sov.preset == "sovereign"
    assert sov.local_first_builder is True
    assert sov.allow_cloud_egress is False
    assert sov.effective_allow_cloud_egress() is False
    assert sov.require_fairy_approval_for_cloud is True
    assert sov.max_trial_cost_usd == 0.0
    assert sov.builder_model == "aitherzeal-35b"
    assert sov.verifier_model == "aitherzeal-35b-dgx"
    assert sov.mcts_prospect_k == 3

    bal = FusionTeamConfig.from_preset("balanced")
    assert bal.preset == "balanced"
    assert bal.local_first_builder is True
    assert bal.allow_cloud_egress is True
    assert bal.require_fairy_approval_for_cloud is False
    assert bal.max_trial_cost_usd == 0.60
    assert bal.builder_model == "deepseek-reasoner"
    assert bal.verifier_model == "aitherzeal-35b-dgx"

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "google-fallback-key")
    mx = FusionTeamConfig.from_preset("max")
    assert mx.preset == "max"
    assert mx.local_first_builder is False
    assert mx.allow_cloud_egress is True
    assert mx.require_fairy_approval_for_cloud is True
    assert mx.max_trial_cost_usd == 2.50
    assert mx.closer_model == "gemini-4-neon"
    assert mx.always_frontier_audit is True
    assert mx.resolved_tier2_key() == "google-fallback-key"


def test_fusion_center_sovereign_blocks_cloud_egress_and_records_usage(tmp_path: Path) -> None:
    target = HostWorkspaceTarget(tmp_path)
    usage_calls: List[Tuple[str, str, int, int, int]] = []
    seen_models: List[Tuple[str, str]] = []
    events: List[Dict[str, Any]] = []

    async def chat_runner(lane: str, model: str, system: str, user: str, **kw: Any) -> str:
        seen_models.append((lane, model))
        center._record_usage(lane, model, 1000, 200, 150)
        return "REQ-1: Handle valid input.\nREQ-2: Handle empty input."

    async def session_runner(*, lane: str, model: str, read_only: bool = False, **kw: Any):
        seen_models.append((lane, model))
        center._record_usage(lane, model, 2000, 500, 300)
        if lane == "ignis_verifier":
            return _clause_reply(), {
                "calls": 2,
                "writes": 0,
                "command_log": [{"seq": 1, "tool": "run_tests", "command": "pytest -q", "exit_code": 0}],
            }
        return f"ok:{lane}", {"calls": 2, "writes": 0 if read_only else 1}

    cfg = FusionTeamConfig.from_preset(
        "sovereign",
        closer_model="google/gemini-4-neon",  # even if overridden, sovereign blocks cloud egress!
        enable_mcts_checkpoints=False,
    )
    center = FusionCenter(
        cfg,
        on_usage=lambda lane, model, in_t, cache_t, out_t: usage_calls.append((lane, model, in_t, cache_t, out_t)),
        on_event=events.append,
        session_runner=session_runner,
        chat_runner=chat_runner,
    )
    res = asyncio.run(center.run("Fix bug in app.py", target))
    assert isinstance(res, FusionResult)
    assert res.ignis_passed is True
    assert res.cost_usd == 0.0
    assert all("gemini" not in m and "deepseek" not in m for _, m in seen_models)
    assert any(c[0] == "ignis_verifier" and c[2] == 2000 and c[3] == 500 and c[4] == 300 for c in usage_calls)
    assert res.tokens_by_lane["demiurge_builder"]["input_tokens"] == 2000
    assert any(ev["kind"] == "turn_usage" for ev in events)
    assert any(ev["kind"] == "atlas_spec" for ev in events)
    assert any(ev["kind"] == "critique_verdict" for ev in events)


def test_fusion_center_non_git_mcts_safe_noop(tmp_path: Path) -> None:
    target = HostWorkspaceTarget(tmp_path)  # non-git directory
    called_lanes: List[str] = []

    async def chat_runner(lane: str, model: str, system: str, user: str, **kw: Any) -> str:
        return "REQ-1: Write hello.txt\nREQ-2: Verify contents"

    async def session_runner(*, lane: str, **kw: Any):
        called_lanes.append(lane)
        if lane == "ignis_verifier":
            return _clause_reply(), {
                "calls": 2,
                "writes": 0,
                "command_log": [{"seq": 1, "tool": "run_tests", "command": "pytest -q", "exit_code": 0}],
            }
        return "done", {"calls": 1, "writes": 1}

    cfg = FusionTeamConfig(enable_mcts_planning=True, enable_mcts_checkpoints=True)
    center = FusionCenter(cfg, session_runner=session_runner, chat_runner=chat_runner)
    res = asyncio.run(center.run("Create hello.txt", target))
    assert res.mcts_summary == {}
    assert not any(ev["kind"] == "mcts_prospect" for ev in res.events)
    assert called_lanes == ["lyra_recon", "demiurge_builder", "ignis_verifier"]


def test_fusion_center_qa_mode_read_only_and_writes_final_answer() -> None:
    target = _MockTarget(is_git=True)
    read_only_flags: List[Tuple[str, bool]] = []

    async def chat_runner(lane: str, model: str, system: str, user: str, **kw: Any) -> str:
        return "REQ-1: Explain login flow in auth.py\nREQ-2: Cite exact symbol names"

    async def session_runner(*, lane: str, read_only: bool = False, **kw: Any):
        read_only_flags.append((lane, read_only))
        return "auth.py defines `verify_token()` and returns HTTP 401 on invalid token.", {
            "calls": 3,
            "writes": 0,
            "answer_submitted": False,
        }

    cfg = FusionTeamConfig.from_preset("sovereign")
    center = FusionCenter(cfg, session_runner=session_runner, chat_runner=chat_runner)
    task = "Explain auth.py. Do NOT modify any files in the repository. Write to /logs/agent/answer.txt wrapped in <<FINAL_ANSWER>>."
    assert center._resolve_task_mode(task) == "qa"

    res = asyncio.run(center.run(task, target))
    assert res.ignis_passed is True
    assert res.rounds == 0  # QA does not run Stage-2 code_edit Ignis loop
    assert all(ro is True for _, ro in read_only_flags)
    assert QA_ANSWER_PATH in target.files
    ans = target.files[QA_ANSWER_PATH].strip()
    assert ans.startswith(QA_TAG) and ans.endswith(QA_TAG)
    assert "verify_token()" in ans
    assert res.gate_results.get("qa_answer_written") is True


def test_fusion_center_mcts_prospect_rollback_pre_ignis_restore_and_stage1_guard() -> None:
    target = _MockTarget(
        is_git=True,
        workspace_files=["go.mod", "pkg/auth.go", "pkg/auth_test.go", "schema/spec.cue", "schema/spec_cue_test.go"],
        touched_files=["pkg/auth.go"],
        script_rc={"/tmp/verify_task.py": 0, "/tmp/ignis_audit.py": 0, "/tmp/adv_check.py": 0},
    )
    demi_prompts: List[str] = []
    closer_prompts: List[str] = []
    ignis_round = {"n": 0}

    async def chat_runner(lane: str, model: str, system: str, user: str, **kw: Any) -> str:
        if lane in ("atlas_bonsai", "atlas_spec"):
            return "REQ-1: Export `AuthTokenValidator` in `pkg/auth.go`.\nREQ-2: Pass `go test -race ./...` and schema CUE tests."
        return '{"passed": true, "gaps": [], "delta": ""}'

    async def session_runner(*, lane: str, prompt: str, read_only: bool = False, **kw: Any):
        if lane == "lyra_recon":
            assert read_only is True
            # Simulate Stage-1 scout touching a tracked file; _guard_zero_diff_stage1 must revert it
            target.touched_files = ["pkg/auth.go"]
            return "Found go.mod and pkg/auth.go", {"calls": 3, "writes": 0}
        if lane == "demiurge_builder":
            demi_prompts.append(prompt)
            target.touched_files = ["pkg/auth.go"]
            return "Implemented AuthTokenValidator", {"calls": 5, "writes": 2}
        if lane == "ignis_verifier":
            ignis_round["n"] += 1
            if ignis_round["n"] == 1:
                # Simulate Ignis accidentally wiping Demiurge's diff AND failing Go race gate!
                target.diff_wiped = True
                return _clause_reply(verdict="VERDICT: PASS"), {
                    "calls": 3,
                    "writes": 0,
                    "command_log": [{"seq": 1, "tool": "run_tests", "command": "go test ./pkg/...", "exit_code": 0}],
                    "command_outputs": [{"seq": 1, "tool": "run_tests", "command": "go test ./pkg/...", "exit_code": 0, "output": "ok"}],
                }
            # Round 2: Go -race + schema CUE tests pass
            return _clause_reply(verdict="VERDICT: PASS"), {
                "calls": 4,
                "writes": 0,
                "command_log": [{"seq": 1, "tool": "run_tests", "command": "go test -race ./...", "exit_code": 0}],
                "command_outputs": [{"seq": 1, "tool": "run_tests", "command": "go test -race ./...", "exit_code": 0, "output": "ok all"}],
            }
        if lane == "aither_closer":
            closer_prompts.append(prompt)
            return "Fixed race and schema tests", {"calls": 3, "writes": 1}
        raise AssertionError(f"Unexpected lane {lane}")

    cfg = FusionTeamConfig.from_preset(
        "sovereign",
        enable_mcts_planning=True,
        mcts_prospect_k=3,
        mcts_use_llm_critic=False,
        mcts_zero_pass_rollback=True,
        max_critique_rounds=2,
        state_dir="/tmp/.aither-fusion-test",
    )
    center = FusionCenter(cfg, session_runner=session_runner, chat_runner=chat_runner)
    res = asyncio.run(center.run("Export `AuthTokenValidator` in `pkg/auth.go` and pass go test -race.", target))

    assert res.ignis_passed is True
    assert res.rounds == 2
    assert res.gate_results["scout_zero_diff_guard"]["reverted"] is True
    assert "MCTS SELECTED BRANCH (" in demi_prompts[0]
    assert len(closer_prompts) == 1
    assert "missing_go_race_test" in closer_prompts[0]
    assert "schema_contract_tests_not_run" in closer_prompts[0]
    assert any(ev["kind"] == "ignis_workspace_restored" and ev["restored"] is True for ev in res.events)
    assert any(ev["kind"] == "mcts_prospect" for ev in res.events)
    assert res.mcts_summary.get("pillar") == "P3_MCTS"
    assert res.mcts_summary.get("total_branches", 0) >= 3
    assert res.artifacts.get("verify_task_exec") == "/tmp/verify_task.py"
    assert res.artifacts.get("ignis_audit_exec") == "/tmp/ignis_audit.py"
    assert res.artifacts.get("adv_check_exec") == "/tmp/adv_check.py"


def test_fusion_center_verify_gates_reject_data_race_and_partial_failures() -> None:
    target = _MockTarget(is_git=True, script_rc={"/tmp/verify_task.py": 1})
    cfg = FusionTeamConfig(require_go_race=True, require_contract_schema_gate=True)
    center = FusionCenter(cfg)

    go_prof = {
        "has_go": True,
        "native_runners": ["go test"],
        "touched_files": ["pkg/pool.go"],
        "schema_files": [],
        "schema_test_files": [],
    }
    passed, failures, _ = asyncio.run(
        center._verify_builder_and_ignis_gates(
            target=target,
            task="Fix race in pkg/pool.go",
            spec="REQ-1: Fix race\nREQ-2: Pass tests",
            ignis_reply=_clause_reply(verdict="VERDICT: PASS"),
            ignis_state={
                "calls": 2,
                "command_log": [{"seq": 1, "tool": "run_tests", "command": "go test -race ./...", "exit_code": 0}],
                "command_outputs": [
                    {
                        "seq": 1,
                        "tool": "run_tests",
                        "command": "go test -race ./...",
                        "exit_code": 0,
                        "output": "WARNING: DATA RACE\n1 failed",
                    }
                ],
            },
            repo_profile=go_prof,
            round_idx=1,
        )
    )
    assert passed is False
    assert "go_race_detected" in failures
    assert "partial_native_test_failure_in_output" in failures
    assert "verify_task_script_failed" in failures


def test_verify_gates_run_unconditionally_without_matrix_or_verdict() -> None:
    target = _MockTarget(
        is_git=True,
        script_rc={"/tmp/ignis_audit.py": 0, "/tmp/verify_task.py": 0},
    )
    cfg = FusionTeamConfig(require_go_race=True, require_contract_schema_gate=True)
    center = FusionCenter(cfg)

    go_prof = {
        "has_go": True,
        "native_runners": ["go test"],
        "touched_files": ["pkg/pool.go", "schema/spec.cue"],
        "schema_files": ["schema/spec.cue"],
        "schema_test_files": ["schema/spec_cue_test.go"],
    }

    # Case A: VERDICT: PASS without <<CLAUSE_MATRIX>> or command_log must NOT skip deterministic gates
    passed_no_matrix, failures_no_matrix, details_no_matrix = asyncio.run(
        center._verify_builder_and_ignis_gates(
            target=target,
            task="Fix pkg/pool.go",
            spec="REQ-1: Fix race\nREQ-2: Pass tests",
            ignis_reply="VERDICT: PASS\nEverything looks fine.",
            ignis_state={"calls": 1},
            repo_profile=go_prof,
            round_idx=1,
        )
    )
    assert passed_no_matrix is False
    assert "missing_clause_matrix" in failures_no_matrix
    assert "missing_go_race_test" in failures_no_matrix
    assert "schema_contract_tests_not_run" in failures_no_matrix
    assert "traceability" in details_no_matrix

    # Case B: parsed_verdict is None (e.g., timeout) even with passing /tmp/ignis_audit.py
    # MUST NOT early-return (True, [], details); all deterministic gates still execute and reject.
    passed_none, failures_none, details_none = asyncio.run(
        center._verify_builder_and_ignis_gates(
            target=target,
            task="Fix pkg/pool.go",
            spec="REQ-1: Fix race\nREQ-2: Pass tests",
            ignis_reply="",
            ignis_state={"calls": 0, "timed_out": True},
            repo_profile=go_prof,
            round_idx=1,
        )
    )
    assert passed_none is False
    assert "verdict_not_pass" in failures_none
    assert "ignis_session_failed" in failures_none
    assert "missing_clause_matrix" in failures_none
    assert "missing_go_race_test" in failures_none
    assert details_none.get("ignis_audit_script") is True


def test_frontier_diff_audit_fails_closed_on_low_budget_and_cost_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import adk.fusion as fusion_mod

    # 1. Low remaining budget (< 20s) fails CLOSED with skipped_reason="insufficient_budget"
    fake_now = [1000.0]
    monkeypatch.setattr(fusion_mod.time, "time", lambda: fake_now[0])
    target_low = _MockTarget(is_git=True, workspace_files=["app.py", "tests/test_app.py"], touched_files=["app.py"])

    async def chat_never_frontier(lane: str, model: str, system: str, user: str, **kw: Any) -> str:
        if lane in ("atlas_bonsai", "atlas_spec"):
            return "REQ-1: Fix bug\nREQ-2: Handle empty input"
        raise AssertionError(f"Should not invoke {lane} when budget < 20s")

    async def sess_low(*, lane: str, read_only: bool = False, **kw: Any):
        if lane == "lyra_recon":
            return "notes", {"calls": 1, "writes": 0}
        if lane == "demiurge_builder":
            fake_now[0] += 775.0  # remaining = 125.0s (>= 120s so Ignis round 1 enters)
            return "done", {"calls": 3, "writes": 1}
        if lane == "ignis_verifier":
            fake_now[0] += 110.0  # remaining = 15.0s (< 20s!)
            return _clause_reply(verdict="VERDICT: PASS"), {
                "calls": 2,
                "writes": 0,
                "command_log": [{"seq": 1, "tool": "run_tests", "command": "pytest -q", "exit_code": 0}],
            }
        raise AssertionError(f"Unexpected lane {lane}")

    cfg_low = FusionTeamConfig.from_preset(
        "balanced",
        budget_seconds=900.0,
        always_frontier_audit=True,
        enable_mcts_planning=False,
        enable_mcts_checkpoints=False,
    )
    center_low = FusionCenter(cfg_low, session_runner=sess_low, chat_runner=chat_never_frontier)
    res_low = asyncio.run(center_low.run("Fix app.py", target_low))
    assert res_low.ignis_passed is False
    fa_low = [e for e in res_low.events if e["kind"] == "frontier_diff_audit"]
    assert len(fa_low) == 1
    assert fa_low[0]["passed"] is False
    assert fa_low[0]["skipped_reason"] == "insufficient_budget"
    verdicts_low = [e for e in res_low.events if e["kind"] == "ignis_verdict"]
    assert verdicts_low and verdicts_low[0]["passed"] is False

    # 2. Cost cap hit after Ignis returns fails CLOSED with skipped_reason="cost_capped"
    fake_now[0] = 2000.0
    target_cap = _MockTarget(is_git=True, workspace_files=["app.py", "tests/test_app.py"], touched_files=["app.py"])

    async def sess_cap(*, lane: str, read_only: bool = False, **kw: Any):
        if lane == "lyra_recon":
            return "notes", {"calls": 1, "writes": 0}
        if lane == "demiurge_builder":
            return "done", {"calls": 3, "writes": 1}
        if lane == "ignis_verifier":
            center_cap._record_usage(lane, "gemini-4-neon", 1_000_000, 0, 500_000)
            return _clause_reply(verdict="VERDICT: PASS"), {
                "calls": 2,
                "writes": 0,
                "command_log": [{"seq": 1, "tool": "run_tests", "command": "pytest -q", "exit_code": 0}],
            }
        raise AssertionError(f"Unexpected lane {lane}")

    cfg_cap = FusionTeamConfig.from_preset(
        "balanced",
        budget_seconds=900.0,
        max_trial_cost_usd=1.0,
        always_frontier_audit=True,
        enable_mcts_planning=False,
        enable_mcts_checkpoints=False,
    )
    center_cap = FusionCenter(cfg_cap, session_runner=sess_cap, chat_runner=chat_never_frontier)
    res_cap = asyncio.run(center_cap.run("Fix app.py", target_cap))
    assert res_cap.ignis_passed is False
    fa_cap = [e for e in res_cap.events if e["kind"] == "frontier_diff_audit"]
    assert len(fa_cap) == 1
    assert fa_cap[0]["passed"] is False
    assert fa_cap[0]["skipped_reason"] == "cost_capped"
    verdicts_cap = [e for e in res_cap.events if e["kind"] == "ignis_verdict"]
    assert verdicts_cap and verdicts_cap[0]["passed"] is False


def test_sovereign_tier2_clear_sampling_params_mcts_event_forwarding_and_short_wall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import adk.fusion as fusion_mod

    # 1. Sovereign clears tier2_base_url & tier2_api_key_env
    sov = FusionTeamConfig.from_preset("sovereign")
    assert sov.tier2_base_url == ""
    assert sov.tier2_api_key_env == ""

    # 2. _one_shot forwards model_sampling_params (presence_penalty=1.0 for local aitherzeal, reasoning_effort="low" for Gemini)
    seen_bodies: List[Dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, body: Dict[str, Any]) -> None:
            self._body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> Dict[str, Any]:
            return {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

    class _FakeAsyncClient:
        def __init__(self, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> "_FakeAsyncClient":
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def post(self, url: str, json: Dict[str, Any], headers: Dict[str, Any]) -> _FakeResp:
            seen_bodies.append(json)
            return _FakeResp(json)

    monkeypatch.setattr(fusion_mod.httpx, "AsyncClient", _FakeAsyncClient)
    center_samp = FusionCenter(FusionTeamConfig.from_preset("max", fast_model="aitherzeal-35b", closer_model="gemini-4-neon"))
    asyncio.run(center_samp._one_shot("atlas_spec", "aitherzeal-35b", "sys", "usr", thinking=False, prefer_local=True))
    assert seen_bodies[0]["temperature"] == 0.2
    assert seen_bodies[0]["presence_penalty"] == 1.0
    assert seen_bodies[0]["chat_template_kwargs"] == {"enable_thinking": False}

    monkeypatch.setenv("GEMINI_API_KEY", "test-gem-key")
    asyncio.run(center_samp._one_shot("closer", "gemini-4-neon", "sys", "usr", thinking=False, prefer_local=False))
    assert seen_bodies[1]["temperature"] == 0.2
    assert seen_bodies[1]["reasoning_effort"] == "low"

    # 3. MCTS events reach BOTH on_event AND res.events, and --wall-s 90 scales Ignis threshold to 22.5s
    fake_now = [5000.0]
    monkeypatch.setattr(fusion_mod.time, "time", lambda: fake_now[0])
    target_short = _MockTarget(is_git=True, workspace_files=["app.py", "tests/test_app.py"], touched_files=["app.py"])
    external_events: List[Dict[str, Any]] = []
    seen_lanes: List[str] = []

    async def chat_short(lane: str, model: str, system: str, user: str, **kw: Any) -> str:
        return "REQ-1: Fix app.py\nREQ-2: Pass pytest"

    async def sess_short(*, lane: str, **kw: Any):
        seen_lanes.append(lane)
        if lane == "demiurge_builder":
            fake_now[0] += 48.0  # remaining = 42.0s (< 120s legacy cutoff, >= 22.5s scaled cutoff!)
            return "fixed", {"calls": 2, "writes": 1}
        if lane == "ignis_verifier":
            return _clause_reply(verdict="VERDICT: PASS"), {
                "calls": 2,
                "writes": 0,
                "command_log": [{"seq": 1, "tool": "run_tests", "command": "pytest -q", "exit_code": 0}],
            }
        return "notes", {"calls": 1, "writes": 0}

    cfg_short = FusionTeamConfig.from_preset(
        "sovereign",
        budget_seconds=90.0,
        enable_mcts_planning=True,
        mcts_use_llm_critic=False,
        state_dir="/tmp/.aither-fusion-short",
    )
    center_short = FusionCenter(cfg_short, on_event=external_events.append, session_runner=sess_short, chat_runner=chat_short)
    res_short = asyncio.run(center_short.run("Fix app.py", target_short))
    assert res_short.ignis_passed is True
    assert "ignis_verifier" in seen_lanes
    assert any(ev["kind"] == "mcts_prospect" for ev in res_short.events)
    assert any(ev["kind"] == "mcts_prospect" for ev in external_events)
