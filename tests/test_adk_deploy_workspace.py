"""Unit tests for ``adk deploy --workspace <slug>`` and ``adk deploy status``.

All openAW HTTP and local runtime probes are mocked or bound strictly to
loopback ephemeral sockets (zero external network traffic).
"""

from __future__ import annotations

import http.server
import json
import os
import stat
import threading
from pathlib import Path
from typing import Any, Dict, List, Tuple
from urllib.parse import urlsplit

import pytest

from adk import cli as adk_cli
from adk.commands.deploy import (
    WORKFORCE_ALL_14,
    WORKFORCE_PRESETS,
    agy_url_for_agent,
    cmd_deploy_workspace,
    deploy_workspace,
    is_workspace_deploy_invocation,
    workspace_deploy_status,
)
from adk.mesh_trusts import MeshAPIError, MeshAuthError, MeshValidationError, RedirectBlockedError
from adk.openaw_a2a_bridge import load_mesh_bridges
from adk.openaw_fleet_bridge import OpenAWFleetBridge, enroll_workspace_fleet_bridge

TEST_BEARER = "openaw_pat_deploy_ws_secret_888888"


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


def _fake_local_runtime(method, url, headers, body, timeout):
    if ":8099/health" in url:
        body_obj = {"status": "healthy", "version": "4.2.25", "agent": "aither"}
        return 200, json.dumps(body_obj).encode()
    if ":8362/health" in url:
        return 200, json.dumps(
            {"ok": True, "sessions": 2, "harnesses_installed": ["awsh", "awdk", "claude"]}
        ).encode()
    return 404, b"{}"


# ---------------------------------------------------------------------------
# 1. CLI Parsing (new workspace deploy/status + legacy deploy preserved)
# ---------------------------------------------------------------------------


def test_cli_parses_workspace_deploy_and_status_while_preserving_legacy():
    parser = adk_cli.get_parser()

    a1 = parser.parse_args(
        [
            "deploy",
            "--workspace",
            "aitherium-wesyn",
            "--preset",
            "engineering_team",
            "--mode",
            "hybrid_burst",
            "--dry-run",
            "--json",
        ]
    )
    assert a1.command == "deploy"
    assert a1.component is None
    assert is_workspace_deploy_invocation(a1) is True
    assert a1.workspace == "aitherium-wesyn"
    assert a1.preset == "engineering_team"
    assert a1.mode == "hybrid_burst"
    assert a1.dry_run is True
    assert a1.as_json is True

    a2 = parser.parse_args(
        [
            "deploy",
            "--workspace",
            "aitherium-wesyn",
            "--agents",
            "atlas,iris,athena",
        ]
    )
    assert is_workspace_deploy_invocation(a2) is True
    assert a2.agents == "atlas,iris,athena"
    assert a2.mode == "local_twin"

    a3 = parser.parse_args(["deploy", "status", "--workspace", "aitherium-wesyn", "--json"])
    assert a3.component == "status"
    assert is_workspace_deploy_invocation(a3) is True
    assert a3.workspace == "aitherium-wesyn"
    assert a3.as_json is True

    # Flag before `status` subcommand also works cleanly
    a4 = parser.parse_args(["deploy", "--workspace", "aitherium-wesyn", "status"])
    assert a4.component == "status"
    assert a4.workspace == "aitherium-wesyn"

    # Legacy component deployments remain completely untouched
    a_node = parser.parse_args(["deploy", "node", "--dry-run"])
    assert a_node.component == "node"
    assert a_node.dry_run is True
    assert is_workspace_deploy_invocation(a_node) is False

    a_agent = parser.parse_args(["deploy", "agent", "mybot", "--dry-run"])
    assert a_agent.component == "agent"
    assert a_agent.dry_run is True
    assert is_workspace_deploy_invocation(a_agent) is False


