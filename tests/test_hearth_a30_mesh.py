"""Tests for HomeOS unified system + a30.sh web search and Headscale/Tailscale mesh helper."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

AWDK_ROOT = Path(__file__).resolve().parents[1]
if str(AWDK_ROOT) not in sys.path:
    sys.path.insert(0, str(AWDK_ROOT))

from adk.home import system_search as hs  # noqa: E402


def test_build_android_pair_uri_includes_headscale_and_hearth():
    uri = hs.build_android_pair_uri(
        "100.64.0.1",
        "HearthToken_123456",
        login_server="https://hs.aitherium.com",
        node="dgx-spark",
    )
    assert uri.startswith("aither://mesh?")
    assert "hub=https%3A%2F%2F100.64.0.1%3A9448" in uri
    assert "login_server=https%3A%2F%2Fhs.aitherium.com" in uri
    assert "hearth=1" in uri
    assert "token=HearthToken_123456" in uri


@pytest.mark.asyncio
async def test_unified_home_search_merges_system_mesh_and_a30sh():
    class _FakePlanner:
        def todo_list(self):
            return [{"text": "Buy Headscale router cable"}]

        def agenda(self, span):
            return [{"title": "HomeOS Beta Launch Review"}]

    fake_mesh = {
        "installed": True,
        "connected": True,
        "self_ip": "100.64.0.8",
        "hostname": "desktop",
        "login_server": "https://hs.aitherium.com",
        "peers": [
            {"hostname": "dgx-spark", "ip": "100.64.0.1", "online": True, "os": "linux"}
        ],
        "join_command": "tailscale up --login-server=https://hs.aitherium.com --accept-dns=true",
    }
    fake_web = json.dumps({
        "query": "HomeOS mesh",
        "provider": "a30.sh",
        "specialists_dispatched": ["hera", "vera"],
        "results": [
            {"title": "a30.sh Search", "url": "https://a30.sh/", "snippet": "12 specialists"}
        ],
    })

    with (
        patch.object(hs, "headscale_status", return_value=fake_mesh),
        patch("adk.builtin_tools.web_search", new=AsyncMock(return_value=fake_web)),
    ):
        res = await hs.unified_home_search("HomeOS mesh", planner=_FakePlanner(), limit=5)

    assert res["provider"] == "a30.sh"
    assert res["specialists_dispatched"] == ["hera", "vera"]
    assert len(res["web_results"]) == 1
    kinds = {h["kind"] for h in res["system_hits"]}
    assert "mesh_peer" in kinds


@pytest.mark.asyncio
async def test_unified_home_search_finds_real_planner_todos_and_events(tmp_path: Path):
    from datetime import datetime, timedelta

    from adk.home.planner import Planner

    planner = Planner(tmp_path)
    planner.add_todo("Buy milk", due="tomorrow")
    tomorrow = (datetime.now() + timedelta(days=1)).replace(
        hour=9, minute=0, second=0, microsecond=0
    )
    planner.add_event(tomorrow, "Dentist appointment", minutes=60)

    fake_mesh = {
        "installed": False,
        "connected": False,
        "self_ip": "",
        "hostname": "",
        "login_server": "https://hs.aitherium.com",
        "peers": [],
        "join_command": "",
    }
    with patch.object(hs, "headscale_status", return_value=fake_mesh):
        todo_res = await hs.unified_home_search("Buy milk", planner=planner, include_web=False)
        cal_res = await hs.unified_home_search("Dentist", planner=planner, include_web=False)

    assert any(
        h["kind"] == "hearth_todo" and "Buy milk" in h["title"] for h in todo_res["system_hits"]
    )
    assert any(
        h["kind"] == "hearth_event" and "Dentist" in h["title"] for h in cal_res["system_hits"]
    )
