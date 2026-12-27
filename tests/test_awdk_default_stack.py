"""Unit and CLI integration tests for ``adk.default_stack`` (``awdk up`` + ``awsh``)."""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # type: ignore

from adk import brick_family, cli as adk_cli, default_stack as ds, local_inference, up as adk_up

AWDK_ROOT = Path(__file__).resolve().parent.parent


# ── 1. Manifest Integrity & Four Pillars ────────────────────────────────────


def test_default_aw_stack_manifest_integrity():
    ids = [b.id for b in ds.DEFAULT_AW_STACK]
    assert len(ids) == len(set(ids)), "duplicate brick IDs in DEFAULT_AW_STACK"

    core_ids = {b.id for b in ds.DEFAULT_AW_STACK if b.tier == "core_runtime"}
    power_ids = {b.id for b in ds.DEFAULT_AW_STACK if b.tier == "agent_power"}

    assert {"awzeal", "awsh", "awsettings", "awkno"} <= core_ids
    assert {
        "awgit",
        "awm",
        "awbrain",
        "awflow",
        "awrise",
        "awbrowse",
        "awresearch",
        "awdecide",
        "awdesk",
    } <= power_ids

    by_id = {b.id: b for b in ds.DEFAULT_AW_STACK}
    # PyPI `awflow` is an unrelated 2022 package; ours is `aitherium-awflow`.
    assert by_id["awflow"].pip_dist == "aitherium-awflow"
    assert "aitherium-awflow" in by_id["awflow"].remediation
    assert "pip install awflow " not in (by_id["awflow"].remediation + " ")

    # Every family-registered brick in DEFAULT_AW_STACK matches brick_family.json.
    fam = brick_family.by_id()
    for spec in ds.DEFAULT_AW_STACK:
        assert spec.remediation.strip(), f"{spec.id} missing 1-line remediation"
        if spec.id not in ("awzeal", "openaw-copilot"):
            assert spec.id in fam, f"{spec.id} missing from vendored family.json"


def test_four_pillars_contract():
    mapping = {name: eq for name, eq, _desc in ds.FOUR_PILLARS}
    assert mapping == {
        "awsh": "bash + AI",
        "awdk": "Python + AI",
        "awnix": "Linux + AI",
        "AitherOS": "Mac + RHEL",
    }


# ── 2. Profile Filtering (minimal ⊂ standard ⊂ full) ────────────────────────


def test_profile_filtering_monotonic_and_validated():
    minimal_ids = [b.id for b in ds.stack_for_profile("minimal")]
    standard_ids = [b.id for b in ds.stack_for_profile("standard")]
    full_ids = [b.id for b in ds.stack_for_profile("full")]

    assert set(minimal_ids) < set(standard_ids) < set(full_ids)
    assert set(full_ids) == {b.id for b in ds.DEFAULT_AW_STACK}
    assert {"awzeal", "awsh", "awsettings", "awkno", "awgit"} <= set(minimal_ids)
    assert {"awm", "awflow", "awrise", "awbrowse", "awdecide"} <= set(standard_ids)
    assert {"awbrain", "awresearch", "awdesk"} <= set(full_ids)

    with pytest.raises(ValueError, match="Unknown stack profile"):
        ds.stack_for_profile("enterprise-imaginary")


# ── 3. Hardware & Inference Endpoint Auto-Detection ─────────────────────────


def test_inference_endpoints_cover_awzeal_and_ollama_without_polluting_selfhost():
    ports = {ep.port for ep in ds.DEFAULT_INFERENCE_ENDPOINTS}
    assert {8126, 8098, 8124, 8000, 11434} <= ports
    # adk.local_inference.SELFHOST_PORTS must remain free of 11434 (owner rule).
    assert 11434 not in local_inference.SELFHOST_PORTS


