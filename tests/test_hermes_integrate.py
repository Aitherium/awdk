"""Tests for ``adk integrate hermes`` (Hermes Agent 1.0 <-> AitherOS)."""

from __future__ import annotations

import yaml

from adk.commands.hermes_integrate import (
    DEFAULT_LOCAL_MCP_URL,
    DEFAULT_LOCAL_MODEL,
    DEFAULT_LOCAL_ROUTER_URL,
    build_hermes_config,
    integrate_hermes,
)


def test_build_hermes_config_enforces_mapping_and_exclusive_mcp():
    cfg = build_hermes_config(
        {"soul": {"name": "hermes"}},
        mode="local",
        configure_model=True,
        base_url="http://127.0.0.1:8150/v1",
        model_name="aitherzeal-35b",
        mcp_transport="stdio",
        mcp_url="",
        api_key="",
        python_bin="/usr/bin/python3.11",
    )
    assert isinstance(cfg["model"], dict)
    assert cfg["model"]["provider"] == "custom"
    assert cfg["model"]["default"] == "aitherzeal-35b"
    assert cfg["model"]["api_key"] == "local"
    assert cfg["soul"]["name"] == "hermes"
    aither_mcp = cfg["mcp_servers"]["aitheros"]
    assert aither_mcp["command"] == "/usr/bin/python3.11"
    assert aither_mcp["args"] == [
        "-m",
        "adk.mcp_routed_bridge",
        "--gateway",
        DEFAULT_LOCAL_MCP_URL,
        "--routed",
    ]
    assert "url" not in aither_mcp


def test_build_hermes_config_http_mcp_has_no_command():
    cfg = build_hermes_config(
        {},
        mode="cloud",
        configure_model=True,
        base_url="http://127.0.0.1:8150/v1",
        model_name="aitherzeal-35b",
        mcp_transport="http",
        mcp_url="https://mcp.aitherium.com/mcp",
        api_key="aither_test_secret_1234",
    )
    aither_mcp = cfg["mcp_servers"]["aitheros"]
    assert aither_mcp["url"] == "https://mcp.aitherium.com/mcp"
    assert aither_mcp["headers"]["Authorization"] == "Bearer aither_test_secret_1234"
    assert "command" not in aither_mcp and "args" not in aither_mcp


def test_integrate_hermes_writes_config_backup_and_syncs_skills(tmp_path):
    hermes_dir = tmp_path / ".hermes"
    hermes_dir.mkdir()
    existing = {"soul": {"persona": "sharp"}, "models": ["legacy-list-ignored"]}
    (hermes_dir / "config.yaml").write_text(yaml.safe_dump(existing), encoding="utf-8")

    # Pre-existing Hermes-generated skill should be preserved when force=False
    existing_skill = hermes_dir / "skills" / "custom-skill"
    existing_skill.mkdir(parents=True)
    (existing_skill / "SKILL.md").write_text("hermes-original", encoding="utf-8")

    skills_src = tmp_path / "awskills"
    for name in ("custom-skill", "aither-router", "prove-it-live"):
        d = skills_src / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")

    res = integrate_hermes(
        hermes_dir=hermes_dir,
        mode="local",
        skills_src=str(skills_src),
        probe_fn=lambda url: "8150" in url,
    )
    assert res.ok
    assert res.model_configured
    assert res.model_base_url == DEFAULT_LOCAL_ROUTER_URL
    assert res.model_default == DEFAULT_LOCAL_MODEL
    assert res.mcp_transport == "stdio"
    assert res.skills_installed == 2
    assert res.skills_skipped == 1
    assert res.backup_path and (tmp_path / ".hermes" / res.backup_path.split("/")[-1]).exists()
    assert any("models:" in w for w in res.warnings)

    written = yaml.safe_load((hermes_dir / "config.yaml").read_text(encoding="utf-8"))
    assert written["soul"]["persona"] == "sharp"
    assert written["model"]["default"] == "aitherzeal-35b"
    assert "aitheros" in written["mcp_servers"]
    assert written["mcp_servers"]["aitheros"]["args"] == [
        "-m",
        "adk.mcp_routed_bridge",
        "--gateway",
        DEFAULT_LOCAL_MCP_URL,
        "--routed",
    ]
    assert (existing_skill / "SKILL.md").read_text(encoding="utf-8") == "hermes-original"
    assert (hermes_dir / "skills" / "aither-router" / "SKILL.md").exists()


def test_integrate_hermes_dry_run_touches_nothing(tmp_path):
    hermes_dir = tmp_path / ".hermes"
    res = integrate_hermes(
        hermes_dir=hermes_dir,
        mode="local",
        sync_skills=False,
        dry_run=True,
        probe_fn=lambda _: False,
    )
    assert res.ok
    assert res.dry_run
    assert not hermes_dir.exists()


def test_detect_local_inference_prefers_aitherzeal_or_aitherbits(monkeypatch):
    from adk.commands import hermes_integrate as hi

    monkeypatch.setattr(
        hi,
        "_probe_models_ids",
        lambda url: ["aitherbits-4b-v2"] if ":8126/" in url else None,
    )
    label, base_url, model = hi.detect_local_inference()
    assert ":8126" in base_url
    assert model == "aitherbits-4b-v2"

    monkeypatch.setattr(
        hi,
        "_probe_models_ids",
        lambda url: ["other-model", "aitherzeal-35b", "aitherbits-4b-v2"] if ":8126/" in url else None,
    )
    _, _, model2 = hi.detect_local_inference()
    assert model2 == "aitherzeal-35b"
