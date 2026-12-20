"""Gate 2 Challenger regression tests for reproducible M2 contract bugs."""

from __future__ import annotations

import asyncio
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest

_ROOT = Path(__file__).resolve().parents[2]
_AWDK = _ROOT / "awdk"
_AITHEROS = _ROOT / "AitherOS"
for _p in (_AWDK, _AITHEROS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def test_stream_react_prefix_cache_stable_across_trivial_then_code_turn(tmp_path: Path) -> None:
    """Bug 1: `stream_react` with `prefix_cache_stable=True` mutates `messages[0]` when Turn 1 is trivial."""
    from adk.agent import AitherAgent
    from adk.intent import IntentDecision
    from adk.llm.openai_compat import OpenAIProvider
    from adk.memory import Memory

    wire_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        wire_payloads.append(body)
        idx = len(wire_payloads)
        sse = (
            f'data: {{"model":"aitherzeal-35b","choices":[{{"index":0,"delta":{{"content":"FINAL: ok-{idx}"}}}}]}}\n\n'
            f'data: {{"model":"aitherzeal-35b","choices":[{{"index":0,"delta":{{}},"finish_reason":"stop"}}],"usage":{{"prompt_tokens":100,"completion_tokens":5,"prompt_cache_hit_tokens":80}}}}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")
        return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

    prov = OpenAIProvider(base_url="http://127.0.0.1:8099/v1", api_key="local", default_model="aitherzeal-35b")
    prov._client = lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(_handler))  # type: ignore[assignment]

    agent = AitherAgent(
        name="gate2_react_prefix",
        system_prompt="You are a concise tester.",
        llm=prov,  # type: ignore[arg-type]
        memory=Memory(db_path=tmp_path / "mem.db", agent_name="gate2_react_prefix"),
        builtin_tools=False,
        user_mcp=False,
        prefix_cache_stable=True,
    )

    @agent.tool
    def inspect_repo(path: str = ".") -> str:
        """Inspect repository path."""
        return path

    asyncio.run(
        agent.stream_react(
            "hi",
            on_event=lambda _e: None,
            session_id="s-trivial-code",
            decision=IntentDecision(intent="chat", agentic=False, effort=1, reasoning_depth="skip"),
            effort=1,
        )
    )
    asyncio.run(
        agent.stream_react(
            "inspect git diff in the repo",
            on_event=lambda _e: None,
            session_id="s-trivial-code",
            decision=IntentDecision(intent="code", agentic=True, effort=7, reasoning_depth="sase"),
            effort=7,
        )
    )

    assert len(wire_payloads) == 2
    assert json.dumps(wire_payloads[0]["messages"][0], sort_keys=True) == json.dumps(
        wire_payloads[1]["messages"][0], sort_keys=True
    )


def test_llm_queue_respects_no_4b_downgrade_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bug 2a: `AitherLLMQueue` ignores `metadata['no_4b_downgrade']` set by `AitherMicroScheduler`."""
    monkeypatch.setenv("AITHER_VLLM_URL", "http://127.0.0.1:8000")
    mod = pytest.importorskip("lib.cognitive.AitherLLMQueue", reason="lib.cognitive lives in the monorepo")
    LLMQueue, LLMRequest = mod.LLMQueue, mod.LLMRequest

    q = LLMQueue()
    q._backend_health["llamacpp_bonsai4b"] = True
    req = LLMRequest(
        prompt="hi",
        messages=[{"role": "user", "content": "hi"}],
        model="bonsai2-27b",
        max_tokens=256,
        metadata={
            "local_only": True,
            "allow_cloud": False,
            "no_4b_downgrade": True,
            "effort": 3,
        },
    )
    fb = q._fallback_backend_name("llamacpp_local", req)
    assert fb != "llamacpp_bonsai4b"


def test_local_bridge_sovereign_microscheduler_hop_preserves_local_only() -> None:
    """Bug 2b: `local_bridge` forwarding `aither-fusion-sovereign` to `microscheduler` must preserve `local_only`."""
    import threading
    from adk.harnesses.local_bridge import BridgeRuntime, UpstreamSpec, create_server

    captured_payloads: list[dict[str, Any]] = []

    def _transport(spec: UpstreamSpec, path: str, payload: dict[str, Any] | None, stream: bool):
        captured_payloads.append({"spec": spec.name, "payload": payload or {}})
        return 200, {}, json.dumps({
            "id": "cmpl-ms",
            "object": "chat.completion",
            "model": "aitherzeal-35b",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }).encode("utf-8")

    ups = [
        UpstreamSpec(
            name="microscheduler",
            base_url="https://127.0.0.1:8150",
            default_model="aitherzeal-35b",
            aliases=("microscheduler",),
            is_cloud=False,
            priority=4,
        ),
    ]
    rt = BridgeRuntime(upstreams=ups, transport=_transport, fairy_gate_enabled=False)
    srv = create_server("127.0.0.1", 0, runtime=rt)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions",
            data=json.dumps({"model": "aither-fusion-sovereign", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200
    finally:
        srv.shutdown()
        srv.server_close()

    assert len(captured_payloads) == 1
    forwarded = captured_payloads[0]["payload"]
    meta = forwarded.get("metadata") or {}
    assert forwarded.get("model") == "aither-fusion-sovereign" or meta.get("local_only") is True


def test_fusion_center_specialist_offers_all_bound_tools_without_hiding_run_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug 4: `FusionCenter._run_specialist` must expose `run_tests`/`grep_files`/`notes_append` directly, not hide them behind `load_tools`."""
    monkeypatch.delenv("ADK_TOOL_SELECTION", raising=False)
    from adk.fusion import FusionCenter, FusionTeamConfig, HostWorkspaceTarget
    from adk.llm.openai_compat import OpenAIProvider

    captured_tools: list[list[str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_tools.append([t["function"]["name"] for t in (body.get("tools") or [])])
        return httpx.Response(
            200,
            json={
                "id": "cmpl-ignis",
                "object": "chat.completion",
                "model": "aitherzeal-35b",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "VERDICT: PASS"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
            },
        )

    orig_init = OpenAIProvider.__init__

    def _mock_init(self: Any, *args: Any, **kwargs: Any) -> None:
        orig_init(self, *args, **kwargs)
        self._client = lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(_handler))  # type: ignore[assignment]

    monkeypatch.setattr(OpenAIProvider, "__init__", _mock_init)

    cfg = FusionTeamConfig.from_preset("sovereign")
    center = FusionCenter(cfg)
    target = HostWorkspaceTarget(str(tmp_path))
    reply, _state = asyncio.run(
        center._run_specialist(
            lane="ignis_verifier",
            persona="demiurge",
            model="aitherzeal-35b",
            prompt="Run pytest and verify every REQ-1.",
            target=target,
            tool_loops=4,
            budget_s=30.0,
            fast_no_think=True,
            read_only_repo=True,
            mode="code_edit",
        )
    )
    assert "VERDICT: PASS" in reply
    assert captured_tools, "Expected at least one LLM request from _run_specialist"
    offered = set(captured_tools[0])
    assert {"shell_exec", "file_read", "grep_files", "notes_append", "file_write", "run_tests"}.issubset(offered), (
        f"Specialist hid bound tools behind load_tools: {sorted(offered)}"
    )
