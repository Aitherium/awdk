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
    from adk.shell.cli import cli as shell_cli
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


# ── T5-C7-01: Path traversal, arbitrary rmtree, Zip-Slip & symlink hardening in shell builtins ──


def test_t5_c7_01_agents_plugin_uninstall_install_info_and_register_block_traversal_and_zip_slip(
    tmp_path: Path, monkeypatch
):
    import tempfile
    import zipfile
    from adk.shell.plugins.builtins.agents import AgentsPlugin

    fake_home = tmp_path / "fake_home"
    aitheros = fake_home / ".aitheros"
    (aitheros / "identities").mkdir(parents=True)
    (aitheros / "packs").mkdir(parents=True)
    (aitheros / "agents").mkdir(parents=True)
    state_file = aitheros / "important_state.json"
    state_file.write_text('{"keep": true}\n', encoding="utf-8")

    victim_dir = fake_home / "victim_in_home"
    victim_dir.mkdir()
    (victim_dir / "keep.txt").write_text("safe", encoding="utf-8")

    outside_victim = tmp_path / "outside_victim"
    outside_victim.mkdir()
    (outside_victim / "keep.txt").write_text("safe", encoding="utf-8")

    secret_doc = fake_home / "secret_doc.yaml"
    secret_doc.write_text("name: SecretDoc\ndescription: top-secret-yaml-content\n", encoding="utf-8")

    # Symlink traps inside packs/, agents/, identities/
    os.symlink(str(outside_victim), aitheros / "packs" / "sym-agent")
    os.symlink(str(outside_victim), aitheros / "agents" / "sym-agent")
    os.symlink(str(secret_doc), aitheros / "identities" / "sym-agent.yaml")

    monkeypatch.setattr(AgentsPlugin, "_aitheros_home", staticmethod(lambda: aitheros))
    plugin = AgentsPlugin()

    # 1. _uninstall refuses traversal, "..", absolute paths, and symlink targets
    for bad in ("../../victim_in_home", "..", str(outside_victim), "sym-agent"):
        out = asyncio.run(plugin._uninstall([bad]))
        assert "ERROR" in out, f"_uninstall({bad!r}) should refuse, got: {out!r}"
    assert victim_dir.exists() and (victim_dir / "keep.txt").exists()
    assert outside_victim.exists() and (outside_victim / "keep.txt").exists()
    assert state_file.exists()
    assert secret_doc.exists()

    # 2. _agent_info and _register refuse traversal and symlink targets
    for bad in ("../../secret_doc", "..", "sym-agent"):
        info_out = asyncio.run(plugin._agent_info([bad]))
        assert "ERROR" in info_out and "top-secret-yaml-content" not in info_out
        reg_out = asyncio.run(plugin._register([bad]))
        assert "ERROR" in reg_out

    # 3. _install refuses traversal/non-string identity.yaml names
    for idx, yaml_body in enumerate(
        (
            "name: ../../escaped_agent\n",
            "name: ..\n",
            f"name: {tmp_path}/abs_escaped\n",
            "name: 12345\n",
            "name:\n  - list_not_str\n",
        )
    ):
        pkg_dir = tmp_path / f"bad_pkg_{idx}"
        pkg_dir.mkdir()
        (pkg_dir / "identity.yaml").write_text(yaml_body, encoding="utf-8")
        (pkg_dir / "config.yaml").write_text("overwritten: true\n", encoding="utf-8")
        out = asyncio.run(plugin._install([str(pkg_dir)]))
        assert "ERROR" in out, f"_install({yaml_body!r}) should refuse, got: {out!r}"
    assert not (fake_home / "escaped_agent.yaml").exists()
    assert not (aitheros / "config.yaml").exists()

    # 4. _install refuses Zip-Slip AND symlink zip members and leaks zero temp dirs
    tmp_root = tmp_path / "isolated_tmp"
    tmp_root.mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_root))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_root))

    slip_zip = tmp_path / "slip.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../../pwned_zip.txt", "evil")
        zf.writestr("identity.yaml", "name: safe-agent\n")
    out_slip = asyncio.run(plugin._install([str(slip_zip)]))
    assert "ERROR" in out_slip
    assert not (tmp_path / "pwned_zip.txt").exists()
    assert list(tmp_root.iterdir()) == [], f"leaked temp dir after slip zip: {list(tmp_root.iterdir())}"

    sym_zip = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zi = zipfile.ZipInfo("identity.yaml")
        zi.create_system = 3  # Unix
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, str(secret_doc))
    out_sym = asyncio.run(plugin._install([str(sym_zip)]))
    assert "ERROR" in out_sym
    assert list(tmp_root.iterdir()) == [], f"leaked temp dir after symlink zip: {list(tmp_root.iterdir())}"

    # 5. Valid zip installs cleanly and cleans up temp dir
    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("pkg/identity.yaml", "name: Valid Agent\nrole: helper\n")
        zf.writestr("pkg/config.yaml", "mode: ok\n")
    out_good = asyncio.run(plugin._install([str(good_zip)]))
    assert "Installed **Valid Agent** (`valid-agent`)" in out_good
    assert (aitheros / "identities" / "valid-agent.yaml").is_file()
    assert (aitheros / "agents" / "valid-agent" / "config.yaml").is_file()
    assert list(tmp_root.iterdir()) == [], f"leaked temp dir after valid zip: {list(tmp_root.iterdir())}"

    # Clean uninstall of valid-agent works
    out_un = asyncio.run(plugin._uninstall(["valid-agent"]))
    assert "Uninstalled **valid-agent**" in out_un
    assert not (aitheros / "identities" / "valid-agent.yaml").exists()
    assert not (aitheros / "agents" / "valid-agent").exists()


