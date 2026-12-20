"""Unit tests for zero-touch A2A key unification, trust registry, health skill, and Tailnet card URL."""

from __future__ import annotations

import asyncio
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from adk import a2a_trust, mesh_discovery
from adk.a2a import A2AServer
from adk.a2a_client import invoke_skill_at_url, load_or_generate_keypair
from adk.a2a_identity import get_a2a_public_key


class TestA2AKeypairUnification:
    def test_node_aliases_share_canonical_a2a_identity(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AITHER_HOME", str(tmp_path))
        monkeypatch.delenv("AITHER_A2A_IDENTITY_DIR", raising=False)

        canonical = get_a2a_public_key()
        _, pub_aither = load_or_generate_keypair("aither")
        _, pub_cli = load_or_generate_keypair("cli")
        _, pub_client = load_or_generate_keypair("adk-client")

        assert pub_aither == canonical
        assert pub_cli == canonical
        assert pub_client == canonical

    def test_custom_named_agents_keep_distinct_keys(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AITHER_HOME", str(tmp_path))
        monkeypatch.delenv("AITHER_A2A_IDENTITY_DIR", raising=False)

        canonical = get_a2a_public_key()
        _, pub_a = load_or_generate_keypair("custom-peer-a")
        _, pub_b = load_or_generate_keypair("custom-peer-b")

        assert pub_a != pub_b
        assert pub_a != canonical
        assert pub_b != canonical


class TestA2AClientHeaders:
    def test_invoke_skill_at_url_sends_x_node_id_and_canonical_key(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AITHER_HOME", str(tmp_path))
        monkeypatch.delenv("AITHER_A2A_IDENTITY_DIR", raising=False)
        monkeypatch.setenv("AITHER_NODE_ID", "awnix0")

        captured: dict = {}

        async def _fake_post(url, content=None, headers=None):
            captured["url"] = url
            captured["headers"] = dict(headers or {})
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"jsonrpc": "2.0", "id": 1, "result": {"skill": "health", "output": {"status": "ok"}}}
            return resp

        fake_client = AsyncMock()
        fake_client.post = _fake_post
        fake_cm = MagicMock()
        fake_cm.__aenter__ = AsyncMock(return_value=fake_client)
        fake_cm.__aexit__ = AsyncMock(return_value=None)

        with patch("adk.a2a_client.httpx.AsyncClient", return_value=fake_cm):
            res = asyncio.run(invoke_skill_at_url("http://100.64.0.2:8099", "health", this_agent_name="cli"))

        assert res["output"] == {"status": "ok"}
        assert captured["headers"]["X-Node-ID"] == "awnix0"
        assert captured["headers"]["X-Public-Key"] == get_a2a_public_key()
        assert len(captured["headers"]["X-Signature"]) == 128


class TestA2ATrustRegistryUnion:
    def test_fetch_registry_trusted_keys_uses_agent_endpoints_when_fleet_empty(self, monkeypatch):
        good_pk = "c" * 64

        async def _empty_fleet(warnings):
            return []

        async def _fake_registry(warnings):
            return [
                types.SimpleNamespace(name="desktop-eg38v5f-adk", public_key=good_pk),
                types.SimpleNamespace(name="nokey", public_key=""),
            ]

        monkeypatch.setattr(mesh_discovery, "_fetch_a2a_fleet", _empty_fleet)
        monkeypatch.setattr(mesh_discovery, "_fetch_registry", _fake_registry)

        keys = asyncio.run(a2a_trust._fetch_registry_trusted_keys())
        assert keys == {good_pk}

    def test_fetch_registry_extracts_public_key(self):
        pk = "d" * 64
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "endpoints": [
                {
                    "name": "desktop-eg38v5f-adk",
                    "invoke_url": "http://100.64.0.2:8099",
                    "reach": "mesh",
                    "status": "online",
                    "public_key": pk,
                }
            ]
        }
        fake_resp.raise_for_status = MagicMock()
        fake_client = AsyncMock()
        fake_client.get = AsyncMock(return_value=fake_resp)
        fake_cm = MagicMock()
        fake_cm.__aenter__ = AsyncMock(return_value=fake_client)
        fake_cm.__aexit__ = AsyncMock(return_value=None)

        warnings: list[str] = []
        with (
            patch("adk.mesh_discovery._owner_token", return_value="tok"),
            patch("adk.mesh_discovery.load_saved_config", return_value={}),
            patch("adk.mesh_discovery.httpx.AsyncClient", return_value=fake_cm),
        ):
            refs = asyncio.run(mesh_discovery._fetch_registry(warnings))

        assert len(refs) == 1
        assert refs[0].public_key == pk


class TestA2AHealthSkillAndTailnetCard:
    def test_health_skill_requires_trust_and_returns_ok(self):
        fake_agent = types.SimpleNamespace(name="aither", _tools={})
        srv = A2AServer(agent=fake_agent, base_url="http://100.64.0.2:8099", server_name="aither")

        denied = asyncio.run(srv._handle_skills_invoke(1, {"skill": "health", "args": {}}, caller_trusted=False))
        assert "error" in denied
        assert denied["error"]["code"] == -32600

        ok = asyncio.run(srv._handle_skills_invoke(1, {"skill": "health", "args": {}}, caller_trusted=True))
        assert ok["result"]["skill"] == "health"
        assert ok["result"]["output"]["status"] == "ok"
        assert ok["result"]["output"]["url"] == "http://100.64.0.2:8099"

    def test_agent_card_advertises_tailnet_base_url(self):
        fake_tools = types.SimpleNamespace(get=lambda _k: None, list_tools=lambda: [])
        fake_agent = types.SimpleNamespace(name="aither", _tools=fake_tools, _a2a_public_key="e" * 64)
        srv = A2AServer(agent=fake_agent, base_url="http://100.64.0.2:8099", server_name="aither")
        card = srv.build_agent_card()
        assert card["url"] == "http://100.64.0.2:8099"
        urls = [i["url"] for i in card.get("interfaces", [])]
        assert "http://100.64.0.2:8099/a2a" in urls
        assert "http://100.64.0.2:8099/mcp" in urls


def test_local_auth_middleware_defers_a2a_to_ed25519_gate():
    """Verify server.py's AITHER_LOCAL_AUTH=required middleware allows signed /a2a
    (or /a2a under AITHER_A2A_REQUIRE_TRUST=true) to reach A2A's Ed25519 403 gate."""
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "adk" / "server.py").read_text(encoding="utf-8")
    assert 'request.url.path == "/a2a" and request.method == "POST"' in src
    assert "should_require_a2a_trust()" in src
