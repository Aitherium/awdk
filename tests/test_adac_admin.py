"""Tests for Windows ADAC-style platform administration & script generation (`adk.adac`)."""

from __future__ import annotations

import json
import subprocess
import sys

from adk.adac import ADAC_RECIPES, render_adac_bundle

#: Deliberately NOT shaped like a provider key: the sync-adk publish scan blocks any
#: ``sk-...`` literal in the public payload, fixtures included. Redaction keys on the
#: field NAME (``api_key``), so the value's shape does not matter to this test.
_FAKE_SECRET = "not-a-real-secret-value"


def test_render_adac_bundle_redacts_secrets_and_never_embeds_raw_bearer():
    bundle = render_adac_bundle(
        title="Create Node Secret",
        explain="Test secret scrubbing.",
        method="POST",
        endpoint="/api/genesis/v1/secrets",
        adk_cli="adk secret set DEMO",
        body={"name": "DEMO", "api_key": _FAKE_SECRET, "safe_field": "awnix"},
        base_url="https://portal.aitherium.com",
        rbac="tenant_admin",
        awflow_stage="secret-set",
    )
    assert _FAKE_SECRET not in bundle["powershell"]
    assert _FAKE_SECRET not in bundle["curl"]
    assert _FAKE_SECRET not in bundle["awflow_yaml"]
    assert "<REDACTED_SECRET>" in bundle["powershell"]
    assert "awnix" in bundle["powershell"]
    assert "Invoke-RestMethod -Method POST" in bundle["powershell"]
    assert "$env:AITHER_TOKEN" in bundle["powershell"]
    assert "${AITHER_TOKEN}" in bundle["curl"]
    assert "executor: adk" in bundle["awflow_yaml"]


def test_recipes_catalog_covers_core_platform_domains():
    categories = {r["category"] for r in ADAC_RECIPES}
    assert {"directory", "appliances", "fleet", "rbac", "workflows"}.issubset(categories)
    assert len(ADAC_RECIPES) >= 8


def test_cli_admin_recipes_and_dry_run_emit_json():
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "adk.cli",
            "admin",
            "directory",
            "search",
            "--query",
            "david",
            "--dry-run",
            "--emit",
            "all",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    payload = json.loads(proc.stdout)
    adac = payload["adac"]
    assert adac["method"] == "POST"
    assert adac["endpoint"] == "/api/directory/search"
    assert "adk admin directory search" in adac["adk_cli"]
    assert "Invoke-RestMethod" in adac["powershell"]
    assert "curl -fsSL" in adac["curl"]
    assert "directory-search" in adac["awflow_yaml"]
