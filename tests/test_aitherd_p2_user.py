"""Phase 2 Track B tests for ``aitherd-user`` absorbed subsystems & rollback units.

Verifies:
  1. In-process ``ContextBus`` -> ``UserExecd`` delivery with zero ``:9447`` TCP
     binding, SQLite WAL persistence in ``execd-state.sqlite``, ``AttentionGovernor``
     deferral & auto-flush, ``MailCore :8202`` default URL, and hard ``Origin`` 403.
  2. ``AwriseClock`` monotonic tick loop spawning detached child processes
     (``start_new_session=True``), preserving ``--detach``, enforcing single-flight,
     and skipping network wakes under ``AITHER_OFFLINE=1``.
  3. ``UserRCManager`` strict opt-in gate (silent when ``AITHER_OFFLINE=1`` OR
     ``~/.aither/auth.json`` missing/empty), ``GET /rc/status`` (owner + scoped
     ``awconnect`` + ``user.sock``), and strictly owner-only ``POST /rc/off``.
  4. Consolidated RC1 UI routes ``/ui/console/*``, ``/ui/strata/*``, ``/ui/mission/*``
     retiring ``:9444``/``:9445``/``:9446``: auth + hard ``Origin``/``Host`` 403,
     wire-level preservation of ``Set-Cookie`` ``Secure`` flags, strata root &
     symlink containment, and zero Tailnet leakage through ``A2ATailnetForwarder``.
  5. Public-lane cleanliness: Python 3.10+ AST and zero hardcoded personal paths
     across ``adk/aitherd/user*.py``.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import socket
import stat
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

from adk.aitherd.user import (
    A2ATailnetForwarder,
    DomainCredentials,
    UserSessionDaemon,
)
from adk.aitherd.user_awrise import AwriseClock, WakeSpec
from adk.aitherd.user_context import RETIRED_CONTEXTD_PORT
from adk.aitherd.user_execd import DEFAULT_MAIL_URL, ExecStateStore
from adk.aitherd.user_ui import RETIRED_UI_PORTS, preserve_set_cookie_headers

AWDK_AITHERD_DIR = Path(__file__).resolve().parents[1] / "adk" / "aitherd"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def _raw_http_exchange(
    *,
    uds_path: Optional[Path] = None,
    tcp_port: Optional[int] = None,
    method: str = "GET",
    path: str = "/health",
    headers: Optional[Dict[str, str]] = None,
    body: bytes = b"",
) -> Tuple[int, List[Tuple[str, str]], bytes]:
    """Perform a real HTTP/1.1 request and return ``(status, raw_header_pairs, body)``."""
    if uds_path is not None:
        reader, writer = await asyncio.open_unix_connection(str(uds_path))
    else:
        assert tcp_port is not None
        reader, writer = await asyncio.open_connection("127.0.0.1", tcp_port)
    try:
        hdrs: Dict[str, str] = {"Host": f"127.0.0.1:{tcp_port}" if tcp_port else "localhost"}
        if headers:
            hdrs.update(headers)
        if body and not any(k.lower() == "content-length" for k in hdrs):
            hdrs["Content-Length"] = str(len(body))
        lines = [f"{method} {path} HTTP/1.1"]
        for k, v in hdrs.items():
            lines.append(f"{k}: {v}")
        wire = ("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1") + body
        writer.write(wire)
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(), timeout=10.0)
    finally:
        writer.close()
        await writer.wait_closed()
    head, _, resp_body = raw.partition(b"\r\n\r\n")
    head_lines = head.decode("iso-8859-1").split("\r\n")
    status = int(head_lines[0].split(" ", 2)[1])
    pairs: List[Tuple[str, str]] = []
    for line in head_lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            pairs.append((k.strip(), v.strip()))
    return status, pairs, resp_body


def _write_awconnect_token(
    creds: DomainCredentials, token: str, *, paths: Optional[List[str]] = None
) -> None:
    creds.harness_principals_path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    entry: Dict[str, object] = {
        "principal": "awconnect:ext-test",
        "label": "awconnect",
        "expires_at": time.time() + 3600,
    }
    if paths is not None:
        entry["paths"] = paths
    creds.harness_principals_path.write_text(json.dumps({digest: entry}), encoding="utf-8")


# ── 1. In-process ContextBus + Execd SQLite WAL + AttentionGovernor + MailCore :8202 ──


@pytest.mark.asyncio
async def test_inprocess_context_execd_wal_attention_and_mail_8202(tmp_path: Path) -> None:
    home = tmp_path / "home"
    runtime_dir = tmp_path / "run"
    sock = runtime_dir / "aither" / "user.sock"
    port = _free_port()
    env = {"AITHER_OFFLINE": "1"}
    creds = DomainCredentials.from_home(home=home, env=env)

    polled_urls: List[str] = []

    def fake_mail_fetcher(url: str) -> List[Dict[str, str]]:
        polled_urls.append(url)
        return [
            {
                "message_id": "mail-8202-1",
                "title": "Architecture Review",
                "sender": "cto@example.com",
            }
        ]

    daemon = UserSessionDaemon(
        socket_path=sock,
        creds=creds,
        compat_ports=[port],
        runtime_dir=runtime_dir,
        home=home,
        env=env,
        mail_fetcher=fake_mail_fetcher,
        enable_execd_mail_poll=False,
        enable_awrise=False,
        enable_rc=False,
    )
    await daemon.start()
    try:
        # Headless without Hyprland and zero retired ports bound
        assert daemon.context_bus.hyprland_attached is False
        assert daemon.bound_tcp_ports == [port]
        assert RETIRED_CONTEXTD_PORT == 9447
        assert RETIRED_CONTEXTD_PORT not in daemon.bound_tcp_ports
        assert RETIRED_UI_PORTS == (9444, 9445, 9446)
        for retired in RETIRED_UI_PORTS:
            assert retired not in daemon.bound_tcp_ports

        # Execd subscribed directly in-process, SQLite WAL mode, MailCore :8202 default
        assert daemon.execd.subscribed is True
        assert daemon.execd.mail_url == DEFAULT_MAIL_URL == "https://127.0.0.1:8202"
        assert daemon.execd.store.journal_mode() == "wal"
        assert stat.S_IMODE(daemon.execd.store.db_path.stat().st_mode) == 0o600

        # GET /context/execd over user.sock
        st, _, body = await _raw_http_exchange(uds_path=sock, path="/context/execd")
        assert st == 200
        execd_doc = json.loads(body.decode("utf-8"))
        assert execd_doc["subscribed_in_process"] is True
        assert execd_doc["journal_mode"] == "wal"
        assert execd_doc["mail_url"] == "https://127.0.0.1:8202"

        # Set fullscreen=1 -> AttentionGovernor defers normal invites, permits critical
        st, _, _ = await _raw_http_exchange(
            uds_path=sock,
            method="POST",
            path="/context/state",
            body=json.dumps({"fullscreen": 1}).encode("utf-8"),
        )
        assert st == 200

        st, _, body = await _raw_http_exchange(uds_path=sock, path="/context/attention")
        assert st == 200
        att = json.loads(body.decode("utf-8"))
        assert att["can_interrupt"] is False
        assert att["reason"] == "fullscreen_active"

        st, _, body = await _raw_http_exchange(
            uds_path=sock, path="/context/attention?urgency=critical"
        )
        assert st == 200
        att_crit = json.loads(body.decode("utf-8"))
        assert att_crit["can_interrupt"] is True
        assert att_crit["reason"] == "critical_override"

        # Publish meeting invite -> delivered in-process to UserExecd and deferred in SQLite WAL
        invite = {
            "type": "mail.meeting_invite",
            "payload": {
                "message_id": "mtg-wal-1",
                "title": "Board Sync",
                "sender": "alice@example.com",
            },
        }
        st, _, _ = await _raw_http_exchange(
            uds_path=sock,
            method="POST",
            path="/context/event",
            body=json.dumps(invite).encode("utf-8"),
        )
        assert st == 200
        assert daemon.execd.events_received == 1
        assert daemon.execd.store.seen_count() == 1
        assert len(daemon.execd.store.pending_deferred_cards()) == 1
        assert len(daemon.execd.cards_delivered) == 0

        # Duplicate invite is skipped via SQLite WAL seen_messages table
        st, _, _ = await _raw_http_exchange(
            uds_path=sock,
            method="POST",
            path="/context/event",
            body=json.dumps(invite).encode("utf-8"),
        )
        assert st == 200
        assert len(daemon.execd.store.pending_deferred_cards()) == 1

        # Clearing fullscreen=0 automatically flushes deferred cards via in-process ContextBus
        st, _, _ = await _raw_http_exchange(
            uds_path=sock,
            method="POST",
            path="/context/state",
            body=json.dumps({"fullscreen": 0}).encode("utf-8"),
        )
        assert st == 200
        assert len(daemon.execd.store.pending_deferred_cards()) == 0
        assert len(daemon.execd.cards_delivered) == 1
        assert daemon.execd.cards_delivered[0]["message_id"] == "mtg-wal-1"

        # MailCore :8202 poll ingests new invite into SQLite WAL and deduplicates on second pass
        res1 = await daemon.execd.poll_mail_once()
        assert polled_urls == ["https://127.0.0.1:8202"]
        assert res1[0]["action"] == "delivered"
        assert res1[0]["message_id"] == "mail-8202-1"
        res2 = await daemon.execd.poll_mail_once()
        assert res2[0]["action"] == "duplicate_skipped"

        # Fresh ExecStateStore reopen confirms durable SQLite WAL persistence
        reopened = ExecStateStore(db_path=daemon.execd.store.db_path)
        assert reopened.journal_mode() == "wal"
        assert reopened.has_seen("mtg-wal-1") is True
        assert reopened.has_seen("mail-8202-1") is True
        assert reopened.seen_count() == 2

        # Hard Origin 403 & strict domain auth on /context/* and /events
        d_tok = creds.daemon_token() or ""
        h_tok = creds.harness_token() or ""
        for ctx_path in ("/context", "/context/attention", "/context/execd", "/events"):
            # TCP with valid token + Origin -> hard 403
            st, _, body = await _raw_http_exchange(
                tcp_port=port,
                path=ctx_path,
                headers={"X-Aither-Local-Token": d_tok, "Origin": "https://evil.example"},
            )
            assert st == 403, f"expected 403 on Origin for {ctx_path}, got {st}"
            assert json.loads(body.decode("utf-8"))["error"] == "origin_forbidden"

            # UDS with Origin -> still hard 403
            st, _, _ = await _raw_http_exchange(
                uds_path=sock,
                path=ctx_path,
                headers={"Origin": "http://localhost:3000"},
            )
            assert st == 403

            # Unauthenticated TCP -> 401
            st, _, _ = await _raw_http_exchange(tcp_port=port, path=ctx_path)
            assert st == 401

            # Cross-domain harness token on /context/* -> 403
            st, _, _ = await _raw_http_exchange(
                tcp_port=port,
                path=ctx_path,
                headers={"X-Aither-Local-Token": h_tok},
            )
            assert st == 403
    finally:
        await daemon.stop()


# ── 2. Awrise monotonic clock, detached child spawn, --detach, AITHER_OFFLINE=1 ──


@pytest.mark.asyncio
async def test_awrise_monotonic_clock_detached_spawn_offline_and_single_flight(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "wake_info.json"
    probe_code = (
        "import json, os, pathlib, time; "
        f"p = pathlib.Path({str(marker)!r}); "
        "p.write_text(json.dumps({"
        "'pid': os.getpid(), 'sid': os.getsid(0), 'pgrp': os.getpgrp(), "
        "'offline': os.environ.get('AITHER_OFFLINE'), "
        "'pyuserbase': os.environ.get('PYTHONUSERBASE'), "
        "'invoker': os.environ.get('AWRISE_INVOKER'), "
        "'detached_env': os.environ.get('AWRISE_DETACHED')"
        "})); "
        "time.sleep(0.35)"
    )

    clock = AwriseClock(
        tick_interval_s=0.08,
        wakes=[
            WakeSpec(
                name="local-probe",
                argv=(sys.executable, "-c", probe_code),
                interval_s=0.05,
                detach=True,
                requires_network=False,
            ),
            WakeSpec(
                name="cloud-sync",
                argv=(sys.executable, "-c", "print('should-not-run-offline')"),
                interval_s=0.05,
                detach=True,
                requires_network=True,
            ),
        ],
        awrise_bin="",
        offline=True,
        env_base={"AITHER_OFFLINE": "1"},
    )

    # Verify --detach preservation on awrise run/wake commands (no duplication)
    assert clock._build_child_argv(
        WakeSpec(name="w1", argv=("/usr/bin/awrise", "run", "brief"), detach=True)
    ) == ("/usr/bin/awrise", "run", "brief", "--detach")
    assert clock._build_child_argv(
        WakeSpec(name="w2", argv=("/usr/bin/awrise", "run", "brief", "--detach"), detach=True)
    ) == ("/usr/bin/awrise", "run", "brief", "--detach")

    # Non-blocking detached tick: returns well before child's 0.35s sleep completes
    t0 = time.monotonic()
    launched = await clock.tick_once()
    elapsed = time.monotonic() - t0
    assert elapsed < 0.25, f"tick_once blocked event loop for {elapsed:.3f}s"

    # AITHER_OFFLINE=1 skipped network wake and spawned ONLY local wake
    assert [r.name for r in launched] == ["local-probe"]
    assert "cloud-sync" in clock.skipped_offline
    assert launched[0].detached is True
    assert launched[0].offline is True

    # Single-flight: second immediate tick while local-probe is still sleeping MUST NOT overlap
    launched_overlap = await clock.tick_once(now_monotonic=time.monotonic() + 10.0)
    assert launched_overlap == []

    # Wait briefly for marker file to be written by detached child
    deadline = time.monotonic() + 3.0
    while not marker.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert marker.exists(), "detached wake child did not write probe marker"

    info = json.loads(marker.read_text(encoding="utf-8"))
    assert info["pid"] == launched[0].pid
    assert info["sid"] == info["pid"], "child must lead its own session (start_new_session=True)"
    assert info["sid"] != os.getsid(0), "child session must be detached from daemon session"
    assert info["offline"] == "1"
    assert info["pyuserbase"] == "/nonexistent"
    assert info["invoker"] == "aitherd-user"
    assert info["detached_env"] == "1"

    # Start monotonic loop briefly and verify clean shutdown
    clock.start(initial_delay_s=0.02)
    await asyncio.sleep(0.12)
    assert clock.tick_count >= 3
    await clock.stop(terminate_children=True)
    assert clock.status()["running"] is False


# ── 3. UserRCManager strict opt-in + GET /rc/status + owner-only POST /rc/off ──


@pytest.mark.asyncio
async def test_user_rc_strict_opt_in_offline_gate_and_owner_only_off_route(tmp_path: Path) -> None:
    rc_cmd = [sys.executable, "-c", "import time; time.sleep(30)"]

    # Case A: AITHER_OFFLINE=1 WITH valid auth.json -> MUST NOT start RC
    home_a = tmp_path / "home_a"
    (home_a / ".aither").mkdir(parents=True)
    (home_a / ".aither" / "auth.json").write_text('{"token":"signed-in"}\n', encoding="utf-8")
    env_a = {"AITHER_OFFLINE": "1"}
    d_a = UserSessionDaemon(
        socket_path=tmp_path / "run_a" / "user.sock",
        creds=DomainCredentials.from_home(home=home_a, env=env_a),
        runtime_dir=tmp_path / "run_a",
        home=home_a,
        env=env_a,
        enable_awrise=False,
        enable_execd=False,
        rc_command=rc_cmd,
    )
    await d_a.start()
    try:
        assert d_a.rc.active is False
        assert d_a.rc.reason == "offline_mode"
        assert d_a.rc.start_attempts == 0
    finally:
        await d_a.stop()

    # Case B: AITHER_OFFLINE=0 WITHOUT valid auth.json -> MUST NOT start RC
    home_b = tmp_path / "home_b"
    (home_b / ".aither").mkdir(parents=True)
    (home_b / ".aither" / "auth.json").write_text("   \n", encoding="utf-8")
    env_b = {"AITHER_OFFLINE": "0"}
    d_b = UserSessionDaemon(
        socket_path=tmp_path / "run_b" / "user.sock",
        creds=DomainCredentials.from_home(home=home_b, env=env_b),
        runtime_dir=tmp_path / "run_b",
        home=home_b,
        env=env_b,
        enable_awrise=False,
        enable_execd=False,
        rc_command=rc_cmd,
    )
    await d_b.start()
    try:
        assert d_b.rc.active is False
        assert d_b.rc.reason == "not_signed_in"
        assert d_b.rc.start_attempts == 0
    finally:
        await d_b.stop()

    # Case C: AITHER_OFFLINE=0 + non-empty auth.json -> starts RC; test /rc/status & /rc/off
    home_c = tmp_path / "home_c"
    (home_c / ".aither").mkdir(parents=True)
    (home_c / ".aither" / "auth.json").write_text(
        '{"access_token":"live-user"}\n', encoding="utf-8"
    )
    env_c = {"AITHER_OFFLINE": "0"}
    creds_c = DomainCredentials.from_home(home=home_c, env=env_c)
    port_c = _free_port()
    sock_c = tmp_path / "run_c" / "user.sock"
    d_c = UserSessionDaemon(
        socket_path=sock_c,
        creds=creds_c,
        compat_ports=[port_c],
        runtime_dir=tmp_path / "run_c",
        home=home_c,
        env=env_c,
        enable_awrise=False,
        enable_execd=False,
        rc_command=rc_cmd,
    )
    await d_c.start()
    try:
        assert d_c.rc.active is True
        child_pid = d_c.rc.status()["pid"]
        assert isinstance(child_pid, int) and child_pid > 0

        owner_tok = creds_c.harness_token() or ""
        daemon_tok = creds_c.daemon_token() or ""
        hub_tok = creds_c.hub_token() or ""
        awconnect_tok = "awconnect-scoped-rc-test-token"
        _write_awconnect_token(creds_c, awconnect_tok)

        # Unauthenticated TCP -> 401
        st, _, _ = await _raw_http_exchange(tcp_port=port_c, path="/rc/status")
        assert st == 401

        # Cross-domain tokens rejected on /rc/status -> 403
        for wrong_tok in (daemon_tok, hub_tok):
            st, _, _ = await _raw_http_exchange(
                tcp_port=port_c,
                path="/rc/status",
                headers={"Authorization": f"Bearer {wrong_tok}"},
            )
            assert st == 403

        # Non-loopback Host header rejected -> 403
        st, _, body = await _raw_http_exchange(
            tcp_port=port_c,
            path="/rc/status",
            headers={"Authorization": f"Bearer {owner_tok}", "Host": "evil.example"},
        )
        assert st == 403
        assert json.loads(body.decode("utf-8"))["error"] == "host_forbidden"

        # Owner bearer on GET /rc/status -> 200 active=True
        st, _, body = await _raw_http_exchange(
            tcp_port=port_c,
            path="/rc/status",
            headers={"Authorization": f"Bearer {owner_tok}"},
        )
        assert st == 200
        doc = json.loads(body.decode("utf-8"))
        assert doc["active"] is True
        assert doc["pid"] == child_pid
        assert doc["principal"] == "owner"

        # Scoped awconnect token on GET /rc/status & GET /harness/rc/status -> 200
        for rc_stat_path in ("/rc/status", "/harness/rc/status"):
            st, _, body = await _raw_http_exchange(
                tcp_port=port_c,
                path=rc_stat_path,
                headers={"Authorization": f"Bearer {awconnect_tok}"},
            )
            assert st == 200, f"expected 200 for scoped awconnect on {rc_stat_path}, got {st}"
            doc = json.loads(body.decode("utf-8"))
            assert doc["active"] is True
            assert doc["scoped"] is True

        # Scoped awconnect token MUST be refused on POST /rc/off & POST /harness/rc/off -> 403
        for rc_off_path in ("/rc/off", "/harness/rc/off"):
            st, _, body = await _raw_http_exchange(
                tcp_port=port_c,
                method="POST",
                path=rc_off_path,
                headers={"Authorization": f"Bearer {awconnect_tok}"},
            )
            assert st == 403, f"scoped awconnect must be denied on {rc_off_path}"
            assert json.loads(body.decode("utf-8"))["error"] == "scope_forbidden"
        assert d_c.rc.active is True

        # Origin header on POST /rc/off & POST /harness/rc/off -> 403 even with owner bearer
        for off_p in ("/rc/off", "/harness/rc/off"):
            st, _, _ = await _raw_http_exchange(
                tcp_port=port_c,
                method="POST",
                path=off_p,
                headers={"Authorization": f"Bearer {owner_tok}", "Origin": "https://evil.example"},
            )
            assert st == 403
        assert d_c.rc.active is True

        # GET /rc/off -> 405 Method Not Allowed
        st, _, _ = await _raw_http_exchange(
            tcp_port=port_c,
            method="GET",
            path="/rc/off",
            headers={"Authorization": f"Bearer {owner_tok}"},
        )
        assert st == 405
        assert d_c.rc.active is True

        # Owner bearer on POST /rc/off -> 200 and terminates real child process
        st, _, body = await _raw_http_exchange(
            tcp_port=port_c,
            method="POST",
            path="/rc/off",
            headers={"Authorization": f"Bearer {owner_tok}"},
        )
        assert st == 200
        off_doc = json.loads(body.decode("utf-8"))
        assert off_doc["active"] is False
        assert off_doc["was_active"] is True
        assert d_c.rc.active is False

        # Restart RC and verify POST /rc/off over user.sock also works
        assert await d_c.rc.maybe_start() is True
        assert d_c.rc.active is True
        st, _, body = await _raw_http_exchange(uds_path=sock_c, method="POST", path="/rc/off")
        assert st == 200
        assert json.loads(body.decode("utf-8"))["active"] is False
        assert d_c.rc.active is False
    finally:
        await d_c.stop()


# ── 4. Consolidated RC1 UI (/ui/console, /ui/strata, /ui/mission) & Secure cookies ──


@pytest.mark.asyncio
async def test_ui_routes_secure_cookie_preservation_strata_containment_and_auth(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    strata_root = home / "strata_root"
    strata_root.mkdir(parents=True)
    (strata_root / "notes.md").write_text("# Notes\n", encoding="utf-8")
    (strata_root / "docs").mkdir()
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("TOP_SECRET\n", encoding="utf-8")
    (strata_root / "escape_link").symlink_to(tmp_path)

    runtime_dir = tmp_path / "run"
    sock = runtime_dir / "aither" / "user.sock"
    port = _free_port()
    env = {"AITHER_OFFLINE": "1"}
    creds = DomainCredentials.from_home(home=home, env=env)

    # Unit check on preserve_set_cookie_headers: NEVER strips Secure, blocks CRLF injection
    preserved = preserve_set_cookie_headers(
        [
            "aither_session=abc; Path=/; HttpOnly; Secure; SameSite=Strict",
            "bad=1\r\nX-Injected: yes",
            "aither_csrf=def; Path=/; Secure; SameSite=Lax",
        ]
    )
    assert preserved == [
        ("Set-Cookie", "aither_session=abc; Path=/; HttpOnly; Secure; SameSite=Strict"),
        ("Set-Cookie", "aither_csrf=def; Path=/; Secure; SameSite=Lax"),
    ]

    def fake_console_proxy(
        method: str,
        url: str,
        body: bytes,
        req_headers: Dict[str, str],
    ) -> Tuple[int, bytes, str, List[Tuple[str, str]]]:
        return (
            200,
            json.dumps({"ok": True, "proxied_url": url, "method": method}).encode("utf-8"),
            "application/json",
            [
                ("Set-Cookie", "aither_session=tok123; Path=/; HttpOnly; Secure; SameSite=Strict"),
                ("Set-Cookie", "aither_csrf=xyz789; Path=/; Secure; SameSite=Lax"),
                ("X-Upstream-Trace", "ok-trace"),
                # Adversarial upstream framing header must be dropped
                ("Content-Length", "999999"),
            ],
        )

    daemon = UserSessionDaemon(
        socket_path=sock,
        creds=creds,
        compat_ports=[port],
        runtime_dir=runtime_dir,
        home=home,
        env=env,
        strata_root=strata_root,
        console_backend="https://127.0.0.1:9443",
        console_proxy_fn=fake_console_proxy,
        enable_awrise=False,
        enable_rc=False,
    )
    await daemon.start()
    try:
        d_tok = creds.daemon_token() or ""
        h_tok = creds.harness_token() or ""
        hub_tok = creds.hub_token() or ""

        # Auth & Origin/Host enforcement on all /ui/* surfaces
        for ui_path in ("/ui", "/ui/console/", "/ui/strata/api/list", "/ui/mission/api/status"):
            # Unauthenticated TCP -> 401
            st, _, _ = await _raw_http_exchange(tcp_port=port, path=ui_path)
            assert st == 401

            # Cross-domain tokens rejected -> 403
            for wrong in (h_tok, hub_tok):
                st, _, _ = await _raw_http_exchange(
                    tcp_port=port,
                    path=ui_path,
                    headers={"X-Aither-Local-Token": wrong},
                )
                assert st == 403

            # Hard Origin 403 on TCP even with valid token
            st, _, body = await _raw_http_exchange(
                tcp_port=port,
                path=ui_path,
                headers={"X-Aither-Local-Token": d_tok, "Origin": "https://evil.example"},
            )
            assert st == 403
            assert json.loads(body.decode("utf-8"))["error"] == "origin_forbidden"

            # Hard Origin 403 on user.sock too
            st, _, _ = await _raw_http_exchange(
                uds_path=sock,
                path=ui_path,
                headers={"Origin": "https://evil.example"},
            )
            assert st == 403

            # Non-loopback Host rejected -> 403
            st, _, body = await _raw_http_exchange(
                tcp_port=port,
                path=ui_path,
                headers={"X-Aither-Local-Token": d_tok, "Host": "attacker.example"},
            )
            assert st == 403
            assert json.loads(body.decode("utf-8"))["error"] == "host_forbidden"

        # /ui/console/console-api/* preserves BOTH Set-Cookie headers WITH ; Secure intact!
        st, hdr_pairs, body = await _raw_http_exchange(
            tcp_port=port,
            method="POST",
            path="/ui/console/console-api/auth/login",
            headers={"X-Aither-Local-Token": d_tok},
            body=b'{"user":"op"}',
        )
        assert st == 200
        set_cookies = [v for k, v in hdr_pairs if k.lower() == "set-cookie"]
        assert len(set_cookies) == 2, f"expected 2 Set-Cookie headers on wire, got {set_cookies}"
        assert "aither_session=tok123; Path=/; HttpOnly; Secure; SameSite=Strict" in set_cookies
        assert "aither_csrf=xyz789; Path=/; Secure; SameSite=Lax" in set_cookies
        assert all("; Secure" in c for c in set_cookies)
        # Ensure adversarial upstream Content-Length did not duplicate Content-Length
        cl_headers = [v for k, v in hdr_pairs if k.lower() == "content-length"]
        assert len(cl_headers) == 1
        assert int(cl_headers[0]) == len(body)

        # /ui/console/ & /ui/console/health & /ui/console/api/snapshot
        st, _, body = await _raw_http_exchange(uds_path=sock, path="/ui/console/health")
        assert st == 200
        assert json.loads(body.decode("utf-8"))["retired_port"] == 9444

        st, _, body = await _raw_http_exchange(uds_path=sock, path="/ui/console/api/snapshot")
        assert st == 200
        snap_raw = body.decode("utf-8")
        assert d_tok not in snap_raw and h_tok not in snap_raw and hub_tok not in snap_raw
        snap_doc = json.loads(snap_raw)
        assert snap_doc["runtime"]["execd"]["journal_mode"] == "wal"

        # /ui/strata/* containment (normal list succeeds; traversal & symlink escape -> 403)
        st, _, body = await _raw_http_exchange(uds_path=sock, path="/ui/strata/api/list")
        assert st == 200
        names = [e["name"] for e in json.loads(body.decode("utf-8"))["entries"]]
        assert "notes.md" in names and "docs" in names

        for escape_q in (
            "path=..",
            "path=/etc",
            "path=escape_link",
            "path=docs/../../outside_secret.txt",
        ):
            st, _, body = await _raw_http_exchange(
                uds_path=sock, path=f"/ui/strata/api/list?{escape_q}"
            )
            assert st == 403, f"expected 403 for strata escape {escape_q}, got {st}"
            assert json.loads(body.decode("utf-8"))["error"] == "path_outside_root"

        # /ui/mission/* health & live runtime status (zero token leak)
        st, _, body = await _raw_http_exchange(uds_path=sock, path="/ui/mission/health")
        assert st == 200
        assert json.loads(body.decode("utf-8"))["retired_port"] == 9446

        st, _, body = await _raw_http_exchange(uds_path=sock, path="/ui/mission/api/status")
        assert st == 200
        m_raw = body.decode("utf-8")
        assert d_tok not in m_raw and h_tok not in m_raw and hub_tok not in m_raw
        assert json.loads(m_raw)["surface"] == "ui-mission"

        # Narrowed A2ATailnetForwarder MUST continue blocking /rc/*, /ui/*, /context/*
        fwd = A2ATailnetForwarder(bind_ip="127.0.0.1", bind_port=0, user_sock=sock)
        await fwd.start()
        try:
            for forbidden in (
                "/rc/status",
                "/rc/off",
                "/ui/console/",
                "/ui/strata/api/list",
                "/context/execd",
            ):
                st, _, body = await _raw_http_exchange(tcp_port=fwd.bound_port, path=forbidden)
                assert st == 403, f"Tailnet forwarder leaked {forbidden} with status {st}"
                assert json.loads(body.decode("utf-8"))["error"] == "tailnet_path_forbidden"
        finally:
            await fwd.stop()
    finally:
        await daemon.stop()


# ── 5. Public-lane cleanliness & Python 3.10+ AST check ──────────────────────


def test_zero_hardcoded_user_paths_and_py310_ast() -> None:
    user_files = sorted(AWDK_AITHERD_DIR.glob("user*.py"))
    assert len(user_files) >= 6
    for path in user_files:
        src = path.read_text(encoding="utf-8")
        assert "/home/wzns" not in src, f"hardcoded user path found in {path}"
        ast.parse(src, filename=str(path), feature_version=(3, 10))


# ── 6. Live HTTP backend proxy (real _default_console_proxy) & Hyprland -> Execd ──


@pytest.mark.asyncio
async def test_live_default_console_proxy_302_secure_cookies_and_execd_db_env(
    tmp_path: Path,
) -> None:
    """Exercise real ``_default_console_proxy`` on a real HTTP server returning 302 + Secure."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class _BackendHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            body = json.dumps({"redirect": True, "path": self.path}).encode("utf-8")
            self.send_response(302)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Location", "http://127.0.0.1:1/never-follow-ssrf")
            self.send_header(
                "Set-Cookie", "aither_sid=real123; Path=/; HttpOnly; Secure; SameSite=Strict"
            )
            self.send_header("Set-Cookie", "aither_csrf=real456; Path=/; Secure; SameSite=Lax")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    httpd = HTTPServer(("127.0.0.1", 0), _BackendHandler)
    backend_port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    custom_db = tmp_path / "custom" / "execd.sqlite"
    home = tmp_path / "home"
    runtime_dir = tmp_path / "run"
    sock = runtime_dir / "aither" / "user.sock"
    port = _free_port()
    env = {"AITHER_OFFLINE": "1", "AITHER_EXECD_DB": str(custom_db)}
    creds = DomainCredentials.from_home(home=home, env=env)

    daemon = UserSessionDaemon(
        socket_path=sock,
        creds=creds,
        compat_ports=[port],
        runtime_dir=runtime_dir,
        home=home,
        env=env,
        console_backend=f"http://127.0.0.1:{backend_port}",
        enable_awrise=False,
        enable_rc=False,
    )
    await daemon.start()
    try:
        # AITHER_EXECD_DB env override respected
        assert daemon.execd.store.db_path == custom_db
        assert custom_db.is_file()

        # Real _default_console_proxy preserves 302, Location, and BOTH Secure cookies
        st, hdr_pairs, body = await _raw_http_exchange(
            uds_path=sock,
            method="POST",
            path="/ui/console/console-api/auth/login",
            body=b'{"user":"admin"}',
        )
        assert st == 302
        locs = [v for k, v in hdr_pairs if k.lower() == "location"]
        assert locs == ["http://127.0.0.1:1/never-follow-ssrf"]
        cookies = [v for k, v in hdr_pairs if k.lower() == "set-cookie"]
        assert "aither_sid=real123; Path=/; HttpOnly; Secure; SameSite=Strict" in cookies
        assert "aither_csrf=real456; Path=/; Secure; SameSite=Lax" in cookies
        assert all("; Secure" in c for c in cookies)
        assert json.loads(body.decode("utf-8"))["path"] == "/api/auth/login"
    finally:
        await daemon.stop()
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.asyncio
async def test_awrise_default_wake_caches_next_due_across_ticks(tmp_path: Path) -> None:
    fake_bin = tmp_path / "awrise"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    clock = AwriseClock(
        tick_interval_s=60.0,
        awrise_bin=str(fake_bin),
        offline=True,
        env_base={"AITHER_OFFLINE": "1"},
    )
    t0 = 1000.0
    first = await clock.tick_once(now_monotonic=t0)
    assert [r.name for r in first] == ["awrise-run-due"]
    # Ticking 1s later MUST NOT re-spawn because cached WakeSpec keeps next_due_monotonic
    second = await clock.tick_once(now_monotonic=t0 + 1.0)
    assert second == []
    await clock.stop(terminate_children=True)