def test_probe_inference_endpoints_detects_openai_and_ollama_and_rejects_generic_http():
    def fake_http_get(url: str, _timeout: float) -> tuple[int, Any]:
        if url == "http://127.0.0.1:8126/v1/models":
            return 200, {"object": "list", "data": [{"id": "AitherZeal-35B-v2-PTQ1_0-MoTE"}]}
        if url == "http://127.0.0.1:8000/v1/models":
            # Generic web server returning unrelated JSON on /v1/models must not match
            return 200, {"hello": "world"}
        if url == "http://127.0.0.1:11434/api/tags":
            return 200, {"models": [{"name": "qwen3:8b"}]}
        return 0, None

    rows = ds.probe_inference_endpoints(env={}, http_get=fake_http_get)
    by_port = {r["port"]: r for r in rows}

    assert by_port[8126]["live"] is True
    assert by_port[8126]["model"] == "AitherZeal-35B-v2-PTQ1_0-MoTE"
    assert by_port[8000]["live"] is False
    assert by_port[11434]["live"] is True
    assert by_port[11434]["model"] == "qwen3:8b"


def test_hardware_summary_tiers():
    hi = ds.detect_hardware_summary(arch="x86_64", cuda_arch="sm_120", vram_gb=32.0, os_family="linux")
    assert hi["recommended_tier"].startswith("flagship-gpu")

    mid = ds.detect_hardware_summary(arch="x86_64", cuda_arch="sm_89", vram_gb=12.0, os_family="linux")
    assert mid["recommended_tier"].startswith("workstation-gpu")

    cpu = ds.detect_hardware_summary(arch="aarch64", cuda_arch="", vram_gb=0.0, os_family="darwin")
    assert cpu["recommended_tier"].startswith("cpu-edge")


# ── 4. Readiness Table Badges ([LIVE] / [INSTALLED] / [OPTIONAL]) ───────────


def test_probe_stack_bricks_and_render_readiness_table():
    inf = [{"id": "awzeal-flagship", "label": "awzeal (:8126)", "url": "http://127.0.0.1:8126", "live": True, "model": "AitherZeal-35B"}]
    daemons = [{"id": "awsh", "url": "http://127.0.0.1:8362/health", "up": True, "action": "already-up", "optional": False}]
    installed_dists = {"awdk": "4.1.0", "awsettings": "0.3.14", "awgit": "1.14.0"}

    bricks = ds.probe_stack_bricks(
        profile="standard",
        inference_rows=inf,
        daemon_rows=daemons,
        dist_version=lambda d: installed_dists.get(d),
        module_present=lambda m: m in ("adk.harnesses.daemon", "awsettings", "awgit"),
        which=lambda _c: None,
    )
    by_id = {b["id"]: b for b in bricks}
    assert by_id["awzeal"]["badge"] == "LIVE"
    assert by_id["awsh"]["badge"] == "LIVE"
    assert by_id["awsettings"]["badge"] == "INSTALLED"
    assert by_id["awgit"]["badge"] == "INSTALLED"
    assert by_id["awflow"]["badge"] == "OPTIONAL"
    assert by_id["awflow"]["remediation"] == "pip install aitherium-awflow"

    rep = {
        "ok": True,
        "mode": "dry-run",
        "profile": "standard",
        "hardware": {"arch": "x86_64", "os_family": "linux", "vram_gb": 24.0, "cuda_arch": "sm_120", "ram_gb": 64.0},
        "active_inference": inf[0],
        "daemons": daemons,
        "harnesses_installed": ["claude", "codex"],
        "bricks": bricks,
        "counts": {
            "live": sum(1 for b in bricks if b["badge"] == "LIVE"),
            "installed": sum(1 for b in bricks if b["badge"] == "INSTALLED"),
            "optional": sum(1 for b in bricks if b["badge"] == "OPTIONAL"),
            "total": len(bricks),
        },
    }
    rendered = ds.render_readiness_table(rep)
    assert "Core Runtime" in rendered
    assert "Agent Power Bricks" in rendered
    assert "[LIVE]" in rendered
    assert "[INSTALLED]" in rendered
    assert "[OPTIONAL]" in rendered
    assert "pip install aitherium-awflow" in rendered
    assert "awsh = bash + AI" in rendered
    assert "awdk = Python + AI" in rendered


# ── 5. Zero Side Effects in `awdk up --dry-run` & `--no-tui` Behavior ───────


