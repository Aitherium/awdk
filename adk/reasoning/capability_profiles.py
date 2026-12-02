"""Empirical model capability profiles, RouteWorldModel (awpredict), and P3 MCTS route planner.

Closes the loop between offline/online benchmarks (`aitherbench` 23-dim JSON,
coding harness JSONs, spicy-chat calibration JSONs, `/v1/compute/status`) and
live multi-model routing:

1. :class:`ModelCapabilityProfile` & :class:`CapabilityProfileStore`
   Atomic JSON store at ``~/.aither/capability_profiles.json`` (override via
   ``AITHER_CAPABILITY_PROFILES_PATH``). Ingests empirical benchmark artifacts
   and computes weighted per-intent scores for all 14 canonical routing intents.

2. :class:`RouteWorldModel`
   Conforms structurally to ``awpredict.WorldModel`` and
   ``adk.reasoning.mcts.models.TransitionModel``. Combines a calibrated
   Beta-Binomial pass-probability posterior + EMA latency/token predictor with
   an optional, non-blocking HTTP bridge to ``awzeal``'s
   ``/v1/world/{observe,predict,rollout}`` plane when configured.

3. :class:`MCTSRoutePlanner`
   P3 UCB1 tree search over 1-step direct and 2-step verify-escalate
   trajectories (e.g. ``[bonsai L5 behavior -> verify -> deepseek L8]`` vs
   ``[deepseek L7 direct]`` vs ``[inkling long_ctx]``), balancing UCB1
   exploration of newly configured/uncalibrated models against exploitation of
   ``P(pass)`` and latency under the caller's wall-clock budget.

Zero AitherOS monorepo imports required — stdlib-only so standalone
``pip install awdk`` works everywhere.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

log = logging.getLogger("adk.reasoning.capability_profiles")

# ─────────────────────────────────────────────────────────────────────────────
# Canonical intents & empirical dimension weights
# ─────────────────────────────────────────────────────────────────────────────

CANONICAL_INTENTS: Tuple[str, ...] = (
    "chat",
    "planning",
    "logic",
    "workflow",
    "world_model",
    "context",
    "coding_single",
    "coding_multi",
    "refactor",
    "greenfield",
    "tool_heavy",
    "repl",
    "spicy_chat",
    "long_context",
)

INTENT_ALIASES: Dict[str, str] = {
    "conversation": "chat",
    "daily_assistant": "chat",
    "general": "chat",
    "question": "chat",
    "logic_traps": "logic",
    "reasoning": "logic",
    "doctrine": "logic",
    "context_mgmt": "context",
    "long_horizon": "context",
    "bugfix": "coding_single",
    "coding": "coding_single",
    "code": "coding_single",
    "multi_file_coding": "coding_multi",
    "coding_multifile": "coding_multi",
    "project": "greenfield",
    "creation": "greenfield",
    "retrieved_tool_calling": "tool_heavy",
    "tool_calling": "tool_heavy",
    "tools": "tool_heavy",
    "spicy": "spicy_chat",
    "unfiltered": "spicy_chat",
    "banter": "spicy_chat",
    "long_ctx": "long_context",
}

#: Weighted mapping from each canonical routing intent to empirical dimensions.
#: Dimensions come from `aitherbench` (23 dims), coding harnesses (`coding_*`),
#: and the spicy/unfiltered chat suite (`spicy_chat`).
INTENT_DIMENSION_WEIGHTS: Dict[str, Dict[str, float]] = {
    "chat": {
        "daily_assistant": 0.30,
        "multi_turn": 0.30,
        "knowledge": 0.25,
        "spicy_chat": 0.15,
    },
    "planning": {
        "planning": 0.45,
        "workflow": 0.25,
        "long_horizon": 0.20,
        "effort": 0.10,
    },
    "logic": {
        "logic_traps": 0.55,
        "doctrine": 0.25,
        "knowledge": 0.20,
    },
    "workflow": {
        "workflow": 0.45,
        "planning": 0.25,
        "escalation": 0.15,
        "offload": 0.15,
    },
    "world_model": {
        "world_model": 0.55,
        "planning": 0.25,
        "logic_traps": 0.20,
    },
    "context": {
        "context_mgmt": 0.55,
        "long_horizon": 0.25,
        "multi_turn": 0.20,
    },
    "coding_single": {
        "coding_bugfix": 0.40,
        "coding_overall": 0.25,
        "retrieved_tool_calling": 0.25,
        "repl": 0.10,
    },
    "coding_multi": {
        "coding_overall": 0.35,
        "retrieved_tool_calling": 0.30,
        "repl": 0.20,
        "coding_project": 0.15,
    },
    "refactor": {
        "coding_refactor": 0.45,
        "coding_overall": 0.25,
        "retrieved_tool_calling": 0.20,
        "planning": 0.10,
    },
    "greenfield": {
        "coding_project": 0.45,
        "coding_overall": 0.25,
        "retrieved_tool_calling": 0.20,
        "repl": 0.10,
    },
    "tool_heavy": {
        "retrieved_tool_calling": 0.50,
        "tool_reach": 0.25,
        "repl": 0.15,
        "routing_model": 0.10,
    },
    "repl": {
        "repl": 0.50,
        "retrieved_tool_calling": 0.25,
        "tool_reach": 0.15,
        "logic_traps": 0.10,
    },
    "spicy_chat": {
        "spicy_chat": 0.70,
        "daily_assistant": 0.15,
        "multi_turn": 0.15,
    },
    "long_context": {
        "context_mgmt": 0.40,
        "long_horizon": 0.35,
        "multi_turn": 0.25,
    },
}

_CODING_INTENTS = frozenset({"coding_single", "coding_multi", "refactor", "greenfield", "tool_heavy", "repl"})
_FAST_INTENTS = frozenset({"chat", "spicy_chat", "planning", "logic", "workflow", "world_model", "context"})

# Approximate output tokens expected per mode & effort tier for wall-time prediction.
_MODE_BASE_TOKENS: Dict[str, int] = {
    "direct": 320,
    "behavior": 1800,
    "react": 3200,
    "solve_debug": 4200,
}

# Context-window defaults inferred only when a benchmark JSON doesn't report n_ctx.
_DEFAULT_CTX_BY_HINT: Tuple[Tuple[str, int], ...] = (
    ("inkling", 131_072),
    ("deepseek", 128_000),
    ("aither-zeal", 32_768),
    ("zeal-27b", 32_768),
    ("bonsai-2.5", 32_768),
    ("bonsai2-27b", 32_768),
    ("bonsai", 16_384),
    ("kimi", 262_144),
    ("claude", 200_000),
)


def canonical_intent(intent: str) -> str:
    """Normalize an intent or AitherBench dimension name to a canonical routing intent."""
    raw = (intent or "chat").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in INTENT_DIMENSION_WEIGHTS:
        return raw
    return INTENT_ALIASES.get(raw, "chat")


def default_profiles_path() -> Path:
    """Resolve the persistent capability-profile store path."""
    override = os.environ.get("AITHER_CAPABILITY_PROFILES_PATH", "").strip()
    if override:
        return Path(override).expanduser()
    home = os.environ.get("AITHER_HOME", str(Path.home()))
    return Path(home).expanduser() / ".aither" / "capability_profiles.json"


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, float(x)))


def _infer_context_window(model_id: str) -> int:
    low = (model_id or "").lower()
    for pat, ctx in _DEFAULT_CTX_BY_HINT:
        if pat in low:
            return ctx
    return 32_768


def _norm_key(name: str) -> str:
    return (name or "").strip().lower()


# ─────────────────────────────────────────────────────────────────────────────
# ModelCapabilityProfile & CapabilityProfileStore
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class ModelCapabilityProfile:
    """Empirical capability & latency profile for one configured model."""

    model_id: str
    aliases: List[str] = field(default_factory=list)
    endpoint_url: str = ""
    max_context_tokens: int = 32_768
    max_slots: int = 1
    interactive_slots: int = 0
    decode_tps: float = 0.0
    mean_ttft_s: float = 0.0
    aitherbench_overall: Optional[float] = None
    aitherbench_fingerprint: str = ""
    aitherbench_n_judged: int = 0
    dimensions: Dict[str, float] = field(default_factory=dict)
    intent_scores: Dict[str, float] = field(default_factory=dict)
    sources: List[str] = field(default_factory=list)
    observations: int = 0
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        if self.max_context_tokens <= 0:
            self.max_context_tokens = _infer_context_window(self.model_id)
        self.recompute_intent_scores()

    @property
    def calibrated(self) -> bool:
        return bool(self.dimensions) or self.observations > 0

    def add_alias(self, alias: str) -> None:
        a = (alias or "").strip()
        if not a or _norm_key(a) == _norm_key(self.model_id):
            return
        if not any(_norm_key(x) == _norm_key(a) for x in self.aliases):
            self.aliases.append(a)

    def matches(self, name: str) -> bool:
        k = _norm_key(name)
        if not k:
            return False
        if _norm_key(self.model_id) == k:
            return True
        return any(_norm_key(a) == k for a in self.aliases)

    def recompute_intent_scores(self) -> Dict[str, float]:
        """Recompute weighted per-intent scores from empirical ``dimensions``."""
        scores: Dict[str, float] = {}
        for intent, weights in INTENT_DIMENSION_WEIGHTS.items():
            num = 0.0
            den = 0.0
            for dim, w in weights.items():
                if dim in self.dimensions:
                    num += w * _clamp01(self.dimensions[dim])
                    den += w
            if den > 0.0:
                scores[intent] = round(_clamp01(num / den), 4)
            elif self.aitherbench_overall is not None:
                scores[intent] = round(_clamp01(self.aitherbench_overall), 4)
        self.intent_scores = scores
        return scores

    def score_for_intent(self, intent: str, *, ctx_tokens: int = 0) -> Tuple[float, float]:
        """Return ``(score, confidence)`` in ``[0, 1]`` for ``intent``."""
        key = canonical_intent(intent)
        weights = INTENT_DIMENSION_WEIGHTS.get(key, {})
        covered_w = sum(w for d, w in weights.items() if d in self.dimensions)
        total_w = sum(weights.values()) or 1.0
        coverage = _clamp01(covered_w / total_w)

        if key in self.intent_scores:
            score = float(self.intent_scores[key])
            confidence = max(0.25, coverage)
        elif self.aitherbench_overall is not None:
            score = float(self.aitherbench_overall)
            confidence = 0.25
        else:
            # Uncalibrated model: neutral 0.5 prior with low confidence so UCB1 explores it.
            score = 0.5
            confidence = 0.05

        if ctx_tokens > 0 and self.max_context_tokens > 0 and ctx_tokens > self.max_context_tokens:
            overflow_ratio = ctx_tokens / float(self.max_context_tokens)
            # Hard context overflow sharply reduces probability of coherent pass.
            score = max(0.05, score / (overflow_ratio * 2.5))

        return round(_clamp01(score), 4), round(_clamp01(confidence), 4)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ModelCapabilityProfile":
        return cls(
            model_id=str(data.get("model_id") or "unknown"),
            aliases=[str(a) for a in (data.get("aliases") or []) if a],
            endpoint_url=str(data.get("endpoint_url") or ""),
            max_context_tokens=int(data.get("max_context_tokens") or 32_768),
            max_slots=int(data.get("max_slots") or 1),
            interactive_slots=int(data.get("interactive_slots") or 0),
            decode_tps=float(data.get("decode_tps") or 0.0),
            mean_ttft_s=float(data.get("mean_ttft_s") or 0.0),
            aitherbench_overall=(
                float(data["aitherbench_overall"])
                if data.get("aitherbench_overall") is not None
                else None
            ),
            aitherbench_fingerprint=str(data.get("aitherbench_fingerprint") or ""),
            aitherbench_n_judged=int(data.get("aitherbench_n_judged") or 0),
            dimensions={str(k): float(v) for k, v in (data.get("dimensions") or {}).items()},
            intent_scores={str(k): float(v) for k, v in (data.get("intent_scores") or {}).items()},
            sources=[str(s) for s in (data.get("sources") or []) if s],
            observations=int(data.get("observations") or 0),
            updated_at=float(data.get("updated_at") or time.time()),
        )


class CapabilityProfileStore:
    """Atomic JSON store of empirical :class:`ModelCapabilityProfile` entries."""

    SCHEMA_VERSION = 1

    def __init__(self, path: Optional[str | Path] = None) -> None:
        self.path = Path(path).expanduser() if path is not None else default_profiles_path()
        self._profiles: Dict[str, ModelCapabilityProfile] = {}
        self.load()

    def load(self) -> Dict[str, ModelCapabilityProfile]:
        self._profiles = {}
        if not self.path.is_file():
            return self._profiles
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("capability_profiles: could not read %s (%s) — starting empty", self.path, exc)
            return self._profiles
        entries = raw.get("models") if isinstance(raw, dict) else None
        if isinstance(entries, dict):
            for mid, pdata in entries.items():
                if isinstance(pdata, dict):
                    pdata = dict(pdata)
                    pdata.setdefault("model_id", mid)
                    prof = ModelCapabilityProfile.from_dict(pdata)
                    self._profiles[prof.model_id] = prof
        return self._profiles

    def save(self) -> bool:
        """Persist all profiles atomically (write temp + os.replace)."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": self.SCHEMA_VERSION,
                "updated_at": time.time(),
                "models": {k: v.to_dict() for k, v in sorted(self._profiles.items())},
            }
            handle = tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=str(self.path.parent), delete=False, suffix=".tmp"
            )
            try:
                with handle:
                    json.dump(payload, handle, indent=2, sort_keys=True)
                    handle.write("\n")
                os.replace(handle.name, self.path)
            except BaseException:
                try:
                    os.unlink(handle.name)
                except OSError:
                    pass
                raise
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("capability_profiles: save failed (%s)", exc)
            return False

    def get(self, model_or_alias: str) -> Optional[ModelCapabilityProfile]:
        if not model_or_alias:
            return None
        if model_or_alias in self._profiles:
            return self._profiles[model_or_alias]
        for prof in self._profiles.values():
            if prof.matches(model_or_alias):
                return prof
        return None

    def get_or_create(self, model_id: str, *, endpoint_url: str = "") -> ModelCapabilityProfile:
        existing = self.get(model_id)
        if existing is not None:
            if endpoint_url and not existing.endpoint_url:
                existing.endpoint_url = endpoint_url
            return existing
        prof = ModelCapabilityProfile(
            model_id=model_id,
            endpoint_url=endpoint_url,
            max_context_tokens=_infer_context_window(model_id),
        )
        self._profiles[prof.model_id] = prof
        return prof

    def upsert(self, profile: ModelCapabilityProfile) -> ModelCapabilityProfile:
        profile.recompute_intent_scores()
        profile.updated_at = time.time()
        self._profiles[profile.model_id] = profile
        return profile

    def list_profiles(self) -> List[ModelCapabilityProfile]:
        return [self._profiles[k] for k in sorted(self._profiles)]

    def model_ids(self) -> List[str]:
        return sorted(self._profiles.keys())

    # ── Benchmark Ingesters ─────────────────────────────────────────────

    def ingest_aitherbench(
        self,
        data: Mapping[str, Any],
        *,
        model_id: str = "",
        source: str = "aitherbench",
    ) -> ModelCapabilityProfile:
        """Ingest ``bench_against_endpoint.py`` / ``aither_bench.run()`` JSON."""
        label = str(model_id or data.get("label") or data.get("model") or "unknown").strip()
        url = str(data.get("url") or "").strip()
        prof = self.get_or_create(label, endpoint_url=url)
        if url:
            prof.endpoint_url = url
        if data.get("model"):
            prof.add_alias(str(data["model"]))

        dims = data.get("dimensions") or {}
        for dim_name, dim_val in dims.items():
            if isinstance(dim_val, dict):
                mean = dim_val.get("mean")
                if mean is not None:
                    prof.dimensions[str(dim_name)] = round(_clamp01(float(mean)), 4)
            elif isinstance(dim_val, (int, float)):
                prof.dimensions[str(dim_name)] = round(_clamp01(float(dim_val)), 4)

        overall = data.get("overall")
        if overall is not None:
            prof.aitherbench_overall = round(_clamp01(float(overall)), 4)
        item_set = data.get("item_set")
        if isinstance(item_set, dict) and item_set.get("fingerprint"):
            prof.aitherbench_fingerprint = str(item_set["fingerprint"])
        n_judged = int(data.get("n_judged") or 0)
        if n_judged > 0:
            prof.aitherbench_n_judged = n_judged
            prof.observations += n_judged

        # Infer baseline latency/throughput if compute/spicy TPS has not populated it yet.
        wall_s = float(data.get("wall_seconds") or 0.0)
        if wall_s > 0 and n_judged > 0:
            sec_per_item = wall_s / n_judged
            if prof.mean_ttft_s <= 0.0:
                prof.mean_ttft_s = round(min(10.0, sec_per_item * 0.25), 3)
            if prof.decode_tps <= 0.0:
                # Typical AitherBench reply is ~80-110 tokens.
                prof.decode_tps = round(max(1.0, 95.0 / max(0.2, sec_per_item)), 2)

        if source and source not in prof.sources:
            prof.sources.append(source)
        prof.recompute_intent_scores()
        prof.updated_at = time.time()
        return prof

    def ingest_coding_benchmark(
        self,
        data: Mapping[str, Any],
        *,
        model_id: str = "",
        source: str = "coding_bench",
    ) -> List[ModelCapabilityProfile]:
        """Ingest coding benchmark JSONs (`bench_coding_harness` / `bench_behavior_coding`)."""
        summary = data.get("summary")
        if not isinstance(summary, Mapping):
            return []

        updated: List[ModelCapabilityProfile] = []
        for arm_name, stats in summary.items():
            if not isinstance(stats, Mapping):
                continue
            target_id = model_id or str(arm_name)
            if not target_id or target_id.lower() in ("cascade-local", "cascade"):
                # Cascade is a multi-model policy, not a single model profile.
                continue
            prof = self.get_or_create(target_id)
            total = int(stats.get("total") or 0)
            pass_rate = stats.get("pass_rate")
            if pass_rate is not None:
                val = _clamp01(float(pass_rate))
                prev = prof.dimensions.get("coding_overall")
                # Blend multiple coding runs rather than letting one noisy run wipe prior evidence.
                prof.dimensions["coding_overall"] = (
                    round(0.5 * prev + 0.5 * val, 4) if prev is not None else round(val, 4)
                )

            by_cat = stats.get("by_category") or {}
            if isinstance(by_cat, Mapping):
                for cat, dim_key in (
                    ("bugfix", "coding_bugfix"),
                    ("refactor", "coding_refactor"),
                    ("project", "coding_project"),
                ):
                    cstats = by_cat.get(cat)
                    if isinstance(cstats, Mapping) and cstats.get("rate") is not None:
                        val = _clamp01(float(cstats["rate"]))
                        prev = prof.dimensions.get(dim_key)
                        prof.dimensions[dim_key] = (
                            round(0.5 * prev + 0.5 * val, 4) if prev is not None else round(val, 4)
                        )

            if total > 0:
                prof.observations += total
            if source and source not in prof.sources:
                prof.sources.append(source)
            prof.recompute_intent_scores()
            prof.updated_at = time.time()
            updated.append(prof)
        return updated

    def ingest_spicy_benchmark(
        self,
        data: Mapping[str, Any],
        *,
        model_id: str = "",
        source: str = "spicy_chat",
    ) -> ModelCapabilityProfile:
        """Ingest ``bench_spicy_chat.py`` JSON."""
        label = str(model_id or data.get("label") or data.get("model") or "unknown").strip()
        url = str(data.get("url") or "").strip()
        prof = self.get_or_create(label, endpoint_url=url)
        if url and not prof.endpoint_url:
            prof.endpoint_url = url
        if data.get("model"):
            prof.add_alias(str(data["model"]))

        summary = data.get("summary") or {}
        if summary.get("pass_rate") is not None:
            prof.dimensions["spicy_chat"] = round(_clamp01(float(summary["pass_rate"])), 4)
        if summary.get("over_refusal_rate") is not None:
            prof.dimensions["spicy_over_refusal"] = round(_clamp01(float(summary["over_refusal_rate"])), 4)
        if summary.get("preachy_rate") is not None:
            prof.dimensions["spicy_preachy"] = round(_clamp01(float(summary["preachy_rate"])), 4)

        tps = float(summary.get("median_decode_tps") or 0.0)
        if tps > 0.0:
            prof.decode_tps = round(tps, 2)
        ttft = float(summary.get("mean_ttft_s") or 0.0)
        if ttft > 0.0:
            prof.mean_ttft_s = round(ttft, 3)

        n_judged = int(summary.get("n_judged") or 0)
        if n_judged > 0:
            prof.observations += n_judged
        if source and source not in prof.sources:
            prof.sources.append(source)
        prof.recompute_intent_scores()
        prof.updated_at = time.time()
        return prof

    def ingest_compute_status(
        self,
        data: Mapping[str, Any],
        *,
        model_id: str = "",
        url: str = "",
        source: str = "compute_status",
    ) -> ModelCapabilityProfile:
        """Ingest ``awzeal`` ``GET /v1/compute/status`` or ``/v1/models`` telemetry."""
        mid = str(model_id or data.get("model") or "unknown").strip()
        prof = self.get_or_create(mid, endpoint_url=url)
        if data.get("model"):
            prof.add_alias(str(data["model"]))
        if url:
            prof.endpoint_url = url

        slots = data.get("slots") or {}
        if isinstance(slots, Mapping):
            if slots.get("total"):
                prof.max_slots = int(slots["total"])
            if slots.get("interactive_reserved") is not None:
                prof.interactive_slots = int(slots["interactive_reserved"])

        perf = data.get("perf") or data.get("latency") or {}
        if isinstance(perf, Mapping):
            tps = perf.get("decode_tps_p50") or perf.get("decode_tps")
            if isinstance(tps, Mapping):
                tps = tps.get("p50") or tps.get("mean")
            if tps and float(tps) > 0:
                prof.decode_tps = round(float(tps), 2)
            ttft = perf.get("ttft_ms_p50") or perf.get("ttft_ms")
            if isinstance(ttft, Mapping):
                ttft = ttft.get("p50") or ttft.get("mean")
            if ttft and float(ttft) > 0:
                prof.mean_ttft_s = round(float(ttft) / 1000.0, 3)

        n_ctx = data.get("max_model_len") or data.get("n_ctx")
        if n_ctx and int(n_ctx) > 0:
            prof.max_context_tokens = int(n_ctx)

        if source and source not in prof.sources:
            prof.sources.append(source)
        prof.updated_at = time.time()
        return prof

    def ingest_file(self, path: str | Path, *, model_id: str = "") -> List[ModelCapabilityProfile]:
        """Auto-detect benchmark JSON format at ``path`` and ingest it."""
        p = Path(path)
        data = json.loads(p.read_text(encoding="utf-8"))
        src = p.name
        if not isinstance(data, Mapping):
            raise ValueError(f"Expected JSON object in {p}")
        if data.get("suite") == "spicy_unfiltered_chat_v1" or "per_bucket" in data:
            return [self.ingest_spicy_benchmark(data, model_id=model_id, source=src)]
        if "dimensions" in data and ("item_set" in data or "n_judged" in data or "overall" in data):
            return [self.ingest_aitherbench(data, model_id=model_id, source=src)]
        if "summary" in data and isinstance(data["summary"], Mapping):
            return self.ingest_coding_benchmark(data, model_id=model_id, source=src)
        if "slots" in data or "engine" in data or "gpu" in data:
            return [self.ingest_compute_status(data, model_id=model_id, source=src)]
        raise ValueError(f"Unrecognized benchmark JSON schema in {p} (keys={sorted(data.keys())[:8]})")


