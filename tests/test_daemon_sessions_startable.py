"""``GET /sessions/startable``: what this machine can start, for the Agents app's Start.

``detect()`` reports a relay harness (aither, group) as installed unconditionally, so a
remote picker offered Aither on a box with no Genesis route and the first turn died
"Connection refused" (spark, 2026-10-19). Pinned here:
  - a relay harness is offered only when its relay answers; an uninstalled CLI never is
  - entitlement-gated harnesses follow the caller
  - the route is reachable with the LINK's scoped token (it is under /sessions), and is
    not swallowed by ``/sessions/{session_id}``
"""

from __future__ import annotations

import hashlib
import json

import pytest
from fastapi.testclient import TestClient

TOKEN = "root-bearer-for-tests-only"
LINK_TOKEN = "link-bearer-for-tests-only"

RELAY, CLI = "http-stream", "stream-json"
ROWS = [
    {"id": "claude", "label": "Claude Code", "transport": CLI, "installed": False},
    {"id": "aither", "label": "Aither (sovereign agent)", "transport": RELAY, "installed": True},
    {"id": "group", "label": "Group", "transport": RELAY, "installed": True},
    {"id": "awdk", "label": "awdk (local agent loop)", "transport": RELAY, "installed": True},
    {"id": "paid", "label": "Paid", "transport": CLI, "installed": True,
     "requires_entitlement": "harness:paid"},
]


def test_relay_harnesses_need_their_relay_and_uninstalled_clis_never_show():
    from adk.harnesses.daemon import startable_harnesses

    allow_all = lambda r: True  # noqa: E731
    def ids(may_drive, up):
        rows = startable_harnesses(ROWS, may_drive=may_drive, relay_ok=lambda hid: hid in up)
        return [h["id"] for h in rows]

    assert ids(allow_all, set()) == ["paid"]                  # no relay answers (spark)
    assert ids(allow_all, {"awdk"}) == ["awdk", "paid"]       # its own loop is up
    assert ids(allow_all, {"aither", "group", "awdk"}) == ["aither", "group", "awdk", "paid"]
    no_paid = lambda r: not r.get("requires_entitlement")  # noqa: E731
    assert ids(no_paid, {"awdk"}) == ["awdk"]
    first = startable_harnesses(ROWS, may_drive=allow_all, relay_ok=lambda hid: hid == "awdk")[0]
    assert first == {"id": "awdk", "label": "awdk (local agent loop)"}


