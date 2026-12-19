"""Tests for `.awpack` archive support in `adk.pack_author`."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from adk import pack_author as pa


def test_awpack_extension_recognized_signed_verified_and_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_dir = pa.scaffold("dev.patchbox", tmp_path / "src", author="Aitherium")
    built = pa.build(pack_dir, tmp_path / "dist")
    awpack_path = built.tarball.with_name("dev.patchbox-0.1.0.awpack")
    shutil.copy2(built.tarball, awpack_path)
    awpack_path.with_name(awpack_path.name + ".sha256").write_text(
        f"{built.sha256}  {awpack_path.name}\n", encoding="utf-8", newline="\n"
    )

    assert pa.is_local_bundle(str(awpack_path)) is True

    kp = pa.keygen(tmp_path / "keys")
    signed = pa.sign(awpack_path, key_path=kp.private_path)
    assert signed.signature_path.is_file()

    ok, why = pa.verify(awpack_path, public_key=kp.public_key_hex)
    assert ok is True, why

    # Tampering 1 byte of the .awpack archive MUST fail verification
    tampered = awpack_path.with_name("dev.patchbox-tampered.awpack")
    raw = bytearray(awpack_path.read_bytes())
    raw[-1] ^= 0x01
    tampered.write_bytes(bytes(raw))
    tampered.with_name(tampered.name + ".sig").write_text(
        signed.signature_path.read_text(encoding="utf-8"), encoding="utf-8"
    )
    ok_bad, _ = pa.verify(tampered, public_key=kp.public_key_hex)
    assert ok_bad is False

    # Local install of verified .awpack succeeds when public key is trusted
    monkeypatch.setenv("AITHER_PACK_PUBLIC_KEY", kp.public_key_hex)
    installed = pa.install_local(awpack_path, packs_dir=tmp_path / "packs")
    assert (installed / ".toolpack.yaml").is_file()
    assert (installed / pa.LOCAL_MARKER).is_file()
