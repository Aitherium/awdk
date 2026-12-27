"""Tests for ``adk forge``, ``adk brain``, ``adk tier``, and ``awzeal lora`` / ``--os-tier``.

Covers:
  - Model Forge subcommands + 100% backward-compatible legacy ``adk forge "<task>"`` dispatch
  - Company Brain compile/status (Genesis HTTP + ``--local`` compiler fallback)
  - 4-Tier OS posture (``adk tier get|set|plan``, ``UpRizeOS -> upriseos`` normalization)
  - ``awzeal lora list|load|unload`` + ``--os-tier`` header/env propagation
  - Adversarial security invariants: strict SSRF guard (Garg peers, IPv4-mapped IPv6,
    link-local/metadata, RFC 5737, public URLs, zero internal secret leak), ``0600``
    symlink/``sealed/``/``awseal.json``-safe ``sandbox-mint --out`` with zero secret echo,
    and symlink + cross-tenant + ``awseal`` fail-closed LoRA hotload verification.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import MagicMock, patch

import pytest

from adk import awzeal_cli
from adk import cli as adk_cli
from adk import model_forge_cli as mfc

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seal_dir_ephemeral(target_dir: Path, home_dir: Path) -> Tuple[str, bool]:
    """Sign ``target_dir`` with ephemeral ``awseal`` key or real Ed25519 ``cryptography`` key."""
    awseal_bin = shutil.which("awseal")
    if awseal_bin:
        env = dict(os.environ)
        env["HOME"] = str(home_dir)
        env["AITHER_HOME"] = str(home_dir / ".aither")
        subprocess.run(
            [awseal_bin, "keygen"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        pk_proc = subprocess.run(
            [awseal_bin, "pubkey"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        pubkey = pk_proc.stdout.strip().splitlines()[-1].strip()
        subprocess.run(
            [awseal_bin, "sign", str(target_dir), "--subject", "test/lora"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return pubkey, True

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    pub_hex = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()
    files_map = {
        p.relative_to(target_dir).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(target_dir.rglob("*"), key=lambda x: x.relative_to(target_dir).as_posix())
        if p.is_file() and p.name != "awseal.json"
    }
    td = hashlib.sha256(
        json.dumps(files_map, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    payload = {
        "version": 1,
        "tree_digest": td,
        "files": files_map,
        "created": "2026-12-24T00:00:00+00:00",
        "subject": "test/lora",
        "meta": {},
    }
    canon = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    sig_hex = priv.sign(canon).hex()
    seal_doc = {**payload, "public_key": pub_hex, "signature": sig_hex}
    (target_dir / "awseal.json").write_text(
        json.dumps(seal_doc, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return pub_hex, False


# ---------------------------------------------------------------------------
# 1. Parser Wiring & Legacy `adk forge "<task>"` Backward Compatibility
# ---------------------------------------------------------------------------


def test_grouped_help_includes_forge_brain_and_tier() -> None:
    parser = adk_cli.get_parser()
    help_text = parser.format_help()
    for cmd in ("forge", "brain", "tier", "awzeal"):
        assert cmd in help_text


def test_legacy_adk_forge_task_dispatch_preserved() -> None:
    parser = adk_cli.get_parser()
    args = parser.parse_args(["forge", "Build a parser", "--agent", "demiurge", "--no-watch"])
    assert args.command == "forge"
    assert args.forge_command == "dispatch"
    assert args.task == "Build a parser"
    assert args.agent == "demiurge"
    assert args.watch is False

    # Flags before task string also rewrite cleanly to dispatch
    args2 = parser.parse_args(["forge", "--agent", "atlas", "--effort", "8", "Audit mesh"])
    assert args2.forge_command == "dispatch"
    assert args2.task == "Audit mesh"
    assert args2.agent == "atlas"
    assert args2.effort == 8


def test_model_forge_brain_tier_and_awzeal_lora_parsers() -> None:
    parser = adk_cli.get_parser()

    a1 = parser.parse_args(["forge", "xray", "Aitherium/AitherZeal-35B", "--json"])
    assert a1.forge_command == "xray"
    assert a1.repo_or_path == "Aitherium/AitherZeal-35B"

    a2 = parser.parse_args(
        ["forge", "train", "--tenant", "tnt_demo", "--role", "ops", "--os-tier", "UpRizeOS"]
    )
    assert a2.forge_command == "train"
    assert a2.os_tier == "UpRizeOS"

    a3 = parser.parse_args(["brain", "compile", "--tenant", "tnt_demo", "--local"])
    assert a3.command == "brain"
    assert a3.brain_command == "compile"
    assert a3.local is True

    a4 = parser.parse_args(["tier", "set", "UpRizeOS"])
    assert a4.command == "tier"
    assert a4.tier_command == "set"
    assert a4.tier == "UpRizeOS"

    az_p = awzeal_cli.build_standalone_parser()
    a5 = az_p.parse_args(["lora", "list", "--json"])
    assert a5.awzeal_command == "lora"
    assert a5.lora_command == "list"

    a6 = az_p.parse_args(["start", "--os-tier", "fairies", "--b2-approved", "--dry-run"])
    assert a6.os_tier == "fairies"
    assert a6.b2_approved is True

    # Also accessible under `adk awzeal lora list`
    a7 = parser.parse_args(["awzeal", "lora", "unload", "2"])
    assert a7.command == "awzeal"
    assert a7.awzeal_command == "lora"
    assert a7.lora_command == "unload"
    assert a7.lora_id == "2"


# ---------------------------------------------------------------------------
# 2. Adversarial SSRF Guard & Zero Secret Leak
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://100.64.0.6:8126",
        "http://100.64.0.7:8126",
        "http://[::ffff:6440:6]:8126",
        "http://[::ffff:100.64.0.6]:8126",
        "http://[::ffff:6440:7]:8126",
        "http://garg-jason:8126",
        "http://awnix-garg.aithernet:8126",
        "http://169.254.169.254/latest/meta-data",
        "http://[::ffff:a9fe:a9fe]/latest/meta-data",
        "http://203.0.113.1:8126",
        "http://198.51.100.5:8126",
        "http://192.0.2.10:8126",
        "http://[::ffff:203.0.113.1]:8126",
        "http://evil.example.com:8126",
        "https://evil.example.com:8126",
        "http://user:pass@127.0.0.1:8126",
        "file:///etc/passwd",
        "http://0.0.0.0:8126",
    ],
)
def test_ssrf_guard_blocks_forbidden_and_untrusted_targets(
    bad_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AITHER_INTERNAL_SECRET", "top-secret-operator-key")
    assert mfc.is_trusted_internal_url(bad_url) is False
    assert mfc.resolve_internal_headers(bad_url) == {}
    with pytest.raises((PermissionError, ValueError)):
        mfc.validate_service_url(bad_url, allow_public=False)


def test_ssrf_guard_allows_trusted_local_and_mesh_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AITHER_INTERNAL_SECRET", "mesh-secret-value")
    for good in (
        "http://127.0.0.1:8126",
        "http://localhost:8242",
        "http://192.168.1.112:8126",
        "http://100.64.0.9:8242",
        "http://[::1]:8126",
    ):
        assert mfc.validate_service_url(good, allow_public=False) == good
        hdrs = mfc.resolve_internal_headers(good)
        assert hdrs["X-Internal-Key"] == "mesh-secret-value"
        assert hdrs["X-Aither-Internal-Secret"] == "mesh-secret-value"
        assert "Authorization" not in hdrs


def test_allow_remote_https_never_attaches_internal_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AITHER_INTERNAL_SECRET", "never-leak-me")
    url = mfc.validate_service_url("https://forge.example.com", allow_public=True)
    assert url == "https://forge.example.com"
    assert mfc.resolve_internal_headers(url) == {}
    hdrs = mfc._service_headers(url, tenant_id="tnt_demo", include_internal=True)
    assert "X-Internal-Key" not in hdrs
    assert "X-Aither-Internal-Secret" not in hdrs
    assert "Authorization" not in hdrs

    # Plaintext HTTP remote is still refused even with allow_public=True
    with pytest.raises(PermissionError):
        mfc.validate_service_url("http://forge.example.com", allow_public=True)
    # Garg peer is STILL blocked even with allow_public=True
    with pytest.raises(PermissionError):
        mfc.validate_service_url("https://100.64.0.6:8126", allow_public=True)


# ---------------------------------------------------------------------------
# 3. Model Forge CLI Commands (xray, build/train, deploy, unload, list)
# ---------------------------------------------------------------------------


def test_forge_xray_build_deploy_list_unload_wire_contracts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: List[Tuple[str, str, Any, Any]] = []

    def _fake_http(method: str, url: str, *, payload=None, headers=None, timeout=30.0):
        calls.append((method, url, payload, headers))
        if url.endswith("/api/forge/xray"):
            return 200, {"ok": True, "repo_id": payload["repo_id"], "architecture": "qwen4exp"}
        if url.endswith("/api/forge/build-cartridge"):
            return 200, {"ok": True, "job_id": "job-42", "status": "completed"}
        if url.endswith("/api/forge/deploy"):
            return 200, {"ok": True, "model_id": "forge/tnt_demo/ops", "lora_adapter_id": 7}
        if "/api/forge/deployments?" in url and method == "GET":
            return 200, {"ok": True, "deployments": [{"slug": "ops", "status": "active"}]}
        if "/api/forge/jobs?" in url and method == "GET":
            return 200, {"ok": True, "jobs": [{"job_id": "job-42"}]}
        if "/api/forge/deployments/ops" in url and method == "DELETE":
            return 200, {"ok": True, "unloaded": "ops"}
        return 404, {"ok": False}

    parser = adk_cli.get_parser()
    with patch.object(mfc, "http_json_request", side_effect=_fake_http):
        rc = mfc.dispatch_forge(
            parser.parse_args(["forge", "xray", "Aitherium/AitherZeal-35B", "--json"]),
            adk_cli.cmd_forge,
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["architecture"] == "qwen4exp"

        rc = mfc.dispatch_forge(
            parser.parse_args(
                [
                    "forge", "train", "--tenant", "tnt_demo", "--role", "ops",
                    "--os-tier", "UpRizeOS", "--vision-mmproj", "--audio-proj", "--json",
                ]
            ),
            adk_cli.cmd_forge,
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["job_id"] == "job-42"
        _, _, build_payload, build_hdrs = calls[-1]
        assert build_payload["os_tier"] == "upriseos"
        assert build_payload["vision_mmproj"] is True
        assert build_payload["audio_proj"] is True
        assert build_hdrs["X-Aither-OS-Tier"] == "upriseos"
        assert build_hdrs["X-Aither-Tenant"] == "tnt_demo"

        rc = mfc.dispatch_forge(
            parser.parse_args(
                [
                    "forge", "deploy", "--slug", "ops", "--job-id", "job-42",
                    "--tenant", "tnt_demo", "--os-tier", "aitheros", "--json",
                ]
            ),
            adk_cli.cmd_forge,
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["lora_adapter_id"] == 7

        rc = mfc.dispatch_forge(
            parser.parse_args(["forge", "list", "--tenant", "tnt_demo", "--jobs", "--json"]),
            adk_cli.cmd_forge,
        )
        assert rc == 0
        listed = json.loads(capsys.readouterr().out)
        assert listed["deployments"]["deployments"][0]["slug"] == "ops"
        assert listed["jobs"]["jobs"][0]["job_id"] == "job-42"

        rc = mfc.dispatch_forge(
            parser.parse_args(["forge", "unload", "ops", "--tenant", "tnt_demo", "--json"]),
            adk_cli.cmd_forge,
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["unloaded"] == "ops"


# ---------------------------------------------------------------------------
# 4. Adversarial `sandbox-mint --out` Security Tests
# ---------------------------------------------------------------------------


def test_sandbox_mint_writes_0600_and_never_echoes_secret(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret_tok = "sbx_live_super_secret_token_998877"
    out_file = tmp_path / "sandbox-demo.json"

    def _fake_http(method: str, url: str, *, payload=None, headers=None, timeout=30.0):
        assert method == "POST"
        assert url.endswith("/api/forge/sandbox/mint")
        assert payload["tenant_id"] == "tnt_demo"
        return 200, {
            "ok": True,
            "tenant_id": "tnt_demo",
            "token_id": "tok_abc123",
            "token": secret_tok,
            "expires_at": "2027-01-01T00:00:00Z",
        }

    parser = adk_cli.get_parser()
    args = parser.parse_args(
        ["forge", "sandbox-mint", "--tenant", "tnt_demo", "--out", str(out_file), "--json"]
    )
    with patch.object(mfc, "http_json_request", side_effect=_fake_http):
        rc = mfc.dispatch_forge(args, adk_cli.cmd_forge)

    assert rc == 0
    captured = capsys.readouterr()
    assert secret_tok not in captured.out
    assert secret_tok not in captured.err
    summary = json.loads(captured.out)
    assert summary["ok"] is True
    assert summary["raw_token_redacted"] is True
    assert summary["token_id"] == "tok_abc123"

    assert out_file.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["token"] == secret_tok

    # Second mint to same path without --force must fail closed
    with patch.object(mfc, "http_json_request", side_effect=_fake_http):
        rc2 = mfc.dispatch_forge(args, adk_cli.cmd_forge)
    assert rc2 == 1
    assert secret_tok not in capsys.readouterr().out


def test_sandbox_mint_refuses_symlinks_sealed_awseal_and_prod_tenants(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = adk_cli.get_parser()
    http_mock = MagicMock(side_effect=AssertionError("HTTP must not be called!"))

    # 1. Leaf symlink
    real_target = tmp_path / "real.json"
    real_target.write_text("{}", encoding="utf-8")
    sym_file = tmp_path / "link.json"
    sym_file.symlink_to(real_target)

    # 2. Parent directory symlink
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_dir"
    sym_dir.symlink_to(real_dir)

    # 3. sealed/ directory (case-insensitive)
    sealed_path = tmp_path / "Sealed" / "tok.json"

    # 4. Ancestor containing awseal.json
    signed_root = tmp_path / "cartridge"
    signed_root.mkdir()
    (signed_root / "awseal.json").write_text("{}", encoding="utf-8")
    under_signed = signed_root / "nested" / "tok.json"

    with patch.object(mfc, "http_json_request", http_mock):
        for bad_out in (sym_file, sym_dir / "tok.json", sealed_path, under_signed):
            args = parser.parse_args(
                ["forge", "sandbox-mint", "--tenant", "tnt_demo", "--out", str(bad_out), "--json"]
            )
            assert mfc.dispatch_forge(args, adk_cli.cmd_forge) == 1
            capsys.readouterr()

        with patch.dict(os.environ, {"AITHER_PROTECTED_PROD_TENANTS": "tnt_prod_custom"}):
            for prod_tid in ("tnt_aitherium", "tnt_prod_custom"):
                args = parser.parse_args(
                    [
                        "forge", "sandbox-mint", "--tenant", prod_tid,
                        "--out", str(tmp_path / f"{prod_tid}.json"), "--json",
                    ]
                )
                assert mfc.dispatch_forge(args, adk_cli.cmd_forge) == 1
                capsys.readouterr()

    assert http_mock.call_count == 0


# ---------------------------------------------------------------------------
# 5. LoRA Hotload (`adk forge hotload` & `awzeal lora`) + awseal + Isolation
# ---------------------------------------------------------------------------


def test_lora_hotload_awseal_verified_and_tamper_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle = tmp_path / "tenants" / "tnt_demo" / "sealed"
    bundle.mkdir(parents=True)
    lora_file = bundle / "demo.lora.gguf"
    lora_file.write_bytes(b"GGUF\x03\x00\x00\x00mock-lora-payload")

    pubkey, _used_cli = _seal_dir_ephemeral(bundle, tmp_path / "home")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def _fake_http(method: str, url: str, *, payload=None, headers=None, timeout=30.0):
        if method == "GET" and url.endswith("/lora-adapters"):
            return 200, [{"id": 3, "path": str(lora_file), "rank": 16, "scale": 1.0}]
        if method == "POST" and url.endswith("/v1/loras/load"):
            return 200, {"id": 3, "name": payload["name"], "status": "loaded"}
        if method == "DELETE" and url.endswith("/v1/loras/3"):
            return 200, {"ok": True, "unloaded": 3}
        return 404, {"error": "not found"}

    with patch.object(mfc, "http_json_request", side_effect=_fake_http):
        # Happy path via `awzeal lora load`
        az_p = awzeal_cli.build_standalone_parser()
        rc = awzeal_cli.run(
            az_p.parse_args(
                [
                    "lora", "load", str(lora_file), "--tenant", "tnt_demo",
                    "--awseal-pubkey", pubkey, "--json",
                ]
            )
        )
        assert rc == 0
        loaded = json.loads(capsys.readouterr().out)
        assert loaded["id"] == 3
        assert loaded["awseal"]["verified"] is True

        # `awzeal lora list`
        rc_list = awzeal_cli.run(az_p.parse_args(["lora", "list", "--json"]))
        assert rc_list == 0
        assert json.loads(capsys.readouterr().out)["count"] == 1

        # `awzeal lora unload 3`
        rc_un = awzeal_cli.run(az_p.parse_args(["lora", "unload", "3", "--json"]))
        assert rc_un == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True

    # Tamper with file after signing -> MUST fail closed before HTTP!
    lora_file.write_bytes(b"GGUF\x03\x00\x00\x00TAMPERED-LORA")
    http_mock = MagicMock(side_effect=AssertionError("HTTP must not be called!"))
    with patch.object(mfc, "http_json_request", http_mock):
        rc_bad = awzeal_cli.run(
            az_p.parse_args(["lora", "load", str(lora_file), "--tenant", "tnt_demo", "--json"])
        )
    assert rc_bad == 1
    assert http_mock.call_count == 0
    capsys.readouterr()


def test_lora_hotload_blocks_symlinks_foreign_tenant_and_ssrf(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    http_mock = MagicMock(side_effect=AssertionError("HTTP must not be called!"))

    # 1. Symlink to non-GGUF file
    txt_target = tmp_path / "secret.txt"
    txt_target.write_text("not a gguf", encoding="utf-8")
    fake_gguf = tmp_path / "evil.lora.gguf"
    fake_gguf.symlink_to(txt_target)

    # 2. Symlink to another tenant's GGUF
    other_dir = tmp_path / "tenants" / "tnt_victim"
    other_dir.mkdir(parents=True)
    other_lora = other_dir / "victim.lora.gguf"
    other_lora.write_bytes(b"GGUF\x03\x00\x00\x00victim")
    cross_link = tmp_path / "innocent.lora.gguf"
    cross_link.symlink_to(other_lora)

    # 3. Missing awseal.json
    unsealed = tmp_path / "unsealed.lora.gguf"
    unsealed.write_bytes(b"GGUF\x03\x00\x00\x00unsealed")

    parser = adk_cli.get_parser()
    with patch.object(mfc, "http_json_request", http_mock):
        # Non-GGUF symlink blocked
        assert mfc.dispatch_forge(
            parser.parse_args(["forge", "hotload", str(fake_gguf), "--no-verify-awseal", "--json"]),
            adk_cli.cmd_forge,
        ) == 1
        capsys.readouterr()

        # Cross-tenant symlink blocked
        assert mfc.dispatch_forge(
            parser.parse_args(
                [
                    "forge", "hotload", str(cross_link), "--tenant", "tnt_attacker",
                    "--no-verify-awseal", "--json",
                ]
            ),
            adk_cli.cmd_forge,
        ) == 1
        out_cross = capsys.readouterr().out
        assert "CROSS_TENANT_LORA_FORBIDDEN" in out_cross

        # Missing awseal.json blocked by default
        assert mfc.dispatch_forge(
            parser.parse_args(["forge", "hotload", str(unsealed), "--json"]),
            adk_cli.cmd_forge,
        ) == 1
        capsys.readouterr()

        # SSRF blocked on hotload and hotload-unload
        assert mfc.dispatch_forge(
            parser.parse_args(
                [
                    "forge", "hotload", str(unsealed), "--no-verify-awseal",
                    "--awzeal-url", "http://[::ffff:6440:6]:8126", "--json",
                ]
            ),
            adk_cli.cmd_forge,
        ) == 1
        capsys.readouterr()

        assert mfc.dispatch_forge(
            parser.parse_args(
                [
                    "forge", "hotload-unload", "1",
                    "--awzeal-url", "http://203.0.113.1:8126", "--json",
                ]
            ),
            adk_cli.cmd_forge,
        ) == 1
        capsys.readouterr()

    assert http_mock.call_count == 0


def test_lora_awseal_fallback_without_cli_verifies_ed25519_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When ``shutil.which('awseal')`` is None, verification must STILL be cryptographic."""
    bundle = tmp_path / "sealed_fallback"
    bundle.mkdir()
    lora_file = bundle / "adapter.lora.gguf"
    lora_file.write_bytes(b"GGUF\x03\x00\x00\x00valid-signed-lora")
    pubkey, _used_cli = _seal_dir_ephemeral(bundle, tmp_path / "home")
    monkeypatch.setattr(mfc.shutil, "which", lambda _name: None)

    # 1. Valid seal succeeds via Tier 2 (`awseal_py`) when CLI is absent (if awseal pkg installed)
    ok_no_cli = mfc.validate_lora_path_and_seal(
        str(lora_file), verify_awseal=True, awseal_pubkey=pubkey
    )
    assert ok_no_cli["awseal"]["verified"] is True
    assert ok_no_cli["awseal"]["verifier"] in ("awseal_py", "cryptography_ed25519")

    # 2. Valid seal succeeds via Tier 3 (`cryptography_ed25519`) when both CLI & awseal pkg absent
    with patch.dict(sys.modules, {"awseal": None}):
        ok_crypto = mfc.validate_lora_path_and_seal(
            str(lora_file), verify_awseal=True, awseal_pubkey=pubkey
        )
        assert ok_crypto["awseal"]["verified"] is True
        assert ok_crypto["awseal"]["verifier"] == "cryptography_ed25519"

        # Wrong expected pubkey fails closed
        with pytest.raises(PermissionError):
            mfc.validate_lora_path_and_seal(
                str(lora_file), verify_awseal=True, awseal_pubkey="f" * 64
            )

        # Tampered GGUF bytes fail closed (SHA-256 + tree_digest mismatch)
        lora_file.write_bytes(b"GGUF\x03\x00\x00\x00TAMPERED_GARBAGE_BYTES")
        with pytest.raises(PermissionError):
            mfc.validate_lora_path_and_seal(
                str(lora_file), verify_awseal=True, awseal_pubkey=pubkey
            )

    # 3. Verbatim forgery repro: dummy `{"signature": "deadbeef"}` + omitted public_key
    forged_dir = tmp_path / "forged_bundle"
    forged_dir.mkdir()
    forged_gguf = forged_dir / "evil.lora.gguf"
    forged_gguf.write_bytes(b"TAMPERED_GARBAGE_BYTES")
    (forged_dir / "awseal.json").write_text(
        json.dumps({"signature": "deadbeef"}), encoding="utf-8"
    )
    for blocked_mods in ({}, {"awseal": None}):
        with patch.dict(sys.modules, blocked_mods):
            with pytest.raises(PermissionError):
                mfc.validate_lora_path_and_seal(
                    str(forged_gguf), verify_awseal=True, awseal_pubkey=pubkey
                )

    # 4. Neither CLI, nor awseal pkg, nor cryptography -> strict fail-closed
    with patch.dict(
        sys.modules,
        {
            "awseal": None,
            "cryptography": None,
            "cryptography.hazmat": None,
            "cryptography.hazmat.primitives": None,
            "cryptography.hazmat.primitives.asymmetric": None,
            "cryptography.hazmat.primitives.asymmetric.ed25519": None,
        },
    ):
        with pytest.raises(PermissionError):
            mfc.validate_lora_path_and_seal(
                str(forged_gguf), verify_awseal=True, awseal_pubkey=pubkey
            )


