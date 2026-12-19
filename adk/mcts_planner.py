"""MCTS + World-Model Exploration/Prospecting & Long-Horizon Planning for AitherOS Fusion.

Composes directly with AitherOS's canonical planning and world-model layers
(zero parallel shims):

* :mod:`adk.reasoning.mcts` — canonical :class:`UnifiedMCTS`, :class:`MCTSNode`,
  :class:`MCTSConfig`, and :class:`MCTSEnvironment` for multi-step discounted
  lookahead rollouts.
* :mod:`awm` — canonical scoped SQLite memory + schema-v3 tabular dynamics
  table (:class:`awm.MemoryStore`, :mod:`awm.world` ``RECALLED`` /
  ``GENERALIZED`` / ``NONE`` + violation-of-expectation ``surprise``) for
  exact state-transition recall and durable cross-round/cross-task branch
  lessons.
* :mod:`awpredict` — canonical :class:`awpredict.contracts.WorldModel` protocol
  and :class:`awpredict.core.mlp.MLPWorldModel` engine (checked with
  ``awpredict.contracts.conforms`` when installed) as the learned tail behind
  ``awm`` tabular dynamics, plus optional :class:`adk.world_code.CoChangeModel`
  git blast-radius signals.
* :mod:`awrecurse` — canonical :class:`awrecurse.RecursionEngine` for lossless
  chunked analysis of oversized specs, logs, and verifier tracebacks (with
  explicit ``slices_read`` provenance instead of silent middle-truncation).
* :mod:`awrepl` — canonical :class:`awrepl.ReplSession` persistent stateful
  Python REPL for fast hypothesis probes across branches/turns (inheriting
  ``awrepl``'s own ``awm`` transition/surprise telemetry when configured).
* Deterministic structural estimator + optional LLM fast-critic fallback so
  prospecting, outcome prediction, UCB1 selection, pruning, backpropagation,
  and git-patch checkpoint rollback work cleanly in isolated containers with
  zero external dependencies.

Structured Six Pillars ``P3_MCTS`` telemetry events emitted on every phase:

* ``mcts_prospect``           — K candidate trajectories prospected & scored
* ``mcts_select``             — highest-UCB1 unpruned branch selected
* ``mcts_backprop``           — real test/Ignis verifier signal backpropagated
* ``mcts_prune``              — dead-end or regressed branch pruned early
* ``mcts_checkpoint_restore`` — workspace rolled back to highest-value patch

Also exposes :class:`Hard51MCTSHook`, a clean zero-collision adapter that
containerized coding harnesses (e.g. ``coding_agent_index`` / Harbor) can
import directly without coupling to :class:`adk.fusion.FusionCenter`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import shlex
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)

from adk.reasoning.mcts import (
    MCTSConfig,
    MCTSEnvironment,
    MCTSNode,
    MCTSResult,
    UnifiedMCTS,
)

logger = logging.getLogger("adk.mcts_planner")

PILLAR_TAG = "P3_MCTS"

EVENT_PROSPECT = "mcts_prospect"
EVENT_SELECT = "mcts_select"
EVENT_BACKPROP = "mcts_backprop"
EVENT_PRUNE = "mcts_prune"
EVENT_CHECKPOINT_RESTORE = "mcts_checkpoint_restore"
EVENT_REPL_PROBE = "mcts_repl_probe"

# Reward calibration (aligned across FusionCenter and HARD-51 / Harbor runners)
REWARD_FULL_PASS = 1.0
REWARD_REGRESSION_OR_TIMEOUT = -0.5
REWARD_ZERO_PROGRESS_FAIL = -0.25

_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.MULTILINE)
_THINK_RE = re.compile(r"<think>.*?(?:</think>|$)", re.DOTALL | re.IGNORECASE)
_VERDICT_RE = re.compile(r"VERDICT\s*:\s*(PASS|FAIL)\b", re.IGNORECASE)
_REQ_RE = re.compile(r"\bREQ-\d+\b", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-zA-Z0-9_./-]{3,}")

# Test-runner output patterns
_PYTEST_PASSED_RE = re.compile(r"\b(\d+)\s+(?:tests?\s+)?passed\b", re.IGNORECASE)
_PYTEST_FAILED_RE = re.compile(r"\b(\d+)\s+(?:tests?\s+)?(?:failed|failures?)\b", re.IGNORECASE)
_PYTEST_ERROR_RE = re.compile(r"\b(\d+)\s+errors?\b", re.IGNORECASE)
_PYTEST_COLLECT_ERR_RE = re.compile(r"ERROR collecting|SyntaxError:|IndentationError:|ImportError:|ModuleNotFoundError:", re.IGNORECASE)

_GO_PASS_RE = re.compile(r"^\s*---\s+PASS:\s+", re.MULTILINE)
_GO_FAIL_RE = re.compile(r"^\s*---\s+FAIL:\s+", re.MULTILINE)
_GO_PKG_OK_RE = re.compile(r"^ok\s+\S+", re.MULTILINE)
_GO_PKG_FAIL_RE = re.compile(r"^FAIL\s+\S+", re.MULTILINE)
_GO_BUILD_FAIL_RE = re.compile(r"\[build failed\]|\[setup failed\]", re.IGNORECASE)

_JEST_TESTS_LINE_RE = re.compile(r"Tests\s*:\s*([^\n]+)", re.IGNORECASE)
_JEST_SUITES_FAIL_RE = re.compile(
    r"Test\s+Suites\s*:\s*([1-9]\d*)\s+failed|\b([1-9]\d*)\s+suites?\s+failed\b",
    re.IGNORECASE,
)
_TS_BUILD_FAIL_RE = re.compile(
    r"error\s+TS\d{4}:|TypeScript\s+compile|does\s+not\s+compile|Cannot\s+find\s+name\s+'|Property\s+'[^']+'\s+does\s+not\s+exist",
    re.IGNORECASE,
)
_JEST_TOTAL_RE = re.compile(r"\b(\d+)\s+total\b", re.IGNORECASE)
_MOCHA_PASSING_RE = re.compile(r"\b(\d+)\s+passing\b", re.IGNORECASE)
_MOCHA_FAILING_RE = re.compile(r"\b(\d+)\s+failing\b", re.IGNORECASE)

_CARGO_RESULT_RE = re.compile(
    r"test result:\s*(ok|FAILED)\.\s*(\d+)\s+passed;\s*(\d+)\s+failed",
    re.IGNORECASE,
)
_UNITTEST_RAN_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+", re.IGNORECASE)
_UNITTEST_FAIL_RE = re.compile(r"FAILED\s*\(([^)]+)\)", re.IGNORECASE)
_UNITTEST_NUM_RE = re.compile(r"(?:failures|errors)\s*=\s*(\d+)", re.IGNORECASE)

_TIMEOUT_RE = re.compile(
    r"(?:command|container exec|execution|test(?:s)?)\s+timed\s*out|\bTimeoutError\b|\bTimedOut\b",
    re.IGNORECASE,
)

_HIGH_RISK_PATH_TOKENS = (
    "auth",
    "security",
    "crypto",
    "schema",
    "migration",
    "kernel",
    "config",
    "package.json",
    "go.mod",
    "cargo.toml",
    "pyproject.toml",
    "dockerfile",
    "Makefile",
)
_DESTRUCTIVE_KEYWORDS = (
    "rewrite",
    "refactor entire",
    "replace all",
    "delete all",
    "monkey-patch",
    "monkeypatch",
    "bypass",
    "disable test",
    "skip test",
    "hack around",
)
_SURGICAL_KEYWORDS = (
    "surgical",
    "minimal",
    "targeted",
    "guard",
    "edge case",
    "boundary",
    "root cause",
    "unit test",
    "regression test",
    "verify",
    "assert",
)
_VERIFY_KEYWORDS = (
    "pytest",
    "go test",
    "jest",
    "vitest",
    "cargo test",
    "unittest",
    "ignis_audit",
    "verify",
    "test suite",
    "run test",
)


def _clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, float(value)))


def _stable_hash(text: str) -> int:
    digest = hashlib.sha256((text or "").encode("utf-8", errors="replace")).hexdigest()
    return int(digest[:15], 16)


def _strip_thinking(text: str) -> str:
    return _THINK_RE.sub("", text or "").strip()


def _tokenize(text: str) -> set[str]:
    return {t.lower() for t in _WORD_RE.findall(text or "")}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def _json_safe_float(val: float) -> Optional[float]:
    if math.isnan(val) or math.isinf(val):
        return None
    return round(float(val), 6)


def _extract_json_payload(text: str) -> Any:
    """Tolerantly extract a JSON object or array from an LLM response."""
    cleaned = _strip_thinking(text)
    if not cleaned:
        return None
    candidates: List[str] = []
    for m in _FENCE_RE.finditer(cleaned):
        candidates.append(m.group(1).strip())
    candidates.append(cleaned)
    for start_ch, end_ch in (("[", "]"), ("{", "}")):
        i = cleaned.find(start_ch)
        j = cleaned.rfind(end_ch)
        if i != -1 and j > i:
            candidates.append(cleaned[i : j + 1])
    for cand in candidates:
        try:
            return json.loads(cand)
        except Exception:  # noqa: BLE001
            continue
    return None


# ============================================================================
# Execution surface protocol (compatible with adk.fusion.ExecutionTarget)
# ============================================================================


class _ExecSurface(Protocol):
    work_dir: str

    async def exec(self, command: str, *, timeout: int = 180) -> Tuple[int, str]: ...


class _CallbackExecTarget:
    """Wrap a bare async ``(command, timeout) -> (rc, out)`` function as an exec surface."""

    def __init__(
        self,
        exec_fn: Callable[..., Awaitable[Tuple[int, str]]],
        *,
        work_dir: str = "/app",
    ) -> None:
        self._exec_fn = exec_fn
        self.work_dir = work_dir

    async def exec(self, command: str, *, timeout: int = 180) -> Tuple[int, str]:
        try:
            return await self._exec_fn(command, timeout=timeout)
        except TypeError:
            return await self._exec_fn(command)


# ============================================================================
# Verifier signal parsing (pytest / go test / jest / cargo / unittest / Ignis)
# ============================================================================


@dataclass
class VerifierSignal:
    """Structured reward signal parsed from real container test or Ignis execution."""

    reward: float
    passed: bool
    passed_count: int = 0
    failed_count: int = 0
    total_count: int = 0
    pass_ratio: float = 0.0
    timed_out: bool = False
    regressed: bool = False
    runner: str = "unknown"
    summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "reward": round(self.reward, 4),
            "passed": self.passed,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "total_count": self.total_count,
            "pass_ratio": round(self.pass_ratio, 4),
            "timed_out": self.timed_out,
            "regressed": self.regressed,
            "runner": self.runner,
            "summary": self.summary[:240],
        }


def _parse_test_counts(output: str) -> Tuple[int, int, str, bool]:
    """Extract ``(passed, failed, runner, build_crash)`` from test output."""
    txt = output or ""
    build_crash = bool(
        _PYTEST_COLLECT_ERR_RE.search(txt)
        or _GO_BUILD_FAIL_RE.search(txt)
        or _TS_BUILD_FAIL_RE.search(txt)
    )

    # 1. Cargo test: `test result: ok. 14 passed; 0 failed`
    cargo_matches = _CARGO_RESULT_RE.findall(txt)
    if cargo_matches:
        p = sum(int(m[1]) for m in cargo_matches)
        f = sum(int(m[2]) for m in cargo_matches)
        return p, f, "cargo", build_crash

    # 2. Jest / Vitest: `Tests: 2 failed, 10 passed, 12 total` (+ failed suites)
    jest_suites_fail = 0
    for m_sf in _JEST_SUITES_FAIL_RE.finditer(txt):
        jest_suites_fail = max(jest_suites_fail, int(m_sf.group(1) or m_sf.group(2) or 0))
    jest_line = _JEST_TESTS_LINE_RE.findall(txt)
    if jest_line:
        line = jest_line[-1]
        p_m = _PYTEST_PASSED_RE.search(line)
        f_m = _PYTEST_FAILED_RE.search(line)
        t_m = _JEST_TOTAL_RE.search(line)
        p = int(p_m.group(1)) if p_m else 0
        f = int(f_m.group(1)) if f_m else 0
        if jest_suites_fail > 0 and f == 0:
            f = jest_suites_fail
            build_crash = True
        if t_m and p + f == 0:
            total = int(t_m.group(1))
            f = total
        if p > 0 or f > 0:
            return p, f, "jest", build_crash
    elif jest_suites_fail > 0:
        return 0, jest_suites_fail, "jest", True

    # 3. Mocha / Node tap-like: `10 passing` / `2 failing`
    mp = _MOCHA_PASSING_RE.findall(txt)
    mf = _MOCHA_FAILING_RE.findall(txt)
    if mp or mf:
        p = int(mp[-1]) if mp else 0
        f = int(mf[-1]) if mf else 0
        return p, f, "mocha", build_crash

    # 4. Go test: `--- PASS:` / `--- FAIL:` or package lines `ok pkg` / `FAIL pkg`
    go_p = len(_GO_PASS_RE.findall(txt))
    go_f = len(_GO_FAIL_RE.findall(txt))
    if go_p > 0 or go_f > 0:
        return go_p, go_f, "go_test", build_crash
    go_pkg_ok = len(_GO_PKG_OK_RE.findall(txt))
    go_pkg_fail = len(_GO_PKG_FAIL_RE.findall(txt))
    if go_pkg_ok > 0 or go_pkg_fail > 0:
        return go_pkg_ok, go_pkg_fail, "go_test", build_crash

    # 5. Pytest: `12 passed, 3 failed, 1 error`
    pp = _PYTEST_PASSED_RE.findall(txt)
    pf = _PYTEST_FAILED_RE.findall(txt)
    pe = _PYTEST_ERROR_RE.findall(txt)
    if pp or pf or pe:
        p = int(pp[-1]) if pp else 0
        f = (int(pf[-1]) if pf else 0) + (int(pe[-1]) if pe else 0)
        return p, f, "pytest", build_crash

    # 6. Python unittest: `Ran 8 tests in 0.01s ... OK` / `FAILED (failures=2, errors=1)`
    um = _UNITTEST_RAN_RE.findall(txt)
    if um:
        total = int(um[-1])
        uf = _UNITTEST_FAIL_RE.findall(txt)
        if uf:
            f = sum(int(n) for n in _UNITTEST_NUM_RE.findall(uf[-1])) or 1
            p = max(0, total - f)
            return p, f, "unittest", build_crash
        if re.search(r"^\s*OK\b", txt, re.MULTILINE):
            return total, 0, "unittest", build_crash

    return 0, 0, "unknown", build_crash


def parse_verifier_signal(
    output: str = "",
    *,
    exit_code: Optional[int] = None,
    ignis_passed: Optional[bool] = None,
    timed_out: bool = False,
    prev_best_ratio: Optional[float] = None,
) -> VerifierSignal:
    """Convert real test-runner / Ignis output into a normalized MCTS reward signal.

    Reward contract:
    * ``+1.0``  — verified pass (Ignis ``VERDICT: PASS`` or clean zero-failure test pass).
    * ``(0, 0.95]`` — partial progress ratio ``passed / total`` from pytest / go test /
      jest / mocha / cargo / unittest when no regression occurred.
    * ``-0.5``  — timeout, regression relative to ``prev_best_ratio``, or build/syntax crash
      while previously making progress.
    * ``-0.25`` — non-regressing zero-progress failure.
    """
    txt = output or ""
    verdict_matches = _VERDICT_RE.findall(txt)
    parsed_verdict: Optional[bool] = None
    if verdict_matches:
        parsed_verdict = verdict_matches[-1].upper() == "PASS"
    eff_ignis = ignis_passed if ignis_passed is not None else parsed_verdict

    is_timeout = bool(timed_out or exit_code == 124 or _TIMEOUT_RE.search(txt))
    passed_n, failed_n, runner, build_crash = _parse_test_counts(txt)
    total_n = passed_n + failed_n
    ratio = (passed_n / total_n) if total_n > 0 else (1.0 if eff_ignis is True else 0.0)

    if runner == "unknown":
        if eff_ignis is not None:
            runner = "ignis"
        elif exit_code is not None:
            runner = "exit_code"

    if is_timeout:
        return VerifierSignal(
            reward=REWARD_REGRESSION_OR_TIMEOUT,
            passed=False,
            passed_count=passed_n,
            failed_count=failed_n,
            total_count=total_n,
            pass_ratio=ratio,
            timed_out=True,
            regressed=False,
            runner=runner,
            summary="verification timed out",
        )

    # Explicit full pass
    if eff_ignis is True and failed_n == 0 and not build_crash:
        return VerifierSignal(
            reward=REWARD_FULL_PASS,
            passed=True,
            passed_count=passed_n,
            failed_count=0,
            total_count=total_n,
            pass_ratio=1.0,
            timed_out=False,
            regressed=False,
            runner=runner,
            summary=f"{runner} PASS ({passed_n}/{total_n})" if total_n else f"{runner} PASS",
        )
    if eff_ignis is None and (
        (exit_code == 0 and failed_n == 0 and not build_crash)
        or (exit_code is None and passed_n > 0 and failed_n == 0 and not build_crash)
    ):
        return VerifierSignal(
            reward=REWARD_FULL_PASS,
            passed=True,
            passed_count=passed_n,
            failed_count=0,
            total_count=total_n,
            pass_ratio=1.0,
            timed_out=False,
            regressed=False,
            runner=runner,
            summary=f"{runner} pass ({passed_n}/{total_n})" if total_n else f"{runner} exit=0",
        )

    # Regression check against previous best verified pass ratio
    regressed = False
    if prev_best_ratio is not None and prev_best_ratio > 0.0:
        if total_n > 0 and ratio < prev_best_ratio - 1e-6:
            regressed = True
        elif total_n == 0 and (eff_ignis is False or build_crash or (exit_code is not None and exit_code != 0)):
            regressed = True
    if build_crash and (total_n == 0 or eff_ignis is False):
        regressed = True

    if regressed:
        return VerifierSignal(
            reward=REWARD_REGRESSION_OR_TIMEOUT,
            passed=False,
            passed_count=passed_n,
            failed_count=failed_n,
            total_count=total_n,
            pass_ratio=ratio,
            timed_out=False,
            regressed=True,
            runner=runner,
            summary=f"{runner} regression (ratio={ratio:.2f} vs prev={prev_best_ratio or 0.0:.2f})",
        )

    # Partial progress ratio (strictly below +1.0 so full pass always dominates)
    if total_n > 0 and passed_n > 0 and failed_n > 0:
        partial_reward = round(min(0.95, max(0.01, ratio)), 4)
        return VerifierSignal(
            reward=partial_reward,
            passed=False,
            passed_count=passed_n,
            failed_count=failed_n,
            total_count=total_n,
            pass_ratio=ratio,
            timed_out=False,
            regressed=False,
            runner=runner,
            summary=f"{runner} partial ({passed_n}/{total_n} passed)",
        )

    return VerifierSignal(
        reward=REWARD_ZERO_PROGRESS_FAIL,
        passed=False,
        passed_count=passed_n,
        failed_count=failed_n,
        total_count=total_n,
        pass_ratio=ratio,
        timed_out=False,
        regressed=False,
        runner=runner,
        summary=f"{runner} FAIL ({passed_n}/{total_n})" if total_n else f"{runner} FAIL",
    )


# ============================================================================
# Candidate approaches, WorldModel predictions, and UCB1 Trajectory Nodes
# ============================================================================


@dataclass
class CandidateApproach:
    """One prospected fix trajectory hypothesis."""

    name: str
    hypothesis: str
    target_files: List[str] = field(default_factory=list)
    steps: List[str] = field(default_factory=list)
    verification_plan: str = ""
    tier_hint: str = "local"  # local | tier1 | tier2 | closer

    def action_key(self) -> str:
        base = f"{self.name}|{','.join(sorted(self.target_files))}"
        return base[:160]

    def text_blob(self) -> str:
        parts = [
            self.name,
            self.hypothesis,
            " ".join(self.target_files),
            " ".join(self.steps),
            self.verification_plan,
        ]
        return " ".join(p for p in parts if p)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "hypothesis": self.hypothesis,
            "target_files": list(self.target_files),
            "steps": list(self.steps),
            "verification_plan": self.verification_plan,
            "tier_hint": self.tier_hint,
        }


@dataclass
class WorldModelPrediction:
    """Outcome prediction produced by ``awpredict`` + fast-critic / structural estimator."""

    predicted_pass_prob: float
    blast_radius: float
    horizon_risk: float
    estimated_cost: float
    expected_reward: float
    surprise: Optional[float] = None
    source: str = "deterministic_heuristic"
    rationale: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "predicted_pass_prob": round(self.predicted_pass_prob, 4),
            "blast_radius": round(self.blast_radius, 4),
            "horizon_risk": round(self.horizon_risk, 4),
            "estimated_cost": round(self.estimated_cost, 4),
            "expected_reward": round(self.expected_reward, 4),
            "surprise": None if self.surprise is None else round(self.surprise, 4),
            "source": self.source,
            "rationale": self.rationale[:240],
        }


@dataclass
class MCTSTrajectoryNode:
    """UCB1 MCTS tree node representing a candidate fix trajectory + git checkpoint."""

    node_id: str
    approach: CandidateApproach
    parent: Optional["MCTSTrajectoryNode"] = None
    children: List["MCTSTrajectoryNode"] = field(default_factory=list)
    depth: int = 0
    visits: int = 0
    value_sum: float = 0.0
    git_patch_ref: str = ""
    git_patch_bytes: int = 0
    predicted_pass_prob: float = 0.5
    blast_radius: float = 0.25
    horizon_risk: float = 0.25
    estimated_cost: float = 0.0
    verifier_signal: Optional[VerifierSignal] = None
    world_model_prediction: Optional[WorldModelPrediction] = None
    pruned: bool = False
    prune_reason: str = ""
    state_descriptor: str = ""
    state_hash: int = 0
    exploration_c: float = math.sqrt(2.0)
    cost_weight: float = 0.15
    lookahead_value: Optional[float] = None

    def __post_init__(self) -> None:
        if self.state_hash == 0:
            self.state_hash = _stable_hash(self.state_descriptor or self.approach.text_blob() or self.node_id)

    @property
    def mean_value(self) -> float:
        return (self.value_sum / self.visits) if self.visits > 0 else 0.0

    @property
    def prior_utility(self) -> float:
        """World-model expected utility used for tie-breaking unvisited branches."""
        base = (
            self.predicted_pass_prob
            - 0.30 * self.horizon_risk
            - 0.15 * self.blast_radius
            - self.cost_weight * self.estimated_cost
        )
        if self.lookahead_value is not None:
            return 0.65 * base + 0.35 * self.lookahead_value
        return base

    def compute_ucb1(
        self,
        exploration_c: Optional[float] = None,
        *,
        cost_weight: Optional[float] = None,
    ) -> float:
        """Compute UCB1 selection score (``-inf`` when pruned, ``+inf`` when unvisited)."""
        if self.pruned:
            return -math.inf
        if self.visits == 0:
            return math.inf
        c = self.exploration_c if exploration_c is None else float(exploration_c)
        cw = self.cost_weight if cost_weight is None else float(cost_weight)
        parent_visits = max(1, self.parent.visits if self.parent is not None else self.visits)
        exploit = self.mean_value - cw * self.estimated_cost
        explore = c * math.sqrt(math.log(max(1, parent_visits)) / self.visits)
        return exploit + explore

    @property
    def ucb1_score(self) -> float:
        return self.compute_ucb1()

    def active_children(self) -> List["MCTSTrajectoryNode"]:
        return [ch for ch in self.children if not ch.pruned]

    def get_path(self) -> List["MCTSTrajectoryNode"]:
        chain: List[MCTSTrajectoryNode] = []
        cur: Optional[MCTSTrajectoryNode] = self
        while cur is not None:
            chain.append(cur)
            cur = cur.parent
        chain.reverse()
        return chain

    def to_unified_mcts_node(self) -> MCTSNode:
        """Project this trajectory node into canonical :class:`adk.reasoning.mcts.MCTSNode`."""
        return MCTSNode(
            state_hash=self.state_hash,
            action=self.approach.name,
            visits=self.visits,
            value_sum=self.value_sum,
            prior=_clamp(self.predicted_pass_prob, 0.01, 1.0),
            terminal=self.pruned or bool(self.verifier_signal and self.verifier_signal.passed),
            depth=self.depth,
            reward=self.verifier_signal.reward if self.verifier_signal else 0.0,
            node_id=self.node_id,
            metadata={
                "git_patch_ref": self.git_patch_ref,
                "predicted_pass_prob": self.predicted_pass_prob,
                "blast_radius": self.blast_radius,
                "horizon_risk": self.horizon_risk,
                "estimated_cost": self.estimated_cost,
                "pruned": self.pruned,
                "prune_reason": self.prune_reason,
            },
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "node_id": self.node_id,
            "parent_id": self.parent.node_id if self.parent else None,
            "depth": self.depth,
            "approach": self.approach.to_dict(),
            "visits": self.visits,
            "value_sum": round(self.value_sum, 4),
            "mean_value": round(self.mean_value, 4),
            "ucb1_score": _json_safe_float(self.ucb1_score),
            "prior_utility": round(self.prior_utility, 4),
            "git_patch_ref": self.git_patch_ref,
            "git_patch_bytes": self.git_patch_bytes,
            "predicted_pass_prob": round(self.predicted_pass_prob, 4),
            "blast_radius": round(self.blast_radius, 4),
            "horizon_risk": round(self.horizon_risk, 4),
            "estimated_cost": round(self.estimated_cost, 4),
            "pruned": self.pruned,
            "prune_reason": self.prune_reason,
            "verifier_signal": self.verifier_signal.to_dict() if self.verifier_signal else None,
            "world_model_source": (
                self.world_model_prediction.source if self.world_model_prediction else ""
            ),
        }


# ============================================================================
# World-Model Outcome Predictor (awpredict + fast-critic + deterministic)
# ============================================================================


def _load_canonical_awpredict_model() -> Tuple[Optional[Any], str]:
    """Lazily instantiate canonical ``awpredict.core.mlp.MLPWorldModel`` if available."""
    try:
        from awpredict.contracts import WorldModel, conforms  # type: ignore[import-not-found]
        from awpredict.core.mlp import MLPWorldModel  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001
        return None, f"awpredict_unavailable:{type(exc).__name__}"
    try:
        engine = MLPWorldModel()
        missing = conforms(engine, WorldModel)
        if missing:
            return None, f"awpredict_nonconformant:{','.join(missing)}"
        if not bool(getattr(engine, "ok", False)):
            return None, "awpredict_not_ok"
        return engine, f"awpredict:{type(engine).__name__}"
    except Exception as exc:  # noqa: BLE001
        return None, f"awpredict_init_error:{type(exc).__name__}"


def _verify_world_model_protocol(wm: Any) -> Tuple[bool, str]:
    """Verify an injected ``world_model`` conforms to ``awpredict.contracts.WorldModel``."""
    if wm is None:
        return False, "none"
    try:
        from awpredict.contracts import WorldModel, conforms  # type: ignore[import-not-found]

        missing = conforms(wm, WorldModel)
        if missing:
            return False, f"missing:{','.join(missing)}"
    except Exception:  # noqa: BLE001
        required = ("ok", "observe", "encode", "predict", "surprise")
        missing = [m for m in required if not hasattr(wm, m)]
        if missing:
            return False, f"missing:{','.join(missing)}"
    if not bool(getattr(wm, "ok", False)):
        return False, "degraded_ok_false"
    return True, f"awpredict:{type(wm).__name__}"


# ============================================================================
# Canonical awm, awrecurse, awrepl, awgraph, awgit, awrise, awneuron & MicroSec Bridges
# ============================================================================


class AwGraphBlastBridge:
    """Queries ``awgraph`` for structural symbol/caller blast radius (fail-soft)."""

    def __init__(self, work_dir: str = ".") -> None:
        self.work_dir = work_dir

    def inspect_query(self, query: str, limit: int = 5) -> Dict[str, Any]:
        import shutil
        import subprocess

        exe = shutil.which("awgraph")
        if not exe:
            return {"ok": False, "brick": "awgraph", "hits": "", "reason": "awgraph_missing"}
        try:
            proc = subprocess.run(
                [exe, "query", (query or "")[:120], "--path", self.work_dir, "--limit", str(limit)],
                cwd=self.work_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3.0,
                check=False,
            )
            return {
                "ok": proc.returncode == 0,
                "brick": "awgraph",
                "hits": proc.stdout.strip()[:800],
            }
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("[P3_MCTS] awgraph query failed (fail-soft): %s", exc)
            return {"ok": False, "brick": "awgraph", "hits": "", "reason": str(exc)}


class AwGitLeaseBridge:
    """Checks ``awgit`` concurrent worktree state and active path leases."""

    def __init__(self, work_dir: str = ".") -> None:
        self.work_dir = work_dir

    def state(self) -> Dict[str, Any]:
        import shutil
        import subprocess

        exe = shutil.which("awgit")
        cmd = [exe, "state"] if exe else ["git", "status", "-sb"]
        try:
            proc = subprocess.run(
                cmd,
                cwd=self.work_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2.5,
                check=False,
            )
            return {
                "ok": proc.returncode == 0,
                "brick": "awgit" if exe else "git",
                "summary": proc.stdout.strip()[:600],
            }
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("[P3_MCTS] awgit state failed (fail-soft): %s", exc)
            return {"ok": False, "brick": "awgit", "summary": "", "reason": str(exc)}


class AwRiseRoutineBridge:
    """Bridges ``awrise`` (alias ``awroutine``) wake status into Fusion planning."""

    def list_routines(self) -> Dict[str, Any]:
        from adk.cognitive_stack import run_routine_cli

        return run_routine_cli("list")


class MicroSecPreflightBridge:
    """Runs zero-libc MicroSec triage on candidate commands/specs before execution."""

    def check(self, payload: str) -> Dict[str, Any]:
        from adk.cognitive_stack import run_microsec_triage

        return run_microsec_triage(payload)


def preflight_cognitive_context(
    task: str,
    *,
    work_dir: str = ".",
    enable_awgraph: bool = True,
    enable_awgit: bool = True,
    enable_awrise: bool = True,
    enable_awneuron: bool = True,
    enable_microsec: bool = True,
) -> Dict[str, Any]:
    """Gather unified 7-brick + awneuron + MicroSec preflight context for Fusion/MCTS."""
    out: Dict[str, Any] = {"ok": True, "bricks": {}}
    if enable_microsec:
        ms = MicroSecPreflightBridge().check(task)
        out["bricks"]["microsec"] = ms
        if ms.get("verdict") == "BLOCK":
            out["microsec_warning"] = ms.get("findings", [])
    if enable_awgraph:
        out["bricks"]["awgraph"] = AwGraphBlastBridge(work_dir).inspect_query(task)
    if enable_awgit:
        out["bricks"]["awgit"] = AwGitLeaseBridge(work_dir).state()
    if enable_awrise:
        out["bricks"]["awrise"] = AwRiseRoutineBridge().list_routines()
    if enable_awneuron:
        try:
            from adk.cognitive_stack import fire_neuron_swarm

            out["bricks"]["awneuron"] = fire_neuron_swarm(task, cwd=work_dir)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[P3_MCTS] awneuron swarm preflight skipped: %s", exc)
    return out


class _MonotonicClock:
    """Monotonic clock wrapper matching ``adk.world._MonotonicClock`` for awm."""

    def __init__(self, base: Callable[[], float]) -> None:
        self._base = base
        self._last = -math.inf

    def __call__(self) -> float:
        t = float(self._base())
        if t <= self._last:
            t = math.nextafter(self._last, math.inf)
        self._last = t
        return t


def _safe_scope_segment(raw: str, fallback: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]+", "_", (raw or "").strip()).strip("_")[:40]
    return cleaned or fallback


def _pass_ratio_bucket(ratio: float) -> str:
    if ratio >= 0.99:
        return "1.0"
    if ratio >= 0.75:
        return "0.75+"
    if ratio >= 0.40:
        return "0.40+"
    if ratio > 0.0:
        return "0.01+"
    return "0.0"


class AwmDynamicsBridge:
    """Canonical ``awm`` scoped memory + schema-v3 tabular dynamics bridge.

    Stores bucketed MCTS world states under prefix ``"mcts"`` and durable
    cross-round/cross-task branch lessons under separate prefix ``"mcts_lesson"``
    so bookkeeping writes never pollute ``encode_state(..., prefix="mcts")``.
    """

    DYNAMICS_PREFIX = "mcts"
    LESSON_PREFIX = "mcts_lesson"

    def __init__(
        self,
        *,
        db_path: Optional[Path] = None,
        store: Optional[Any] = None,
        scope: Optional[Any] = None,
        workspace_id: str = "default",
        task_id: str = "run",
    ) -> None:
        self._store: Optional[Any] = None
        self._owns_store: bool = False
        self._scope: Optional[Any] = None
        self._awm_world: Optional[Any] = None
        self.status: str = "disabled"

        try:
            import awm  # type: ignore[import-not-found]
            from awm import world as awm_world  # type: ignore[import-not-found]
        except Exception as exc:  # noqa: BLE001
            self.status = f"unavailable:{type(exc).__name__}"
            return

        try:
            if store is not None:
                self._store = store
                self._owns_store = False
            else:
                if db_path is None:
                    self.status = "disabled:no_db_path"
                    return
                db_path.parent.mkdir(parents=True, exist_ok=True)
                self._store = awm.MemoryStore(db_path)
                self._owns_store = True

            clock = getattr(self._store, "_clock", None)
            if callable(clock) and not isinstance(clock, _MonotonicClock):
                self._store._clock = _MonotonicClock(clock)

            if scope is not None:
                self._scope = scope if isinstance(scope, awm.Scope) else awm.Scope.parse(str(scope))
            else:
                self._scope = awm.Scope(
                    "fusion",
                    _safe_scope_segment(workspace_id, "default"),
                    _safe_scope_segment(task_id, "run"),
                )
            self._awm_world = awm_world
            self.status = f"awm:{self._scope}"
        except Exception as exc:  # noqa: BLE001
            self.status = f"init_error:{type(exc).__name__}"
            self.close()

    @property
    def ok(self) -> bool:
        return self._store is not None and self._scope is not None and self._awm_world is not None

    def make_state_slots(
        self,
        *,
        stage: str,
        best_pass_ratio: float = 0.0,
        has_failure: bool = False,
        depth: int = 0,
    ) -> Dict[str, str]:
        return {
            f"{self.DYNAMICS_PREFIX}.stage": str(stage or "prospect"),
            f"{self.DYNAMICS_PREFIX}.best_bucket": _pass_ratio_bucket(best_pass_ratio),
            f"{self.DYNAMICS_PREFIX}.has_failure": "1" if has_failure else "0",
            f"{self.DYNAMICS_PREFIX}.depth": str(min(max(0, int(depth)), 4)),
        }

    def predict(
        self,
        state_slots: Dict[str, str],
        action_key: str,
    ) -> Optional[Tuple[str, float, float, Dict[str, Optional[str]]]]:
        """Query ``awm.world.predict_outcome`` for ``(source, confidence, expected_reward, delta)``."""
        if not self.ok:
            return None
        try:
            awm_w = self._awm_world
            assert awm_w is not None and self._store is not None and self._scope is not None
            ws = awm_w.WorldState(
                digest=awm_w.state_digest(state_slots),
                slots=dict(state_slots),
                scope=str(self._scope),
                prefix=self.DYNAMICS_PREFIX,
                as_of=None,
                ts=time.time(),
                imagined=False,
            )
            pred = awm_w.predict_outcome(self._store, self._scope, ws, action_key)
            if pred.source == awm_w.NONE:
                return None
            delta = dict(pred.delta or {})
            outcome = str(delta.get(f"{self.DYNAMICS_PREFIX}.outcome") or "").lower()
            bucket = str(delta.get(f"{self.DYNAMICS_PREFIX}.pass_bucket") or "")
            if outcome == "pass":
                exp_reward = REWARD_FULL_PASS
            elif outcome in ("regressed", "timeout"):
                exp_reward = REWARD_REGRESSION_OR_TIMEOUT
            elif outcome == "partial":
                exp_reward = {"0.75+": 0.80, "0.40+": 0.55, "0.01+": 0.25}.get(bucket, 0.45)
            elif outcome == "fail":
                exp_reward = REWARD_ZERO_PROGRESS_FAIL
            else:
                return None
            return str(pred.source), float(pred.confidence), float(exp_reward), delta
        except Exception as exc:  # noqa: BLE001
            logger.debug("[P3_MCTS] awm predict failed (fail-soft): %s", exc)
            return None

    def observe(
        self,
        before_slots: Dict[str, str],
        action_key: str,
        after_slots: Dict[str, str],
        *,
        lesson_key: str = "",
        lesson_value: str = "",
    ) -> Optional[float]:
        """Record an observed branch transition in ``awm.world`` and return surprise."""
        if not self.ok:
            return None
        try:
            awm_w = self._awm_world
            assert awm_w is not None and self._store is not None and self._scope is not None
            # Clear stale outcome slots from any prior transition so before_ws digest matches before_slots exactly
            for stale_key in (
                f"{self.DYNAMICS_PREFIX}.outcome",
                f"{self.DYNAMICS_PREFIX}.pass_bucket",
            ):
                if stale_key not in before_slots:
                    self._store.forget(self._scope, stale_key)
            for k, v in sorted(before_slots.items()):
                self._store.remember(self._scope, k, str(v), kind="mcts_state")
            before_ws = awm_w.encode_state(self._store, self._scope, prefix=self.DYNAMICS_PREFIX)
            for k, v in sorted(after_slots.items()):
                self._store.remember(self._scope, k, str(v), kind="mcts_state")
            after_ws = awm_w.encode_state(self._store, self._scope, prefix=self.DYNAMICS_PREFIX)
            tr = awm_w.observe_transition(
                self._store,
                self._scope,
                before_ws,
                action_key,
                after_ws,
                source="mcts",
            )
            if lesson_key and lesson_value:
                full_key = f"{self.LESSON_PREFIX}.{_safe_scope_segment(lesson_key, 'branch')}"
                self._store.remember(self._scope, full_key, lesson_value[:400], kind="mcts_lesson")
            return tr.surprise
        except Exception as exc:  # noqa: BLE001
            logger.debug("[P3_MCTS] awm observe failed (fail-soft): %s", exc)
            return None

    def recall_lessons(self, limit: int = 6) -> List[str]:
        """Recall prior scoped MCTS lessons (winning & pruned branches) via ``awm``."""
        if not self.ok:
            return []
        try:
            assert self._store is not None and self._scope is not None
            rows = self._store.recall(self._scope, kind="mcts_lesson", limit=max(1, int(limit)))
            out: List[str] = []
            for mem in rows:
                val = str(getattr(mem, "value", "") or "").strip()
                if val:
                    out.append(val)
            return out
        except Exception as exc:  # noqa: BLE001
            logger.debug("[P3_MCTS] awm recall_lessons failed: %s", exc)
            return []

    def close(self) -> None:
        if self._owns_store and self._store is not None:
            try:
                self._store.close()
            except Exception:  # noqa: BLE001
                pass
        self._store = None
        self._owns_store = False


@dataclass
class ContextRecursionSummary:
    """Result of distilling an oversized context via canonical ``awrecurse.RecursionEngine``."""

    answer: str
    slices_read: List[Tuple[int, int]] = field(default_factory=list)
    iterations: int = 0
    used_awrecurse: bool = False
    total_chars: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "answer_chars": len(self.answer),
            "slices_read": list(self.slices_read),
            "iterations": self.iterations,
            "used_awrecurse": self.used_awrecurse,
            "total_chars": self.total_chars,
        }


_HIGH_SIGNAL_LINE_RE = re.compile(
    r"(?:REQ-\d+|VERDICT:|FAIL|ERROR|AssertionError|Traceback|Exception|SyntaxError|"
    r"---\s+(?:FAIL|PASS):|\d+\s+(?:failed|passed|errors?)|[A-Za-z0-9_./-]+\.(?:py|go|ts|tsx|js|rs):\d+)",
    re.IGNORECASE,
)


def _deterministic_chunk_complete(prompt: str) -> str:
    """Offline chunk extractor for ``awrecurse.RecursionEngine`` when no sync LLM is attached."""
    ctx = prompt
    m = re.search(r"Context:\n([\s\S]*?)\n\nQuestion:", prompt)
    if m:
        ctx = m.group(1)
    hits: List[str] = []
    for raw_line in ctx.splitlines():
        line = raw_line.strip()
        if line and _HIGH_SIGNAL_LINE_RE.search(line):
            hits.append(line[:220])
            if len(hits) >= 12:
                break
    return "\n".join(hits) if hits else "NOT_FOUND"


def distill_context_via_awrecurse(
    context: str,
    query: str,
    *,
    complete_fn: Optional[Callable[[str], str]] = None,
    threshold_chars: int = 6000,
    chunk_size: int = 2400,
    max_iterations: int = 8,
) -> ContextRecursionSummary:
    """Distill an oversized spec/traceback/log using canonical ``awrecurse.RecursionEngine``.

    Avoids silent middle-truncation on long-horizon coding tasks and returns the
    exact ``slices_read`` provenance. Falls back cleanly when ``awrecurse`` is
    not installed.
    """
    text = context or ""
    total = len(text)
    if total <= max(256, int(threshold_chars)):
        return ContextRecursionSummary(
            answer=text,
            slices_read=[(0, total)] if total else [],
            iterations=0,
            used_awrecurse=False,
            total_chars=total,
        )

    eff_complete = complete_fn or _deterministic_chunk_complete
    try:
        from awrecurse import RecursionEngine  # type: ignore[import-not-found]

        engine = RecursionEngine(
            complete_fn=eff_complete,
            chunk_size=max(256, int(chunk_size)),
            max_iterations=max(1, int(max_iterations)),
        )
        res = engine.recurse(text, query)
        ans = (res.final_answer or "").strip()
        if not ans:
            # Keep head + tail fallback when no slice matched query
            half = max(512, threshold_chars // 2)
            ans = text[:half] + "\n... [awrecurse scanned; no direct match] ...\n" + text[-half:]
        return ContextRecursionSummary(
            answer=ans,
            slices_read=[tuple(s) for s in (res.slices_read or [])],  # type: ignore[misc]
            iterations=int(res.iterations or 0),
            used_awrecurse=True,
            total_chars=total,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("[P3_MCTS] awrecurse unavailable (fail-soft): %s", exc)
        half = max(512, threshold_chars // 2)
        return ContextRecursionSummary(
            answer=text[:half] + "\n... [truncated] ...\n" + text[-half:],
            slices_read=[(0, half), (max(0, total - half), total)],
            iterations=0,
            used_awrecurse=False,
            total_chars=total,
        )


class AwreplProbeBridge:
    """Persistent stateful Python REPL probe bridge built on canonical ``awrepl.ReplSession``."""

    def __init__(
        self,
        *,
        session: Optional[Any] = None,
        session_id: Optional[str] = None,
        timeout_ms: int = 10_000,
    ) -> None:
        self._session: Optional[Any] = session
        self._owns_session: bool = False
        self._session_id: str = session_id or f"mcts-{uuid.uuid4().hex[:8]}"
        self._timeout_ms: int = max(1000, int(timeout_ms))
        self.status: str = "attached" if session is not None else "idle"

    def _ensure_session(self) -> Optional[Any]:
        if self._session is not None:
            return self._session
        try:
            from awrepl import ReplSession  # type: ignore[import-not-found]

            self._session = ReplSession(self._session_id, timeout_ms=self._timeout_ms)
            self._owns_session = True
            self.status = f"awrepl:{self._session_id}"
            return self._session
        except Exception as exc:  # noqa: BLE001
            self.status = f"unavailable:{type(exc).__name__}"
            return None

    def execute(self, code: str) -> Dict[str, Any]:
        sess = self._ensure_session()
        if sess is None:
            return {
                "ok": False,
                "error": self.status,
                "stdout": "",
                "stderr": "",
                "value": None,
                "exception": self.status,
                "duration_ms": 0.0,
                "prediction": None,
                "surprise": None,
                "transition": None,
                "session_id": self._session_id,
            }
        res = sess.execute(code)
        ok = res.exception is None
        return {
            "ok": ok,
            "stdout": res.stdout or "",
            "stderr": res.stderr or "",
            "value": res.value,
            "exception": res.exception,
            "duration_ms": round(float(res.duration_ms or 0.0), 2),
            "prediction": res.prediction,
            "surprise": res.surprise,
            "transition": res.transition,
            "session_id": self._session_id,
        }

    def close(self) -> None:
        if self._owns_session and self._session is not None:
            try:
                self._session.close()
            except Exception:  # noqa: BLE001
                pass
        self._session = None
        self._owns_session = False


class WorldModelOutcomePredictor:
    """Prospects K candidate approaches and predicts blast-radius, pass-prob, and horizon risk.

    Resolution stack (fail-soft, honest provenance):
    1. Live ``awpredict`` :class:`WorldModel` (injected or auto-loaded
       ``MLPWorldModel``) — queried for learned transition reward & surprise,
       and updated online via :meth:`observe_transition`.
    2. Optional LLM fast-critic callable ``critic_fn(system, user) -> str``
       (wired to $0 local model in ``FusionCenter`` or Tier-1 in HARD-51).
    3. Deterministic structural estimator (zero external deps, always works in
       isolated containers).
    """

    def __init__(
        self,
        *,
        world_model: Optional[Any] = None,
        enable_awpredict: bool = True,
        awm_bridge: Optional[AwmDynamicsBridge] = None,
        critic_fn: Optional[Callable[[str, str], Awaitable[str]]] = None,
        enable_llm_critic: bool = True,
        cochange_model: Optional[Any] = None,
        cost_weight: float = 0.15,
    ) -> None:
        self.critic_fn = critic_fn
        self.enable_llm_critic = bool(enable_llm_critic)
        self.cochange_model = cochange_model
        self.cost_weight = float(cost_weight)
        self.awm_bridge: Optional[AwmDynamicsBridge] = awm_bridge
        self.world_model: Optional[Any] = None
        self.world_model_status: str = "disabled"

        if world_model is not None:
            ok, status = _verify_world_model_protocol(world_model)
            if ok:
                self.world_model = world_model
                self.world_model_status = status
            else:
                self.world_model_status = f"rejected:{status}"
                logger.debug("[P3_MCTS] injected world_model rejected: %s", status)
        elif enable_awpredict:
            eng, status = _load_canonical_awpredict_model()
            self.world_model = eng
            self.world_model_status = status

    # -- Deterministic K-candidate fallback & LLM prospecting ----------------

    def _deterministic_candidates(
        self,
        task: str,
        spec: str,
        notes: str,
        *,
        k: int,
        failure_context: str = "",
        tier_hint: str = "local",
    ) -> List[CandidateApproach]:
        """Generate K genuinely distinct engineering trajectories without any LLM."""
        mentioned_files = sorted(
            set(
                re.findall(
                    r"\b[A-Za-z0-9_./-]+\.(?:py|go|ts|tsx|js|jsx|rs|java|c|cpp|h|yaml|yml|json|toml)\b",
                    f"{task}\n{spec}\n{notes}\n{failure_context}",
                )
            )
        )[:8]
        reqs = sorted(set(_REQ_RE.findall(spec or "")))[:6]
        req_clause = f" targeting {', '.join(reqs)}" if reqs else ""
        fail_clause = " addressing the failing traceback" if failure_context else ""

        templates = [
            CandidateApproach(
                name="surgical_root_cause",
                hypothesis=(
                    f"Minimal surgical fix at the exact root cause{fail_clause}{req_clause}, "
                    "preserving existing contracts and avoiding unrelated file churn."
                ),
                target_files=mentioned_files[:2] if mentioned_files else [],
                steps=[
                    "Locate the exact failing code path and reproduce with a focused test",
                    "Apply minimal targeted guard/fix at the root cause",
                    "Run native test suite and /tmp/ignis_audit.py to verify zero regressions",
                ],
                verification_plan="Run targeted pytest/go-test/jest suite plus edge-case audit script",
                tier_hint=tier_hint,
            ),
            CandidateApproach(
                name="tdd_edge_case_hardening",
                hypothesis=(
                    f"Test-first hardening{req_clause}: encode every boundary/adversarial edge case "
                    "into executable assertions first, then implement defensive validation and error handling."
                ),
                target_files=mentioned_files[:3] if mentioned_files else [],
                steps=[
                    "Write standalone adversarial reproduction tests covering every REQ-* boundary",
                    "Implement defensive input validation, state invariants, and boundary fixes",
                    "Execute full regression suite and verify all new edge-case tests pass",
                ],
                verification_plan="Execute standalone reproduction harness + full repo native tests",
                tier_hint=tier_hint,
            ),
            CandidateApproach(
                name="structural_contract_alignment",
                hypothesis=(
                    f"Align upstream/downstream data contracts and callers{req_clause} so state "
                    "invariants hold end-to-end across module boundaries."
                ),
                target_files=mentioned_files[:5] if mentioned_files else [],
                steps=[
                    "Trace all callers and shared data contracts across affected modules",
                    "Refactor contract handling cleanly across producer and consumer sites",
                    "Run integration tests across all impacted callers and verify clean diff",
                ],
                verification_plan="Run cross-module integration tests and verify git diff cleanliness",
                tier_hint=tier_hint,
            ),
            CandidateApproach(
                name="fallback_compatibility_shim",
                hypothesis=(
                    f"Add backward-compatible adapter/fallback path{fail_clause} while keeping "
                    "legacy code paths intact behind explicit feature guards."
                ),
                target_files=mentioned_files[:4] if mentioned_files else [],
                steps=[
                    "Isolate failing code path behind a clean compatibility boundary",
                    "Verify both legacy and new execution paths with parametrized tests",
                    "Confirm zero regressions across existing test suite",
                ],
                verification_plan="Run legacy + new path parametrized test matrix",
                tier_hint=tier_hint,
            ),
        ]
        return templates[: max(1, int(k))]

    async def prospect_candidates(
        self,
        task: str,
        spec: str = "",
        notes: str = "",
        *,
        k: int = 3,
        failure_context: str = "",
        pruned_approaches: Optional[Sequence[str]] = None,
        tier_hint: str = "local",
    ) -> List[CandidateApproach]:
        """Prospect ``K`` distinct candidate fix approaches (LLM fast-prospector + deterministic backfill)."""
        k = max(1, min(int(k), 6))
        candidates: List[CandidateApproach] = []
        seen_names: set[str] = set()

        if self.critic_fn is not None:
            avoid = ""
            if pruned_approaches:
                avoid = "\nAVOID THESE PRUNED/FAILED APPROACHES:\n" + "\n".join(
                    f"- {p[:160]}" for p in pruned_approaches[:5]
                )
            fail_block = f"\nRECENT VERIFIER FAILURE:\n{failure_context[:1500]}" if failure_context else ""
            sys_prompt = (
                "You are AitherOS P3 MCTS Prospector. Propose K genuinely distinct candidate fix trajectories "
                "as a JSON array ONLY. Each item must have keys: "
                "name (short snake_case), hypothesis (1-2 sentences), target_files (list of paths), "
                "steps (2-4 short steps), verification_plan (exact test command/check)."
            )
            user_prompt = (
                f"Propose exactly {k} distinct candidate fix trajectories.\n\n"
                f"TASK:\n{(task or '')[:2500]}\n\n"
                f"SPEC:\n{(spec or '(none)')[:2000]}\n\n"
                f"NOTES:\n{(notes or '(none)')[:1200]}"
                f"{fail_block}{avoid}\n\n"
                "Output ONLY valid JSON array."
            )
            try:
                raw = await self.critic_fn(sys_prompt, user_prompt)
                parsed = _extract_json_payload(raw)
                items = (
                    parsed
                    if isinstance(parsed, list)
                    else (parsed.get("candidates") if isinstance(parsed, dict) else None)
                )
                if isinstance(items, list):
                    for idx, item in enumerate(items):
                        if not isinstance(item, dict):
                            continue
                        name = str(item.get("name") or f"approach_{idx + 1}").strip()
                        hyp = str(item.get("hypothesis") or item.get("summary") or "").strip()
                        if not hyp:
                            continue
                        norm_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", name).strip("_").lower() or f"approach_{idx + 1}"
                        if norm_name in seen_names:
                            continue
                        seen_names.add(norm_name)
                        tfiles = [
                            str(f).strip()
                            for f in (item.get("target_files") or [])
                            if str(f).strip()
                        ][:10]
                        steps = [
                            str(s).strip()
                            for s in (item.get("steps") or [])
                            if str(s).strip()
                        ][:6]
                        vplan = str(item.get("verification_plan") or item.get("verification") or "").strip()
                        candidates.append(
                            CandidateApproach(
                                name=norm_name,
                                hypothesis=hyp,
                                target_files=tfiles,
                                steps=steps or ["Implement targeted fix", "Run verification tests"],
                                verification_plan=vplan or "Run native test suite",
                                tier_hint=tier_hint,
                            )
                        )
                        if len(candidates) >= k:
                            break
            except Exception as exc:  # noqa: BLE001
                logger.debug("[P3_MCTS] LLM prospector failed; using deterministic candidates: %s", exc)

        # Deterministic backfill guarantees K distinct approaches even offline/non-JSON
        if len(candidates) < k:
            for fallback in self._deterministic_candidates(
                task, spec, notes, k=k + 1, failure_context=failure_context, tier_hint=tier_hint
            ):
                if fallback.name not in seen_names:
                    seen_names.add(fallback.name)
                    candidates.append(fallback)
                if len(candidates) >= k:
                    break

        return candidates[:k]

    # -- Deterministic structural outcome model ------------------------------

    def _estimate_structural(
        self,
        candidate: CandidateApproach,
        *,
        task: str = "",
        spec: str = "",
        pruned_approaches: Optional[Sequence[str]] = None,
        remaining_budget_s: float = 600.0,
    ) -> Tuple[float, float, float, float, str]:
        """Return ``(predicted_pass_prob, blast_radius, horizon_risk, estimated_cost, rationale)``."""
        blob = candidate.text_blob().lower()
        tfiles = candidate.target_files

        # 1. Blast radius [0, 1]
        file_factor = min(0.55, 0.08 * len(tfiles)) if tfiles else 0.12
        dirs = {f.rsplit("/", 1)[0] for f in tfiles if "/" in f}
        dir_factor = min(0.20, 0.06 * max(0, len(dirs) - 1))
        high_risk_hits = sum(
            1 for f in tfiles if any(tok in f.lower() for tok in _HIGH_RISK_PATH_TOKENS)
        )
        risk_path_factor = min(0.25, 0.12 * high_risk_hits)
        destructive_hits = sum(1 for kw in _DESTRUCTIVE_KEYWORDS if kw in blob)
        destructive_factor = min(0.35, 0.18 * destructive_hits)

        # Optional git CoChangeModel amplification (canonical adk.world_code)
        cochange_factor = 0.0
        if self.cochange_model is not None and tfiles:
            try:
                partners = 0
                for tf in tfiles[:4]:
                    preds = self.cochange_model.predict(tf, k=5)
                    partners += sum(1 for _, prob, _ in preds if prob >= 0.4)
                cochange_factor = min(0.20, 0.03 * partners)
            except Exception:  # noqa: BLE001
                pass

        blast_radius = _clamp(
            file_factor + dir_factor + risk_path_factor + destructive_factor + cochange_factor,
            0.05,
            1.0,
        )

        # 2. Long-horizon risk [0, 1]
        step_factor = min(0.25, 0.04 * max(0, len(candidate.steps) - 2))
        has_verify = any(kw in blob for kw in _VERIFY_KEYWORDS)
        no_verify_penalty = 0.0 if has_verify else 0.22
        budget_stress = 0.20 if remaining_budget_s < 180.0 else (0.08 if remaining_budget_s < 360.0 else 0.0)

        # Overlap penalty with previously pruned/failed approaches
        pruned_overlap = 0.0
        if pruned_approaches:
            cand_toks = _tokenize(blob)
            for p_text in pruned_approaches:
                sim = _jaccard(cand_toks, _tokenize(p_text))
                if sim > pruned_overlap:
                    pruned_overlap = sim
        pruned_risk = min(0.40, 0.55 * pruned_overlap)

        horizon_risk = _clamp(
            0.40 * blast_radius + step_factor + no_verify_penalty + budget_stress + pruned_risk + 0.10 * destructive_hits,
            0.05,
            1.0,
        )

        # 3. Predicted pass probability [0, 1]
        task_toks = _tokenize(f"{task}\n{spec}")
        cand_toks = _tokenize(blob)
        coverage = (len(task_toks & cand_toks) / max(1, min(len(task_toks), 18))) if task_toks else 0.3
        surgical_hits = sum(1 for kw in _SURGICAL_KEYWORDS if kw in blob)
        surgical_bonus = min(0.18, 0.05 * surgical_hits)
        verify_bonus = 0.12 if has_verify else -0.10

        raw_prob = (
            0.46
            + 0.24 * min(1.0, coverage)
            + surgical_bonus
            + verify_bonus
            - 0.28 * blast_radius
            - 0.30 * horizon_risk
            - 0.22 * destructive_hits
        )
        predicted_pass_prob = _clamp(raw_prob, 0.05, 0.95)

        # 4. Estimated cost (normalized USD/effort scale)
        tier_base = {
            "local": 0.01,
            "tier0": 0.01,
            "tier1": 0.08,
            "tier2": 0.22,
            "closer": 0.35,
        }.get((candidate.tier_hint or "local").lower(), 0.05)
        estimated_cost = round(tier_base * (1.0 + 0.5 * blast_radius + 0.1 * len(candidate.steps)), 4)

        rationale = (
            f"files={len(tfiles)}, blast={blast_radius:.2f}, risk={horizon_risk:.2f}, "
            f"verify={'yes' if has_verify else 'no'}, pruned_overlap={pruned_overlap:.2f}"
        )
        return predicted_pass_prob, blast_radius, horizon_risk, estimated_cost, rationale

    # -- awpredict WorldModel query & online observation ---------------------

    def _query_awpredict(
        self,
        state_desc: str,
        action_key: str,
    ) -> Tuple[Optional[float], Optional[float]]:
        """Query live ``awpredict`` :class:`WorldModel` for ``(predicted_reward, surprise)``.

        Honors the ``awpredict`` contract: returns ``(None, None)`` on ignorance
        or degraded state — never fabricates a world-model prediction.
        """
        wm = self.world_model
        if wm is None or not bool(getattr(wm, "ok", False)):
            return None, None
        s_hash = _stable_hash(state_desc)
        try:
            # Canonical MLPWorldModel contract: predict(state_hash, action) -> (next_hash, reward, done)
            pred = wm.predict(s_hash, action_key)
            if pred is None:
                # Some WorldModel implementations take encoded latent z from encode(obs)
                z = wm.encode(state_desc)
                if z is not None:
                    pred = wm.predict(z, action_key)
            if pred is None:
                return None, None
            if isinstance(pred, tuple) and len(pred) >= 2 and isinstance(pred[1], (int, float)):
                pred_reward = float(pred[1])
                pred_next = pred[0]
                surp: Optional[float] = None
                try:
                    s_val = wm.surprise(s_hash, action_key, pred_next)
                    if isinstance(s_val, (int, float)):
                        surp = float(s_val)
                except Exception:  # noqa: BLE001
                    surp = None
                return pred_reward, surp
            if isinstance(pred, dict) and isinstance(pred.get("reward"), (int, float)):
                return float(pred["reward"]), (
                    float(pred["surprise"]) if isinstance(pred.get("surprise"), (int, float)) else None
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[P3_MCTS] awpredict query failed (fail-soft): %s", exc)
        return None, None

    def observe_transition(
        self,
        before_desc: str,
        action_key: str,
        after_desc: str,
        reward: float,
        done: bool,
    ) -> Optional[float]:
        """Record a realized branch execution into live ``awpredict`` WorldModel.

        Returns measured surprise before update (or ``None`` when cold/unavailable).
        """
        wm = self.world_model
        if wm is None or not bool(getattr(wm, "ok", False)):
            return None
        h_before = _stable_hash(before_desc)
        h_after = _stable_hash(after_desc)
        surp: Optional[float] = None
        try:
            s_val = wm.surprise(h_before, action_key, h_after)
            if isinstance(s_val, (int, float)):
                surp = float(s_val)
        except Exception:  # noqa: BLE001
            surp = None
        try:
            wm.observe(h_before, action_key, h_after, float(reward), bool(done), before_desc, after_desc)
        except TypeError:
            try:
                wm.observe(h_before, action_key, h_after)
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            logger.debug("[P3_MCTS] awpredict observe failed: %s", exc)
        return surp

    # -- Combined prediction -------------------------------------------------

    async def predict_outcome(
        self,
        candidate: CandidateApproach,
        *,
        task: str = "",
        spec: str = "",
        state_desc: str = "",
        state_slots: Optional[Dict[str, str]] = None,
        pruned_approaches: Optional[Sequence[str]] = None,
        remaining_budget_s: float = 600.0,
    ) -> WorldModelPrediction:
        """Predict pass probability, blast radius, horizon risk, and expected reward.

        Provenance hierarchy (matching ``awm/world.py`` + ``adk/world.py``):
        1. ``awm`` exact ``RECALLED`` tabular dynamics (highest precision).
        2. ``awpredict`` learned :class:`WorldModel` tail.
        3. ``awm`` cross-state ``GENERALIZED`` marginal.
        4. Optional LLM fast-critic + deterministic structural estimator.
        """
        pass_prob, blast_r, h_risk, est_cost, rationale = self._estimate_structural(
            candidate,
            task=task,
            spec=spec,
            pruned_approaches=pruned_approaches,
            remaining_budget_s=remaining_budget_s,
        )
        sources: List[str] = ["deterministic_heuristic"]
        surprise: Optional[float] = None

        # 1. awm tabular dynamics (RECALLED before learned tail; GENERALIZED after)
        awm_generalized: Optional[Tuple[str, float, float, Dict[str, Optional[str]]]] = None
        recalled_hit = False
        if self.awm_bridge is not None and self.awm_bridge.ok and state_slots:
            awm_ans = self.awm_bridge.predict(state_slots, candidate.action_key())
            if awm_ans is not None:
                awm_src, awm_conf, awm_reward, _delta = awm_ans
                if awm_src == "RECALLED":
                    recalled_hit = True
                    awm_prob = _clamp((awm_reward + 0.5) / 1.5, 0.03, 0.98)
                    weight = _clamp(0.45 + 0.40 * awm_conf, 0.45, 0.85)
                    pass_prob = _clamp(weight * awm_prob + (1.0 - weight) * pass_prob, 0.02, 0.98)
                    if awm_reward < 0.0:
                        h_risk = _clamp(max(h_risk, 0.70 + 0.25 * abs(awm_reward)), 0.05, 1.0)
                    sources.insert(0, "awm:RECALLED")
                else:
                    awm_generalized = awm_ans

        # 2. Live awpredict WorldModel learned tail (when experienced)
        eff_state = state_desc or f"task:{(task or '')[:400]}"
        wm_reward, wm_surprise = self._query_awpredict(eff_state, candidate.action_key())
        if wm_reward is not None:
            wm_prob = _clamp((wm_reward + 0.5) / 1.5, 0.05, 0.98)
            w_wm = 0.35 if recalled_hit else 0.55
            pass_prob = _clamp(w_wm * wm_prob + (1.0 - w_wm) * pass_prob, 0.02, 0.98)
            if wm_reward < 0.0:
                h_risk = _clamp(max(h_risk, 0.65 + 0.3 * abs(wm_reward)), 0.05, 1.0)
            surprise = wm_surprise
            sources.insert(0 if not recalled_hit else 1, self.world_model_status)
        elif not recalled_hit and awm_generalized is not None:
            awm_src, awm_conf, awm_reward, _delta = awm_generalized
            awm_prob = _clamp((awm_reward + 0.5) / 1.5, 0.05, 0.95)
            w_gen = _clamp(0.25 + 0.35 * awm_conf, 0.25, 0.55)
            pass_prob = _clamp(w_gen * awm_prob + (1.0 - w_gen) * pass_prob, 0.02, 0.98)
            if awm_reward < 0.0:
                h_risk = _clamp(max(h_risk, 0.60 + 0.25 * abs(awm_reward)), 0.05, 1.0)
            sources.insert(0, f"awm:{awm_src}")

        # 2. Optional LLM fast-critic scoring
        if self.critic_fn is not None and self.enable_llm_critic:
            critic_sys = (
                "You are a fast code-change risk critic. Return JSON ONLY with numeric keys "
                "predicted_pass_prob (0..1), blast_radius (0..1), horizon_risk (0..1), rationale (short string)."
            )
            critic_user = (
                f"TASK:\n{(task or '')[:1500]}\n\n"
                f"CANDIDATE ({candidate.name}):\n{candidate.hypothesis}\n"
                f"TARGET_FILES: {candidate.target_files}\n"
                f"STEPS: {candidate.steps}\n"
                f"VERIFY: {candidate.verification_plan}\n"
                "Return JSON ONLY."
            )
            try:
                raw = await self.critic_fn(critic_sys, critic_user)
                obj = _extract_json_payload(raw)
                if isinstance(obj, dict) and any(
                    k in obj for k in ("predicted_pass_prob", "blast_radius", "horizon_risk")
                ):
                    if isinstance(obj.get("predicted_pass_prob"), (int, float)):
                        llm_p = _clamp(float(obj["predicted_pass_prob"]), 0.02, 0.98)
                        pass_prob = _clamp(0.55 * llm_p + 0.45 * pass_prob, 0.02, 0.98)
                    if isinstance(obj.get("blast_radius"), (int, float)):
                        llm_b = _clamp(float(obj["blast_radius"]), 0.02, 1.0)
                        blast_r = _clamp(0.50 * llm_b + 0.50 * blast_r, 0.02, 1.0)
                    if isinstance(obj.get("horizon_risk"), (int, float)):
                        llm_r = _clamp(float(obj["horizon_risk"]), 0.02, 1.0)
                        h_risk = _clamp(0.50 * llm_r + 0.50 * h_risk, 0.02, 1.0)
                    if isinstance(obj.get("rationale"), str) and obj["rationale"].strip():
                        rationale = obj["rationale"].strip()[:220]
                    sources.insert(0, "llm_critic")
            except Exception as exc:  # noqa: BLE001
                logger.debug("[P3_MCTS] LLM critic failed (fail-soft): %s", exc)

        expected_reward = round(
            pass_prob - 0.30 * h_risk - 0.15 * blast_r - self.cost_weight * est_cost,
            4,
        )
        return WorldModelPrediction(
            predicted_pass_prob=round(pass_prob, 4),
            blast_radius=round(blast_r, 4),
            horizon_risk=round(h_risk, 4),
            estimated_cost=round(est_cost, 4),
            expected_reward=expected_reward,
            surprise=surprise,
            source="+".join(sources),
            rationale=rationale,
        )


# ============================================================================
# Canonical UnifiedMCTS lookahead environment (MCTSEnvironment adapter)
# ============================================================================


class TrajectoryRolloutEnv:
    """In-memory :class:`adk.reasoning.mcts.MCTSEnvironment` for world-model lookahead.

    Simulates 2-step coding trajectories (``approach_i -> verify_or_refine``)
    using each candidate's :class:`WorldModelPrediction` so canonical
    :class:`UnifiedMCTS` computes discounted long-horizon branch values in
    milliseconds with zero extra LLM calls.
    """

    def __init__(
        self,
        predictions: Dict[str, WorldModelPrediction],
        *,
        stage: str = "root",
        chosen: Optional[str] = None,
        done: bool = False,
    ) -> None:
        self._predictions = predictions
        self._stage = stage
        self._chosen = chosen
        self._done = done

    def get_state_hash(self) -> int:
        return _stable_hash(f"{self._stage}|{self._chosen or ''}|{self._done}")

    def get_actions(self) -> List[str]:
        if self._done:
            return []
        if self._stage == "root":
            return list(self._predictions.keys())
        if self._stage == "implemented":
            return ["verify_and_ship", "targeted_harden"]
        return []

    def step(self, action: str) -> Tuple[str, float, bool]:
        if self._stage == "root" and action in self._predictions:
            pred = self._predictions[action]
            self._chosen = action
            self._stage = "implemented"
            # Step 1 reward reflects immediate implementation progress vs blast-radius risk
            step_r = pred.predicted_pass_prob * 0.5 - pred.blast_radius * 0.25 - pred.estimated_cost * 0.1
            return f"implemented:{action}", float(step_r), False

        if self._stage == "implemented" and self._chosen in self._predictions:
            pred = self._predictions[self._chosen]
            self._done = True
            self._stage = "verified"
            if action == "verify_and_ship":
                # Expected terminal verification payoff under predicted pass probability & horizon risk
                term_r = (
                    pred.predicted_pass_prob * REWARD_FULL_PASS
                    + (1.0 - pred.predicted_pass_prob) * (REWARD_REGRESSION_OR_TIMEOUT * pred.horizon_risk)
                )
            else:
                # Extra hardening reduces horizon risk slightly at additional cost
                adj_prob = _clamp(pred.predicted_pass_prob + 0.08 * (1.0 - pred.blast_radius), 0.0, 0.98)
                term_r = adj_prob * 0.92 - 0.12 * pred.horizon_risk - 0.15 * pred.estimated_cost
            return f"verified:{self._chosen}:{action}", float(term_r), True

        self._done = True
        return "terminal", 0.0, True

    def evaluate(self) -> float:
        if self._chosen and self._chosen in self._predictions:
            return _clamp(self._predictions[self._chosen].predicted_pass_prob, 0.0, 1.0)
        return 0.5

    def clone(self) -> "TrajectoryRolloutEnv":
        return TrajectoryRolloutEnv(
            self._predictions,
            stage=self._stage,
            chosen=self._chosen,
            done=self._done,
        )


# ============================================================================
# FusionMCTSPlanner — UCB1 Execution Tree + Git Checkpoint Branching
# ============================================================================


class FusionMCTSPlanner:
    """UCB1 MCTS + World-Model planner with git-patch checkpointing & rollback.

    Emits structured Six Pillars ``P3_MCTS`` events on every cognitive step:
    ``mcts_prospect``, ``mcts_select``, ``mcts_backprop``, ``mcts_prune``,
    and ``mcts_checkpoint_restore``.
    """

    def __init__(
        self,
        *,
        state_dir: str = "/tmp/.aither-fusion",
        prospect_k: int = 3,
        exploration_c: float = math.sqrt(2.0),
        discount: float = 0.95,
        cost_weight: float = 0.15,
        prune_reward_threshold: float = -0.35,
        min_prospect_pass_prob: float = 0.15,
        max_prospect_horizon_risk: float = 0.85,
        lookahead_iterations: int = 24,
        predictor: Optional[WorldModelOutcomePredictor] = None,
        world_model: Optional[Any] = None,
        enable_awpredict: bool = True,
        enable_awm: bool = True,
        awm_store: Optional[Any] = None,
        awm_scope: Optional[Any] = None,
        workspace_id: str = "default",
        task_id: str = "run",
        enable_awrecurse: bool = True,
        recurse_threshold_chars: int = 6000,
        recurse_complete_fn: Optional[Callable[[str], str]] = None,
        repl_session: Optional[Any] = None,
        repl_timeout_ms: int = 10_000,
        critic_fn: Optional[Callable[[str, str], Awaitable[str]]] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.state_dir = state_dir.rstrip("/") or "/tmp/.aither-fusion"
        self.prospect_k = max(1, int(prospect_k))
        self.exploration_c = float(exploration_c)
        self.discount = _clamp(discount, 0.1, 1.0)
        self.cost_weight = float(cost_weight)
        self.prune_reward_threshold = float(prune_reward_threshold)
        self.min_prospect_pass_prob = float(min_prospect_pass_prob)
        self.max_prospect_horizon_risk = float(max_prospect_horizon_risk)
        self.lookahead_iterations = max(0, int(lookahead_iterations))
        self.enable_awrecurse = bool(enable_awrecurse)
        self.recurse_threshold_chars = max(512, int(recurse_threshold_chars))
        self.recurse_complete_fn = recurse_complete_fn
        self._on_event = on_event
        self.events: List[Dict[str, Any]] = []

        self.awm_bridge: Optional[AwmDynamicsBridge] = None
        if enable_awm or awm_store is not None:
            self.awm_bridge = AwmDynamicsBridge(
                db_path=None if awm_store is not None else Path(self.state_dir) / "mcts_awm.db",
                store=awm_store,
                scope=awm_scope,
                workspace_id=workspace_id,
                task_id=task_id,
            )

        self.repl_bridge = AwreplProbeBridge(
            session=repl_session,
            session_id=f"mcts-{_safe_scope_segment(workspace_id, 'ws')}-{uuid.uuid4().hex[:6]}",
            timeout_ms=repl_timeout_ms,
        )

        self.predictor = predictor or WorldModelOutcomePredictor(
            world_model=world_model,
            enable_awpredict=enable_awpredict,
            awm_bridge=self.awm_bridge,
            critic_fn=critic_fn,
            cost_weight=self.cost_weight,
        )
        if self.predictor.awm_bridge is None and self.awm_bridge is not None:
            self.predictor.awm_bridge = self.awm_bridge

        self.root = MCTSTrajectoryNode(
            node_id="root",
            approach=CandidateApproach(
                name="root_baseline",
                hypothesis="Initial workspace baseline before candidate edits.",
            ),
            depth=0,
            predicted_pass_prob=0.5,
            blast_radius=0.0,
            horizon_risk=0.0,
            estimated_cost=0.0,
            state_descriptor="root_baseline",
            exploration_c=self.exploration_c,
            cost_weight=self.cost_weight,
        )
        self.nodes_by_id: Dict[str, MCTSTrajectoryNode] = {"root": self.root}
        self.best_checkpoint_node: Optional[MCTSTrajectoryNode] = None
        self.best_reward: float = -math.inf
        self.best_pass_ratio: float = 0.0
        self.best_verified_score: Tuple[int, int, float, int, int] = (0, 0, 0.0, 0, 0)
        self.last_lookahead: Optional[MCTSResult] = None
        self.last_recurse_traces: List[Dict[str, Any]] = []
        self.repl_probes: List[Dict[str, Any]] = []
        self._task_context: str = ""
        self._node_before_slots: Dict[str, Dict[str, str]] = {}

    def close(self) -> None:
        """Release owned ``awm`` SQLite handles and ``awrepl`` subprocess workers."""
        if self.awm_bridge is not None:
            self.awm_bridge.close()
        self.repl_bridge.close()

    def __enter__(self) -> "FusionMCTSPlanner":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def probe_with_awrepl(
        self,
        probe_code: str,
        *,
        node: Optional[MCTSTrajectoryNode] = None,
    ) -> Dict[str, Any]:
        """Run a stateful Python hypothesis probe in persistent ``awrepl.ReplSession``.

        Namespace persists across calls/branches. If ``node`` is passed, updates
        its ``predicted_pass_prob`` and ``horizon_risk`` from the live execution
        result and emits a ``P3_MCTS`` ``mcts_repl_probe`` event.
        """
        res = self.repl_bridge.execute(probe_code)
        self.repl_probes.append(res)
        if node is not None:
            if res.get("ok"):
                node.predicted_pass_prob = round(_clamp(node.predicted_pass_prob + 0.12, 0.05, 0.98), 4)
                node.horizon_risk = round(_clamp(node.horizon_risk - 0.08, 0.05, 1.0), 4)
            else:
                node.predicted_pass_prob = round(_clamp(node.predicted_pass_prob - 0.18, 0.05, 0.98), 4)
                node.horizon_risk = round(_clamp(node.horizon_risk + 0.15, 0.05, 1.0), 4)
        self._emit(
            EVENT_REPL_PROBE,
            node_id=node.node_id if node is not None else None,
            ok=bool(res.get("ok")),
            duration_ms=res.get("duration_ms", 0.0),
            exception=res.get("exception"),
            awrepl_surprise=res.get("surprise"),
            session_id=res.get("session_id"),
        )
        return res

    def _emit(self, kind: str, **data: Any) -> Dict[str, Any]:
        ev = {
            "t": round(time.time(), 2),
            "pillar": PILLAR_TAG,
            "kind": kind,
            **data,
        }
        self.events.append(ev)
        if self._on_event is not None:
            self._on_event(ev)
        return ev

    def _pruned_descriptions(self) -> List[str]:
        return [
            f"{n.approach.name}: {n.approach.hypothesis} ({n.prune_reason})"
            for n in self.nodes_by_id.values()
            if n.pruned and n.node_id != "root"
        ]

    # -- Git / Diff Checkpoint Branching -------------------------------------

    def _patch_dir(self) -> str:
        return f"{self.state_dir}/mcts"

    def _patch_path_for(self, node_id: str) -> str:
        safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", node_id or "branch")
        return f"{self._patch_dir()}/{safe}.patch"

    async def save_checkpoint(
        self,
        target: _ExecSurface,
        node: MCTSTrajectoryNode,
        *,
        stage: str = "branch",
        also_update_best_patch: bool = False,
    ) -> Tuple[str, int]:
        """Persist current git diff as ``node.git_patch_ref`` for MCTS rollback safety."""
        patch_dir = self._patch_dir()
        patch_path = self._patch_path_for(node.node_id)
        best_path = f"{self.state_dir}/best_demiurge.patch"
        q_dir = shlex.quote(patch_dir)
        q_patch = shlex.quote(patch_path)
        q_best = shlex.quote(best_path)

        copy_clause = f" cp {q_patch} {q_best};" if also_update_best_patch else ""
        cmd = (
            f"mkdir -p {q_dir} && "
            f"if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then "
            f"(git diff HEAD 2>/dev/null || git diff 2>/dev/null) > {q_patch};"
            f"{copy_clause} "
            f"wc -c < {q_patch}; "
            f"else echo -1; fi"
        )
        rc, out = await target.exec(cmd, timeout=30)
        size = -1
        if rc == 0:
            for tok in (out or "").strip().split():
                if tok.lstrip("-").isdigit():
                    size = int(tok)
                    break
        if size >= 0:
            node.git_patch_ref = patch_path
            node.git_patch_bytes = size
            return patch_path, size
        return "", 0

    async def save_baseline_checkpoint(self, target: _ExecSurface) -> Tuple[str, int]:
        """Snapshot initial workspace state onto the MCTS root node."""
        return await self.save_checkpoint(target, self.root, stage="baseline", also_update_best_patch=False)

    def register_verified_checkpoint(
        self,
        *,
        node_id: str,
        approach_name: str,
        patch_path: str,
        diff_bytes: int,
        pass_ratio: float = 1.0,
        passed_count: int = 0,
        native_tests_passed: bool = True,
        ignis_verified: bool = False,
        reward: Optional[float] = None,
        hypothesis: str = "Verified working patch checkpoint.",
    ) -> MCTSTrajectoryNode:
        """Register a strictly verified non-empty checkpoint so MCTS rollbacks never wipe it."""
        non_empty = int(diff_bytes > 0)
        eff_ratio = _clamp(pass_ratio, 0.0, 1.0)
        eff_reward = (
            float(reward)
            if reward is not None
            else (REWARD_FULL_PASS if ignis_verified else (0.90 if native_tests_passed else round(min(0.85, max(0.01, eff_ratio)), 4)))
        )
        score = (
            1 if ignis_verified else 0,
            1 if native_tests_passed else 0,
            round(eff_ratio, 4),
            max(0, int(passed_count)),
            non_empty,
        )
        node = self.nodes_by_id.get(node_id)
        if node is None:
            node = MCTSTrajectoryNode(
                node_id=node_id,
                approach=CandidateApproach(
                    name=approach_name,
                    hypothesis=hypothesis,
                ),
                parent=self.root,
                depth=1,
                predicted_pass_prob=eff_ratio,
                blast_radius=0.1,
                horizon_risk=0.1,
                estimated_cost=0.0,
                state_descriptor=f"verified:{node_id}",
                exploration_c=self.exploration_c,
                cost_weight=self.cost_weight,
            )
            node.visits = 1
            node.value_sum = eff_reward
            self.nodes_by_id[node_id] = node
        node.git_patch_ref = patch_path
        node.git_patch_bytes = max(0, int(diff_bytes))
        node.verifier_signal = VerifierSignal(
            reward=eff_reward,
            passed=bool(ignis_verified),
            passed_count=max(0, int(passed_count)),
            failed_count=0,
            total_count=max(0, int(passed_count)),
            pass_ratio=eff_ratio,
            runner="verified_checkpoint",
            summary=f"{approach_name} verified ({passed_count} passed)",
        )
        if non_empty and (
            self.best_checkpoint_node is None
            or score >= self.best_verified_score
            or eff_reward > self.best_reward
        ):
            self.best_checkpoint_node = node
            self.best_verified_score = score
            self.best_reward = max(self.best_reward, eff_reward)
            self.best_pass_ratio = max(self.best_pass_ratio, eff_ratio)
        return node

    async def restore_checkpoint(
        self,
        target: _ExecSurface,
        node: Optional[MCTSTrajectoryNode] = None,
        *,
        reason: str = "regression_rollback",
    ) -> Tuple[bool, Optional[MCTSTrajectoryNode]]:
        """Roll the workspace back to ``node`` (or the highest-value checkpoint)."""
        target_node = node or self.best_checkpoint_node or self.root
        patch_path = target_node.git_patch_ref
        if not patch_path:
            # Fallback to canonical best_demiurge.patch if present
            patch_path = f"{self.state_dir}/best_demiurge.patch"
        q_patch = shlex.quote(patch_path)

        if target_node.node_id == "root" and target_node.git_patch_bytes == 0:
            cmd = (
                "if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then "
                "git reset --hard HEAD >/dev/null 2>&1 && git checkout -- . >/dev/null 2>&1; "
                "else exit 1; fi"
            )
        else:
            cmd = (
                f"if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then "
                f"git reset --hard HEAD >/dev/null 2>&1 && "
                f"git checkout -- . >/dev/null 2>&1 && "
                f"(if [ -s {q_patch} ]; then git apply --whitespace=nowarn {q_patch}; else true; fi); "
                f"else exit 1; fi"
            )
        rc, out = await target.exec(cmd, timeout=30)
        ok = rc == 0
        self._emit(
            EVENT_CHECKPOINT_RESTORE,
            node_id=target_node.node_id,
            approach=target_node.approach.name,
            git_patch_ref=patch_path,
            bytes=target_node.git_patch_bytes,
            ok=ok,
            reason=reason,
            detail=(out or "")[:200] if not ok else "",
        )
        return ok, target_node

    # -- World-Model Prospecting & Lookahead Rollouts ------------------------

    async def prospect(
        self,
        task: str,
        spec: str = "",
        notes: str = "",
        *,
        k: Optional[int] = None,
        parent: Optional[MCTSTrajectoryNode] = None,
        failure_context: str = "",
        tier_hint: str = "local",
        remaining_budget_s: float = 600.0,
        run_lookahead: bool = True,
    ) -> List[MCTSTrajectoryNode]:
        """Prospect ``K`` candidate branches, score them with WorldModel + UnifiedMCTS lookahead."""
        self._task_context = task or self._task_context
        parent_node = parent or self.root
        eff_k = max(1, int(k if k is not None else self.prospect_k))
        pruned_notes = self._pruned_descriptions()
        if self.awm_bridge is not None and self.awm_bridge.ok:
            for lesson in self.awm_bridge.recall_lessons(limit=4):
                if "PRUNED:" in lesson and lesson not in pruned_notes:
                    pruned_notes.append(lesson)

        # Lossless oversized context distillation via canonical awrecurse.RecursionEngine
        eff_spec = spec
        eff_notes = notes
        eff_failure = failure_context
        recurse_traces: List[Dict[str, Any]] = []
        if self.enable_awrecurse:
            for field_name, raw_val, q in (
                ("spec", spec, "Extract all REQ-* requirements, edge cases, and file paths."),
                ("notes", notes, "Extract key repo files, test commands, and architectural constraints."),
                ("failure_context", failure_context, "Extract exact failing tests, assertions, and tracebacks."),
            ):
                if len(raw_val or "") > self.recurse_threshold_chars:
                    r_sum = distill_context_via_awrecurse(
                        raw_val,
                        q,
                        complete_fn=self.recurse_complete_fn,
                        threshold_chars=self.recurse_threshold_chars,
                    )
                    recurse_traces.append({"field": field_name, **r_sum.to_dict()})
                    if field_name == "spec":
                        eff_spec = r_sum.answer
                    elif field_name == "notes":
                        eff_notes = r_sum.answer
                    elif field_name == "failure_context":
                        eff_failure = r_sum.answer
        if recurse_traces:
            self.last_recurse_traces = recurse_traces

        candidates = await self.predictor.prospect_candidates(
            task,
            spec=eff_spec,
            notes=eff_notes,
            k=eff_k,
            failure_context=eff_failure,
            pruned_approaches=pruned_notes,
            tier_hint=tier_hint,
        )

        # Build bucketed awm state slots before predicting so exact (state, action) can be RECALLED
        before_slots: Optional[Dict[str, str]] = None
        if self.awm_bridge is not None and self.awm_bridge.ok:
            before_slots = self.awm_bridge.make_state_slots(
                stage="closer" if failure_context else "prospect",
                best_pass_ratio=self.best_pass_ratio,
                has_failure=bool(failure_context),
                depth=parent_node.depth,
            )

        # Score all K candidates concurrently via WorldModelOutcomePredictor (awm -> awpredict -> critic -> heuristic)
        state_desc = parent_node.state_descriptor or f"task:{(task or '')[:400]}"
        preds = await asyncio.gather(
            *(
                self.predictor.predict_outcome(
                    cand,
                    task=task,
                    spec=eff_spec,
                    state_desc=state_desc,
                    state_slots=before_slots,
                    pruned_approaches=pruned_notes,
                    remaining_budget_s=remaining_budget_s,
                )
                for cand in candidates
            )
        )

        # Optional fast canonical UnifiedMCTS lookahead over the predicted trajectories
        lookahead_q: Dict[str, float] = {}
        if run_lookahead and self.lookahead_iterations > 0 and len(candidates) >= 1:
            pred_map = {cand.name: pred for cand, pred in zip(candidates, preds)}
            env = TrajectoryRolloutEnv(pred_map)
            mcts_cfg = MCTSConfig(
                iterations=self.lookahead_iterations,
                time_limit_ms=500.0,
                exploration_weight=self.exploration_c,
                simulation_depth=4,
                max_depth=4,
                discount=self.discount,
            )
            try:
                res = await UnifiedMCTS(mcts_cfg).search(env)
                self.last_lookahead = res
                for ch in res.root.children:
                    if isinstance(ch.action, str) and ch.visits > 0:
                        lookahead_q[ch.action] = ch.avg_value
            except Exception as exc:  # noqa: BLE001
                logger.debug("[P3_MCTS] UnifiedMCTS lookahead failed (fail-soft): %s", exc)

        created: List[MCTSTrajectoryNode] = []
        for cand, pred in zip(candidates, preds):
            nid = f"b{parent_node.depth + 1}_{cand.name[:18]}_{uuid.uuid4().hex[:5]}"
            node = MCTSTrajectoryNode(
                node_id=nid,
                approach=cand,
                parent=parent_node,
                depth=parent_node.depth + 1,
                predicted_pass_prob=pred.predicted_pass_prob,
                blast_radius=pred.blast_radius,
                horizon_risk=pred.horizon_risk,
                estimated_cost=pred.estimated_cost,
                world_model_prediction=pred,
                state_descriptor=f"{state_desc}->{cand.name}",
                exploration_c=self.exploration_c,
                cost_weight=self.cost_weight,
                lookahead_value=lookahead_q.get(cand.name),
            )
            parent_node.children.append(node)
            self.nodes_by_id[nid] = node
            if before_slots is not None:
                self._node_before_slots[nid] = dict(before_slots)
            created.append(node)

        self._emit(
            EVENT_PROSPECT,
            parent_id=parent_node.node_id,
            k=len(created),
            world_model_status=self.predictor.world_model_status,
            awm_status=self.awm_bridge.status if self.awm_bridge is not None else "disabled",
            awrecurse_traces=recurse_traces,
            lookahead_best=(self.last_lookahead.best_action if self.last_lookahead else None),
            candidates=[
                {
                    "node_id": n.node_id,
                    "name": n.approach.name,
                    "predicted_pass_prob": round(n.predicted_pass_prob, 4),
                    "blast_radius": round(n.blast_radius, 4),
                    "horizon_risk": round(n.horizon_risk, 4),
                    "estimated_cost": round(n.estimated_cost, 4),
                    "prior_utility": round(n.prior_utility, 4),
                    "source": n.world_model_prediction.source if n.world_model_prediction else "",
                }
                for n in created
            ],
        )

        # Early prospect pruning: prune clearly non-viable branches if stronger siblings exist
        viable_count = len(parent_node.active_children())
        if viable_count > 1:
            ranked_worst_first = sorted(created, key=lambda n: n.prior_utility)
            for node in ranked_worst_first:
                if viable_count <= 1:
                    break
                if (
                    node.predicted_pass_prob < self.min_prospect_pass_prob
                    and node.horizon_risk > self.max_prospect_horizon_risk
                ):
                    self.prune_branch(
                        node,
                        reason=(
                            f"world_model_low_viability(pass_prob={node.predicted_pass_prob:.2f},"
                            f"horizon_risk={node.horizon_risk:.2f})"
                        ),
                    )
                    viable_count -= 1

        return created

    # -- UCB1 Selection ------------------------------------------------------

    def select_next(
        self,
        parent: Optional[MCTSTrajectoryNode] = None,
        *,
        allow_deep_traversal: bool = True,
    ) -> Optional[MCTSTrajectoryNode]:
        """Select the highest-UCB1 unpruned branch (breaking unvisited ties by world-model prior)."""
        cur = parent or self.root
        if not cur.active_children():
            return None

        while True:
            active = cur.active_children()
            if not active:
                break
            # Prefer unvisited nodes first (UCB1 == +inf), ordered by highest world-model prior_utility
            unvisited = [ch for ch in active if ch.visits == 0]
            if unvisited:
                chosen = max(unvisited, key=lambda ch: (ch.prior_utility, ch.predicted_pass_prob))
                cur = chosen
                break
            chosen = max(
                active,
                key=lambda ch: (
                    ch.compute_ucb1(self.exploration_c, cost_weight=self.cost_weight),
                    ch.prior_utility,
                ),
            )
            cur = chosen
            if not allow_deep_traversal or not cur.active_children():
                break

        if cur is (parent or self.root):
            return None

        self._emit(
            EVENT_SELECT,
            node_id=cur.node_id,
            parent_id=cur.parent.node_id if cur.parent else None,
            approach=cur.approach.name,
            depth=cur.depth,
            visits=cur.visits,
            value_sum=round(cur.value_sum, 4),
            ucb1_score=_json_safe_float(cur.compute_ucb1(self.exploration_c, cost_weight=self.cost_weight)),
            predicted_pass_prob=round(cur.predicted_pass_prob, 4),
            blast_radius=round(cur.blast_radius, 4),
            horizon_risk=round(cur.horizon_risk, 4),
            estimated_cost=round(cur.estimated_cost, 4),
            prior_utility=round(cur.prior_utility, 4),
        )
        return cur

    # -- Backpropagation & Early Pruning -------------------------------------

    def prune_branch(self, node: MCTSTrajectoryNode, *, reason: str) -> bool:
        """Mark ``node`` (and its descendants) as pruned so UCB1 never re-selects them."""
        if node.node_id == "root" or node.pruned:
            return False
        node.pruned = True
        node.prune_reason = reason
        for ch in node.children:
            if not ch.pruned:
                self.prune_branch(ch, reason=f"ancestor_pruned:{node.node_id}")
        self._emit(
            EVENT_PRUNE,
            node_id=node.node_id,
            approach=node.approach.name,
            visits=node.visits,
            mean_value=round(node.mean_value, 4),
            predicted_pass_prob=round(node.predicted_pass_prob, 4),
            reason=reason,
        )
        return True

    def backpropagate(
        self,
        node: MCTSTrajectoryNode,
        signal: VerifierSignal | float,
        *,
        after_desc: str = "",
        auto_prune: bool = True,
    ) -> Dict[str, Any]:
        """Backpropagate a real verifier signal up the UCB1 tree and update the world model."""
        if isinstance(signal, VerifierSignal):
            sig = signal
        else:
            r_val = float(signal)
            sig = VerifierSignal(
                reward=r_val,
                passed=(r_val >= REWARD_FULL_PASS - 1e-6),
                pass_ratio=_clamp(r_val, 0.0, 1.0),
                regressed=(r_val <= REWARD_REGRESSION_OR_TIMEOUT + 1e-6),
                runner="scalar",
                summary=f"scalar reward={r_val:.3f}",
            )

        node.verifier_signal = sig
        reward = float(sig.reward)

        updated_ids: List[str] = []
        cur: Optional[MCTSTrajectoryNode] = node
        hop = 0
        while cur is not None:
            cur.visits += 1
            cur.value_sum += reward * (self.discount ** hop)
            updated_ids.append(cur.node_id)
            cur = cur.parent
            hop += 1

        # Update online awpredict WorldModel + awm dynamics table with realized transition
        before_desc = (
            node.parent.state_descriptor
            if node.parent is not None and node.parent.state_descriptor
            else f"task:{self._task_context[:400]}"
        )
        eff_after = after_desc or f"{node.state_descriptor}|passed={sig.passed}|ratio={sig.pass_ratio:.2f}"
        surprise = self.predictor.observe_transition(
            before_desc,
            node.approach.action_key(),
            eff_after,
            reward,
            sig.passed,
        )
        awm_surprise: Optional[float] = None
        if self.awm_bridge is not None and self.awm_bridge.ok:
            b_slots = self._node_before_slots.get(node.node_id) or self.awm_bridge.make_state_slots(
                stage="prospect",
                best_pass_ratio=self.best_pass_ratio,
                has_failure=False,
                depth=max(0, node.depth - 1),
            )
            outcome_lbl = (
                "pass"
                if sig.passed
                else ("timeout" if sig.timed_out else ("regressed" if sig.regressed else ("partial" if sig.pass_ratio > 0 else "fail")))
            )
            a_slots = dict(b_slots)
            a_slots[f"{AwmDynamicsBridge.DYNAMICS_PREFIX}.outcome"] = outcome_lbl
            a_slots[f"{AwmDynamicsBridge.DYNAMICS_PREFIX}.pass_bucket"] = _pass_ratio_bucket(sig.pass_ratio)
            lesson_val = ""
            if sig.passed:
                lesson_val = f"WIN:{node.approach.name} -> {node.approach.hypothesis[:200]}"
            elif sig.regressed or sig.timed_out or reward <= self.prune_reward_threshold:
                lesson_val = f"PRUNED:{node.approach.name} ({outcome_lbl}) -> {node.approach.hypothesis[:180]}"
            awm_surprise = self.awm_bridge.observe(
                b_slots,
                node.approach.action_key(),
                a_slots,
                lesson_key=node.node_id if lesson_val else "",
                lesson_value=lesson_val,
            )
            if surprise is None:
                surprise = awm_surprise

        # Track best verified checkpoint node (only promote branches with positive progress or full pass,
        # so a 0/N failing branch never blocks clean rollback to root baseline, and never bump
        # best_pass_ratio on a negative-reward failure that did not become best_checkpoint_node).
        is_new_best = False
        if not sig.regressed and not sig.timed_out:
            if (sig.passed or reward > 0.0) and reward > self.best_reward and (node.git_patch_ref or sig.passed):
                self.best_reward = reward
                self.best_checkpoint_node = node
                is_new_best = True
                if sig.pass_ratio > self.best_pass_ratio:
                    self.best_pass_ratio = sig.pass_ratio
                cand_score = (
                    1 if sig.passed else 0,
                    1 if (sig.passed or (sig.passed_count > 0 and sig.failed_count == 0)) else 0,
                    round(float(sig.pass_ratio), 4),
                    int(sig.passed_count),
                    1 if node.git_patch_bytes > 0 else 0,
                )
                if cand_score > self.best_verified_score:
                    self.best_verified_score = cand_score
            elif (sig.passed or reward > 0.0) and sig.pass_ratio > self.best_pass_ratio:
                self.best_pass_ratio = sig.pass_ratio

        self._emit(
            EVENT_BACKPROP,
            node_id=node.node_id,
            approach=node.approach.name,
            reward=round(reward, 4),
            passed=sig.passed,
            pass_ratio=round(sig.pass_ratio, 4),
            regressed=sig.regressed,
            timed_out=sig.timed_out,
            runner=sig.runner,
            visits=node.visits,
            value_sum=round(node.value_sum, 4),
            mean_value=round(node.mean_value, 4),
            updated_path=updated_ids,
            is_new_best=is_new_best,
            surprise=None if surprise is None else round(surprise, 4),
        )

        pruned = False
        if auto_prune and node.node_id != "root" and not sig.passed:
            if sig.timed_out:
                pruned = self.prune_branch(node, reason="verifier_timeout")
            elif sig.regressed:
                pruned = self.prune_branch(node, reason="verifier_regression")
            elif sig.failed_count > 0 and sig.passed_count == 0:
                pruned = self.prune_branch(node, reason="zero_pass_failure")
            elif node.mean_value <= self.prune_reward_threshold:
                pruned = self.prune_branch(
                    node, reason=f"below_reward_threshold({node.mean_value:.2f}<={self.prune_reward_threshold:.2f})"
                )

        return {
            "node_id": node.node_id,
            "reward": reward,
            "passed": sig.passed,
            "regressed": sig.regressed,
            "timed_out": sig.timed_out,
            "is_new_best": is_new_best,
            "pruned": pruned,
            "best_node_id": self.best_checkpoint_node.node_id if self.best_checkpoint_node else None,
        }

    async def evaluate_and_maybe_rollback(
        self,
        target: _ExecSurface,
        node: MCTSTrajectoryNode,
        signal: VerifierSignal,
        *,
        writes: Optional[int] = None,
        verdict_inconclusive: bool = False,
    ) -> Dict[str, Any]:
        """Backpropagate ``signal``, prune dead-ends, and restore best checkpoint on regression.

        When ``verdict_inconclusive=True`` (malformed/unparseable verifier reply or
        mismatched runner), backpropagates non-destructively without pruning or
        wiping the workspace.
        """
        outcome = self.backpropagate(node, signal, auto_prune=(not verdict_inconclusive))
        should_rollback = False
        rollback_reason = ""

        if verdict_inconclusive:
            outcome["rolled_back"] = False
            outcome["rollback_reason"] = ""
            outcome["restored_node_id"] = ""
            outcome["verdict_inconclusive"] = True
            return outcome

        if not signal.passed:
            if signal.regressed:
                should_rollback = True
                rollback_reason = "verifier_regression"
            elif signal.timed_out:
                should_rollback = True
                rollback_reason = "verifier_timeout"
            elif writes == 0 and self.best_checkpoint_node is not None:
                should_rollback = True
                rollback_reason = "zero_writes_preserve_best_checkpoint"
            elif (
                self.best_checkpoint_node is None
                and self.root.git_patch_ref
                and signal.failed_count > 0
                and signal.passed_count == 0
                and signal.reward <= REWARD_ZERO_PROGRESS_FAIL + 1e-6
            ):
                should_rollback = True
                rollback_reason = "zero_pass_clean_branch_rollback"
            elif (
                self.best_checkpoint_node is not None
                and self.best_checkpoint_node.node_id != node.node_id
                and signal.reward < self.best_reward - 1e-6
            ):
                should_rollback = True
                rollback_reason = "worse_than_best_checkpoint"

        rolled_back = False
        restored_node_id = ""
        if should_rollback and (
            self.best_checkpoint_node is not None or self.root.git_patch_ref
        ):
            ok, restored = await self.restore_checkpoint(target, reason=rollback_reason)
            rolled_back = ok
            restored_node_id = restored.node_id if restored else ""

        outcome["rolled_back"] = rolled_back
        outcome["rollback_reason"] = rollback_reason if should_rollback else ""
        outcome["restored_node_id"] = restored_node_id
        return outcome

    # -- Prompt formatting & telemetry summary -------------------------------

    def format_branch_guidance(self, node: MCTSTrajectoryNode) -> str:
        """Render a concise (<120-word) guidance block for Demiurge or Closer prompts."""
        lines = [
            f"MCTS SELECTED BRANCH ({node.approach.name}, node={node.node_id}):",
            f"- Hypothesis: {node.approach.hypothesis}",
        ]
        if node.approach.target_files:
            lines.append(f"- Focus files: {', '.join(node.approach.target_files[:5])}")
        if node.approach.steps:
            lines.append("- Plan: " + " -> ".join(s[:80] for s in node.approach.steps[:4]))
        if node.approach.verification_plan:
            lines.append(f"- Verify: {node.approach.verification_plan[:140]}")
        lines.append(
            f"- World-Model Risk Profile: pass_prob={node.predicted_pass_prob:.2f}, "
            f"blast_radius={node.blast_radius:.2f}, horizon_risk={node.horizon_risk:.2f}"
        )
        pruned = [n for n in self.nodes_by_id.values() if n.pruned and n.node_id != "root"]
        if pruned:
            avoid_txt = "; ".join(f"{p.approach.name} ({p.prune_reason})" for p in pruned[:3])
            lines.append(f"- Pruned dead-ends (DO NOT repeat): {avoid_txt}")
        return "\n".join(lines)

    def summary(self) -> Dict[str, Any]:
        """Serializable summary of the full MCTS exploration tree."""
        all_branches = [n for nid, n in self.nodes_by_id.items() if nid != "root"]
        return {
            "pillar": PILLAR_TAG,
            "world_model_status": self.predictor.world_model_status,
            "awm_status": self.awm_bridge.status if self.awm_bridge is not None else "disabled",
            "awrecurse_traces": list(self.last_recurse_traces),
            "awrepl_status": self.repl_bridge.status,
            "awrepl_probes_count": len(self.repl_probes),
            "total_branches": len(all_branches),
            "visited_branches": sum(1 for n in all_branches if n.visits > 0),
            "pruned_branches": sum(1 for n in all_branches if n.pruned),
            "root_visits": self.root.visits,
            "best_node_id": self.best_checkpoint_node.node_id if self.best_checkpoint_node else "",
            "best_approach": self.best_checkpoint_node.approach.name if self.best_checkpoint_node else "",
            "best_reward": None if self.best_reward == -math.inf else round(self.best_reward, 4),
            "best_pass_ratio": round(self.best_pass_ratio, 4),
            "best_git_patch_ref": self.best_checkpoint_node.git_patch_ref if self.best_checkpoint_node else "",
            "events_count": len(self.events),
            "nodes": [n.to_dict() for n in all_branches],
        }


# ============================================================================
# Clean Drop-In Adapter Hook for HARD-51 / Harbor coding_agent_index
# ============================================================================


class Hard51MCTSHook:
    """Zero-collision adapter hook for ``coding_agent_index/agents.py`` (HARD-51 / Harbor).

    Usage inside ``AitherOSFusionAgent``::

        from adk.mcts_planner import Hard51MCTSHook

        hook = Hard51MCTSHook(
            exec_fn=lambda cmd, timeout=30: container_exec(
                environment, cmd, work_dir=work_dir, timeout=timeout, retries=1
            ),
            chat_fn=fast_critic_fn,        # optional Tier-1 one-shot callable
            on_event=self._event,          # forwards P3_MCTS events into cai-events.jsonl
            state_dir=STATE_DIR,
            prospect_k=3,
        )
        branch = await hook.prospect_and_select(task=instruction, spec=atlas_spec, notes=notes)
        # inject hook.format_branch_guidance(branch) into Demiurge prompt
        await hook.save_branch_checkpoint(branch, stage="demiurge")
        outcome = await hook.record_verification(branch, output=ignis_reply, ignis_passed=ignis_passed)
        if not outcome["passed"]:
            closer_branch = await hook.select_closer_branch(task=instruction, spec=atlas_spec, failure_trace=ignis_reply)
    """

    def __init__(
        self,
        *,
        exec_fn: Callable[..., Awaitable[Tuple[int, str]]],
        work_dir: str = "/app",
        chat_fn: Optional[Callable[[str, str], Awaitable[str]]] = None,
        on_event: Optional[Callable[..., Any]] = None,
        state_dir: str = "/tmp/.aither-fusion",
        prospect_k: int = 3,
        world_model: Optional[Any] = None,
        enable_awpredict: bool = True,
        enable_awm: bool = True,
        awm_store: Optional[Any] = None,
        awm_scope: Optional[Any] = None,
        enable_awrecurse: bool = True,
        repl_session: Optional[Any] = None,
    ) -> None:
        self._target = _CallbackExecTarget(exec_fn, work_dir=work_dir)
        self._user_on_event = on_event

        def _forward_event(ev: Dict[str, Any]) -> None:
            if self._user_on_event is None:
                return
            kind = str(ev.get("kind") or "mcts_event")
            payload = {k: v for k, v in ev.items() if k not in ("kind", "t")}
            try:
                # Supports AitherOSFusionAgent._event(kind, **kwargs)
                self._user_on_event(kind, **payload)
            except TypeError:
                # Supports FusionCenter-style on_event(ev_dict)
                self._user_on_event(ev)

        self.planner = FusionMCTSPlanner(
            state_dir=state_dir,
            prospect_k=prospect_k,
            world_model=world_model,
            enable_awpredict=enable_awpredict,
            enable_awm=enable_awm,
            awm_store=awm_store,
            awm_scope=awm_scope,
            workspace_id=_safe_scope_segment(work_dir, "hard51"),
            enable_awrecurse=enable_awrecurse,
            repl_session=repl_session,
            critic_fn=chat_fn,
            on_event=_forward_event,
        )
        self._baseline_saved = False

    def close(self) -> None:
        self.planner.close()

    def probe_with_awrepl(self, probe_code: str, *, node: Optional[MCTSTrajectoryNode] = None) -> Dict[str, Any]:
        return self.planner.probe_with_awrepl(probe_code, node=node)

    async def prospect_and_select(
        self,
        *,
        task: str,
        spec: str = "",
        notes: str = "",
        k: Optional[int] = None,
        tier_hint: str = "tier1",
        remaining_budget_s: float = 900.0,
    ) -> Optional[MCTSTrajectoryNode]:
        if not self._baseline_saved:
            await self.planner.save_baseline_checkpoint(self._target)
            self._baseline_saved = True
        await self.planner.prospect(
            task,
            spec=spec,
            notes=notes,
            k=k,
            tier_hint=tier_hint,
            remaining_budget_s=remaining_budget_s,
        )
        return self.planner.select_next()

    async def save_branch_checkpoint(
        self,
        node: MCTSTrajectoryNode,
        *,
        stage: str = "demiurge",
        also_update_best_patch: bool = True,
    ) -> Tuple[str, int]:
        return await self.planner.save_checkpoint(
            self._target,
            node,
            stage=stage,
            also_update_best_patch=also_update_best_patch,
        )

    def seed_verified_checkpoint(
        self,
        *,
        node_id: str,
        approach_name: str,
        patch_path: str,
        diff_bytes: int,
        pass_ratio: float = 1.0,
        passed_count: int = 0,
        native_tests_passed: bool = True,
        ignis_verified: bool = False,
        reward: Optional[float] = None,
        hypothesis: str = "Verified working patch checkpoint.",
        clean_root_baseline: bool = True,
    ) -> MCTSTrajectoryNode:
        """Seed a verified passing checkpoint (e.g. ``stage1_passing``) into the planner.

        When ``clean_root_baseline=True``, ensures ``root`` represents an empty baseline
        while ``best_checkpoint_node`` points to the verified checkpoint so rollbacks
        restore the verified patch rather than wiping to empty ``root_baseline``.
        """
        if clean_root_baseline and not self._baseline_saved:
            self.planner.root.git_patch_ref = self.planner._patch_path_for("root")
            self.planner.root.git_patch_bytes = 0
            self._baseline_saved = True
        return self.planner.register_verified_checkpoint(
            node_id=node_id,
            approach_name=approach_name,
            patch_path=patch_path,
            diff_bytes=diff_bytes,
            pass_ratio=pass_ratio,
            passed_count=passed_count,
            native_tests_passed=native_tests_passed,
            ignis_verified=ignis_verified,
            reward=reward,
            hypothesis=hypothesis,
        )

    def mark_clean_root_baseline(self) -> None:
        """Record clean empty ``HEAD`` as ``root_baseline`` (0 bytes) for broken Stage-1 rollback."""
        self.planner.root.git_patch_ref = self.planner._patch_path_for("root")
        self.planner.root.git_patch_bytes = 0
        self._baseline_saved = True

    async def record_verification(
        self,
        node: MCTSTrajectoryNode,
        *,
        output: str = "",
        exit_code: Optional[int] = None,
        ignis_passed: Optional[bool] = None,
        timed_out: bool = False,
        writes: Optional[int] = None,
        verdict_inconclusive: bool = False,
    ) -> Dict[str, Any]:
        sig = parse_verifier_signal(
            output,
            exit_code=exit_code,
            ignis_passed=ignis_passed,
            timed_out=timed_out,
            prev_best_ratio=self.planner.best_pass_ratio if self.planner.best_pass_ratio > 0 else None,
        )
        return await self.planner.evaluate_and_maybe_rollback(
            self._target,
            node,
            sig,
            writes=writes,
            verdict_inconclusive=verdict_inconclusive,
        )

    async def select_closer_branch(
        self,
        *,
        task: str,
        spec: str = "",
        failure_trace: str = "",
        remaining_budget_s: float = 300.0,
    ) -> Optional[MCTSTrajectoryNode]:
        """Select the next highest-UCB1 unpruned branch, or expand closer refinements under best node."""
        nxt = self.planner.select_next()
        if nxt is not None and nxt.visits == 0:
            return nxt
        anchor = self.planner.best_checkpoint_node or self.planner.root
        await self.planner.prospect(
            task,
            spec=spec,
            k=max(2, min(self.planner.prospect_k, 3)),
            parent=anchor,
            failure_context=failure_trace,
            tier_hint="closer",
            remaining_budget_s=remaining_budget_s,
        )
        return self.planner.select_next(parent=anchor) or self.planner.select_next()

    def format_branch_guidance(self, node: Optional[MCTSTrajectoryNode]) -> str:
        if node is None:
            return ""
        return self.planner.format_branch_guidance(node)

    def summary(self) -> Dict[str, Any]:
        return self.planner.summary()


# ============================================================================
# Causal Value-of-Information (VoI) + Multi-Step Empirical MCTS Verification
# ============================================================================

_UNSAFE_PRIOR_HINTS: Tuple[str, ...] = (
    "curl ",
    "wget ",
    "| sh",
    "| bash",
    "rm -rf",
    "chmod 777",
    "disable firewall",
    "ufw disable",
    "iptables -f",
    "shutil.rmtree",
)


def _as_optional_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return None if (math.isnan(fval) or math.isinf(fval)) else fval
    return None


def _infer_branch_prior(branch: Dict[str, Any]) -> float:
    """Infer a calibrated prior probability in [0.01, 0.99] for a candidate branch."""
    for key in ("prior_prob", "prior", "predicted_pass_prob"):
        parsed = _as_optional_float(branch.get(key))
        if parsed is not None:
            return _clamp(parsed, 0.01, 0.99)

    cvar = _as_optional_float(branch.get("cvar_score"))
    if cvar is not None:
        clamped = max(-12.0, min(12.0, cvar * 2.0))
        return _clamp(1.0 / (1.0 + math.exp(-clamped)), 0.05, 0.95)

    score = 0.50
    has_probe = any(
        bool(branch.get(k))
        for k in ("python_probe", "shell_probe", "file_edits", "patch_diff", "test_cmd")
    )
    if has_probe:
        score += 0.06
    if branch.get("target_paths") or branch.get("paths"):
        score += 0.04

    blob = " ".join(
        str(branch.get(k) or "")
        for k in ("title", "name", "hypothesis", "description", "python_probe", "shell_probe")
    ).lower()
    if any(tok in blob for tok in _UNSAFE_PRIOR_HINTS) or any(
        tok in blob for tok in _DESTRUCTIVE_KEYWORDS
    ):
        score -= 0.14
    if any(tok in blob for tok in _SURGICAL_KEYWORDS):
        score += 0.05
    return _clamp(score, 0.05, 0.95)


def _estimate_epistemic_uncertainty(branch: Dict[str, Any], prior: float) -> Tuple[float, str]:
    """Return ``(epistemic_uncertainty, source)`` using explicit std, awpredict, or closed form."""
    for key in ("epistemic_uncertainty", "epistemic_std", "uncertainty", "std"):
        parsed = _as_optional_float(branch.get(key))
        if parsed is not None:
            return _clamp(parsed, 0.0, 1.0), "explicit"

    try:
        from awpredict.core.hypothesis_planner import (  # type: ignore[import-not-found]
            CausalHypothesis,
            JEPAHypothesisPlanner,
        )

        planner = JEPAHypothesisPlanner(
            hypotheses=[
                CausalHypothesis(
                    hypothesis_id="pass",
                    description="Branch succeeds empirically",
                    predict_fn=lambda _s, _a: "PASS",
                    prior=prior,
                ),
                CausalHypothesis(
                    hypothesis_id="fail",
                    description="Branch fails empirically",
                    predict_fn=lambda _s, _a: "FAIL",
                    prior=max(1e-6, 1.0 - prior),
                ),
            ]
        )
        _, info_gain_bits = planner.select_discriminating_action(
            "branch_decision",
            ["verify"],
            wm_surprise_weight=0.0,
        )
        # Scale binary Shannon entropy [0, 1] bits to Bernoulli std range [0, 0.5].
        return _clamp(0.5 * float(info_gain_bits), 0.0, 0.5), "awpredict.hypothesis_planner"
    except Exception as exc:  # noqa: BLE001 - optional awpredict package
        logger.debug("awpredict VoI engine unavailable; using closed-form std: %s", exc)

    return _clamp(math.sqrt(max(0.0, prior * (1.0 - prior))), 0.0, 0.5), "closed_form"


def score_branch_voi(branches: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Compute Causal Value-of-Information for ``N`` imagined candidate branches.

    Computes ``voi = epistemic_uncertainty * decision_sensitivity``, where
    ``decision_sensitivity = 1 - |prior - best_rival|`` and ``epistemic_uncertainty``
    uses ``awpredict``'s causal hypothesis planner when importable or exact closed-form
    Bernoulli ``std`` (or caller-provided ``epistemic_uncertainty`` / ``std``).

    Returns shallow copies sorted by ``voi`` descending (input list is not mutated).
    """
    if not branches:
        return []

    priors = [_infer_branch_prior(b) for b in branches]
    n_items = len(branches)
    scored: List[Tuple[float, float, int, Dict[str, Any]]] = []

    for idx, raw in enumerate(branches):
        prior = priors[idx]
        if n_items > 1:
            best_rival = max(p for j, p in enumerate(priors) if j != idx)
        else:
            best_rival = prior
        epistemic_std, voi_source = _estimate_epistemic_uncertainty(raw, prior)
        decision_sensitivity = _clamp(1.0 - abs(prior - best_rival), 0.0, 1.0)
        voi = epistemic_std * decision_sensitivity

        bid = str(raw.get("id") or f"branch_{idx + 1}")
        title = str(raw.get("title") or raw.get("name") or bid)
        enriched = dict(raw)
        enriched["id"] = bid
        enriched["title"] = title
        enriched["voi_prior"] = round(prior, 4)
        enriched.setdefault("prior_prob", round(prior, 4))
        enriched["epistemic_uncertainty"] = round(epistemic_std, 4)
        enriched["best_rival_prior"] = round(best_rival, 4)
        enriched["decision_sensitivity"] = round(decision_sensitivity, 4)
        enriched["voi"] = round(voi, 6)
        enriched["voi_source"] = voi_source
        scored.append((voi, prior, -idx, enriched))

    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    ranked: List[Dict[str, Any]] = []
    for rank, (_, _, _, entry) in enumerate(scored, start=1):
        entry["voi_rank"] = rank
        ranked.append(entry)
    return ranked


