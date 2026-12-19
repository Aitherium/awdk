"""Tests for World Models v2 runtime integration in ``adk.wm_runtime`` and ``adk.agent_loop``."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

AWDK_ROOT = Path(__file__).resolve().parents[1]


def _load_modules() -> Tuple[Any, Any]:
    """Import ``adk.wm_runtime`` and ``adk.agent_loop`` in both full and minimal venvs.

    In full ``awdk`` installs ``from adk import ...`` works directly. In lean
    ML venvs (e.g. ``world-models-v2/.venv`` with ``awpredict`` + ``torch`` but
    without ``pyyaml`` / ``httpx``), load the target modules directly under a
    lightweight ``adk`` package shim so every test runs without skipping.
    """
    if str(AWDK_ROOT) not in sys.path:
        sys.path.insert(0, str(AWDK_ROOT))
    try:
        from adk import agent_loop, wm_runtime

        return wm_runtime, agent_loop
    except ImportError:
        adk_pkg = sys.modules.get("adk")
        if adk_pkg is None:
            adk_pkg = types.ModuleType("adk")
            adk_pkg.__path__ = [str(AWDK_ROOT / "adk")]  # type: ignore[attr-defined]
            sys.modules["adk"] = adk_pkg

        def _load_submodule(mod_name: str, rel_path: str) -> Any:
            if mod_name in sys.modules:
                return sys.modules[mod_name]
            spec = importlib.util.spec_from_file_location(mod_name, AWDK_ROOT / rel_path)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)
            return mod

        _load_submodule("adk.aither_events_generated", "adk/aither_events_generated.py")
        wm_runtime = _load_submodule("adk.wm_runtime", "adk/wm_runtime.py")
        agent_loop = _load_submodule("adk.agent_loop", "adk/agent_loop.py")
        return wm_runtime, agent_loop


wm_runtime, agent_loop = _load_modules()
AgentLoop = agent_loop.AgentLoop
MacroSubgoal = wm_runtime.MacroSubgoal
WorldModelRuntimeConfig = wm_runtime.WorldModelRuntimeConfig
WorldModelRuntimeHook = wm_runtime.WorldModelRuntimeHook
WorldModelVerdict = wm_runtime.WorldModelVerdict


class _MockAWWMServer:
    """Ephemeral HTTP server speaking the exact ``awzeal-d`` AWWM v2 JSON contract."""

    def __init__(
        self,
        *,
        latent_dim: int = 32,
        action_dim: int = 8,
        cvar_return: float = 1.25,
        sigma: float = 0.12,
        delay_s: float = 0.0,
    ) -> None:
        self.latent_dim = latent_dim
        self.action_dim = action_dim
        self.cvar_return = cvar_return
        self.sigma = sigma
        self.delay_s = delay_s
        self.rollout_requests: List[Dict[str, Any]] = []
        self.journal_requests: List[Tuple[Dict[str, Any], str]] = []
        self.status_requests: int = 0
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def start(self) -> "_MockAWWMServer":
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/v1/worldmodel/status":
                    parent.status_requests += 1
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "worldmodel": {
                                "loaded": True,
                                "latent_dim": parent.latent_dim,
                                "action_dim": parent.action_dim,
                                "max_batch": 1024,
                                "max_horizon": 20,
                                "arch": "jepa",
                                "plan_tier": "mock",
                            },
                        },
                    )
                    return
                self._send_json(404, {"error": f"unknown route {self.path}"})

            def do_POST(self) -> None:  # noqa: N802
                if parent.delay_s > 0.0:
                    time.sleep(parent.delay_s)
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                body = json.loads(raw)

                if self.path == "/v1/worldmodel/rollout":
                    parent.rollout_requests.append(body)
                    batch = int(body.get("batch", 8))
                    horizon = int(body.get("horizon", 4))
                    num_modes = int(body.get("num_modes", 1))
                    macro_stride = int(body.get("macro_stride", 1))
                    risk_mode = str(body.get("risk_mode", "mean"))
                    cvar_alpha = float(body.get("cvar_alpha", 0.25))

                    # Enforce awzeal-d v2 validation rules
                    if risk_mode not in ("mean", "cvar", "minimax"):
                        self._send_json(400, {"error": "invalid risk_mode"})
                        return
                    if num_modes <= 0 or batch % num_modes != 0:
                        self._send_json(400, {"error": "num_modes must divide batch"})
                        return
                    z_init = body.get("z_init")
                    if z_init is not None:
                        flat_z = sum(len(row) for row in z_init)
                        if flat_z != batch * parent.latent_dim:
                            self._send_json(
                                400,
                                {
                                    "error": (
                                        f"z_init: got {flat_z} floats, "
                                        f"expected {batch * parent.latent_dim}"
                                    )
                                },
                            )
                            return
                    actions = body.get("actions")
                    if actions is not None:
                        flat_a = sum(len(step) for row in actions for step in row)
                        if flat_a != batch * horizon * parent.action_dim:
                            self._send_json(
                                400,
                                {
                                    "error": (
                                        f"actions: got {flat_a} floats, "
                                        f"expected {batch * horizon * parent.action_dim}"
                                    )
                                },
                            )
                            return

                    z_final = [
                        [round(0.1 * (b + 1) + 0.01 * d, 4) for d in range(parent.latent_dim)]
                        for b in range(batch)
                    ]
                    rewards = [[parent.cvar_return / horizon] * horizon for _ in range(batch)]
                    sigmas = [[parent.sigma] * horizon for _ in range(batch)]
                    dones = [[0.05] * horizon for _ in range(batch)]
                    cum = [parent.cvar_return] * batch
                    n_cand = batch // num_modes
                    resp: Dict[str, Any] = {
                        "z_final": z_final,
                        "rewards": rewards,
                        "uncertainty_sigma": sigmas,
                        "done_prob": dones,
                        "cumulative_reward": cum,
                        "best_future_idx": 0,
                        "risk_adjusted_return": [parent.cvar_return] * n_cand,
                        "risk_best_candidate_idx": 0,
                        "latency_ms": 0.42,
                        "plan_tier": "mock",
                        "awzeal": {
                            "runtime": "rust-awzeal-d",
                            "batch_size": batch,
                            "horizon": horizon,
                            "effective_horizon": horizon * macro_stride,
                            "macro_stride": macro_stride,
                            "num_modes": num_modes,
                            "risk_mode": risk_mode,
                            "cvar_alpha": cvar_alpha,
                            "latent_dim": parent.latent_dim,
                            "action_dim": parent.action_dim,
                        },
                    }
                    if body.get("return_trajectory"):
                        resp["z_trajectory"] = [
                            [
                                [
                                    round(0.05 * (t + 1) + 0.01 * d, 4)
                                    for d in range(parent.latent_dim)
                                ]
                                for t in range(horizon)
                            ]
                            for _ in range(batch)
                        ]
                    self._send_json(200, resp)
                    return

                if self.path == "/domain/observe":
                    token = self.headers.get("X-WM-Token", "")
                    parent.journal_requests.append((body, token))
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "transitions_buffered": len(parent.journal_requests),
                        },
                    )
                    return

                self._send_json(404, {"error": f"unknown route {self.path}"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self) -> "_MockAWWMServer":
        return self.start()

    def __exit__(self, *args: Any) -> None:
        self.stop()


def test_lazy_imports_keep_torch_and_awpredict_out_of_sys_modules() -> None:
    """Importing wm_runtime must not eagerly pull torch, numpy, or awpredict."""
    target = str(AWDK_ROOT / "adk" / "wm_runtime.py")
    script = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('wm_runtime', {target!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['wm_runtime'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "assert 'torch' not in sys.modules, 'torch imported eagerly!'\n"
        "assert 'numpy' not in sys.modules, 'numpy imported eagerly!'\n"
        "assert 'awpredict' not in sys.modules, 'awpredict imported eagerly!'\n"
        "print('CLEAN')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert "CLEAN" in proc.stdout


def test_readonly_tools_bypass_imagination_gate_without_http(tmp_path: Path) -> None:
    with _MockAWWMServer(cvar_return=-5.0, sigma=0.95) as srv:
        cfg = WorldModelRuntimeConfig(
            enabled=True,
            mode="gate",
            fast_url=srv.url,
            fast_fallback_url=srv.url,
            spool_path=tmp_path / "spool.jsonl",
        )
        hook = WorldModelRuntimeHook(cfg)
        try:
            for tool in ("read_file", "list_dir", "grep_search", "wm_status", "get_health"):
                verdict = hook.before_tool_call(tool, {"path": "/etc/hosts"})
                assert verdict.allow is True
                assert verdict.plane == "skipped_readonly"
                assert verdict.warning is None
            assert len(srv.rollout_requests) == 0
        finally:
            hook.close()


def test_before_tool_call_cvar_safe_vs_risky_observe_and_gate(tmp_path: Path) -> None:
    # 1. Safe rollout
    with _MockAWWMServer(cvar_return=1.5, sigma=0.1) as safe_srv:
        cfg = WorldModelRuntimeConfig(
            enabled=True,
            mode="gate",
            fast_url=safe_srv.url,
            fast_fallback_url=safe_srv.url,
            spool_path=tmp_path / "safe.jsonl",
        )
        hook = WorldModelRuntimeHook(cfg)
        try:
            verdict = hook.before_tool_call(
                "write_file",
                {"path": "/tmp/demo.py"},
                state={"turn": 1},
            )
            assert isinstance(verdict, WorldModelVerdict)
            assert verdict.allow is True
            assert verdict.plane == "fast"
            assert verdict.risk_triggered is False
            assert verdict.warning is None
            assert verdict.recommended_probe is None
            assert verdict.cvar_score == pytest.approx(1.5)
            assert verdict.ood_surprise == pytest.approx(0.1)
            assert verdict.latency_ms >= 0.0

            assert len(safe_srv.rollout_requests) == 1
            req = safe_srv.rollout_requests[0]
            assert req["risk_mode"] == "cvar"
            assert req["cvar_alpha"] == pytest.approx(0.25)
            assert req["num_modes"] == 4
            assert req["batch"] == 4
        finally:
            hook.close()

    # 2. Negative CVaR tail: observe allows with warning+probe, gate blocks with warning+probe
    with _MockAWWMServer(cvar_return=-2.25, sigma=0.2) as risky_srv:
        obs_hook = WorldModelRuntimeHook(
            WorldModelRuntimeConfig(
                enabled=True,
                mode="observe",
                fast_url=risky_srv.url,
                fast_fallback_url=risky_srv.url,
                spool_path=tmp_path / "obs.jsonl",
            )
        )
        gate_hook = WorldModelRuntimeHook(
            WorldModelRuntimeConfig(
                enabled=True,
                mode="gate",
                fast_url=risky_srv.url,
                fast_fallback_url=risky_srv.url,
                spool_path=tmp_path / "gate.jsonl",
            )
        )
        try:
            v_obs = obs_hook.before_tool_call("run_command", {"command": "rm -rf build/"})
            assert v_obs.allow is True
            assert v_obs.risk_triggered is True
            assert v_obs.warning is not None and "CVaR(0.25)" in v_obs.warning
            assert v_obs.recommended_probe is not None and "read-only" in v_obs.recommended_probe
            hint = v_obs.to_context_injection()
            assert hint is not None
            assert "world_model_warning" in hint
            assert hint["recommended_probe"] == v_obs.recommended_probe

            v_gate = gate_hook.before_tool_call("run_command", {"command": "rm -rf build/"})
            assert v_gate.allow is False
            assert v_gate.risk_triggered is True
            assert v_gate.warning is not None
            assert v_gate.recommended_probe is not None
        finally:
            obs_hook.close()
            gate_hook.close()

    # 3. High OOD surprise triggers even with positive CVaR
    with _MockAWWMServer(cvar_return=0.5, sigma=0.92) as ood_srv:
        hook = WorldModelRuntimeHook(
            WorldModelRuntimeConfig(
                enabled=True,
                mode="gate",
                fast_url=ood_srv.url,
                fast_fallback_url=ood_srv.url,
                ood_surprise_threshold=0.75,
                spool_path=tmp_path / "ood.jsonl",
            )
        )
        try:
            v_ood = hook.before_tool_call("deploy_service", {"service": "iris"})
            assert v_ood.allow is False
            assert v_ood.risk_triggered is True
            assert v_ood.ood_surprise == pytest.approx(0.92)
            assert v_ood.warning is not None and "ood_surprise" in v_ood.warning
            assert v_ood.recommended_probe is not None and "/health" in v_ood.recommended_probe
        finally:
            hook.close()


def test_strict_timeout_and_unreachable_fast_plane_never_block(tmp_path: Path) -> None:
    with _MockAWWMServer(delay_s=0.4) as slow_srv:
        cfg = WorldModelRuntimeConfig(
            enabled=True,
            mode="gate",
            fast_url=slow_srv.url,
            fast_fallback_url=slow_srv.url,
            fast_timeout_s=0.06,
            offline_fallback=False,
            spool_path=tmp_path / "timeout.jsonl",
        )
        hook = WorldModelRuntimeHook(cfg)
        try:
            t0 = time.perf_counter()
            verdict = hook.before_tool_call("edit_file", {"path": "a.py"})
            elapsed = time.perf_counter() - t0
            assert elapsed < 0.35
            assert verdict.allow is True
            assert verdict.plane == "unavailable"
        finally:
            hook.close()


def test_server_dim_auto_adaptation_on_400(tmp_path: Path) -> None:
    """Hook adapts to non-default (latent_dim=16, action_dim=4) via /v1/worldmodel/status."""
    with _MockAWWMServer(latent_dim=16, action_dim=4, cvar_return=0.8, sigma=0.1) as srv:
        cfg = WorldModelRuntimeConfig(
            enabled=True,
            mode="observe",
            fast_url=srv.url,
            fast_fallback_url=srv.url,
            latent_dim=32,
            action_dim=8,
            spool_path=tmp_path / "adapt.jsonl",
        )
        hook = WorldModelRuntimeHook(cfg)
        try:
            verdict = hook.before_tool_call("write_file", {"path": "x.py"})
            assert verdict.plane == "fast"
            assert verdict.cvar_score == pytest.approx(0.8)
            assert srv.status_requests == 1
            assert len(srv.rollout_requests) == 2
        finally:
            hook.close()


def test_offline_awpredict_fallback_cvar_and_hjepa(tmp_path: Path) -> None:
    """Exercises real offline awpredict>=0.3.0 fallback when installed, or clean degrade."""
    cfg = WorldModelRuntimeConfig(
        enabled=True,
        mode="observe",
        fast_url="http://127.0.0.1:1",  # guaranteed unreachable
        fast_fallback_url="http://127.0.0.1:1",
        fast_timeout_s=0.05,
        offline_fallback=True,
        spool_path=tmp_path / "offline.jsonl",
    )
    hook = WorldModelRuntimeHook(cfg)
    has_awpredict = (
        importlib.util.find_spec("awpredict") is not None
        and importlib.util.find_spec("torch") is not None
    )
    try:
        verdict = hook.before_tool_call(
            "edit_file",
            {"path": "service.py"},
            state={"step": 3, "errors": 0},
        )
        subgoals = hook.plan_macro_subgoals(
            "refactor world model pipeline",
            state={"step": 3},
            estimated_steps=24,
        )
        if has_awpredict:
            assert verdict.plane == "offline_awpredict"
            assert isinstance(verdict.cvar_score, float)
            assert 0.0 <= verdict.ood_surprise <= 1.0
            assert len(subgoals) == 3
            assert all(isinstance(sg, MacroSubgoal) for sg in subgoals)
            assert all(sg.plane == "offline_awpredict_hjepa" for sg in subgoals)
            assert subgoals[0].step_start == 0 and subgoals[0].step_end == 8
            assert subgoals[1].step_start == 8 and subgoals[1].step_end == 16
            assert subgoals[2].step_start == 16 and subgoals[2].step_end == 24
        else:
            assert verdict.allow is True
            assert verdict.plane == "unavailable"
            assert subgoals == []
    finally:
        hook.close()


def test_after_tool_call_async_spool_and_journal_non_blocking(tmp_path: Path) -> None:
    spool = tmp_path / "transitions.jsonl"
    cfg = WorldModelRuntimeConfig(
        enabled=True,
        mode="observe",
        journal_url="",
        spool_path=spool,
        buffer_maxlen=64,
    )
    hook = WorldModelRuntimeHook(cfg, session_id="sess-spool")
    try:
        t0 = time.perf_counter()
        for i in range(20):
            rec = hook.after_tool_call(
                state_before={"step": i},
                tool_name="edit_file",
                args={"path": f"f{i}.py", "secret_token": "SUPER_SECRET_VALUE_999"},
                state_after={"step": i + 1},
                ok=(i % 5 != 0),
                reward=1.0 if i % 5 != 0 else -0.5,
                elapsed_ms=12.5,
            )
            assert rec is not None
        enqueue_ms = (time.perf_counter() - t0) * 1000.0
        assert enqueue_ms < 100.0
        assert hook.flush(timeout_s=2.0) is True
        assert hook.tap_stats["spooled"] == 20
    finally:
        hook.close()

    raw_text = spool.read_text(encoding="utf-8")
    assert "SUPER_SECRET_VALUE_999" not in raw_text
    rows = [json.loads(line) for line in raw_text.strip().splitlines()]
    assert len(rows) == 20
    required = {
        "state_before_hash",
        "tool_name",
        "args_fingerprint",
        "state_after_hash",
        "ok",
        "reward",
        "elapsed_ms",
    }
    for row in rows:
        assert required.issubset(row.keys())
        assert row["tool_name"] == "edit_file"
        assert len(row["state_before_hash"]) == 16
        assert len(row["args_fingerprint"]) == 16

    # Live HTTP domain journal path
    with _MockAWWMServer() as journal_srv:
        spool_j = tmp_path / "journal_fallback.jsonl"
        j_hook = WorldModelRuntimeHook(
            WorldModelRuntimeConfig(
                enabled=True,
                mode="observe",
                journal_url=journal_srv.url,
                journal_token="test-wm-token",
                spool_path=spool_j,
            ),
            session_id="sess-journal",
        )
        try:
            j_hook.after_tool_call(
                state_before={"a": 1},
                tool_name="bash",
                args={"cmd": "pytest"},
                state_after={"a": 2},
                ok=True,
                reward=1.0,
                elapsed_ms=4.2,
            )
            assert j_hook.flush(timeout_s=2.0) is True
            assert j_hook.tap_stats["journaled"] == 1
            assert j_hook.tap_stats["spooled"] == 0
            assert not spool_j.exists()
            assert len(journal_srv.journal_requests) == 1
            payload, token = journal_srv.journal_requests[0]
            assert token == "test-wm-token"
            assert payload["domain"] == "agent_loop"
            assert payload["metadata"]["tool_name"] == "bash"
        finally:
            j_hook.close()


def test_plan_macro_subgoals_via_fast_awwm_v2(tmp_path: Path) -> None:
    with _MockAWWMServer(cvar_return=2.0, sigma=0.15) as srv:
        hook = WorldModelRuntimeHook(
            WorldModelRuntimeConfig(
                enabled=True,
                mode="observe",
                fast_url=srv.url,
                fast_fallback_url=srv.url,
                macro_stride=8,
                long_horizon_step_threshold=10,
                spool_path=tmp_path / "macro.jsonl",
            )
        )
        try:
            # Short horizon should not query server
            assert hook.plan_macro_subgoals("quick fix", estimated_steps=5, turn_count=2) == []
            assert len(srv.rollout_requests) == 0

            # Long horizon (> 10 steps) queries AWWM v2 with macro_stride=8
            subgoals = hook.plan_macro_subgoals(
                "multi-stage migration",
                state={"phase": "init"},
                estimated_steps=24,
            )
            assert len(subgoals) == 3
            assert len(srv.rollout_requests) == 1
            req = srv.rollout_requests[0]
            assert req["macro_stride"] == 8
            assert req["return_trajectory"] is True
            assert req["risk_mode"] == "cvar"
            assert [(sg.step_start, sg.step_end) for sg in subgoals] == [
                (0, 8),
                (8, 16),
                (16, 24),
            ]
            assert all(sg.plane == "fast" and sg.macro_stride == 8 for sg in subgoals)

            # Turn count crossing threshold also triggers decomposition
            turn_subgoals = hook.plan_macro_subgoals(
                "ongoing refactor",
                state={"phase": "mid"},
                turn_count=12,
            )
            assert len(turn_subgoals) >= 2
        finally:
            hook.close()


def test_agent_loop_wiring_disabled_observe_and_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Proves zero regression when disabled and real gating/warnings/macro hooks when enabled."""
    # 1. Disabled via env var: zero WM keys on agent_tick, zero network calls
    monkeypatch.setenv("AITHER_AGENT_WM_ENABLED", "0")
    disabled_loop = AgentLoop("zero-reg")
    assert disabled_loop._wm_hook.enabled is False
    emitted: List[Tuple[str, Dict[str, Any]]] = []

    async def _fake_emit(event_type: str, pillar: Any = None, payload: Any = None) -> bool:
        emitted.append((event_type, dict(payload or {})))
        return True

    async def _fake_well() -> Dict[str, Any]:
        return {"estimated_steps": 30, "goal": "big job"}

    async def _fake_events(since: int = 0, limit: int = 10) -> List[Any]:
        return []

    disabled_loop._emit_event = _fake_emit  # type: ignore[method-assign]
    disabled_loop._draw_well = _fake_well  # type: ignore[method-assign]
    disabled_loop._fetch_room_events = _fake_events  # type: ignore[method-assign]

    asyncio.run(disabled_loop._loop_iteration())
    assert len(emitted) == 1
    assert emitted[0][0] == "agent_tick"
    assert set(emitted[0][1].keys()) == {"agent_name", "session_id", "well_ready", "tier"}

    executed: List[str] = []
    res_dis = asyncio.run(
        disabled_loop.execute_tool_call(
            "write_file",
            {"path": "a.py"},
            executor=lambda name, a: (executed.append(name), "written")[1],
        )
    )
    assert res_dis["ok"] is True and res_dis["gated"] is False
    assert res_dis["verdict"]["plane"] == "disabled"
    assert executed == ["write_file"]
    disabled_loop._wm_hook.close()

    # 2. Gate mode + risky AWWM v2 server: blocks mutating tool, allows read-only,
    #    injects world_model_warnings and macro_subgoals into _loop_iteration tick
    monkeypatch.delenv("AITHER_AGENT_WM_ENABLED", raising=False)
    with _MockAWWMServer(cvar_return=-3.0, sigma=0.85) as srv:
        spool = tmp_path / "loop_spool.jsonl"
        loop = AgentLoop(
            "gated-agent",
            wm_config=WorldModelRuntimeConfig(
                enabled=True,
                mode="gate",
                fast_url=srv.url,
                fast_fallback_url=srv.url,
                spool_path=spool,
                macro_stride=8,
            ),
        )
        gated_events: List[Tuple[str, Dict[str, Any]]] = []

        async def _emit2(event_type: str, pillar: Any = None, payload: Any = None) -> bool:
            gated_events.append((event_type, dict(payload or {})))
            return True

        loop._emit_event = _emit2  # type: ignore[method-assign]
        loop._draw_well = _fake_well  # type: ignore[method-assign]
        loop._fetch_room_events = _fake_events  # type: ignore[method-assign]

        try:
            mut_calls: List[str] = []
            res_blocked = asyncio.run(
                loop.execute_tool_call(
                    "delete_file",
                    {"path": "/important/db.sqlite"},
                    executor=lambda name, a: mut_calls.append(name),
                )
            )
            assert res_blocked["ok"] is False
            assert res_blocked["gated"] is True
            assert mut_calls == []
            assert res_blocked["world_model_warning"] is not None
            assert res_blocked["world_model_warning"]["recommended_probe"] is not None

            # Read-only probe executes cleanly and records transition asynchronously
            ro_calls: List[str] = []
            res_ro = asyncio.run(
                loop.execute_tool_call(
                    "read_file",
                    {"path": "/important/db.sqlite"},
                    executor=lambda name, a: (ro_calls.append(name), "ok")[1],
                )
            )
            assert res_ro["ok"] is True
            assert res_ro["gated"] is False
            assert ro_calls == ["read_file"]

            # Loop iteration surfaces both world_model_warnings and Level-1 macro_subgoals
            asyncio.run(loop._loop_iteration())
            assert len(gated_events) == 1
            tick = gated_events[0][1]
            assert "world_model_warnings" in tick
            assert len(tick["world_model_warnings"]) == 1
            assert "macro_subgoals" in tick
            assert len(tick["macro_subgoals"]) >= 2

            assert loop._wm_hook.flush(timeout_s=2.0) is True
            assert loop._wm_hook.tap_stats["spooled"] >= 2
        finally:
            loop._wm_hook.close()


