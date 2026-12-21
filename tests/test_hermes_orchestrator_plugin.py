"""Unit tests for the native awsh / Aither TUI AitherOS thin-orchestrator plugin & integrator."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import yaml

from adk.packs.awsh.integrate import ORCHESTRATOR_DISABLED_TOOLSETS, install_awsh_orchestrator

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "adk" / "packs" / "awsh" / "plugin"


def _load_plugin_module():
    spec = importlib.util.spec_from_file_location("aitheros_awsh_plugin", PLUGIN_DIR / "__init__.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeCtx:
    def __init__(self):
        self.tools: dict[str, dict] = {}

    def register_tool(self, *, name, toolset, schema, handler, description="", **_kw):
        self.tools[name] = {
            "toolset": toolset,
            "schema": schema,
            "handler": handler,
            "description": description,
        }


def test_plugin_manifest_and_registration():
    raw_manifest = (PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8")
    assert "hermes" not in raw_manifest.lower()
    manifest = yaml.safe_load(raw_manifest)
    assert manifest["name"] == "aitheros"
    assert manifest["version"] == "1.0.0"
    assert manifest["requires_aither"] == ">=0.23.6"

    mod = _load_plugin_module()
    ctx = _FakeCtx()
    mod.register(ctx)
    assert set(ctx.tools.keys()) == {
        "aither_fusion",
        "aither_router",
        "aither_awsh",
        "aither_gateway",
        "aither_ask",
    }
    for t in ctx.tools.values():
        assert t["toolset"] == "aitheros"
        assert callable(t["handler"])


def test_plugin_handlers_delegate_cleanly():
    mod = _load_plugin_module()
    ctx = _FakeCtx()
    mod.register(ctx)

    with patch.object(mod, "_http_json", return_value={"ok": True, "preset": "sovereign", "cost_usd": 0.0}) as m:
        out = json.loads(ctx.tools["aither_fusion"]["handler"]({"task": "fix bug"}))
        assert out["ok"] is True
        assert m.call_args[0][0] == "POST"
        assert "/v1/fusion/run" in m.call_args[0][1]
        assert m.call_args[1]["payload"]["preset"] == "sovereign"

    with patch.object(
        mod,
        "_mcp_rpc",
        return_value={"result": {"tools": [{"name": "genesis_deploy", "description": "Deploy Genesis"}, {"name": "other", "description": "x"}]}},
    ):
        out = json.loads(ctx.tools["aither_gateway"]["handler"]({"action": "find", "query": "genesis"}))
        assert out["ok"] is True
        assert [x["name"] for x in out["matches"]] == ["genesis_deploy"]

    with patch.object(mod, "_http_json", return_value={"choices": [{"message": {"content": "READY"}}], "model": "aitherzeal-35b"}):
        out = json.loads(ctx.tools["aither_ask"]["handler"]({"agent": "aither", "prompt": "ping"}))
        assert out["ok"] is True
        assert out["reply"] == "READY"


def test_integrate_dry_run_and_install(tmp_path: Path):
    dry = install_awsh_orchestrator(tui_home=tmp_path, dry_run=True)
    assert dry["ok"] is True
    assert dry["tui_home"] == str(tmp_path)
    assert not (tmp_path / "config.yaml").exists()
    assert not (tmp_path / "plugins" / "aitheros").exists()

    res = install_awsh_orchestrator(tui_home=tmp_path, orchestrator=True, dry_run=False)
    assert res["ok"] is True
    assert "awsh" in res["gateway_note"]
    assert "hermes" not in res["gateway_note"].lower()
    assert (tmp_path / "plugins" / "aitheros" / "plugin.yaml").is_file()
    assert (tmp_path / "plugins" / "aitheros" / "__init__.py").is_file()
    assert (tmp_path / "skins" / "aither.yaml").is_file()
    soul_text = (tmp_path / "SOUL.md").read_text(encoding="utf-8")
    assert soul_text.startswith("# Aither")
    assert "hermes" not in soul_text.lower()

    cfg = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["display"]["skin"] == "aither"
    assert cfg["model"]["provider"] == "google-ai-ultra"
    assert cfg["model"]["default"] == "gemini-4-neon"
    assert "aitherzeal-local" in cfg["providers"]
    assert "awrouter" in cfg["providers"]
    assert "aither-router" in cfg["providers"]
    assert cfg["providers"]["awrouter"]["base_url"] == cfg["providers"]["aither-router"]["base_url"]
    assert "aitheros" in cfg["plugins"]["enabled"]
    assert "google" in cfg["plugins"]["enabled"]
    assert "google" not in cfg["plugins"]["disabled"]
    assert cfg["tools"]["tool_search"]["enabled"] == "off"
    assert cfg["agent"]["disabled_toolsets"] == ORCHESTRATOR_DISABLED_TOOLSETS
    assert "skills" not in cfg["agent"]["disabled_toolsets"]
    assert cfg["skills"]["creation_nudge_interval"] == 0
    assert "platform_toolsets" not in cfg
    assert cfg["mcp_servers"] == {}


def test_tui_bootstrap_is_idempotent(tmp_path: Path):
    from adk.packs.awsh.tui import ensure_aither_tui_configured

    home = ensure_aither_tui_configured(tmp_path)
    assert home == tmp_path
    assert (tmp_path / "plugins" / "aitheros" / "plugin.yaml").is_file()
    assert (tmp_path / "skins" / "aither.yaml").is_file()


def test_legacy_hermes_pack_shims_delegate_to_awsh(tmp_path: Path):
    from adk.packs.hermes import integrate as legacy_integrate
    from adk.packs.hermes import tui as legacy_tui

    res = legacy_integrate.install_hermes_orchestrator(hermes_home=tmp_path, dry_run=False)
    assert res["ok"] is True
    assert (tmp_path / "plugins" / "aitheros" / "plugin.yaml").is_file()
    assert legacy_tui.ensure_aither_tui_configured(tmp_path) == tmp_path
    assert legacy_tui.find_awsh_binary is not None
