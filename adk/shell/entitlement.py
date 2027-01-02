"""Unified AuthStore v2, scoped aither_pat_* parsing, and offline Ed25519 entitlements (#023).

Shared contract across ``awdk``, ``awsh``, ``aitheros-ui``, ``awnix``, and ``openaw-app``.
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

AUTH_SCHEMA_VERSION = 2
_ALLOWED_PAT_SCOPES: frozenset[str] = frozenset({"read", "write", "admin", "billing", "mcp"})


@dataclass(frozen=True)
class EntitlementDecision:
    valid: bool
    tier: str = "free"
    features: tuple[str, ...] = ()
    subject: str = ""
    tenant_id: str = ""
    expires_at: str | None = None
    reason: str = "missing"


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode((segment + pad).encode("ascii"))


def verify_entitlement_envelope(
    envelope: str,
    *,
    public_key_hex: str = "",
    now_utc: datetime | None = None,
) -> EntitlementDecision:
    """Verify an offline Ed25519 entitlement envelope fail-closed."""
    raw_token = (envelope or "").strip()
    if not raw_token:
        return EntitlementDecision(valid=False, reason="missing")

    pub_hex = (public_key_hex or os.environ.get("AITHER_ENTITLEMENT_PUBKEY_HEX", "")).strip()
    if len(pub_hex) != 64:
        return EntitlementDecision(valid=False, reason="public_key_unconfigured")
    try:
        pub_bytes = bytes.fromhex(pub_hex)
    except ValueError:
        return EntitlementDecision(valid=False, reason="invalid_public_key")

    parts = raw_token.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return EntitlementDecision(valid=False, reason="malformed_envelope")

    try:
        payload_bytes = _b64url_decode(parts[0])
        sig_bytes = _b64url_decode(parts[1])
    except Exception:
        return EntitlementDecision(valid=False, reason="invalid_encoding")

    if len(sig_bytes) != 64:
        return EntitlementDecision(valid=False, reason="invalid_signature")

    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        Ed25519PublicKey.from_public_bytes(pub_bytes).verify(sig_bytes, payload_bytes)
    except Exception:
        return EntitlementDecision(valid=False, reason="invalid_signature")

    try:
        claims = json.loads(payload_bytes.decode("utf-8"))
    except Exception:
        return EntitlementDecision(valid=False, reason="invalid_payload_json")

    if not isinstance(claims, dict):
        return EntitlementDecision(valid=False, reason="invalid_payload_json")

    exp_raw = claims.get("expires_at")
    if exp_raw:
        try:
            exp_dt = datetime.fromisoformat(str(exp_raw).replace("Z", "+00:00"))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return EntitlementDecision(valid=False, reason="invalid_expiry")
        now = now_utc or datetime.now(timezone.utc)
        if now >= exp_dt:
            return EntitlementDecision(
                valid=False,
                tier=str(claims.get("tier") or "free"),
                subject=str(claims.get("sub") or ""),
                tenant_id=str(claims.get("tenant_id") or ""),
                expires_at=str(exp_raw),
                reason="expired",
            )

    raw_features = claims.get("features")
    features = (
        tuple(str(f).strip() for f in raw_features if str(f).strip())
        if isinstance(raw_features, list)
        else ()
    )
    return EntitlementDecision(
        valid=True,
        tier=str(claims.get("tier") or "pro").strip().lower(),
        features=features,
        subject=str(claims.get("sub") or ""),
        tenant_id=str(claims.get("tenant_id") or ""),
        expires_at=str(exp_raw) if exp_raw else None,
        reason="ok",
    )


def parse_pat_scopes(raw_scopes: Any) -> tuple[str, ...]:
    """Parse ``aither_pat_*`` scopes fail-closed (never defaults to write/admin)."""
    if isinstance(raw_scopes, str):
        tokens = [t.strip().lower() for t in raw_scopes.replace(",", " ").split() if t.strip()]
    elif isinstance(raw_scopes, Sequence) and not isinstance(raw_scopes, (bytes, bytearray)):
        tokens = [str(t).strip().lower() for t in raw_scopes if str(t).strip()]
    else:
        tokens = []
    valid = tuple(dict.fromkeys(t for t in tokens if t in _ALLOWED_PAT_SCOPES))
    return valid or ("read",)


def merge_auth_store_v2(
    existing: Mapping[str, Any] | None,
    *,
    profile_name: str,
    profile_data: Mapping[str, Any],
    entitlement_envelope: str | None = None,
    set_active: bool = True,
) -> dict[str, Any]:
    """Non-clobbering AuthStore v2 merge preserving sibling profiles and entitlements."""
    base: dict[str, Any] = dict(existing) if isinstance(existing, Mapping) else {}
    raw_profiles = base.get("profiles")
    profiles = dict(raw_profiles) if isinstance(raw_profiles, Mapping) else {}
    raw_prior = profiles.get(profile_name)
    prior = dict(raw_prior) if isinstance(raw_prior, Mapping) else {}
    prior.update(dict(profile_data))
    if "scopes" in prior:
        prior["scopes"] = list(parse_pat_scopes(prior["scopes"]))
    profiles[profile_name] = prior

    base["version"] = max(AUTH_SCHEMA_VERSION, int(base.get("version") or 1))
    base["profiles"] = profiles
    if set_active or not base.get("active_profile"):
        base["active_profile"] = profile_name
    if entitlement_envelope is not None:
        base["entitlement_envelope"] = entitlement_envelope.strip()
    return base


def write_auth_store_v2(
    auth_path: Path,
    *,
    profile_name: str,
    profile_data: Mapping[str, Any],
    entitlement_envelope: str | None = None,
    set_active: bool = True,
) -> dict[str, Any]:
    """Atomically merge and write ``~/.aither/auth.json`` (0600) without clobbering."""
    existing: dict[str, Any] | None = None
    if auth_path.is_file():
        try:
            parsed = json.loads(auth_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(parsed, dict):
                existing = parsed
        except Exception:
            existing = None

    merged = merge_auth_store_v2(
        existing,
        profile_name=profile_name,
        profile_data=profile_data,
        entitlement_envelope=entitlement_envelope,
        set_active=set_active,
    )
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = auth_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(merged, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        return merged
    tmp.replace(auth_path)
    return merged


def self_test_ed25519_entitlement_roundtrip() -> None:
    """Offline Ed25519 roundtrip check invoked by ``journey_probe.py --self-test``."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    priv = Ed25519PrivateKey.generate()
    pub_hex = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    payload = {
        "sub": "usr_probe",
        "tenant_id": "tnt_probe",
        "tier": "pro",
        "features": ["aither_pass"],
        "expires_at": "2099-01-01T00:00:00Z",
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sig = priv.sign(raw)
    tok = (
        base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        + "."
        + base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    )
    ok = verify_entitlement_envelope(tok, public_key_hex=pub_hex)
    assert ok.valid is True and ok.tier == "pro"
    bad = verify_entitlement_envelope(tok[:-4] + "AAAA", public_key_hex=pub_hex)
    assert bad.valid is False


__all__ = [
    "AUTH_SCHEMA_VERSION",
    "EntitlementDecision",
    "merge_auth_store_v2",
    "parse_pat_scopes",
    "self_test_ed25519_entitlement_roundtrip",
    "verify_entitlement_envelope",
    "write_auth_store_v2",
]
