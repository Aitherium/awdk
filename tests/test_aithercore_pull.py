"""Tests for `adk aithercore pull <tenant>/<expert>` and cross-boundary awseal verification."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
AWSEAL_PKG = REPO_ROOT / "AitherOS" / "packages" / "awseal"
if AWSEAL_PKG.is_dir() and str(AWSEAL_PKG) not in sys.path:
    sys.path.insert(0, str(AWSEAL_PKG))

pytest.importorskip("awseal")
from awseal import keys as awseal_keys  # noqa: E402
from awseal import seal as awseal_seal  # noqa: E402

from adk import aithercore_local as acl  # noqa: E402
from adk import forge_bench_cli as fbc  # noqa: E402


class _MockGenesisAndS3Server:
    """In-process HTTP server emulating Genesis /cartridges endpoints + presigned S3 GET."""

    def __init__(
        self,
        *,
        tenant: str,
        expert: str,
        spine: str,
        filename: str,
        payload_bytes: bytes,
        seal_dict: Dict[str, Any],
        cert_dict: Dict[str, Any],
        reported_sha256: Optional[str] = None,
        genesis_status: int = 200,
        raw_cert_bytes: Optional[bytes] = None,
        wrap_cert_unless_raw: bool = False,
        cert_download_url: Optional[str] = None,
        cert_raw_url: Optional[str] = None,
        cert_url_override: Optional[str] = None,
        cert_raw_override: Optional[Tuple[int, bytes, str]] = None,
        expose_cert_s3_route: bool = False,
    ) -> None:
        self.tenant = tenant
        self.expert = expert
        self.spine = spine
        self.filename = filename
        self.payload_bytes = payload_bytes
        self.seal_dict = seal_dict
        self.cert_dict = cert_dict
        self.reported_sha256 = reported_sha256 or hashlib.sha256(payload_bytes).hexdigest()
        self.genesis_status = genesis_status
        self.raw_cert_bytes = raw_cert_bytes
        self.wrap_cert_unless_raw = wrap_cert_unless_raw
        self.cert_download_url = cert_download_url
        self.cert_raw_url = cert_raw_url
        self.cert_url_override = cert_url_override
        self.cert_raw_override = cert_raw_override
        self.expose_cert_s3_route = expose_cert_s3_route
        self.genesis_requests: List[Tuple[str, Dict[str, str]]] = []
        self.s3_requests: List[Tuple[str, Dict[str, str]]] = []
        self.cert_s3_requests: List[Tuple[str, Dict[str, str]]] = []
        self._server: Optional[HTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.base_url = ""

    def __enter__(self) -> "_MockGenesisAndS3Server":
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path.startswith("/s3/"):
                    if parsed.path.endswith("/cert.json"):
                        parent.cert_s3_requests.append((self.path, hdrs))
                        cert_body = (
                            parent.raw_cert_bytes
                            if parent.raw_cert_bytes is not None
                            else json.dumps(parent.cert_dict).encode("utf-8")
                        )
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(cert_body)))
                        self.end_headers()
                        self.wfile.write(cert_body)
                        return
                    parent.s3_requests.append((self.path, hdrs))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(parent.payload_bytes)))
                    self.end_headers()
                    self.wfile.write(parent.payload_bytes)
                    return

                parent.genesis_requests.append((self.path, hdrs))
                if parent.genesis_status != 200:
                    body = json.dumps({"error": "denied", "status": parent.genesis_status}).encode()
                    self.send_response(parent.genesis_status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if parsed.path.endswith("/download"):
                    dl_payload: Dict[str, Any] = {
                        "ok": True,
                        "cartridge_id": "crt_test01",
                        "tenant_id": parent.tenant,
                        "expert": parent.expert,
                        "spine_version": parent.spine,
                        "filename": parent.filename,
                        "download_url": f"{parent.base_url}/s3/tenants/{parent.tenant}/{parent.filename}?sig=ok",
                        "sha256": parent.reported_sha256,
                        "awseal_signature": parent.seal_dict,
                        "cert_url": parent.cert_url_override
                        or f"/v1/model-forge/cartridges/{parent.tenant}/{parent.expert}/cert",
                    }
                    if parent.cert_raw_url is not None:
                        dl_payload["cert_raw_url"] = parent.cert_raw_url
                    if parent.cert_download_url is not None:
                        dl_payload["cert_download_url"] = parent.cert_download_url
                    elif parent.expose_cert_s3_route:
                        dl_payload["cert_download_url"] = (
                            f"{parent.base_url}/s3/tenants/{parent.tenant}/cert.json?sig=ok"
                        )
                    body = json.dumps(dl_payload).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if parsed.path.endswith("/cert"):
                    if parent.cert_raw_override is not None:
                        st, raw_body, ctype = parent.cert_raw_override
                        self.send_response(st)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Content-Length", str(len(raw_body)))
                        self.end_headers()
                        self.wfile.write(raw_body)
                        return
                    qs = urllib.parse.parse_qs(parsed.query)
                    is_raw = qs.get("raw", [""])[0] == "1"
                    if parent.wrap_cert_unless_raw and not is_raw:
                        body = json.dumps(
                            {
                                "ok": True,
                                "cartridge_id": "crt_test01",
                                "cert": parent.cert_dict,
                            }
                        ).encode("utf-8")
                    elif parent.raw_cert_bytes is not None:
                        body = parent.raw_cert_bytes
                    else:
                        body = json.dumps(parent.cert_dict).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                self.send_response(404)
                self.end_headers()

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def _signed_fixture(tmp_path: Path):
    key_path = tmp_path / "signing.key"
    awseal_keys.generate(key_path)
    pub_hex = awseal_keys.public_key_hex(path=key_path)
    payload = b"GGUF-CARTRIDGE-ACME-LEGAL-14B-V1"
    sha = hashlib.sha256(payload).hexdigest()
    filename = "AitherCore-14B-legal-LoRA.gguf"
    seal_obj = awseal_seal.sign_files(
        {filename: sha},
        key_path=key_path,
        subject="acme/legal",
        meta={"cartridge_id": "crt_test01", "tenant_id": "acme", "expert_name": "legal"},
    )
    cert = {
        "schema_version": "aithercore.cartridge.cert.v1",
        "status": "CERTIFIED",
        "certified": True,
        "scores": {"before_domain_pct": 50.0, "after_domain_pct": 88.0, "domain_delta_pp": 38.0},
    }
    return payload, sha, filename, seal_obj.to_dict(), cert, pub_hex


def test_parse_cartridge_ref_validation():
    assert acl.parse_cartridge_ref("acme/legal") == ("acme", "legal")
    assert acl.parse_cartridge_ref("  tnt_acme/code-v2.1  ") == ("tnt_acme", "code-v2.1")
    for bad in ("", "noslash", "../evil/x", "acme/../x", "a/b/c", "/acme/legal", "acme\\legal", "acme:1/x"):
        with pytest.raises(ValueError, match="Invalid cartridge target"):
            acl.parse_cartridge_ref(bad)


def test_pull_cartridge_happy_path_with_awseal_and_s3_header_isolation(tmp_path: Path, monkeypatch):
    payload, sha, filename, seal_dict, cert, pub_hex = _signed_fixture(tmp_path)
    out_dir = tmp_path / "models"
    aither_dir = tmp_path / "aither"
    monkeypatch.setenv("AITHER_TOKEN", "tok-acme-123")

    with _MockGenesisAndS3Server(
        tenant="acme",
        expert="legal",
        spine="14b",
        filename=filename,
        payload_bytes=payload,
        seal_dict=seal_dict,
        cert_dict=cert,
    ) as srv:
        res = acl.pull_cartridge(
            "acme/legal",
            spine="14b",
            mount=True,
            genesis_url=srv.base_url,
            out_dir=out_dir,
            aither_dir=aither_dir,
            expect_public_key=pub_hex,
        )

    assert res["ok"] is True
    assert res["verified"] is True
    assert res["verifier"] == "awseal"
    assert res["mounted"] is True
    assert res["sha256"] == sha

    artifact_path = out_dir / "acme" / "legal" / filename
    assert artifact_path.read_bytes() == payload
    assert (out_dir / "acme" / "legal" / "cert.json").is_file()
    assert (out_dir / "acme" / "legal" / "awseal.json").is_file()

    reg = json.loads((aither_dir / "aithercore-cartridges.json").read_text(encoding="utf-8"))
    assert reg["pulled"]["acme/legal"]["sha256"] == sha
    assert reg["pulled"]["acme/legal"]["verified"] is True
    assert reg["mounted"]["acme/legal"]["path"] == str(artifact_path)

    # Authorization header MUST go to Genesis and MUST NOT go to presigned S3 URL
    assert len(srv.genesis_requests) == 2
    assert all(h.get("authorization") == "Bearer tok-acme-123" for _, h in srv.genesis_requests)
    assert len(srv.s3_requests) == 1
    assert "authorization" not in srv.s3_requests[0][1]

    # Backward-compatible mount of pulled & static catalog cartridges
    assert acl.register_mounted_cartridge("coding", cartridge_dir=out_dir, aither_dir=aither_dir)["entry"]["alias"] == "aithercore/coding"
    assert acl.register_mounted_cartridge("acme/legal", aither_dir=aither_dir)["entry"]["installed"] is True


def test_pull_cartridge_cryptography_fallback_without_awseal(tmp_path: Path, monkeypatch):
    payload, sha, filename, seal_dict, cert, pub_hex = _signed_fixture(tmp_path)
    monkeypatch.setitem(sys.modules, "awseal", None)
    monkeypatch.setenv("AITHER_TOKEN", "tok-fallback")

    with _MockGenesisAndS3Server(
        tenant="acme",
        expert="legal",
        spine="14b",
        filename=filename,
        payload_bytes=payload,
        seal_dict=seal_dict,
        cert_dict=cert,
    ) as srv:
        res = acl.pull_cartridge(
            "acme/legal",
            genesis_url=srv.base_url,
            out_dir=tmp_path / "models",
            aither_dir=tmp_path / "aither",
            expect_public_key=pub_hex,
        )
    assert res["ok"] is True
    assert res["verifier"] == "cryptography"
    assert res["sha256"] == sha


def test_pull_cartridge_tamper_fails_closed_and_cleans_partial_files(tmp_path: Path, monkeypatch):
    payload, sha, filename, seal_dict, cert, pub_hex = _signed_fixture(tmp_path)
    out_dir = tmp_path / "models"
    aither_dir = tmp_path / "aither"
    monkeypatch.setenv("AITHER_TOKEN", "tok-tamper")

    # 1. Payload bytes tampered (1 byte flipped) -> SHA-256 mismatch
    tampered_bytes = b"X" + payload[1:]
    with _MockGenesisAndS3Server(
        tenant="acme",
        expert="legal",
        spine="14b",
        filename=filename,
        payload_bytes=tampered_bytes,
        seal_dict=seal_dict,
        cert_dict=cert,
        reported_sha256=sha,
    ) as srv:
        with pytest.raises(acl.CartridgeVerificationError, match="SHA-256 mismatch"):
            acl.pull_cartridge(
                "acme/legal",
                genesis_url=srv.base_url,
                out_dir=out_dir,
                aither_dir=aither_dir,
            )
    assert not (out_dir / "acme").exists()
    assert not (aither_dir / "aithercore-cartridges.json").exists()

    # 2. Tampered Ed25519 signature (in both awseal and fallback modes)
    bad_seal = dict(seal_dict)
    sig_hex = bad_seal["signature"]
    flipped = ("0" if sig_hex[0] != "0" else "1") + sig_hex[1:]
    bad_seal["signature"] = flipped

    for disable_awseal in (False, True):
        if disable_awseal:
            monkeypatch.setitem(sys.modules, "awseal", None)
        with _MockGenesisAndS3Server(
            tenant="acme",
            expert="legal",
            spine="14b",
            filename=filename,
            payload_bytes=payload,
            seal_dict=bad_seal,
            cert_dict=cert,
        ) as srv:
            with pytest.raises(acl.CartridgeVerificationError):
                acl.pull_cartridge(
                    "acme/legal",
                    genesis_url=srv.base_url,
                    out_dir=out_dir,
                    aither_dir=aither_dir,
                )
        assert not (out_dir / "acme").exists()

    # 3. Untrusted public key mismatch fails closed
    with _MockGenesisAndS3Server(
        tenant="acme",
        expert="legal",
        spine="14b",
        filename=filename,
        payload_bytes=payload,
        seal_dict=seal_dict,
        cert_dict=cert,
    ) as srv:
        with pytest.raises(acl.CartridgeVerificationError):
            acl.pull_cartridge(
                "acme/legal",
                genesis_url=srv.base_url,
                out_dir=out_dir,
                aither_dir=aither_dir,
                expect_public_key="f" * 64,
            )


def test_resolve_genesis_token_priority_and_tenant_isolation(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AITHER_TOKEN", raising=False)
    monkeypatch.delenv("AITHER_API_KEY", raising=False)

    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps(
            {
                "version": 1,
                "active_profile": "idp.aitherium.com::beta",
                "profiles": {
                    "local": {"kind": "local", "access_token": "aither_root_local"},
                    "idp.aitherium.com::beta": {
                        "kind": "session",
                        "access_token": "tok-beta",
                        "tenant_id": "tnt_beta",
                        "tenant_slug": "beta",
                        "issued_at": "2026-12-20T10:00:00Z",
                        "expires_at": "2099-01-01T00:00:00Z",
                    },
                    "idp.aitherium.com::acme": {
                        "kind": "session",
                        "access_token": "tok-acme",
                        "tenant_id": "tnt_acme",
                        "tenant_slug": "acme",
                        "issued_at": "2026-12-20T11:00:00Z",
                        "expires_at": "2099-01-01T00:00:00Z",
                    },
                    "idp.aitherium.com::expired": {
                        "kind": "session",
                        "access_token": "tok-expired",
                        "tenant_id": "tnt_expired",
                        "tenant_slug": "expired",
                        "issued_at": "2026-12-20T11:00:00Z",
                        "expires_at": "2020-01-01T00:00:00Z",
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    # Tenant-scoped auth.json selection selects matching tenant, rejects expired & foreign
    assert fbc.resolve_genesis_token(tenant="acme", aither_dir=tmp_path) == "tok-acme"
    assert fbc.resolve_genesis_token(tenant="gamma", aither_dir=tmp_path) == ""
    assert fbc.resolve_genesis_token(tenant="expired", aither_dir=tmp_path) == ""

    # AITHER_API_KEY overrides auth.json, AITHER_TOKEN overrides AITHER_API_KEY
    monkeypatch.setenv("AITHER_API_KEY", "api-key-1")
    assert fbc.resolve_genesis_token(tenant="acme", aither_dir=tmp_path) == "api-key-1"
    monkeypatch.setenv("AITHER_TOKEN", "env-tok-1")
    assert fbc.resolve_genesis_token(tenant="acme", aither_dir=tmp_path) == "env-tok-1"
    assert fbc.resolve_genesis_token("explicit-tok", tenant="acme", aither_dir=tmp_path) == "explicit-tok"


@pytest.mark.parametrize("status_code", [401, 402, 403, 404])
def test_pull_cartridge_http_errors_fail_closed(tmp_path: Path, status_code: int):
    payload, sha, filename, seal_dict, cert, _ = _signed_fixture(tmp_path)
    with _MockGenesisAndS3Server(
        tenant="acme",
        expert="legal",
        spine="14b",
        filename=filename,
        payload_bytes=payload,
        seal_dict=seal_dict,
        cert_dict=cert,
        genesis_status=status_code,
    ) as srv:
        with pytest.raises(acl.CartridgePullError, match=f"HTTP {status_code}"):
            acl.pull_cartridge(
                "acme/legal",
                genesis_url=srv.base_url,
                out_dir=tmp_path / "models",
                aither_dir=tmp_path / "aither",
            )


def test_cli_aithercore_pull_parses_and_outputs_json(tmp_path: Path, monkeypatch, capsys):
    payload, sha, filename, seal_dict, cert, pub_hex = _signed_fixture(tmp_path)
    monkeypatch.setenv("AITHER_TOKEN", "tok-cli")
    monkeypatch.setenv("AITHER_CARTRIDGE_PUBLIC_KEY", pub_hex)

    with _MockGenesisAndS3Server(
        tenant="acme",
        expert="legal",
        spine="14b",
        filename=filename,
        payload_bytes=payload,
        seal_dict=seal_dict,
        cert_dict=cert,
    ) as srv:
        ap = argparse.ArgumentParser()
        sub = ap.add_subparsers(dest="command")
        acl.register_aithercore_subparsers(sub)
        ns = ap.parse_args(
            [
                "aithercore",
                "pull",
                "acme/legal",
                "--spine",
                "14b",
                "--genesis-url",
                srv.base_url,
                "--out-dir",
                str(tmp_path / "cli_models"),
                "--json",
            ]
        )
        # Isolate ~/.aither for CLI test
        monkeypatch.setattr(Path, "home", lambda: tmp_path / "fake_home")
        rc = acl.cmd_aithercore(ns)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        assert out["target"] == "acme/legal"
        assert out["sha256"] == sha


def _dual_signed_fixture(tmp_path: Path):
    key_path = tmp_path / "dual_signing.key"
    awseal_keys.generate(key_path)
    pub_hex = awseal_keys.public_key_hex(path=key_path)
    payload = b"GGUF-CARTRIDGE-M2-DUAL-SEAL-V1"
    sha = hashlib.sha256(payload).hexdigest()
    filename = "AitherCore-14B-legal-LoRA.gguf"
    # Match aithercore_lora_factory.py: unsorted keys, indent=2 + trailing newline
    cert = {
        "schema_version": "aithercore.cartridge.cert.v1",
        "status": "CERTIFIED",
        "certified": True,
        "scores": {"before_domain_pct": 54.0, "after_domain_pct": 90.2, "domain_delta_pp": 36.2},
        "artifacts": {"lora_gguf": filename, "lora_sha256": sha},
    }
    raw_cert_bytes = (json.dumps(cert, indent=2) + "\n").encode("utf-8")
    stage_dir = tmp_path / "stage"
    stage_dir.mkdir(parents=True, exist_ok=True)
    (stage_dir / filename).write_bytes(payload)
    (stage_dir / "cert.json").write_bytes(raw_cert_bytes)
    seal_obj = awseal_seal.sign(
        stage_dir,
        key_path=key_path,
        subject="acme/legal",
        meta={"cartridge_id": "crt_test01", "tenant_id": "acme", "expert_name": "legal"},
    )
    return payload, sha, filename, seal_obj.to_dict(), cert, raw_cert_bytes, pub_hex


@pytest.mark.parametrize("disable_awseal", [False, True])
@pytest.mark.parametrize("use_cert_download_url", [False, True])
def test_pull_cartridge_m2_dual_seal_via_raw_cert_and_presigned_s3(
    tmp_path: Path,
    monkeypatch,
    disable_awseal: bool,
    use_cert_download_url: bool,
):
    payload, sha, filename, seal_dict, cert, raw_cert_bytes, pub_hex = _dual_signed_fixture(tmp_path)
    if disable_awseal:
        monkeypatch.setitem(sys.modules, "awseal", None)
    monkeypatch.setenv("AITHER_TOKEN", "tok-dual-seal")
    out_dir = tmp_path / "models"
    aither_dir = tmp_path / "aither"

    with _MockGenesisAndS3Server(
        tenant="acme",
        expert="legal",
        spine="14b",
        filename=filename,
        payload_bytes=payload,
        seal_dict=seal_dict,
        cert_dict=cert,
        raw_cert_bytes=raw_cert_bytes,
        wrap_cert_unless_raw=not use_cert_download_url,
        cert_raw_url="/v1/model-forge/cartridges/acme/legal/cert?raw=1"
        if not use_cert_download_url
        else None,
        expose_cert_s3_route=use_cert_download_url,
    ) as srv:
        res = acl.pull_cartridge(
            "acme/legal",
            spine="14b",
            genesis_url=srv.base_url,
            out_dir=out_dir,
            aither_dir=aither_dir,
            expect_public_key=pub_hex,
        )

    assert res["ok"] is True
    assert res["verifier"] == ("cryptography" if disable_awseal else "awseal")
    dest_dir = out_dir / "acme" / "legal"
    assert (dest_dir / "cert.json").read_bytes() == raw_cert_bytes
    assert awseal_seal.verify(dest_dir, expect_key=pub_hex)["ok"] is True
    if use_cert_download_url:
        assert len(srv.cert_s3_requests) == 1
        assert "authorization" not in srv.cert_s3_requests[0][1]
    else:
        assert any("raw=1" in p for p, _ in srv.genesis_requests)


@pytest.mark.parametrize("disable_awseal", [False, True])
def test_pull_cartridge_tampered_cert_json_fails_closed_both_modes(
    tmp_path: Path,
    monkeypatch,
    disable_awseal: bool,
):
    payload, _, filename, seal_dict, cert, raw_cert_bytes, pub_hex = _dual_signed_fixture(tmp_path)
    if disable_awseal:
        monkeypatch.setitem(sys.modules, "awseal", None)
    monkeypatch.setenv("AITHER_TOKEN", "tok-tamper-cert")
    out_dir = tmp_path / "models"
    tampered_cert = dict(cert)
    tampered_cert["status"] = "TAMPERED"
    tampered_raw = (json.dumps(tampered_cert, indent=2) + "\n").encode("utf-8")

    with _MockGenesisAndS3Server(
        tenant="acme",
        expert="legal",
        spine="14b",
        filename=filename,
        payload_bytes=payload,
        seal_dict=seal_dict,
        cert_dict=tampered_cert,
        raw_cert_bytes=tampered_raw,
    ) as srv:
        with pytest.raises(acl.CartridgeVerificationError, match="cert.json digest mismatch"):
            acl.pull_cartridge(
                "acme/legal",
                genesis_url=srv.base_url,
                out_dir=out_dir,
                aither_dir=tmp_path / "aither",
                expect_public_key=pub_hex,
            )
    assert not (out_dir / "acme").exists()


@pytest.mark.parametrize("disable_awseal", [False, True])
def test_verify_cartridge_seal_rejects_missing_or_malformed_sealed_cert(
    tmp_path: Path,
    monkeypatch,
    disable_awseal: bool,
):
    payload, sha, filename, seal_dict, cert, _, pub_hex = _dual_signed_fixture(tmp_path)
    if disable_awseal:
        monkeypatch.setitem(sys.modules, "awseal", None)
    artifact_path = tmp_path / filename
    artifact_path.write_bytes(payload)

    with pytest.raises(acl.CartridgeVerificationError, match="cert.json"):
        acl.verify_cartridge_seal(
            seal_dict,
            artifact_path,
            sha,
            artifact_name=filename,
            expect_public_key=pub_hex,
            cert_bytes=None,
        )

    out_dir = tmp_path / "models"
    monkeypatch.setenv("AITHER_TOKEN", "tok-malformed-cert")
    for bad_body in (b"{malformed-json", b"[]"):
        with _MockGenesisAndS3Server(
            tenant="acme",
            expert="legal",
            spine="14b",
            filename=filename,
            payload_bytes=payload,
            seal_dict=seal_dict,
            cert_dict=cert,
            cert_raw_override=(200, bad_body, "application/json"),
        ) as srv:
            with pytest.raises(acl.CartridgeVerificationError):
                acl.pull_cartridge(
                    "acme/legal",
                    genesis_url=srv.base_url,
                    out_dir=out_dir,
                    aither_dir=tmp_path / "aither",
                    expect_public_key=pub_hex,
                )
        assert not (out_dir / "acme").exists()


def test_pull_cartridge_rejects_cross_origin_cert_url_without_leaking_bearer(
    tmp_path: Path, monkeypatch
):
    payload, _, filename, seal_dict, cert, pub_hex = _signed_fixture(tmp_path)
    monkeypatch.setenv("AITHER_TOKEN", "SUPER_SECRET_BEARER")
    trap_requests: List[Tuple[str, Dict[str, str]]] = []

    class _TrapHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            trap_requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
            self.send_response(200)
            self.end_headers()

    trap_srv = HTTPServer(("127.0.0.1", 0), _TrapHandler)
    trap_port = trap_srv.server_address[1]
    t = threading.Thread(target=trap_srv.serve_forever, daemon=True)
    t.start()
    out_dir = tmp_path / "models"
    try:
        with _MockGenesisAndS3Server(
            tenant="acme",
            expert="legal",
            spine="14b",
            filename=filename,
            payload_bytes=payload,
            seal_dict=seal_dict,
            cert_dict=cert,
            cert_url_override=f"http://127.0.0.1:{trap_port}/steal-token",
        ) as srv:
            with pytest.raises(acl.CartridgePullError, match="cross-origin"):
                acl.pull_cartridge(
                    "acme/legal",
                    genesis_url=srv.base_url,
                    out_dir=out_dir,
                    aither_dir=tmp_path / "aither",
                    expect_public_key=pub_hex,
                )
    finally:
        trap_srv.shutdown()
        trap_srv.server_close()
        t.join(timeout=2.0)

    assert trap_requests == []
    assert not (out_dir / "acme").exists()


@pytest.mark.parametrize(
    "bad_filename",
    ["awseal.json", "AWSEAL.JSON", "cert.json", "seal.json", ".hidden", "../escape.gguf", "sub/file.gguf"],
)
def test_pull_cartridge_rejects_reserved_and_unsafe_filenames(
    tmp_path: Path, monkeypatch, bad_filename: str
):
    payload, _, _, seal_dict, cert, pub_hex = _signed_fixture(tmp_path)
    monkeypatch.setenv("AITHER_TOKEN", "tok-bad-fname")
    out_dir = tmp_path / "models"

    with _MockGenesisAndS3Server(
        tenant="acme",
        expert="legal",
        spine="14b",
        filename=bad_filename,
        payload_bytes=payload,
        seal_dict=seal_dict,
        cert_dict=cert,
    ) as srv:
        with pytest.raises(acl.CartridgePullError):
            acl.pull_cartridge(
                "acme/legal",
                genesis_url=srv.base_url,
                out_dir=out_dir,
                aither_dir=tmp_path / "aither",
                expect_public_key=pub_hex,
            )
    assert not (out_dir / "acme").exists()


def test_pull_cartridge_cleans_up_cert_and_seal_on_os_replace_failure(
    tmp_path: Path, monkeypatch
):
    payload, _, filename, seal_dict, cert, pub_hex = _signed_fixture(tmp_path)
    monkeypatch.setenv("AITHER_TOKEN", "tok-os-replace")
    out_dir = tmp_path / "models"
    real_replace = acl.os.replace

    def _fail_on_artifact(src, dst):
        if Path(dst).name == filename:
            raise OSError("simulated disk error")
        return real_replace(src, dst)

    monkeypatch.setattr(acl.os, "replace", _fail_on_artifact)
    with _MockGenesisAndS3Server(
        tenant="acme",
        expert="legal",
        spine="14b",
        filename=filename,
        payload_bytes=payload,
        seal_dict=seal_dict,
        cert_dict=cert,
    ) as srv:
        with pytest.raises(OSError, match="simulated disk error"):
            acl.pull_cartridge(
                "acme/legal",
                genesis_url=srv.base_url,
                out_dir=out_dir,
                aither_dir=tmp_path / "aither",
                expect_public_key=pub_hex,
            )
    assert not (out_dir / "acme").exists()


def test_root_adk_cli_main_aithercore_pull(tmp_path: Path, monkeypatch, capsys):
    from adk import cli as adk_cli

    payload, sha, filename, seal_dict, cert, raw_cert_bytes, pub_hex = _dual_signed_fixture(tmp_path)
    monkeypatch.setenv("ADK_NO_UPDATE_CHECK", "1")
    monkeypatch.setenv("AITHER_TOKEN", "tok-root-cli")
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "fake_home")
    cli_out = tmp_path / "cli_models"

    with _MockGenesisAndS3Server(
        tenant="acme",
        expert="legal",
        spine="14b",
        filename=filename,
        payload_bytes=payload,
        seal_dict=seal_dict,
        cert_dict=cert,
        raw_cert_bytes=raw_cert_bytes,
        wrap_cert_unless_raw=True,
    ) as srv:
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "adk",
                "aithercore",
                "pull",
                "acme/legal",
                "--spine",
                "14b",
                "--mount",
                "--genesis-url",
                srv.base_url,
                "--out-dir",
                str(cli_out),
                "--public-key",
                pub_hex,
                "--json",
            ],
        )
        with pytest.raises(SystemExit) as exc:
            adk_cli.main()
        assert exc.value.code == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        assert out["mounted"] is True
        assert out["sha256"] == sha

        # Verify `local` alias + tampered key exits 1
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "adk",
                "local",
                "pull",
                "acme/legal",
                "--genesis-url",
                srv.base_url,
                "--out-dir",
                str(tmp_path / "cli_models_bad"),
                "--public-key",
                "f" * 64,
                "--json",
            ],
        )
        with pytest.raises(SystemExit) as bad_exc:
            adk_cli.main()
        assert bad_exc.value.code == 1
        err_out = json.loads(capsys.readouterr().out)
        assert err_out["ok"] is False


def test_pull_cartridge_refuses_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Low-1: pull_cartridge refuses pre-existing symlinks on destination/parent paths."""
    monkeypatch.setenv("AITHER_TOKEN", "tok-symlink")
    payload, _, filename, seal_dict, cert, raw_cert_bytes, pub_hex = _dual_signed_fixture(tmp_path)

    with _MockGenesisAndS3Server(
        tenant="acme",
        expert="legal",
        spine="14b",
        filename=filename,
        payload_bytes=payload,
        seal_dict=seal_dict,
        cert_dict=cert,
        raw_cert_bytes=raw_cert_bytes,
        wrap_cert_unless_raw=True,
    ) as srv:
        # 1. Symlink at destination file
        out1 = tmp_path / "out_file_sym"
        dest1 = out1 / "acme" / "legal"
        dest1.mkdir(parents=True)
        victim1 = tmp_path / "victim1.txt"
        victim1.write_text("do-not-overwrite", encoding="utf-8")
        (dest1 / filename).symlink_to(victim1)
        with pytest.raises(acl.CartridgePullError, match="symlink"):
            acl.pull_cartridge(
                "acme/legal",
                genesis_url=srv.base_url,
                token="tok-symlink",
                out_dir=out1,
                expect_public_key=pub_hex,
                aither_dir=tmp_path / "aither1",
            )
        assert victim1.read_text(encoding="utf-8") == "do-not-overwrite"

        # 2. Symlink at destination expert directory
        out2 = tmp_path / "out_dir_sym"
        (out2 / "acme").mkdir(parents=True)
        victim_dir = tmp_path / "victim_dir"
        victim_dir.mkdir()
        (out2 / "acme" / "legal").symlink_to(victim_dir)
        with pytest.raises(acl.CartridgePullError, match="symlink"):
            acl.pull_cartridge(
                "acme/legal",
                genesis_url=srv.base_url,
                token="tok-symlink",
                out_dir=out2,
                expect_public_key=pub_hex,
                aither_dir=tmp_path / "aither2",
            )
        assert list(victim_dir.iterdir()) == []