# ── 8. Adversarial Regression Suite (all 5 verifier-p1 audit findings) ───────


@pytest.mark.asyncio
async def test_regression_console_backend_ssrf_validation_and_live_host_server_proxy(
    tmp_path: Path,
) -> None:
    """Defect 1: strict loopback validation + live end-to-end proxy against real HostServer."""
    import threading

    from adk.aitherd.host import HostServer, HostSettings
    from adk.aitherd.user_ui import UserUIRouter, validate_loopback_console_backend

    # Fail-closed validation against SSRF, file://, metadata IP, embedded creds, remote hosts
    for bad_url in (
        "file:///etc/passwd",
        "file:///etc",
        "http://169.254.169.254",
        "https://evil.example:9443",
        "http://0.0.0.0:9443",
        "http://user:pass@127.0.0.1:9443",
        "ftp://127.0.0.1:21",
        "http://127.0.0.1:9443?foo=bar",
    ):
        with pytest.raises(ValueError):
            validate_loopback_console_backend(bad_url)
        with pytest.raises(ValueError):
            UserUIRouter(home=tmp_path, console_backend=bad_url)

    # Spin up a REAL adk.aitherd.host.HostServer on loopback HTTP with a fake BrokerClient
    code_path = tmp_path / "console-code"
    code_path.write_text("TESTCODE-9876\n", encoding="utf-8")
    code_path.chmod(0o600)
    setup_marker = tmp_path / "setup.json"
    setup_marker.write_text("{}\n", encoding="utf-8")
    profile_file = tmp_path / "profile"
    profile_file.write_text("desktop\n", encoding="utf-8")

    broker_calls: List[Tuple[str, Dict[str, object]]] = []

    class _FakeBroker:
        def call(
            self,
            verb: str,
            params: Dict[str, object],
            *,
            stdin: Optional[str] = None,
        ) -> Dict[str, object]:
            broker_calls.append((verb, dict(params)))
            return {"ok": True, "status": 200, "verb": verb}

    settings = HostSettings(
        bind="127.0.0.1",
        port=0,
        tls=False,
        setup_marker=str(setup_marker),
        profile_file=str(profile_file),
        setup_code=str(code_path),
        console_token=str(code_path),
        enable_scheduler=False,
    )
    host_srv = HostServer(("127.0.0.1", 0), settings, broker=_FakeBroker())  # type: ignore[arg-type]
    host_port = int(host_srv.server_address[1])
    t = threading.Thread(target=host_srv.serve_forever, daemon=True)
    t.start()

    home = tmp_path / "home"
    runtime_dir = tmp_path / "run"
    sock = runtime_dir / "aither" / "user.sock"
    port = _free_port()
    env = {"AITHER_OFFLINE": "1"}
    creds = DomainCredentials.from_home(home=home, env=env)
    daemon = UserSessionDaemon(
        socket_path=sock,
        creds=creds,
        compat_ports=[port],
        runtime_dir=runtime_dir,
        home=home,
        env=env,
        console_backend=f"http://127.0.0.1:{host_port}",
        enable_awrise=False,
        enable_rc=False,
    )
    await daemon.start()
    try:
        # 1) Login via proxy -> 200 + Set-Cookie session token
        st, hdrs, body = await _raw_http_exchange(
            uds_path=sock,
            method="POST",
            path="/ui/console/console-api/login",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"code": "TESTCODE-9876"}).encode("utf-8"),
        )
        assert st == 200, body.decode("utf-8", "replace")
        set_cookies = [v for k, v in hdrs if k.lower() == "set-cookie"]
        assert len(set_cookies) == 1
        cookie_kv = set_cookies[0].split(";", 1)[0]

        # 2) Cookie-authed mutation WITH X-Awnix-Console: 1 -> 200 (synthesizes same-origin Origin)
        st, _, body = await _raw_http_exchange(
            uds_path=sock,
            method="POST",
            path="/ui/console/console-api/appliance/actions/update-check",
            headers={
                "Content-Type": "application/json",
                "Cookie": cookie_kv,
                "X-Awnix-Console": "1",
            },
            body=b"{}",
        )
        assert st == 200, body.decode("utf-8", "replace")
        assert json.loads(body.decode("utf-8"))["ok"] is True

        # 3) Bearer-authed mutation WITH X-Awnix-Console: 1 -> 200 (forwards Authorization header)
        st, _, body = await _raw_http_exchange(
            uds_path=sock,
            method="POST",
            path="/ui/console/console-api/appliance/actions/update-check",
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer TESTCODE-9876",
                "X-Awnix-Console": "1",
            },
            body=b"{}",
        )
        assert st == 200, body.decode("utf-8", "replace")
        assert len(broker_calls) == 2

        # 4) Missing X-Awnix-Console: 1 STILL returns 403 from real HostServer
        st, _, body = await _raw_http_exchange(
            uds_path=sock,
            method="POST",
            path="/ui/console/console-api/appliance/actions/update-check",
            headers={"Content-Type": "application/json", "Cookie": cookie_kv},
            body=b"{}",
        )
        assert st == 403
        assert "X-Awnix-Console" in body.decode("utf-8")
    finally:
        await daemon.stop()
        host_srv.shutdown()
        host_srv.server_close()


