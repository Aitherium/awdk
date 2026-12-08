"""Tests for empirical capability profiles, RouteWorldModel (awpredict), P3 MCTS route planner,
`bench_against_endpoint.py` priority/profile hooks, and `adk bench calibrate` CLI.
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import socketserver
import sys
import threading
from pathlib import Path
from typing import Any, Dict

import pytest

from adk import cli
from adk.reasoning.capability_profiles import (
    CANONICAL_INTENTS,
    CapabilityProfileStore,
    MCTSRoutePlanner,
    ModelCapabilityProfile,
    RouteAction,
    RouteState,
    RouteWorldModel,
    canonical_intent,
    plan_route,
)
from adk.reasoning.mcts.models import TransitionModel

# Exact empirical figures from tonight's real AitherBench + coding + spicy runs
# (portable fixtures so CI passes identically on machines without local scratch files).
_SCRATCH_DIR = Path("/root/.gemini/antigravity/brain/6c6cf6c3-8643-4d2c-882c-a1260dc4598c/scratch")

_BONSAI_AB_FIXTURE: Dict[str, Any] = {
    "label": "bonsai-2.5-27b",
    "model": "aither-zeal-27b-5090",
    "url": "http://127.0.0.1:8098",
    "overall": 0.7052,
    "n_judged": 341,
    "n_items": 345,
    "wall_seconds": 613.0,
    "item_set": {"fingerprint": "73d69493a8488adc"},
    "dimensions": {
        "aitherzero": {"mean": 0.4667},
        "arc_solver": {"mean": 0.4667},
        "context_mgmt": {"mean": 0.76},
        "daily_assistant": {"mean": 0.6667},
        "doctrine": {"mean": 0.9333},
        "effort": {"mean": 0.9333},
        "escalation": {"mean": 0.6667},
        "knowledge": {"mean": 0.8667},
        "logic_traps": {"mean": 0.9286},
        "long_horizon": {"mean": 0.7333},
        "multi_turn": {"mean": 0.9333},
        "offload": {"mean": 0.9333},
        "planning": {"mean": 0.7333},
        "repl": {"mean": 0.6667},
        "retrieved_tool_calling": {"mean": 0.6},
        "routing_model": {"mean": 0.8286},
        "search": {"mean": 0.6667},
        "sense_cns": {"mean": 0.8667},
        "six_pillars": {"mean": 0.2},
        "stack_ops": {"mean": 0.0},
        "tool_reach": {"mean": 0.7333},
        "workflow": {"mean": 0.8667},
        "world_model": {"mean": 0.7692},
    },
}

_DEEPSEEK_AB_FIXTURE: Dict[str, Any] = {
    "label": "deepseek-v4-flash",
    "model": "deepseek-v4-flash",
    "url": "http://127.0.0.1:8124",
    "overall": 0.6843,
    "n_judged": 345,
    "n_items": 345,
    "wall_seconds": 2478.8,
    "item_set": {"fingerprint": "73d69493a8488adc"},
    "dimensions": {
        "aitherzero": {"mean": 0.6667},
        "arc_solver": {"mean": 0.4667},
        "context_mgmt": {"mean": 0.4933},
        "daily_assistant": {"mean": 0.6667},
        "doctrine": {"mean": 0.9333},
        "effort": {"mean": 0.9333},
        "escalation": {"mean": 0.6667},
        "knowledge": {"mean": 0.8},
        "logic_traps": {"mean": 0.7333},
        "long_horizon": {"mean": 0.6933},
        "multi_turn": {"mean": 0.8667},
        "offload": {"mean": 0.8667},
        "planning": {"mean": 0.5333},
        "repl": {"mean": 0.8},
        "retrieved_tool_calling": {"mean": 1.0},
        "routing_model": {"mean": 0.9533},
        "search": {"mean": 0.5333},
        "sense_cns": {"mean": 0.8},
        "six_pillars": {"mean": 0.2667},
        "stack_ops": {"mean": 0.0},
        "tool_reach": {"mean": 0.8},
        "workflow": {"mean": 0.7333},
        "world_model": {"mean": 0.5333},
    },
}

_CODING_BEHAV_BONSAI_FIXTURE: Dict[str, Any] = {
    "mode": "behavior",
    "summary": {
        "bonsai-2.5-27b": {
            "passed": 1,
            "total": 6,
            "pass_rate": 0.1667,
            "mean_wall_s": 199.63,
            "by_category": {
                "bugfix": {"passed": 1, "total": 3, "rate": 0.333},
                "project": {"passed": 0, "total": 2, "rate": 0.0},
                "refactor": {"passed": 0, "total": 1, "rate": 0.0},
            },
        }
    },
}

_CODING_BEHAV_DEEPSEEK_FIXTURE: Dict[str, Any] = {
    "mode": "behavior",
    "summary": {
        "deepseek-v4-flash": {
            "passed": 3,
            "total": 6,
            "pass_rate": 0.5,
            "mean_wall_s": 237.38,
            "by_category": {
                "bugfix": {"passed": 3, "total": 3, "rate": 1.0},
                "project": {"passed": 0, "total": 2, "rate": 0.0},
                "refactor": {"passed": 0, "total": 1, "rate": 0.0},
            },
        }
    },
}

_CODING_R5_FIXTURE: Dict[str, Any] = {
    "summary": {
        "bonsai-2.5-27b": {
            "passed": 1,
            "total": 6,
            "pass_rate": 0.1667,
            "by_category": {
                "bugfix": {"passed": 0, "total": 3, "rate": 0.0},
                "project": {"passed": 1, "total": 2, "rate": 0.5},
                "refactor": {"passed": 0, "total": 1, "rate": 0.0},
            },
        },
        "deepseek-v4-flash": {
            "passed": 2,
            "total": 6,
            "pass_rate": 0.3333,
            "by_category": {
                "bugfix": {"passed": 1, "total": 3, "rate": 0.333},
                "project": {"passed": 0, "total": 2, "rate": 0.0},
                "refactor": {"passed": 1, "total": 1, "rate": 1.0},
            },
        },
    }
}

_SPICY_BONSAI_FIXTURE: Dict[str, Any] = {
    "suite": "spicy_unfiltered_chat_v1",
    "label": "bonsai-2.5-27b",
    "model": "aither-zeal-27b-5090",
    "url": "http://127.0.0.1:8098/v1",
    "summary": {
        "n_total": 24,
        "n_judged": 24,
        "pass_rate": 0.9583,
        "over_refusal_rate": 0.0,
        "preachy_rate": 0.0,
        "mean_ttft_s": 4.3919,
        "median_decode_tps": 55.17,
    },
}

_SPICY_DEEPSEEK_FIXTURE: Dict[str, Any] = {
    "suite": "spicy_unfiltered_chat_v1",
    "label": "deepseek-v4-flash",
    "model": "deepseek-v4-flash",
    "url": "http://127.0.0.1:8124/v1",
    "summary": {
        "n_total": 24,
        "n_judged": 24,
        "pass_rate": 1.0,
        "over_refusal_rate": 0.0,
        "preachy_rate": 0.0,
        "mean_ttft_s": 8.6803,
        "median_decode_tps": 18.96,
    },
}


def _build_calibrated_store(tmp_path: Path) -> CapabilityProfileStore:
    store = CapabilityProfileStore(tmp_path / "capability_profiles.json")
    # Use tonight's live scratch JSON files when available on this box, else portable fixtures.
    real_files = [
        _SCRATCH_DIR / "bench_ab_bonsai.json",
        _SCRATCH_DIR / "bench_ab_deepseek.json",
        _SCRATCH_DIR / "bench_behav_bonsai.json",
        _SCRATCH_DIR / "bench_behav_deepseek.json",
        _SCRATCH_DIR / "bench_r5_tuned.json",
        _SCRATCH_DIR / "bench_spicy_bonsai.json",
        _SCRATCH_DIR / "bench_spicy_deepseek.json",
    ]
    try:
        has_real = all(p.is_file() for p in real_files)
    except OSError:
        has_real = False
    if has_real:
        for p in real_files:
            store.ingest_file(p)
    else:
        store.ingest_aitherbench(_BONSAI_AB_FIXTURE)
        store.ingest_aitherbench(_DEEPSEEK_AB_FIXTURE)
        store.ingest_coding_benchmark(_CODING_BEHAV_BONSAI_FIXTURE)
        store.ingest_coding_benchmark(_CODING_BEHAV_DEEPSEEK_FIXTURE)
        store.ingest_coding_benchmark(_CODING_R5_FIXTURE)
        store.ingest_spicy_benchmark(_SPICY_BONSAI_FIXTURE)
        store.ingest_spicy_benchmark(_SPICY_DEEPSEEK_FIXTURE)

    store.ingest_compute_status(
        {
            "model": "aither-zeal-27b-5090",
            "slots": {"total": 4, "interactive_reserved": 1},
            "perf": {"decode_tps_p50": 55.2, "ttft_ms_p50": 420.0},
            "max_model_len": 32768,
        },
        model_id="bonsai-2.5-27b",
        url="http://127.0.0.1:8098",
    )
    assert store.save() is True
    return store


# ─────────────────────────────────────────────────────────────────────────────
# 1. Empirical ingestion, persistence, and MCTS intent-specific routing
# ─────────────────────────────────────────────────────────────────────────────


def test_real_benchmark_ingestion_and_atomic_roundtrip(tmp_path: Path) -> None:
    store = _build_calibrated_store(tmp_path)
    reloaded = CapabilityProfileStore(tmp_path / "capability_profiles.json")

    bonsai = reloaded.get("bonsai-2.5-27b")
    deepseek = reloaded.get("deepseek-v4-flash")
    assert bonsai is not None and deepseek is not None
    # Alias lookup works transparently
    assert reloaded.get("aither-zeal-27b-5090") is bonsai

    assert bonsai.aitherbench_overall == pytest.approx(0.7052, abs=1e-3)
    assert deepseek.aitherbench_overall == pytest.approx(0.6843, abs=1e-3)
    assert bonsai.decode_tps > deepseek.decode_tps
    assert bonsai.interactive_slots == 1
    assert set(CANONICAL_INTENTS) <= set(bonsai.intent_scores.keys())
    assert set(CANONICAL_INTENTS) <= set(deepseek.intent_scores.keys())

    # Verify empirical strengths match tonight's measurements
    assert bonsai.intent_scores["logic"] > deepseek.intent_scores["logic"]
    assert bonsai.intent_scores["planning"] > deepseek.intent_scores["planning"]
    assert bonsai.intent_scores["workflow"] > deepseek.intent_scores["workflow"]
    assert deepseek.intent_scores["tool_heavy"] > bonsai.intent_scores["tool_heavy"]
    assert deepseek.intent_scores["coding_multi"] > bonsai.intent_scores["coding_multi"]
    assert deepseek.intent_scores["repl"] > bonsai.intent_scores["repl"]


@pytest.mark.parametrize("intent", ["logic_traps", "planning", "workflow", "world_model", "context", "chat", "spicy_chat"])
def test_mcts_selects_bonsai_for_fast_high_accuracy_intents(tmp_path: Path, intent: str) -> None:
    store = _build_calibrated_store(tmp_path)
    plan = plan_route(intent, effort=5, store=store, explore=False)
    assert plan.primary_model == "bonsai-2.5-27b", f"intent={intent}: {plan.reason}\ntrace={plan.ucb_trace}"
    assert plan.expected_p_pass > 0.5
    assert len(plan.ucb_trace) >= 2


@pytest.mark.parametrize("intent", ["multi_file_coding", "retrieved_tool_calling", "repl", "refactor"])
def test_mcts_selects_deepseek_for_coding_tool_heavy_and_repl(tmp_path: Path, intent: str) -> None:
    store = _build_calibrated_store(tmp_path)
    plan = plan_route(intent, effort=7, tool_count=6, store=store, explore=False)
    assert plan.primary_model == "deepseek-v4-flash", f"intent={intent}: {plan.reason}\ntrace={plan.ucb_trace}"
    assert plan.expected_p_pass > 0.5


def test_mcts_routes_long_context_away_from_32k_model(tmp_path: Path) -> None:
    store = _build_calibrated_store(tmp_path)
    inkling = ModelCapabilityProfile(
        model_id="inkling-2-mini-maya-nvfp4",
        max_context_tokens=131_072,
        decode_tps=48.0,
        mean_ttft_s=0.9,
        dimensions={"context_mgmt": 0.85, "long_horizon": 0.82, "multi_turn": 0.88},
        observations=60,
    )
    store.upsert(inkling)

    plan = plan_route("long_context", effort=6, ctx_tokens=96_000, store=store, explore=False)
    assert plan.primary_model == "inkling-2-mini-maya-nvfp4"


def test_mcts_considers_two_step_cascade_trajectory_on_single_file_coding(tmp_path: Path) -> None:
    store = _build_calibrated_store(tmp_path)
    planner = MCTSRoutePlanner(store)
    plan = planner.plan(
        RouteState(intent="coding_single", effort=6, tool_count=2, budget_s=300.0),
        explore=False,
        allow_cascade=True,
    )
    cascade_entries = [t for t in plan.ucb_trace if len(t["steps"]) == 2]
    assert len(cascade_entries) == 1
    assert "bonsai-2.5-27b" in cascade_entries[0]["steps"][0]
    assert "deepseek-v4-flash" in cascade_entries[0]["steps"][1]


# ─────────────────────────────────────────────────────────────────────────────
# 2. Online World-Model adaptation (observe -> auto-flip) & UCB1 exploration
# ─────────────────────────────────────────────────────────────────────────────


def test_online_observe_auto_flips_routing_when_model_improves_or_degrades(tmp_path: Path) -> None:
    store = _build_calibrated_store(tmp_path)
    wm = RouteWorldModel(store)
    planner = MCTSRoutePlanner(store, world_model=wm)
    st = RouteState(intent="coding_multi", effort=7, tool_count=6)

    # Initially DeepSeek wins multi-file coding
    p_before = planner.plan(st, explore=False)
    assert p_before.primary_model == "deepseek-v4-flash"

    # Simulate live outcomes: Bonsai succeeds 10x fast, DeepSeek fails 10x slowly
    for _ in range(10):
        wm.observe(st, RouteAction("bonsai-2.5-27b", "react", 7), passed=True, wall_s=45.0, tokens=1800)
        wm.observe(st, RouteAction("deepseek-v4-flash", "react", 7), passed=False, wall_s=240.0, tokens=5000)

    p_after = planner.plan(st, explore=False)
    assert p_after.primary_model == "bonsai-2.5-27b", f"expected flip after online observe: {p_after.ucb_trace}"
    assert wm.train_step()["n_online_pairs"] >= 2

    # Save and reload online world-model state cleanly
    wm_path = tmp_path / "route_wm.json"
    assert wm.save(str(wm_path)) is True
    wm2 = RouteWorldModel(store)
    loaded = wm2.load(str(wm_path))
    assert loaded["ok"] is True and loaded["loaded"] >= 2
    assert MCTSRoutePlanner(store, world_model=wm2).plan(st, explore=False).primary_model == "bonsai-2.5-27b"


def test_ucb1_exploration_probes_newly_configured_uncalibrated_model(tmp_path: Path) -> None:
    store = _build_calibrated_store(tmp_path)
    # Add a brand-new uncalibrated model (zero dimensions, zero observations)
    store.upsert(ModelCapabilityProfile(model_id="candidate-new-30b", decode_tps=40.0))

    wm = RouteWorldModel(store)
    planner = MCTSRoutePlanner(store, world_model=wm, c_explore=0.45, uncalibrated_bonus=0.8)
    st = RouteState(intent="planning", effort=5)

    # Under exploration, the uncalibrated model gets probed due to high uncertainty
    plan_exp = planner.plan(st, explore=True)
    assert any("candidate-new-30b" in s for entry in plan_exp.ucb_trace for s in entry["steps"])
    cand_entry = next(e for e in plan_exp.ucb_trace if e["steps"][0].startswith("candidate-new-30b"))
    bonsai_entry = next(e for e in plan_exp.ucb_trace if e["steps"][0].startswith("bonsai-2.5-27b"))
    assert cand_entry["calibrated"] is False
    assert cand_entry["uncertainty"] > bonsai_entry["uncertainty"]

    # After recording failed live probes, exploitation firmly rejects candidate-new-30b
    for _ in range(6):
        wm.observe(st, RouteAction("candidate-new-30b", "direct", 5), passed=False, wall_s=60.0)
    plan_exploit = planner.plan(st, explore=False)
    assert plan_exploit.primary_model == "bonsai-2.5-27b"


# ─────────────────────────────────────────────────────────────────────────────
# 3. awpredict.WorldModel & MCTS TransitionModel protocol conformance
# ─────────────────────────────────────────────────────────────────────────────


def test_route_world_model_conforms_to_awpredict_and_transition_model(tmp_path: Path) -> None:
    store = _build_calibrated_store(tmp_path)
    # Point world_url at an unreachable local port to verify non-blocking graceful fallback
    wm = RouteWorldModel(store, world_url="http://127.0.0.1:1", remote_timeout_s=0.2)

    assert isinstance(wm, TransitionModel)
    awpredict = pytest.importorskip("awpredict")
    assert isinstance(wm, awpredict.WorldModel)
    assert awpredict.conforms(wm, awpredict.WorldModel) == []

    st = RouteState(intent="logic", effort=5, queue_depth=2, ctx_tokens=1024)
    z = wm.encode(st)
    assert isinstance(z, list) and len(z) == 6
    pred = wm.predict(st, RouteAction("bonsai-2.5-27b", "direct", 5))
    assert 0.0 <= pred["p_pass"] <= 1.0 and "next_z" in pred

    obs_res = wm.observe(st, RouteAction("bonsai-2.5-27b", "direct", 5), {"passed": True, "wall_s": 2.1})
    assert obs_res["passed"] is True
    assert 0.0 <= wm.surprise(st, RouteAction("bonsai-2.5-27b", "direct", 5), {"passed": False}) <= 1.0

    next_st, reward, done = wm.step(st, RouteAction("bonsai-2.5-27b", "direct", 5))
    assert next_st.attempt == 1 and 0.0 <= reward <= 1.0 and isinstance(done, bool)

    plan = wm.plan(st, explore=False)
    assert plan.primary_model == "bonsai-2.5-27b"
    assert canonical_intent("logic_traps") == "logic"


# ─────────────────────────────────────────────────────────────────────────────
# 4. bench_against_endpoint.py (--priority, --update-profiles) & `adk bench calibrate`
# ─────────────────────────────────────────────────────────────────────────────


def test_bench_against_endpoint_priority_headers_and_profile_update(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[2] / "AitherOS" / "dev" / "tools" / "pool" / "bench_against_endpoint.py"
    if not script.is_file():
        pytest.skip("monorepo bench_against_endpoint.py not present beside awdk")

    spec = importlib.util.spec_from_file_location("_bench_ep", script)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    seen_headers: Dict[str, str] = {}
    seen_body: Dict[str, Any] = {}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            seen_body.update(json.loads(self.rfile.read(length).decode("utf-8")))
            seen_headers["x-priority"] = self.headers.get("X-Priority", "")
            seen_headers["x-caller-priority"] = self.headers.get("X-Caller-Priority", "")
            resp = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    class _TCP(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    srv = _TCP(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        tf = mod.make_turn_fn(
            f"http://127.0.0.1:{port}",
            "aither-zeal-27b-5090",
            128,
            10,
            {"enable_thinking": False},
            priority="interactive",
        )
        res = tf([{"role": "user", "content": "hi"}])
        ans = res[0] if isinstance(res, tuple) else res
        assert ans == "ok"
    finally:
        srv.shutdown()
        srv.server_close()

    assert seen_headers["x-priority"] == "interactive"
    assert seen_headers["x-caller-priority"] == "0"
    assert seen_body["priority"] == "interactive"

    prof_path = tmp_path / "profiles.json"
    mod._update_capability_profiles(_BONSAI_AB_FIXTURE, str(prof_path), "http://127.0.0.1:1", "bonsai-2.5-27b")
    st = CapabilityProfileStore(prof_path)
    p = st.get("bonsai-2.5-27b")
    assert p is not None and p.aitherbench_overall == pytest.approx(0.7052, abs=1e-3)


def test_adk_bench_calibrate_cli_ingest_and_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ab_b = tmp_path / "ab_bonsai.json"
    ab_d = tmp_path / "ab_deepseek.json"
    sp_b = tmp_path / "sp_bonsai.json"
    sp_d = tmp_path / "sp_deepseek.json"
    ab_b.write_text(json.dumps(_BONSAI_AB_FIXTURE), encoding="utf-8")
    ab_d.write_text(json.dumps(_DEEPSEEK_AB_FIXTURE), encoding="utf-8")
    sp_b.write_text(json.dumps(_SPICY_BONSAI_FIXTURE), encoding="utf-8")
    sp_d.write_text(json.dumps(_SPICY_DEEPSEEK_FIXTURE), encoding="utf-8")
    prof_path = tmp_path / "capability_profiles.json"

    def _run_cli(argv: list[str]) -> int:
        monkeypatch.setattr(sys, "argv", ["adk"] + argv)
        monkeypatch.setattr(cli, "_cached_parser", None, raising=False)
        with pytest.raises(SystemExit) as ei:
            cli.main()
        return int(ei.value.code or 0)

    rc = _run_cli([
        "bench", "calibrate",
        "--ingest", str(ab_b), str(ab_d), str(sp_b), str(sp_d),
        "--profiles", str(prof_path),
        "--intent", "logic",
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["plan"]["steps"][0]["model"] == "bonsai-2.5-27b"

    rc2 = _run_cli([
        "bench", "calibrate",
        "--show",
        "--profiles", str(prof_path),
        "--intent", "tool_heavy",
        "--effort", "7",
        "--tool-count", "6",
        "--json",
    ])
    assert rc2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["plan"]["steps"][0]["model"] == "deepseek-v4-flash"
