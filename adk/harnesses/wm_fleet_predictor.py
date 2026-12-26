"""World Models v2 fleet lookahead predictor and causal diagnostic probe planner.

Designed for ``fleet_ops`` / ``daemon.py`` (2–5 min OOM & stall lookahead over
live host telemetry) and ``awsh_solve`` / CI triage (active VoI diagnostic
probe selection via ``awpredict``'s causal hypothesis planner).

All heavy dependencies (``awpredict``, ``torch``, ``numpy``, ``fastapi``) are
lazily imported so importing this module keeps ``awdk`` startup fast and clean.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

try:
    from adk.harnesses import wm_hooks as _wm_hooks
except ImportError:
    import importlib.util as _ilu

    _sibling = Path(__file__).with_name("wm_hooks.py")
    _spec = _ilu.spec_from_file_location("wm_hooks", _sibling)
    if _spec is None or _spec.loader is None:
        raise ImportError(f"cannot locate sibling wm_hooks.py at {_sibling}")
    _wm_hooks = _ilu.module_from_spec(_spec)
    sys.modules.setdefault("wm_hooks", _wm_hooks)
    _spec.loader.exec_module(_wm_hooks)


TELEMETRY_FIELDS: tuple[str, ...] = (
    "vram_free_mb",
    "active_slots",
    "gpu_util_pct",
    "p95_latency_ms",
    "error_rate",
    "loop_repeats",
)

DEFAULT_LATENT_DIM = 32
DEFAULT_ACTION_DIM = 8
DEFAULT_LOOKAHEAD_MIN = 3.0
MIN_LOOKAHEAD_MIN = 2.0
MAX_LOOKAHEAD_MIN = 5.0

_BG_DAEMONS_VRAM = (
    "slumber_wm_cartridge",
    "comfyui_idle_cache",
    "media_forge_warmup",
)
_BG_DAEMONS_STALL = (
    "bg_codegraph_indexer",
    "transcript_compactor",
)


def _finite_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        out = float(val)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _sigmoid(x: float) -> float:
    clamped = max(-30.0, min(30.0, float(x)))
    return 1.0 / (1.0 + math.exp(-clamped))


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, float(x)))


def encode_host_telemetry(
    telemetry: Mapping[str, Any],
    *,
    latent_dim: int = DEFAULT_LATENT_DIM,
) -> list[float]:
    """Encode live host telemetry into a fixed ``latent_dim`` feature vector.

    Primary fields encoded:
      - ``vram_free_mb`` (with optional ``vram_total_mb``; defaults to 24576 MiB
        or 12288 MiB when ``vram_free_mb <= 12288`` and laptop/media role)
      - ``active_slots`` (normalized against optional ``max_slots``, default 8)
      - ``gpu_util_pct`` (0..100 -> 0..1)
      - ``p95_latency_ms`` (normalized against 5000 ms ceiling + log scale)
      - ``error_rate`` (0..1)
      - ``loop_repeats`` (normalized against 10 repeats)
    """
    dim = max(8, int(latent_dim))
    vram_free_mb = max(0.0, _finite_float(telemetry.get("vram_free_mb"), 8192.0))
    vram_total_raw = telemetry.get("vram_total_mb")
    if vram_total_raw is not None:
        vram_total_mb = max(1024.0, _finite_float(vram_total_raw, 24576.0))
    else:
        role = str(telemetry.get("role") or telemetry.get("host") or "").lower()
        vram_total_mb = (
            12288.0 if any(k in role for k in ("laptop", "media", "5070", "mobile", "12g")) else 24576.0
        )
    vram_total_mb = max(vram_total_mb, vram_free_mb, 1024.0)

    active_slots = max(0.0, _finite_float(telemetry.get("active_slots"), 0.0))
    max_slots = max(1.0, _finite_float(telemetry.get("max_slots"), 8.0))
    gpu_util_pct = max(0.0, min(100.0, _finite_float(telemetry.get("gpu_util_pct"), 0.0)))
    p95_latency_ms = max(0.0, _finite_float(telemetry.get("p95_latency_ms"), 0.0))
    error_rate = _clamp01(_finite_float(telemetry.get("error_rate"), 0.0))
    loop_repeats = max(0.0, _finite_float(telemetry.get("loop_repeats"), 0.0))

    vram_free_ratio = _clamp01(vram_free_mb / vram_total_mb)
    vram_pressure = _clamp01(1.0 - vram_free_ratio)
    slot_pressure = _clamp01(active_slots / max_slots)
    gpu_util = _clamp01(gpu_util_pct / 100.0)
    p95_norm = _clamp01(p95_latency_ms / 5000.0)
    p95_log = _clamp01(math.log1p(p95_latency_ms) / math.log1p(15000.0))
    loop_norm = _clamp01(loop_repeats / 10.0)

    # Low-VRAM absolute cliff indicator (< 1536 MiB free is acute OOM zone on any GPU)
    vram_cliff = _clamp01((1536.0 - vram_free_mb) / 1536.0) if vram_free_mb < 1536.0 else 0.0

    # Named feature slots (16 physical + interaction signals)
    core = [
        vram_free_ratio,
        vram_pressure,
        vram_cliff,
        slot_pressure,
        gpu_util,
        p95_norm,
        p95_log,
        error_rate,
        loop_norm,
        # Interaction stress features for latent dynamics models
        vram_pressure * gpu_util,
        vram_pressure * slot_pressure,
        vram_cliff * max(gpu_util, slot_pressure),
        slot_pressure * p95_norm,
        error_rate * p95_norm,
        loop_norm * (0.5 + 0.5 * p95_norm),
        max(vram_pressure, slot_pressure, error_rate, loop_norm),
    ]

    host_tag = str(telemetry.get("host") or telemetry.get("node") or "local")
    host_hash = hashlib.sha256(host_tag.encode("utf-8")).digest()

    vec = [0.0] * dim
    for i in range(min(dim, len(core))):
        vec[i] = round(core[i], 6)
    for i in range(len(core), dim):
        # Deterministic host-context & scaled pressure projections in remaining slots
        hb = (host_hash[(i - len(core)) % len(host_hash)] / 255.0) * 0.25
        base_sig = core[i % len(core)]
        vec[i] = round(_clamp01(base_sig * 0.75 + hb), 6)
    return vec


def _baseline_risk_from_telemetry(
    telemetry: Mapping[str, Any],
) -> tuple[float, float, dict[str, float]]:
    """Compute physical OOM and stall baseline signals directly from telemetry."""
    vram_free_mb = max(0.0, _finite_float(telemetry.get("vram_free_mb"), 8192.0))
    vram_total_mb = max(
        vram_free_mb,
        _finite_float(
            telemetry.get("vram_total_mb"), 12288.0 if vram_free_mb <= 12288.0 else 24576.0
        ),
        1024.0,
    )
    active_slots = max(0.0, _finite_float(telemetry.get("active_slots"), 0.0))
    max_slots = max(1.0, _finite_float(telemetry.get("max_slots"), 8.0))
    gpu_util = _clamp01(_finite_float(telemetry.get("gpu_util_pct"), 0.0) / 100.0)
    p95_ms = max(0.0, _finite_float(telemetry.get("p95_latency_ms"), 0.0))
    error_rate = _clamp01(_finite_float(telemetry.get("error_rate"), 0.0))
    loop_repeats = max(0.0, _finite_float(telemetry.get("loop_repeats"), 0.0))

    vram_pressure = _clamp01(1.0 - (vram_free_mb / vram_total_mb))
    vram_cliff = _clamp01((2048.0 - vram_free_mb) / 2048.0) if vram_free_mb < 2048.0 else 0.0
    slot_pressure = _clamp01(active_slots / max_slots)
    p95_pressure = _clamp01(p95_ms / 4000.0)
    loop_pressure = _clamp01(loop_repeats / 6.0)

    oom_logit = -3.2 + 3.0 * vram_pressure + 2.8 * vram_cliff + 1.3 * gpu_util + 1.1 * slot_pressure
    stall_logit = (
        -3.1
        + 2.4 * p95_pressure
        + 2.6 * error_rate
        + 2.5 * loop_pressure
        + 1.2 * slot_pressure
        + 0.6 * gpu_util
    )
    return (
        _sigmoid(oom_logit),
        _sigmoid(stall_logit),
        {
            "vram_pressure": round(vram_pressure, 4),
            "vram_cliff": round(vram_cliff, 4),
            "slot_pressure": round(slot_pressure, 4),
            "p95_pressure": round(p95_pressure, 4),
            "loop_pressure": round(loop_pressure, 4),
            "error_rate": round(error_rate, 4),
            "gpu_util": round(gpu_util, 4),
        },
    )


def _select_best_peer(
    current_host: str,
    peers: Optional[Sequence[Mapping[str, Any]]],
) -> Optional[dict[str, Any]]:
    """Pick the healthiest peer host for failover routing."""
    if not peers:
        return None
    best: Optional[tuple[float, Mapping[str, Any]]] = None
    for peer in peers:
        if not isinstance(peer, Mapping):
            continue
        name = str(peer.get("host") or peer.get("node") or peer.get("name") or "").strip()
        if not name or name == current_host:
            continue
        if peer.get("online") is False or peer.get("healthy") is False:
            continue
        vram_free = max(0.0, _finite_float(peer.get("vram_free_mb"), 0.0))
        gpu_util = _clamp01(_finite_float(peer.get("gpu_util_pct"), 50.0) / 100.0)
        err = _clamp01(_finite_float(peer.get("error_rate"), 0.0))
        slots = max(0.0, _finite_float(peer.get("active_slots"), 0.0))
        score = (vram_free / 1024.0) - (4.0 * gpu_util) - (8.0 * err) - (0.5 * slots)
        if best is None or score > best[0]:
            best = (score, peer)
    if best is None:
        return None
    score, chosen = best
    return {
        "target_peer": str(chosen.get("host") or chosen.get("node") or chosen.get("name")),
        "peer_vram_free_mb": _finite_float(chosen.get("vram_free_mb"), 0.0),
        "peer_gpu_util_pct": _finite_float(chosen.get("gpu_util_pct"), 0.0),
        "headroom_score": round(score, 3),
    }


class FleetLookaheadPredictor:
    """2–5 min OOM & stall lookahead predictor backed by AWWM v2 / ``awpredict``."""

    def __init__(
        self,
        *,
        fast_url: Optional[str] = None,
        timeout_ms: float = 250.0,
        cvar_alpha: float = 0.25,
        lookahead_minutes: float = DEFAULT_LOOKAHEAD_MIN,
        horizon: int = 4,
        num_modes: int = 4,
        num_slots: int = 4,
        latent_dim: int = DEFAULT_LATENT_DIM,
        action_dim: int = DEFAULT_ACTION_DIM,
        allow_local_awpredict: bool = True,
        local_model: Any = None,
    ) -> None:
        raw_url = fast_url or os.environ.get("AITHER_WM_FAST_URL") or _wm_hooks.DEFAULT_WM_FAST_URL
        self.fast_url = _wm_hooks.normalize_fast_rollout_url(raw_url)
        self.timeout_ms = max(1.0, float(timeout_ms))
        self.cvar_alpha = max(0.01, min(1.0, float(cvar_alpha)))
        self.lookahead_minutes = max(
            MIN_LOOKAHEAD_MIN, min(MAX_LOOKAHEAD_MIN, float(lookahead_minutes))
        )
        self.horizon = max(1, min(20, int(horizon)))
        self.num_modes = max(1, int(num_modes))
        self.latent_dim = max(8, int(latent_dim))
        self.action_dim = max(1, int(action_dim))
        self.num_slots = (
            int(num_slots) if int(num_slots) > 0 and self.latent_dim % int(num_slots) == 0 else None
        )
        self.allow_local_awpredict = bool(allow_local_awpredict)
        self.local_model = local_model

    def _query_local_awpredict(
        self,
        feature_vec: list[float],
        pressure_actions: list[float],
    ) -> tuple[bool, Optional[dict[str, float]], str]:
        """Optional lazy ``awpredict`` local world-model evaluation."""
        model = self.local_model
        if model is None:
            return False, None, "no_local_model"
        if not getattr(model, "ok", False):
            return False, None, "local_model_not_ready"
        try:
            z = model.encode(feature_vec)
            if z is None:
                return False, None, "encode_returned_none"
            if hasattr(model, "predict_distribution"):
                dist = model.predict_distribution(z, pressure_actions)
                if isinstance(dist, Mapping):
                    rewards = _wm_hooks._flatten_floats(dist.get("rewards") or dist.get("reward"))
                    hazards = _wm_hooks._flatten_floats(dist.get("hazards") or dist.get("hazard"))
                    cvar_val = _wm_hooks.compute_cvar(rewards, self.cvar_alpha) if rewards else 0.0
                    hazard_val = max(hazards) if hazards else 0.0
                    return (
                        True,
                        {
                            "cvar_score": round(cvar_val, 6),
                            "ood_surprise": round(hazard_val, 6),
                            "done_prob_max": round(_clamp01(hazard_val), 6),
                        },
                        "awpredict_local",
                    )
            z_next = model.predict(z, pressure_actions)
            if z_next is None:
                return False, None, "predict_returned_none"
            z_list = _wm_hooks._flatten_floats(
                z.detach().cpu().tolist() if hasattr(z, "detach") else z
            )
            zn_list = _wm_hooks._flatten_floats(
                z_next.detach().cpu().tolist() if hasattr(z_next, "detach") else z_next
            )
            drift = (
                math.sqrt(sum((a - b) ** 2 for a, b in zip(z_list, zn_list)))
                if len(z_list) == len(zn_list) and z_list
                else 0.0
            )
            return (
                True,
                {
                    "cvar_score": round(-drift, 6),
                    "ood_surprise": round(drift, 6),
                    "done_prob_max": round(_clamp01(drift / 3.0), 6),
                },
                "awpredict_local",
            )
        except Exception as exc:  # noqa: BLE001 -- degrade explicitly with error string
            return False, None, f"{type(exc).__name__}: {exc}"

    def predict(
        self,
        telemetry: Mapping[str, Any],
        *,
        peers: Optional[Sequence[Mapping[str, Any]]] = None,
        lookahead_minutes: Optional[float] = None,
        emit_alert_card: bool = False,
        surprise_ledger_path: Optional[Path] = None,
    ) -> dict[str, Any]:
        """Predict 2–5 min OOM/stall probabilities and concrete routing/quiesce actions."""
        t0 = time.perf_counter()
        host = str(telemetry.get("host") or telemetry.get("node") or "local")
        horizon_min = max(
            MIN_LOOKAHEAD_MIN,
            min(
                MAX_LOOKAHEAD_MIN,
                float(
                    lookahead_minutes if lookahead_minutes is not None else self.lookahead_minutes
                ),
            ),
        )
        macro_stride = max(1, int(round(horizon_min * 5.0)))  # 10..25 macro ticks -> 2..5 min

        feature_vec = encode_host_telemetry(telemetry, latent_dim=self.latent_dim)
        base_oom, base_stall, components = _baseline_risk_from_telemetry(telemetry)

        # Build AWWM v2 multi-mode rollout request (batch = num_modes for 1 candidate with K modes)
        batch = self.num_modes
        z_init: list[list[float]] = []
        actions: list[list[list[float]]] = []
        base_act = [
            round(components["vram_pressure"], 6),
            round(components["slot_pressure"], 6),
            round(components["gpu_util"], 6),
            round(components["p95_pressure"], 6),
            round(components["error_rate"], 6),
            round(components["loop_pressure"], 6),
            round(horizon_min / MAX_LOOKAHEAD_MIN, 6),
            round(components["vram_cliff"], 6),
        ]
        while len(base_act) < self.action_dim:
            base_act.append(0.0)
        base_act = base_act[: self.action_dim]

        for b in range(batch):
            jitter = ((b - (batch - 1) / 2.0) / max(1.0, float(batch))) * 0.1
            z_init.append([round(_clamp01(v + jitter), 6) for v in feature_vec])
            seq: list[list[float]] = []
            for h in range(self.horizon):
                growth = 1.0 + 0.08 * h
                seq.append([round(min(1.0, max(-1.0, a * growth + jitter)), 6) for a in base_act])
            actions.append(seq)

        req_payload: dict[str, Any] = {
            "batch": batch,
            "horizon": self.horizon,
            "z_init": z_init,
            "actions": actions,
            "risk_mode": "cvar",
            "risk": "cvar",
            "cvar_alpha": self.cvar_alpha,
            "num_modes": self.num_modes,
            "macro_stride": macro_stride,
            "gamma": 0.99,
        }
        if self.num_slots is not None:
            req_payload["num_slots"] = self.num_slots

        ok, resp_data, http_ms, err_info = _wm_hooks._post_json_fast(
            self.fast_url,
            req_payload,
            timeout_s=self.timeout_ms / 1000.0,
        )

        plane = "awwm_v2"
        fast_plane_error: Optional[str] = None
        if ok:
            metrics = _wm_hooks.extract_rollout_metrics(resp_data, cvar_alpha=self.cvar_alpha)
        else:
            fast_plane_error = str((err_info or {}).get("error") or "fast plane unreachable")
            local_ok, local_metrics, local_reason = (
                self._query_local_awpredict(feature_vec, base_act)
                if self.allow_local_awpredict
                else (False, None, "local_disabled")
            )
            if local_ok and local_metrics is not None:
                plane = local_reason
                metrics = local_metrics
            else:
                plane = "telemetry_fallback"
                metrics = {
                    "cvar_score": round(-(max(base_oom, base_stall)), 6),
                    "ood_surprise": round(abs(base_oom - base_stall), 6),
                    "done_prob_max": round(max(base_oom, base_stall), 6),
                }

        cvar_score = float(metrics["cvar_score"])
        uncertainty = float(metrics["ood_surprise"])
        done_prob_max = float(metrics["done_prob_max"])

        # Combine AWWM v2 risk tail (negative CVaR / high done_prob) with telemetry pressure
        horizon_scale = 0.85 + 0.15 * (
            (horizon_min - MIN_LOOKAHEAD_MIN) / (MAX_LOOKAHEAD_MIN - MIN_LOOKAHEAD_MIN)
        )
        wm_risk_tail = _clamp01(_sigmoid((-cvar_score - 0.15) * 2.0) * 0.65 + done_prob_max * 0.35)
        if plane == "awwm_v2":
            oom_prob = _clamp01((0.65 * base_oom + 0.35 * wm_risk_tail) * horizon_scale)
            stall_prob = _clamp01((0.65 * base_stall + 0.35 * wm_risk_tail) * horizon_scale)
            # If the world model explicitly flags catastrophic tail (cvar < -0.75), lift risk floor
            if cvar_score < -0.75:
                oom_prob = max(oom_prob, _clamp01(0.55 + 0.35 * components["vram_pressure"]))
                stall_prob = max(
                    stall_prob,
                    _clamp01(
                        0.55 + 0.35 * max(components["p95_pressure"], components["error_rate"])
                    ),
                )
        else:
            oom_prob = _clamp01(base_oom * horizon_scale)
            stall_prob = _clamp01(base_stall * horizon_scale)

        oom_prob = round(oom_prob, 4)
        stall_prob = round(stall_prob, 4)
        max_risk = max(oom_prob, stall_prob)

        # Concrete routing / quiesce / alert_card recommendations
        route_to_peer: Optional[dict[str, Any]] = None
        if oom_prob >= 0.55 or stall_prob >= 0.55:
            best_peer = _select_best_peer(host, peers)
            if best_peer is not None:
                route_to_peer = {
                    **best_peer,
                    "from_host": host,
                    "reason": (
                        f"lookahead {horizon_min:.1f}m risk elevated "
                        f"(oom_prob={oom_prob:.2f}, stall_prob={stall_prob:.2f}, "
                        f"cvar={cvar_score:.2f})"
                    ),
                }
            else:
                route_to_peer = {
                    "target_peer": "standby_peer",
                    "from_host": host,
                    "reason": (
                        f"lookahead {horizon_min:.1f}m risk elevated; "
                        f"no healthy peer metadata supplied "
                        f"(oom_prob={oom_prob:.2f}, stall_prob={stall_prob:.2f})"
                    ),
                }

        quiesce_bg_daemons: list[str] = []
        if oom_prob >= 0.50:
            quiesce_bg_daemons.extend(_BG_DAEMONS_VRAM)
        if stall_prob >= 0.55:
            for d in _BG_DAEMONS_STALL:
                if d not in quiesce_bg_daemons:
                    quiesce_bg_daemons.append(d)

        alert_card: Optional[dict[str, Any]] = None
        surprise_event: Optional[dict[str, Any]] = None
        if max_risk >= 0.70 or cvar_score < -0.65:
            alert_card, surprise_event = _wm_hooks.build_wm_decision_card(
                tool_name="fleet_lookahead",
                category="oom_risk" if oom_prob >= stall_prob else "stall_risk",
                cvar_score=cvar_score,
                ood_surprise=max(uncertainty, max_risk * 3.0),
                risk_threshold=-0.5,
                surprise_threshold=1.5,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                producer="system_world",
                domain="fleet_ops",
                subject=f"host:{host}",
            )
            alert_card["recommendations"] = {
                "route_to_peer": route_to_peer,
                "quiesce_bg_daemons": list(quiesce_bg_daemons),
            }
            if emit_alert_card:
                _wm_hooks.record_wm_card(alert_card)
                _wm_hooks._append_surprise_ledger(
                    surprise_event,
                    ledger_override=surprise_ledger_path,
                )

        actions_list: list[dict[str, Any]] = []
        if route_to_peer is not None:
            actions_list.append({"action": "route_to_peer", **route_to_peer})
        if quiesce_bg_daemons:
            actions_list.append(
                {"action": "quiesce_bg_daemons", "daemons": list(quiesce_bg_daemons)}
            )
        if alert_card is not None:
            actions_list.append(
                {
                    "action": "alert_card",
                    "card_id": alert_card["id"],
                    "urgency": alert_card["urgency"],
                }
            )

        total_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        out: dict[str, Any] = {
            "host": host,
            "lookahead_minutes": horizon_min,
            "macro_stride": macro_stride,
            "oom_prob": oom_prob,
            "stall_prob": stall_prob,
            "cvar_score": round(cvar_score, 6),
            "uncertainty": round(uncertainty, 6),
            "done_prob_max": round(done_prob_max, 6),
            "plane": plane,
            "latency_ms": total_ms,
            "http_latency_ms": round(http_ms, 3),
            "feature_vector": feature_vec,
            "telemetry_pressure": components,
            "route_to_peer": route_to_peer,
            "quiesce_bg_daemons": quiesce_bg_daemons,
            "alert_card": alert_card,
            "recommendations": {
                "route_to_peer": route_to_peer,
                "quiesce_bg_daemons": quiesce_bg_daemons,
                "alert_card": alert_card,
            },
            "actions": actions_list,
        }
        if fast_plane_error is not None:
            out["fast_plane_error"] = fast_plane_error
        if surprise_event is not None:
            out["surprise_event"] = surprise_event
        return out


def predict_fleet_lookahead(
    telemetry: Mapping[str, Any],
    *,
    fast_url: Optional[str] = None,
    peers: Optional[Sequence[Mapping[str, Any]]] = None,
    lookahead_minutes: float = DEFAULT_LOOKAHEAD_MIN,
    timeout_ms: float = 250.0,
    cvar_alpha: float = 0.25,
    emit_alert_card: bool = False,
    surprise_ledger_path: Optional[Path] = None,
    local_model: Any = None,
) -> dict[str, Any]:
    """One-shot functional wrapper around :class:`FleetLookaheadPredictor`."""
    predictor = FleetLookaheadPredictor(
        fast_url=fast_url,
        timeout_ms=timeout_ms,
        cvar_alpha=cvar_alpha,
        lookahead_minutes=lookahead_minutes,
        local_model=local_model,
    )
    return predictor.predict(
        telemetry,
        peers=peers,
        lookahead_minutes=lookahead_minutes,
        emit_alert_card=emit_alert_card,
        surprise_ledger_path=surprise_ledger_path,
    )


# ------------------------------------ CausalHypothesisPlanner / awsh_solve mode


def _load_hypothesis_planner_classes() -> tuple[Optional[type], Optional[type], str]:
    """Lazily import Track 4 ``CausalHypothesisPlanner`` / ``JEPAHypothesisPlanner``."""
    for mod_name in ("awpredict.hypothesis_planner", "awpredict.core.hypothesis_planner"):
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        planner_cls = getattr(mod, "CausalHypothesisPlanner", None) or getattr(
            mod, "JEPAHypothesisPlanner", None
        )
        hyp_cls = getattr(mod, "CausalHypothesis", None)
        if planner_cls is not None and hyp_cls is not None:
            return planner_cls, hyp_cls, f"{mod_name}.{planner_cls.__name__}"
    return None, None, "stdlib_bayesian_voi"


def _normalize_probe(probe: Any, idx: int) -> tuple[str, dict[str, Any]]:
    if isinstance(probe, Mapping):
        pid = str(probe.get("id") or probe.get("name") or probe.get("command") or f"probe_{idx}")
        meta = dict(probe)
        meta.setdefault("id", pid)
        return pid, meta
    pid = str(probe)
    return pid, {"id": pid}


def _extract_trace_context(failure_trace: Any) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """Parse ``failure_trace`` into ``(trace_text, observed_transitions, state_ctx)``."""
    transitions: list[dict[str, Any]] = []
    state_ctx: dict[str, Any] = {}
    if isinstance(failure_trace, str):
        return failure_trace, transitions, {"trace": failure_trace}
    if isinstance(failure_trace, Mapping):
        state_ctx = dict(failure_trace)
        obs_probes = failure_trace.get("observed_probes")
        if isinstance(obs_probes, Mapping):
            for p_id, outcome in obs_probes.items():
                transitions.append({"state": state_ctx, "action": str(p_id), "next_state": outcome})
        raw_obs = failure_trace.get("observations") or failure_trace.get("transitions")
        if isinstance(raw_obs, list):
            for row in raw_obs:
                if isinstance(row, Mapping) and "action" in row and "next_state" in row:
                    transitions.append(
                        {
                            "state": row.get("state", state_ctx),
                            "action": row["action"],
                            "next_state": row["next_state"],
                        }
                    )
        trace_text = str(
            failure_trace.get("trace")
            or failure_trace.get("error")
            or failure_trace.get("stderr")
            or json.dumps(failure_trace, default=str)
        )
        return trace_text, transitions, state_ctx
    if isinstance(failure_trace, Sequence) and not isinstance(failure_trace, (bytes, bytearray)):
        parts: list[str] = []
        for item in failure_trace:
            if isinstance(item, Mapping) and "action" in item and "next_state" in item:
                transitions.append(
                    {
                        "state": item.get("state", {}),
                        "action": item["action"],
                        "next_state": item["next_state"],
                    }
                )
            else:
                parts.append(str(item))
        trace_text = "\n".join(parts)
        return trace_text, transitions, {"trace": trace_text}
    text = str(failure_trace or "")
    return text, transitions, {"trace": text}


def _build_predict_fn(hyp_spec: Mapping[str, Any]) -> Callable[[Any, Any], Any]:
    explicit = hyp_spec.get("predict_fn")
    if callable(explicit):
        return explicit
    outcomes = hyp_spec.get("expected_outcomes") or hyp_spec.get("outcomes") or {}
    if not isinstance(outcomes, Mapping):
        outcomes = {}
    default_out = hyp_spec.get("default_outcome", "inconclusive")

    def _predict(_state: Any, action: Any) -> Any:
        key = str(action)
        if key in outcomes:
            return outcomes[key]
        if action in outcomes:
            return outcomes[action]
        return default_out

    return _predict


def _trace_prior_boost(hyp_spec: Mapping[str, Any], trace_text: str) -> float:
    base_prior = max(1e-6, _finite_float(hyp_spec.get("prior"), 1.0))
    keywords = hyp_spec.get("trace_keywords") or hyp_spec.get("keywords")
    if not keywords or not trace_text:
        return base_prior
    low_trace = trace_text.lower()
    hits = sum(1 for kw in keywords if isinstance(kw, str) and kw.lower() in low_trace)
    if hits == 0:
        return base_prior * 0.5
    return base_prior * (1.0 + 0.75 * hits)


def suggest_diagnostic_probe(
    failure_trace: Any,
    hypotheses: Sequence[Any],
    probes: Sequence[Any],
    *,
    observations: Optional[Sequence[Mapping[str, Any]]] = None,
    world_model: Any = None,
    cost_weight: float = 0.0,
) -> dict[str, Any]:
    """Select the highest-VoI diagnostic probe for ``awsh_solve`` / CI triage.

    Wraps Track 4 ``CausalHypothesisPlanner`` / ``JEPAHypothesisPlanner``
    when available, with an exact stdlib Shannon-entropy Bayesian VoI fallback
    if ``awpredict`` is not installed.
    """
    if not probes:
        raise ValueError("probes must be non-empty")

    trace_text, trace_transitions, state_ctx = _extract_trace_context(failure_trace)
    all_transitions = list(trace_transitions)
    if observations:
        for obs in observations:
            if isinstance(obs, Mapping) and "action" in obs and "next_state" in obs:
                all_transitions.append(
                    {
                        "state": obs.get("state", state_ctx),
                        "action": obs["action"],
                        "next_state": obs["next_state"],
                    }
                )

    probe_pairs = [_normalize_probe(p, idx) for idx, p in enumerate(probes)]
    probe_ids = [pid for pid, _ in probe_pairs]
    probe_meta_by_id = dict(probe_pairs)

    planner_cls, hyp_cls, backend = _load_hypothesis_planner_classes()

    if planner_cls is not None and hyp_cls is not None:
        built_hyps: list[Any] = []
        for idx, h in enumerate(hypotheses):
            if isinstance(h, hyp_cls):
                built_hyps.append(h)
            elif isinstance(h, Mapping):
                hid = str(h.get("hypothesis_id") or h.get("id") or f"h_{idx}")
                desc = str(h.get("description") or h.get("summary") or hid)
                prior = _trace_prior_boost(h, trace_text)
                built_hyps.append(
                    hyp_cls(
                        hypothesis_id=hid,
                        description=desc,
                        predict_fn=_build_predict_fn(h),
                        prior=prior,
                        metadata=dict(h.get("metadata") or {}),
                    )
                )
        planner = planner_cls(hypotheses=built_hyps, world_model=world_model)
        voe_triggered = False
        for tr in all_transitions:
            obs_summary = planner.observe(
                tr["state"],
                tr["action"],
                tr["next_state"],
                update_world_model=False,
            )
            voe_triggered = voe_triggered or bool(obs_summary.get("voe_triggered", False))

        # Score each individual probe via the planner's exact VoI entropy computation
        probe_scores: list[dict[str, Any]] = []
        for pid in probe_ids:
            _, ig = planner.select_discriminating_action(state_ctx, [pid])
            meta = probe_meta_by_id[pid]
            cost = max(0.0, _finite_float(meta.get("cost"), 0.0))
            eff = float(ig) - (float(cost_weight) * cost)
            probe_scores.append(
                {
                    "probe_id": pid,
                    "info_gain_bits": round(float(ig), 6),
                    "cost": cost,
                    "effective_score": round(eff, 6),
                    "probe": meta,
                }
            )
        probe_scores.sort(
            key=lambda r: (-r["effective_score"], -r["info_gain_bits"], r["probe_id"])
        )

        if float(cost_weight) == 0.0:
            best_pid, best_ig = planner.select_discriminating_action(state_ctx, probe_ids)
            chosen_id = str(best_pid)
            chosen_ig = float(best_ig)
        else:
            chosen_id = probe_scores[0]["probe_id"]
            chosen_ig = probe_scores[0]["info_gain_bits"]

        posteriors = {h.hypothesis_id: round(float(h.posterior), 6) for h in planner.hypotheses}
        surviving = [h.hypothesis_id for h in planner.surviving_hypotheses]
        falsified = [h.hypothesis_id for h in planner.hypotheses if h.falsified]
        best_h = planner.best_hypothesis()
        return {
            "recommended_probe": probe_meta_by_id.get(chosen_id, {"id": chosen_id}),
            "recommended_probe_id": chosen_id,
            "expected_info_gain_bits": round(chosen_ig, 6),
            "probe_scores": probe_scores,
            "posteriors": posteriors,
            "surviving_hypotheses": surviving,
            "falsified_hypotheses": falsified,
            "best_hypothesis": (
                {
                    "id": best_h.hypothesis_id,
                    "description": best_h.description,
                    "posterior": round(float(best_h.posterior), 6),
                }
                if best_h is not None
                else None
            ),
            "voe_triggered": voe_triggered,
            "planner_backend": backend,
        }

    # Pure stdlib Bayesian VoI fallback (when awpredict is not installed)
    noise_eps = 1e-3
    log_match = math.log(1.0 - noise_eps)
    log_miss = math.log(noise_eps)
    norm_hyps: list[dict[str, Any]] = []
    for idx, h in enumerate(hypotheses):
        if isinstance(h, Mapping):
            hid = str(h.get("hypothesis_id") or h.get("id") or f"h_{idx}")
            desc = str(h.get("description") or h.get("summary") or hid)
            prior = _trace_prior_boost(h, trace_text)
            pred_fn = _build_predict_fn(h)
        else:
            hid = str(getattr(h, "hypothesis_id", f"h_{idx}"))
            desc = str(getattr(h, "description", hid))
            prior = max(1e-6, _finite_float(getattr(h, "prior", 1.0), 1.0))
            pred_fn = getattr(h, "predict_fn", lambda _s, _a: "inconclusive")
        ll = math.log(max(1e-12, prior))
        contradictions = 0
        for tr in all_transitions:
            try:
                pred = pred_fn(tr["state"], tr["action"])
                matched = pred == tr["next_state"]
            except Exception:  # noqa: BLE001 -- broken hypothesis loses likelihood
                matched = False
            if matched:
                ll += log_match
            else:
                contradictions += 1
                ll += log_miss
        norm_hyps.append(
            {
                "id": hid,
                "description": desc,
                "predict_fn": pred_fn,
                "ll": ll,
                "falsified": contradictions >= 1,
                "posterior": 0.0,
            }
        )

    if norm_hyps:
        max_ll = max(h["ll"] for h in norm_hyps)
        weights = [math.exp(h["ll"] - max_ll) for h in norm_hyps]
        denom = sum(weights) or 1.0
        for h, w in zip(norm_hyps, weights):
            h["posterior"] = w / denom

    alive = [h for h in norm_hyps if not h["falsified"]]
    alive.sort(key=lambda h: h["posterior"], reverse=True)
    total_p = sum(h["posterior"] for h in alive) or 1.0

    probe_scores = []
    for pid in probe_ids:
        if len(alive) <= 1:
            ig = 0.0
        else:
            mass: dict[str, float] = {}
            for h in alive:
                p = h["posterior"] / total_p
                try:
                    out_key = repr(h["predict_fn"](state_ctx, pid))
                except Exception:  # noqa: BLE001 -- isolate per-hypothesis prediction error
                    out_key = f"__err__:{h['id']}"
                mass[out_key] = mass.get(out_key, 0.0) + p
            ig = -sum(m * math.log2(m) for m in mass.values() if m > 1e-12)
        meta = probe_meta_by_id[pid]
        cost = max(0.0, _finite_float(meta.get("cost"), 0.0))
        eff = ig - (float(cost_weight) * cost)
        probe_scores.append(
            {
                "probe_id": pid,
                "info_gain_bits": round(ig, 6),
                "cost": cost,
                "effective_score": round(eff, 6),
                "probe": meta,
            }
        )
    probe_scores.sort(key=lambda r: (-r["effective_score"], -r["info_gain_bits"], r["probe_id"]))
    chosen = probe_scores[0]
    best_h = (
        alive[0] if alive else (max(norm_hyps, key=lambda h: h["posterior"]) if norm_hyps else None)
    )
    return {
        "recommended_probe": chosen["probe"],
        "recommended_probe_id": chosen["probe_id"],
        "expected_info_gain_bits": chosen["info_gain_bits"],
        "probe_scores": probe_scores,
        "posteriors": {h["id"]: round(h["posterior"], 6) for h in norm_hyps},
        "surviving_hypotheses": [h["id"] for h in alive],
        "falsified_hypotheses": [h["id"] for h in norm_hyps if h["falsified"]],
        "best_hypothesis": (
            {
                "id": best_h["id"],
                "description": best_h["description"],
                "posterior": round(best_h["posterior"], 6),
            }
            if best_h is not None
            else None
        ),
        "voe_triggered": False,
        "planner_backend": backend,
    }


# -------------------------------------------- Optional Plane-3 Ops daemon mount


def mount(app: Any, auth: Any, _require_owner: Any = None) -> None:
    """Mount World Model v2 fleet lookahead & diagnostic routes on ``daemon.py``."""
    from fastapi import Depends, HTTPException

    @app.post("/ops/fleet/wm-lookahead", dependencies=[Depends(auth)])
    def ops_fleet_wm_lookahead(body: dict[str, Any]) -> dict[str, Any]:
        telemetry = body.get("telemetry") if isinstance(body.get("telemetry"), Mapping) else body
        if not isinstance(telemetry, Mapping):
            raise HTTPException(status_code=400, detail="telemetry object is required")
        return predict_fleet_lookahead(
            telemetry,
            fast_url=body.get("fast_url"),
            peers=body.get("peers"),
            lookahead_minutes=float(body.get("lookahead_minutes", DEFAULT_LOOKAHEAD_MIN)),
            emit_alert_card=bool(body.get("emit_alert_card", False)),
        )

    @app.post("/ops/solve/diagnostic-probe", dependencies=[Depends(auth)])
    def ops_solve_diagnostic_probe(body: dict[str, Any]) -> dict[str, Any]:
        probes = body.get("probes")
        hypotheses = body.get("hypotheses") or []
        if not isinstance(probes, list) or not probes:
            raise HTTPException(status_code=400, detail="non-empty probes list is required")
        return suggest_diagnostic_probe(
            body.get("failure_trace", ""),
            hypotheses,
            probes,
            observations=body.get("observations"),
            cost_weight=float(body.get("cost_weight", 0.0)),
        )

    @app.get("/ops/wm/hooks-status", dependencies=[Depends(auth)])
    def ops_wm_hooks_status() -> dict[str, Any]:
        cfg = _wm_hooks.load_wm_hooks_config()
        return {
            "enabled": cfg.enabled,
            "wm_pretool_mode": cfg.wm_pretool_mode,
            "wm_tap_enabled": cfg.wm_tap_enabled,
            "fast_url": cfg.fast_url,
            "timeout_ms": cfg.timeout_ms,
            "cvar_alpha": cfg.cvar_alpha,
            "tap_stats": _wm_hooks.get_wm_tap_stats(),
        }


__all__ = [
    "DEFAULT_ACTION_DIM",
    "DEFAULT_LATENT_DIM",
    "DEFAULT_LOOKAHEAD_MIN",
    "FleetLookaheadPredictor",
    "MAX_LOOKAHEAD_MIN",
    "MIN_LOOKAHEAD_MIN",
    "TELEMETRY_FIELDS",
    "encode_host_telemetry",
    "mount",
    "predict_fleet_lookahead",
    "suggest_diagnostic_probe",
]
