"""adk harness parts -- the composed harness as this machine has it."""
from __future__ import annotations

import json

import pytest

from adk import brick_family, harness_parts


def _index(tmp_path, harness=None, bricks=None):
    doc = {
        "schema": brick_family.SCHEMA,
        "count": 3,
        "bricks": bricks or [
            {"id": "awa", "install": "pip install awa"},
            {"id": "awb", "install": "npm i -g @scope/awb"},
            {"id": "awc", "install": "git clone https://example.invalid/awc"},
            {"id": "awd", "install": "pip install git+https://example.invalid/awd"},
        ],
    }
    if harness is not None:
        doc["harness"] = harness
    p = tmp_path / "family.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


HARNESS = {"name": "awtest", "tagline": "The test harness", "status": "partial",
           "today": "two commands", "planned": "one command",
           "composes": ["awa", "awb", "awc", "awd"]}


def test_shipped_index_names_the_umbrella_and_only_composes_family_bricks():
    block = harness_parts.harness()
    ids = set(brick_family.by_id())
    assert block["name"]
    assert block["today"] and block["planned"], "both halves must be stated"
    assert block["composes"] and set(block["composes"]) <= ids


def test_the_name_is_read_from_the_index_not_from_this_package(tmp_path):
    p = _index(tmp_path, dict(HARNESS, name="awrenamed"))
    rep = harness_parts.report(p, pip_probe=lambda d: None, command_probe=lambda c: None)
    assert rep["name"] == "awrenamed"
    assert harness_parts.render(rep).startswith("awrenamed -- ")
    # and nowhere in the module is a name baked in
    src = open(harness_parts.__file__, encoding="utf-8").read()
    assert harness_parts.harness()["name"] not in src


