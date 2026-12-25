"""Unit tests for Task Engineering CLI surfaces:
- Unified Pack Index (aither.pack/v2 across all 4 namespaces + legacy catalog)
- Turnkey Self-Deployable Secure MCP (`adk mcp deploy --dry-run --json`)
- Unified BYOK Vault & Sync (`adk byok status|set|sync`, 0600 perms, zero raw secret output)
- OpenCopilot Dev Env Pack `byok-starter` zero-GPU preset support
"""

from __future__ import annotations

import io
import json
import os
import stat
from pathlib import Path

from adk import byok, cli, mcp_deploy, pack_index
from adk.toolpacks.opencopilot_dev import tools as opencopilot_tools

# ── 1. Unified Pack Index (aither.pack/v2) ───────────────────────────────────


def _write_pack(root: Path, dirname: str, filename: str, content: str) -> Path:
    d = root / dirname
    d.mkdir(parents=True, exist_ok=True)
    (d / filename).write_text(content, encoding="utf-8")
    return d


def test_unified_pack_index_merges_four_namespaces_with_deterministic_precedence(tmp_path: Path):
    home = tmp_path / "home"
    local_packs = home / ".aither" / "packs"
    awpack_dir = tmp_path / "awpack" / "packs"
    repo_packs = tmp_path / "packs"
    toolpacks_dir = tmp_path / "toolpacks"
    bundled_dir = tmp_path / "bundled"

    # Local override wins over awpack on the same ID (`openaw`)
    _write_pack(
        local_packs,
        "openaw",
        "pack.yaml",
        "id: openaw\nversion: 0.9.9\nsummary: local override\ntools:\n  - openaw_me\n",
    )
    _write_pack(
        awpack_dir,
        "openaw",
        "pack.yaml",
        "id: openaw\nversion: 0.3.1\nsummary: shelf copy\ntools:\n  - openaw_me\n  - openaw_post\n",
    )
    # First-party awpack shelf entries
    _write_pack(
        awpack_dir,
        "opencopilot-dev",
        "pack.yaml",
        (
            "id: opencopilot-dev\nversion: 0.2.0\n"
            "summary: OpenCopilot Dev\ntools:\n  - opencopilot_doctor\n"
        ),
    )
    _write_pack(
        awpack_dir,
        "iris-studio",
        "pack.yaml",
        "id: iris-studio\nversion: 0.1.0\nsummary: Iris Studio\ntools:\n  - studio_art_gen\n",
    )
    _write_pack(
        awpack_dir,
        "secure-mcp",
        "pack.yaml",
        "id: secure-mcp\nversion: 0.1.0\nsummary: Secure MCP\ntools:\n  - secure_mcp_plan\n",
    )
    _write_pack(
        awpack_dir,
        "aither-brain-mcp",
        "pack.yaml",
        "id: aither-brain-mcp\nversion: 0.1.0\nsummary: Local Brain\ntools:\n  - brain_search\n",
    )
    _write_pack(
        awpack_dir,
        "mode-business-desk",
        "pack.yaml",
        (
            "id: mode-business-desk\nversion: 0.1.0\nkind: bundle\n"
            "needs:\n  - openaw\n  - smb-ops-desk\n"
        ),
    )
    _write_pack(
        awpack_dir,
        "mode-iris-eusyra-studio",
        "pack.yaml",
        "id: mode-iris-eusyra-studio\nversion: 0.1.0\nkind: bundle\nneeds:\n  - iris-studio\n",
    )
    _write_pack(
        awpack_dir,
        "mode-engineering-team",
        "pack.yaml",
        "id: mode-engineering-team\nversion: 0.1.0\nkind: bundle\nneeds:\n  - opencopilot-dev\n",
    )
    _write_pack(
        awpack_dir,
        "smb-ops-desk",
        "pack.yaml",
        "id: smb-ops-desk\nversion: 0.1.0\ntier: business\ntools:\n  - smb_ops_morning_brief\n",
    )

    # Repo packs/ (uses name: + dict tools format)
    _write_pack(
        repo_packs,
        "aitherium-workspace",
        "pack.yaml",
        (
            "name: aitherium-workspace\nversion: 0.1.0\n"
            "description: Workspace pack\ntools:\n  - name: aitherium_workspace_list\n"
        ),
    )
    _write_pack(
        repo_packs,
        "iris.creator-studio",
        ".toolpack.yaml",
        (
            "id: iris.creator-studio\nname: Iris Creator Studio\n"
            "version: 0.2.0\nmcp_tools:\n  - iris_create\n"
        ),
    )

    # Built-in adk/toolpacks/ (dotted alias merges with opencopilot-dev cleanly)
    _write_pack(
        toolpacks_dir,
        "opencopilot_dev",
        ".toolpack.yaml",
        "id: opencopilot.dev\nname: OpenCopilot Dev Env Pack\nversion: 0.1.0\n",
    )
    _write_pack(
        toolpacks_dir,
        "graphrag",
        ".toolpack.yaml",
        "id: graphrag\nname: GraphRAG\nversion: 0.1.0\n",
    )
    _write_pack(
        bundled_dir,
        "aither",
        "brain_pack.yaml",
        "name: aither\nversion: 1.0.0\n",
    )

    legacy_catalog = [
        {
            "id": "business-bundle",
            "name": "Business Bundle",
            "type": "agent",
            "tier": "developer",
            "version": "1.0.0",
        },
        {
            "id": "codegraph",
            "name": "CodeGraph",
            "type": "tool",
            "tier": "free",
            "version": "1.0.0",
        },
    ]

    entries = pack_index.discover_unified_packs(
        catalog_entries=legacy_catalog,
        home=home,
        awpack_dir=awpack_dir,
        repo_packs_dir=repo_packs,
        toolpacks_dir=toolpacks_dir,
        bundled_packs_dir=bundled_dir,
    )
    by_id = {e.id: e for e in entries}

    # All required surfaces present cleanly
    for expected in (
        "openaw",
        "opencopilot-dev",
        "iris-studio",
        "iris.creator-studio",
        "secure-mcp",
        "aither-brain-mcp",
        "mode-business-desk",
        "mode-iris-eusyra-studio",
        "mode-engineering-team",
        "smb-ops-desk",
        "aitherium-workspace",
        "graphrag",
        "business-bundle",
        "codegraph",
    ):
        assert expected in by_id, f"missing {expected} in unified index"

    # Precedence: local beats awpack on `openaw`, while unioning tool lists
    assert by_id["openaw"].namespace == "local"
    assert by_id["openaw"].version == "0.9.9"
    assert by_id["openaw"].installed is True
    assert set(by_id["openaw"].tools) == {"openaw_me", "openaw_post"}
    assert by_id["openaw"].namespaces == ["local", "awpack"]

    # Alias resolution: `opencopilot.dev` resolves to `opencopilot-dev`
    hit = pack_index.resolve_pack(
        "opencopilot.dev",
        catalog_entries=legacy_catalog,
        home=home,
        awpack_dir=awpack_dir,
        repo_packs_dir=repo_packs,
        toolpacks_dir=toolpacks_dir,
        bundled_packs_dir=bundled_dir,
    )
    assert hit is not None
    assert hit.id == "opencopilot-dev"
    assert hit.to_v2_dict()["apiVersion"] == "aither.pack/v2"
    assert by_id["aitherium-workspace"].tools == ["aitherium_workspace_list"]


