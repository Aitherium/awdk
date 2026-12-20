"""Unit tests ensuring FusionCenter read-only / QA runs never raise ReadOnlyViolation."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, List, Tuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
AITHEROS_DIR = REPO_ROOT / "AitherOS"
AWDK_DIR = REPO_ROOT / "awdk"
for p in (AWDK_DIR, AITHEROS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


def _make_ro_target(tmp_path: Path):
    from adk.fusion import HostWorkspaceTarget
    cap_mod = pytest.importorskip(
        "lib.security.capability_sandbox",
        reason="lib.security.capability_sandbox lives in the monorepo",
    )
    CapabilityAuthority = cap_mod.CapabilityAuthority

    auth = CapabilityAuthority()
    tok = auth.mint(
        tenant_id="tnt_test",
        workspace_id="ws_test",
        allowed_root=str(tmp_path),
        allowed_egress_hosts=(),
        max_task_usd=0.0,
        allow_cloud_egress=False,
        read_only=True,
        ttl_seconds=300.0,
    )
    return HostWorkspaceTarget(
        tmp_path,
        capability_token=tok,
        capability_authority=auth,
    )


def test_fusion_mode_qa_with_readonly_capability_token_does_not_write_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adk.fusion import FusionCenter, FusionTeamConfig

    target = _make_ro_target(tmp_path)
    specialist_calls: List[Tuple[str, bool]] = []

    async def fake_one_shot(self, lane: str, model: str, system: str, user: str, **kw: Any) -> str:
        return "REQ-1: Explain the architecture cleanly.\n" * 4

    async def fake_specialist(
        self, *, lane: str, persona: str, model: str, prompt: str, target: Any, read_only: bool = False, **kw: Any
    ):
        specialist_calls.append((lane, read_only))
        return f"QA answer from {lane}", {"calls": 1, "writes": 0, "trace": []}

    monkeypatch.setattr(FusionCenter, "_one_shot", fake_one_shot)
    monkeypatch.setattr(FusionCenter, "_run_specialist", fake_specialist)

    state_dir = tmp_path / ".fusion-state"
    cfg = FusionTeamConfig(
        mode="qa",
        state_dir=str(state_dir),
        local_first_builder=True,
        enable_mcts_checkpoints=True,
        max_redteam_rounds=2,
    )
    res = asyncio.run(FusionCenter(cfg).run("What does this repo do?", target))

    assert res.final_reply == "QA answer from demiurge_builder"
    assert res.writes == 0
    assert res.rounds == 0
    assert res.ignis_passed is True
    assert not (state_dir / "SPEC.md").exists()
    assert not (state_dir / "best_demiurge.patch").exists()
    assert specialist_calls == [("lyra_recon", True), ("demiurge_builder", True)]


def test_fusion_readonly_token_even_in_code_edit_mode_skips_spec_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adk.fusion import FusionCenter, FusionTeamConfig

    target = _make_ro_target(tmp_path)

    async def fake_one_shot(self, lane: str, model: str, system: str, user: str, **kw: Any) -> str:
        return "REQ-1: Check read-only token enforcement.\n" * 4

    async def fake_specialist(
        self, *, lane: str, persona: str, model: str, prompt: str, target: Any, read_only: bool = False, **kw: Any
    ):
        assert read_only is True
        return "read-only response", {"calls": 1, "writes": 0, "trace": []}

    monkeypatch.setattr(FusionCenter, "_one_shot", fake_one_shot)
    monkeypatch.setattr(FusionCenter, "_run_specialist", fake_specialist)

    state_dir = tmp_path / ".fusion-state-ro"
    cfg = FusionTeamConfig(
        mode="code_edit",
        state_dir=str(state_dir),
        local_first_builder=True,
        enable_mcts_checkpoints=True,
    )
    res = asyncio.run(FusionCenter(cfg).run("Inspect config", target))
    assert res.final_reply == "read-only response"
    assert res.writes == 0
    assert not (state_dir / "SPEC.md").exists()


def test_fusion_code_edit_writable_still_writes_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adk.fusion import FusionCenter, FusionTeamConfig, HostWorkspaceTarget

    target = HostWorkspaceTarget(tmp_path)

    async def fake_one_shot(self, lane: str, model: str, system: str, user: str, **kw: Any) -> str:
        return "REQ-1: Write clean code.\n" * 4

    async def fake_specialist(
        self, *, lane: str, persona: str, model: str, prompt: str, target: Any, read_only: bool = False, **kw: Any
    ):
        if lane == "ignis_verifier":
            return "VERDICT: PASS", {"calls": 1, "writes": 0, "trace": []}
        return "implemented", {"calls": 1, "writes": 1, "trace": []}

    monkeypatch.setattr(FusionCenter, "_one_shot", fake_one_shot)
    monkeypatch.setattr(FusionCenter, "_run_specialist", fake_specialist)

    state_dir = tmp_path / ".fusion-state-rw"
    cfg = FusionTeamConfig(
        mode="code_edit",
        state_dir=str(state_dir),
        local_first_builder=True,
        enable_mcts_checkpoints=False,
        strict_verification_gates=False,
        max_redteam_rounds=1,
    )
    res = asyncio.run(FusionCenter(cfg).run("Add helper", target))
    assert (state_dir / "SPEC.md").exists()
    assert res.ignis_passed is True


def test_fusion_sovereign_local_uses_effort_driven_thinking_not_flat_no_think(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lyra recon stays fast L2 no-think, while Atlas/Demiurge/Ignis/Closer use L6-L8 thinking."""
    from adk.fusion import FusionCenter, FusionTeamConfig, HostWorkspaceTarget

    target = HostWorkspaceTarget(tmp_path)
    one_shot_calls: List[Tuple[str, bool, Any]] = []
    spec_calls: List[Tuple[str, bool, Any]] = []

    async def fake_one_shot(
        self, lane: str, model: str, system: str, user: str, *, thinking: bool = False, effort: Any = None, **kw: Any
    ) -> str:
        one_shot_calls.append((lane, thinking, effort))
        return "REQ-1: Fix interval scheduling.\n" * 4

    async def fake_specialist(
        self,
        *,
        lane: str,
        persona: str,
        model: str,
        prompt: str,
        target: Any,
        fast_no_think: bool = False,
        lane_effort: Any = None,
        **kw: Any,
    ):
        spec_calls.append((lane, fast_no_think, lane_effort))
        if lane == "ignis_verifier":
            return "VERDICT: FAIL - edge case", {"calls": 1, "writes": 0, "trace": []}
        return "done", {"calls": 1, "writes": 1, "trace": []}

    monkeypatch.setattr(FusionCenter, "_one_shot", fake_one_shot)
    monkeypatch.setattr(FusionCenter, "_run_specialist", fake_specialist)

    cfg = FusionTeamConfig(
        mode="code_edit",
        state_dir=str(tmp_path / ".fusion-state-effort"),
        local_first_builder=True,
        allow_antigravity_escalation=False,
        enable_mcts_planning=False,
        enable_mcts_checkpoints=False,
        max_redteam_rounds=1,
        budget_seconds=180.0,
    )
    asyncio.run(FusionCenter(cfg).run("Fix scheduler.py", target))

    assert ("atlas_bonsai", True, 6) in one_shot_calls
    assert spec_calls == [
        ("lyra_recon", True, 2),
        ("demiurge_builder", False, 7),
        ("ignis_verifier", False, 6),
        ("aither_closer", False, 8),
    ]


