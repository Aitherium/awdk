"""Tests for AITHER_BROWSER_HANDOFF=extension, target_origin minting, and Chrome native-host bridge."""

from __future__ import annotations

import io
import json
import struct
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from adk import awconnect_setup, extension_id as ext, extension_pair, local_auth
from adk.agent import AitherAgent
from adk.server import create_app

PINNED = f"chrome-extension://{ext.PINNED_EXTENSION_ID}"
PROFILE = {
    "endpoint": "https://idp.aitherium.com/identity",
    "token_type": "bearer",
    "access_token": "tok-local-user",
    "user": {"username": "jason", "display_name": "Jason", "email": "j@example.com"},
}


def _signed_in():
    store = MagicMock()
    store.get_active_profile.return_value = dict(PROFILE)
    creds = MagicMock(is_expired=False)
    return (
        patch("adk.auth.AuthStore", return_value=store),
        patch("adk.auth.resolve_credentials", return_value=creds),
    )


def _mock_identity_http(ticket: str = "t-ext-1"):
    resp = MagicMock(status_code=200, content=b"{}")
    resp.json.return_value = {"ticket": ticket, "expires_in": 60}
    http = MagicMock()
    http.post = AsyncMock(return_value=resp)
    ac = MagicMock()
    ac.return_value.__aenter__ = AsyncMock(return_value=http)
    ac.return_value.__aexit__ = AsyncMock(return_value=False)
    return ac, http


@pytest.fixture
def ext_client(tmp_path, monkeypatch):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_BROWSER_HANDOFF", "extension")
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "required")
    monkeypatch.setenv("AITHER_CORS_ORIGINS", "http://127.0.0.1,http://localhost")
    monkeypatch.setattr(ext, "allowlist_path", lambda: tmp_path / "allowed_extension_ids")
    monkeypatch.setattr(local_auth, "token_path", lambda: tmp_path / "daemon-token")
    monkeypatch.delenv("AITHER_EXTENSION_IDS", raising=False)
    monkeypatch.delenv("AITHER_TRUSTED_EXTENSION_IDS", raising=False)

    agent = MagicMock(spec=AitherAgent)
    agent.name = "test-agent"
    agent.llm = MagicMock()
    agent.llm.provider_name = "mock"
    return TestClient(create_app(agent=agent), client=("127.0.0.1", 50000))


def test_extension_mode_blocks_unpaired_web_origin_but_allows_paired_extension(ext_client):
    a, b = _signed_in()
    ac, http = _mock_identity_http()
    with a, b, patch("adk.server.httpx.AsyncClient", ac):
        # Unpaired web origin cannot hit /identity/whoami or /identity/handoff
        r_web_who = ext_client.get(
            "/identity/whoami", headers={"Origin": "https://aitherium.com"}
        )
        assert r_web_who.status_code in (401, 403)
        r_web_hand = ext_client.post(
            "/identity/handoff",
            headers={"Origin": "https://aitherium.com"},
            json={},
        )
        assert r_web_hand.status_code in (401, 403)

        # Paired extension (aep_ token) succeeds on /identity/whoami and mints for target_origin
        token, _ttl = extension_pair.issue(PINNED)
        r_ext_who = ext_client.get(
            "/identity/whoami",
            headers={"Origin": PINNED, "Authorization": f"Bearer {token}"},
        )
        assert r_ext_who.status_code == 200
        assert r_ext_who.json()["username"] == "jason"

        r_ext_hand = ext_client.post(
            "/identity/handoff",
            headers={"Origin": PINNED, "Authorization": f"Bearer {token}"},
            json={"target_origin": "https://aitherium.com"},
        )
        assert r_ext_hand.status_code == 200, r_ext_hand.text
        assert r_ext_hand.json()["ticket"] == "t-ext-1"
        assert r_ext_hand.json()["audience"] == "https://aitherium.com"
        assert http.post.await_args.kwargs["json"]["audience"] == "https://aitherium.com"


def test_extension_mode_rejects_disallowed_target_origin(ext_client):
    token, _ttl = extension_pair.issue(PINNED)
    a, b = _signed_in()
    ac, http = _mock_identity_http()
    with a, b, patch("adk.server.httpx.AsyncClient", ac):
        r = ext_client.post(
            "/identity/handoff",
            headers={"Origin": PINNED, "Authorization": f"Bearer {token}"},
            json={"target_origin": "https://evil.example"},
        )
    assert r.status_code == 403
    http.post.assert_not_called()


def test_extension_mode_still_blocks_unpaired_web_when_local_auth_off(tmp_path, monkeypatch):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_BROWSER_HANDOFF", "extension")
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    monkeypatch.setattr(ext, "allowlist_path", lambda: tmp_path / "allowed_extension_ids")
    agent = MagicMock(spec=AitherAgent)
    agent.name = "test-agent"
    agent.llm = MagicMock()
    agent.llm.provider_name = "mock"
    client = TestClient(create_app(agent=agent), client=("127.0.0.1", 50000))

    a, b = _signed_in()
    with a, b:
        assert (
            client.get("/identity/whoami", headers={"Origin": "https://aitherium.com"}).status_code
            == 403
        )
        assert (
            client.post(
                "/identity/handoff", headers={"Origin": "https://aitherium.com"}, json={}
            ).status_code
            == 403
        )


