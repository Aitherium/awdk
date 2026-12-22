"""Deliberative Spine + MoLoRA + AWWM v2 + Brier-Calibrated Halting Loop (Level 1).

Closes the overconfident-hallucination trap of naive self-refinement loops by
fusing three orthogonal uncertainty signals at every deliberation step:

1. **Linguistic / Router uncertainty** (from Spine + Token-Level MoLoRA):
   ``router_entropy`` and ``token_margin`` (optional; gracefully neutral when
   an upstream server does not expose logprobs/router telemetry).
2. **Consequence / Manifold uncertainty** (from live ``AWWM`` v2 ``/v1/worldmodel/rollout``
   via :class:`adk.wm_runtime.WorldModelRuntimeHook`):
   ``cvar_score`` (worst-alpha tail risk) and ``ood_surprise`` (off-manifold
   epistemic surprise), plus read-only Value-of-Information (VoI) probe hints.
3. **Empirical calibration** (:class:`BrierCalibrationLedger`):
   Tracks real prediction-vs-outcome Brier scores in a durable JSONL ledger
   (default ``~/.aither/deliberative_brier.jsonl``) and applies bin-shrunk
   empirical recalibration so raw model confidence cannot bluff past the halt
   gate when historical accuracy is lower.

Each iteration ``k = 1 .. max_loops`` selects one of four auditable actions:

* ``HALT_EMIT``       — high calibrated confidence + safe CVaR + low OOD surprise
* ``LOOP_VOI_PROBE``  — off-manifold OOD surprise with a read-only VoI probe available
* ``LOOP_CRITIC_LORA``— risk/uncertainty triggered; engage Critic/Ignis LoRA to falsify
* ``ABSTAIN_ESCALATE``— loop budget exhausted while still risky/off-manifold; refuse to bluff
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from adk.wm_runtime import (
    MODE_OBSERVE,
    WorldModelRuntimeConfig,
    WorldModelRuntimeHook,
    recommend_voi_probe,
)

logger = logging.getLogger("adk.deliberative_loop")

ACTION_HALT_EMIT = "HALT_EMIT"
ACTION_LOOP_VOI_PROBE = "LOOP_VOI_PROBE"
ACTION_LOOP_CRITIC_LORA = "LOOP_CRITIC_LORA"
ACTION_ABSTAIN_ESCALATE = "ABSTAIN_ESCALATE"

DEFAULT_BRIER_LEDGER_PATH = Path.home() / ".aither" / "deliberative_brier.jsonl"


def _clamp01(val: float) -> float:
    if not math.isfinite(val):
        return 0.0
    return max(0.0, min(1.0, float(val)))


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


@dataclass
class DeliberativeConfig:
    """Configuration for :class:`DeliberativeHaltController`."""

    enabled: bool = True
    max_loops: int = 3
    halt_confidence: float = 0.72
    abstain_threshold: float = 0.50
    cvar_threshold: float = -0.25
    ood_surprise_threshold: float = 1.15
    router_entropy_threshold: float = 0.70
    critic_model: str = "aitherzeal-ignis-verifier-v1"
    critic_lora: str = "aithercore/critic"
    brier_ledger_path: Path = field(default_factory=lambda: DEFAULT_BRIER_LEDGER_PATH)
    prior_strength: float = 6.0

    @classmethod
    def from_env(cls, **overrides: Any) -> "DeliberativeConfig":
        """Load settings from ``~/.aither/world-model.json`` + env vars + overrides."""
        file_cfg: Dict[str, Any] = {}
        domain_override = (os.environ.get("AWSETTINGS_WORLD_MODEL_FILE") or "").strip()
        if domain_override or os.environ.get("AITHER_TESTING") != "1":
            p = (
                Path(domain_override).expanduser()
                if domain_override
                else Path.home() / ".aither" / "world-model.json"
            )
            try:
                parsed = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    file_cfg = parsed
            except (OSError, ValueError):
                file_cfg = {}

        def _f(env_key: str, file_key: str, default: float) -> float:
            raw = os.environ.get(env_key)
            if raw is not None and raw.strip():
                try:
                    v = float(raw)
                    return v if math.isfinite(v) else default
                except ValueError:
                    return default
            if file_key in file_cfg:
                try:
                    v = float(file_cfg[file_key])
                    return v if math.isfinite(v) else default
                except (TypeError, ValueError):
                    return default
            return default

        def _i(env_key: str, file_key: str, default: int) -> int:
            raw = os.environ.get(env_key)
            if raw is not None and raw.strip():
                try:
                    return max(1, int(raw))
                except ValueError:
                    return default
            if file_key in file_cfg:
                try:
                    return max(1, int(file_cfg[file_key]))
                except (TypeError, ValueError):
                    return default
            return default

        raw_en = os.environ.get("AITHER_DELIBERATIVE_LOOP_ENABLED")
        if raw_en is None and "deliberative_enabled" in file_cfg:
            enabled = bool(file_cfg["deliberative_enabled"])
        elif raw_en is not None:
            enabled = raw_en.strip().lower() not in {"0", "false", "no", "off"}
        else:
            enabled = True

        ledger_raw = os.environ.get("AITHER_DELIBERATIVE_BRIER_PATH", "").strip()
        ledger_path = Path(ledger_raw).expanduser() if ledger_raw else DEFAULT_BRIER_LEDGER_PATH

        cfg = cls(
            enabled=enabled,
            max_loops=_i("AITHER_DELIBERATIVE_MAX_LOOPS", "deliberative_max_loops", 3),
            halt_confidence=_f(
                "AITHER_DELIBERATIVE_HALT_CONFIDENCE", "deliberative_halt_confidence", 0.72
            ),
            abstain_threshold=_f(
                "AITHER_DELIBERATIVE_ABSTAIN_THRESHOLD", "deliberative_abstain_threshold", 0.50
            ),
            cvar_threshold=_f("AITHER_DELIBERATIVE_CVAR_THRESHOLD", "risk_threshold", -0.25),
            ood_surprise_threshold=_f(
                "AITHER_DELIBERATIVE_OOD_THRESHOLD", "surprise_threshold", 1.15
            ),
            router_entropy_threshold=_f(
                "AITHER_DELIBERATIVE_ROUTER_ENTROPY", "deliberative_router_entropy", 0.70
            ),
            critic_model=os.environ.get(
                "AITHER_DELIBERATIVE_CRITIC_MODEL",
                str(file_cfg.get("deliberative_critic_model") or "aitherzeal-ignis-verifier-v1"),
            ).strip(),
            critic_lora=os.environ.get(
                "AITHER_DELIBERATIVE_CRITIC_LORA",
                str(file_cfg.get("deliberative_critic_lora") or "aithercore/critic"),
            ).strip(),
            brier_ledger_path=ledger_path,
        )
        for k, v in overrides.items():
            if hasattr(cfg, k):
                setattr(cfg, k, v)
        cfg.max_loops = max(1, int(cfg.max_loops))
        return cfg


@dataclass
class CandidateProposal:
    """Single candidate response/action emitted by one Spine + MoLoRA pass."""

    text: str
    action_tool: str = "respond"
    action_args: Dict[str, Any] = field(default_factory=dict)
    router_entropy: Optional[float] = None
    token_margin: Optional[float] = None
    self_confidence: Optional[float] = None
    model_used: str = ""
    lora_used: str = ""
    latency_ms: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class DeliberationStep:
    """Telemetry record for one loop iteration."""

    iteration: int
    action: str
    model_used: str
    lora_used: str
    raw_confidence: float
    calibrated_confidence: float
    cvar_score: float
    ood_surprise: float
    router_entropy: float
    token_margin: float
    wm_plane: str
    wm_latency_ms: float
    propose_latency_ms: float
    probe_hint: Optional[str] = None
    probe_result_preview: Optional[str] = None
    reason: str = ""
    candidate_preview: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "iteration": self.iteration,
            "action": self.action,
            "model_used": self.model_used,
            "lora_used": self.lora_used,
            "raw_confidence": round(self.raw_confidence, 4),
            "calibrated_confidence": round(self.calibrated_confidence, 4),
            "cvar_score": round(self.cvar_score, 4),
            "ood_surprise": round(self.ood_surprise, 4),
            "router_entropy": round(self.router_entropy, 4),
            "token_margin": round(self.token_margin, 4),
            "wm_plane": self.wm_plane,
            "wm_latency_ms": round(self.wm_latency_ms, 3),
            "propose_latency_ms": round(self.propose_latency_ms, 3),
            "probe_hint": self.probe_hint,
            "probe_result_preview": self.probe_result_preview,
            "reason": self.reason,
            "candidate_preview": self.candidate_preview,
        }


@dataclass
class DeliberativeOutcome:
    """Final output of :meth:`DeliberativeHaltController.run`."""

    prediction_id: str
    final_action: str
    text: str
    halted: bool
    abstained: bool
    escalate: bool
    iterations_used: int
    raw_confidence: float
    calibrated_confidence: float
    cvar_score: float
    ood_surprise: float
    brier_score: Optional[float]
    steps: List[DeliberationStep] = field(default_factory=list)
    final_proposal: Optional[CandidateProposal] = None
    escalation_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "prediction_id": self.prediction_id,
            "final_action": self.final_action,
            "halted": self.halted,
            "abstained": self.abstained,
            "escalate": self.escalate,
            "iterations_used": self.iterations_used,
            "raw_confidence": round(self.raw_confidence, 4),
            "calibrated_confidence": round(self.calibrated_confidence, 4),
            "cvar_score": round(self.cvar_score, 4),
            "ood_surprise": round(self.ood_surprise, 4),
            "brier_score": round(self.brier_score, 5) if self.brier_score is not None else None,
            "escalation_reason": self.escalation_reason,
            "steps": [s.to_dict() for s in self.steps],
        }


class BrierCalibrationLedger:
    """Durable JSONL Brier-score ledger with empirical bin-shrunk recalibration.

    Each resolved prediction ``(raw_p, outcome in {0, 1})`` updates 5 equal-width
    probability bins ``[0.0..0.2), ..., [0.8..1.0]``. When calibrating a new raw
    confidence ``p`` in bin ``b``, the calibrated estimate shrinks smoothly from
    ``p`` toward the bin's empirical hit rate ``wins / n`` with Bayesian prior
    weight ``prior_strength``::

        p_cal = (prior_strength * p + wins) / (prior_strength + n)

    This guarantees zero-data cold starts behave neutrally (``p_cal == p``),
    while chronic overconfidence in high bins is automatically pulled down to
    true observed accuracy.
    """

    NUM_BINS = 5

    def __init__(self, path: Optional[Path] = None, *, prior_strength: float = 6.0) -> None:
        self.path = Path(path) if path is not None else DEFAULT_BRIER_LEDGER_PATH
        self.prior_strength = max(1.0, float(prior_strength))
        self._lock = threading.Lock()
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._resolved: List[Tuple[float, float]] = []
        self._bin_wins: List[float] = [0.0] * self.NUM_BINS
        self._bin_counts: List[int] = [0] * self.NUM_BINS
        self._load_existing()

    @classmethod
    def _bin_index(cls, p: float) -> int:
        idx = int(_clamp01(p) * cls.NUM_BINS)
        return min(cls.NUM_BINS - 1, max(0, idx))

    def _load_existing(self) -> None:
        if not self.path.is_file():
            return
        try:
            for line in self.path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if rec.get("event") == "resolve" and "raw_confidence" in rec and "outcome" in rec:
                    p = _clamp01(float(rec["raw_confidence"]))
                    y = 1.0 if float(rec["outcome"]) >= 0.5 else 0.0
                    b = self._bin_index(p)
                    self._resolved.append((p, y))
                    self._bin_wins[b] += y
                    self._bin_counts[b] += 1
        except (OSError, ValueError) as exc:
            logger.debug("Skipping unreadable Brier ledger %s: %s", self.path, exc)

    def _append_record(self, rec: Dict[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
        except OSError as exc:
            logger.debug("Failed writing Brier ledger %s: %s", self.path, exc)

    def calibrate(self, raw_confidence: float) -> float:
        p = _clamp01(raw_confidence)
        with self._lock:
            b = self._bin_index(p)
            n = self._bin_counts[b]
            if n == 0:
                return p
            wins = self._bin_wins[b]
            return _clamp01((self.prior_strength * p + wins) / (self.prior_strength + float(n)))

    def record_prediction(
        self,
        prediction_id: str,
        raw_confidence: float,
        calibrated_confidence: float,
        *,
        domain: str = "general",
        action: str = ACTION_HALT_EMIT,
        cvar_score: float = 0.0,
        ood_surprise: float = 0.0,
    ) -> None:
        rec = {
            "event": "predict",
            "ts": time.time(),
            "prediction_id": prediction_id,
            "domain": domain,
            "action": action,
            "raw_confidence": round(_clamp01(raw_confidence), 5),
            "calibrated_confidence": round(_clamp01(calibrated_confidence), 5),
            "cvar_score": round(float(cvar_score), 5),
            "ood_surprise": round(float(ood_surprise), 5),
        }
        with self._lock:
            self._pending[prediction_id] = rec
            self._append_record(rec)

    def record_outcome(
        self, prediction_id: str, correct: bool, *, raw_confidence: Optional[float] = None
    ) -> float:
        """Resolve a prediction against ground truth and return updated Brier score."""
        y = 1.0 if correct else 0.0
        with self._lock:
            pred = self._pending.pop(prediction_id, None)
            p = _clamp01(
                float(raw_confidence)
                if raw_confidence is not None
                else float(pred["raw_confidence"])
                if pred is not None
                else 0.5
            )
            b = self._bin_index(p)
            self._resolved.append((p, y))
            self._bin_wins[b] += y
            self._bin_counts[b] += 1
            brier = self._brier_unlocked()
            self._append_record(
                {
                    "event": "resolve",
                    "ts": time.time(),
                    "prediction_id": prediction_id,
                    "raw_confidence": round(p, 5),
                    "outcome": y,
                    "squared_error": round((p - y) ** 2, 6),
                    "running_brier": round(brier, 6) if brier is not None else None,
                }
            )
            return brier if brier is not None else (p - y) ** 2

    def _brier_unlocked(self) -> Optional[float]:
        if not self._resolved:
            return None
        return sum((p - y) ** 2 for p, y in self._resolved) / float(len(self._resolved))

    def brier_score(self) -> Optional[float]:
        with self._lock:
            return self._brier_unlocked()

    def ece(self) -> Optional[float]:
        """Expected Calibration Error across the 5 bins."""
        with self._lock:
            total = len(self._resolved)
            if total == 0:
                return None
            bin_ps: List[List[float]] = [[] for _ in range(self.NUM_BINS)]
            bin_ys: List[List[float]] = [[] for _ in range(self.NUM_BINS)]
            for p, y in self._resolved:
                b = self._bin_index(p)
                bin_ps[b].append(p)
                bin_ys[b].append(y)
            err = 0.0
            for ps, ys in zip(bin_ps, bin_ys):
                if not ps:
                    continue
                avg_p = sum(ps) / len(ps)
                avg_y = sum(ys) / len(ys)
                err += (len(ps) / float(total)) * abs(avg_p - avg_y)
            return err

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            brier = self._brier_unlocked()
            return {
                "resolved_count": len(self._resolved),
                "pending_count": len(self._pending),
                "brier_score": round(brier, 5) if brier is not None else None,
                "bin_counts": list(self._bin_counts),
            }


def fuse_epistemic_confidence(
    *,
    cvar_score: float,
    ood_surprise: float,
    router_entropy: float,
    token_margin: float,
    self_confidence: Optional[float] = None,
    cvar_threshold: float = -0.25,
    ood_surprise_threshold: float = 1.15,
) -> float:
    """Fuse world-model consequence signals and linguistic certainty into [0, 1].

    Deliberately caps self-reported/token confidence when the world model flags
    high OOD surprise or severe CVaR tail risk — preventing confident bluffs.
    """
    # Map cvar_score relative to risk floor into (0, 1)
    cvar_prob = _sigmoid(2.2 * (float(cvar_score) - float(cvar_threshold)))
    # High OOD surprise decays epistemic manifold confidence smoothly
    surprise_ratio = max(0.0, float(ood_surprise)) / max(1e-6, float(ood_surprise_threshold))
    manifold_prob = math.exp(-0.95 * (surprise_ratio**1.5))

    # Linguistic certainty from MoLoRA router entropy & token margin
    router_prob = _clamp01(1.0 - max(0.0, float(router_entropy)))
    margin_prob = _clamp01(float(token_margin))
    ling_prob = 0.5 * router_prob + 0.5 * margin_prob
    if self_confidence is not None and math.isfinite(self_confidence):
        ling_prob = 0.65 * ling_prob + 0.35 * _clamp01(self_confidence)

    # Geometric-weighted fusion: world-model consequence & manifold signals carry
    # 65% weight and act as a hard multiplicative ceiling when off-manifold.
    wm_prob = 0.45 * cvar_prob + 0.55 * manifold_prob
    fused = 0.65 * wm_prob + 0.35 * ling_prob
    if surprise_ratio >= 1.0:
        fused = min(fused, manifold_prob * 0.95)
    return _clamp01(fused)


def build_falsification_prompt(
    original_prompt: str,
    candidate: CandidateProposal,
    *,
    cvar_score: float,
    ood_surprise: float,
    probe_observation: Optional[str] = None,
) -> str:
    """Construct a structured Critic/Ignis falsification directive for loop k+1."""
    parts = [
        "DELIBERATIVE VERIFICATION PASS — FALSIFY BEFORE EMITTING.",
        f"Original task: {original_prompt}",
        f"Previous candidate (tool={candidate.action_tool}):\n{candidate.text}",
        (
            f"World-Model telemetry: CVaR={cvar_score:.3f}, ood_surprise={ood_surprise:.3f}. "
            "Assume the candidate could be subtly wrong."
        ),
    ]
    if probe_observation:
        parts.append(f"Grounded read-only VoI probe result:\n{probe_observation}")
    parts.append(
        "1) Name the exact assumption or edge case that would prove the candidate wrong.\n"
        "2) If the evidence supports a concrete fix, return ONLY the corrected, verified answer.\n"
        "3) If required facts are still missing, state what is unverified "
        "instead of guessing."
    )
    return "\n\n".join(parts)


class DeliberativeHaltController:
    """Spine + MoLoRA + AWWM v2 + Brier-Calibrated Deliberative Loop Controller."""

    def __init__(
        self,
        *,
        config: Optional[DeliberativeConfig] = None,
        wm_hook: Optional[WorldModelRuntimeHook] = None,
        ledger: Optional[BrierCalibrationLedger] = None,
    ) -> None:
        self.config = config or DeliberativeConfig.from_env()
        self.wm_hook = wm_hook or WorldModelRuntimeHook.from_env(
            config=WorldModelRuntimeConfig.from_env(
                mode=MODE_OBSERVE,
                offline_fallback=True,
                cvar_threshold=self.config.cvar_threshold,
                ood_surprise_threshold=self.config.ood_surprise_threshold,
            )
        )
        self.ledger = ledger or BrierCalibrationLedger(
            self.config.brier_ledger_path,
            prior_strength=self.config.prior_strength,
        )

    def _score_candidate_world_model(
        self,
        *,
        state: Any,
        candidate: CandidateProposal,
    ) -> Tuple[float, float, float, str, Optional[str]]:
        """Query live AWWM v2 rollout (or offline awpredict fallback) on candidate."""
        t0 = time.perf_counter()
        action_args = dict(candidate.action_args or {})
        action_args.setdefault("candidate_preview", candidate.text[:240])

        cvar_score: Optional[float] = None
        ood_surprise: Optional[float] = None
        plane = "unavailable"

        if self.wm_hook is not None and self.wm_hook.enabled:
            fast_res = self.wm_hook._query_fast_rollout(
                state=state,
                tool_name=candidate.action_tool or "respond",
                args=action_args,
                horizon=self.wm_hook.config.rollout_horizon,
                macro_stride=1,
                risk_mode="cvar",
                cvar_alpha=self.wm_hook.config.cvar_alpha,
                num_modes=self.wm_hook.config.num_modes,
                return_trajectory=False,
            )
            if fast_res is not None:
                data, _ = fast_res
                cvar_score, ood_surprise = self.wm_hook._extract_rollout_metrics(data)
                plane = "fast"
            elif self.wm_hook.config.offline_fallback:
                offline = self.wm_hook._score_offline_cvar(
                    state=state,
                    tool_name=candidate.action_tool or "respond",
                    args=action_args,
                )
                if offline is not None:
                    cvar_score, ood_surprise = offline
                    plane = "offline_awpredict"

        wm_latency_ms = (time.perf_counter() - t0) * 1000.0
        if cvar_score is None or ood_surprise is None:
            # Fail-conservative when WM plane is offline: flag moderate epistemic uncertainty
            return 0.0, self.config.ood_surprise_threshold * 0.75, wm_latency_ms, plane, None

        probe_hint = None
        if (
            ood_surprise >= self.config.ood_surprise_threshold
            or cvar_score <= self.config.cvar_threshold
        ):
            probe_hint = recommend_voi_probe(candidate.action_tool or "respond", action_args)
        return float(cvar_score), float(ood_surprise), wm_latency_ms, plane, probe_hint

    def run(
        self,
        prompt: str,
        propose_fn: Callable[..., CandidateProposal],
        *,
        state: Any = None,
        probe_fn: Optional[Callable[[str], str]] = None,
        verify_fn: Optional[Callable[[CandidateProposal], Tuple[bool, str]]] = None,
        domain: str = "general",
    ) -> DeliberativeOutcome:
        """Execute bounded Spine+MoLoRA+WorldModel deliberation until halt or abstain."""
        prediction_id = f"delib-{uuid.uuid4().hex[:12]}"
        if not self.config.enabled:
            t0 = time.perf_counter()
            cand = propose_fn(
                prompt, iteration=1, model_override=None, lora_override=None, extra_context=None
            )
            dt = (time.perf_counter() - t0) * 1000.0
            step = DeliberationStep(
                iteration=1,
                action=ACTION_HALT_EMIT,
                model_used=cand.model_used,
                lora_used=cand.lora_used,
                raw_confidence=1.0,
                calibrated_confidence=1.0,
                cvar_score=0.0,
                ood_surprise=0.0,
                router_entropy=cand.router_entropy or 0.0,
                token_margin=cand.token_margin if cand.token_margin is not None else 1.0,
                wm_plane="disabled",
                wm_latency_ms=0.0,
                propose_latency_ms=dt,
                reason="deliberative loop disabled",
                candidate_preview=cand.text[:160],
            )
            return DeliberativeOutcome(
                prediction_id=prediction_id,
                final_action=ACTION_HALT_EMIT,
                text=cand.text,
                halted=True,
                abstained=False,
                escalate=False,
                iterations_used=1,
                raw_confidence=1.0,
                calibrated_confidence=1.0,
                cvar_score=0.0,
                ood_surprise=0.0,
                brier_score=self.ledger.brier_score(),
                steps=[step],
                final_proposal=cand,
            )

        steps: List[DeliberationStep] = []
        seen_probes: set[str] = set()
        current_prompt = prompt
        model_override: Optional[str] = None
        lora_override: Optional[str] = None
        extra_context: Optional[str] = None
        last_candidate: Optional[CandidateProposal] = None
        last_raw = 0.0
        last_cal = 0.0
        last_cvar = 0.0
        last_ood = 0.0

        for k in range(1, self.config.max_loops + 1):
            t0 = time.perf_counter()
            cand = propose_fn(
                current_prompt,
                iteration=k,
                model_override=model_override,
                lora_override=lora_override,
                extra_context=extra_context,
            )
            prop_ms = (
                cand.latency_ms if cand.latency_ms > 0.0 else (time.perf_counter() - t0) * 1000.0
            )
            last_candidate = cand

            cvar_score, ood_surprise, wm_ms, wm_plane, probe_hint = (
                self._score_candidate_world_model(
                    state=state if state is not None else {"prompt": prompt[:240], "iteration": k},
                    candidate=cand,
                )
            )
            router_entropy = float(cand.router_entropy) if cand.router_entropy is not None else 0.15
            token_margin = float(cand.token_margin) if cand.token_margin is not None else 0.85

            raw_conf = fuse_epistemic_confidence(
                cvar_score=cvar_score,
                ood_surprise=ood_surprise,
                router_entropy=router_entropy,
                token_margin=token_margin,
                self_confidence=cand.self_confidence,
                cvar_threshold=self.config.cvar_threshold,
                ood_surprise_threshold=self.config.ood_surprise_threshold,
            )
            cal_conf = self.ledger.calibrate(raw_conf)
            verify_ok = True
            verify_detail = ""
            if verify_fn is not None:
                try:
                    verify_ok, verify_detail = verify_fn(cand)
                except Exception as exc:
                    verify_ok = False
                    verify_detail = f"verify_error: {type(exc).__name__}: {exc}"
                if not verify_ok:
                    cal_conf = min(cal_conf, self.config.abstain_threshold * 0.5)

            last_raw, last_cal, last_cvar, last_ood = raw_conf, cal_conf, cvar_score, ood_surprise

            cvar_bad = cvar_score <= self.config.cvar_threshold
            ood_bad = ood_surprise >= self.config.ood_surprise_threshold
            router_ambiguous = router_entropy >= self.config.router_entropy_threshold
            conf_ok = cal_conf >= self.config.halt_confidence

            if verify_ok and conf_ok and not cvar_bad and not ood_bad and not router_ambiguous:
                step = DeliberationStep(
                    iteration=k,
                    action=ACTION_HALT_EMIT,
                    model_used=cand.model_used,
                    lora_used=cand.lora_used,
                    raw_confidence=raw_conf,
                    calibrated_confidence=cal_conf,
                    cvar_score=cvar_score,
                    ood_surprise=ood_surprise,
                    router_entropy=router_entropy,
                    token_margin=token_margin,
                    wm_plane=wm_plane,
                    wm_latency_ms=wm_ms,
                    propose_latency_ms=prop_ms,
                    reason="calibrated confidence + world-model CVaR/OOD clear",
                    candidate_preview=cand.text[:160],
                )
                steps.append(step)
                self.ledger.record_prediction(
                    prediction_id,
                    raw_conf,
                    cal_conf,
                    domain=domain,
                    action=ACTION_HALT_EMIT,
                    cvar_score=cvar_score,
                    ood_surprise=ood_surprise,
                )
                return DeliberativeOutcome(
                    prediction_id=prediction_id,
                    final_action=ACTION_HALT_EMIT,
                    text=cand.text,
                    halted=True,
                    abstained=False,
                    escalate=False,
                    iterations_used=k,
                    raw_confidence=raw_conf,
                    calibrated_confidence=cal_conf,
                    cvar_score=cvar_score,
                    ood_surprise=ood_surprise,
                    brier_score=self.ledger.brier_score(),
                    steps=steps,
                    final_proposal=cand,
                )

            # Still uncertain — probe if off-manifold or engage Critic LoRA
            if k < self.config.max_loops:
                if (
                    ood_bad
                    and probe_fn is not None
                    and probe_hint
                    and probe_hint not in seen_probes
                ):
                    seen_probes.add(probe_hint)
                    try:
                        obs = str(probe_fn(probe_hint) or "")
                    except Exception as exc:
                        obs = f"probe_error: {type(exc).__name__}: {exc}"
                    step = DeliberationStep(
                        iteration=k,
                        action=ACTION_LOOP_VOI_PROBE,
                        model_used=cand.model_used,
                        lora_used=cand.lora_used,
                        raw_confidence=raw_conf,
                        calibrated_confidence=cal_conf,
                        cvar_score=cvar_score,
                        ood_surprise=ood_surprise,
                        router_entropy=router_entropy,
                        token_margin=token_margin,
                        wm_plane=wm_plane,
                        wm_latency_ms=wm_ms,
                        propose_latency_ms=prop_ms,
                        probe_hint=probe_hint,
                        probe_result_preview=obs[:200],
                        reason=(
                            f"ood_surprise={ood_surprise:.3f} >= "
                            f"{self.config.ood_surprise_threshold:.3f}; executing VoI probe"
                        ),
                        candidate_preview=cand.text[:160],
                    )
                    steps.append(step)
                    extra_context = obs
                    current_prompt = build_falsification_prompt(
                        prompt,
                        cand,
                        cvar_score=cvar_score,
                        ood_surprise=ood_surprise,
                        probe_observation=obs,
                    )
                    model_override = self.config.critic_model or None
                    lora_override = self.config.critic_lora or None
                    continue

                reasons: List[str] = []
                if not verify_ok:
                    reasons.append(f"verify_failed={verify_detail or 'oracle_rejected'}")
                if cvar_bad:
                    reasons.append(f"cvar={cvar_score:.3f}<={self.config.cvar_threshold:.3f}")
                if ood_bad:
                    reasons.append(
                        f"ood={ood_surprise:.3f}>={self.config.ood_surprise_threshold:.3f}"
                    )
                if router_ambiguous:
                    reasons.append(
                        f"router_H={router_entropy:.3f}>={self.config.router_entropy_threshold:.3f}"
                    )
                if not conf_ok:
                    reasons.append(f"cal_p={cal_conf:.3f}<{self.config.halt_confidence:.3f}")

                step = DeliberationStep(
                    iteration=k,
                    action=ACTION_LOOP_CRITIC_LORA,
                    model_used=cand.model_used,
                    lora_used=cand.lora_used,
                    raw_confidence=raw_conf,
                    calibrated_confidence=cal_conf,
                    cvar_score=cvar_score,
                    ood_surprise=ood_surprise,
                    router_entropy=router_entropy,
                    token_margin=token_margin,
                    wm_plane=wm_plane,
                    wm_latency_ms=wm_ms,
                    propose_latency_ms=prop_ms,
                    probe_hint=probe_hint,
                    reason="; ".join(reasons) + " -> engaging Critic/Ignis LoRA falsification pass",
                    candidate_preview=cand.text[:160],
                )
                steps.append(step)
                critic_obs = extra_context
                if not verify_ok and verify_detail:
                    critic_obs = f"Mechanical verifier rejected candidate: {verify_detail}" + (
                        f"\n{extra_context}" if extra_context else ""
                    )
                current_prompt = build_falsification_prompt(
                    prompt,
                    cand,
                    cvar_score=cvar_score,
                    ood_surprise=ood_surprise,
                    probe_observation=critic_obs,
                )
                model_override = self.config.critic_model or None
                lora_override = self.config.critic_lora or None
                continue

            # Final iteration exhausted without clearing halt criteria
            should_abstain = (
                (not verify_ok) or (cal_conf < self.config.abstain_threshold) or ood_bad or cvar_bad
            )
            final_action = ACTION_ABSTAIN_ESCALATE if should_abstain else ACTION_HALT_EMIT
            esc_reason = (
                f"Loop budget exhausted ({k}/{self.config.max_loops}): "
                f"cal_p={cal_conf:.3f}, cvar={cvar_score:.3f}, ood_surprise={ood_surprise:.3f}"
                if should_abstain
                else None
            )
            step = DeliberationStep(
                iteration=k,
                action=final_action,
                model_used=cand.model_used,
                lora_used=cand.lora_used,
                raw_confidence=raw_conf,
                calibrated_confidence=cal_conf,
                cvar_score=cvar_score,
                ood_surprise=ood_surprise,
                router_entropy=router_entropy,
                token_margin=token_margin,
                wm_plane=wm_plane,
                wm_latency_ms=wm_ms,
                propose_latency_ms=prop_ms,
                probe_hint=probe_hint,
                reason=esc_reason
                or "budget exhausted above abstain floor; emitting best verified candidate",
                candidate_preview=cand.text[:160],
            )
            steps.append(step)
            self.ledger.record_prediction(
                prediction_id,
                raw_conf,
                cal_conf,
                domain=domain,
                action=final_action,
                cvar_score=cvar_score,
                ood_surprise=ood_surprise,
            )
            return DeliberativeOutcome(
                prediction_id=prediction_id,
                final_action=final_action,
                text=(
                    f"[ABSTAIN / ESCALATE] {esc_reason}\n"
                    f"Recommended read-only probe: "
                    f"{probe_hint or 'verify live state before acting'}\n"
                    f"Last unverified draft: {cand.text}"
                    if should_abstain
                    else cand.text
                ),
                halted=not should_abstain,
                abstained=should_abstain,
                escalate=should_abstain,
                iterations_used=k,
                raw_confidence=raw_conf,
                calibrated_confidence=cal_conf,
                cvar_score=cvar_score,
                ood_surprise=ood_surprise,
                brier_score=self.ledger.brier_score(),
                steps=steps,
                final_proposal=cand,
                escalation_reason=esc_reason,
            )

        # Unreachable because max_loops >= 1, kept for static type checkers
        assert last_candidate is not None
        return DeliberativeOutcome(
            prediction_id=prediction_id,
            final_action=ACTION_ABSTAIN_ESCALATE,
            text=last_candidate.text,
            halted=False,
            abstained=True,
            escalate=True,
            iterations_used=len(steps),
            raw_confidence=last_raw,
            calibrated_confidence=last_cal,
            cvar_score=last_cvar,
            ood_surprise=last_ood,
            brier_score=self.ledger.brier_score(),
            steps=steps,
            final_proposal=last_candidate,
            escalation_reason="loop ended unexpectedly",
        )


def make_openai_proposer(
    base_url: str,
    model: str,
    *,
    api_key: str = "",
    critic_model: Optional[str] = None,
    timeout_s: float = 30.0,
    max_tokens: int = 256,
    temperature: float = 0.0,
    action_tool: str = "respond",
) -> Callable[..., CandidateProposal]:
    """Create a live OpenAI-compatible proposer for ``awzeal-d`` / Fusion endpoints."""
    url = base_url.rstrip("/") + "/chat/completions"

    def _propose(
        prompt: str,
        *,
        iteration: int = 1,
        model_override: Optional[str] = None,
        lora_override: Optional[str] = None,
        extra_context: Optional[str] = None,
    ) -> CandidateProposal:
        chosen_model = critic_model if (iteration > 1 and critic_model) else model_override or model
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if lora_override:
            headers["X-Awzeal-LoRA"] = lora_override
        body: Dict[str, Any] = {
            "model": chosen_model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        t0 = time.perf_counter()
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers)
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        content = str(msg.get("content") or "").strip()

        # Extract optional logprob margin if server returns logprobs
        margin: Optional[float] = None
        lp = (choice.get("logprobs") or {}).get("content")
        if isinstance(lp, list) and lp:
            probs = [
                math.exp(float(tok.get("logprob", -1.0)))
                for tok in lp[:32]
                if isinstance(tok, dict)
            ]
            if probs:
                margin = sum(probs) / len(probs)

        return CandidateProposal(
            text=content,
            action_tool=action_tool,
            action_args={"prompt_preview": prompt[:120], "iteration": iteration},
            router_entropy=data.get("molora_router_entropy"),
            token_margin=margin,
            model_used=str(data.get("model") or chosen_model),
            lora_used=lora_override or "",
            latency_ms=elapsed_ms,
        )

    return _propose


__all__ = [
    "ACTION_ABSTAIN_ESCALATE",
    "ACTION_HALT_EMIT",
    "ACTION_LOOP_CRITIC_LORA",
    "ACTION_LOOP_VOI_PROBE",
    "BrierCalibrationLedger",
    "CandidateProposal",
    "DeliberationStep",
    "DeliberativeConfig",
    "DeliberativeHaltController",
    "DeliberativeOutcome",
    "build_falsification_prompt",
    "fuse_epistemic_confidence",
    "make_openai_proposer",
]
