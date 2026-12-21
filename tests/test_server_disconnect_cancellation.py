"""Real-Uvicorn disconnect cancellation and multi-turn forwarding tests."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import uvicorn

from adk.agent import AitherAgent
from adk.llm.base import LLMResponse
from adk.llm.openai_compat import OpenAIProvider
from adk.server import create_app


@pytest.fixture(autouse=True)
def _isolate_offline_settings_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests isolated from /root/.aither/ portal settings sync."""
    monkeypatch.setenv("AITHER_OFFLINE", "1")
    monkeypatch.setenv("AITHER_SETTINGS_SYNC", "false")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _StallingUpstream:
    """Raw TCP HTTP stub that reads one POST and stalls until upstream EOF."""

    def __init__(self) -> None:
        self.request_seen = asyncio.Event()
        self.eof_seen = asyncio.Event()
        self.eof_elapsed_s: float | None = None
        self.disconnect_t0: float | None = None
        self._server: asyncio.Server | None = None
        self.port: int = 0

    async def __aenter__(self) -> "_StallingUpstream":
        self._server = await asyncio.start_server(
            self._handle_conn, "127.0.0.1", 0
        )
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])
        return self

    async def __aexit__(self, *args) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_headers = await reader.readuntil(b"\r\n\r\n")
            content_len = 0
            for line in raw_headers.decode("latin1").split("\r\n"):
                if line.lower().startswith("content-length:"):
                    content_len = int(line.split(":", 1)[1].strip())
            if content_len > 0:
                await reader.readexactly(content_len)
            self.request_seen.set()
            while True:
                chunk = await reader.read(1)
                if chunk == b"":
                    if self.disconnect_t0 is not None:
                        self.eof_elapsed_s = time.monotonic() - self.disconnect_t0
                    self.eof_seen.set()
                    break
        except (asyncio.IncompleteReadError, ConnectionResetError, OSError):
            if self.disconnect_t0 is not None:
                self.eof_elapsed_s = time.monotonic() - self.disconnect_t0
            self.eof_seen.set()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


class _ProviderLLM:
    """Minimal LLM facade delegating to OpenAIProvider and tracking cancel."""

    def __init__(self, base_url: str) -> None:
        self.provider_name = "vllm"
        self.default_model = "stub-model"
        self._provider = OpenAIProvider(
            base_url=base_url,
            api_key="stub-key",
            default_model="stub-model",
            timeout=30.0,
        )
        self.cancelled = asyncio.Event()

    async def get_provider(self):
        return self._provider

    async def list_models(self):
        return [self.default_model]

    async def chat(self, messages, **kwargs):
        try:
            return await self._provider.chat(messages, **kwargs)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise

    async def chat_stream(self, messages, **kwargs):
        try:
            async for chunk in self._provider.chat_stream(messages, **kwargs):
                yield chunk
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


class _CancelTrackingAgent(AitherAgent):
    def __init__(self, llm: _ProviderLLM) -> None:
        super().__init__(name="aither", system_prompt="Be brief.", llm=llm, tools=[])
        self._tools._tools.clear()
        self._graph = None
        self._typed = None
        self._auto_neurons = None
        self._skills = None
        self.chat_cancelled = asyncio.Event()

    async def chat(self, message: str, history=None, session_id=None, **kwargs):
        try:
            return await super().chat(
                message, history=history, session_id=session_id, **kwargs
            )
        except asyncio.CancelledError:
            self.chat_cancelled.set()
            raise


@contextlib.asynccontextmanager
async def _run_uvicorn(app):
    port = _free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    task = asyncio.create_task(server.serve())
    deadline = time.monotonic() + 5.0
    while not server.started:
        if task.done():
            raise RuntimeError(f"uvicorn exited early: {task.exception()}")
        if time.monotonic() > deadline:
            raise TimeoutError("uvicorn failed to bind")
        await asyncio.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5.0)


