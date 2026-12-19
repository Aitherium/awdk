"""Tests for awsh --gateway override precedence and interactive priority headers.

Covers:
- Wall #2: Explicit --gateway ALWAYS wins over shell.yaml offline/local defaults.
- Wall #3: Interactive Genesis / remote gateway requests stamp X-Priority: critical,
  X-Caller-Priority: 0, and "priority": "interactive", and fail fast with a clear
  diagnostic when queued with no response tokens.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from adk.shell import config as shell_config
from adk.shell.config import AitherConfig, apply_gateway_override, load_config
from adk.shell.genesis_client import (
    GenesisClient,
    GenesisTimeoutError,
    interactive_priority_headers,
)


def test_gateway_override_wins_over_shell_yaml_offline_and_local_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit --gateway must override shell.yaml offline:true and local api/llm URLs."""
    cfg_dir = tmp_path / ".aither"
    cfg_dir.mkdir()
    shell_yaml = cfg_dir / "shell.yaml"
    shell_yaml.write_text(
        "\n".join([
            "offline: true",
            "api_url: http://127.0.0.1:9001",
            "llm_url: https://127.0.0.1:8150/v1",
            "inference_mode: auto",
        ]) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(shell_config, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(shell_config, "CONFIG_FILE", cfg_dir / "config.yaml")
    monkeypatch.setattr(shell_config, "SHELL_CONFIG_FILE", shell_yaml)
    monkeypatch.setattr(shell_config, "PROJECT_CONFIG", tmp_path / ".aither.yaml")
    monkeypatch.setattr(shell_config, "PLUGINS_DIR", cfg_dir / "plugins")
    monkeypatch.setattr(shell_config, "PRIVATE_DIR", cfg_dir / "private")
    monkeypatch.delenv("AITHER_OFFLINE", raising=False)
    monkeypatch.delenv("AITHER_URL", raising=False)
    monkeypatch.delenv("AITHER_LLM_URL", raising=False)

    cfg = load_config()
    assert cfg.offline is True
    assert cfg.url == "http://127.0.0.1:9001"
    assert cfg.llm_url == "https://127.0.0.1:8150/v1"

    apply_gateway_override(cfg, "https://100.64.0.2:8001/", inference_mode="genesis")
    assert cfg.url == "https://100.64.0.2:8001"
    assert cfg.gateway_url == "https://100.64.0.2:8001"
    assert cfg.llm_url == "https://100.64.0.2:8001/v1"
    assert cfg.offline is False
    assert cfg.gateway_explicit is True
    assert cfg.inference_mode == "genesis"
    assert cfg.llm_backend == "genesis"


def test_env_aither_offline_zero_overrides_shell_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / ".aither"
    cfg_dir.mkdir()
    shell_yaml = cfg_dir / "shell.yaml"
    shell_yaml.write_text("offline: true\napi_url: http://127.0.0.1:9001\n", encoding="utf-8")

    monkeypatch.setattr(shell_config, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(shell_config, "CONFIG_FILE", cfg_dir / "config.yaml")
    monkeypatch.setattr(shell_config, "SHELL_CONFIG_FILE", shell_yaml)
    monkeypatch.setattr(shell_config, "PROJECT_CONFIG", tmp_path / ".aither.yaml")
    monkeypatch.setattr(shell_config, "PLUGINS_DIR", cfg_dir / "plugins")
    monkeypatch.setattr(shell_config, "PRIVATE_DIR", cfg_dir / "private")
    monkeypatch.setenv("AITHER_OFFLINE", "0")

    cfg = load_config()
    assert cfg.offline is False


def test_interactive_priority_headers_helper() -> None:
    assert interactive_priority_headers() == {
        "X-Priority": "critical",
        "X-Caller-Priority": "0",
    }
    assert interactive_priority_headers("interactive") == {
        "X-Priority": "critical",
        "X-Caller-Priority": "0",
    }
    assert interactive_priority_headers("background") == {}
    assert interactive_priority_headers("batch") == {}


@pytest.mark.asyncio
async def test_genesis_client_sends_interactive_priority_headers_and_body() -> None:
    captured: Dict[str, Any] = {}

    class _SSEStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'event: pipeline\ndata: {"step": "Answering (fast first pass)"}\n\n'
            yield b'event: answer\ndata: {"answer": "hello from mesh"}\n\n'
            yield b'event: complete\ndata: {"type": "complete"}\n\n'

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_SSEStream(),
        )

    client = GenesisClient(base_url="https://100.64.0.2:8001", max_retries=0)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        chunks: List[str] = []
        async for chunk in client.chat_stream("ping"):
            chunks.append(chunk)
        assert "".join(chunks) == "hello from mesh"
        assert captured["url"] == "https://100.64.0.2:8001/chat/stream"
        assert captured["headers"]["x-priority"] == "critical"
        assert captured["headers"]["x-caller-priority"] == "0"
        assert captured["body"]["priority"] == "interactive"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_genesis_client_fails_fast_when_queued_after_pipeline_banner() -> None:
    class _StalledStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'event: pipeline\ndata: {"step": "Answering (fast first pass)"}\n\n'
            # Simulate sitting queued behind priority=2 background wakes.
            await asyncio.sleep(5.0)
            yield b'event: answer\ndata: {"answer": "too late"}\n\n'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_StalledStream(),
        )

    client = GenesisClient(
        base_url="https://100.64.0.2:8001",
        max_retries=2,
        first_token_timeout=0.15,
    )
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(GenesisTimeoutError) as exc_info:
            async for _ in client.chat_stream("ping"):
                pass
        msg = str(exc_info.value)
        assert "100.64.0.2:8001" in msg
        assert "queued" in msg.lower()
        assert "X-Priority: critical" in msg
    finally:
        await client.close()