# ---------------------------------------------------------------------------
# 6. `adk brain compile` & `adk brain status`
# ---------------------------------------------------------------------------


def test_brain_compile_genesis_and_local_fallback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = adk_cli.get_parser()

    def _fake_http(method: str, url: str, *, payload=None, headers=None, timeout=30.0):
        if method == "POST" and "/company-brain/bases/tnt_demo/compile-cartridge" in url:
            assert payload["tenant_id"] == "tnt_demo"
            assert headers["X-Aither-Tenant"] == "tnt_demo"
            return 200, {"ok": True, "bundle_id": "bnd_001", "total_rows": 128}
        if method == "GET" and "/company-brain/bases/tnt_demo/bundles" in url:
            return 200, {"ok": True, "bundles": [{"bundle_id": "bnd_001", "status": "ready"}]}
        return 404, {"ok": False}

    with patch.object(mfc, "http_json_request", side_effect=_fake_http):
        rc = mfc.dispatch_brain(
            parser.parse_args(["brain", "compile", "--tenant", "tnt_demo", "--json"])
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["bundle_id"] == "bnd_001"

        rc_st = mfc.dispatch_brain(
            parser.parse_args(["brain", "status", "--tenant", "tnt_demo", "--json"])
        )
        assert rc_st == 0
        assert json.loads(capsys.readouterr().out)["bundles"][0]["bundle_id"] == "bnd_001"

    # --local path uses local compiler without HTTP
    with patch.object(
        mfc,
        "_compile_company_brain_local",
        return_value={"ok": True, "bundle_path": str(tmp_path / "bundle.json"), "total_rows": 64},
    ):
        rc_loc = mfc.dispatch_brain(
            parser.parse_args(["brain", "compile", "--tenant", "tnt_demo", "--local", "--json"])
        )
        assert rc_loc == 0
        assert json.loads(capsys.readouterr().out)["total_rows"] == 64


# ---------------------------------------------------------------------------
# 7. `adk tier get|set|plan` & `awzeal --os-tier` Propagation
# ---------------------------------------------------------------------------


def test_tier_set_get_plan_and_invalid_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AITHER_OS_TIER", raising=False)
    tier_file = tmp_path / "os-tier.json"
    parser = adk_cli.get_parser()

    # UpRizeOS normalizes to upriseos
    rc_set = mfc.dispatch_tier(
        parser.parse_args(
            ["tier", "set", "UpRizeOS", "--file", str(tier_file), "--no-sync-awsettings", "--json"]
        )
    )
    assert rc_set == 0
    set_doc = json.loads(capsys.readouterr().out)
    assert set_doc["tier"] == "upriseos"
    if os.name != "nt":
        assert stat.S_IMODE(tier_file.stat().st_mode) == 0o600

    # `adk tier get --offline` reads persisted upriseos
    rc_get = mfc.dispatch_tier(
        parser.parse_args(["tier", "get", "--file", str(tier_file), "--offline", "--json"])
    )
    assert rc_get == 0
    assert json.loads(capsys.readouterr().out)["tier"] == "upriseos"

    # Invalid tier rejected fail-closed with exit code 2
    rc_bad = mfc.dispatch_tier(
        parser.parse_args(["tier", "set", "bogus_os", "--file", str(tier_file), "--json"])
    )
    assert rc_bad == 2
    capsys.readouterr()

    # `adk tier plan` offline & with mocked live :8242 route
    rc_plan = mfc.dispatch_tier(
        parser.parse_args(["tier", "plan", "--file", str(tier_file), "--offline", "--json"])
    )
    assert rc_plan == 0
    plan_doc = json.loads(capsys.readouterr().out)
    assert plan_doc["active_tier"] == "upriseos"
    assert plan_doc["ladder"] == ["homeos", "aitheros", "upriseos", "fairies"]


def test_awzeal_os_tier_launch_start_and_frontdoor_header_forwarding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. prepare_agent_launch exports AITHER_OS_TIER and AITHER_B2_APPROVED
    plan = awzeal_cli.prepare_agent_launch(
        "claude",
        endpoint_url="http://127.0.0.1:8000",
        model="aitherzeal-35b",
        home=tmp_path,
        dry_run=True,
        os_tier="UpRizeOS",
        b2_approved=True,
    )
    assert plan["os_tier"] == "upriseos"
    assert plan["env_updates"]["AITHER_OS_TIER"] == "upriseos"
    assert plan["env_updates"]["AITHER_B2_APPROVED"] == "1"

    # 2. Invalid --os-tier fails closed on `awzeal start` and `awzeal launch`
    az_p = awzeal_cli.build_standalone_parser()
    assert awzeal_cli.run(
        az_p.parse_args(["start", "--os-tier", "not-a-tier", "--dry-run", "--json"])
    ) == 2
    capsys.readouterr()

    # 3. Untrusted --upstream fails closed on `awzeal start` (SSRF guard)
    assert awzeal_cli.run(
        az_p.parse_args(
            ["start", "--upstream", "http://100.64.0.6:8126", "--dry-run", "--json"]
        )
    ) == 2
    capsys.readouterr()

    # 4. FrontdoorRuntime forwards X-Aither-OS-Tier & X-Aither-B2-Approved to real upstream
    seen_headers: Dict[str, str] = {}

    class _UpstreamHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"status": "ok"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            for k, v in self.headers.items():
                seen_headers[k.lower()] = v
            n = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(n)
            resp = json.dumps(
                {
                    "id": "chatcmpl-1",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"completion_tokens": 1},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        rt = awzeal_cli.FrontdoorRuntime(
            upstream_url=f"http://127.0.0.1:{port}",
            model="aitherzeal-35b",
            tier=awzeal_cli.detect_hardware_tier(),
            max_context=32768,
            os_tier="fairies",
            b2_approved=True,
        )
        hp = rt.health_payload()
        assert hp["os_tier"] == "fairies"
        assert hp["b2_approved"] is True

        status, _, _ = rt.call_upstream(
            "POST", "/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]}
        )
        assert status == 200
        assert seen_headers.get("x-aither-os-tier") == "fairies"
        assert seen_headers.get("x-aither-b2-approved") == "true"
    finally:
        srv.shutdown()
        srv.server_close()