@pytest.mark.asyncio
async def test_regression_context_host_guard_and_state_type_validation(tmp_path: Path) -> None:
    """Defect 2: loopback Host guard on /context/* + strict POST /context/state type checks."""
    from adk.aitherd.user_context import AttentionGovernor

    home = tmp_path / "home"
    runtime_dir = tmp_path / "run"
    sock = runtime_dir / "aither" / "user.sock"
    port = _free_port()
    env = {"AITHER_OFFLINE": "1"}
    creds = DomainCredentials.from_home(home=home, env=env)
    daemon = UserSessionDaemon(
        socket_path=sock,
        creds=creds,
        compat_ports=[port],
        runtime_dir=runtime_dir,
        home=home,
        env=env,
        enable_awrise=False,
        enable_rc=False,
    )
    await daemon.start()
    try:
        d_tok = creds.daemon_token() or ""

        # Non-loopback Host header refused on /context/* & /events -> 403 host_forbidden
        for ctx_p in ("/context", "/context/attention", "/context/execd", "/events"):
            st, _, body = await _raw_http_exchange(
                tcp_port=port,
                path=ctx_p,
                headers={"X-Aither-Local-Token": d_tok, "Host": "evil.example"},
            )
            assert st == 403, f"expected 403 host_forbidden on {ctx_p}, got {st}"
            assert json.loads(body.decode("utf-8"))["error"] == "host_forbidden"

        # Bad field types on POST /context/state -> 400 (never corrupts state into 500 DoS)
        for bad_payload in (
            {"fullscreen": "not-an-int"},
            {"fullscreen": -1},
            {"fullscreen": 1.5},
            {"mic_busy": "yes"},
            {"focus_dwell_s": "nan"},
            {"focus_dwell_s": -5.0},
            {"idle_s": True},
            {"active_window": 12345},
        ):
            st, _, body = await _raw_http_exchange(
                uds_path=sock,
                method="POST",
                path="/context/state",
                body=json.dumps(bad_payload).encode("utf-8"),
            )
            assert st == 400, f"expected 400 for {bad_payload}, got {st}"
            assert json.loads(body.decode("utf-8"))["error"] == "invalid_state"

        # Verify NaN/Infinity JSON also rejected with 400
        st, _, _ = await _raw_http_exchange(
            uds_path=sock,
            method="POST",
            path="/context/state",
            body=b'{"focus_dwell_s": NaN}',
        )
        assert st == 400

        # Every read endpoint remains 200 healthy (zero permanent 500 DoS)
        for ok_p in ("/context", "/context/attention", "/events", "/ui/console/api/snapshot"):
            st, _, _ = await _raw_http_exchange(uds_path=sock, path=ok_p)
            assert st == 200, f"{ok_p} failed with {st}"

        # Defense in depth: AttentionGovernor.evaluate stays fail-safe even if dict mutated directly
        gov = AttentionGovernor()
        res = gov.evaluate(
            {"fullscreen": "corrupt", "focus_dwell_s": float("nan"), "idle_s": float("inf")},
        )
        assert res["ok"] is True
        assert res["can_interrupt"] is True
    finally:
        await daemon.stop()


