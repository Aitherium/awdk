"""Tests for Business Desk flavor (`adk.business_flavor`) and Claude importer."""

from __future__ import annotations

import argparse
import json
import zipfile
from pathlib import Path

import pytest

from adk.business_flavor import (
    FLAVOR_ID,
    HOSTING_PLATFORMS,
    WORKFORCE_BUSINESS_DEPARTMENTS,
    add_business_parser,
    build_twin_deployment_plan,
    cmd_business,
    configure_business_flavor,
    get_business_status,
    select_local_model_posture,
)
from adk.shell.claude_export_ingest import (
    migrate_claude_workspace,
)


def test_local_model_ladder_picks_aithercore_by_hardware():
    # Low RAM (<8 GB) gracefully recommends Managed Cloud Twin
    low = select_local_model_posture(ram_gb=4, vram_gb=0)
    assert low["can_run_local"] is False
    assert low["recommended_hosting"] == "aitherium_managed_cloud"

    # Standard 16 GB laptop without dGPU -> AitherCore 3B CPU
    cpu = select_local_model_posture(ram_gb=16, vram_gb=0)
    assert cpu["can_run_local"] is True
    assert cpu["model"]["id"] == "aithercore-3b"

    # 12 GB laptop GPU (RTX 5070) -> AitherCore 14B Spine v2.1 + business-ops LoRA
    mid = select_local_model_posture(ram_gb=32, vram_gb=12, gpu_name="RTX 5070 Laptop")
    assert mid["model"]["id"] == "aithercore-14b-spine-v2.1"
    assert mid["lora_cartridge"] == "aithercore/business-ops"
    assert "$0/month" in mid["plain_english"]

    # 32 GB workstation GPU -> AitherZeal 35B
    ws = select_local_model_posture(ram_gb=64, vram_gb=32, gpu_name="RTX 5090")
    assert ws["model"]["id"] == "aitherzeal-35b"

    # 128 GB unified / rack -> AitherZeal Engineer-Mixed + Bonsai 2.5 27B pool
    rack = select_local_model_posture(ram_gb=128, vram_gb=120, gpu_name="DGX Spark")
    assert rack["model"]["id"] == "aither-awzeal-pool"


def test_configure_and_status_persist_atomically(tmp_path: Path):
    res = configure_business_flavor(
        aither_home=tmp_path,
        business_name="Acme Dental Group",
        privacy_mode="sovereign",
        hosting_platform="office_box_awnix",
        team_seats=12,
        enabled_departments=["executive-ops", "docs-proposals", "invoices-orders"],
    )
    assert res["ok"] is True
    assert res["flavor_id"] == FLAVOR_ID
    assert res["config"]["business_name"] == "Acme Dental Group"
    assert res["config"]["workspace_slug"] == "acme-dental-group"
    assert res["cloud_egress_bytes"] == 0
    assert (
        res["workspaces"]["openaw_org"]["aitherone_workspace"]
        == "https://www.openaw.org/one?project=acme-dental-group"
    )
    assert res["workspaces"]["aitherium"]["veil_business_copilot"].startswith(
        "https://app.aitherium.com/?app=awcopilot&flavor=business"
    )
    assert res["claude_savings"]["claude_monthly_usd"] == 360
    assert res["claude_savings"]["aither_monthly_usd"] == 149
    assert res["claude_savings"]["monthly_savings_usd"] == 211

    status = get_business_status(aither_home=tmp_path, ram_gb=32, vram_gb=12)
    assert status["config"]["business_name"] == "Acme Dental Group"
    assert status["workforce_twins"]["department_count"] == 3
    assert "plutus" in status["workforce_twins"]["agent_roster"]
    assert "smb-invoicing" in status["workforce_twins"]["required_packs"]


def test_twin_deployment_plan_for_all_platforms():
    for plat in HOSTING_PLATFORMS:
        plan = build_twin_deployment_plan(
            platform_id=plat,
            business_name="Northstar CPA",
            privacy_mode="sovereign" if plat != "aitherium_managed_cloud" else "managed",
            cloud_provider="hetzner",
            ram_gb=32,
            vram_gb=12,
        )
        assert plan["zero_anthropic"] is True
        assert plan["opencopilot_shield_enabled"] is True
        assert plan["platform"]["id"] == plat
        assert plan["workforce_twins"]["department_count"] == len(WORKFORCE_BUSINESS_DEPARTMENTS)
        assert len(plan["provisioning"]["steps"]) >= 3
        if plat == "self_hosted_cloud":
            compose = plan["provisioning"]["compose_yaml"]
            assert "zeroauthy:" in compose
            assert "OPENCOPILOT_SHIELD" in compose
            assert "northstar-cpa" in compose
        if plat == "aitherium_managed_cloud":
            assert "One-click full export" in plan["provisioning"]["exit_guarantee"]


def test_invalid_inputs_fail_closed():
    with pytest.raises(ValueError):
        build_twin_deployment_plan(platform_id="nonexistent_cloud")
    with pytest.raises(ValueError):
        build_twin_deployment_plan(privacy_mode="invalid_mode")


