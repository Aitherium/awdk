"""Comprehensive offline tests for ``adk router`` (OpenAI + Anthropic Messages proxy,
per-family sampling injection, client connect/revert, status, fast calibrate, zero LAN IPs).
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from adk.commands import router as router_mod
from adk.commands.router import (
    BackendEntry,
    LocalRouterServer,
    anthropic_to_openai_request,
    connect_clients,
    discover_backends,
    openai_to_anthropic_response,
    run_fast_probe,
)


def _start_mock_openai_backend(model_id: str, mode: str = "echo"):
    """Spin up a loopback OpenAI-compatible mock server capturing all requests."""
    recorded: list[tuple[dict[str, str], dict[str, Any]]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.rstrip("/").endswith("/models"):
                body = json.dumps({"object": "list", "data": [{"id": model_id}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req_body = json.loads(self.rfile.read(length).decode("utf-8"))
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            recorded.append((hdrs, req_body))

            use_tools = bool(req_body.get("tools")) and mode in ("tool", "auto")
            is_stream = bool(req_body.get("stream"))

            if not is_stream:
                if use_tools:
                    msg: dict[str, Any] = {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "call_read_1",
                            "type": "function",
                            "function": {
                                "name": req_body["tools"][0]["function"]["name"],
                                "arguments": json.dumps({"path": "cache.py"}),
                            },
                        }],
                    }
                    fr = "tool_calls"
                else:
                    msg = {"role": "assistant", "content": f"hello from {model_id}"}
                    fr = "stop"
                payload = {
                    "id": "chatcmpl_mock_1",
                    "model": model_id,
                    "choices": [{"index": 0, "message": msg, "finish_reason": fr}],
                    "usage": {"prompt_tokens": 25, "completion_tokens": 12, "total_tokens": 37},
                }
                raw = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            # Streaming SSE
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if use_tools:
                tool_name = req_body["tools"][0]["function"]["name"]
                chunks = [
                    {"model": model_id, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Inspecting "}, "finish_reason": None}]},
                    {"model": model_id, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_stream_1", "type": "function", "function": {"name": tool_name, "arguments": "{\"path\":"}}]}, "finish_reason": None}]},
                    {"model": model_id, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"store.py\"}"}}]}, "finish_reason": None}]},
                    {"model": model_id, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                    {"model": model_id, "choices": [], "usage": {"prompt_tokens": 30, "completion_tokens": 18, "total_tokens": 48}},
                ]
            else:
                chunks = [
                    {"model": model_id, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "streamed "}, "finish_reason": None}]},
                    {"model": model_id, "choices": [{"index": 0, "delta": {"content": model_id}, "finish_reason": None}]},
                    {"model": model_id, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                    {"model": model_id, "choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 9, "total_tokens": 29}},
                ]
            for ch in chunks:
                self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}/v1", recorded


def _parse_anthropic_sse(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    cur_ev = ""
    for line in raw_text.splitlines():
        if line.startswith("event:"):
            cur_ev = line[6:].strip()
        elif line.startswith("data:"):
            events.append((cur_ev, json.loads(line[5:].strip())))
    return events


# ── 1. Zero Hardcoded Private LAN IPs / Hygiene ─────────────────────────────


def test_router_source_contains_no_hardcoded_private_lan_ips():
    src = Path(router_mod.__file__).read_text(encoding="utf-8")
    assert not re.search(r"\b192\.168\.\d+\.\d+\b", src)
    assert not re.search(r"\b10\.\d+\.\d+\.\d+\b", src)
    assert "awzeal" not in src.lower()


# ── 2. Pure Translation Unit Tests ──────────────────────────────────────────


def test_anthropic_openai_roundtrip_with_tool_use_and_tool_result():
    anth_req = {
        "model": "claude-sonnet-4-5",
        "system": [{"type": "text", "text": "You are a coder."}],
        "max_tokens": 2048,
        "tools": [{
            "name": "read_file",
            "description": "Read a workspace file",
            "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        }],
        "tool_choice": {"type": "auto"},
        "messages": [
            {"role": "user", "content": "Read cache.py"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Reading cache.py"},
                    {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "cache.py"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "x = 1"},
                    {"type": "text", "text": "Now summarize it."},
                ],
            },
        ],
    }
    oai = anthropic_to_openai_request(anth_req)
    assert oai["messages"][0] == {"role": "system", "content": "You are a coder."}
    assert oai["messages"][2]["role"] == "assistant"
    assert oai["messages"][2]["tool_calls"][0]["function"]["name"] == "read_file"
    assert json.loads(oai["messages"][2]["tool_calls"][0]["function"]["arguments"]) == {"path": "cache.py"}
    assert oai["messages"][3] == {"role": "tool", "tool_call_id": "toolu_1", "content": "x = 1"}
    assert oai["messages"][4] == {"role": "user", "content": "Now summarize it."}
    assert oai["tools"][0]["function"]["parameters"]["required"] == ["path"]
    assert oai["tool_choice"] == "auto"

    oai_resp = {
        "id": "chatcmpl_9",
        "model": "deepseek-v4-flash",
        "choices": [{
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": "Checking file",
                "tool_calls": [{
                    "id": "call_77",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "store.py"}'},
                }],
            },
        }],
        "usage": {"prompt_tokens": 111, "completion_tokens": 22},
    }
    anth_resp = openai_to_anthropic_response(oai_resp, model_label="deepseek-v4-flash")
    assert anth_resp["type"] == "message"
    assert anth_resp["stop_reason"] == "tool_use"
    assert anth_resp["usage"] == {"input_tokens": 111, "output_tokens": 22}
    assert anth_resp["content"][0] == {"type": "text", "text": "Checking file"}
    assert anth_resp["content"][1] == {
        "type": "tool_use",
        "id": "call_77",
        "name": "read_file",
        "input": {"path": "store.py"},
    }


# ── 3. In-Process LocalRouterServer E2E (OpenAI + Anthropic, Stream + Non-Stream + Tools) ─


def test_router_e2e_openai_and_anthropic_with_family_profiles_and_2d_routing():
    bonsai_srv, bonsai_url, bonsai_rec = _start_mock_openai_backend("bonsai-2.5-27b", mode="auto")
    ds_srv, ds_url, ds_rec = _start_mock_openai_backend("deepseek-v4-flash", mode="auto")
    backends = [
        BackendEntry(name="bonsai", base_url=bonsai_url, model="bonsai-2.5-27b", lane="fast_local", healthy=True, models=["bonsai-2.5-27b"]),
        BackendEntry(name="deepseek", base_url=ds_url, model="deepseek-v4-flash", lane="deep_coding", healthy=True, models=["deepseek-v4-flash"]),
    ]
    lane_models = {"fast_local": "bonsai-2.5-27b", "deep_coding": "deepseek-v4-flash"}
    router = LocalRouterServer("127.0.0.1", 0, backends=backends, lane_models=lane_models)
    router.start_background()

    try:
        with httpx.Client(base_url=router.base_url, timeout=15.0) as client:
            # Health & /v1/models
            h = client.get("/health")
            assert h.status_code == 200 and h.json()["healthy"] == 2
            models = [m["id"] for m in client.get("/v1/models").json()["data"]]
            assert "auto" in models and "bonsai-2.5-27b" in models and "deepseek-v4-flash" in models

            # 1) OpenAI non-streaming simple chat -> routes to fast_local (bonsai) w/ bonsai profile (temp=0.2, pp=1.0)
            r1 = client.post("/v1/chat/completions", json={
                "model": "auto",
                "messages": [{"role": "user", "content": "hello there"}],
            })
            assert r1.status_code == 200
            assert r1.headers["x-aither-route-lane"] == "fast_local"
            assert r1.json()["choices"][0]["message"]["content"] == "hello from bonsai-2.5-27b"
            b_hdr, b_body = bonsai_rec[-1]
            assert b_hdr["x-priority"] == "interactive"
            assert b_body["temperature"] == 0.2
            assert b_body["presence_penalty"] == 1.0
            assert b_body["top_p"] == 0.95
            assert b_body["top_k"] == 20
            assert b_body["min_p"] == 0.05
            assert b_body["reasoning_budget"] == 0
            assert b_body["chat_template_kwargs"]["enable_thinking"] is False

            # 2) OpenAI streaming multi-file refactor with tool_calls -> routes DIRECT to deep_coding (deepseek, temp=0.7, pp=0.0)
            r2 = client.post("/v1/chat/completions", json={
                "model": "auto",
                "stream": True,
                "messages": [{"role": "user", "content": "refactor cache.py and store.py"}],
                "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
            })
            assert r2.status_code == 200
            assert r2.headers["x-aither-route-lane"] == "deep_coding"
            assert '"call_stream_1"' in r2.text and "data: [DONE]" in r2.text
            _d_hdr, d_body = ds_rec[-1]
            assert d_body["temperature"] == 0.7
            assert d_body["presence_penalty"] == 0.0
            assert "reasoning_budget" not in d_body
            assert d_body["reasoning_effort"] == "medium"

            # 3) Anthropic /v1/messages non-streaming + tool_use (Claude Code model alias)
            r3 = client.post("/v1/messages", json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 1024,
                "system": "Be precise.",
                "tools": [{
                    "name": "read_file",
                    "description": "Read file",
                    "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
                }],
                "messages": [{"role": "user", "content": "refactor cache.py and store.py"}],
            })
            assert r3.status_code == 200
            assert r3.headers["x-aither-route-lane"] == "deep_coding"
            a3 = r3.json()
            assert a3["type"] == "message"
            assert a3["stop_reason"] == "tool_use"
            assert a3["content"][0]["type"] == "tool_use"
            assert a3["content"][0]["name"] == "read_file"
            assert a3["content"][0]["input"] == {"path": "cache.py"}

            # 4) Anthropic /v1/messages STREAMING SSE (text_delta + tool_use + input_json_delta + message_delta + message_stop)
            r4 = client.post("/v1/messages", json={
                "model": "claude-opus-4-5",
                "max_tokens": 1024,
                "stream": True,
                "tools": [{
                    "name": "read_file",
                    "description": "Read file",
                    "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
                }],
                "messages": [{"role": "user", "content": "refactor cache.py and store.py"}],
            })
            assert r4.status_code == 200
            events = _parse_anthropic_sse(r4.text)
            names = [ev for ev, _ in events]
            assert names[0] == "message_start"
            assert "content_block_start" in names
            assert "content_block_delta" in names
            assert "content_block_stop" in names
            assert names[-2] == "message_delta"
            assert names[-1] == "message_stop"

            # Verify both text_delta and tool_use input_json_delta streamed cleanly
            text_deltas = [
                d["delta"]["text"]
                for ev, d in events
                if ev == "content_block_delta" and d["delta"]["type"] == "text_delta"
            ]
            assert "".join(text_deltas) == "Inspecting "

            tool_starts = [
                d["content_block"]
                for ev, d in events
                if ev == "content_block_start" and d["content_block"]["type"] == "tool_use"
            ]
            assert len(tool_starts) == 1
            assert tool_starts[0]["id"] == "call_stream_1"
            assert tool_starts[0]["name"] == "read_file"

            json_parts = [
                d["delta"]["partial_json"]
                for ev, d in events
                if ev == "content_block_delta" and d["delta"]["type"] == "input_json_delta"
            ]
            assert json.loads("".join(json_parts)) == {"path": "store.py"}

            msg_delta = [d for ev, d in events if ev == "message_delta"][0]
            assert msg_delta["delta"]["stop_reason"] == "tool_use"
            assert msg_delta["usage"]["output_tokens"] == 18

            # 5) /v1/router/status tracks protocols & lanes
            st = client.get("/v1/router/status").json()
            assert st["requests_total"] == 4
            assert st["requests_by_protocol"] == {"openai": 2, "anthropic": 2}
            assert st["requests_by_lane"]["fast_local"] == 1
            assert st["requests_by_lane"]["deep_coding"] == 3
    finally:
        router.close()
        bonsai_srv.shutdown()
        bonsai_srv.server_close()
        ds_srv.shutdown()
        ds_srv.server_close()


# ── 4. Client Connect / Dry-Run / Atomic Revert + Status + Fast Calibrate ───


def test_connect_dry_run_apply_and_atomic_revert(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))

    # Pre-existing Claude settings with user keys must be preserved AND restored verbatim on --revert
    claude_cfg = tmp_path / ".claude" / "settings.json"
    claude_cfg.parent.mkdir(parents=True, exist_ok=True)
    original_claude = json.dumps({"theme": "dark", "env": {"FOO": "bar"}}, indent=2) + "\n"
    claude_cfg.write_text(original_claude, encoding="utf-8")

    # Dry-run writes nothing
    dry = connect_clients("all", port=4123, dry_run=True)
    assert len(dry) == 6
    assert all("[dry-run]" in r["result"] for r in dry)
    assert claude_cfg.read_text(encoding="utf-8") == original_claude
    assert not (tmp_path / ".codex" / "config.toml").exists()

    # Apply all 6 clients
    applied = connect_clients("all", port=4123, dry_run=False)
    assert len(applied) == 6
    patched = json.loads(claude_cfg.read_text(encoding="utf-8"))
    assert patched["theme"] == "dark"
    assert patched["env"]["FOO"] == "bar"
    assert patched["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4123"
    assert "http://127.0.0.1:4123/v1" in (tmp_path / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert "http://127.0.0.1:4123/v1" in (tmp_path / ".aider.conf.yml").read_text(encoding="utf-8")

    # Atomic revert restores original Claude settings & removes router-created files
    reverted = connect_clients("all", port=4123, revert=True)
    assert len(reverted) == 6
    assert claude_cfg.read_text(encoding="utf-8") == original_claude
    assert not (tmp_path / ".codex" / "config.toml").exists()
    assert not (tmp_path / ".aider.conf.yml").exists()


def test_discover_backends_via_env_and_fast_probe_and_status(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))

    srv, url, _rec = _start_mock_openai_backend("bonsai-2.5-27b", mode="tool")
    try:
        monkeypatch.setenv("ADK_ROUTER_BACKENDS", f"local-bonsai={url}")
        backends, lane_models = discover_backends(probe_defaults=False)
        assert len(backends) == 1
        assert backends[0].healthy is True
        assert backends[0].model == "bonsai-2.5-27b"
        assert lane_models["fast_local"] == "bonsai-2.5-27b"

        probe_rows = run_fast_probe(backends)
        assert len(probe_rows) == 1
        assert probe_rows[0]["ok"] is True
        assert probe_rows[0]["tool_call_ready"] is True

        # Status CLI command output (JSON mode)
        class _StatusArgs:
            router_command = "status"
            port = 59999
            config = ""
            json = True

        rc = router_mod.cmd_router(_StatusArgs())
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["router_running"] is False
        assert any(b["model"] == "bonsai-2.5-27b" for b in out["backends"])
        assert set(out["connected_clients"].keys()) == set(router_mod.SUPPORTED_CLIENTS)
    finally:
        srv.shutdown()
        srv.server_close()


def test_register_parser_exposes_awrouter_and_legacy_aliases(monkeypatch):
    import argparse

    parser = argparse.ArgumentParser(prog="awdk")
    sub = parser.add_subparsers(dest="command")
    router_mod.register_parser(sub)

    for cmd in ("awrouter", "router", "aither-router"):
        ns = parser.parse_args([cmd, "status", "--port", "4123", "--json"])
        assert ns.command == cmd
        assert ns.router_command == "status"
        assert ns.port == 4123
        assert ns.json is True

    monkeypatch.setenv("ADK_ROUTER_BACKENDS", "legacy=http://127.0.0.1:9991/v1")
    monkeypatch.setenv("AWROUTER_BACKENDS", "canonical=http://127.0.0.1:9992/v1")
    entries = router_mod._parse_env_backends()
    assert len(entries) == 1
    assert entries[0].name == "canonical"
    assert entries[0].base_url == "http://127.0.0.1:9992/v1"

    monkeypatch.delenv("AWROUTER_BACKENDS")
    legacy_entries = router_mod._parse_env_backends()
    assert len(legacy_entries) == 1
    assert legacy_entries[0].name == "legacy"
    assert legacy_entries[0].base_url == "http://127.0.0.1:9991/v1"