def test_pack_list_and_show_cli_parsers():
    parser = cli.get_parser()
    list_args = parser.parse_args(["pack", "list", "--json", "--namespace", "awpack"])
    assert (
        list_args.command,
        list_args.pack_command,
        list_args.json_output,
        list_args.namespace,
    ) == ("pack", "list", True, "awpack")
    show_args = parser.parse_args(["pack", "show", "opencopilot-dev", "--json"])
    assert (
        show_args.command,
        show_args.pack_command,
        show_args.pack_id,
        show_args.json_output,
    ) == ("pack", "show", "opencopilot-dev", True)


# ── 2. Turnkey Self-Deployable Secure MCP (`adk mcp deploy`) ─────────────────


def test_mcp_deploy_dry_run_json_composes_primitives_without_secrets(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    data_dir = tmp_path / "docs"
    data_dir.mkdir()
    secret_val = "fixture-anthropic-secret-value-9876543210"
    byok.set_byok_key("anthropic", secret_val, home=home)

    # Clear unrelated env keys so egress list is deterministic
    for meta in byok.BYOK_PROVIDERS.values():
        for env_name in meta["envs"]:
            monkeypatch.delenv(env_name, raising=False)
    monkeypatch.delenv("AITHER_MCP_KEY", raising=False)
    monkeypatch.delenv("AITHER_API_KEY", raising=False)

    plan = mcp_deploy.build_mcp_deploy_plan(
        data_dir=data_dir,
        packs=["opencopilot.dev"],
        expose="a30.services",
        port=8185,
        name="My Team Desk",
        state_dir=tmp_path / "deploy-out",
        dry_run=True,
        home=home,
    )

    assert plan["ok"] is True
    assert plan["dry_run"] is True
    assert plan["port"] == 8185
    assert plan["expose"] == "a30.services"
    assert plan["endpoint_url"] == "https://my-team-desk.a30.services/mcp"
    # Dry-run writes NOTHING to disk
    assert plan["written_files"] == []
    assert not (tmp_path / "deploy-out").exists()

    # Fail-closed awwall egress allowlist includes OIDC, a30.services, and configured BYOK host only
    assert plan["awwall"]["fail_closed"] is True
    assert plan["awwall"]["default_action"] == "deny"
    assert "idp.aitherium.com" in plan["awwall"]["allow_hosts"]
    assert "bridge.a30.services" in plan["awwall"]["allow_hosts"]
    assert "api.anthropic.com" in plan["awwall"]["allow_hosts"]
    assert "api.openai.com" not in plan["awwall"]["allow_hosts"]

    # Tunnel + seal + data mount + RFC 8628 OIDC check
    assert plan["awtunnel"]["command"][0] == "awtunnel"
    assert "8185" in plan["awtunnel"]["command"]
    assert plan["awseal"]["sign_command"][:2] == ["awseal", "sign"]
    assert plan["auth"]["fail_closed_unauthenticated_status"] == 401
    assert plan["data_mount"]["enabled"] is True
    assert plan["data_mount"]["exists"] is True
    assert plan["data_mount"]["read_only"] is True

    # Client configs generated for Claude Code, Cursor, ChatGPT, and Antigravity
    for client_key in ("claude_code", "cursor", "chatgpt", "antigravity"):
        assert client_key in plan["client_configs"]
    assert "my-team-desk" in plan["mcp_json"]["mcpServers"]

    # ZERO raw secrets anywhere in JSON output
    rendered = mcp_deploy.format_deploy_plan(plan, as_json=True)
    assert secret_val not in rendered
    parsed = json.loads(rendered)
    assert parsed["schema"] == "aither.mcp.deploy/v1"


def test_mcp_deploy_cli_parser_and_handler(tmp_path: Path, capsys, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    parser = cli.get_parser()
    args = parser.parse_args([
        "mcp",
        "deploy",
        "--data",
        str(tmp_path),
        "--packs",
        "opencopilot.dev",
        "--expose",
        "a30.link",
        "--port",
        "8190",
        "--dry-run",
        "--json",
    ])
    assert args.command == "mcp"
    assert args.mcp_command == "deploy"
    rc = mcp_deploy.cmd_mcp_deploy(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["expose"] == "a30.link"
    assert payload["port"] == 8190
    assert payload["endpoint_url"].endswith(".a30.link/mcp")


# ── 3. Unified BYOK Vault & Sync (`adk byok status|set|sync`) ────────────────


def test_byok_set_status_sync_enforces_0600_and_never_leaks_raw_secrets(
    tmp_path: Path, monkeypatch, capsys
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    monkeypatch.delenv("AITHER_HOME", raising=False)
    monkeypatch.delenv("AITHER_DATA_DIR", raising=False)
    for meta in byok.BYOK_PROVIDERS.values():
        for env_name in meta["envs"]:
            monkeypatch.delenv(env_name, raising=False)

    # Set key via --from-file
    key_file = tmp_path / "secret.txt"
    raw_anthropic = "fixture-token-anthropic-secret-4242"
    key_file.write_text(f"ANTHROPIC_API_KEY={raw_anthropic}\n", encoding="utf-8")

    parser = cli.get_parser()
    set_args = parser.parse_args(
        ["byok", "set", "anthropic", "--from-file", str(key_file), "--json"]
    )
    rc = byok.cmd_byok(set_args)
    assert rc == 0
    set_out = capsys.readouterr().out
    assert raw_anthropic not in set_out
    set_data = json.loads(set_out)
    assert set_data["provider"] == "anthropic"
    assert set_data["hint"] == "****4242"
    assert set_data["permissions_ok"] is True

    # Set key via --stdin (using alias `google` -> `gemini`)
    raw_gemini = "fixture-token-gemini-secret-7788"
    monkeypatch.setattr("sys.stdin", io.StringIO(raw_gemini + "\n"))
    rc = byok.cmd_byok(parser.parse_args(["byok", "set", "google", "--stdin", "--json"]))
    assert rc == 0
    stdin_out = capsys.readouterr().out
    assert raw_gemini not in stdin_out
    assert json.loads(stdin_out)["provider"] == "gemini"

    # Verify strict 0600 POSIX permissions on provider_keys.json
    vault = home / ".aither" / "provider_keys.json"
    assert vault.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(vault.stat().st_mode) == 0o600

    # Status reports masked hints ONLY + byok-starter ready
    rc = byok.cmd_byok(parser.parse_args(["byok", "status", "--json"]))
    assert rc == 0
    status_out = capsys.readouterr().out
    assert raw_anthropic not in status_out
    assert raw_gemini not in status_out
    status_data = json.loads(status_out)
    assert status_data["configured_count"] == 2
    assert status_data["vault"]["permissions_ok"] is True
    assert status_data["byok_starter"]["ready"] is True
    assert status_data["byok_starter"]["require_local_gpu"] is False

    # Sync bridges to ~/.aither/shell.yaml and byok_sync_state.json WITHOUT raw keys
    rc = byok.cmd_byok(parser.parse_args(["byok", "sync", "--preset", "byok-starter", "--json"]))
    assert rc == 0
    sync_out = capsys.readouterr().out
    assert raw_anthropic not in sync_out
    assert raw_gemini not in sync_out
    sync_data = json.loads(sync_out)
    assert sync_data["awsh"]["fusion_preset"] == "byok-starter"
    assert set(sync_data["awsh"]["byok_providers"]) == {"anthropic", "gemini"}

    shell_yaml = (home / ".aither" / "shell.yaml").read_text(encoding="utf-8")
    sync_state = (home / ".aither" / "byok_sync_state.json").read_text(encoding="utf-8")
    for text in (shell_yaml, sync_state):
        assert raw_anthropic not in text
        assert raw_gemini not in text
    assert "byok-starter" in shell_yaml
    if os.name == "posix":
        assert stat.S_IMODE((home / ".aither" / "byok_sync_state.json").stat().st_mode) == 0o600


def test_byok_sync_preserves_existing_sovereign_preset(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    (home / ".aither").mkdir(parents=True)
    (home / ".aither" / "shell.yaml").write_text("fusion_preset: sovereign\n", encoding="utf-8")
    byok.set_byok_key("openai", "fixture-token-openai-secret-9999", home=home)

    res = byok.sync_byok(home=home)
    assert res["awsh"]["fusion_preset"] == "sovereign"


# ── 4. OpenCopilot Dev Env Pack `byok-starter` preset ────────────────────────


def test_opencopilot_dev_supports_byok_starter_preset():
    assert "byok-starter" in opencopilot_tools._VALID_FUSION_PRESETS
    cfg = opencopilot_tools.opencopilot_dev_configure(client="awsh", preset="byok-starter")
    assert 'AITHER_FUSION_PRESET="byok-starter"' in cfg
    assert 'AITHER_REQUIRE_LOCAL_GPU="0"' in cfg
    assert "adk byok status" in cfg

    plan = json.loads(opencopilot_tools.opencopilot_dev_bootstrap_plan(preset="byok-starter"))
    assert plan["preset"] == "byok-starter"
    assert plan["require_local_gpu"] is False
    assert any("adk byok status" in step for step in plan["steps"])
