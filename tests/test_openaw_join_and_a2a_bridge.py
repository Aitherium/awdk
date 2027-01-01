"""Unit tests for openAW one-command `adk join <url>` and pull-based A2A bridge.

All external HTTP calls and subprocess invocations are mocked (zero outbound
network calls; one local loopback-only HTTPServer test proves real urllib
redirect blocking on 127.0.0.1).
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import stat
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

import pytest

from adk import cli as adk_cli
from adk.commands.join import cmd_join
from adk.mesh_trusts import (
    MeshAuthError,
    MeshValidationError,
    RedirectBlockedError,
)
from adk.openaw_a2a_bridge import (
    OpenAWA2ABridge,
    _default_openaw_transport,
    _dispatch_to_local_daemon,
    discover_wireguard_peer,
    frame_untrusted_peer_prompt,
    has_enabled_bridges,
    join_openaw_invite,
    join_wireguard_with_preauth_key,
    load_mesh_bridges,
    openaw_request_json,
    parse_openaw_invite_url,
    resolve_openaw_bearer,
    run_a2a_cli,
    upsert_mesh_bridge,
)

TEST_BEARER = "openaw_pat_super_secret_bearer_999999"
TEST_PREAUTH = "hskey-auth-super-secret-preauth-888888"


def _write_auth_json(
    tmp_path: Path,
    token: str = TEST_BEARER,
    *,
    active: str = "idp.aitherium.com::tnt_demo",
) -> Path:
    auth_file = tmp_path / ".aither" / "auth.json"
    auth_file.parent.mkdir(parents=True, exist_ok=True)
    auth_file.write_text(
        json.dumps(
            {
                "version": 1,
                "active_profile": active,
                "profiles": {
                    active: {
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
# 1. URL Parsing & Validation
# ---------------------------------------------------------------------------


def test_parse_openaw_share_and_trust_urls():
    share = parse_openaw_invite_url("https://www.openaw.org/mesh/join/msh_abcdef1234567890")
    assert share.kind == "mesh_share"
    assert share.origin == "https://www.openaw.org"
    assert share.token == "msh_abcdef1234567890"
    assert share.accept_path == "/api/mesh/shares/msh_abcdef1234567890/accept"

    trust = parse_openaw_invite_url("https://www.openaw.org/mesh/trust/mtr_9876543210fedcba")
    assert trust.kind == "trust_invite"
    assert trust.origin == "https://www.openaw.org"
    assert trust.token == "mtr_9876543210fedcba"
    assert trust.accept_path == "/api/mesh/trusts/invites/mtr_9876543210fedcba/accept"

    # Local dev http://127.0.0.1 and http://localhost are allowed ONLY for dev/tests
    dev1 = parse_openaw_invite_url("http://127.0.0.1:8787/mesh/trust/mtr_localdev123456")
    assert dev1.origin == "http://127.0.0.1:8787"
    assert dev1.kind == "trust_invite"

    dev2 = parse_openaw_invite_url("http://localhost:8787/mesh/join/msh_localdev123456")
    assert dev2.origin == "http://localhost:8787"
    assert dev2.kind == "mesh_share"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "http://www.openaw.org/mesh/join/msh_abcdef1234567890",  # cleartext non-localhost
        "ftp://www.openaw.org/mesh/join/msh_abcdef1234567890",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://user:pass@www.openaw.org/mesh/trust/mtr_abcdef1234567890",
        "https://169.254.169.254/mesh/trust/mtr_abcdef1234567890",  # cloud metadata SSRF
        "https://10.0.0.1/mesh/join/msh_abcdef1234567890",  # RFC1918 SSRF
        "https://100.64.0.9/mesh/join/msh_abcdef1234567890",  # CGNAT SSRF
        "https://www.openaw.org/mesh/join/../../etc/passwd",  # traversal
        "https://www.openaw.org/mesh/join/short",  # bad token prefix/len
        "https://www.openaw.org/mesh/unknown/mtr_abcdef1234567890",
        "https://www.openaw.org/mesh/trust/mtr_abcdef1234567890#frag",
    ],
)
def test_parse_openaw_invite_url_rejects_unsafe_inputs(bad_url: str):
    with pytest.raises(MeshValidationError):
        parse_openaw_invite_url(bad_url)


# ---------------------------------------------------------------------------
# 2. No-Redirect SSRF Guard (mocked + real loopback HTTPServer)
# ---------------------------------------------------------------------------


def test_openaw_request_blocks_3xx_redirects_in_transport():
    calls = []

    def redirect_transport(
        method: str, url: str, headers: Mapping[str, str], body: Optional[bytes], timeout: float
    ) -> Tuple[int, bytes]:
        calls.append((method, url, dict(headers)))
        return 302, b""

    with pytest.raises(RedirectBlockedError):
        openaw_request_json(
            "POST",
            "https://www.openaw.org",
            "/api/mesh/trusts/invites/mtr_abcdef123456/accept",
            token=TEST_BEARER,
            payload={"mint_join_key": True},
            transport=redirect_transport,
        )
    assert len(calls) == 1


def test_default_urllib_transport_refuses_real_302_without_following():
    followed = threading.Event()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if self.path == "/redirect-me":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/stolen")
                self.end_headers()
            else:
                followed.set()
                self.send_response(200)
                self.end_headers()

        def log_message(self, *_args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(RedirectBlockedError):
            _default_openaw_transport(
                "POST",
                f"http://127.0.0.1:{port}/redirect-me",
                {"Authorization": f"Bearer {TEST_BEARER}", "X-OpenAW-CSRF": "1"},
                b"{}",
                5.0,
            )
        assert not followed.is_set(), "Redirect target was unexpectedly followed!"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 3. Auth Resolution (~/.aither/auth.json + OPENAW_TOKEN + non-interactive)
# ---------------------------------------------------------------------------


def test_resolve_auth_from_auth_json_and_env(tmp_path: Path):
    auth_file = _write_auth_json(tmp_path, TEST_BEARER)
    assert resolve_openaw_bearer(auth_path=auth_file, env={}) == TEST_BEARER
    assert (
        resolve_openaw_bearer(auth_path=auth_file, env={"OPENAW_TOKEN": "env_override_tok"})
        == "env_override_tok"
    )
    # Placeholder local root token must never be returned
    bad_auth = _write_auth_json(tmp_path / "bad", "aither_root_local")
    assert resolve_openaw_bearer(auth_path=bad_auth, env={}) == ""


def test_join_non_interactive_fails_cleanly_without_token(tmp_path: Path):
    missing_auth = tmp_path / ".aither" / "auth.json"
    with pytest.raises(MeshAuthError, match="adk login"):
        join_openaw_invite(
            "https://www.openaw.org/mesh/trust/mtr_abcdef1234567890",
            non_interactive=True,
            auth_path=missing_auth,
            aither_home=tmp_path / ".aither",
            env={},
        )


def test_join_interactive_invokes_login_and_proceeds(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    auth_file = aither_home / "auth.json"
    login_called = []

    def fake_login() -> int:
        login_called.append(True)
        _write_auth_json(tmp_path, TEST_BEARER)
        return 0

    def fake_transport(method, url, headers, body, timeout):
        assert headers["Authorization"] == f"Bearer {TEST_BEARER}"
        assert headers["X-OpenAW-CSRF"] == "1"
        if url.endswith("/accept"):
            return 200, json.dumps(
                {
                    "ok": True,
                    "trust": {
                        "id": "trs_live01",
                        "owner_login": "alice",
                        "my_role": "peer",
                        "direction": "mutual",
                    },
                    "peer_plane": {"id": "pln_bob1", "slug": "bob-plane"},
                    "join_bundle": {"server_url": "https://hs.aitherium.com", "preauth_key": None},
                }
            ).encode()
        if url.endswith("/api/mesh/a2a/agents"):
            return 201, json.dumps(
                {"ok": True, "agent": {"id": "agt_bob1", "slug": "awdk-bob"}}
            ).encode()
        raise AssertionError(f"Unexpected request: {method} {url}")

    res = join_openaw_invite(
        "https://www.openaw.org/mesh/trust/mtr_abcdef1234567890",
        no_wireguard=True,
        auth_path=auth_file,
        aither_home=aither_home,
        env={},
        transport=fake_transport,
        login_fn=fake_login,
        out=lambda _s: None,
    )
    assert login_called == [True]
    assert res["ok"] is True
    assert res["trust_id"] == "trs_live01"
    assert res["agent"]["agent_id"] == "agt_bob1"


# ---------------------------------------------------------------------------
# 4. Preauth Key 0o600 Temp File + --authkey-file + Unlink + Zero Secret Leak
# ---------------------------------------------------------------------------


def test_join_trust_invite_writes_600_authkey_file_unlinks_and_registers_agent(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    auth_file = _write_auth_json(tmp_path, TEST_BEARER)
    requests_seen: List[Tuple[str, str, Dict[str, str], Optional[Dict[str, Any]]]] = []
    observed_key_file: Dict[str, Any] = {}
    captured_lines: List[str] = []

    def fake_transport(method, url, headers, body, timeout):
        parsed_body = json.loads(body.decode("utf-8")) if body else None
        requests_seen.append((method, url, dict(headers), parsed_body))
        if url == "https://www.openaw.org/api/mesh/trusts/invites/mtr_abcdef1234567890/accept":
            assert headers["Authorization"] == f"Bearer {TEST_BEARER}"
            assert headers["X-OpenAW-CSRF"] == "1"
            assert headers["Origin"] == "https://www.openaw.org"
            assert parsed_body["mint_join_key"] is True
            return 200, json.dumps(
                {
                    "ok": True,
                    "accepted": True,
                    "trust": {
                        "id": "trs_trust99",
                        "owner_login": "alice",
                        "peer_login": "bob",
                        "my_role": "peer",
                        "direction": "mutual",
                    },
                    "peer_plane": {
                        "id": "pln_bob99",
                        "slug": "bob-home",
                        "server_url": "https://hs.aitherium.com",
                    },
                    "source_plane": {"id": "pln_alice1", "slug": "alice-home"},
                    "join_bundle": {
                        "server_url": "https://hs.aitherium.com",
                        "preauth_key": TEST_PREAUTH,
                        "acl_tag": "tag:tenant-bob-home",
                    },
                }
            ).encode()
        if url == "https://www.openaw.org/api/mesh/a2a/agents":
            assert parsed_body["trust_id"] == "trs_trust99"
            assert parsed_body["visibility"] == "trust"
            assert parsed_body["plane_id"] == "pln_bob99"
            assert parsed_body["endpoint_url"] == ""
            return 201, json.dumps(
                {"ok": True, "agent": {"id": "agt_local99", "slug": parsed_body["slug"]}}
            ).encode()
        raise AssertionError(f"Unexpected request: {method} {url}")

    def fake_runner(argv):
        # Raw preauth key MUST NEVER appear in argv
        assert all(TEST_PREAUTH not in arg for arg in argv), f"Preauth key leaked in argv: {argv}"
        assert argv[:5] == [
            "/usr/bin/awtunnel",
            "mesh",
            "join",
            "--server",
            "https://hs.aitherium.com",
        ]
        assert argv[5] == "--authkey-file"
        assert argv[7] == "--install"
        key_path = Path(argv[6])
        assert key_path.parent == aither_home / "mesh"
        assert key_path.is_file()
        if os.name == "posix":
            assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o600
        assert key_path.read_text(encoding="utf-8").strip() == TEST_PREAUTH
        observed_key_file["path"] = key_path
        return SimpleNamespace(returncode=0, stdout=f"Joined mesh (key={TEST_PREAUTH})", stderr="")

    res = join_openaw_invite(
        "https://www.openaw.org/mesh/trust/mtr_abcdef1234567890",
        agent_name="Bob Laptop",
        auth_path=auth_file,
        aither_home=aither_home,
        env={},
        transport=fake_transport,
        runner=fake_runner,
        which=lambda name: "/usr/bin/awtunnel" if name == "awtunnel" else None,
        out=captured_lines.append,
    )

    # Key file MUST be unlinked in finally:
    assert "path" in observed_key_file
    assert not observed_key_file["path"].exists()

    # Zero secret leakage in stdout, result dict, or persisted mesh_bridges.json
    joined_stdout = "\n".join(captured_lines)
    assert TEST_PREAUTH not in joined_stdout
    assert TEST_BEARER not in joined_stdout
    assert TEST_PREAUTH not in json.dumps(res)
    assert TEST_BEARER not in json.dumps(res)

    bridges_file = aither_home / "mesh_bridges.json"
    assert bridges_file.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(bridges_file).st_mode) == 0o600
    raw_bridges = bridges_file.read_text(encoding="utf-8")
    assert TEST_PREAUTH not in raw_bridges
    assert TEST_BEARER not in raw_bridges

    saved = load_mesh_bridges(path=bridges_file)
    assert len(saved) == 1
    assert saved[0]["origin"] == "https://www.openaw.org"
    assert saved[0]["trust_id"] == "trs_trust99"
    assert saved[0]["agent_id"] == "agt_local99"
    assert saved[0]["peer_login"] == "alice"
    assert saved[0]["plane_slug"] == "bob-home"
    assert saved[0]["enabled"] is True
    assert saved[0]["killswitched"] is False
    assert has_enabled_bridges(path=bridges_file) is True


def test_wireguard_keyfile_unlinked_even_when_subprocess_raises(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    seen_paths: List[Path] = []

    def exploding_runner(argv):
        p = Path(argv[argv.index("--authkey-file") + 1])
        seen_paths.append(p)
        assert p.is_file()
        raise OSError("simulated exec failure")

    with pytest.raises(OSError, match="simulated exec failure"):
        join_wireguard_with_preauth_key(
            "https://hs.aitherium.com",
            TEST_PREAUTH,
            aither_home=aither_home,
            runner=exploding_runner,
            which=lambda name: "/usr/bin/awtunnel" if name == "awtunnel" else None,
        )

    assert len(seen_paths) == 1
    assert not seen_paths[0].exists()


def test_join_mesh_share_respects_no_wireguard_and_no_agent_register(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    auth_file = _write_auth_json(tmp_path, TEST_BEARER)
    called_urls: List[str] = []
    runner_called = []

    def fake_transport(method, url, headers, body, timeout):
        called_urls.append(f"{method} {url}")
        return 200, json.dumps(
            {
                "ok": True,
                "accepted": True,
                "server_url": "https://hs.aitherium.com",
                "preauth_key": TEST_PREAUTH,
                "grant": {"owner_login": "carol", "acl_tag": "tag:user-bob"},
                "devices": [{"mesh_server": "https://hs.aitherium.com"}],
            }
        ).encode()

    res = join_openaw_invite(
        "https://www.openaw.org/mesh/join/msh_sharetoken123456",
        no_wireguard=True,
        no_agent_register=True,
        auth_path=auth_file,
        aither_home=aither_home,
        env={},
        transport=fake_transport,
        runner=lambda argv: runner_called.append(argv),
        out=lambda _s: None,
    )
    assert called_urls == [
        "POST https://www.openaw.org/api/mesh/shares/msh_sharetoken123456/accept"
    ]
    assert runner_called == []
    assert res["wireguard"]["skipped"] is True
    assert res["agent"]["registered"] is False


# ---------------------------------------------------------------------------
# 5. Pull-Based Outbound A2A Task Bridge (Round-Trip + Fail-Closed Kill-Switch)
# ---------------------------------------------------------------------------


def test_pull_bridge_full_task_round_trip(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    auth_file = _write_auth_json(tmp_path, TEST_BEARER)
    bridges_file = aither_home / "mesh_bridges.json"
    upsert_mesh_bridge(
        {
            "origin": "https://www.openaw.org",
            "trust_id": "trs_roundtrip1",
            "agent_id": "agt_bob1",
            "peer_login": "alice",
            "plane_slug": "bob-plane",
            "enabled": True,
        },
        path=bridges_file,
    )

    http_log: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []
    prompts_seen: List[str] = []

    def fake_transport(method, url, headers, body, timeout):
        assert headers["Authorization"] == f"Bearer {TEST_BEARER}"
        parsed_body = json.loads(body.decode("utf-8")) if body else None
        http_log.append((method, url, parsed_body))
        parts = urlsplit(url)
        qs = parse_qs(parts.query)

        if method == "GET" and parts.path == "/api/mesh/a2a/tasks":
            assert qs.get("role") == ["owner"]
            assert qs.get("state") == ["submitted"]
            assert qs.get("trust_id") == ["trs_roundtrip1"]
            return 200, json.dumps(
                {
                    "ok": True,
                    "tasks": [
                        {
                            "id": "tsk_abc12345",
                            "agent_id": "agt_bob1",
                            "trust_id": "trs_roundtrip1",
                            "caller_login": "alice",
                            "caller_agent_slug": "alice-agent",
                            "trust_killswitch_active": False,
                            "status": {"state": "submitted"},
                            "history": [
                                {
                                    "role": "user",
                                    "parts": [{"type": "text", "text": "Summarize repo status"}],
                                }
                            ],
                        }
                    ],
                }
            ).encode()

        if method == "PATCH" and parts.path == "/api/mesh/a2a/tasks/tsk_abc12345":
            assert headers["X-OpenAW-CSRF"] == "1"
            return 200, json.dumps(
                {
                    "ok": True,
                    "task": {"id": "tsk_abc12345", "status": {"state": parsed_body["state"]}},
                }
            ).encode()

        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    def fake_executor(task: Dict[str, Any], framed_prompt: str) -> Dict[str, Any]:
        prompts_seen.append(framed_prompt)
        assert "UNTRUSTED PEER A2A TASK" in framed_prompt
        assert "@alice (alice-agent)" in framed_prompt
        assert "Summarize repo status" in framed_prompt
        return {
            "reply": "All 42 checks passing.",
            "artifacts": [
                {"name": "summary.json", "parts": [{"type": "data", "data": {"passed": 42}}]}
            ],
        }

    bridge = OpenAWA2ABridge(
        bridges_path=bridges_file,
        auth_path=auth_file,
        env={},
        transport=fake_transport,
        executor=fake_executor,
    )
    summary = bridge.poll_once()

    assert summary["ok"] is True
    assert len(summary["processed"]) == 1
    assert summary["processed"][0] == {
        "task_id": "tsk_abc12345",
        "trust_id": "trs_roundtrip1",
        "state": "completed",
    }
    assert len(prompts_seen) == 1
    assert http_log[1][0] == "PATCH"
    assert http_log[1][2] == {"state": "working"}
    assert http_log[2][0] == "PATCH"
    assert http_log[2][2]["state"] == "completed"
    assert http_log[2][2]["reply"] == "All 42 checks passing."
    assert len(http_log[2][2]["artifacts"]) == 1


def test_pull_bridge_fail_closed_on_403_trust_killswitched_during_poll(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    auth_file = _write_auth_json(tmp_path, TEST_BEARER)
    bridges_file = aither_home / "mesh_bridges.json"
    upsert_mesh_bridge(
        {
            "origin": "https://www.openaw.org",
            "trust_id": "trs_killed1",
            "agent_id": "agt_bob1",
            "enabled": True,
        },
        path=bridges_file,
    )

    poll_calls = []
    executor_calls = []

    def fake_transport(method, url, headers, body, timeout):
        poll_calls.append((method, url))
        return 403, json.dumps(
            {
                "ok": False,
                "error": {
                    "code": "trust_killswitched",
                    "message": "Trust kill-switch is engaged",
                },
            }
        ).encode()

    bridge = OpenAWA2ABridge(
        bridges_path=bridges_file,
        auth_path=auth_file,
        env={},
        transport=fake_transport,
        executor=lambda t, p: executor_calls.append((t, p)),
    )
    summary1 = bridge.poll_once()

    assert len(summary1["killswitched"]) == 1
    assert summary1["killswitched"][0]["trust_id"] == "trs_killed1"
    assert summary1["killswitched"][0]["reason"] == "trust_killswitched"
    assert executor_calls == []

    # Persisted subscription is immediately marked killswitched + disabled
    stored = load_mesh_bridges(path=bridges_file)
    assert stored[0]["killswitched"] is True
    assert stored[0]["enabled"] is False
    assert stored[0]["killswitch_reason"] == "trust_killswitched"
    assert has_enabled_bridges(path=bridges_file) is False

    # Subsequent poll refuses to hit network or execute for the killswitched trust
    summary2 = bridge.poll_once()
    assert summary2["polled"] == []
    assert len(poll_calls) == 1
    assert executor_calls == []


def test_pull_bridge_fail_closed_on_403_trust_revoked_during_claim_never_executes_locally(
    tmp_path: Path,
):
    aither_home = tmp_path / ".aither"
    auth_file = _write_auth_json(tmp_path, TEST_BEARER)
    bridges_file = aither_home / "mesh_bridges.json"
    upsert_mesh_bridge(
        {
            "origin": "https://www.openaw.org",
            "trust_id": "trs_revoked1",
            "agent_id": "agt_bob1",
            "enabled": True,
        },
        path=bridges_file,
    )

    executor_calls = []

    def fake_transport(method, url, headers, body, timeout):
        if method == "GET":
            return 200, json.dumps(
                {
                    "ok": True,
                    "tasks": [
                        {
                            "id": "tsk_race0001",
                            "agent_id": "agt_bob1",
                            "trust_id": "trs_revoked1",
                            "caller_login": "mallory",
                            "status": {"state": "submitted"},
                            "history": [
                                {"role": "user", "parts": [{"type": "text", "text": "Run task"}]}
                            ],
                        }
                    ],
                }
            ).encode()
        if method == "PATCH":
            return 403, json.dumps(
                {"ok": False, "error": "trust_revoked", "message": "Revoked"}
            ).encode()
        raise AssertionError(method)

    bridge = OpenAWA2ABridge(
        bridges_path=bridges_file,
        auth_path=auth_file,
        env={},
        transport=fake_transport,
        executor=lambda t, p: executor_calls.append((t, p)),
    )
    summary = bridge.poll_once()

    assert executor_calls == [], "Local agent MUST NOT execute when PATCH working returns 403!"
    assert summary["processed"] == []
    assert summary["killswitched"][0]["reason"] == "trust_revoked"
    stored = load_mesh_bridges(path=bridges_file)
    assert stored[0]["killswitched"] is True
    assert stored[0]["enabled"] is False


def test_pull_bridge_reports_failed_state_and_scrubs_secrets_on_executor_error(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    auth_file = _write_auth_json(tmp_path, TEST_BEARER)
    bridges_file = aither_home / "mesh_bridges.json"
    upsert_mesh_bridge(
        {"origin": "https://www.openaw.org", "trust_id": "trs_err1", "enabled": True},
        path=bridges_file,
    )
    patches: List[Dict[str, Any]] = []

    def fake_transport(method, url, headers, body, timeout):
        if method == "GET":
            return 200, json.dumps(
                {
                    "ok": True,
                    "tasks": [
                        {
                            "id": "tsk_fail0001",
                            "trust_id": "trs_err1",
                            "status": {"state": "submitted"},
                            "history": [
                                {"role": "user", "parts": [{"type": "text", "text": "boom"}]}
                            ],
                        }
                    ],
                }
            ).encode()
        patches.append(json.loads(body.decode("utf-8")))
        return 200, b'{"ok": true}'

    def broken_executor(_task, _prompt):
        raise RuntimeError(f"daemon crashed with token {TEST_BEARER}")

    bridge = OpenAWA2ABridge(
        bridges_path=bridges_file,
        auth_path=auth_file,
        env={},
        transport=fake_transport,
        executor=broken_executor,
    )
    summary = bridge.poll_once()

    assert len(summary["failed"]) == 1
    assert patches[0]["state"] == "working"
    assert patches[1]["state"] == "failed"
    assert TEST_BEARER not in json.dumps(patches[1])
    assert "***REDACTED***" in patches[1]["error"]


def test_local_daemon_dispatch_refuses_non_loopback_and_talks_to_loopback(monkeypatch):
    with pytest.raises(MeshValidationError):
        _dispatch_to_local_daemon(
            {"id": "tsk_loop1"},
            "hello",
            daemon_url="https://evil.example:8099",
        )

    received: Dict[str, Any] = {}

    class _DaemonHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            received["path"] = self.path
            received["body"] = json.loads(raw.decode("utf-8"))
            payload = json.dumps({"response": "Local daemon reply", "artifacts": []}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _DaemonHandler)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        out = _dispatch_to_local_daemon(
            {"id": "tsk_local99"},
            frame_untrusted_peer_prompt(
                {"id": "tsk_local99", "caller_login": "alice", "history": []},
                origin="https://www.openaw.org",
            ),
            daemon_url=f"http://127.0.0.1:{port}",
        )
        assert out == {"reply": "Local daemon reply", "artifacts": []}
        assert received["path"] == "/chat"
        assert received["body"]["session_id"] == "openaw-a2a-tsk_local99"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 6. Direct WireGuard Peer Probe (`discover_wireguard_peer`)
# ---------------------------------------------------------------------------


def test_discover_wireguard_peer_found_and_graceful_missing():
    # Graceful None when awtunnel is unavailable
    assert (
        discover_wireguard_peer(
            "alice",
            which=lambda _n: None,
            find_spec=lambda _n: None,
        )
        is None
    )

    # Matches peer from `awtunnel mesh peers --json`
    peers_json = json.dumps(
        {
            "peers": [
                {
                    "hostname": "alice-workstation",
                    "ip": "100.64.0.14",
                    "online": True,
                    "tags": ["tag:tenant-alice"],
                }
            ]
        }
    )

    def fake_runner(argv):
        assert argv == ["/usr/bin/awtunnel", "mesh", "peers", "--json"]
        return SimpleNamespace(returncode=0, stdout=peers_json, stderr="")

    found = discover_wireguard_peer(
        "@alice",
        runner=fake_runner,
        which=lambda name: "/usr/bin/awtunnel" if name == "awtunnel" else None,
    )
    assert found is not None
    assert found["hostname"] == "alice-workstation"
    assert found["ip"] == "100.64.0.14"
    assert found["online"] is True
    assert found["direct"] is True

    # Unknown peer returns None
    assert (
        discover_wireguard_peer(
            "nobody",
            runner=fake_runner,
            which=lambda name: "/usr/bin/awtunnel" if name == "awtunnel" else None,
        )
        is None
    )


# ---------------------------------------------------------------------------
# 7. CLI Wiring & Backward Compatibility
# ---------------------------------------------------------------------------


def test_cli_parses_openaw_join_and_a2a_bridge_preserving_existing_join(tmp_path: Path):
    parser = adk_cli.get_parser()

    # New openAW invite URL form
    a1 = parser.parse_args(
        [
            "join",
            "https://www.openaw.org/mesh/trust/mtr_abcdef1234567890",
            "--no-wireguard",
            "--non-interactive",
            "--json",
        ]
    )
    assert a1.command == "join"
    assert a1.target == "https://www.openaw.org/mesh/trust/mtr_abcdef1234567890"
    assert a1.no_wireguard is True
    assert a1.non_interactive is True

    # Existing community GPU join form (100% backward compatible)
    a2 = parser.parse_args(["join", "--dry-run", "--model", "qwen3"])
    assert a2.command == "join"
    assert a2.target is None
    assert a2.dry_run is True
    assert a2.model == "qwen3"

    # Existing workspace join form (100% backward compatible)
    a3 = parser.parse_args(["join", "--workspace", "ws_aitherium", "--label", "desk"])
    assert a3.command == "join"
    assert a3.workspace == "ws_aitherium"
    assert a3.label == "desk"

    # New `adk a2a bridge` command
    a4 = parser.parse_args(
        [
            "a2a",
            "bridge",
            "--once",
            "--interval",
            "3",
            "--origin",
            "https://www.openaw.org",
            "--json",
        ]
    )
    assert a4.command == "a2a"
    assert a4.a2a_command == "bridge"
    assert a4.once is True
    assert a4.interval == 3.0
    assert a4.origin == "https://www.openaw.org"

    # `cmd_join` exits cleanly with code 2 on bad openAW URL
    rc_bad = cmd_join(
        argparse.Namespace(
            target="http://evil.example/mesh/join/msh_1234567890",
            json=True,
        )
    )
    assert rc_bad == 2

    # `run_a2a_cli --once` works end-to-end with empty bridge store
    lines: List[str] = []
    rc_bridge = run_a2a_cli(
        argparse.Namespace(
            a2a_command="bridge", once=True, interval=5.0, origin="", trust_id="", json=True
        ),
        bridges_path=tmp_path / "mesh_bridges.json",
        out=lines.append,
    )
    assert rc_bridge == 0
    assert json.loads("\n".join(lines))["ok"] is True
