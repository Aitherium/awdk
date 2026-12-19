"""POST /flux/emit: a local client publishes to this node's own Flux.

The route forwards with the node's own credential, so the tests pin what may
leave the daemon (the `game.` namespace only, a small object, no reserved keys,
a per-minute cap) and that a missing Flux is a 503, never a substitute.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import adk.server as server
from adk.agent import AgentResponse, AitherAgent
from adk.server import _flux_emit_problem, _FluxEmitGate, create_app

GOOD = {
    "event_type": "game.yard.body_fall",
    "source": "darkmatter-demo",
    "data": {"name": "body.fall", "label": "Mara fell", "t": 12.5},
}


@pytest.fixture
def client():
    agent = MagicMock(spec=AitherAgent)
    agent.name = "test-agent"
    agent.chat = AsyncMock(return_value=AgentResponse(
        content="ok", model="m", tokens_used=1, session_id="s", tool_calls_made=[],
    ))
    return TestClient(create_app(agent=agent))


class _FakeFlux:
    """Stands in for httpx.AsyncClient: records the one forward it is asked for."""

    posts: list = []
    status = 200

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, headers=None):
        _FakeFlux.posts.append({"url": url, "json": json, "headers": headers or {}})
        response = MagicMock()
        response.status_code = _FakeFlux.status
        return response


@pytest.fixture
def flux(monkeypatch):
    _FakeFlux.posts = []
    _FakeFlux.status = 200

    async def base(_client, _service, _port):
        return "https://flux.test:8117"

    monkeypatch.setattr(server, "_resolve_operator_base", base)
    monkeypatch.setattr(server.httpx, "AsyncClient", _FakeFlux)
    monkeypatch.setenv("AITHER_INTERNAL_SECRET", "node-key-for-test")
    return _FakeFlux


class TestWhatMayLeave:
    def test_a_game_event_is_allowed(self):
        assert _flux_emit_problem(GOOD) is None

    @pytest.mark.parametrize("event_type", [
        "svc.u", "service.ready", "llm.p", "game", "game.", "GAME.yard", "game.yard fall",
        "sys.l", "xgame.yard", "game." + "a" * 64, 7, None,
    ])
    def test_only_the_game_namespace(self, event_type):
        assert _flux_emit_problem({**GOOD, "event_type": event_type}) == "event_type_not_allowed"

    @pytest.mark.parametrize("body,why", [
        ([GOOD], "body_not_object"),
        ({**GOOD, "priority": True}, "unknown_field"),
        ({**GOOD, "origin": "cross_node_relay"}, "unknown_field"),
        ({**GOOD, "source": "Dark Matter!"}, "bad_source"),
        ({**GOOD, "data": ["x"]}, "data_not_object"),
        ({**GOOD, "data": {"_original_event_type": "svc.u"}}, "reserved_key"),
        ({**GOOD, "data": {"label": "x" * 5000}}, "data_too_large"),
        ({**GOOD, "data": {"when": object()}}, "data_not_json"),
    ])
    def test_refusals(self, body, why):
        assert _flux_emit_problem(body) == why


class TestGate:
    def test_cap_holds_inside_a_minute_and_frees_after(self):
        gate = _FluxEmitGate(per_min=3)
        assert [gate.admit(t) for t in (0.0, 1.0, 2.0, 3.0)] == [True, True, True, False]
        assert gate.admit(59.9) is False
        assert gate.admit(60.5) is True


class TestRoute:
    def test_forwards_exactly_the_event_with_the_node_credential(self, client, flux):
        r = client.post("/flux/emit", json=GOOD)
        assert r.status_code == 200
        assert r.json() == {"success": True, "event_type": "game.yard.body_fall"}
        assert len(flux.posts) == 1
        sent = flux.posts[0]
        assert sent["url"] == "https://flux.test:8117/emit"
        assert sent["json"] == {**GOOD, "origin": "awdk_local"}
        assert sent["headers"] == {"X-Internal-Key": "node-key-for-test"}

    def test_a_refused_body_never_leaves_the_daemon(self, client, flux):
        r = client.post("/flux/emit", json={**GOOD, "event_type": "svc.u"})
        assert r.status_code == 400
        assert r.json() == {"error": "event_type_not_allowed"}
        assert flux.posts == []

    def test_unreadable_body_is_400(self, client, flux):
        r = client.post(
            "/flux/emit", content=b"{not json",
            headers={"content-type": "application/json"},
        )
        assert r.status_code == 400
        assert flux.posts == []

    def test_no_flux_is_503_not_a_substitute(self, client, flux, monkeypatch):
        async def none(_client, _service, _port):
            return None

        monkeypatch.setattr(server, "_resolve_operator_base", none)
        r = client.post("/flux/emit", json=GOOD)
        assert r.status_code == 503
        assert r.json() == {"error": "no_flux"}
        assert flux.posts == []

    def test_a_flux_that_refuses_is_503(self, client, flux):
        flux.status = 401
        r = client.post("/flux/emit", json=GOOD)
        assert r.status_code == 503
        assert r.json() == {"error": "no_flux", "status": 401}

    def test_rate_cap_answers_429(self, client, flux):
        codes = [client.post("/flux/emit", json=GOOD).status_code for _ in range(62)]
        assert codes[:60] == [200] * 60
        assert codes[60:] == [429, 429]
        assert len(flux.posts) == 60


class TestLocalCredential:
    """With the daemon's local credential required, the route is not an open door."""

    @pytest.fixture
    def guarded(self, monkeypatch, flux):
        monkeypatch.setenv("AITHER_LOCAL_AUTH", "required")
        agent = MagicMock(spec=AitherAgent)
        agent.name = "test-agent"
        app = create_app(agent=agent)
        return TestClient(app, client=("127.0.0.1", 50000), raise_server_exceptions=False)

    def test_no_credential_is_401_and_nothing_is_forwarded(self, guarded, flux):
        r = guarded.post("/flux/emit", json=GOOD)
        assert r.status_code == 401
        assert flux.posts == []

    def test_a_wrong_credential_is_401(self, guarded, flux):
        r = guarded.post("/flux/emit", json=GOOD, headers={"X-Aither-Local-Token": "nope"})
        assert r.status_code == 401
        assert flux.posts == []

    def test_the_local_token_opens_it(self, guarded, flux):
        from adk import local_auth

        token = local_auth.ensure_token()
        r = guarded.post("/flux/emit", json=GOOD, headers={"X-Aither-Local-Token": token})
        assert r.status_code == 200
        assert len(flux.posts) == 1
