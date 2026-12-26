"""Tier 5 white-box security regression tests for awdk (T5-C1-02, T5-C1-03, T5-C1-05)."""

from __future__ import annotations

import asyncio
import http.server
import io
import os
import shutil
import socketserver
import ssl
import stat
import subprocess
import tarfile
import threading
import types
from pathlib import Path
from unittest import mock

import pytest

from adk import cli, pack_install
from adk.pack_manager import AwpackError


def _make_self_signed_cert(tmp_path: Path) -> tuple[Path, Path]:
    cert_file = tmp_path / "cert.pem"
    key_file = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key_file),
            "-out",
            str(cert_file),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=attacker.evil.test",
        ],
        check=True,
        capture_output=True,
    )
    return cert_file, key_file


# ── T5-C1-02: TLS verification in workspace bundle & _grid_mesh_request ──────


def test_t5_c1_02_workspace_bundle_rejects_untrusted_self_signed_cert(tmp_path: Path, monkeypatch):
    if shutil.which("openssl") is None:
        pytest.skip("openssl not installed")
    cert_file, key_file = _make_self_signed_cert(tmp_path)
    captured_auth: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            captured_auth.append(self.headers.get("Authorization", ""))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"PK\x05\x06" + b"\x00" * 18)

        def log_message(self, *_args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    server.socket = sctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("AITHER_API_KEY", "SECRET_BEARER_TOKEN_WS_123")
        monkeypatch.delenv("AITHER_TLS_INSECURE", raising=False)
        monkeypatch.delenv("AITHER_INSECURE_TLS", raising=False)
        out_zip = tmp_path / "ws.zip"
        args = types.SimpleNamespace(
            workspace_command="bundle",
            tunnel_url=f"https://127.0.0.1:{port}",
            scope="fullstack",
            output=str(out_zip),
        )
        rc = cli.cmd_workspace(args)
        assert rc != 0, "workspace bundle must reject untrusted self-signed cert"
        assert not out_zip.exists()
        assert captured_auth == [], f"Authorization header leaked over untrusted TLS: {captured_auth}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "spoof_url",
    [
        "https://localhost.evil.com",
        "https://evil.com/127.0.0.1",
        "https://127.0.0.1@evil.com",
        "https://[::ffff:127.0.0.1]",
        "https://aitheros-fake.evil.com",
    ],
)
def test_t5_c1_02_grid_mesh_request_enforces_tls_on_spoof_urls(monkeypatch, spoof_url: str):
    monkeypatch.setenv("AITHER_INTERNAL_SECRET", "MASTER_SECRET_XYZ")
    monkeypatch.setenv("AITHER_NODE_GATEWAY_URL", spoof_url)
    monkeypatch.delenv("AITHER_TLS_INSECURE", raising=False)
    monkeypatch.delenv("AITHER_INSECURE_TLS", raising=False)

    seen_contexts: list[ssl.SSLContext] = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return b'{"ok": true}'

    def _fake_urlopen(req, *, context=None, timeout=None):
        seen_contexts.append(context)
        return _FakeResp()

    with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        ok, _ = cli._grid_mesh_request("GET", "/v1/nodes", need_key=True)

    assert ok is True
    assert len(seen_contexts) == 1
    ctx = seen_contexts[0]
    assert ctx.verify_mode == ssl.CERT_REQUIRED, f"CERT_NONE used on spoof URL {spoof_url}"
    assert ctx.check_hostname is True, f"check_hostname=False used on spoof URL {spoof_url}"


@pytest.mark.parametrize(
    "internal_url",
    [
        "https://127.0.0.1:8443",
        "https://localhost:8443",
        "https://[::1]:8443",
        "https://aitheros-gateway:8443",
    ],
)
def test_t5_c1_02_grid_mesh_request_allows_strict_loopback_and_docker_service(monkeypatch, internal_url: str):
    monkeypatch.setenv("AITHER_INTERNAL_SECRET", "MASTER_SECRET_XYZ")
    monkeypatch.setenv("AITHER_NODE_GATEWAY_URL", internal_url)
    seen_contexts: list[ssl.SSLContext] = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return b'{"ok": true}'

    with mock.patch("urllib.request.urlopen", side_effect=lambda req, context=None, timeout=None: (seen_contexts.append(context) or _FakeResp())):
        ok, _ = cli._grid_mesh_request("GET", "/v1/nodes", need_key=True)

    assert ok is True
    assert len(seen_contexts) == 1
    assert seen_contexts[0].verify_mode == ssl.CERT_NONE


