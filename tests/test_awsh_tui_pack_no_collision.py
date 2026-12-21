"""Regression tests for awdk's awsh pack migration & aither-tui collision fix."""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # type: ignore


AWDK_ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_does_not_declare_colliding_aither_tui_script() -> None:
    """awsh-tui owns `aither-tui`; awdk must never clobber it on install/upgrade."""
    data = tomllib.loads((AWDK_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = data.get("project", {}).get("scripts", {})
    assert "aither-tui" not in scripts, f"colliding aither-tui entry still registered: {scripts}"


def test_awsh_tui_delegator_prefers_uv_tool_and_never_runs_hermes_or_stale_clone(
    tmp_path: Path, monkeypatch
) -> None:
    from adk.packs.awsh import tui as awsh_tui
    from adk.packs.hermes import tui as legacy_tui

    # Isolate home & env so real host binaries are not probed
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("AWSH_BIN", "AITHER_TUI_BIN", "HERMES_BIN", "HERMES_HOME", "AITHER_TUI_HOME", "AWSH_HOME"):
        monkeypatch.delenv(var, raising=False)

    # Plant a stale ~/.local/share/awsh-tui clone & a fake hermes binary — BOTH must be ignored
    stale_bin = tmp_path / ".local" / "share" / "awsh-tui" / ".venv" / "bin" / "awsh"
    stale_bin.parent.mkdir(parents=True, exist_ok=True)
    stale_bin.write_text("#!/bin/sh\necho STALE\n", encoding="utf-8")

    hermes_bin = tmp_path / ".local" / "bin" / "hermes"
    hermes_bin.parent.mkdir(parents=True, exist_ok=True)
    hermes_bin.write_text("#!/bin/sh\necho HERMES\n", encoding="utf-8")

    monkeypatch.setattr(awsh_tui.shutil, "which", lambda _name: None)
    assert awsh_tui.find_awsh_binary() is None
    assert legacy_tui.find_awsh_binary() is None

    # Even if AWSH_BIN explicitly points at the retired ~/.local/share/awsh-tui clone, reject it
    monkeypatch.setenv("AWSH_BIN", str(stale_bin))
    assert awsh_tui.find_awsh_binary() is None
    monkeypatch.delenv("AWSH_BIN", raising=False)

    # Installing uv tool awsh-tui makes find_awsh_binary() resolve cleanly
    uv_awsh = tmp_path / ".local" / "share" / "uv" / "tools" / "awsh-tui" / "bin" / "awsh"
    uv_awsh.parent.mkdir(parents=True, exist_ok=True)
    uv_awsh.write_text("#!/bin/sh\necho UV_AWSH\n", encoding="utf-8")

    assert awsh_tui.find_awsh_binary() == str(uv_awsh)
    assert legacy_tui.find_awsh_binary() == str(uv_awsh)

    # main() delegates to uv_awsh without touching ~/.hermes
    seen: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(awsh_tui.os, "execv", lambda exe, argv: seen.append((exe, argv)))
    monkeypatch.setattr(awsh_tui.subprocess, "call", lambda argv: seen.append((argv[0], argv)) or 0)
    rc = awsh_tui.main(["--version"])
    assert rc == 0 or seen
    assert seen == [(str(uv_awsh), [str(uv_awsh), "--version"])]
    assert (tmp_path / ".aither" / "tui" / "plugins" / "aitheros" / "plugin.yaml").is_file()
    assert not (tmp_path / ".hermes").exists()


def test_awsh_tui_missing_binary_reports_uv_install_hint_without_hermes(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from adk.packs.awsh import tui as awsh_tui

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("AWSH_BIN", "AITHER_TUI_BIN", "AITHER_TUI_HOME", "AWSH_HOME", "HERMES_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(awsh_tui.shutil, "which", lambda _name: None)

    rc = awsh_tui.main(["--version"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "uv tool install awsh-tui" in err
    assert "hermes" not in err.lower()


def test_harness_registry_aither_tui_excludes_stale_local_share_clone() -> None:
    from adk.harnesses import registry

    spec = registry.get("aither-tui")
    assert spec is not None
    for path in spec.fallback_paths:
        assert ".local/share/awsh-tui" not in path.replace("\\", "/")
    assert any("uv/tools/awsh-tui" in p.replace("\\", "/") for p in spec.fallback_paths)


def test_awdk_acp_manifest_uses_native_framework() -> None:
    manifest = yaml.safe_load((AWDK_ROOT / "adk" / "toolpacks" / "acp" / "agents" / "awdk.yaml").read_text(encoding="utf-8"))
    assert manifest["id"] == "awdk"
    assert manifest["framework"] == "native"


def test_grokbot_integrate_prefers_aither_tui_home_over_legacy_hermes_home(tmp_path: Path) -> None:
    from adk.commands.grokbot_integrate import detect_grokbot_environment

    tui_home = tmp_path / "custom-tui"
    tui_home.mkdir()
    (tui_home / "config.yaml").write_text("model:\n  default: aitherzeal-35b\n", encoding="utf-8")

    legacy_home = tmp_path / "legacy-hermes"
    legacy_home.mkdir()
    (legacy_home / "config.yaml").write_text("model:\n  default: old\n", encoding="utf-8")

    info = detect_grokbot_environment(
        env={"AITHER_TUI_HOME": str(tui_home), "HERMES_HOME": str(legacy_home)},
        home=tmp_path,
    )
    assert Path(info["config_path"]) == tui_home / "config.yaml"
