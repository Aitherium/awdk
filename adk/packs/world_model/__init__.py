"""World model pack — World Models v2 dual-plane imagination, hypothesis VoI,
observation, surprise, enrollment gating, and learn-safely exploration.

Registers seven tools:
  - wm_observe: buffer transitions into the world model (training/journal plane)
  - wm_surprise: compute prediction error (surprise) for anomaly detection
  - wm_status: get training + fast-plane health status
  - env_enroll: enroll an EnvironmentAdapter and persist sandbox proof
  - wm_imagine: fast "AWWM" v2 latent rollout & risk-sensitive scoring (CVaR/minimax/expected)
  - wm_hypothesize: Bayesian causal hypothesis falsification & highest-VoI probe selection
  - wm_enroll_check: structured sandbox-proof readiness verdict for gating mutating tools

Also exposes explore() and CursorWorldAdapter for learn-safely exploration loops
(importable via `from adk.packs.world_model.safe_explore import explore`).

All tools are fail-soft dict-returners with lazy imports so `torch` and
`awpredict` are never loaded at pack import or registration time.
"""

from __future__ import annotations

import logging

logger = logging.getLogger("world_model_pack")

PACK_ID = "world-model"

_TOOL_NAMES = [
    "wm_observe",
    "wm_surprise",
    "wm_status",
    "env_enroll",
    "wm_imagine",
    "wm_hypothesize",
    "wm_enroll_check",
]


def register(registry) -> int:
    """Register all world-model pack tools. Returns the number registered.

    Each tool fails soft with actionable guidance; one bad tool never sinks
    the pack.
    """
    try:
        from . import tools as t
    except Exception as exc:
        logger.warning(
            "world_model pack unavailable (%s) — 0 tools registered",
            exc,
        )
        return 0

    try:
        from .env_enroll import env_enroll as _enroll_fn
        t.env_enroll = _enroll_fn
    except Exception as exc:
        logger.debug("world_model: env_enroll unavailable: %s", exc)

    n = 0
    for name in _TOOL_NAMES:
        fn = getattr(t, name, None)
        if not callable(fn):
            logger.debug("world_model: missing tool %s", name)
            continue
        try:
            registry.register(fn)
            n += 1
        except Exception as exc:
            logger.debug("world_model: skip tool %s: %s", name, exc)

    logger.info("World model pack registered %d wm_* tools", n)
    return n
