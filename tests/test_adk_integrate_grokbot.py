"""Tests for ``adk integrate grokbot`` (GrokBot <-> AitherOS Power Pack setup)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from adk.commands import grokbot_integrate as gi


def test_resolve_provider_avoids_unconfigured_google_ultra():
    prov, model, url = gi.resolve_provider(
        env={},
        signed_in=True,
        existing_model_cfg={"provider": "google-ai-ultra", "default": "gemini-4-neon"},
    )
    assert prov == "aitherium"
    assert model == "aither-router"
    assert url == gi.DEFAULT_AITHER_ROUTER_URL


def test_resolve_provider_prefers_xai_env_key():
    prov, model, url = gi.resolve_provider(
        env={"XAI_API_KEY": "xai-test-key"},
        signed_in=False,
    )
    assert prov == "xai"
    assert model == "grok-4"
    assert url == "https://api.x.ai/v1"


def test_resolve_provider_honors_explicit_override():
    prov, model, url = gi.resolve_provider(
        explicit_provider="google-ai-ultra",
        explicit_model="gemini-4-neon",
        env={"XAI_API_KEY": "xai-test-key"},
    )
    assert prov == "google-ai-ultra"
    assert model == "gemini-4-neon"
    assert url == ""


def test_integrate_grokbot_clears_disabled_toolsets_and_scaffolds(tmp_path: Path, monkeypatch):
    home = tmp_path / "box"
    cfg_path = home / ".aither" / "tui" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    # Reproduce the exact Wraith failure mode: orchestrator stripped terminal/file + unconfigured google-ai-ultra
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "agent": {"disabled_toolsets": ["terminal", "file", "web"]},
                "model": {"provider": "google-ai-ultra", "default": "gemini-4-neon"},
            }
        ),
        encoding="utf-8",
    )

    # Seed signed-in Aitherium identity + paid GrokBot Pro license
    (home / ".aither" / "auth.json").write_text(
        json.dumps(
            {
                "active_profile": "api.aitherium.com",
                "profiles": {
                    "api.aitherium.com": {
                        "access_token": "tok_test_1234567890",
                        "user": {"email": "buyer@example.com"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (home / ".aither" / "license.json").write_text(
        json.dumps({"packs": ["grokbot-power-pack", "deep-research", "openaw"]}),
        encoding="utf-8",
    )

    ws_dir = tmp_path / "workspace" / "aither-grokbot"
    monkeypatch.setattr(gi, "ensure_local_daemons", lambda dry_run=False: (True, []))

    res = gi.integrate_grokbot(
        home=home,
        config_path=cfg_path,
        workspace_dir=ws_dir,
        env={"XDG_CURRENT_DESKTOP": "XFCE"},
        start_daemons=True,
        install_autostart=True,
        scaffold_workspace=True,
    )

    assert res.ok is True
    assert res.toolsets_enabled is True
    assert res.signed_in is True
    assert res.account_email == "buyer@example.com"
    assert res.license_tier == "pro"
    assert "grokbot-power-pack" in res.entitled_packs
    assert res.provider == "aitherium"
    assert res.daemon_up is True
    assert len(res.autostart_files) == 2

    # Verify config.yaml cleared disabled_toolsets and wired MCP
    saved = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert saved["agent"]["disabled_toolsets"] == []
    assert saved["model"]["provider"] == "aitherium"
    assert saved["mcp_servers"]["aitheros"]["url"] == gi.DEFAULT_MCP_URL
    assert "Authorization" in saved["mcp_servers"]["aitheros"]["headers"]
    assert "aitheros" in saved["plugins"]["enabled"]

    # Verify Xfce autostart desktop entries
    daemon_desktop = home / ".config" / "autostart" / "aither-awsh-daemon.desktop"
    gateway_desktop = home / ".config" / "autostart" / "aither-awsh-gateway.desktop"
    assert daemon_desktop.is_file()
    assert gateway_desktop.is_file()
    assert "harness ensure" in daemon_desktop.read_text(encoding="utf-8")

    # Verify workspace scaffold
    assert (ws_dir / "x-research").is_dir()
    assert (ws_dir / "drafts").is_dir()
    assert (ws_dir / "weekly").is_dir()
    assert (ws_dir / "GOAL.md").is_file()
    assert (ws_dir / "skills" / "grokbot-aitheros-handoff" / "SKILL.md").is_file()


def test_integrate_grokbot_dry_run_writes_nothing(tmp_path: Path):
    home = tmp_path / "box"
    cfg_path = home / ".aither" / "tui" / "config.yaml"
    ws_dir = tmp_path / "workspace" / "aither-grokbot"

    res = gi.integrate_grokbot(
        home=home,
        config_path=cfg_path,
        workspace_dir=ws_dir,
        env={"XDG_CURRENT_DESKTOP": "XFCE"},
        start_daemons=False,
        install_autostart=True,
        scaffold_workspace=True,
        dry_run=True,
    )

    assert res.ok is True
    assert res.dry_run is True
    assert not cfg_path.exists()
    assert not ws_dir.exists()
    assert not (home / ".config" / "autostart").exists()


def test_cmd_integrate_grokbot_json_output(tmp_path: Path, monkeypatch, capsys):
    home = tmp_path / "box"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(gi, "ensure_local_daemons", lambda dry_run=False: (True, []))

    args = SimpleNamespace(
        hermes_dir=str(home / ".aither" / "tui"),
        workspace=str(tmp_path / "ws"),
        provider="deepseek",
        model="deepseek-chat",
        base_url=None,
        mcp_url=None,
        api_key=None,
        no_daemons=False,
        no_autostart=False,
        no_skills=False,
        dry_run=True,
        json_output=True,
    )
    rc = gi.cmd_integrate_grokbot(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["provider"] == "deepseek"
    assert payload["model"] == "deepseek-chat"