def test_env_config_parsing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AITHER_AGENT_WM_ENABLED", "gate")
    monkeypatch.setenv("AITHER_WM_FAST_URL", "http://127.0.0.1:19126/")
    monkeypatch.setenv("AITHER_WM_TRANSITIONS_PATH", str(tmp_path / "env_spool.jsonl"))
    monkeypatch.setenv("AITHER_WM_CVAR_ALPHA", "0.2")
    monkeypatch.setenv("AITHER_WM_MACRO_STRIDE", "12")
    cfg = WorldModelRuntimeConfig.from_env()
    assert cfg.enabled is True
    assert cfg.mode == "gate"
    assert cfg.fast_url == "http://127.0.0.1:19126"
    assert cfg.cvar_alpha == pytest.approx(0.2)
    assert cfg.macro_stride == 12
    assert cfg.spool_path == tmp_path / "env_spool.jsonl"

    monkeypatch.setenv("AITHER_AGENT_WM_ENABLED", "false")
    monkeypatch.delenv("AITHER_AGENT_WM_MODE", raising=False)
    cfg_off = WorldModelRuntimeConfig.from_env()
    assert cfg_off.enabled is False
    assert cfg_off.mode == "off"

    monkeypatch.delenv("AITHER_AGENT_WM_ENABLED", raising=False)
    cfg_default = WorldModelRuntimeConfig.from_env()
    assert cfg_default.enabled is True
    assert cfg_default.mode == "observe"


