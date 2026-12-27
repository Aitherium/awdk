"""Tests for M2 :8150 HTTPS<->HTTP negotiation and unpublished brick PyPI-404 guards in awdk."""

from __future__ import annotations

import http.client
import importlib.util
import json
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

AWDK_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = AWDK_ROOT.parent


def _start_plain_http_router():
    class _H(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/health":
                body = {"ok": True, "service": "aither-fusion-standby"}
            elif self.path.startswith("/v1/fusion/presets"):
                body = {"presets": [{"id": "sovereign"}], "via": "http-standby"}
            elif self.path == "/v1/models":
                body = {"object": "list", "data": [{"id": "aitherzeal-35b"}]}
            else:
                self.send_response(404)
                self.end_headers()
                return
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = HTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def test_router_probe_and_urlopen_fall_back_https_to_http_against_live_server() -> None:
    from adk._router_probe import probe_router_8150, urlopen_with_scheme_fallback

    srv, port = _start_plain_http_router()
    try:
        resolved = probe_router_8150(f"https://127.0.0.1:{port}", timeout=2.0)
        assert resolved == f"http://127.0.0.1:{port}"

        used_url, status, raw = urlopen_with_scheme_fallback(
            f"https://127.0.0.1:{port}/v1/fusion/presets", timeout=2.0
        )
        assert used_url == f"http://127.0.0.1:{port}/v1/fusion/presets"
        assert status == 200
        assert json.loads(raw)["via"] == "http-standby"
    finally:
        srv.shutdown()
        srv.server_close()


def test_router_probe_falls_back_http_to_https_on_bad_status_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adk import _router_probe

    calls: list[str] = []

    def _fake_probe(url: str, *, timeout: float = 2.0) -> tuple[bool, BaseException | None]:
        _ = timeout
        calls.append(url)
        if url.startswith("http://"):
            return False, http.client.BadStatusLine("TLS handshake bytes")
        return True, None

    monkeypatch.setattr(_router_probe, "_probe_once", _fake_probe)
    resolved = _router_probe.probe_router_8150("http://127.0.0.1:8150")
    assert resolved == "https://127.0.0.1:8150"
    assert calls == ["http://127.0.0.1:8150/health", "https://127.0.0.1:8150/health"]


def test_daemon_proxy_fusion_retries_http_on_tls_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from adk.harnesses import daemon

    srv, port = _start_plain_http_router()
    monkeypatch.setenv("AWROUTER_URL", f"https://127.0.0.1:{port}")
    monkeypatch.setenv("AITHER_HARNESS_HOME", str(tmp_path / "harness"))
    try:
        app = daemon.create_app(token="tok-123")
        client = TestClient(app)
        resp = client.get(
            "/v1/fusion/presets",
            headers={"Authorization": "Bearer tok-123"},
        )
        assert resp.status_code == 200
        assert resp.json()["via"] == "http-standby"
    finally:
        srv.shutdown()
        srv.server_close()


def test_cli_fusion_api_request_retries_http_before_harness_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adk import cli

    srv, port = _start_plain_http_router()
    monkeypatch.setenv("AWROUTER_URL", f"https://127.0.0.1:{port}")
    # Point harness fallback at dead port 1 so only the http:// router fallback can succeed.
    monkeypatch.setenv("AITHER_HARNESS_URL", "http://127.0.0.1:1")
    try:
        args = SimpleNamespace(router_url="", harness_url="", tenant_id="", workspace_id="")
        status, payload, via = cli._fusion_api_request(args, "GET", "/v1/fusion/presets", timeout=2.0)
        assert status == 200
        assert via == f"http://127.0.0.1:{port}"
        assert payload["via"] == "http-standby"
    finally:
        srv.shutdown()
        srv.server_close()


def test_microscheduler_backend_flips_scheme_on_tls_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adk.core.backends.microscheduler import MicroSchedulerBackend

    backend = MicroSchedulerBackend(base_url="https://127.0.0.1:8150")
    seen_bases: list[str] = []

    class _FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"ok": True}

    class _FakeClient:
        def __init__(self, base: str) -> None:
            self._base = base

        def request(self, method: str, path: str, **kw: Any) -> _FakeResp:
            _ = (method, path, kw)
            seen_bases.append(self._base)
            if self._base.startswith("https://"):
                raise httpx.ConnectError("[SSL: WRONG_VERSION_NUMBER] wrong version number")
            return _FakeResp()

        def close(self) -> None:
            return None

    monkeypatch.setattr(backend, "_http", lambda: _FakeClient(backend.base_url))
    res = backend.health()
    assert res == {"ok": True}
    assert backend.base_url == "http://127.0.0.1:8150"
    assert seen_bases == ["https://127.0.0.1:8150", "http://127.0.0.1:8150"]


