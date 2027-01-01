"""Unit and integration tests for ``aitherd user`` (Phase 1).

Covers:
  1. CLI plugin contract (``register_subcommand(subparsers)``) & systemd user unit
     hardening (``aitherd-user.service``, ``aitherd-a2a-tailnet.service``).
  2. Primary ``user.sock`` (mode ``0600``, parent ``0700``) + kernel ``SO_PEERCRED``
     enforcement + ``sd_notify("READY=1")``.
  3. Strict domain-separated auth across ALL 6 route namespaces (positive AND
     cross-domain rejection tests):
       - ``/agent/*`` (+ ``/chat``, ``/cli/*``): ``X-Aither-Local-Token``, no CORS
       - ``/harness/*``: owner ``Bearer`` OR scoped ``awconnect`` (``AWCONNECT_PATHS``)
       - ``/hub/mcp``: ``X-Aw-Hub-Token`` + hard ``Origin`` 403 + loopback ``Host``
       - ``/context/*`` & ``/events``: ``user.sock`` or
         ``X-Aither-Local-Token`` + hard ``Origin`` 403
       - ``/desktop-ux/*``: strictly ``user.sock`` ONLY (TCP rejected even with tokens!)
       - ``/a2a/*``: ``AITHER_A2A_REQUIRE_TRUST=true`` Ed25519 + replay + narrowed Tailnet forwarder
  4. Headless startup without Hyprland + lazy Hyprland ``socket2`` attachment when present.
  5. Lazy external MCP stdio child process spawn + idle TTL reap.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import socket
import stat
import sys
import time
from pathlib import Path
from typing import Dict, Optional, Tuple

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

AWDK = Path(__file__).resolve().parent.parent
REPO = AWDK.parent
if str(AWDK) not in sys.path:
    sys.path.insert(0, str(AWDK))

from adk.aitherd.user import (  # noqa: E402
    DEFAULT_MCP_BRICKS,
    A2ATailnetForwarder,
    DomainCredentials,
    UserSessionDaemon,
    register_subcommand,
)


async def _raw_http_uds(
    sock_path: Path,
    method: str,
    path: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    body: bytes = b"",
) -> Tuple[int, Dict[str, str], bytes]:
    reader, writer = await asyncio.open_unix_connection(str(sock_path))
    try:
        hdrs = {"Host": "localhost", "Connection": "close", "Content-Length": str(len(body))}
        if headers:
            hdrs.update(headers)
        hdr_block = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
        head = f"{method} {path} HTTP/1.1\r\n{hdr_block}\r\n"
        writer.write(head.encode("iso-8859-1") + body)
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(), timeout=5.0)
    finally:
        writer.close()
        await writer.wait_closed()
    return _parse_http_resp(raw)


async def _raw_http_tcp(
    port: int,
    method: str,
    path: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    body: bytes = b"",
) -> Tuple[int, Dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        hdrs = {
            "Host": f"127.0.0.1:{port}",
            "Connection": "close",
            "Content-Length": str(len(body)),
        }
        if headers:
            hdrs.update(headers)
        hdr_block = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
        head = f"{method} {path} HTTP/1.1\r\n{hdr_block}\r\n"
        writer.write(head.encode("iso-8859-1") + body)
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(), timeout=5.0)
    finally:
        writer.close()
        await writer.wait_closed()
    return _parse_http_resp(raw)


def _parse_http_resp(raw: bytes) -> Tuple[int, Dict[str, str], bytes]:
    head_bytes, _, body = raw.partition(b"\r\n\r\n")
    lines = head_bytes.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    hdrs: Dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    return status, hdrs, body


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_ed25519_keypair() -> Tuple[Ed25519PrivateKey, str]:
    priv = Ed25519PrivateKey.generate()
    pub_hex = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    return priv, pub_hex


# ── 1. CLI Plugin Contract & Systemd User Unit Hardening ─────────────────────


def test_user_cli_plugin_contract_and_units():
    ap = argparse.ArgumentParser(prog="aitherd")
    sub = ap.add_subparsers(dest="cmd", required=True)
    register_subcommand(sub)

    args = ap.parse_args(["user", "serve", "--host", "127.0.0.1", "--port", "10005"])
    assert args.user_action == "serve"
    assert args.host == "127.0.0.1"
    assert args.port == 10005
    assert callable(args.func)

    tail_args = ap.parse_args(["user", "a2a-tailnet", "--check"])
    assert tail_args.user_action == "a2a-tailnet"
    assert tail_args.check is True

    # Non-loopback TCP bind host refused fail-closed
    with pytest.raises(ValueError, match="non-loopback"):
        UserSessionDaemon(bind_host="0.0.0.0")

    # Verify aitherd-user.service directives & AWH007 seccomp deny-list
    # (present in the AitherOS monorepo; absent in the standalone awdk mirror).
    user_unit = REPO / ".DEPLOYMENT" / "standalone" / "bootc" / "awsh" / "aitherd-user.service"
    if user_unit.is_file():
        raw_u = user_unit.read_bytes()
        assert b"\r" not in raw_u
        txt_u = raw_u.decode("utf-8")
        assert "WantedBy=default.target" in txt_u
        assert "PartOf=graphical-session.target" not in txt_u
        assert "After=default.target" not in txt_u
        assert "Type=notify" in txt_u
        assert "WatchdogSec=30s" in txt_u
        assert "NoNewPrivileges=yes" in txt_u
        assert "PrivateTmp=yes" in txt_u
        assert "OOMScoreAdjust=-100" in txt_u
        assert "Environment=PYTHONUSERBASE=/nonexistent" in txt_u
        seccomp = "SystemCallFilter=~@module @reboot @swap @obsolete:ENOSYS @cpu-emulation @raw-io"
        assert seccomp in txt_u
        assert "SystemCallErrorNumber=EPERM" in txt_u
        assert "SystemCallArchitectures=native" in txt_u

    # Verify narrowed aitherd-a2a-tailnet.service
    a2a_unit = (
        REPO
        / ".DEPLOYMENT"
        / "standalone"
        / "bootc"
        / "desktop-hypr"
        / "units"
        / "aitherd-a2a-tailnet.service"
    )
    if a2a_unit.is_file():
        raw_a = a2a_unit.read_bytes()
        assert b"\r" not in raw_a
        txt_a = raw_a.decode("utf-8")
        assert "AITHER_A2A_REQUIRE_TRUST=true" in txt_a
        assert "a2a-tailnet" in txt_a
        assert "After=aitherd-user.service" in txt_a

    # Verify all 8 external MCP stdio bricks are declared
    assert set(DEFAULT_MCP_BRICKS.keys()) == {
        "awm", "awgit", "awrelay", "awgraph", "awdecide", "awfind", "awprism", "awfocus",
    }


# ── 2. user.sock 0600 + SO_PEERCRED + sd_notify ──────────────────────────────


@pytest.mark.asyncio
async def test_user_sock_permissions_peercred_and_sd_notify(tmp_path):
    notify_sock = tmp_path / "notify.sock"
    rx = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    rx.bind(str(notify_sock))
    rx.setblocking(False)

    creds = DomainCredentials.from_home(
        home=tmp_path / "home", env={"AITHER_A2A_REQUIRE_TRUST": "true"}
    )
    sock_path = tmp_path / "run" / "aither" / "user.sock"

    # Reject disallowed UID via SO_PEERCRED
    denied_daemon = UserSessionDaemon(
        socket_path=sock_path,
        creds=creds,
        allowed_uids={os.getuid() + 42424},
        runtime_dir=tmp_path / "run",
        notify_socket=str(notify_sock),
    )
    await denied_daemon.start()
    try:
        assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(sock_path.parent.stat().st_mode) == 0o700
        msgs = []
        while True:
            try:
                msgs.append(rx.recv(4096).decode("utf-8"))
            except BlockingIOError:
                break
        assert "READY=1" in msgs

        st, _h, body = await _raw_http_uds(sock_path, "GET", "/health")
        assert st == 403
        assert json.loads(body)["error"] == "peercred_denied"
    finally:
        await denied_daemon.stop()
        rx.close()


# ── 3. Strict Domain-Separated Auth Across All 6 Route Namespaces ────────────


@pytest.mark.asyncio
async def test_domain_separated_auth_all_six_namespaces(tmp_path):
    trusted_priv, trusted_pub = _make_ed25519_keypair()
    untrusted_priv, untrusted_pub = _make_ed25519_keypair()

    home = tmp_path / "home"
    creds = DomainCredentials.from_home(
        home=home,
        env={
            "AITHER_A2A_REQUIRE_TRUST": "true",
            "AITHER_A2A_TRUSTED_KEYS": trusted_pub,
        },
    )
    creds.ensure_all_tokens()

    # Provision one live scoped awconnect token + one expired awconnect token
    live_awconnect = "awc_live_scoped_token_12345"
    expired_awconnect = "awc_expired_scoped_token_67890"
    creds.harness_principals_path.write_text(
        json.dumps({
            hashlib.sha256(live_awconnect.encode()).hexdigest(): {
                "principal": "awconnect:hlmfknhcfhjjngckfpacgleffckpmphe",
                "label": "awconnect",
                "expires_at": time.time() + 3600,
            },
            hashlib.sha256(expired_awconnect.encode()).hexdigest(): {
                "principal": "awconnect:expired",
                "label": "awconnect",
                "expires_at": time.time() - 60,
            },
        }),
        encoding="utf-8",
    )

    daemon_tok = creds.daemon_token()
    harness_tok = creds.harness_token()
    hub_tok = creds.hub_token()
    assert daemon_tok and harness_tok and hub_tok
    assert len({daemon_tok, harness_tok, hub_tok}) == 3  # Strictly distinct secrets!

    sock_path = tmp_path / "rt" / "aither" / "user.sock"
    compat_port = _free_port()
    daemon = UserSessionDaemon(
        socket_path=sock_path,
        creds=creds,
        compat_ports=[compat_port],
        runtime_dir=tmp_path / "rt",
    )
    await daemon.start()
    try:
        # ── Namespace 1: /agent/* (+ /chat, /cli/*) ──
        st, hdrs, _ = await _raw_http_tcp(
            compat_port, "GET", "/agent/status", headers={"X-Aither-Local-Token": daemon_tok}
        )
        assert st == 200
        assert "access-control-allow-headers" not in hdrs

        st, _, _ = await _raw_http_tcp(
            compat_port, "POST", "/chat", headers={"X-Aither-Local-Token": daemon_tok}
        )
        assert st == 200

        st, _, _ = await _raw_http_tcp(
            compat_port, "POST", "/cli/execute", headers={"X-Aither-Local-Token": daemon_tok}
        )
        assert st == 200

        # Cross-domain tokens & Origin MUST be refused on /agent/*
        assert (await _raw_http_tcp(compat_port, "GET", "/agent/status"))[0] == 401
        assert (await _raw_http_tcp(
            compat_port, "GET", "/agent/status", headers={"Authorization": f"Bearer {harness_tok}"}
        ))[0] == 401
        assert (await _raw_http_tcp(
            compat_port, "GET", "/agent/status", headers={"X-Aither-Local-Token": harness_tok}
        ))[0] == 403
        st_cors, hdrs_cors, _ = await _raw_http_tcp(
            compat_port,
            "GET",
            "/agent/status",
            headers={"X-Aither-Local-Token": daemon_tok, "Origin": "https://aitherium.com"},
        )
        assert st_cors == 403
        assert "access-control-allow-origin" not in hdrs_cors

        # ── Namespace 2: /harness/* ──
        # Owner bearer gets full access
        assert (await _raw_http_tcp(
            compat_port,
            "POST",
            "/harness/sessions/1/input",
            headers={"Authorization": f"Bearer {harness_tok}"},
        ))[0] == 200
        # Scoped awconnect token gets AWCONNECT_PATHS ONLY
        assert (await _raw_http_tcp(
            compat_port,
            "GET",
            "/harness/sessions",
            headers={"Authorization": f"Bearer {live_awconnect}"},
        ))[0] == 200
        assert (await _raw_http_tcp(
            compat_port,
            "POST",
            "/harness/decisions",
            headers={"Authorization": f"Bearer {live_awconnect}"},
        ))[0] == 200
        # Scoped awconnect token DENIED on non-AWCONNECT_PATHS (e.g. PTY input / DELETE)
        st_denied, _, _ = await _raw_http_tcp(
            compat_port,
            "POST",
            "/harness/sessions/1/input",
            headers={"Authorization": f"Bearer {live_awconnect}"},
        )
        assert st_denied == 403
        assert (await _raw_http_tcp(
            compat_port,
            "DELETE",
            "/harness/sessions/1",
            headers={"Authorization": f"Bearer {live_awconnect}"},
        ))[0] == 403
        # Scoped awconnect token DENIED on path traversal bypass attempts!
        assert (await _raw_http_tcp(
            compat_port,
            "GET",
            "/harness/sessions/../cli/execute",
            headers={"Authorization": f"Bearer {live_awconnect}"},
        ))[0] in (400, 403)
        assert (await _raw_http_tcp(
            compat_port,
            "GET",
            "/harness/decisions/%2e%2e/sessions/1/input",
            headers={"Authorization": f"Bearer {live_awconnect}"},
        ))[0] in (400, 403)
        # Expired awconnect token DENIED
        assert (await _raw_http_tcp(
            compat_port,
            "GET",
            "/harness/sessions",
            headers={"Authorization": f"Bearer {expired_awconnect}"},
        ))[0] == 403
        # Cross-domain tokens DENIED on /harness/*
        assert (await _raw_http_tcp(
            compat_port, "GET", "/harness/sessions", headers={"X-Aither-Local-Token": daemon_tok}
        ))[0] == 401
        assert (await _raw_http_tcp(
            compat_port,
            "GET",
            "/harness/sessions",
            headers={"Authorization": f"Bearer {daemon_tok}"},
        ))[0] == 403
        assert (await _raw_http_tcp(
            compat_port, "GET", "/harness/sessions", headers={"Authorization": f"Bearer {hub_tok}"}
        ))[0] == 403

        # ── Namespace 3: /hub/mcp ──
        assert (await _raw_http_tcp(
            compat_port, "GET", "/hub/mcp", headers={"X-Aw-Hub-Token": hub_tok}
        ))[0] == 200
        # Hard 403 on ANY Origin header (even loopback Origin, even with valid hub token!)
        bad_origins = (
            "http://127.0.0.1:3000",
            "https://aitherium.com",
            "https://evil.example",
            "null",
        )
        for origin in bad_origins:
            st_o, _, _ = await _raw_http_tcp(
                compat_port,
                "POST",
                "/hub/mcp",
                headers={"X-Aw-Hub-Token": hub_tok, "Origin": origin},
                body=b'{"jsonrpc":"2.0","id":1}',
            )
            assert st_o == 403, f"expected 403 for Origin={origin!r}"
        # Hard 403 on non-loopback Host header (DNS rebinding guard)
        assert (await _raw_http_tcp(
            compat_port,
            "GET",
            "/hub/mcp",
            headers={"X-Aw-Hub-Token": hub_tok, "Host": "rebound.attacker.invalid:10003"},
        ))[0] == 403
        # Cross-domain tokens DENIED on /hub/mcp
        assert (await _raw_http_tcp(
            compat_port, "GET", "/hub/mcp", headers={"X-Aw-Hub-Token": daemon_tok}
        ))[0] == 403
        assert (await _raw_http_tcp(
            compat_port, "GET", "/hub/mcp", headers={"Authorization": f"Bearer {harness_tok}"}
        ))[0] == 401

        # ── Namespace 4: /context/* & /events ──
        # Allowed over user.sock without token
        assert (await _raw_http_uds(sock_path, "GET", "/context"))[0] == 200
        assert (await _raw_http_uds(sock_path, "GET", "/events"))[0] == 200
        # Allowed over loopback TCP with X-Aither-Local-Token
        assert (await _raw_http_tcp(
            compat_port, "GET", "/context", headers={"X-Aither-Local-Token": daemon_tok}
        ))[0] == 200
        # Denied over loopback TCP without token or with wrong domain token
        assert (await _raw_http_tcp(compat_port, "GET", "/context"))[0] == 401
        assert (await _raw_http_tcp(
            compat_port, "GET", "/context", headers={"X-Aither-Local-Token": hub_tok}
        ))[0] == 403
        # Hard 403 on ANY Origin header on /context/* AND /events (even over user.sock!)
        assert (await _raw_http_uds(
            sock_path, "GET", "/context", headers={"Origin": "http://127.0.0.1:3000"}
        ))[0] == 403
        assert (await _raw_http_tcp(
            compat_port,
            "GET",
            "/events",
            headers={"X-Aither-Local-Token": daemon_tok, "Origin": "https://aitherium.com"},
        ))[0] == 403

        # ── Namespace 5: /desktop-ux/* (strictly user.sock ONLY!) ──
        for action in ("scroll", "voice", "posture", "display"):
            st_ux, _, body_ux = await _raw_http_uds(
                sock_path,
                "POST",
                f"/desktop-ux/{action}",
                body=json.dumps({"delta": 1}).encode("utf-8"),
            )
            assert st_ux == 200
            assert json.loads(body_ux)["action"] == action

        # Invalid action rejected
        assert (await _raw_http_uds(sock_path, "POST", "/desktop-ux/exec", body=b"{}"))[0] == 400

        # TCP loopback MUST BE REFUSED (403) EVEN WITH EVERY VALID TOKEN PRESENT!
        st_tcp_ux, _, body_tcp_ux = await _raw_http_tcp(
            compat_port,
            "POST",
            "/desktop-ux/scroll",
            headers={
                "X-Aither-Local-Token": daemon_tok,
                "Authorization": f"Bearer {harness_tok}",
                "X-Aw-Hub-Token": hub_tok,
            },
            body=b'{"delta":1}',
        )
        assert st_tcp_ux == 403
        assert json.loads(body_tcp_ux)["error"] == "uds_only"

        # ── Namespace 6: /a2a/* (Ed25519 + replay + narrowed Tailnet forwarder) ──
        a2a_body = json.dumps(
            {"method": "ping", "ts": int(time.time()), "nonce": "nonce-001"}
        ).encode("utf-8")
        good_sig = trusted_priv.sign(a2a_body).hex()
        bad_peer_sig = untrusted_priv.sign(a2a_body).hex()

        # Missing signature -> 403; empty signed body missing ts/nonce -> 403
        assert (await _raw_http_tcp(compat_port, "POST", "/a2a/rpc", body=a2a_body))[0] == 403
        empty_sig = trusted_priv.sign(b"").hex()
        assert (await _raw_http_tcp(
            compat_port,
            "POST",
            "/a2a/rpc",
            headers={"X-Public-Key": trusted_pub, "X-Signature": empty_sig},
            body=b"",
        ))[0] == 403
        # Untrusted Ed25519 key -> 403
        assert (await _raw_http_tcp(
            compat_port,
            "POST",
            "/a2a/rpc",
            headers={"X-Public-Key": untrusted_pub, "X-Signature": bad_peer_sig},
            body=a2a_body,
        ))[0] == 403
        # Tampered signature -> 403
        assert (await _raw_http_tcp(
            compat_port,
            "POST",
            "/a2a/rpc",
            headers={"X-Public-Key": trusted_pub, "X-Signature": "00" * 64},
            body=a2a_body,
        ))[0] == 403
        # Valid trusted Ed25519 signature -> 200
        st_a2a, _, body_a2a = await _raw_http_tcp(
            compat_port,
            "POST",
            "/a2a/rpc",
            headers={
                "X-Public-Key": trusted_pub,
                "X-Signature": good_sig,
                "X-Node-ID": "dgx-spark",
            },
            body=a2a_body,
        )
        assert st_a2a == 200
        assert json.loads(body_a2a)["verified"] is True
        # Replaying same nonce -> 403
        assert (await _raw_http_tcp(
            compat_port,
            "POST",
            "/a2a/rpc",
            headers={"X-Public-Key": trusted_pub, "X-Signature": good_sig},
            body=a2a_body,
        ))[0] == 403

        # Narrowed A2ATailnetForwarder: forwards ONLY /a2a/* to user.sock!
        fwd = A2ATailnetForwarder(bind_ip="127.0.0.1", bind_port=0, user_sock=sock_path)
        await fwd.start()
        try:
            a2a_body2 = json.dumps(
                {"method": "hello", "ts": int(time.time()), "nonce": "nonce-002"}
            ).encode("utf-8")
            sig2 = trusted_priv.sign(a2a_body2).hex()
            st_f_ok, _, _ = await _raw_http_tcp(
                fwd.bound_port,
                "POST",
                "/a2a/rpc",
                headers={"X-Public-Key": trusted_pub, "X-Signature": sig2},
                body=a2a_body2,
            )
            assert st_f_ok == 200

            for blocked_path in (
                "/agent/status",
                "/harness/sessions",
                "/hub/mcp",
                "/context",
                "/desktop-ux/scroll",
                "/a2a/../agent/status",
                "/a2a/%2e%2e/desktop-ux/scroll",
                "/a2a/%252e%252e/hub/mcp",
            ):
                st_blk, _, body_blk = await _raw_http_tcp(
                    fwd.bound_port,
                    "GET",
                    blocked_path,
                    headers={"X-Aither-Local-Token": daemon_tok},
                )
                assert st_blk == 403, f"expected 403 on {blocked_path}"
                assert json.loads(body_blk)["error"] == "tailnet_path_forbidden"
        finally:
            await fwd.stop()
    finally:
        await daemon.stop()


# ── 4. Headless Startup Without Hyprland & Lazy Hyprland Attachment ──────────


@pytest.mark.asyncio
async def test_headless_startup_without_hyprland_and_lazy_hypr_attach(tmp_path):
    # Case 1: Headless SSH / linger (no $XDG_RUNTIME_DIR/hypr directory)
    rt_headless = tmp_path / "rt_headless"
    sock_headless = rt_headless / "aither" / "user.sock"
    creds = DomainCredentials.from_home(home=tmp_path / "h1")
    d1 = UserSessionDaemon(socket_path=sock_headless, creds=creds, runtime_dir=rt_headless)
    await d1.start()
    try:
        st, _, body = await _raw_http_uds(sock_headless, "GET", "/context")
        assert st == 200
        snap = json.loads(body)
        assert snap["headless"] is True
        assert snap["hyprland_attached"] is False
    finally:
        await d1.stop()

    # Case 2: Live $XDG_RUNTIME_DIR/hypr/<sig>/.socket2.sock -> lazily attaches!
    rt_hypr = tmp_path / "rt_hypr"
    hypr_sig_dir = rt_hypr / "hypr" / "test-sig-123"
    hypr_sig_dir.mkdir(parents=True)
    sock2 = hypr_sig_dir / ".socket2.sock"

    async def _hypr_emitter(_r, writer):
        writer.write(b"activewindow>>kitty,aither-shell\nworkspace>>2\n")
        await writer.drain()
        await asyncio.sleep(0.5)
        writer.close()

    hypr_srv = await asyncio.start_unix_server(_hypr_emitter, path=str(sock2))
    sock_hypr = rt_hypr / "aither" / "user.sock"
    d2 = UserSessionDaemon(
        socket_path=sock_hypr,
        creds=DomainCredentials.from_home(home=tmp_path / "h2"),
        runtime_dir=rt_hypr,
    )
    await d2.start()
    try:
        deadline = time.monotonic() + 3.0
        snap2 = {}
        while time.monotonic() < deadline:
            st, _, body = await _raw_http_uds(sock_hypr, "GET", "/context")
            assert st == 200
            snap2 = json.loads(body)
            if snap2["state"].get("active_window") == "kitty,aither-shell":
                break
            await asyncio.sleep(0.05)
        assert snap2["hyprland_attached"] is True
        assert snap2["headless"] is False
        assert snap2["state"]["active_window"] == "kitty,aither-shell"
        assert snap2["state"]["workspace"] == "2"
    finally:
        await d2.stop()
        hypr_srv.close()
        await hypr_srv.wait_closed()


# ── 5. Lazy MCP Stdio Child Spawn + Idle TTL Reap ────────────────────────────


@pytest.mark.asyncio
async def test_lazy_mcp_stdio_child_spawn_and_idle_ttl_reap(tmp_path):
    echo_mcp = tmp_path / "fake_mcp_brick.py"
    echo_mcp.write_text(
        "import json, os, sys\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    resp = {\n"
        "        'jsonrpc': '2.0',\n"
        "        'id': req.get('id'),\n"
        "        'result': {\n"
        "            'pid': os.getpid(),\n"
        "            'method': req.get('method'),\n"
        "            'pythonuserbase': os.environ.get('PYTHONUSERBASE', ''),\n"
        "        },\n"
        "    }\n"
        "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )

    creds = DomainCredentials.from_home(home=tmp_path / "home")
    creds.ensure_all_tokens()
    hub_tok = creds.hub_token()
    assert hub_tok is not None

    sock_path = tmp_path / "rt" / "aither" / "user.sock"
    daemon = UserSessionDaemon(
        socket_path=sock_path,
        creds=creds,
        runtime_dir=tmp_path / "rt",
        brick_commands={"awm": (sys.executable, str(echo_mcp))},
        idle_ttl_s=0.25,
    )
    await daemon.start()
    try:
        # ZERO children spawned at daemon startup (strictly lazy!)
        assert daemon.mcp_pool.active_children() == {}

        # First /hub/mcp call lazily spawns isolated child process
        req1 = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "brick": "awm", "method": "tools/list"}
        ).encode("utf-8")
        st1, _, body1 = await _raw_http_uds(
            sock_path,
            "POST",
            "/hub/mcp",
            headers={"X-Aw-Hub-Token": hub_tok},
            body=req1,
        )
        assert st1 == 200
        res1 = json.loads(body1)["result"]
        child_pid = res1["pid"]
        assert child_pid != os.getpid()
        assert res1["pythonuserbase"] == "/nonexistent"
        assert daemon.mcp_pool.active_children() == {("awm", ""): child_pid}

        # Second call reuses the SAME warm child PID
        req2 = json.dumps(
            {"jsonrpc": "2.0", "id": 2, "brick": "awm", "method": "tools/call"}
        ).encode("utf-8")
        st2, _, body2 = await _raw_http_uds(
            sock_path,
            "POST",
            "/hub/mcp",
            headers={"X-Aw-Hub-Token": hub_tok},
            body=req2,
        )
        assert st2 == 200
        assert json.loads(body2)["result"]["pid"] == child_pid

        # Wait past idle_ttl_s -> background reaper terminates and removes idle child!
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if daemon.mcp_pool.active_children() == {}:
                break
            await asyncio.sleep(0.05)
        assert daemon.mcp_pool.active_children() == {}
    finally:
        await daemon.stop()


# ── 6. Tailnet->UDS Bare-LF Injection, Bind-IP Guard & Header Allowlist ──────


@pytest.mark.asyncio
async def test_tailnet_forwarder_bind_guard_bare_lf_rejection_and_header_stripping(tmp_path):
    sock_path = tmp_path / "record.sock"

    # 1. bind_ip validation refuses 0.0.0.0, ::, and non-Tailnet LAN IPs
    for bad_ip in ("0.0.0.0", "::", "192.168.1.50", "10.0.0.5", "not-an-ip"):
        with pytest.raises(ValueError):
            A2ATailnetForwarder(bind_ip=bad_ip, bind_port=10001, user_sock=sock_path)
    # Tailnet 100.64.0.0/10 and loopback are accepted by validator
    assert A2ATailnetForwarder._validate_bind_ip("100.64.0.3") == "100.64.0.3"
    assert A2ATailnetForwarder._validate_bind_ip("127.0.0.1") == "127.0.0.1"

    # 2. Recording UDS upstream to verify exact forwarded path & stripped headers
    recorded_raw: list[bytes] = []

    async def _uds_recorder(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2.0)
        recorded_raw.append(raw)
        resp = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: 11\r\n"
            b"Connection: close\r\n\r\n"
            b'{"ok":true}'
        )
        writer.write(resp)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    uds_srv = await asyncio.start_unix_server(_uds_recorder, path=str(sock_path))
    fwd = A2ATailnetForwarder(bind_ip="127.0.0.1", bind_port=0, user_sock=sock_path)
    await fwd.start()
    try:
        async def _send_raw_tcp(wire: bytes) -> Tuple[int, bytes]:
            r, w = await asyncio.open_connection("127.0.0.1", fwd.bound_port)
            try:
                w.write(wire)
                await w.drain()
                raw = await asyncio.wait_for(r.read(), timeout=3.0)
            finally:
                w.close()
                await w.wait_closed()
            st, _hdrs, body = _parse_http_resp(raw)
            return st, body

        # Bare \n injection in query string -> hard 400 (never reaches user.sock!)
        st_q, _ = await _send_raw_tcp(
            b"GET /a2a/rpc?a=1\nX-Injected:evil HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        )
        assert st_q == 400
        assert recorded_raw == []

        # Bare \n injection in header value -> hard 400 (never reaches user.sock!)
        st_h, _ = await _send_raw_tcp(
            b"POST /a2a/rpc HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Foo: bar\nX-Evil: 1\r\n\r\n"
        )
        assert st_h == 400
        assert recorded_raw == []

        # Bare \r in header value -> hard 400
        st_r, _ = await _send_raw_tcp(
            b"POST /a2a/rpc HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Foo: bar\rBaz: 1\r\n\r\n"
        )
        assert st_r == 400
        assert recorded_raw == []

        # Valid /a2a/rpc request with sensitive/non-allowlisted headers:
        # forwarder strips Origin, X-Aither-Local-Token, Authorization, X-Aw-Hub-Token, X-Arbitrary!
        st_ok, _ = await _send_raw_tcp(
            b"POST /a2a//rpc HTTP/1.1\r\n"
            b"Host: 100.64.0.3:10001\r\n"
            b"Content-Type: application/json\r\n"
            b"X-Signature: deadbeef\r\n"
            b"X-Public-Key: cafebabe\r\n"
            b"X-Node-ID: spark-1\r\n"
            b"Origin: https://evil.example\r\n"
            b"X-Aither-Local-Token: leaked-daemon-tok\r\n"
            b"Authorization: Bearer leaked-harness-tok\r\n"
            b"X-Aw-Hub-Token: leaked-hub-tok\r\n"
            b"X-Arbitrary: smuggled\r\n"
            b"Content-Length: 2\r\n"
            b"\r\n{}"
        )
        assert st_ok == 200
        assert len(recorded_raw) == 1
        forwarded = recorded_raw[0].decode("iso-8859-1")
        # Normalized path forwarded (/a2a//rpc -> /a2a/rpc)
        assert forwarded.startswith("POST /a2a/rpc HTTP/1.1\r\n")
        # Allowlisted A2A headers preserved
        assert "x-signature: deadbeef" in forwarded.lower()
        assert "x-public-key: cafebabe" in forwarded.lower()
        assert "x-node-id: spark-1" in forwarded.lower()
        # Non-allowlisted headers stripped!
        for stripped in (
            "origin:",
            "x-aither-local-token",
            "authorization:",
            "x-aw-hub-token",
            "x-arbitrary",
            "leaked-daemon-tok",
            "leaked-harness-tok",
            "leaked-hub-tok",
        ):
            assert stripped not in forwarded.lower(), f"header {stripped!r} leaked onto user.sock"
    finally:
        await fwd.stop()
        uds_srv.close()
        await uds_srv.wait_closed()


@pytest.mark.asyncio
async def test_agent_backend_proxy_uses_extended_chat_timeout(tmp_path, monkeypatch):
    """Multi-tool agent /chat turns must not fail at the 15s default loopback proxy timeout."""
    import adk.aitherd.user as user_mod

    seen_timeouts: List[Tuple[str, float]] = []

    def _fake_proxy(*, method, base_url, sub_path, query, headers, body, timeout=15.0):
        seen_timeouts.append((sub_path, float(timeout)))
        return user_mod.HttpResponse.json(200, {"ok": True, "path": sub_path, "timeout": timeout})

    monkeypatch.setattr(user_mod, "_proxy_loopback_http", _fake_proxy)

    sock_path = tmp_path / "rt" / "aither" / "user.sock"
    creds = DomainCredentials.from_home(home=tmp_path / "home")
    daemon = UserSessionDaemon(
        socket_path=sock_path,
        creds=creds,
        runtime_dir=tmp_path / "rt",
        env={
            "AWNIX_AGENT_BACKEND": "http://127.0.0.1:10011",
            "AITHERD_AGENT_CHAT_TIMEOUT_S": "135",
        },
    )
    await daemon.start()
    try:
        tok = creds.daemon_token()
        st_chat, _, body_chat = await _raw_http_uds(
            sock_path,
            "POST",
            "/chat",
            headers={"X-Aither-Local-Token": tok},
            body=b'{"message":"check awdive"}',
        )
        assert st_chat == 200
        assert json.loads(body_chat)["timeout"] == 135.0

        st_status, _, body_status = await _raw_http_uds(
            sock_path,
            "GET",
            "/agent/health",
            headers={"X-Aither-Local-Token": tok},
        )
        assert st_status == 200
        assert json.loads(body_status)["timeout"] == 30.0
        assert seen_timeouts == [("/chat", 135.0), ("/health", 30.0)]
    finally:
        await daemon.stop()
