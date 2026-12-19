"""Unit tests for adk.server CSRF Origin and Sec-Fetch-Site enforcement (GAP-14-3)."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from adk.agent import AitherAgent
from adk.config import Config
from adk.llm.base import LLMResponse
from adk.server import create_app


class _StubLLM:
    provider_name = "stub"
    default_model = "stub-model"

    async def list_models(self) -> list[str]:
        return ["stub-model"]

    async def chat(self, messages: Any, **_kw: Any) -> LLMResponse:
        return LLMResponse(
            content="ok-stub",
            model="stub-model",
            tokens_used=4,
            prompt_tokens=2,
            completion_tokens=2,
            finish_reason="stop",
        )


def test_csrf_middleware_rejects_originless_cross_site_and_preserves_allowed_origins(
    tmp_path, monkeypatch
) -> None:
    """GAP-14-3: originless Sec-Fetch-Site: cross-site is 403; allowed CORS origins & CLI pass."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_HOME", str(tmp_path / ".aither"))
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    monkeypatch.setenv("AITHER_OFFLINE", "0")
    monkeypatch.delenv("AITHER_LOCAL_TOKEN_FILE", raising=False)

    agent = AitherAgent(
        name="aither",
        llm=_StubLLM(),
        config=Config.from_env(),
        phonehome=False,
        builtin_tools=False,
        load_packs=False,
        user_mcp=False,
    )
    app = create_app(agent=agent, identity="aither")
    client = TestClient(app, client=("127.0.0.1", 50214), raise_server_exceptions=False)

    # Originless Sec-Fetch-Site: cross-site must be rejected before route handling.
    for path, body in (
        ("/cli/execute", {"command": "/help"}),
        ("/chat", {"message": "hi"}),
    ):
        r_cross = client.post(path, json=body, headers={"Sec-Fetch-Site": "cross-site"})
        assert r_cross.status_code == 403, (path, r_cross.status_code, r_cross.text)
        assert r_cross.json() == {"error": "cross-site request refused"}

        r_evil = client.post(path, json=body, headers={"Origin": "https://evil.example"})
        assert r_evil.status_code == 403, (path, r_evil.status_code, r_evil.text)
        assert r_evil.json() == {"error": "cross-origin request refused"}

    # Allowed first-party origins (including with Sec-Fetch-Site: cross-site)
    # and CLI callers succeed.
    for hdrs in (
        {"Origin": "https://aitherium.com", "Sec-Fetch-Site": "cross-site"},
        {"Origin": "https://portal.aitherium.com", "Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-origin"},
        {},
    ):
        r_ok = client.post("/chat", json={"message": "hello"}, headers=hdrs)
        assert r_ok.status_code == 200, (hdrs, r_ok.status_code, r_ok.text)
        assert r_ok.json()["response"] == "ok-stub"
