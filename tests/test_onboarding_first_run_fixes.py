"""Regression tests for AWDK-02, AWDK-03, AWDK-04, AWDK-08, and AWDK-14."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from unittest.mock import patch

import pytest

from adk.llm import LLMBackendUnreachable, LLMRouter, NoLLMBackendError, llm_retry


def test_no_llm_backend_error_hierarchy_and_fail_fast_retry():
    err = NoLLMBackendError("no backend configured")
    assert isinstance(err, LLMBackendUnreachable)
    assert isinstance(err, ConnectionError)
    assert err.retryable is False

    calls = 0

    @llm_retry(max_retries=5, base_delay_ms=500, max_delay_ms=16000)
    async def fail_fast():
        nonlocal calls
        calls += 1
        raise NoLLMBackendError("no backend configured")

    t0 = time.monotonic()
    with pytest.raises(NoLLMBackendError):
        asyncio.run(fail_fast())
    elapsed = time.monotonic() - t0
    assert calls == 1, f"llm_retry must not retry non-retryable NoLLMBackendError (calls={calls})"
    assert elapsed < 0.5, f"fail-fast took too long: {elapsed:.3f}s"


def test_auto_detect_surfaces_gated_cloud_key_hint_and_no_dead_gateway(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_DATA_DIR", str(tmp_path / ".aither"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    monkeypatch.delenv("ADK_ALLOW_PAID_CLOUD", raising=False)
    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    monkeypatch.delenv("AITHER_LLM_BACKEND", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    monkeypatch.delenv("PICOLM_BINARY", raising=False)
    monkeypatch.delenv("PICOLM_MODEL", raising=False)

    from adk.config import Config

    cfg = Config(data_dir=str(tmp_path / ".aither"))
    router = LLMRouter(config=cfg)

    async def _never_local(*_a, **_kw):
        return False

    with patch("adk.llm.openai_compat.OpenAIProvider.health_check", side_effect=_never_local):
        with pytest.raises(NoLLMBackendError) as ei:
            asyncio.run(router._auto_detect())

    msg = str(ei.value)
    assert isinstance(ei.value, LLMBackendUnreachable)
    assert isinstance(ei.value, ConnectionError)
    assert "ADK_ALLOW_PAID_CLOUD=1" in msg
    assert "adk setup --mode cloud" in msg
    assert "gateway.aitherium.com" not in msg
    assert "https://app.aitherium.com" in msg


def test_python_m_adk_setup_help_exits_zero():
    proc = subprocess.run(
        [sys.executable, "-m", "adk.setup", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert "usage:" in proc.stdout.lower()
    assert "--mode" in proc.stdout


def test_default_stack_next_steps_checks_awsh_on_path():
    from adk import default_stack

    common_kw = dict(
        dry_run=True,
        profile="minimal",
        hardware_fn=lambda: {"gpu": "none", "ram_gb": 16},
        inference_probe_fn=lambda: [],
        daemon_probe_fn=lambda _u: (False, "down"),
    )
    rep_missing = default_stack.bootstrap_default_stack(
        which=lambda _cmd: None,
        **common_kw,
    )
    assert any("awdk-shell" in s for s in rep_missing["next_steps"])
    assert not any(s.startswith("awsh ") for s in rep_missing["next_steps"])

    rep_present = default_stack.bootstrap_default_stack(
        which=lambda cmd: "/usr/local/bin/awsh" if cmd == "awsh" else None,
        **common_kw,
    )
    assert any(s.startswith("awsh ") for s in rep_present["next_steps"])
