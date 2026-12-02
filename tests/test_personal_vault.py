"""Tests for adk.personal_vault — E2EE AES-256-GCM personal credential/TOTP vault,
Proton Pass JSON/ZIP importer, Chrome/Edge CSV importer, non-secret awsettings
index sync, cross-device Lockbox union merge, and CLI dispatch.
"""
from __future__ import annotations

import argparse
import io
import json
import zipfile

import pytest

from adk import personal_vault as pv


def _sample_proton_export() -> dict:
    return {
        "version": "1.0",
        "encrypted": False,
        "vaults": {
            "v1": {
                "name": "Personal",
                "items": [
                    {
                        "itemId": "i1",
                        "state": 1,
                        "data": {
                            "type": "login",
                            "metadata": {"name": "GitHub", "note": "main account"},
                            "content": {
                                "urls": ["https://github.com/login"],
                                "username": "dev-user",
                                "itemEmail": "dev@example.com",
                                "password": "fake-pass-not-real-1",
                                "totpUri": "otpauth://totp/GitHub:dev?secret=JBSWY3DPEHPK3PXP&digits=6&period=30",
                            },
                        },
                    },
                    {
                        "itemId": "i2",
                        "state": 2,  # trashed — must be skipped
                        "data": {
                            "type": "login",
                            "metadata": {"name": "TrashedOld"},
                            "content": {"username": "old", "password": "old"},
                        },
                    },
                ],
            }
        },
    }


def test_aes_gcm_seal_open_and_passphrase_backup_round_trip():
    key = b"\x11" * 32
    blob = pv.seal_bytes(key, b"super-secret-payload")
    assert blob.startswith(pv.MAGIC)
    assert pv.open_bytes(key, blob) == b"super-secret-payload"

    # Tampering fails authentication loudly.
    tampered = bytearray(blob)
    tampered[-1] ^= 0xFF
    with pytest.raises(pv.PersonalVaultError):
        pv.open_bytes(key, bytes(tampered))

    # Wrong key fails loudly.
    with pytest.raises(pv.PersonalVaultError):
        pv.open_bytes(b"\x22" * 32, blob)

    # Passphrase backup (PBKDF2 + AES-256-GCM).
    bak = pv.seal_with_passphrase("correct-horse-battery", b'{"entries":{}}')
    assert pv.open_with_passphrase("correct-horse-battery", bak) == b'{"entries":{}}'
    with pytest.raises(pv.PersonalVaultError):
        pv.open_with_passphrase("wrong-passphrase", bak)


def test_rfc6238_totp_known_vector_and_uri():
    # RFC 6238 SHA1 test vector: secret = "12345678901234567890"
    # Base32: GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ -> T=59s: 8d=94287082, 6d=287082.
    uri = (
        "otpauth://totp/Test:alice?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
        "&digits=8&period=30&algorithm=SHA1"
    )
    code, rem = pv.generate_totp(uri, now=59)
    assert code == "94287082"
    assert rem == 1

    uri6 = "otpauth://totp/Test?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    code6, rem6 = pv.generate_totp(uri6, now=59)
    assert code6 == "287082"
    assert rem6 == 1


def test_proton_json_and_zip_import_and_non_secret_awsettings_index(tmp_path):
    blob_path = tmp_path / "personal_vault.enc"
    key_path = tmp_path / "personal_vault.key"
    manifest_path = tmp_path / "vault.json"

    # Build a Proton Pass ZIP export containing Proton Pass/data.json
    zip_path = tmp_path / "proton_export.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Proton Pass/data.json", json.dumps(_sample_proton_export()))
    zip_path.write_bytes(buf.getvalue())

    vault = pv.PersonalVault(
        blob_path=blob_path,
        key_path=key_path,
        manifest_path=manifest_path,
        use_keyring=False,
    )
    res = vault.import_proton_file(zip_path, shred_source=True)
    assert res["imported"] == 1  # trashed item skipped
    assert res["shredded"] is True
    assert not zip_path.exists()

    # Ciphertext on disk must NOT contain plaintext password or username.
    raw_enc = blob_path.read_bytes()
    assert b"fake-pass-not-real-1" not in raw_enc
    assert b"dev-user" not in raw_enc
    assert b"JBSWY3DPEHPK3PXP" not in raw_enc

    # Non-secret awsettings vault.json index must contain domain/title/has_totp, NEVER credentials.
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_str = json.dumps(manifest)
    assert "fake-pass-not-real-1" not in manifest_str
    assert "dev-user" not in manifest_str
    assert "dev@example.com" not in manifest_str
    assert "JBSWY3DPEHPK3PXP" not in manifest_str
    assert "proton-pass" in manifest["sources"]
    assert len(manifest["item_index"]) == 1
    idx = next(iter(manifest["item_index"].values()))
    assert idx["domain"] == "github.com"
    assert idx["has_totp"] is True

    # Reload from encrypted disk blob and verify search + TOTP work.
    vault2 = pv.PersonalVault(
        blob_path=blob_path,
        key_path=key_path,
        manifest_path=manifest_path,
        use_keyring=False,
    )
    hits = vault2.search(domain="https://gist.github.com/anything")
    assert len(hits) == 1
    assert hits[0].username == "dev-user"
    code, rem = pv.generate_totp(hits[0].totp_uri)
    assert len(code) == 6 and code.isdigit()
    assert 1 <= rem <= 30