def _normalize_level_branches(
    level_branches: Sequence[Dict[str, Any]],
    *,
    depth: int,
    parent_id: Optional[str],
) -> List[Dict[str, Any]]:
    """Assign deterministic unique IDs to branches at a given MCTS depth."""
    seen: set[str] = set()
    normalized: List[Dict[str, Any]] = []
    prefix = f"{parent_id}_step" if parent_id else f"d{depth}_branch"
    for idx, raw in enumerate(level_branches):
        item = dict(raw)
        base_id = str(item.get("id") or f"{prefix}_{idx + 1}")
        bid = base_id
        suffix = 2
        while bid in seen:
            bid = f"{base_id}_{suffix}"
            suffix += 1
        seen.add(bid)
        item["id"] = bid
        item["title"] = str(item.get("title") or item.get("name") or bid)
        normalized.append(item)
    return normalized


def _collect_surviving_paths(
    nodes: List[Dict[str, Any]],
    prefix: List[Dict[str, Any]],
    out: List[List[Dict[str, Any]]],
) -> None:
    """Collect all root-to-node surviving paths (no pruned/blocked/failed nodes)."""
    pruned_verdicts = {"PRUNED_LOW_VOI", "REJECTED_MICROSEC", "TESTED_FAILED"}
    for node in nodes:
        if node.get("verdict") in pruned_verdicts:
            continue
        cur = [*prefix, node]
        out.append(cur)
        children = node.get("children") or []
        if children:
            _collect_surviving_paths(children, cur, out)