def test_t5_c7_01_packs_plugin_and_app_plugin_block_traversal_and_symlinks(tmp_path: Path, monkeypatch):
    import httpx
    from adk.shell.plugins.builtins.app import AppPlugin
    from adk.shell.plugins.builtins.packs import PacksPlugin, sync_entitled_packs

    packs_root = tmp_path / "home" / ".aitheros" / "packs"
    packs_root.mkdir(parents=True)
    work_cwd = tmp_path / "work" / "sub"
    work_cwd.mkdir(parents=True)
    monkeypatch.chdir(work_cwd)

    tar_bytes = _build_malicious_tar_bytes([("payload.txt", b"pwned-via-sync\n", None)])

    class _FakeResp:
        def __init__(self, status_code: int = 200, json_data=None, content: bytes = b""):
            self.status_code = status_code
            self._json = json_data
            self.content = content
            self.headers: dict[str, str] = {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("err", request=None, response=self)

        def json(self):
            return self._json

    # 1. PacksPlugin._install refuses marketplace JSON returning traversal/absolute pack name
    for bad_name in ("../escaped_pack", "/tmp/escaped_pack", ".."):
        class _FakeClientInstall:
            def __init__(self, **_kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def get(self, url, **_kw):
                if "/marketplace/packs/" in url:
                    return _FakeResp(200, json_data={"name": bad_name})
                return _FakeResp(200, content=tar_bytes)

        plugin = PacksPlugin()
        plugin.auth = types.SimpleNamespace(get_headers=lambda: {})
        with mock.patch("adk.shell.plugins.builtins.packs.httpx.Client", _FakeClientInstall):
            out = plugin._install("legit-id", ["--extract"])
        assert "ERROR" in out, f"_install should reject {bad_name!r}, got: {out!r}"
    assert not (tmp_path / "work" / "escaped_pack.tar.gz").exists()

    # 2. PacksPlugin._sync and _download_verify_install refuse traversal listing_id before any I/O
    download_hits: list[str] = []

    class _FakeClientSync:
        def __init__(self, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def get(self, url, **_kw):
            if "/license/mine" in url:
                return _FakeResp(
                    200,
                    json_data={
                        "licenses": [
                            {"listing_id": "../../sync_new_outside", "status": "active"},
                        ]
                    },
                )
            download_hits.append(url)
            return _FakeResp(200, content=tar_bytes)

    plugin_sync = PacksPlugin()
    plugin_sync.auth = types.SimpleNamespace(get_headers=lambda: {})
    monkeypatch.setattr(PacksPlugin, "_packs_dir", staticmethod(lambda: packs_root))
    with mock.patch("adk.shell.plugins.builtins.packs.httpx.Client", _FakeClientSync):
        sync_out = plugin_sync._sync([])
    assert "failed: 1" in sync_out
    assert download_hits == [], f"unsafe pack_id triggered HTTP download: {download_hits}"
    assert not (tmp_path / "home" / "sync_new_outside").exists()

    ok_dvi, msg_dvi = plugin_sync._download_verify_install(
        "../../sync_new_outside", packs_root / "../../sync_new_outside"
    )
    assert ok_dvi is False and "unsafe" in msg_dvi
    assert not (tmp_path / "home" / "sync_new_outside").exists()

    # 3. PacksPlugin._uninstall refuses symlink inside packs_root
    sym_target = tmp_path / "outside_pack_victim"
    sym_target.mkdir()
    (sym_target / "keep.txt").write_text("safe", encoding="utf-8")
    os.symlink(str(sym_target), packs_root / "sym-pack")
    un_out = plugin_sync._uninstall("sym-pack")
    assert "ERROR" in un_out
    assert sym_target.exists() and (sym_target / "keep.txt").exists()

    # 4. Async sync_entitled_packs sibling refuses traversal listing_id without downloading
    async_hits: list[str] = []

    class _FakeAsyncClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, url, **_kw):
            if "/license/mine" in url:
                return _FakeResp(
                    200,
                    json_data={"licenses": [{"listing_id": "../../async_escape", "status": "active"}]},
                )
            async_hits.append(url)
            return _FakeResp(200, content=tar_bytes)

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    with mock.patch("adk.shell.plugins.builtins.packs.httpx.AsyncClient", _FakeAsyncClient):
        inst_n, fail_n = asyncio.run(sync_entitled_packs("tok", base_url="http://127.0.0.1:1"))
    assert inst_n == 0 and fail_n == 1
    assert async_hits == []
    assert not (tmp_path / "home" / "async_escape").exists()

    # 5. AppPlugin sibling: _scaffold_app refuses traversal rel_path & _delete refuses outside dir
    import adk.shell.plugins.builtins.app as app_mod

    apps_dir = tmp_path / "aither_apps"
    apps_dir.mkdir()
    monkeypatch.setattr(app_mod, "APPS_DIR", apps_dir)
    app_plugin = AppPlugin()
    demo_app = apps_dir / "demo"
    demo_app.mkdir()
    with pytest.raises(ValueError, match="Unsafe scaffold path"):
        asyncio.run(
            app_plugin._scaffold_app(
                "demo",
                {"source": "genesis-scaffold", "files": {"../../escaped_app_file.txt": "evil"}},
                demo_app,
            )
        )
    assert not (tmp_path / "escaped_app_file.txt").exists()

    outside_victim = tmp_path / "app_victim"
    outside_victim.mkdir()
    (outside_victim / "keep.txt").write_text("safe", encoding="utf-8")
    monkeypatch.setattr(
        app_mod,
        "_load_apps_state",
        lambda: {"apps": {"demo": {"dir": str(outside_victim)}}},
    )
    del_out = asyncio.run(app_plugin._delete(["demo"]))
    assert "ERROR" in del_out
    assert outside_victim.exists() and (outside_victim / "keep.txt").exists()


# ── T5-C9-01: shell cli pack_install/pack_remove, BundlePlugin, deploy.py ───


def test_t5_c9_01a_shell_pack_remove_and_install_block_traversal_and_symlinks(
    tmp_path: Path, monkeypatch
):
    from click.testing import CliRunner
    from adk.shell.cli import cli as shell_cli

    fake_home = tmp_path / "home"
    aitheros = fake_home / ".aitheros"
    packs_dir = aitheros / "packs"
    packs_dir.mkdir(parents=True)
    state_file = aitheros / "important_state.json"
    state_file.write_text('{"keep": true}\n', encoding="utf-8")

    victim_in_home = fake_home / "victim_in_home"
    victim_in_home.mkdir()
    (victim_in_home / "keep.txt").write_text("safe", encoding="utf-8")

    outside_victim = tmp_path / "outside_sym_victim"
    outside_victim.mkdir()
    (outside_victim / "keep.txt").write_text("safe", encoding="utf-8")
    os.symlink(str(outside_victim), packs_dir / "sym-pack")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    runner = CliRunner()
    download_called: list[str] = []

    def _forbid_download(*a, **kw):
        download_called.append(str(a))
        raise AssertionError("pack_remote.download must not be called for unsafe pack_id")

    monkeypatch.setattr("adk.pack_remote.download", _forbid_download)

    for bad in ("../../victim_in_home", "..", ".", "/tmp/abs_pack", "sym-pack", "a/b"):
        res_rm = runner.invoke(shell_cli, ["pack", "remove", bad, "--json"])
        assert res_rm.exit_code != 0, f"pack_remove({bad!r}) unexpectedly succeeded: {res_rm.output}"
        res_in = runner.invoke(shell_cli, ["pack", "install", bad, "--json"])
        assert res_in.exit_code != 0, f"pack_install({bad!r}) unexpectedly succeeded: {res_in.output}"

    assert download_called == []
    assert victim_in_home.exists() and (victim_in_home / "keep.txt").exists()
    assert outside_victim.exists() and (outside_victim / "keep.txt").exists()
    assert state_file.exists()

    # Valid read-only pack removes cleanly
    ro_pack = packs_dir / "valid-pack"
    ro_pack.mkdir()
    ro_file = ro_pack / "manifest.yaml"
    ro_file.write_text("id: valid-pack\n", encoding="utf-8")
    os.chmod(ro_file, 0o444)
    os.chmod(ro_pack, 0o555)
    res_ok = runner.invoke(shell_cli, ["pack", "remove", "valid-pack", "--json"])
    assert res_ok.exit_code == 0, f"valid read-only pack removal failed: {res_ok.output}"
    assert not ro_pack.exists()


def test_t5_c9_01b_bundle_plugin_blocks_tar_slip_links_and_bad_tenant_slug(
    tmp_path: Path, monkeypatch
):
    from adk.shell.plugins.builtins import bundle as bundle_mod

    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    plugin = bundle_mod.BundlePlugin()

    # 1. _pull refuses traversal / invalid tenant slugs before any HTTP call
    http_hits: list[str] = []

    async def _fake_http_forbid(url, headers, stream_to=None):
        http_hits.append(url)
        raise AssertionError("network must not be called for invalid tenant")

    monkeypatch.setattr(bundle_mod, "_http_get", _fake_http_forbid)
    for bad_tenant in ("../../evil", "..", "/tmp/abs", "bad/slug", "bad\\slug"):
        out = asyncio.run(plugin._pull([bad_tenant], {}))
        assert "Invalid tenant" in out, f"_pull({bad_tenant!r}) should reject, got: {out!r}"
    assert http_hits == []

    # Build malicious tarballs (Tar-Slip, absolute path, symlink, hardlink)
    def _make_tar(path: Path, builder) -> Path:
        with tarfile.open(path, "w:gz") as tf:
            builder(tf)
        return path

    def _add_file(tf: tarfile.TarFile, name: str, data: bytes) -> None:
        ti = tarfile.TarInfo(name=name)
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))

    def _add_link(tf: tarfile.TarFile, name: str, linkname: str, hard: bool = False) -> None:
        ti = tarfile.TarInfo(name=name)
        ti.type = tarfile.LNKTYPE if hard else tarfile.SYMTYPE
        ti.linkname = linkname
        tf.addfile(ti)

    escaped_slip = tmp_path / "bundle_escaped.txt"
    escaped_abs = tmp_path / "bundle_abs.txt"

    tar_slip = _make_tar(
        tmp_path / "slip.tar.gz",
        lambda tf: _add_file(tf, "pkg/../../bundle_escaped.txt", b"escaped"),
    )
    tar_abs = _make_tar(
        tmp_path / "abs.tar.gz",
        lambda tf: _add_file(tf, f"pkg/{escaped_abs}", b"abs"),
    )
    tar_sym = _make_tar(
        tmp_path / "sym.tar.gz",
        lambda tf: _add_link(tf, "pkg/evil_sym", str(tmp_path / "outside"), hard=False),
    )
    tar_hard = _make_tar(
        tmp_path / "hard.tar.gz",
        lambda tf: _add_link(tf, "pkg/evil_hard", str(tmp_path / "outside"), hard=True),
    )

    installer_ran: list[Path] = []

    async def _forbid_installer(target, *_a):
        installer_ran.append(target)
        return "should not run"

    monkeypatch.setattr(plugin, "_run_installer", _forbid_installer)

    # 2. _install_from_file rejects all 4 malicious tarballs
    for label, tp in (("slip", tar_slip), ("abs", tar_abs), ("sym", tar_sym), ("hard", tar_hard)):
        out = asyncio.run(plugin._install_from_file(tp, [], {}))
        assert "Extract failed:" in out, f"_install_from_file({label}) should fail, got: {out!r}"

    # 3. _pull rejects all 4 malicious tarballs and cleans up temp .tar.gz
    for label, tp in (("slip", tar_slip), ("abs", tar_abs), ("sym", tar_sym), ("hard", tar_hard)):
        raw_bytes = tp.read_bytes()

        async def _fake_download(_url, _headers, stream_to=None, _data=raw_bytes):
            if stream_to is not None:
                stream_to.write_bytes(_data)
            return {"status": 200, "headers": {}}

        monkeypatch.setattr(bundle_mod, "_http_get", _fake_download)
        out = asyncio.run(plugin._pull([f"demo-{label}"], {}))
        assert "Extract failed:" in out, f"_pull({label}) should fail, got: {out!r}"
        assert not (work / f"aitheros-demo-{label}.tar.gz").exists()

    assert not escaped_slip.exists()
    assert not escaped_abs.exists()
    assert installer_ran == []