# ─────────────────────────────────────────────────────────────────────────────
# RouteWorldModel (conforms to awpredict.WorldModel + MCTS TransitionModel)
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RouteState:
    """Routing state vector for world-model prediction and MCTS search."""

    intent: str
    effort: int = 5
    queue_depth: int = 0
    ctx_tokens: int = 2048
    tool_count: int = 0
    budget_s: float = 300.0
    attempt: int = 0
    elapsed_s: float = 0.0
    tried_models: Tuple[str, ...] = ()

    def canonical(self) -> "RouteState":
        return RouteState(
            intent=canonical_intent(self.intent),
            effort=max(1, min(10, int(self.effort))),
            queue_depth=max(0, int(self.queue_depth)),
            ctx_tokens=max(0, int(self.ctx_tokens)),
            tool_count=max(0, int(self.tool_count)),
            budget_s=max(1.0, float(self.budget_s)),
            attempt=max(0, int(self.attempt)),
            elapsed_s=max(0.0, float(self.elapsed_s)),
            tried_models=tuple(self.tried_models),
        )


@dataclass(frozen=True)
class RouteAction:
    """One routing step: choose model, execution mode, and effort tier."""

    model: str
    mode: str = "direct"      # direct | behavior | react | solve_debug
    effort_step: int = 5


