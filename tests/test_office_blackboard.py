"""Tests for universal Proactive A2A Office (`adk.office_blackboard`, `AitherAgent.open_office`, `awsettings` `office` domain)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "AitherOS" / "packages" / "awsettings"))

from adk.office_blackboard import (  # noqa: E402
    OfficeBlackboard,
    ProactiveOfficeSession,
    load_office_settings,
)
from awsettings.domains import builtin_domains  # noqa: E402


def test_awsettings_office_domain_registered(tmp_path: Path, monkeypatch):
    cfg = tmp_path / "office.json"
    cfg.write_text(json.dumps({"enabled": True, "local_model": "aitherzeal-35b"}), encoding="utf-8")
    monkeypatch.setenv("AWSETTINGS_OFFICE_FILE", str(cfg))
    loaded = load_office_settings()
    assert loaded["enabled"] is True
    assert loaded["local_model"] == "aitherzeal-35b"

    domains = builtin_domains()
    if "office" not in domains:
        pytest.skip("installed awsettings release does not include the 'office' domain yet")
    dom = domains["office"]
    assert "enabled" in dom.synced_keys
    assert "roster" in dom.synced_keys


@pytest.mark.asyncio
async def test_proactive_office_session_works_for_non_coding_research_domain(tmp_path: Path):
    live_log = tmp_path / "live.jsonl"

    async def fake_llm(model: str, sys_prompt: str, user_prompt: str) -> str:
        if "Athena" in sys_prompt:
            return "CLEAN"
        if "Atlas" in sys_prompt:
            return "Remember to include Q4 regulatory citations before finalizing."
        return "Found SEC filing 10-K section 7A addressing interest-rate exposure."

    settings = {
        "enabled": True,
        "roster": ["lyra", "atlas", "athena"],
        "scout_model": "bonsai2.5-27b-5090",
        "architect_model": "deepseek/deepseek-v4.1-flash",
        "max_lyra_dispatches": 2,
        "max_atlas_nudges": 1,
        "auto_audit_final_reply": True,
        "live_log_path": str(live_log),
    }

    async with ProactiveOfficeSession(
        goal="Prepare Q4 treasury risk brief",
        domain="finance-research",
        lead_spirit="aither",
        llm_chat=fake_llm,
        settings=settings,
    ) as office:
        office.record_tool("web_fetch", "sec.gov/10k", "HTTP 503 error: upstream timeout")
        await asyncio.sleep(0.08)
        inbox = office.drain_inbox()
        assert "A2A FROM LYRA" in inbox
        assert "10-K" in inbox

        audit = await office.audit_final_reply("Q4 treasury risk summary with 10-K section 7A.")
        assert audit["passed"] is True
        assert audit["snapshot"]["counts"]["lyra_dispatches"] == 1
        assert audit["snapshot"]["counts"]["athena_audits"] == 1

    lines = [json.loads(x) for x in live_log.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert any(row.get("kind") == "a2a_message" and row.get("domain") == "finance-research" for row in lines)
