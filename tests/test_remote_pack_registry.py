"""Tests for the signed remote Pack Registry (adk.remote_pack_registry + adk pack CLI)."""

from __future__ import annotations

import functools
import hashlib
import http.server
import io
import json
import os
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from adk import addons, cli
from adk.remote_pack_registry import (
    AITHERIUM_AWSEAL_PUBLIC_KEY,
    RegistryError,
    build_registry,
    fetch_registry,
    install_remote_pack,
    is_remote_slug,
    parse_slug,
    publish_pack_to_registry,
    search_registry,
    verify_extracted_pack,
    verify_pack_archive,
    verify_registry_document,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
AWPACK_SHELF = REPO_ROOT / "awpack" / "packs"
VEIL_REGISTRY = REPO_ROOT / "AitherOS" / "apps" / "AitherVeil" / "public" / "api" / "packs" / "registry.json"


def _make_ed25519_keypair(tmp_path: Path, name: str = "signing.key") -> tuple[Path, str]:
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    key_path = tmp_path / name
    key_path.write_bytes(pem)
    pub_hex = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()
    return key_path, pub_hex


def _make_sample_pack(parent: Path, pack_id: str = "smb-invoicing", version: str = "0.1.0") -> Path:
    d = parent / pack_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "pack.yaml").write_text(
        f"id: {pack_id}\n"
        f"version: {version}\n"
        f"summary: Local-first {pack_id} test pack\n"
        f"runtime: awdk>=3.8.0\n"
        f"status: preview\n"
        f"licence: Apache-2.0\n"
        f"tools:\n"
        f"  - {pack_id.replace('-', '_')}_tool\n",
        encoding="utf-8",
    )
    (d / ".toolpack.yaml").write_text(
        f"id: {pack_id}\n"
        f"name: {pack_id}\n"
        f"version: {version}\n"
        f"description: Local-first {pack_id} test pack\n"
        f"category: tool_packs\n"
        f"tier: free\n"
        f"author: Aitherium\n"
        f"tags: [smb, {pack_id}, field-kit]\n"
        f"tool_modules: []\n"
        f"entitlements: []\n",
        encoding="utf-8",
    )
    (d / "__init__.py").write_text(
        "def register(registry) -> int:\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (d / "README.md").write_text(f"# {pack_id}\n", encoding="utf-8")
    return d


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        pass


def _serve_dir(directory: Path):
    handler = functools.partial(_QuietHandler, directory=str(directory))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def test_slug_parsing_distinguishes_remote_from_local():
    assert is_remote_slug("aitherium/smb-invoicing")
    assert is_remote_slug("aitherium/smb-invoicing@0.1.0")
    assert parse_slug("aitherium/smb-invoicing@0.1.0") == ("aitherium", "smb-invoicing", "0.1.0")
    assert not is_remote_slug("./awpack/packs/smb-invoicing")
    assert not is_remote_slug("/tmp/smb-invoicing.tar.gz")
    assert not is_remote_slug("smb-invoicing")
    assert not is_remote_slug("awpack:smb-invoicing")
    assert not is_remote_slug("https://developer.aitherium.com/pack.tar.gz")


def test_build_verify_and_install_from_tmp_without_checkout(tmp_path, monkeypatch):
    key_path, pub_hex = _make_ed25519_keypair(tmp_path)
    shelf = tmp_path / "shelf"
    _make_sample_pack(shelf, "smb-invoicing", "0.1.0")
    _make_sample_pack(shelf, "smb-ops-desk", "0.2.0")

    reg_dir = tmp_path / "www"
    server, base = _serve_dir(reg_dir)
    try:
        doc = build_registry(
            shelf,
            reg_dir,
            org="aitherium",
            base_url=f"{base}/bundles",
            key_path=key_path,
        )
        assert len(doc["packs"]) == 2
        verdict = verify_registry_document(doc, public_key_hex=pub_hex)
        assert verdict["ok"] is True
        assert verdict["pack_count"] == 2

        reg_url = f"{base}/registry.json"
        hits = search_registry("invoicing", url=reg_url, public_key_hex=pub_hex)
        assert [h["slug"] for h in hits] == ["aitherium/smb-invoicing"]

        # Run from an isolated empty working directory with zero git checkout
        isolated_cwd = tmp_path / "isolated_tmp_work"
        isolated_cwd.mkdir()
        fake_home = tmp_path / "fake_home"
        fake_home.mkdir()
        lock_file = fake_home / ".aither" / "addons.lock.json"

        monkeypatch.chdir(isolated_cwd)
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("AITHER_ADDON_LOCK", str(lock_file))
        monkeypatch.setenv("AITHER_PACK_REGISTRY_URL", reg_url)
        monkeypatch.setenv("AITHER_PACK_REGISTRY_PUBLIC_KEY", pub_hex)

        res = addons.install("aitherium/smb-invoicing")
        assert res.ok, res.detail
        assert res.id == "smb-invoicing"
        installed_dir = fake_home / ".aitheros" / "packs" / "smb-invoicing"
        assert (installed_dir / "pack.yaml").is_file()
        assert (installed_dir / ".toolpack.yaml").is_file()
        assert (installed_dir / "awseal.json").is_file()

        # Verify extracted directory directly with both our verifier and awseal itself
        v = verify_extracted_pack(installed_dir, public_key_hex=pub_hex)
        assert v["ok"] is True
        awseal = pytest.importorskip("awseal")
        seal_res = awseal.verify(installed_dir, expect_key=pub_hex)
        assert seal_res["ok"] is True
        assert seal_res["signature_ok"] is True
        assert seal_res["content_ok"] is True
        assert seal_res["key_trusted"] is True

        # Lockfile records verified signature
        lock_data = json.loads(lock_file.read_text(encoding="utf-8"))
        row = lock_data["installs"]["library:smb-invoicing"]
        assert row["signature"] == "verified"
        assert row["trust"] == "official"
        assert row["extra"]["slug"] == "aitherium/smb-invoicing"

        # CLI `adk pack search` finds remote packs from isolated cwd
        search_hits, _ = addons.search("ops-desk")
        assert any(a.id == "aitherium/smb-ops-desk" for a in search_hits)
    finally:
        server.shutdown()
        server.server_close()


def test_fail_closed_on_tampered_registry_digest_or_bad_signature(tmp_path):
    key_path, pub_hex = _make_ed25519_keypair(tmp_path, "trusted.key")
    attacker_key, _attacker_pub = _make_ed25519_keypair(tmp_path, "attacker.key")

    shelf = tmp_path / "shelf"
    _make_sample_pack(shelf, "smb-invoicing", "0.1.0")
    reg_dir = tmp_path / "www"
    server, base = _serve_dir(reg_dir)
    try:
        doc = build_registry(shelf, reg_dir, org="aitherium", base_url=f"{base}/bundles", key_path=key_path)

        # 1. Missing awseal envelope
        unsigned = {k: v for k, v in doc.items() if k != "awseal"}
        with pytest.raises(RegistryError) as ei:
            verify_registry_document(unsigned, public_key_hex=pub_hex)
        assert ei.value.code == "missing_signature"

        # 2. Tampered pack entry in registry.json
        tampered = json.loads(json.dumps(doc))
        tampered["packs"][0]["download_url"] = "https://evil.example/pwn.tar.gz"
        with pytest.raises(RegistryError) as ei:
            verify_registry_document(tampered, public_key_hex=pub_hex)
        assert ei.value.code == "digest_mismatch"

        # 3. Valid signature by untrusted attacker key
        forged_dir = tmp_path / "forged"
        forged_doc = build_registry(
            shelf, forged_dir, org="aitherium", base_url=f"{base}/bundles", key_path=attacker_key
        )
        with pytest.raises(RegistryError) as ei:
            verify_registry_document(forged_doc, public_key_hex=pub_hex)
        assert ei.value.code == "untrusted_key"

        # 4. Tampered archive bytes (SHA-256 mismatch) during install -> nothing installed
        bundle_path = reg_dir / "bundles" / "smb-invoicing-0.1.0.tar.gz"
        original_bytes = bundle_path.read_bytes()
        bundle_path.write_bytes(original_bytes + b"\x00tamper")
        dest_dir = tmp_path / "dest_tampered"
        with pytest.raises(RegistryError) as ei:
            install_remote_pack(
                "aitherium/smb-invoicing",
                dest_dir=dest_dir,
                url=f"{base}/registry.json",
                public_key_hex=pub_hex,
                record_lock=False,
            )
        assert ei.value.code == "digest_mismatch"
        assert not (dest_dir / "smb-invoicing").exists()

        # 5. Bad Ed25519 signature over archive bytes (even if sha256 matches)
        bundle_path.write_bytes(original_bytes)
        bad_entry = dict(doc["packs"][0])
        bad_entry["signature"] = "00" * 64
        with pytest.raises(RegistryError) as ei:
            verify_pack_archive(original_bytes, bad_entry, public_key_hex=pub_hex)
        assert ei.value.code == "invalid_signature"

        # 6. Missing archive signature fails closed
        no_sig_entry = dict(doc["packs"][0])
        no_sig_entry["signature"] = ""
        with pytest.raises(RegistryError) as ei:
            verify_pack_archive(original_bytes, no_sig_entry, public_key_hex=pub_hex)
        assert ei.value.code == "missing_signature"
    finally:
        server.shutdown()
        server.server_close()


def test_community_org_requires_consent_and_publish_updates_registry(tmp_path):
    key_path, pub_hex = _make_ed25519_keypair(tmp_path)
    pack_dir = _make_sample_pack(tmp_path / "src", "custom-helper", "1.0.0")
    reg_dir = tmp_path / "reg"

    entry = publish_pack_to_registry(
        pack_dir,
        reg_dir,
        org="partnerco",
        base_url="bundles",
        key_path=key_path,
    )
    assert entry["slug"] == "partnerco/custom-helper"
    reg_url = (reg_dir / "registry.json").resolve().as_uri()

    # Refused without allow_community
    with pytest.raises(RegistryError) as ei:
        install_remote_pack(
            "partnerco/custom-helper",
            dest_dir=tmp_path / "dest",
            url=reg_url,
            public_key_hex=pub_hex,
            record_lock=False,
        )
    assert ei.value.code == "community_consent_required"

    # Accepted with allow_community=True
    out = install_remote_pack(
        "partnerco/custom-helper",
        dest_dir=tmp_path / "dest",
        url=reg_url,
        public_key_hex=pub_hex,
        allow_community=True,
        record_lock=False,
    )
    assert out["ok"] is True
    assert (tmp_path / "dest" / "custom-helper" / "awseal.json").is_file()


@pytest.mark.skipif(not VEIL_REGISTRY.is_file(), reason="Veil signed registry.json artifact not present")
def test_shipped_veil_registry_verifies_with_pinned_awseal_key(tmp_path):
    doc = fetch_registry(url=VEIL_REGISTRY.resolve().as_uri(), public_key_hex=AITHERIUM_AWSEAL_PUBLIC_KEY)
    slugs = {p["slug"] for p in doc["packs"]}
    for required in (
        "aitherium/smb-invoicing",
        "aitherium/smb-ops-desk",
        "aitherium/smb-order-intake",
        "aitherium/smb-lead-response",
        "aitherium/smb-customer-followup",
    ):
        assert required in slugs, f"missing SMB Field Kit pack {required}"

    # Full install of aitherium/smb-invoicing from shipped file:// mirror into tmp_path
    out = install_remote_pack(
        "aitherium/smb-invoicing",
        dest_dir=tmp_path / "installed",
        url=VEIL_REGISTRY.resolve().as_uri(),
        public_key_hex=AITHERIUM_AWSEAL_PUBLIC_KEY,
        record_lock=False,
    )
    assert out["ok"] is True
    assert out["license"] == "Apache-2.0"
    assert (Path(out["dest"]) / ".toolpack.yaml").is_file()
    assert (Path(out["dest"]) / "awseal.json").is_file()


def test_bare_first_party_pack_resolves_via_signed_registry_and_fails_closed_on_tamper(
    tmp_path, monkeypatch
):
    from adk import addons

    key_path, pub_hex = _make_ed25519_keypair(tmp_path)
    pack_dir = _make_sample_pack(tmp_path / "src", "smb-invoicing", "1.2.0")
    reg_dir = tmp_path / "reg"
    publish_pack_to_registry(
        pack_dir,
        reg_dir,
        org="aitherium",
        base_url="bundles",
        key_path=key_path,
    )
    reg_url = (reg_dir / "registry.json").resolve().as_uri()

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(addons, "resolve", lambda _ref: (None, {}))
    monkeypatch.setenv("AITHER_AWPACK_ARCHIVE_URL", "")

    dest = tmp_path / "installed"
    res = addons.install(
        "smb-invoicing",
        registry_url=reg_url,
        public_key_hex=pub_hex,
        dest_dir=dest,
    )
    assert res.ok is True, res.detail
    assert (dest / "smb-invoicing" / ".toolpack.yaml").is_file()
    assert (dest / "smb-invoicing" / "awseal.json").is_file()

    # Tamper with bundle bytes -> must fail closed and NOT fall through!
    bundle = next((reg_dir / "bundles").glob("*.tar.gz"))
    bundle.write_bytes(bundle.read_bytes() + b"tampered")
    bad = addons.install(
        "smb-invoicing",
        registry_url=reg_url,
        public_key_hex=pub_hex,
        dest_dir=tmp_path / "installed_tampered",
    )
    assert bad.ok is False
    low = bad.detail.lower()
    assert "sha256" in low or "signature" in low or "mismatch" in low


def test_bare_first_party_pack_resolves_from_awpack_archive_and_rejects_symlinks(
    tmp_path, monkeypatch
):
    from adk import addons

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(addons, "resolve", lambda _ref: (None, {}))
    monkeypatch.setattr(addons, "_install_from_local_pack_index", lambda *a, **kw: None)

    # Empty signed registry so Step A returns not_found and falls through to Step C.
    key_path, pub_hex = _make_ed25519_keypair(tmp_path)
    empty_pack = _make_sample_pack(tmp_path / "src_other", "other-pack", "1.0.0")
    reg_dir = tmp_path / "reg"
    publish_pack_to_registry(
        empty_pack, reg_dir, org="aitherium", base_url="bundles", key_path=key_path
    )
    reg_url = (reg_dir / "registry.json").resolve().as_uri()

    # Build a synthetic Aitherium/awpack tar.gz archive containing packs/app-factory/pack.yaml
    archive_path = tmp_path / "awpack-main.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tf:
        manifest = b"name: app-factory\nversion: 2.0.0\n"
        ti = tarfile.TarInfo("awpack-main/packs/app-factory/pack.yaml")
        ti.size = len(manifest)
        tf.addfile(ti, io.BytesIO(manifest))
    monkeypatch.setenv("AITHER_AWPACK_ARCHIVE_URL", archive_path.resolve().as_uri())

    dest = tmp_path / "packs_dest"
    res = addons.install(
        "app-factory",
        registry_url=reg_url,
        public_key_hex=pub_hex,
        dest_dir=dest,
    )
    assert res.ok is True, res.detail
    assert (dest / "app-factory" / "pack.yaml").is_file()

    # Malicious archive with symlink must be rejected fail-closed!
    evil_archive = tmp_path / "evil.tar.gz"
    with tarfile.open(evil_archive, "w:gz") as tf:
        ti = tarfile.TarInfo("awpack-main/packs/evil-pack/escape")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "/etc/passwd"
        tf.addfile(ti)
    monkeypatch.setenv("AITHER_AWPACK_ARCHIVE_URL", evil_archive.resolve().as_uri())
    evil_res = addons.install(
        "evil-pack",
        registry_url=reg_url,
        public_key_hex=pub_hex,
        dest_dir=tmp_path / "packs_evil",
    )
    assert evil_res.ok is False
    assert "link" in evil_res.detail.lower() or "unsafe" in evil_res.detail.lower()


def test_byok_is_exposed_in_cli_help_groups():
    grouped = {cmd for _label, cmds in cli._CLI_HELP_GROUPS for cmd in cmds}
    assert "byok" in grouped