# ── T5-C1-03: Read-only (0555/0444) source pack_install & clean rollback ─────


def _lock_readonly(root: Path) -> None:
    for r, _ds, fs in os.walk(root, topdown=False):
        for f in fs:
            p = Path(r) / f
            if not p.is_symlink():
                st = os.lstat(p)
                os.chmod(p, 0o555 if (st.st_mode & stat.S_IXUSR) else 0o444)
        rp = Path(r)
        if not rp.is_symlink():
            os.chmod(rp, 0o555)


def test_t5_c1_03_install_pack_dir_readonly_source_and_rollback(tmp_path: Path):
    src = tmp_path / "ro_pack"
    (src / "skills").mkdir(parents=True)
    (src / "brain_pack.yaml").write_text(
        "name: demo-agent\nidentity: demo-agent\nsystem_prompt: hi\n",
        encoding="utf-8",
    )
    (src / "skills" / "s.md").write_text("# skill\n", encoding="utf-8")
    script = src / "skills" / "run.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.chmod(script, 0o755)
    _lock_readonly(src)

    agents_root = tmp_path / "agents"
    try:
        # 1. Initial install from 0555/0444 source succeeds and restores user write bits (+x preserved)
        r1 = pack_install.install_pack_dir(src, agents_root=agents_root)
        assert r1["agent"] == "demo-agent"
        assert r1["created"] is True
        assert r1["changed"] is True
        dest = agents_root / "demo-agent"
        assert (dest / "agent.yaml").is_file()
        assert os.lstat(dest).st_mode & stat.S_IWUSR
        assert os.lstat(dest / "skills" / "s.md").st_mode & stat.S_IWUSR
        assert os.lstat(dest / "skills" / "run.sh").st_mode & stat.S_IXUSR

        # 2. Re-lock dest 0555/0444 and perform idempotent re-install
        _lock_readonly(dest)
        r2 = pack_install.install_pack_dir(src, agents_root=agents_root)
        assert r2["created"] is False
        assert r2["changed"] is False
        assert os.lstat(dest).st_mode & stat.S_IWUSR

        # 3. Failure during staging on fresh install cleans up dest completely (no poisoned 0555 dir!)
        agents_root_fail = tmp_path / "agents_fail"
        with mock.patch("pathlib.Path.write_text", side_effect=OSError("simulated disk full")):
            with pytest.raises(OSError, match="simulated disk full"):
                pack_install.install_pack_dir(src, agents_root=agents_root_fail)
        assert not (agents_root_fail / "demo-agent").exists(), "partial 0555 dir leaked after failure!"

        # Retry after failure succeeds cleanly without PackCollisionError!
        r3 = pack_install.install_pack_dir(src, agents_root=agents_root_fail)
        assert r3["created"] is True
        assert (agents_root_fail / "demo-agent" / "agent.yaml").is_file()
    finally:
        pack_install._ensure_user_writable(src, ignore_errors=True)
        pack_install._ensure_user_writable(agents_root, ignore_errors=True)


# ── T5-C1-05: Tar-Slip blocked in adk.shell.cli download & deployer.import_bundle ──


