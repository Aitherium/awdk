"""Unit tests for adk.mesh_ssh — repeatable N×N SSH trust & config sync."""

from __future__ import annotations

import argparse
import base64
import subprocess
from pathlib import Path
from unittest import mock

from adk.mesh_ssh import (
    AUTH_KEYS_BEGIN,
    AUTH_KEYS_END,
    CONFIG_BEGIN,
    CONFIG_END,
    MeshPeer,
    _is_windows_peer,
    _mesh_core_auth_headers,
    _read_aither_auth_bearer,
    _read_env_file_secret,
    _remote_ensure_and_fetch_pubkeys,
    _remote_install_authorized_keys,
    _remote_install_ssh_config,
    _verify_pair,
    check_and_refresh_auth_token,
    merge_authorized_keys,
    parse_tailscale_peers,
    publish_mesh_ssh_keys,
    pull_mesh_ssh_keys,
    render_ssh_config_block,
    sync_mesh_ssh,
    update_ssh_config_text,
)

SAMPLE_STATUS = {
    "Self": {
        "HostName": "desktop-wsl",
        "TailscaleIPs": ["100.64.0.2", "fd7a:115c:a1e0::2"],
        "UserID": 1,
        "OS": "linux",
    },
    "User": {
        "1": {"ID": 1, "LoginName": "aither", "DisplayName": "aither"},
        "2": {"ID": 2, "LoginName": "tenant-tnt-garg-7f4d9a30", "DisplayName": "tenant-tnt-garg-7f4d9a30"},
    },
    "Peer": {
        "p1": {
            "HostName": "dgx-spark",
            "TailscaleIPs": ["100.64.0.1"],
            "Online": True,
            "UserID": 1,
            "OS": "linux",
        },
        "p2": {
            "HostName": "rtx5070-awnix0",
            "TailscaleIPs": ["100.64.0.3"],
            "Online": True,
            "UserID": 1,
            "OS": "linux",
        },
        "p3": {
            "HostName": "garg-jason",
            "TailscaleIPs": ["100.64.0.6"],
            "Online": True,
            "UserID": 2,
            "OS": "linux",
        },
        "p4": {
            "HostName": "offline-box",
            "TailscaleIPs": ["100.64.0.9"],
            "Online": False,
            "UserID": 1,
            "OS": "linux",
        },
    },
}


def test_parse_tailscale_peers_filters_namespace_and_offline():
    self_peer, peers = parse_tailscale_peers(SAMPLE_STATUS)
    assert self_peer.hostname == "desktop-wsl"
    assert self_peer.ip == "100.64.0.2"
    assert self_peer.namespace == "aither"

    hostnames = [p.hostname for p in peers]
    assert hostnames == ["dgx-spark", "rtx5070-awnix0"]
    # External tenant peer and offline peer are excluded by default
    assert "garg-jason" not in hostnames
    assert "offline-box" not in hostnames


def test_parse_tailscale_peers_explicit_wildcard_namespace():
    _, peers = parse_tailscale_peers(SAMPLE_STATUS, namespace="*")
    hostnames = [p.hostname for p in peers]
    assert "garg-jason" in hostnames


def test_merge_authorized_keys_is_idempotent_and_preserves_existing():
    k1 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA user@box1"
    k2 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB user@box2"
    k1_recommented = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA other-comment"

    existing = f"# keep me\n{k1}\n"
    merged, added = merge_authorized_keys(existing, [k1_recommented, k2, "not-a-valid-key"])
    assert added == 1
    assert "# keep me" in merged
    assert k1 in merged
    assert k2 in merged
    assert "not-a-valid-key" not in merged

    # Re-running adds 0 keys
    merged2, added2 = merge_authorized_keys(merged, [k1, k2])
    assert added2 == 0
    assert merged2 == merged


