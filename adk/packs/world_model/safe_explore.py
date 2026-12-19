"""Learn-safely explore loop — Curiosity-driven epsilon-greedy exploration
with optional World Models v2 CVaR lookahead gating.

Implements a simple but effective learn-safely policy: pick actions that balance
exploration (random) with exploitation (curiosity-seeking via surprise) and
optional fast-plane ``wm_imagine`` risk-tail pruning so catastrophic actions are
filtered before stepping the environment.

The loop respects a hard budget cap and logs transitions for the world model.
Every step is executed through the caller's adapter; no retries on failure.

CursorWorldAdapter provides a minimal built-in deterministic grid world for
testing the loop without external dependencies.
"""

from __future__ import annotations

import logging
import random
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("world_model_explore")


class CursorWorldAdapter:
    """Deterministic 12x12 cursor grid world for sandbox testing.

    The cursor is a single cell that moves under actions [0..3] (up, down,
    left, right), leaves a trail behind, and clamps at edges.
    Action 4 paints a trail at the current cell without moving.
    Actions 5+ are no-ops.

    Fully deterministic: the same action always produces the same result.
    Perfect for tabular world-model learning.

    Contract:
        Conforms to world_model.contracts.EnvironmentAdapter.
    """

    CURSOR_COLOR = 2
    TRAIL_COLOR = 3

    def __init__(self, grid_size: int = 12, seed: int = 0) -> None:
        self.grid_size = grid_size
        self.seed = seed
        self._cursor_row = grid_size // 2
        self._cursor_col = grid_size // 2
        self._grid = [[0] * grid_size for _ in range(grid_size)]
        self._grid[self._cursor_row][self._cursor_col] = self.CURSOR_COLOR
        self.domain = "sandbox"

    def observe(self, env_state: Any = None) -> str:
        """Convert grid state to a hashable string representation."""
        if env_state is not None:
            return str(env_state)
        lines = []
        for row in self._grid:
            lines.append("".join(str(c) for c in row))
        return "|".join(lines)

    def actions(self) -> Sequence[int]:
        """Return the discrete action vocabulary: [0, 1, 2, 3, 4, 5, 6]."""
        return [0, 1, 2, 3, 4, 5, 6]

    def step(self, action: int) -> Tuple[str, float, bool, Dict[str, Any]]:
        """Execute an action and return (next_obs, reward, done, info)."""
        action = int(action)
        old_row, old_col = self._cursor_row, self._cursor_col

        if action == 0:  # up
            self._cursor_row = max(0, self._cursor_row - 1)
        elif action == 1:  # down
            self._cursor_row = min(self.grid_size - 1, self._cursor_row + 1)
        elif action == 2:  # left
            self._cursor_col = max(0, self._cursor_col - 1)
        elif action == 3:  # right
            self._cursor_col = min(self.grid_size - 1, self._cursor_col + 1)
        elif action == 4:  # paint trail at cursor (no move)
            self._grid[self._cursor_row][self._cursor_col] = self.TRAIL_COLOR
            self._grid[self._cursor_row][self._cursor_col] = self.CURSOR_COLOR

        if (self._cursor_row, self._cursor_col) != (old_row, old_col):
            self._grid[old_row][old_col] = self.TRAIL_COLOR
            self._grid[self._cursor_row][self._cursor_col] = self.CURSOR_COLOR

        next_obs = self.observe()
        reward = 0.0
        done = False

        return next_obs, reward, done, {"action": action, "moved": True}


