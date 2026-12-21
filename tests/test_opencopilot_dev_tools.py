"""Tests for opencopilot_dev toolpack and aither-fusion-copilot Antigravity MCP server."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

AWDK_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = AWDK_ROOT.parent


def _load_module(name: str, rel_path: str):
    if rel_path.startswith("awdk/"):
        path = AWDK_ROOT / rel_path[len("awdk/"):]
    else:
        path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None, f"cannot load {path}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(name, None)
    return mod


def _start_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[HTTPServer, int]:
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def test_opencopilot_dev_tools_auth_status_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    for var in ("AWROUTER_URL", "AITHER_ROUTER_URL", "AITHER_MICROSCHEDULER_URL", "AITHER_API_KEY", "AITHER_ROUTER_KEY"):
        monkeypatch.delenv(var, raising=False)

    secret_tok = "tok_dev_tools_secret"
    (tmp_path / "auth.json").write_text(
        json.dumps(
            {
                "version": 1,
                "active_profile": "idp.aitherium.com::tnt_tools",
                "profiles": {
                    "idp.aitherium.com::tnt_tools": {
                        "access_token": secret_tok,
                        "tenant_id": "tnt_tools",
                        "workspace_id": "ws_tools",
                        "mcp_url": "https://mcp.aitherium.com/mcp",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "config.json").write_text(
        json.dumps({"inference_model": "aitherbits-4b-cpu", "default_backend": "local"}),
        encoding="utf-8",
    )

    captured: dict[str, Any] = {}

    class _FusionHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                raw = json.dumps({"object": "list", "data": [{"id": "aither-fusion"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

        def do_PUT(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            captured["put_path"] = self.path
            captured["put_ua"] = self.headers.get("User-Agent")
            captured["put_auth"] = self.headers.get("Authorization")
            captured["put_tenant"] = self.headers.get("X-Aither-Tenant")
            captured["put_workspace"] = self.headers.get("X-Aither-Workspace")
            captured["put_body"] = json.loads(self.rfile.read(length).decode("utf-8"))
            raw = json.dumps({"ok": True, "policy": captured["put_body"]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            captured["post_path"] = self.path
            captured["post_ua"] = self.headers.get("User-Agent")
            captured["post_auth"] = self.headers.get("Authorization")
            captured["post_body"] = json.loads(self.rfile.read(length).decode("utf-8"))
            raw = json.dumps({"ok": True, "card_id": "card_123"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv, port = _start_server(_FusionHandler)
    try:
        mod = _load_module("test_oc_dev_tools", "awdk/adk/toolpacks/opencopilot_dev/tools.py")
        # Dead :8150 + dead :8362 -> falls back to _cloud_gateway_url()
        monkeypatch.setattr(mod, "DEFAULT_ROUTER_URL", "http://127.0.0.1:1")
        monkeypatch.setattr(mod, "DEFAULT_AWSH_URL", "http://127.0.0.1:1")
        monkeypatch.setenv("AITHER_MCP_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setattr(mod, "LOCAL_CPU_PROBE_PORTS", (port,))
        monkeypatch.setattr(mod, "OPENCOPILOT_MANIFEST_URL", f"http://127.0.0.1:{port}/v1/models")

        # configure checks
        cfg_sn = mod.opencopilot_dev_configure(client="awsh", preset="sovereign", router="auto")
        assert 'export AITHER_DEFAULT_MODEL="aitherbits-4b-cpu"' in cfg_sn
        mcp_sn = json.loads(mod.opencopilot_dev_configure(client="openaw_mcp", router="aitherium"))
        assert mcp_sn["mcpServers"]["openaw"]["url"] == "https://mcp.aitherium.com/mcp"

        # status checks (non-secret)
        status_raw = mod.opencopilot_dev_status()
        assert secret_tok not in status_raw
        status = json.loads(status_raw)
        assert status["aitherium_gateway"]["ok"] is True
        assert status["aither_auth"]["has_token"] is True
        assert status["aither_config"]["inference_model"] == "aitherbits-4b-cpu"
        assert status["local_cpu_ports"][0]["ok"] is True

        # preset falls back across dead :8150/:8362 to cloud gateway and sends both cap keys + auth + UA
        preset_res = json.loads(mod.opencopilot_dev_preset(preset="sovereign", per_task_cap_usd=0.0))
        assert preset_res["ok"] is True
        assert captured["put_path"] == "/v1/fusion/policy"
        assert captured["put_ua"] == "opencopilot-awpack/0.1.0"
        assert captured["put_auth"] == f"Bearer {secret_tok}"
        assert captured["put_tenant"] == "tnt_tools"
        assert captured["put_workspace"] == "ws_tools"
        assert captured["put_body"]["max_task_usd"] == 0.0
        assert captured["put_body"]["per_task_cap_usd"] == 0.0

        # escalate also falls back and sends auth + UA
        esc_res = json.loads(mod.opencopilot_dev_escalate(task="Review auth flow"))
        assert esc_res["ok"] is True
        assert captured["post_path"] == "/v1/fusion/escalate"
        assert captured["post_ua"] == "opencopilot-awpack/0.1.0"
        assert captured["post_auth"] == f"Bearer {secret_tok}"
        assert captured["post_body"]["workspace_id"] == "ws_tools"
    finally:
        srv.shutdown()
        srv.server_close()


def test_fusion_copilot_mcp_dynamic_paths_fallback_and_jsonrpc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_FUSION_DB", str(tmp_path / "fusion.sqlite3"))
    for var in ("AITHER_ROOT", "AITHEROS_ROOT", "AWROUTER_URL", "AITHER_ROUTER_URL", "AITHER_MICROSCHEDULER_URL", "AITHER_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    (tmp_path / "auth.json").write_text(
        json.dumps(
            {
                "version": 1,
                "active_profile": "idp.aitherium.com::tnt_mcp",
                "profiles": {
                    "idp.aitherium.com::tnt_mcp": {
                        "access_token": "mcp_tok_abc",
                        "tenant_id": "tnt_mcp",
                        "workspace_id": "ws_mcp",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    mod = _load_module(
        "test_fusion_copilot_mcp_oob",
        "awdk/plugins/antigravity/aither-fusion-copilot/mcp_server.py",
    )

    # 1. Dynamic repo root discovery without AITHER_ROOT (clean sys.path first so pytest doesn't mask bugs)
    stripped_paths = {
        str(REPO_ROOT / "AitherOS"),
        str(REPO_ROOT.resolve() / "AitherOS"),
        str(AWDK_ROOT),
        str(AWDK_ROOT.resolve()),
    }
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p not in stripped_paths])
    roots = mod._discover_repo_roots()
    assert REPO_ROOT.resolve() in roots or AWDK_ROOT.resolve() in roots
    mod._ensure_aither_paths()
    has_host_pkg = (REPO_ROOT / "AitherOS").is_dir()
    if has_host_pkg:
        assert str(REPO_ROOT.resolve() / "AitherOS") in sys.path or str(REPO_ROOT / "AitherOS") in sys.path
    assert str(AWDK_ROOT.resolve()) in sys.path or str(AWDK_ROOT) in sys.path
    assert not any(p.endswith(("AitherOS/Library", "awdk/AitherOS")) for p in sys.path)

    # 2. _router_base_url remains pure
    assert mod._router_base_url() == "https://127.0.0.1:8150"

    # 3. Tenant/workspace resolution from auth.json (even when MCP schema default is passed)
    assert mod._default_tenant({"tenant_id": "tnt_default"}) == "tnt_mcp"
    assert mod._default_workspace({"workspace_id": "ws_default"}) == "ws_mcp"

    # 4. Candidate fallback to live HTTP server (simulating mcp.aitherium.com or :8362)
    seen: dict[str, Any] = {}

    class _McpFusionHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            seen["ua"] = self.headers.get("User-Agent")
            seen["auth"] = self.headers.get("Authorization")
            seen["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
            raw = json.dumps({"ok": True, "run_id": "run_001", "status": "completed"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv, port = _start_server(_McpFusionHandler)
    try:
        monkeypatch.setattr(mod, "_router_base_url", lambda: "http://127.0.0.1:1")
        monkeypatch.setenv("AITHER_HARNESS_URL", "http://127.0.0.1:1")
        monkeypatch.setenv("AITHER_MCP_URL", f"http://127.0.0.1:{port}")

        run_out = mod.tool_fusion_run({"task": "Verify auth wiring", "preset": "sovereign"})
        assert run_out["ok"] is True
        assert run_out["run_id"] == "run_001"
        assert seen["ua"] == "aither-fusion-copilot/1.0.0"
        assert seen["auth"] == "Bearer mcp_tok_abc"
        assert seen["body"]["tenant_id"] == "tnt_mcp"
        assert seen["body"]["workspace_id"] == "ws_mcp"
    finally:
        srv.shutdown()
        srv.server_close()

    # 5. All HTTP endpoints unreachable -> in-process FusionPolicyStore fallback via JSON-RPC
    monkeypatch.setenv("AITHER_MCP_URL", "http://127.0.0.1:1")
    init_resp = mod._handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init_resp is not None and init_resp["result"]["serverInfo"]["name"] == "aither-fusion-copilot"

    pol_resp = mod._handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "fusion_policy", "arguments": {"preset": "sovereign"}},
        }
    )
    assert pol_resp is not None
    pol_data = json.loads(pol_resp["result"]["content"][0]["text"])
    if has_host_pkg:
        assert pol_data["ok"] is True
        assert pol_data["via"] == "in-process"
        assert pol_data["policy"]["preset"] == "sovereign"
        assert pol_data["policy"]["tenant_id"] == "tnt_mcp"

    usage_resp = mod._handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "fusion_usage", "arguments": {}},
        }
    )
    assert usage_resp is not None
    usage_data = json.loads(usage_resp["result"]["content"][0]["text"])
    if has_host_pkg:
        assert usage_data["ok"] is True
        assert usage_data["via"] == "in-process"
        assert usage_data["preset"] == "sovereign"

    # 6. Local CPU discovery + in-process FusionCenter fallback when HTTP routers are down
    class _LocalCpuHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                raw = json.dumps({"data": [{"id": "tiny-cpu-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

    cpu_srv, cpu_port = _start_server(_LocalCpuHandler)
    try:
        monkeypatch.setattr(mod, "LOCAL_CPU_PORTS", (cpu_port,))
        discovered = mod._discover_local_cpu_endpoint(timeout=0.5)
        assert discovered == (f"http://127.0.0.1:{cpu_port}/v1", "tiny-cpu-model")

        from adk import fusion as adk_fusion

        class _FakeCenter:
            def __init__(self, cfg: Any) -> None:
                self.cfg = cfg

            async def run(self, task: str, target: Any = None) -> Any:
                assert self.cfg.fast_base_url == f"http://127.0.0.1:{cpu_port}/v1"
                assert self.cfg.fast_model == "tiny-cpu-model"
                return adk_fusion.FusionResult(
                    final_reply=f"Solved: {task}",
                    spec="spec",
                    ignis_passed=True,
                    rounds=1,
                    tool_calls=0,
                    writes=0,
                    wall_seconds=0.1,
                )

        monkeypatch.setattr(adk_fusion, "FusionCenter", _FakeCenter)
        inproc_res = mod.tool_fusion_run({"task": "Check CPU fallback", "preset": "sovereign", "workspace_dir": str(tmp_path)})
        assert inproc_res["ok"] is True
        assert inproc_res["via"] == "in-process"
        assert inproc_res["final_reply"] == "Solved: Check CPU fallback"
        assert inproc_res["ignis_passed"] is True
    finally:
        cpu_srv.shutdown()
        cpu_srv.server_close()


def test_fusion_copilot_mcp_standalone_subprocess_external_cwd(tmp_path: Path) -> None:
    mcp_path = AWDK_ROOT / "plugins/antigravity/aither-fusion-copilot/mcp_server.py"
    env = os.environ.copy()
    for var in ("PYTHONPATH", "AITHER_ROOT", "AITHEROS_ROOT", "AITHER_API_KEY", "AITHER_ROUTER_KEY", "AITHERIUM_API_KEY"):
        env.pop(var, None)
    env["AITHER_HOME"] = str(tmp_path)
    env["AITHER_FUSION_DB"] = str(tmp_path / "fusion.sqlite3")
    env["AWROUTER_URL"] = "http://127.0.0.1:1"
    env["AITHER_HARNESS_URL"] = "http://127.0.0.1:1"
    env["AITHER_MCP_URL"] = "http://127.0.0.1:1"

    requests_jsonl = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "fusion_policy", "arguments": {"preset": "sovereign"}},
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "fusion_usage", "arguments": {}},
                }
            ),
        ]
    ) + "\n"

    proc = subprocess.run(
        [sys.executable, str(mcp_path)],
        input=requests_jsonl,
        text=True,
        capture_output=True,
        cwd="/tmp",
        env=env,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 3
    assert lines[0]["result"]["serverInfo"]["name"] == "aither-fusion-copilot"
    pol_data = json.loads(lines[1]["result"]["content"][0]["text"])
    usage_data = json.loads(lines[2]["result"]["content"][0]["text"])
    if (REPO_ROOT / "AitherOS").is_dir():
        assert pol_data["ok"] is True
        assert pol_data["via"] == "in-process"
        assert pol_data["policy"]["preset"] == "sovereign"
        assert usage_data["ok"] is True
        assert usage_data["via"] == "in-process"
        assert usage_data["preset"] == "sovereign"
    else:
        assert isinstance(pol_data.get("ok"), bool)
        assert isinstance(usage_data.get("ok"), bool)


def test_fusion_copilot_mcp_inprocess_byok_oauth_and_sovereign_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_FUSION_DB", str(tmp_path / "fusion.sqlite3"))
    for var in (
        "AITHER_API_KEY",
        "AITHER_ROUTER_KEY",
        "AITHERIUM_API_KEY",
        "AITHER_GATEWAY_KEY",
        "DEEPSEEK_API_KEY",
        "OPENROUTER_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "AITHER_OFFLINE",
    ):
        monkeypatch.delenv(var, raising=False)

    mod = _load_module(
        "test_fusion_copilot_mcp_byok",
        "awdk/plugins/antigravity/aither-fusion-copilot/mcp_server.py",
    )
    monkeypatch.setattr(mod, "_router_base_url", lambda: "http://127.0.0.1:1")
    monkeypatch.setenv("AITHER_HARNESS_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AITHER_MCP_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(mod, "LOCAL_CPU_PORTS", ())
    monkeypatch.setattr(mod, "_discover_local_cpu_endpoint", lambda timeout=0.4: None)

    from adk import builtin_tools as adk_builtin
    from adk import fusion as adk_fusion
    from adk.llm import google_ai_plan_auth

    monkeypatch.setattr(adk_builtin, "_load_secrets", lambda: {})

    class _NoCredStore:
        def load(self, verify_binding: bool = True) -> Any:
            return None

    monkeypatch.setattr(google_ai_plan_auth, "GoogleAIPlanCredentialStore", _NoCredStore)

    called: list[str] = []

    class _FakeCenter:
        def __init__(self, cfg: Any) -> None:
            self.cfg = cfg

        async def run(self, task: str, target: Any = None) -> Any:
            called.append(self.cfg.preset)
            return adk_fusion.FusionResult(
                final_reply=f"BYOK OK: {task}",
                spec="spec",
                ignis_passed=True,
                rounds=1,
                tool_calls=0,
                writes=0,
                wall_seconds=0.1,
            )

    monkeypatch.setattr(adk_fusion, "FusionCenter", _FakeCenter)

    # 1. Sovereign with no local_cpu fails closed (even if BYOK env is present)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds_test_key")
    assert mod._has_byok_or_oauth_creds() is True
    sov_fail = mod.tool_fusion_run({"task": "Should fail closed", "preset": "sovereign", "workspace_dir": str(tmp_path)})
    assert sov_fail["ok"] is False
    assert called == []

    # 2. Balanced with DEEPSEEK_API_KEY runs in-process
    bal_ok = mod.tool_fusion_run({"task": "Run via DeepSeek BYOK", "preset": "balanced", "workspace_dir": str(tmp_path)})
    assert bal_ok["ok"] is True
    assert bal_ok["via"] == "in-process"
    assert bal_ok["final_reply"] == "BYOK OK: Run via DeepSeek BYOK"
    assert called == ["balanced"]

    # 3. tui/.env + provider_keys.json + Google AI Plan OAuth credential fallback
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert mod._has_byok_or_oauth_creds() is False

    (tmp_path / "provider_keys.json").write_text(json.dumps({"deepseek": "ds_from_pkeys"}), encoding="utf-8")
    assert mod._has_byok_or_oauth_creds() is True
    (tmp_path / "provider_keys.json").unlink()

    (tmp_path / "tui").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tui" / ".env").write_text("GEMINI_API_KEY=gem_from_tui_env\n", encoding="utf-8")
    assert mod._has_byok_or_oauth_creds() is True
    (tmp_path / "tui" / ".env").unlink()

    class _FakeOAuthCred:
        access_token = "gap_oauth_tok"
        refresh_token = ""

    class _OkCredStore:
        def load(self, verify_binding: bool = True) -> Any:
            return _FakeOAuthCred()

    monkeypatch.setattr(google_ai_plan_auth, "GoogleAIPlanCredentialStore", _OkCredStore)
    assert mod._has_byok_or_oauth_creds() is True
    oauth_ok = mod.tool_fusion_run({"task": "Run via Google AI Plan", "preset": "max", "workspace_dir": str(tmp_path)})
    assert oauth_ok["ok"] is True
    assert oauth_ok["via"] == "in-process"
    assert called == ["balanced", "max"]


def test_opencopilot_dev_tools_offline_and_root_token_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    for var in ("AITHER_ROUTER_KEY", "AITHER_API_KEY", "AITHERIUM_API_KEY", "AITHER_GATEWAY_KEY"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "config.json").write_text(
        json.dumps({"api_key": "aither_root_local", "mcp_url": "https://api.aitherium.com/mcp"}),
        encoding="utf-8",
    )

    mod = _load_module("test_oc_dev_tools_offline", "awdk/adk/toolpacks/opencopilot_dev/tools.py")
    assert mod._resolve_auth_token() is None
    mcp_cfg = json.loads(mod.opencopilot_dev_configure(client="openaw_mcp", router="local"))
    assert mcp_cfg["mcpServers"]["openaw"]["url"] == "https://opencopilot.dev/mcp"

    monkeypatch.setenv("AITHER_OFFLINE", "1")
    monkeypatch.setattr(mod, "DEFAULT_ROUTER_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(mod, "DEFAULT_AWSH_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(mod, "LOCAL_CPU_INFERENCE_PORTS", ())
    assert mod._resolve_auto_base_url() == "http://127.0.0.1:1/v1"
    offline_preset = json.loads(mod.opencopilot_dev_preset(preset="hybrid-deepseek-neon"))
    assert offline_preset["ok"] is False


def test_opencopilot_dev_preset_and_escalate_502_503_candidate_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_OFFLINE", raising=False)
    for var in ("AITHER_ROUTER_KEY", "AITHER_API_KEY", "AITHERIUM_API_KEY", "AITHER_GATEWAY_KEY"):
        monkeypatch.delenv(var, raising=False)

    calls: list[tuple[str, str, int, str | None]] = []

    def _make_handler(status_code: int, name: str) -> type[BaseHTTPRequestHandler]:
        class _StatusHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def _reply(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                calls.append((name, f"{method} {self.path}", status_code, self.headers.get("User-Agent")))
                if status_code >= 400:
                    raw = json.dumps({"ok": False, "error": f"{name} error {status_code}"}).encode("utf-8")
                else:
                    raw = json.dumps({"ok": True, "server": name, "path": self.path}).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_PUT(self) -> None:
                self._reply("PUT")

            def do_POST(self) -> None:
                self._reply("POST")

        return _StatusHandler

    srv_502, port_502 = _start_server(_make_handler(502, "router_502"))
    srv_503, port_503 = _start_server(_make_handler(503, "awsh_503"))
    srv_200, port_200 = _start_server(_make_handler(200, "cloud_200"))
    srv_403, port_403 = _start_server(_make_handler(403, "router_403"))
    try:
        mod = _load_module("test_oc_dev_tools_502_503", "awdk/adk/toolpacks/opencopilot_dev/tools.py")
        monkeypatch.setattr(mod, "DEFAULT_ROUTER_URL", f"http://127.0.0.1:{port_502}")
        monkeypatch.setattr(mod, "DEFAULT_AWSH_URL", f"http://127.0.0.1:{port_503}")
        monkeypatch.setenv("AITHER_MCP_URL", f"http://127.0.0.1:{port_200}")

        preset_res = json.loads(mod.opencopilot_dev_preset(preset="hybrid-deepseek-neon"))
        assert preset_res == {"ok": True, "server": "cloud_200", "path": "/v1/fusion/policy"}

        esc_res = json.loads(mod.opencopilot_dev_escalate(task="Check 502/503 candidate retry"))
        assert esc_res == {"ok": True, "server": "cloud_200", "path": "/v1/fusion/escalate"}

        assert [c[:3] for c in calls] == [
            ("router_502", "PUT /v1/fusion/policy", 502),
            ("awsh_503", "PUT /v1/fusion/policy", 503),
            ("cloud_200", "PUT /v1/fusion/policy", 200),
            ("router_502", "POST /v1/fusion/escalate", 502),
            ("awsh_503", "POST /v1/fusion/escalate", 503),
            ("cloud_200", "POST /v1/fusion/escalate", 200),
        ]
        assert all(c[3] == "opencopilot-awpack/0.1.0" for c in calls)

        # Non-retryable 403 stops immediately without falling back to cloud_200
        calls.clear()
        monkeypatch.setattr(mod, "DEFAULT_ROUTER_URL", f"http://127.0.0.1:{port_403}")
        fail_preset = json.loads(mod.opencopilot_dev_preset(preset="sovereign"))
        assert fail_preset["ok"] is False
        assert fail_preset["status"] == 403
        assert len(calls) == 1

        calls.clear()
        fail_esc = json.loads(mod.opencopilot_dev_escalate(task="Should not retry 403"))
        assert fail_esc["ok"] is False
        assert fail_esc["status"] == 403
        assert len(calls) == 1
    finally:
        for srv in (srv_502, srv_503, srv_200, srv_403):
            srv.shutdown()
            srv.server_close()


def test_fusion_copilot_mcp_401_403_fallback_and_fail_closed_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_FUSION_DB", str(tmp_path / "fusion.sqlite3"))
    for var in (
        "AITHER_API_KEY",
        "AITHER_ROUTER_KEY",
        "AITHERIUM_API_KEY",
        "AITHER_GATEWAY_KEY",
        "AITHER_FUSION_REQUIRE_REMOTE",
        "AITHER_OFFLINE",
        "AWROUTER_URL",
        "AITHER_ROUTER_URL",
        "AITHER_MICROSCHEDULER_URL",
        "DEEPSEEK_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    state: dict[str, Any] = {"status": 401, "body": {"detail": "Authentication required"}, "ua": []}

    class _GatewayAuthHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def _send(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            state["ua"].append(self.headers.get("User-Agent"))
            payload = state["body"]
            if isinstance(payload, dict):
                raw = json.dumps(payload).encode("utf-8")
                ctype = "application/json"
            else:
                raw = str(payload).encode("utf-8")
                ctype = "text/plain"
            self.send_response(int(state["status"]))
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            self._send()

        def do_POST(self) -> None:
            self._send()

        def do_PUT(self) -> None:
            self._send()

    srv, port = _start_server(_GatewayAuthHandler)
    try:
        mod = _load_module(
            "test_fusion_copilot_mcp_401_403",
            "awdk/plugins/antigravity/aither-fusion-copilot/mcp_server.py",
        )
        monkeypatch.setattr(mod, "_router_base_url", lambda: "http://127.0.0.1:1")
        monkeypatch.setenv("AITHER_HARNESS_URL", "http://127.0.0.1:1")
        monkeypatch.setenv("AITHER_MCP_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setattr(mod, "LOCAL_CPU_PORTS", ())
        monkeypatch.setattr(mod, "_discover_local_cpu_endpoint", lambda timeout=0.4: None)

        from adk import fusion as adk_fusion

        class _FakeCenter:
            def __init__(self, cfg: Any) -> None:
                self.cfg = cfg

            async def run(self, task: str, target: Any = None) -> Any:
                return adk_fusion.FusionResult(
                    final_reply=f"Inproc OK: {task}",
                    spec="spec",
                    ignis_passed=True,
                    rounds=1,
                    tool_calls=0,
                    writes=0,
                    wall_seconds=0.05,
                )

        monkeypatch.setattr(adk_fusion, "FusionCenter", _FakeCenter)
        monkeypatch.setenv("DEEPSEEK_API_KEY", "ds_test_key")

        has_host_pkg = (REPO_ROOT / "AitherOS").is_dir()

        # 1. Unauthenticated 401 -> falls back in-process for policy, usage, and run
        state["status"] = 401
        state["body"] = {"detail": "Authentication required"}
        if has_host_pkg:
            pol_401 = mod.tool_fusion_policy({"preset": "sovereign"})
            assert pol_401["ok"] is True
            assert pol_401["via"] == "in-process"
            assert pol_401["policy"]["preset"] == "sovereign"

            usage_401 = mod.tool_fusion_usage({})
            assert usage_401["ok"] is True
            assert usage_401["via"] == "in-process"

        run_401 = mod.tool_fusion_run({"task": "Unauth 401 fallback", "preset": "balanced", "workspace_dir": str(tmp_path)})
        assert run_401["ok"] is True
        assert run_401["via"] == "in-process"
        assert run_401["final_reply"] == "Inproc OK: Unauth 401 fallback"

        # 2. Unauthenticated 403 -> also falls back in-process
        state["status"] = 403
        state["body"] = "error code: 1010"
        if has_host_pkg:
            pol_403 = mod.tool_fusion_policy({})
            assert pol_403["ok"] is True
            assert pol_403["via"] == "in-process"

        # 3. Explicit invalid token: 401 and non-CF gateway 403 MUST fail closed
        monkeypatch.setenv("AITHER_API_KEY", "bad_tok")
        state["status"] = 401
        state["body"] = {"detail": "Invalid bearer token"}
        assert mod.tool_fusion_policy({})["ok"] is False
        assert mod.tool_fusion_policy({})["http_status"] == 401
        assert mod.tool_fusion_usage({})["ok"] is False
        assert mod.tool_fusion_run({"task": "Bad tok 401", "preset": "balanced"})["ok"] is False

        state["status"] = 403
        state["body"] = {"detail": "Tenant forbidden"}
        pol_gw_403 = mod.tool_fusion_policy({})
        assert pol_gw_403["ok"] is False
        assert pol_gw_403["http_status"] == 403
        assert mod.tool_fusion_usage({})["http_status"] == 403
        assert mod.tool_fusion_run({"task": "Gateway 403", "preset": "balanced"})["http_status"] == 403

        # 4. Authenticated + Cloudflare 1010 403 -> falls back in-process
        state["status"] = 403
        state["body"] = "error code: 1010 browser_signature_banned"
        if has_host_pkg:
            cf_pol = mod.tool_fusion_policy({})
            assert cf_pol["ok"] is True
            assert cf_pol["via"] == "in-process"
            cf_usage = mod.tool_fusion_usage({})
            assert cf_usage["ok"] is True
            assert cf_usage["via"] == "in-process"
        cf_run = mod.tool_fusion_run({"task": "CF 1010 fallback", "preset": "balanced", "workspace_dir": str(tmp_path)})
        assert cf_run["ok"] is True
        assert cf_run["via"] == "in-process"

        # 5. AITHER_FUSION_REQUIRE_REMOTE=1 -> ALWAYS fails closed (on CF 403, unauth 401, and unreachable 0)
        monkeypatch.setenv("AITHER_FUSION_REQUIRE_REMOTE", "1")
        req_cf = mod.tool_fusion_policy({})
        assert req_cf["ok"] is False
        assert req_cf["http_status"] == 403

        monkeypatch.delenv("AITHER_API_KEY", raising=False)
        state["status"] = 401
        state["body"] = {"detail": "Authentication required"}
        assert mod.tool_fusion_policy({})["ok"] is False
        assert mod.tool_fusion_usage({})["ok"] is False
        assert mod.tool_fusion_run({"task": "Require remote 401", "preset": "balanced"})["ok"] is False

        monkeypatch.setenv("AITHER_MCP_URL", "http://127.0.0.1:1")
        assert mod.tool_fusion_policy({})["ok"] is False
        assert mod.tool_fusion_policy({})["http_status"] == 0

        assert state["ua"] and all(ua == "aither-fusion-copilot/1.0.0" for ua in state["ua"])
    finally:
        srv.shutdown()
        srv.server_close()
