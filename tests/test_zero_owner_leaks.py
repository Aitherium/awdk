"""Zero hardcoded owner infrastructure & private-repo leak tests (PROJECT.md §5).

Covers:
  - H-01: doctor.check_dgx() and setup_cli._scan_existing_infra() never auto-scan
          spark.local or 192.168.0.33 without explicit env vars
  - H-02: antigravity_hooks, awrouter/aither-router MCP servers, and opencopilot_dev
          never probe 100.64.0.1 or 100.64.0.31 by default
  - M-06: node_provision defaults support_user to "" (never "wzns"); CLI help clean
  - H-08: setup_cli and shell setup plugins reference public Aitherium/AitherZero,
          never AitherOS-Fresh or github.com/aitheros/AitherOS-Fresh
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
from pathlib import Path
from unittest import mock

AWDK_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_PATTERNS = [
    r"\b192\.168\.0\.33\b",
    r"\b192\.168\.1\.112\b",
    r"\b192\.168\.1\.121\b",
    r"\b100\.64\.0\.(?:1|2|5|8|31)\b",
    r"\bspark\.local\b",
    r"\bwzns\b",
    r"\bgarg0\b",
    r"AitherOS-Fresh",
    r"D:\\aitheros-ui",
    r"D:\\AitherOS-Data",
    r"github\.com/aitheros/AitherOS-Fresh",
    r"qwen3\.6-27b on DGX",
    r"AitherOS/dev/tools/aither_secret\.py",
]

COMBINED_RE = re.compile("|".join(FORBIDDEN_PATTERNS))

QUICK_LITERALS = (
    "192.168.0.33",
    "192.168.1.112",
    "192.168.1.121",
    "100.64.0.",
    "spark.local",
    "wzns",
    "garg0",
    "AitherOS-Fresh",
    "D:\\aitheros-ui",
    "D:\\AitherOS-Data",
    "aitheros/AitherOS-Fresh",
    "qwen3.6-27b on DGX",
    "aither_secret.py",
)

# Known intentional exclusions (defensive safety denylist, regex scrubber, GPU bandwidth DB)
EXCLUDED_FILES = {
    "adk/model_forge_cli.py",
    "adk/ods/gpu-database.json",
    "scripts/sync_claude_mod.py",
}


def _load_module(name: str, rel_path: str):
    path = AWDK_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_static_zero_owner_leaks_across_active_runtime_and_plugins():
    targets: list[Path] = []
    targets.extend((AWDK_ROOT / "adk").rglob("*.py"))
    targets.extend((AWDK_ROOT / "plugins").rglob("mcp_server.py"))
    targets.extend((AWDK_ROOT / "plugins").rglob("SKILL.md"))
    targets.extend((AWDK_ROOT / "scripts").glob("*"))
    targets.extend((AWDK_ROOT / "adk" / "connect" / "templates").glob("*"))
    targets.append(AWDK_ROOT / "adk-daemon-start.cmd")
    targets.append(AWDK_ROOT / "docs" / "DESK.md")
    targets.append(AWDK_ROOT / "adk" / "webui" / "packs" / "mesh-console" / "index.html")

    offenders: list[str] = []
    for p in targets:
        if not p.is_file():
            continue
        rel = p.relative_to(AWDK_ROOT).as_posix()
        if rel in EXCLUDED_FILES:
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        if not any(lit in text for lit in QUICK_LITERALS):
            continue
        for m in COMBINED_RE.finditer(text):
            line_no = text.count("\n", 0, m.start()) + 1
            offenders.append(f"{rel}:{line_no}: {m.group(0)!r}")
    assert offenders == [], "Forbidden owner infrastructure leaks found:\n" + "\n".join(offenders)


def test_h01_doctor_check_dgx_does_not_probe_when_unconfigured(monkeypatch):
    from adk import doctor

    monkeypatch.delenv("AITHER_DGX_URL", raising=False)
    monkeypatch.delenv("AITHER_DGX_HOSTS", raising=False)

    calls: list[str] = []

    def fail_if_called(req, *a, **kw):
        calls.append(getattr(req, "full_url", str(req)))
        raise AssertionError(f"Unexpected network probe: {calls[-1]}")

    with mock.patch("urllib.request.urlopen", side_effect=fail_if_called):
        ok, models = doctor.check_dgx()

    assert ok is False
    assert models == []
    assert calls == []


def test_h01_setup_cli_scan_does_not_probe_owner_hosts(monkeypatch):
    from adk import setup_cli

    monkeypatch.delenv("AITHER_DGX_URL", raising=False)
    monkeypatch.delenv("AITHER_DGX_HOSTS", raising=False)

    probed_urls: list[str] = []

    def fake_urlopen(req, *a, **kw):
        probed_urls.append(getattr(req, "full_url", str(req)))
        raise OSError("refused")

    with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
        setup_cli._scan_existing_infra()

    for url in probed_urls:
        assert "192.168.0.33" not in url
        assert "spark.local" not in url


def test_h02_antigravity_hooks_does_not_probe_100_64_0_31(monkeypatch):
    from adk.harnesses import antigravity_hooks as hooks

    monkeypatch.delenv("AITHER_HARNESS_URL", raising=False)
    monkeypatch.delenv("AWSH_DAEMON_URL", raising=False)
    monkeypatch.delenv("AITHER_HARNESS_FALLBACK_URL", raising=False)
    monkeypatch.setattr(hooks, "_DAEMON_URL_CACHE", None)
    monkeypatch.setattr(hooks, "_wsl_host_gateway", lambda: "")

    probed: list[str] = []

    def fake_reachable(url: str) -> bool:
        probed.append(url)
        return False

    monkeypatch.setattr(hooks, "_tcp_reachable", fake_reachable)
    base = hooks.daemon_base_url()
    assert base == "http://127.0.0.1:8362"
    assert not any("100.64.0.31" in u for u in probed)


def test_h02_opencopilot_dev_status_skips_unconfigured_apex(monkeypatch):
    from adk.toolpacks.opencopilot_dev import tools as oc_tools

    monkeypatch.delenv("AITHER_APEX_URL", raising=False)
    probed: list[str] = []

    def fake_probe(url: str, **kw):
        probed.append(url)
        return {"ok": False, "status": 0}

    monkeypatch.setattr(oc_tools, "_probe", fake_probe)
    monkeypatch.setattr(oc_tools, "_probe_local_cpu_port", lambda p, timeout=0.5: {"port": p, "ok": False})
    data = json.loads(oc_tools.opencopilot_dev_status())
    assert data["aitherapex_284b"]["configured"] is False
    assert not any("100.64.0.1" in u for u in probed)


def test_h02_router_plugins_have_no_owner_targets_by_default(monkeypatch):
    monkeypatch.delenv("AWROUTER_DOCTOR_TARGETS", raising=False)
    monkeypatch.delenv("AITHER_AWZEAL35_DGX_URL", raising=False)
    monkeypatch.delenv("AITHER_APEX_URL", raising=False)

    for idx, rel in enumerate(
        (
            "plugins/antigravity/awrouter/mcp_server.py",
            "plugins/antigravity/aither-router/mcp_server.py",
        )
    ):
        mod = _load_module(f"router_plugin_test_{idx}", rel)
        for tgt in [*mod.DOCTOR_TARGETS, *mod._doctor_targets()]:
            assert "100.64.0.1" not in tgt["url"]
            assert "RTX 5090" not in tgt["label"]
            assert "DGX Spark" not in tgt["label"]


def test_m06_node_provision_support_user_defaults_empty():
    import argparse
    from adk import node_provision

    parser = argparse.ArgumentParser()
    node_provision.add_arguments(parser)
    prov_args = parser.parse_args(["provision", "--role", "customer", "--user", "alice"])
    ver_args = parser.parse_args(["verify", "--user", "alice"])
    assert prov_args.support_user == ""
    assert ver_args.support_user == ""


def test_h08_setup_missing_repo_points_to_public_aitherzero(monkeypatch, capsys):
    from adk import setup_cli
    from adk.shell.plugins.builtins import setup as shell_setup

    monkeypatch.setattr(setup_cli, "find_aitherzero", lambda: None)
    rc = setup_cli.deploy_stack("core")
    assert rc == 1
    out = capsys.readouterr().out
    assert "https://github.com/Aitherium/AitherZero" in out
    assert "AitherOS-Fresh" not in out

    monkeypatch.setattr(shell_setup, "_find_repo_root", lambda: None)
    plugin = shell_setup.SetupPlugin()
    msg = asyncio.run(plugin._setup_aitherium([], {}))
    assert "https://github.com/Aitherium/AitherZero" in msg
    assert "AitherOS-Fresh" not in msg
    assert "github.com/aitheros/" not in msg