@pytest.mark.parametrize(
    "rel_path",
    [
        "plugins/antigravity/aither-router/mcp_server.py",
        "plugins/antigravity/awrouter/mcp_server.py",
        "plugins/antigravity/aither-fusion-copilot/mcp_server.py",
    ],
)
def test_antigravity_mcp_servers_http_json_fall_back_https_to_http(rel_path: str) -> None:
    path = AWDK_ROOT / rel_path
    spec = importlib.util.spec_from_file_location("test_ag_mcp_mod", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    srv, port = _start_plain_http_router()
    try:
        res = mod._http_json("GET", f"https://127.0.0.1:{port}/health", timeout=2.0)
        assert res["ok"] is True
        assert res["http_status"] == 200
        assert res["url"] == f"http://127.0.0.1:{port}/health"
    finally:
        srv.shutdown()
        srv.server_close()


def test_unpublished_monorepo_bricks_make_zero_pypi_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adk import bricks

    pypi_calls: list[str] = []

    def _forbid_latest(dist_name: str, timeout: float = 8.0):
        _ = timeout
        pypi_calls.append(dist_name)
        return None, "should not have queried PyPI"

    monkeypatch.setattr(bricks, "latest", _forbid_latest)

    for unpub in ("awengine", "awharness", "awpatch", "microsec"):
        assert bricks.is_pypi_published(unpub) is False
        row = bricks._row(
            unpub,
            unpub,
            "unlisted",
            {"version": "0.3.0", "editable": False, "location": None, "import_name": unpub},
            check_latest=True,
        )
        assert row["error"] is None
        assert row["pypi_published"] is False
        assert "not on PyPI" in row["action"]

        monkeypatch.setattr(
            bricks,
            "installed",
            lambda _d, _u=unpub: {
                "version": "0.3.0",
                "editable": False,
                "location": None,
                "import_name": _u,
            },
        )
        up = bricks.upgrade(unpub)
        assert up["ok"] is False
        assert "not published on PyPI" in up["error"]

    assert pypi_calls == []


def test_harness_parts_plan_install_skips_unpublished_bricks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adk import harness_parts

    monkeypatch.setattr(
        harness_parts,
        "UMBRELLA_BRICKS",
        (
            {"id": "awm", "dist": "awm", "spec": "awm", "kind": "pip", "pypi_published": True},
            {"id": "awmodel", "dist": "awmodel", "spec": "awmodel", "kind": "pip", "pypi_published": False},
        ),
    )
    plan = harness_parts.plan_install(
        pip_probe=lambda _d: None,
        command_probe=lambda _c: None,
        which=lambda _w: None,
        python="/usr/bin/python3",
    )
    assert [r["id"] for r in plan["to_install"]] == ["awm"]
    assert [r["id"] for r in plan["skipped_unpublished"]] == ["awmodel"]


def _start_openssl_tls_router(tmp_path: Path):
    if not shutil.which("openssl"):
        pytest.skip("openssl CLI not available")

    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1,DNS:localhost",
        ],
        check=True,
        capture_output=True,
    )

    class _H(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/health":
                body = {"ok": True, "service": "aither-tls-router"}
            elif self.path.startswith("/v1/fusion/presets"):
                body = {"presets": [{"id": "sovereign", "label": "Sovereign"}], "via": "tls-router"}
            elif self.path == "/v1/models":
                body = {"object": "list", "data": [{"id": "aitherzeal-35b"}]}
            elif self.path == "/llm/backends/snapshot":
                body = {"backends": {"tls_awzeal": {"healthy": True, "served_model": "aitherzeal-35b"}}}
            else:
                self.send_response(404)
                self.end_headers()
                return
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = HTTPServer(("127.0.0.1", 0), _H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port, cert


def test_real_openssl_tls_http_to_https_across_all_adk_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from fastapi.testclient import TestClient

    from adk import _router_probe, cli, local_inference
    from adk.core.backends.microscheduler import MicroSchedulerBackend
    from adk.harnesses import daemon

    srv, port, cert = _start_openssl_tls_router(tmp_path)
    monkeypatch.setenv("AITHER_CA_BUNDLE", str(cert))
    monkeypatch.setenv("AITHER_CA_CERT", str(cert))
    monkeypatch.setenv("AWROUTER_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("AITHER_MICROSCHEDULER_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("AITHER_HARNESS_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AITHER_HARNESS_HOME", str(tmp_path / "harness"))
    try:
        # 1. adk._router_probe
        assert _router_probe.probe_router_8150(f"http://127.0.0.1:{port}", timeout=2.0) == f"https://127.0.0.1:{port}"
        used_url, status, raw = _router_probe.urlopen_with_scheme_fallback(
            f"http://127.0.0.1:{port}/v1/fusion/presets", timeout=2.0
        )
        assert used_url == f"https://127.0.0.1:{port}/v1/fusion/presets"
        assert status == 200 and json.loads(raw)["via"] == "tls-router"

        # 2. MicroSchedulerBackend
        backend = MicroSchedulerBackend(base_url=f"http://127.0.0.1:{port}", timeout=2.0)
        assert backend.health()["service"] == "aither-tls-router"
        assert backend.base_url == f"https://127.0.0.1:{port}"
        backend.close()

        # 3. daemon._proxy_fusion
        app = daemon.create_app(token="tok-tls")
        resp = TestClient(app).get("/v1/fusion/presets", headers={"Authorization": "Bearer tok-tls"})
        assert resp.status_code == 200 and resp.json()["via"] == "tls-router"

        # 4. cli._fusion_api_request & cli._probe_spine_backend
        args = SimpleNamespace(router_url="", harness_url="", tenant_id="", workspace_id="")
        st, payload, via = cli._fusion_api_request(args, "GET", "/v1/fusion/presets", timeout=2.0)
        assert st == 200 and via == f"https://127.0.0.1:{port}" and payload["via"] == "tls-router"
        monkeypatch.setattr(
            cli,
            "_spine_info",
            lambda label, *, reachable=True: {
                "provider": "vllm",
                "base_url": f"http://127.0.0.1:{port}/v1",
                "api_key": "not-needed",
                "model": "aither-orchestrator",
                "display": f"{label} -- http://127.0.0.1:{port}",
                "reachable": reachable,
            },
        )
        spine_info = cli._probe_spine_backend()
        assert spine_info is not None and spine_info["base_url"] == f"https://127.0.0.1:{port}/v1"

        # 5. local_inference._probe_scheduler
        disc = asyncio.run(local_inference._probe_scheduler(f"http://127.0.0.1:{port}"))
        assert disc is not None and disc.found and disc.endpoint_url == f"https://127.0.0.1:{port}"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize(
    "rel_path",
    [
        "plugins/antigravity/aither-router/mcp_server.py",
        "plugins/antigravity/awrouter/mcp_server.py",
        "plugins/antigravity/aither-fusion-copilot/mcp_server.py",
    ],
)
def test_antigravity_mcp_servers_http_to_real_tls_and_cert_exclusion(
    tmp_path: Path, rel_path: str
) -> None:
    path = AWDK_ROOT / rel_path
    spec = importlib.util.spec_from_file_location("test_ag_mcp_tls_mod", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cert_err = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
    assert mod._is_tls_scheme_mismatch(cert_err) is False
    assert mod._should_retry_alternate_scheme("https://127.0.0.1:8150/health", cert_err) is False
    reset_err = ConnectionResetError(104, "Connection reset by peer")
    assert mod._should_retry_alternate_scheme("http://127.0.0.1:9443/health", reset_err) is True
    assert mod._should_retry_alternate_scheme("https://127.0.0.1:9443/health", reset_err) is False

    srv, port, _cert = _start_openssl_tls_router(tmp_path)
    try:
        res = mod._http_json("GET", f"http://127.0.0.1:{port}/health", timeout=2.0)
        assert res["ok"] is True
        assert res["http_status"] == 200
        assert res["url"] == f"https://127.0.0.1:{port}/health"
    finally:
        srv.shutdown()
        srv.server_close()


def test_cert_verification_error_not_misclassified_and_directional_retry() -> None:
    from adk._router_probe import is_tls_scheme_mismatch, should_retry_alternate_scheme

    cert_err = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
    wrapped = urllib.error.URLError(cert_err)
    assert is_tls_scheme_mismatch(cert_err) is False
    assert is_tls_scheme_mismatch(wrapped) is False
    assert should_retry_alternate_scheme("https://127.0.0.1:8150/health", wrapped) is False
    assert should_retry_alternate_scheme("http://127.0.0.1:8150/health", wrapped) is False

    # ConnectionResetError(104) / httpx.ReadError only upgrades http:// -> https://
    reset_err = ConnectionResetError(104, "Connection reset by peer")
    read_err = httpx.ReadError("[Errno 104] Connection reset by peer")
    read_err.__cause__ = reset_err
    assert is_tls_scheme_mismatch(reset_err) is False
    assert is_tls_scheme_mismatch(read_err) is False
    assert should_retry_alternate_scheme("http://127.0.0.1:9443/health", read_err) is True
    assert should_retry_alternate_scheme("https://127.0.0.1:9443/health", read_err) is False

    # TimeoutError only retries on :8150 http:// -> https://
    to_err = httpx.ReadTimeout("timed out")
    assert should_retry_alternate_scheme("http://127.0.0.1:8150/health", to_err) is True
    assert should_retry_alternate_scheme("https://127.0.0.1:8150/health", to_err) is False
    assert should_retry_alternate_scheme("http://127.0.0.1:9000/health", to_err) is False


def test_adk_fusion_presets_succeeds_against_standalone_awrouter_serve(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import asyncio
    import uvicorn

    from adk import cli

    awrouter_pkg = str(REPO_ROOT / "AitherOS" / "packages" / "awrouter")
    if Path(awrouter_pkg).is_dir():
        monkeypatch.syspath_prepend(awrouter_pkg)
    monkeypatch.setitem(sys.modules, "lib.fusion_service", None)

    awrouter_reg = pytest.importorskip("awrouter.registry")
    awrouter_res = pytest.importorskip("awrouter.resolver")
    awrouter_srv = pytest.importorskip("awrouter.server")
    Backend, Registry = awrouter_reg.Backend, awrouter_reg.Registry
    ResolutionPolicy, Resolver = awrouter_res.ResolutionPolicy, awrouter_res.Resolver
    build_app = awrouter_srv.build_app

    reg = Registry()
    reg.register(Backend(id="local", base_url="http://127.0.0.1:9000", aliases=["quick-model"]))
    app = build_app(Resolver(reg, ResolutionPolicy()), mount_fusion=True)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = sock.getsockname()[1]

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[sock])), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                r = httpx.get(f"http://127.0.0.1:{port}/health", timeout=0.5)
                if r.status_code == 200:
                    break
            except Exception:
                time.sleep(0.05)

        args = SimpleNamespace(
            fusion_command="presets",
            json=False,
            router_url=f"http://127.0.0.1:{port}",
            harness_url="http://127.0.0.1:1",
            tenant_id="",
            workspace_id="",
        )
        rc = cli.cmd_fusion(args)
        assert rc == 0
        out = capsys.readouterr().out
        assert "sovereign" in out
        assert "balanced" in out
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        sock.close()


def test_awdelegate_chat_fallback_without_ca_bundle_and_cert_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adk import awdelegate

    class _ChatHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(length)
            payload = json.dumps(
                {
                    "choices": [{"message": {"role": "assistant", "content": "plain-http-ok"}}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 3},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = HTTPServer(("127.0.0.1", 0), _ChatHandler)
    plain_port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # Missing CA_BUNDLE on disk must still allow loopback plain-HTTP fallback.
        monkeypatch.setattr(awdelegate, "CA_BUNDLE", str(tmp_path / "missing-ca.pem"))
        monkeypatch.setattr(awdelegate, "HOME", tmp_path / "empty-home")
        msg, usage = awdelegate.chat(
            {"spine": f"https://127.0.0.1:{plain_port}"},
            "aitherzeal-35b",
            [{"role": "user", "content": "hi"}],
            None,
            64,
            2.0,
        )
        assert msg["content"] == "plain-http-ok"
        assert usage["completion_tokens"] == 3

        msg2, _ = awdelegate.chat(
            {"spine": f"http://127.0.0.1:{plain_port}"},
            "aitherzeal-35b",
            [{"role": "user", "content": "hi"}],
            None,
            64,
            2.0,
        )
        assert msg2["content"] == "plain-http-ok"
    finally:
        srv.shutdown()
        srv.server_close()

    # With an existing CA_BUNDLE that does NOT match a real TLS server, SSLCertVerificationError
    # must fail closed (never downgrade to http://).
    tls_srv, tls_port, _cert = _start_openssl_tls_router(tmp_path)
    other_ca, _other_key = (tmp_path / "other_ca.pem"), (tmp_path / "other_key.pem")
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(_other_key),
            "-out",
            str(other_ca),
            "-days",
            "1",
            "-subj",
            "/CN=unrelated-ca",
        ],
        check=True,
        capture_output=True,
    )
    try:
        monkeypatch.setattr(awdelegate, "CA_BUNDLE", str(other_ca))
        with pytest.raises(awdelegate.DriverError) as exc_info:
            awdelegate.chat(
                {"spine": f"https://127.0.0.1:{tls_port}"},
                "aitherzeal-35b",
                [{"role": "user", "content": "hi"}],
                None,
                64,
                2.0,
            )
        assert "SSLCertVerificationError" in str(exc_info.value) or "CERTIFICATE_VERIFY_FAILED" in str(
            exc_info.value
        )
    finally:
        tls_srv.shutdown()
        tls_srv.server_close()
