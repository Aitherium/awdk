"""Unit tests for BusinessPilot & Aitherium Workforce tools in aither-fusion-copilot MCP server."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

AWDK_ROOT = Path(__file__).resolve().parents[1]
MCP_PATH = AWDK_ROOT / "plugins/antigravity/aither-fusion-copilot/mcp_server.py"
SKILL_PATH = (
    AWDK_ROOT
    / "plugins/antigravity/aither-fusion-copilot/skills/aither-fusion-copilot/SKILL.md"
)
def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        return False


_HAS_MONOREPO_FUSION = _has_module("lib.fusion_service")


def _load_mcp_mod(name: str = "test_fusion_copilot_workforce_mcp_mod"):
    spec = importlib.util.spec_from_file_location(name, MCP_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(name, None)
    return mod


def _start_server(handler_cls):
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, srv.server_address[1]


def test_mcp_tools_list_and_skill_parity():
    mod = _load_mcp_mod()
    init = mod._handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init is not None
    assert init["result"]["serverInfo"]["name"] == "aither-fusion-copilot"
    assert init["result"]["serverInfo"]["version"] == "1.0.0"

    listed = mod._handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert listed is not None
    tool_names = [t["name"] for t in listed["result"]["tools"]]
    for required in (
        "fusion_run",
        "fusion_policy",
        "fusion_usage",
        "fusion_deliver_deal",
        "fusion_deep_research",
        "fusion_clean_room",
        "fusion_rea_toolchain",
        "fusion_workforce_catalog",
        "fusion_business_pilot",
    ):
        assert required in tool_names

    skill_md = SKILL_PATH.read_text(encoding="utf-8")
    for token in (
        "fusion_workforce_catalog",
        "fusion_business_pilot",
        "workforce_research",
        "workforce_campaign",
        "workforce_pipeline",
        "workforce_finance",
        "business_pilot",
        "openaw.org",
        "a30.sh",
        "AWROUTER_URL",
        "AITHER_ROUTER_URL",
    ):
        assert token in skill_md


def test_mcp_workforce_catalog_and_business_pilot_http_wire(monkeypatch: pytest.MonkeyPatch):
    mod = _load_mcp_mod("test_wf_http_wire")
    seen: list[tuple[str, str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            seen.append(("GET", self.path, None))
            if self.path.startswith("/v1/fusion/workforce/status"):
                body = {
                    "ok": True,
                    "default_workforce_preset": "sovereign",
                    "sovereign_zero_cost": True,
                    "decision_card_gate_enforced": True,
                    "agent_pack_count": 12,
                    "workflow_count": 5,
                    "services_healthy": 3,
                }
            elif self.path.startswith("/v1/fusion/workforce"):
                body = {
                    "ok": True,
                    "schema": "workforce/v1",
                    "agent_pack_count": 12,
                    "workflow_count": 5,
                    "default_preset": "sovereign",
                }
            else:
                self.send_response(404)
                self.end_headers()
                return
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            seen.append(("POST", self.path, payload))
            if self.path == "/v1/fusion/workforce/dispatch":
                if payload.get("external_write") and not payload.get("decision_card_id"):
                    gate_doc = {
                        "ok": False,
                        "blocked_by_decision_card": True,
                        "status": "approval_required",
                    }
                    raw = json.dumps(gate_doc).encode("utf-8")
                    self.send_response(409)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                raw = json.dumps({
                    "ok": True,
                    "workflow_id": payload.get("workflow"),
                    "preset": payload.get("preset"),
                    "status": "planned",
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

    srv, port = _start_server(_Handler)
    try:
        monkeypatch.setenv("AWROUTER_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("AITHER_HARNESS_URL", "http://127.0.0.1:1")
        monkeypatch.setenv("AITHER_OFFLINE", "1")

        cat = mod.tool_fusion_workforce_catalog({"tier": "free"})
        assert cat["ok"] is True
        assert cat["agent_pack_count"] == 12
        assert cat["default_preset"] == "sovereign"

        st = mod.tool_fusion_business_pilot({"action": "status"})
        assert st["ok"] is True
        assert st["services_healthy"] == 3

        plan = mod.tool_fusion_business_pilot(
            {"action": "plan", "workflow": "workforce_research", "task": "Scan AI infra"}
        )
        assert plan["ok"] is True
        assert plan["preset"] == "sovereign"
        assert plan["workflow_id"] == "workforce_research"

        blocked = mod.tool_fusion_business_pilot({
            "action": "plan",
            "workflow": "workforce_pipeline",
            "task": "Email lead",
            "external_write": True,
        })
        assert blocked["ok"] is False
        assert blocked["http_status"] == 409
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.skipif(
    not _HAS_MONOREPO_FUSION,
    reason="requires AitherOS monorepo lib.fusion_service",
)
def test_mcp_workforce_inprocess_fallback(monkeypatch: pytest.MonkeyPatch):
    mod = _load_mcp_mod("test_wf_inprocess")
    monkeypatch.setenv("AWROUTER_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AITHER_HARNESS_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AITHER_OFFLINE", "1")

    cat = mod.tool_fusion_workforce_catalog({})
    assert cat["ok"] is True
    assert cat["via"] == "in-process"
    assert cat["agent_pack_count"] == 12
    assert cat["workflow_count"] == 5

    blocked = mod.tool_fusion_business_pilot({
        "action": "plan",
        "workflow": "business_pilot",
        "external_write": True,
    })
    assert blocked["ok"] is False
    assert blocked["via"] == "in-process"
    assert blocked["blocked_by_decision_card"] is True

    ok_plan = mod.tool_fusion_business_pilot({
        "action": "plan",
        "workflow": "workforce_finance",
        "task": "Review Plutus VIRTUAL_MIRROR",
    })
    assert ok_plan["ok"] is True
    assert ok_plan["via"] == "in-process"
    assert ok_plan["preset"] == "sovereign"
    assert ok_plan["sovereign_zero_cost"] is True
