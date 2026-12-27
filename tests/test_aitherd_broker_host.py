"""Tests for the Phase 1 ``aitherd`` CLI, ``broker``, ``host``, ``scheduler``, and ``agent``.

Exercises real Linux ``AF_UNIX`` sockets, real kernel ``SO_PEERCRED``, real
TLSv1.2+ handshakes via ``LoadCredential=tls-key``, real inotify file watches,
and real stub CLI executions (no vacuous mocks).
"""

from __future__ import annotations

import hashlib
import http.client
import http.server
import importlib
import json
import os
import shutil
import socket
import socketserver
import ssl
import stat
import sys
import threading
import time
from contextlib import suppress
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


DEFAULT_STUB_BODY = """
import json, os, sys
stdin_data = sys.stdin.read() if not sys.stdin.isatty() else ""
out = {
    "ok": True,
    "bin": os.path.basename(sys.argv[0]),
    "argv": sys.argv[1:],
    "stdin_len": len(stdin_data),
    "stdin_seen": bool(stdin_data.strip()),
    "env_keys": sorted(os.environ.keys()),
    "home": os.environ.get("HOME"),
    "pythonuserbase": os.environ.get("PYTHONUSERBASE"),
    "caller": os.environ.get("AWNIX_CALLER"),
}
print(json.dumps(out))
"""

ECHO_SECRET_STUB_BODY = """
import json, sys
secret = sys.stdin.read()
sys.stdout.write(json.dumps({"ok": True, "leaked_stdout": secret.strip()}) + "\\n")
sys.stderr.write("debug stderr saw " + secret.strip() + "\\n")
"""


def _setup_all_tool_stubs(bin_dir: Path) -> None:
    tools = (
        "awnix-update",
        "awnix-offline-update",
        "aitheros",
        "awnix-renewal",
        "awnix-component",
        "awpack-sync",
        "awnix-mesh",
        "awnix-enroll",
        "adk",
        "awnix-endpoints",
        "awnix-setup",
        "aither-eula",
        "awnix-console",
        "awnix-console-issue.sh",
        "aither-spark-selfheal",
        "systemctl",
        "awnix-fleet-checkin",
        "awnix-timezone",
        "awnix-fleet",
        "awnix-feeds",
        "systemd-run",
        "setpriv",
    )
    for t in tools:
        _make_stub_bin(bin_dir, t, DEFAULT_STUB_BODY)


def _start_broker(
    cfg: broker_mod.BrokerConfig,
) -> Tuple[broker_mod.BrokerServer, threading.Thread]:
    srv = broker_mod.BrokerServer(cfg)
    srv.bind()
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t


# --------------------------------------------------------------------------- 1. CLI & plugin hook


