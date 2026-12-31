"""Tests for cross-mesh Decision Card relay UA/auth fallback and bidirectional Hub sync."""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

from adk.decisions import mesh_sync, relay_post
from adk.decisions.store import (
    DecisionCard,
    DecisionOption,
    DecisionSource,
    DecisionStore,
)


def _card(**over) -> DecisionCard:
    base = dict(
        id="",
        title="Publish native ArtCraft release?",
        summary="Staged 197 MB tarball ready.",
        kind="decision",
        urgency="high",
        default_key="pub_public",
        options=[
            DecisionOption(
                key="pub_public",
                label="Publish public",
                consequence="Auto-converges new nodes",
                recommended=True,
            ),
            DecisionOption(key="mesh_only", label="Mesh only", consequence="Skip GitHub Release"),
        ],
        source=DecisionSource(session_id="sess-mesh-1", agent="claude-code"),
    )
    base.update(over)
    return DecisionCard(**base)


def test_post_card_sends_user_agent_and_falls_back_to_auth_json(monkeypatch, tmp_path: Path):
    bearer = tmp_path / "session-bearer"
    bearer.write_text("stale-session-bearer\n", encoding="utf-8")
    auth_file = tmp_path / "auth.json"
    auth_payload = {
        "active_profile": "default",
        "profiles": {"default": {"access_token": "fresh-oidc-jwt"}},
    }
    auth_file.write_text(json.dumps(auth_payload), encoding="utf-8")
    monkeypatch.setenv("AITHER_DECISIONS_ROOM_URL", "https://relay.example/api/relay/v1")
    monkeypatch.delenv("AITHER_DECISIONS_ROOM_TOKEN", raising=False)
    monkeypatch.delenv("AWRELAY_TOKEN", raising=False)
    monkeypatch.setenv("AITHER_AUTH_FILE", str(auth_file))
    monkeypatch.setattr(relay_post, "_bearer_file", lambda: bearer)

    seen_auth: list[str] = []
    seen_ua: list[str] = []
    seen_urls: list[str] = []

    def opener(req: urllib.request.Request, timeout: float):
        seen_urls.append(req.full_url)
        seen_ua.append(req.get_header("User-agent") or "")
        auth = req.get_header("Authorization") or ""
        seen_auth.append(auth)
        if auth == "Bearer stale-session-bearer":
            return 403, '{"detail":"only the owner sessions post"}'
        return 200, '{"status":"posted"}'

    err = relay_post.post_card(_card(id="d-ua01"), opener=opener)
    assert err is None
    assert seen_urls == [
        "https://relay.example/api/relay/v1/decision-cards",
        "https://relay.example/api/relay/v1/decision-cards",
    ]
    assert all(ua == relay_post.RELAY_USER_AGENT for ua in seen_ua)
    assert seen_auth == ["Bearer stale-session-bearer", "Bearer fresh-oidc-jwt"]


def test_mesh_sync_bidirectional_push_pull_and_phone_answer(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("AITHER_DECISIONS_ORIGIN", "spoke-laptop")
    monkeypatch.setenv("AITHER_DECISIONS_HUB_URL", "https://hub.example/api/decisions")
    monkeypatch.setenv("AITHER_DECISIONS_HUB_TOKEN", "hub-bearer-xyz")
    monkeypatch.setenv("AITHER_DECISIONS_ROOM", "0")

    store = DecisionStore(tmp_path / "decisions")
    local_card = store.create(_card())

    hub_cards: dict[str, dict] = {
        "d-hub9": {
            "id": "d-hub9",
            "title": "Approve RTX 5090 model swap?",
            "summary": "Raised on desktop hub.",
            "kind": "decision",
            "urgency": "high",
            "status": "open",
            "default_key": "yes",
            "options": [
                {
                    "key": "yes",
                    "label": "Approve",
                    "consequence": "Swaps weights",
                    "recommended": True,
                },
                {"key": "no", "label": "Hold", "consequence": "Keep current"},
            ],
            "facts": ["VRAM headroom 32 GB"],
            "created_at": 1700000000.0,
        }
    }

    def hub_opener(req: urllib.request.Request, timeout: float):
        assert (req.get_header("User-agent") or "") == relay_post.RELAY_USER_AGENT
        assert req.get_header("Authorization") == "Bearer hub-bearer-xyz"
        url = req.full_url
        method = req.get_method()
        if method == "POST" and url.endswith("/raise"):
            body = json.loads(req.data.decode("utf-8"))
            hub_id = "d-hub1"
            hub_cards[hub_id] = {
                "id": hub_id,
                "title": body["title"],
                "summary": body["summary"],
                "kind": body["kind"],
                "urgency": body["urgency"],
                "status": "open",
                "default_key": body["default"],
                "options": body["options"],
                "facts": body["facts"],
                "dedupe_key": body["dedupe_key"],
            }
            return 200, json.dumps({"decision": hub_cards[hub_id]})
        if method == "GET" and "status=open" in url:
            opens = [c for c in hub_cards.values() if c["status"] == "open"]
            return 200, json.dumps({"decisions": opens, "count": len(opens)})
        if method == "GET" and "status=all" in url:
            return 200, json.dumps({"decisions": list(hub_cards.values()), "count": len(hub_cards)})
        if method == "POST" and "/d-hub9/answer" in url:
            body = json.loads(req.data.decode("utf-8"))
            hub_cards["d-hub9"]["status"] = "answered"
            hub_cards["d-hub9"]["answer"] = body["choice"]
            return 200, json.dumps({"decision": hub_cards["d-hub9"]})
        return 404, '{"detail":"not found"}'

    # Pass 1: pushes local_card UP to hub (d-hub1) and pulls hub's d-hub9 DOWN to spoke
    res1 = mesh_sync.sync_once(store=store, opener=hub_opener)
    assert res1["ok"] is True
    assert local_card.id in res1["pushed_new"]
    assert "d-hub9" in res1["pulled_mirrors"]
    assert store.get("d-hub9") is not None
    assert store.get("d-hub9").status == "open"

    # Simulate owner answering d-hub1 from PHONE, and answering d-hub9 locally on SPOKE
    hub_cards["d-hub1"]["status"] = "answered"
    hub_cards["d-hub1"]["answer"] = "pub_public"
    hub_cards["d-hub1"]["answered_via"] = "phone"
    store.answer("d-hub9", "yes", via="desk", deliver=False)

    # Pass 2: phone answer flows DOWN to local_card; spoke answer flows UP to hub d-hub9
    res2 = mesh_sync.sync_once(store=store, opener=hub_opener)
    assert res2["ok"] is True
    assert f"{local_card.id}<-d-hub1:pub_public" in res2["pulled_answers"]
    assert "d-hub9->d-hub9:yes" in res2["pushed_answers"]
    settled = store.get(local_card.id)
    assert settled is not None and settled.status == "answered" and settled.answer == "pub_public"
    assert hub_cards["d-hub9"]["status"] == "answered" and hub_cards["d-hub9"]["answer"] == "yes"
