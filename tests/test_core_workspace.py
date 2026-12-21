"""Comprehensive tests for ``adk.core_workspace`` (all 8 Core Pillars + Phone Twin + write gates + CLI)."""

from __future__ import annotations

import http.server
import json
import socket
import sqlite3
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List

import pytest

from adk import core_workspace as cw
from adk.core_workspace import CoreWorkspaceClient, CoreWorkspaceConfig


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _FakeCore8Server:
    """In-process mock server simulating all Core-8 HTTP services & Decision Card store."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.decisions: Dict[str, Dict[str, Any]] = {}
        self.docs: Dict[str, Dict[str, Any]] = {
            "doc_alpha": {
                "id": "doc_alpha",
                "project_slug": "aitherium",
                "slug": "architecture",
                "title": "Core-8 Architecture",
                "content_md": "# Core-8 Architecture\n\nLocal-first sovereign workspace.",
                "version": 1,
            }
        }
        self.mail_sent: List[Dict[str, Any]] = []
        self.room_posts: List[Dict[str, Any]] = []
        self.files_trashed: List[str] = []
        self.brain_ingested: List[Dict[str, Any]] = []
        self.phone_opened: List[Dict[str, Any]] = []

        state = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, payload: Any, status: int = 200) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> Dict[str, Any]:
                n = int(self.headers.get("Content-Length") or 0)
                if n <= 0:
                    return {}
                raw = self.rfile.read(n).decode("utf-8", errors="replace")
                try:
                    val = json.loads(raw)
                    return val if isinstance(val, dict) else {}
                except ValueError:
                    return {}

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                p = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)
                state.calls.append({"method": "GET", "path": p, "query": qs})

                if p in ("/health", "/healthz", "/api/health"):
                    self._send_json({"ok": True, "status": "healthy"})
                    return
                if p == "/api/one/docs":
                    self._send_json({"ok": True, "project": "aitherium", "docs": list(state.docs.values())})
                    return
                if p.startswith("/api/one/docs/"):
                    did = urllib.parse.unquote(p.rsplit("/", 1)[-1])
                    doc = state.docs.get(did)
                    if not doc:
                        self._send_json({"ok": False, "error": "not found"}, 404)
                        return
                    self._send_json({"ok": True, "doc": doc, "revisions": [{"version": doc["version"]}]})
                    return
                if p == "/api/ls":
                    req_path = (qs.get("path") or ["/tmp"])[0]
                    self._send_json({
                        "ok": True,
                        "path": req_path,
                        "parent": str(Path(req_path).parent),
                        "entries": [
                            {"name": "roadmap.md", "kind": "text", "size": 512},
                            {"name": "AitherOne", "kind": "dir", "size": 0},
                        ],
                    })
                    return
                if p == "/api/sync/status":
                    self._send_json({"ok": True, "synced_files": 12, "conflicts": 0})
                    return
                if p == "/mail/stats":
                    self._send_json({"total_sent": len(state.mail_sent), "inbox_count": 2, "unread_count": 1})
                    return
                if p == "/mail/inbox":
                    self._send_json({
                        "messages": [
                            {
                                "id": "m1",
                                "subject": "Core-8 Release Checklist",
                                "body": "Verify AitherStrata and AitherNexus ontology.",
                                "sender": "ops@aitherium.local",
                                "category": "ops",
                            },
                            {
                                "id": "m2",
                                "subject": "Lunch",
                                "body": "Tacos at noon",
                                "sender": "team@aitherium.local",
                                "category": "general",
                            },
                        ]
                    })
                    return
                if p == "/family/room/messages":
                    self._send_json({
                        "ok": True,
                        "messages": [{"id": "rm1", "sender": "alice", "text": "Core-8 sync is green"}],
                    })
                    return
                if p == "/api/ontology/summary":
                    self._send_json({
                        "ok": True,
                        "entities": 42,
                        "relations": 19,
                        "pillars": {"docs": 12, "files": 20, "calendar": 5, "mail": 5},
                    })
                    return
                if p == "/api/nexus/scopes":
                    self._send_json({"ok": True, "counts": {"personal": 10, "company": 4}, "workspaces": ["acme"]})
                    return
                if p == "/api/graph/stats":
                    self._send_json({"ok": True, "nodes": 42, "edges": 19})
                    return
                if p == "/phone/status":
                    self._send_json({
                        "ok": True,
                        "status": "ready",
                        "model": "Pixel 9 Pro",
                        "deviceId": "dev-pixel9",
                        "apps": [{"pkg": "org.aither.companion", "label": "Aither"}],
                    })
                    return
                if p == "/phone/apps":
                    self._send_json({
                        "ok": True,
                        "apps": [
                            {"pkg": "org.aither.companion", "label": "Aither"},
                            {"pkg": "com.example.notes", "label": "Notes"},
                        ],
                    })
                    return
                if p == "/decisions":
                    self._send_json({"decisions": list(state.decisions.values())})
                    return
                if p.startswith("/decisions/"):
                    did = urllib.parse.unquote(p.rsplit("/", 1)[-1])
                    card = state.decisions.get(did)
                    if not card:
                        self._send_json({"ok": False, "error": "not found"}, 404)
                        return
                    self._send_json(card)
                    return
                self._send_json({"ok": False, "error": f"unhandled GET {p}"}, 404)

            def do_POST(self) -> None:  # noqa: N802
                p = urllib.parse.urlparse(self.path).path
                body = self._read_json()
                state.calls.append({"method": "POST", "path": p, "body": body})

                if p == "/mcp":
                    self._send_json({
                        "jsonrpc": "2.0",
                        "id": body.get("id", 1),
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "serverInfo": {"name": "obscura-mcp", "version": "0.2.9"},
                        },
                    })
                    return
                if p == "/api/one/docs":
                    did = "doc_new_1"
                    doc = {
                        "id": did,
                        "project_slug": body.get("project", "aitherium"),
                        "title": body.get("title", ""),
                        "content_md": body.get("content_md", ""),
                        "version": 1,
                    }
                    state.docs[did] = doc
                    self._send_json({"ok": True, "doc": doc}, 201)
                    return
                if p == "/api/sync/run":
                    self._send_json({"ok": True, "mirrored": 4, "ingested": 3, "scope": body.get("scope", "personal")})
                    return
                if p == "/api/trash":
                    state.files_trashed.append(str(body.get("path", "")))
                    self._send_json({"ok": True, "trashed": body.get("path")})
                    return
                if p == "/mail/send":
                    state.mail_sent.append(body)
                    self._send_json({"ok": True, "message_id": "sent_001"})
                    return
                if p == "/family/room/messages":
                    state.room_posts.append(body)
                    self._send_json({"ok": True, "id": "rm_new"}, 201)
                    return
                if p == "/api/search/unified":
                    self._send_json({
                        "ok": True,
                        "query": body.get("query"),
                        "scopes": body.get("scopes"),
                        "sources_used": ["nexus", "awm"],
                        "by_source": {
                            "nexus": [
                                {
                                    "id": "mem_1",
                                    "title": "Core-8 Ontology",
                                    "scope": (body.get("scopes") or ["personal"])[0],
                                    "workspace_id": body.get("workspace_id") or "",
                                }
                            ],
                            "awm": [],
                        },
                    })
                    return
                if p == "/api/nexus/ingest":
                    state.brain_ingested.append(body)
                    self._send_json({"ok": True, "id": "mem_ingested_1"}, 201)
                    return
                if p == "/phone/app/open":
                    state.phone_opened.append(body)
                    self._send_json({"ok": True, "launched": body.get("pkg")})
                    return
                if p == "/decisions":
                    cid = str(body.get("id") or "dc-mock-1")
                    card = dict(body, id=cid, status="open")
                    state.decisions[cid] = card
                    self._send_json(card, 201)
                    return
                self._send_json({"ok": False, "error": f"unhandled POST {p}"}, 404)

            def do_PATCH(self) -> None:  # noqa: N802
                p = urllib.parse.urlparse(self.path).path
                body = self._read_json()
                state.calls.append({"method": "PATCH", "path": p, "body": body})
                if p.startswith("/api/one/docs/"):
                    did = urllib.parse.unquote(p.rsplit("/", 1)[-1])
                    doc = state.docs.get(did)
                    if not doc:
                        self._send_json({"ok": False, "error": "not found"}, 404)
                        return
                    doc["title"] = body.get("title", doc["title"])
                    doc["content_md"] = body.get("content_md", doc["content_md"])
                    doc["version"] = int(doc["version"]) + 1
                    self._send_json({"ok": True, "doc": doc})
                    return
                self._send_json({"ok": False, "error": f"unhandled PATCH {p}"}, 404)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def mock_env(tmp_path: Path):
    srv = _FakeCore8Server()
    drive = tmp_path / "AitherDrive"
    drive.mkdir()
    (drive / "hello.md").write_text("# Hello\n", encoding="utf-8")
    cal_sqlite = tmp_path / "calendar.sqlite"
    cfg = CoreWorkspaceConfig(
        awdesk_url=srv.base_url,
        adk_url=srv.base_url,
        obscura_url=srv.base_url,
        browser_url=srv.base_url,
        aitherone_url=srv.base_url,
        strata_url=srv.base_url,
        aithermail_url=srv.base_url,
        room_url=srv.base_url,
        room_fallback_url=srv.base_url,
        nexus_url=srv.base_url,
        decisions_url=f"{srv.base_url}/decisions",
        calendar_path=cal_sqlite,
        drive_dir=drive,
        timeout=1.5,
    )
    client = CoreWorkspaceClient(cfg)
    try:
        yield srv, client, tmp_path
    finally:
        srv.close()


def test_core_status_all_pillars_online(mock_env):
    _srv, client, _tmp = mock_env
    res = client.core_status()
    assert res["ok"] is True
    assert res["status"] == "ready"
    assert res["summary"]["core8_online"] == 8
    assert res["summary"]["core8_total"] == 8
    for pillar in ("os", "browser", "docs", "files", "calendar", "mail", "messenger", "brain"):
        assert res["pillars"][pillar]["ok"] is True
    assert res["services"]["adk_harness"]["ok"] is True
    assert res["services"]["phone_twin"]["ok"] is True
    assert res["services"]["phone_twin"]["via"] == "adk.desk_bridge"


def test_fail_soft_when_all_services_offline(tmp_path: Path):
    dead = f"http://127.0.0.1:{_free_port()}"
    cfg = CoreWorkspaceConfig(
        awdesk_url=dead,
        adk_url=dead,
        obscura_url=dead,
        browser_url=dead,
        aitherone_url=dead,
        strata_url=dead,
        aithermail_url=dead,
        room_url=dead,
        room_fallback_url=dead,
        nexus_url=dead,
        decisions_url=f"{dead}/decisions",
        calendar_path=tmp_path / "cal.json",
        drive_dir=tmp_path / "missing-drive",
        timeout=0.3,
    )
    client = CoreWorkspaceClient(cfg)

    status = client.core_status()
    assert status["pillar"] == "core"
    # Calendar is local-first so it stays online; remote HTTP services report offline cleanly.
    assert status["pillars"]["calendar"]["ok"] is True
    assert status["pillars"]["docs"]["ok"] is False
    assert status["pillars"]["docs"]["status"] == "offline"
    assert status["pillars"]["mail"]["ok"] is False
    assert status["services"]["phone_twin"]["ok"] is False

    assert client.core_docs_list()["ok"] is False
    assert client.core_files_list()["ok"] is False
    assert client.core_mail_inbox()["ok"] is False
    assert client.core_room_messages()["ok"] is False
    assert client.core_browser_status()["ok"] is False
    assert client.core_brain_ontology()["ok"] is False
    assert client.core_phone_apps()["ok"] is False


def test_docs_list_read_save_roundtrip(mock_env):
    _srv, client, _tmp = mock_env
    listed = client.core_docs_list()
    assert listed["ok"] is True
    assert listed["count"] == 1

    read = client.core_docs_read("doc_alpha")
    assert read["ok"] is True
    assert read["doc"]["title"] == "Core-8 Architecture"

    created = client.core_docs_save("Meeting Notes", "# Notes\nAction items")
    assert created["ok"] is True
    assert created["status"] == "created"
    new_id = created["doc"]["id"]

    updated = client.core_docs_save("Meeting Notes v2", "# Updated", doc_id=new_id, summary="refined")
    assert updated["ok"] is True
    assert updated["status"] == "updated"
    assert updated["doc"]["version"] == 2


def test_files_list_sync_and_gated_delete(mock_env):
    srv, client, tmp = mock_env
    listed = client.core_files_list()
    assert listed["ok"] is True
    assert listed["count"] == 2

    st = client.core_files_sync_status()
    assert st["ok"] is True
    assert st["drive_exists"] is True
    assert st["drive_file_count"] == 1
    assert st["strata"]["sync_endpoint_ready"] is True

    # Default sync omits "scope" so server preserves each workspace's natural scope
    synced_default = client.core_files_sync_now()
    assert synced_default["ok"] is True
    assert synced_default["status"] == "synced"
    assert synced_default["scope"] == "auto"
    sync_calls = [c for c in srv.calls if c["method"] == "POST" and c["path"] == "/api/sync/run"]
    assert sync_calls[-1]["body"] == {}

    # Explicit scope override IS forwarded when requested
    synced_explicit = client.core_files_sync_now(scope="company:acme")
    assert synced_explicit["ok"] is True
    assert synced_explicit["scope"] == "company:acme"
    sync_calls = [c for c in srv.calls if c["method"] == "POST" and c["path"] == "/api/sync/run"]
    assert sync_calls[-1]["body"] == {"scope": "company:acme"}

    # Protected root refusal
    refused_root = client.core_files_delete("/")
    assert refused_root["ok"] is False
    assert refused_root["status"] == "refused"

    # Unapproved delete MUST be gated and never invoke /api/trash
    target = tmp / "AitherDrive" / "hello.md"
    blocked = client.core_files_delete(str(target), reason="cleanup")
    assert blocked["ok"] is False
    assert blocked["requires_approval"] is True
    assert blocked["deleted"] is False
    assert srv.files_trashed == []
    cid = blocked["decision_card"]["id"]

    # Approve Decision Card, then delete succeeds
    srv.decisions[cid]["status"] = "answered"
    srv.decisions[cid]["answer"] = "approve"
    allowed = client.core_files_delete(str(target), confirm_decision_id=cid, reason="cleanup")
    assert allowed["ok"] is True
    assert allowed["deleted"] is True
    assert srv.files_trashed == [str(target.resolve())]


def test_calendar_sqlite_and_json_stores(tmp_path: Path):
    # 1. SQLite store (real awnix_calendar_store.py schema)
    sql_path = tmp_path / "calendar.sqlite"
    c_sql = CoreWorkspaceClient(CoreWorkspaceConfig(calendar_path=sql_path))
    added = c_sql.core_calendar_add_event(
        "Core-8 Standup",
        "2026-12-21",
        start_time="09:30",
        end_time="10:00",
        notes="Check sync ledger",
    )
    assert added["ok"] is True
    assert added["store_kind"] == "sqlite"
    listed = c_sql.core_calendar_list(date="2026-12-21")
    assert listed["ok"] is True
    assert listed["count"] == 1
    assert listed["events"][0]["title"] == "Core-8 Standup"

    # Verify schema matches awnix_calendar_store.py columns
    with sqlite3.connect(str(sql_path)) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
    assert {"id", "title", "date", "start_time", "end_time", "notes", "color", "remind_min", "created_at"} <= cols

    # 2. JSON store (~/.local/share/awnix/calendar.json compatibility)
    json_path = tmp_path / "calendar.json"
    c_json = CoreWorkspaceClient(CoreWorkspaceConfig(calendar_path=json_path))
    added_j = c_json.core_calendar_add_event("Board Review", "2026-12-22", start_time="14:00")
    assert added_j["ok"] is True
    assert added_j["store_kind"] == "json"
    listed_j = c_json.core_calendar_list(month="2026-12")
    assert listed_j["count"] == 1
    assert listed_j["events"][0]["title"] == "Board Review"

    # Validation error handling
    bad = c_json.core_calendar_add_event("Bad Date", "2026-99-99")
    assert bad["ok"] is False


def test_mail_draft_and_strict_fail_closed_send_gate(mock_env):
    srv, client, _tmp = mock_env

    inbox = client.core_mail_inbox(limit=10)
    assert inbox["ok"] is True
    assert inbox["count"] == 2

    found = client.core_mail_search("ontology")
    assert found["ok"] is True
    assert found["count"] == 1
    assert found["messages"][0]["id"] == "m1"

    # Draft NEVER sends email
    draft = client.core_mail_draft("ceo@example.com", "Q4 Summary", "All pillars ready.")
    assert draft["ok"] is True
    assert draft["sent"] is False
    assert draft["requires_approval_to_send"] is True
    assert srv.mail_sent == []

    # Unapproved send MUST fail closed & submit Decision Card, NEVER sending mail
    blocked = client.core_mail_send("ceo@example.com", "Q4 Summary", "All pillars ready.")
    assert blocked["ok"] is False
    assert blocked["sent"] is False
    assert blocked["requires_approval"] is True
    assert blocked["decision_card"]["submitted"] is True
    assert srv.mail_sent == []
    cid = blocked["decision_card"]["id"]

    # Bogus or still-open or denied Decision ID MUST still fail closed
    assert client.core_mail_send("ceo@example.com", "Q4 Summary", "All pillars ready.", confirm_decision_id="dc-fake")["sent"] is False
    assert client.core_mail_send("ceo@example.com", "Q4 Summary", "All pillars ready.", confirm_decision_id=cid)["sent"] is False
    srv.decisions[cid]["status"] = "answered"
    srv.decisions[cid]["answer"] = "deny"
    denied = client.core_mail_send("ceo@example.com", "Q4 Summary", "All pillars ready.", confirm_decision_id=cid)
    assert denied["ok"] is False
    assert denied["sent"] is False
    assert srv.mail_sent == []

    # Explicitly approved Decision Card permits sending once
    srv.decisions[cid]["answer"] = "approve"
    sent = client.core_mail_send("ceo@example.com", "Q4 Summary", "All pillars ready.", confirm_decision_id=cid)
    assert sent["ok"] is True
    assert sent["sent"] is True
    assert len(srv.mail_sent) == 1
    assert srv.mail_sent[0]["to"] == "ceo@example.com"


def test_cross_action_decision_card_replay_fails_closed(mock_env):
    srv, client, tmp = mock_env
    # Create & approve a Decision Card specifically for files.delete
    target = tmp / "AitherDrive" / "hello.md"
    del_gate = client.core_files_delete(str(target), reason="cleanup")
    assert del_gate["requires_approval"] is True
    del_cid = del_gate["decision_card"]["id"]
    srv.decisions[del_cid]["status"] = "answered"
    srv.decisions[del_cid]["answer"] = "approve"

    # Replaying files.delete approval against mail.send MUST fail closed
    mail_replay = client.core_mail_send(
        "victim@example.com",
        "Replay",
        "Should be blocked",
        confirm_decision_id=del_cid,
    )
    assert mail_replay["ok"] is False
    assert mail_replay["sent"] is False
    assert mail_replay["requires_approval"] is True
    assert "mismatch" in mail_replay["reason"].lower()
    assert srv.mail_sent == []

    # Replaying files.delete approval against room.post MUST also fail closed
    room_replay = client.core_room_post(
        "Replay broadcast",
        channel="general",
        scope="company",
        confirm_decision_id=del_cid,
    )
    assert room_replay["ok"] is False
    assert room_replay["posted"] is False
    assert room_replay["requires_approval"] is True
    assert "mismatch" in room_replay["reason"].lower()
    assert srv.room_posts == []

    # Even if a server strips `action` and preserves only `dedupe_key`, replay still fails closed
    stripped_id = "dc-stripped-key"
    srv.decisions[stripped_id] = {
        "id": stripped_id,
        "status": "answered",
        "answer": "approve",
        "dedupe_key": "core8:brain.ingest:abcdef123456",
    }
    stripped_replay = client.core_mail_send(
        "victim@example.com",
        "Replay2",
        "Should also be blocked",
        confirm_decision_id=stripped_id,
    )
    assert stripped_replay["ok"] is False
    assert stripped_replay["sent"] is False
    assert stripped_replay["requires_approval"] is True
    assert srv.mail_sent == []


def test_room_messages_and_gated_post(mock_env):
    srv, client, _tmp = mock_env
    msgs = client.core_room_messages()
    assert msgs["ok"] is True
    assert msgs["count"] == 1

    # Shared company room post is gated
    blocked = client.core_room_post("Hello company!", channel="general", scope="company")
    assert blocked["ok"] is False
    assert blocked["requires_approval"] is True
    assert blocked["posted"] is False
    assert srv.room_posts == []

    cid = blocked["decision_card"]["id"]
    srv.decisions[cid]["status"] = "answered"
    srv.decisions[cid]["answer"] = "approve"
    posted = client.core_room_post("Hello company!", channel="general", scope="company", confirm_decision_id=cid)
    assert posted["ok"] is True
    assert posted["posted"] is True
    assert len(srv.room_posts) == 1

    # Personal private scratchpad post does not require external approval
    personal = client.core_room_post("Self note", channel="personal", scope="personal", broadcast=False)
    assert personal["ok"] is True
    assert personal["posted"] is True


def test_brain_scopes_ingest_and_ontology(mock_env):
    srv, client, _tmp = mock_env

    # Search with personal vs company:<tenant>
    s_personal = client.core_brain_search("Core-8", scope="personal")
    assert s_personal["ok"] is True
    assert s_personal["nexus_scope"] == "personal"
    assert s_personal["count"] == 1

    s_company = client.core_brain_search("Core-8", scope="company:acme")
    assert s_company["ok"] is True
    assert s_company["nexus_scope"] == "company"
    assert s_company["tenant"] == "acme"

    # Invalid tenant slug rejected cleanly
    bad_scope = client.core_brain_search("Core-8", scope="company:../etc")
    assert bad_scope["ok"] is False

    # Personal ingest succeeds directly
    p_ing = client.core_brain_ingest("My Note", "Private details", scope="personal", tags=["notes"])
    assert p_ing["ok"] is True
    assert len(srv.brain_ingested) == 1

    # Company ingest is Decision-Card gated
    c_block = client.core_brain_ingest("Company SOP", "Shared SOP", scope="company:acme")
    assert c_block["ok"] is False
    assert c_block["requires_approval"] is True
    assert len(srv.brain_ingested) == 1

    cid = c_block["decision_card"]["id"]
    srv.decisions[cid]["status"] = "answered"
    srv.decisions[cid]["answer"] = "approve"
    c_ok = client.core_brain_ingest("Company SOP", "Shared SOP", scope="company:acme", confirm_decision_id=cid)
    assert c_ok["ok"] is True
    assert len(srv.brain_ingested) == 2

    ont = client.core_brain_ontology()
    assert ont["ok"] is True
    assert ont["ontology_endpoint_live"] is True
    assert ont["ontology"]["entities"] == 42


def test_phone_twin_delegates_to_desk_bridge(mock_env):
    srv, client, _tmp = mock_env
    st = client.core_phone_status()
    assert st["ok"] is True
    assert st["via"] == "adk.desk_bridge"
    assert st["paired"] is True

    apps = client.core_phone_apps()
    assert apps["ok"] is True
    assert apps["count"] == 2

    launched = client.core_phone_open_app("org.aither.companion")
    assert launched["ok"] is True
    assert srv.phone_opened[-1]["pkg"] == "org.aither.companion"


def test_unified_search_and_standalone_cli(mock_env, monkeypatch, capsys):
    srv, _client, tmp = mock_env
    monkeypatch.setenv("AWDESK_BRIDGE_URL", srv.base_url)
    monkeypatch.setenv("AITHER_HARNESS_URL", srv.base_url)
    monkeypatch.setenv("AITHER_OBSCURA_URL", srv.base_url)
    monkeypatch.setenv("AITHER_BROWSER_URL", srv.base_url)
    monkeypatch.setenv("AITHERONE_URL", srv.base_url)
    monkeypatch.setenv("AITHER_STRATA_URL", srv.base_url)
    monkeypatch.setenv("AITHERMAIL_URL", srv.base_url)
    monkeypatch.setenv("AITHER_ROOM_URL", srv.base_url)
    monkeypatch.setenv("AITHER_NEXUS_URL", srv.base_url)
    monkeypatch.setenv("AITHER_DECISIONS_URL", f"{srv.base_url}/decisions")
    monkeypatch.setenv("AITHER_CALENDAR_PATH", str(tmp / "cli_cal.json"))
    monkeypatch.setenv("AITHER_DRIVE_DIR", str(tmp / "AitherDrive"))

    assert cw.main(["status", "--json"]) == 0
    out_status = json.loads(capsys.readouterr().out)
    assert out_status["ok"] is True
    assert out_status["summary"]["core8_online"] == 8

    assert cw.main(["search", "Core-8", "--scope", "personal", "--json"]) == 0
    out_search = json.loads(capsys.readouterr().out)
    assert out_search["total_hits"] >= 2

    assert cw.main(["sync", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "synced"

    assert cw.main(["docs", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 1

    assert cw.main(["files", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 2

    assert cw.main(["calendar", "add", "--title", "Launch", "--date", "2026-12-25", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert cw.main(["calendar", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 1

    assert cw.main(["mail", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # CLI mail send without approval MUST exit 1 and NEVER send
    assert cw.main(["mail", "send", "--to", "x@example.com", "--subject", "Hi", "--body", "No", "--json"]) == 1
    out_mail_gate = json.loads(capsys.readouterr().out)
    assert out_mail_gate["requires_approval"] is True
    assert srv.mail_sent == []

    assert cw.main(["brain", "ontology", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ontology"]["entities"] == 42

    assert cw.main(["phone", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["paired"] is True
