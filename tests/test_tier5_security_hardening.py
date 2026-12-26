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
