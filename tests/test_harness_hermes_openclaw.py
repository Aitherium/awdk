"""Hermes and OpenClaw are drivable harnesses (owner 2026-10-21: one terminal drives
Claude, Hermes and OpenClaw). No network, no real binaries."""

from __future__ import annotations

import pytest
from adk.harnesses import registry
from adk.harnesses.registry import LaunchSpec, Transport


@pytest.fixture(autouse=True)
def _no_sandbox(monkeypatch):
    # The host-binary paths below; the sandbox paths live in test_harness_sandbox.py.
    monkeypatch.setattr(registry, "sandbox_up", lambda name, ttl=30.0: False)


@pytest.mark.parametrize("hid", ["hermes", "openclaw"])
def test_registered_as_one_shot_harnesses_that_carry_context(hid):
    spec = registry.get(hid)
    assert spec.transport == Transport.ONESHOT_PER_TURN
    assert spec.prompt_carries_context
    assert spec.install_hint


def test_openclaw_argv_runs_one_local_agent_turn(monkeypatch):
    monkeypatch.delenv("AITHER_HARNESS_OPENCLAW_GATEWAY", raising=False)
    monkeypatch.delenv("AITHER_HARNESS_OPENCLAW_SESSION", raising=False)
    spec = registry.get("openclaw")
    # `agent` refuses to run without a session selector: there is always one.
    assert spec.argv(LaunchSpec(prompt="hi")) == [
        "openclaw", "agent", "--local", "--session-id", "aither-harness", "--message", "hi"]
    assert spec.argv(LaunchSpec(prompt="hi", model="local/qwen", resume_session_id="s1")) == [
        "openclaw", "agent", "--local", "--model", "local/qwen", "--session-id", "s1",
        "--message", "hi"]


def test_openclaw_gateway_mode_drops_local(monkeypatch):
    monkeypatch.setenv("AITHER_HARNESS_OPENCLAW_GATEWAY", "1")
    monkeypatch.setenv("AITHER_HARNESS_OPENCLAW_SESSION", "desk")
    assert registry.get("openclaw").argv(LaunchSpec(prompt="hi")) == [
        "openclaw", "agent", "--session-id", "desk", "--message", "hi"]


def test_hermes_argv_is_a_single_query_never_the_tui(monkeypatch):
    monkeypatch.delenv("AITHER_HARNESS_PROMPT_ON_ARGV", raising=False)
    spec = registry.get("hermes")
    assert spec.prompt_on_stdin is True
    assert spec.argv(LaunchSpec(prompt="hi")) == ["hermes", "chat", "--query-file", "-"]
    assert spec.argv(LaunchSpec(prompt="hi", model="m")) == [
        "hermes", "chat", "--model", "m", "--query-file", "-"]
    monkeypatch.setenv("AITHER_HARNESS_PROMPT_ON_ARGV", "1")
    assert spec.argv(LaunchSpec(prompt="hi")) == ["hermes", "chat", "-q", "hi"]
    assert spec.argv(LaunchSpec(prompt="hi", model="m")) == [
        "hermes", "chat", "--model", "m", "-q", "hi"]


def test_detect_reports_missing_with_the_install_hint(monkeypatch):
    for hid in ("hermes", "openclaw"):
        monkeypatch.delenv(f"AITHER_HARNESS_{hid.upper()}_BIN", raising=False)
    monkeypatch.setattr(registry.shutil, "which", lambda name: None)
    # The real install dirs may hold a hermes (this box's does); this test is "nowhere".
    monkeypatch.setattr(registry.get("hermes"), "fallback_paths", [])
    rows = {r["id"]: r for r in registry.detect()}
    for hid in ("hermes", "openclaw"):
        assert rows[hid]["installed"] is False
        assert rows[hid]["install_hint"] == registry.get(hid).install_hint


def test_detect_finds_an_installed_binary(monkeypatch, tmp_path):
    exe = tmp_path / "openclaw-wrapper"
    exe.write_text("")
    monkeypatch.setenv("AITHER_HARNESS_OPENCLAW_BIN", str(exe))
    row = next(r for r in registry.detect() if r["id"] == "openclaw")
    assert row["installed"] is True and row["path"] == str(exe)


