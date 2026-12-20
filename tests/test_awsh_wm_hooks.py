"""Tests for World Models v2 ``awsh`` harness hooks, ``hookd`` wiring, and fleet predictor.

Covers:
  * Clean lazy imports (no ``torch`` / ``numpy`` / ``httpx`` loaded at import time)
  * ``awsettings`` feature flag resolution & strict ``< 5 ms`` PreToolUse timeout clamp
  * High-impact vs read-only tool impact classification
  * Real HTTP round-trip against an ephemeral ``"AWWM"`` v2 server (CVaR warn & card modes)
  * ``surprise_source`` Decision Card compatibility & ``daemon.py`` attention folding
  * Fail-open latency ceiling on closed ports and slow/hanging sockets
  * Non-blocking ``post_tool_use_wm_tap`` (live HTTP observe + offline JSONL spool)
  * Live ``hookd`` ephemeral server integration (``/run`` + ``/health`` counters)
  * ``wm_fleet_predictor`` telemetry encoding, 2–5 min lookahead recommendations,
    and ``suggest_diagnostic_probe`` via ``awpredict``'s causal hypothesis planner
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
AWDK_DIR = REPO_ROOT / "awdk"
HARNESSES_DIR = AWDK_DIR / "adk" / "harnesses"
DECISIONS_DIR = AWDK_DIR / "adk" / "decisions"


def _load_module(pkg_name: str, file_path: Path):
    """Import via package when full ``adk`` deps exist, else load module directly."""
    try:
        return __import__(pkg_name, fromlist=["*"])
    except ModuleNotFoundError:
        short = file_path.stem
        if short in sys.modules:
            return sys.modules[short]
        spec = importlib.util.spec_from_file_location(short, file_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[short] = mod
        spec.loader.exec_module(mod)
        return mod


wm_hooks = _load_module("adk.harnesses.wm_hooks", HARNESSES_DIR / "wm_hooks.py")
wm_fleet_predictor = _load_module(
    "adk.harnesses.wm_fleet_predictor", HARNESSES_DIR / "wm_fleet_predictor.py"
)
hookd = _load_module("adk.harnesses.hookd", HARNESSES_DIR / "hookd.py")
surprise_source = _load_module(
    "adk.decisions.surprise_source", DECISIONS_DIR / "surprise_source.py"
)


# ------------------------------------------------ ephemeral AWWM v2 test server


class _EphemeralAwwmV2Server:
    """In-process HTTP server speaking the exact ``awzeal-d`` ``"AWWM"`` v2 contract."""

    def __init__(
        self,
        *,
        cvar_values: list[float] | None = None,
        sigma_val: float = 0.15,
        done_val: float = 0.05,
        delay_s: float = 0.0,
    ) -> None:
        self.cvar_values = list(cvar_values) if cvar_values is not None else [0.8, 0.7, 0.6, 0.9]
        self.sigma_val = float(sigma_val)
        self.done_val = float(done_val)
        self.delay_s = float(delay_s)
        self.requests: list[dict[str, Any]] = []
        self.observe_requests: list[dict[str, Any]] = []

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def _send(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                if parent.delay_s > 0.0:
                    time.sleep(parent.delay_s)

                if self.path.startswith("/domain/observe"):
                    parent.observe_requests.append(payload)
                    self._send(200, {"ok": True, "transitions_buffered": len(parent.observe_requests)})
                    return

                if self.path.startswith("/v1/worldmodel/rollout"):
                    parent.requests.append(payload)
                    batch = int(payload.get("batch", 4))
                    horizon = int(payload.get("horizon", 4))
                    num_modes = int(payload.get("num_modes", 1))
                    risk_mode = str(payload.get("risk_mode", "mean"))
                    cvar_alpha = float(payload.get("cvar_alpha", 0.25))
                    macro_stride = int(payload.get("macro_stride", 1))
                    num_slots = payload.get("num_slots")

                    # Validate exact awzeal-d contract constraints
                    if batch <= 0 or horizon <= 0 or batch % num_modes != 0:
                        self._send(400, {"error": "invalid batch/horizon/num_modes"})
                        return
                    if risk_mode not in ("mean", "cvar", "minimax"):
                        self._send(400, {"error": "invalid risk_mode"})
                        return

                    cum = [
                        parent.cvar_values[i % len(parent.cvar_values)]
                        for i in range(batch)
                    ]
                    n_cands = batch // num_modes
                    risk_adj: list[float] = []
                    for c in range(n_cands):
                        sl = sorted(cum[c * num_modes : (c + 1) * num_modes])
                        tail = max(1, min(num_modes, int(-(-num_modes * cvar_alpha // 1))))
                        if risk_mode == "cvar":
                            risk_adj.append(sum(sl[:tail]) / tail)
                        elif risk_mode == "minimax":
                            risk_adj.append(sl[0])
                        else:
                            risk_adj.append(sum(sl) / num_modes)

                    sigmas = [[parent.sigma_val for _ in range(horizon)] for _ in range(batch)]
                    dones = [[parent.done_val for _ in range(horizon)] for _ in range(batch)]
                    rewards = [[cum[b] / horizon for _ in range(horizon)] for b in range(batch)]

                    resp = {
                        "z_final": payload.get("z_init") or [[0.0] * 32 for _ in range(batch)],
                        "rewards": rewards,
                        "uncertainty_sigma": sigmas,
                        "done_prob": dones,
                        "cumulative_reward": cum,
                        "best_future_idx": max(range(batch), key=lambda i: cum[i]),
                        "risk_adjusted_return": risk_adj,
                        "risk_best_candidate_idx": max(range(n_cands), key=lambda i: risk_adj[i]),
                        "latency_ms": 0.4,
                        "plan_tier": "mock",
                        "awzeal": {
                            "backend": "awzeal_wm_trt",
                            "runtime": "test-ephemeral-awwm-v2",
                            "batch_size": batch,
                            "horizon": horizon,
                            "effective_horizon": horizon * macro_stride,
                            "macro_stride": macro_stride,
                            "num_modes": num_modes,
                            "risk_mode": risk_mode,
                            "cvar_alpha": cvar_alpha,
                            "num_slots": num_slots,
                            "latent_dim": 32,
                            "action_dim": 8,
                        },
                    }
                    self._send(200, resp)
                    return

                self._send(404, {"error": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.rollout_url = f"{self.base_url}/v1/worldmodel/rollout"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_EphemeralAwwmV2Server":
        self._thread.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ----------------------------------------------------------- lazy import tests


def test_clean_lazy_imports_no_heavy_deps():
    """Importing wm_hooks, wm_fleet_predictor, and hookd must NOT import torch/numpy/httpx."""
    probe = (
        "import importlib.util, sys, pathlib\n"
        f"root = pathlib.Path({str(HARNESSES_DIR)!r})\n"
        "for name in ('wm_hooks', 'wm_fleet_predictor', 'hookd'):\n"
        "    spec = importlib.util.spec_from_file_location(name, root / f'{name}.py')\n"
        "    mod = importlib.util.module_from_spec(spec)\n"
        "    sys.modules[name] = mod\n"
        "    spec.loader.exec_module(mod)\n"
        "heavy = [m for m in ('torch', 'numpy', 'httpx', 'fastapi') if m in sys.modules]\n"
        "assert not heavy, f'heavy modules imported at module load: {heavy}'\n"
        "print('CLEAN_IMPORT_OK')\n"
    )
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("AITHER_AIR_GAP", "AITHER_AIR_GAP_CONFIG")
    }
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
        env=clean_env,
    )
    assert "CLEAN_IMPORT_OK" in proc.stdout


# ---------------------------------------------------- config & classifier tests


def test_awsettings_feature_flags_and_timeout_clamp(tmp_path, monkeypatch):
    cfg_file = tmp_path / "wm-hooks.json"
    monkeypatch.setenv("AITHER_WM_HOOKS_CONFIG", str(cfg_file))
    for k in (
        "AITHER_WM_PRETOOL_MODE",
        "AITHER_WM_HOOKS_ENABLED",
        "AITHER_WM_TAP_ENABLED",
        "AITHER_WM_FAST_URL",
        "AITHER_WM_TIMEOUT_MS",
    ):
        monkeypatch.delenv(k, raising=False)

    # Default off when unset
    cfg_default = wm_hooks.load_wm_hooks_config()
    assert cfg_default.wm_pretool_mode == "off"
    assert cfg_default.timeout_ms < 5.0

    # Enabling via awsettings defaults wm_pretool_mode to "warn"
    wm_hooks.save_wm_hooks_config({"wm_hooks_enabled": True, "timeout_ms": 25.0}, path=cfg_file)
    cfg_saved = wm_hooks.load_wm_hooks_config()
    assert cfg_saved.enabled is True
    assert cfg_saved.wm_pretool_mode == "warn"
    assert cfg_saved.wm_tap_enabled is True
    # Strict < 5 ms clamp even if config asks for 25 ms
    assert cfg_saved.timeout_ms <= wm_hooks.MAX_PRETOOL_TIMEOUT_MS < 5.0

    # Base URL normalized to /v1/worldmodel/rollout
    cfg_url = wm_hooks.load_wm_hooks_config(
        {"wm_pretool_mode": "card", "fast_url": "http://127.0.0.1:8126"}
    )
    assert cfg_url.wm_pretool_mode == "card"
    assert cfg_url.fast_url == "http://127.0.0.1:8126/v1/worldmodel/rollout"


def test_high_impact_tool_classifier():
    # Read-only calls skipped
    for ev in (
        {"tool_name": "Read", "tool_input": {"path": "/etc/hosts"}},
        {"tool_name": "Grep", "tool_input": {"pattern": "foo"}},
        {"tool_name": "Bash", "tool_input": {"command": "git status && ls -la"}},
        {"tool_name": "Bash", "tool_input": {"command": "cat README.md | head -n 5"}},
    ):
        high, _ = wm_hooks.classify_tool_impact(ev)
        assert high is False, f"expected low-impact for {ev}"

    # Mutating / high-impact calls caught with accurate categories
    cases = [
        ({"tool_name": "Bash", "tool_input": {"command": "rm -rf /tmp/build"}}, "file_delete"),
        ({"tool_name": "Bash", "tool_input": {"command": "ssh dgx-spark 'systemctl status'"}}, "fleet_ssh"),
        ({"tool_name": "Bash", "tool_input": {"command": "kubectl apply -f prod.yaml"}}, "deploy"),
        ({"tool_name": "Bash", "tool_input": {"command": "psql -c 'DROP TABLE sessions;'"}}, "db_delete"),
        ({"tool_name": "Bash", "tool_input": {"command": "echo hi > out.txt"}}, "shell_write"),
        ({"tool_name": "Write", "tool_input": {"path": "app.py", "content": "x=1"}}, "file_write"),
    ]
    for ev, expected_cat in cases:
        high, cat = wm_hooks.classify_tool_impact(ev)
        assert high is True, f"expected high-impact for {ev}"
        assert cat == expected_cat


# ----------------------------------------- PreToolUse live HTTP & CVaR/Card tests


def test_pre_tool_use_wm_check_skips_low_impact_and_disabled():
    off_res = wm_hooks.pre_tool_use_wm_check(
        {"tool_name": "Bash", "tool_input": {"command": "rm -rf /tmp/x"}},
        config={"wm_pretool_mode": "off"},
    )
    assert off_res["status"] == "disabled"
    assert off_res["allowed"] is True

    low_res = wm_hooks.pre_tool_use_wm_check(
        {"tool_name": "Read", "tool_input": {"path": "README.md"}},
        config={"wm_pretool_mode": "warn", "fast_url": "http://127.0.0.1:1"},
    )
    assert low_res["status"] == "skipped_low_impact"
    assert low_res["allowed"] is True


def test_pre_tool_use_wm_check_live_http_ok_warn_and_card(tmp_path):
    event = {
        "hook_event_name": "PreToolUse",
        "session_id": "sess-wm-test-01",
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": {"command": "kubectl apply -f deploy/prod.yaml"},
    }

    # 1. Safe rollout -> status == "ok"
    with _EphemeralAwwmV2Server(cvar_values=[0.8, 0.7, 0.9, 0.6], sigma_val=0.1) as srv:
        res_ok = wm_hooks.pre_tool_use_wm_check(
            event,
            config={
                "wm_pretool_mode": "warn",
                "fast_url": srv.rollout_url,
                "risk_threshold": -0.25,
                "surprise_threshold": 1.5,
            },
        )
        assert res_ok["status"] == "ok"
        assert res_ok["allowed"] is True
        assert res_ok["risk_triggered"] is False
        assert res_ok["cvar_score"] >= 0.5
        assert len(srv.requests) == 1
        req = srv.requests[0]
        assert req["risk_mode"] == "cvar"
        assert req["cvar_alpha"] == 0.25
        assert req["num_modes"] == 4
        assert len(req["z_init"]) == 4 and len(req["z_init"][0]) == 32
        assert len(req["actions"]) == 4 and len(req["actions"][0][0]) == 8

    # 2. Catastrophic CVaR tail (+1, +1, +1, -1.2 -> CVaR(0.25) == -1.2) in "warn" mode
    with _EphemeralAwwmV2Server(cvar_values=[1.0, 1.0, 1.0, -1.2], sigma_val=0.2) as srv:
        res_warn = wm_hooks.pre_tool_use_wm_check(
            event,
            config={
                "wm_pretool_mode": "warn",
                "fast_url": srv.rollout_url,
                "risk_threshold": -0.25,
                "surprise_threshold": 1.5,
            },
        )
        assert res_warn["status"] == "warn"
        assert res_warn["allowed"] is True
        assert res_warn["risk_triggered"] is True
        assert res_warn["cvar_score"] == pytest.approx(-1.2, abs=1e-4)
        assert "deploy" in res_warn["warning"]
        assert "hookSpecificOutput" in res_warn["hook_response"]
        assert "additionalContext" in res_warn["hook_response"]["hookSpecificOutput"]

    # 3. High OOD surprise in "card" mode -> surprise_source compatible Decision Card
    wm_hooks.clear_recent_wm_cards()
    ledger = tmp_path / "surprise.jsonl"
    with _EphemeralAwwmV2Server(cvar_values=[0.2, 0.3, 0.2, 0.1], sigma_val=2.4) as srv:
        res_card = wm_hooks.pre_tool_use_wm_check(
            event,
            config={
                "wm_pretool_mode": "card",
                "fast_url": srv.rollout_url,
                "risk_threshold": -0.25,
                "surprise_threshold": 1.5,
                "surprise_ledger_path": ledger,
            },
        )
        assert res_card["status"] == "card"
        assert res_card["allowed"] is True
        assert res_card["risk_triggered"] is True
        assert res_card["ood_surprise"] == pytest.approx(2.4, abs=1e-4)
        assert res_card["ledger_written"] is True
        card = res_card["decision_card"]
        assert card["kind"] == "surprise"
        assert card["urgency"] == "high"
        assert card["dedupe_key"].startswith("surprise:lewm:")
        assert any(o["key"] == "abort" for o in card["options"])

        # Verify surprise_source.fold() parses our ledger row cleanly into a SurpriseCard
        rows = surprise_source.read_interrupts(ledger)
        assert len(rows) == 1
        folded = surprise_source.fold(rows, now=time.time() + 1.0)
        assert len(folded) == 1
        assert folded[0].dedupe_key == card["dedupe_key"]

        # Verify pending_attention_cards() exposes in-process card with dedupe support
        pending = wm_hooks.pending_attention_cards()
        assert len(pending) == 1
        assert pending[0].dedupe_key == card["dedupe_key"]
        deduped = wm_hooks.pending_attention_cards(existing_dedupe_keys={card["dedupe_key"]})
        assert deduped == []


def test_pre_tool_use_fail_open_and_latency_ceiling():
    event = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "rm -rf ./dist"},
    }

    # Unreachable closed port -> fail-open with structured telemetry
    dead_port = _unused_local_port()
    res_dead = wm_hooks.pre_tool_use_wm_check(
        event,
        config={"wm_pretool_mode": "warn", "fast_url": f"http://127.0.0.1:{dead_port}/v1/worldmodel/rollout"},
    )
    assert res_dead["status"] == "fail_open"
    assert res_dead["allowed"] is True
    assert res_dead["error_type"]
    assert res_dead["latency_ms"] < 50.0

    # Deliberately hanging server (250 ms delay) -> client enforces strict < 5 ms timeout
    with _EphemeralAwwmV2Server(delay_s=0.25) as slow_srv:
        t0 = time.perf_counter()
        res_slow = wm_hooks.pre_tool_use_wm_check(
            event,
            config={
                "wm_pretool_mode": "warn",
                "fast_url": slow_srv.rollout_url,
                "timeout_ms": 4.0,
            },
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert res_slow["status"] == "fail_open"
        assert res_slow["allowed"] is True
        assert res_slow["timeout_ms"] == 4.0
        # Must abort well before the 250 ms server sleep
        assert elapsed_ms < 80.0


# -------------------------------------------- PostToolUse non-blocking tap test


def test_post_tool_use_wm_tap_live_and_offline_spool(tmp_path):
    spool_file = tmp_path / "wm_transitions.jsonl"
    sid = f"sess-tap-{int(time.time() * 1000)}"

    # 1. Live HTTP observe endpoint
    with _EphemeralAwwmV2Server() as srv:
        t0 = time.perf_counter()
        res1 = wm_hooks.post_tool_use_wm_tap(
            {
                "hook_event_name": "PostToolUse",
                "session_id": sid,
                "cwd": str(tmp_path),
                "tool_name": "Write",
                "tool_input": {"path": "a.py"},
                "tool_response": {"exit_code": 0},
                "latency_ms": 12.5,
            },
            config={
                "world_model_url": srv.base_url,
                "spool_path": spool_file,
            },
        )
        overhead_ms = (time.perf_counter() - t0) * 1000.0
        assert res1["queued"] is True
        assert overhead_ms < 25.0
        assert wm_hooks.flush_wm_tap(timeout_s=2.0) is True
        assert len(srv.observe_requests) == 1
        obs = srv.observe_requests[0]
        assert obs["domain"] == "awsh_hooks"
        assert obs["reward"] == 1.0
        assert obs["transition"]["pre_state_digest"]
        assert obs["transition"]["post_state_digest"]
        assert obs["transition"]["tool_sig"]
        assert obs["transition"]["latency_ms"] == 12.5

    # 2. Offline / unreachable endpoint -> non-blocking return + local JSONL spool fallback
    dead_port = _unused_local_port()
    res2 = wm_hooks.post_tool_use_wm_tap(
        {
            "hook_event_name": "PostToolUse",
            "session_id": sid,
            "cwd": str(tmp_path),
            "tool_name": "Bash",
            "tool_input": {"command": "pytest -q"},
            "exit_code": 1,
            "latency_ms": 420.0,
        },
        config={
            "world_model_url": f"http://127.0.0.1:{dead_port}",
            "spool_path": spool_file,
        },
    )
    assert res2["queued"] is True
    # Session digest chaining: second pre_state_digest == first post_state_digest
    assert res2["transition"]["pre_state_digest"] == res1["transition"]["post_state_digest"]
    assert res2["transition"]["reward"] == -1.0
    assert wm_hooks.flush_wm_tap(timeout_s=2.0) is True

    lines = [json.loads(line) for line in spool_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["tool_name"] == "Bash"
    assert lines[0]["reward"] == -1.0
    assert lines[0]["latency_ms"] == 420.0
    assert lines[0]["pre_state_digest"] == res1["transition"]["post_state_digest"]


# ---------------------------------------------- hookd live HTTP wiring test


def test_hookd_ephemeral_server_wm_pretool_and_posttool(tmp_path, monkeypatch):
    spool_file = tmp_path / "hookd_wm_transitions.jsonl"
    ledger = tmp_path / "hookd_surprise.jsonl"
    monkeypatch.setenv("AITHER_WM_TRANSITIONS_PATH", str(spool_file))
    monkeypatch.setenv("AITHER_SURPRISE_BUS_DIR", str(tmp_path))
    monkeypatch.setenv("AITHER_WM_TAP_ENABLED", "1")
    monkeypatch.delenv("AITHER_WORLD_MODEL_URL", raising=False)

    with _EphemeralAwwmV2Server(cvar_values=[0.5, 0.5, 0.5, -1.5], sigma_val=2.1) as wm_srv:
        monkeypatch.setenv("AITHER_WM_FAST_URL", wm_srv.rollout_url)
        srv, stats = hookd.ephemeral_server(workers=1)
        assert srv is not None and stats is not None
        port = srv.server_address[1]
        try:
            def _post_hook(query: str, body: dict[str, Any]) -> dict[str, Any]:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/run?{query}",
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Hookd": "1"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5.0) as r:
                    return json.loads(r.read().decode("utf-8"))

            # PreToolUse warn mode
            warn_resp = _post_hook(
                "wm=warn",
                {
                    "hook_event_name": "PreToolUse",
                    "session_id": "hookd-wm-1",
                    "tool_name": "Bash",
                    "tool_input": {"command": "rm -rf ./tmp_out"},
                },
            )
            assert "WM v2 risk warning" in warn_resp.get("systemMessage", "")
            assert warn_resp["hookSpecificOutput"]["wmRisk"]["mode"] == "warn"

            # PreToolUse card mode
            card_resp = _post_hook(
                "wm=card",
                {
                    "hook_event_name": "PreToolUse",
                    "session_id": "hookd-wm-1",
                    "tool_name": "Bash",
                    "tool_input": {"command": "ssh rtx5070-awnix0 'systemctl restart aither'"},
                },
            )
            assert "wmDecisionCard" in card_resp["hookSpecificOutput"]
            assert card_resp["hookSpecificOutput"]["wmDecisionCard"]["kind"] == "surprise"

            # PostToolUse async tap
            post_resp = _post_hook(
                "wm=off",
                {
                    "hook_event_name": "PostToolUse",
                    "session_id": "hookd-wm-1",
                    "tool_name": "Write",
                    "tool_input": {"path": "x.py"},
                    "latency_ms": 7.5,
                },
            )
            assert post_resp == {}
            assert wm_hooks.flush_wm_tap(timeout_s=2.0) is True
            assert spool_file.is_file()
            _ = ledger  # ledger dir created under tmp_path

            # Health endpoint reflects WM counters
            h = hookd.health(port)
            assert h is not None and h["ok"] is True
            assert h["wm_checks"] >= 2
            assert h["wm_warnings"] >= 1
            assert h["wm_cards"] >= 1
            assert h["wm_taps"] >= 1
        finally:
            srv.shutdown()
            srv.server_close()


# ------------------------------------------------ wm_fleet_predictor tests


def test_fleet_telemetry_encoding_and_lookahead_recommendations(tmp_path):
    healthy = {
        "host": "desktop-wsl",
        "vram_free_mb": 20480,
        "vram_total_mb": 32768,
        "active_slots": 1,
        "gpu_util_pct": 18.0,
        "p95_latency_ms": 140.0,
        "error_rate": 0.0,
        "loop_repeats": 0,
    }
    vec = wm_fleet_predictor.encode_host_telemetry(healthy)
    assert len(vec) == 32
    assert all(isinstance(v, float) and 0.0 <= v <= 1.0 for v in vec)

    peers = [
        {"host": "dgx-spark", "vram_free_mb": 98000, "gpu_util_pct": 12.0, "active_slots": 1, "error_rate": 0.0},
        {"host": "rtx5070-awnix0", "vram_free_mb": 3000, "gpu_util_pct": 75.0, "active_slots": 4, "error_rate": 0.1},
    ]

    # Healthy host with positive AWWM v2 rollout -> no routing/quiesce/alert
    with _EphemeralAwwmV2Server(cvar_values=[0.9, 0.85, 0.95, 0.8], sigma_val=0.05, done_val=0.02) as srv:
        res_ok = wm_fleet_predictor.predict_fleet_lookahead(
            healthy,
            fast_url=srv.rollout_url,
            peers=peers,
            lookahead_minutes=3.5,
        )
        assert res_ok["plane"] == "awwm_v2"
        assert 2.0 <= res_ok["lookahead_minutes"] <= 5.0
        assert res_ok["oom_prob"] < 0.4
        assert res_ok["stall_prob"] < 0.4
        assert res_ok["route_to_peer"] is None
        assert res_ok["quiesce_bg_daemons"] == []
        assert res_ok["alert_card"] is None
        assert srv.requests[0]["macro_stride"] >= 10
        assert srv.requests[0]["num_slots"] == 4

    # Stressed host with bad CVaR tail -> route_to_peer, quiesce_bg_daemons, alert_card
    stressed = {
        "host": "rtx5070-awnix0",
        "vram_free_mb": 420,
        "vram_total_mb": 12288,
        "active_slots": 8,
        "gpu_util_pct": 98.0,
        "p95_latency_ms": 4800.0,
        "error_rate": 0.35,
        "loop_repeats": 7,
    }
    ledger = tmp_path / "fleet_surprise.jsonl"
    with _EphemeralAwwmV2Server(cvar_values=[0.1, -0.4, -0.9, -1.8], sigma_val=1.9, done_val=0.85) as srv:
        res_hot = wm_fleet_predictor.predict_fleet_lookahead(
            stressed,
            fast_url=srv.rollout_url,
            peers=peers,
            lookahead_minutes=5.0,
            emit_alert_card=True,
            surprise_ledger_path=ledger,
        )
        assert res_hot["plane"] == "awwm_v2"
        assert res_hot["oom_prob"] >= 0.70
        assert res_hot["stall_prob"] >= 0.70
        assert res_hot["route_to_peer"] is not None
        assert res_hot["route_to_peer"]["target_peer"] == "dgx-spark"
        assert "slumber_wm_cartridge" in res_hot["quiesce_bg_daemons"]
        assert "bg_codegraph_indexer" in res_hot["quiesce_bg_daemons"]
        assert res_hot["alert_card"] is not None
        assert res_hot["alert_card"]["kind"] == "surprise"
        assert ledger.is_file()

    # Unreachable fast plane -> explicit telemetry_fallback + error surfaced
    dead_port = _unused_local_port()
    res_fb = wm_fleet_predictor.predict_fleet_lookahead(
        stressed,
        fast_url=f"http://127.0.0.1:{dead_port}/v1/worldmodel/rollout",
        peers=peers,
    )
    assert res_fb["plane"] == "telemetry_fallback"
    assert res_fb["fast_plane_error"]
    assert res_fb["oom_prob"] >= 0.70


def test_suggest_diagnostic_probe_active_voi_and_falsification():
    hypotheses = [
        {
            "id": "h_vram_oom",
            "description": "CUDA VRAM exhausted by resident 27B model",
            "prior": 0.34,
            "trace_keywords": ["CUDA", "out of memory"],
            "expected_outcomes": {
                "probe_gpu_mem": "vram_full",
                "probe_net_ping": "ok",
                "probe_disk_df": "ok",
            },
        },
        {
            "id": "h_tailscale_drop",
            "description": "Tailscale peer tunnel stalled",
            "prior": 0.33,
            "expected_outcomes": {
                "probe_gpu_mem": "vram_ok",
                "probe_net_ping": "timeout",
                "probe_disk_df": "ok",
            },
        },
        {
            "id": "h_disk_full",
            "description": "Root ext4 partition full",
            "prior": 0.33,
            "expected_outcomes": {
                "probe_gpu_mem": "vram_ok",
                "probe_net_ping": "ok",
                "probe_disk_df": "disk_full",
            },
        },
    ]
    probes = [
        {"id": "probe_noop", "command": "echo ok"},
        {"id": "probe_gpu_mem", "command": "nvidia-smi --query-gpu=memory.free"},
        {"id": "probe_net_ping", "command": "ping -c1 100.64.0.1"},
        {"id": "probe_disk_df", "command": "df -h /"},
    ]

    # Step 1: With CUDA trace hint, probe_gpu_mem has maximum expected info gain (splits highest-mass H vs rest)
    step1 = wm_fleet_predictor.suggest_diagnostic_probe(
        "RuntimeError: CUDA out of memory on worker slot 2",
        hypotheses,
        probes,
    )
    assert step1["recommended_probe_id"] == "probe_gpu_mem"
    assert step1["expected_info_gain_bits"] > 0.5
    assert len(step1["surviving_hypotheses"]) == 3

    # Step 2: Observe probe_gpu_mem == "vram_ok" -> falsifies h_vram_oom, picks discriminating probe for remaining two
    step2 = wm_fleet_predictor.suggest_diagnostic_probe(
        {
            "error": "worker timed out",
            "observed_probes": {"probe_gpu_mem": "vram_ok"},
        },
        hypotheses,
        probes,
    )
    assert "h_vram_oom" in step2["falsified_hypotheses"]
    assert set(step2["surviving_hypotheses"]) == {"h_tailscale_drop", "h_disk_full"}
    assert step2["recommended_probe_id"] in ("probe_net_ping", "probe_disk_df")
    assert step2["expected_info_gain_bits"] == pytest.approx(1.0, abs=0.05)

    # Confirm awpredict planner backend is used when awpredict is installed in this interpreter
    if importlib.util.find_spec("awpredict") is not None:
        assert "awpredict" in step2["planner_backend"]


def test_fleet_predictor_local_awpredict_model_fallback():
    """When fast plane is unreachable and a local WorldModel is attached, use awpredict_local."""

    class _LocalRiskModel:
        ok = True

        def encode(self, obs: list[float]) -> list[float]:
            return list(obs)

        def predict_distribution(self, _z: list[float], _act: list[float]) -> dict[str, Any]:
            return {
                "rewards": [0.2, -0.3, -0.8, -1.4],
                "hazards": [0.1, 0.4, 0.7, 0.9],
            }

        def predict(self, z: list[float], _act: list[float]) -> list[float]:
            return [v + 0.1 for v in z]

    dead_port = _unused_local_port()
    res = wm_fleet_predictor.predict_fleet_lookahead(
        {
            "host": "rtx5070-awnix0",
            "vram_free_mb": 600,
            "vram_total_mb": 12288,
            "active_slots": 7,
            "gpu_util_pct": 95.0,
            "p95_latency_ms": 3800.0,
            "error_rate": 0.25,
            "loop_repeats": 5,
        },
        fast_url=f"http://127.0.0.1:{dead_port}/v1/worldmodel/rollout",
        local_model=_LocalRiskModel(),
    )
    assert res["plane"] == "awpredict_local"
    assert res["cvar_score"] == pytest.approx(-1.4, abs=1e-4)
    assert res["done_prob_max"] == pytest.approx(0.9, abs=1e-4)
    assert res["fast_plane_error"]


def test_daemon_wiring_syntax_and_surprise_source_intact():
    """Verify daemon.py and hookd.py parse cleanly and preserve surprise_source integration."""
    daemon_src = (HARNESSES_DIR / "daemon.py").read_text(encoding="utf-8")
    hookd_src = (HARNESSES_DIR / "hookd.py").read_text(encoding="utf-8")
    compile(daemon_src, str(HARNESSES_DIR / "daemon.py"), "exec")
    compile(hookd_src, str(HARNESSES_DIR / "hookd.py"), "exec")
    assert "surprise_source.attention_cards(now=now)" in daemon_src
    assert "pending_attention_cards" in daemon_src
    assert "adk.harnesses.wm_fleet_predictor" in daemon_src
    assert "_run_wm_hooks_for_event" in hookd_src

