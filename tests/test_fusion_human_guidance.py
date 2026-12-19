"""Tests for Tier-4 Human-in-the-Loop Guidance Escalation in adk.fusion + adk.fusion_gate."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from adk.fusion import FusionCenter, FusionTeamConfig
from adk.fusion_gate import (
    HumanGuidanceDecision,
    _extract_guidance_note,
    build_human_guidance_card_payload,
)


class _FakeTarget:
    def __init__(self, work_dir: str = "/tmp/fake-ws") -> None:
        self.work_dir = work_dir
        self.written: Dict[str, str] = {}

    async def exec(self, command: str, *, timeout: int = 180) -> Tuple[int, str]:
        return 0, ""

    async def write_file(self, path: str, content: str) -> Tuple[int, str]:
        self.written[path] = content
        return 0, "ok"


def test_build_human_guidance_card_payload_and_note_extraction() -> None:
    payload = build_human_guidance_card_payload(
        task_summary="Fix auth refresh race condition",
        failures_summary="AssertionError: token rotated twice under concurrent refresh",
        spec_summary="REQ-1: singleflight refresh lock",
        workspace_dir="/repo/app",
        models_tried=["qwen4-35b-omp-v3", "deepseek-chat", "gemini-4-neon"],
        round_index=1,
    )
    assert payload["kind"] == "decision"
    assert payload["urgency"] == "high"
    assert payload["allow_free_text"] is True
    assert payload["default"] == "keep_checkpoint"
    assert [o["key"] for o in payload["options"]] == ["provide_guidance", "keep_checkpoint"]
    assert any("gemini-4-neon" in f for f in payload["facts"])
    assert any("AssertionError" in f for f in payload["facts"])

    assert _extract_guidance_note({"card": {"answer": {"note": "Use asyncio.Lock per user_id"}}}) == "Use asyncio.Lock per user_id"
    assert _extract_guidance_note({"answer": {"guidance": "Guard refresh with singleflight"}}) == "Guard refresh with singleflight"
    assert _extract_guidance_note({"resolution_note": "Retry after clearing stale cache"}) == "Retry after clearing stale cache"
    assert _extract_guidance_note({"status": "open"}) == ""


@pytest.mark.asyncio
async def test_fusion_escalates_to_human_and_redispatches_crew_with_guidance() -> None:
    seen_lanes: List[Tuple[str, str]] = []
    guidance_calls: List[Dict[str, Any]] = []

    def fake_human_guidance(**kwargs: Any) -> HumanGuidanceDecision:
        guidance_calls.append(kwargs)
        return HumanGuidanceDecision(
            received=True,
            action="provide_guidance",
            guidance="Wrap token refresh in an asyncio.Lock keyed by tenant_id.",
            card_id="dec_human_001",
            decided_by="owner",
        )

    cfg = FusionTeamConfig(
        fast_model="qwen4-35b-omp-v3",
        architect_model="qwen4-35b-omp-v3",
        builder_model="deepseek-chat",
        verifier_model="deepseek-chat",
        closer_model="gemini-4-neon",
        local_first_builder=True,
        require_fairy_approval_for_cloud=False,
        enable_mcts_checkpoints=False,
        max_redteam_rounds=1,
        allow_human_guidance_escalation=True,
        max_human_guidance_rounds=1,
        human_guidance_fn=fake_human_guidance,
    )
    fc = FusionCenter(cfg)

    async def fake_one_shot(lane: str, model: str, sys_p: str, user_p: str, **kw: Any) -> str:
        return "REQ-1: singleflight token refresh\nREQ-2: zero duplicate rotations"

    async def fake_run_specialist(lane: str, persona: str, model: str, prompt: str, **kw: Any) -> Tuple[str, Dict[str, Any]]:
        seen_lanes.append((lane, prompt))
        if lane == "ignis_verifier":
            return "AssertionError: duplicate rotation\nVERDICT: FAIL", {"calls": 1, "writes": 0}
        if lane == "ignis_guided_verifier":
            assert "asyncio.Lock keyed by tenant_id" in prompt
            return "All tests green\nVERDICT: PASS", {"calls": 1, "writes": 0}
        if lane == "demiurge_guided":
            assert "HUMAN GUIDANCE (HIGHEST PRIORITY" in prompt
            assert "asyncio.Lock keyed by tenant_id" in prompt
            return "Applied per-tenant asyncio.Lock per owner guidance.", {"calls": 2, "writes": 1}
        return f"{lane} done", {"calls": 1, "writes": 1}

    async def fake_verify_audit(_target: Any) -> bool:
        return False

    fc._one_shot = fake_one_shot  # type: ignore[method-assign]
    fc._run_specialist = fake_run_specialist  # type: ignore[method-assign]
    fc._verify_ignis_audit_script = fake_verify_audit  # type: ignore[method-assign]

    target = _FakeTarget()
    res = await fc.run("Fix concurrent refresh token rotation", target)

    assert len(guidance_calls) == 1
    assert "duplicate rotation" in guidance_calls[0]["failures_summary"]
    assert res.ignis_passed is True
    assert res.human_guidance_rounds == 1
    assert res.human_guidance_card_ids == ["dec_human_001"]
    assert res.human_guidance_notes == ["Wrap token refresh in an asyncio.Lock keyed by tenant_id."]
    assert f"{cfg.state_dir}/HUMAN_GUIDANCE.md" in target.written
    lane_names = [l for l, _ in seen_lanes]
    assert "demiurge_guided" in lane_names
    assert "ignis_guided_verifier" in lane_names


@pytest.mark.asyncio
async def test_fusion_human_guidance_decline_stops_cleanly() -> None:
    cfg = FusionTeamConfig(
        local_first_builder=True,
        require_fairy_approval_for_cloud=False,
        enable_mcts_checkpoints=False,
        max_redteam_rounds=1,
        allow_human_guidance_escalation=True,
        max_human_guidance_rounds=1,
        human_guidance_fn=lambda **kw: HumanGuidanceDecision(
            received=False,
            action="keep_checkpoint",
            card_id="dec_human_002",
            reason="owner_selected_keep_checkpoint",
        ),
    )
    fc = FusionCenter(cfg)
    lanes: List[str] = []

    async def fake_one_shot(*a: Any, **kw: Any) -> str:
        return "REQ-1: basic spec with enough characters to skip fallback path easily"

    async def fake_run_specialist(lane: str, *a: Any, **kw: Any) -> Tuple[str, Dict[str, Any]]:
        lanes.append(lane)
        if lane == "ignis_verifier":
            return "VERDICT: FAIL", {"calls": 1, "writes": 0}
        return "done", {"calls": 1, "writes": 0}

    fc._one_shot = fake_one_shot  # type: ignore[method-assign]
    fc._run_specialist = fake_run_specialist  # type: ignore[method-assign]
    fc._verify_ignis_audit_script = lambda _t: asyncio.sleep(0, result=False)  # type: ignore[method-assign]

    res = await fc.run("Fix edge case", _FakeTarget())
    assert res.ignis_passed is False
    assert res.human_guidance_rounds == 0
    assert res.human_guidance_card_ids == ["dec_human_002"]
    assert "demiurge_guided" not in lanes


@pytest.mark.asyncio
async def test_fusion_unattended_mode_never_calls_human_guidance() -> None:
    called = False

    def fail_if_called(**kw: Any) -> HumanGuidanceDecision:
        nonlocal called
        called = True
        return HumanGuidanceDecision(received=True, action="provide_guidance", guidance="should not run")

    cfg = FusionTeamConfig(
        local_first_builder=True,
        require_fairy_approval_for_cloud=False,
        enable_mcts_checkpoints=False,
        max_redteam_rounds=1,
        allow_human_guidance_escalation=False,
        human_guidance_fn=fail_if_called,
    )
    fc = FusionCenter(cfg)

    async def fake_one_shot(*a: Any, **kw: Any) -> str:
        return "REQ-1: basic spec with enough characters to skip fallback path easily"

    async def fake_run_specialist(lane: str, *a: Any, **kw: Any) -> Tuple[str, Dict[str, Any]]:
        if lane == "ignis_verifier":
            return "VERDICT: FAIL", {"calls": 1, "writes": 0}
        return "done", {"calls": 1, "writes": 0}

    fc._one_shot = fake_one_shot  # type: ignore[method-assign]
    fc._run_specialist = fake_run_specialist  # type: ignore[method-assign]
    fc._verify_ignis_audit_script = lambda _t: asyncio.sleep(0, result=False)  # type: ignore[method-assign]

    res = await fc.run("Fix edge case", _FakeTarget())
    assert called is False
    assert res.ignis_passed is False
    assert res.human_guidance_rounds == 0
