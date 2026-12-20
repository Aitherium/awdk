"""World Models v2 tests for ``awdk/adk/packs/world_model/`` (Track 1).

Covers:
  - Lazy imports (neither ``torch`` nor ``awpredict`` loaded on pack import).
  - Registration of all 7 pack tools (including ``wm_imagine``, ``wm_hypothesize``,
    ``wm_enroll_check``).
  - Real HTTP round-trips against an ephemeral ``"AWWM"`` v2 server implementing
    the exact ``awzeal-d`` ``/v1/worldmodel/status`` + ``/v1/worldmodel/rollout``
    contract (CVaR vs expected vs minimax risk-tail scoring, ``macro_stride``,
    ``num_slots``, ``k_modes``, primary->fallback failover, loud online failure).
  - Explicit ``AITHER_OFFLINE=1`` fallback exercising live ``awpredict==0.3.0``
    (``StochasticJEPAWorldModel``, ``HierarchicalJEPAWorldModel``,
    ``SlotJEPAWorldModel``).
  - Dual-plane backward compatibility for ``wm_observe``, ``wm_surprise``,
    ``wm_status`` against an ephemeral training-plane HTTP server and offline.
  - ``wm_hypothesize`` Bayesian falsification and VoI diagnostic probe selection
    via ``awpredict.core.hypothesis_planner.JEPAHypothesisPlanner``.
  - ``wm_enroll_check`` gating unproven vs proven environments.
  - ``safe_explore.explore`` optional CVaR action pruning via ``wm_imagine``.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import math
import socket
import subprocess
import sys
import threading
import types
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

_AWDK_ROOT = Path(__file__).resolve().parents[1]


def _ensure_world_model_pack_importable() -> Any:
    """Import ``adk.packs.world_model`` cleanly even in minimal venvs without pyyaml.

    When full ``awdk`` dependencies (such as ``pyyaml``) are installed, imports
    ``adk.packs.world_model`` normally. In minimal World Models v2 test venvs
    where ``yaml`` is absent (causing ``adk/__init__.py`` to fail before reaching
    ``adk.packs.world_model``), installs lightweight package namespace shims for
    ``adk`` and ``adk.packs`` pointing at the real source tree so every file in
    ``awdk/adk/packs/world_model/`` is imported directly from disk.
    """
    if str(_AWDK_ROOT) not in sys.path:
        sys.path.insert(0, str(_AWDK_ROOT))

    try:
        import adk.packs.world_model as wm_pkg

        return wm_pkg
    except ModuleNotFoundError as exc:
        if exc.name != "yaml":
            raise

    # Minimal venv without pyyaml: wire namespace parent packages for adk/adk.packs
    for stale in list(sys.modules):
        if stale == "adk" or stale.startswith("adk."):
            del sys.modules[stale]

    adk_pkg = types.ModuleType("adk")
    adk_pkg.__path__ = [str(_AWDK_ROOT / "adk")]  # type: ignore[attr-defined]
    adk_pkg.__package__ = "adk"
    sys.modules["adk"] = adk_pkg

    packs_pkg = types.ModuleType("adk.packs")
    packs_pkg.__path__ = [str(_AWDK_ROOT / "adk" / "packs")]  # type: ignore[attr-defined]
    packs_pkg.__package__ = "adk.packs"
    sys.modules["adk.packs"] = packs_pkg

    import adk.packs.world_model as wm_pkg

    return wm_pkg


_ensure_world_model_pack_importable()

from adk.packs import world_model  # noqa: E402
from adk.packs.world_model import env_enroll as ee  # noqa: E402
from adk.packs.world_model import safe_explore  # noqa: E402
from adk.packs.world_model import tools as wm_tools  # noqa: E402

# ── Ephemeral "AWWM" v2 HTTP server (matches zeal-server/src/worldmodel.rs) ─


def _aggregate_risk_rs_exact(
    cum_rewards: List[float],
    num_modes: int,
    risk_mode: str,
    cvar_alpha: float,
) -> Tuple[List[float], int]:
    """Exact Python mirror of ``aggregate_risk_scores`` in ``worldmodel.rs``."""
    k = max(1, num_modes)
    n_cand = len(cum_rewards) // k
    scores: List[float] = []
    best_idx = 0
    best_val = -math.inf
    for c in range(n_cand):
        sl = cum_rewards[c * k : (c + 1) * k]
        if risk_mode == "minimax":
            val = min(sl)
        elif risk_mode == "cvar":
            ordered = sorted(sl)
            tail_n = max(1, min(k, math.ceil(k * cvar_alpha)))
            val = sum(ordered[:tail_n]) / float(tail_n)
        else:
            val = sum(sl) / float(k)
        if val > best_val:
            best_val = val
            best_idx = c
        scores.append(val)
    return scores, best_idx


@contextlib.contextmanager
def _ephemeral_awwm_v2_server(
    *,
    latent_dim: int = 32,
    action_dim: int = 8,
    max_batch: int = 1024,
    max_horizon: int = 20,
    custom_cum_rewards: Optional[List[float]] = None,
) -> Iterator[Tuple[str, List[Dict[str, Any]]]]:
    """Run a real HTTP/1.1 ephemeral ``"AWWM"`` v2 server on 127.0.0.1:<ephemeral>."""
    recorded: List[Dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Silence per-request stderr noise during pytest runs
            return

        def _send_json(self, status: int, body: Dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/v1/worldmodel/status":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "worldmodel": {
                            "plan_path": "mock://wm-jepa-v2",
                            "arch": "lvjepa",
                            "plan_tier": "mock",
                            "loaded": True,
                            "max_batch": max_batch,
                            "latent_dim": latent_dim,
                            "action_dim": action_dim,
                            "max_horizon": max_horizon,
                            "gamma": 0.99,
                        },
                    },
                )
                return
            self._send_json(404, {"error": f"Unknown path: {self.path}"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw_body) if raw_body.strip() else {}
            recorded.append({"path": self.path, "body": body})

            if self.path != "/v1/worldmodel/rollout":
                self._send_json(404, {"error": f"Unknown path: {self.path}"})
                return

            batch = body.get("batch")
            horizon = body.get("horizon")
            if not isinstance(batch, int) or batch <= 0 or batch > max_batch:
                self._send_json(400, {"error": f"invalid batch={batch}"})
                return
            if not isinstance(horizon, int) or horizon <= 0 or horizon > max_horizon:
                self._send_json(400, {"error": f"invalid horizon={horizon}"})
                return

            risk_mode = body.get("risk_mode", "mean")
            if risk_mode not in ("mean", "cvar", "minimax"):
                self._send_json(400, {"error": f"invalid risk_mode={risk_mode}"})
                return

            cvar_alpha = float(body.get("cvar_alpha", 0.25))
            if not (0.0 < cvar_alpha <= 1.0):
                self._send_json(400, {"error": f"invalid cvar_alpha={cvar_alpha}"})
                return

            num_modes = int(body.get("num_modes", 1))
            if num_modes <= 0 or batch % num_modes != 0:
                self._send_json(400, {"error": f"num_modes={num_modes} must divide batch={batch}"})
                return

            macro_stride = int(body.get("macro_stride", 1))
            if macro_stride <= 0:
                self._send_json(400, {"error": "macro_stride must be >= 1"})
                return

            num_slots = body.get("num_slots")
            if num_slots is not None:
                if not isinstance(num_slots, int) or num_slots <= 0 or latent_dim % num_slots != 0:
                    self._send_json(
                        400,
                        {"error": f"num_slots={num_slots} must divide latent_dim={latent_dim}"},
                    )
                    return

            z_init = body.get("z_init")
            actions = body.get("actions")
            if not isinstance(z_init, list) or len(z_init) != batch:
                self._send_json(400, {"error": "z_init batch mismatch"})
                return
            if not isinstance(actions, list) or len(actions) != batch:
                self._send_json(400, {"error": "actions batch mismatch"})
                return

            gamma = float(body.get("gamma", 0.99))
            z_final: List[List[float]] = []
            rewards: List[List[float]] = []
            sigmas: List[List[float]] = []
            dones: List[List[float]] = []
            cum_reward: List[float] = []

            for b in range(batch):
                z_cur = [float(x) for x in z_init[b]]
                r_row: List[float] = []
                s_row: List[float] = []
                d_row: List[float] = []
                disc = 1.0
                acc = 0.0
                for h in range(horizon):
                    act_vec = [float(x) for x in actions[b][h]]
                    act_sum = sum(act_vec)
                    z_cur = [
                        math.tanh(z_cur[j] * 0.95 + act_vec[j % action_dim] * 0.1)
                        for j in range(latent_dim)
                    ]
                    r = math.tanh(act_sum * 0.1)
                    sig = 0.05 + abs(act_sum) * 0.02
                    r_row.append(r)
                    s_row.append(sig)
                    d_row.append(0.05)
                    acc += disc * r
                    disc *= gamma
                z_final.append(z_cur)
                rewards.append(r_row)
                sigmas.append(s_row)
                dones.append(d_row)
                cum_reward.append(acc)

            if custom_cum_rewards is not None and len(custom_cum_rewards) == batch:
                cum_reward = [float(x) for x in custom_cum_rewards]

            best_future_idx = max(range(batch), key=lambda i: cum_reward[i])
            risk_scores, risk_best_idx = _aggregate_risk_rs_exact(
                cum_reward, num_modes, risk_mode, cvar_alpha
            )

            resp: Dict[str, Any] = {
                "z_final": z_final,
                "rewards": rewards,
                "uncertainty_sigma": sigmas,
                "done_prob": dones,
                "cumulative_reward": cum_reward,
                "best_future_idx": best_future_idx,
                "latency_ms": 0.42,
                "plan_tier": "mock",
                "awzeal": {
                    "backend": "awzeal_wm_trt",
                    "runtime": "rust-awzeal-d",
                    "lane": "WM_LANE_P2",
                    "arch": "lvjepa",
                    "plan_tier": "mock",
                    "batch_size": batch,
                    "horizon": horizon,
                    "effective_horizon": horizon * macro_stride,
                    "macro_stride": macro_stride,
                    "num_modes": num_modes,
                    "risk_mode": risk_mode,
                    "cvar_alpha": cvar_alpha,
                    "num_slots": num_slots,
                    "gamma": gamma,
                    "latent_dim": latent_dim,
                    "action_dim": action_dim,
                },
            }
            if num_modes > 1 or risk_mode != "mean":
                resp["risk_adjusted_return"] = risk_scores
                resp["risk_best_candidate_idx"] = risk_best_idx
            self._send_json(200, resp)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", recorded
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


@contextlib.contextmanager
def _ephemeral_training_wm_server(expected_token: str) -> Iterator[Tuple[str, List[Dict[str, Any]]]]:
    """Ephemeral mock server for the training/journal plane (:8197 contract)."""
    recorded: List[Dict[str, Any]] = []
    buffered: List[Dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, body: Dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            if self.headers.get("X-WM-Token") != expected_token:
                self._send_json(401, {"ok": False, "reason": "unauthorized"})
                return False
            return True

        def do_GET(self) -> None:
            if not self._check_auth():
                return
            if self.path == "/domain/status":
                self._send_json(
                    200,
                    {
                        "mode": "neural",
                        "transition_count": len(buffered),
                        "healthy": True,
                    },
                )
                return
            self._send_json(404, {"ok": False, "reason": "not found"})

        def do_POST(self) -> None:
            if not self._check_auth():
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw_body) if raw_body.strip() else {}
            recorded.append({"path": self.path, "body": body})

            if self.path == "/domain/observe":
                buffered.append(body)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "reason": "recorded",
                        "transitions_buffered": len(buffered),
                    },
                )
                return
            if self.path == "/domain/surprise":
                surprises = {
                    item.get("id", ""): 0.12 for item in body.get("items", [])
                }
                self._send_json(
                    200,
                    {"ok": True, "reason": "scored", "surprises": surprises},
                )
                return
            self._send_json(404, {"ok": False, "reason": "not found"})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", recorded
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(autouse=True)
def _clean_wm_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Keep tests isolated from host env vars and cached plane geometry."""
    for key in (
        "AITHER_OFFLINE",
        "AITHER_WM_FAST_URL",
        "AITHER_WM_FAST_FALLBACK_URL",
        "AITHER_WORLD_MODEL_URL",
        "AITHER_WM_INTERNAL_TOKEN",
        "ADK_SANDBOX_PROOF_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    wm_tools._offline_mode = None
    wm_tools._reset_fast_plane_cache()
    yield
    wm_tools._offline_mode = None
    wm_tools._reset_fast_plane_cache()


# ── 1. Lazy import & pack registration tests ────────────────────────────────


def test_lazy_imports_no_torch_or_awpredict_on_import() -> None:
    """Importing the world_model pack & registering tools never imports torch or awpredict."""
    script = f"""
import sys, types
sys.path.insert(0, {str(_AWDK_ROOT)!r})
adk_pkg = types.ModuleType("adk")
adk_pkg.__path__ = [{str(_AWDK_ROOT / 'adk')!r}]
adk_pkg.__package__ = "adk"
sys.modules["adk"] = adk_pkg
packs_pkg = types.ModuleType("adk.packs")
packs_pkg.__path__ = [{str(_AWDK_ROOT / 'adk' / 'packs')!r}]
packs_pkg.__package__ = "adk.packs"
sys.modules["adk.packs"] = packs_pkg

from adk.packs import world_model
from adk.packs.world_model import tools, env_enroll, safe_explore

class Reg:
    def __init__(self):
        self.fns = []
    def register(self, fn):
        self.fns.append(fn.__name__)

reg = Reg()
count = world_model.register(reg)
assert count == 7, (count, reg.fns)
assert "torch" not in sys.modules, "torch was eagerly imported!"
assert "awpredict" not in sys.modules, "awpredict was eagerly imported!"
print("LAZY_OK", count)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "LAZY_OK 7" in proc.stdout


def test_pack_registers_all_seven_v2_tools() -> None:
    """Pack registration exposes all 7 v1 + v2 tools."""

    class _MockRegistry:
        def __init__(self) -> None:
            self.names: List[str] = []

        def register(self, fn: Any) -> None:
            self.names.append(fn.__name__)

    reg = _MockRegistry()
    count = world_model.register(reg)
    assert count == 7
    assert set(reg.names) == {
        "wm_observe",
        "wm_surprise",
        "wm_status",
        "env_enroll",
        "wm_imagine",
        "wm_hypothesize",
        "wm_enroll_check",
    }


# ── 2. Fast "AWWM" v2 HTTP plane tests ──────────────────────────────────────


def test_wm_imagine_fast_plane_cvar_vs_expected_vs_minimax(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real HTTP round-trip proving CVaR/minimax avoid risky positive-mean traps."""
    # Candidate 0: [+10, +10, +10, -15] (mean=+3.75, cvar_0.25=-15.0, minimax=-15.0)
    # Candidate 1: [+2,  +2,  +2,  +2 ] (mean=+2.0,  cvar_0.25=+2.0,  minimax=+2.0)
    trap_returns = [10.0, 10.0, 10.0, -15.0, 2.0, 2.0, 2.0, 2.0]
    with _ephemeral_awwm_v2_server(custom_cum_rewards=trap_returns) as (url, calls):
        monkeypatch.setenv("AITHER_WM_FAST_URL", url)

        state = [0.1] * 32
        seqs = [
            [[1.0, 0.0, 0.0, 0.0]] * 4,
            [[0.2, 0.2, 0.0, 0.0]] * 4,
        ]

        res_exp = wm_tools.wm_imagine(
            state, seqs, horizon=4, risk="expected", cvar_alpha=0.25, k_modes=4
        )
        res_cvar = wm_tools.wm_imagine(
            state, seqs, horizon=4, risk="cvar", cvar_alpha=0.25, k_modes=4
        )
        res_mini = wm_tools.wm_imagine(
            state, seqs, horizon=4, risk="minimax", cvar_alpha=0.25, k_modes=4
        )

    assert res_exp["ok"] is True
    assert res_exp["plane"] == "fast"
    assert res_exp["best_idx"] == 0  # mean picks risky trap (+3.75 > +2.0)
    assert res_exp["scores"][0] == pytest.approx(3.75)
    assert res_exp["cvar_score"] == pytest.approx(-15.0)
    assert res_exp["surprise"] >= 0.0
    assert res_exp["latency_ms"] >= 0.0

    assert res_cvar["ok"] is True
    assert res_cvar["best_idx"] == 1  # CVaR avoids tail catastrophe (+2.0 > -15.0)
    assert res_cvar["scores"] == pytest.approx([-15.0, 2.0])
    assert res_cvar["cvar_score"] == pytest.approx(2.0)

    assert res_mini["ok"] is True
    assert res_mini["best_idx"] == 1
    assert res_mini["scores"] == pytest.approx([-15.0, 2.0])

    # Confirm exact AWWM v2 wire fields sent to server
    assert len(calls) == 3
    assert calls[0]["body"]["risk_mode"] == "mean"
    assert calls[1]["body"]["risk_mode"] == "cvar"
    assert calls[2]["body"]["risk_mode"] == "minimax"
    assert calls[1]["body"]["num_modes"] == 4
    assert calls[1]["body"]["batch"] == 8


def test_wm_imagine_fast_plane_macro_stride_and_num_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fast plane forwards macro_stride and num_slots cleanly to AWWM v2."""
    with _ephemeral_awwm_v2_server(latent_dim=32, action_dim=8) as (url, calls):
        monkeypatch.setenv("AITHER_WM_FAST_URL", url)

        res = wm_tools.wm_imagine(
            state={"cursor": [3, 4], "goal": [8, 9]},
            action_seqs=[
                [[0.5, 0.5], [0.5, 0.5]],
                [[-0.5, -0.5], [-0.5, -0.5]],
            ],
            horizon=4,
            risk="cvar",
            cvar_alpha=0.25,
            macro_stride=8,
            num_slots=8,
            domain="grid-v2",
            k_modes=2,
        )

    assert res["ok"] is True
    assert res["plane"] == "fast"
    assert res["best_idx"] == 0  # positive action sum beats negative
    assert res["effective_horizon"] == 32
    assert res["macro_stride"] == 8
    assert res["num_slots"] == 8
    assert res["awzeal"]["effective_horizon"] == 32
    assert res["awzeal"]["num_slots"] == 8
    assert calls[0]["body"]["macro_stride"] == 8
    assert calls[0]["body"]["num_slots"] == 8
    assert calls[0]["body"]["domain"] == "grid-v2"


def test_wm_imagine_fast_plane_primary_to_fallback_failover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When primary fast URL is down, wm_imagine fails over to fallback URL."""
    dead_port = _unused_local_port()
    with _ephemeral_awwm_v2_server() as (fallback_url, calls):
        monkeypatch.setenv("AITHER_WM_FAST_URL", f"http://127.0.0.1:{dead_port}")
        monkeypatch.setenv("AITHER_WM_FAST_FALLBACK_URL", fallback_url)

        res = wm_tools.wm_imagine(
            state=[0.0] * 32,
            action_seqs=[[[1.0] * 8], [[-1.0] * 8]],
            horizon=2,
            risk="cvar",
        )

    assert res["ok"] is True
    assert res["plane"] == "fast"
    assert res["fallback_used"] is True
    assert res["plane_url"] == fallback_url
    assert len(calls) == 1


def test_wm_imagine_fast_plane_fails_loudly_when_online_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Online mode never silently falls back to offline or no-ops when unreachable."""
    dead_port = _unused_local_port()
    monkeypatch.setenv("AITHER_WM_FAST_URL", f"http://127.0.0.1:{dead_port}")
    monkeypatch.setenv("AITHER_WM_FAST_FALLBACK_URL", "")

    res = wm_tools.wm_imagine(
        state=[0.0] * 8,
        action_seqs=[[[0.1, 0.2]]],
        horizon=2,
        timeout_s=0.3,
    )
    assert res["ok"] is False
    assert res["plane"] == "fast"
    assert res["best_idx"] is None
    assert "unavailable" in res["reason"].lower()


def test_wm_imagine_validates_bad_parameters() -> None:
    """Invalid parameters return fail-soft dicts with actionable reasons."""
    for kwargs in [
        {"state": [0.0], "action_seqs": []},
        {"state": [0.0], "action_seqs": [[1]], "risk": "yolo"},
        {"state": [0.0], "action_seqs": [[1]], "cvar_alpha": 0.0},
        {"state": [0.0], "action_seqs": [[1]], "cvar_alpha": 1.5},
        {"state": [0.0], "action_seqs": [[1]], "horizon": 0},
        {"state": [0.0], "action_seqs": [[1]], "macro_stride": 0},
        {"state": [0.0], "action_seqs": [[1]], "num_slots": -1},
        {"state": [0.0], "action_seqs": [[1]], "k_modes": 0},
    ]:
        res = wm_tools.wm_imagine(**kwargs)
        assert res["ok"] is False
        assert res["best_idx"] is None
        assert res.get("reason")


# ── 3. Explicit offline awpredict==0.3.0 fallback tests ─────────────────────


def test_wm_imagine_offline_awpredict_stochastic_cvar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit AITHER_OFFLINE=1 runs local awpredict 0.3.0 StochasticJEPAWorldModel."""
    pytest.importorskip("awpredict", reason="awpredict is an optional cognition brick")
    pytest.importorskip("torch", reason="offline awpredict JEPA engine requires torch")
    monkeypatch.setenv("AITHER_OFFLINE", "1")

    res = wm_tools.wm_imagine(
        state=[0.2, -0.1, 0.5, 0.0, 0.3, -0.2, 0.1, 0.4],
        action_seqs=[
            [[0.5, 0.1, 0.0, 0.0], [0.4, 0.2, 0.0, 0.0]],
            [[-0.8, -0.5, 0.0, 0.0], [-0.4, -0.6, 0.0, 0.0]],
            [[0.0, 0.0, 0.1, 0.1], [0.0, 0.0, 0.1, 0.1]],
        ],
        horizon=2,
        risk="cvar",
        cvar_alpha=0.25,
        k_modes=4,
        domain="offline-test",
    )

    assert res["ok"] is True, res
    assert res["plane"] == "offline_awpredict"
    assert res["engine"] == "StochasticJEPAWorldModel"
    assert res["awpredict_version"] == "0.3.0"
    assert isinstance(res["best_idx"], int) and 0 <= res["best_idx"] < 3
    assert len(res["scores"]) == 3
    assert all(math.isfinite(s) for s in res["scores"])
    assert math.isfinite(res["cvar_score"])
    assert math.isfinite(res["surprise"]) and res["surprise"] >= 0.0
    assert res["latency_ms"] >= 0.0


def test_wm_imagine_offline_awpredict_hierarchical_and_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit offline mode dispatches macro_stride>1 to H-JEPA and num_slots>=2 to Slot-JEPA."""
    pytest.importorskip("awpredict", reason="awpredict is an optional cognition brick")
    pytest.importorskip("torch", reason="offline awpredict JEPA engine requires torch")
    monkeypatch.setenv("AITHER_OFFLINE", "1")

    res_h = wm_tools.wm_imagine(
        state=[0.1] * 8,
        action_seqs=[[[0.5, 0.5, 0.0, 0.0]], [[-0.5, -0.5, 0.0, 0.0]]],
        horizon=3,
        risk="expected",
        macro_stride=4,
        domain="hier-test",
    )
    assert res_h["ok"] is True, res_h
    assert res_h["plane"] == "offline_awpredict"
    assert res_h["engine"] == "HierarchicalJEPAWorldModel"
    assert res_h["effective_horizon"] == 12
    assert len(res_h["scores"]) == 2

    res_s = wm_tools.wm_imagine(
        state=[0.1] * 16,
        action_seqs=[[[0.5, 0.2, 0.0, 0.0]], [[-0.5, -0.2, 0.0, 0.0]]],
        horizon=2,
        risk="cvar",
        num_slots=4,
        domain="slot-test",
    )
    assert res_s["ok"] is True, res_s
    assert res_s["plane"] == "offline_awpredict"
    assert res_s["engine"] == "SlotJEPAWorldModel"
    assert len(res_s["scores"]) == 2


# ── 4. Training/journal plane backward compatibility tests ──────────────────


def test_training_plane_observe_surprise_status_http_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """wm_observe, wm_surprise, wm_status route cleanly to AITHER_WORLD_MODEL_URL."""
    with _ephemeral_training_wm_server(expected_token="test-wm-token") as (url, calls):
        monkeypatch.setenv("AITHER_WORLD_MODEL_URL", url)
        monkeypatch.setenv("AITHER_WM_INTERNAL_TOKEN", "test-wm-token")

        obs_res = wm_tools.wm_observe("s0", "act_a", "s1", reward=1.0, done=False, domain="ops")
        assert obs_res["ok"] is True
        assert obs_res["transitions_buffered"] == 1

        surp_res = wm_tools.wm_surprise(
            [{"id": "t1", "obs": "s0", "action": "act_a", "next_obs": "s1"}],
            domain="ops",
        )
        assert surp_res["ok"] is True
        assert surp_res["surprises"]["t1"] == pytest.approx(0.12)

        stat_res = wm_tools.wm_status()
        assert stat_res["ok"] is True
        assert stat_res["mode"] == "neural"
        assert stat_res["transition_count"] == 1
        assert stat_res["plane"] == "training"
        assert len(stat_res["fast_plane_urls"]) == 2
        assert len(calls) == 2


def test_training_plane_offline_backward_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Offline wm_observe / wm_surprise / wm_status stay backward compatible."""
    monkeypatch.setenv("AITHER_OFFLINE", "1")
    obs_res = wm_tools.wm_observe("st_a", "step", "st_b", reward=0.5, done=False)
    assert obs_res["ok"] is True
    assert obs_res["transitions_buffered"] >= 1

    surp_res = wm_tools.wm_surprise(
        [
            {"id": "seen", "obs": "st_a", "action": "step", "next_obs": "st_b"},
            {"id": "unseen", "obs": "never_seen_xyz", "action": "nope", "next_obs": "z"},
        ]
    )
    assert surp_res["ok"] is True
    assert surp_res["surprises"]["seen"] is not None
    assert surp_res["surprises"]["unseen"] is None

    stat_res = wm_tools.wm_status()
    assert stat_res["ok"] is True
    assert stat_res["plane"] == "offline"
    assert stat_res["mode"] in ("tabular", "hybrid", "neural")


# ── 5. wm_hypothesize Bayesian VoI tests ────────────────────────────────────


def test_wm_hypothesize_selects_highest_voi_probe_and_updates_posterior() -> None:
    """wm_hypothesize falsifies contradicting hypotheses and picks max-VoI probe."""
    hypotheses = [
        {
            "id": "h_linear",
            "description": "probe_split returns up",
            "prior": 1.0,
            "predictions": {
                "probe_common": "ok",
                "probe_split": "up",
            },
        },
        {
            "id": "h_inverted",
            "description": "probe_split returns down",
            "prior": 1.0,
            "predictions": {
                "probe_common": "ok",
                "probe_split": "down",
            },
        },
        {
            "id": "h_noop",
            "description": "always returns fail",
            "prior": 1.0,
            "predictions": {
                "probe_common": "fail",
                "probe_split": "fail",
            },
        },
    ]

    # Step 1: observe probe_common -> "ok" (falsifies h_noop; h_linear & h_inverted tie)
    res1 = wm_tools.wm_hypothesize(
        observations=[{"state": "s0", "action": "probe_common", "next_state": "ok"}],
        hypotheses=hypotheses,
        candidate_probes=["probe_common", "probe_split"],
    )
    assert res1["ok"] is True
    assert "JEPAHypothesisPlanner" in res1["backend"]
    assert "h_noop" in res1["falsified"]
    assert set(res1["surviving"]) == {"h_linear", "h_inverted"}
    assert res1["posterior"]["h_linear"] == pytest.approx(0.5, abs=1e-2)
    assert res1["posterior"]["h_inverted"] == pytest.approx(0.5, abs=1e-2)
    assert res1["best_probe"] == "probe_split"
    assert res1["best_probe_idx"] == 1
    assert res1["best_voi"] == pytest.approx(1.0, abs=1e-3)

    # Step 2: execute the chosen probe_split and observe "down" -> converges to h_inverted
    res2 = wm_tools.wm_hypothesize(
        observations=[
            {"state": "s0", "action": "probe_common", "next_state": "ok"},
            {"state": "s0", "action": "probe_split", "next_state": "down"},
        ],
        hypotheses=hypotheses,
        candidate_probes=["probe_common", "probe_split"],
    )
    assert res2["ok"] is True
    assert res2["map_hypothesis"] == "h_inverted"
    assert res2["map_posterior"] > 0.99
    assert res2["surviving"] == ["h_inverted"]
    assert set(res2["falsified"]) == {"h_linear", "h_noop"}
    assert res2["best_voi"] == pytest.approx(0.0, abs=1e-6)


def test_wm_hypothesize_respects_probe_cost_and_callable_hypotheses() -> None:
    """Supports CausalHypothesis callables and subtracts probe cost from VoI."""
    from awpredict.core.hypothesis_planner import CausalHypothesis

    hyps = [
        CausalHypothesis("h_plus", "s + a", lambda s, a: s + a, prior=1.0),
        CausalHypothesis("h_minus", "s - a", lambda s, a: s - a, prior=1.0),
    ]
    probes = [
        {"state": 5, "action": 1, "cost": 0.6, "label": "expensive_split"},
        {"state": 5, "action": 2, "cost": 0.1, "label": "cheap_split"},
        {"state": 5, "action": 0, "cost": 0.0, "label": "zero_info"},
    ]
    res = wm_tools.wm_hypothesize(observations=[], hypotheses=hyps, candidate_probes=probes)
    assert res["ok"] is True
    assert res["best_probe"]["label"] == "cheap_split"
    assert res["best_voi"] == pytest.approx(0.9, abs=1e-3)


# ── 6. wm_enroll_check & safe_explore v2 tests ──────────────────────────────


def test_wm_enroll_check_gates_unproven_and_unlocks_proven(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """wm_enroll_check gates unproven environments and unlocks after enrollment proof."""
    proof_file = tmp_path / "sandbox_proofs.json"
    monkeypatch.setenv("ADK_SANDBOX_PROOF_PATH", str(proof_file))
    monkeypatch.setenv("AITHER_OFFLINE", "1")

    # 1. Unproven environment blocks mutating tool when require_proven=True
    verdict_blocked = wm_tools.wm_enroll_check("cursor_v2_env", require_proven=True)
    assert verdict_blocked["ok"] is True
    assert verdict_blocked["env_name"] == "cursor_v2_env"
    assert verdict_blocked["proven"] is False
    assert verdict_blocked["ready"] is False
    assert "not sandbox-proven" in verdict_blocked["reason"].lower()

    # 2. Same unproven environment permitted when require_proven=False
    verdict_soft = wm_tools.wm_enroll_check("cursor_v2_env", require_proven=False)
    assert verdict_soft["ok"] is True
    assert verdict_soft["proven"] is False
    assert verdict_soft["ready"] is True

    # 3. Enroll CursorWorldAdapter and verify gate unlocks
    enroll_out = ee.env_enroll(
        "adk.packs.world_model.safe_explore:CursorWorldAdapter",
        adapter_kwargs={"grid_size": 12},
        episodes=10,
        budget=30,
        name="cursor_v2_env",
    )
    assert enroll_out["ok"] is True
    assert enroll_out["proven"] is True
    assert proof_file.exists()

    verdict_open = wm_tools.wm_enroll_check("cursor_v2_env", require_proven=True)
    assert verdict_open["ok"] is True
    assert verdict_open["proven"] is True
    assert verdict_open["ready"] is True
    assert "sandbox-proven" in verdict_open["reason"].lower()

    # 4. Invalid env_name fails soft
    bad = wm_tools.wm_enroll_check("", require_proven=True)
    assert bad["ok"] is False
    assert bad["ready"] is False


def test_safe_explore_with_wm_imagine_cvar_pruning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """safe_explore.explore prunes catastrophic actions via wm_imagine_fn."""
    monkeypatch.setenv("AITHER_OFFLINE", "1")
    executed_actions: List[int] = []

    class _TrackedAdapter(safe_explore.CursorWorldAdapter):
        def step(self, action: int) -> Tuple[str, float, bool, Dict[str, Any]]:
            executed_actions.append(int(action))
            return super().step(action)

    def _risk_oracle(
        state: Any,
        action_seqs: List[List[int]],
        horizon: int = 1,
        risk: str = "cvar",
        cvar_alpha: float = 0.25,
        domain: str = "sandbox",
    ) -> Dict[str, Any]:
        # Actions 0 and 1 have catastrophic CVaR (-10.0); actions 2..6 are safe (+1.0)
        scores = [-10.0 if seq[0] in (0, 1) else 1.0 for seq in action_seqs]
        return {
            "ok": True,
            "best_idx": 2,
            "scores": scores,
            "cvar_score": 1.0,
            "surprise": 0.05,
            "latency_ms": 0.1,
            "plane": "fast",
        }

    adapter = _TrackedAdapter(grid_size=8)
    out = safe_explore.explore(
        adapter=adapter,
        budget=15,
        epsilon=0.5,
        wm_observe_fn=wm_tools.wm_observe,
        wm_imagine_fn=_risk_oracle,
        min_cvar_score=0.0,
    )
    assert out["degraded"] is False
    assert out["steps"] == 15
    assert out["pruned_actions"] == 30  # 2 risky actions pruned on every step
    assert 0 not in executed_actions
    assert 1 not in executed_actions