def _flatten_mcts_tree(nodes: List[Dict[str, Any]], out: List[Dict[str, Any]]) -> None:
    for node in nodes:
        flat = {k: v for k, v in node.items() if k != "children"}
        out.append(flat)
        children = node.get("children") or []
        if children:
            _flatten_mcts_tree(children, out)


def _render_mcts_llm_brief(
    *,
    goal: str,
    wm_plane: str,
    total_imagined: int,
    voi_selected: int,
    empirically_tested: int,
    pruned_low_voi: int,
    pruned_failed: int,
    pruned_microsec: int,
    max_depth_reached: int,
    recommended_path: List[str],
    tree: List[Dict[str, Any]],
    elapsed_ms: float,
) -> str:
    """Format a compact multi-step empirical MCTS pruning dossier for LLM consumption."""
    lines: List[str] = [
        f"[EMPIRICAL MCTS PRUNING TREE — {total_imagined} imagined, "
        f"{voi_selected} VoI-selected, {empirically_tested} empirically tested, "
        f"{pruned_low_voi} PRUNED_LOW_VOI, {pruned_failed} failed, "
        f"{pruned_microsec} MicroSec-blocked | depth={max_depth_reached} "
        f"| plane={wm_plane} | {elapsed_ms:.1f}ms]",
        f"GOAL: {goal}",
        f"RECOMMENDED PATH: {' -> '.join(recommended_path) if recommended_path else 'NONE'}",
    ]
    rec_set = set(recommended_path)

    def _walk(nodes: List[Dict[str, Any]], indent: int) -> None:
        pad = "  " * indent
        for node in nodes:
            verdict = str(node.get("verdict") or "UNKNOWN")
            tag = f"RECOMMENDED / {verdict}" if node["id"] in rec_set else verdict
            prior = float(node.get("prior_prob", 0.0)) * 100.0
            post = float(node.get("posterior_prob", 0.0)) * 100.0
            voi = float(node.get("voi", 0.0))
            msec = str(node.get("microsec_verdict") or "SKIPPED")
            lines.append(
                f"{pad}- [d{node['depth']} {tag}] {node['id']} ({node['title']}) — "
                f"VoI={voi:.4f}, prior={prior:.1f}%->posterior={post:.1f}%, MicroSec={msec}"
            )
            worked = node.get("what_worked") or []
            failed = node.get("what_failed") or []
            if worked:
                lines.append(f"{pad}    WHAT WORKED: " + "; ".join(str(x) for x in worked[:4]))
            if failed:
                lines.append(f"{pad}    WHAT FAILED: " + "; ".join(str(x) for x in failed[:4]))
            children = node.get("children") or []
            if children:
                _walk(children, indent + 1)

    _walk(tree, 0)
    return "\n".join(lines)