def test_local_token_caller_can_mint_with_target_origin_and_no_origin(ext_client):
    tok = local_auth.read_token()
    assert tok
    a, b = _signed_in()
    ac, http = _mock_identity_http(ticket="t-native-1")
    with a, b, patch("adk.server.httpx.AsyncClient", ac):
        r = ext_client.post(
            "/identity/handoff",
            headers={local_auth.HEADER: tok},
            json={"target_origin": "https://aitherium.com"},
        )
    assert r.status_code == 200, r.text
    assert r.json()["ticket"] == "t-native-1"
    assert r.json()["audience"] == "https://aitherium.com"
    assert http.post.await_args.kwargs["json"]["audience"] == "https://aitherium.com"


def test_native_host_pair_and_manifest_install(tmp_path, monkeypatch):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setattr(ext, "allowlist_path", lambda: tmp_path / "allowed_extension_ids")

    written = awconnect_setup.install_native_host_manifest(
        target_dir=str(tmp_path / "hosts"),
        host_path="/usr/local/bin/adk-awconnect-host",
    )
    assert len(written) == 1
    manifest = json.loads(written[0].read_text(encoding="utf-8"))
    assert manifest["name"] == "com.aitherium.awconnect"
    assert manifest["path"] == "/usr/local/bin/adk-awconnect-host"
    assert manifest["type"] == "stdio"
    assert f"{PINNED}/" in manifest["allowed_origins"]

    # Round-trip Chrome Native Messaging stdio framing
    req = json.dumps({"op": "pair", "origin": PINNED}).encode("utf-8")
    stdin = io.BytesIO(struct.pack("<I", len(req)) + req)
    stdout = io.BytesIO()
    rc = awconnect_setup.native_host_main(stdin=stdin, stdout=stdout)
    assert rc == 0

    raw = stdout.getvalue()
    (resp_len,) = struct.unpack("<I", raw[:4])
    resp = json.loads(raw[4 : 4 + resp_len].decode("utf-8"))
    assert resp["ok"] is True
    assert resp["token"].startswith(extension_pair.TOKEN_PREFIX)
    assert extension_pair.token_allows(
        resp["token"], "/identity/handoff", "POST", origin=PINNED
    )

    bad = awconnect_setup.handle_native_host_message(
        {"op": "pair", "origin": "chrome-extension://abcdefghijklmnopabcdefghijklmnop"}
    )
    assert bad["ok"] is False


def test_paired_extension_without_origin_requires_validated_target_origin(ext_client):
    token, _ttl = extension_pair.issue(PINNED)
    a, b = _signed_in()
    ac, http = _mock_identity_http(ticket="t-no-origin")
    with a, b, patch("adk.server.httpx.AsyncClient", ac):
        # Empty Origin without target_origin still fails closed (no empty-audience ticket)
        r_empty = ext_client.post(
            "/identity/handoff",
            headers={"Authorization": f"Bearer {token}"},
            json={},
        )
        assert r_empty.status_code == 403
        http.post.assert_not_called()

        # Empty Origin with a validated first-party target_origin succeeds
        for origin in (
            "https://aitherium.com",
            "https://www.openaw.org",
            "https://openaw.org",
            "https://aionyn.com",
        ):
            r_ok = ext_client.post(
                "/identity/handoff",
                headers={"Authorization": f"Bearer {token}"},
                json={"target_origin": origin},
            )
            assert r_ok.status_code == 200, r_ok.text
            assert r_ok.json()["audience"] == origin
            assert http.post.await_args.kwargs["json"]["audience"] == origin
            assert awconnect_setup._valid_native_target_origin(origin)


def test_build_handoff_url_upgrades_first_party_and_fails_soft(monkeypatch):
    # Non-aitherium URL passes through untouched without calling daemon
    called = []
    monkeypatch.setattr(
        awconnect_setup,
        "_pair_daemon_request",
        lambda *a, **kw: called.append(a) or (200, {"ticket": "t-unused"}),
    )
    assert (
        awconnect_setup.build_handoff_url("https://example.com/foo")
        == "https://example.com/foo"
    )
    assert called == []

    # First-party aitherium.com URL is upgraded via /identity/handoff
    monkeypatch.setattr(
        awconnect_setup,
        "_pair_daemon_request",
        lambda path, method="GET", body=None, timeout=30.0: (
            200,
            {"ticket": "t-up-1"},
        ),
    )
    upgraded = awconnect_setup.build_handoff_url("https://aitherium.com/os/")
    assert upgraded == (
        "https://api.aitherium.com/api/auth/local-handoff"
        "?ticket=t-up-1&return=https%3A%2F%2Faitherium.com%2Fos%2F"
    )

    # Daemon down / error fails soft and returns original URL
    monkeypatch.setattr(
        awconnect_setup,
        "_pair_daemon_request",
        lambda *a, **kw: (0, "unreachable"),
    )
    assert (
        awconnect_setup.build_handoff_url("https://aitherium.com/os/")
        == "https://aitherium.com/os/"
    )
