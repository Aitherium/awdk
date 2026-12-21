"""Regression tests for Tier 5 CLI & Bricks Hardening Sweep (awdk/adk slice)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest


def test_t5_backlog_4_run_microsec_triage_delegates_to_opencopilot() -> None:
    """#4: run_microsec_triage delegates to opencopilot.bricks.microsec_triage(upper_verdict=True)."""
    pytest.importorskip("opencopilot.bricks")
    from adk.cognitive_stack import run_microsec_triage

    # Legacy regex in cognitive_stack.py missed `sudo rm -rf --no-preserve-root /`
    res = run_microsec_triage("sudo rm -rf --no-preserve-root /")
    assert res["ok"] is False
    assert res["verdict"] == "BLOCK"
    assert any(f["rule_id"] == "OCS-MSEC-002" for f in res["findings"])

    safe = run_microsec_triage("pytest -q awdk/tests")
    assert safe["ok"] is True
    assert safe["verdict"] == "ALLOW"
    assert safe["findings"] == []


def test_t5_backlog_5_harness_parts_probe_uv_tool_local_bin_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#5: harness_parts.probe() falls back to command_probe / ~/.local/bin for uv-installed pip bricks."""
    from adk import harness_parts

    brick = {"id": "awrise", "install": "pip install awrise"}

    # Case A: pip_probe misses, but command_probe finds executable on PATH
    row_path = harness_parts.probe(
        brick,
        pip_probe=lambda _dist: None,
        command_probe=lambda cmd: {"version": "0.4.1", "editable": False, "path": f"/usr/local/bin/{cmd}"}
        if cmd == "awrise"
        else None,
    )
    assert row_path["state"] == "installed"
    assert row_path["version"] == "0.4.1"
    assert row_path["via"] in ("uv-tool", "cli", "pip")

    # Case B: pip_probe misses and command_probe misses, but ~/.local/bin/<bid> exists (uv tool install)
    fake_home = tmp_path / "home"
    local_bin = fake_home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    exe_name = "awrise.exe" if os.name == "nt" else "awrise"
    (local_bin / exe_name).write_text("#!/bin/sh\necho 0.4.2\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(harness_parts.shutil, "which", lambda _cmd: None)

    row_local = harness_parts.probe(brick, pip_probe=lambda _dist: None)
    assert row_local["state"] == "installed"


def test_t5_backlog_6_daemon_loopback_tls_verify_full_cgnat_range(monkeypatch: pytest.MonkeyPatch) -> None:
    """#6: _loopback_tls_verify treats full RFC 6598 100.64.0.0/10 CGNAT as internal mesh."""
    from adk.harnesses import daemon

    # Simulate fresh host without AitherNet CA bundle
    monkeypatch.setattr("adk._tls.tls_verify", lambda: True)

    assert daemon._loopback_tls_verify("https://127.0.0.1:8150/health", env={}) is False
    assert daemon._loopback_tls_verify("https://100.64.0.1:8150/health", env={}) is False
    assert daemon._loopback_tls_verify("https://100.65.10.20:8150/health", env={}) is False
    assert daemon._loopback_tls_verify("https://100.127.255.254:8150/health", env={}) is False

    # Outside RFC 6598 100.64.0.0/10 must remain strictly verified
    assert daemon._loopback_tls_verify("https://100.63.255.254:8150/health", env={}) is True
    assert daemon._loopback_tls_verify("https://100.128.0.1:8150/health", env={}) is True
    assert daemon._loopback_tls_verify("https://api.aitherium.com/v1/models", env={}) is True

    # Strict override always verifies
    assert daemon._loopback_tls_verify("https://100.65.10.20:8150/health", env={"AITHER_TLS_VERIFY": "strict"}) is True


def test_t5_backlog_7_daemon_and_cli_normalize_trailing_v1() -> None:
    """#7: _fusion_router_url and adk.cli._fusion_api_request strip trailing /v1 from router URLs."""
    from adk.cli import _fusion_api_request
    from adk.harnesses.daemon import _fusion_router_url

    assert _fusion_router_url({"AITHER_ROUTER_URL": "http://127.0.0.1:8150/v1"}) == "http://127.0.0.1:8150"
    assert _fusion_router_url({"AITHER_ROUTER_URL": "https://100.64.0.1:8150/v1/"}) == "https://100.64.0.1:8150"
    assert _fusion_router_url({"AWROUTER_URL": "http://127.0.0.1:8150/v1"}) == "http://127.0.0.1:8150"
    assert _fusion_router_url({"AITHER_ROUTER_URL": "http://127.0.0.1:8150/"}) == "http://127.0.0.1:8150"

    seen_urls: list[str] = []

    class _FakeResp:
        status_code = 200
        headers = {"content-type": "application/json"}

        @staticmethod
        def json() -> dict:
            return {"ok": True, "presets": ["sovereign"]}

    class _FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args) -> None:
            return None

        def request(self, method: str, url: str, **kwargs) -> _FakeResp:
            seen_urls.append(url)
            return _FakeResp()

    args = SimpleNamespace(
        router_url="http://127.0.0.1:8150/v1",
        harness_url="http://127.0.0.1:8362",
        tenant_id="",
        workspace_id="",
    )
    with mock.patch("httpx.Client", _FakeClient):
        status, body, used_url = _fusion_api_request(args, "GET", "/v1/fusion/presets")
    assert status == 200
    assert body["ok"] is True
    assert seen_urls[0] == "http://127.0.0.1:8150/v1/fusion/presets"
    assert "/v1/v1/" not in used_url