def test_t5_c9_01c_deploy_tenant_agent_blocks_traversal_zip_slip_and_writes_0600_env(
    tmp_path: Path, monkeypatch
):
    import zipfile
    from adk import deploy as deploy_mod

    fake_home = tmp_path / "home"
    agents_root = fake_home / ".aither" / "agents"
    agents_root.mkdir(parents=True)
    outside_dir = tmp_path / "outside_deploy_victim"
    outside_dir.mkdir()
    os.symlink(str(outside_dir), agents_root / "sym-agent")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("AITHER_API_KEY", "sk_live_secret_deploy_key_999")
    monkeypatch.setattr(
        "adk.config.load_saved_config",
        lambda: {"api_key": "sk_live_secret_deploy_key_999", "tenant_id": "acme"},
    )

    # 1. Invalid slugs and symlinked deploy target refused before network
    for bad in ("../../escaped_deploy", "..", "/tmp/abs_deploy", "sym-agent"):
        args = types.SimpleNamespace(
            name=bad,
            tenant="acme",
            from_url="http://127.0.0.1:1/bad.zip",
            inference="cloud",
            api_key="sk_live_secret_deploy_key_999",
        )
        rc = deploy_mod.cmd_deploy_tenant_agent(args)
        assert rc == 1, f"cmd_deploy_tenant_agent({bad!r}) unexpectedly succeeded"
    assert not (fake_home / "escaped_deploy").exists()

    class _ZipResp:
        def __init__(self, data: bytes):
            self._data = data

        def read(self) -> bytes:
            return self._data

    def _zip_bytes(builder) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            builder(zf)
        return buf.getvalue()

    # 2. Zip-Slip and Unix symlink zip members rejected
    slip_data = _zip_bytes(lambda zf: zf.writestr("../../pwned_deploy_zip.txt", "evil"))

    def _add_sym_zip(zf: zipfile.ZipFile):
        zi = zipfile.ZipInfo("evil_sym")
        zi.create_system = 3
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")

    sym_data = _zip_bytes(_add_sym_zip)

    for label, zbytes in (("slip", slip_data), ("sym", sym_data)):
        with mock.patch("urllib.request.urlopen", return_value=_ZipResp(zbytes)):
            args = types.SimpleNamespace(
                name=f"badzip-{label}",
                tenant="acme",
                from_url="http://127.0.0.1:1/agent.zip",
                inference="cloud",
                api_key="sk_live_secret_deploy_key_999",
            )
            rc = deploy_mod.cmd_deploy_tenant_agent(args)
            assert rc == 1, f"expected rc=1 for {label} zip"
    assert not (fake_home / ".aither" / "pwned_deploy_zip.txt").exists()
    assert not (tmp_path / "pwned_deploy_zip.txt").exists()

    # 3. Valid slug + valid zip writes .env atomically with 0o600 permissions
    good_data = _zip_bytes(
        lambda zf: zf.writestr(
            ".env.template",
            "AITHER_API_KEY=\nAITHER_TENANT_ID=\nAITHER_CLOUD_MODE=\n",
        )
    )
    args = types.SimpleNamespace(
        name="good-agent",
        tenant="acme",
        from_url="http://127.0.0.1:1/good.zip",
        inference="cloud",
        api_key="sk_live_secret_deploy_key_999",
    )
    with (
        mock.patch("urllib.request.urlopen", return_value=_ZipResp(good_data)),
        mock.patch("adk.federation_lite.generate_keypair", side_effect=RuntimeError("skip-keys")),
        mock.patch("subprocess.run", side_effect=RuntimeError("stop-before-start")),
        mock.patch("subprocess.Popen", side_effect=RuntimeError("stop-before-start")),
    ):
        try:
            deploy_mod.cmd_deploy_tenant_agent(args)
        except RuntimeError:
            pass

    env_file = agents_root / "good-agent" / ".env"
    assert env_file.is_file(), ".env was not created for valid agent deploy"
    assert "AITHER_API_KEY=sk_live_secret_deploy_key_999" in env_file.read_text(encoding="utf-8")
    if os.name == "posix":
        mode = stat.S_IMODE(os.lstat(env_file).st_mode)
        assert mode == 0o600, f".env permissions must be 0o600, got {oct(mode)}"


