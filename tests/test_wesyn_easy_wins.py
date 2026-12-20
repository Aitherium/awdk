"""Regression tests for adk 4.1.1 setup/doctor fixes (Ask 6) and hybrid PQ licensing (Ask 4.3)."""
from __future__ import annotations

import base64
import json
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_v18_mirror_sha256_pin_matches_release():
    from adk.models.mirror import CATALOG

    entry = CATALOG["aither-orchestrator-v18-Q8_0.gguf"]
    assert entry.approx_size_bytes == 8_709_518_176
    assert entry.sha256 == "1005a1ef64e1cc623827746d159619043ba65331e3e6350fc0d2be2a25dc09dc"


def test_no_register_implies_loopback_bind_host(monkeypatch):
    from adk.cli import _resolve_up_bind_host

    monkeypatch.delenv("AITHER_HOST", raising=False)
    # --no-register / --offline defaults to 127.0.0.1
    assert _resolve_up_bind_host(SimpleNamespace(), reach="tunnel", will_register=False) == "127.0.0.1"
    # explicit --host still wins
    assert _resolve_up_bind_host(SimpleNamespace(host="0.0.0.0"), reach="tunnel", will_register=False) == "0.0.0.0"
    # mesh mode binds 0.0.0.0
    assert _resolve_up_bind_host(SimpleNamespace(), reach="mesh", will_register=False) == "0.0.0.0"
    # registered tunnel defaults to 0.0.0.0
    assert _resolve_up_bind_host(SimpleNamespace(), reach="tunnel", will_register=True) == "0.0.0.0"


def test_doctor_counts_warnings_separately_from_passes():
    from adk.doctor import render_doctor

    results = [
        {"name": "Python", "passed": True, "severity": 0, "state": "ok", "summary": "Python 3.11", "output": "[OK] Python\n", "remedy": ""},
        {"name": "DGX/Remote", "passed": True, "severity": 1, "state": "warn", "summary": "DGX/Remote: none", "output": "[!!] DGX\n", "remedy": ""},
        {"name": "Docker", "passed": False, "severity": 2, "state": "fail", "summary": "Docker: down", "output": "[--] Docker\n", "remedy": "start Docker"},
    ]
    lines = render_doctor(results, "4.1.1")
    headline = "\n".join(lines)
    assert "1/3 checks passed (1 warned, 1 failed)" in headline


def test_doctor_llamacpp_skips_adk_agent_on_8080(monkeypatch, capsys):
    from adk import doctor

    monkeypatch.delenv("AITHER_LLAMACPP_URL", raising=False)
    probed: list[str] = []

    import urllib.request

    def _boom(req, *_a, **_kw):
        probed.append(getattr(req, "full_url", str(req)))
        raise OSError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", _boom)

    ok, models = doctor.check_llamacpp()
    out = capsys.readouterr().out
    assert ok is False
    assert models == []
    assert probed == ["http://127.0.0.1:8200/v1/models"]
    assert ":8080" not in out


def test_setup_plan_lists_sizes_and_licences():
    from adk.setup_cli import describe_model_license, format_setup_plan

    assert "Apache-2.0" in describe_model_license("AitherZeal-35B-v3")
    assert "Research" in describe_model_license("nvidia/Nemotron-Orchestrator-8B")
    workers = [
        SimpleNamespace(name="orchestrator", port=8201, model="nvidia/Nemotron-Orchestrator-8B", download_gb=5.0),
    ]
    lines = format_setup_plan(
        tier_name="Lite",
        workers=workers,
        compose_path=Path("/tmp/docker-compose.yml"),
        stack="core",
    )
    text = "\n".join(lines)
    assert "Setup Plan (Lite)" in text
    assert "5.0 GB" in text
    assert "Licence:" in text
    assert "Deploy AitherOS stack: core" in text


def test_ports_exports_documented_scan_ladder():
    from adk.ports import ADK_SAFE_EXTERNAL_PORT_RANGE, ADK_SCAN_PORTS

    assert 8080 in ADK_SCAN_PORTS
    assert 8362 in ADK_SCAN_PORTS
    assert 47931 in ADK_SCAN_PORTS
    assert ADK_SAFE_EXTERNAL_PORT_RANGE == (3000, 7999)
    # Wesyn's 3200-3209 & 3290 stay outside AWDK's scan ladder
    for p in (*range(3200, 3210), 3290):
        assert p not in ADK_SCAN_PORTS


