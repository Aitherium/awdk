"""Comprehensive tests for the official Native Home-Lab Hub (`adk homelab`) and
pinned-fingerprint `adk pair` enrollment (awdk 4.2.13).

Covers:
  - Hub startup, persistent 0600 hub_key.json, 16-hex SHA-256 fingerprint
  - Private RFC1918/loopback-only access guard (public source IPs rejected with 403)
  - remote_exec strictly OFF by default (/health reports false, /commands returns 403)
  - Pinned one-time `ahlab1:...` join code minting, encoding, and decoding
  - Full `adk pair --join <ahlab1:...>` flow via AITHER_ENROLL_BASE (zero cloud login)
  - Impostor / MITM hub fingerprint mismatch refused BEFORE sending join code
  - Replay of used join code refused; expired join code refused
  - 10 bad join attempts -> 11th attempt rate-limited (429) without disrupting joined devices
  - Device heartbeat + `adk devices list` over AITHER_ENROLL_BASE with zero cloud account
  - `adk homelab remove` immediately revokes device bearer token (heartbeat -> 401)
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import time
from types import SimpleNamespace

import httpx
import pytest


def _isolated_env(tmp_path, monkeypatch):
    """Isolate ~/.aither and ~/.aither/homelab to tmp_path so tests never touch real state."""
    from adk import fleet_enroll

    home = tmp_path / "home"
    aither_dir = home / ".aither"
    homelab_dir = aither_dir / "homelab"
    aither_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AITHER_HOMELAB_DIR", str(homelab_dir))
    monkeypatch.delenv("AITHER_PORTAL_URL", raising=False)
    monkeypatch.delenv("AITHER_NODE_TOKEN", raising=False)
    monkeypatch.setattr(fleet_enroll, "_AITHER_DIR", aither_dir)
    monkeypatch.setattr(fleet_enroll, "_NODE_AUTH_FILE", aither_dir / "node_auth.json")
    monkeypatch.setattr(fleet_enroll, "_AUTH_FILE", aither_dir / "auth.json")
    monkeypatch.setattr(fleet_enroll, "_CONFIG_FILE", aither_dir / "config.json")
    return aither_dir, homelab_dir


def test_hub_startup_key_permissions_private_guard_and_remote_exec_off(tmp_path, monkeypatch):
    from adk.homelab_hub import HomeLabHub, is_private_client_ip

    _aither_dir, hl_dir = _isolated_env(tmp_path, monkeypatch)

    # Public bind host is refused before binding a socket
    with pytest.raises(ValueError, match="refuses public bind host"):
        HomeLabHub(host="8.8.8.8", port=0, base_dir=hl_dir)

    # Private IP guard allows loopback & RFC1918, rejects public & CGNAT/TEST-NET IPs
    assert is_private_client_ip("127.0.0.1") is True
    assert is_private_client_ip("::1") is True
    assert is_private_client_ip("192.168.1.42") is True
    assert is_private_client_ip("10.0.0.5") is True
    assert is_private_client_ip("172.16.0.9") is True
    assert is_private_client_ip("8.8.8.8") is False
    assert is_private_client_ip("1.1.1.1") is False
    assert is_private_client_ip("203.0.113.5") is False
    assert is_private_client_ip("100.64.0.1") is False
    assert is_private_client_ip("0.0.0.0") is False

    hub = HomeLabHub(host="127.0.0.1", port=0, base_dir=hl_dir)
    url = hub.start_background()
    try:
        key_path = hl_dir / "hub_key.json"
        assert key_path.is_file()
        if os.name != "nt":
            assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
        assert len(hub.fingerprint) == 16
        assert all(c in "0123456789abcdef" for c in hub.fingerprint)

        # /health reports matching fingerprint and remote_exec=False
        r = httpx.get(f"{url}/health", timeout=5.0)
        assert r.status_code == 200
        health = r.json()
        assert health["fingerprint"] == hub.fingerprint
        assert health["remote_exec"] is False

        # Public source IP forwarded via X-Forwarded-For is refused with 403
        r_pub = httpx.get(f"{url}/health", headers={"X-Forwarded-For": "8.8.8.8"}, timeout=5.0)
        assert r_pub.status_code == 403

        # Remote command execution endpoints are strictly forbidden
        r_cmd = httpx.post(
            f"{url}/v1/nodes/any-node/commands",
            json={"verb": "upgrade"},
            headers={"Authorization": f"Bearer {hub.owner_token}"},
            timeout=5.0,
        )
        assert r_cmd.status_code == 403
        assert "remote_exec=false" in r_cmd.text
    finally:
        hub.stop()


def test_pinned_join_flow_impostor_refusal_replay_rate_limit_heartbeat_and_revoke(
    tmp_path, monkeypatch, capsys
):
    from adk import devices, enrollment, node_beat, node_pairing
    from adk.homelab_hub import (
        HomeLabHub,
        cmd_homelab,
        decode_join_token,
        is_join_token,
    )

    _aither_dir, hl_dir = _isolated_env(tmp_path, monkeypatch)
    impostor_dir = tmp_path / "impostor-homelab"

    # Keep build_registration fast & deterministic in unit tests
    monkeypatch.setattr(
        enrollment,
        "build_registration",
        lambda nid, **kw: {
            "node_id": nid,
            "hostname": "lab-laptop",
            "platform": "linux",
            "node_class": kw.get("node_class") or "laptop",
            "inference_ready": True,
            "available_models": ["bonsai2-4b"],
            "inference_url": "http://127.0.0.1:8090",
            "inference_kind": "llama-server",
            "gpu_vram_mb": 0,
            "capabilities": [],
        },
    )

    real_hub = HomeLabHub(
        host="127.0.0.1",
        port=0,
        model_url="http://127.0.0.1:8090/v1",
        base_dir=hl_dir,
    )
    impostor_hub = HomeLabHub(
        host="127.0.0.1",
        port=0,
        model_url="http://127.0.0.1:8090/v1",
        base_dir=impostor_dir,
    )
    real_url = real_hub.start_background()
    impostor_url = impostor_hub.start_background()
    try:
        assert real_hub.fingerprint != impostor_hub.fingerprint

        # 1. Mint a pinned one-time join token via `adk homelab add`
        rc_add = cmd_homelab(
            SimpleNamespace(homelab_command="add", ttl=900, hub_url="", json=False)
        )
        assert rc_add == 0
        add_out = capsys.readouterr().out
        assert f"AITHER_ENROLL_BASE={real_url} adk pair --join ahlab1:" in add_out

        # Extract minted ahlab1:... token from printed command
        token = next(word for word in add_out.split() if is_join_token(word))
        decoded = decode_join_token(token)
        assert decoded["hub_url"] == real_url
        assert decoded["fingerprint"] == real_hub.fingerprint

        # 2. MITM / Impostor hub MUST be refused BEFORE sending the join code!
        impostor_claim_hits = []
        orig_claim = impostor_hub.store.claim_join

        def _spy_claim(payload, ip):
            impostor_claim_hits.append(payload)
            return orig_claim(payload, ip)

        monkeypatch.setattr(impostor_hub.store, "claim_join", _spy_claim)
        monkeypatch.setenv("AITHER_ENROLL_BASE", impostor_url)
        rc_mitm = node_pairing.cmd_pair(
            SimpleNamespace(
                code="",
                join=token,
                portal="",
                hub_fingerprint="",
                node_class="laptop",
                no_autostart=True,
                index_files=False,
            )
        )
        assert rc_mitm == 1
        mitm_out = capsys.readouterr().out
        assert "fingerprint mismatch" in mitm_out.lower()
        assert impostor_claim_hits == [], "join code must NEVER be sent to an impostor hub"

        # 3. Real hub pairing via AITHER_ENROLL_BASE succeeds with the SAME unspent token!
        monkeypatch.setenv("AITHER_ENROLL_BASE", real_url)
        assert node_beat.default_identity() == real_url
        rc_ok = node_pairing.cmd_pair(
            SimpleNamespace(
                code="",
                join=token,
                portal="",
                hub_fingerprint="",
                node_class="laptop",
                no_autostart=True,
                index_files=False,
            )
        )
        assert rc_ok == 0
        ok_out = capsys.readouterr().out
        assert "Paired as node" in ok_out

        node_auth = json.loads((_aither_dir / "node_auth.json").read_text(encoding="utf-8"))
        assert node_auth["enroll_base"] == real_url
        assert node_auth["hub_fingerprint"] == real_hub.fingerprint
        assert node_auth["bearer_token"]
        joined_node_id = node_auth["node_id"]
        joined_bearer = node_auth["bearer_token"]

        # 4. Replay of the already-used join token is immediately REFUSED
        replay_res = asyncio.run(
            node_pairing.pair_with_code(
                token,
                real_url,
                node_class="laptop",
                confirm_path=node_pairing.HOMELAB_CLAIM_PATH,
            )
        )
        assert replay_res["paired"] is False
        assert replay_res.get("http_status") == 400

        # 5. Rate limiting: 10 bad join attempts -> 11th attempt (even valid code) gets 429,
        #    WITHOUT disrupting the already-joined device!
        #    Note: the replay above already counted as attempt #1; send 9 more bad attempts.
        fresh = real_hub.store.mint_invite(ttl=900)
        for _ in range(9):
            r_bad = httpx.post(
                f"{real_url}/v1/nodes/pair/claim",
                json={"code": "definitely-wrong-code"},
                timeout=5.0,
            )
            assert r_bad.status_code == 400
        r_11th = httpx.post(
            f"{real_url}/v1/nodes/pair/claim",
            json={"code": fresh["code"]},
            timeout=5.0,
        )
        assert r_11th.status_code == 429

        # Already-joined device heartbeat STILL works while join IP is rate-limited!
        r_hb = httpx.post(
            f"{real_url}/v1/nodes/heartbeat",
            json={
                "node_id": joined_node_id,
                "inference_ready": True,
                "available_models": ["bonsai2-4b"],
            },
            headers={"Authorization": f"Bearer {joined_bearer}"},
            timeout=5.0,
        )
        assert r_hb.status_code == 200
        hb_body = r_hb.json()
        assert hb_body["status"] == "ok"
        assert hb_body["remote_exec"] is False
        assert hb_body["commands"] == []

        # 6. `adk devices list` works over AITHER_ENROLL_BASE with ZERO cloud login
        assert devices.cmd_devices(SimpleNamespace(devices_command="list", json=False)) == 0
        dev_list_out = capsys.readouterr().out
        assert joined_node_id in dev_list_out
        assert "lab-laptop" in dev_list_out

        # `adk homelab status` and `adk homelab list` reflect the joined device
        assert cmd_homelab(SimpleNamespace(homelab_command="status", json=True)) == 0
        st = json.loads(capsys.readouterr().out)
        assert st["running"] is True
        assert st["fingerprint"] == real_hub.fingerprint
        assert st["device_count"] == 1
        assert st["remote_exec"] is False

        assert cmd_homelab(SimpleNamespace(homelab_command="list", json=False)) == 0
        hl_list_out = capsys.readouterr().out
        assert joined_node_id in hl_list_out

        # 7. `adk homelab remove <hostname>` immediately revokes the device token!
        assert (
            cmd_homelab(SimpleNamespace(homelab_command="remove", node_id="lab-laptop", json=False))
            == 0
        )
        rm_out = capsys.readouterr().out
        assert "revoked immediately" in rm_out

        # Revoked device's heartbeat and node list access are immediately rejected with 401
        r_hb_after = httpx.post(
            f"{real_url}/v1/nodes/heartbeat",
            json={"node_id": joined_node_id},
            headers={"Authorization": f"Bearer {joined_bearer}"},
            timeout=5.0,
        )
        assert r_hb_after.status_code == 401
        assert r_hb_after.json().get("status") == "revoked"

        r_list_after = httpx.get(
            f"{real_url}/v1/nodes",
            headers={"Authorization": f"Bearer {joined_bearer}"},
            timeout=5.0,
        )
        assert r_list_after.status_code == 401
    finally:
        real_hub.stop()
        impostor_hub.stop()


def test_expired_join_code_is_refused(tmp_path, monkeypatch):
    from adk.homelab_hub import HomeLabHub

    _aither_dir, hl_dir = _isolated_env(tmp_path, monkeypatch)
    hub = HomeLabHub(host="127.0.0.1", port=0, base_dir=hl_dir)
    url = hub.start_background()
    try:
        inv = hub.store.mint_invite(ttl=60)
        # Force expiry in store
        for rec in hub.store._invites.values():
            rec["expires_epoch"] = time.time() - 5.0
        hub.store._save_state()

        r = httpx.post(
            f"{url}/v1/nodes/pair/claim",
            json={"code": inv["code"]},
            timeout=5.0,
        )
        assert r.status_code == 400
        assert "expired" in r.json().get("detail", "").lower()
    finally:
        hub.stop()
