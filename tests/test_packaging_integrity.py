"""Regression tests for packaging, installer, registry, and doc integrity.

Covers:
  - C-01: aitherium.com/install.sh must pipe to `bash`, never POSIX `sh`
  - C-03: no 404 releases/latest/download/ URLs; sh -n passes; /dev/tty stdin guard
  - C-04: no unpublished 404 PyPI packages (awengine, awharness, awpatch) in pyproject.toml
  - C-11: packaging/brew/awdk.rb includes every non-win32 hard dependency with real SHA-256
  - H-06: packaging/brew/awsh.rb updated to canonical awsh 4.6.7 (MIT);
          obsolete conda/awsh & winget v1.16-1.17 manifests retired cleanly
  - H-10: Dockerfile OCI labels (version, source, BUSL-1.1) + sync_versions.sync_dockerfile()
  - M-02: docs/PERSONA.md exists and all local docs/*.md links in README.md resolve
  - M-04: packaging/npm private: true, PEP 668-safe postinstall.js & bin/aither.js, no self-recursion
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
try:
    import tomllib
except ImportError:
    import tomli as tomllib  # type: ignore[no-redef]
from pathlib import Path

import pytest

AWDK_ROOT = Path(__file__).resolve().parent.parent


def _load_sync_versions():
    path = AWDK_ROOT / "packaging" / "sync_versions.py"
    spec = importlib.util.spec_from_file_location("sync_versions_test_mod", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _norm_pkg_name(req: str) -> str:
    base = req.split(";", 1)[0].strip()
    name = re.split(r"[<>=!~;\[\s]", base, maxsplit=1)[0].strip()
    return name.lower().replace("_", "-")


# ── C-01 ─────────────────────────────────────────────────────────────────────


def test_c01_no_aitherium_install_sh_piped_to_posix_sh():
    pat = re.compile(r"aitherium\.com/install\.sh\s*\|\s*sh\b")
    scan_paths: list[Path] = [
        AWDK_ROOT / "README.md",
        AWDK_ROOT / "llms.txt",
        AWDK_ROOT / "docs" / "index.html",
        AWDK_ROOT / "packaging" / "github-release.yml",
        AWDK_ROOT / "adk" / "data" / "family.json",
    ]
    for folder in (AWDK_ROOT / "adk", AWDK_ROOT / "packaging"):
        for p in folder.rglob("*"):
            if p.is_file() and p.suffix in (".py", ".md", ".yml", ".yaml", ".json", ".sh"):
                scan_paths.append(p)

    offenders: list[str] = []
    seen: set[Path] = set()
    for p in scan_paths:
        if p in seen or not p.is_file():
            continue
        seen.add(p)
        text = p.read_text(encoding="utf-8", errors="ignore")
        if pat.search(text):
            offenders.append(str(p.relative_to(AWDK_ROOT)))
    assert offenders == [], f"Found aitherium.com/install.sh | sh in: {offenders}"


def test_c01_catalog_person_installer_pipes_to_bash(monkeypatch):
    from adk import catalog_person

    monkeypatch.setenv("AITHER_CATALOGUE_OS", "linux")
    argv = catalog_person._argv(["installer", "awsh"])
    assert argv is not None
    joined = " ".join(argv)
    assert "| bash -s" in joined
    assert "| sh -s" not in joined


# ── C-03 ─────────────────────────────────────────────────────────────────────


def test_c03_no_broken_releases_latest_download_urls():
    bad_url = "github.com/Aitherium/awdk/releases/latest/download/"
    offenders: list[str] = []
    for folder in (AWDK_ROOT / "install", AWDK_ROOT / "docs"):
        for p in folder.rglob("*"):
            if p.is_file() and p.suffix in (".sh", ".ps1", ".md", ".html"):
                if bad_url in p.read_text(encoding="utf-8", errors="ignore"):
                    offenders.append(str(p.relative_to(AWDK_ROOT)))
    if bad_url in (AWDK_ROOT / "README.md").read_text(encoding="utf-8"):
        offenders.append("README.md")
    assert offenders == [], f"Found broken releases/latest/download/ URLs in: {offenders}"


@pytest.mark.skipif(not shutil.which("sh"), reason="sh not on PATH")
def test_c03_install_scripts_pass_sh_n_and_guard_dev_tty():
    for rel in (
        "install.sh",
        "packaging/install.sh",
        "install/install.sh",
        "install/aitherium-team.sh",
    ):
        res = subprocess.run(["sh", "-n", str(AWDK_ROOT / rel)], capture_output=True, text=True)
        assert res.returncode == 0, f"sh -n failed for {rel}: {res.stderr}"

    install_sh = (AWDK_ROOT / "install" / "install.sh").read_text(encoding="utf-8")
    assert "/dev/tty" in install_sh
    assert "[ -t 0 ]" in install_sh
    assert "( : </dev/tty )" in install_sh

    team_sh = (AWDK_ROOT / "install" / "aitherium-team.sh").read_text(encoding="utf-8")
    assert "/dev/tty" in team_sh
    assert "( : </dev/tty )" in team_sh


# ── C-04 ─────────────────────────────────────────────────────────────────────


def test_c04_pyproject_excludes_unpublished_404_pypi_packages():
    pyproject = tomllib.loads((AWDK_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]

    all_declared: dict[str, set[str]] = {
        "dependencies": {_norm_pkg_name(r) for r in project.get("dependencies", [])}
    }
    for extra, reqs in (project.get("optional-dependencies") or {}).items():
        all_declared[f"extra:{extra}"] = {_norm_pkg_name(r) for r in reqs}

    known_404 = {"awengine", "awharness", "awpatch", "microsec"}
    for bucket, pkgs in all_declared.items():
        overlap = pkgs & known_404
        assert not overlap, f"{bucket} contains unpublished 404 PyPI packages: {sorted(overlap)}"

    # Cross-check against adk/data/family.json: planned/unpublished bricks must not appear
    family = json.loads((AWDK_ROOT / "adk" / "data" / "family.json").read_text(encoding="utf-8"))
    unpublished_bricks = {
        str(b.get("id") or b.get("name") or "").lower().replace("_", "-")
        for b in family.get("bricks", [])
        if (b.get("id") or b.get("name"))
        and (
            str(b.get("status", "")).lower() in ("planned", "unpublished")
            or b.get("pypi_published") is False
        )
    }
    for bucket, pkgs in all_declared.items():
        overlap = pkgs & unpublished_bricks
        assert not overlap, f"{bucket} references planned/unpublished bricks from family.json: {sorted(overlap)}"


# ── C-11 ─────────────────────────────────────────────────────────────────────


def test_c11_brew_formula_covers_all_non_win32_hard_dependencies():
    pyproject = tomllib.loads((AWDK_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    hard_deps: set[str] = set()
    for req in pyproject["project"].get("dependencies", []):
        if "sys_platform == 'win32'" in req or 'sys_platform == "win32"' in req:
            continue
        hard_deps.add(_norm_pkg_name(req))

    brew_text = (AWDK_ROOT / "packaging" / "brew" / "awdk.rb").read_text(encoding="utf-8")
    resource_blocks = re.findall(
        r'resource\s+"([^"]+)"\s+do\s+url\s+"([^"]+)"\s+sha256\s+"([0-9a-f]{64})"\s+end',
        brew_text,
        re.MULTILINE,
    )
    brew_resources = {name.lower().replace("_", "-"): (url, sha) for name, url, sha in resource_blocks}

    missing = sorted(hard_deps - set(brew_resources))
    assert not missing, f"packaging/brew/awdk.rb missing hard dependency resources: {missing}"
    assert "awpredict" in brew_resources
    assert "ptyprocess" in brew_resources
    for pkg in ("awpredict", "ptyprocess"):
        url, sha = brew_resources[pkg]
        assert url.startswith("https://files.pythonhosted.org/")
        assert len(sha) == 64


# ── H-06 ─────────────────────────────────────────────────────────────────────


def test_h06_awsh_packaging_manifests_updated_and_retired():
    brew_awsh = (AWDK_ROOT / "packaging" / "brew" / "awsh.rb").read_text(encoding="utf-8")
    assert "https://github.com/Aitherium/awsh" in brew_awsh
    assert "4.6.7" in brew_awsh
    assert 'license "MIT"' in brew_awsh
    assert "shell-v1.1" not in brew_awsh
    assert "BUSL-1.1" not in brew_awsh
    assert "conda/awsh/meta.yaml" not in brew_awsh

    conda_awsh_dir = AWDK_ROOT / "packaging" / "conda" / "awsh"
    assert not (conda_awsh_dir / "meta.yaml").exists()
    assert list(conda_awsh_dir.glob("*.yaml")) == []
    assert list(conda_awsh_dir.glob("*.yml")) == []
    conda_readme = (conda_awsh_dir / "README.md").read_text(encoding="utf-8")
    assert "https://github.com/Aitherium/awsh" in conda_readme
    assert "4.6.7" in conda_readme
    assert "MIT" in conda_readme
    assert "conda create -n awsh python=3.12" in conda_readme
    assert "pip install awsh-tui" in conda_readme
    assert "uv tool install awsh-tui" in conda_readme
    assert "npm install -g @aitherium/awsh" in conda_readme
    for p in conda_awsh_dir.rglob("*"):
        if p.is_file():
            text = p.read_text(encoding="utf-8", errors="ignore")
            assert "shell-v1.17" not in text
            assert "BUSL-1.1" not in text

    winget_dir = AWDK_ROOT / "packaging" / "winget"
    assert list(winget_dir.glob("Aitherium.AitherShell*.yaml")) == []
    winget_readme = (winget_dir / "README.md").read_text(encoding="utf-8")
    assert "uv tool install awsh-tui" in winget_readme
    assert "npm install -g @aitherium/awsh" in winget_readme

    sv = _load_sync_versions()
    assert sv.sync_winget("4.2.9", check=True) is True


# ── H-10 ─────────────────────────────────────────────────────────────────────


def test_h10_dockerfile_oci_labels_and_sync_versions(tmp_path: Path, monkeypatch):
    pyproject = tomllib.loads((AWDK_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    dockerfile = (AWDK_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert f'org.opencontainers.image.version="{version}"' in dockerfile
    assert 'org.opencontainers.image.source="https://github.com/Aitherium/awdk"' in dockerfile
    assert 'org.opencontainers.image.licenses="BUSL-1.1"' in dockerfile
    assert "Apache-2.0" not in dockerfile

    # Verify sync_dockerfile() detects drift and updates in place on a temp tree
    sv = _load_sync_versions()
    fake_pkg = tmp_path / "packaging"
    fake_pkg.mkdir()
    fake_sv_file = fake_pkg / "sync_versions.py"
    fake_sv_file.write_text("# stub\n", encoding="utf-8")
    fake_df = tmp_path / "Dockerfile"
    fake_df.write_text('LABEL org.opencontainers.image.version="1.0.0"\n', encoding="utf-8")

    monkeypatch.setattr(sv, "__file__", str(fake_sv_file))
    assert sv.sync_dockerfile(version, check=True) is False
    assert sv.sync_dockerfile(version, check=False) is True
    assert f'org.opencontainers.image.version="{version}"' in fake_df.read_text(encoding="utf-8")
    assert sv.sync_dockerfile(version, check=True) is True


# ── M-02 ─────────────────────────────────────────────────────────────────────


def test_m02_readme_local_docs_links_and_persona_doc_exist():
    persona = AWDK_ROOT / "docs" / "PERSONA.md"
    assert persona.is_file()
    persona_text = persona.read_text(encoding="utf-8")
    assert "adk soul import" in persona_text
    assert "adk soul export" in persona_text
    assert ".aitheros/identities" in persona_text

    readme = (AWDK_ROOT / "README.md").read_text(encoding="utf-8")
    local_doc_links = set(re.findall(r"\((docs/[A-Za-z0-9._/-]+\.md)\)", readme))
    assert "docs/PERSONA.md" in local_doc_links
    missing = sorted(rel for rel in local_doc_links if not (AWDK_ROOT / rel).is_file())
    assert missing == [], f"Broken local docs links in README.md: {missing}"


# ── M-04 ─────────────────────────────────────────────────────────────────────


def test_m04_npm_wrapper_private_pep668_safe_and_valid_js():
    pkg_json = json.loads((AWDK_ROOT / "packaging" / "npm" / "package.json").read_text(encoding="utf-8"))
    pyproject = tomllib.loads((AWDK_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pkg_json["version"] == pyproject["project"]["version"]
    assert pkg_json.get("private") is True
    assert (AWDK_ROOT / "packaging" / "npm" / "README.md").is_file()

    postinstall = (AWDK_ROOT / "packaging" / "npm" / "scripts" / "postinstall.js").read_text(encoding="utf-8")
    adk_bin = (AWDK_ROOT / "packaging" / "npm" / "bin" / "adk.js").read_text(encoding="utf-8")

    assert "uv" in postinstall and "pipx" in postinstall and "venv" in postinstall
    assert "externally-managed-environment" in postinstall
    assert 'execSync("aither --help")' not in adk_bin
    assert "installAwdk" in adk_bin

    if shutil.which("node"):
        for rel in ("packaging/npm/scripts/postinstall.js", "packaging/npm/bin/adk.js"):
            res = subprocess.run(["node", "--check", str(AWDK_ROOT / rel)], capture_output=True, text=True)
            assert res.returncode == 0, f"node --check failed for {rel}: {res.stderr}"