# ── T5-C9-02: adk.mesh_ssh strict remote TLS verification ────────────────────


def test_t5_c9_02_mesh_ssh_enforces_strict_tls_for_remote_and_spoof_urls(
    tmp_path: Path, monkeypatch
):
    from adk import mesh_ssh
    from adk.harnesses import tell as tell_mod

    monkeypatch.delenv("AITHER_CA_BUNDLE", raising=False)
    monkeypatch.delenv("AITHER_TLS_VERIFY", raising=False)
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_INTERNAL_SECRET", "mesh-secret-xyz")
    monkeypatch.setenv("AITHER_AUTH_TOKEN", "mesh-bearer-abc")

    # 1. Remote, spoofed, non-CGNAT, IPv4-mapped IPv6, and malformed URLs MUST enforce strict TLS
    for url in (
        "https://mesh.attacker.example:8443/v1/mesh/ssh-keys",
        "https://localhost.attacker.example:8443/v1/mesh/ssh-keys",
        "https://127.0.0.1.nip.io:8443/v1/mesh/ssh-keys",
        "https://[::ffff:127.0.0.1]:8443/v1/mesh/ssh-keys",
        "https://[::ffff:100.64.0.1]:8443/v1/mesh/ssh-keys",
        "https://100.1.2.3:8443/v1/mesh/ssh-keys",
        "https://[::1]:badport/v1/mesh/ssh-keys",
    ):
        ctx = mesh_ssh._mesh_core_ssl_context(url)
        assert ctx is not None
        assert ctx.verify_mode == ssl.CERT_REQUIRED, f"CERT_NONE used for {url}"
        assert ctx.check_hostname is True, f"check_hostname=False used for {url}"

    # 2. Strict loopback and Tailscale CGNAT IPv4 relax only when no CA bundle is configured
    for local_url in (
        "https://127.0.0.1:8190/v1/mesh/ssh-keys",
        "https://localhost:8190/v1/mesh/ssh-keys",
        "https://[::1]:8190/v1/mesh/ssh-keys",
        "https://100.64.0.10:8190/v1/mesh/ssh-keys",
        "https://100.127.255.254:8190/v1/mesh/ssh-keys",
    ):
        ctx = mesh_ssh._mesh_core_ssl_context(local_url)
        assert ctx is not None
        assert ctx.verify_mode == ssl.CERT_NONE, f"expected local/tailnet relaxation for {local_url}"
    assert mesh_ssh._mesh_core_ssl_context("http://127.0.0.1:8190/v1/mesh/ssh-keys") is None

    # 3. pull_mesh_ssh_keys and publish_mesh_ssh_keys pass strict CERT_REQUIRED for remote URLs
    seen_ctxs: list[ssl.SSLContext] = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return b'{"pubkeys": [], "keys_published": 1}'

    def _capture_urlopen(req, *, timeout=None, context=None):
        seen_ctxs.append(context)
        return _FakeResp()

    sample_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKeyForUnitTestOnly1234567890abcd test@local"
    with mock.patch("urllib.request.urlopen", side_effect=_capture_urlopen):
        mesh_ssh.pull_mesh_ssh_keys("demo-ns", mesh_core_urls=["https://mesh.attacker.example:8443"])
        mesh_ssh.publish_mesh_ssh_keys(
            "demo-ns",
            "host-a",
            [sample_key],
            mesh_core_urls=["https://localhost.attacker.example:8443"],
        )
    assert len(seen_ctxs) == 2
    for ctx in seen_ctxs:
        assert ctx is not None
        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.check_hostname is True

    # 4. Explicit AITHER_CA_BUNDLE enforces CERT_REQUIRED even on loopback/tailnet
    if shutil.which("openssl") is not None:
        cert_file, _ = _make_self_signed_cert(tmp_path)
        monkeypatch.setenv("AITHER_CA_BUNDLE", str(cert_file))
        ctx_ca = mesh_ssh._mesh_core_ssl_context("https://127.0.0.1:8190/v1/mesh/ssh-keys")
        assert ctx_ca is not None
        assert ctx_ca.verify_mode == ssl.CERT_REQUIRED
        assert ctx_ca.check_hostname is True
        monkeypatch.delenv("AITHER_CA_BUNDLE", raising=False)

    # 5. Sibling: adk.harnesses.tell._ssl_context enforces strict TLS for remote AITHERRELAY_URL
    monkeypatch.setattr(tell_mod, "CA_BUNDLE", tmp_path / "nonexistent-ca.pem")
    tell_ctx = tell_mod._ssl_context("https://relay.attacker.example:8443/v1/auth/relay-token")
    assert tell_ctx.verify_mode == ssl.CERT_REQUIRED
    assert tell_ctx.check_hostname is True


