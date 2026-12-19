"""Tests for hybrid Ed25519+ML-DSA-65 licensing (Ask 4) and awdk 4.1.1 setup/doctor fixes (Ask 6)."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
from pathlib import Path

import pytest


def test_hybrid_ed25519_mldsa65_license_roundtrip_and_fail_closed(tmp_path: Path, monkeypatch):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl not installed")

    # Verify this OpenSSL build supports FIPS 204 ML-DSA-65
    priv_pq = tmp_path / "pq_priv.pem"
    pub_pq = tmp_path / "pq_pub.pem"
    gen = subprocess.run(
        [openssl, "genpkey", "-algorithm", "ML-DSA-65", "-out", str(priv_pq)],
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    if gen.returncode != 0:
        pytest.skip("OpenSSL build lacks ML-DSA-65 support")
    subprocess.run(
        [openssl, "pkey", "-in", str(priv_pq), "-pubout", "-out", str(pub_pq)],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    ed_priv = Ed25519PrivateKey.generate()
    ed_pub_hex = ed_priv.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    ).hex()

    monkeypatch.setenv("AITHER_LICENSE_PUBLIC_KEY", ed_pub_hex)
    monkeypatch.setenv("AITHER_LICENSE_MLDSA_PUBLIC_KEY", str(pub_pq))

    from adk import licensing

    payload_bytes = json.dumps({"tier": "pro", "tenant_id": "wesyn-test"}).encode("utf-8")
    payload_b64 = base64.b64encode(payload_bytes).decode("ascii")
    ed_sig_hex = ed_priv.sign(payload_bytes).hex()

    msg_bin = tmp_path / "msg.bin"
    sig_bin = tmp_path / "sig.bin"
    msg_bin.write_bytes(payload_bytes)
    subprocess.run(
        [openssl, "pkeyutl", "-sign", "-inkey", str(priv_pq), "-rawin", "-in", str(msg_bin), "-out", str(sig_bin)],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    pq_sig_hex = sig_bin.read_bytes().hex()

    # 1. Legacy Ed25519-only envelope stays backward compatible
    legacy_lic = licensing._license_from_envelope(
        {"payload": payload_b64, "signature": ed_sig_hex},
        source="test",
    )
    assert legacy_lic is not None
    assert legacy_lic.alg == "ed25519"
    assert legacy_lic.pq_verified is False

    # 2. Hybrid Ed25519 + ML-DSA-65 envelope verifies both signatures
    hybrid_lic = licensing._license_from_envelope(
        {
            "payload": payload_b64,
            "signature": ed_sig_hex,
            "signature_mldsa": pq_sig_hex,
            "alg": "ed25519+mldsa65",
        },
        source="test",
    )
    assert hybrid_lic is not None
    assert hybrid_lic.alg == "ed25519+mldsa65"
    assert hybrid_lic.pq_verified is True

    # 3. Tampered ML-DSA-65 signature fails closed
    bad_pq_hex = ("00" if pq_sig_hex[:2] != "00" else "ff") + pq_sig_hex[2:]
    assert licensing._license_from_envelope(
        {
            "payload": payload_b64,
            "signature": ed_sig_hex,
            "signature_mldsa": bad_pq_hex,
            "alg": "ed25519+mldsa65",
        },
        source="test",
    ) is None

    # 4. Hybrid alg without signature_mldsa fails closed
    assert licensing._license_from_envelope(
        {"payload": payload_b64, "signature": ed_sig_hex, "alg": "ed25519+mldsa65"},
        source="test",
    ) is None


def test_doctor_counts_warnings_separately_and_avoids_8080(monkeypatch):
    from adk import doctor, ports

    monkeypatch.delenv("AITHER_LLAMACPP_URL", raising=False)
    assert ports.llamacpp_url() == "http://127.0.0.1:8200"
    assert 8211 not in ports.ADK_RESERVED_PORTS
    assert 3290 not in ports.ADK_RESERVED_PORTS
    assert ports.ADK_PORT_SCAN_RANGE == (8080, 8099)

    results = [
        {"name": "Python", "passed": True, "warned": False, "severity": 0, "summary": "ok", "output": "[OK] ok\n", "remedy": ""},
        {"name": "llama.cpp", "passed": True, "warned": True, "severity": 1, "summary": "optional", "output": "[!!] optional\n", "remedy": ""},
    ]
    lines = doctor.render_doctor(results, "4.1.1")
    joined = "\n".join(lines)
    assert "1/2 checks passed (1 warned, 0 failed)" in joined
    assert "2/2 checks passed" not in joined


def test_legacy_ollama_emits_stderr_notice(capsys):
    from adk import legacy_backend

    legacy_backend._warned = False
    assert legacy_backend.migrate_backend_name("ollama", where="test") == "llamacpp"
    err = capsys.readouterr().err
    assert "retired local model server" in err
    assert ":11434" in err