def test_agy_url_mapping_for_special_and_standard_agents():
    assert agy_url_for_agent("iris", "aitherium-wesyn") == "https://eusyra.com/?ws=aitherium-wesyn"
    assert (
        agy_url_for_agent("athena", "aitherium-wesyn")
        == "https://aitherium.com/microsec?ws=aitherium-wesyn"
    )
    assert (
        agy_url_for_agent("aither", "aitherium-wesyn")
        == "https://aitherium.com/agy?ws=aitherium-wesyn"
    )
    assert (
        agy_url_for_agent("demiurge", "w/aitherium-wesyn")
        == "https://aitherium.com/demiurge?ws=aitherium-wesyn"
    )
    assert len(WORKFORCE_ALL_14) == 14
    assert WORKFORCE_PRESETS["all_14"] == WORKFORCE_ALL_14


# ---------------------------------------------------------------------------
# 2. Dry-Run Planned Diff (Zero Writes + AGY URLs)
# ---------------------------------------------------------------------------


def test_deploy_workspace_dry_run_skips_writes_and_reports_planned_diff(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    bridges_file = aither_home / "mesh_bridges.json"
    enroll_workspace_fleet_bridge(
        "https://www.openaw.org",
        "aitherium-wesyn",
        host_name="DESKTOP-EG38V5F",
        deployed_agents=["atlas"],
        execution_mode="local_twin",
        bridges_path=bridges_file,
    )
    before_bytes = bridges_file.read_bytes()
    remote_calls: List[str] = []

    res = deploy_workspace(
        "w/aitherium-wesyn",
        dry_run=True,
        daemon_url="http://127.0.0.1:8099",
        harness_url="http://127.0.0.1:8362",
        bridges_path=bridges_file,
        aither_home=aither_home,
        env={},
        transport=lambda m, u, h, b, t: (remote_calls.append(f"{m} {u}"), (200, b"{}"))[1],
        local_transport=_fake_local_runtime,
        gpu_probe=lambda: [{"name": "NVIDIA GeForce RTX 5090", "memory_total_mib": 32607}],
    )

    assert remote_calls == []
    assert bridges_file.read_bytes() == before_bytes
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["preset"] == "starter_3"
    assert res["execution_mode"] == "local_twin"
    assert res["planned_agents"] == ["atlas", "lyra", "demiurge"]
    assert res["added_agents"] == ["lyra", "demiurge"]
    assert res["unchanged_agents"] == ["atlas"]
    assert res["readiness"]["awdk_ready"] is True
    assert res["readiness"]["awsh_ready"] is True
    assert res["agents"][0]["agy_url"] == "https://aitherium.com/atlas?ws=aitherium-wesyn"


# ---------------------------------------------------------------------------
# 3. Live Provision + Atomic 0600 mesh_bridges.json Upsert + Fleet Heartbeat
# ---------------------------------------------------------------------------


def test_deploy_workspace_provisions_and_upserts_0600_bridge_for_fleet_heartbeat(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    auth_file = _write_auth_json(tmp_path, TEST_BEARER)
    bridges_file = aither_home / "mesh_bridges.json"
    # Pre-seed mail_bridge opt-in to prove deploy preserves existing workspace settings
    enroll_workspace_fleet_bridge(
        "https://www.openaw.org",
        "aitherium-wesyn",
        host_name="DESKTOP-EG38V5F",
        connection_id="wca_existing01",
        mail_bridge=True,
        mail_allowlist=["@aitherium.com"],
        bridges_path=bridges_file,
    )

    requests_seen: List[Tuple[str, str, Dict[str, str], Dict[str, Any]]] = []

    def fake_remote(method, url, headers, body, timeout):
        parsed = json.loads(body.decode("utf-8")) if body else {}
        requests_seen.append((method, url, dict(headers), parsed))
        path = urlsplit(url).path
        if method == "POST" and path == "/api/workspaces/aitherium-wesyn/workforce/provision":
            assert headers["Authorization"] == f"Bearer {TEST_BEARER}"
            assert headers["X-OpenAW-CSRF"] == "1"
            assert headers["Origin"] == "https://www.openaw.org"
            return 200, json.dumps(
                {
                    "ok": True,
                    "workspace": {"slug": "aitherium-wesyn", "name": "Aitherium WeSyn"},
                    "connection_id": "wca_existing01",
                    "provisioned": [
                        {
                            "id": "iris",
                            "name": "Iris",
                            "enabled": True,
                            "execution_mode": "hybrid_burst",
                            "target_host": parsed["target_host"],
                            "agy_url": "https://eusyra.com/",
                        },
                        {
                            "id": "demiurge",
                            "name": "Demiurge",
                            "enabled": True,
                            "execution_mode": "hybrid_burst",
                            "target_host": parsed["target_host"],
                            "agy_url": "https://aitherium.com/demiurge",
                        },
                    ],
                }
            ).encode()
        if method == "POST" and path == "/api/workspaces/aitherium-wesyn/connections":
            return 201, json.dumps({"ok": True, "connection": {"id": "wca_existing01"}}).encode()
        if method == "GET" and path == "/api/workspaces/aitherium-wesyn/decisions":
            return 200, json.dumps({"ok": True, "decisions": []}).encode()
        if method == "GET" and path == "/api/workspaces/aitherium-wesyn/fleet/mail/outbox":
            outbox_resp = {"ok": True, "mail_bridge_enabled": False, "messages": []}
            return 200, json.dumps(outbox_resp).encode()
        raise AssertionError(f"Unexpected call: {method} {url}")

    res = deploy_workspace(
        "aitherium-wesyn",
        agents="iris,demiurge",
        mode="hybrid_burst",
        daemon_url="http://127.0.0.1:8099",
        harness_url="http://127.0.0.1:8362",
        auth_path=auth_file,
        aither_home=aither_home,
        bridges_path=bridges_file,
        env={},
        transport=fake_remote,
        local_transport=_fake_local_runtime,
        gpu_probe=lambda: [{"name": "NVIDIA GeForce RTX 5090"}],
    )

    assert res["ok"] is True
    assert res["dry_run"] is False
    assert res["deployed_agents"] == ["iris", "demiurge"]
    assert res["agents"][0]["agy_url"] == "https://eusyra.com/?ws=aitherium-wesyn"
    assert res["agents"][1]["agy_url"] == "https://aitherium.com/demiurge?ws=aitherium-wesyn"

    # Verify exact provision payload
    assert len(requests_seen) == 1
    _m, _u, _h, prov_body = requests_seen[0]
    assert prov_body["agents"] == ["iris", "demiurge"]
    assert "preset" not in prov_body
    assert prov_body["execution_mode"] == "hybrid_burst"
    assert prov_body["connection_id"] == "wca_existing01"
    assert prov_body["target_host"] == prov_body["host_name"]

    # Verify 0600 permissions, preserved mail_bridge, and ZERO secrets
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(bridges_file).st_mode) == 0o600
    raw_file = bridges_file.read_text(encoding="utf-8")
    assert TEST_BEARER not in raw_file
    assert TEST_BEARER not in json.dumps(res)

    saved = load_mesh_bridges(path=bridges_file)
    assert len(saved) == 1
    assert saved[0]["deployed_agents"] == ["iris", "demiurge"]
    assert saved[0]["execution_mode"] == "hybrid_burst"
    assert saved[0]["connection_id"] == "wca_existing01"
    assert saved[0]["mail_bridge"] is True
    assert saved[0]["mail_allowlist"] == ["@aitherium.com"]

    # OpenAWFleetBridge immediately picks up deployed_agents + execution_mode in heartbeat
    fleet = OpenAWFleetBridge(
        bridges_path=bridges_file,
        aither_home=aither_home,
        auth_path=auth_file,
        decisions_dir=aither_home / "decisions",
        daemon_url="http://127.0.0.1:8099",
        harness_url="http://127.0.0.1:8362",
        transport=fake_remote,
        local_transport=_fake_local_runtime,
        gpu_probe=lambda: [],
        notify_on_raise=False,
        env={},
    )
    tick = fleet.tick_once(force_heartbeat=True)
    assert tick["ok"] is True
    hb_readiness = tick["heartbeats"][0]["readiness"]
    assert hb_readiness["deployed_agents"] == ["iris", "demiurge"]
    assert hb_readiness["execution_mode"] == "hybrid_burst"


# ---------------------------------------------------------------------------
# 4. Status Parity Merge (remote /workforce + local mesh_bridges.json)
# ---------------------------------------------------------------------------


def test_workspace_deploy_status_merges_remote_and_local_parity(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    auth_file = _write_auth_json(tmp_path, TEST_BEARER)
    bridges_file = aither_home / "mesh_bridges.json"
    enroll_workspace_fleet_bridge(
        "https://www.openaw.org",
        "aitherium-wesyn",
        host_name="DESKTOP-EG38V5F",
        deployed_agents=["atlas", "lyra", "vera"],
        execution_mode="local_twin",
        bridges_path=bridges_file,
    )

    def fake_remote(method, url, headers, body, timeout):
        assert method == "GET"
        assert url == "https://www.openaw.org/api/workspaces/aitherium-wesyn/workforce"
        return 200, json.dumps(
            {
                "ok": True,
                "workspace": {"slug": "aitherium-wesyn", "name": "WeSyn", "visibility": "private"},
                "total_roster": 14,
                "connections": [{"id": "wca_1", "host_name": "DESKTOP-EG38V5F"}],
                "agents": [
                    {
                        "id": "atlas",
                        "name": "Atlas",
                        "enabled": True,
                        "execution_mode": "local_twin",
                        "target_host": "DESKTOP-EG38V5F",
                        "agy_url": "https://aitherium.com/atlas?ws=aitherium-wesyn",
                    },
                    {
                        "id": "lyra",
                        "name": "Lyra",
                        "enabled": True,
                        "execution_mode": "managed_cloud_twin",
                        "target_host": "cloud",
                        "agy_url": "https://aitherium.com/lyra",
                    },
                    {
                        "id": "demiurge",
                        "name": "Demiurge",
                        "enabled": True,
                        "execution_mode": "local_twin",
                        "target_host": "DESKTOP-EG38V5F",
                        "agy_url": "https://aitherium.com/demiurge",
                    },
                    {
                        "id": "vera",
                        "name": "Vera",
                        "enabled": False,
                        "execution_mode": "local_twin",
                        "target_host": "",
                        "agy_url": "https://aitherium.com/vera",
                    },
                ],
            }
        ).encode()

    status = workspace_deploy_status(
        "aitherium-wesyn",
        daemon_url="http://127.0.0.1:8099",
        harness_url="http://127.0.0.1:8362",
        auth_path=auth_file,
        aither_home=aither_home,
        bridges_path=bridges_file,
        env={},
        transport=fake_remote,
        local_transport=_fake_local_runtime,
        gpu_probe=lambda: [],
    )

    assert status["ok"] is True
    by_id = {r["id"]: r for r in status["agents"]}
    assert by_id["atlas"]["parity"] == "in_sync"
    assert by_id["lyra"]["parity"] == "mode_drift"
    assert by_id["lyra"]["agy_url"] == "https://aitherium.com/lyra?ws=aitherium-wesyn"
    assert by_id["demiurge"]["parity"] == "cloud_only"
    assert by_id["vera"]["parity"] == "local_only"
    assert status["counts"]["in_sync"] == 1
    assert status["counts"]["mode_drift"] == 1
    assert status["counts"]["cloud_only"] == 1
    assert status["counts"]["local_only"] == 1

    # Also test CLI formatter exit code & table output
    parser = adk_cli.get_parser()
    args = parser.parse_args(["deploy", "status", "--workspace", "aitherium-wesyn"])
    lines: List[str] = []
    rc = cmd_deploy_workspace(
        args,
        auth_path=auth_file,
        aither_home=aither_home,
        bridges_path=bridges_file,
        env={},
        transport=fake_remote,
        local_transport=_fake_local_runtime,
        gpu_probe=lambda: [],
        out=lines.append,
    )
    assert rc == 0
    rendered = "\n".join(lines)
    assert "w/aitherium-wesyn" in rendered
    assert "mode_drift" in rendered
    assert "https://aitherium.com/atlas?ws=aitherium-wesyn" in rendered


# ---------------------------------------------------------------------------
# 5. Security Guards: SSRF, Redirects, Auth, Plutus 403 Owner Gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_origin",
    [
        "http://www.openaw.org",
        "https://169.254.169.254",
        "https://10.0.0.1",
        "https://user:pass@www.openaw.org",
    ],
)
def test_deploy_workspace_rejects_unsafe_origins_and_bad_flags(bad_origin: str, tmp_path: Path):
    with pytest.raises(MeshValidationError):
        deploy_workspace("aitherium-wesyn", openaw_url=bad_origin, dry_run=True)

    with pytest.raises(MeshValidationError):
        deploy_workspace("../etc", dry_run=True)

    with pytest.raises(MeshValidationError):
        deploy_workspace("aitherium-wesyn", agents="atlas", preset="starter_3", dry_run=True)


def test_deploy_workspace_blocks_real_loopback_302_redirect(tmp_path: Path):
    auth_file = _write_auth_json(tmp_path, TEST_BEARER)
    followed = threading.Event()

    class _RedirHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if self.path.endswith("/provision"):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/stolen")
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
            deploy_workspace(
                "aitherium-wesyn",
                openaw_url=f"http://127.0.0.1:{port}",
                auth_path=auth_file,
                aither_home=tmp_path / ".aither",
                env={},
                local_transport=_fake_local_runtime,
                gpu_probe=lambda: [],
            )
        assert not followed.is_set()
    finally:
        server.shutdown()
        server.server_close()


def test_deploy_workspace_plutus_403_and_missing_auth_never_mutate_bridges(tmp_path: Path):
    aither_home = tmp_path / ".aither"
    bridges_file = aither_home / "mesh_bridges.json"

    # Missing Bearer token fails cleanly
    with pytest.raises(MeshAuthError):
        deploy_workspace(
            "aitherium-wesyn",
            auth_path=aither_home / "missing-auth.json",
            aither_home=aither_home,
            bridges_path=bridges_file,
            env={},
            local_transport=_fake_local_runtime,
            gpu_probe=lambda: [],
        )
    assert not bridges_file.exists()

    # Plutus 403 owner-gate rejection via CLI returns exit 1, zero secret echo, no bridge write
    auth_file = _write_auth_json(tmp_path, TEST_BEARER)

    def plutus_403(method, url, headers, body, timeout):
        return 403, json.dumps(
            {
                "ok": False,
                "error": {
                    "code": "plutus_owner_required",
                    "message": f"Only workspace owners can enable Plutus (tok={TEST_BEARER})",
                },
            }
        ).encode()

    parser = adk_cli.get_parser()
    args = parser.parse_args(
        ["deploy", "--workspace", "aitherium-wesyn", "--agents", "plutus", "--json"]
    )
    out_lines: List[str] = []
    rc = cmd_deploy_workspace(
        args,
        auth_path=auth_file,
        aither_home=aither_home,
        bridges_path=bridges_file,
        env={},
        transport=plutus_403,
        local_transport=_fake_local_runtime,
        gpu_probe=lambda: [],
        out=out_lines.append,
    )
    assert rc == 1
    assert not bridges_file.exists()
    raw_out = "\n".join(out_lines)
    assert TEST_BEARER not in raw_out
    parsed = json.loads(raw_out)
    assert parsed["ok"] is False
    assert parsed["status"] == 403
    assert parsed["error"] == "plutus_owner_required"
    assert "workspace-owner gated" in parsed["message"]

    # Missing --workspace returns exit 2
    args_missing = parser.parse_args(["deploy", "status", "--json"])
    out2: List[str] = []
    assert cmd_deploy_workspace(args_missing, out=out2.append) == 2
    assert json.loads("\n".join(out2))["error"] == "validation_error"

    # Direct API call also raises MeshAPIError on 403
    with pytest.raises(MeshAPIError) as exc_info:
        deploy_workspace(
            "aitherium-wesyn",
            agents="plutus",
            auth_path=auth_file,
            aither_home=aither_home,
            bridges_path=bridges_file,
            env={},
            transport=plutus_403,
            local_transport=_fake_local_runtime,
            gpu_probe=lambda: [],
        )
    assert exc_info.value.status == 403
    assert TEST_BEARER not in str(exc_info.value)
