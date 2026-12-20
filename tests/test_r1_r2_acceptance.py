"""Black-box acceptance tests for R1/R2 unification, router presets, prefix-cache, and awflow resume.

Targets observable public interfaces specified in ORIGINAL_REQUEST.md and SPEC.md:
- `adk solve --fusion --preset` CLI (`--help`, positional prompt, `--preset sovereign|balanced|max`)
- `AitherAgent` (`fusion_preset`, `prefix_cache_stable=True`, immutable `messages[0]` & stable sorted tools across `chat()` and `stream_react()`)
- `local_bridge` + `AitherMicroScheduler` virtual `aither-fusion*` routing (strict local-only `aither-fusion-sovereign`, no auto-downgrade to `bonsai-4b`)
- `awflow` `--list`, `--inspect`, and `--resume` CLI ergonomics
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import threading
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock

import pytest

_AWDK_DIR = Path(__file__).resolve().parents[1]
_REPO_ROOT = _AWDK_DIR.parent
_AITHEROS_DIR = _REPO_ROOT / "AitherOS"
_AWFLOW_PKG_DIR = _AITHEROS_DIR / "packages" / "awflow"

for p in (_AWDK_DIR, _AITHEROS_DIR, _AWFLOW_PKG_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


def _subprocess_env() -> Dict[str, str]:
    env = dict(os.environ)
    parts = [str(_AITHEROS_DIR), str(_AITHEROS_DIR / "dev" / "bench"), str(_AWDK_DIR), str(_AWFLOW_PKG_DIR)]
    if env.get("PYTHONPATH"):
        parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


# ---------------------------------------------------------------------------
# 1. `adk solve --fusion --preset` CLI
# ---------------------------------------------------------------------------


def test_adk_solve_help_lists_fusion_and_preset_flags() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "adk", "solve", "--help"],
        env=_subprocess_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout + proc.stderr
    assert "--fusion" in out
    assert "--preset" in out
    for preset in ("sovereign", "balanced", "max"):
        assert preset in out


@pytest.mark.parametrize(
    ("preset", "expected_cloud", "expected_cap"),
    [
        ("sovereign", False, 0.0),
        ("balanced", True, 0.60),
        ("max", True, 2.50),
    ],
)
def test_adk_solve_fusion_positional_prompt_and_presets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    preset: str,
    expected_cloud: bool,
    expected_cap: float,
) -> None:
    from adk import cli
    from adk.fusion import FusionCenter, FusionResult, HostWorkspaceTarget

    captured: Dict[str, Any] = {}

    async def _fake_run(self: FusionCenter, task: str, target: Any = None) -> FusionResult:
        captured["config"] = self.cfg
        captured["task"] = task
        captured["target"] = target
        return FusionResult(
            spec="REQ-1: fix bug",
            final_reply="fixed",
            ignis_passed=True,
            rounds=1,
            tool_calls=0,
            writes=0,
            wall_seconds=0.1,
            cost_usd=0.0 if not expected_cloud else 0.05,
        )

    monkeypatch.setattr(FusionCenter, "run", _fake_run)
    monkeypatch.setattr(cli, "_cached_parser", None, raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "adk",
            "solve",
            "--fusion",
            "--preset",
            preset,
            "--work-dir",
            str(tmp_path),
            "--json",
            "Fix failing tests and verify with pytest",
        ],
    )

    with pytest.raises(SystemExit) as ei:
        cli.main()
    assert int(ei.value.code or 0) == 0

    cfg = captured["config"]
    assert cfg.preset == preset
    assert cfg.effective_allow_cloud_egress() is expected_cloud
    assert pytest.approx(cfg.max_trial_cost_usd, abs=1e-6) == expected_cap
    assert "Fix failing tests and verify with pytest" in captured["task"]
    assert isinstance(captured["target"], HostWorkspaceTarget)
    assert Path(captured["target"].work_dir).resolve() == tmp_path.resolve()

    stdout = capsys.readouterr().out.strip()
    payload = json.loads(stdout.splitlines()[-1])
    assert payload.get("ignis_passed") is True or payload.get("won") is True


def test_adk_solve_fusion_failure_returns_nonzero_and_preserves_legacy_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adk import cli
    from adk.fusion import FusionCenter, FusionResult

    async def _failing_run(self: FusionCenter, task: str, target: Any = None) -> FusionResult:
        return FusionResult(
            spec="REQ-1",
            final_reply="still failing",
            ignis_passed=False,
            rounds=2,
            tool_calls=0,
            writes=0,
            wall_seconds=0.1,
        )

    monkeypatch.setattr(FusionCenter, "run", _failing_run)
    monkeypatch.setattr(cli, "_cached_parser", None, raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["adk", "solve", "--fusion", "--preset", "sovereign", "--work-dir", str(tmp_path), "Fix bug"],
    )
    with pytest.raises(SystemExit) as ei:
        cli.main()
    assert int(ei.value.code or 0) == 1

    # Legacy non-fusion --env counter parsing must remain intact without positional prompt.
    parser = argparse.ArgumentParser(prog="adk")
    sub = parser.add_subparsers(dest="command")
    cli._register_commands(sub)
    parsed = parser.parse_args(["solve", "--env", "counter", "--json"])
    assert parsed.env == "counter"
    assert parsed.fusion is False


# ---------------------------------------------------------------------------
# 2. `AitherAgent` (`fusion_preset`, `prefix_cache_stable`, `solve_with_fusion`)
# ---------------------------------------------------------------------------


def test_aither_agent_chat_prefix_cache_stable_immutable_system_and_sorted_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adk.agent import AitherAgent
    from adk.llm.base import LLMResponse

    captured_calls: List[Dict[str, Any]] = []

    async def _fake_chat(messages: Any, tools: Any = None, **kwargs: Any) -> LLMResponse:
        captured_calls.append(
            {
                "messages": [(m.role, m.content) for m in messages],
                "tool_names": [t["function"]["name"] for t in (tools or [])],
            }
        )
        return LLMResponse(content=f"ok-{len(captured_calls)}", tool_calls=[], finish_reason="stop")

    llm = AsyncMock()
    llm.chat = _fake_chat
    llm.provider_name = "test"

    agent = AitherAgent(
        name="cache-test",
        llm=llm,
        builtin_tools=False,
        system_prompt="STATIC_IDENTITY_PREFIX",
        fusion_preset="sovereign",
    )
    assert agent.prefix_cache_stable is True
    assert agent.fusion_preset == "sovereign"

    @agent.tool
    def zeta_tool(x: str) -> str:
        """Zeta."""
        return x

    def git_status() -> str:
        """Git status."""
        return "clean"

    agent._tools.register(git_status, intent_categories=["code"])

    @agent.tool
    def alpha_tool(x: str) -> str:
        """Alpha."""
        return x

    @agent.tool
    def file_read(path: str) -> str:
        """Read file."""
        return "data"

    # Simulate changing dynamic recall across turns via graph memory.
    recall_state = {"turn": 0}

    class _DynamicGraph:
        async def search(self, query: str, limit: int = 6, **kwargs: Any):
            recall_state["turn"] += 1
            return [SimpleNamespace(label=f"fact-{recall_state['turn']}", content=f"dynamic-mem-{recall_state['turn']}", metadata={})]

        async def recall_with_activation(self, query: str, limit: int = 6):
            return await self.search(query, limit=limit)

    agent._graph = _DynamicGraph()

    sid = f"prefix-chat-{uuid.uuid4().hex}"
    # Turn 1: unclassified/short intent; Turn 2: explicit code/git intent
    asyncio.run(agent.chat("reply ok", session_id=sid))
    asyncio.run(agent.chat("check git status in repository now", session_id=sid))

    assert len(captured_calls) >= 2
    first_sys = captured_calls[0]["messages"][0]
    assert first_sys[0] == "system"
    for call in captured_calls:
        assert call["messages"][0] == first_sys, "messages[0] system prefix must remain byte-identical across turns"
        assert "dynamic-mem-" not in call["messages"][0][1]

    # Dynamic memory for Turn 2 must land in the Turn 2 user message, not messages[0].
    assert any("dynamic-mem-" in msg[1] for msg in captured_calls[1]["messages"] if msg[0] == "user")

    first_tools = captured_calls[0]["tool_names"]
    assert len(first_tools) > 0
    assert first_tools == sorted(first_tools), "tool schemas must be deterministically sorted by name"
    for call in captured_calls:
        assert call["tool_names"] == first_tools, (
            "tool schema menu must remain stable across intent shifts when prefix_cache_stable=True"
        )


def test_aither_agent_stream_react_prefix_cache_stable_immutable_system_and_sorted_tools() -> None:
    from adk.agent import AitherAgent
    from adk.llm.base import StreamChunk

    stream_calls: List[Dict[str, Any]] = []
    turn_idx = {"n": 0}

    async def _fake_stream(messages: Any, *args: Any, tools: Any = None, **kwargs: Any):
        turn_idx["n"] += 1
        stream_calls.append(
            {
                "messages": [(m.role, m.content) for m in messages],
                "tool_names": [t["function"]["name"] for t in (tools or [])],
            }
        )
        yield StreamChunk(content=f"FINAL: ok-{turn_idx['n']}", done=True, model="aither-fusion-sovereign")

    llm = AsyncMock()
    llm.chat_stream = _fake_stream
    llm.chat = AsyncMock(return_value=MagicMock(content="ok", tool_calls=[], finish_reason="stop"))
    llm.provider_name = "test"

    agent = AitherAgent(
        name="cache-stream",
        llm=llm,
        builtin_tools=False,
        system_prompt="STATIC_STREAM_IDENTITY",
        fusion_preset="sovereign",
        prefix_cache_stable=True,
    )

    @agent.tool
    def zeta_stream(q: str) -> str:
        """Zeta stream."""
        return q

    @agent.tool
    def alpha_stream(q: str) -> str:
        """Alpha stream."""
        return q

    sid = f"prefix-stream-{uuid.uuid4().hex}"
    asyncio.run(
        agent.stream_react(
            "Turn one prompt",
            session_id=sid,
            system_additions=["[USER'S SHELL]\ncwd=/tmp/a\ntime=10:00:01"],
            on_event=lambda _e: None,
        )
    )
    asyncio.run(
        agent.stream_react(
            "Turn two prompt",
            session_id=sid,
            system_additions=["[USER'S SHELL]\ncwd=/tmp/b\ntime=10:05:42"],
            on_event=lambda _e: None,
        )
    )

    assert len(stream_calls) == 2
    s1_msgs, s2_msgs = stream_calls[0]["messages"], stream_calls[1]["messages"]
    assert s1_msgs[0][0] == "system" and s2_msgs[0][0] == "system"
    assert s1_msgs[0][1] == s2_msgs[0][1], "stream_react messages[0] must remain byte-identical across turns"
    assert "cwd=/tmp/b" not in s2_msgs[0][1]
    assert "cwd=/tmp/b" in s2_msgs[-1][1]
    if stream_calls[0]["tool_names"] or stream_calls[1]["tool_names"]:
        assert stream_calls[0]["tool_names"] == sorted(stream_calls[0]["tool_names"])
        assert stream_calls[0]["tool_names"] == stream_calls[1]["tool_names"]


def test_aither_agent_solve_with_fusion_helper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adk.agent import AitherAgent
    from adk.fusion import FusionCenter, FusionResult

    seen: Dict[str, Any] = {}

    async def _fake_run(self: FusionCenter, task: str, target: Any = None) -> FusionResult:
        seen["preset"] = self.cfg.preset
        seen["allow_cloud"] = self.cfg.effective_allow_cloud_egress()
        seen["task"] = task
        seen["work_dir"] = getattr(target, "work_dir", None)
        return FusionResult(
            spec="REQ-1",
            final_reply="done",
            ignis_passed=True,
            rounds=1,
            tool_calls=0,
            writes=0,
            wall_seconds=0.1,
        )

    monkeypatch.setattr(FusionCenter, "run", _fake_run)
    llm = AsyncMock()
    llm.provider_name = "test"
    agent = AitherAgent(name="fusion-helper", llm=llm, builtin_tools=False, fusion_preset="sovereign")
    res = asyncio.run(agent.solve_with_fusion("Fix module", work_dir=tmp_path))
    assert res.ignis_passed is True
    assert seen["preset"] == "sovereign"
    assert seen["allow_cloud"] is False
    assert seen["task"] == "Fix module"
    assert Path(seen["work_dir"]).resolve() == tmp_path.resolve()


# ---------------------------------------------------------------------------
# 3. `local_bridge` & `AitherMicroScheduler` virtual `aither-fusion*` routing
# ---------------------------------------------------------------------------


def _build_bridge_upstreams() -> list:
    from adk.harnesses.local_bridge import UpstreamSpec

    return [
        UpstreamSpec(
            name="aitherzeal-35b-5090",
            base_url="http://127.0.0.1:8126",
            default_model="aitherzeal-35b",
            aliases=("aitherzeal-35b", "aither-fusion", "aither-fusion-balanced", "aither-fusion-sovereign"),
            context_window=131072,
            priority=1,
        ),
        UpstreamSpec(
            name="aitherzeal-35b-dgx",
            base_url="http://100.64.0.1:8124",
            default_model="aitherzeal-35b-dgx",
            aliases=("aitherzeal-35b-dgx",),
            context_window=1048576,
            priority=2,
        ),
        UpstreamSpec(
            name="aitherbits4b",
            base_url="http://127.0.0.1:8267",
            default_model="aitherbits-4b-v2",
            aliases=("aitherbits-4b-v2", "bonsai-4b", "aither-fusion-fast"),
            context_window=32768,
            priority=5,
        ),
        UpstreamSpec(
            name="deepseek-api",
            base_url="https://api.deepseek.com",
            default_model="deepseek-reasoner",
            aliases=("deepseek-reasoner", "aither-fusion-max", "cloud"),
            context_window=131072,
            priority=50,
            is_cloud=True,
        ),
    ]


def test_local_bridge_virtual_aither_fusion_routing_and_no_4b_downgrade() -> None:
    from adk.harnesses.local_bridge import BridgeRuntime, create_server, resolve_candidates

    upstreams = _build_bridge_upstreams()
    health = {u.name: True for u in upstreams}

    # aither-fusion-sovereign MUST be strictly local-only even if mode="cloud-first"
    sov_cands = resolve_candidates("aither-fusion-sovereign", upstreams, health, mode="cloud-first")
    assert sov_cands
    assert all(not spec.is_cloud for spec, _, _ in sov_cands)
    assert sov_cands[0][0].name == "aitherzeal-35b-5090"

    # Never auto-downgrade aither-fusion or aither-fusion-sovereign to bonsai-4b ahead of large local lanes
    bal_cands = resolve_candidates("aither-fusion-balanced", upstreams, health, mode="fusion")
    assert bal_cands[0][0].name == "aitherzeal-35b-5090"
    assert [s.name for s, _, _ in bal_cands[:2]] == ["aitherzeal-35b-5090", "aitherzeal-35b-dgx"]

    # aither-fusion-max enables cloud escalation
    max_cands = resolve_candidates("aither-fusion-max", upstreams, health, mode="fusion")
    assert any(spec.is_cloud for spec, _, _ in max_cands)

    # aither-fusion-fast is opt-in only for 4B
    fast_cands = resolve_candidates("aither-fusion-fast", upstreams, health, mode="fusion")
    assert fast_cands[0][0].name == "aitherbits4b"

    # Live HTTP /v1/models on BridgeRuntime must expose virtual aither-fusion* IDs
    rt = BridgeRuntime(upstreams=upstreams, fusion_mode="fusion")
    rt._health_cache = dict(health)
    srv = create_server("127.0.0.1", 0, runtime=rt)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=5) as resp:
            assert resp.status == 200
            doc = json.loads(resp.read().decode("utf-8"))
        ids = {m["id"] for m in doc.get("data", []) if isinstance(m, dict)}
        for virtual_id in ("aither-fusion", "aither-fusion-sovereign", "aither-fusion-balanced", "aither-fusion-max"):
            assert virtual_id in ids
    finally:
        srv.shutdown()
        srv.server_close()


def test_microscheduler_virtual_aither_fusion_models_and_sovereign_enforcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ms = pytest.importorskip("services.orchestration.AitherMicroScheduler")
    from fastapi.testclient import TestClient

    for virtual_id in ("aither-fusion", "aither-fusion-sovereign", "aither-fusion-balanced", "aither-fusion-max"):
        assert virtual_id in ms._VIRTUAL_FUSION_MODEL_IDS

    sov_info = ms._resolve_virtual_fusion_request("aither-fusion-sovereign", {})
    assert sov_info["local_only"] is True
    assert sov_info["no_4b_downgrade"] is True

    client = TestClient(ms.app)
    resp = client.get("/v1/models")
    assert resp.status_code == 200
    listed_ids = {m.get("id") for m in resp.json().get("data", []) if isinstance(m, dict)}
    for virtual_id in ("aither-fusion", "aither-fusion-sovereign", "aither-fusion-balanced", "aither-fusion-max"):
        assert virtual_id in listed_ids

    captured: Dict[str, Any] = {}

    async def _fake_dispatch(request: Any, internal_req: Any, caller_source: str) -> Dict[str, Any]:
        captured["model"] = internal_req.model
        captured["metadata"] = dict(internal_req.metadata or {})
        return {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "model": internal_req.model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        }

    monkeypatch.setenv("AITHER_TESTING", "1")
    monkeypatch.setattr(ms, "_dispatch_openai_chat", _fake_dispatch)

    ident = ms._LLMCallerIdentity(
        caller=ms.CallerContext(caller_type=ms.CallerType.PLATFORM),
        internal_key_ok=True,
        user_verified=False,
        service="acceptance-test",
        client="127.0.0.1",
    )
    req = ms._OpenAIChatRequest(
        model="aither-fusion-sovereign",
        messages=[{"role": "user", "content": "ping"}],
        max_tokens=16,
    )
    out = asyncio.run(ms.openai_chat_completions(req, ident=ident, http_request=None))
    assert out["choices"][0]["message"]["content"] == "ok"
    assert "bonsai-4b" not in str(captured["model"]).lower()
    meta = captured["metadata"]
    assert meta.get("local_only") is True
    assert meta.get("allow_cloud") is False
    assert meta.get("no_4b_downgrade") is True
    assert meta.get("_fusion_preset") == "sovereign"


# ---------------------------------------------------------------------------
# 4. `awflow` `--list`, `--inspect`, `--resume` CLI behavior
# ---------------------------------------------------------------------------


def test_awflow_cli_list_inspect_and_resume_replays_journal(tmp_path: Path) -> None:
    pytest.importorskip("awflow", reason="awflow lives in the monorepo")
    # 1. --help and --self-test
    help_proc = subprocess.run(
        [sys.executable, "-m", "awflow", "--help"],
        env=_subprocess_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert help_proc.returncode == 0
    for flag in ("--list", "--inspect", "--resume"):
        assert flag in help_proc.stdout

    # 2. Seed a journaled run in tmp_path with one completed AGENT_CALL
    from awflow.journal import Journal, compute_agent_call_hash

    run_id = "run-acc-001"
    journal_root = tmp_path / "workflows"
    j = Journal(run_id, root=journal_root)

    async def _seed() -> None:
        await j.write_record({"type": "WORKFLOW_START", "run_id": run_id, "version": 1, "budget_tokens": 50000, "sequence": 0})
        await j.write_record({"type": "PHASE", "run_id": run_id, "title": "StepOne", "sequence": 1})
        chash = compute_agent_call_hash("step one prompt")
        await j.write_record(
            {
                "type": "AGENT_CALL",
                "run_id": run_id,
                "sequence": 1,
                "call_hash": chash,
                "prompt": "step one prompt",
                "response": "CACHED_STEP_ONE_OUTPUT",
                "tokens_spent": 120,
            }
        )

    asyncio.run(_seed())

    env = _subprocess_env()
    env["AITHER_AWFLOW_MIRROR"] = "0"

    # 3. --list shows the seeded run
    list_proc = subprocess.run(
        [sys.executable, "-m", "awflow", "--list", "--journal-dir", str(journal_root)],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert list_proc.returncode == 0, list_proc.stderr
    assert run_id in list_proc.stdout

    # 4. --inspect <run_id> prints call count, last phase, and run_id
    insp_proc = subprocess.run(
        [sys.executable, "-m", "awflow", "--inspect", run_id, "--journal-dir", str(journal_root)],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert insp_proc.returncode == 0, insp_proc.stderr
    assert run_id in insp_proc.stdout
    assert "StepOne" in insp_proc.stdout
    assert "1" in insp_proc.stdout

    # 5. --resume <run_id> --script <script> replays step 1 without calling live LLM
    marker_file = tmp_path / "replayed.txt"
    script_file = tmp_path / "sample_wf.py"
    script_file.write_text(
        f"""from pathlib import Path
import awflow

async def main():
    await awflow.phase("StepOne")
    out = await awflow.agent("step one prompt")
    Path({str(marker_file)!r}).write_text(str(out), encoding="utf-8")
    return out
""",
        encoding="utf-8",
    )

    res_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "awflow",
            "--resume",
            run_id,
            "--script",
            str(script_file),
            "--journal-dir",
            str(journal_root),
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res_proc.returncode == 0, res_proc.stderr + res_proc.stdout
    assert marker_file.read_text(encoding="utf-8") == "CACHED_STEP_ONE_OUTPUT"
