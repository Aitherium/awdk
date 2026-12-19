"""Track 3 tests: :8362 /solve, /v1/fusion/*, /codegraph/query, MCP parity,
`adk fusion` CLI, `adk harness install` + `awskills` probe, Windows :8363 /
Session 0 guard, and `ecosystem.yaml` awsh-first harness_surfaces.
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

fastapi = pytest.importorskip("fastapi", reason="daemon tests need fastapi")
from fastapi.responses import JSONResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from adk import cli as adk_cli  # noqa: E402
from adk import harness_parts  # noqa: E402
from adk.harnesses import daemon, mcp_stdio  # noqa: E402
from adk.harnesses.manager import SessionManager  # noqa: E402
from adk.reasoning.solve import _shell  # noqa: E402

TOKEN = "test-track3-bearer-token"


@pytest.fixture()
def client(tmp_path):
    manager = SessionManager(root=tmp_path)
    app = daemon.create_app(manager=manager, token=TOKEN)
    with TestClient(app) as tc:
        yield tc
    manager.stop_all()


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


# ── 1. POST /solve on :8362 ──────────────────────────────────────────────────


def test_post_solve_requires_auth(client):
    assert client.post("/solve", json={"env": "toy"}).status_code == 401


def test_post_solve_invokes_run_bounded_solve_and_returns_structured_json(client, monkeypatch):
    seen: list[dict[str, Any]] = []

    def fake_solve(args: dict[str, Any]) -> dict[str, Any]:
        seen.append(dict(args))
        return {
            "exit_code": 0,
            "won": True,
            "finish_reason": "won",
            "levels": 1,
            "actions": 4,
            "turns": 2,
            "llm_calls": 2,
            "wall_s": 0.42,
            "strategy_trace": ["observe", "act"],
        }

    monkeypatch.setattr(_shell, "run_bounded_solve", fake_solve)

    resp = client.post(
        "/solve",
        headers=_auth(),
        json={"env": "toy", "max_calls": 5, "wall_s": 30},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["verdict"] == "won"
    assert data["won"] is True
    assert data["exit_code"] == 0
    assert data["trace"] == ["observe", "act"]
    assert "diff" in data
    assert "WON" in data["summary"]
    assert seen and seen[0]["env"] == "toy" and seen[0]["max_calls"] == 5


def test_post_solve_workspace_debug_with_verify_cmd_effort_mode(client, tmp_path, monkeypatch):
    captured: dict[str, Any] = {}

    def fake_subproc(argv, wall, shell_mod, *, cwd=None):
        captured["argv"] = list(argv)
        captured["wall"] = wall
        captured["cwd"] = cwd
        return {
            "exit_code": 0,
            "won": True,
            "finish_reason": "won",
            "actions": 3,
            "turns": 2,
            "llm_calls": 2,
            "wall_s": 1.1,
            "strategy_trace": ["patch", "pytest"],
            "effort": 7,
        }

    monkeypatch.setattr(daemon, "_run_solve_subprocess", fake_subproc)
    monkeypatch.setattr(daemon, "_workspace_git_diff", lambda cwd: "diff --git a/x.py b/x.py\n+fix\n")

    resp = client.post(
        "/solve",
        headers=_auth(),
        json={
            "prompt": "fix failing test",
            "cwd": str(tmp_path),
            "verify_cmd": "pytest -q",
            "effort": "7",
            "mode": "sase",
            "wall_s": 45,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["verdict"] == "won"
    assert data["env"] == "debug"
    assert data["verify_cmd"] == "pytest -q"
    assert data["effort"] == "7"
    assert data["mode"] == "sase"
    assert "+fix" in data["diff"]
    assert data["trace"] == ["patch", "pytest"]
    argv = captured["argv"]
    assert "--env" in argv and argv[argv.index("--env") + 1] == "debug"
    assert "--root" in argv and argv[argv.index("--root") + 1] == str(tmp_path)
    assert "--test-cmd" in argv and argv[argv.index("--test-cmd") + 1] == "pytest -q"
    assert "--effort" in argv and argv[argv.index("--effort") + 1] == "7"
    assert "--mode" in argv and argv[argv.index("--mode") + 1] == "sase"
    assert "--goal" in argv and argv[argv.index("--goal") + 1] == "fix failing test"


def test_post_solve_refuses_cwd_outside_allowed_roots(client, tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    monkeypatch.setenv("AITHER_HARNESS_ALLOWED_ROOTS", str(allowed))
    resp = client.post("/solve", headers=_auth(), json={"env": "toy", "cwd": str(outside)})
    assert resp.status_code == 403


def test_post_solve_refuses_missing_cwd(client, tmp_path):
    resp = client.post(
        "/solve",
        headers=_auth(),
        json={"env": "toy", "cwd": str(tmp_path / "does-not-exist")},
    )
    assert resp.status_code == 400


# ── 2. /v1/fusion/* proxy routes on :8362 ────────────────────────────────────


class _FakeAsyncClient:
    """Drop-in replacement for httpx.AsyncClient that records outgoing requests."""

    calls: list[dict[str, Any]] = []
    next_response: tuple[int, Any] = (200, {"ok": True})
    raise_exc: Exception | None = None

    def __init__(self, *args, **kwargs):
        self.init_kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def request(self, method, url, json=None, params=None, headers=None):
        self.__class__.calls.append({
            "method": method,
            "url": url,
            "json": json,
            "params": params,
            "headers": dict(headers or {}),
            "verify": self.init_kwargs.get("verify"),
        })
        if self.__class__.raise_exc is not None:
            raise self.__class__.raise_exc
        status, payload = self.__class__.next_response
        return httpx.Response(status, json=payload)


def test_fusion_proxy_routes_require_auth(client):
    assert client.get("/v1/fusion/presets").status_code == 401
    assert client.get("/v1/fusion/policy").status_code == 401
    assert client.put("/v1/fusion/policy", json={"preset": "sovereign"}).status_code == 401
    assert client.get("/v1/fusion/usage").status_code == 401
    assert client.post("/v1/fusion/run", json={"task": "x"}).status_code == 401


def test_fusion_proxy_forwards_all_five_endpoints_without_leaking_harness_auth(client, monkeypatch):
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.raise_exc = None
    monkeypatch.setenv("AITHER_ROUTER_URL", "https://127.0.0.1:8150")
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    _FakeAsyncClient.next_response = (200, {"presets": [{"id": "sovereign"}]})
    r1 = client.get("/v1/fusion/presets", headers=_auth())
    assert r1.status_code == 200 and r1.json()["presets"][0]["id"] == "sovereign"

    _FakeAsyncClient.next_response = (200, {"policy": {"preset": "sovereign"}})
    r2 = client.get(
        "/v1/fusion/policy?tenant_id=tnt_a",
        headers={**_auth(), "X-Aither-Tenant": "tnt_a", "X-Aither-Workspace": "ws_1"},
    )
    assert r2.status_code == 200 and r2.json()["policy"]["preset"] == "sovereign"

    _FakeAsyncClient.next_response = (200, {"ok": True, "policy": {"preset": "balanced"}})
    r3 = client.put("/v1/fusion/policy", headers=_auth(), json={"preset": "balanced"})
    assert r3.status_code == 200 and r3.json()["policy"]["preset"] == "balanced"

    _FakeAsyncClient.next_response = (200, {"runs_today": 3, "spend_today_usd": 0.0})
    r4 = client.get("/v1/fusion/usage", headers=_auth())
    assert r4.status_code == 200 and r4.json()["runs_today"] == 3

    _FakeAsyncClient.next_response = (200, {"ok": True, "ignis_passed": True, "cost_usd": 0.0})
    r5 = client.post("/v1/fusion/run", headers=_auth(), json={"task": "verify parser", "preset": "sovereign"})
    assert r5.status_code == 200 and r5.json()["ignis_passed"] is True

    assert [c["method"] for c in _FakeAsyncClient.calls] == ["GET", "GET", "PUT", "GET", "POST"]
    assert [c["url"] for c in _FakeAsyncClient.calls] == [
        "https://127.0.0.1:8150/v1/fusion/presets",
        "https://127.0.0.1:8150/v1/fusion/policy",
        "https://127.0.0.1:8150/v1/fusion/policy",
        "https://127.0.0.1:8150/v1/fusion/usage",
        "https://127.0.0.1:8150/v1/fusion/run",
    ]
    # Tenant/workspace headers forwarded; harness Authorization token NEVER leaked upstream.
    assert _FakeAsyncClient.calls[1]["headers"]["X-Aither-Tenant"] == "tnt_a"
    assert _FakeAsyncClient.calls[1]["headers"]["X-Aither-Workspace"] == "ws_1"
    for call in _FakeAsyncClient.calls:
        assert "Authorization" not in call["headers"]


def test_fusion_proxy_returns_502_when_router_unreachable(client, monkeypatch):
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.raise_exc = httpx.ConnectError("connection refused")
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    resp = client.get("/v1/fusion/presets", headers=_auth())
    assert resp.status_code == 502
    data = resp.json()
    assert data["ok"] is False
    assert "unreachable" in data["error"]


# ── 3. POST /codegraph/query on :8362 ────────────────────────────────────────


def test_codegraph_query_delegates_to_codegraph_routes(client, monkeypatch):
    from adk import codegraph_routes

    async def fake_cg(body: dict[str, Any]):
        return {"hits": [{"name": "solve_endpoint", "path": "adk/harnesses/daemon.py", "line": 10}],
                "source": "adk-daemon", "root": "/repo"}

    monkeypatch.setattr(codegraph_routes, "codegraph_query", fake_cg)
    resp = client.post("/codegraph/query", headers=_auth(), json={"q": "solve_endpoint", "k": 5})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["count"] == 1
    assert data["hits"][0]["name"] == "solve_endpoint"


def test_codegraph_query_falls_through_to_awgraph_shared_and_honors_deferred(client, monkeypatch):
    from adk import codegraph_routes

    async def no_graph(body: dict[str, Any]):
        return JSONResponse(status_code=503, content={"error": "no_graph"})

    monkeypatch.setattr(codegraph_routes, "codegraph_query", no_graph)

    class _FakeDeferred:
        def __init__(self, reason: str):
            self.reason = reason

    fake_shared = types.SimpleNamespace(
        Deferred=_FakeDeferred,
        query=lambda root, text, k: [{"name": "foo", "path": "a.py", "line": 3}],
    )
    monkeypatch.setitem(sys.modules, "awgraph", types.SimpleNamespace(shared=fake_shared))
    monkeypatch.setitem(sys.modules, "awgraph.shared", fake_shared)
    monkeypatch.setattr("importlib.util.find_spec", lambda name: object() if name == "awgraph" else None)

    resp = client.post("/codegraph/query", headers=_auth(), json={"query": "foo", "limit": 3})
    assert resp.status_code == 200
    assert resp.json()["source"] == "awgraph-shared"
    assert resp.json()["hits"][0]["name"] == "foo"

    # Now verify Deferred returns 503 with deferred=true instead of loading locally.
    fake_shared.query = lambda root, text, k: _FakeDeferred("deferred: memory ceiling")
    resp2 = client.post("/codegraph/query", headers=_auth(), json={"q": "foo"})
    assert resp2.status_code == 503
    assert resp2.json()["deferred"] is True


def test_codegraph_query_rejects_empty_query_and_bad_mode(client):
    assert client.post("/codegraph/query", headers=_auth(), json={"q": "   "}).status_code == 400
    assert client.post("/codegraph/query", headers=_auth(), json={"q": "foo", "mode": "bogus"}).status_code == 400


# ── 4. MCP parity in mcp_stdio.py ────────────────────────────────────────────


NEW_MCP_TOOLS = (
    "awsh_fusion_run",
    "awsh_fusion_policy",
    "awsh_fusion_usage",
    "awsh_sandbox_list",
    "awsh_sandbox_create",
    "awsh_awrun_submit",
    "awsh_awrun_bump",
    "awsh_desk_status",
    "awsh_codegraph_query",
)


def test_mcp_stdio_exposes_all_nine_new_tools():
    listed = mcp_stdio._handle({"jsonrpc": "2.0", "id": 99, "method": "tools/list"})
    names = {t["name"] for t in listed["result"]["tools"]}
    for tool_name in NEW_MCP_TOOLS:
        assert tool_name in names, f"missing MCP tool {tool_name}"
        assert tool_name in mcp_stdio.BY_NAME


def test_mcp_stdio_new_tools_route_to_expected_daemon_endpoints(monkeypatch):
    calls: list[tuple[str, str, Any]] = []

    def fake_req(method: str, path: str, body: Any = None, timeout: float = 20.0) -> dict[str, Any]:
        calls.append((method, path, body))
        return {"ok": True, "method": method, "path": path}

    monkeypatch.setattr(mcp_stdio, "_req", fake_req)

    def invoke(name: str, args: dict[str, Any]) -> dict[str, Any]:
        resp = mcp_stdio._handle({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        })
        return json.loads(resp["result"]["content"][0]["text"])

    invoke("awsh_fusion_run", {"task": "fix bug", "preset": "sovereign", "cwd": "/tmp"})
    invoke("awsh_fusion_policy", {})
    invoke("awsh_fusion_policy", {"preset": "sovereign", "allow_cloud_egress": False})
    invoke("awsh_fusion_usage", {"tenant_id": "t1"})
    invoke("awsh_sandbox_list", {})
    invoke("awsh_sandbox_create", {"workspace_slug": "ws-alpha", "repos": ["awdk"]})
    invoke("awsh_awrun_submit", {"kind": "agent", "task": "run checks", "priority": 5})
    invoke("awsh_awrun_bump", {"run_id": "run-42", "priority": 9})
    desk_all = invoke("awsh_desk_status", {})
    invoke("awsh_codegraph_query", {"q": "create_app", "k": 4, "mode": "callers"})

    assert "desktop" in desk_all and "fleet" in desk_all
    assert [(m, p) for m, p, _ in calls] == [
        ("POST", "/v1/fusion/run"),
        ("GET", "/v1/fusion/policy"),
        ("PUT", "/v1/fusion/policy"),
        ("GET", "/v1/fusion/usage?tenant_id=t1"),
        ("GET", "/sandboxes"),
        ("POST", "/sandboxes"),
        ("POST", "/awrun/submit"),
        ("POST", "/awrun/bump/run-42"),
        ("GET", "/desk/desktop/status"),
        ("GET", "/desk/fleet/status"),
        ("POST", "/codegraph/query"),
    ]
    assert calls[0][2]["task"] == "fix bug" and calls[0][2]["workspace_dir"] == "/tmp"
    assert calls[2][2]["preset"] == "sovereign" and calls[2][2]["allow_cloud_egress"] is False
    assert calls[5][2] == {"workspace_slug": "ws-alpha", "repos": ["awdk"]}
    assert calls[7][2] == {"priority": 9}
    assert calls[10][2] == {"q": "create_app", "k": 4, "mode": "callers"}


def test_scoped_agent_token_keeps_owner_only_mutations_excluded():
    for forbidden in ("/wakes", "/awrun", "/fs", "/decisions", "PUT /v1/fusion/policy", "POST /sandboxes"):
        assert forbidden not in mcp_stdio.AGENT_TOKEN_PATHS


# ── 5. `adk fusion` CLI subcommands & :8150 -> :8362 fallback ───────────────


def test_adk_fusion_cli_presets_policy_usage_run_and_fallback(monkeypatch, capsys):
    seen_urls: list[tuple[str, str, dict[str, str]]] = []

    class _FakeSyncClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def request(self, method, url, json=None, headers=None):
            seen_urls.append((method, url, dict(headers or {})))
            # Simulate :8150 down -> forces fallback to :8362!
            if ":8150" in url:
                raise httpx.ConnectError("8150 down")
            if url.endswith("/v1/fusion/presets"):
                return httpx.Response(200, json={"presets": [{"id": "sovereign", "label": "Sovereign", "est_cost_per_task_usd": 0.0}]})
            if url.endswith("/v1/fusion/policy") and method == "GET":
                return httpx.Response(200, json={"policy": {"preset": "sovereign", "allow_cloud_egress": False}, "billing_mode": "self_hosted"})
            if url.endswith("/v1/fusion/policy") and method == "PUT":
                return httpx.Response(200, json={"ok": True, "policy": {"preset": json["preset"]}, "billing_mode": "self_hosted"})
            if url.endswith("/v1/fusion/usage"):
                return httpx.Response(200, json={"runs_today": 2, "spend_today_usd": 0.0})
            if url.endswith("/v1/fusion/run"):
                return httpx.Response(200, json={"ok": True, "ignis_passed": True, "preset": json.get("preset", "sovereign"), "final_reply": "Done."})
            return httpx.Response(404, json={"error": "not found"})

    monkeypatch.setattr(httpx, "Client", _FakeSyncClient)
    monkeypatch.setattr(daemon, "resolve_token", lambda explicit="": "tok-fallback")

    base_args = {
        "router_url": "https://127.0.0.1:8150",
        "harness_url": "http://127.0.0.1:8362",
        "tenant_id": "",
        "workspace_id": "",
        "json": True,
    }

    rc = adk_cli.cmd_fusion(types.SimpleNamespace(fusion_command="presets", **base_args))
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["presets"][0]["id"] == "sovereign"
    # Confirmed :8150 tried first, then :8362 fallback with Bearer token!
    assert seen_urls[0][1] == "https://127.0.0.1:8150/v1/fusion/presets"
    assert seen_urls[1][1] == "http://127.0.0.1:8362/v1/fusion/presets"
    assert seen_urls[1][2].get("Authorization") == "Bearer tok-fallback"

    rc2 = adk_cli.cmd_fusion(types.SimpleNamespace(
        fusion_command="policy", preset="sovereign", allow_cloud_egress=None,
        max_task_usd=None, daily_cap_usd=None, **base_args))
    assert rc2 == 0
    assert json.loads(capsys.readouterr().out)["policy"]["preset"] == "sovereign"

    rc3 = adk_cli.cmd_fusion(types.SimpleNamespace(fusion_command="usage", **base_args))
    assert rc3 == 0
    assert json.loads(capsys.readouterr().out)["runs_today"] == 2

    rc4 = adk_cli.cmd_fusion(types.SimpleNamespace(
        fusion_command="run", task="add unit test", preset="sovereign",
        mode="code_edit", cwd=".", budget_seconds=120.0, **base_args))
    assert rc4 == 0
    assert json.loads(capsys.readouterr().out)["ignis_passed"] is True


# ── 6. `adk harness install` + `awskills` detection ──────────────────────────


def test_awskills_probe_detects_skills_directory_and_plugin_json(tmp_path):
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert harness_parts._skills_probe([empty_dir]) is None

    skills_dir = tmp_path / ".aither" / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / "my-skill.json").write_text('{"name":"my-skill"}', encoding="utf-8")
    hit = harness_parts._skills_probe([empty_dir, skills_dir])
    assert hit is not None
    assert hit["count"] == 1
    assert str(skills_dir) in hit["path"]

    clone_dir = tmp_path / "awskills"
    (clone_dir / "skills" / "demo").mkdir(parents=True)
    (clone_dir / "plugin.json").write_text('{"version": "2.4.0"}', encoding="utf-8")
    (clone_dir / "skills" / "demo" / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    hit2 = harness_parts._skills_probe([clone_dir])
    assert hit2 is not None and hit2["version"] == "2.4.0" and hit2["count"] == 1

    # probe() marks awskills installed (not unknown!) when skills_probe succeeds,
    # and missing when absent.
    brick = {"id": "awskills", "install": "git clone https://github.com/Aitherium/awskills"}
    row_ok = harness_parts.probe(brick, skills_probe=lambda: hit2)
    assert row_ok["state"] == "installed" and row_ok["version"] == "2.4.0" and row_ok["via"] == "skills-dir"

    row_miss = harness_parts.probe(brick, skills_probe=lambda: None)
    assert row_miss["state"] == "missing" and row_miss["via"] == "skills-dir"


def test_harness_install_plans_and_executes_uv_and_pip():
    expected_ids = {
        "awdk", "awsh-tui", "openaw-copilot", "awpredict", "awm", "awgraph",
        "awrepl", "awrecurse", "awrun", "awrise", "awgit", "awseal", "awsettings",
        "awpermit", "awrelay", "awnode", "awrouter", "awgov", "awwall", "awflow", "awtoll",
    }
    assert {b["id"] for b in harness_parts.UMBRELLA_BRICKS} == expected_ids

    # With uv available: awsh-tui uses `uv tool install`, others use `uv pip install`.
    dry = harness_parts.install_parts(
        dry_run=True,
        pip_probe=lambda dist: {"version": "1.0", "editable": False} if dist == "awdk" else None,
        command_probe=lambda cmd: None,
        which=lambda name: "/usr/bin/uv" if name == "uv" else None,
        python="/usr/bin/python3.11",
    )
    assert dry["ok"] is True and dry["dry_run"] is True and dry["installer"] == "uv"
    assert "awdk" in dry["skipped"]
    by_id = {r["id"]: r for r in dry["plan"]}
    assert by_id["awsh-tui"]["argv"][:3] == ["/usr/bin/uv", "tool", "install"]
    assert by_id["awm"]["argv"][:4] == ["/usr/bin/uv", "pip", "install", "--python"]
    assert by_id["awflow"]["spec"] == "aitherium-awflow"

    # Without uv: falls back to `python -m pip install`.
    ran: list[list[str]] = []

    def fake_run(argv, **kw):
        ran.append(list(argv))
        return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")

    res = harness_parts.install_parts(
        only=["awpermit", "awtoll"],
        dry_run=False,
        pip_probe=lambda dist: None,
        command_probe=lambda cmd: None,
        which=lambda name: None,
        run=fake_run,
        python="/usr/bin/python3.11",
    )
    assert res["ok"] is True and res["installer"] == "pip"
    assert [r["id"] for r in res["installed"]] == ["awpermit", "awtoll"]
    assert ran[0] == ["/usr/bin/python3.11", "-m", "pip", "install", "git+https://github.com/Aitherium/awpermit"]
    assert ran[1] == ["/usr/bin/python3.11", "-m", "pip", "install", "awtoll"]


# ── 7. Windows :8363 port collision guard & Session 0 refusal ────────────────


def test_windows_wslrelay_detection_and_8363_fallback():
    netstat_out = (
        "Active Connections\n"
        "  Proto  Local Address          Foreign Address        State           PID\n"
        "  TCP    127.0.0.1:8362         0.0.0.0:0              LISTENING       4242\n"
    )
    tasklist_out = '"wslrelay.exe","4242","Services","0","12,340 K"\n'

    def fake_run(argv, **kw):
        if argv[0] == "netstat":
            return types.SimpleNamespace(returncode=0, stdout=netstat_out, stderr="")
        return types.SimpleNamespace(returncode=0, stdout=tasklist_out, stderr="")

    occupied, detail = daemon._detect_windows_wslrelay_on_port(8362, platform="nt", run=fake_run)
    assert occupied is True and "4242" in detail and "wslrelay.exe" in detail.lower()

    port, note = daemon.resolve_windows_bind_port(
        0, env={}, platform="nt", wslrelay_probe=lambda p: (True, "pid=4242 image=wslrelay.exe"),
    )
    assert port == 8363
    assert "wslrelay.exe" in note and "8363" in note

    # Explicit env override wins over fallback.
    port_env, note_env = daemon.resolve_windows_bind_port(
        0, env={"AITHER_HARNESS_PORT": "8399"}, platform="nt",
        wslrelay_probe=lambda p: (True, "pid=4242 image=wslrelay.exe"),
    )
    assert port_env == 8399 and note_env == ""

    # Explicit CLI --port wins.
    port_cli, _ = daemon.resolve_windows_bind_port(
        8370, env={}, platform="nt", wslrelay_probe=lambda p: (True, "pid=4242"),
    )
    assert port_cli == 8370

    # Linux stays 8362.
    port_posix, note_posix = daemon.resolve_windows_bind_port(0, env={}, platform="posix")
    assert port_posix == 8362 and note_posix == ""


def test_windows_session_zero_is_refused_with_autofix_hint():
    err = daemon.check_windows_session_zero(env={}, platform="nt", session_id_probe=lambda: 0)
    assert err is not None
    assert "Session 0" in err
    assert "InteractiveToken" in err
    assert "AITHER_ALLOW_SESSION0=1" in err

    # Interactive user session (Session >= 1) is allowed.
    assert daemon.check_windows_session_zero(env={}, platform="nt", session_id_probe=lambda: 1) is None

    # Explicit headless opt-in is allowed.
    assert daemon.check_windows_session_zero(
        env={"AITHER_ALLOW_SESSION0": "1"}, platform="nt", session_id_probe=lambda: 0,
    ) is None

    # Non-Windows is unaffected.
    assert daemon.check_windows_session_zero(env={}, platform="posix", session_id_probe=lambda: 0) is None


# ── 8. ecosystem.yaml awsh-first harness_surfaces validation ─────────────────


def test_ecosystem_yaml_composed_harness_bricks_are_awsh_first_and_ec016_clean():
    repo_root = Path(__file__).resolve().parents[2]
    eco_path = repo_root / "AitherOS" / "config" / "ecosystem.yaml"
    if not eco_path.is_file():
        pytest.skip("monorepo ecosystem.yaml not present in standalone wheel checkout")

    data = yaml.safe_load(eco_path.read_text(encoding="utf-8"))
    composes = data["harness"]["composes"]
    by_id = {b["id"]: b for b in data["bricks"]}
    valid_kinds = {"mcp", "hook", "skill", "plugin", "setting", "command"}
    valid_states = {"live", "planned"}

    for bid in composes:
        brick = by_id[bid]
        surfaces = brick.get("harness_surfaces")
        assert isinstance(surfaces, list) and surfaces, f"{bid} missing harness_surfaces"
        assert surfaces[0]["harness"] == "awsh", f"{bid} is not awsh-first: {surfaces[0]}"
        for sfc in surfaces:
            assert sfc["kind"] in valid_kinds, f"{bid}: invalid kind {sfc['kind']!r}"
            assert sfc.get("state", "live") in valid_states
            assert str(sfc.get("run") or "").strip(), f"{bid}: empty run"
            if sfc["kind"] == "hook":
                assert str(sfc.get("event") or "").strip(), f"{bid}: hook missing event"