def test_awdk_up_dry_run_json_has_zero_side_effects(tmp_path: Path, monkeypatch):
    aither_home = tmp_path / "aither-home"
    ag_cfg = tmp_path / "ag-cfg"
    ag_cfg.mkdir()
    monkeypatch.setenv("AITHER_HOME", str(aither_home))
    monkeypatch.setenv("ANTIGRAVITY_CONFIG_DIR", str(ag_cfg))

    spawn_calls: list[Any] = []
    tui_calls: list[Any] = []
    monkeypatch.setattr(adk_up, "_spawn_detached", lambda *a, **kw: (spawn_calls.append((a, kw)) or True, "spawned"))
    monkeypatch.setattr(ds, "launch_awsh_tui", lambda *a, **kw: tui_calls.append((a, kw)) or 0)
    monkeypatch.setattr(adk_up, "probe_http", lambda _u, timeout=1.5: (False, "connection refused"))
    monkeypatch.setattr(ds, "probe_inference_endpoints", lambda **_kw: [])

    monkeypatch.setattr(sys, "argv", ["awdk", "up", "--dry-run", "--json", "--profile", "minimal"])
    buf = io.StringIO()
    with redirect_stdout(buf):
        with pytest.raises(SystemExit) as exc:
            adk_cli.main()
    assert exc.value.code == 0

    payload = json.loads(buf.getvalue())
    assert payload["ok"] is True
    assert payload["mode"] == "dry-run"
    assert payload["profile"] == "minimal"
    assert len(payload["bricks"]) == len(ds.stack_for_profile("minimal"))
    assert spawn_calls == [], "--dry-run must never spawn background processes"
    assert tui_calls == [], "--dry-run must never launch interactive TUI"
    assert not aither_home.exists(), "--dry-run must not create ~/.aither/run PID directory"
    assert not (ag_cfg / "plugins").exists(), "--dry-run must not write agent plugin files"


def test_cmd_stack_up_no_tui_vs_interactive_tty(monkeypatch):
    monkeypatch.setattr(
        ds,
        "bootstrap_default_stack",
        lambda **_kw: {
            "ok": True,
            "mode": "up",
            "profile": "standard",
            "hardware": {"arch": "x86_64", "os_family": "linux", "vram_gb": 0.0},
            "active_inference": {"url": "http://127.0.0.1:8126", "live": True, "model": "AitherZeal-35B", "label": "awzeal"},
            "daemons": [],
            "bricks": [],
            "counts": {"live": 1, "installed": 4, "optional": 0, "total": 5},
        },
    )
    tui_invocations: list[Any] = []

    def fake_tui(argv=None, *, active_inference=None):
        tui_invocations.append((argv, active_inference))
        return 0

    # --no-tui exits 0 even on an interactive TTY without launching TUI
    ns_no_tui = argparse.Namespace(
        dry_run=False, status=False, down=False, json_output=False,
        no_tui=True, tui=False, profile="standard", no_daemons=True, no_agents=True, repo="",
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ds.cmd_stack_up(ns_no_tui, launch_tui_fn=fake_tui, stdin_isatty=lambda: True)
    assert rc == 0
    assert tui_invocations == []

    # Interactive TTY without --no-tui drops straight into awsh
    ns_tty = argparse.Namespace(
        dry_run=False, status=False, down=False, json_output=False,
        no_tui=False, tui=False, profile="standard", no_daemons=True, no_agents=True, repo="",
    )
    with redirect_stdout(io.StringIO()):
        rc2 = ds.cmd_stack_up(ns_tty, launch_tui_fn=fake_tui, stdin_isatty=lambda: True)
    assert rc2 == 0
    assert len(tui_invocations) == 1
    assert tui_invocations[0][1]["url"] == "http://127.0.0.1:8126"


# ── 6. `awsh` Zero-Config Auto-Bootstrap & Console Script ───────────────────


def test_ensure_awsh_daemon_idempotent_and_loopback_guarded(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))

    # Already running -> zero spawns
    spawns: list[Any] = []
    res_up = ds.ensure_awsh_daemon(
        url="http://127.0.0.1:8362",
        probe=lambda _u: (True, "HTTP 200"),
        spawn=lambda a, p: (spawns.append((a, p)) or True, "spawned"),
    )
    assert res_up["up"] is True and res_up["action"] == "already-up"
    assert spawns == []

    # Non-loopback URL -> refuses to spawn locally
    res_ext = ds.ensure_awsh_daemon(
        url="https://remote.example.com:8362",
        probe=lambda _u: (False, "unreachable"),
        spawn=lambda a, p: (spawns.append((a, p)) or True, "spawned"),
    )
    assert res_ext["up"] is False and res_ext["action"] == "external"
    assert spawns == []

    # Down on loopback -> spawns and waits for health
    res_started = ds.ensure_awsh_daemon(
        url="http://127.0.0.1:8362",
        probe=lambda _u: (False, "refused"),
        spawn=lambda a, p: (spawns.append((a, p)) or True, "spawned pid 4242"),
        wait_health=lambda _u, _t: (True, "HTTP 200"),
    )
    assert res_started["up"] is True and res_started["action"] == "started"
    assert len(spawns) == 1
    assert "adk.harnesses.daemon" in spawns[0][0]


