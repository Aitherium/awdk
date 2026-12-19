"""Client-side regression tests for P0 Multi-Tenant Device-Code & `adk login` Fixes (#2, #4, #5, #7)."""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import pytest


def _iso(delta_s: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_s)).isoformat()


# ---------------------------------------------------------------------------
# Fix #7: Windows `adk login` crash (`NameError: name 'webbrowser' is not defined`)
# ---------------------------------------------------------------------------

def test_cli_imports_webbrowser_and_windows_open_browser_quiet_no_nameerror(monkeypatch):
    import webbrowser
    from adk import cli as cli_mod

    assert hasattr(cli_mod, "webbrowser"), "webbrowser must be imported in adk.cli"
    assert hasattr(cli_mod, "subprocess"), "subprocess must be imported in adk.cli"

    opened: list[str] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(webbrowser, "open", lambda u: opened.append(u) or True)
    assert cli_mod._open_browser_quiet("https://idp.aitherium.com/link?user_code=ABCD-1234") is True
    assert opened == ["https://idp.aitherium.com/link?user_code=ABCD-1234"]

    def _wb_err(_u: str) -> bool:
        raise webbrowser.Error("no runnable browser")

    monkeypatch.setattr(webbrowser, "open", _wb_err)
    assert cli_mod._open_browser_quiet("https://idp.aitherium.com/link?user_code=ABCD-1234") is False


# ---------------------------------------------------------------------------
# Fix #2 (client) + #5 (client): `--tenant`, `--workspace`, `--scope` fail-closed
# ---------------------------------------------------------------------------

def test_device_flow_sends_least_privilege_default_scopes_and_expected_tenant(monkeypatch):
    from adk import cli as cli_mod

    posted: list[tuple[str, dict]] = []

    def _fake_post(url, payload, headers, **_kw):
        posted.append((url, dict(payload)))
        return {
            "device_code": "dc-1",
            "user_code": "ABCD-1234",
            "verification_uri": "https://idp.aitherium.com/link",
            "verification_uri_complete": "https://idp.aitherium.com/link?user_code=ABCD-1234",
            "expires_in": 60,
            "interval": 2,
        }

    class _FakeResp:
        def __init__(self, body: dict):
            self._data = json.dumps(body).encode("utf-8")

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(cli_mod, "_post_json_resilient", _fake_post)
    monkeypatch.setattr(cli_mod, "_open_browser_quiet", lambda _u: False)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda _req, timeout=10: _FakeResp({
            "status": "complete",
            "access_token": "tok-aith-1",
            "scopes": ["whoami", "chat", "packs:read"],
            "user": {"id": "jason1", "username": "jason1", "email": "jason@aitherium.com",
                     "tenant_id": "tnt_aitherium", "tenant_slug": "aitherium"},
        }),
    )

    res = cli_mod._device_flow_login(
        "https://idp.aitherium.com/identity",
        expected_tenant="tnt_aitherium",
        workspace="ws_82a38546",
    )
    assert res["access_token"] == "tok-aith-1"
    assert posted[0][0].endswith("/auth/device/code")
    assert posted[0][1]["scopes"] == "whoami chat packs:read"
    assert posted[0][1]["expected_tenant"] == "tnt_aitherium"
    assert posted[0][1]["workspace"] == "ws_82a38546"

    # Explicit narrower scope override
    posted.clear()
    cli_mod._device_flow_login(
        "https://idp.aitherium.com/identity",
        scopes="packs:read film-desk",
    )
    assert posted[0][1]["scopes"] == "packs:read film-desk"


def test_cmd_login_tenant_mismatch_refuses_to_store_token(tmp_path, monkeypatch):
    from adk import cli as cli_mod

    saved_calls = []
    shell_calls = []
    monkeypatch.setattr(cli_mod, "save_saved_config", lambda cfg, **_kw: saved_calls.append(cfg))
    monkeypatch.setattr(cli_mod, "_persist_shell_auth", lambda *a, **k: shell_calls.append(a) or True)
    monkeypatch.setattr(cli_mod, "_persist_workspace_endpoints", lambda *a, **k: {})
    monkeypatch.setattr(cli_mod, "_save_account_license", lambda *a, **k: "")
    monkeypatch.setattr(
        cli_mod,
        "_device_flow_login",
        lambda *a, **kw: {
            "access_token": "tok-wrong-tenant",
            "scopes": ["whoami", "chat", "packs:read"],
            "user": {
                "id": "jason",
                "username": "jason",
                "email": "jmorse@gargengineering.com",
                "tenant_id": "tnt_garg",
                "tenant_slug": "garg",
            },
        },
    )

    args = argparse.Namespace(
        portal_url="https://idp.aitherium.com/identity",
        api_key=None,
        email=None,
        password=None,
        github=False,
        tenant="tnt_aitherium",
        workspace="",
        scope=None,
        no_sync=True,
    )
    rc = cli_mod.cmd_login(args)
    assert rc == 1
    assert saved_calls == [], "Must NOT write config.json on tenant mismatch"
    assert shell_calls == [], "Must NOT write auth.json on tenant mismatch"


