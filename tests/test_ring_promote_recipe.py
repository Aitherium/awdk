"""Unit tests for the `ring-promote` Decision Card recipe and apply_answer HTTP steerback."""

from __future__ import annotations

import http.server
import json
from pathlib import Path
import sys
import threading

import pytest

AWDK_ROOT = Path(__file__).resolve().parents[1]
if str(AWDK_ROOT) not in sys.path:
    sys.path.insert(0, str(AWDK_ROOT))

from adk.decisions import card_recipes  # noqa: E402
from adk.decisions.store import DecisionStore  # noqa: E402


def test_ring_promote_recipe_invariants_and_entitlement() -> None:
    assert card_recipes.check_all() == []
    assert card_recipes.recipe_entitlement("ring-promote") == "fleet:promote"
    assert card_recipes.spawns_on("ring-promote", "approve") is True
    assert card_recipes.spawns_on("ring-promote", "deny") is False

    card = card_recipes.build_card(
        "ring-promote",
        {
            "source_ring": "staging",
            "target_ring": "prod",
            "promotion_id": "prom-1234",
            "ui_sha": "deadbeef",
            "tenants": "dgg,garg,vibe",
        },
    )
    assert card.default_key == "deny"
    assert card.dedupe_key == "fleet:ring-promote:staging:prod:prom-1234"
    assert card.urgency == "high"
    # Token must never be embedded in card recipe_vars
    assert "token" not in json.dumps(card.to_dict()).lower()


def test_ring_promote_apply_answer_deny_and_missing_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    card = card_recipes.build_card(
        "ring-promote",
        {"source_ring": "dev", "target_ring": "staging", "promotion_id": "prom-1"},
    )
    card.answer = "deny"
    ok, why = card_recipes.apply_answer(card)
    assert ok is True
    assert why == "no-op"

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_HARNESS_TOKEN", raising=False)
    card.answer = "approve"
    card.id = "d-notok"
    ok, why = card_recipes.apply_answer(card)
    assert ok is False
    assert "token missing" in why


def test_ring_promote_apply_answer_posts_http_and_bypasses_awrise_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            ln = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(ln).decode("utf-8"))
            calls.append({
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": body,
            })
            self.send_response(202)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true,"status":"running"}')

        def log_message(self, fmt: str, *args) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        token_file = tmp_path / ".aither" / "harness_token"
        token_file.parent.mkdir(parents=True, exist_ok=True)
        token_file.write_text("file-secret-token\n", encoding="utf-8")

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("AITHER_HARNESS_TOKEN", raising=False)
        monkeypatch.setenv("AITHER_HARNESS_URL", f"http://127.0.0.1:{srv.server_address[1]}")
        monkeypatch.setenv(card_recipes.BIN_ENV, str(tmp_path / "missing-awrise"))

        # Tampered transition on disk must fail closed with zero HTTP calls
        bad_card = card_recipes.build_card(
            "ring-promote",
            {"source_ring": "staging", "target_ring": "prod", "promotion_id": "prom-bad"},
        )
        bad_card.id = "d-bad"
        bad_card.answer = "approve"
        bad_card.recipe_vars = {**bad_card.recipe_vars, "target_ring": "dev"}
        ok_bad, why_bad = card_recipes.apply_answer(bad_card)
        assert ok_bad is False
        assert "invalid ring transition" in why_bad
        assert calls == []

        # Real store transition triggers apply_answer -> HTTP 202
        store = DecisionStore(tmp_path / "cards")
        created = store.create(
            card_recipes.build_card(
                "ring-promote",
                {"source_ring": "staging", "target_ring": "prod", "promotion_id": "prom-good"},
            )
        )
        answered = store.answer(created.id, "approve", via="pytest", deliver=False)
        assert answered.status == "answered"
        assert answered.answer == "approve"
        assert len(calls) == 1
        assert calls[0]["path"] == "/ops/fleet/promote-apply"
        assert calls[0]["auth"] == "Bearer file-secret-token"
        assert calls[0]["body"] == {
            "source": "staging",
            "target": "prod",
            "promotion_id": "prom-good",
            "card_id": created.id,
            "async": True,
        }
        assert any("Steerback" in n.text and "HTTP 202" in n.text for n in answered.notes)
    finally:
        srv.shutdown()
        srv.server_close()
