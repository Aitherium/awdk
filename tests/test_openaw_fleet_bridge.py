"""Tests for awdk openAW Fleet Bridge (heartbeat, Decision Cards, DAG dispatch, mail drain).

All outbound openAW and local loopback requests are mocked or bound strictly to
127.0.0.1 ephemeral sockets (zero external network traffic).
"""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import ssl
import stat
import threading
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple
from urllib.parse import urlsplit

import pytest

from adk import server as adk_server
from adk.decisions.store import DecisionStore
from adk.mesh_trusts import MeshValidationError, RedirectBlockedError
from adk.openaw_a2a_bridge import (
    OpenAWA2ABridge,
    load_mesh_bridges,
    run_daemon_bridge_loop,
    upsert_mesh_bridge,
)
from adk.openaw_fleet_bridge import (
    OpenAWFleetBridge,
    _local_tls_context,
    dispatch_dag_or_harness_task,
    dispatch_to_local_awsh,
    drain_workspace_mail_outbox,
    enroll_workspace_fleet_bridge,
    is_dag_or_harness_task,
    is_recipient_allowlisted,
    openaw_decision_dedupe_key,
    parse_openaw_decision_dedupe_key,
    send_fleet_heartbeat,
    sync_workspace_decisions,
    validate_workspace_slug,
)

TEST_BEARER = "openaw_pat_fleet_bridge_secret_777777"
TEST_HARNESS_TOKEN = "awsh_local_secret_token_555555"