def test_browser_csv_import_and_cross_device_lockbox_union_sync(tmp_path):
    csv_path = tmp_path / "edge_passwords.csv"
    csv_path.write_text(
        "name,url,username,password,note\n"
        "Aither Portal,https://portal.aitherium.com/login,owner@example.com,fake-edge-pw-99,work\n",
        encoding="utf-8",
    )

    # Device A imports Edge CSV + pushes encrypted blob to in-memory Lockbox.
    remote_store: dict[str, str] = {}

    def fake_set(name: str, value: str, secret_type: str = "generic") -> bool:
        remote_store[name] = value
        return True

    def fake_get(name: str):
        return remote_store.get(name)

    dev_a = pv.PersonalVault(
        blob_path=tmp_path / "a" / "vault.enc",
        key_path=tmp_path / "a" / "vault.key",
        manifest_path=tmp_path / "a" / "vault.json",
        use_keyring=False,
    )
    dev_a.import_csv_file(csv_path, source="edge")
    push_res = dev_a.push_encrypted_to_lockbox(set_fn=fake_set)
    assert push_res["ok"] is True
    assert "fake-edge-pw-99" not in remote_store[pv._LOCKBOX_BLOB_SLOT]

    # Device B starts empty, adds a local entry, pulls from Lockbox -> BOTH entries survive.
    dev_b = pv.PersonalVault(
        blob_path=tmp_path / "b" / "vault.enc",
        key_path=tmp_path / "b" / "vault.key",
        manifest_path=tmp_path / "b" / "vault.json",
        use_keyring=False,
    )
    dev_b.upsert(
        pv.VaultEntry(
            entry_id="",
            title="LocalBox",
            urls=["https://local.example.org"],
            username="admin",
            password="fake-local-pw",
        )
    )
    dev_b.save()
    pull_res = dev_b.pull_encrypted_from_lockbox(get_fn=fake_get)
    assert pull_res["ok"] is True
    assert pull_res["total"] == 2
    assert len(dev_b.search(domain="portal.aitherium.com")) == 1
    assert len(dev_b.search(domain="local.example.org")) == 1


def test_cli_pass_add_find_get_totp_and_delete(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_PERSONAL_VAULT_FILE", str(tmp_path / "pv.enc"))
    monkeypatch.setenv("AITHER_PERSONAL_VAULT_KEY_FILE", str(tmp_path / "pv.key"))
    monkeypatch.setenv("AWSETTINGS_VAULT_FILE", str(tmp_path / "vault.json"))
    monkeypatch.setattr(pv, "_copy_clipboard", lambda _v: False)

    parser = argparse.ArgumentParser()
    pv.add_pass_arguments(parser)

    args = parser.parse_args([
        "add", "ExampleApp",
        "--url", "https://app.example.com",
        "--username", "alice@example.com",
        "--generate",
        "--totp", "otpauth://totp/Example?secret=JBSWY3DPEHPK3PXP",
    ])
    assert pv.dispatch_pass(args) == 0
    capsys.readouterr()

    args = parser.parse_args(["find", "example", "--json"])
    assert pv.dispatch_pass(args) == 0
    found = json.loads(capsys.readouterr().out)
    assert len(found) == 1
    assert "password" not in found[0]
    eid = found[0]["entry_id"]

    args = parser.parse_args(["totp", eid, "--show"])
    assert pv.dispatch_pass(args) == 0
    totp_out = capsys.readouterr().out.strip()
    assert totp_out[:6].isdigit()

    args = parser.parse_args(["delete", eid])
    assert pv.dispatch_pass(args) == 0
    assert pv.PersonalVault(use_keyring=False).list_active() == []
