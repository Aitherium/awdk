"""Unit tests for awdk Six Pillars P1 auto-effort, ThinkGate tool_turn,
MicroScheduler empty-content recovery, and Fusion DGX failover.
"""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest

from adk.agent import _auto_effort_for_message
from adk.commands import solve as solve_cmd
from adk.core.backends.microscheduler import MicroSchedulerBackend
from adk.fusion import FusionCenter, FusionTeamConfig


def _make_backend(handler: Any, **kw: Any) -> MicroSchedulerBackend:
    b = MicroSchedulerBackend(base_url="https://sched.test:8150", **kw)
    b._client = httpx.Client(base_url=b.base_url, transport=httpx.MockTransport(handler))
    return b


def test_auto_effort_for_message_scales_l1_to_l10() -> None:
    assert _auto_effort_for_message("hi", has_tools=False) <= 2
    assert _auto_effort_for_message("fix failing test in scheduler.py and test_scheduler.py", has_tools=True) >= 6
    lvl_debug = _auto_effort_for_message(
        "DOMAIN: debugging. A source tree has a failing test; debug and root-cause scheduler.py.",
        has_tools=True,
    )
    assert 7 <= lvl_debug <= 10


def test_microscheduler_tool_turn_sets_no_think_and_preserves_failure_think() -> None:
    seen: List[Dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        return httpx.Response(
            200,
            json={
                "model": "aitherzeal-35b",
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 3},
            },
        )

    b = _make_backend(handler, model="aitherzeal-35b", metadata={"effort": 7})

    # Routine tool result follow-up -> auto-tags tool_turn + enable_thinking=False
    b.chat(
        [
            {"role": "user", "content": "Inspect foo.py"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "1: def foo(): return 42"},
        ]
    )
    assert seen[-1]["metadata"]["tool_turn"] is True
    assert seen[-1]["metadata"]["enable_thinking"] is False
    assert seen[-1]["chat_template_kwargs"]["enable_thinking"] is False
    assert seen[-1]["reasoning_budget"] == 0
    assert seen[-1]["metadata"]["effort"] == 7

    # Failing tool output (AssertionError) -> does NOT force tool_turn no-think
    b.chat(
        [
            {"role": "user", "content": "Run tests"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c2"}]},
            {"role": "tool", "tool_call_id": "c2", "content": "Traceback... AssertionError: 1 != 2"},
        ]
    )
    assert "tool_turn" not in seen[-1]["metadata"]
    assert "enable_thinking" not in seen[-1]["metadata"]


def test_microscheduler_recovers_empty_content_with_reasoning_content(caplog: pytest.LogCaptureFixture) -> None:
    requests_seen: List[Dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        requests_seen.append(body)
        if len(requests_seen) == 1:
            return httpx.Response(
                200,
                json={
                    "model": "aitherzeal-35b",
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "reasoning_content": "Let me analyze the bug in scheduler.py: line 31 uses <= instead of <.",
                            },
                            "finish_reason": "length",
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 256},
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "aitherzeal-35b",
                "choices": [
                    {
                        "message": {"content": "```python\nprint('patched')\n```"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 140, "completion_tokens": 24},
            },
        )

    b = _make_backend(handler, model="aitherzeal-35b", metadata={"effort": 7})
    with caplog.at_level(logging.WARNING, logger="adk.backends.microscheduler"):
        reply = b.chat([{"role": "user", "content": "Fix scheduler.py"}], max_tokens=1100)

    assert len(requests_seen) == 2
    assert requests_seen[1]["metadata"]["enable_thinking"] is False
    assert requests_seen[1]["chat_template_kwargs"]["enable_thinking"] is False
    assert requests_seen[1]["reasoning_budget"] == 0
    assert requests_seen[1]["max_tokens"] >= 2048
    assert reply.content == "```python\nprint('patched')\n```"
    assert reply.recovered_from_empty is True
    assert b.stats()["empty_content_recoveries"] == 1
    assert any("empty content" in rec.message.lower() for rec in caplog.records)


def test_solve_classifies_p1_intent_and_stamps_effort_metadata() -> None:
    seen_bodies: List[Dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "model": "aitherzeal-35b",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "intent": "command",
                                    "effort": 7,
                                    "agentic": True,
                                    "reasoning_depth": "sase",
                                    "requires_grounding": False,
                                    "grounding_label": "",
                                }
                            )
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 30},
            },
        )

    model = _make_backend(handler, model="aitherzeal-35b")
    env = SimpleNamespace(
        primer=lambda: "DOMAIN: debugging. Fix failing test in scheduler.py.",
        list_files=lambda: ["scheduler.py", "test_scheduler.py"],
        last_output="FAIL: test_touching_intervals_do_not_overlap",
    )
    args = SimpleNamespace(env="debug", goal="Fix all bugs", effort=None)

    p1 = solve_cmd._classify_solve_intent(args, env, model)
    solve_cmd._apply_solve_intent_metadata(model, p1)

    assert p1["effort"] is not None and 7 <= p1["effort"] <= 10
    assert model.metadata["effort"] == p1["effort"]
    assert model.metadata["intent"] == "command"
    assert len(seen_bodies) == 1
    assert seen_bodies[0]["metadata"]["enable_thinking"] is False
    assert seen_bodies[0]["metadata"]["effort"] == 2


def test_fusion_one_shot_fails_over_from_wedged_dgx_to_local_awzeal35b(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AITHER_AWZEAL35B_URL", "http://127.0.0.1:8126")
    monkeypatch.setenv("AITHER_FUSION_DGX_TIMEOUT_S", "5")
    events: List[Dict[str, Any]] = []
    calls: List[tuple[str, str]] = []

    class FakeAsyncClient:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def post(self, url: str, json: Dict[str, Any], headers: Dict[str, Any]) -> Any:
            calls.append((url, json["model"]))
            if "100.64.0.1:8124" in url:
                raise httpx.ReadTimeout("dgx spark wedged")
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "choices": [{"message": {"content": "SPEC_OK"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 4},
                },
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    cfg = FusionTeamConfig(
        fast_model="aitherzeal-35b",
        architect_model="aitherzeal-35b-dgx",
        architect_base_url="http://100.64.0.1:8124/v1",
        local_base_url="http://127.0.0.1:8126/v1",
    )
    center = FusionCenter(cfg, on_event=lambda ev: events.append(ev))
    out = asyncio.run(
        center._one_shot(
            "atlas_spec",
            "aitherzeal-35b-dgx",
            "System",
            "Draft spec",
            timeout=120.0,
            thinking=False,
        )
    )
    assert out == "SPEC_OK"
    assert calls == [
        ("http://100.64.0.1:8124/v1/chat/completions", "aitherzeal-35b-dgx"),
        ("http://127.0.0.1:8126/v1/chat/completions", "aitherzeal-35b"),
    ]
    assert any((ev.get("kind") or ev.get("event")) == "dgx_failover" for ev in events)