def _write_auth_json(tmp_path: Path, token: str = TEST_BEARER) -> Path:
    auth_file = tmp_path / ".aither" / "auth.json"
    auth_file.parent.mkdir(parents=True, exist_ok=True)
    auth_file.write_text(
        json.dumps(
            {
                "version": 1,
                "active_profile": "idp.aitherium.com::tnt_demo",
                "profiles": {
                    "idp.aitherium.com::tnt_demo": {
                        "issuer": "https://idp.aitherium.com",
                        "access_token": token,
                        "kind": "session",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return auth_file


# ---------------------------------------------------------------------------
# 1. server.py local daemon URL resolution (no hardcoded :9001)
# ---------------------------------------------------------------------------


def test_server_resolves_openaw_bridge_daemon_url_via_daemon_endpoint(monkeypatch):
    monkeypatch.delenv("ADK_DAEMON_URL", raising=False)
    monkeypatch.setattr(
        "adk.daemon_endpoint.resolve_daemon_url",
        lambda: "http://127.0.0.1:8099",
    )
    assert (
        adk_server._resolve_openaw_bridge_daemon_url(SimpleNamespace(server_port=8080))
        == "http://127.0.0.1:8099"
    )

    # During early lifespan before bind, resolve_daemon_url() may return DEFAULT_URL;
    # fall back to config.server_port (e.g. 8099) rather than hardcoded :9001.
    monkeypatch.setattr(
        "adk.daemon_endpoint.resolve_daemon_url",
        lambda: "http://127.0.0.1:9001",
    )
    assert (
        adk_server._resolve_openaw_bridge_daemon_url(SimpleNamespace(server_port=8099))
        == "http://127.0.0.1:8099"
    )

    # Explicit ADK_DAEMON_URL always wins even if it matches DEFAULT_URL.
    monkeypatch.setenv("ADK_DAEMON_URL", "http://127.0.0.1:9001")
    assert (
        adk_server._resolve_openaw_bridge_daemon_url(SimpleNamespace(server_port=8099))
        == "http://127.0.0.1:9001"
    )


def test_server_openaw_bridge_block_has_no_hardcoded_9001():
    src = Path(adk_server.__file__).read_text(encoding="utf-8")
    idx = src.index("_run_openaw_bridge_loop")
    snippet = src[idx : idx + 600]
    assert "_resolve_openaw_bridge_daemon_url" in snippet
    assert "9001" not in snippet


# ---------------------------------------------------------------------------
# 2. Enrollment & mesh_bridges.json privacy / validation
# ---------------------------------------------------------------------------


def test_enroll_workspace_fleet_bridge_0600_and_zero_secrets(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    saved = enroll_workspace_fleet_bridge(
        "https://www.openaw.org",
        "w/aitherium-wesyn",
        host_name="DESKTOP-EG38V5F",
        aither_home=aither_home,
    )
    assert saved["workspace_slug"] == "aitherium-wesyn"
    assert saved["host_name"] == "DESKTOP-EG38V5F"
    assert saved["harness"] == "awdk"
    assert saved["mail_bridge"] is False
    assert saved["enabled"] is True

    bridges_file = aither_home / "mesh_bridges.json"
    assert bridges_file.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(bridges_file).st_mode) == 0o600

    # Injecting secret fields via upsert_mesh_bridge must strip them out completely.
    upsert_mesh_bridge(
        {
            "origin": "https://www.openaw.org",
            "workspace_slug": "aitherium-wesyn",
            "token": TEST_BEARER,
            "access_token": TEST_BEARER,
            "preauth_key": "hskey-secret-123456",
        },
        path=bridges_file,
    )
    raw = bridges_file.read_text(encoding="utf-8")
    assert TEST_BEARER not in raw
    assert "hskey-secret" not in raw
    assert len(load_mesh_bridges(path=bridges_file)) == 1


@pytest.mark.parametrize("bad_slug", ["", "../etc", "a/b", "has space", "-bad"])
def test_validate_workspace_slug_rejects_unsafe_inputs(bad_slug: str):
    with pytest.raises(MeshValidationError):
        validate_workspace_slug(bad_slug)


# ---------------------------------------------------------------------------
# 3. Live Fleet Heartbeat -> POST /api/workspaces/:slug/connections
# ---------------------------------------------------------------------------


def test_send_fleet_heartbeat_posts_host_gpu_awdk_awsh_readiness():
    calls: List[Tuple[str, str, Dict[str, str], Dict[str, Any]]] = []

    def fake_local(method, url, headers, body, timeout):
        if ":8099/health" in url:
            body_obj = {"status": "healthy", "version": "4.2.25", "agent": "aither"}
            return 200, json.dumps(body_obj).encode()
        if ":8362/health" in url:
            return 200, json.dumps(
                {"ok": True, "sessions": 3, "harnesses_installed": ["awsh", "awdk", "claude"]}
            ).encode()
        raise AssertionError(f"Unexpected local probe: {url}")

    def fake_remote(method, url, headers, body, timeout):
        parsed = json.loads(body.decode("utf-8")) if body else {}
        calls.append((method, url, dict(headers), parsed))
        return 201, json.dumps(
            {
                "ok": True,
                "connection": {
                    "id": "wca_live01",
                    "workspace_slug": "aitherium-wesyn",
                    "harness": parsed["harness"],
                    "host_name": parsed["host_name"],
                    "display_name": parsed["display_name"],
                    "status": parsed["status"],
                },
            }
        ).encode()

    res = send_fleet_heartbeat(
        "https://www.openaw.org",
        "aitherium-wesyn",
        token=TEST_BEARER,
        host_name="DESKTOP-EG38V5F",
        daemon_url="http://127.0.0.1:8099",
        harness_url="http://127.0.0.1:8362",
        transport=fake_remote,
        local_transport=fake_local,
        gpu_probe=lambda: [
            {"name": "NVIDIA GeForce RTX 5090", "memory_total_mib": 32607, "memory_free_mib": 9000}
        ],
    )

    assert res["ok"] is True
    assert res["connection"]["id"] == "wca_live01"
    assert len(calls) == 1
    method, url, headers, body = calls[0]
    assert method == "POST"
    assert url == "https://www.openaw.org/api/workspaces/aitherium-wesyn/connections"
    assert headers["Authorization"] == f"Bearer {TEST_BEARER}"
    assert headers["X-OpenAW-CSRF"] == "1"
    assert headers["Origin"] == "https://www.openaw.org"
    assert body["harness"] == "awdk"
    assert body["host_name"] == "DESKTOP-EG38V5F"
    assert len(body["display_name"]) <= 100
    assert "RTX 5090" in body["display_name"]
    assert "awdk+awsh" in body["display_name"]
    assert body["status"] == "active"
    assert body["readiness"]["awdk_ready"] is True
    assert body["readiness"]["awsh_ready"] is True
    assert body["readiness"]["awsh_sessions"] == 3
    assert body["readiness"]["gpus"][0]["memory_total_mib"] == 32607


def test_heartbeat_blocks_3xx_redirect_and_ssrf_origin():
    with pytest.raises(RedirectBlockedError):
        send_fleet_heartbeat(
            "https://www.openaw.org",
            "aitherium-wesyn",
            token=TEST_BEARER,
            readiness={"host_name": "box", "awdk_ready": True, "awsh_ready": False, "gpus": []},
            transport=lambda *_args: (302, b""),
        )

    with pytest.raises(MeshValidationError):
        send_fleet_heartbeat(
            "https://169.254.169.254",
            "aitherium-wesyn",
            token=TEST_BEARER,
            readiness={"host_name": "box", "awdk_ready": True, "awsh_ready": False, "gpus": []},
            transport=lambda *_args: (200, b"{}"),
        )


# ---------------------------------------------------------------------------
# 4. Two-Way Decision Card Bridge (openAW <-> adk.decisions)
# ---------------------------------------------------------------------------


def test_decision_card_two_way_sync_dedupe_and_resolve(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    decisions_dir = aither_home / "decisions"
    store = DecisionStore(decisions_dir)
    store.group_on_create = False
    state_file = aither_home / "openaw_fleet_state.json"

    notified_ids: List[str] = []
    resolve_posts: List[Tuple[str, Dict[str, Any]]] = []

    pending_remote = [
        {
            "id": "dec_dag_gate_01",
            "project_slug": "aitherium-wesyn",
            "source_kind": "a2a_dag",
            "source_id": "dag_77:deploy_gate",
            "agent_handle": "release-bot",
            "title": "Approve production deploy wave",
            "summary": "All verification tests passed; ready to deploy wave 2.",
            "proposed_action": {"dag_id": "dag_77", "node_id": "dn_2", "node_key": "deploy_gate"},
            "status": "pending",
        },
        {
            "id": "dec_other_ws_99",
            "project_slug": "other-workspace",
            "source_kind": "a2a_dag",
            "source_id": "dag_99:gate",
            "agent_handle": "rogue",
            "title": "Cross-workspace card must be ignored",
            "summary": "Should not cross workspace boundary.",
            "status": "pending",
        },
    ]

    def fake_transport(method, url, headers, body, timeout):
        assert headers["Authorization"] == f"Bearer {TEST_BEARER}"
        parts = urlsplit(url)
        if method == "GET" and parts.path == "/api/workspaces/aitherium-wesyn/decisions":
            assert parts.query == "status=pending"
            return 200, json.dumps({"ok": True, "decisions": pending_remote}).encode()
        if method == "POST" and parts.path.endswith("/resolve"):
            assert headers["X-OpenAW-CSRF"] == "1"
            payload = json.loads(body.decode("utf-8"))
            resolve_posts.append((parts.path, payload))
            return 200, json.dumps(
                {"ok": True, "execution_result": {"dag_resumed": True, "dag_status": "completed"}}
            ).encode()
        raise AssertionError(f"Unexpected call: {method} {url}")

    # Pass 1: Creates local card, notifies once, ignores cross-workspace card
    res1 = sync_workspace_decisions(
        "https://www.openaw.org",
        "aitherium-wesyn",
        token=TEST_BEARER,
        store=store,
        state_path=state_file,
        transport=fake_transport,
        decision_notifier=lambda c: notified_ids.append(c.id),
    )
    assert res1["ok"] is True
    assert len(res1["created"]) == 1
    assert res1["created"][0]["remote_card_id"] == "dec_dag_gate_01"
    assert res1["created"][0]["dedupe_key"] == "openaw:aitherium-wesyn:dec_dag_gate_01"
    assert len(notified_ids) == 1

    local_id = res1["created"][0]["local_card_id"]
    local_card = store.get(local_id)
    assert local_card is not None
    assert local_card.urgency == "high"
    assert local_card.default_key == "reject"
    assert [o.key for o in local_card.options] == ["approve", "reject"]

    # Pass 2: Same pending card is deduped (0 new cards, 0 duplicate notifications)
    res2 = sync_workspace_decisions(
        "https://www.openaw.org",
        "aitherium-wesyn",
        token=TEST_BEARER,
        store=store,
        state_path=state_file,
        transport=fake_transport,
        decision_notifier=lambda c: notified_ids.append(c.id),
    )
    assert len(res2["created"]) == 0
    assert len(res2["deduped"]) == 1
    assert len(notified_ids) == 1

    # Owner approves locally (e.g. via awdesk fairy / phone / Discord)
    store.answer(local_id, "approve", note="Ship it!", via="awdesk-fairy", deliver=False)

    # Pass 3: Immediately POSTs /resolve to auto-resume paused openAW DAG
    res3 = sync_workspace_decisions(
        "https://www.openaw.org",
        "aitherium-wesyn",
        token=TEST_BEARER,
        store=store,
        state_path=state_file,
        transport=fake_transport,
        decision_notifier=lambda c: notified_ids.append(c.id),
    )
    assert res3["ok"] is True
    assert len(res3["resolved"]) == 1
    assert res3["resolved"][0]["decision"] == "approve"
    assert res3["resolved"][0]["execution_result"]["dag_resumed"] is True
    assert resolve_posts == [
        (
            "/api/workspaces/aitherium-wesyn/decisions/dec_dag_gate_01/resolve",
            {"decision": "approve", "note": "Ship it!"},
        )
    ]
    assert state_file.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(state_file).st_mode) == 0o600
    assert TEST_BEARER not in state_file.read_text(encoding="utf-8")

    # Pass 4: Already synced -> never re-POSTs /resolve
    res4 = sync_workspace_decisions(
        "https://www.openaw.org",
        "aitherium-wesyn",
        token=TEST_BEARER,
        store=store,
        state_path=state_file,
        transport=fake_transport,
        decision_notifier=lambda c: notified_ids.append(c.id),
    )
    assert res4["resolved"] == []
    assert len(resolve_posts) == 1


def test_decision_card_409_already_resolved_and_workspace_isolation(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    store = DecisionStore(aither_home / "decisions")
    store.group_on_create = False
    state_file = aither_home / "openaw_fleet_state.json"

    # Seed two answered local cards from two different workspaces
    from adk.decisions.store import DecisionCard, DecisionOption

    for slug, cid in (("alpha", "dec_a1"), ("beta", "dec_b1")):
        card = store.create(
            DecisionCard(
                id="",
                title=f"[openAW w/{slug}] Check {cid}",
                options=[
                    DecisionOption(key="approve", label="Approve"),
                    DecisionOption(key="reject", label="Reject"),
                ],
                default_key="reject",
                dedupe_key=openaw_decision_dedupe_key(slug, cid),
            )
        )
        store.answer(card.id, "reject", note="No", via="discord", deliver=False)

    seen_paths: List[str] = []

    def fake_transport(method, url, headers, body, timeout):
        path = urlsplit(url).path
        seen_paths.append(f"{method} {path}")
        if method == "GET":
            return 200, json.dumps({"ok": True, "decisions": []}).encode()
        if method == "POST":
            return 409, json.dumps({"ok": False, "error": "already_resolved"}).encode()
        raise AssertionError(url)

    res = sync_workspace_decisions(
        "https://www.openaw.org",
        "alpha",
        token=TEST_BEARER,
        store=store,
        state_path=state_file,
        transport=fake_transport,
        notify_on_raise=False,
    )
    assert res["ok"] is True
    # Only workspace alpha's card was sent; workspace beta's card was strictly isolated
    assert seen_paths == [
        "GET /api/workspaces/alpha/decisions",
        "POST /api/workspaces/alpha/decisions/dec_a1/resolve",
    ]
    assert parse_openaw_decision_dedupe_key("openaw:alpha:dec_a1") == ("alpha", "dec_a1")
    assert parse_openaw_decision_dedupe_key("not-openaw:alpha:dec_a1") is None


# ---------------------------------------------------------------------------
# 5. DAG -> Local Harness Dispatch (awsh :8362 & awdk :8099)
# ---------------------------------------------------------------------------


def test_openaw_a2a_bridge_routes_awsh_runner_task_and_patches_completion(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    auth_file = _write_auth_json(tmp_path, TEST_BEARER)
    (aither_home / "harness_token").write_text(TEST_HARNESS_TOKEN + "\n", encoding="utf-8")
    bridges_file = aither_home / "mesh_bridges.json"
    enroll_workspace_fleet_bridge(
        "https://www.openaw.org",
        "aitherium-wesyn",
        aither_home=aither_home,
    )

    remote_patches: List[Dict[str, Any]] = []
    awsh_requests: List[Tuple[str, Dict[str, str], Dict[str, Any]]] = []

    def fake_remote(method, url, headers, body, timeout):
        parts = urlsplit(url)
        if method == "GET" and parts.path == "/api/mesh/a2a/tasks":
            return 200, json.dumps(
                {
                    "ok": True,
                    "tasks": [
                        {
                            "id": "tsk_dagawsh01",
                            "workspace_slug": "aitherium-wesyn",
                            "caller_login": "orchestrator",
                            "status": {"state": "submitted"},
                            "metadata": {
                                "dag_id": "dag_wave1",
                                "node_key": "audit_repo",
                                "runner": "awsh",
                            },
                            "history": [
                                {
                                    "role": "user",
                                    "parts": [{"type": "text", "text": "Run local repo check"}],
                                }
                            ],
                        }
                    ],
                }
            ).encode()
        if method == "PATCH" and parts.path == "/api/mesh/a2a/tasks/tsk_dagawsh01":
            remote_patches.append(json.loads(body.decode("utf-8")))
            return 200, json.dumps({"ok": True}).encode()
        raise AssertionError(f"Unexpected remote call: {method} {url}")

    def fake_local_awsh(method, url, headers, body, timeout):
        parsed = json.loads(body.decode("utf-8"))
        awsh_requests.append((url, dict(headers), parsed))
        return 200, json.dumps(
            {
                "jsonrpc": "2.0",
                "id": parsed["id"],
                "result": {
                    "message": {
                        "role": "agent",
                        "parts": [{"type": "text", "text": "awsh audit green (0 issues)"}],
                    },
                    "artifacts": [
                        {"name": "audit.json", "parts": [{"type": "text", "text": "ok"}]}
                    ],
                },
            }
        ).encode()

    bridge = OpenAWA2ABridge(
        bridges_path=bridges_file,
        aither_home=aither_home,
        auth_path=auth_file,
        harness_url="http://127.0.0.1:8362",
        transport=fake_remote,
        local_transport=fake_local_awsh,
        env={},
    )
    summary = bridge.poll_once()

    assert summary["ok"] is True
    assert summary["processed"] == [
        {"task_id": "tsk_dagawsh01", "trust_id": "", "state": "completed"}
    ]
    assert len(awsh_requests) == 1
    awsh_url, awsh_headers, awsh_body = awsh_requests[0]
    assert awsh_url == "http://127.0.0.1:8362/a2a"
    assert awsh_headers["Authorization"] == f"Bearer {TEST_HARNESS_TOKEN}"
    assert awsh_body["method"] == "tasks/send"
    sent_text = awsh_body["params"]["message"]["parts"][0]["text"]
    assert "UNTRUSTED PEER A2A TASK" in sent_text
    assert "DAG ID: dag_wave1" in sent_text
    assert "Node Key: audit_repo" in sent_text
    assert "Run local repo check" in sent_text

    assert remote_patches[0] == {"state": "working"}
    assert remote_patches[1]["state"] == "completed"
    assert remote_patches[1]["reply"] == "awsh audit green (0 issues)"
    assert len(remote_patches[1]["artifacts"]) == 1


def test_dag_task_routes_to_loopback_awdk_and_falls_back_to_awsh_when_awdk_down():
    dag_task = {
        "id": "tsk_dag0002",
        "workspace_slug": "aitherium-wesyn",
        "caller_login": "coordinator",
        "metadata": {"dag_id": "dag_42", "node_key": "synthesize"},
        "history": [{"role": "user", "parts": [{"type": "text", "text": "Synthesize report"}]}],
    }
    assert is_dag_or_harness_task(dag_task) is True
    assert is_dag_or_harness_task({"id": "tsk_plain", "metadata": {}}) is False

    # Case 1: Live loopback awdk HTTPServer receives framed DAG prompt
    received: Dict[str, Any] = {}

    class _AwdkHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            received["path"] = self.path
            received["body"] = json.loads(self.rfile.read(n).decode("utf-8"))
            out = json.dumps({"response": "DAG node synthesis complete", "artifacts": []}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *_args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _AwdkHandler)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        res = dispatch_dag_or_harness_task(
            dag_task,
            "",
            origin="https://www.openaw.org",
            daemon_url=f"http://127.0.0.1:{port}",
            harness_url="http://127.0.0.1:8362",
        )
        assert res["runner"] == "awdk"
        assert res["reply"] == "DAG node synthesis complete"
        assert received["path"] == "/chat"
        assert "UNTRUSTED PEER A2A TASK" in received["body"]["message"]
        assert "DAG ID: dag_42" in received["body"]["message"]
    finally:
        server.shutdown()
        server.server_close()

    # Case 2: awdk unreachable (closed port) -> falls back to local awsh
    res_fb = dispatch_dag_or_harness_task(
        dag_task,
        "",
        origin="https://www.openaw.org",
        daemon_url=f"http://127.0.0.1:{port}",
        harness_url="http://127.0.0.1:8362",
        harness_token=TEST_HARNESS_TOKEN,
        local_transport=lambda m, u, h, b, t: (
            200,
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": "1",
                    "result": {
                        "message": {"parts": [{"type": "text", "text": "Fallback awsh ok"}]}
                    },
                }
            ).encode(),
        ),
    )
    assert res_fb["runner"] == "awsh"
    assert res_fb["reply"] == "Fallback awsh ok"


def test_awsh_dispatch_blocks_non_loopback_and_redirects():
    with pytest.raises(MeshValidationError):
        dispatch_to_local_awsh(
            {"id": "tsk_bad1"},
            "hello",
            harness_url="https://evil.example:8362",
        )

    with pytest.raises(RedirectBlockedError):
        dispatch_to_local_awsh(
            {"id": "tsk_redir1"},
            "hello",
            harness_url="http://127.0.0.1:8362",
            local_transport=lambda *_args: (302, b""),
        )


# ---------------------------------------------------------------------------
# 6. Opt-in AitherMail Outbox Drain (allowlist, TLS, ack, transient retry)
# ---------------------------------------------------------------------------


def test_mail_allowlist_rules_and_header_injection_blocking():
    allow = ["@aitherium.com", "vip@partner.org"]
    assert is_recipient_allowlisted("david@aitherium.com", allow) is True
    assert is_recipient_allowlisted("VIP@Partner.org", allow) is True
    assert is_recipient_allowlisted("attacker@evil.com", allow) is False
    assert is_recipient_allowlisted("spoof@evil-aitherium.com", allow) is False
    assert is_recipient_allowlisted("david@aitherium.com\r\nBcc: x@evil.com", allow) is False
    assert is_recipient_allowlisted("david@aitherium.com", []) is False


def test_mail_outbox_drain_strict_allowlist_and_ack():
    acks: List[Tuple[str, Dict[str, Any]]] = []
    mail_sends: List[Tuple[str, Dict[str, Any]]] = []

    outbox_messages = [
        {
            "id": "msg_ok_01",
            "project_slug": "aitherium-wesyn",
            "from_addr": "ops@aitherium.com",
            "to_addrs": "david@aitherium.com",
            "subject": "Weekly digest\r\nX-Injected: bad",
            "body_text": "All systems sovereign.",
            "in_reply_to": "",
            "delivery_status": "queued_aithermail_bridge",
        },
        {
            "id": "msg_blocked_02",
            "project_slug": "aitherium-wesyn",
            "from_addr": "ops@aitherium.com",
            "to_addrs": "exfil@attacker.invalid",
            "subject": "Exfil attempt",
            "body_text": "Should never leave host.",
            "delivery_status": "queued_aithermail_bridge",
        },
        {
            "id": "msg_cross_ws_03",
            "project_slug": "other-tenant",
            "from_addr": "ops@aitherium.com",
            "to_addrs": "david@aitherium.com",
            "subject": "Cross tenant",
            "body_text": "Should be skipped.",
            "delivery_status": "queued_aithermail_bridge",
        },
    ]

    def fake_remote(method, url, headers, body, timeout):
        parts = urlsplit(url)
        if method == "GET" and parts.path == "/api/workspaces/aitherium-wesyn/fleet/mail/outbox":
            return 200, json.dumps(
                {
                    "ok": True,
                    "workspace_slug": "aitherium-wesyn",
                    "mail_bridge_enabled": True,
                    "count": len(outbox_messages),
                    "messages": outbox_messages,
                }
            ).encode()
        if method == "POST" and "/fleet/mail/outbox/" in parts.path and parts.path.endswith("/ack"):
            acks.append((parts.path, json.loads(body.decode("utf-8"))))
            return 200, json.dumps({"ok": True}).encode()
        raise AssertionError(f"Unexpected remote call: {method} {url}")

    def fake_aithermail(method, url, headers, body, timeout):
        payload = json.loads(body.decode("utf-8"))
        mail_sends.append((url, payload))
        return 200, json.dumps(
            {"status": "sent", "id": "am_local_900", "delivered_to": ["email", "inbox"]}
        ).encode()

    # Empty allowlist fails closed before making ANY outbound call
    blocked = drain_workspace_mail_outbox(
        "https://www.openaw.org",
        "aitherium-wesyn",
        token=TEST_BEARER,
        mail_allowlist=[],
        env={},
        transport=fake_remote,
        mail_transport=fake_aithermail,
    )
    assert blocked["blocked_reason"] == "mail_allowlist_required"
    assert mail_sends == []
    assert acks == []

    # With strict allowlist: only allowed recipient relays; blocked recipient ACKs failed
    res = drain_workspace_mail_outbox(
        "https://www.openaw.org",
        "aitherium-wesyn",
        token=TEST_BEARER,
        mail_allowlist=["@aitherium.com"],
        aithermail_url="https://127.0.0.1:8205",
        env={},
        transport=fake_remote,
        mail_transport=fake_aithermail,
    )
    assert res["ok"] is True
    assert len(mail_sends) == 1
    assert mail_sends[0][0] == "https://127.0.0.1:8205/mail/send"
    assert mail_sends[0][1]["to"] == "david@aitherium.com"
    assert "\r" not in mail_sends[0][1]["subject"]
    assert "\n" not in mail_sends[0][1]["subject"]

    assert len(res["delivered"]) == 1
    assert res["delivered"][0]["message_id"] == "msg_ok_01"
    assert res["delivered"][0]["provider_message_id"] == "am_local_900"
    assert len(res["failed"]) == 1
    assert res["failed"][0]["message_id"] == "msg_blocked_02"
    assert len(res["skipped"]) == 1
    assert res["skipped"][0]["reason"] == "cross_workspace_mismatch"

    assert acks == [
        (
            "/api/workspaces/aitherium-wesyn/fleet/mail/outbox/msg_ok_01/ack",
            {"status": "delivered_aithermail", "provider_message_id": "am_local_900"},
        ),
        (
            "/api/workspaces/aitherium-wesyn/fleet/mail/outbox/msg_blocked_02/ack",
            {"status": "failed", "error": "recipient_not_allowlisted: exfil@attacker.invalid"},
        ),
    ]


def test_mail_outbox_transient_error_leaves_queued_and_tls_verifies():
    acks: List[str] = []

    def fake_remote(method, url, headers, body, timeout):
        if method == "GET":
            return 200, json.dumps(
                {
                    "ok": True,
                    "mail_bridge_enabled": True,
                    "messages": [
                        {
                            "id": "msg_retry_01",
                            "to_addrs": "david@aitherium.com",
                            "subject": "Retry me",
                            "body_text": "Temporary outage",
                        }
                    ],
                }
            ).encode()
        acks.append(url)
        return 200, b'{"ok": true}'

    def offline_mail(*_args):
        raise urllib.error.URLError("connection refused")

    res = drain_workspace_mail_outbox(
        "https://www.openaw.org",
        "aitherium-wesyn",
        token=TEST_BEARER,
        mail_allowlist=["@aitherium.com"],
        env={},
        transport=fake_remote,
        mail_transport=offline_mail,
    )
    assert res["ok"] is False
    assert res["errors"][0]["transient"] is True
    assert acks == []

    # Non-loopback AitherMail URL is strictly refused
    with pytest.raises(MeshValidationError):
        drain_workspace_mail_outbox(
            "https://www.openaw.org",
            "aitherium-wesyn",
            token=TEST_BEARER,
            mail_allowlist=["@aitherium.com"],
            aithermail_url="https://mail.evil.example:8205",
            env={},
            transport=fake_remote,
        )

    # Local TLS context keeps strict certificate verification (never CERT_NONE)
    ctx = _local_tls_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED


# ---------------------------------------------------------------------------
# 7. OpenAWFleetBridge orchestrator & run_daemon_bridge_loop wiring
# ---------------------------------------------------------------------------


def test_fleet_bridge_tick_is_opt_in_for_mail_and_throttles_heartbeats(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    auth_file = _write_auth_json(tmp_path, TEST_BEARER)
    enroll_workspace_fleet_bridge(
        "https://www.openaw.org",
        "aitherium-wesyn",
        host_name="DESKTOP-EG38V5F",
        mail_bridge=False,
        aither_home=aither_home,
    )

    seen_paths: List[str] = []

    def fake_remote(method, url, headers, body, timeout):
        path = urlsplit(url).path
        seen_paths.append(f"{method} {path}")
        if path.endswith("/connections"):
            return 201, json.dumps({"ok": True, "connection": {"id": "wca_1"}}).encode()
        if path.endswith("/decisions"):
            return 200, json.dumps({"ok": True, "decisions": []}).encode()
        raise AssertionError(f"Mail outbox must NOT be polled when mail_bridge=False: {url}")

    fleet = OpenAWFleetBridge(
        aither_home=aither_home,
        auth_path=auth_file,
        decisions_dir=aither_home / "decisions",
        daemon_url="http://127.0.0.1:8099",
        harness_url="http://127.0.0.1:8362",
        heartbeat_interval_s=300.0,
        transport=fake_remote,
        local_transport=lambda *_args: (200, b'{"ok": true}'),
        gpu_probe=lambda: [],
        notify_on_raise=False,
        env={},
    )

    first = fleet.tick_once()
    assert first["ok"] is True
    assert len(first["heartbeats"]) == 1
    assert first["mail"] == []

    # Second tick inside heartbeat interval skips redundant heartbeat, still polls decisions
    second = fleet.tick_once()
    assert second["ok"] is True
    assert second["heartbeats"] == []
    assert seen_paths == [
        "POST /api/workspaces/aitherium-wesyn/connections",
        "GET /api/workspaces/aitherium-wesyn/decisions",
        "GET /api/workspaces/aitherium-wesyn/decisions",
    ]


def test_run_daemon_bridge_loop_invokes_both_a2a_and_fleet_bridge(tmp_path: Path, monkeypatch):
    aither_home = tmp_path / ".aither"
    bridges_file = aither_home / "mesh_bridges.json"
    enroll_workspace_fleet_bridge(
        "https://www.openaw.org",
        "aitherium-wesyn",
        aither_home=aither_home,
    )

    events: List[str] = []
    stop_event = asyncio.Event()

    async def fake_a2a_poll(self):
        events.append("a2a_poll")
        return {"ok": True}

    async def fake_fleet_tick(self, *, force_heartbeat=False):
        events.append("fleet_tick")
        stop_event.set()
        return {"ok": True}

    monkeypatch.setattr(OpenAWA2ABridge, "poll_once_async", fake_a2a_poll)
    monkeypatch.setattr(OpenAWFleetBridge, "tick_once_async", fake_fleet_tick)

    asyncio.run(
        run_daemon_bridge_loop(
            interval=1.0,
            bridges_path=bridges_file,
            daemon_url="http://127.0.0.1:8099",
            harness_url="http://127.0.0.1:8362",
            aither_home=aither_home,
            stop_event=stop_event,
        )
    )
    assert events == ["a2a_poll", "fleet_tick"]


def test_default_local_http_transport_blocks_real_loopback_302():
    from adk.openaw_fleet_bridge import _default_local_http_transport

    followed = threading.Event()

    class _RedirHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if self.path == "/a2a":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/leak")
                self.end_headers()
            else:
                followed.set()
                self.send_response(200)
                self.end_headers()

        def log_message(self, *_args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _RedirHandler)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(RedirectBlockedError):
            _default_local_http_transport(
                "POST",
                f"http://127.0.0.1:{port}/a2a",
                {"Authorization": f"Bearer {TEST_HARNESS_TOKEN}"},
                b"{}",
                5.0,
            )
        assert not followed.is_set()
    finally:
        server.shutdown()
        server.server_close()