@pytest.mark.asyncio
async def test_v1_nonstream_agent_chat_cancels_and_closes_upstream_on_disconnect(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))

    async with _StallingUpstream() as upstream:
        llm = _ProviderLLM(f"http://127.0.0.1:{upstream.port}/v1")
        agent = _CancelTrackingAgent(llm)
        app = create_app(agent=agent)

        async with _run_uvicorn(app) as base_url:
            async with httpx.AsyncClient() as client:
                post_task = asyncio.create_task(
                    client.post(
                        f"{base_url}/v1/chat/completions",
                        json={
                            "model": "stub-model",
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                        timeout=10.0,
                    )
                )
                await asyncio.wait_for(upstream.request_seen.wait(), timeout=5.0)
                upstream.disconnect_t0 = time.monotonic()
                post_task.cancel()
                await asyncio.gather(post_task, return_exceptions=True)

            await asyncio.wait_for(agent.chat_cancelled.wait(), timeout=1.5)
            await asyncio.wait_for(llm.cancelled.wait(), timeout=1.5)
            await asyncio.wait_for(upstream.eof_seen.wait(), timeout=1.5)
            assert upstream.request_seen.is_set()
            assert (upstream.eof_elapsed_s or 0.0) < 1.5


@pytest.mark.asyncio
async def test_v1_nonstream_plain_chat_cancels_and_closes_upstream_on_disconnect(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))

    async with _StallingUpstream() as upstream:
        llm = _ProviderLLM(f"http://127.0.0.1:{upstream.port}/v1")
        agent = _CancelTrackingAgent(llm)
        app = create_app(agent=agent)

        async with _run_uvicorn(app) as base_url:
            async with httpx.AsyncClient() as client:
                post_task = asyncio.create_task(
                    client.post(
                        f"{base_url}/v1/chat/completions",
                        json={
                            "model": "stub-model",
                            "plain": True,
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                        timeout=10.0,
                    )
                )
                await asyncio.wait_for(upstream.request_seen.wait(), timeout=5.0)
                upstream.disconnect_t0 = time.monotonic()
                post_task.cancel()
                await asyncio.gather(post_task, return_exceptions=True)

            await asyncio.wait_for(llm.cancelled.wait(), timeout=1.5)
            await asyncio.wait_for(upstream.eof_seen.wait(), timeout=1.5)
            assert upstream.request_seen.is_set()
            assert (upstream.eof_elapsed_s or 0.0) < 1.5


@pytest.mark.asyncio
@pytest.mark.parametrize("plain", [False, True])
async def test_v1_stream_cancels_and_closes_upstream_on_disconnect(
    monkeypatch, tmp_path, plain: bool
) -> None:
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))

    async with _StallingUpstream() as upstream:
        llm = _ProviderLLM(f"http://127.0.0.1:{upstream.port}/v1")
        agent = _CancelTrackingAgent(llm)
        app = create_app(agent=agent)

        async with _run_uvicorn(app) as base_url:
            async with httpx.AsyncClient() as client:
                async def _open_and_wait() -> None:
                    async with client.stream(
                        "POST",
                        f"{base_url}/v1/chat/completions",
                        json={
                            "model": "stub-model",
                            "plain": plain,
                            "stream": True,
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                        timeout=10.0,
                    ) as resp:
                        async for _ in resp.aiter_bytes():
                            pass

                stream_task = asyncio.create_task(_open_and_wait())
                await asyncio.wait_for(upstream.request_seen.wait(), timeout=5.0)
                upstream.disconnect_t0 = time.monotonic()
                stream_task.cancel()
                await asyncio.gather(stream_task, return_exceptions=True)

            await asyncio.wait_for(llm.cancelled.wait(), timeout=1.5)
            await asyncio.wait_for(upstream.eof_seen.wait(), timeout=1.5)
            assert upstream.request_seen.is_set()
            assert (upstream.eof_elapsed_s or 0.0) < 1.5


def test_v1_nonstream_forwards_normalized_multiturn_history_and_gen_params(
    monkeypatch, tmp_path
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))

    agent_calls: list[dict[str, Any]] = []
    llm_calls: list[dict[str, Any]] = []

    async def fake_agent_chat(message, **kwargs):
        agent_calls.append({"message": message, "kwargs": kwargs})
        return MagicMock(
            content="OK",
            model=kwargs.get("model") or "stub",
            finish_reason="stop",
            prompt_tokens=10,
            completion_tokens=2,
            tokens_used=12,
            tool_calls_made=[],
        )

    async def fake_llm_chat(messages, **kwargs):
        llm_calls.append({"messages": list(messages), "kwargs": kwargs})
        return LLMResponse(
            content="OK",
            model=kwargs.get("model") or "stub",
            prompt_tokens=10,
            completion_tokens=2,
            finish_reason="stop",
        )

    mock_agent = MagicMock(spec=AitherAgent)
    mock_agent.name = "aither"
    mock_agent.llm = MagicMock()
    mock_agent.llm.provider_name = "mock"
    mock_agent.llm.chat = AsyncMock(side_effect=fake_llm_chat)
    mock_agent.chat = AsyncMock(side_effect=fake_agent_chat)

    payload = {
        "model": "bonsai-selfhost",
        "max_tokens": 12,
        "temperature": 0.15,
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hi"},
            {"role": "system", "content": "Reply with OK."},
            {"role": "user", "content": "status?"},
        ],
    }

    client = TestClient(create_app(agent=mock_agent))
    r_agent = client.post("/v1/chat/completions", json=payload)
    assert r_agent.status_code == 200
    assert len(agent_calls) == 1
    assert agent_calls[0]["message"] == "status?"
    kw = agent_calls[0]["kwargs"]
    assert kw["model"] == "bonsai-selfhost"
    assert kw["max_tokens"] == 12
    assert kw["temperature"] == 0.15
    assert kw["history"] == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hi"},
        {"role": "user", "content": "Reply with OK."},
    ]

    r_plain = client.post("/v1/chat/completions", json={**payload, "plain": True})
    assert r_plain.status_code == 200
    assert len(llm_calls) == 1
    assert llm_calls[0]["kwargs"] == {
        "model": "bonsai-selfhost",
        "max_tokens": 12,
        "temperature": 0.15,
    }
    roles = [m.role for m in llm_calls[0]["messages"]]
    assert roles == ["system", "user", "assistant", "user", "user"]
    assert llm_calls[0]["messages"][3].content == "Reply with OK."


