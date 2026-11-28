"""Unit tests for awdk bot zero-knowledge encrypted artifacts."""

from __future__ import annotations

from adk.bots.artifacts import MAGIC, decrypt_bytes, encrypt_bytes, publish_encrypted_artifact


def test_bot_artifact_encrypt_decrypt_roundtrip():
    enc = encrypt_bytes(b"hello zero-knowledge bot artifact", filename="plan.md", mime="text/markdown")
    assert enc["ciphertext"].startswith(MAGIC)
    assert b"hello zero-knowledge" not in enc["ciphertext"]
    assert b"plan.md" not in enc["ciphertext"]

    dec = decrypt_bytes(enc["ciphertext"], enc["key_b64url"])
    assert dec["filename"] == "plan.md"
    assert dec["payload"] == b"hello zero-knowledge bot artifact"


def test_publish_encrypted_artifact_offline_mode(monkeypatch):
    monkeypatch.delenv("ARTIFACT_PUBLISH_TOKEN", raising=False)
    res = publish_encrypted_artifact("notes.md", "confidential notes")
    assert res["ok"] is True
    assert res["uploaded"] is False
    assert res["zero_knowledge"] is True
    assert res["share_url"].startswith("https://artifact.aitherium.com/v/")
    assert "#k=" in res["share_url"]
