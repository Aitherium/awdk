"""Regression tests for decision notification routing (no auto-spawned Tk popups).

Pins the 2026-12-22 UX contract:
1. When ``awdesk`` (:47931 / configured bridge) is healthy OR on a standard
   desktop default, ``adk.decisions`` NEVER auto-spawns ``adk.decisions.popup``.
2. Decisions route into the shared store + live ``awdesk`` bridge refresh
   (without calling ``/console/open`` or stealing focus) + compact non-blocking
   ``notify-send`` desktop notification with summary and "Open in Decisions" hint.
3. Legacy ``adk.decisions.popup`` is strictly opt-in behind
   ``AITHER_DECISION_POPUP=1`` (or explicit ``adk decide ask --popup``).
4. Windows toast channel stays removed (DTOAST001).
"""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading

import pytest

from adk.decisions import cli as decisions_cli
from adk.decisions import delivery
from adk.decisions import notify as n
from adk.decisions.store import DecisionCard, DecisionOption, DecisionStore


@pytest.fixture(autouse=True)
def _clean_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AITHER_DECISIONS_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("AITHER_STEER_DIR", str(tmp_path / "steer"))
    monkeypatch.setenv("AITHER_QUIET", "0")
    monkeypatch.setenv("AWASK_GROUPING", "0")
    monkeypatch.setattr(n.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(n, "_bridge_url_cache", None)
    for var in (
        "AITHER_DECISION_POPUP",
        "AITHER_DECISIONS_POPUP",
        "AITHER_DECISIONS_TOAST",
        "AITHER_DECISIONS_WEBHOOK",
        "AWDESK_URL",
        "AITHERSHELL_AWDESK_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(n, "_webhook_post", lambda *a, **k: "no webhook configured")
    monkeypatch.setattr(n, "_relay_post", lambda *a, **k: "off: no relay configured")
    return tmp_path


def _sample_card(store: DecisionStore, *, urgency: str = "normal") -> DecisionCard:
    return store.create(
        DecisionCard(
            id="",
            title="Approve deployment cutover",
            summary="All smoke checks passed on awnix0.",
            kind="decision",
            urgency=urgency,
            default_key="hold",
            options=[
                DecisionOption(
                    key="ship",
                    label="Ship now",
                    consequence="cuts over live",
                    recommended=True,
                ),
                DecisionOption(key="hold", label="Hold", consequence="stays staged"),
            ],
        )
    )


def _start_mock_awdesk():
    """Spin up a minimal loopback HTTP server matching awdesk :47931 endpoints."""
    requests_seen: list[tuple[str, str]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            requests_seen.append(("GET", self.path))
            if self.path == "/health":
                body = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/decisions":
                body = json.dumps({"decisions": [], "count": 0, "waiting": 0}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):  # noqa: N802
            requests_seen.append(("POST", self.path))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}", requests_seen


def test_default_popup_disabled_even_with_display(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    assert n.popup_opted_in() is False
    assert n.popup_enabled() is False
    assert n.window_will_show() is False


def test_healthy_awdesk_http_bridge_routes_without_spawning_popup(tmp_path, monkeypatch):
    server, url, seen = _start_mock_awdesk()
    try:
        monkeypatch.setenv("AWDESK_URL", url)
        monkeypatch.setenv("DISPLAY", ":0")
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(
            n.shutil,
            "which",
            lambda bin_name: "/usr/bin/notify-send" if bin_name == "notify-send" else None,
        )

        spawned_popups: list[str] = []
        toasts: list[tuple[str, str, str]] = []
        monkeypatch.setattr(n, "open_card_window", lambda cid: spawned_popups.append(cid) or None)
        monkeypatch.setattr(
            n,
            "_linux_toast",
            lambda title, body, urgency="normal": toasts.append((title, body, urgency)) or None,
        )

        store = DecisionStore(tmp_path / "store")
        card = _sample_card(store)
        res = n.notify(card, store)

        assert spawned_popups == [], "must NEVER auto-spawn adk.decisions.popup when awdesk is live"
        assert "awdesk" in res.delivered
        assert "toast" in res.delivered
        assert "card window" not in res.delivered
        assert any("routed to awdesk" in s for s in res.skipped)
        # Verify awdesk bridge was queried non-intrusively (no /console/open focus steal!).
        assert ("GET", "/health") in seen
        assert ("GET", "/decisions") in seen
        assert not any(path == "/console/open" for _, path in seen)
        # Verify desktop notification carries summary + Open in Decisions hint.
        assert len(toasts) == 1
        title, body, _urgency = toasts[0]
        assert "Approve deployment cutover" in title
        assert "All smoke checks passed on awnix0." in body
        assert "Open in Decisions" in body
        assert card.id in body
    finally:
        server.shutdown()
        server.server_close()


def test_desktop_notifications_without_awdesk_never_auto_spawn_popup(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        n.shutil,
        "which",
        lambda bin_name: "/usr/bin/notify-send" if bin_name == "notify-send" else None,
    )
    monkeypatch.setattr(n, "desk_alive", lambda *a, **k: False)

    spawned_popups: list[str] = []
    toasts: list[tuple[str, str]] = []
    monkeypatch.setattr(n, "open_card_window", lambda cid: spawned_popups.append(cid) or None)
    monkeypatch.setattr(
        n,
        "_linux_toast",
        lambda title, body, urgency="normal": toasts.append((title, body)) or None,
    )

    store = DecisionStore(tmp_path / "store")
    card = _sample_card(store, urgency="high")
    res = delivery.deliver_on_raise(card, store)

    assert spawned_popups == []
    assert "toast" in res.delivered
    assert "card window" not in res.delivered
    assert res.ok is True  # toast counts as a strong push surface
    assert len(toasts) == 1 and "Open in Decisions" in toasts[0][1]


def test_explicit_env_opt_in_aither_decision_popup_still_works(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("AITHER_DECISION_POPUP", "1")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(n, "desk_alive", lambda *a, **k: False)
    monkeypatch.setattr(n, "native_toast", lambda *a, **k: "disabled in test")

    spawned_popups: list[str] = []
    monkeypatch.setattr(n, "open_card_window", lambda cid: spawned_popups.append(cid) or None)

    assert n.popup_opted_in() is True
    assert n.popup_enabled() is True

    store = DecisionStore(tmp_path / "store")
    card = _sample_card(store)
    res = n.notify(card, store)

    assert spawned_popups == [card.id]
    assert "card window" in res.delivered


def test_cli_ask_default_does_not_popup_and_explicit_popup_flag_opts_in(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(n, "desk_alive", lambda *a, **k: False)
    monkeypatch.setattr(n, "native_toast", lambda *a, **k: None)

    spawned: list[str] = []
    monkeypatch.setattr(n, "open_card_window", lambda cid: spawned.append(cid) or None)

    # 1. Default `adk decide ask` -> zero popup spawned
    rc1 = decisions_cli.main([
        "ask", "Default ask without popup",
        "--summary", "Check default routing",
        "--option", "y|Yes|proceed",
        "--option", "n|No|stop",
        "--default", "n",
        "--quiet",
    ])
    assert rc1 == 0
    assert spawned == []

    # 2. Explicit `adk decide ask --popup` -> spawns popup
    rc2 = decisions_cli.main([
        "ask", "Explicit popup ask",
        "--summary", "User requested Tk popup",
        "--option", "y|Yes|proceed",
        "--option", "n|No|stop",
        "--default", "n",
        "--popup",
        "--quiet",
    ])
    assert rc2 == 0
    assert len(spawned) == 1


def test_linux_toast_invokes_notify_send_cleanly_outside_pytest(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AITHER_NO_GUI_PROMPT", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")

    captured: list[list[str]] = []

    class _Done:
        returncode = 0
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured.append(list(cmd))
        assert kwargs.get("timeout", 0) <= 10
        return _Done()

    monkeypatch.setattr(subprocess, "run", fake_run)
    err = n._linux_toast(
        "Decision needed: Ship?", "All green\nOpen in Decisions (d-1234)", urgency="high"
    )
    assert err is None
    assert len(captured) == 1
    cmd = captured[0]
    assert cmd[0] == "notify-send"
    assert "-a" in cmd and "AitherOS Decisions" in cmd
    # high urgency uses normal notification level so Wayland daemons auto-dismiss
    assert cmd[cmd.index("-u") + 1] == "normal"
    assert "Open in Decisions (d-1234)" in cmd[-1]


def test_windows_toast_stays_removed_dtoast001(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("AITHER_DECISIONS_TOAST", "1")
    assert n.desktop_notifications_available() is False
    assert n.toast_enabled() is False
    err = n.native_toast("Decision needed", "Body")
    assert err and "removed" in err