# ── R7-C15-03: adk.strata.LocalBackend._resolve cross-tenant & sibling-prefix traversal ──


def test_r7_c15_03_strata_local_backend_blocks_cross_tenant_sibling_prefix_and_symlinks(
    tmp_path: Path,
):
    from adk.strata import LocalBackend

    base = tmp_path / "strata_test"
    lb = LocalBackend(base_dir=base)

    # Seed legitimate tenant files
    assert asyncio.run(lb.write("bob", "secret.txt", "BOB_SECRET_TOKEN")) is True
    assert asyncio.run(lb.write("alice", "notes.txt", "ALICE_OWN_NOTE")) is True

    # 1. Cross-tenant read/write/delete/exists/list MUST be rejected
    with pytest.raises(ValueError, match="Path traversal detected"):
        lb._resolve("alice", "../bob/secret.txt")
    assert asyncio.run(lb.read("alice", "../bob/secret.txt")) is None
    assert asyncio.run(lb.exists("alice", "../bob/secret.txt")) is False
    assert asyncio.run(lb.write("alice", "../bob/secret.txt", "OVERWRITTEN")) is False
    assert asyncio.run(lb.delete("alice", "../bob/secret.txt")) is False
    assert asyncio.run(lb.read("bob", "secret.txt")) == b"BOB_SECRET_TOKEN"

    # 2. Sibling-prefix directory escape MUST be rejected and create no sibling file
    with pytest.raises(ValueError, match="Path traversal detected"):
        lb._resolve("alice", "../../strata_pwned/evil.txt")
    assert asyncio.run(lb.write("alice", "../../strata_pwned/evil.txt", "SIBLING_ESCAPED")) is False
    assert not (base / "strata_pwned" / "evil.txt").exists()
    assert not (base / "strata_pwned").exists()

    # 3. Symlink inside alice/ pointing to bob/secret.txt or outside base MUST be rejected
    alice_dir = base / "strata" / "alice"
    bob_secret = base / "strata" / "bob" / "secret.txt"
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("OUTSIDE_HOST_SECRET", encoding="utf-8")

    os.symlink(str(bob_secret), alice_dir / "link_to_bob.txt")
    os.symlink(str(outside_secret), alice_dir / "link_outside.txt")
    os.symlink(str(base / "strata" / "bob"), alice_dir / "link_dir_bob")

    for sym_path in ("link_to_bob.txt", "link_outside.txt", "link_dir_bob/secret.txt"):
        with pytest.raises(ValueError, match="Path traversal detected"):
            lb._resolve("alice", sym_path)
        assert asyncio.run(lb.read("alice", sym_path)) is None
        assert asyncio.run(lb.write("alice", sym_path, "CLOBBER")) is False
        assert asyncio.run(lb.delete("alice", sym_path)) is False

    # Listing alice must NOT expose symlink targets outside alice/ and must still show alice's file
    listed_alice = asyncio.run(lb.list("alice"))
    assert "notes.txt" in listed_alice
    assert not any("bob" in entry or "outside" in entry for entry in listed_alice)

    # 4. Malicious tenant names and absolute/NUL/backslash paths MUST raise ValueError
    for bad_tenant in ("", ".", "..", "../bob", "alice/bob", "a\\b", "a\x00b", "/etc", "C:evil"):
        with pytest.raises(ValueError, match="Invalid tenant"):
            lb._resolve(bad_tenant, "notes.txt")
        assert asyncio.run(lb.read(bad_tenant, "secret.txt")) is None
        assert asyncio.run(lb.list(bad_tenant)) == []

    for bad_path in ("/etc/passwd", "\\etc\\passwd", "C:\\Windows\\win.ini", "a\x00b", "..\\bob\\secret.txt"):
        with pytest.raises(ValueError, match="Path traversal detected"):
            lb._resolve("alice", bad_path)
        assert asyncio.run(lb.read("alice", bad_path)) is None

    # 5. Legitimate within-tenant operations continue working normally
    assert asyncio.run(lb.write("alice", "sub/ok.txt", "OK_DATA")) is True
    assert asyncio.run(lb.read("alice", "sub/ok.txt")) == b"OK_DATA"
    assert asyncio.run(lb.exists("alice", "sub/ok.txt")) is True
    assert "sub/ok.txt" in asyncio.run(lb.list("alice", prefix="sub/"))
    assert asyncio.run(lb.delete("alice", "sub/ok.txt")) is True
    assert asyncio.run(lb.exists("alice", "sub/ok.txt")) is False