def test_hermes_ultra_registered_without_aither_context_carry():
    from adk.harnesses.session import HarnessSession, SessionConfig

    spec = registry.get("hermes-ultra")
    assert spec.transport == Transport.ONESHOT_PER_TURN
    assert spec.prompt_carries_context is False
    assert spec.prompt_on_stdin is True
    assert spec.install_hint

    sess = HarnessSession.__new__(HarnessSession)
    sess.spec = spec
    sess.config = SessionConfig(harness="hermes-ultra", system_prompt_append="PRIVATE-AITHER-MEMORY")
    sess.harness_session_id = ""
    assert sess._prompt_with_context("public prompt") == "public prompt"


def test_hermes_ultra_argv_pins_provider_and_defaults_to_neon(monkeypatch):
    monkeypatch.delenv("AITHER_HARNESS_PROMPT_ON_ARGV", raising=False)
    spec = registry.get("hermes-ultra")
    assert spec.argv(LaunchSpec(prompt="hi")) == [
        "hermes", "--provider", "google-ai-ultra", "--model", "gemini-4-neon",
        "chat", "--query-file", "-",
    ]
    assert spec.argv(LaunchSpec(prompt="hi", model="gemini-4-hydrogen")) == [
        "hermes", "--provider", "google-ai-ultra", "--model", "gemini-4-hydrogen",
        "chat", "--query-file", "-",
    ]
    assert spec.argv(LaunchSpec(prompt="hi", model="google-ai-ultra:gemini-4-carbon")) == [
        "hermes", "--provider", "google-ai-ultra", "--model", "gemini-4-carbon",
        "chat", "--query-file", "-",
    ]
    monkeypatch.setenv("AITHER_HARNESS_PROMPT_ON_ARGV", "1")
    assert spec.argv(LaunchSpec(prompt="hi", model="gemini-4-hydrogen")) == [
        "hermes", "--provider", "google-ai-ultra", "--model", "gemini-4-hydrogen",
        "chat", "-q", "hi",
    ]


def test_hermes_argv_supports_explicit_ultra_prefix_without_breaking_ollama_tags(monkeypatch):
    monkeypatch.delenv("AITHER_HARNESS_PROMPT_ON_ARGV", raising=False)
    spec = registry.get("hermes")
    assert spec.argv(LaunchSpec(prompt="hi", model="qwen3:8b")) == [
        "hermes", "chat", "--model", "qwen3:8b", "--query-file", "-",
    ]
    assert spec.argv(LaunchSpec(prompt="hi", model="google-ai-ultra:gemini-4-hydrogen")) == [
        "hermes", "--provider", "google-ai-ultra", "--model", "gemini-4-hydrogen",
        "chat", "--query-file", "-",
    ]


def test_hermes_ultra_binary_resolution_requires_google_accounts_or_override(monkeypatch, tmp_path):
    spec = registry.get("hermes-ultra")
    monkeypatch.delenv("AITHER_HARNESS_HERMES_ULTRA_BIN", raising=False)
    monkeypatch.delenv("AITHER_HARNESS_HERMES-ULTRA_BIN", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "empty-home"))
    monkeypatch.setattr(registry, "_WSL_USERS_ROOTS", (str(tmp_path / "no-wsl-users"),))

    assert registry.resolve_binary(spec) is None

    creds = tmp_path / "empty-home" / "credentials" / "google_accounts.json"
    creds.parent.mkdir(parents=True)
    creds.write_text('{"schema_version": 1}', encoding="utf-8")
    native_bin = tmp_path / "hermes-bin"
    native_bin.write_text("", encoding="utf-8")
    monkeypatch.setattr(registry.shutil, "which", lambda name: str(native_bin) if name == "hermes" else None)
    assert registry.resolve_binary(spec) == str(native_bin)

    creds.unlink()
    win_hermes = tmp_path / "wsl-users" / "alice" / "AppData" / "Local" / "hermes"
    (win_hermes / "credentials").mkdir(parents=True)
    (win_hermes / "bin").mkdir(parents=True)
    (win_hermes / "credentials" / "google_accounts.json").write_text("{}", encoding="utf-8")
    win_exe = win_hermes / "bin" / "hermes.exe"
    win_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(registry, "_WSL_USERS_ROOTS", (str(tmp_path / "wsl-users"),))
    assert registry.resolve_binary(spec) == str(win_exe)

    override_exe = tmp_path / "custom-hermes"
    override_exe.write_text("", encoding="utf-8")
    monkeypatch.setenv("AITHER_HARNESS_HERMES_ULTRA_BIN", str(override_exe))
    assert registry.resolve_binary(spec) == str(override_exe)