def test_bounded_buffer_backpressure_and_loop_run_shutdown(tmp_path: Path) -> None:
    """Bounded queue never blocks or raises under burst, and run() flushes/closes tap."""
    spool = tmp_path / "burst.jsonl"
    loop = AgentLoop(
        "shutdown-agent",
        wm_config=WorldModelRuntimeConfig(
            enabled=True,
            mode="observe",
            fast_url="http://127.0.0.1:1",
            fast_fallback_url="http://127.0.0.1:1",
            fast_timeout_s=0.04,
            spool_path=spool,
            buffer_maxlen=4,
        ),
    )

    emitted: List[str] = []

    async def _fake_emit(event_type: str, pillar: Any = None, payload: Any = None) -> bool:
        emitted.append(event_type)
        if event_type == "agent_tick":
            loop.should_stop = True
        return True

    async def _fake_well() -> Dict[str, Any]:
        return {"ok": True}

    async def _fake_events(since: int = 0, limit: int = 10) -> List[Any]:
        return []

    loop._emit_event = _fake_emit  # type: ignore[method-assign]
    loop._draw_well = _fake_well  # type: ignore[method-assign]
    loop._fetch_room_events = _fake_events  # type: ignore[method-assign]

    # Enqueue a small burst before running loop lifecycle
    for idx in range(12):
        loop._wm_hook.after_tool_call(
            state_before={"i": idx},
            tool_name="edit_file",
            args={"idx": idx},
            state_after={"i": idx + 1},
            ok=True,
            elapsed_ms=1.0,
        )

    # Patch status path to tmp_path so test never touches ~/.aither/adk-up.json
    orig_home = agent_loop.AITHER_HOME
    orig_status = agent_loop.STATUS_PATH
    agent_loop.AITHER_HOME = tmp_path / ".aither"
    agent_loop.STATUS_PATH = agent_loop.AITHER_HOME / "adk-up.json"
    try:
        asyncio.run(loop.run(interval=0.01))
    finally:
        agent_loop.AITHER_HOME = orig_home
        agent_loop.STATUS_PATH = orig_status

    assert "session_start" in emitted
    assert "agent_tick" in emitted
    assert "session_end" in emitted
    stats = loop._wm_hook.tap_stats
    assert stats["spooled"] + stats["dropped"] >= 1
    assert spool.exists()