def explore(
    adapter: Any,
    budget: int,
    epsilon: float = 0.3,
    wm_observe_fn: Any = None,
    wm_imagine_fn: Any = None,
    risk: str = "cvar",
    cvar_alpha: float = 0.25,
    lookahead_horizon: int = 1,
    min_cvar_score: Optional[float] = None,
) -> Dict[str, Any]:
    """Learn-safely explore loop: epsilon-greedy curiosity-seeking with optional
    World Models v2 CVaR lookahead pruning.

    Args:
        adapter: An EnvironmentAdapter (conforms to contracts.EnvironmentAdapter).
        budget: Maximum number of steps to execute.
        epsilon: Exploration probability (default 0.3).
        wm_observe_fn: Callable to record transitions.
        wm_imagine_fn: Optional World Models v2 ``wm_imagine`` callable for
            risk-aware action lookahead before stepping.
        risk: Risk aggregation mode passed to ``wm_imagine_fn`` (default ``"cvar"``).
        cvar_alpha: Lower-tail quantile passed to ``wm_imagine_fn`` (default ``0.25``).
        lookahead_horizon: Lookahead steps passed to ``wm_imagine_fn`` (default ``1``).
        min_cvar_score: Optional lower bound; candidate actions scored below
            this threshold by ``wm_imagine_fn`` are pruned before selection.

    Returns:
        Dict with ``steps``, ``transitions_recorded``, ``mean_surprise_start``,
        ``mean_surprise_end``, ``budget_exhausted``, ``degraded``, and
        ``pruned_actions``.
    """
    for method_name in ("observe", "step", "actions"):
        if not hasattr(adapter, method_name) or not callable(getattr(adapter, method_name)):
            logger.error("adapter missing %s() method", method_name)
            return {
                "steps": 0,
                "transitions_recorded": 0,
                "mean_surprise_start": None,
                "mean_surprise_end": None,
                "budget_exhausted": False,
                "degraded": True,
                "pruned_actions": 0,
            }

    try:
        from . import tools as wm_tools
        if wm_observe_fn is None:
            wm_observe_fn = wm_tools.wm_observe
        wm_surprise_fn = wm_tools.wm_surprise
    except ImportError:
        logger.warning("Could not import wm tools; no WM recording")
        wm_observe_fn = None
        wm_surprise_fn = None

    domain = getattr(adapter, "domain", "sandbox")
    actions = list(adapter.actions())
    if not actions:
        logger.error("adapter returned empty actions()")
        return {
            "steps": 0,
            "transitions_recorded": 0,
            "mean_surprise_start": None,
            "mean_surprise_end": None,
            "budget_exhausted": False,
            "degraded": True,
            "pruned_actions": 0,
        }

    obs = adapter.observe()
    steps_taken = 0
    transitions_recorded = 0
    pruned_actions = 0
    done = False

    surprises_start: List[float] = []
    surprises_end: List[float] = []

    while steps_taken < budget and not done:
        candidate_actions = list(actions)
        imagined_best: Optional[Any] = None

        # Optional World Models v2 risk-tail pruning via wm_imagine_fn
        if callable(wm_imagine_fn):
            try:
                img = wm_imagine_fn(
                    obs,
                    [[a] * max(1, int(lookahead_horizon)) for a in candidate_actions],
                    horizon=max(1, int(lookahead_horizon)),
                    risk=risk,
                    cvar_alpha=cvar_alpha,
                    domain=domain,
                )
                if isinstance(img, dict) and img.get("ok"):
                    img_scores = img.get("scores") or []
                    b_idx = img.get("best_idx")
                    if isinstance(b_idx, int) and 0 <= b_idx < len(candidate_actions):
                        imagined_best = candidate_actions[b_idx]
                    if min_cvar_score is not None and len(img_scores) == len(candidate_actions):
                        safe = [
                            a
                            for a, sc in zip(candidate_actions, img_scores)
                            if float(sc) >= float(min_cvar_score)
                        ]
                        pruned_actions += len(candidate_actions) - len(safe)
                        if safe:
                            candidate_actions = safe
                        elif imagined_best is not None:
                            candidate_actions = [imagined_best]
            except Exception as exc:
                logger.debug("wm_imagine_fn lookahead failed: %s; using full action set", exc)

        if random.random() < epsilon:
            action = random.choice(candidate_actions)
        elif wm_surprise_fn is None:
            action = (
                imagined_best
                if imagined_best in candidate_actions
                else random.choice(candidate_actions)
            )
        else:
            items = [
                {
                    "id": str(i),
                    "obs": obs,
                    "action": a,
                    "next_obs": None,
                }
                for i, a in enumerate(candidate_actions)
            ]
            result = wm_surprise_fn(items, domain=domain)
            if result.get("ok"):
                surprises = result.get("surprises", {})
                best_idx = 0
                best_surprise = -1.0
                for i, _a in enumerate(candidate_actions):
                    s = surprises.get(str(i))
                    if s is not None and s > best_surprise:
                        best_surprise = s
                        best_idx = i
                if best_surprise >= 0.0:
                    action = candidate_actions[best_idx]
                elif imagined_best in candidate_actions:
                    action = imagined_best
                else:
                    action = candidate_actions[best_idx]
            else:
                action = (
                    imagined_best
                    if imagined_best in candidate_actions
                    else random.choice(candidate_actions)
                )

        prev_obs = obs
        try:
            next_obs, reward, done, _info = adapter.step(action)
        except Exception as exc:
            logger.debug("adapter.step failed: %s; skipping step", exc)
            steps_taken += 1
            continue

        # Score true pre-update prediction error BEFORE observing this transition
        if wm_surprise_fn is not None and (steps_taken + 1) % 5 == 0:
            surp_result = wm_surprise_fn(
                [{"id": "curr", "obs": prev_obs, "action": action, "next_obs": next_obs}],
                domain=domain,
            )
            if surp_result.get("ok"):
                s = surp_result.get("surprises", {}).get("curr")
                if s is not None:
                    if (steps_taken + 1) >= max(1, budget // 2):
                        surprises_end.append(float(s))
                    else:
                        surprises_start.append(float(s))

        if wm_observe_fn is not None:
            obs_result = wm_observe_fn(
                prev_obs, action, next_obs, reward=reward, done=done, domain=domain
            )
            if obs_result.get("ok"):
                transitions_recorded += 1

        steps_taken += 1
        obs = next_obs

    mean_surprise_start = (
        sum(surprises_start) / len(surprises_start) if surprises_start else None
    )
    mean_surprise_end = (
        sum(surprises_end) / len(surprises_end) if surprises_end else None
    )

    return {
        "steps": steps_taken,
        "transitions_recorded": transitions_recorded,
        "mean_surprise_start": mean_surprise_start,
        "mean_surprise_end": mean_surprise_end,
        "budget_exhausted": steps_taken >= budget,
        "degraded": False,
        "pruned_actions": pruned_actions,
    }