def _build_malicious_tar_bytes(entries: list[tuple[str, bytes | None, str | None]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data, sym_target in entries:
            ti = tarfile.TarInfo(name=name)
            if sym_target is not None:
                ti.type = tarfile.SYMTYPE
                ti.linkname = sym_target
                tf.addfile(ti)
            else:
                raw = data or b""
                ti.size = len(raw)
                tf.addfile(ti, io.BytesIO(raw))
    return buf.getvalue()


def test_t5_c1_05_shell_download_and_deployer_refuse_tar_slip(tmp_path: Path, monkeypatch):
    from adk.shell import cli as shell_cli
    from adk.shell import deployer as shell_deployer

    abs_victim = tmp_path / "pwned_abs.txt"
    rel_victim = tmp_path / "pwned_rel.txt"
    sym_victim = tmp_path / "pwned_sym.txt"

    cases = [
        ("relative", [("ok.txt", b"ok\n", None), ("../../pwned_rel.txt", b"REL_ESCAPE\n", None)]),
        ("absolute", [("ok.txt", b"ok\n", None), (str(abs_victim), b"ABS_ESCAPE\n", None)]),
        ("symlink", [("ok.txt", b"ok\n", None), ("evil_link", None, str(sym_victim))]),
    ]

    # 1. Test adk.shell.deployer.import_bundle refuses all 3 tar-slip payloads
    monkeypatch.setattr(shell_deployer, "DEPLOY_DIR", tmp_path / "deploy")
    dep = shell_deployer.Deployer()
    for label, entries in cases:
        bundle = tmp_path / f"bundle_{label}.tar.gz"
        bundle.write_bytes(_build_malicious_tar_bytes(entries))
        with pytest.raises(AwpackError):
            asyncio.run(dep.import_bundle(bundle))

    assert not abs_victim.exists()
    assert not rel_victim.exists()
    assert not sym_victim.exists()

    # 2. Test adk.shell.cli download() refuses traversal pack_id AND refuses all 3 tar-slip payloads
    with pytest.raises(SystemExit) as bad_id_exc:
        shell_cli.commands["download"].callback(
            pack_id="../../evil",
            output_dir=str(tmp_path / "dl_bad"),
            extract=True,
            portal_url="http://127.0.0.1:1",
        )
    assert bad_id_exc.value.code != 0

    for label, entries in cases:
        tar_bytes = _build_malicious_tar_bytes(entries)

        class _TarHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if "/marketplace/packs/" in self.path:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"name":"demo"}')
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(tar_bytes)

            def log_message(self, *_a):
                return

        srv = socketserver.TCPServer(("127.0.0.1", 0), _TarHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            out_dir = tmp_path / f"dl_{label}" / "nested"
            with pytest.raises(SystemExit) as exc:
                shell_cli.commands["download"].callback(
                    pack_id="demo",
                    output_dir=str(out_dir),
                    extract=True,
                    portal_url=f"http://127.0.0.1:{port}",
                )
            assert exc.value.code != 0, f"download -x did not reject {label} tar-slip"
        finally:
            srv.shutdown()
            srv.server_close()

    assert not abs_victim.exists()
    assert not rel_victim.exists()
    assert not sym_victim.exists()


# ── T5-C3-01: Remote TLS verification in mail_mcp.py, choose.py, commands/mail.py ──


def test_t5_c3_01_mail_mcp_enforces_tls_on_remote_and_spoof_hosts(tmp_path: Path, monkeypatch):
    import socket
    from adk.harnesses import mail_mcp

    assert "/mnt/c/" not in mail_mcp.DEFAULT_CA_BUNDLE
    monkeypatch.delenv("AITHER_CA_BUNDLE", raising=False)
    monkeypatch.delenv("AITHER_TLS_VERIFY", raising=False)
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))

    for remote_host in ("mail.company.example", "10.89.evil.com", "localhost.evil.com"):
        ctx = mail_mcp._ssl_context(remote_host)
        assert ctx.verify_mode == ssl.CERT_REQUIRED, f"CERT_NONE used for {remote_host}"
        assert ctx.check_hostname is True, f"check_hostname=False used for {remote_host}"

    for local_host in ("127.0.0.1", "localhost", "::1", "10.89.0.5"):
        ctx = mail_mcp._ssl_context(local_host)
        assert ctx.verify_mode == ssl.CERT_NONE, f"expected loopback/container relaxation for {local_host}"

    if shutil.which("openssl") is None:
        pytest.skip("openssl not installed")

    cert_file, key_file = _make_self_signed_cert(tmp_path)
    captured: list[tuple[str, str, str]] = []

    class _MailHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            captured.append(
                (self.path, self.headers.get("X-Internal-Key", ""), self.headers.get("Authorization", ""))
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, *_a):
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MailHandler)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    real_create_conn = socket.create_connection

    def _redirect_remote(address, *args, **kwargs):
        host, p = address
        if host == "mail.company.example":
            return real_create_conn(("127.0.0.1", port), *args, **kwargs)
        return real_create_conn(address, *args, **kwargs)

    try:
        monkeypatch.setenv("AITHER_MAIL_URL", f"https://mail.company.example:{port}")
        monkeypatch.setenv("AITHER_INTERNAL_SECRET", "INTERNAL_SECRET_DO_NOT_LEAK")
        monkeypatch.setenv("AITHER_API_KEY", "BEARER_TOKEN_DO_NOT_LEAK")
        with mock.patch("socket.create_connection", side_effect=_redirect_remote):
            with pytest.raises(ssl.SSLError):
                mail_mcp._default_request("GET", "/health", timeout=5.0)
        assert captured == [], f"Credentials leaked over untrusted TLS: {captured}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_t5_c3_01_choose_ctx_blocks_loopback_prefix_spoofs(tmp_path: Path, monkeypatch):
    from adk import choose

    monkeypatch.delenv("AITHER_DECIDE_CA", raising=False)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    monkeypatch.delenv("AITHER_CA_BUNDLE", raising=False)
    monkeypatch.delenv("AITHER_TLS_VERIFY", raising=False)
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))

    for spoof_url in (
        "https://localhost.evil.com",
        "https://127.0.0.1.evil.com",
        "https://127.0.0.1@evil.com",
        "https://[::1]:badport",
    ):
        ctx = choose._ctx(spoof_url)
        assert ctx is not None
        assert ctx.verify_mode == ssl.CERT_REQUIRED, f"CERT_NONE used on {spoof_url}"
        assert ctx.check_hostname is True, f"check_hostname=False used on {spoof_url}"

    for loopback_url in (
        "https://127.0.0.1:8000",
        "https://localhost:8000",
        "https://[::1]:8000",
    ):
        ctx = choose._ctx(loopback_url)
        assert ctx is not None
        assert ctx.verify_mode == ssl.CERT_NONE, f"loopback {loopback_url} should relax without CA bundle"

    assert choose._ctx("http://127.0.0.1:8000") is None


