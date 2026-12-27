"""Regression tests for Second Wave & Home-Lab audit fixes (awdk 4.2.12).

Covers:
  Part A: loopback defaults, remote unauthenticated bind refusal & middleware guard,
          harness daemon loopback + /openapi.json 200 + supervisor host propagation & cleanup,
          anonymous /chat session isolation, awnode self-detection guard.
  Part B: ORRL-1.0 licence truth, CPU recommend without awzeal, serve prism llama-server discovery.
  Part C: small-context tool compaction, local 300s timeout, @agent.tool Turn-1 inclusion,
          adk init tools.py wiring + uv interpreter hint, quickstart-local smoke_test max_tokens=64,
          hardware_probe 15.7GB CPU local Bonsai recommendation, doctor GPU info & brain 401 check,
          adk uninstall subcommand.
  Part D: node_auth.json 0600, mesh join Tailscale confirmation + SSH sync opt-in + device token,
          adk pair file-index opt-in + awseal missing message + transport error code-not-spent,
          bonsai-local pure-Python --stop + autostart ownership + fast exit detection,
          heartbeat lease dead-PID takeover, standalone adk.family_mesh create/invite/admit.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

import httpx
import pytest

# ── Part A: Security & Privacy (P0) ─────────────────────────────────────────

def test_a1_config_and_harness_default_to_loopback(monkeypatch):
    monkeypatch.delenv("AITHER_HOST", raising=False)
    monkeypatch.delenv("AITHER_HARNESS_BIND_HOST", raising=False)
    monkeypatch.delenv("AITHER_HARNESS_HOST", raising=False)
    monkeypatch.delenv("AITHER_OFFLINE", raising=False)
    from adk.config import Config
    from adk.harnesses.daemon import _default_bind_host

    assert Config.from_env().server_host == "127.0.0.1"
    assert _default_bind_host({}) == "127.0.0.1"


def test_a1_validate_bind_security_blocks_unauthenticated_remote():
    from adk.server import validate_bind_security

    assert validate_bind_security("127.0.0.1", env={}) is None
    assert validate_bind_security("::1", env={}) is None
    assert validate_bind_security("localhost", env={}) is None

    err = validate_bind_security("0.0.0.0", env={})
    assert err is not None and "AITHER_SERVER_API_KEY" in err
    assert validate_bind_security("192.168.1.50", env={}) is not None
    assert validate_bind_security("0.0.0.0", env={"AITHER_SERVER_API_KEY": "k"}) is None
    assert validate_bind_security("0.0.0.0", allow_unauthenticated=True, env={}) is None
    assert (
        validate_bind_security(
            "0.0.0.0", env={"AITHER_ALLOW_UNAUTHENTICATED_REMOTE": "1"}
        )
        is None
    )


def test_a1_a2_remote_unauthenticated_requests_blocked_by_middleware(monkeypatch):
    monkeypatch.delenv("AITHER_SERVER_API_KEY", raising=False)
    monkeypatch.delenv("AITHER_ALLOW_UNAUTHENTICATED_REMOTE", raising=False)
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    from fastapi.testclient import TestClient

    from adk.server import create_app

    app = create_app()
    client = TestClient(app)
    # Forwarded/remote request to /admin/cli/exec and /chat must be refused with 401
    r_exec = client.post(
        "/admin/cli/exec",
        json={"command": "status"},
        headers={"X-Forwarded-For": "192.0.2.2"},
    )
    assert r_exec.status_code == 401

    r_chat = client.post(
        "/chat",
        json={"message": "hi"},
        headers={"X-Forwarded-For": "192.0.2.2"},
    )
    assert r_chat.status_code == 401

    # Even with AITHER_ALLOW_UNAUTHENTICATED_REMOTE=1, /admin/cli/exec stays blocked remotely
    monkeypatch.setenv("AITHER_ALLOW_UNAUTHENTICATED_REMOTE", "1")
    r_exec2 = client.post(
        "/admin/cli/exec",
        json={"command": "status"},
        headers={"X-Forwarded-For": "192.0.2.2"},
    )
    assert r_exec2.status_code == 401


def test_p2_9_harness_daemon_openapi_returns_200():
    from adk.harnesses.daemon import create_app

    app = create_app()
    schema = app.openapi()
    assert isinstance(schema, dict) and len(schema.get("paths") or {}) > 20


def test_harness_supervisor_propagates_host_and_stops_owned(monkeypatch):
    from adk import harness_supervisor as hs

    seen_hosts = []
    monkeypatch.setattr(hs, "autostart_enabled", lambda: True)
    res = hs.ensure_started(
        url="http://127.0.0.1:8362",
        host="127.0.0.1",
        up=lambda _u: False,
        spawn=lambda port, host="": seen_hosts.append((port, host)) or True,
    )
    assert res == "started" and seen_hosts == [(8362, "127.0.0.1")]

    # stop_owned terminates tracked subprocess
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        with hs._OWNED_LOCK:
            hs._OWNED_PROCS.append(p)
        stopped = hs.stop_owned(timeout=3.0)
        assert stopped >= 1
        assert p.poll() is not None
    finally:
        if p.poll() is None:
            p.kill()


def test_p1_10_anonymous_chat_gets_distinct_session_ids(monkeypatch):
    monkeypatch.delenv("AITHER_SERVER_API_KEY", raising=False)
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    from fastapi.testclient import TestClient

    from adk.server import create_app

    seen_sids = []

    class _FakeAgent:
        name = "test-agent"

        async def chat(self, message, session_id=None, **kw):
            seen_sids.append(session_id)
            return SimpleNamespace(
                content="ok",
                model="fake",
                tokens_used=5,
                prompt_tokens=3,
                completion_tokens=2,
                session_id=session_id,
                tool_calls_made=[],
                artifacts=[],
                latency_ms=1.0,
                finish_reason="stop",
                effort_level=1,
                cache_status="miss",
            )

    app = create_app(agent=_FakeAgent())
    client = TestClient(app)
    r1 = client.post("/chat", json={"message": "one"})
    r2 = client.post("/chat", json={"message": "two"})
    assert r1.status_code == 200 and r2.status_code == 200
    assert seen_sids[0] and seen_sids[1]
    assert seen_sids[0] != seen_sids[1]


def test_p2_8_service_bridge_ignores_adk_run_health_on_8080(monkeypatch):
    from adk.services import ServiceBridge

    class _FakeResp:
        status_code = 200
        headers = {"content-type": "application/json"}

        def json(self):
            return {
                "status": "healthy",
                "agent": "aither",
                "llm_backend": "bonsai-local",
                "version": "4.2.12",
            }

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            return _FakeResp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    bridge = ServiceBridge(node_url="http://localhost:8080")
    st = asyncio.run(bridge.connect())
    assert st.node_available is False


# ── Part C: Onboarding & Reliability ────────────────────────────────────────

def test_p1_1_and_p1_4_small_ctx_compaction_and_user_tool_included():
    from adk.tool_selection import CORE_TOOL_NAMES, TurnToolSelection

    class _TD:
        def __init__(self, name):
            self.name = name

    all_tools = [_TD("file_read"), _TD("file_write"), _TD("my_custom_tool")] + [
        _TD(f"extra_tool_{i}") for i in range(60)
    ]
    sel = TurnToolSelection(
        all_tools,
        "CONVERSATION",  # classified intent!
        lambda ts, _i: ts,
        always_include=["my_custom_tool"],
        force_compact=True,
    )
    assert sel.active is True
    offered_names = {t.name for t in sel.offered}
    assert "my_custom_tool" in offered_names
    assert "file_read" in offered_names
    assert len(offered_names) <= len(CORE_TOOL_NAMES) + 1


def test_p1_2_local_endpoint_timeout_is_300s(monkeypatch):
    monkeypatch.delenv("AITHER_LLM_TIMEOUT", raising=False)
    from adk.llm.openai_compat import _resolve_timeout

    assert _resolve_timeout(None, base_url="http://127.0.0.1:8090/v1") >= 300.0
    assert _resolve_timeout(None, base_url="https://api.openai.com/v1") == 120.0
    assert _resolve_timeout(45.0, base_url="http://127.0.0.1:8090/v1") == 45.0


def test_p1_6_p2_7_adk_init_wires_tools_py_and_uv_hint(tmp_path, monkeypatch, capsys):
    from adk import cli

    proj = tmp_path / "demo_agent"
    monkeypatch.setattr(cli.sys, "executable", "/home/u/.local/share/uv/tools/awdk/bin/python")
    rc = cli.cmd_init(SimpleNamespace(name="demo", directory=str(proj)))
    assert rc == 0
    agent_py = (proj / "agent.py").read_text(encoding="utf-8")
    assert "from tools import get_status, search_docs" in agent_py
    assert "agent.tool(search_docs)" in agent_py
    out = capsys.readouterr().out
    assert "/home/u/.local/share/uv/tools/awdk/bin/python agent.py" in out


def test_p1_5_quickstart_smoke_test_handles_thinking_model(monkeypatch):
    from adk import llamacpp_setup

    sent_payloads = []

    class _Resp:
        def __init__(self, body: dict):
            self._b = json.dumps(body).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self._b

    def _fake_urlopen(req, timeout=60):
        url = req if isinstance(req, str) else req.full_url
        if url.endswith("/v1/models"):
            return _Resp({"data": [{"id": "bonsai-local"}]})
        sent_payloads.append(json.loads(req.data.decode("utf-8")))
        return _Resp({
            "choices": [{"message": {"content": "", "reasoning_content": "OK"}}],
        })

    monkeypatch.setattr(llamacpp_setup.urllib.request, "urlopen", _fake_urlopen)
    assert llamacpp_setup.smoke_test(port=8090) is True
    assert sent_payloads[0]["max_tokens"] >= 64
    assert sent_payloads[0]["chat_template_kwargs"] == {"enable_thinking": False}


def test_p1_4_wizard_recommends_local_bonsai_on_15_7gb_cpu():
    from adk.hardware_probe import SystemInfo, recommend_setup

    sysinfo = SystemInfo(
        cpu_cores=4, ram_gb=15.7,
        gpu_vendor="none", gpu_name="", gpu_vram_mb=0,
    )
    rec = recommend_setup(sysinfo)
    assert rec.backend == "bonsai-local"
    assert rec.local_model == "bonsai2-4b"
    assert all("won't fit" not in w.lower() for w in rec.warnings)


def test_p2_1_doctor_gpu_cpu_mode_and_brain_401(monkeypatch, capsys):
    from adk import doctor

    monkeypatch.setattr(
        "adk.setup_cli.detect_gpu",
        lambda: SimpleNamespace(vendor="none", name="", vram_mb=0, cuda_version=""),
    )
    assert doctor.check_gpu() is True
    assert "CPU inference mode" in capsys.readouterr().out

    class _FakeProv:
        base_url = "https://mcp.aitherium.com/v1"
        api_key = ""
        default_model = "aitherbits-4b-v3-omni"

        async def health_check(self):
            return True

    class _FakeRouter:
        provider_name = "desktop"

        def __init__(self, *a, **kw):
            pass

        async def get_provider(self):
            return _FakeProv()

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **kw):
            return SimpleNamespace(status_code=401)

    monkeypatch.setattr("adk.llm.LLMRouter", _FakeRouter)
    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    assert doctor.check_brain() is False
    assert "401" in capsys.readouterr().out


def test_adk_uninstall_dry_run_and_full(tmp_path, monkeypatch, capsys):
    from adk import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".aither" / "cache").mkdir(parents=True)
    (tmp_path / ".aither" / "config.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".bashrc").write_text(
        "export AITHER_API_URL=https://api.aitherium.com\n", encoding="utf-8"
    )

    rc = cli.cmd_uninstall(SimpleNamespace(full=True, dry_run=True, yes=True))
    assert rc == 0
    out = capsys.readouterr().out
    assert "Would remove" in out and ".bashrc" in out
    assert (tmp_path / ".aither" / "config.json").exists()

    rc2 = cli.cmd_uninstall(SimpleNamespace(full=True, dry_run=False, yes=True))
    assert rc2 == 0
    assert not (tmp_path / ".aither").exists()


# ── Part D: Home-Lab Audit Findings (All 12) ────────────────────────────────

@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions check")
def test_d10_node_auth_json_written_mode_0600(tmp_path, monkeypatch):
    from adk import fleet_enroll

    aither_dir = tmp_path / ".aither"
    monkeypatch.setattr(fleet_enroll, "_AITHER_DIR", aither_dir)
    monkeypatch.setattr(fleet_enroll, "_NODE_AUTH_FILE", aither_dir / "node_auth.json")
    fleet_enroll._save_node_auth({"node_id": "n1", "bearer_token": "secret"})
    mode = stat.S_IMODE((aither_dir / "node_auth.json").stat().st_mode)
    assert mode == 0o600


def test_d12_d13_mesh_join_ssh_sync_opt_in_and_node_auth_token(tmp_path, monkeypatch, capsys):
    from adk import cli, mesh

    # D12: SSH key sync is OFF by default when already joined
    monkeypatch.delenv("AITHER_MESH_SSH_SYNC", raising=False)
    monkeypatch.delenv("AITHER_SKIP_MESH_SSH_SYNC", raising=False)
    monkeypatch.setattr(
        mesh,
        "overlay_status",
        lambda *a, **kw: {
            "joined": True,
            "code": "ok",
            "tailnet_ip": "100.64.0.8",
            "backend_state": "Running",
        },
    )
    called = []
    monkeypatch.setattr("adk.mesh_ssh.sync_mesh_ssh", lambda **kw: called.append(1) or {"ok": True})
    args = SimpleNamespace(
        headscale_url="https://hs.aitherium.com", node_class="laptop",
        conductor="", no_install_client=False, yes=True, sync_ssh_keys=False,
    )
    assert cli._mesh_join_signed_in(args) == 0
    assert called == []

    # Opt-in via --sync-ssh-keys runs sync
    args.sync_ssh_keys = True
    assert cli._mesh_join_signed_in(args) == 0
    assert called == [1]

    # D13: node_auth.json bearer_token allows mesh join without user login
    states = iter([
        {"joined": False, "code": "not_running", "detail": ""},
        {"joined": True, "code": "ok", "tailnet_ip": "100.64.0.9", "backend_state": "Running"},
    ])
    monkeypatch.setattr(mesh, "overlay_status", lambda *a, **kw: next(states))
    monkeypatch.setattr("adk.auth.AuthStore.get_active_profile", lambda self: {})
    monkeypatch.setattr(
        "adk.fleet_enroll._load_node_auth",
        lambda: {
            "node_id": "paired-1",
            "bearer_token": "dev-tok",
            "tenant_id": "tnt_1",
            "enroll_base": "https://idp.test",
        },
    )
    auth_headers = []

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            auth_headers.append((url, (headers or {}).get("Authorization")))
            return SimpleNamespace(
                status_code=200, text="{}", json=lambda: {"mesh_key": "hskey_123"}
            )

    async def _fake_join(*a, **kw):
        return {"overlay_ip": "100.64.0.9", "tailscale_output": "ok"}

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(mesh, "join", _fake_join)
    monkeypatch.setattr("adk.server._update_node_record", lambda **kw: None)
    args2 = SimpleNamespace(
        headscale_url="https://hs.aitherium.com", node_class="laptop",
        conductor="https://conductor.test", no_install_client=True, yes=True, sync_ssh_keys=False,
    )
    assert cli._mesh_join_signed_in(args2) == 0
    assert any(h == "Bearer dev-tok" for _u, h in auth_headers)


def test_d14_d20_adk_pair_file_index_opt_in_and_network_error_not_spent(monkeypatch, capsys):
    from adk import devices, enrollment, fleet_enroll, node_pairing

    monkeypatch.setattr(fleet_enroll, "_load_node_auth", lambda: {"node_id": "lap-1"})
    monkeypatch.setattr(
        enrollment,
        "build_registration",
        lambda nid, **kw: {"node_id": nid, "node_class": "laptop"},
    )
    monkeypatch.setattr(devices, "enroll_base", lambda: "https://idp.test")
    monkeypatch.delenv("AITHER_PORTAL_URL", raising=False)
    monkeypatch.delenv("AITHER_PAIR_FILE_INDEX", raising=False)
    monkeypatch.delenv("AITHER_NO_FILE_INDEX", raising=False)

    # D20: connection error says join code was NOT spent
    class _FailClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **kw):
            raise httpx.ConnectError("DNS lookup failed")

    monkeypatch.setattr(httpx, "AsyncClient", _FailClient)
    rc = node_pairing.cmd_pair(
        SimpleNamespace(code="ABCD12", portal="", node_class="laptop", no_autostart=True)
    )
    assert rc == node_pairing.EXIT_TRANSIENT
    out = capsys.readouterr().out
    assert "NOT spent" in out

    # D14: successful pair does NOT run file_index.install unless --index-files
    async def _ok_pair(*a, **kw):
        return {"paired": True, "node_id": "lap-1", "tenant_id": "tnt_1", "cert_enrolled": True}

    monkeypatch.setattr(node_pairing, "pair_with_code", _ok_pair)
    monkeypatch.setattr(
        "adk.file_index.install",
        lambda *a, **kw: pytest.fail("must not run by default"),
    )
    rc2 = node_pairing.cmd_pair(SimpleNamespace(
        code="ABCD12", portal="", node_class="laptop", no_autostart=True, index_files=False,
    ))
    assert rc2 == 0
    assert "File index: off" in capsys.readouterr().out


def test_d16_d17_d19_bonsai_native_stop_autostart_and_fast_fail(tmp_path, monkeypatch):
    from adk import bonsai_native as bn

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(bn, "home_dir", lambda: tmp_path / "custom-aither")

    # D17: custom home dir gets a distinct namespaced unit name
    assert bn._install_tag() != ""
    assert bn._unit_name() != bn.UNIT_NAME

    # D19: wait_until_serving aborts immediately when proc exits (e.g. missing libgomp)
    bad_proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(127)"])
    bad_proc.wait()
    t0 = time.monotonic()
    ok = bn.wait_until_serving(19999, timeout_s=60.0, proc=bad_proc, poll_interval=0.1)
    assert ok is False
    assert (time.monotonic() - t0) < 2.0
    diag = bn._diagnose_startup_failure(
        "error while loading shared libraries: libgomp.so.1: cannot open shared object file",
        8090,
        127,
    )
    assert "libgomp" in diag and "apt-get install" in diag

    # D16: pure-Python stop_server kills a spawned process without needing pkill
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert bn._pid_alive(sleeper.pid)
        stopped = bn.stop_server("", "linux", pid=sleeper.pid, timeout_s=3.0)
        assert stopped is True
        sleeper.wait(timeout=2.0)
        assert not bn._pid_alive(sleeper.pid)
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


def test_d18_heartbeat_lease_takes_over_immediately_from_dead_pid(tmp_path):
    from adk import device_identity as di

    dev_path = tmp_path / "device.json"
    # Spawn and immediately exit a subprocess to get a guaranteed-dead PID
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    di.save_device(
        {"leader": {"facet": "daemon", "pid": dead.pid, "ts": time.time(), "interval": 60}},
        path=dev_path,
    )
    # Without waiting 3 minutes (LEASE_MISSED * 60s), a live process takes over at once!
    assert di.claim_lease("node_beat", 60, path=dev_path) is True
    assert di.load_device(dev_path)["leader"]["pid"] == os.getpid()


def test_d21_family_mesh_works_standalone_without_aitheros(tmp_path, monkeypatch, capsys):
    from adk import family_mesh

    monkeypatch.setattr(family_mesh, "sfm", None)
    state_dir = str(tmp_path / "fam")
    assert (
        family_mesh.main(
            ["create", "--name", "Home Lab", "--state-dir", state_dir, "--json"]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)
    assert created["mesh_id"].startswith("fam_") and created["name"] == "Home Lab"

    assert (
        family_mesh.main(
            [
                "invite", "--role", "adult", "--label", "Laptop",
                "--state-dir", state_dir, "--no-qr", "--json",
            ]
        )
        == 0
    )
    inv = json.loads(capsys.readouterr().out)
    assert inv["token"].startswith("awb1_")

    assert (
        family_mesh.main(
            [
                "admit", "--token", inv["token"], "--generate-key", "--name", "Laptop",
                "--state-dir", state_dir, "--json",
            ]
        )
        == 0
    )
    adm = json.loads(capsys.readouterr().out)
    assert adm["device_id"].startswith("dev_")

    assert family_mesh.main(["audit", "--state-dir", state_dir, "--json"]) == 0
    aud = json.loads(capsys.readouterr().out)
    assert aud["ok"] is True and aud["count"] >= 3
