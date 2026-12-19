"""Tests for ``adk mesh roster`` and fail-closed ``adk desk gate``."""

from __future__ import annotations

import json

from adk.commands.roster_gate import (
    DeskGatePolicy,
    build_mesh_roster,
    evaluate_remote_desk_request,
    load_desk_gate,
    save_desk_gate,
)
from adk.desk_bridge import DeskBridgeClient


def test_desk_gate_fails_closed_by_default(tmp_path):
    cfg = tmp_path / "desk_gate.yaml"
    pol = load_desk_gate(cfg)
    assert not pol.enabled
    assert pol.require_decision_card

    verdict = evaluate_remote_desk_request("dgx-spark", "snip.region", policy=pol)
    assert not verdict["allowed"]
    assert not verdict["requires_card"]


def test_desk_gate_requires_decision_card_and_enforces_allowlists(tmp_path):
    cfg = tmp_path / "desk_gate.yaml"
    pol = DeskGatePolicy(
        enabled=True,
        require_decision_card=True,
        allowed_peers=["dgx-spark", "onyx-zero"],
        allowed_commands=["snip.*", "fleet.status"],
    )
    save_desk_gate(pol, cfg)
    reloaded = load_desk_gate(cfg)
    assert reloaded == pol

    # Unlisted peer rejected
    v1 = evaluate_remote_desk_request("stranger", "snip.region", has_decision_grant=True, policy=reloaded)
    assert not v1["allowed"]

    # Unlisted command rejected
    v2 = evaluate_remote_desk_request("dgx-spark", "shell.exec", has_decision_grant=True, policy=reloaded)
    assert not v2["allowed"]

    # Allowed peer+command without Decision Card -> requires_card=True
    v3 = evaluate_remote_desk_request("dgx-spark", "snip.region", has_decision_grant=False, policy=reloaded)
    assert not v3["allowed"]
    assert v3["requires_card"]

    # Allowed peer+command WITH Decision Card grant -> allowed
    v4 = evaluate_remote_desk_request("dgx-spark", "snip.region", has_decision_grant=True, policy=reloaded)
    assert v4["allowed"]


def test_mesh_roster_formats_handles_and_gate_state(tmp_path):
    cfg = tmp_path / "desk_gate.yaml"
    save_desk_gate(DeskGatePolicy(enabled=True, require_decision_card=True), cfg)
    data = build_mesh_roster(
        relay_room="#ops",
        gate_path=cfg,
        peers_override=[
            {"node_id": "DESKTOP-5090", "overlay_ip": "100.64.0.2", "online": True, "role": "self"},
            {"node_id": "dgx-spark", "overlay_ip": "100.64.0.1", "online": True, "role": "mesh-peer"},
            {"node_id": "onyx-zero", "overlay_ip": "100.64.0.3", "online": False, "role": "mesh-peer"},
        ],
    )
    assert data["ok"]
    assert data["online_count"] == 2
    assert data["total_count"] == 3
    handles = {r["handle"]: r for r in data["roster"]}
    assert handles["@desktop-5090"]["desk_gate"] == "on+card"
    assert handles["@dgx-spark"]["online"] is True
    assert handles["@onyx-zero"]["online"] is False


def _make_remote_client(responses):
    calls = []

    def transport(method, url, body, timeout, extra_headers=None):
        calls.append({
            "method": method,
            "url": url,
            "body": body,
            "timeout": timeout,
            "extra_headers": dict(extra_headers or {}),
        })
        nxt = responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    client = DeskBridgeClient(
        url="http://127.0.0.1:47931",
        transport=transport,
        fallback_cmd="",
        sleep=lambda s: None,
    )
    return client, calls


def test_call_remote_command_denied_when_gate_off_makes_no_http_call(tmp_path):
    cfg = tmp_path / "desk_gate.yaml"
    client, calls = _make_remote_client([(200, json.dumps({"ok": True}))])

    rc, doc = client.call_remote_command(
        "dgx-spark",
        "snip.region",
        grant_token="grant-abc",
        gate_path=cfg,
    )
    assert rc == 1
    assert doc["ok"] is False
    assert doc["allowed"] is False
    assert doc["requires_card"] is False
    assert "gate is off" in doc["error"]
    assert calls == []


def test_call_remote_command_requires_card_when_grant_missing(tmp_path):
    cfg = tmp_path / "desk_gate.yaml"
    save_desk_gate(
        DeskGatePolicy(
            enabled=True,
            require_decision_card=True,
            allowed_peers=["dgx-spark"],
            allowed_commands=["snip.*"],
        ),
        cfg,
    )
    client, calls = _make_remote_client([(200, json.dumps({"ok": True}))])

    rc, doc = client.call_remote_command(
        "dgx-spark",
        "snip.region",
        grant_token="   ",
        gate_path=cfg,
    )
    assert rc == 1
    assert doc["ok"] is False
    assert doc["allowed"] is False
    assert doc["requires_card"] is True
    assert "X-A2A-Grant" in doc["error"]
    assert calls == []


def test_call_remote_command_allowed_forwards_a2a_headers(tmp_path):
    cfg = tmp_path / "desk_gate.yaml"
    save_desk_gate(
        DeskGatePolicy(
            enabled=True,
            require_decision_card=True,
            allowed_peers=["dgx-spark"],
            allowed_commands=["snip.*"],
        ),
        cfg,
    )
    client, calls = _make_remote_client([
        (200, json.dumps({"ok": True, "id": "snip.region"})),
    ])

    rc, doc = client.call_remote_command(
        "dgx-spark",
        "snip.region",
        arg="top-left",
        grant_token="grant-signed-999",
        gate_path=cfg,
    )
    assert rc == 0
    assert doc["ok"] is True
    assert len(calls) == 1
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == "http://127.0.0.1:47931/commands/run"
    assert json.loads(calls[0]["body"]) == {"id": "snip.region", "arg": "top-left"}
    assert calls[0]["extra_headers"] == {
        "X-A2A-Peer": "dgx-spark",
        "X-A2A-Grant": "grant-signed-999",
    }