def test_installed_missing_and_unknown_are_three_different_answers(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_HOME_OVERRIDE", raising=False)
    p = _index(tmp_path, HARNESS)
    seen = []

    def pip_probe(dist):
        seen.append(dist)
        return {"version": "1.2.3", "editable": True} if dist == "awa" else None

    rep = harness_parts.report(
        p, pip_probe=pip_probe,
        command_probe=lambda c: {"version": None, "editable": False} if c == "awb" else None)
    rows = {r["id"]: r for r in rep["parts"]}
    assert rows["awa"]["state"] == "installed" and rows["awa"]["version"] == "1.2.3"
    assert "editable" in rows["awa"]["note"]
    # on PATH but no version: installed, and the version is NOT invented
    assert rows["awb"]["state"] == "installed" and rows["awb"]["version"] is None
    assert "--version" in rows["awb"]["note"]
    # a git clone cannot be checked, and is not counted as installed
    assert rows["awc"]["state"] == "unknown"
    # a git+ pip line is probed under the brick's own name, and is missing here
    assert rows["awd"]["state"] == "missing" and "awd" in seen
    assert rows["awd"]["install"] == "pip install git+https://example.invalid/awd"
    assert rep["counts"] == {"installed": 2, "missing": 1, "unknown": 1}
    text = harness_parts.render(rep)
    assert "2 of 4 installed, 1 missing, 1 not checkable" in text
    assert "Today: two commands" in text and "Planned, not built: one command" in text


def test_a_missing_npm_command_is_missing_with_its_install_line(tmp_path):
    p = _index(tmp_path, dict(HARNESS, composes=["awb"]))
    rep = harness_parts.report(p, pip_probe=lambda d: None, command_probe=lambda c: None)
    row = rep["parts"][0]
    assert row["state"] == "missing" and row["install"] == "npm i -g @scope/awb"


def test_a_composed_id_absent_from_the_family_is_reported_not_dropped(tmp_path):
    p = _index(tmp_path, dict(HARNESS, composes=["awa", "ghost"]))
    rep = harness_parts.report(p, pip_probe=lambda d: {"version": "1", "editable": False},
                               command_probe=lambda c: None)
    assert [r["id"] for r in rep["parts"]] == ["awa", "ghost"]
    assert rep["parts"][1]["state"] == "unknown"


@pytest.mark.parametrize("block", [None, {}, {"name": "x"}, {"name": "x", "composes": []},
                                   {"composes": ["awa"]}])
def test_an_index_without_a_usable_harness_block_raises(tmp_path, block):
    p = _index(tmp_path, block)
    with pytest.raises(harness_parts.HarnessDataMissingError):
        harness_parts.harness(p)


def test_command_probe_never_guesses(tmp_path):
    assert harness_parts._command_probe("nope", which=lambda c: None) is None

    class Res:
        stdout = "awb 4.5.6\n"
        stderr = ""

    got = harness_parts._command_probe("awb", which=lambda c: "/bin/awb",
                                       run=lambda *a, **k: Res())
    assert got["version"] == "4.5.6"

    def boom(*a, **k):
        raise OSError("no")

    got = harness_parts._command_probe("awb", which=lambda c: "/bin/awb", run=boom)
    assert got["version"] is None


def test_exit_code_is_1_when_a_part_is_missing(monkeypatch, capsys):
    monkeypatch.setattr(harness_parts, "report", lambda: {
        "name": "n", "tagline": "t", "status": "partial", "today": "a", "planned": "b",
        "parts": [{"id": "awa", "state": "missing", "version": None,
                   "install": "pip install awa", "note": None}],
        "counts": {"installed": 0, "missing": 1, "unknown": 0}})
    assert harness_parts.main([]) == 1
    assert "pip install awa" in capsys.readouterr().out
    assert harness_parts.main(["--json"]) == 1
    assert json.loads(capsys.readouterr().out)["counts"]["missing"] == 1


def test_awneuron_awpatch_awskills_and_uv_tool_dist_info(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_HOME_OVERRIDE", str(tmp_path))
    monkeypatch.delenv("AITHER_AWSKILLS_DIR", raising=False)

    # Umbrella spec checks: awneuron included, awpermit uses PyPI spec.
    by_spec = {s["id"]: s for s in harness_parts.UMBRELLA_BRICKS}
    assert by_spec["awneuron"]["spec"] == "awneuron"
    assert by_spec["awneuron"]["pypi_published"] is True
    assert by_spec["awpermit"]["spec"] == "awpermit"

    # uv tool dist-info detection for awneuron without spawning subprocesses.
    di = tmp_path / ".local" / "share" / "uv" / "tools" / "awneuron" / "lib" / "python3.14" / "site-packages" / "awneuron-0.3.0.dist-info"
    di.mkdir(parents=True)
    (di / "METADATA").write_text("Metadata-Version: 2.1\nName: awneuron\nVersion: 0.3.0\n", encoding="utf-8")

    # awskills isolated under AITHER_HOME_OVERRIDE.
    skill_md = tmp_path / ".aither" / "skills" / "demo" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("---\nname: demo\ndescription: demo skill\n---\n", encoding="utf-8")

    idx = _index(
        tmp_path,
        {"name": "awtest", "tagline": "t", "status": "partial", "today": "a", "planned": "b",
         "composes": ["awneuron", "awpatch", "awskills"]},
        bricks=[
            {"id": "awneuron", "install": "pip install awneuron"},
            {"id": "awpatch", "status": "unpublished",
             "install": "not on PyPI yet (pending publish); install from source (`pip install git+https://github.com/Aitherium/awpatch.git`)"},
            {"id": "awskills", "install": "git clone https://github.com/Aitherium/awskills"},
        ],
    )
    # 1) awpatch absent -> unknown with actionable note and counts["missing"] == 0.
    monkeypatch.setattr(harness_parts, "_pip_probe", lambda _d: None)
    monkeypatch.setattr(harness_parts, "_command_probe", lambda _c: None)
    rep = harness_parts.report(idx, pip_probe=harness_parts._pip_probe, command_probe=harness_parts._command_probe)
    rows = {r["id"]: r for r in rep["parts"]}
    assert rows["awneuron"]["state"] == "installed"
    assert rows["awneuron"]["version"] == "0.3.0"
    assert rows["awneuron"]["via"] == "uv-tool"
    assert rows["awskills"]["state"] == "installed"
    assert rows["awpatch"]["state"] == "unknown"
    assert rows["awpatch"]["install"] is None
    assert "not on PyPI yet" in rows["awpatch"]["note"]
    assert "github.com/Aitherium/awpatch" not in harness_parts.render(rep)
    assert rep["counts"] == {"installed": 2, "missing": 0, "unknown": 1}

    with monkeypatch.context() as m:
        m.setattr(harness_parts, "report", lambda: rep)
        assert harness_parts.main([]) == 0

    # 2) awpatch present via microsec CLI -> installed.
    rep2 = harness_parts.report(
        idx,
        pip_probe=lambda _d: None,
        command_probe=lambda c: {"version": "0.1.0", "editable": False, "path": "/bin/awzeal-microsec"} if c == "awzeal-microsec" else None,
    )
    rows2 = {r["id"]: r for r in rep2["parts"]}
    assert rows2["awpatch"]["state"] == "installed"
    assert rows2["awpatch"]["version"] == "0.1.0"

    # 3) awneuron missing when uv tool absent.
    (di / "METADATA").unlink()
    rep3 = harness_parts.report(idx, pip_probe=lambda _d: None, command_probe=lambda _c: None)
    rows3 = {r["id"]: r for r in rep3["parts"]}
    assert rows3["awneuron"]["state"] == "missing"
    assert rows3["awneuron"]["install"] == "pip install awneuron"


def test_pyproject_extras_exclude_unpublished_packages():
    """AWDK-05: pyproject.toml extras must not reference unpublished PyPI packages."""
    from pathlib import Path

    try:
        import tomllib
    except ImportError:  # pragma: no cover - Python 3.10 fallback
        import tomli as tomllib  # type: ignore[no-redef]

    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    extras = data.get("project", {}).get("optional-dependencies", {})
    unpublished = {"awharness", "awengine", "awpatch"}
    for extra_name, deps in extras.items():
        for dep in deps:
            pkg = dep.split(">=")[0].split("==")[0].split("<")[0].split("[")[0].strip().lower()
            assert pkg not in unpublished, (
                f"extra [{extra_name}] references unpublished PyPI package {dep!r}"
            )
