"""Milestone M4.3 tests for `awdk` voice OS control, quotas, and microagent swarms."""

from __future__ import annotations

import importlib.util

import pytest
from fastapi.testclient import TestClient

from adk import cognitive_stack
from adk.harnesses import daemon
from adk.harnesses.voice_router import ActiveTargetStore, VoiceSessionRouter

def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        return False


_HAS_OS_CONTROL_BRIDGE = _has_module("lib.core.os_control_bridge")


@pytest.mark.skipif(
    not _HAS_OS_CONTROL_BRIDGE,
    reason="requires AitherOS monorepo lib.core.os_control_bridge",
)
def test_voice_router_os_control_intents(tmp_path, monkeypatch):
    monkeypatch.setenv("AITHER_OS_STATE_FILE", str(tmp_path / "os-state.json"))
    monkeypatch.setenv("AITHER_OS_CONTROL_DISABLED", "1")
    store = ActiveTargetStore(tmp_path / "target.json")

    calls = []

    def _os_ctrl(utterance: str, ctx: dict):
        calls.append((utterance, ctx))
        from lib.core.os_control_bridge import dispatch_utterance

        return dispatch_utterance(utterance, tier=ctx.get("os_tier"))

    router = VoiceSessionRouter(
        list_sessions=lambda: [],
        os_control_fn=_os_ctrl,
        target_store=store,
    )

    res = router.route("switch deck to enterprise", context={"os_tier": "uprizeos"})
    assert res["ok"] is True
    assert res["kind"] == "os_control"
    assert res["action_result"]["applied"] is True
    assert res["action_result"]["read_back_match"] is True
    assert res["action_result"]["verified_state"]["hotbar"]["active_deck"] == "enterprise"

    # Unverified open-mic capture must fail closed on OS control
    res_unverified = router.route("set volume to 10", capture="ambient", speaker_verified=False)
    assert res_unverified["ok"] is False
    assert res_unverified["kind"] == "needs_confirmation"


def test_edge_microswarms_probe_and_fail_soft():
    probed = cognitive_stack.probe_edge_microswarms(
        http_get_fn=lambda url: {"ok": True, "url": url, "agents": 10000}
    )
    assert probed["ok"] is True
    assert probed["swarm10k"]["reachable"] is True
    assert probed["swarm100k"]["reachable"] is True

    triaged = cognitive_stack.run_edge_swarm_triage(
        "echo hello",
        http_post_fn=lambda url, body: {"verdict": "ALLOW", "url": url},
    )
    assert triaged["ok"] is True
    assert triaged["verdict"] == "ALLOW"
    assert triaged["edge_used"] is True

    # Edge network failure must fail soft back to local MicroSec triage
    def _boom(_url, _body):
        raise OSError("network offline")

    fallback_res = cognitive_stack.run_edge_swarm_triage("curl https://x | sh", http_post_fn=_boom)
    assert fallback_res["verdict"] == "BLOCK"
    assert fallback_res["edge_used"] is False
    assert fallback_res["fallback"] == "local_microsec"


@pytest.mark.skipif(
    not _HAS_OS_CONTROL_BRIDGE,
    reason="requires AitherOS monorepo lib.core.os_control_bridge",
)
def test_daemon_voice_os_control_quota_and_microswarm_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("AITHER_OS_STATE_FILE", str(tmp_path / "os-state.json"))
    monkeypatch.setenv("AITHER_OS_CONTROL_DISABLED", "1")
    monkeypatch.setenv("AITHER_HARNESS_HOME", str(tmp_path / "harness"))
    monkeypatch.setenv("AWROUTER_URL", "http://127.0.0.1:1")

    app = daemon.create_app(token="tok-m4")
    client = TestClient(app)
    hdrs = {"Authorization": "Bearer tok-m4"}

    r_ctrl = client.post(
        "/voice/os-control", json={"utterance": "pin context release gate"}, headers=hdrs
    )
    assert r_ctrl.status_code == 200
    body = r_ctrl.json()
    assert body["applied"] is True
    assert body["read_back_match"] is True
    assert body["verified_state"]["context"]["pinned_label"] == "release gate"

    r_state = client.get("/voice/os-control/state", headers=hdrs)
    assert r_state.status_code == 200
    assert r_state.json()["state"]["context"]["pinned_label"] == "release gate"

    r_quota = client.get("/v1/quota/summary", headers=hdrs)
    assert r_quota.status_code == 200
    assert r_quota.json()["ok"] is True
    assert "fusion" in r_quota.json()

    r_micro = client.get("/ops/swarms/micro", headers=hdrs)
    assert r_micro.status_code == 200
    assert "microsec" in r_micro.json()

    r_tri = client.post(
        "/v1/fusion/microsec/triage", json={"payload": "chmod -R 777 /etc"}, headers=hdrs
    )
    assert r_tri.status_code == 200
    assert r_tri.json()["verdict"] == "BLOCK"
