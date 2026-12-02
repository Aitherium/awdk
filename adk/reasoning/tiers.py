"""Model tiers, per-tier configuration, and the reasoning router.

Three tiers map to AitherOS's standard effort budget (see
``AitherOS/config/agent_kernel.yaml``)::

    Effort 1-2   →  ModelTier.FAST           small local model (~1-3B)
    Effort 3-6   →  ModelTier.ORCHESTRATOR   mid local model  (~7-14B) — default
    Effort 7-10  →  ModelTier.REASONING      frontier reasoning model

A user can pin a request to a specific tier at the API or CLI level
(``aither reason ...`` forces REASONING; ``aither chat ...`` uses default
routing). Operators can rebind tiers to any backend via :func:`save_config`
or the ``aither model tier`` CLI.

Configuration is stored at ``~/.aither/reasoning.json``::

    {
      "version": 1,
      "default_tier": "orchestrator",
      "tiers": {
        "fast":         {"backend": "llamacpp", "model": "default"},
        "orchestrator": {"backend": "llamacpp", "model": "default"},
        "reasoning":    {"backend": "anthropic","model": "claude-opus-4-1"}
      }
    }
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from adk.core.model import ModelBackend

log = logging.getLogger(__name__)

CONFIG_VERSION = 1


def _compute_default_config_path() -> Path:
    """Resolve the default reasoning-config path, honoring ``AITHER_HOME``.

    Exposed as a helper so tests can verify the env-var contract without
    reloading the module (which would create zombie ``ModelTier`` enums and
    break ``is`` comparisons elsewhere).
    """
    return Path(
        os.environ.get("AITHER_HOME", str(Path.home()))
    ).expanduser() / ".aither" / "reasoning.json"


DEFAULT_CONFIG_PATH = _compute_default_config_path()


# ---------------------------------------------------------------------------
# Tier enum + specs
# ---------------------------------------------------------------------------


class ModelTier(str, Enum):
    """Three reasoning tiers + perception, ordered cheapest → strongest.

    PERCEPTION is a modality tier for vision/multimodal requests, independent
    of effort-based routing.
    """

    FAST = "fast"
    ORCHESTRATOR = "orchestrator"
    REASONING = "reasoning"
    PERCEPTION = "perception"

    @classmethod
    def from_str(cls, value: str | "ModelTier") -> "ModelTier":
        if isinstance(value, cls):
            return value
        # Accept enum-likes from reloaded modules (different class identity
        # but same value), as well as any object exposing ``.value``.
        raw = getattr(value, "value", value)
        key = str(raw).strip().lower()
        for tier in cls:
            if tier.value == key:
                return tier
        raise ValueError(f"unknown model tier: {value!r}")

    @property
    def rank(self) -> int:
        """Ordering: FAST=0, ORCHESTRATOR=1, REASONING=2, PERCEPTION=3 (modality)."""
        return {"fast": 0, "orchestrator": 1, "reasoning": 2, "perception": 3}[self.value]


def _setup_help(provider: str) -> str:
    """Guided-onboarding error text for a missing provider key (owner directive:
    errors must guide the user step-by-step, not dead-end)."""
    try:
        from adk.llm.onboarding import missing_key_message
        return missing_key_message(provider)
    except Exception:
        return f"{provider} backend requires {provider.upper()}_API_KEY"


@dataclass(slots=True)
class TierSpec:
    """How a single tier is wired."""

    backend: str           # "llamacpp" | "vllm" | "openai" | "anthropic" | "deepseek" | "moonshot" | "genesis" | "auto"
    model: str             # provider model id, e.g. "qwen2.5:14b", "claude-opus-4-1"
    max_tokens: int | None = None
    temperature: float = 0.7
    base_url: str | None = None     # optional override (e.g., custom vLLM endpoint)
    notes: str = ""        # operator-facing comment

    def to_json(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None and v != ""}


# Sensible defaults if no config file is present.
_DEFAULT_TIERS: dict[ModelTier, TierSpec] = {
    ModelTier.FAST: TierSpec(
        backend="auto", model="qwen2.5:1.5b",
        max_tokens=512, temperature=0.4,
        notes="Snap responses, classifications, lightweight tool calls.",
    ),
    ModelTier.ORCHESTRATOR: TierSpec(
        backend="auto", model="qwen2.5:14b",
        max_tokens=4096, temperature=0.7,
        notes="Default workhorse. Most agent turns route here.",
    ),
    ModelTier.REASONING: TierSpec(
        backend="auto", model="deepseek-r1:70b",
        max_tokens=8192, temperature=0.4,
        notes="Long-horizon reasoning, MCTS evaluation, hard analysis.",
    ),
    ModelTier.PERCEPTION: TierSpec(
        backend="auto", model="qwen-vl:7b",
        max_tokens=2048, temperature=0.7,
        notes="Vision/multimodal requests. Image analysis, OCR, visual reasoning.",
    ),
}


# ---------------------------------------------------------------------------
# Persisted config
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ReasoningConfig:
    """File-backed reasoning configuration."""

    default_tier: ModelTier = ModelTier.ORCHESTRATOR
    tiers: dict[ModelTier, TierSpec] = field(
        default_factory=lambda: {t: TierSpec(**asdict(s)) for t, s in _DEFAULT_TIERS.items()}
    )
    version: int = CONFIG_VERSION

    def get(self, tier: ModelTier | str) -> TierSpec:
        return self.tiers[ModelTier.from_str(tier)]

    def set(self, tier: ModelTier | str, spec: TierSpec) -> None:
        self.tiers[ModelTier.from_str(tier)] = spec

    def to_json(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "default_tier": self.default_tier.value,
            "tiers": {t.value: s.to_json() for t, s in self.tiers.items()},
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "ReasoningConfig":
        version = int(data.get("version", CONFIG_VERSION))
        if version > CONFIG_VERSION:
            log.warning(
                "reasoning.json version=%s is newer than supported (%s)",
                version, CONFIG_VERSION,
            )
        default_tier = ModelTier.from_str(data.get("default_tier", "orchestrator"))
        tiers: dict[ModelTier, TierSpec] = {}
        for key, spec_data in (data.get("tiers") or {}).items():
            try:
                tier = ModelTier.from_str(key)
            except ValueError:
                log.warning("ignoring unknown tier %r in reasoning.json", key)
                continue
            tiers[tier] = TierSpec(
                backend=str(spec_data.get("backend", "auto")),
                model=str(spec_data.get("model", "")),
                max_tokens=spec_data.get("max_tokens"),
                temperature=float(spec_data.get("temperature", 0.7)),
                base_url=spec_data.get("base_url"),
                notes=str(spec_data.get("notes", "")),
            )
        # Fill in any tier that wasn't present in the file.
        for tier, default in _DEFAULT_TIERS.items():
            tiers.setdefault(tier, TierSpec(**asdict(default)))
        return cls(default_tier=default_tier, tiers=tiers, version=CONFIG_VERSION)


def load_config(path: Path | None = None) -> ReasoningConfig:
    """Load the reasoning config, falling back to defaults if absent."""
    p = path or DEFAULT_CONFIG_PATH
    if not p.is_file():
        return ReasoningConfig()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("could not read %s (%s) — using defaults", p, exc)
        return ReasoningConfig()
    return ReasoningConfig.from_json(data)


def save_config(config: ReasoningConfig, path: Path | None = None) -> Path:
    """Persist the reasoning config, creating parent dirs as needed."""
    p = path or DEFAULT_CONFIG_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(config.to_json(), indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return p


# ---------------------------------------------------------------------------
# Effort → tier classification
# ---------------------------------------------------------------------------


def classify_effort(effort: int | float) -> ModelTier:
    """Map an effort score (1-10) to the right tier.

    Mirrors ``AitherOS/lib/core/EffortScaler`` so an agent dispatched at
    effort 8 ends up at the same tier whether it ran inside Genesis or
    inside an ``aither_adk`` binary on a laptop.
    """
    try:
        e = int(effort)
    except (TypeError, ValueError):
        e = 4
    if e <= 2:
        return ModelTier.FAST
    if e <= 6:
        return ModelTier.ORCHESTRATOR
    return ModelTier.REASONING


# ---------------------------------------------------------------------------
# 2D (Intent × Effort) Capability Router
# ---------------------------------------------------------------------------

LONG_CONTEXT_TOKEN_THRESHOLD = 32_768

_DIRECT_LOW_EFFORT_INTENTS = frozenset({
    "chat",
    "voice",
    "lookup",
    "conversation",
    "question",
    "spicy_chat",
})

_FAST_LOCAL_STRENGTH_INTENTS = frozenset({
    "planning",
    "logic",
    "workflow",
    "world_model",
    "context",
    "vision",
    "perception",
    "analysis",
    "research",
    "business",
    "document",
    "calendar",
    "email",
    "generation",
})

_SINGLE_FILE_CODING_INTENTS = frozenset({
    "coding",
    "code",
    "coding_single",
    "debug",
    "bugfix",
    "fix",
    "patch",
    "command",
    "creation",
})

_DEEP_CODING_DIRECT_INTENTS = frozenset({
    "refactor",
    "greenfield",
    "repl",
    "aitherzero",
    "architecture",
    "multi_file_coding",
    "coding_multi",
    "tool_heavy",
})

_CAPABILITY_EFFORT_BUDGETS: tuple[tuple[int, int], ...] = (
    (2, 0),
    (4, 384),
    (6, 768),
    (8, 1280),
    (10, 2048),
)


def _budget_for_effort(effort: int) -> int:
    for upper, budget in _CAPABILITY_EFFORT_BUDGETS:
        if effort <= upper:
            return budget
    return _CAPABILITY_EFFORT_BUDGETS[-1][1]


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """Typed output of the 2D ``(Intent × Effort)`` capability router."""

    lane: str                   # "fast_local" | "deep_coding" | "long_ctx_local"
    execution_mode: str         # "direct" | "behavior" | "solve_debug"
    effort: int                 # clamped 1..10
    reasoning_budget: int       # 0, 384, 768, 1280, 2048
    escalate_lane: str | None   # immediate fallback lane on verify_cmd failure
    reason: str


def route_capability_lane(
    intent: str,
    effort: int | float,
    *,
    tool_count: int = 0,
    multi_file: bool = False,
    context_tokens: int = 0,
    profile_store: Any = None,
    world_model: Any = None,
    lane_models: dict[str, str] | None = None,
    budget_s: float = 300.0,
    explore: bool = False,
) -> RouteDecision:
    """Route a turn across ``(intent, effort, tool_count, multi_file, context_tokens)``.

    When *profile_store* or *world_model* AND *lane_models* (mapping lane names
    such as ``"fast_local"``, ``"deep_coding"``, ``"long_ctx_local"`` to model
    IDs) are supplied, delegates to :func:`adk.reasoning.capability_profiles.plan_route`
    (P3 UCB1 MCTS + ``RouteWorldModel``) so live benchmark profiles and online
    ``observe()`` outcomes automatically adapt lane selection.

    Otherwise applies the empirical static 2D capability-lane policy:
      - ``context_tokens > 32_768`` → ``long_ctx_local`` (131k ctx, escalate to ``deep_coding``).
      - ``chat`` / ``voice`` / ``lookup`` (``L1–2``) → ``fast_local`` (``direct``, ``budget=0``).
      - ``planning`` / ``logic`` / ``workflow`` / ``world_model`` / ``context`` / ``vision``
        (``L3–7``, ``tool_count <= 4``, not multi-file) → ``fast_local`` (``behavior``,
        ``budget=384..1280``) — plays to Bonsai 2.5's empirical wins in 4× less time.
      - Single-file ``coding``/``debug`` (``L3–6``, ``tool_count <= 4``, ``not multi_file``) →
        ``fast_local`` (``behavior``) with ``escalate_lane="deep_coding"`` on ``verify_cmd``
        failure (skipping 240s ReAct cascade burn).
      - Multi-file ``refactor`` / ``greenfield`` / ``repl`` / ``aitherzero`` / high-tool
        (``tool_count > 4``) / ``L7–10`` coding → ``deep_coding`` DIRECT on Turn 1
        (``behavior`` for ``L1–8``, ``solve_debug`` for ``L9–10``).
    """
    intent_norm = (intent or "chat").strip().lower().replace("-", "_").replace(" ", "_")
    try:
        eff = max(1, min(10, int(effort)))
    except (TypeError, ValueError):
        eff = 4
    tools_n = max(0, int(tool_count or 0))
    ctx_n = max(0, int(context_tokens or 0))
    budget = _budget_for_effort(eff)

    # Optional empirical MCTS + RouteWorldModel override when profile store is provided
    if (profile_store is not None or world_model is not None) and lane_models:
        try:
            from adk.reasoning.capability_profiles import plan_route

            if ctx_n > LONG_CONTEXT_TOKEN_THRESHOLD:
                mcts_intent = "long_context"
            elif tools_n > 4:
                mcts_intent = "tool_heavy"
            elif intent_norm in _SINGLE_FILE_CODING_INTENTS:
                mcts_intent = "coding_multi" if multi_file else "coding_single"
            else:
                mcts_intent = intent_norm

            model_to_lane = {m: ln for ln, m in lane_models.items() if m}
            candidates = list(model_to_lane.keys())
            if candidates:
                plan = plan_route(
                    mcts_intent,
                    effort=eff,
                    ctx_tokens=ctx_n or 2048,
                    tool_count=tools_n,
                    budget_s=budget_s,
                    store=profile_store,
                    world_model=world_model,
                    candidates=candidates,
                    explore=explore,
                )
                chosen_lane = model_to_lane.get(plan.primary_model)
                if chosen_lane:
                    esc_lane = (
                        model_to_lane.get(plan.steps[1].model)
                        if plan.is_cascade and len(plan.steps) > 1
                        else None
                    )
                    mode = plan.primary_mode or ("direct" if eff <= 2 else "behavior")
                    if chosen_lane == "deep_coding" and eff >= 9 and mode != "solve_debug":
                        mode = "solve_debug"
                    return RouteDecision(
                        lane=chosen_lane,
                        execution_mode=mode,
                        effort=eff,
                        reasoning_budget=budget,
                        escalate_lane=esc_lane,
                        reason=(
                            f"mcts({plan.primary_model}, p={plan.expected_p_pass:.2f}, "
                            f"wall={plan.expected_wall_s:.1f}s): {plan.reason}"
                        ),
                    )
        except Exception as exc:  # noqa: BLE001 - fail open to deterministic rules
            log.debug("MCTS capability profile routing skipped (%s); using static 2D policy", exc)

    # 1. Long-context gate (>32k tokens) -> 131k long_ctx_local (or deep_coding fallback)
    if ctx_n > LONG_CONTEXT_TOKEN_THRESHOLD:
        mode = "solve_debug" if (eff >= 9 and (
            intent_norm in _DEEP_CODING_DIRECT_INTENTS
            or intent_norm in _SINGLE_FILE_CODING_INTENTS
            or multi_file
        )) else ("direct" if eff <= 2 else "behavior")
        return RouteDecision(
            lane="long_ctx_local",
            execution_mode=mode,
            effort=eff,
            reasoning_budget=budget,
            escalate_lane="deep_coding",
            reason=f"context_tokens={ctx_n} > {LONG_CONTEXT_TOKEN_THRESHOLD} -> long_ctx_local",
        )

    is_deep_coding_intent = intent_norm in _DEEP_CODING_DIRECT_INTENTS
    is_coding_intent = intent_norm in _SINGLE_FILE_CODING_INTENTS or is_deep_coding_intent

    # 2. Direct deep-coding lane on Turn 1 (skip fast_local cascade)
    if (
        is_deep_coding_intent
        or tools_n > 4
        or (multi_file and (is_coding_intent or eff >= 4))
        or (is_coding_intent and eff >= 7)
    ):
        mode = "solve_debug" if eff >= 9 else "behavior"
        why_bits: list[str] = []
        if is_deep_coding_intent:
            why_bits.append(f"intent={intent_norm}")
        if multi_file:
            why_bits.append("multi_file")
        if tools_n > 4:
            why_bits.append(f"tools={tools_n}>4")
        if is_coding_intent and eff >= 7:
            why_bits.append(f"coding L{eff}")
        return RouteDecision(
            lane="deep_coding",
            execution_mode=mode,
            effort=eff,
            reasoning_budget=budget,
            escalate_lane=None,
            reason=f"{', '.join(why_bits)} -> deep_coding direct ({mode})",
        )

    # 3. Fast no-think direct path (L1-L2 non-coding / simple triage)
    if eff <= 2 and not is_coding_intent:
        return RouteDecision(
            lane="fast_local",
            execution_mode="direct",
            effort=eff,
            reasoning_budget=0,
            escalate_lane=None,
            reason=f"{intent_norm} L{eff} -> fast_local direct no-think",
        )

    # 4. Single-file coding/debug (L1-6, tool_count <= 4, not multi_file)
    if is_coding_intent:
        mode = "direct" if eff <= 2 else "behavior"
        return RouteDecision(
            lane="fast_local",
            execution_mode=mode,
            effort=eff,
            reasoning_budget=budget,
            escalate_lane="deep_coding",
            reason=(
                f"single-file {intent_norm} L{eff} (tools={tools_n}) -> "
                f"fast_local {mode} with deep_coding escalation on verify failure"
            ),
        )

    # 5. Bonsai empirical strength intents (planning/logic/workflow/world_model/context/vision)
    #    and general chat/voice/lookup up through L7 stay on fast_local (4x faster).
    if eff <= 7 and (
        intent_norm in _FAST_LOCAL_STRENGTH_INTENTS
        or intent_norm in _DIRECT_LOW_EFFORT_INTENTS
        or intent_norm == "default"
    ):
        return RouteDecision(
            lane="fast_local",
            execution_mode="behavior",
            effort=eff,
            reasoning_budget=budget,
            escalate_lane="deep_coding" if eff >= 6 else None,
            reason=f"{intent_norm} L{eff} -> fast_local behavior (budget={budget})",
        )

    # 6. L8-10 high-effort synthesis -> deep_coding / reasoning lane
    if eff >= 8:
        mode = "solve_debug" if eff >= 9 else "behavior"
        return RouteDecision(
            lane="deep_coding",
            execution_mode=mode,
            effort=eff,
            reasoning_budget=budget,
            escalate_lane=None,
            reason=f"{intent_norm} L{eff} -> deep_coding ({mode})",
        )

    # Fallback for any unrecognized custom intent at L3-L7
    return RouteDecision(
        lane="fast_local",
        execution_mode="behavior",
        effort=eff,
        reasoning_budget=budget,
        escalate_lane="deep_coding" if eff >= 6 else None,
        reason=f"{intent_norm} L{eff} -> fast_local behavior",
    )


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class TierAssignment:
    """Resolved tier for a single request: which tier and which backend."""

    tier: ModelTier
    spec: TierSpec
    backend: ModelBackend


class ReasoningRouter:
    """Picks the right tier + backend per request.

    The router is intentionally tiny so it stays cheap to construct per turn
    while caching backends so we don't recreate HTTP clients.
    """

    def __init__(self, config: ReasoningConfig | None = None):
        self.config = config or load_config()
        self._backend_cache: dict[tuple[str, str, str | None], ModelBackend] = {}

    # -- core resolution ------------------------------------------------------

    def resolve(
        self,
        *,
        tier: ModelTier | str | None = None,
        effort: int | float | None = None,
    ) -> TierAssignment:
        """Resolve the (tier, spec, backend) for this call.

        Precedence: explicit ``tier`` arg → ``effort`` classification →
        configured default tier.
        """
        if tier is not None:
            chosen = ModelTier.from_str(tier)
        elif effort is not None:
            chosen = classify_effort(effort)
        else:
            chosen = self.config.default_tier

        spec = self.config.get(chosen)
        backend = self._materialize(spec)
        return TierAssignment(tier=chosen, spec=spec, backend=backend)

    # -- backend instantiation -----------------------------------------------

    def _materialize(self, spec: TierSpec) -> ModelBackend:
        key = (spec.backend, spec.model, spec.base_url)
        cached = self._backend_cache.get(key)
        if cached is not None:
            return cached

        backend = self._build_backend(spec)
        self._backend_cache[key] = backend
        return backend

    def _build_backend(self, spec: TierSpec) -> ModelBackend:
        """Construct a backend for a tier spec.

        Honors ``spec.backend == "auto"`` by delegating to
        :func:`adk.core.model.auto_backend`. Otherwise builds the
        requested kind directly from the same factory pool.
        """
        # Local import to keep ``adk.reasoning`` import-cheap.
        from adk.core.model import auto_backend
        from adk.core.backends.anthropic import AnthropicBackend
        from adk.core.backends.openai_compat import (
            DeepSeekBackend,
            LlamaCppBackend,
            OpenAIBackend,
            VLLMBackend,
        )

        from adk.legacy_backend import migrate_backend_name

        kind = migrate_backend_name((spec.backend or "auto").lower().strip(), "reasoning tier")
        model = spec.model or "auto"

        if kind == "auto":
            return auto_backend(model=model or None)
        if kind == "vllm":
            base_url = spec.base_url or os.environ.get("AITHER_VLLM_URL") or ""
            if not base_url:
                raise RuntimeError("vllm backend requires base_url or AITHER_VLLM_URL")
            return VLLMBackend(base_url=base_url, model=model)
        if kind == "openai":
            key = os.environ.get("OPENAI_API_KEY")
            if not key:
                raise RuntimeError("openai backend requires OPENAI_API_KEY")
            return OpenAIBackend(api_key=key, model=model, base_url=spec.base_url or None)
        if kind == "anthropic":
            key = os.environ.get("ANTHROPIC_API_KEY")
            if not key:
                raise RuntimeError(_setup_help("anthropic"))
            return AnthropicBackend(api_key=key, model=model)
        if kind == "deepseek":
            key = os.environ.get("DEEPSEEK_API_KEY")
            if not key:
                raise RuntimeError(_setup_help("deepseek"))
            return DeepSeekBackend(api_key=key, model=model)
        if kind in ("moonshot", "kimi"):
            key = os.environ.get("MOONSHOT_API_KEY")
            if not key:
                raise RuntimeError(_setup_help("moonshot"))
            from adk.core.backends.openai_compat import MoonshotBackend
            return MoonshotBackend(api_key=key, model=model)
        if kind == "llamacpp":
            host = (spec.base_url or os.environ.get("AITHER_LLAMACPP_URL")
                    or "http://127.0.0.1:8080")
            return LlamaCppBackend(base_url=host, model=model)
        if kind == "genesis":
            # When AitherOS Genesis is reachable, route through it for VRAM
            # coordination via MicroScheduler. We model it as an OpenAI-compat
            # endpoint hosted at AITHER_URL.
            base_url = spec.base_url or os.environ.get("AITHER_URL") or ""
            if not base_url:
                raise RuntimeError("genesis backend requires base_url or AITHER_URL")
            return VLLMBackend(base_url=base_url.rstrip("/") + "/v1", model=model)

        raise RuntimeError(f"unknown backend kind: {kind!r}")

    # -- introspection --------------------------------------------------------

    def describe(self) -> dict[str, Any]:
        """Human-friendly summary for ``aither model show``."""
        return {
            "default_tier": self.config.default_tier.value,
            "tiers": {
                t.value: {
                    "backend": s.backend,
                    "model": s.model,
                    "temperature": s.temperature,
                    "max_tokens": s.max_tokens,
                    "base_url": s.base_url,
                    "notes": s.notes,
                }
                for t, s in self.config.tiers.items()
            },
        }