def test_claude_export_zip_and_desktop_mcp_migration_redacts_secrets(tmp_path: Path):
    # Build realistic claude.ai Export Data ZIP + claude_desktop_config.json + CLAUDE.md
    export_zip = tmp_path / "claude-export.zip"
    fake_ant_key = "sk-ant-" + "A1b2C3d4E5f6G7h8I9j0"
    fake_ssn = "123-45-6789"
    with zipfile.ZipFile(export_zip, "w") as zf:
        zf.writestr(
            "projects.json",
            json.dumps(
                [
                    {
                        "name": "Client Proposals",
                        "description": (
                            f"Draft SOWs with our pricing sheet. Never share {fake_ant_key}."
                        ),
                        "prompt_template": (
                            "Write concise executive proposals in warm, clear English."
                        ),
                        "docs": [
                            {
                                "filename": "rates.txt",
                                "content": f"Hourly rate: $175/hr. Owner SSN {fake_ssn}.",
                            }
                        ],
                    }
                ]
            ),
        )
        zf.writestr(
            "conversations.json",
            json.dumps(
                [
                    {
                        "name": "Q1 Marketing Plan",
                        "chat_messages": [
                            {"sender": "human", "text": "Draft our spring HVAC promo email."},
                            {
                                "sender": "assistant",
                                "text": "Here is your 3-part spring tune-up email sequence.",
                            },
                        ],
                    }
                ]
            ),
        )
        zf.writestr(
            "memories.json",
            json.dumps(
                [{"memory": "We are a family-owned clinic in Austin, TX. Always sign off warmly."}]
            ),
        )

    desktop_cfg = tmp_path / "claude_desktop_config.json"
    desktop_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "quickbooks-local": {
                        "command": "npx",
                        "args": ["-y", "@example/qb-mcp"],
                        "env": {
                            "QB_API_KEY": "super-secret-value-12345",
                            "QB_ENV": "production",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text(
        "# Company Rules\nAlways require owner approval before sending invoices.\n",
        encoding="utf-8",
    )

    aither_home = tmp_path / "aither_home"
    result = migrate_claude_workspace(
        export_zip=str(export_zip),
        desktop_config=str(desktop_cfg),
        claude_md=str(claude_md),
        business_name="Austin Family Clinic",
        aither_home=aither_home,
    )

    assert result["ok"] is True
    assert result["cloud_egress_bytes"] == 0
    assert result["projects_imported"] == 1
    assert result["conversations_imported"] == 1
    assert result["instructions_imported"] == 3  # project prompt_template + memory + CLAUDE.md
    assert result["mcp_connectors_imported"] == 1
    assert result["secrets_redacted"] >= 3  # anthropic key + ssn + QB_API_KEY env

    # Verify zero leaked secrets in written Company Brain markdown & MCP bridge JSON
    project_md = (
        aither_home
        / "company-brain"
        / "imported-from-claude"
        / "proposals_and_sops"
        / "project-client-proposals.md"
    ).read_text(encoding="utf-8")
    assert fake_ant_key not in project_md
    assert fake_ssn not in project_md
    assert "[REDACTED:anthropic_key]" in project_md
    assert "[REDACTED:ssn]" in project_md

    mcp_json = json.loads((aither_home / "imported-claude-mcp.json").read_text(encoding="utf-8"))
    qb_env = mcp_json["connectors"][0]["env"]
    assert qb_env["QB_API_KEY"].startswith("vault:aither-secrets/")
    assert "super-secret-value-12345" not in json.dumps(mcp_json)
    assert qb_env["QB_ENV"] == "production"

    # Verify AitherOne import index exists and records documents
    idx = json.loads(Path(result["aitherone_index_path"]).read_text(encoding="utf-8"))
    assert idx["business_name"] == "Austin Family Clinic"
    assert idx["cloud_egress_bytes"] == 0
    assert len(idx["documents"]) == 4


def test_cli_business_subcommands_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    add_business_parser(sub)

    args_init = parser.parse_args(
        [
            "business",
            "init",
            "--name",
            "Harbor Books",
            "--privacy",
            "sovereign",
            "--platform",
            "desktop_self_hosted",
            "--seats",
            "4",
            "--json",
        ]
    )
    assert cmd_business(args_init) == 0
    out_init = json.loads(capsys.readouterr().out)
    assert out_init["config"]["workspace_slug"] == "harbor-books"

    args_ws = parser.parse_args(["business", "workspaces", "--json"])
    assert cmd_business(args_ws) == 0
    out_ws = json.loads(capsys.readouterr().out)
    assert (
        out_ws["openaw_org"]["aitherone_workspace"]
        == "https://www.openaw.org/one?project=harbor-books"
    )
    assert out_ws["local_desk"]["business_home"] == "aither://business"

    args_twins = parser.parse_args(
        [
            "business",
            "twins",
            "--platform",
            "self_hosted_cloud",
            "--write-compose",
            str(tmp_path / "docker-compose.business.yml"),
            "--json",
        ]
    )
    assert cmd_business(args_twins) == 0
    out_twins = json.loads(capsys.readouterr().out)
    assert (tmp_path / "docker-compose.business.yml").is_file()
    assert out_twins["platform"]["id"] == "self_hosted_cloud"