def test_ssh_config_block_prepends_and_replaces_cleanly():
    peers = [
        MeshPeer(hostname="dgx-spark", ip="100.64.0.1", namespace="aither", online=True, ssh_user="wzns"),
        MeshPeer(hostname="rtx5070-awnix0", ip="100.64.0.3", namespace="aither", online=True, ssh_user="wzns"),
    ]
    block = render_ssh_config_block(peers, exclude_hostname="desktop-wsl")
    assert "Host dgx-spark spark" in block
    assert "HostName 100.64.0.1" in block
    assert "Host rtx5070-awnix0 awnix0" in block
    assert "HostName 100.64.0.3" in block

    old_cfg = "Host spark\n    HostName 192.168.1.112\n    User wzns\n"
    updated = update_ssh_config_text(old_cfg, block)
    # Managed block must come BEFORE stale LAN config (first-match-wins)
    assert updated.index(CONFIG_BEGIN) < updated.index("192.168.1.112")
    assert CONFIG_END in updated

    # Second update replaces in-place without duplicating
    updated2 = update_ssh_config_text(updated, block)
    assert updated2.count(CONFIG_BEGIN) == 1
    assert updated2.count(CONFIG_END) == 1


def test_cmd_mesh_ssh_sync_json_dispatch(capsys):
    from adk.cli import cmd_mesh

    fake_report = {
        "ok": True,
        "dry_run": True,
        "namespace": "aither",
        "self": {"hostname": "desktop-wsl", "ip": "100.64.0.2", "ssh_user": "root"},
        "peers": [],
        "reachable_count": 1,
        "keys_in_mesh": 1,
        "sync": [],
        "verify_matrix": [],
        "needs_bootstrap": [],
        "bootstrap_command": "",
    }
    args = argparse.Namespace(
        mesh_command="ssh-sync",
        namespace="",
        peer=[],
        user=[],
        identity="",
        add_key=[],
        port=22,
        no_peer_keys=False,
        no_config=False,
        no_verify=False,
        dry_run=True,
        json=True,
    )
    with mock.patch("adk.mesh_ssh.sync_mesh_ssh", return_value=fake_report):
        rc = cmd_mesh(args)
    assert rc == 0
    assert '"namespace": "aither"' in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Deliverable 1: Fenced key revocation
# ---------------------------------------------------------------------------

def test_merge_authorized_keys_fences_and_revokes_offboarded_peers():
    k_human = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA human@laptop"
    k_peer1 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB wzns@spark"
    k_peer2 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC wzns@offboarded"
    k_peer3 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD wzns@newbox"

    existing = f"# personal keys\n{k_human}\n"
    merged1, added1 = merge_authorized_keys(existing, [k_peer1, k_peer2])
    assert added1 == 2
    assert AUTH_KEYS_BEGIN in merged1
    assert AUTH_KEYS_END in merged1
    assert k_human in merged1
    assert merged1.index(k_human) < merged1.index(AUTH_KEYS_BEGIN)
    assert k_peer1 in merged1
    assert k_peer2 in merged1

    # Next sync: k_peer2 is offboarded, k_peer3 joins
    merged2, added2 = merge_authorized_keys(merged1, [k_peer1, k_peer3])
    assert added2 == 1
    assert "# personal keys" in merged2
    assert k_human in merged2
    assert k_peer1 in merged2
    assert k_peer3 in merged2
    assert k_peer2 not in merged2
    assert merged2.count(AUTH_KEYS_BEGIN) == 1
    assert merged2.count(AUTH_KEYS_END) == 1

    # Revoking all managed peers removes the fence cleanly while preserving human keys
    merged3, added3 = merge_authorized_keys(merged2, [])
    assert added3 == 0
    assert k_human in merged3
    assert "# personal keys" in merged3
    assert k_peer1 not in merged3
    assert k_peer3 not in merged3
    assert AUTH_KEYS_BEGIN not in merged3