class TestAitherdCLI:
    def test_builtin_verbs_and_inverted_plugin_hook(self) -> None:
        called: List[str] = []

        def reg_core(sub: Any) -> None:
            p = sub.add_parser("core", help="test plugin core verb")
            p.add_argument("--roles", default="platform")
            p.set_defaults(func=lambda ns: (called.append(f"core:{ns.roles}") or 0))

        def reg_saga(sub: Any) -> None:
            p = sub.add_parser("saga", help="test plugin saga verb")
            p.set_defaults(func=lambda _ns: (called.append("saga") or 7))

        rc1 = cli_mod.main(
            ["core", "--roles", "identity"],
            extra=reg_core,
            load_entry_points=False,
        )
        assert rc1 == 0
        assert called == ["core:identity"]

        rc2 = cli_mod.main(
            ["saga"],
            extra=[reg_core, reg_saga],
            load_entry_points=False,
        )
        assert rc2 == 7
        assert called == ["core:identity", "saga"]

    def test_aitherd_entry_bare_import_contract(self) -> None:
        packaging_dir = Path(cli_mod.__file__).resolve().parents[2] / "packaging"
        assert (packaging_dir / "aitherd_entry.py").is_file()
        sys.path.insert(0, str(packaging_dir))
        try:
            entry = importlib.import_module("aitherd_entry")
            parser = entry.build_parser(load_entry_points=False)
            ns = parser.parse_args(["broker", "--list-verbs"])
            assert ns.cmd == "broker"
            assert ns.list_verbs is True
            assert entry.resolve_host("") == "127.0.0.1"
            assert entry._host("127.0.0.2") == "127.0.0.2"
        finally:
            sys.path.remove(str(packaging_dir))

    def test_agent_credential_and_loopback_defaults(self, tmp_path: Path) -> None:
        cred_dir = tmp_path / "creds"
        cred_dir.mkdir()
        key_file = cred_dir / "audit-signing-key"
        key_file.write_text("af-g2-signing-secret-xyz\n", encoding="utf-8")

        env: Dict[str, str] = {"CREDENTIALS_DIRECTORY": str(cred_dir)}
        resolved = agent_mod.propagate_audit_signing_key(environ=env)
        assert resolved == str(key_file)
        assert env["AITHER_AUDIT_SIGNING_KEY_FILE"] == str(key_file)
        assert env["AITHER_AUDIT_SIGNING_KEY"] == "af-g2-signing-secret-xyz"

        # Existing explicit AITHER_AUDIT_SIGNING_KEY is preserved.
        env_preset = {
            "CREDENTIALS_DIRECTORY": str(cred_dir),
            "AITHER_AUDIT_SIGNING_KEY": "explicit-key",
        }
        agent_mod.propagate_audit_signing_key(environ=env_preset)
        assert env_preset["AITHER_AUDIT_SIGNING_KEY"] == "explicit-key"

        parser = cli_mod.build_parser(load_entry_points=False)
        ns = parser.parse_args(["agent"])
        argv = agent_mod.build_server_argv(ns)
        assert argv == ["--host", "127.0.0.1", "--port", "9001"]

    def test_cli_import_is_stdlib_lightweight_zero_ml_or_web_frameworks(self) -> None:
        import subprocess

        awdk_root = str(Path(cli_mod.__file__).resolve().parents[2])
        code = (
            "import sys; "
            "from adk.aitherd.cli import build_parser; "
            "build_parser(load_entry_points=False); "
            "heavy = ('torch', 'numpy', 'fastapi', 'uvicorn', 'pydantic'); "
            "bad = [m for m in heavy if m in sys.modules]; "
            "assert not bad, f'eagerly imported heavy deps: {bad}'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "PYTHONPATH": awdk_root},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr


# ------------------------------------------------------------------ 2. SO_PEERCRED & 64 KiB cap


class TestBrokerTransportAndPeercred:
    def test_so_peercred_accepts_allowed_uid_and_rejects_disallowed_uid(
        self, tmp_path: Path
    ) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _setup_all_tool_stubs(bin_dir)

        # 1) Allowed UID = current process UID (real kernel SO_PEERCRED).
        sock_ok = str(tmp_path / "broker-ok.sock")
        audit_ok = str(tmp_path / "audit-ok.jsonl")
        cfg_ok = broker_mod.BrokerConfig(
            socket_path=sock_ok,
            audit_log_path=audit_ok,
            tool_dirs=(str(bin_dir),),
            allowed_uids=frozenset({os.getuid()}),
        )
        srv_ok, t_ok = _start_broker(cfg_ok)
        try:
            client = broker_mod.BrokerClient(sock_ok, timeout=5.0)
            resp = client.call("update.check")
            assert resp["ok"] is True
            assert resp["status"] == 200
            assert resp["result"]["bin"] == "awnix-update"
            assert resp["result"]["argv"] == ["check"]
            # Verify scrubbed child_env (no user HOME or PYTHONPATH).
            assert resp["result"]["home"] == "/root"
            assert resp["result"]["pythonuserbase"] == "/nonexistent"
            assert "PYTHONPATH" not in resp["result"]["env_keys"]
        finally:
            srv_ok.shutdown()
            t_ok.join(timeout=2.0)

        # 2) Disallowed UID = os.getuid() + 99999 (real kernel SO_PEERCRED rejects us!).
        sock_deny = str(tmp_path / "broker-deny.sock")
        audit_deny = str(tmp_path / "audit-deny.jsonl")
        cfg_deny = broker_mod.BrokerConfig(
            socket_path=sock_deny,
            audit_log_path=audit_deny,
            tool_dirs=(str(bin_dir),),
            allowed_uids=frozenset({os.getuid() + 99999}),
        )
        srv_deny, t_deny = _start_broker(cfg_deny)
        try:
            client = broker_mod.BrokerClient(sock_deny, timeout=5.0)
            resp = client.call("update.check")
            assert resp["ok"] is False
            assert resp["status"] == 403
            assert "not permitted" in resp["detail"]
            records = [
                json.loads(ln)
                for ln in Path(audit_deny).read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            assert len(records) == 1
            assert records[0]["allowed"] is False
            assert records[0]["status"] == 403
            assert records[0]["peer_uid"] == os.getuid()
        finally:
            srv_deny.shutdown()
            t_deny.join(timeout=2.0)

    def test_64kib_frame_cap_rejects_oversized_request(self, tmp_path: Path) -> None:
        sock_path = str(tmp_path / "broker-cap.sock")
        audit_path = str(tmp_path / "audit-cap.jsonl")
        cfg = broker_mod.BrokerConfig(
            socket_path=sock_path,
            audit_log_path=audit_path,
            allowed_uids=frozenset({os.getuid()}),
        )
        srv, t = _start_broker(cfg)
        try:
            # Send a raw frame exceeding 64 KiB directly over AF_UNIX.
            oversized = b'{"verb":"update.check","params":{"pad":"' + (b"A" * 70000) + b'"}}\n'
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(5.0)
            try:
                s.connect(sock_path)
                with suppress(BrokenPipeError):
                    s.sendall(oversized)
                data = s.recv(4096)
            finally:
                s.close()

            resp = json.loads(data.decode("utf-8").splitlines()[0])
            assert resp["ok"] is False
            assert resp["status"] == 413
            assert "65536" in resp["detail"]

            audit_lines = Path(audit_path).read_text(encoding="utf-8").splitlines()
            assert any(json.loads(ln)["status"] == 413 for ln in audit_lines)
        finally:
            srv.shutdown()
            t.join(timeout=2.0)

    def test_adopt_systemd_unix_socket_enforces_real_kernel_domain_and_type(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
        monkeypatch.setenv("LISTEN_FDS", "1")

        # Real AF_INET TCP socket must be rejected via kernel SO_DOMAIN check.
        tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            tcp_sock.bind(("127.0.0.1", 0))
            tcp_sock.listen(1)
            with pytest.raises(RuntimeError, match="non-AF_UNIX"):
                broker_mod.adopt_systemd_unix_socket(fd=tcp_sock.fileno())
        finally:
            tcp_sock.close()

        # Real AF_UNIX SOCK_DGRAM socket must also be rejected via kernel SO_TYPE check.
        dgram_sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            dgram_sock.bind(str(tmp_path / "dgram.sock"))
            with pytest.raises(RuntimeError, match="non-AF_UNIX/SOCK_STREAM"):
                broker_mod.adopt_systemd_unix_socket(fd=dgram_sock.fileno())
        finally:
            dgram_sock.close()

        # Real AF_UNIX SOCK_STREAM socket is accepted cleanly.
        unix_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            unix_sock.bind(str(tmp_path / "stream.sock"))
            unix_sock.listen(1)
            adopted = broker_mod.adopt_systemd_unix_socket(fd=unix_sock.fileno())
            assert adopted is not None
            adopted.close()
        finally:
            unix_sock.close()


# -------------------------------------------------------------- 3. 34-verb allowlist & security


class TestBroker32VerbsAndSecurity:
    EXPECTED_34_VERBS = {
        "update.check",
        "update.apply",
        "update.rollback",
        "update.channel",
        "update.auto_apply",
        "update.offline_scan",
        "update.offline_stage",
        "license.import",
        "license.refresh",
        "license.evaluate",
        "component.install",
        "component.remove",
        "component.rollback",
        "awpack.sync",
        "mesh.join",
        "mesh.leave",
        "mesh.retry",
        "enroll.reconcile",
        "beacon.refresh",
        "endpoints.probe",
        "setup.rerun",
        "setup.apply_step",
        "eula.accept",
        "console.prepare_net",
        "console.refresh_issue",
        "selfheal.nic_tune",
        "selfheal.restart_service",
        "fleet.restart_lane",
        "fleet.converge",
        "desktop.timezone",
        "read.status",
        "desktop.ux_forward",
        "feeds.sync",
        "feeds.import",
    }

    def test_exact_34_verbs_present_and_executable(self, tmp_path: Path) -> None:
        assert len(broker_mod.BROKER_VERBS) == 34
        assert set(broker_mod.BROKER_VERBS.keys()) == self.EXPECTED_34_VERBS

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _setup_all_tool_stubs(bin_dir)

        lock_file = tmp_path / "components.lock.json"
        lock_file.write_text(
            json.dumps({"components": [{"id": "awdk"}, {"id": "awdesk"}]}),
            encoding="utf-8",
        )
        rsu_file = tmp_path / "restartable-units"
        rsu_file.write_text(
            "# generated\naither-comfyui.service\naither-sana.service\n",
            encoding="utf-8",
        )
        audit_file = tmp_path / "audit.jsonl"
        feeds_in = tmp_path / "feeds-incoming"
        feeds_in.mkdir()
        feeds_stage = tmp_path / "feeds-staged"
        feeds_state = tmp_path / "feeds-health.json"

        session = broker_mod.GraphicalSession(
            session_id="3", uid=1000, gid=1000, user="alice", session_type="wayland"
        )
        cfg = broker_mod.BrokerConfig(
            audit_log_path=str(audit_file),
            lock_path=str(lock_file),
            restartable_units_path=str(rsu_file),
            feeds_incoming_dir=str(feeds_in),
            feeds_staging_dir=str(feeds_stage),
            feeds_state_path=str(feeds_state),
            tool_dirs=(str(bin_dir),),
            session_resolver=lambda: session,
        )
        peer = broker_mod.PeerCred(pid=os.getpid(), uid=0, gid=0)
        valid_sha = "a" * 64
        valid_lic = "AITHER1.eyJza3UiOiJwcm8ifQ.c2lnbmF0dXJlMTIzNDU2"
        valid_mesh_tok = "MESHTOKEN_0123456789abcdef_XYZ"

        sample_calls: Dict[str, Dict[str, Any]] = {
            "update.check": {},
            "update.apply": {},
            "update.rollback": {},
            "update.channel": {"params": {"channel": "beta"}},
            "update.auto_apply": {"params": {"value": "on"}},
            "update.offline_scan": {},
            "update.offline_stage": {"params": {"bundle": "/run/media/usb/awnix-1.0.tar"}},
            "license.import": {"stdin": valid_lic},
            "license.refresh": {},
            "license.evaluate": {},
            "component.install": {"params": {"id": "awdk"}},
            "component.remove": {"params": {"id": "awdk"}},
            "component.rollback": {"params": {"id": "awdk"}},
            "awpack.sync": {},
            "mesh.join": {"stdin": valid_mesh_tok},
            "mesh.leave": {},
            "mesh.retry": {},
            "enroll.reconcile": {},
            "beacon.refresh": {},
            "endpoints.probe": {},
            "setup.rerun": {},
            "setup.apply_step": {
                "params": {"step_id": "hostname"},
                "stdin": json.dumps({"value": "appliance-01"}),
            },
            "eula.accept": {"params": {"decision": f"accept:{valid_sha}"}},
            "console.prepare_net": {},
            "console.refresh_issue": {},
            "selfheal.nic_tune": {},
            "selfheal.restart_service": {"params": {"unit": "tailscaled.service"}},
            "fleet.restart_lane": {"params": {"unit": "aither-comfyui.service"}},
            "fleet.converge": {},
            "desktop.timezone": {"params": {"timezone": "UTC"}},
            "read.status": {"params": {"section": "updates"}},
            "desktop.ux_forward": {
                "params": {"action": "scroll"},
                "stdin": json.dumps({"mode": "natural"}),
            },
            "feeds.sync": {"params": {"domain": "threat"}},
            "feeds.import": {"params": {"bundle": "staged"}},
        }
        assert set(sample_calls.keys()) == self.EXPECTED_34_VERBS

        for verb, req_extra in sample_calls.items():
            req = {"verb": verb, **req_extra}
            resp = broker_mod.dispatch_request(req, peer, cfg)
            assert resp["ok"] is True, f"verb {verb} failed: {resp}"
            assert resp["status"] == 200

    def test_rejects_unknown_verbs_shell_metachars_and_path_traversal(
        self, tmp_path: Path
    ) -> None:
        lock_file = tmp_path / "components.lock.json"
        lock_file.write_text(json.dumps({"components": [{"id": "awdk"}]}), encoding="utf-8")
        rsu_file = tmp_path / "restartable-units"
        rsu_file.write_text("aither-comfyui.service\n", encoding="utf-8")
        cfg = broker_mod.BrokerConfig(
            audit_log_path=str(tmp_path / "audit.jsonl"),
            lock_path=str(lock_file),
            restartable_units_path=str(rsu_file),
        )
        peer = broker_mod.PeerCred(pid=1, uid=0, gid=0)

        # Unknown verbs
        for bad_verb in ("shell.exec", "update.check;id", "../etc/passwd", "desktop.shell"):
            resp = broker_mod.dispatch_request({"verb": bad_verb}, peer, cfg)
            assert resp["ok"] is False
            assert resp["status"] == 404

        # Shell metacharacters across parameters
        bad_requests = [
            {"verb": "update.channel", "params": {"channel": "stable;id"}},
            {"verb": "component.install", "params": {"id": "$(whoami)"}},
            {"verb": "component.install", "params": {"id": "awdk`id`"}},
            {"verb": "desktop.timezone", "params": {"timezone": "UTC;cat /etc/shadow"}},
            {"verb": "desktop.timezone", "params": {"timezone": "../../etc/passwd"}},
            {"verb": "desktop.timezone", "params": {"timezone": "-h"}},
            {"verb": "desktop.timezone", "params": {"timezone": "--help"}},
            {"verb": "desktop.timezone", "params": {"timezone": "UTC/-evil"}},
            {"verb": "setup.apply_step", "params": {"step_id": "admin|sh"}},
            {"verb": "eula.accept", "params": {"decision": "accept:" + "a" * 64 + ";id"}},
            {"verb": "desktop.ux_forward", "params": {"action": "scroll;id"}},
            {"verb": "desktop.ux_forward", "params": {"action": "exec"}},
            {"verb": "read.status", "params": {"section": "shadow"}},
            # Path traversal on offline_stage
            {"verb": "update.offline_stage", "params": {"bundle": "/etc/shadow"}},
            {"verb": "update.offline_stage", "params": {"bundle": "/run/media/../../etc/shadow"}},
            {"verb": "update.offline_stage", "params": {"bundle": "/tmp/bundle.tar"}},
            # Unexpected params & secrets in params instead of stdin
            {"verb": "update.check", "params": {"extra": "evil"}},
            {"verb": "update.check", "stdin": "unexpected"},
            {
                "verb": "license.import",
                "params": {"license": "AITHER1.eyJhIjoxfQ.c2lnMTIzNDU2"},
            },
            {
                "verb": "mesh.join",
                "params": {"token": "MESHTOKEN_0123456789abcdef"},
            },
        ]
        for req in bad_requests:
            resp = broker_mod.dispatch_request(req, peer, cfg)
            assert resp["ok"] is False, f"expected refusal for {req}, got {resp}"
            assert resp["status"] in (403, 422), f"unexpected status for {req}: {resp}"

    def test_rsu001_enforced_on_fleet_restart_lane(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _setup_all_tool_stubs(bin_dir)

        # Even if someone maliciously writes protected units into restartable-units,
        # NEVER_RESTARTABLE_UNITS still blocks them (defense in depth).
        rsu_file = tmp_path / "restartable-units"
        rsu_file.write_text(
            "aither-comfyui.service\n"
            "aitherd-broker.service\n"
            "aitherd-host.service\n"
            "aitherd-core.service\n"
            "aither-secrets.service\n",
            encoding="utf-8",
        )
        cfg = broker_mod.BrokerConfig(
            audit_log_path=str(tmp_path / "audit.jsonl"),
            restartable_units_path=str(rsu_file),
            tool_dirs=(str(bin_dir),),
        )
        peer = broker_mod.PeerCred(pid=1, uid=0, gid=0)

        # Listed non-protected unit -> allowed
        ok_resp = broker_mod.dispatch_request(
            {"verb": "fleet.restart_lane", "params": {"unit": "aither-comfyui.service"}},
            peer,
            cfg,
        )
        assert ok_resp["ok"] is True
        assert ok_resp["result"]["argv"] == ["restart", "aither-comfyui.service"]

        # Unlisted unit -> rejected (403 RSU001)
        unlisted = broker_mod.dispatch_request(
            {"verb": "fleet.restart_lane", "params": {"unit": "aither-genesis.service"}},
            peer,
            cfg,
        )
        assert unlisted["ok"] is False
        assert unlisted["status"] == 403
        assert "RSU001" in unlisted["detail"]

        # Protected units -> ALWAYS rejected (403 RSU001) even if in file
        for protected in (
            "aitherd-broker.service",
            "aitherd-host.service",
            "aitherd-core.service",
            "aither-secrets.service",
            "sshd.service",
        ):
            r = broker_mod.dispatch_request(
                {"verb": "fleet.restart_lane", "params": {"unit": protected}},
                peer,
                cfg,
            )
            assert r["ok"] is False
            assert r["status"] == 403
            assert "RSU001" in r["detail"]

        # Non-unit / injection -> 422
        bad_unit = broker_mod.dispatch_request(
            {"verb": "fleet.restart_lane", "params": {"unit": "aither-comfyui.service;reboot"}},
            peer,
            cfg,
        )
        assert bad_unit["ok"] is False
        assert bad_unit["status"] == 422

    def test_secrets_redacted_from_responses_and_audit_log(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _make_stub_bin(bin_dir, "aitheros", ECHO_SECRET_STUB_BODY)
        _make_stub_bin(bin_dir, "awnix-mesh", ECHO_SECRET_STUB_BODY)
        audit_file = tmp_path / "audit.jsonl"

        cfg = broker_mod.BrokerConfig(
            audit_log_path=str(audit_file),
            tool_dirs=(str(bin_dir),),
        )
        peer = broker_mod.PeerCred(pid=42, uid=0, gid=0)

        lic_secret = "AITHER1.eyJ0ZW5hbnQiOiJ0b3Bfc2VjcmV0X2NsaWVudCJ9.U1VQRVJfU0VDUkVUX1NJRw"
        mesh_secret = "ULTRA_SECRET_MESH_ENROLL_TOKEN_9876543210"

        r1 = broker_mod.dispatch_request({"verb": "license.import", "stdin": lic_secret}, peer, cfg)
        r2 = broker_mod.dispatch_request({"verb": "mesh.join", "stdin": mesh_secret}, peer, cfg)

        assert r1["ok"] is True
        assert r2["ok"] is True
        for payload_str in (json.dumps(r1), json.dumps(r2), audit_file.read_text(encoding="utf-8")):
            assert lic_secret not in payload_str
            assert "U1VQRVJfU0VDUkVUX1NJRw" not in payload_str
            assert mesh_secret not in payload_str

        audit_entries = [
            json.loads(ln)
            for ln in audit_file.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        assert len(audit_entries) == 2
        assert all(e["stdin_redacted"] is True and e["stdin_bytes"] > 0 for e in audit_entries)

    def test_smuggled_params_and_nested_stdin_secrets_redacted_in_audit(
        self, tmp_path: Path
    ) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _make_stub_bin(bin_dir, "awnix-setup", ECHO_SECRET_STUB_BODY)
        audit_file = tmp_path / "audit.jsonl"

        cfg = broker_mod.BrokerConfig(
            audit_log_path=str(audit_file),
            tool_dirs=(str(bin_dir),),
        )
        peer = broker_mod.PeerCred(pid=99, uid=0, gid=0)

        # 1) Smuggled secret inside params (rejected with 422, MUST NOT leak into audit log).
        smuggled_token = "SUPERSECRET_MESH_TOKEN_123456"
        r_smuggle = broker_mod.dispatch_request(
            {"verb": "mesh.join", "params": {"token": smuggled_token}},
            peer,
            cfg,
        )
        assert r_smuggle["ok"] is False
        assert r_smuggle["status"] == 422

        # 2) Nested dict/list secrets inside stdin JSON echoed back by child.
        nested_pw = "NESTED_PASSWORD_98765"
        nested_list_tok = "LIST_SECRET_ITEM_54321"
        nested_payload = json.dumps(
            {
                "account": {
                    "credentials": {
                        "password": nested_pw,
                        "tokens": [nested_list_tok],
                    }
                }
            }
        )
        r_nested = broker_mod.dispatch_request(
            {
                "verb": "setup.apply_step",
                "params": {"step_id": "admin"},
                "stdin": nested_payload,
            },
            peer,
            cfg,
        )
        assert r_nested["ok"] is True

        audit_text = audit_file.read_text(encoding="utf-8")
        for blob in (json.dumps(r_smuggle), json.dumps(r_nested), audit_text):
            assert smuggled_token not in blob
            assert nested_pw not in blob
            assert nested_list_tok not in blob

        entries = [json.loads(ln) for ln in audit_text.splitlines() if ln.strip()]
        assert entries[0]["params"]["token"] == "<redacted>"

    def test_loginctl_ignores_leading_dash_session_id_and_uses_end_of_options(
        self, tmp_path: Path
    ) -> None:
        import subprocess as sp

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _make_stub_bin(bin_dir, "loginctl", DEFAULT_STUB_BODY)

        seen_cmds: List[List[str]] = []

        def _fake_run(cmd: List[str], **_kwargs: Any) -> sp.CompletedProcess[str]:
            seen_cmds.append(list(cmd))
            if "list-sessions" in cmd:
                return sp.CompletedProcess(
                    cmd, 0, stdout="-evil 1000 bob seat0\n42 1001 alice seat0\n", stderr=""
                )
            return sp.CompletedProcess(
                cmd,
                0,
                stdout="Type=wayland\nState=active\nActive=yes\nUser=1001\nName=alice\n",
                stderr="",
            )

        sess = broker_mod.resolve_active_graphical_session((str(bin_dir),), runner=_fake_run)
        assert sess is not None
        assert sess.session_id == "42"
        assert sess.uid == 1001
        show_cmds = [c for c in seen_cmds if "show-session" in c]
        assert len(show_cmds) == 1
        assert show_cmds[0][-2:] == ["--", "42"]

    def test_resolve_tool_refuses_home_directories(self) -> None:
        home_dirs = ["/home/alice/.local/bin", "/var/home/bob/bin"]
        assert broker_mod.resolve_tool("sh", home_dirs) is None

    def test_offline_stage_rejects_real_symlink_escape(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        media_root = tmp_path / "media"
        media_root.mkdir()
        outside = tmp_path / "outside.tar"
        outside.write_text("evil", encoding="utf-8")
        symlink_bundle = media_root / "escape.tar"
        symlink_bundle.symlink_to(outside)

        monkeypatch.setattr(broker_mod, "MEDIA_ROOTS", (str(media_root) + "/",))
        cfg = broker_mod.BrokerConfig(audit_log_path=str(tmp_path / "audit.jsonl"))
        resp = broker_mod.dispatch_request(
            {"verb": "update.offline_stage", "params": {"bundle": str(symlink_bundle)}},
            broker_mod.PeerCred(pid=1, uid=0, gid=0),
            cfg,
        )
        assert resp["ok"] is False
        assert resp["status"] == 422
        assert "symlink" in resp["detail"]

    def test_desktop_ux_forward_setpriv_and_live_user_socket(self, tmp_path: Path) -> None:
        # 1) Refuses root (uid=0) graphical session
        root_session = broker_mod.GraphicalSession(
            session_id="1", uid=0, gid=0, user="root", session_type="wayland"
        )
        cfg_root = broker_mod.BrokerConfig(
            audit_log_path=str(tmp_path / "audit.jsonl"),
            session_resolver=lambda: root_session,
        )
        resp_root = broker_mod.dispatch_request(
            {"verb": "desktop.ux_forward", "params": {"action": "scroll"}, "stdin": "{}"},
            broker_mod.PeerCred(pid=1, uid=0, gid=0),
            cfg_root,
        )
        assert resp_root["ok"] is False
        assert resp_root["status"] == 403

        # 2) Verify exact setpriv privilege-drop argv
        user_session = broker_mod.GraphicalSession(
            session_id="2", uid=1001, gid=1001, user="alice", session_type="wayland"
        )
        argv = broker_mod.build_ux_forward_argv(
            user_session,
            "posture",
            "/run/user/1001/aither/user.sock",
            setpriv_bin="/usr/bin/setpriv",
            python_bin="/usr/bin/python3",
        )
        assert argv == [
            "/usr/bin/setpriv",
            "--reuid=1001",
            "--regid=1001",
            "--clear-groups",
            "/usr/bin/python3",
            "-m",
            "adk.aitherd.broker",
            "--ux-forward-child",
            "--socket",
            "/run/user/1001/aither/user.sock",
            "--action",
            "posture",
        ]

        # 3) Live AF_UNIX HTTP server receiving POST /desktop-ux/<action> from child forwarder
        received: List[Tuple[str, Dict[str, Any]]] = []
        user_sock = str(tmp_path / "user.sock")

        class _UXHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                received.append((self.path, body))
                out = json.dumps({"applied": True, "path": self.path, "body": body}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        class _UnixHTTPServer(socketserver.UnixStreamServer):
            def get_request(self) -> Tuple[Any, Any]:
                req, _ = super().get_request()
                return req, ("unix", 0)

        ux_srv = _UnixHTTPServer(user_sock, _UXHandler)
        t = threading.Thread(target=ux_srv.serve_forever, daemon=True)
        t.start()
        try:
            for action in ("scroll", "voice", "posture", "display"):
                rc, result = broker_mod.run_ux_forward_child(
                    user_sock,
                    action,
                    json.dumps({"setting": action}).encode("utf-8"),
                )
                assert rc == 0
                assert result["ok"] is True
                assert result["response"]["applied"] is True
            assert [p for p, _ in received] == [
                "/desktop-ux/scroll",
                "/desktop-ux/voice",
                "/desktop-ux/posture",
                "/desktop-ux/display",
            ]
        finally:
            ux_srv.shutdown()
            ux_srv.server_close()
            t.join(timeout=2.0)


# -------------------------------------------------------------- 4. Host, Airgap Scheduler & TLS


class TestHostAndAirgapScheduler:
    def test_airgap_globally_silences_all_outbound_jobs_and_writes_active_file(
        self, tmp_path: Path
    ) -> None:
        calls: List[Tuple[str, Dict[str, Any]]] = []

        class _RecordingBroker(broker_mod.BrokerClient):
            def call(
                self,
                verb: str,
                params: Optional[Dict[str, Any]] = None,
                *,
                stdin: Optional[str] = None,
            ) -> Dict[str, Any]:
                calls.append((verb, dict(params or {})))
                return {"ok": True, "verb": verb, "status": 200}

        # Test via /usr/lib/awnix/profile file containing "airgap"
        profile_file = tmp_path / "profile"
        profile_file.write_text("airgap\n", encoding="utf-8")
        active_file = tmp_path / "run" / "scheduler.active"
        incoming_lic = tmp_path / "lic" / "incoming.lic"
        mesh_pending = tmp_path / "mesh" / "pending.json"
        incoming_lic.parent.mkdir(parents=True)
        mesh_pending.parent.mkdir(parents=True)

        jobs = sched_mod.default_jobs(
            incoming_lic_path=str(incoming_lic),
            mesh_pending_path=str(mesh_pending),
            feeds_incoming_dir=str(tmp_path / "feeds_in"),
        )
        fake_now = [100000.0]
        scheduler = sched_mod.HostScheduler(
            _RecordingBroker(),
            jobs=jobs,
            profile_file=str(profile_file),
            active_file=str(active_file),
            environ={},
            clock=lambda: fake_now[0],
            tick_seconds=0.1,
            enable_dbus=True,
            enable_inotify=True,
        )
        assert scheduler.airgap is True
        assert scheduler.airgap_source == f"file:{profile_file}"

        scheduler.start()
        try:
            assert active_file.is_file()
            marker = json.loads(active_file.read_text(encoding="utf-8"))
            assert marker["active"] is True
            assert marker["airgap"] is True
            assert marker["outbound_enabled"] is False

            # Advance clock far past every periodic interval
            fake_now[0] += 100000.0
            periodic_results = scheduler.run_due_jobs()
            # Only offline-safe local job (`license-evaluate`) ran; ZERO outbound jobs!
            assert all(r.verb == "license.evaluate" for r in periodic_results)
            assert [v for v, _ in calls] == ["license.evaluate"]

            # Manually trigger every outbound job + D-Bus hooks + file drops
            calls.clear()
            for j in jobs:
                if j.outbound:
                    res = scheduler.trigger_job(j.name)
                    assert res.dispatched is False
                    assert res.skipped is True
                    assert "airgap" in res.reason

            resume_res = scheduler.on_prepare_for_sleep(False)
            assert resume_res and all(r.skipped and not r.dispatched for r in resume_res)

            nm_res = scheduler.on_network_connectivity_change(True)
            assert nm_res and all(r.skipped and not r.dispatched for r in nm_res)

            incoming_lic.write_text("AITHER1.a.b\n", encoding="utf-8")
            mesh_pending.write_text('{"stage":"join"}\n', encoding="utf-8")
            time.sleep(0.25)

            assert calls == [], f"outbound jobs leaked in airgap mode: {calls}"
        finally:
            scheduler.stop()

        assert not active_file.exists()

    def test_airgap_env_var_globally_silences_outbound_jobs(self, tmp_path: Path) -> None:
        scheduler = sched_mod.HostScheduler(
            broker_mod.BrokerClient(str(tmp_path / "unused.sock")),
            profile_file=str(tmp_path / "absent-profile"),
            active_file=str(tmp_path / "scheduler.active"),
            environ={"AWNIX_PROFILE": "airgap"},
            enable_dbus=False,
            enable_inotify=False,
        )
        assert scheduler.airgap is True
        assert scheduler.airgap_source == "env:AWNIX_PROFILE"
        res = scheduler.trigger_job("update-check")
        assert res.dispatched is False
        assert res.skipped is True
        assert "airgap" in res.reason

    def test_non_airgap_scheduler_dispatches_inotify_and_dbus_to_live_broker(
        self, tmp_path: Path
    ) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _setup_all_tool_stubs(bin_dir)

        sock_path = str(tmp_path / "broker.sock")
        audit_path = str(tmp_path / "audit.jsonl")
        cfg = broker_mod.BrokerConfig(
            socket_path=sock_path,
            audit_log_path=audit_path,
            tool_dirs=(str(bin_dir),),
            allowed_uids=frozenset({os.getuid()}),
        )
        srv, t = _start_broker(cfg)
        try:
            incoming_lic = tmp_path / "spool" / "incoming.lic"
            mesh_pending = tmp_path / "mesh" / "pending.json"
            incoming_lic.parent.mkdir(parents=True)
            mesh_pending.parent.mkdir(parents=True)
            active_file = tmp_path / "scheduler.active"

            scheduler = sched_mod.HostScheduler(
                broker_mod.BrokerClient(sock_path, timeout=5.0),
                jobs=sched_mod.default_jobs(
                    incoming_lic_path=str(incoming_lic),
                    mesh_pending_path=str(mesh_pending),
                ),
                profile_file=str(tmp_path / "no-profile"),
                active_file=str(active_file),
                environ={},
                tick_seconds=0.2,
                enable_dbus=True,
                enable_inotify=True,
            )
            assert scheduler.airgap is False
            scheduler.start()
            try:
                # 1) D-Bus wake hook dispatches awpack.sync + mesh.retry
                wake_res = scheduler.on_prepare_for_sleep(False)
                assert {r.verb for r in wake_res} == {"awpack.sync", "mesh.retry"}
                assert all(r.dispatched and r.response and r.response["ok"] for r in wake_res)

                # 2) Inotify watch on incoming.lic triggers license.refresh
                time.sleep(0.15)
                incoming_lic.write_text("AITHER1.test.sig\n", encoding="utf-8")
                deadline = time.monotonic() + 3.0
                saw_refresh = False
                while time.monotonic() < deadline:
                    lines = (
                        Path(audit_path).read_text(encoding="utf-8").splitlines()
                        if Path(audit_path).exists()
                        else []
                    )
                    if any(json.loads(ln)["verb"] == "license.refresh" for ln in lines):
                        saw_refresh = True
                        break
                    time.sleep(0.05)
                assert saw_refresh, "inotify write to incoming.lic did not dispatch license.refresh"
            finally:
                scheduler.stop()
        finally:
            srv.shutdown()
            t.join(timeout=2.0)

    def test_host_bind_policy_airgap_desktop_cloud_vs_appliance(self, tmp_path: Path) -> None:
        release = tmp_path / "release.env"
        cloud = tmp_path / "cloud-id"
        profile = tmp_path / "profile"

        # Installed appliance media -> 0.0.0.0
        release.write_text("AWNIX_VARIANT=awnix\n", encoding="utf-8")
        cloud.write_text("nocloud\n", encoding="utf-8")
        s = host_mod.HostSettings(
            profile_file=str(profile),
            cloud_id=str(cloud),
            release_env=str(release),
        )
        assert host_mod.resolve_host_bind(s, environ={}) == "0.0.0.0"

        # Cloud VM -> 127.0.0.1
        cloud.write_text("aws\n", encoding="utf-8")
        assert host_mod.resolve_host_bind(s, environ={}) == "127.0.0.1"

        # Desktop variant -> 127.0.0.1
        cloud.write_text("nocloud\n", encoding="utf-8")
        release.write_text("AWNIX_VARIANT=awnix-hypr\n", encoding="utf-8")
        assert host_mod.resolve_host_bind(s, environ={}) == "127.0.0.1"

        # Airgap profile forces 127.0.0.1 even if explicit bind=0.0.0.0
        release.write_text("AWNIX_VARIANT=awnix\n", encoding="utf-8")
        s_lan = host_mod.HostSettings(
            bind="0.0.0.0",
            profile_file=str(profile),
            cloud_id=str(cloud),
            release_env=str(release),
        )
        assert host_mod.resolve_host_bind(s_lan, environ={"AWNIX_PROFILE": "airgap"}) == "127.0.0.1"

    @pytest.mark.skipif(not shutil.which("openssl"), reason="openssl binary not available")
    def test_tls_load_credential_and_live_https_host_to_broker_delegation(
        self, tmp_path: Path
    ) -> None:
        # 1) First-boot tls-init under systemd UMask=0077 enforces 0755 dir, 0644 cert/fp, 0600 key
        tls_dir = tmp_path / "tls"
        old_umask = os.umask(0o077)
        try:
            cert1, key1, fp1 = host_mod.init_tls_cert(str(tls_dir), hostname="test-appliance")
            assert stat.S_IMODE(os.stat(tls_dir).st_mode) == 0o755
            assert stat.S_IMODE(os.stat(cert1).st_mode) == 0o644
            assert stat.S_IMODE(os.stat(key1).st_mode) == 0o600
            assert stat.S_IMODE(os.stat(tls_dir / "cert.fp").st_mode) == 0o644

            # Existing-cert path also repairs an overly tight 0700 directory under UMask=0077
            os.chmod(tls_dir, 0o700)
            cert2, key2, fp2 = host_mod.init_tls_cert(str(tls_dir), hostname="test-appliance")
            assert (cert1, key1, fp1) == (cert2, key2, fp2)
            assert stat.S_IMODE(os.stat(tls_dir).st_mode) == 0o755
            assert stat.S_IMODE(os.stat(key1).st_mode) == 0o600
        finally:
            os.umask(old_umask)
        assert len(fp1) == 64

        # Move key.pem into simulated systemd LoadCredential=tls-key directory so
        # aitherd-host MUST load it via $CREDENTIALS_DIRECTORY/tls-key (not tls_dir/key.pem).
        cred_dir = tmp_path / "systemd-creds"
        cred_dir.mkdir(mode=0o700)
        cred_key = cred_dir / "tls-key"
        shutil.move(key1, cred_key)
        assert not Path(key1).exists()

        # 2) Start live BrokerServer on temp Unix socket
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _setup_all_tool_stubs(bin_dir)
        _make_stub_bin(bin_dir, "aitheros", ECHO_SECRET_STUB_BODY)

        broker_sock = str(tmp_path / "broker.sock")
        audit_path = str(tmp_path / "broker-audit.jsonl")
        broker_cfg = broker_mod.BrokerConfig(
            socket_path=broker_sock,
            audit_log_path=audit_path,
            tool_dirs=(str(bin_dir),),
            allowed_uids=frozenset({os.getuid()}),
        )
        broker_srv, broker_t = _start_broker(broker_cfg)

        # 3) Start live HTTPS HostServer using LoadCredential=tls-key
        token_file = tmp_path / "token"
        token_file.write_text("TESTCODE99\n", encoding="utf-8")
        setup_marker = tmp_path / "setup.json"
        setup_marker.write_text('{"version":2}\n', encoding="utf-8")

        host_settings = host_mod.HostSettings(
            broker_socket=broker_sock,
            tls_dir=str(tls_dir),
            tls=True,
            bind="127.0.0.1",
            port=0,
            profile_file=str(tmp_path / "no-profile"),
            setup_marker=str(setup_marker),
            console_token=str(token_file),
            enable_scheduler=False,
        )
        host_env = {"CREDENTIALS_DIRECTORY": str(cred_dir)}
        resolved_cert, resolved_key = host_mod.resolve_tls_paths(host_settings, environ=host_env)
        assert resolved_cert == cert1
        assert resolved_key == str(cred_key)

        host_srv = host_mod.build_host_server(host_settings, environ=host_env)
        port = host_srv.server_address[1]
        host_t = threading.Thread(target=host_srv.serve_forever, daemon=True)
        host_t.start()

        # Pinned TLS client context (verifying exact SHA-256 fingerprint of server cert)
        client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client_ctx.check_hostname = False
        client_ctx.verify_mode = ssl.CERT_NONE

        def _https_req(
            method: str,
            path: str,
            body: Optional[Dict[str, Any]] = None,
            headers: Optional[Dict[str, str]] = None,
        ) -> Tuple[int, Dict[str, Any]]:
            conn = http.client.HTTPSConnection("127.0.0.1", port, context=client_ctx, timeout=5.0)
            try:
                conn.connect()
                assert conn.sock is not None
                peer_der = conn.sock.getpeercert(binary_form=True)
                assert peer_der is not None
                assert hashlib.sha256(peer_der).hexdigest() == fp1
                hdrs = dict(headers or {})
                raw = b""
                if body is not None:
                    raw = json.dumps(body).encode("utf-8")
                    hdrs.setdefault("Content-Type", "application/json")
                    hdrs["Content-Length"] = str(len(raw))
                conn.request(method, path, body=raw if body is not None else None, headers=hdrs)
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                return resp.status, data
            finally:
                conn.close()

        try:
            # Open health check over HTTPS
            st, health = _https_req("GET", "/api/health")
            assert st == 200
            assert health["ok"] is True
            assert health["service"] == "aitherd-host"

            # Unauthenticated action -> 401
            st, _ = _https_req("POST", "/api/appliance/actions/update-check", {})
            assert st == 401

            # Authenticated Bearer without CSRF header -> 403
            auth_hdr = {"Authorization": "Bearer TESTCODE99"}
            st, _ = _https_req("POST", "/api/appliance/actions/update-check", {}, headers=auth_hdr)
            assert st == 403

            # Cross-origin POST -> 403
            st, _ = _https_req(
                "POST",
                "/api/appliance/actions/update-check",
                {},
                headers={
                    **auth_hdr,
                    "X-Awnix-Console": "1",
                    "Origin": "https://evil.example:9443",
                },
            )
            assert st == 403

            # Valid delegated action: update-channel -> broker update.channel
            good_hdrs = {**auth_hdr, "X-Awnix-Console": "1"}
            st, data = _https_req(
                "POST",
                "/api/appliance/actions/update-channel",
                {"channel": "beta"},
                headers=good_hdrs,
            )
            assert st == 200
            assert data["ok"] is True
            assert data["verb"] == "update.channel"
            assert data["result"]["argv"] == ["channel", "beta"]

            # Valid delegated secret action: license-import routes license via broker stdin/redacts
            secret_lic = "AITHER1.eyJwbGFuIjoic292ZXJlaWduIn0.U0VDUkVUX0hPU1RfREVMRUdBVElPTg"
            st, data = _https_req(
                "POST",
                "/api/appliance/actions/license-import",
                {"license": secret_lic},
                headers=good_hdrs,
            )
            assert st == 200
            assert data["ok"] is True
            assert secret_lic not in json.dumps(data)
            assert secret_lic not in Path(audit_path).read_text(encoding="utf-8")

            # Valid delegated status read: GET /api/appliance/updates -> broker read.status
            st, data = _https_req("GET", "/api/appliance/updates", headers=auth_hdr)
            assert st == 200
            assert data["ok"] is True
            assert data["verb"] == "read.status"
            assert data["result"]["bin"] == "awnix-update"
        finally:
            host_srv.shutdown()
            host_srv.server_close()
            host_t.join(timeout=2.0)
            broker_srv.shutdown()
            broker_t.join(timeout=2.0)

    def test_serve_host_does_not_leak_scheduler_active_on_startup_failure_or_sigterm(
        self, tmp_path: Path
    ) -> None:
        import signal
        import subprocess

        # 1) Startup TLS failure must NOT leave scheduler.active behind.
        active_fail = tmp_path / "fail-scheduler.active"
        bad_settings = host_mod.HostSettings(
            broker_socket=str(tmp_path / "no.sock"),
            tls_dir=str(tmp_path / "missing-tls"),
            tls=True,
            bind="127.0.0.1",
            port=0,
            profile_file=str(tmp_path / "no-profile"),
            scheduler_active_file=str(active_fail),
            enable_scheduler=True,
        )
        with pytest.raises(OSError):
            host_mod.serve_host(bad_settings, environ={}, install_signal_handlers=False)
        assert not active_fail.exists()

        # 2) Clean SIGTERM shutdown removes scheduler.active cleanly.
        active_sig = tmp_path / "sigterm-scheduler.active"
        awdk_root = str(Path(cli_mod.__file__).resolve().parents[2])
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "adk.aitherd",
                "host",
                "serve",
                "--bind",
                "127.0.0.1",
                "--port",
                "0",
                "--no-tls",
                "--broker-sock",
                str(tmp_path / "no.sock"),
                "--profile-file",
                str(tmp_path / "no-profile"),
                "--scheduler-active-file",
                str(active_sig),
            ],
            env={**os.environ, "PYTHONPATH": awdk_root, "AWNIX_PROFILE": "airgap"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not active_sig.is_file():
                time.sleep(0.05)
            assert active_sig.is_file(), "scheduler.active was not written by aitherd host serve"
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5.0)
            assert rc == 0
            assert not active_sig.exists(), "SIGTERM leaked scheduler.active"
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
