"""Tests for HomeOS <-> AitherOS <-> UprizeOS license-matched OS evolutions."""

from __future__ import annotations

import base64
import json

import pytest

import adk.licensing as lic
from adk import account_license
from adk.licensing import (
    OS_STAGE_AITHEROS,
    OS_STAGE_HOMEOS,
    OS_STAGE_ORDER,
    OS_STAGE_UPRIZEOS,
    License,
    LicenseError,
    LicenseManager,
    Tier,
    Entitlements,
    get_license_manager,
    normalize_os_stage,
    reset_license_manager,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in (
        "AITHER_TENANT_SLUG",
        "AITHER_LICENSE_KEY",
        "AITHER_LICENSE_FILE",
        "AITHER_LICENSE_ENFORCE",
        "AITHER_LICENSE_PUBLIC_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    reset_license_manager()
    yield
    reset_license_manager()


def test_normalize_os_stage_aliases():
    assert normalize_os_stage("HomeOS") == OS_STAGE_HOMEOS
    assert normalize_os_stage("hearth") == OS_STAGE_HOMEOS
    assert normalize_os_stage("seed") == OS_STAGE_HOMEOS
    assert normalize_os_stage("AitherOS") == OS_STAGE_AITHEROS
    assert normalize_os_stage("pro") == OS_STAGE_AITHEROS
    assert normalize_os_stage("UprizeOS") == OS_STAGE_UPRIZEOS
    assert normalize_os_stage("spatial") == OS_STAGE_UPRIZEOS
    assert normalize_os_stage("unknown-shell", "hearth") == OS_STAGE_HOMEOS


def test_community_tier_gets_homeos_only_and_clamps_fail_closed():
    lm = get_license_manager()
    assert lm.license.tier is Tier.COMMUNITY
    assert lm.allowed_os_stages() == [OS_STAGE_HOMEOS]
    assert lm.default_os_stage() == OS_STAGE_HOMEOS
    assert lm.can_use_os_stage("homeos") is True
    assert lm.can_use_os_stage("aitheros") is False
    assert lm.can_use_os_stage("uprizeos") is False
    assert lm.resolve_os_stage("uprizeos") == OS_STAGE_HOMEOS
    with pytest.raises(LicenseError, match="UprizeOS"):
        lm.require_os_stage("uprizeos")


def test_starter_and_builder_unlock_homeos_and_aitheros():
    for tier in (Tier.STARTER, Tier.BUILDER):
        lm = LicenseManager(License(tier=tier, entitlements=Entitlements.for_tier(tier)))
        assert lm.allowed_os_stages() == [OS_STAGE_HOMEOS, OS_STAGE_AITHEROS]
        assert lm.default_os_stage() == OS_STAGE_AITHEROS
        assert lm.can_use_os_stage("hearth") is True
        assert lm.can_use_os_stage("aitheros") is True
        assert lm.can_use_os_stage("uprizeos") is False
        assert lm.resolve_os_stage("uprizeos") == OS_STAGE_AITHEROS
        assert lm.resolve_os_stage("homeos") == OS_STAGE_HOMEOS


def test_professional_enterprise_sovereign_internal_unlock_all_three():
    for tier in (Tier.PROFESSIONAL, Tier.ENTERPRISE, Tier.SOVEREIGN, Tier.INTERNAL):
        lm = LicenseManager(License(tier=tier, entitlements=Entitlements.for_tier(tier)))
        assert lm.allowed_os_stages() == list(OS_STAGE_ORDER)
        assert lm.can_use_os_stage("hearth") is True
        assert lm.can_use_os_stage("aitheros") is True
        assert lm.can_use_os_stage("uprizeos") is True
        assert lm.resolve_os_stage("uprizeos") == OS_STAGE_UPRIZEOS
        assert lm.resolve_os_stage("homeos") == OS_STAGE_HOMEOS
    sov = LicenseManager(
        License(tier=Tier.SOVEREIGN, entitlements=Entitlements.for_tier(Tier.SOVEREIGN))
    )
    assert sov.default_os_stage() == OS_STAGE_UPRIZEOS


def test_pack_sku_unlocks_uprizeos_on_community_license():
    lm = LicenseManager(
        License(
            tier=Tier.COMMUNITY,
            entitlements=Entitlements.for_tier(Tier.COMMUNITY),
            packs=["uprize.os-agent"],
        )
    )
    assert lm.allowed_os_stages() == [OS_STAGE_HOMEOS, OS_STAGE_UPRIZEOS]
    assert lm.can_use_os_stage("uprizeos") is True
    assert lm.can_use_os_stage("aitheros") is False
    assert lm.resolve_os_stage("uprizeos") == OS_STAGE_UPRIZEOS


def test_signed_license_envelope_can_customize_os_stages(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    pub_hex = priv.public_key().public_bytes_raw().hex()
    payload = {
        "tier": "starter",
        "tenant_id": "tnt_test",
        "entitlements": {
            "os_stages": ["homeos", "aitheros", "uprizeos"],
            "default_os_stage": "uprizeos",
        },
        "packs": [],
    }
    payload_bytes = json.dumps(payload).encode("utf-8")
    envelope = {
        "payload": base64.b64encode(payload_bytes).decode("ascii"),
        "signature": priv.sign(payload_bytes).hex(),
    }
    monkeypatch.setenv("AITHER_LICENSE_PUBLIC_KEY", pub_hex)
    monkeypatch.setenv(
        "AITHER_LICENSE_KEY",
        base64.b64encode(json.dumps(envelope).encode("utf-8")).decode("ascii"),
    )
    reset_license_manager()

    lm = get_license_manager()
    assert lm.license.tier is Tier.STARTER
    assert lm.allowed_os_stages() == list(OS_STAGE_ORDER)
    assert lm.default_os_stage() == OS_STAGE_UPRIZEOS
    prof = lm.os_evolution_profile()
    assert prof["tier"] == "starter"
    assert prof["default_stage"] == OS_STAGE_UPRIZEOS
    assert [s["id"] for s in prof["stages"] if s["entitled"]] == list(OS_STAGE_ORDER)


def test_account_summary_exposes_os_evolution_profile(monkeypatch):
    monkeypatch.setattr("adk.config.load_saved_config", lambda: {"username": "owner"})
    monkeypatch.setenv("AITHER_TENANT_SLUG", "aitherium")
    reset_license_manager()
    summary = account_license.account_summary()
    assert "os_evolution" in summary
    assert summary["os_evolution"]["tier"] == "internal"
    assert summary["os_evolution"]["allowed_stages"] == list(OS_STAGE_ORDER)
    assert summary["os_evolution"]["default_stage"] == OS_STAGE_UPRIZEOS
    assert lic.get_license_manager().can_use_os_stage("uprize") is True