@pytest.mark.asyncio
async def test_regression_post_startup_hyprland_lazy_attach_and_eof_reset(tmp_path: Path) -> None:
    """Defect 3: post-boot Hyprland attach, idempotent attach, EOF reset, restart re-attach."""
    home = tmp_path / "home"
    runtime_dir = tmp_path / "run"
    sock = runtime_dir / "aither" / "user.sock"
    env = {"AITHER_OFFLINE": "1"}
    creds = DomainCredentials.from_home(home=home, env=env)

    daemon = UserSessionDaemon(
        socket_path=sock,
        creds=creds,
        runtime_dir=runtime_dir,
        home=home,
        env=env,
        enable_awrise=False,
        enable_rc=False,
        hypr_retry_interval_s=0.04,
    )
    await daemon.start()
    server1 = None
    server2 = None
    close1 = asyncio.Event()
    close2 = asyncio.Event()
    try:
        # Starts headless without $XDG_RUNTIME_DIR/hypr
        assert daemon.context_bus.hyprland_attached is False
        assert daemon.context_bus.snapshot()["headless"] is True

        # Hyprland starts AFTER aitherd-user booted
        hypr_sock = runtime_dir / "hypr" / "sig-1" / ".socket2.sock"
        hypr_sock.parent.mkdir(parents=True)
        connected1 = asyncio.Event()

        async def _fake_hypr1(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            try:
                connected1.set()
                w.write(b"fullscreen>>1\nactivewindow>>code,main.py\n")
                await w.drain()
                await close1.wait()
            finally:
                w.close()
                with suppress(OSError):
                    await w.wait_closed()

        server1 = await asyncio.start_unix_server(_fake_hypr1, path=str(hypr_sock))

        # Wait for automatic post-startup lazy attachment
        await asyncio.wait_for(connected1.wait(), timeout=2.0)
        deadline = time.monotonic() + 2.0
        while (
            daemon.context_bus.snapshot()["state"]["fullscreen"] != 1
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.02)
        assert daemon.context_bus.hyprland_attached is True
        assert daemon.context_bus.snapshot()["headless"] is False
        assert daemon.context_bus.snapshot()["state"]["fullscreen"] == 1

        # Re-calling maybe_attach_hyprland while live MUST be idempotent (no leaked duplicate task)
        task_before = daemon.context_bus._hypr_task
        assert await daemon.context_bus.maybe_attach_hyprland() is True
        assert daemon.context_bus._hypr_task is task_before

        # Clean EOF on socket2 MUST reset hyprland_attached=False & headless=True
        hypr_sock.unlink(missing_ok=True)
        close1.set()
        server1.close()
        await asyncio.wait_for(server1.wait_closed(), timeout=2.0)
        server1 = None

        deadline = time.monotonic() + 2.0
        while daemon.context_bus.hyprland_attached and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert daemon.context_bus.hyprland_attached is False
        assert daemon.context_bus.snapshot()["headless"] is True

        # Second Hyprland session appears -> daemon automatically re-attaches
        hypr_sock2 = runtime_dir / "hypr" / "sig-2" / ".socket2.sock"
        hypr_sock2.parent.mkdir(parents=True)
        connected2 = asyncio.Event()

        async def _fake_hypr2(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            try:
                connected2.set()
                w.write(b"workspace>>7\n")
                await w.drain()
                await close2.wait()
            finally:
                w.close()
                with suppress(OSError):
                    await w.wait_closed()

        server2 = await asyncio.start_unix_server(_fake_hypr2, path=str(hypr_sock2))
        await asyncio.wait_for(connected2.wait(), timeout=2.0)
        deadline = time.monotonic() + 2.0
        while (
            daemon.context_bus.snapshot()["state"]["workspace"] != "7"
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.02)
        assert daemon.context_bus.hyprland_attached is True
        assert daemon.context_bus.snapshot()["headless"] is False
        assert daemon.context_bus.snapshot()["state"]["workspace"] == "7"
    finally:
        close1.set()
        close2.set()
        await daemon.stop()
        if server1 is not None:
            server1.close()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(server1.wait_closed(), timeout=2.0)
        if server2 is not None:
            server2.close()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(server2.wait_closed(), timeout=2.0)


@pytest.mark.asyncio
async def test_regression_rc_spawn_oserror_does_not_crash_daemon_and_uses_env(
    tmp_path: Path,
) -> None:
    """Defect 4: missing RC binary sets reason=spawn_failed without crashing start()/READY=1."""
    from adk.aitherd.user_rc import default_rc_argv

    # default_rc_argv respects explicit env dict rather than process os.environ
    fake_adk = tmp_path / "custom-adk"
    fake_adk.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_adk.chmod(0o755)
    argv = default_rc_argv("http://127.0.0.1:10002", env={"AWNIX_RC_SYSTEM_ADK": str(fake_adk)})
    assert argv == (str(fake_adk), "rc", "--harness-url", "http://127.0.0.1:10002")

    # Live daemon start with missing rc_command MUST NOT crash before READY=1
    home = tmp_path / "home"
    (home / ".aither").mkdir(parents=True)
    (home / ".aither" / "auth.json").write_text('{"token":"live"}\n', encoding="utf-8")
    runtime_dir = tmp_path / "run"
    sock = runtime_dir / "aither" / "user.sock"
    notify_path = tmp_path / "notify.sock"
    notify_sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    notify_sock.bind(str(notify_path))
    notify_sock.setblocking(False)

    env = {"AITHER_OFFLINE": "0"}
    daemon = UserSessionDaemon(
        socket_path=sock,
        creds=DomainCredentials.from_home(home=home, env=env),
        runtime_dir=runtime_dir,
        home=home,
        env=env,
        notify_socket=str(notify_path),
        enable_awrise=False,
        enable_execd=False,
        rc_command=["/nonexistent/path/to/adk-rc-binary"],
    )
    await daemon.start()
    try:
        assert daemon.ready_notified is True
        assert daemon.rc.active is False
        assert daemon.rc.reason == "spawn_failed"

        # Verify READY=1 actually arrived on NOTIFY_SOCKET
        datagrams: List[str] = []
        while True:
            try:
                datagrams.append(notify_sock.recv(256).decode("utf-8"))
            except BlockingIOError:
                break
        assert "READY=1" in datagrams

        # Daemon socket is healthy and /rc/status reports spawn_failed cleanly
        st, _, body = await _raw_http_exchange(uds_path=sock, path="/rc/status")
        assert st == 200
        doc = json.loads(body.decode("utf-8"))
        assert doc["active"] is False
        assert doc["reason"] == "spawn_failed"
    finally:
        await daemon.stop()
        notify_sock.close()


def test_regression_execd_store_preserves_shared_parent_and_locks_wal_shm_0600(
    tmp_path: Path,
) -> None:
    """Defect 5: never chmod pre-existing parent dirs; lock down db + -wal + -shm to 0600."""
    import sqlite3

    # 1) Pre-existing shared parent dir (0755) MUST NOT be clobbered to 0700
    shared_dir = tmp_path / "shared_parent"
    shared_dir.mkdir(mode=0o755)
    os.chmod(shared_dir, 0o755)
    assert stat.S_IMODE(shared_dir.stat().st_mode) == 0o755

    db_path = shared_dir / "execd-state.sqlite"
    # Hold a second connection open while ExecStateStore writes so -wal/-shm exist on disk
    old_umask = os.umask(0o022)
    keeper: Optional[sqlite3.Connection] = None
    try:
        store = ExecStateStore(db_path=db_path)
        keeper = sqlite3.connect(str(db_path))
        keeper.execute("SELECT COUNT(*) FROM seen_messages").fetchone()
        store.mark_seen("m-perm-1", "Perm Test", "alice@example.com", "delivered")

        assert stat.S_IMODE(shared_dir.stat().st_mode) == 0o755, (
            "pre-existing parent dir must not be chmodded"
        )
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

        wal = Path(f"{db_path}-wal")
        shm = Path(f"{db_path}-shm")
        assert wal.exists() and shm.exists(), (
            "WAL/SHM sidecars must be materialized while keeper is open"
        )
        assert stat.S_IMODE(wal.stat().st_mode) == 0o600, (
            f"expected -wal 0600, got {oct(wal.stat().st_mode)}"
        )
        assert stat.S_IMODE(shm.stat().st_mode) == 0o600, (
            f"expected -shm 0600, got {oct(shm.stat().st_mode)}"
        )
    finally:
        if keeper is not None:
            keeper.close()
        os.umask(old_umask)

    # 2) Newly created parent dir IS locked down to 0700
    fresh_dir = tmp_path / "fresh_execd_state"
    fresh_store = ExecStateStore(db_path=fresh_dir / "execd-state.sqlite")
    assert stat.S_IMODE(fresh_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(fresh_store.db_path.stat().st_mode) == 0o600
