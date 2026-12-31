"""Tests for a30.sh integration inside awdk builtin_tools.web_search."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

AWDK_ROOT = Path(__file__).resolve().parents[1]
if str(AWDK_ROOT) not in sys.path:
    sys.path.insert(0, str(AWDK_ROOT))

from adk import builtin_tools  # noqa: E402


@pytest.mark.asyncio
async def test_web_search_uses_a30sh_with_hmac_when_configured(monkeypatch):
    monkeypatch.delenv("ADK_SEARCH_URL", raising=False)
    monkeypatch.delenv("AITHER_SEARCH_URL", raising=False)
    monkeypatch.setenv("AWBEAM_EDGE_SIGNING_KEY", "awdk-a30-test-key")
    monkeypatch.setenv("ADK_A30_SH_URL", "https://a30.sh")

    captured = {}

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            captured["url"] = url
            captured["headers"] = headers or {}
            captured["json"] = json or {}
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "specialists_dispatched": ["vera"],
                    "results": [
                        {
                            "title": "awdk Docs",
                            "url": "https://a30.sh/docs/awdk",
                            "snippet": "Local-first agent kit.",
                            "specialist": "vera",
                        }
                    ],
                },
            )

    with patch.object(httpx, "AsyncClient", _FakeAsyncClient):
        raw = await builtin_tools.web_search("awdk agent kit", limit=3)

    data = json.loads(raw)
    assert data["provider"] == "a30.sh"
    assert data["specialists_dispatched"] == ["vera"]
    assert data["results"][0]["url"] == "https://a30.sh/docs/awdk"
    assert captured["url"] == "https://a30.sh/api/search"
    assert captured["headers"]["X-A30-Service"] == "awdk"
    assert len(captured["headers"]["X-A30-Sig"]) == 64
    assert captured["json"]["synthesize"] is False
