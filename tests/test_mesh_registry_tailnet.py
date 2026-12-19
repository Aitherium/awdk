"""Unit tests for Tailnet-over-trycloudflare preference and dead tunnel handling."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from adk.cli import _resolve_up_reach
from adk.mesh_discovery import (
    AgentRef,
    _fetch_registry,
    _merge,
    detect_tailnet_overlay_ip,
    is_ephemeral_tunnel_url,
    is_tailnet_ip,
)


class TestTailnetHelpers:
    def test_is_tailnet_ip(self):
        assert is_tailnet_ip("100.64.0.2") is True
        assert is_tailnet_ip("100.127.255.254") is True
        assert is_tailnet_ip("192.168.1.10") is False
        assert is_tailnet_ip("127.0.0.1") is False
        assert is_tailnet_ip("10.0.0.1") is False
        assert is_tailnet_ip("not-an-ip") is False
        assert is_tailnet_ip("") is False

    def test_is_ephemeral_tunnel_url(self):
        assert is_ephemeral_tunnel_url("https://objects-tennessee-looked-feel.trycloudflare.com") is True
        assert is_ephemeral_tunnel_url("https://FOO.TRYCLOUDFLARE.COM/chat") is True
        assert is_ephemeral_tunnel_url("http://100.64.0.2:8099") is False
        assert is_ephemeral_tunnel_url("https://api.aitherium.com") is False
        assert is_ephemeral_tunnel_url("") is False

    def test_detect_tailnet_overlay_ip_prefers_env(self, monkeypatch):
        monkeypatch.setenv("AITHER_MESH_OVERLAY_IP", "100.64.0.42")
        assert detect_tailnet_overlay_ip() == "100.64.0.42"

    def test_detect_tailnet_overlay_ip_uses_serving_overlay(self, monkeypatch):
        monkeypatch.delenv("AITHER_MESH_OVERLAY_IP", raising=False)
        with patch("adk.mesh_lend.serving_overlay", return_value={
            "joined": True,
            "tailnet_ip": "100.64.0.2",
            "tailnet_ips": ["100.64.0.2"],
        }):
            assert detect_tailnet_overlay_ip() == "100.64.0.2"

    def test_detect_tailnet_overlay_ip_not_joined(self, monkeypatch):
        monkeypatch.delenv("AITHER_MESH_OVERLAY_IP", raising=False)
        with patch("adk.mesh_lend.serving_overlay", return_value={"joined": False, "tailnet_ip": ""}):
            assert detect_tailnet_overlay_ip() == ""


class TestResolveUpReach:
    def test_auto_prefers_mesh_when_tailnet_live(self):
        with patch("adk.mesh_discovery.detect_tailnet_overlay_ip", return_value="100.64.0.2"):
            assert _resolve_up_reach("auto") == ("mesh", "100.64.0.2")

    def test_auto_falls_back_to_tunnel_without_tailnet(self):
        with patch("adk.mesh_discovery.detect_tailnet_overlay_ip", return_value=""):
            assert _resolve_up_reach("auto") == ("tunnel", "")

    def test_explicit_tunnel_honored_even_on_tailnet(self):
        with patch("adk.mesh_discovery.detect_tailnet_overlay_ip", return_value="100.64.0.2"):
            assert _resolve_up_reach("tunnel") == ("tunnel", "")

    def test_explicit_mesh_autodetects_tailnet_ip(self):
        with patch("adk.mesh_discovery.detect_tailnet_overlay_ip", return_value="100.64.0.2"):
            assert _resolve_up_reach("mesh") == ("mesh", "100.64.0.2")


class TestDeadTunnelHandling:
    def test_fetch_registry_marks_dead_trycloudflare_unreachable(self):
        payload = {
            "endpoints": [
                {
                    "name": "stale-node",
                    "invoke_url": "https://dead-tunnel.trycloudflare.com",
                    "reach": "tunnel",
                    "status": "registered",
                },
                {
                    "name": "desktop-eg38v5f-adk",
                    "invoke_url": "http://100.64.0.2:8099",
                    "reach": "mesh",
                    "status": "online",
                },
            ]
        }
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = payload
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
            patch("adk.mesh_discovery._tunnel_dns_resolves", return_value=False),
        ):
            refs = asyncio.run(_fetch_registry(warnings))

        by_name = {r.name: r for r in refs}
        assert by_name["stale-node"].status == "unreachable"
        assert by_name["desktop-eg38v5f-adk"].status == "online"
        assert by_name["desktop-eg38v5f-adk"].reach == "mesh"

    def test_merge_does_not_clobber_live_mesh_with_dead_tunnel(self):
        live_local = [
            AgentRef(
                name="desktop-eg38v5f-adk",
                invoke_url="http://100.64.0.2:8099",
                reach="mesh",
                status="online",
                source="local",
            )
        ]
        dead_reg = [
            AgentRef(
                name="desktop-eg38v5f-adk",
                invoke_url="https://objects-tennessee-looked-feel.trycloudflare.com",
                reach="tunnel",
                status="unreachable",
                source="registry",
            )
        ]
        merged = _merge([], live_local, dead_reg)
        assert len(merged) == 1
        assert merged[0].invoke_url == "http://100.64.0.2:8099"
        assert merged[0].reach == "mesh"
        assert merged[0].status == "online"