def test_device_flow_stops_immediately_on_access_denied_and_tenant_mismatch(monkeypatch):
    from adk import cli as cli_mod

    monkeypatch.setattr(
        cli_mod,
        "_post_json_resilient",
        lambda *a, **kw: {
            "device_code": "dc-1",
            "user_code": "ABCD-1234",
            "verification_uri": "https://idp.aitherium.com/link",
            "verification_uri_complete": "https://idp.aitherium.com/link?user_code=ABCD-1234",
            "expires_in": 60,
            "interval": 2,
        },
    )
    monkeypatch.setattr(cli_mod, "_open_browser_quiet", lambda _u: False)
    monkeypatch.setattr("time.sleep", lambda _s: None)

    def _deny(_req, timeout=10):
        raise urllib.error.HTTPError(
            "https://idp.aitherium.com/identity/auth/device/token",
            400, "Bad Request", {}, BytesIO(b'{"detail":"access_denied"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", _deny)
    with pytest.raises(RuntimeError, match="denied"):
        cli_mod._device_flow_login("https://idp.aitherium.com/identity")

    def _mismatch(_req, timeout=10):
        raise urllib.error.HTTPError(
            "https://idp.aitherium.com/identity/auth/device/token",
            403, "Forbidden", {}, BytesIO(b'{"detail":"tenant_mismatch"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", _mismatch)
    with pytest.raises(RuntimeError, match="Tenant mismatch"):
        cli_mod._device_flow_login("https://idp.aitherium.com/identity", expected_tenant="tnt_aitherium")


# ---------------------------------------------------------------------------
# Fix #4: Tenant-isolated token storage in ~/.aither/auth.json
# ---------------------------------------------------------------------------

def test_credentials_tenant_isolated_profiles_never_cross_fallback(tmp_path, monkeypatch):
    from adk import credentials as c

    for env in ("AITHER_TENANT_ID", "AITHER_TENANT", "AITHERIUM_API_KEY", "AITHER_API_KEY", "AITHER_GATEWAY_KEY"):
        monkeypatch.delenv(env, raising=False)
    apath = tmp_path / "auth.json"
    bpath = tmp_path / "session-bearer"
    monkeypatch.setattr(c, "AUTH_FILE", apath)
    monkeypatch.setattr(c, "BEARER_FILE", bpath)

    k1 = c.save_login(
        "https://idp.aitherium.com/identity",
        "tok-aitherium",
        _iso(3600),
        "session",
        {"id": "jason1", "email": "jason@aitherium.com", "tenant_id": "tnt_aitherium", "tenant_slug": "aitherium"},
        scopes=["whoami", "packs:read"],
    )
    k2 = c.save_login(
        "https://idp.aitherium.com/identity",
        "tok-garg",
        _iso(3600),
        "session",
        {"id": "jason", "email": "jmorse@gargengineering.com", "tenant_id": "tnt_garg", "tenant_slug": "garg"},
        scopes=["whoami", "film-desk"],
    )

    assert k1 == "idp.aitherium.com::tnt_aitherium"
    assert k2 == "idp.aitherium.com::tnt_garg"
    store = json.loads(apath.read_text(encoding="utf-8"))
    # Both tenants coexist cleanly without overwriting one another.
    assert set(store["profiles"].keys()) == {k1, k2}
    assert store["profiles"][k1]["scopes"] == ["whoami", "packs:read"]
    assert store["profiles"][k2]["scopes"] == ["whoami", "film-desk"]

    # Strict tenant selection returns ONLY that tenant's token (never crosses).
    assert c.user_bearer(tenant="tnt_aitherium", refresh=False) == "tok-aitherium"
    assert c.user_bearer(tenant="aitherium", refresh=False) == "tok-aitherium"
    assert c.user_bearer(tenant="tnt_garg", refresh=False) == "tok-garg"
    assert c.user_bearer(tenant="garg", refresh=False) == "tok-garg"

    # Unknown tenant FAILS CLOSED (empty, never falls back to garg or session-bearer).
    assert c.user_bearer(tenant="tnt_other", refresh=False) == ""
    with pytest.raises(c.TenantMismatchError):
        c.user_bearer(tenant="tnt_other", strict_tenant=True, refresh=False)

    # Clear active profile when multiple tenants exist -> ambiguous -> FAIL CLOSED!
    c.clear_active_profile()
    assert c.user_bearer(refresh=False) == ""
    # Selecting a specific tenant explicitly still works cleanly.
    assert c.user_bearer(tenant="tnt_aitherium", refresh=False) == "tok-aitherium"


def test_auth_store_resolve_credentials_tenant_mismatch_fails_closed(tmp_path, monkeypatch):
    from adk.auth import AuthError, AuthStore, resolve_credentials

    monkeypatch.delenv("AITHERIUM_API_KEY", raising=False)
    monkeypatch.delenv("AITHER_TENANT_ID", raising=False)
    monkeypatch.delenv("AITHER_TENANT", raising=False)

    store = AuthStore(path=tmp_path / "auth.json")
    store.set_profile("idp.aitherium.com::tnt_garg", {
        "endpoint": "https://idp.aitherium.com/identity",
        "access_token": "tok-garg",
        "token_type": "bearer",
        "tenant_id": "tnt_garg",
        "tenant_slug": "garg",
        "user": {"id": "jason", "tenant_id": "tnt_garg", "tenant_slug": "garg"},
    })

    ok = resolve_credentials(store=store, tenant="tnt_garg")
    assert ok.access_token == "tok-garg"

    with pytest.raises(AuthError, match="tnt_aitherium"):
        resolve_credentials(store=store, tenant="tnt_aitherium")