class _ToolStreamAgent(AitherAgent):
    """Agent with one dummy tool and local-only intent routing for /chat/stream tests."""

    def __init__(self, llm: _ProviderLLM) -> None:
        super().__init__(name="aither", system_prompt="Be brief.", llm=llm, tools=[])
        self._tools._tools.clear()

        def echo_ping(text: str) -> str:
            """Echo text."""
            return text

        self._tools.register(echo_ping)
        self._graph = None
        self._typed = None
        self._auto_neurons = None
        self._skills = None

    async def classify_intent(self, message: str, history=None, effort: int | None = None):
        return await super().classify_intent(
            message,
            history=history,
            effort=2 if effort is None else effort,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/chat/stream", "/stream", "/sessions/{session_id}/confirm"])
async def test_aitheros_stream_cancels_turn_closes_upstream_and_marks_abandoned(
    monkeypatch, tmp_path, endpoint: str
) -> None:
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_ADK_STATE_DIR", str(tmp_path / ".aither" / "adk"))
    monkeypatch.setenv("AITHER_TURN_JOURNAL", "1")
    monkeypatch.setenv("AITHER_ADK_SUPERVISOR", "0")
    import adk.approval as approval_mod
    monkeypatch.setattr(approval_mod, "_STORE", None)

    async with _StallingUpstream() as upstream:
        llm = _ProviderLLM(f"http://127.0.0.1:{upstream.port}/v1")
        agent = _ToolStreamAgent(llm)
        app = create_app(agent=agent)

        async with _run_uvicorn(app) as base_url:
            async with httpx.AsyncClient() as client:
                h_before = (await client.get(f"{base_url}/health")).json()
                prev_abandoned = int((h_before.get("turns") or {}).get("abandoned", 0))

                slug = endpoint.strip("/").replace("/", "-")
                slug = slug.replace("{", "").replace("}", "")
                sid = f"abort-{slug}"
                req_url = f"{base_url}{endpoint}"
                req_json: dict[str, Any] = {"message": "hi", "session_id": sid}
                if "{session_id}" in endpoint:
                    approval_mod.get_approval_store().put_pending(
                        sid,
                        user_message="hi",
                        agent="aither",
                        pending=[
                            {
                                "tool_use_id": "probe-1",
                                "tool": "send_probe_noop",
                                "args": {},
                            }
                        ],
                    )
                    req_url = f"{base_url}/sessions/{sid}/confirm"
                    req_json = {"decisions": [{"tool_use_id": "probe-1", "result": "deny"}]}

                async def _open_and_wait():
                    async with client.stream(
                        "POST",
                        req_url,
                        json=req_json,
                        timeout=10.0,
                    ) as resp:
                        assert resp.status_code == 200
                        async for _line in resp.aiter_lines():
                            pass

                stream_task = asyncio.create_task(_open_and_wait())
                await asyncio.wait_for(upstream.request_seen.wait(), timeout=5.0)
                upstream.disconnect_t0 = time.monotonic()
                stream_task.cancel()
                await asyncio.gather(stream_task, return_exceptions=True)

                await asyncio.wait_for(llm.cancelled.wait(), timeout=1.5)
                await asyncio.wait_for(upstream.eof_seen.wait(), timeout=1.5)
                assert (upstream.eof_elapsed_s or 0.0) < 1.5

                deadline = time.monotonic() + 2.0
                turns = {}
                while time.monotonic() < deadline:
                    h_after = (await client.get(f"{base_url}/health")).json()
                    turns = h_after.get("turns") or {}
                    if (
                        turns.get("open") == 0
                        and int(turns.get("abandoned", 0)) >= prev_abandoned + 1
                        and (turns.get("last") or {}).get("outcome") == "abandoned"
                    ):
                        break
                    await asyncio.sleep(0.05)

                assert turns.get("open") == 0, turns
                assert int(turns.get("abandoned", 0)) >= prev_abandoned + 1, turns
                assert (turns.get("last") or {}).get("session_id") == sid, turns
                assert (turns.get("last") or {}).get("outcome") == "abandoned", turns


@pytest.mark.asyncio
async def test_chat_stream_no_tools_cancels_and_closes_upstream_on_disconnect(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_ADK_SUPERVISOR", "0")

    async with _StallingUpstream() as upstream:
        llm = _ProviderLLM(f"http://127.0.0.1:{upstream.port}/v1")
        agent = _CancelTrackingAgent(llm)
        app = create_app(agent=agent)

        async with _run_uvicorn(app) as base_url:
            async with httpx.AsyncClient() as client:
                async def _open_and_wait():
                    async with client.stream(
                        "POST",
                        f"{base_url}/chat/stream",
                        json={"message": "hi", "session_id": "no-tools-abort"},
                        timeout=10.0,
                    ) as resp:
                        assert resp.status_code == 200
                        async for _line in resp.aiter_lines():
                            pass

                stream_task = asyncio.create_task(_open_and_wait())
                await asyncio.wait_for(upstream.request_seen.wait(), timeout=5.0)
                upstream.disconnect_t0 = time.monotonic()
                stream_task.cancel()
                await asyncio.gather(stream_task, return_exceptions=True)

            await asyncio.wait_for(llm.cancelled.wait(), timeout=1.5)
            await asyncio.wait_for(upstream.eof_seen.wait(), timeout=1.5)
            assert (upstream.eof_elapsed_s or 0.0) < 1.5


@pytest.mark.asyncio
async def test_chat_steer_cancel_while_connected_aborts_turn_cleanly(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_TURN_JOURNAL", "1")
    monkeypatch.setenv("AITHER_ADK_SUPERVISOR", "0")

    async with _StallingUpstream() as upstream:
        llm = _ProviderLLM(f"http://127.0.0.1:{upstream.port}/v1")
        agent = _ToolStreamAgent(llm)
        app = create_app(agent=agent)

        async with _run_uvicorn(app) as base_url:
            async with httpx.AsyncClient() as client:
                chunks: list[str] = []
                sid = "steer-cancel-session"

                async def _read_stream():
                    async with client.stream(
                        "POST",
                        f"{base_url}/chat/stream",
                        json={"message": "hi", "session_id": sid},
                        timeout=10.0,
                    ) as resp:
                        assert resp.status_code == 200
                        async for line in resp.aiter_lines():
                            if line:
                                chunks.append(line)

                stream_task = asyncio.create_task(_read_stream())
                await asyncio.wait_for(upstream.request_seen.wait(), timeout=5.0)
                steer_resp = await client.post(
                    f"{base_url}/chat/steer",
                    json={"session_id": sid, "action": "cancel"},
                )
                assert steer_resp.status_code == 200
                assert steer_resp.json()["cancelled"] is True
                await asyncio.wait_for(stream_task, timeout=3.0)
                await asyncio.wait_for(llm.cancelled.wait(), timeout=1.5)
                await asyncio.wait_for(upstream.eof_seen.wait(), timeout=1.5)

                joined = "\n".join(chunks)
                assert '"interrupted": true' in joined
                h_after = (await client.get(f"{base_url}/health")).json()
                turns = h_after.get("turns") or {}
                assert turns.get("open") == 0
                assert (turns.get("last") or {}).get("outcome") == "abandoned"
