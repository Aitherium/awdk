"""Tests for the two-way Google Antigravity phone bridge in the awsh daemon.

Covers:
  - ``session_directory.py``: discovered Antigravity sessions report
    ``steerable=True`` and ``steer_capability="direct"`` when ``agentapi`` is
    available (falling back to ``steerable=False`` / ``"turn-boundary"`` when
    absent, and ``"none"`` when exited).
  - ``registry.py``: ``resolve_antigravity_hub_env`` auto-discovers live
    ``~/.gemini/antigravity/daemon/hub_*.json`` credentials when env vars are
    absent (matching systemd-hosted ``awsh``), skipping dead PIDs.
  - ``POST /sessions/{id}/message`` and ``POST /sessions/{id}/send``:
    async non-blocking ``agentapi send-message`` dispatch on idle and busy
    Antigravity sessions (no ``--as-user``), honest ``delivery_mode`` receipts,
    steer-mailbox fallback when ``agentapi``/hub is absent or ``delivery="mailbox"``,
    peer/link authority gating, and ``daemon_submit`` on daemon-owned sessions.
  - ``GET /sessions/{id}/transcript``: native Antigravity ``transcript.jsonl``
    normalization into structured ``messages`` (``role``, ``text``,
    ``tool_calls``, ``ts``, ``ask_question``) plus backward-compatible
    ``events``, compact-over-full preference, ``since`` cursor, ``max_messages``,
    and owner-only RBAC.
  - ``POST /sessions`` with ``harness="antigravity"`` and ``prompt``: spawns
    via ``agentapi new-conversation``, extracts ``response.newConversation.conversationId``,
    and caches the fresh conversation so immediate ``/message`` and
    ``/transcript`` calls never 404.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

TOKEN = "root-bearer-for-agy-bridge-tests"
PEER_TOKEN = "peer-bearer-for-agy-bridge-tests"
LINK_TOKEN = "link-bearer-for-agy-bridge-tests"
AG_SID = "a1b2c3d4-1111-2222-3333-444455556666"


def _ag_discovered(
    sid: str = AG_SID,
    *,
    status: str = "idle",
    transcript_path: str = "",
    last_prompt: str = "Check deployment health",
    model: str = "gemini-4-neon-high",
):
    from adk.harnesses.discovery import DiscoveredSession

    return DiscoveredSession(
        id=sid,
        cwd=f"/root/.gemini/antigravity/brain/{sid}/scratch",
        name="Check deployment health",
        pid=os.getpid(),
        entrypoint="antigravity",
        kind="interactive",
        status=status,
        transcript_path=transcript_path,
        harness="antigravity",
        harness_label="Antigravity",
        last_activity_at=1798563000.0,
        last_prompt=last_prompt,
        model=model,
    )


class _FakeDirectory:
    def __init__(self, rows):
        self.rows = rows

    def list_sessions_sync(self, _daemon_sessions):
        return self.rows


class _FakePopen:
    """Non-blocking subprocess.Popen stand-in for async agentapi dispatch tests."""

    def __init__(
        self,
        argv,
        *,
        returncode: int = 0,
        stdout: str = "{}",
        stderr: str = "",
        **kwargs,
    ):
        self.argv = list(argv)
        self.kwargs = kwargs
        self.pid = 424242
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    def communicate(self, timeout=None):
        return self._stdout, self._stderr

    def kill(self):
        self.returncode = -9


def _write_fake_agentapi(tmp_path: Path) -> Path:
    bin_path = tmp_path / "agentapi"
    bin_path.write_text("#!/bin/sh\necho '{}'\n", encoding="utf-8")
    bin_path.chmod(0o755)
    return bin_path


def _write_hub_descriptor(
    daemon_dir: Path,
    *,
    port: int = 47981,
    csrf: str = "csrf-live-123",
    pid: int = 0,
) -> Path:
    daemon_dir.mkdir(parents=True, exist_ok=True)
    fp = daemon_dir / f"hub_{port}.json"
    fp.write_text(
        json.dumps({
            "pid": pid or os.getpid(),
            "httpPort": port,
            "httpsPort": 0,
            "csrfToken": csrf,
            "lsVersion": "2.43.1",
            "subclientType": "hub",
        }),
        encoding="utf-8",
    )
    return fp


def _write_ag_transcript(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-29T16:50:15Z",
            "content": (
                "<USER_REQUEST>\nCheck the podman fleet health\n</USER_REQUEST>\n"
                "<ADDITIONAL_METADATA>ignore</ADDITIONAL_METADATA>"
            ),
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-29T16:50:20Z",
            "model": "gemini-4-neon-high",
            "thinking": "Inspecting fleet containers first.",
            "content": "Checking your live fleet now.",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {"CommandLine": '"podman ps"', "WaitMsBeforeAsync": 5000},
                }
            ],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-29T16:50:22Z",
            "content": "Created At: 2026-12-29\nCommand exited with code 0.",
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-29T16:50:28Z",
            "model": "gemini-4-neon-high",
            "content": "All 3 nodes are green. Ready to deploy?",
            "tool_calls": [
                {
                    "name": "ask_question",
                    "args": {
                        "question": "Promote build to production?",
                        "options": ["Yes, promote now", "Hold for review"],
                    },
                }
            ],
        },
        {
            "step_index": 4,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": "2026-12-29T16:51:00Z",
            "content": (
                "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                "<SYSTEM_MESSAGE>\nDeploy verified.\n</SYSTEM_MESSAGE>"
            ),
        },
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


@pytest.fixture()
def make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AITHER_DECISIONS_DIR", str(tmp_path / "decisions"))
    monkeypatch.setenv("AITHER_STEER_DIR", str(tmp_path / "steer"))
    monkeypatch.setenv("AITHER_HARNESS_ROOMS_ROOT", str(tmp_path / "rooms"))
    monkeypatch.setenv("AITHER_HARNESS_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setenv("AITHER_STEER_DISPATCH_STATUS", str(tmp_path / "dispatch.json"))
    monkeypatch.setenv("AITHER_HARNESS_TOKEN", TOKEN)
    monkeypatch.setenv("ANTIGRAVITY_BRAIN_DIR", str(tmp_path / "brain"))
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    registry_path = tmp_path / "harness_tokens.json"
    monkeypatch.setenv("AITHER_HARNESS_PRINCIPALS", str(registry_path))

    import adk.harnesses.daemon as daemon
    from adk.harnesses import rooms as rooms_mod
    from adk.harnesses import session_directory as directory_mod
    from adk.harnesses.manager import SessionManager

    monkeypatch.setattr(daemon, "PRINCIPALS_PATH", registry_path)
    monkeypatch.setattr(rooms_mod, "_registry", None)
    registry_path.write_text(
        json.dumps({
            hashlib.sha256(PEER_TOKEN.encode()).hexdigest(): {
                "principal": "peer-agent",
                "plan": "agent",
                "paths": ["/sessions"],
            },
            hashlib.sha256(LINK_TOKEN.encode()).hexdigest(): {
                "principal": "node-link",
                "plan": "link",
                "paths": list(daemon.SCOPED_LINK_PATHS),
            },
        }),
        encoding="utf-8",
    )

    def make(discovered_list):
        directory = directory_mod.SessionDirectory(discover_fn=lambda: list(discovered_list))
        monkeypatch.setattr(directory_mod, "_directory", directory)
        mgr = SessionManager(root=tmp_path / "sessions")
        app = daemon.create_app(manager=mgr, token=TOKEN)
        client = TestClient(app)
        client.headers = {"Authorization": f"Bearer {TOKEN}"}
        return client, mgr

    return make


# ── session_directory & registry ────────────────────────────────────────────


def test_discovered_antigravity_reports_steerable_when_agentapi_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_client
):
    fake_bin = _write_fake_agentapi(tmp_path)
    monkeypatch.setenv("AITHER_ANTIGRAVITY_AGENTAPI", str(fake_bin))

    client, _ = make_client(
        [_ag_discovered(status="idle"), _ag_discovered(sid="ag-exited-1", status="exited")]
    )
    resp = client.get("/sessions/unified")
    assert resp.status_code == 200, resp.text
    by_id = {r["id"]: r for r in resp.json()["sessions"]}

    live = by_id[AG_SID]
    assert live["harness"] == "antigravity"
    assert live["steerable"] is True
    assert live["steer_capability"] == "direct"
    assert live["model"] == "gemini-4-neon-high"
    assert live["actions"]["message"] is True
    assert live["actions"]["send"] is True
    assert live["actions"]["steer"] is True
    assert live["last_prompt"] == "Check deployment health"

    dead = by_id["ag-exited-1"]
    assert dead["steerable"] is False
    assert dead["steer_capability"] == "none"


def test_discovered_antigravity_degrades_when_agentapi_missing(
    monkeypatch: pytest.MonkeyPatch, make_client
):
    from adk.harnesses import registry

    monkeypatch.setattr(registry, "resolve_agentapi_binary", lambda: None)
    client, _ = make_client([_ag_discovered(status="idle")])
    resp = client.get("/sessions/unified")
    assert resp.status_code == 200
    row = resp.json()["sessions"][0]
    assert row["steerable"] is False
    assert row["steer_capability"] == "turn-boundary"


def test_resolve_antigravity_hub_env_reads_live_daemon_file_and_skips_dead_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from adk.harnesses import registry

    daemon_dir = tmp_path / "ag_daemon"
    # Older live hub
    _write_hub_descriptor(daemon_dir, port=47981, csrf="live-token", pid=os.getpid())
    # Newer dead hub (bogus PID)
    dead_fp = _write_hub_descriptor(daemon_dir, port=49999, csrf="dead-token", pid=99999999)
    os.utime(dead_fp, (2000000000, 2000000000))

    resolved = registry.resolve_antigravity_hub_env({
        "AITHER_ANTIGRAVITY_DAEMON_DIR": str(daemon_dir),
    })
    assert resolved == {
        "ANTIGRAVITY_LS_ADDRESS": "localhost:47981",
        "ANTIGRAVITY_CSRF_TOKEN": "live-token",
    }


# ── POST /sessions/{id}/message & /send ─────────────────────────────────────


def test_message_and_send_on_idle_antigravity_dispatches_agentapi_async(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_client
):
    import subprocess

    fake_bin = _write_fake_agentapi(tmp_path)
    daemon_dir = tmp_path / "ag_daemon"
    _write_hub_descriptor(daemon_dir, port=47981, csrf="csrf-xyz")
    monkeypatch.setenv("AITHER_ANTIGRAVITY_AGENTAPI", str(fake_bin))
    monkeypatch.setenv("AITHER_ANTIGRAVITY_DAEMON_DIR", str(daemon_dir))

    spawned: list[_FakePopen] = []

    def _fake_popen(argv, **kwargs):
        p = _FakePopen(argv, **kwargs)
        spawned.append(p)
        return p

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    client, _ = make_client([_ag_discovered(status="idle")])

    r1 = client.post(
        f"/sessions/{AG_SID}/message",
        json={"text": "Run smoke tests", "title": "Phone steer"},
    )
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["ok"] is True
    assert b1["delivery_mode"] == "agentapi_send_message"
    assert b1["delivered_at"] == "immediate"
    assert b1["while_busy"] is False
    assert b1["authority"] == "owner"

    assert len(spawned) == 1
    assert spawned[0].argv == [
        str(fake_bin),
        "send-message",
        "--title=Phone steer",
        AG_SID,
        "Run smoke tests",
    ]
    assert "--as-user" not in spawned[0].argv
    assert spawned[0].kwargs["env"]["ANTIGRAVITY_LS_ADDRESS"] == "localhost:47981"
    assert spawned[0].kwargs["env"]["ANTIGRAVITY_CSRF_TOKEN"] == "csrf-xyz"

    # /send alias also accepts "message" field
    r2 = client.post(f"/sessions/{AG_SID}/send", json={"message": "Second ping"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["delivery_mode"] == "agentapi_send_message"
    assert len(spawned) == 2
    assert spawned[1].argv == [str(fake_bin), "send-message", AG_SID, "Second ping"]


def test_message_on_working_antigravity_dispatches_and_marks_while_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_client
):
    import subprocess

    fake_bin = _write_fake_agentapi(tmp_path)
    daemon_dir = tmp_path / "ag_daemon"
    _write_hub_descriptor(daemon_dir, port=47981, csrf="csrf-busy")
    monkeypatch.setenv("AITHER_ANTIGRAVITY_AGENTAPI", str(fake_bin))
    monkeypatch.setenv("AITHER_ANTIGRAVITY_DAEMON_DIR", str(daemon_dir))
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: _FakePopen(argv, **kw))

    client, _ = make_client([_ag_discovered(status="busy")])
    resp = client.post(f"/sessions/{AG_SID}/message", json={"text": "Also check logs"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["delivery_mode"] == "agentapi_send_message"
    assert body["while_busy"] is True
    assert body["status"] == "working"


def test_message_falls_back_to_steer_mailbox_when_hub_absent_or_mailbox_requested_or_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_client
):
    fake_bin = _write_fake_agentapi(tmp_path)
    monkeypatch.setenv("AITHER_ANTIGRAVITY_AGENTAPI", str(fake_bin))
    monkeypatch.setenv("AITHER_ANTIGRAVITY_DAEMON_DIR", str(tmp_path / "empty_daemon"))

    client, _ = make_client([_ag_discovered(status="idle")])

    # 1. Missing hub -> honest steer_mailbox fallback
    r_no_hub = client.post(f"/sessions/{AG_SID}/message", json={"text": "Queue this"})
    assert r_no_hub.status_code == 200, r_no_hub.text
    b1 = r_no_hub.json()
    assert b1["delivery_mode"] == "steer_mailbox"
    assert b1["delivered_at"] == "next-prompt"
    assert "fallback_reason" in b1
    assert (tmp_path / "steer" / AG_SID / b1["file"]).is_file()

    # 2. Explicit delivery="mailbox" even when hub exists
    daemon_dir = tmp_path / "live_daemon"
    _write_hub_descriptor(daemon_dir, port=47981, csrf="csrf-ok")
    monkeypatch.setenv("AITHER_ANTIGRAVITY_DAEMON_DIR", str(daemon_dir))
    r_explicit = client.post(
        f"/sessions/{AG_SID}/message",
        json={"text": "Wait until next turn", "delivery": "mailbox"},
    )
    assert r_explicit.status_code == 200
    assert r_explicit.json()["delivery_mode"] == "steer_mailbox"

    # 3. Non-owner peer token never triggers direct agentapi wake
    client.headers = {"Authorization": f"Bearer {PEER_TOKEN}"}
    r_peer = client.post(f"/sessions/{AG_SID}/message", json={"text": "Peer note"})
    assert r_peer.status_code == 200
    assert r_peer.json()["delivery_mode"] == "steer_mailbox"
    assert r_peer.json()["authority"] == "peer"


def test_send_route_submits_directly_to_daemon_owned_session(
    tmp_path: Path, make_client
):
    client, mgr = make_client([])

    class _FakeSession:
        id = "daemon-sess-1"
        state = "idle"
        turn = 0
        last_seq = 1

        class _FakeConfig:
            spawned_by = "owner"
            allow_peer_input = False

        config = _FakeConfig()

        def __init__(self):
            self.submitted: list[str] = []

        def submit(self, text: str) -> bool:
            self.submitted.append(text)
            self.turn += 1
            self.last_seq += 1
            return True

    fake = _FakeSession()
    mgr._sessions[fake.id] = fake  # type: ignore[assignment]

    resp = client.post(f"/sessions/{fake.id}/send", json={"text": "status"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["delivery_mode"] == "daemon_submit"
    assert body["delivered_at"] == "immediate"
    assert fake.submitted == ["status"]


# ── GET /sessions/{id}/transcript ───────────────────────────────────────────


def test_antigravity_transcript_normalizes_messages_tool_calls_ask_question_and_prefers_compact(
    tmp_path: Path, make_client
):
    logs_dir = tmp_path / "brain" / AG_SID / ".system_generated" / "logs"
    compact = _write_ag_transcript(logs_dir / "transcript.jsonl")
    full = logs_dir / "transcript_full.jsonl"
    full.write_text('{"type":"GENERIC","source":"MODEL","content":"huge"}\n', encoding="utf-8")

    # Point row at transcript_full.jsonl to prove compact sibling is preferred.
    client, _ = make_client([_ag_discovered(transcript_path=str(full))])
    resp = client.get(f"/sessions/{AG_SID}/transcript")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["session_id"] == AG_SID
    assert body["harness"] == "antigravity"
    assert body["size"] == compact.stat().st_size

    msgs = body["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "assistant", "system"]
    assert msgs[0]["text"] == "Check the podman fleet health"
    assert "<USER_REQUEST>" not in msgs[0]["text"]
    assert msgs[0]["ts"] > 0

    assert msgs[1]["text"] == "Checking your live fleet now."
    assert msgs[1]["tool_calls"] == [
        {"name": "run_command", "args": {"CommandLine": "podman ps", "WaitMsBeforeAsync": 5000}}
    ]
    assert msgs[1]["thinking"] == "Inspecting fleet containers first."
    assert msgs[1]["model"] == "gemini-4-neon-high"

    assert msgs[2]["ask_question"] == {
        "question": "Promote build to production?",
        "options": ["Yes, promote now", "Hold for review"],
    }
    assert msgs[3]["text"] == "Deploy verified."

    # Backward-compatible events array also populated
    kinds = [e["kind"] for e in body["events"]]
    assert "turn.started" in kinds
    assert "text.delta" in kinds
    assert "tool.call" in kinds

    # max_messages caps returned message list from the tail
    capped = client.get(f"/sessions/{AG_SID}/transcript?max_messages=2").json()
    assert len(capped["messages"]) == 2
    assert capped["messages"][-1]["role"] == "system"

    # Incremental cursor returns only appended messages
    cursor = body["next"]
    with compact.open("ab") as fh:
        fh.write(
            (
                json.dumps({
                    "step_index": 5,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-29T16:52:00Z",
                    "content": "Promoted successfully.",
                    "tool_calls": [],
                })
                + "\n"
            ).encode("utf-8")
        )
    inc = client.get(f"/sessions/{AG_SID}/transcript?since={cursor}").json()
    assert len(inc["messages"]) == 1
    assert inc["messages"][0]["text"] == "Promoted successfully."


def test_antigravity_transcript_enforces_owner_rbac(tmp_path: Path, make_client):
    import adk.harnesses.daemon as daemon

    tx = _write_ag_transcript(
        tmp_path / "brain" / AG_SID / ".system_generated" / "logs" / "transcript.jsonl"
    )
    client, _ = make_client([_ag_discovered(transcript_path=str(tx))])

    client.headers = {"Authorization": f"Bearer {PEER_TOKEN}"}
    assert client.get(f"/sessions/{AG_SID}/transcript").status_code == 403

    client.headers = {"Authorization": f"Bearer {LINK_TOKEN}"}
    assert client.get(f"/sessions/{AG_SID}/transcript").status_code == 403

    client.headers = {
        "Authorization": f"Bearer {LINK_TOKEN}",
        daemon.LINK_ACTOR_HEADER: daemon.LINK_ACTOR_OWNER,
    }
    ok = client.get(f"/sessions/{AG_SID}/transcript")
    assert ok.status_code == 200
    assert ok.json()["messages"][0]["text"] == "Check the podman fleet health"


# ── POST /sessions (harness="antigravity") ──────────────────────────────────


def test_post_sessions_antigravity_spawns_via_agentapi_and_is_immediately_addressable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_client
):
    import subprocess

    fake_bin = _write_fake_agentapi(tmp_path)
    daemon_dir = tmp_path / "ag_daemon"
    _write_hub_descriptor(daemon_dir, port=47981, csrf="csrf-spawn")
    monkeypatch.setenv("AITHER_ANTIGRAVITY_AGENTAPI", str(fake_bin))
    monkeypatch.setenv("AITHER_ANTIGRAVITY_DAEMON_DIR", str(daemon_dir))

    new_cid = "f0e1d2c3-aaaa-bbbb-cccc-000011112222"
    seen_run: list[list[str]] = []

    def _fake_run(argv, **kwargs):
        seen_run.append(list(argv))
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps({
                "response": {
                    "newConversation": {
                        "prompt": "Audit nightlies",
                        "conversationId": new_cid,
                    }
                }
            }),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: _FakePopen(argv, **kw))

    # Empty directory initially -> proves cache makes new_cid addressable right away
    client, _ = make_client([])

    resp = client.post(
        "/sessions",
        json={
            "harness": "antigravity",
            "prompt": "Audit nightlies",
            "model": "pro",
            "title": "Nightly Audit",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["id"] == new_cid
    assert body["conversation_id"] == new_cid
    assert body["harness_session_id"] == new_cid
    assert body["steerable"] is True
    assert body["steer_capability"] == "direct"
    assert body["delivery_mode"] == "agentapi_new_conversation"
    assert seen_run == [
        [
            str(fake_bin),
            "new-conversation",
            "--model=pro",
            "--title=Nightly Audit",
            "Audit nightlies",
        ]
    ]

    # Immediate follow-up /message succeeds without 404 before directory refresh
    follow = client.post(f"/sessions/{new_cid}/message", json={"text": "Also check Spark"})
    assert follow.status_code == 200, follow.text
    assert follow.json()["delivery_mode"] == "agentapi_send_message"

    # Unverified link token cannot spawn Antigravity
    client.headers = {"Authorization": f"Bearer {LINK_TOKEN}"}
    refused = client.post(
        "/sessions",
        json={"harness": "antigravity", "prompt": "Should fail"},
    )
    assert refused.status_code == 403
