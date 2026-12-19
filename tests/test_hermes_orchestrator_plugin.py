"""Unit tests for the native Hermes v1.0 AitherOS thin-orchestrator plugin & integrator."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import yaml

from adk.packs.hermes.integrate import ORCHESTRATOR_DISABLED_TOOLSETS, install_hermes_orchestrator

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "adk" / "packs" / "hermes" / "plugin"


def _load_plugin_module():
    spec = importlib.util.spec_from_file_location("aitheros_hermes_plugin", PLUGIN_DIR / "__init__.py")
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
    manifest = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    assert manifest["name"] == "aitheros"
    assert manifest["version"] == "1.0.0"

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
    dry = install_hermes_orchestrator(hermes_home=tmp_path, dry_run=True)
    assert dry["ok"] is True
    assert not (tmp_path / "config.yaml").exists()
    assert not (tmp_path / "plugins" / "aitheros").exists()

    res = install_hermes_orchestrator(hermes_home=tmp_path, orchestrator=True, dry_run=False)
    assert res["ok"] is True
    assert (tmp_path / "plugins" / "aitheros" / "plugin.yaml").is_file()
    assert (tmp_path / "plugins" / "aitheros" / "__init__.py").is_file()
    assert (tmp_path / "skins" / "aither.yaml").is_file()
    assert (tmp_path / "SOUL.md").is_file()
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
    assert cfg["display"]["skin"] == "aither"
    assert "skills" not in cfg["agent"]["disabled_toolsets"]
    assert cfg["skills"]["creation_nudge_interval"] == 0
    assert "platform_toolsets" not in cfg
    assert cfg["mcp_servers"] == {}


def test_tui_bootstrap_is_idempotent(tmp_path: Path):
    from adk.packs.hermes.tui import ensure_aither_tui_configured

    home = ensure_aither_tui_configured(tmp_path)
    assert home == tmp_path
    assert (tmp_path / "plugins" / "aitheros" / "plugin.yaml").is_file()
    assert (tmp_path / "skins" / "aither.yaml").is_file()
