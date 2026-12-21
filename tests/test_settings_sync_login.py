"""Tests for M1 Feature #2: SettingsSyncClient (config.json + tui/config.yaml),
resolve_portal_url, AITHER_*_URL overrides, and mocked RFC 8628 login sync.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml


def _isolated_aither(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    aither_dir = home / ".aither"
    aither_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AITHER_HOME", str(aither_dir))
    monkeypatch.setenv("AWNIX_AWSH_ROOT", str(tmp_path / "no_awnix"))
    monkeypatch.delenv("AWNIX_AGENT_PORT", raising=False)
    monkeypatch.delenv("AITHER_TUI_HOME", raising=False)
    monkeypatch.delenv("HERMES_HOME", raising=False)

    from adk import config as cfg_mod
    from adk import credentials as cred_mod
    from adk import daemon_endpoint as de_mod
    from adk.sync import settings as settings_mod

    monkeypatch.setattr(cred_mod, "AUTH_FILE", aither_dir / "auth.json")
    monkeypatch.setattr(cred_mod, "BEARER_FILE", aither_dir / "session-bearer")
    monkeypatch.setattr(de_mod, "ENDPOINT_FILE", aither_dir / "daemon.json")
    monkeypatch.setattr(de_mod, "_is_listening", lambda _h, _p: False)
    # conftest._isolate_env stubs load_saved_config() -> {} for default paths; restore
    # reading from the test-isolated tmp HOME so settings sync & cli see real merges.
    import tests.conftest as _conf

    monkeypatch.setattr(cfg_mod, "load_saved_config", _conf._real_load_saved_config)
    monkeypatch.setattr(settings_mod, "load_saved_config", _conf._real_load_saved_config)
    return home, aither_dir, cfg_mod, cred_mod, settings_mod


def test_resolve_portal_url_maps_aitherium_hosts_and_preserves_localhost(monkeypatch):
    from adk.sync.settings import resolve_portal_url

    monkeypatch.delenv("AITHER_PORTAL_URL", raising=False)
    monkeypatch.delenv("AITHER_ELYSIUM_URL", raising=False)

    assert resolve_portal_url("https://idp.aitherium.com") == "https://api.aitherium.com"
    assert resolve_portal_url("https://mcp.aitherium.com") == "https://api.aitherium.com"
    assert resolve_portal_url("https://api.aitherium.com") == "https://api.aitherium.com"
    assert resolve_portal_url("http://127.0.0.1:18115") == "http://127.0.0.1:18115"
    assert resolve_portal_url("https://sovereign.corp.internal:8443") == "https://sovereign.corp.internal:8443"

    monkeypatch.setenv("AITHER_PORTAL_URL", "http://127.0.0.1:13000/")
    assert resolve_portal_url("https://idp.aitherium.com") == "http://127.0.0.1:13000"


def test_pull_and_apply_updates_config_and_tui_config_safely(tmp_path, monkeypatch):
    home, aither_dir, cfg_mod, _cred_mod, settings_mod = _isolated_aither(tmp_path, monkeypatch)

    # Pre-seed an existing local loopback model in tui/config.yaml — must NOT be clobbered.
    tui_path = aither_dir / "tui" / "config.yaml"
    tui_path.parent.mkdir(parents=True, exist_ok=True)
    tui_path.write_text(
        yaml.safe_dump({
            "model": {"provider": "llamacpp", "base_url": "http://127.0.0.1:8080/v1", "default": "bonsai"},
        }),
        encoding="utf-8",
    )

    payload = {
        "preferences": {
            "adk": {
                "llm": {"provider": "aitherium", "model": "aither-orchestrator"},
                "packs": ["opencopilot.dev"],
                "config": {"theme": "dark"},
                "mcp_servers": [{"id": "m1", "name": "test", "url": "https://mcp.aitherium.com/mcp"}],
            },
            "awsh": {
                "api_key": "MUST_BE_STRIPPED",
                "token": "MUST_BE_STRIPPED",
                "model": {"provider": "openai", "base_url": "https://api.openai.com/v1"},
                "skills": {"index_mode": "lazy"},
                "display": {"compact": True},
            },
        }
    }

    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=payload))
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_async_client(transport=transport, **{k: v for k, v in kw.items() if k != "transport"}),
    )

    client = settings_mod.SettingsSyncClient(portal_url="http://127.0.0.1:13000", auth_token="tok_sync_1")
    res = asyncio.run(client.pull_and_apply())
    assert res["applied"] is True
    assert "llm" in res["sections"]
    assert "packs" in res["sections"]
    assert "awsh" in res["sections"]

    saved = cfg_mod.load_saved_config()
    assert saved["llm_provider"] == "aitherium"
    assert saved["default_backend"] == "aitherium"
    assert saved["inference_model"] == "aither-orchestrator"
    assert saved["default_model"] == "aither-orchestrator"
    assert saved["required_packs"] == ["opencopilot.dev"]

    tui_doc = yaml.safe_load(tui_path.read_text(encoding="utf-8"))
    assert "api_key" not in tui_doc and "token" not in tui_doc
    assert tui_doc["display"] == {"compact": True}
    assert tui_doc["skills"]["index_mode"] == "lazy"
    # Local loopback model must remain intact:
    assert tui_doc["model"]["base_url"] == "http://127.0.0.1:8080/v1"


def test_pull_and_apply_fails_soft_on_http_error(tmp_path, monkeypatch):
    _home, _aither_dir, _cfg_mod, _cred_mod, settings_mod = _isolated_aither(tmp_path, monkeypatch)
    transport = httpx.MockTransport(lambda _req: httpx.Response(502, text="bad gateway"))
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_async_client(transport=transport, **{k: v for k, v in kw.items() if k != "transport"}),
    )
    client = settings_mod.SettingsSyncClient(portal_url="http://127.0.0.1:13000", auth_token="tok_502")
    res = asyncio.run(client.pull_and_apply())
    assert res["applied"] is False


def test_complete_device_login_and_cmd_login_persist_contract_and_sync(tmp_path, monkeypatch):
    home, aither_dir, cfg_mod, cred_mod, settings_mod = _isolated_aither(tmp_path, monkeypatch)
    from adk import cli as cli_mod

    monkeypatch.setenv("AITHER_API_URL", "http://127.0.0.1:18200")
    monkeypatch.setenv("AITHER_MCP_URL", "http://127.0.0.1:18200/mcp")
    monkeypatch.setenv("AITHER_IDENTITY_URL", "http://127.0.0.1:18115")
    monkeypatch.setenv("AITHER_PORTAL_URL", "http://127.0.0.1:13000")

    prefs_payload = {
        "preferences": {
            "adk": {"llm": {"provider": "aitherium", "model": "aither-orchestrator"}},
            "awsh": {"display": {"compact": True}},
        }
    }
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=prefs_payload))
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_async_client(transport=transport, **{k: v for k, v in kw.items() if k != "transport"}),
    )

    from adk.sync import secrets as sec_mod

    monkeypatch.setattr(sec_mod.SecretsSync, "sync", AsyncMock(return_value=["OPENAI_API_KEY"]))
    monkeypatch.setattr(cli_mod, "_save_account_license", lambda _r: "free")

    login_result = {
        "access_token": "tok_dev_clean_1",
        "token_type": "bearer",
        "expires_at": "2030-01-01T00:00:00",
        "scopes": ["whoami", "chat", "packs:read"],
        "account_tier": "normal_user",
        "account_tier_label": "Normal User",
        "workspace_id": "ws_default123",
        "workspace_slug": "default",
        "user": {
            "id": "u_1",
            "username": "alice",
            "display_name": "Alice",
            "email": "alice@example.com",
            "tenant_id": "tnt_alice",
            "tenant_slug": "alice",
            "workspace_id": "ws_default123",
            "workspace_slug": "default",
        },
    }

    username = cli_mod.complete_device_login("http://127.0.0.1:18115", login_result, sync=True)
    assert username == "alice"

    auth_store = json.loads((aither_dir / "auth.json").read_text(encoding="utf-8"))
    prof = auth_store["profiles"][auth_store["active_profile"]]
    assert prof["access_token"] == "tok_dev_clean_1"
    assert prof["api_url"] == "http://127.0.0.1:18200"
    assert prof["base_url"] == "http://127.0.0.1:18200"
    assert prof["mcp_url"] == "http://127.0.0.1:18200/mcp"
    assert prof["identity_url"] == "http://127.0.0.1:18115"
    assert prof["gateway_inference_url"] == "http://127.0.0.1:18200/v1"
    assert prof["tenant_id"] == "tnt_alice"
    assert prof["tenant_slug"] == "alice"
    assert prof["workspace_id"] == "ws_default123"
    assert prof["workspace_slug"] == "default"
    assert prof["username"] == "alice"
    assert prof["email"] == "alice@example.com"

    cfg = cfg_mod.load_saved_config()
    assert cfg["api_key"] == "tok_dev_clean_1"
    assert cfg["tenant_id"] == "tnt_alice"
    assert cfg["workspace_id"] == "ws_default123"
    assert cfg["default_backend"] == "aitherium"
    assert cfg["inference_model"] == "aither-orchestrator"

    shell_yaml = (aither_dir / "shell.yaml").read_text(encoding="utf-8")
    assert "api_url: http://127.0.0.1:18200" in shell_yaml
    assert "identity_url: http://127.0.0.1:18115" in shell_yaml

    tui_doc = yaml.safe_load((aither_dir / "tui" / "config.yaml").read_text(encoding="utf-8"))
    assert tui_doc["skills"]["index_mode"] == "lazy"
    assert tui_doc["display"] == {"compact": True}

    # Verify cmd_login fails soft when settings server returns error
    err_transport = httpx.MockTransport(lambda _req: httpx.Response(503, text="offline"))
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_async_client(transport=err_transport, **{k: v for k, v in kw.items() if k != "transport"}),
    )
    monkeypatch.setattr(cli_mod, "_device_flow_login", lambda *a, **kw: login_result)
    args = argparse.Namespace(
        portal_url="http://127.0.0.1:18115",
        api_key=None,
        email=None,
        password=None,
        github=False,
        tenant="",
        workspace="",
        scope=None,
        no_sync=False,
    )
    rc = cli_mod.cmd_login(args)
    assert rc == 0


def test_offline_system_layer_never_leaks_cloud_urls_into_tui_config_during_sync(tmp_path, monkeypatch):
    _home, aither_dir, _cfg_mod, _cred_mod, settings_mod = _isolated_aither(tmp_path, monkeypatch)
    from adk import cli as cli_mod

    awsh_root = tmp_path / "awsh_offline_root"
    etc_shell = awsh_root / "etc" / "awsh" / "shell.yaml"
    etc_shell.parent.mkdir(parents=True, exist_ok=True)
    etc_shell.write_text("offline: true\n", encoding="utf-8")
    monkeypatch.setenv("AWNIX_AWSH_ROOT", str(awsh_root))

    prefs_payload = {
        "preferences": {
            "awsh": {
                "display": {"compact": True},
                "model": {
                    "provider": "openai",
                    "base_url": "https://mcp.aitherium.com/v1",
                    "default": "aither-orchestrator",
                },
                "plugins": {
                    "aitheros": {
                        "enabled": True,
                        "gateway_url": "https://mcp.aitherium.com",
                        "mcp_url": "https://mcp.aitherium.com/mcp",
                    }
                },
            }
        }
    }
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=prefs_payload))
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_async_client(transport=transport, **{k: v for k, v in kw.items() if k != "transport"}),
    )

    from adk.sync import secrets as sec_mod

    monkeypatch.setattr(sec_mod.SecretsSync, "sync", AsyncMock(return_value=[]))

    eps = {
        "api_url": "http://127.0.0.1:18200",
        "mcp_url": "http://127.0.0.1:18200/mcp",
        "identity_url": "http://127.0.0.1:18115",
    }
    _sec_cnt, sync_res = cli_mod._sync_after_login("http://127.0.0.1:18115", "tok_off_1", eps, sync=True)
    assert sync_res["applied"] is True

    tui_path = aither_dir / "tui" / "config.yaml"
    tui_raw = tui_path.read_text(encoding="utf-8")
    assert "mcp.aitherium.com" not in tui_raw
    tui_doc = yaml.safe_load(tui_raw)
    assert tui_doc["display"] == {"compact": True}
    assert "aitheros" not in (tui_doc.get("plugins") or {})

    # Direct SettingsSyncClient.pull_and_apply() without explicit offline=True also auto-detects offline: true.
    tui_path.unlink()
    client = settings_mod.SettingsSyncClient(portal_url="http://127.0.0.1:13000", auth_token="tok_off_2")
    res2 = asyncio.run(client.pull_and_apply())
    assert res2["applied"] is True
    tui_raw2 = tui_path.read_text(encoding="utf-8")
    assert "mcp.aitherium.com" not in tui_raw2


def test_pull_and_apply_preserves_custom_non_loopback_model_and_sovereign_endpoints(tmp_path, monkeypatch):
    _home, aither_dir, _cfg_mod, _cred_mod, settings_mod = _isolated_aither(tmp_path, monkeypatch)

    tui_path = aither_dir / "tui" / "config.yaml"
    tui_path.parent.mkdir(parents=True, exist_ok=True)

    payload = {
        "preferences": {
            "awsh": {
                "model": {
                    "provider": "openai",
                    "base_url": "https://mcp.aitherium.com/v1",
                    "default": "aither-orchestrator",
                },
                "display": {"compact": True},
            }
        }
    }
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=payload))
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_async_client(transport=transport, **{k: v for k, v in kw.items() if k != "transport"}),
    )

    # 1) Pre-existing model without base_url (e.g. ollama + qwen2.5:14b) must NOT be clobbered.
    tui_path.write_text(
        yaml.safe_dump({"model": {"provider": "ollama", "default": "qwen2.5:14b"}}),
        encoding="utf-8",
    )
    sovereign_eps = {
        "api_url": "https://sovereign.corp.internal:8443",
        "mcp_url": "https://sovereign.corp.internal:8443/mcp",
    }
    client = settings_mod.SettingsSyncClient(
        portal_url="https://sovereign.corp.internal:8443",
        auth_token="tok_sov_1",
        endpoints=sovereign_eps,
    )
    res = asyncio.run(client.pull_and_apply())
    assert res["applied"] is True
    tui_doc = yaml.safe_load(tui_path.read_text(encoding="utf-8"))
    assert tui_doc["model"] == {"provider": "ollama", "default": "qwen2.5:14b"}
    assert tui_doc["display"] == {"compact": True}
    assert tui_doc["plugins"]["aitheros"]["gateway_url"] == "https://sovereign.corp.internal:8443"
    assert tui_doc["plugins"]["aitheros"]["mcp_url"] == "https://sovereign.corp.internal:8443/mcp"

    # 2) Pre-existing custom LAN endpoint model must also be preserved.
    tui_path.write_text(
        yaml.safe_dump({
            "model": {"provider": "llamacpp", "base_url": "http://192.168.1.50:8080/v1", "default": "bonsai"},
        }),
        encoding="utf-8",
    )
    res_lan = asyncio.run(client.pull_and_apply())
    assert res_lan["applied"] is True
    tui_lan = yaml.safe_load(tui_path.read_text(encoding="utf-8"))
    assert tui_lan["model"] == {
        "provider": "llamacpp",
        "base_url": "http://192.168.1.50:8080/v1",
        "default": "bonsai",
    }

    # 3) Empty model dict {} IS seeded from preferences.awsh.
    tui_path.write_text(yaml.safe_dump({"model": {}}), encoding="utf-8")
    res_empty = asyncio.run(client.pull_and_apply())
    assert res_empty["applied"] is True
    tui_empty = yaml.safe_load(tui_path.read_text(encoding="utf-8"))
    assert tui_empty["model"]["provider"] == "openai"
    assert tui_empty["model"]["default"] == "aither-orchestrator"
