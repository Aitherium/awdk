"""Regression tests for CLI `-V`/`--version` (M-03) and Cross-Repo Pack Contracts (AWSH-08 / OAW-05)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

import adk
from adk import addons, cli, pack_index

AWDK_ROOT = Path(__file__).resolve().parent.parent


# ── M-03: -V / --version ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "argv",
    [
        ["adk", "--version"],
        ["awdk", "--version"],
        ["adk", "-V"],
        ["awdk", "-V"],
    ],
)
def test_m03_cli_main_version_flags(argv, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"awdk {adk.__version__}"


@pytest.mark.parametrize("flag", ["-V", "--version"])
def test_m03_get_parser_version_flags(flag, capsys):
    parser = cli.get_parser()
    with pytest.raises(SystemExit) as exc:
        parser.parse_args([flag])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"awdk {adk.__version__}"


def test_m03_help_mentions_short_and_long_version():
    help_text = cli.get_parser().format_help()
    assert "-V, --version" in help_text


# ── AWSH-08 / OAW-05: Canonical Pack Slugs & Install-Before-Enable ───────────


def test_pack_index_canonical_aliases_are_symmetric():
    assert pack_index.canonical_pack_id("opencopilot.dev") == "opencopilot-dev"
    assert pack_index.canonical_pack_id("opencopilot_dev") == "opencopilot-dev"
    assert pack_index.canonical_pack_id("opencopilot-dev") == "opencopilot-dev"
    assert pack_index.canonical_pack_id("deep_research") == "deep-research"

    for variant in ("opencopilot-dev", "opencopilot.dev", "opencopilot_dev"):
        cands = pack_index.pack_id_candidates(variant)
        assert cands[0] == "opencopilot-dev"
        assert set(cands) >= {"opencopilot-dev", "opencopilot.dev", "opencopilot_dev"}


def test_real_bundled_toolpacks_resolve_opencopilot_dev_aliases(tmp_path: Path):
    # Empty home & awpack_dir -> proves standalone `pip install awdk` resolves all 3 forms
    empty_home = tmp_path / "home"
    empty_awpack = tmp_path / "awpack"
    empty_repo_packs = tmp_path / "packs"
    empty_home.mkdir()
    empty_awpack.mkdir()
    empty_repo_packs.mkdir()

    for query in ("opencopilot-dev", "opencopilot.dev", "opencopilot_dev"):
        hit = pack_index.resolve_pack(
            query,
            catalog_entries=[],
            home=empty_home,
            awpack_dir=empty_awpack,
            repo_packs_dir=empty_repo_packs,
            toolpacks_dir=AWDK_ROOT / "adk" / "toolpacks",
            bundled_packs_dir=AWDK_ROOT / "adk" / "packs",
        )
        assert hit is not None, f"Failed to resolve real bundled toolpack via {query!r}"
        assert hit.id == "opencopilot-dev"
        assert hit.installed is True


def test_packs_catalog_contains_canonical_mode_and_opencopilot_packs():
    catalog = json.loads((AWDK_ROOT / "adk" / "data" / "packs_catalog.json").read_text(encoding="utf-8"))
    by_id = {p["id"]: p for p in catalog["packs"]}
    for required in (
        "aither-core",
        "opencopilot-dev",
        "mode-business-desk",
        "mode-engineering-team",
        "mode-iris-eusyra-studio",
    ):
        assert required in by_id, f"{required} missing from adk/data/packs_catalog.json"
    assert "opencopilot.dev" in by_id["opencopilot-dev"].get("aliases", [])
    assert "opencopilot-dev" in by_id["mode-engineering-team"].get("needs", [])


def test_cmd_pack_enable_and_disable_accepts_dotted_alias(tmp_path: Path, monkeypatch, capsys):
    saved_store: dict = {"required_packs": []}

    monkeypatch.setattr(cli, "load_saved_config", lambda: dict(saved_store))
    monkeypatch.setattr(cli, "save_saved_config", lambda patch: saved_store.update(patch))
    monkeypatch.setattr(cli, "_reload_aw_hub_toolpacks", lambda: False)
    monkeypatch.setattr(cli, "_sync_pack_schedules", lambda *a, **kw: 0)

    rc_enable = cli._cmd_pack_enable("opencopilot.dev", enable=True)
    assert rc_enable == 0
    assert "opencopilot-dev" in saved_store["required_packs"]
    assert "opencopilot-dev" in capsys.readouterr().out

    rc_disable = cli._cmd_pack_enable("opencopilot.dev", enable=False)
    assert rc_disable == 0
    assert saved_store["required_packs"] == []
    assert "disabled" in capsys.readouterr().out


def test_cmd_pack_enable_uninstalled_mode_pack_prints_install_guidance(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_PACKS_DIR", raising=False)
    monkeypatch.delenv("AITHER_AWPACK_DIR", raising=False)
    monkeypatch.delenv("AITHER_REPO_PACKS_DIR", raising=False)
    monkeypatch.setattr(pack_index, "_find_checkout_roots", lambda: [])
    monkeypatch.setattr(cli, "load_saved_config", lambda: {"required_packs": []})
    monkeypatch.setattr(cli, "save_saved_config", lambda cfg: None)
    monkeypatch.setattr(cli, "_local_pack_manifests", lambda: {})
    monkeypatch.setattr(
        cli,
        "_addons_install",
        lambda ref, allow_community=False: addons.Result(
            ok=False,
            kind="awpack",
            id=ref,
            detail=f"'{ref}' is not in awpack, library, awnode-ext",
        ),
    )
    with mock.patch("adk.addon_lock.lookup", return_value=None):
        rc = cli._cmd_pack_enable("mode-business-desk", enable=True)

    assert rc == 1
    out = capsys.readouterr().out
    assert "must be installed before enabling" in out
    assert "adk pack install mode-business-desk" in out
    assert "https://github.com/Aitherium/awpack" in out
    assert "Required member packs:" in out


def test_addons_resolve_matches_aliases(monkeypatch):
    fake_addon = addons.Addon(kind="awpack", id="opencopilot-dev", trust="official", source="awpack")
    monkeypatch.setattr(addons, "_source", lambda k: ([fake_addon] if k == "awpack" else [], ""))
    hit, down = addons.resolve("opencopilot.dev")
    assert hit is not None
    assert hit.id == "opencopilot-dev"
    assert down == {}


# ── T5-C1-01: adk pack remove / install path traversal & symlink refusal ─────


def test_t5_c1_01_pack_remove_rejects_traversal_abs_path_and_symlink(tmp_path: Path, monkeypatch):
    import os
    import subprocess
    import sys

    home = tmp_path / "home"
    packs_dir = home / ".aitheros" / "packs"
    packs_dir.mkdir(parents=True)

    victim_abs = tmp_path / "victim_abs"
    victim_abs.mkdir()
    (victim_abs / "keep.txt").write_text("do-not-delete-abs\n", encoding="utf-8")

    victim_rel = tmp_path / "victim_rel"
    victim_rel.mkdir()
    (victim_rel / "keep.txt").write_text("do-not-delete-rel\n", encoding="utf-8")

    victim_sym = tmp_path / "victim_sym"
    victim_sym.mkdir()
    (victim_sym / "keep.txt").write_text("do-not-delete-sym\n", encoding="utf-8")
    (packs_dir / "evil").symlink_to(victim_sym, target_is_directory=True)

    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(AWDK_ROOT),
        "HOME": str(home),
        "AITHER_NO_TELEMETRY": "1",
        "AITHER_GENESIS_URL": "http://127.0.0.1:1",
    }

    for bad_target in (str(victim_abs), "../../../victim_rel", "..", ".", "evil"):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "adk.cli", "pack", "remove", bad_target],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0, f"pack remove {bad_target!r} unexpectedly exited 0: {proc.stdout} {proc.stderr}"

    assert (victim_abs / "keep.txt").read_text(encoding="utf-8") == "do-not-delete-abs\n"
    assert (victim_rel / "keep.txt").read_text(encoding="utf-8") == "do-not-delete-rel\n"
    assert (victim_sym / "keep.txt").read_text(encoding="utf-8") == "do-not-delete-sym\n"
    assert (packs_dir / "evil").is_symlink()

    # Also verify direct library_only=True install/remove paths refuse traversal & symlinks
    monkeypatch.setenv("HOME", str(home))
    import types

    assert cli._cmd_pack(types.SimpleNamespace(pack_command="remove", pack_id=str(victim_abs), library_only=True)) != 0
    assert cli._cmd_pack(types.SimpleNamespace(pack_command="remove", pack_id="../../../victim_rel", library_only=True)) != 0
    assert cli._cmd_pack(types.SimpleNamespace(pack_command="remove", pack_id="evil", library_only=True)) != 0
    assert cli._cmd_pack(types.SimpleNamespace(pack_command="install", pack_id="../../../victim_rel", library_only=True)) != 0
    assert cli._cmd_pack(types.SimpleNamespace(pack_command="install", pack_id="evil", library_only=True)) != 0
    assert (victim_abs / "keep.txt").is_file()
    assert (victim_rel / "keep.txt").is_file()
    assert (victim_sym / "keep.txt").is_file()