def test_each_relay_harness_is_judged_by_its_own_target():
    from adk.harnesses import daemon
    from adk.harnesses.agents import ADK_URL, GENESIS_URL

    assert daemon._relay_base("awdk") == ADK_URL
    assert daemon._relay_base("aither") == daemon._relay_base("group") == GENESIS_URL


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AITHER_DECISIONS_DIR", str(tmp_path / "decisions"))
    monkeypatch.setenv("AITHER_STEER_DIR", str(tmp_path / "steer"))
    monkeypatch.setenv("AITHER_HARNESS_ROOMS_ROOT", str(tmp_path / "rooms"))
    monkeypatch.setenv("AITHER_HARNESS_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setenv("AITHER_STEER_DISPATCH_STATUS", str(tmp_path / "dispatch.json"))
    monkeypatch.setenv("AITHER_HARNESS_TOKEN", TOKEN)
    registry_path = tmp_path / "harness_tokens.json"
    monkeypatch.setenv("AITHER_HARNESS_PRINCIPALS", str(registry_path))

    import adk.harnesses.daemon as daemon
    from adk.harnesses import rooms as rooms_mod
    from adk.harnesses.manager import SessionManager

    monkeypatch.setattr(daemon, "PRINCIPALS_PATH", registry_path)
    monkeypatch.setattr(rooms_mod, "_registry", None)
    registry_path.write_text(json.dumps({
        hashlib.sha256(LINK_TOKEN.encode()).hexdigest(): {
            "principal": "node-link", "plan": "link", "paths": list(daemon.SCOPED_LINK_PATHS),
        },
    }), encoding="utf-8")
    rows = staticmethod(lambda with_version=False: [dict(r) for r in ROWS])
    monkeypatch.setattr(SessionManager, "harnesses", rows)
    monkeypatch.setattr(daemon, "_relay_reachable", lambda base, now=None: base == "http://loop")
    monkeypatch.setattr(
        daemon, "_relay_base", lambda hid: "http://loop" if hid == "awdk" else "http://g")
    app = daemon.create_app(manager=SessionManager(root=tmp_path / "sessions"), token=TOKEN)
    return TestClient(app)


def test_the_route_answers_the_link_token_and_is_not_a_session_id(client):
    r = client.get("/sessions/startable", headers={"Authorization": f"Bearer {LINK_TOKEN}"})
    assert r.status_code == 200, r.text
    # the link principal holds no entitlement: the gated harness is not offered to it
    assert [h["id"] for h in r.json()["harnesses"]] == ["awdk"]
    root = client.get("/sessions/startable", headers={"Authorization": f"Bearer {TOKEN}"})
    assert [h["id"] for h in root.json()["harnesses"]] == ["awdk", "paid"]
    assert client.get("/sessions/startable").status_code == 401


def test_sessions_profiles_and_agents_answer_the_link_token(client, monkeypatch):
    import adk.harnesses.daemon as daemon

    monkeypatch.setattr(
        daemon,
        "list_profiles",
        lambda: {
            "local-zeal": {
                "description": "Local AitherZeal",
                "transport": "http",
                "context_window": 131072,
                "model": "aitherzeal-35b",
            }
        },
    )
    monkeypatch.setattr(daemon, "local_profile_availability", lambda rows: rows)

    r_profiles = client.get("/sessions/profiles", headers={"Authorization": f"Bearer {LINK_TOKEN}"})
    assert r_profiles.status_code == 200, r_profiles.text
    profiles = r_profiles.json().get("profiles")
    assert isinstance(profiles, list) and [p["id"] for p in profiles] == ["local-zeal"]
    assert client.get("/sessions/profiles").status_code == 401

    r_agents = client.get("/sessions/agents", headers={"Authorization": f"Bearer {LINK_TOKEN}"})
    assert r_agents.status_code == 200, r_agents.text
    agents = r_agents.json().get("agents")
    assert isinstance(agents, list) and any(a.get("id") == "aither" for a in agents)
    assert client.get("/sessions/agents").status_code == 401


def test_sessions_voice_route_answers_link_and_root_tokens(client):
    r_link = client.post(
        "/sessions/voice-route",
        json={"text": "what's running?", "surface": "aithershell", "capture": "push-to-talk"},
        headers={"Authorization": f"Bearer {LINK_TOKEN}"},
    )
    assert r_link.status_code == 200, r_link.text
    body = r_link.json()
    assert body.get("kind") == "status"
    assert isinstance(body.get("spoken_reply"), str) and body["spoken_reply"]

    r_root = client.post(
        "/sessions/voice-route",
        json={"text": "what time is it?", "surface": "awnix-voice", "capture": "push-to-talk"},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert r_root.status_code == 200, r_root.text
    assert r_root.json().get("kind") == "delegate"

    assert client.post("/sessions/voice-route", json={"text": "what's running?"}).status_code == 401


def test_the_relay_probe_is_cached_and_a_refusal_is_false(monkeypatch):
    import adk.harnesses.daemon as daemon

    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise OSError("refused")

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr(daemon, "_relay_probes", {})
    assert daemon._relay_reachable("http://x", now=1000.0) is False
    assert daemon._relay_reachable("http://x", now=1010.0) is False
    assert len(calls) == 1
    assert daemon._relay_reachable("http://y", now=1010.0) is False   # its own probe
    assert len(calls) == 2


def test_resolve_default_harness_picks_startable_when_claude_missing():
    from adk.harnesses.daemon import resolve_default_harness

    allow_all = lambda r: True  # noqa: E731
    # Omitted harness (default "claude" not installed) resolves to startable relay
    hid, err = resolve_default_harness(
        "claude", explicit=False, rows=ROWS, may_drive=allow_all,
        relay_ok=lambda h: h == "awdk",
    )
    assert err == "" and hid == "awdk"

    # Defers `group` when a local single-agent harness is also startable
    rows_group_first = [
        {"id": "group", "label": "Group", "transport": RELAY, "installed": True},
        {"id": "aither", "label": "Aither", "transport": RELAY, "installed": True},
        {"id": "antigravity", "label": "Google Antigravity", "transport": CLI, "installed": True},
    ]
    hid, err = resolve_default_harness(
        "claude", explicit=False, rows=rows_group_first, may_drive=allow_all,
        relay_ok=lambda h: True,
    )
    assert err == "" and hid == "aither"

    # NEVER auto-route omitted/auto requests into non-local harnesses (antigravity/claude)
    rows_non_local_only = [
        {"id": "antigravity", "label": "Google Antigravity", "transport": CLI, "installed": True},
        {"id": "claude", "label": "Claude Code", "transport": CLI, "installed": True},
    ]
    hid, err = resolve_default_harness(
        "claude", explicit=False, rows=rows_non_local_only, may_drive=allow_all,
        relay_ok=lambda h: False,
    )
    assert hid == "" and "refusing to auto-route into non-local" in err

    # Explicit harness requests are honored unchanged
    hid, err = resolve_default_harness(
        "claude", explicit=True, rows=ROWS, may_drive=allow_all,
        relay_ok=lambda h: False,
    )
    assert err == "" and hid == "claude"

    # When nothing is startable, returns a clear error instead of a dead default
    no_paid = lambda r: not r.get("requires_entitlement")  # noqa: E731
    hid, err = resolve_default_harness(
        "claude", explicit=False, rows=ROWS, may_drive=no_paid,
        relay_ok=lambda h: False,
    )
    assert hid == "" and "no startable harness" in err


def test_post_sessions_omitted_harness_resolves_and_handles_unstartable_or_ro_fs(client, monkeypatch):
    import adk.harnesses.daemon as daemon
    from adk.harnesses import session as session_mod
    from adk.harnesses.manager import SessionManager

    monkeypatch.setattr(session_mod.HarnessSession, "start", lambda self: None)

    # 1. Exact awrise --executor session body (no `harness` key) resolves to startable `awdk`
    r = client.post(
        "/sessions",
        json={"cwd": "", "permission_mode": "default"},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["harness"] == "awdk"

    # 2. No startable harness -> crisp 400 JSON error (never 500)
    monkeypatch.setattr(daemon, "_relay_reachable", lambda base, now=None: False)
    only_uninstalled = staticmethod(lambda with_version=False: [
        {"id": "claude", "label": "Claude Code", "transport": CLI, "installed": False},
        {"id": "aither", "label": "Aither", "transport": RELAY, "installed": True},
    ])
    monkeypatch.setattr(SessionManager, "harnesses", only_uninstalled)
    r_none = client.post(
        "/sessions",
        json={"cwd": "", "permission_mode": "default"},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert r_none.status_code == 400, r_none.text
    assert "no startable harness" in r_none.json()["detail"]

    # 3. Read-only session storage OSError -> crisp 503 JSON error (never opaque 500)
    monkeypatch.setattr(
        SessionManager,
        "harnesses",
        staticmethod(lambda with_version=False: [
            {"id": "awdk", "label": "awdk", "transport": RELAY, "installed": True},
        ]),
    )
    monkeypatch.setattr(daemon, "_relay_reachable", lambda base, now=None: True)

    def ro_create(self, config, **kw):
        raise OSError(30, "Read-only file system", "/root/.aither/harness-sessions")

    monkeypatch.setattr(SessionManager, "create", ro_create)
    r_ro = client.post(
        "/sessions",
        json={"cwd": "", "permission_mode": "default"},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert r_ro.status_code == 503, r_ro.text
    assert "session storage unavailable" in r_ro.json()["detail"]