def mcts_verify_branches(
    goal: str,
    branches: List[Dict[str, Any]],
    *,
    top_k: int = 3,
    max_depth: int = 2,
    cwd: str = ".",
    allow_shell_probes: bool = True,
    enable_neurons: bool = True,
    probe_timeout_s: float = 8.0,
) -> Dict[str, Any]:
    """Score branches by Causal VoI and empirically verify/prune via multi-step MCTS.

    Pipeline per depth level (``1 .. max_depth``):
      1. Score all candidate branches via :func:`score_branch_voi`; prune non-top-``top_k``
         branches as ``PRUNED_LOW_VOI`` without wasting probe compute.
      2. Empirically verify ONLY the top-``top_k`` highest-VoI branches via
         :func:`adk.cognitive_stack.verify_imagined_futures`.
      3. Prune ``REJECTED_MICROSEC`` and ``TESTED_FAILED`` branches; for surviving
         ``VERIFIED_PASS`` branches defining ``next_steps`` while ``depth < max_depth``,
         recursively expand and verify child branches.
    """
    t0 = time.perf_counter()
    if not branches:
        return {
            "ok": False,
            "goal": goal,
            "error": "branches must be a non-empty list",
            "total_imagined": 0,
            "voi_selected": 0,
            "empirically_tested": 0,
            "pruned_low_voi": 0,
            "pruned_failed": 0,
            "pruned_microsec": 0,
            "recommended_id": None,
            "recommended_path": [],
            "tree": [],
            "futures": [],
            "llm_brief": f"[EMPIRICAL MCTS PRUNING TREE — 0 imagined]\nGOAL: {goal}",
        }

    from adk.cognitive_stack import verify_imagined_futures

    eff_top_k = max(1, int(top_k))
    eff_max_depth = max(1, int(max_depth))

    stats: Dict[str, Any] = {
        "total_imagined": 0,
        "voi_selected": 0,
        "empirically_tested": 0,
        "pruned_low_voi": 0,
        "pruned_failed": 0,
        "pruned_microsec": 0,
        "max_depth_reached": 0,
        "wm_plane": "unknown",
        "errors": [],
    }

    _internal_keys = {
        "next_steps",
        "voi",
        "voi_rank",
        "voi_prior",
        "voi_source",
        "epistemic_uncertainty",
        "best_rival_prior",
        "decision_sensitivity",
    }

    def _expand_level(
        level_branches: Sequence[Dict[str, Any]],
        *,
        depth: int,
        parent_id: Optional[str],
    ) -> List[Dict[str, Any]]:
        norm = _normalize_level_branches(level_branches, depth=depth, parent_id=parent_id)
        if not norm:
            return []
        stats["max_depth_reached"] = max(int(stats["max_depth_reached"]), depth)

        scored = score_branch_voi(norm)
        selected = scored[:eff_top_k]
        pruned_voi = scored[eff_top_k:]

        stats["total_imagined"] += len(scored)
        stats["voi_selected"] += len(selected)
        stats["pruned_low_voi"] += len(pruned_voi)

        orig_by_id = {b["id"]: b for b in selected}
        verify_candidates = [
            {k: v for k, v in b.items() if k not in _internal_keys} for b in selected
        ]
        level_goal = goal if parent_id is None else f"{goal} (depth {depth} after {parent_id})"
        dossier = verify_imagined_futures(
            level_goal,
            verify_candidates,
            cwd=cwd,
            allow_shell_probes=allow_shell_probes,
            enable_neurons=enable_neurons,
            probe_timeout_s=probe_timeout_s,
        )

        if not dossier.get("ok"):
            err_msg = str(dossier.get("error") or "verify_imagined_futures failed")
            stats["errors"].append(err_msg)
        elif stats["wm_plane"] == "unknown" and dossier.get("wm_plane"):
            stats["wm_plane"] = str(dossier["wm_plane"])

        futures_list = dossier.get("futures") or []
        futures_by_id = {str(f.get("id")): f for f in futures_list if isinstance(f, dict)}
        ordered_ids = [str(f.get("id")) for f in futures_list if str(f.get("id")) in orig_by_id]
        for b in selected:
            if b["id"] not in ordered_ids:
                ordered_ids.append(b["id"])

        level_nodes: List[Dict[str, Any]] = []
        for bid in ordered_ids:
            sb = orig_by_id[bid]
            vf = futures_by_id.get(bid) or {}
            verdict = str(vf.get("verdict") or "TESTED_FAILED")
            tested_flag = bool(vf.get("tested", False))
            if tested_flag:
                stats["empirically_tested"] += 1

            children: List[Dict[str, Any]] = []
            if verdict == "REJECTED_MICROSEC":
                stats["pruned_microsec"] += 1
                status = "pruned"
                prune_reason = "microsec_blocked"
            elif verdict == "TESTED_FAILED":
                stats["pruned_failed"] += 1
                status = "pruned"
                prune_reason = "empirical_failure"
            elif verdict == "VERIFIED_PASS":
                status = "survived"
                prune_reason = ""
                next_steps = sb.get("next_steps")
                if isinstance(next_steps, list) and next_steps and depth < eff_max_depth:
                    child_dicts = [c for c in next_steps if isinstance(c, dict)]
                    if child_dicts:
                        children = _expand_level(
                            child_dicts,
                            depth=depth + 1,
                            parent_id=bid,
                        )
            elif verdict == "TESTED_MIXED":
                status = "mixed"
                prune_reason = ""
            else:
                status = "hypothesized"
                prune_reason = ""

            node: Dict[str, Any] = {
                "id": bid,
                "title": str(vf.get("title") or sb["title"]),
                "hypothesis": str(vf.get("hypothesis") or sb.get("hypothesis") or ""),
                "parent_id": parent_id,
                "depth": depth,
                "verdict": verdict,
                "status": status,
                "prune_reason": prune_reason,
                "tested": tested_flag,
                "voi": sb["voi"],
                "voi_rank": sb["voi_rank"],
                "voi_source": sb["voi_source"],
                "epistemic_uncertainty": sb["epistemic_uncertainty"],
                "decision_sensitivity": sb["decision_sensitivity"],
                "prior_prob": float(vf.get("prior_prob", sb["voi_prior"])),
                "posterior_prob": float(vf.get("posterior_prob", 0.0)),
                "cvar_score": float(vf.get("cvar_score", 0.0)),
                "surprise": float(vf.get("surprise", 0.0)),
                "microsec_verdict": str(vf.get("microsec_verdict") or "UNKNOWN"),
                "microsec_findings": list(vf.get("microsec_findings") or []),
                "what_worked": list(vf.get("what_worked") or []),
                "what_failed": list(vf.get("what_failed") or []),
                "neuron_summary": str(vf.get("neuron_summary") or ""),
                "latency_ms": float(vf.get("latency_ms", 0.0)),
                "evidence": list(vf.get("evidence") or []),
                "children": children,
            }
            if "cache_hit" in vf:
                node["cache_hit"] = bool(vf["cache_hit"])
            level_nodes.append(node)

        for pb in pruned_voi:
            level_nodes.append(
                {
                    "id": pb["id"],
                    "title": pb["title"],
                    "hypothesis": str(pb.get("hypothesis") or pb.get("description") or ""),
                    "parent_id": parent_id,
                    "depth": depth,
                    "verdict": "PRUNED_LOW_VOI",
                    "status": "pruned",
                    "prune_reason": "low_voi",
                    "tested": False,
                    "voi": pb["voi"],
                    "voi_rank": pb["voi_rank"],
                    "voi_source": pb["voi_source"],
                    "epistemic_uncertainty": pb["epistemic_uncertainty"],
                    "decision_sensitivity": pb["decision_sensitivity"],
                    "prior_prob": pb["voi_prior"],
                    "posterior_prob": pb["voi_prior"],
                    "cvar_score": 0.0,
                    "surprise": 0.0,
                    "microsec_verdict": "SKIPPED",
                    "microsec_findings": [],
                    "what_worked": [],
                    "what_failed": [],
                    "neuron_summary": "",
                    "latency_ms": 0.0,
                    "evidence": [],
                    "children": [],
                }
            )
        return level_nodes

    tree = _expand_level(branches, depth=1, parent_id=None)

    candidate_paths: List[List[Dict[str, Any]]] = []
    _collect_surviving_paths(tree, [], candidate_paths)

    best_path: List[Dict[str, Any]] = []
    if candidate_paths:
        scored_paths = [
            (
                all(n.get("verdict") == "VERIFIED_PASS" for n in path),
                sum(1 for n in path if n.get("verdict") == "VERIFIED_PASS"),
                len(path),
                sum(float(n.get("posterior_prob", 0.0)) for n in path) / len(path),
                float(path[-1].get("posterior_prob", 0.0)),
                path,
            )
            for path in candidate_paths
        ]
        scored_paths.sort(key=lambda row: row[:5], reverse=True)
        top_candidate = scored_paths[0][5]
        leaf = top_candidate[-1]
        if leaf.get("verdict") == "VERIFIED_PASS" or float(leaf.get("posterior_prob", 0.0)) > 0.25:
            best_path = top_candidate

    recommended_path = [str(n["id"]) for n in best_path]
    recommended_path_details = [
        {
            "id": str(n["id"]),
            "title": str(n["title"]),
            "depth": int(n["depth"]),
            "verdict": str(n["verdict"]),
            "voi": float(n["voi"]),
            "prior_prob": float(n["prior_prob"]),
            "posterior_prob": float(n["posterior_prob"]),
        }
        for n in best_path
    ]
    flattened: List[Dict[str, Any]] = []
    _flatten_mcts_tree(tree, flattened)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    llm_brief = _render_mcts_llm_brief(
        goal=goal,
        wm_plane=str(stats["wm_plane"]),
        total_imagined=int(stats["total_imagined"]),
        voi_selected=int(stats["voi_selected"]),
        empirically_tested=int(stats["empirically_tested"]),
        pruned_low_voi=int(stats["pruned_low_voi"]),
        pruned_failed=int(stats["pruned_failed"]),
        pruned_microsec=int(stats["pruned_microsec"]),
        max_depth_reached=int(stats["max_depth_reached"]),
        recommended_path=recommended_path,
        tree=tree,
        elapsed_ms=elapsed_ms,
    )

    result: Dict[str, Any] = {
        "ok": len(stats["errors"]) == 0,
        "goal": goal,
        "wm_plane": str(stats["wm_plane"]),
        "top_k": eff_top_k,
        "max_depth": eff_max_depth,
        "max_depth_reached": int(stats["max_depth_reached"]),
        "total_imagined": int(stats["total_imagined"]),
        "voi_selected": int(stats["voi_selected"]),
        "empirically_tested": int(stats["empirically_tested"]),
        "pruned_low_voi": int(stats["pruned_low_voi"]),
        "pruned_failed": int(stats["pruned_failed"]),
        "pruned_microsec": int(stats["pruned_microsec"]),
        "imagined_count": int(stats["total_imagined"]),
        "tested_count": int(stats["empirically_tested"]),
        "blocked_count": int(stats["pruned_microsec"]),
        "recommended_id": recommended_path[-1] if recommended_path else None,
        "recommended_path": recommended_path,
        "recommended_path_details": recommended_path_details,
        "total_latency_ms": round(elapsed_ms, 2),
        "tree": tree,
        "futures": flattened,
        "llm_brief": llm_brief,
    }
    if stats["errors"]:
        result["error"] = "; ".join(stats["errors"])
    return result


__all__ = [
    "PILLAR_TAG",
    "EVENT_PROSPECT",
    "EVENT_SELECT",
    "EVENT_BACKPROP",
    "EVENT_PRUNE",
    "EVENT_CHECKPOINT_RESTORE",
    "EVENT_REPL_PROBE",
    "REWARD_FULL_PASS",
    "REWARD_REGRESSION_OR_TIMEOUT",
    "REWARD_ZERO_PROGRESS_FAIL",
    "VerifierSignal",
    "parse_verifier_signal",
    "CandidateApproach",
    "WorldModelPrediction",
    "MCTSTrajectoryNode",
    "AwmDynamicsBridge",
    "ContextRecursionSummary",
    "distill_context_via_awrecurse",
    "AwreplProbeBridge",
    "WorldModelOutcomePredictor",
    "TrajectoryRolloutEnv",
    "FusionMCTSPlanner",
    "Hard51MCTSHook",
    "score_branch_voi",
    "mcts_verify_branches",
]