def test_t5_c3_01_probe_bridge_rejects_untrusted_remote_starttls_and_allows_loopback(tmp_path: Path, monkeypatch):
    if shutil.which("openssl") is None:
        pytest.skip("openssl not installed")

    import socket
    from adk.commands import mail as mail_cmd

    monkeypatch.delenv("AITHER_CA_BUNDLE", raising=False)
    monkeypatch.delenv("AITHER_TLS_VERIFY", raising=False)
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))

    cert_file, key_file = _make_self_signed_cert(tmp_path)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))

    captured_auth: list[str] = []

    class _StartTlsHandler(socketserver.StreamRequestHandler):
        def handle(self):
            conn = self.connection
            conn.sendall(b"220 mock.smtp ESMTP\r\n")
            tls_done = False
            while True:
                try:
                    data = conn.recv(4096)
                except OSError:
                    break
                if not data:
                    break
                for raw_line in data.decode("utf-8", errors="replace").splitlines():
                    upper = raw_line.upper()
                    if upper.startswith("EHLO"):
                        if tls_done:
                            conn.sendall(b"250-mock.smtp\r\n250 AUTH PLAIN\r\n")
                        else:
                            conn.sendall(b"250-mock.smtp\r\n250 STARTTLS\r\n")
                    elif upper.startswith("STARTTLS"):
                        conn.sendall(b"220 Ready to start TLS\r\n")
                        try:
                            conn = sctx.wrap_socket(conn, server_side=True)
                            tls_done = True
                        except ssl.SSLError:
                            return
                    elif upper.startswith("AUTH "):
                        captured_auth.append(raw_line)
                        conn.sendall(b"235 Authentication successful\r\n")
                    elif upper.startswith("QUIT"):
                        conn.sendall(b"221 Bye\r\n")
                        return
                    else:
                        conn.sendall(b"250 OK\r\n")

    class _ReuseTCPServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    srv = _ReuseTCPServer(("127.0.0.1", 0), _StartTlsHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    real_create_conn = socket.create_connection

    def _redirect_remote(address, *args, **kwargs):
        host, p = address
        if host == "mail.remote.example":
            return real_create_conn(("127.0.0.1", port), *args, **kwargs)
        return real_create_conn(address, *args, **kwargs)

    try:
        # Remote host MUST fail STARTTLS verification and NEVER transmit AUTH credentials
        with mock.patch("socket.create_connection", side_effect=_redirect_remote):
            ok_remote, detail_remote = mail_cmd.probe_bridge(
                "mail.remote.example", port, "alice@example.com", "SUPER_SECRET_SMTP_PASS", timeout=5.0
            )
        assert ok_remote is False, f"remote untrusted STARTTLS unexpectedly succeeded: {detail_remote}"
        assert captured_auth == [], f"SMTP AUTH credentials leaked to untrusted remote server: {captured_auth}"

        # Strict loopback 127.0.0.1 continues to work for local Proton Bridge
        ok_local, detail_local = mail_cmd.probe_bridge(
            "127.0.0.1", port, "alice@example.com", "SUPER_SECRET_SMTP_PASS", timeout=5.0
        )
        assert ok_local is True, f"loopback Bridge probe failed: {detail_local}"
        assert len(captured_auth) == 1
    finally:
        srv.shutdown()
        srv.server_close()

