"""Zero-knowledge encrypted artifact helper & built-in tool for ``adk bot``.

Standalone inside ``awdk`` (zero platform imports) while matching the exact
``AWENC1`` (AES-256-GCM) wire format used by ``awshare.encrypted`` and
``https://artifact.aitherium.com``:
  - Encrypts client-side with a fresh 256-bit key before upload.
  - Sends ONLY opaque ciphertext to ``artifact.aitherium.com`` (never the key).
  - Returns a shareable link ``https://artifact.aitherium.com/v/<sha256>#k=<key>``
    whose ``#k=`` fragment never leaves the client browser.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

MAGIC = b"AWENC1"
NONCE_LEN = 12
KEY_LEN = 32
DEFAULT_ARTIFACT_VAULT_URL = "https://artifact.aitherium.com"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def encrypt_bytes(
    payload: bytes,
    *,
    filename: str = "artifact.txt",
    mime: str = "text/plain; charset=utf-8",
    key: Optional[bytes] = None,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Encrypt ``payload`` into an ``AWENC1`` AES-256-GCM envelope."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw = bytes(payload)
    key_bytes = key if key is not None else os.urandom(KEY_LEN)
    if len(key_bytes) != KEY_LEN:
        raise ValueError(f"key must be {KEY_LEN} bytes")
    plain_sha = hashlib.sha256(raw).hexdigest()
    inner = {
        "v": 1,
        "filename": Path(filename).name or "artifact.bin",
        "mime": mime or "application/octet-stream",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "plaintext_sha256": plain_sha,
        "sealed": False,
        "seal": None,
        "meta": dict(meta or {}),
        "payload_b64": base64.b64encode(raw).decode("ascii"),
    }
    nonce = os.urandom(NONCE_LEN)
    ct = AESGCM(key_bytes).encrypt(
        nonce,
        json.dumps(inner, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
        MAGIC,
    )
    wire = MAGIC + nonce + ct
    artifact_id = hashlib.sha256(wire).hexdigest()
    key_b64url = _b64url_encode(key_bytes)
    return {
        "artifact_id": artifact_id,
        "ciphertext": wire,
        "key_b64url": key_b64url,
        "plaintext_sha256": plain_sha,
        "ciphertext_bytes": len(wire),
    }


def decrypt_bytes(ciphertext: bytes, key_b64url: str) -> Dict[str, Any]:
    """Decrypt an ``AWENC1`` envelope and verify its inner plaintext digest."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not ciphertext.startswith(MAGIC) or len(ciphertext) < len(MAGIC) + NONCE_LEN + 16:
        raise ValueError("invalid AWENC1 header")
    key_bytes = _b64url_decode(key_b64url.strip())
    nonce = ciphertext[len(MAGIC) : len(MAGIC) + NONCE_LEN]
    plain_json = AESGCM(key_bytes).decrypt(nonce, ciphertext[len(MAGIC) + NONCE_LEN :], MAGIC)
    doc = json.loads(plain_json.decode("utf-8"))
    raw = base64.b64decode(doc["payload_b64"])
    if doc.get("plaintext_sha256") and hashlib.sha256(raw).hexdigest() != doc["plaintext_sha256"]:
        raise ValueError("plaintext sha256 mismatch")
    doc["payload"] = raw
    return doc


def publish_encrypted_artifact(
    filename: str,
    content: str,
    mime: str = "text/markdown; charset=utf-8",
    *,
    vault_url: Optional[str] = None,
    publish_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Built-in bot tool: encrypts content client-side and uploads opaque ciphertext.

    If ``ARTIFACT_PUBLISH_TOKEN`` is unset, returns the local encrypted metadata
    without leaking plaintext so bots can still run offline in tests.
    """
    base = (vault_url or os.environ.get("AITHER_ARTIFACT_VAULT_URL") or DEFAULT_ARTIFACT_VAULT_URL).strip().rstrip("/")
    tok = (publish_token or os.environ.get("ARTIFACT_PUBLISH_TOKEN") or "").strip()
    enc = encrypt_bytes(content.encode("utf-8"), filename=filename, mime=mime)
    share_url = f"{base}/v/{enc['artifact_id']}#k={enc['key_b64url']}"

    if not tok:
        return {
            "ok": True,
            "uploaded": False,
            "reason": "ARTIFACT_PUBLISH_TOKEN not set; encrypted locally only",
            "artifact_id": enc["artifact_id"],
            "ciphertext_bytes": enc["ciphertext_bytes"],
            "share_url": share_url,
            "zero_knowledge": True,
        }

    req = urllib.request.Request(
        f"{base}/api/v1/blobs/{enc['artifact_id']}",
        data=enc["ciphertext"],
        method="PUT",
        headers={
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/octet-stream",
            "User-Agent": "awdk-bot-artifacts/1.0",
            "X-Ciphertext-Sha256": enc["artifact_id"],
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30.0) as resp:
            remote = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:200]
        return {"ok": False, "error": f"HTTP {exc.code}: {detail}"}

    return {
        "ok": True,
        "uploaded": True,
        "artifact_id": enc["artifact_id"],
        "ciphertext_bytes": enc["ciphertext_bytes"],
        "share_url": share_url,
        "blob_url": remote.get("blob_url"),
        "zero_knowledge": True,
    }
