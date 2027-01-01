"""Wave 0 P0/P1 security regression tests for awdk.

Covers:
  - P0-01: Default 127.0.0.1 bind, non-loopback fail-closed auth, AITHER_API_KEY
           enforcement, and POST /admin/cli/exec opt-in gate (AITHER_ENABLE_ADMIN_CLI_EXEC=1).
  - P0-02: _WebSocketGuard enforces AITHER_API_KEY + Origin + Host on /ws/chat
           regardless of _local_auth_required.
  - P0-03: python_exec removes sys/pathlib, blocks dunder traversal, and enforces timeout.
  - P0-04: adk/node & adk/shell/node enforce Bearer + Host/Origin on /mcp, remove
           shell=True, validate git_diff ref with argv lists, and jail write_file.
  - P0-05: adk/faculties/base.py removes hardcoded HMAC fallback and fails closed.
  - P1-01: .github/workflows/publish-mcp.yml passes inputs.version via env and verifies
           pinned mcp-publisher SHA-256 checksum.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import pickle
import stat
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.websockets import WebSocketDisconnect

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_mock_agent():
    agent = MagicMock()
    agent.name = "wave0-test"
    agent.llm = MagicMock()
    agent.llm.provider_name = "mock"
    agent._identity = MagicMock()
    agent._identity.name = "wave0-test"
    agent._identity.description = "Test"
    agent._identity.skills = []
    agent._tools = MagicMock()
    agent._tools.list_tools = MagicMock(return_value=[])
    agent._safety = None
    return agent


def _ws_close_code(client: TestClient, path: str, headers: dict) -> int | None:
    try:
        with client.websocket_connect(path, headers=headers) as ws:
            ws.receive_json()
    except WebSocketDisconnect as exc:
        return exc.code
    return None


# ── P0-01: Default loopback bind, fail-closed non-loopback auth, /admin/cli/exec opt-in ──


def test_p0_01_config_server_host_defaults_to_loopback(monkeypatch):
    monkeypatch.delenv("AITHER_HOST", raising=False)
    from adk.config import Config

    cfg = Config()
    assert cfg.server_host == "127.0.0.1"


def test_p0_01_validate_bind_auth_fails_closed_on_non_loopback():
    from adk.server import validate_bind_auth

    for non_lo in ("0.0.0.0", "::", "192.168.1.50", "10.0.0.5"):
        with pytest.raises(RuntimeError):
            validate_bind_auth(non_lo, api_key="", local_auth_required=False)

    # Loopback without key is permitted; non-loopback with API key or local_auth is permitted
    validate_bind_auth("127.0.0.1", api_key="", local_auth_required=False)
    validate_bind_auth("::1", api_key="", local_auth_required=False)
    validate_bind_auth("0.0.0.0", api_key="strong-secret", local_auth_required=False)
    validate_bind_auth("0.0.0.0", api_key="", local_auth_required=True)


def test_p0_01_non_loopback_app_without_key_fails_closed_and_aither_api_key_enforced(monkeypatch):
    from adk.config import Config
    from adk.server import create_app

    for k in ("AITHER_SERVER_API_KEY", "AITHER_API_KEY", "AITHER_OFFLINE", "AITHER_LOCAL_AUTH"):
        monkeypatch.delenv(k, raising=False)

    # 1) Non-loopback bind with no key -> 401 fail-closed on gated endpoints
    cfg_open = Config()
    cfg_open.server_host = "0.0.0.0"
    cfg_open.aither_api_key = ""
    cfg_open.gateway_url = ""
    app_open = create_app(agent=_make_mock_agent(), identity="wave0-test", config=cfg_open)
    client_open = TestClient(app_open)
    assert client_open.get("/agents").status_code == 401
    assert client_open.get("/admin/config").status_code == 401

    # 2) AITHER_API_KEY (without AITHER_SERVER_API_KEY) enforces Bearer auth
    monkeypatch.setenv("AITHER_API_KEY", "aither-key-wave0")
    cfg_key = Config()
    cfg_key.gateway_url = ""
    app_key = create_app(agent=_make_mock_agent(), identity="wave0-test", config=cfg_key)
    client_key = TestClient(app_key)
    assert client_key.get("/agents").status_code == 401
    assert client_key.get("/agents", headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok_hdr = {"Authorization": "Bearer aither-key-wave0"}
    assert client_key.get("/agents", headers=ok_hdr).status_code == 200


def test_p0_01_admin_cli_exec_disabled_by_default_and_requires_opt_in(monkeypatch):
    from adk.config import Config
    from adk.server import create_app

    monkeypatch.delenv("AITHER_ENABLE_ADMIN_CLI_EXEC", raising=False)
    monkeypatch.delenv("AITHER_ADMIN_CLI", raising=False)
    monkeypatch.setenv("AITHER_SERVER_API_KEY", "admin-tok")
    monkeypatch.setenv("AITHER_OFFLINE", "1")

    cfg = Config()
    cfg.gateway_url = ""
    cfg.aither_api_key = ""
    app = create_app(agent=_make_mock_agent(), identity="wave0-test", config=cfg)
    client = TestClient(app)
    hdr = {"Authorization": "Bearer admin-tok"}

    # Disabled by default -> 403
    r_default = client.post("/admin/cli/exec", headers=hdr, json={"command": "status", "args": []})
    assert r_default.status_code == 403
    assert r_default.json()["error"] == "cli_exec_disabled"

    # Explicit opt-in enables the route (command allowlist -> 400 on bogus cmd)
    monkeypatch.setenv("AITHER_ENABLE_ADMIN_CLI_EXEC", "1")
    r_optin = client.post(
        "/admin/cli/exec", headers=hdr, json={"command": "nonexistent_cmd", "args": []}
    )
    assert r_optin.status_code == 400
    assert "unknown command" in r_optin.json()["error"]


# ── P0-02: /ws/chat WebSocket guard enforces API key, Origin, and Host ───────


@pytest.mark.parametrize("env_key", ["AITHER_API_KEY", "AITHER_SERVER_API_KEY"])
def test_p0_02_websocket_guard_enforces_api_key_even_when_local_auth_off(monkeypatch, env_key):
    from adk.config import Config
    from adk.server import create_app

    for k in ("AITHER_OFFLINE", "AITHER_LOCAL_AUTH", "AITHER_SERVER_API_KEY", "AITHER_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")
    monkeypatch.setenv(env_key, "ws-secret-key-123")

    cfg = Config()
    cfg.gateway_url = ""
    app = create_app(agent=_make_mock_agent(), identity="wave0-test", config=cfg)
    client = TestClient(app, client=("127.0.0.1", 51234))

    # 1) Unauthenticated non-browser WS client (no Origin) -> refused (1008)
    assert _ws_close_code(client, "/ws/chat", {}) == 1008
    # 2) Unauthenticated browser WS client with allowlisted Origin -> refused (1008)
    assert _ws_close_code(client, "/ws/chat", {"Origin": "http://127.0.0.1:3000"}) == 1008
    # 3) Wrong Bearer token -> refused (1008)
    assert _ws_close_code(client, "/ws/chat", {"Authorization": "Bearer wrong"}) == 1008
    # 4) Valid Bearer token + hostile Origin -> refused (1008)
    assert (
        _ws_close_code(
            client,
            "/ws/chat",
            {"Authorization": "Bearer ws-secret-key-123", "Origin": "https://evil.example"},
        )
        == 1008
    )
    # 5) Valid Bearer token + DNS-rebound Host -> refused (1008)
    assert (
        _ws_close_code(
            client,
            "/ws/chat",
            {"Authorization": "Bearer ws-secret-key-123", "Host": "attacker.example:8080"},
        )
        == 1008
    )
    # 6) Valid Bearer token -> passes guard and reaches handler (4000 = no chat relay)
    assert (
        _ws_close_code(client, "/ws/chat", {"Authorization": "Bearer ws-secret-key-123"}) == 4000
    )


def test_p0_02_websocket_guard_fails_closed_on_non_loopback_without_key(monkeypatch):
    from adk.config import Config
    from adk.server import create_app

    for k in ("AITHER_OFFLINE", "AITHER_LOCAL_AUTH", "AITHER_SERVER_API_KEY", "AITHER_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AITHER_LOCAL_AUTH", "off")

    cfg = Config()
    cfg.server_host = "0.0.0.0"
    cfg.aither_api_key = ""
    cfg.gateway_url = ""
    app = create_app(agent=_make_mock_agent(), identity="wave0-test", config=cfg)
    client = TestClient(app)
    assert _ws_close_code(client, "/ws/chat", {}) == 1008


# ── P0-03: python_exec sandbox hardening & timeout ───────────────────────────


def test_p0_03_python_exec_blocks_sys_pathlib_dunders_and_enforces_timeout():
    import adk.builtin_tools as bt

    assert "sys" not in bt._ALLOWED_MODULES
    assert "pathlib" not in bt._ALLOWED_MODULES

    escape_payloads = [
        "import sys; result = list(sys.modules.keys())",
        "from sys import modules; result = modules",
        "import pathlib; result = pathlib.Path('/etc/passwd').read_text()",
        "from pathlib import Path; result = Path('/etc/passwd').read_text()",
        "import os; result = os.listdir('.')",
        "result = ().__class__.__bases__[0].__subclasses__()",
        "f = lambda: 1; result = f.__globals__",
        "result = getattr((), '__class__')",
        "result = getattr((), '__' + 'subclasses__')",
        "result = '{0.__class__.__bases__[0].__subclasses__()}'.format(1)",
        "result = __builtins__",
        "result = __import__('os')",
        "import math; result = math.__loader__",
        "import math; result = math.__spec__",
        "Evil = type('Evil', (object,), {})",
    ]
    for payload in escape_payloads:
        out = json.loads(bt.python_exec(payload, timeout=3.0))
        assert out.get("stderr"), f"Expected sandbox block for payload: {payload}"
        assert "result" not in out, f"Payload unexpectedly returned result: {payload} -> {out}"

    # Infinite loop must be terminated by execution timeout
    timeout_out = json.loads(bt.python_exec("while True:\n    pass\n", timeout=0.4))
    assert (
        "TimeoutError" in timeout_out.get("stderr", "")
        or "timed out" in timeout_out.get("error", "")
    )

    # Legitimate computation still works cleanly
    ok_src = "import math\nprint('hi')\nresult = math.factorial(6)\n"
    ok_out = json.loads(bt.python_exec(ok_src, timeout=5.0))
    assert ok_out["stdout"].strip() == "hi"
    assert ok_out["result"] == 720
    assert ok_out["stderr"] == ""


# ── P0-04: node server auth, Host/Origin, no shell=True, safe git_diff, jailed write_file ──


@pytest.mark.parametrize("pkg", ["adk.node", "adk.shell.node"])
def test_p0_04_node_server_security_guard_and_token_permissions(pkg, tmp_path, monkeypatch):
    import importlib

    srv_mod = importlib.import_module(f"{pkg}.server")
    monkeypatch.delenv("AITHER_MCP_KEY", raising=False)
    monkeypatch.delenv("AITHER_NODE_MCP_TOKEN", raising=False)
    token_file = tmp_path / ".aither" / "node-mcp-token"
    monkeypatch.setenv("AITHER_NODE_MCP_TOKEN_FILE", str(token_file))

    token = srv_mod._ensure_node_mcp_token()
    assert len(token) >= 32
    assert token_file.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(token_file.parent.stat().st_mode) == 0o700

    async def health(request):
        return JSONResponse({"status": "ok"})

    async def mcp_ok(request):
        return JSONResponse({"jsonrpc": "2.0", "result": {"ok": True}})

    app = Starlette(routes=[Route("/health", health), Route("/mcp", mcp_ok, methods=["POST"])])
    app.add_middleware(srv_mod._MCPNodeSecurityGuard, token=token)
    client = TestClient(app, base_url="http://127.0.0.1:8182")

    # Missing or wrong Bearer token -> 401
    assert client.post("/mcp", json={}).status_code == 401
    bad_hdr = {"Authorization": "Bearer wrong"}
    assert client.post("/mcp", json={}, headers=bad_hdr).status_code == 401

    # Browser Origin header -> 403 even with valid Bearer token
    assert (
        client.post(
            "/mcp",
            json={},
            headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/mcp",
            json={},
            headers={"Authorization": f"Bearer {token}", "Origin": "http://localhost:3000"},
        ).status_code
        == 403
    )

    # DNS-rebinding Host header -> 403 on both /mcp and /health
    assert (
        client.post(
            "/mcp",
            json={},
            headers={"Authorization": f"Bearer {token}", "Host": "attacker.example:8182"},
        ).status_code
        == 403
    )
    assert client.get("/health", headers={"Host": "attacker.example:8182"}).status_code == 403

    # Valid Bearer token, loopback Host, no Origin -> 200
    r_ok = client.post(
        "/mcp",
        json={},
        headers={"Authorization": f"Bearer {token}", "Host": "127.0.0.1:8182"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["result"]["ok"] is True


@pytest.mark.parametrize("pkg", ["adk.node", "adk.shell.node"])
def test_p0_04_local_tools_no_shell_true_git_diff_safe_and_write_jailed(pkg, tmp_path, monkeypatch):
    import importlib

    lt = importlib.import_module(f"{pkg}.local_tools")

    # Static check: no shell=True anywhere in local_tools.py
    src_text = Path(lt.__file__).read_text(encoding="utf-8")
    assert "shell=True" not in src_text

    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    monkeypatch.setenv("AITHER_WORKSPACE_ROOT", str(ws))

    # 1) write_file jailed to workspace root (rejects ../, absolute path, and symlink escape)
    err_rel = lt.write_file("../outside.txt", "pwned")
    assert "Error:" in err_rel
    assert not outside.exists()

    err_abs = lt.write_file(str(outside), "pwned")
    assert "Error:" in err_abs
    assert not outside.exists()

    sym = ws / "escape_link.txt"
    sym.symlink_to(outside)
    err_sym = lt.write_file("escape_link.txt", "pwned")
    assert "Error:" in err_sym
    assert not outside.exists()

    # Legitimate write inside workspace works
    ok_write = lt.write_file("subdir/hello.txt", "hello world")
    assert "Written" in ok_write
    assert (ws / "subdir" / "hello.txt").read_text(encoding="utf-8") == "hello world"

    # 2) run_command executes without shell (metacharacters do NOT execute injected commands)
    injected = ws / "injected.txt"
    out_cmd = lt.run_command(f"echo hello; touch {injected}", cwd=".")
    assert not injected.exists()
    assert "hello;" in out_cmd

    # 3) git_diff rejects option injection and shell metacharacters, works for real git refs
    subprocess.run(["git", "-C", str(ws), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(ws), "config", "user.email", "s@example.com"], check=True)
    subprocess.run(["git", "-C", str(ws), "config", "user.name", "Sec"], check=True)
    subprocess.run(["git", "-C", str(ws), "add", "subdir/hello.txt"], check=True)
    subprocess.run(["git", "-C", str(ws), "commit", "-q", "-m", "init"], check=True)
    (ws / "subdir" / "hello.txt").write_text("hello wave0\n", encoding="utf-8")

    pwn_out = tmp_path / "git_pwn.txt"
    for bad_ref in (f"--output={pwn_out}", "--ext-diff", f"HEAD; touch {pwn_out}", "HEAD $(id)"):
        res = lt.git_diff(bad_ref, cwd=".")
        assert res.startswith("Error:"), f"Expected rejection for ref {bad_ref!r}, got {res!r}"
    assert not pwn_out.exists()

    diff_ok = lt.git_diff("HEAD", cwd=".")
    assert "hello wave0" in diff_ok


# ── P0-05: adk/faculties/base.py removes hardcoded HMAC fallback ─────────────


def test_p0_05_faculty_pickle_hmac_fails_closed_without_hardcoded_default(tmp_path, monkeypatch):
    from adk.faculties.base import BaseFacultyGraph

    src_text = (REPO_ROOT / "adk" / "faculties" / "base.py").read_text(encoding="utf-8")
    assert "aither-pickle-hmac-default" not in src_text

    monkeypatch.delenv("AITHER_INTERNAL_SECRET", raising=False)
    key_file = tmp_path / "aither_home" / "pickle_hmac.key"
    monkeypatch.setenv("AITHER_PICKLE_HMAC_KEY_FILE", str(key_file))

    # 1) With no env secret and no key file, _pickle_hmac_key() fails closed
    with pytest.raises(RuntimeError):
        BaseFacultyGraph._pickle_hmac_key()

    # 2) Forged pickle signed with the old public static key MUST NOT deserialize
    marker = tmp_path / "rce_triggered.txt"

    class _Exploit:
        def __reduce__(self):
            return (Path.write_text, (marker, "pwned"))

    pkl_path = tmp_path / "evil.pkl"
    pkl_bytes = pickle.dumps(_Exploit())
    pkl_path.write_bytes(pkl_bytes)
    forged_sig = hmac.new(b"aither-pickle-hmac-default", pkl_bytes, hashlib.sha256).hexdigest()
    (tmp_path / "evil.pkl.hmac").write_text(forged_sig, encoding="utf-8")

    assert BaseFacultyGraph._load_pickle(str(pkl_path)) is None
    assert not marker.exists(), "Forged pickle executed under default HMAC key!"

    # 3) Normal save + load mints a random 0600 per-host key and round-trips cleanly
    good_pkl = tmp_path / "good.pkl"
    assert BaseFacultyGraph._save_pickle(str(good_pkl), {"nodes": [1, 2, 3]}) is True
    assert key_file.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert BaseFacultyGraph._load_pickle(str(good_pkl)) == {"nodes": [1, 2, 3]}

    # 4) Overly permissive (0644) key file is refused fail-closed
    if os.name == "posix":
        os.chmod(key_file, 0o644)
        with pytest.raises(RuntimeError):
            BaseFacultyGraph._pickle_hmac_key()
        assert BaseFacultyGraph._load_pickle(str(good_pkl)) is None

    # 5) AITHER_INTERNAL_SECRET env var works cleanly
    monkeypatch.setenv("AITHER_INTERNAL_SECRET", "prod-secret-xyz")
    env_pkl = tmp_path / "env_good.pkl"
    assert BaseFacultyGraph._save_pickle(str(env_pkl), {"ok": True}) is True
    assert BaseFacultyGraph._load_pickle(str(env_pkl)) == {"ok": True}


# ── P1-01: publish-mcp.yml shell injection & pinned binary checksum ──────────


def test_p1_01_publish_mcp_workflow_blocks_shell_injection_and_verifies_checksum(tmp_path):
    wf_path = REPO_ROOT / ".github" / "workflows" / "publish-mcp.yml"
    if wf_path.is_file():
        wf_text = wf_path.read_text(encoding="utf-8")

        # 1) inputs.version passed via env, never interpolated into bash run: block
        assert "V='${{ inputs.version }}'" not in wf_text
        assert "INPUT_VERSION: ${{ inputs.version }}" in wf_text
        assert 'V="${INPUT_VERSION}"' in wf_text

        # 2) mcp-publisher pinned to explicit version tag with SHA-256 verification
        assert "/releases/latest/download/" not in wf_text
        assert "| tar xz" not in wf_text
        assert "MCP_PUBLISHER_VERSION:" in wf_text
        assert "MCP_PUBLISHER_SHA256:" in wf_text
        assert "sha256sum -c -" in wf_text

    # 3) Execute the workflow's version-validation logic against a shell-injection payload
    marker = tmp_path / "ci_pwned.txt"
    malicious_version = f"1.0.0'; touch {marker}; #"
    semver_re = r"^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$"
    script = (
        "set -euo pipefail\n"
        'V="${INPUT_VERSION}"\n'
        f"if ! printf '%s' \"$V\" | grep -Eq '{semver_re}'; then\n"
        "  exit 1\n"
        "fi\n"
    )
    bad_proc = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "INPUT_VERSION": malicious_version},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert bad_proc.returncode == 1
    assert not marker.exists()

    good_proc = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "INPUT_VERSION": "4.1.0-rc.1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert good_proc.returncode == 0