def test_remote_install_authorized_keys_writes_on_revocation():
    k_human = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA human@laptop"
    k_stale = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC wzns@stale"
    existing = f"{k_human}\n{AUTH_KEYS_BEGIN}\n{k_stale}\n{AUTH_KEYS_END}\n"

    peer = MeshPeer(
        hostname="dgx-spark",
        ip="100.64.0.1",
        namespace="aither",
        online=True,
        os_name="linux",
        ssh_user="wzns",
    )
    calls: list[tuple[list[str], str | None]] = []

    def fake_run(cmd, *, input_text=None, timeout=15.0):
        calls.append((cmd, input_text))
        if len(calls) == 1:
            return subprocess.CompletedProcess(cmd, 0, stdout=existing, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with mock.patch("adk.mesh_ssh._run", side_effect=fake_run):
        ok, added, detail = _remote_install_authorized_keys(peer, [])

    assert ok is True
    assert added == 0
    assert "pruned" in detail
    assert len(calls) == 2
    written_text = calls[1][1]
    assert written_text is not None
    assert k_human in written_text
    assert k_stale not in written_text


# ---------------------------------------------------------------------------
# Deliverable 2: Zero-touch cold-start key exchange via mesh-core
# ---------------------------------------------------------------------------

def test_publish_and_pull_mesh_ssh_keys_with_fallback(monkeypatch):
    k_self = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA root@self"
    k_cold = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEE wzns@coldstart"

    monkeypatch.setenv("AITHER_INTERNAL_SECRET", "int-secret-xyz")
    monkeypatch.setenv("AITHER_AUTH_TOKEN", "bearer-tok-123")
    monkeypatch.setenv("AITHER_MESH_CORE_URLS", "https://127.0.0.1:8125,https://100.64.0.5:8125")

    seen_calls: list[tuple[str, str, dict | None, dict | None]] = []

    def fake_http(method, url, *, payload=None, headers=None, timeout=3.0):
        seen_calls.append((method, url, payload, headers))
        if "127.0.0.1:8125" in url:
            raise OSError("connection refused")
        if method == "POST":
            return {"ok": True, "keys_published": len(payload["pubkeys"])}
        return {"ok": True, "namespace": "aither", "pubkeys": [k_self, k_cold, "bad-key"]}

    with mock.patch("adk.mesh_ssh._mesh_core_http_json", side_effect=fake_http):
        pub_res = publish_mesh_ssh_keys("aither", "desktop-wsl", [k_self], ip="100.64.0.2")
        pulled, pull_res = pull_mesh_ssh_keys("aither")

    assert pub_res["ok"] is True
    assert pub_res["url"] == "https://100.64.0.5:8125"
    assert pull_res["ok"] is True
    assert pull_res["keys_pulled"] == 2
    assert pulled == [k_self, k_cold]
    # Verify auth headers were sent
    _, _, _, hdrs = seen_calls[0]
    assert hdrs["X-Internal-Key"] == "int-secret-xyz"
    assert hdrs["Authorization"] == "Bearer bearer-tok-123"


def test_mesh_core_key_exchange_is_fail_soft_when_unreachable():
    k_self = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA root@self"
    with mock.patch("adk.mesh_ssh._mesh_core_http_json", side_effect=OSError("unreachable")):
        pub_res = publish_mesh_ssh_keys("aither", "desktop-wsl", [k_self])
        pulled, pull_res = pull_mesh_ssh_keys("aither")

    assert pub_res["ok"] is False
    assert "unreachable" in pub_res["detail"]
    assert pulled == []
    assert pull_res["ok"] is False


def test_sync_mesh_ssh_publishes_and_pulls_from_mesh_core(tmp_path, monkeypatch):
    k_self = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA root@self"
    k_cold = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEE wzns@coldstart"

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    fake_status = {
        "Self": {
            "HostName": "desktop-wsl",
            "TailscaleIPs": ["100.64.0.2"],
            "UserID": 1,
            "OS": "linux",
        },
        "User": {"1": {"ID": 1, "LoginName": "aither"}},
        "Peer": {},
    }

    with (
        mock.patch("adk.mesh_ssh._read_tailscale_status_json", return_value=fake_status),
        mock.patch("adk.mesh_ssh.collect_local_identities", return_value=([tmp_path / ".ssh" / "id_ed25519"], [k_self])),
        mock.patch("adk.mesh_ssh.publish_mesh_ssh_keys", return_value={"ok": True, "url": "https://127.0.0.1:8125", "keys_published": 1}) as mock_pub,
        mock.patch("adk.mesh_ssh.pull_mesh_ssh_keys", return_value=([k_cold], {"ok": True, "url": "https://127.0.0.1:8125", "keys_pulled": 1})) as mock_pull,
    ):
        report = sync_mesh_ssh(verify=False)

    assert report["ok"] is True
    assert report["keys_in_mesh"] == 2
    assert report["mesh_core"]["publish"]["ok"] is True
    assert report["mesh_core"]["pull"]["keys_pulled"] == 1
    mock_pub.assert_called_once()
    mock_pull.assert_called_once()

    ak_text = (tmp_path / ".ssh" / "authorized_keys").read_text(encoding="utf-8")
    assert AUTH_KEYS_BEGIN in ak_text
    assert k_self in ak_text
    assert k_cold in ak_text


# ---------------------------------------------------------------------------
# Deliverable 3: Windows OpenSSH peer support
# ---------------------------------------------------------------------------

def _decode_ps_from_cmd(cmd: list[str]) -> str:
    remote_arg = cmd[-1]
    assert "powershell" in remote_arg.lower()
    assert "-EncodedCommand" in remote_arg
    b64 = remote_arg.split("-EncodedCommand", 1)[1].strip()
    return base64.b64decode(b64).decode("utf-16-le")


def test_windows_peer_detection_and_fetch_pubkeys():
    win_peer = MeshPeer(
        hostname="win-workstation",
        ip="100.64.0.20",
        namespace="aither",
        online=True,
        os_name="Windows",
        ssh_user="wzns",
    )
    linux_peer = MeshPeer(hostname="dgx-spark", ip="100.64.0.1", namespace="aither", online=True, os_name="linux")
    assert _is_windows_peer(win_peer) is True
    assert _is_windows_peer(linux_peer) is False

    k_win = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF wzns@win"
    captured: list[list[str]] = []

    def fake_run(cmd, *, input_text=None, timeout=15.0):
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{k_win}\r\n", stderr="")

    with mock.patch("adk.mesh_ssh._run", side_effect=fake_run):
        keys = _remote_ensure_and_fetch_pubkeys(win_peer, ensure_peer_key=True)

    assert keys == [k_win]
    script = _decode_ps_from_cmd(captured[0])
    assert "$env:USERPROFILE" in script
    assert "id_ed25519" in script


def test_windows_peer_install_authorized_keys_admin_and_non_admin():
    k1 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA wzns@spark"
    win_peer = MeshPeer(
        hostname="win-workstation",
        ip="100.64.0.20",
        namespace="aither",
        online=True,
        os_name="windows",
        ssh_user="AdminUser",
    )

    # Case 1: Admin user -> updates BOTH %USERPROFILE%\.ssh\authorized_keys and administrators_authorized_keys
    admin_calls: list[tuple[str, str | None]] = []

    def fake_run_admin(cmd, *, input_text=None, timeout=12.0):
        script = _decode_ps_from_cmd(cmd)
        admin_calls.append((script, input_text))
        if len(admin_calls) == 1:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if len(admin_calls) == 2:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if len(admin_calls) == 3:
            return subprocess.CompletedProcess(cmd, 0, stdout="AITHER_WIN_ADMIN=1\r\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with mock.patch("adk.mesh_ssh._run", side_effect=fake_run_admin):
        ok, added, detail = _remote_install_authorized_keys(win_peer, [k1])

    assert ok is True
    assert added == 1
    assert len(admin_calls) == 4
    assert "$env:USERPROFILE" in admin_calls[0][0]
    assert "$env:USERPROFILE" in admin_calls[1][0]
    assert AUTH_KEYS_BEGIN in (admin_calls[1][1] or "")
    assert "administrators_authorized_keys" in admin_calls[2][0]
    assert "administrators_authorized_keys" in admin_calls[3][0]
    assert "icacls" in admin_calls[3][0]
    assert k1 in (admin_calls[3][1] or "")

    # Case 2: Non-admin user -> updates only %USERPROFILE%\.ssh\authorized_keys
    non_admin_calls: list[tuple[str, str | None]] = []

    def fake_run_non_admin(cmd, *, input_text=None, timeout=12.0):
        script = _decode_ps_from_cmd(cmd)
        non_admin_calls.append((script, input_text))
        if len(non_admin_calls) == 1:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if len(non_admin_calls) == 2:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="AITHER_WIN_ADMIN=0\r\n", stderr="")

    with mock.patch("adk.mesh_ssh._run", side_effect=fake_run_non_admin):
        ok2, added2, _ = _remote_install_authorized_keys(win_peer, [k1])

    assert ok2 is True
    assert added2 == 1
    assert len(non_admin_calls) == 3


def test_windows_peer_install_ssh_config_and_verify_pair():
    win_peer = MeshPeer(
        hostname="win-workstation",
        ip="100.64.0.20",
        namespace="aither",
        online=True,
        os_name="windows",
        ssh_user="wzns",
    )
    linux_peer = MeshPeer(
        hostname="dgx-spark",
        ip="100.64.0.1",
        namespace="aither",
        online=True,
        os_name="linux",
        ssh_user="wzns",
    )
    block = render_ssh_config_block([linux_peer], exclude_hostname="win-workstation")
    calls: list[tuple[str, str | None]] = []

    def fake_run(cmd, *, input_text=None, timeout=12.0):
        script = _decode_ps_from_cmd(cmd)
        calls.append((script, input_text))
        if len(calls) == 1:
            return subprocess.CompletedProcess(cmd, 0, stdout="Host custom\r\n    HostName 10.0.0.1\r\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with mock.patch("adk.mesh_ssh._run", side_effect=fake_run):
        ok, status = _remote_install_ssh_config(win_peer, block)

    assert ok is True
    assert status == "updated"
    assert len(calls) == 2
    assert ".ssh\\config" in calls[0][0]
    assert "config.aithermesh.tmp" in calls[1][0]
    written_cfg = calls[1][1] or ""
    assert CONFIG_BEGIN in written_cfg
    assert "Host custom" in written_cfg

    # Verify _verify_pair from Windows uses double quotes
    verify_cmds: list[list[str]] = []

    def fake_verify_run(cmd, *, input_text=None, timeout=15.0):
        verify_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="wzns\ndgx-spark\n", stderr="")

    with mock.patch("adk.mesh_ssh._run", side_effect=fake_verify_run):
        res = _verify_pair(win_peer, linux_peer)

    assert res["ok"] is True
    assert '"whoami && hostname"' in verify_cmds[0][-1]


def test_mesh_core_auth_headers_reads_env_file_and_auth_json(tmp_path, monkeypatch):
    monkeypatch.delenv("AITHER_INTERNAL_SECRET", raising=False)
    monkeypatch.delenv("AITHER_MASTER_KEY", raising=False)
    monkeypatch.delenv("AITHER_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("AITHER_MESH_SSH_TOKEN", raising=False)

    env_file = tmp_path / "aitheros-mesh-core.env"
    env_file.write_text('# comment\nAITHER_INTERNAL_SECRET="file-secret-999"\n', encoding="utf-8")
    assert _read_env_file_secret(paths=[env_file]) == "file-secret-999"

    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        '{"active_profile": "prod", "profiles": {"prod": {"access_token": "jwt-abc"}}}',
        encoding="utf-8",
    )
    assert _read_aither_auth_bearer(auth_file=auth_file) == "jwt-abc"

    with (
        mock.patch("adk.mesh_ssh._read_env_file_secret", return_value="file-secret-999"),
        mock.patch("adk.mesh_ssh._read_aither_auth_bearer", return_value="jwt-abc"),
    ):
        hdrs = _mesh_core_auth_headers()
    assert hdrs["X-Internal-Key"] == "file-secret-999"
    assert hdrs["X-Caller-Type"] == "platform"
    assert hdrs["Authorization"] == "Bearer jwt-abc"

    # Fallback to session-bearer when auth.json is absent
    sb_file = tmp_path / "session-bearer"
    sb_file.write_text("opaque-session-tok\n", encoding="utf-8")
    assert _read_aither_auth_bearer(auth_file=tmp_path / "missing.json", session_bearer_file=sb_file) == "opaque-session-tok"


def test_check_and_refresh_auth_token_syncs_session_bearer_and_handles_refresh(tmp_path):
    import json
    import stat

    auth_file = tmp_path / "auth.json"
    sb_file = tmp_path / "session-bearer"

    # 1. Missing auth.json -> fail-soft
    res_missing = check_and_refresh_auth_token(auth_file=auth_file, session_bearer_file=sb_file)
    assert res_missing["ok"] is False
    assert res_missing["status"] == "missing"
    assert res_missing["needs_reauth"] is True

    # 2. Fresh token + drifted session-bearer -> aligns session-bearer (0600)
    auth_file.write_text(
        json.dumps({
            "active_profile": "api.aitherium.com",
            "profiles": {
                "api.aitherium.com": {
                    "access_token": "tok-fresh-123",
                    "expires_at": "2027-01-15T00:00:00Z",
                    "issuer": "https://api.aitherium.com",
                }
            },
        }),
        encoding="utf-8",
    )
    sb_file.write_text("stale-old-token\n", encoding="utf-8")
    now_2026_12 = 1796515200.0  # 2026-12-06T00:00:00Z
    res_fresh = check_and_refresh_auth_token(
        auth_file=auth_file,
        session_bearer_file=sb_file,
        now_ts=now_2026_12,
    )
    assert res_fresh["ok"] is True
    assert res_fresh["status"] == "fresh"
    assert res_fresh["session_bearer_synced"] is True
    assert res_fresh["needs_reauth"] is False
    assert sb_file.read_text(encoding="utf-8").strip() == "tok-fresh-123"
    assert stat.S_IMODE(sb_file.stat().st_mode) == 0o600

    # 3. Expiring soon (<7d) + working refresh_fn -> refreshes both files
    auth_file.write_text(
        json.dumps({
            "active_profile": "api.aitherium.com",
            "profiles": {
                "api.aitherium.com": {
                    "access_token": "tok-expiring",
                    "expires_at": "2026-12-08T00:00:00Z",
                    "issuer": "https://api.aitherium.com",
                }
            },
        }),
        encoding="utf-8",
    )
    res_refreshed = check_and_refresh_auth_token(
        auth_file=auth_file,
        session_bearer_file=sb_file,
        now_ts=now_2026_12,
        refresh_fn=lambda issuer, tok: {
            "access_token": "tok-new-456",
            "expires_at": "2027-02-01T00:00:00Z",
        },
    )
    assert res_refreshed["ok"] is True
    assert res_refreshed["status"] == "refreshed"
    assert res_refreshed["refreshed"] is True
    assert res_refreshed["needs_reauth"] is False
    assert sb_file.read_text(encoding="utf-8").strip() == "tok-new-456"
    saved = json.loads(auth_file.read_text(encoding="utf-8"))
    assert saved["profiles"]["api.aitherium.com"]["access_token"] == "tok-new-456"

    # 4. Expired + offline refresh_fn (returns None) -> fail-soft remediation
    auth_file.write_text(
        json.dumps({
            "active_profile": "api.aitherium.com",
            "profiles": {
                "api.aitherium.com": {
                    "access_token": "tok-expired",
                    "expires_at": "2026-11-01T00:00:00Z",
                }
            },
        }),
        encoding="utf-8",
    )
    res_exp = check_and_refresh_auth_token(
        auth_file=auth_file,
        session_bearer_file=sb_file,
        now_ts=now_2026_12,
        refresh_fn=lambda issuer, tok: None,
    )
    assert res_exp["ok"] is False
    assert res_exp["status"] == "expired"
    assert res_exp["needs_reauth"] is True
    assert "adk login" in res_exp["remediation"]