def test_awsh_main_auto_bootstraps_daemon_and_wires_env(monkeypatch):
    monkeypatch.setenv("AITHER_FORCE_AUTOSTART_IN_TEST", "1")
    monkeypatch.delenv("AITHER_LLM_URL", raising=False)
    monkeypatch.delenv("AITHER_LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("AITHER_LLM_BACKEND", raising=False)
    monkeypatch.delenv("AITHER_MODEL", raising=False)

    daemon_calls: list[dict[str, Any]] = []
    tui_calls: list[tuple[Any, Any]] = []

    def fake_ensure(**kw):
        daemon_calls.append(kw)
        return {"id": "awsh", "base_url": "http://127.0.0.1:8362", "up": True, "action": "started"}

    def fake_probe_inf():
        return [{"id": "awzeal-flagship", "url": "http://127.0.0.1:8126", "live": True, "model": "AitherZeal-35B-v2"}]

    def fake_tui(argv, *, active_inference=None):
        ds.apply_zero_config_llm_env(active_inference)
        tui_calls.append((list(argv), active_inference))
        return 0

    rc = ds.awsh_main(
        ["explain git worktrees"],
        ensure_daemon_fn=fake_ensure,
        probe_inference_fn=fake_probe_inf,
        launch_tui_fn=fake_tui,
    )
    assert rc == 0
    assert len(daemon_calls) == 1
    assert tui_calls == [(["explain git worktrees"], {"id": "awzeal-flagship", "url": "http://127.0.0.1:8126", "live": True, "model": "AitherZeal-35B-v2"})]

    # --no-auto-start skips daemon spawn
    daemon_calls.clear()
    ds.awsh_main(
        ["--no-auto-start", "hello"],
        ensure_daemon_fn=fake_ensure,
        probe_inference_fn=fake_probe_inf,
        launch_tui_fn=fake_tui,
    )
    assert daemon_calls == []


def test_pyproject_registers_awdk_shell_without_shadowing_awsh():
    pyproject = tomllib.loads((AWDK_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = pyproject["project"]["scripts"]
    # `@aitherium/awsh` owns the `awsh` binary & omnibox; awdk must never shadow it on PATH.
    assert "awsh" not in scripts
    assert scripts.get("awdk-shell") == "adk.default_stack:awsh_main"
    assert scripts.get("awdk") == "adk.cli:main"


# ── 7. README 30-Second Quickstart & IP/PII Hygiene ─────────────────────────


def test_readme_quickstart_and_hygiene():
    readme = (AWDK_ROOT / "README.md").read_text(encoding="utf-8")
    # Generated ecosystem blocks must remain intact
    assert "<!-- aither-header:start" in readme and "<!-- aither-header:end -->" in readme
    assert "<!-- aither-harness:start" in readme and "<!-- aither-harness:end -->" in readme

    top = readme[:5500]
    assert "awdk up" in top
    assert "uvx awdk up" in top
    assert "awsh" in top
    assert "awzeal launch claude" in top
    assert "bash + AI" in top
    assert "Python + AI" in top
    assert "Linux + AI" in top
    assert "Mac + RHEL" in top

    # Zero private LAN IPs or patent-claim / tenant leaks in top quickstart section
    assert not re.search(r"\b(?:192\.168|10\.\d+|172\.(?:1[6-9]|2\d|3[01])|100\.64)\.\d+\.\d+\b", top)
    forbidden_terms = (
        "-".join(("zero", "libc")),
        "-".join(("awzeal", "prov", "002")),
    )
    for term in forbidden_terms:
        assert term not in top.lower(), f"forbidden term {term!r} found in README quickstart"


# ── 8. C-02: Honest `awsh` CLI Binary vs Harness Daemon Separation ──────────


def test_c02_awsh_cli_absent_daemon_down_reports_optional_not_installed():
    bricks = ds.probe_stack_bricks(
        profile="minimal",
        inference_rows=[],
        daemon_rows=[{"id": "awsh", "url": "http://127.0.0.1:8362/health", "up": False, "action": "stopped"}],
        dist_version=lambda d: "4.2.9" if d == "awdk" else None,
        module_present=lambda m: m == "adk.harnesses.daemon",
        which=lambda _c: None,
    )
    awsh = {b["id"]: b for b in bricks}["awsh"]
    assert awsh["badge"] == "OPTIONAL"
    assert awsh["cli_installed"] is False
    assert awsh["daemon_up"] is False
    assert awsh["daemon_available"] is True
    assert "awdk-shell" in awsh["detail"]
    assert "awsh-tui" in awsh["remediation"]


def test_c02_awsh_daemon_up_without_cli_binary_keeps_live_and_reports_cli_absent():
    bricks = ds.probe_stack_bricks(
        profile="minimal",
        inference_rows=[],
        daemon_rows=[{"id": "awsh", "url": "http://127.0.0.1:8362/health", "up": True, "action": "already-up"}],
        dist_version=lambda _d: None,
        module_present=lambda m: m == "adk.harnesses.daemon",
        which=lambda c: "/usr/local/bin/awdk-shell" if c == "awdk-shell" else None,
    )
    awsh = {b["id"]: b for b in bricks}["awsh"]
    assert awsh["badge"] == "LIVE"
    assert awsh["daemon_up"] is True
    assert awsh["cli_installed"] is False
    assert awsh["fallback_cli"] == "/usr/local/bin/awdk-shell"
    assert "awdk-shell" in awsh["detail"]
    assert "awsh-tui" in awsh["remediation"]


def test_c02_awsh_cli_present_daemon_down_reports_installed():
    bricks = ds.probe_stack_bricks(
        profile="minimal",
        inference_rows=[],
        daemon_rows=[{"id": "awsh", "url": "http://127.0.0.1:8362/health", "up": False, "action": "stopped"}],
        dist_version=lambda _d: None,
        module_present=lambda _m: False,
        which=lambda c: "/usr/local/bin/awsh" if c == "awsh" else None,
    )
    awsh = {b["id"]: b for b in bricks}["awsh"]
    assert awsh["badge"] == "INSTALLED"
    assert awsh["cli_installed"] is True
    assert awsh["cli_path"] == "/usr/local/bin/awsh"
    assert awsh["daemon_up"] is False


def test_c02_bootstrap_next_steps_uses_awdk_shell_when_awsh_not_on_path():
    rep_no_awsh = ds.bootstrap_default_stack(
        profile="minimal",
        dry_run=True,
        no_daemons=True,
        no_agents=True,
        hardware_fn=lambda: {"arch": "x86_64", "os_family": "linux", "vram_gb": 0.0},
        inference_probe_fn=lambda: [],
        which=lambda _c: None,
    )
    assert any(s.startswith("awdk-shell") for s in rep_no_awsh["next_steps"])
    assert not any(s.startswith("awsh ") for s in rep_no_awsh["next_steps"])

    rep_with_awsh = ds.bootstrap_default_stack(
        profile="minimal",
        dry_run=True,
        no_daemons=True,
        no_agents=True,
        hardware_fn=lambda: {"arch": "x86_64", "os_family": "linux", "vram_gb": 0.0},
        inference_probe_fn=lambda: [],
        which=lambda c: "/usr/local/bin/awsh" if c == "awsh" else None,
    )
    assert any(s.startswith("awsh ") for s in rep_with_awsh["next_steps"])

