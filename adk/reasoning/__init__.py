"""Tiered reasoning for AitherOS — the enterprise differentiator.

OpenClaw and Hermes are great personal agents. AitherOS goes further:

* **Local orchestrator by default** — cheap, fast, no token cost. Most turns
  go to a mid-sized local model (Qwen, Mistral, DeepSeek-R1:8b, etc.) running
  through Genesis / vLLM / llama.cpp.
* **Frontier reasoning on demand** — when a task is hard or the user asks for
  it, escalate to the strongest model the operator has configured (GPT-5,
  Claude Opus, DeepSeek-R1:70b, o3, NVIDIA Nemotron Ultra, etc.).
* **Long-horizon planning via MCTS** — Monte Carlo Tree Search expands a
  plan space using the orchestrator for rollouts and the reasoning model for
  value estimation. Real planning, not just chain-of-thought.

The router and planner here are **transport-agnostic**: they speak to
:class:`adk.core.model.ModelBackend` instances, so the same code paths
work for llama.cpp on a laptop and a managed cluster behind ``MicroScheduler``.

Public API::

    from adk.reasoning import (
        ModelTier, TierAssignment, ReasoningConfig, ReasoningRouter,
        MCTSPlanner, PlanNode, PlanResult,
    )
"""

from __future__ import annotations

from .tiers import (
    DEFAULT_CONFIG_PATH,
    LONG_CONTEXT_TOKEN_THRESHOLD,
    ModelTier,
    ReasoningConfig,
    ReasoningRouter,
    RouteDecision,
    TierAssignment,
    TierSpec,
    classify_effort,
    load_config,
    route_capability_lane,
    save_config,
)
from .planner import MCTSPlanner, PlanNode, PlanResult
from .cem import CEMPlanner, CEMResult, CEMRound, DEFAULT_HINTS
from .speculative import SpeculativeBackend, SpeculativeStats, pairwise_vote
from .verified_consensus import (
    BranchOutcome,
    VerifiedConsensusBackend,
    VerifiedConsensusTrace,
    run_quant_grounding,
    run_verified_consensus,
    should_run_quant_grounding,
)
from .referee_gate import (
    CitationCheckResult,
    SpecArbiterResult,
    build_spec_arbiter_prompt,
    check_edits_since_test,
    parse_spec_arbiter_verdict,
    verify_citations_on_disk,
)

__all__ = [
    "DEFAULT_CONFIG_PATH",
    "LONG_CONTEXT_TOKEN_THRESHOLD",
    "ModelTier",
    "TierSpec",
    "TierAssignment",
    "RouteDecision",
    "ReasoningConfig",
    "ReasoningRouter",
    "classify_effort",
    "route_capability_lane",
    "load_config",
    "save_config",
    "MCTSPlanner",
    "PlanNode",
    "PlanResult",
    "CEMPlanner",
    "CEMResult",
    "CEMRound",
    "DEFAULT_HINTS",
    "SpeculativeBackend",
    "SpeculativeStats",
    "pairwise_vote",
    "VerifiedConsensusBackend",
    "run_verified_consensus",
    "VerifiedConsensusTrace",
    "BranchOutcome",
    "should_run_quant_grounding",
    "run_quant_grounding",
    "CitationCheckResult",
    "SpecArbiterResult",
    "verify_citations_on_disk",
    "parse_spec_arbiter_verdict",
    "build_spec_arbiter_prompt",
    "check_edits_since_test",
    "UnifiedMCTS",
    "MCTSConfig",
    "MCTSResult",
    "MCTSEnvironment",
]

from .mcts import UnifiedMCTS, MCTSConfig, MCTSResult, MCTSEnvironment  # noqa: E402,F401


def __getattr__(name: str):  # PEP 562: lazy subpackages
    """``adk.reasoning.solve`` loads on first access, never at ``import adk.reasoning``.

    The general reasoning loop (and the ARC eval behind it) may pull numpy; the
    tiered router above must stay importable without it.
    """
    if name == "solve":
        import importlib

        module = importlib.import_module(".solve", __name__)
        globals()[name] = module
        return module
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