def test_tool_registry_remaps_common_file_edit_aliases() -> None:
    from adk.tools import ToolRegistry

    reg = ToolRegistry()
    seen: list[tuple[str, str, str]] = []

    async def file_edit(path: str, old: str, new: str) -> str:
        seen.append((path, old, new))
        return f"edited {path}"

    td = reg.register(file_edit, name="file_edit")
    assert set(td.parameters["properties"].keys()) == {"path", "old", "new"}
    out = asyncio.run(
        reg.execute(
            "file_edit",
            {"file_path": "scheduler.py", "old_string": "a = 1", "new_string": "a = 2"},
        )
    )
    assert out == "edited scheduler.py"
    assert seen == [("scheduler.py", "a = 1", "a = 2")]


def test_fusion_merges_lyra_memory_notes_and_strips_atlas_tool_call_markup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adk.fusion import FusionCenter, FusionTeamConfig, HostWorkspaceTarget

    target = HostWorkspaceTarget(tmp_path)
    atlas_prompts: list[str] = []
    demiurge_prompts: list[str] = []

    async def fake_one_shot(self, lane: str, model: str, system: str, user: str, **kw: Any) -> str:
        atlas_prompts.append(user)
        if lane == "atlas_bonsai":
            return "<tool_call>\n<function=Bash>\n<parameter=command>pytest</parameter>\n</function>\n</tool_call>"
        return "REQ-1: Parse UTC timestamps cleanly.\nREQ-2: Fix interval DP.\nREQ-3: Wrap overnight blackouts.\n"

    async def fake_specialist(self, *, lane: str, prompt: str, **kw: Any):
        if lane == "lyra_recon":
            return "found scheduler.py", {"calls": 2, "writes": 0, "trace": [], "notes": ["scheduler.py has 7 failing tests"]}
        if lane == "demiurge_builder":
            demiurge_prompts.append(prompt)
            return "fixed", {"calls": 2, "writes": 1, "trace": []}
        return "VERDICT: PASS", {"calls": 1, "writes": 0, "trace": []}

    monkeypatch.setattr(FusionCenter, "_one_shot", fake_one_shot)
    monkeypatch.setattr(FusionCenter, "_run_specialist", fake_specialist)

    state_dir = tmp_path / ".fusion-state-notes"
    cfg = FusionTeamConfig(
        mode="code_edit",
        state_dir=str(state_dir),
        local_first_builder=True,
        enable_mcts_planning=False,
        enable_mcts_checkpoints=False,
        strict_verification_gates=False,
        max_redteam_rounds=1,
    )
    res = asyncio.run(FusionCenter(cfg).run("Fix scheduler.py", target))
    assert res.ignis_passed is True
    assert "scheduler.py has 7 failing tests" in atlas_prompts[0]
    assert "scheduler.py has 7 failing tests" in demiurge_prompts[0]
    assert (state_dir / "NOTES.md").read_text(encoding="utf-8").strip() == "scheduler.py has 7 failing tests"
    spec_text = (state_dir / "SPEC.md").read_text(encoding="utf-8")
    assert "<tool_call>" not in spec_text
    assert "REQ-1:" in spec_text


def test_fusion_thinkgate_decision_sheds_routine_tools_and_escalates_failures() -> None:
    from adk.fusion import _fusion_tool_turn_think_decision

    assert _fusion_tool_turn_think_decision([{"role": "user", "content": "Fix bug"}]) == (
        False,
        "planning_or_synthesis_think",
    )
    assert _fusion_tool_turn_think_decision(
        [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
            {"role": "tool", "tool_call_id": "1", "content": '{"exit_code": 0, "output": "OK"}'},
        ]
    ) == (True, "tool_turn_no_think")
    assert _fusion_tool_turn_think_decision(
        [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "2"}]},
            {"role": "tool", "tool_call_id": "2", "content": '{"exit_code": 1, "output": "AssertionError"}'},
        ]
    ) == (False, "tool_failure_think")
    assert _fusion_tool_turn_think_decision(
        [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "3"}]},
            {"role": "tool", "tool_call_id": "3", "content": '{"error": "old text must match once; matched 0"}'},
        ]
    ) == (False, "tool_failure_think")