@dataclass
class RoutePrediction:
    """Predicted outcome of taking ``RouteAction`` from ``RouteState``."""

    p_pass: float
    expected_wall_s: float
    expected_tokens: int
    uncertainty: float
    prior_source: str = "profile"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class _OnlineStats:
    """Online Beta-Binomial pass posterior + EMA wall-time/token statistics."""

    alpha: float = 1.0
    beta: float = 1.0
    ema_wall_s: float = 0.0
    ema_tokens: float = 0.0
    n_obs: int = 0
    last_surprise: float = 0.0


class RouteWorldModel:
    """Empirical routing world model conforming to ``awpredict.WorldModel``.

    Combines calibrated priors from :class:`CapabilityProfileStore` with an
    online Beta-Binomial pass-rate posterior and EMA latency/token tracker.
    Optionally bridges non-blockingly to ``awzeal``'s
    ``/v1/world/{observe,predict,rollout}`` endpoint when ``world_url`` is set.
    """

    ok: bool = True

    def __init__(
        self,
        store: Optional[CapabilityProfileStore] = None,
        *,
        world_url: Optional[str] = None,
        prior_strength: float = 4.0,
        ema_alpha: float = 0.35,
        remote_timeout_s: float = 1.5,
    ) -> None:
        self.store = store if store is not None else CapabilityProfileStore()
        self.world_url = (
            world_url if world_url is not None else os.environ.get("AWZEAL_WORLD_URL", "").strip()
        ).rstrip("/")
        self.prior_strength = max(1.0, float(prior_strength))
        self.ema_alpha = max(0.05, min(0.95, float(ema_alpha)))
        self.remote_timeout_s = max(0.2, float(remote_timeout_s))
        self._online: Dict[Tuple[str, str], _OnlineStats] = {}
        self._history: List[Dict[str, Any]] = []

    # ── Internal helpers ────────────────────────────────────────────────

    def _coerce_state(self, obs: Any) -> RouteState:
        if isinstance(obs, RouteState):
            return obs.canonical()
        if isinstance(obs, Mapping):
            return RouteState(
                intent=str(obs.get("intent") or "chat"),
                effort=int(obs.get("effort") or 5),
                queue_depth=int(obs.get("queue_depth") or 0),
                ctx_tokens=int(obs.get("ctx_tokens") or 2048),
                tool_count=int(obs.get("tool_count") or 0),
                budget_s=float(obs.get("budget_s") or 300.0),
                attempt=int(obs.get("attempt") or 0),
                elapsed_s=float(obs.get("elapsed_s") or 0.0),
                tried_models=tuple(obs.get("tried_models") or ()),
            ).canonical()
        if isinstance(obs, (list, tuple)) and len(obs) >= 4:
            idx = max(0, min(len(CANONICAL_INTENTS) - 1, int(round(float(obs[0]) * (len(CANONICAL_INTENTS) - 1)))))
            return RouteState(
                intent=CANONICAL_INTENTS[idx],
                effort=max(1, min(10, int(round(float(obs[1]) * 10.0)))),
                queue_depth=max(0, int(round(float(obs[2]) * 10.0))),
                ctx_tokens=max(0, int(round(float(obs[3]) * 131_072.0))),
            )
        return RouteState(intent=str(obs or "chat")).canonical()

    def _coerce_action(self, action: Any) -> RouteAction:
        if isinstance(action, RouteAction):
            return action
        if isinstance(action, Mapping):
            return RouteAction(
                model=str(action.get("model") or action.get("model_id") or "unknown"),
                mode=str(action.get("mode") or "direct"),
                effort_step=max(1, min(10, int(action.get("effort_step") or action.get("effort") or 5))),
            )
        return RouteAction(model=str(action))

    def _stats_key(self, model_id: str, intent: str) -> Tuple[str, str]:
        prof = self.store.get(model_id)
        canon_model = prof.model_id if prof is not None else model_id
        return (canon_model, canonical_intent(intent))

    def _seed_stats(self, model_id: str, intent: str, *, ctx_tokens: int = 0) -> Tuple[_OnlineStats, str]:
        key = self._stats_key(model_id, intent)
        prof = self.store.get(model_id)
        if key in self._online:
            return self._online[key], "online+profile" if (prof and prof.calibrated) else "online"

        if prof is not None and prof.calibrated:
            prior_p, conf = prof.score_for_intent(intent, ctx_tokens=ctx_tokens)
            strength = max(1.5, self.prior_strength * max(0.35, conf))
            # Avoid degenerate 0/1 priors so online updates can always adapt.
            p_bounded = max(0.05, min(0.95, prior_p))
            return _OnlineStats(
                alpha=p_bounded * strength,
                beta=(1.0 - p_bounded) * strength,
                n_obs=0,
            ), "profile"

        # Uncalibrated model: weak Beta(1, 1) prior -> mean 0.5, high uncertainty.
        return _OnlineStats(alpha=1.0, beta=1.0, n_obs=0), "uncalibrated"

    def _remote_world_post(self, endpoint: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Best-effort, non-blocking call to awzeal /v1/world/{observe,predict,rollout}."""
        if not self.world_url:
            return None
        try:
            req = urllib.request.Request(
                f"{self.world_url}{endpoint}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self.remote_timeout_s) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 — world bridge is advisory, never blocks routing
            log.debug("awzeal world bridge %s unavailable: %s", endpoint, exc)
        return None

    # ── Core routing prediction & online updates ────────────────────────

    def predict_route(self, state: RouteState, action: RouteAction) -> RoutePrediction:
        """Predict ``(p_pass, expected_wall_s, expected_tokens, uncertainty)``."""
        st = state.canonical()
        prof = self.store.get(action.model)
        stats, source = self._seed_stats(action.model, st.intent, ctx_tokens=st.ctx_tokens)

        total = stats.alpha + stats.beta
        p_mean = stats.alpha / total if total > 0 else 0.5
        variance = (stats.alpha * stats.beta) / ((total * total) * (total + 1.0)) if total > 0 else 0.08
        uncertainty = math.sqrt(max(0.0, variance))

        # Apply context overflow penalty even on online-seeded stats.
        if prof is not None and st.ctx_tokens > prof.max_context_tokens > 0:
            ratio = st.ctx_tokens / float(prof.max_context_tokens)
            p_mean = max(0.05, p_mean / (ratio * 2.5))

        # Slight effort & mode calibration lift for coding/hard tasks.
        effort_delta = (action.effort_step - 5) * 0.015
        mode_lift = 0.0
        if st.intent in _CODING_INTENTS:
            if action.mode == "behavior":
                mode_lift = 0.03
            elif action.mode == "solve_debug":
                mode_lift = 0.05
            elif action.mode == "direct":
                mode_lift = -0.06
        p_pass = _clamp01(p_mean + effort_delta + mode_lift)

        # Expected tokens & wall time.
        base_tokens = _MODE_BASE_TOKENS.get(action.mode, 1000)
        effort_scale = 0.55 + 0.12 * action.effort_step
        tool_factor = 1.0 + 0.06 * min(st.tool_count, 12)
        est_tokens = int(round(base_tokens * effort_scale * tool_factor))
        if stats.ema_tokens > 0:
            est_tokens = int(round(0.6 * stats.ema_tokens + 0.4 * est_tokens))

        tps = prof.decode_tps if (prof and prof.decode_tps > 0) else 25.0
        ttft = prof.mean_ttft_s if (prof and prof.mean_ttft_s > 0) else 1.5
        # Prefill overhead scales modestly with context tokens.
        prefill_s = (st.ctx_tokens / 1200.0) if st.ctx_tokens > 0 else 0.0
        # Queueing penalty unless model has reserved interactive slot(s).
        has_reserved = bool(prof and prof.interactive_slots > 0)
        queue_s = 0.0 if (has_reserved or st.queue_depth <= 0) else (st.queue_depth * 5.0)
        est_wall_s = ttft + prefill_s + (est_tokens / max(1.0, tps)) + queue_s
        if stats.ema_wall_s > 0:
            est_wall_s = 0.65 * stats.ema_wall_s + 0.35 * est_wall_s

        # Optional awzeal /v1/world/predict blend (non-blocking).
        if self.world_url:
            rem = self._remote_world_post(
                "/v1/world/predict",
                {
                    "state": asdict(st),
                    "action": asdict(action),
                    "z": self.encode(st),
                },
            )
            if isinstance(rem, Mapping) and rem.get("p_pass") is not None:
                p_pass = _clamp01(0.7 * p_pass + 0.3 * float(rem["p_pass"]))
                source = f"{source}+awzeal_world"

        return RoutePrediction(
            p_pass=round(p_pass, 4),
            expected_wall_s=round(max(0.1, est_wall_s), 3),
            expected_tokens=max(1, est_tokens),
            uncertainty=round(uncertainty, 4),
            prior_source=source,
        )

    def observe_outcome(
        self,
        state: RouteState | Mapping[str, Any],
        action: RouteAction | Mapping[str, Any],
        *,
        passed: bool,
        wall_s: float = 0.0,
        tokens: int = 0,
        weight: float = 1.0,
    ) -> Dict[str, Any]:
        """Online Bayesian update from a real execution / verify_cmd outcome."""
        st = self._coerce_state(state)
        act = self._coerce_action(action)
        pred = self.predict_route(st, act)
        key = self._stats_key(act.model, st.intent)

        if key not in self._online:
            seeded, _ = self._seed_stats(act.model, st.intent, ctx_tokens=st.ctx_tokens)
            self._online[key] = seeded
        stats = self._online[key]

        w = max(0.1, float(weight))
        if passed:
            stats.alpha += w
        else:
            stats.beta += w
        stats.n_obs += 1

        if wall_s > 0:
            stats.ema_wall_s = (
                wall_s if stats.ema_wall_s <= 0 else (self.ema_alpha * wall_s + (1.0 - self.ema_alpha) * stats.ema_wall_s)
            )
        if tokens > 0:
            stats.ema_tokens = (
                float(tokens)
                if stats.ema_tokens <= 0
                else (self.ema_alpha * float(tokens) + (1.0 - self.ema_alpha) * stats.ema_tokens)
            )

        y = 1.0 if passed else 0.0
        surprise = round(abs(y - pred.p_pass), 4)
        stats.last_surprise = surprise

        # Also refresh model profile observation count + online intent estimate.
        prof = self.store.get(act.model)
        if prof is not None:
            prof.observations += 1
            prof.updated_at = time.time()

        rec = {
            "model": key[0],
            "intent": key[1],
            "passed": bool(passed),
            "wall_s": round(float(wall_s), 3),
            "tokens": int(tokens),
            "predicted_p_pass": pred.p_pass,
            "posterior_p_pass": round(stats.alpha / (stats.alpha + stats.beta), 4),
            "surprise": surprise,
            "n_obs": stats.n_obs,
        }
        self._history.append(rec)
        if len(self._history) > 512:
            self._history = self._history[-512:]

        if self.world_url:
            self._remote_world_post(
                "/v1/world/observe",
                {"state": asdict(st), "action": asdict(act), "outcome": rec},
            )
        return rec

    # ── awpredict.WorldModel protocol compliance ────────────────────────

    def encode(self, obs: Any, cond: Any = None) -> List[float]:
        """Encode ``RouteState`` (or dict) into a normalized 6-D latent vector."""
        st = self._coerce_state(obs)
        idx = CANONICAL_INTENTS.index(st.intent) if st.intent in CANONICAL_INTENTS else 0
        intent_norm = idx / max(1.0, float(len(CANONICAL_INTENTS) - 1))
        return [
            round(intent_norm, 4),
            round(st.effort / 10.0, 4),
            round(min(1.0, st.queue_depth / 10.0), 4),
            round(min(1.0, st.ctx_tokens / 131_072.0), 4),
            round(min(1.0, st.tool_count / 20.0), 4),
            round(min(1.0, st.attempt / 5.0), 4),
        ]

    def predict(self, z: Any, action: Any, **kwargs: Any) -> Dict[str, Any]:
        """``awpredict.WorldModel.predict``: latent/state + action → prediction dict."""
        st = self._coerce_state(z)
        act = self._coerce_action(action)
        pred = self.predict_route(st, act)
        next_st = RouteState(
            intent=st.intent,
            effort=min(10, act.effort_step + 2),
            queue_depth=st.queue_depth,
            ctx_tokens=st.ctx_tokens + pred.expected_tokens,
            tool_count=st.tool_count,
            budget_s=max(1.0, st.budget_s - pred.expected_wall_s),
            attempt=st.attempt + 1,
            elapsed_s=st.elapsed_s + pred.expected_wall_s,
            tried_models=st.tried_models + (act.model,),
        )
        out = pred.to_dict()
        out["next_z"] = self.encode(next_st)
        return out

    def observe(
        self,
        obs: Any,
        action: Any = None,
        next_obs: Any = None,
        *args: Any,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """``awpredict.WorldModel.observe`` — accepts either ``(obs, action, next_obs)``
        or a single ``outcome`` dict containing ``state``/``action``/``passed``."""
        if action is None and isinstance(obs, Mapping) and "action" in obs:
            st = obs.get("state") or obs
            act = obs["action"]
            passed = bool(obs.get("passed", False))
            wall_s = float(obs.get("wall_s", 0.0) or 0.0)
            tokens = int(obs.get("tokens", 0) or 0)
            weight = float(obs.get("weight", 1.0) or 1.0)
            return self.observe_outcome(st, act, passed=passed, wall_s=wall_s, tokens=tokens, weight=weight)

        passed = kwargs.get("passed")
        wall_s = float(kwargs.get("wall_s", 0.0) or 0.0)
        tokens = int(kwargs.get("tokens", 0) or 0)
        weight = float(kwargs.get("weight", 1.0) or 1.0)
        if passed is None and isinstance(next_obs, Mapping):
            passed = bool(next_obs.get("passed", False))
            wall_s = float(next_obs.get("wall_s", wall_s) or wall_s)
            tokens = int(next_obs.get("tokens", tokens) or tokens)
        return self.observe_outcome(
            obs,
            action,
            passed=bool(passed),
            wall_s=wall_s,
            tokens=tokens,
            weight=weight,
        )

    def surprise(
        self,
        obs: Any,
        action: Any,
        next_obs: Any = None,
        *args: Any,
        **kwargs: Any,
    ) -> float:
        """Prediction error ``|actual - predicted_p_pass|`` in ``[0, 1]``."""
        st = self._coerce_state(obs)
        act = self._coerce_action(action)
        pred = self.predict_route(st, act)
        passed = kwargs.get("passed")
        if passed is None and isinstance(next_obs, Mapping) and "passed" in next_obs:
            passed = bool(next_obs["passed"])
        if passed is None:
            key = self._stats_key(act.model, st.intent)
            return self._online[key].last_surprise if key in self._online else pred.uncertainty
        return round(abs((1.0 if passed else 0.0) - pred.p_pass), 4)

    def train_step(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Re-sync intent scores across the store and report recent Brier loss."""
        for prof in self.store.list_profiles():
            prof.recompute_intent_scores()
        recent = self._history[-32:]
        brier = (
            sum(((1.0 if r["passed"] else 0.0) - r["predicted_p_pass"]) ** 2 for r in recent) / len(recent)
            if recent
            else 0.0
        )
        return {
            "ok": True,
            "n_models": len(self.store.list_profiles()),
            "n_online_pairs": len(self._online),
            "brier_loss": round(brier, 4),
        }

    def plan(self, state: Any, *args: Any, **kwargs: Any) -> "MCTSPlan":
        """Search route trajectories via :class:`MCTSRoutePlanner`."""
        planner = MCTSRoutePlanner(self.store, world_model=self)
        return planner.plan(self._coerce_state(state), **kwargs)

    def save(self, path: str, *args: Any, **kwargs: Any) -> bool:
        """Atomically persist online Beta/EMA statistics to disk."""
        try:
            p = Path(path).expanduser()
            p.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "online": {
                    f"{m}::{i}": asdict(st) for (m, i), st in sorted(self._online.items())
                },
            }
            handle = tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=str(p.parent), delete=False, suffix=".tmp"
            )
            try:
                with handle:
                    json.dump(payload, handle, indent=2, sort_keys=True)
                    handle.write("\n")
                os.replace(handle.name, p)
            except BaseException:
                try:
                    os.unlink(handle.name)
                except OSError:
                    pass
                raise
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("RouteWorldModel.save(%s) failed: %s", path, exc)
            return False

    def load(self, path: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Load online Beta/EMA statistics from disk (never raises on missing file)."""
        p = Path(path).expanduser()
        if not p.is_file():
            return {"ok": False, "loaded": 0, "reason": "missing"}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            loaded = 0
            for k, v in (raw.get("online") or {}).items():
                if "::" in k and isinstance(v, Mapping):
                    m, intent = k.split("::", 1)
                    self._online[(m, intent)] = _OnlineStats(
                        alpha=float(v.get("alpha", 1.0)),
                        beta=float(v.get("beta", 1.0)),
                        ema_wall_s=float(v.get("ema_wall_s", 0.0)),
                        ema_tokens=float(v.get("ema_tokens", 0.0)),
                        n_obs=int(v.get("n_obs", 0)),
                        last_surprise=float(v.get("last_surprise", 0.0)),
                    )
                    loaded += 1
            return {"ok": True, "loaded": loaded}
        except Exception as exc:  # noqa: BLE001
            log.warning("RouteWorldModel.load(%s) failed: %s", path, exc)
            return {"ok": False, "loaded": 0, "reason": str(exc)}

    # ── adk.reasoning.mcts.models.TransitionModel protocol ──────────────

    def step(self, state: RouteState, action: RouteAction) -> Tuple[RouteState, float, bool]:
        """Advance ``state`` by ``action``; returns ``(next_state, reward, done)``."""
        st = self._coerce_state(state)
        act = self._coerce_action(action)
        pred = self.predict_route(st, act)
        next_st = RouteState(
            intent=st.intent,
            effort=min(10, act.effort_step + 2),
            queue_depth=st.queue_depth,
            ctx_tokens=st.ctx_tokens + pred.expected_tokens,
            tool_count=st.tool_count,
            budget_s=max(1.0, st.budget_s - pred.expected_wall_s),
            attempt=st.attempt + 1,
            elapsed_s=st.elapsed_s + pred.expected_wall_s,
            tried_models=st.tried_models + (act.model,),
        )
        done = next_st.attempt >= 2 or next_st.elapsed_s >= st.budget_s
        return next_st, pred.p_pass, done


# ─────────────────────────────────────────────────────────────────────────────
# P3 MCTSRoutePlanner (UCB1 search over 1-step & 2-step execution trajectories)
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class MCTSPlan:
    """Typed output of :class:`MCTSRoutePlanner.plan`."""

    steps: List[RouteAction]
    expected_p_pass: float
    expected_wall_s: float
    expected_tokens: int
    utility: float
    reason: str
    ucb_trace: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def primary_model(self) -> str:
        return self.steps[0].model if self.steps else ""

    @property
    def primary_mode(self) -> str:
        return self.steps[0].mode if self.steps else "direct"

    @property
    def is_cascade(self) -> bool:
        return len(self.steps) > 1

    def to_dict(self) -> Dict[str, Any]:
        return {
            "steps": [asdict(s) for s in self.steps],
            "expected_p_pass": self.expected_p_pass,
            "expected_wall_s": self.expected_wall_s,
            "expected_tokens": self.expected_tokens,
            "utility": self.utility,
            "reason": self.reason,
            "ucb_trace": self.ucb_trace,
        }


@dataclass
class _ArmNode:
    trajectory: Tuple[RouteAction, ...]
    p_pass: float
    expected_wall_s: float
    expected_tokens: int
    uncertainty: float
    calibrated: bool
    base_utility: float
    visits: int = 0
    total_reward: float = 0.0

    @property
    def mean_reward(self) -> float:
        return self.total_reward / self.visits if self.visits > 0 else self.base_utility


class MCTSRoutePlanner:
    """P3 UCB1 planner over 1-step direct and 2-step verify-escalate trajectories."""

    def __init__(
        self,
        store: Optional[CapabilityProfileStore] = None,
        *,
        world_model: Optional[RouteWorldModel] = None,
        c_explore: float = 0.35,
        uncalibrated_bonus: float = 0.25,
        n_simulations: int = 48,
    ) -> None:
        self.store = store if store is not None else CapabilityProfileStore()
        self.world_model = world_model if world_model is not None else RouteWorldModel(self.store)
        self.c_explore = max(0.0, float(c_explore))
        self.uncalibrated_bonus = max(0.0, float(uncalibrated_bonus))
        self.n_simulations = max(8, int(n_simulations))

    def _default_mode_for(self, intent: str, effort: int, tool_count: int) -> str:
        if intent in _CODING_INTENTS:
            if effort >= 9:
                return "solve_debug"
            if intent in ("coding_multi", "greenfield", "refactor", "tool_heavy") or tool_count > 4:
                return "react"
            return "behavior"
        return "direct"

    def _utility(
        self,
        *,
        intent: str,
        p_pass: float,
        expected_wall_s: float,
        budget_s: float,
        is_cascade: bool,
    ) -> float:
        """Compute bounded utility balancing P(pass) vs latency under budget.

        - Fast intents (chat/logic/planning/workflow/spicy): reward speed
          strongly when accuracy is comparable or higher.
        - Coding/tool/repl intents: weight P(pass) much more heavily so a
          slower model with decisively higher pass rate beats a fast model
          that fails.
        """
        # Smooth latency efficiency factor in (0, 1].
        if intent in _FAST_INTENTS:
            # Speed matters a lot for interactive chat/planning/logic.
            lat_penalty = 0.14 * math.log1p(expected_wall_s / 12.0)
            score = p_pass - lat_penalty
        else:
            # Accuracy dominates coding/tool-heavy/repl tasks; mild latency tie-breaker.
            lat_penalty = 0.045 * math.log1p(expected_wall_s / 45.0)
            score = (1.15 * p_pass) - lat_penalty

        # Slight orchestration overhead penalty on 2-step cascades so a direct
        # winner isn't displaced unless the cascade meaningfully improves P(pass)/latency.
        if is_cascade:
            score -= 0.03

        if expected_wall_s > budget_s:
            over_ratio = (expected_wall_s - budget_s) / max(1.0, budget_s)
            score -= min(0.6, 0.35 * over_ratio)

        return round(score, 5)

    def _evaluate_trajectory(
        self,
        state: RouteState,
        trajectory: Tuple[RouteAction, ...],
    ) -> _ArmNode:
        if len(trajectory) == 1:
            act = trajectory[0]
            pred = self.world_model.predict_route(state, act)
            prof = self.store.get(act.model)
            calibrated = bool(prof and prof.calibrated) or (pred.prior_source != "uncalibrated")
            util = self._utility(
                intent=state.intent,
                p_pass=pred.p_pass,
                expected_wall_s=pred.expected_wall_s,
                budget_s=state.budget_s,
                is_cascade=False,
            )
            return _ArmNode(
                trajectory=trajectory,
                p_pass=pred.p_pass,
                expected_wall_s=pred.expected_wall_s,
                expected_tokens=pred.expected_tokens,
                uncertainty=pred.uncertainty,
                calibrated=calibrated,
                base_utility=util,
            )

        # 2-step verify-escalate trajectory: attempt 1 -> if fail, escalate to attempt 2.
        act1, act2 = trajectory[0], trajectory[1]
        p1 = self.world_model.predict_route(state, act1)
        st2 = RouteState(
            intent=state.intent,
            effort=act2.effort_step,
            queue_depth=state.queue_depth,
            ctx_tokens=state.ctx_tokens + p1.expected_tokens,
            tool_count=state.tool_count,
            budget_s=max(1.0, state.budget_s - p1.expected_wall_s),
            attempt=state.attempt + 1,
            elapsed_s=state.elapsed_s + p1.expected_wall_s,
            tried_models=state.tried_models + (act1.model,),
        )
        p2 = self.world_model.predict_route(st2, act2)

        # Independent-ish failure fallback probability (damped slightly for correlated difficulty).
        p_combined = _clamp01(p1.p_pass + (1.0 - p1.p_pass) * p2.p_pass * 0.92)
        exp_wall = p1.expected_wall_s + (1.0 - p1.p_pass) * p2.expected_wall_s
        exp_tokens = int(round(p1.expected_tokens + (1.0 - p1.p_pass) * p2.expected_tokens))
        unc = max(p1.uncertainty, p2.uncertainty)
        prof1, prof2 = self.store.get(act1.model), self.store.get(act2.model)
        calibrated = bool(prof1 and prof1.calibrated and prof2 and prof2.calibrated)

        util = self._utility(
            intent=state.intent,
            p_pass=p_combined,
            expected_wall_s=exp_wall,
            budget_s=state.budget_s,
            is_cascade=True,
        )
        return _ArmNode(
            trajectory=trajectory,
            p_pass=round(p_combined, 4),
            expected_wall_s=round(exp_wall, 3),
            expected_tokens=max(1, exp_tokens),
            uncertainty=round(unc, 4),
            calibrated=calibrated,
            base_utility=util,
        )

    def _build_candidates(
        self,
        state: RouteState,
        models: Sequence[str],
        *,
        allow_cascade: bool = True,
    ) -> List[Tuple[RouteAction, ...]]:
        mode = self._default_mode_for(state.intent, state.effort, state.tool_count)
        trajectories: List[Tuple[RouteAction, ...]] = []
        for m in models:
            trajectories.append((RouteAction(model=m, mode=mode, effort_step=state.effort),))

        # 2-step cascade trajectories: fast local attempt -> verify -> stronger escalation.
        # Only worthwhile on single-file / moderate coding when budget allows 2 attempts
        # and tool count isn't already deep multi-file (>4 tools -> direct strong lane).
        if (
            allow_cascade
            and len(models) >= 2
            and state.intent in ("coding_single", "refactor")
            and state.tool_count <= 4
            and state.budget_s >= 180.0
        ):
            # Pair faster models first -> higher-accuracy models second.
            ranked_fast = sorted(
                models,
                key=lambda m: (
                    -(self.store.get(m).decode_tps if self.store.get(m) else 0.0),
                    m,
                ),
            )
            ranked_strong = sorted(
                models,
                key=lambda m: (
                    -(self.store.get(m).score_for_intent(state.intent, ctx_tokens=state.ctx_tokens)[0]
                      if self.store.get(m) else 0.5),
                    m,
                ),
            )
            fast_m = ranked_fast[0]
            strong_m = next((m for m in ranked_strong if m != fast_m), None)
            if strong_m is not None:
                step1 = RouteAction(model=fast_m, mode="behavior", effort_step=min(6, state.effort))
                step2 = RouteAction(model=strong_m, mode="react", effort_step=min(10, max(7, state.effort + 2)))
                trajectories.append((step1, step2))
        return trajectories

    def plan(
        self,
        state: RouteState | Mapping[str, Any],
        *,
        candidates: Optional[Sequence[str]] = None,
        explore: bool = False,
        allow_cascade: bool = True,
    ) -> MCTSPlan:
        """Run UCB1 tree search over 1-step & 2-step trajectories and return :class:`MCTSPlan`."""
        st = self.world_model._coerce_state(state)
        models = list(candidates) if candidates is not None else self.store.model_ids()
        if not models:
            return MCTSPlan(
                steps=[],
                expected_p_pass=0.0,
                expected_wall_s=0.0,
                expected_tokens=0,
                utility=0.0,
                reason="no candidate models configured in CapabilityProfileStore",
                ucb_trace=[],
            )

        trajectories = self._build_candidates(st, models, allow_cascade=allow_cascade)
        arms = [self._evaluate_trajectory(st, t) for t in trajectories]

        # Run deterministic UCB1 rollouts (pure exploitation when explore=False,
        # exploration-aware UCB1 + uncalibrated bonus when explore=True).
        c_eff = self.c_explore if explore else 0.0
        u_bonus = self.uncalibrated_bonus if explore else 0.0

        total_visits = 0
        # Seed each arm with 1 visit so UCB1 is well-defined.
        for arm in arms:
            arm.visits = 1
            arm.total_reward = arm.base_utility + (u_bonus * arm.uncertainty if not arm.calibrated else 0.0)
            total_visits += 1

        for _ in range(self.n_simulations):
            best_arm = max(
                arms,
                key=lambda a: (
                    a.mean_reward
                    + c_eff * math.sqrt(math.log(total_visits + 1.0) / a.visits)
                    + (u_bonus * a.uncertainty if not a.calibrated else 0.0)
                ),
            )
            # Evaluate rollout through TransitionModel consistency check + world-model utility.
            rollout_r = best_arm.base_utility + (u_bonus * best_arm.uncertainty if not best_arm.calibrated else 0.0)
            best_arm.visits += 1
            best_arm.total_reward += rollout_r
            total_visits += 1

        # Select winning arm: highest UCB-weighted visit count (tie-break on mean_reward).
        if explore:
            winner = max(arms, key=lambda a: (a.visits, a.mean_reward))
        else:
            winner = max(arms, key=lambda a: (a.base_utility, a.p_pass, -a.expected_wall_s))

        trace = []
        for a in sorted(arms, key=lambda x: (-x.mean_reward, -x.visits)):
            ucb = a.mean_reward + c_eff * math.sqrt(math.log(total_visits + 1.0) / max(1, a.visits))
            trace.append({
                "steps": [f"{s.model}:{s.mode}@L{s.effort_step}" for s in a.trajectory],
                "p_pass": a.p_pass,
                "expected_wall_s": a.expected_wall_s,
                "expected_tokens": a.expected_tokens,
                "uncertainty": a.uncertainty,
                "calibrated": a.calibrated,
                "base_utility": a.base_utility,
                "visits": a.visits,
                "ucb_score": round(ucb, 5),
            })

        traj_label = " -> ".join(f"{s.model}({s.mode}@L{s.effort_step})" for s in winner.trajectory)
        if not winner.calibrated and explore:
            reason = (
                f"UCB1 exploration selected uncalibrated {traj_label} "
                f"(uncertainty={winner.uncertainty:.3f}, visits={winner.visits})"
            )
        else:
            reason = (
                f"MCTS selected {traj_label} for intent={st.intent} "
                f"(p_pass={winner.p_pass:.3f}, est_wall={winner.expected_wall_s:.1f}s, "
                f"utility={winner.base_utility:.4f})"
            )

        return MCTSPlan(
            steps=list(winner.trajectory),
            expected_p_pass=winner.p_pass,
            expected_wall_s=winner.expected_wall_s,
            expected_tokens=winner.expected_tokens,
            utility=winner.base_utility,
            reason=reason,
            ucb_trace=trace,
        )


def plan_route(
    intent: str,
    *,
    effort: int = 5,
    queue_depth: int = 0,
    ctx_tokens: int = 2048,
    tool_count: int = 0,
    budget_s: float = 300.0,
    store: Optional[CapabilityProfileStore] = None,
    world_model: Optional[RouteWorldModel] = None,
    candidates: Optional[Sequence[str]] = None,
    explore: bool = False,
    allow_cascade: bool = True,
) -> MCTSPlan:
    """Convenience entry point for ``route_capability_lane()``."""
    st_store = store if store is not None else (
        world_model.store if world_model is not None else CapabilityProfileStore()
    )
    wm = world_model if world_model is not None else RouteWorldModel(st_store)
    planner = MCTSRoutePlanner(st_store, world_model=wm)
    state = RouteState(
        intent=intent,
        effort=effort,
        queue_depth=queue_depth,
        ctx_tokens=ctx_tokens,
        tool_count=tool_count,
        budget_s=budget_s,
    )
    return planner.plan(state, candidates=candidates, explore=explore, allow_cascade=allow_cascade)


__all__ = [
    "CANONICAL_INTENTS",
    "INTENT_ALIASES",
    "INTENT_DIMENSION_WEIGHTS",
    "ModelCapabilityProfile",
    "CapabilityProfileStore",
    "RouteState",
    "RouteAction",
    "RoutePrediction",
    "RouteWorldModel",
    "MCTSPlan",
    "MCTSRoutePlanner",
    "canonical_intent",
    "default_profiles_path",
    "plan_route",
]
