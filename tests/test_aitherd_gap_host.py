"""Gap-Closure Track G-A tests for ``aitherd`` broker, agent, host, and scheduler.

Covers:
  * Broker child ``AF_INET`` networking while ``BrokerServer`` listens strictly
    on ``AF_UNIX`` (zero TCP/UDP listener).
  * Idempotent CSPRNG ``aitherd agent --init-key`` (mode ``0600``, symlink
    refusal, non-clobbering, zero secret printing).
  * Auto-provisioning of ``setup-code`` and ``token`` (mode ``0600``) on clean
    boot so ``POST /api/login`` never returns ``503``, preserving pre-populated
    files.
  * Real static asset serving from ``static_dir`` (MIME types, security
    headers, ``HEAD``, SPA fallback, strict path-traversal & symlink-escape
    containment, and built-in HTML fallback only when ``index.html`` is absent).
  * ``HostScheduler`` stdlib ``busctl monitor`` and ``gdbus monitor`` D-Bus
    fallbacks triggering ``login1.resume`` and ``nm.online`` without zombies.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import stat
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from adk.aitherd import agent as agent_mod
from adk.aitherd import broker as broker_mod
from adk.aitherd import cli as cli_mod
from adk.aitherd import host as host_mod
from adk.aitherd import scheduler as sched_mod

# --------------------------------------------------------------------------- helpers


def _make_stub_bin(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _start_broker(
    cfg: broker_mod.BrokerConfig,
) -> Tuple[broker_mod.BrokerServer, threading.Thread]:
    srv = broker_mod.BrokerServer(cfg)
    srv.bind()
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t


# ----------------------------------------- 1. Broker AF_UNIX + child AF_INET


class TestBrokerChildNetworkAndUnixOnlyListener:
    def test_broker_child_af_inet_succeeds_while_broker_listens_unix_only(
        self, tmp_path: Path
    ) -> None:
        # Spin up a real local AF_INET TCP echo endpoint for the child CLI to dial.
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(4)
        tcp_port = srv_sock.getsockname()[1]

        def _accept_once() -> None:
            try:
                srv_sock.settimeout(5.0)
                conn, _ = srv_sock.accept()
                with conn:
                    conn.sendall(b"pong-af-inet\n")
            except OSError:
                return

        tcp_thread = threading.Thread(target=_accept_once, daemon=True)
        tcp_thread.start()

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _make_stub_bin(
            bin_dir,
            "awnix-endpoints",
            (
                "import json, socket\n"
                f"s = socket.create_connection(('127.0.0.1', {tcp_port}), timeout=3.0)\n"
                "try:\n"
                "    data = s.recv(64).decode('utf-8').strip()\n"
                "finally:\n"
                "    s.close()\n"
                "print(json.dumps({'ok': True, 'reply': data}))\n"
            ),
        )

        sock_path = str(tmp_path / "broker.sock")
        cfg = broker_mod.BrokerConfig(
            socket_path=sock_path,
            audit_log_path=str(tmp_path / "audit.jsonl"),
            tool_dirs=(str(bin_dir),),
            allowed_uids=frozenset({os.getuid()}),
        )
        broker_srv, broker_t = _start_broker(cfg)
        try:
            assert broker_srv._sock is not None
            assert broker_srv._sock.family == socket.AF_UNIX
            client = broker_mod.BrokerClient(sock_path, timeout=5.0)
            resp = client.call("endpoints.probe")
            assert resp["ok"] is True, f"child AF_INET probe failed: {resp}"
            assert resp["status"] == 200
            assert resp["result"]["reply"] == "pong-af-inet"
        finally:
            broker_srv.shutdown()
            broker_t.join(timeout=2.0)
            srv_sock.close()
            tcp_thread.join(timeout=2.0)


# ----------------------------------------- 2. Agent audit signing key init


class TestAgentAuditKeyInit:
    def test_agent_init_key_provisions_csprng_0600_idempotently_and_refuses_symlink(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        key_file = tmp_path / "etc_aither" / "audit-signing.key"

        old_umask = os.umask(0o077)
        try:
            rc = cli_mod.main(
                ["agent", "--init-key", "--audit-key-file", str(key_file)],
                load_entry_points=False,
            )
        finally:
            os.umask(old_umask)

        assert rc == 0
        assert key_file.is_file()
        assert stat.S_IMODE(os.stat(key_file).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(key_file.parent).st_mode) == 0o755
        secret_val = key_file.read_text(encoding="ascii").strip()
        assert len(secret_val) == 64
        int(secret_val, 16)  # valid 32-byte hex CSPRNG material

        # Secret material must NEVER be printed to stdout/stderr.
        captured = capsys.readouterr()
        assert secret_val not in captured.out
        assert secret_val not in captured.err
        assert "created" in captured.out

        # Re-running --init-key is strictly idempotent (preserves exact key).
        rc2 = cli_mod.main(
            ["agent", "--init-key", "--audit-key-file", str(key_file)],
            load_entry_points=False,
        )
        assert rc2 == 0
        assert key_file.read_text(encoding="ascii").strip() == secret_val
        assert "existing" in capsys.readouterr().out

        # Propagating the generated key works cleanly.
        env: Dict[str, str] = {}
        resolved = agent_mod.propagate_audit_signing_key(str(key_file), environ=env)
        assert resolved == str(key_file)
        assert env["AITHER_AUDIT_SIGNING_KEY"] == secret_val

        # Symlink target is refused fail-closed.
        evil_target = tmp_path / "outside.txt"
        evil_target.write_text("keep\n", encoding="utf-8")
        evil_link = tmp_path / "symlink.key"
        evil_link.symlink_to(evil_target)
        with pytest.raises(ValueError, match="symlink"):
            agent_mod.init_audit_signing_key(str(evil_link))


# ----------------------------------------- 3. Host login code provisioning


class TestHostAuthCodeAutoProvisioning:
    def test_clean_boot_auto_provisions_setup_code_and_token_never_503(
        self, tmp_path: Path
    ) -> None:
        setup_marker = tmp_path / "setup.json"
        setup_code_path = tmp_path / "run_host" / "setup-code"
        console_token_path = tmp_path / "run_host" / "token"

        settings = host_mod.HostSettings(
            broker_socket=str(tmp_path / "no.sock"),
            tls=False,
            bind="127.0.0.1",
            port=0,
            profile_file=str(tmp_path / "no-profile"),
            setup_marker=str(setup_marker),
            setup_code=str(setup_code_path),
            console_token=str(console_token_path),
            static_dir=str(tmp_path / "empty-static"),
            enable_scheduler=False,
            enable_fleet=False,
            enable_endpoint=False,
        )

        old_umask = os.umask(0o077)
        try:
            srv = host_mod.build_host_server(settings, environ={"AWNIX_PROFILE": "airgap"})
        finally:
            os.umask(old_umask)

        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # Both files exist with 0600 mode and 10-char unambiguous codes.
            assert setup_code_path.is_file()
            assert console_token_path.is_file()
            assert stat.S_IMODE(os.stat(setup_code_path).st_mode) == 0o600
            assert stat.S_IMODE(os.stat(console_token_path).st_mode) == 0o600
            setup_code = setup_code_path.read_text(encoding="ascii").strip()
            console_tok = console_token_path.read_text(encoding="ascii").strip()
            assert len(setup_code) == host_mod.CODE_LEN
            assert len(console_tok) == host_mod.CODE_LEN
            assert setup_code != console_tok

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            try:
                # Setup mode login succeeds (200, never 503!).
                body = json.dumps({"code": setup_code}).encode("utf-8")
                conn.request(
                    "POST",
                    "/api/login",
                    body=body,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
                )
                r1 = conn.getresponse()
                d1 = json.loads(r1.read().decode("utf-8"))
                assert r1.status == 200, f"expected 200 login in setup mode, got {r1.status}: {d1}"
                assert d1["ok"] is True and d1["mode"] == "setup"
                assert "aitherd_host=" in (r1.getheader("Set-Cookie") or "")

                # Transition to console mode -> login with auto-provisioned console token succeeds!
                setup_marker.write_text('{"completed": true}\n', encoding="utf-8")
                body2 = json.dumps({"code": console_tok}).encode("utf-8")
                conn.request(
                    "POST",
                    "/api/login",
                    body=body2,
                    headers={
                        "Content-Type": "application/json",
                        "Content-Length": str(len(body2)),
                    },
                )
                r2 = conn.getresponse()
                d2 = json.loads(r2.read().decode("utf-8"))
                assert r2.status == 200, f"expected 200 login in console mode: {d2}"
                assert d2["ok"] is True and d2["mode"] == "console"
            finally:
                conn.close()

            # Re-provisioning preserves existing pre-populated codes verbatim.
            res = host_mod.ensure_host_auth_codes(settings)
            assert res["setup_code"][1] is False
            assert res["console_token"][1] is False
            assert setup_code_path.read_text(encoding="ascii").strip() == setup_code
            assert console_token_path.read_text(encoding="ascii").strip() == console_tok
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)

    def test_ensure_login_code_preserves_existing_and_refuses_symlink(
        self, tmp_path: Path
    ) -> None:
        preset = tmp_path / "preset-code"
        preset.write_text("KEEPME2345\n", encoding="ascii")
        val, created = host_mod.ensure_login_code(str(preset))
        assert val == "KEEPME2345" and created is False

        outside = tmp_path / "outside"
        outside.write_text("secret\n", encoding="ascii")
        link = tmp_path / "sym-code"
        link.symlink_to(outside)
        with pytest.raises(ValueError, match="symlink"):
            host_mod.ensure_login_code(str(link))


# ----------------------------------------- 4. Host static_dir asset serving


class TestHostStaticAssetServing:
    def test_serves_real_static_assets_spa_fallback_and_blocks_traversal(
        self, tmp_path: Path
    ) -> None:
        static_dir = tmp_path / "www"
        assets_dir = static_dir / "assets"
        assets_dir.mkdir(parents=True)
        (static_dir / "index.html").write_text(
            "<!doctype html><html><title>Real Console UI</title></html>\n",
            encoding="utf-8",
        )
        (assets_dir / "app.js").write_text("console.log('aitherd');\n", encoding="utf-8")
        (assets_dir / "style.css").write_text("body { margin: 0; }\n", encoding="utf-8")
        (assets_dir / "logo.svg").write_text("<svg></svg>\n", encoding="utf-8")
        (assets_dir / "font.woff2").write_bytes(b"wOF2fakefont")

        outside_secret = tmp_path / "outside_secret.txt"
        outside_secret.write_text("TOP_SECRET_MUST_NOT_LEAK\n", encoding="utf-8")
        (assets_dir / "escape.txt").symlink_to(outside_secret)

        settings = host_mod.HostSettings(
            broker_socket=str(tmp_path / "no.sock"),
            tls=False,
            bind="127.0.0.1",
            port=0,
            profile_file=str(tmp_path / "no-profile"),
            setup_code=str(tmp_path / "setup-code"),
            console_token=str(tmp_path / "token"),
            static_dir=str(static_dir),
            enable_scheduler=False,
            enable_fleet=False,
            enable_endpoint=False,
        )
        srv = host_mod.build_host_server(settings, environ={"AWNIX_PROFILE": "airgap"})
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            try:
                # /api/health reports static_installed=True
                conn.request("GET", "/api/health")
                rh = conn.getresponse()
                health = json.loads(rh.read().decode("utf-8"))
                assert rh.status == 200 and health["static_installed"] is True

                # GET / serves real index.html with security headers
                conn.request("GET", "/")
                r_idx = conn.getresponse()
                b_idx = r_idx.read()
                assert r_idx.status == 200
                assert b"Real Console UI" in b_idx
                assert r_idx.getheader("Content-Type") == "text/html; charset=utf-8"
                assert r_idx.getheader("X-Content-Type-Options") == "nosniff"
                assert r_idx.getheader("X-Frame-Options") == "DENY"
                assert r_idx.getheader("Referrer-Policy") == "no-referrer"
                assert r_idx.getheader("Cache-Control") == "no-cache"
                assert "default-src 'self'" in (r_idx.getheader("Content-Security-Policy") or "")

                # Static assets with exact MIME types
                for path, want_ct, want_sub in (
                    ("/assets/app.js", "application/javascript; charset=utf-8", b"aitherd"),
                    ("/assets/style.css", "text/css; charset=utf-8", b"margin: 0"),
                    ("/assets/logo.svg", "image/svg+xml", b"<svg>"),
                    ("/assets/font.woff2", "font/woff2", b"wOF2fakefont"),
                ):
                    conn.request("GET", path)
                    ra = conn.getresponse()
                    ba = ra.read()
                    assert ra.status == 200, f"{path} failed: {ra.status}"
                    assert ra.getheader("Content-Type") == want_ct
                    assert ra.getheader("Cache-Control") == "public, max-age=3600"
                    assert want_sub in ba

                # HEAD returns headers + empty body
                conn.request("HEAD", "/assets/app.js")
                rhead = conn.getresponse()
                assert rhead.status == 200
                assert rhead.read() == b""
                assert int(rhead.getheader("Content-Length") or "0") > 0

                # SPA extensionless route falls back to real index.html
                conn.request("GET", "/updates")
                r_spa = conn.getresponse()
                assert r_spa.status == 200
                assert b"Real Console UI" in r_spa.read()

                # Missing API route or missing static asset returns 404 (never index.html)
                for miss in ("/api/nonexistent", "/assets/missing.js"):
                    conn.request("GET", miss)
                    rm = conn.getresponse()
                    rm.read()
                    assert rm.status == 404, f"{miss} should be 404"

                # Traversal & symlink escape attempts all return 404 and leak nothing
                for bad in (
                    "/../outside_secret.txt",
                    "/%2e%2e/outside_secret.txt",
                    "/assets/../../outside_secret.txt",
                    "/assets/escape.txt",
                    "/%2e%2e%2foutside_secret.txt",
                ):
                    conn.request("GET", bad)
                    rb = conn.getresponse()
                    body = rb.read()
                    assert rb.status == 404, f"traversal {bad!r} returned {rb.status}"
                    assert b"TOP_SECRET_MUST_NOT_LEAK" not in body
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)

    def test_falls_back_to_builtin_html_only_when_static_dir_missing(
        self, tmp_path: Path
    ) -> None:
        settings = host_mod.HostSettings(
            broker_socket=str(tmp_path / "no.sock"),
            tls=False,
            bind="127.0.0.1",
            port=0,
            profile_file=str(tmp_path / "no-profile"),
            setup_code=str(tmp_path / "setup-code"),
            console_token=str(tmp_path / "token"),
            static_dir=str(tmp_path / "nonexistent-static"),
            enable_scheduler=False,
            enable_fleet=False,
            enable_endpoint=False,
        )
        srv = host_mod.build_host_server(settings, environ={"AWNIX_PROFILE": "airgap"})
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            try:
                conn.request("GET", "/api/health")
                rh = conn.getresponse()
                assert json.loads(rh.read().decode("utf-8"))["static_installed"] is False

                conn.request("GET", "/")
                r = conn.getresponse()
                body = r.read()
                assert r.status == 200
                assert b"<h1>aitherd host</h1>" in body
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)


# ----------------------------------------- 5. Scheduler busctl + gdbus D-Bus fallbacks


class TestSchedulerDBusMonitorFallbacks:
    def test_parse_busctl_and_gdbus_monitor_lines(self) -> None:
        # busctl --json=short lines
        sleep_false = json.dumps(
            {
                "type": "signal",
                "interface": "org.freedesktop.login1.Manager",
                "member": "PrepareForSleep",
                "payload": {"type": "b", "data": [False]},
            }
        )
        sleep_true = json.dumps(
            {
                "type": "signal",
                "interface": "org.freedesktop.login1.Manager",
                "member": "PrepareForSleep",
                "payload": {"type": "b", "data": [True]},
            }
        )
        nm_online = json.dumps(
            {
                "type": "signal",
                "interface": "org.freedesktop.NetworkManager",
                "member": "StateChanged",
                "payload": {"type": "u", "data": [70]},
            }
        )
        nm_offline = json.dumps(
            {
                "type": "signal",
                "interface": "org.freedesktop.NetworkManager",
                "member": "StateChanged",
                "payload": {"type": "u", "data": [20]},
            }
        )
        assert sched_mod.parse_busctl_monitor_line(sleep_false) == "resume"
        assert sched_mod.parse_busctl_monitor_line(sleep_true) is None
        assert sched_mod.parse_busctl_monitor_line(nm_online) == "online"
        assert sched_mod.parse_busctl_monitor_line(nm_offline) is None

        # gdbus monitor lines
        assert (
            sched_mod.parse_gdbus_monitor_line(
                "/org/freedesktop/login1: org.freedesktop.login1.Manager.PrepareForSleep (false,)"
            )
            == "resume"
        )
        assert (
            sched_mod.parse_gdbus_monitor_line(
                "/org/freedesktop/login1: org.freedesktop.login1.Manager.PrepareForSleep (true,)"
            )
            is None
        )
        assert (
            sched_mod.parse_gdbus_monitor_line(
                "/org/freedesktop/NetworkManager: org.freedesktop.NetworkManager.StateChanged "
                "(uint32 70,)"
            )
            == "online"
        )
        assert (
            sched_mod.parse_gdbus_monitor_line(
                "/org/freedesktop/NetworkManager: org.freedesktop.NetworkManager.StateChanged "
                "(uint32 40,)"
            )
            is None
        )

    def test_host_scheduler_busctl_fallback_dispatches_resume_and_nm_online(
        self, tmp_path: Path
    ) -> None:
        dispatched: List[str] = []
        lock = threading.Lock()
        all_seen = threading.Event()

        class _SpyBroker(broker_mod.BrokerClient):
            def call(
                self,
                verb: str,
                params: Optional[Dict[str, Any]] = None,
                *,
                stdin: Optional[str] = None,
            ) -> Dict[str, Any]:
                with lock:
                    dispatched.append(verb)
                    if {"awpack.sync", "enroll.reconcile"} <= set(dispatched):
                        all_seen.set()
                return {"ok": True, "verb": verb, "status": 200}

        stub_busctl = _make_stub_bin(
            tmp_path,
            "stub-busctl",
            (
                "import json, sys, time\n"
                "time.sleep(0.12)\n"
                "print(json.dumps({'type':'signal','member':'PrepareForSleep',"
                "'payload':{'type':'b','data':[False]}}), flush=True)\n"
                "print(json.dumps({'type':'signal','member':'StateChanged',"
                "'payload':{'type':'u','data':[70]}}), flush=True)\n"
                "time.sleep(30)\n"
            ),
        )

        jobs = [
            sched_mod.ScheduledJob(
                name="awpack-sync",
                verb="awpack.sync",
                interval_seconds=900.0,
                outbound=True,
                dbus_triggers=("login1.resume",),
            ),
            sched_mod.ScheduledJob(
                name="enroll-reconcile",
                verb="enroll.reconcile",
                interval_seconds=900.0,
                outbound=True,
                dbus_triggers=("nm.online",),
            ),
        ]
        sched = sched_mod.HostScheduler(
            _SpyBroker(),
            jobs=jobs,
            profile_file=str(tmp_path / "no-profile"),
            active_file=str(tmp_path / "scheduler.active"),
            environ={},
            coalesce_window_seconds=0.0,
            enable_inotify=False,
            enable_dbus=True,
            dbus_busctl_cmd=[str(stub_busctl)],
            dbus_prefer_busctl=True,
        )
        sched.start()
        try:
            assert sched.status()["dbus_mode"] == "busctl"
            assert all_seen.wait(timeout=4.0), f"expected busctl signals to fire: {dispatched}"
        finally:
            sched.stop()

        assert sched._dbus is None

    def test_dbus_hook_manager_falls_back_from_failing_busctl_to_gdbus(
        self, tmp_path: Path
    ) -> None:
        fail_busctl = _make_stub_bin(tmp_path, "busctl", "import sys; sys.exit(1)")
        ok_gdbus = _make_stub_bin(
            tmp_path,
            "gdbus",
            (
                "import sys, time\n"
                "time.sleep(0.12)\n"
                "print('/org/freedesktop/login1: org.freedesktop.login1.Manager."
                "PrepareForSleep (false,)', flush=True)\n"
                "print('/org/freedesktop/NetworkManager: org.freedesktop.NetworkManager."
                "StateChanged (uint32 70,)', flush=True)\n"
                "time.sleep(30)\n"
            ),
        )
        assert fail_busctl.is_file() and ok_gdbus.is_file()

        got_resume = threading.Event()
        got_online = threading.Event()
        mgr = sched_mod._DBusHookManager(
            on_resume=got_resume.set,
            on_network_online=got_online.set,
            tool_dirs=(str(tmp_path),),
            prefer_busctl=True,
        )
        mode = mgr.start()
        try:
            assert mode == "gdbus"
            assert got_resume.wait(timeout=3.0), "gdbus resume signal missed"
            assert got_online.wait(timeout=3.0), "gdbus NM online signal missed"
        finally:
            mgr.stop()
        assert mgr._procs == []