def test_hybrid_ed25519_mldsa65_license_roundtrip_and_fail_closed(tmp_path: Path, monkeypatch):
    if not shutil.which("openssl"):
        pytest.skip("openssl not installed")
    probe = subprocess.run(["openssl", "list", "-signature-algorithms"], capture_output=True, text=True)
    if "ML-DSA-65" not in (probe.stdout or ""):
        pytest.skip("OpenSSL < 3.5 (no ML-DSA-65 support)")

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from adk import licensing

    # Generate real Ed25519 keypair
    ed_sk = Ed25519PrivateKey.generate()
    ed_pk_hex = ed_sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()

    # Generate real OpenSSL 3.5 ML-DSA-65 keypair
    sk_pem = tmp_path / "mldsa_sk.pem"
    pk_pem = tmp_path / "mldsa_pk.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "ML-DSA-65", "-out", str(sk_pem)], check=True)
    subprocess.run(["openssl", "pkey", "-in", str(sk_pem), "-pubout", "-out", str(pk_pem)], check=True)
    mldsa_pk_text = pk_pem.read_text(encoding="utf-8")

    payload = json.dumps({
        "tier": "sovereign",
        "tenant_id": "tnt_wesyn_test",
        "packs": ["aionyn-guard"],
        "issued_at": time.time() - 60,
        "expires_at": time.time() + 86400,
    }).encode("utf-8")
    payload_b64 = base64.b64encode(payload).decode("ascii")
    ed_sig_hex = ed_sk.sign(payload).hex()

    msg_file = tmp_path / "msg.bin"
    sig_file = tmp_path / "sig.bin"
    msg_file.write_bytes(payload)
    subprocess.run(
        ["openssl", "pkeyutl", "-sign", "-inkey", str(sk_pem), "-rawin", "-in", str(msg_file), "-out", str(sig_file)],
        check=True,
    )
    mldsa_sig_hex = sig_file.read_bytes().hex()

    monkeypatch.setenv("AITHER_LICENSE_PUBLIC_KEY", ed_pk_hex)
    monkeypatch.setenv("AITHER_LICENSE_MLDSA_PUBLIC_KEY", mldsa_pk_text)
    monkeypatch.setenv("AITHER_LICENSES_DIR", str(tmp_path / "licenses"))

    # 1. Classic Ed25519-only still verifies
    classic_env = {"payload": payload_b64, "signature": ed_sig_hex}
    lic_classic = licensing._license_from_envelope(classic_env, source="test")
    assert lic_classic is not None and lic_classic.tier == licensing.Tier.SOVEREIGN

    # 2. Hybrid ed25519+mldsa65 verifies end-to-end AND preserves fields on parse/install
    hybrid_env = {
        "payload": payload_b64,
        "signature": ed_sig_hex,
        "signature_mldsa": mldsa_sig_hex,
        "alg": "ed25519+mldsa65",
    }
    parsed = licensing.parse_license_text(json.dumps(hybrid_env))
    assert parsed["alg"] == "ed25519+mldsa65"
    assert parsed["signature_mldsa"] == mldsa_sig_hex

    lic_hybrid, saved_path = licensing.install_offline_license(parsed)
    assert lic_hybrid.tier == licensing.Tier.SOVEREIGN
    saved_json = json.loads(saved_path.read_text(encoding="utf-8"))
    assert saved_json["alg"] == "ed25519+mldsa65"
    assert saved_json["signature_mldsa"] == mldsa_sig_hex

    # 3. Fail-closed if ML-DSA signature is tampered (even when Ed25519 is valid!)
    bad_mldsa = {**hybrid_env, "signature_mldsa": ("00" if not mldsa_sig_hex.startswith("00") else "ff") + mldsa_sig_hex[2:]}
    assert licensing._license_from_envelope(bad_mldsa, source="test") is None

    # 4. Fail-closed if Ed25519 signature is tampered (even when ML-DSA is valid!)
    bad_ed = {**hybrid_env, "signature": ("00" if not ed_sig_hex.startswith("00") else "ff") + ed_sig_hex[2:]}
    assert licensing._license_from_envelope(bad_ed, source="test") is None

    # 5. Fail-closed if no ML-DSA root is configured for a hybrid envelope
    monkeypatch.delenv("AITHER_LICENSE_MLDSA_PUBLIC_KEY", raising=False)
    assert licensing._license_from_envelope(hybrid_env, source="test") is None
