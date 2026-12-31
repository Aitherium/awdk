"""``adk solve`` -- run the reasoning loop on a named Environment with a model backend.

    adk solve --env counter                         # toy 1-D counter, MicroScheduler model
    adk solve --env debug                           # built-in failing-test debugging demo
    adk solve --env debug --root ./repo --test-cmd "pytest -q"
    adk solve --env debug --task toposort --rollout mcts --rollout-k 4   # batched P3 MCTS
    adk solve --env arc --game ls20 --env-dir PATH --mode sase --prism on --budget 40
    adk solve --env gridwalk --backend reasoning --json

Exit codes (``SolveResult.exit_code``): 0 won; 1 ran and did not win (budget,
cancel, done); 2 cannot judge -- the model never answered, the environment could
not be built (missing ``reason``/``arc`` extra, missing games directory), or a
held-out seed (10-69) was asked for. A dead backend is never 0.

Design: docs/reasoning-loop-design.md section 4.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import signal
import sys
from typing import Any, Callable, Dict

from adk.commands._model_profile import add_model_args, build_backend, resolve_label

_log = logging.getLogger(__name__)

#: ``--env`` name -> factory(args) -> Environment. Each imports its own deps.
ENVIRONMENTS: Dict[str, Callable[[Any], Any]] = {}


def _counter(args: Any) -> Any:
    from adk.reasoning.solve.envs.toy import Counter1D

    return Counter1D()


def _gridwalk(args: Any) -> Any:
    from adk.reasoning.solve.envs.toy import GridWalk5

    return GridWalk5()


def _arc(args: Any) -> Any:
    from adk.evalharness.arc_agi3.env_arc import ArcAgi3Environment, check_seed

    check_seed(int(args.seed))  # the held-out band is refused before anything loads
    if not args.game:
        raise ValueError("--env arc needs --game (e.g. ls20)")
    return ArcAgi3Environment(args.game, int(args.seed), env_dir=args.env_dir)


def _system(args: Any) -> Any:
    from adk.reasoning.solve.envs.system import SystemEnv

    if not getattr(args, "spec", None):
        raise ValueError("--env system needs --spec <file.yaml|json> describing the system")
    return SystemEnv.from_file(args.spec)


def _debug(args: Any) -> Any:
    import shlex
    from pathlib import Path

    from adk.reasoning.solve.envs.debug import FailingTestEnv

    raw_cmd = getattr(args, "test_cmd", None)
    test_cmd = shlex.split(raw_cmd) if raw_cmd else None
    timeout_s = float(getattr(args, "test_timeout", 60.0) or 60.0)
    if timeout_s <= 0:
        raise ValueError("--test-timeout must be > 0")
    root = getattr(args, "root", None)
    goal = getattr(args, "goal", "") or ""
    task = getattr(args, "task", None)
    if task and not root:
        try:
            from adk.reasoning.solve.envs.debug_suite import make_env
        except ImportError as exc:
            raise ValueError(
                f"--env debug --task {task!r} requires optional debug_suite module: {exc}"
            ) from exc

        kw_t: Dict[str, Any] = {"timeout_s": timeout_s}
        if test_cmd is not None:
            kw_t["test_cmd"] = test_cmd
        if goal:
            kw_t["description"] = goal
        return make_env(task, **kw_t)
    if root:
        root_path = Path(root)
        if not root_path.is_dir():
            raise ValueError("--env debug --root is not an existing directory: %s" % root)
        return FailingTestEnv(
            root=str(root_path),
            test_cmd=test_cmd,
            timeout_s=timeout_s,
            description=goal,
        )
    kw: Dict[str, Any] = {"timeout_s": timeout_s}
    if test_cmd is not None:
        kw["test_cmd"] = test_cmd
    if goal:
        kw["description"] = goal
    return FailingTestEnv.demo(**kw)


ENVIRONMENTS.update(counter=_counter, gridwalk=_gridwalk, arc=_arc, system=_system, debug=_debug)


def register_parser(sub: Any) -> None:
    """Add ``adk solve`` to the top-level subparsers."""
    p = sub.add_parser(
        "solve",
        help="Run the reasoning loop on an environment (toy, debug, system, or ARC-AGI-3)",
    )
    p.add_argument(
        "prompt",
        nargs="?",
        default=None,
        help="Optional goal/prompt text (used by --fusion or mapped to --goal when omitted)",
    )
    p.add_argument(
        "--fusion",
        action="store_true",
        default=False,
        help="Run the multi-agent FusionCenter pipeline (Lyra->Atlas->MCTS->Demiurge->Ignis->Closer)",
    )
    p.add_argument(
        "--preset",
        default="balanced",
        choices=("sovereign", "balanced", "max", "pinned"),
        help="Fusion preset when --fusion is enabled (sovereign|balanced|max|pinned; default: balanced)",
    )
    p.add_argument(
        "--base-url",
        default=None,
        help="OpenAI-compatible base URL for --fusion --preset pinned (defaults to $OPENAI_BASE_URL)",
    )
    p.add_argument(
        "--work-dir",
        default=".",
        help="Target workspace directory for --fusion (default: .)",
    )
    p.add_argument(
        "--resume-flow",
        default=None,
        metavar="RUN_ID",
        help="Optional awflow run_id to resume or inspect",
    )
    p.add_argument(
        "--flow-script",
        default=None,
        metavar="PATH",
        help="Optional Python workflow script path for --resume-flow",
    )
    p.add_argument(
        "--flow-entrypoint",
        default="main",
        help="Callable entrypoint inside --flow-script (default: main)",
    )
    p.add_argument(
        "--journal-dir",
        default=None,
        help="Override awflow journal root directory (default: AWFLOW_JOURNAL_ROOT / /data/workflows)",
    )
    p.add_argument(
        "--env",
        default="counter",
        choices=sorted(ENVIRONMENTS),
        help="Environment adapter (default: counter)",
    )
    p.add_argument("--game", default=None, help="--env arc: game id (e.g. ls20)")
    p.add_argument(
        "--spec",
        default=None,
        help="--env system: a YAML/JSON spec (prompt, parameters, tools, resources, skills, "
        "context, goal) for the system to explore",
    )
    p.add_argument(
        "--root",
        default=None,
        help="--env debug: source tree directory to copy into scratch and debug "
        "(omit to run the built-in failing-test demo)",
    )
    p.add_argument(
        "--test-cmd",
        default=None,
        help="--env debug: test command run after each patch (e.g. 'pytest -q'; "
        "default: python -m unittest -q)",
    )
    p.add_argument(
        "--test-timeout",
        type=float,
        default=60.0,
        help="--env debug: per-run test timeout in seconds (default: 60)",
    )
    p.add_argument("--seed", type=int, default=0, help="--env arc: seed (10-69 is held out)")
    p.add_argument(
        "--env-dir", default=None, help="--env arc: games directory (default $ADK_ARC_ENV_DIR)"
    )
    add_model_args(p)
    p.add_argument(
        "--mode",
        default="sase",
        choices=["plain", "sase"],
        help="sase (4-phase, predictions) or plain (one code block per reply)",
    )
    p.add_argument(
        "--prism", default="on", choices=["on", "off"], help="PRISM strategy rotation (default: on)"
    )
    p.add_argument(
        "--door",
        default="off",
        choices=["on", "off"],
        help="PRISM asks the decision door (adk.choose) which strategy to run next and "
        "reports each window's outcome; falls back to the scorer when the door is down "
        "(default: off)",
    )
    p.add_argument(
        "--budget", type=int, default=40, metavar="N", help="Max model calls (default: 40)"
    )
    p.add_argument("--max-actions", type=int, default=None, help="Max environment actions")
    p.add_argument("--wall-s", type=float, default=None, help="Max wall-clock seconds")
    p.add_argument("--goal", default="", help="Goal text appended to the environment primer")
    p.add_argument(
        "--effort",
        default=None,
        metavar="L",
        help="Effort 1-10 (or low|medium|high|max|xhigh for --fusion --preset pinned; default: ADK_AUTO_EFFORT=1)",
    )
    p.add_argument("--run-dir", default=None, help="Write the JSONL turn log here")
    p.add_argument("--json", action="store_true", help="Print the SolveResult as JSON")
    p.add_argument(
        "--task",
        default=None,
        help="--env debug: a built-in multi-bug suite task (adk.reasoning.solve.envs."
        "debug_suite: rle, roman, lru, intervals, bank, duration, toposort, csvstats, "
        "matrix, wordfreq)",
    )
    p.add_argument(
        "--rollout",
        default=None,
        choices=["auto", "mcts", "off"],
        help="--env debug: batched P3 MCTS rollout (k parallel patch branches per expansion, "
        "UCB1 over test-verified branches). auto = only at effort L7-L10 (default; "
        "$ADK_SOLVE_ROLLOUT overrides), mcts = always, off = the sase loop",
    )
    p.add_argument(
        "--rollout-k", type=int, default=4, metavar="K", help="Branches per expansion (default 4)"
    )
    p.add_argument(
        "--rollout-expansions",
        type=int,
        default=4,
        metavar="N",
        help="Max expansions (model batches) per rollout; capped by --budget // K (default 4)",
    )
    p.add_argument(
        "--value-head",
        default="auto",
        choices=["off", "auto", "on"],
        help="--rollout: learned value/prior head from awpredict (adapters.code_value_head."
        "rollout_hooks); auto = use it when installed, on = required (default: auto)",
    )
    p.add_argument(
        "--crystal",
        default=None,
        metavar="PATH",
        help="Append verified winning rollout trajectories here as P6 crystallization JSONL "
        "(default $AITHER_SOLVE_CRYSTAL)",
    )
    p.add_argument(
        "--live-url",
        default=None,
        metavar="URL",
        help="--env arc: stream the run to the ARC Theater (default $ADK_ARC_LIVE_URL; "
        "'off' disables); token from $ADK_ARC_LIVE_TOKEN or $ARC_THEATER_INGEST_TOKEN",
    )


def _config(args: Any) -> Any:
    from adk.reasoning.solve import Budget, LoopConfig

    if args.budget is not None and args.budget < 1:
        raise ValueError("--budget must be >= 1")
    budget = Budget(
        max_llm_calls=int(args.budget), max_actions=args.max_actions, max_wall_s=args.wall_s
    )
    return LoopConfig(
        budget=budget,
        sase=args.mode == "sase",
        prism=args.prism == "on",
        max_tokens=2048 if getattr(args, "env", None) == "debug" else 1100,
        run_dir=args.run_dir,
        door=getattr(args, "door", "off") == "on",
    )


def _solve_intent_text(args: Any, env: Any) -> str:
    primer = getattr(env, "primer", None)
    primer_txt = str(primer() or "") if callable(primer) else ""
    goal_txt = str(getattr(args, "goal", "") or "")
    extra = ""
    if getattr(args, "env", None) == "debug":
        files_fn = getattr(env, "list_files", None)
        files = list(files_fn()) if callable(files_fn) else []
        last_out = str(getattr(env, "last_output", "") or "")[:600]
        if files or last_out:
            extra = "\nFiles: %s\nFailing test output:\n%s" % (", ".join(files[:12]), last_out)
    return "\n".join(p for p in (primer_txt, goal_txt, extra) if p).strip()


def _classify_solve_intent(args: Any, env: Any, model: Any) -> Dict[str, Any]:
    """Run Six Pillars P1 intent + L1-L10 effort via ``AitherAgent.classify_intent()``.

    Defaults ``ADK_AUTO_EFFORT=1`` so ``adk solve`` NEVER sends ``effort=null`` to
    MicroScheduler. Explicit ``--effort L`` skips the fast LLM routing hop; on a live
    ``MicroSchedulerBackend`` with ``ADK_AUTO_EFFORT=1``, runs a single fast effort-2
    ``enable_thinking=False`` intent call through ``AitherAgent.classify_intent`` and
    floors debug/code tasks with ``_auto_effort_for_message`` so failing-test repos
    always receive realistic L5-L8 effort.
    """
    import os

    os.environ.setdefault("ADK_AUTO_EFFORT", "1")
    auto_on = os.environ.get("ADK_AUTO_EFFORT", "1").strip().lower() not in (
        "0", "false", "off", "no",
    )
    explicit_effort = getattr(args, "effort", None)
    text = _solve_intent_text(args, env)
    if explicit_effort is not None:
        explicit_effort = max(1, min(10, int(explicit_effort)))

    if not auto_on and explicit_effort is None:
        return {"intent": "command", "effort": 5, "reasoning_depth": "gate", "source": "default"}

    from adk.agent import AitherAgent, _auto_effort_for_message
    from adk.core.backends.microscheduler import MicroSchedulerBackend

    floor_effort = _auto_effort_for_message(text, has_tools=True)

    # Build a lightweight AitherAgent without side effects so we route through the
    # canonical AitherAgent.classify_intent() path.
    class _SolveLLMShim:
        async def chat(self, messages: Any, effort: int = 2, **_kw: Any) -> Any:
            msg_dicts = [
                {"role": getattr(m, "role", "user"), "content": getattr(m, "content", "")}
                for m in messages
            ]
            reply = await asyncio.to_thread(
                model.chat,
                msg_dicts,
                200,
                0.0,
                {
                    "metadata": {
                        "effort": max(1, min(3, int(effort or 2))),
                        "enable_thinking": False,
                        "json_mode": True,
                        "source": "adk.solve.p1_intent",
                    },
                    "chat_template_kwargs": {"enable_thinking": False},
                },
            )
            return type("_R", (), {"content": getattr(reply, "content", "") or ""})()

    class _EmptyTools:
        def list_tools(self) -> list:
            return []

        def get(self, _name: str) -> Any:
            return None

    agent = AitherAgent.__new__(AitherAgent)
    agent._tools = _EmptyTools()
    agent.llm = _SolveLLMShim()

    # Only spend an extra routing call on a real MicroSchedulerBackend; for unit-test
    # fake backends or explicit --effort, resolve via AitherAgent.classify_intent(effort=...).
    use_effort_arg = (
        explicit_effort
        if explicit_effort is not None
        else (None if isinstance(model, MicroSchedulerBackend) else floor_effort)
    )
    try:
        decision = asyncio.run(agent.classify_intent(text, effort=use_effort_arg))
    except Exception:  # noqa: BLE001 - never fail a solve run on classifier error
        from adk.intent import depth_for_effort, keyword_intent

        decision = keyword_intent(text)
        decision.effort = explicit_effort if explicit_effort is not None else floor_effort
        decision.reasoning_depth = depth_for_effort(decision.effort)
        decision.source = "fallback"

    eff = max(1, min(10, int(getattr(decision, "effort", floor_effort) or floor_effort)))
    if explicit_effort is None and getattr(args, "env", None) == "debug":
        eff = max(eff, floor_effort)
    return {
        "intent": str(getattr(decision, "intent", "command") or "command"),
        "effort": eff,
        "reasoning_depth": str(getattr(decision, "reasoning_depth", "gate") or "gate"),
        "source": str(getattr(decision, "source", "llm") or "llm"),
    }


_DEBUG_MAX_TOKENS_BY_EFFORT: Dict[int, int] = {
    1: 2048,
    2: 2048,
    3: 2048,
    4: 3072,
    5: 4096,
    6: 6144,
    7: 10240,
    8: 18432,
    9: 24576,
    10: 24576,
}


def _debug_max_tokens_for_effort(effort: int) -> int:
    """Size ``--env debug`` max_tokens above the effort thinking floor so L5-L8 get bounded thinking + answer headroom."""
    return _DEBUG_MAX_TOKENS_BY_EFFORT[max(1, min(10, int(effort or 5)))]


def _apply_solve_intent_metadata(model: Any, p1: Dict[str, Any]) -> None:
    """Stamp P1 intent & L1-L10 effort into ``model.metadata`` so every turn sends effort != null."""
    meta = getattr(model, "metadata", None)
    if isinstance(meta, dict):
        meta["effort"] = int(p1["effort"])
        meta["intent"] = str(p1["intent"])
        meta["reasoning_depth"] = str(p1["reasoning_depth"])
        meta["p1_intent_source"] = str(p1["source"])


async def _play(env: Any, model: Any, cfg: Any, goal: str, tee: Any = None) -> Any:
    from adk.reasoning.solve import SolveRun

    run = SolveRun(env, model, goal=goal, config=cfg)
    if tee is not None:
        from adk.evalharness.arc_agi3.live import tee_session

        tee_session(run.session, tee)
    loop = asyncio.get_running_loop()
    prev = None
    try:  # Ctrl-C cancels the run; the result still prints
        prev = signal.signal(
            signal.SIGINT, lambda *_: loop.call_soon_threadsafe(run.cancel, "sigint")
        )
    except (ValueError, OSError):  # not the main thread
        prev = None
    try:
        run.start()
        return await run.join()
    finally:
        if prev is not None:
            signal.signal(signal.SIGINT, prev)


_EFFORT_NAME_TO_INT = {"low": 3, "medium": 5, "default": 5, "high": 8, "xhigh": 10, "max": 10}


def _rollout_effort(args: Any, env: Any) -> int:
    """Explicit ``--effort``, else ADK_AUTO_EFFORT scaling of the task text (0 = disabled)."""
    raw_effort = getattr(args, "effort", None)
    if raw_effort is not None:
        if isinstance(raw_effort, str) and raw_effort.strip().lower() in _EFFORT_NAME_TO_INT:
            return _EFFORT_NAME_TO_INT[raw_effort.strip().lower()]
        return max(1, min(10, int(raw_effort)))
    import os

    if os.environ.get("ADK_AUTO_EFFORT", "1").strip().lower() in ("0", "false", "off", "no"):
        return 0
    primer = getattr(env, "primer", None)
    text = "%s\n%s" % (primer() if callable(primer) else "", getattr(args, "goal", "") or "")
    try:  # the agent's zero-RTT intent->effort scaling, when this build has it
        from adk.agent import _auto_effort_for_message

        return int(_auto_effort_for_message(text, has_tools=True))
    except Exception:  # noqa: BLE001 - fall back to the same rule on the classifiers it wraps
        pass
    try:
        import re

        from adk.intent import coarse_code_intent, keyword_intent

        deep = re.search(
            r"(?i)\b(?:refactor|architect|greenfield|multi[- ]?file|debug(?:ging)?|diagnose|"
            r"root[- ]?cause|migrate|rewrite|failing test)\b",
            text,
        )
        kw = keyword_intent(text)
        if coarse_code_intent(text) == "CODE":
            return 7 if (deep or len(text) >= 400) else 6
        if kw.effort >= 5 and deep:  # a tool-using debug step (has_tools=True)
            return 7
        return max(1, min(10, int(kw.effort)))
    except Exception:  # noqa: BLE001 - no classifier: no automatic effort
        return 0


def _rollout_width(args: Any, env: Any) -> int:
    """k for this run's batched MCTS rollout; 0 runs the ordinary sase loop."""
    import os

    if getattr(args, "env", None) != "debug":
        return 0
    try:
        from adk.reasoning.solve._rollout import ROLLOUT_ENV, resolve_rollout_k
    except ImportError as exc:
        if getattr(args, "rollout", None) == "on":
            raise RuntimeError(
                f"--rollout on: optional rollout module unavailable: {exc}"
            ) from exc
        return 0

    mode = getattr(args, "rollout", None) or os.environ.get(ROLLOUT_ENV, "").strip() or "auto"
    k = int(getattr(args, "rollout_k", 4) or 4)
    if mode == "auto":
        return resolve_rollout_k(mode, intent="debug", effort=_rollout_effort(args, env), k=k)
    return resolve_rollout_k(mode, intent="debug", effort=10, k=k)


def _value_head(mode: str) -> Any:
    """``(value_fn, prior_fn, prune_below)`` from awpredict's code value head.

    ``off`` -> no head; ``auto`` -> the head when awpredict ships it, else none (silent);
    ``on`` -> required: a missing head raises (the run is "cannot judge", exit 2).
    """
    if mode == "off":
        return None, None, 0.0
    try:
        from awpredict.adapters.code_value_head import rollout_hooks  # type: ignore

        vf, pf, cut = rollout_hooks(mode)
        return vf, pf, float(cut or 0.0)
    except Exception as exc:  # noqa: BLE001 - ImportError, missing weights
        if mode == "on":
            raise RuntimeError("--value-head on: awpredict value head unavailable: %s" % exc)
        _log.debug("value head unavailable (%s); rollout runs on test signal only", exc)
        return None, None, 0.0


async def _rollout(env: Any, model: Any, cfg: Any, args: Any, k: int) -> Any:
    """Run the batched rollout and report it in the ordinary :class:`SolveResult` shape."""
    from adk.reasoning.solve import SolveResult
    try:
        from adk.reasoning.solve._rollout import RolloutConfig, rollout_solve
    except ImportError as exc:
        raise RuntimeError(f"optional rollout module unavailable: {exc}") from exc

    budget_exp = max(1, int(cfg.budget.max_llm_calls) // max(1, k))
    rcfg = RolloutConfig(
        k=k,
        max_expansions=max(1, min(int(getattr(args, "rollout_expansions", 4) or 4), budget_exp)),
        llm_timeout_s=float(cfg.budget.llm_timeout_s),
    )
    if getattr(args, "crystal", None):
        rcfg.crystal = args.crystal
    try:
        vf, pf, cut = _value_head(getattr(args, "value_head", "auto") or "auto")
    except RuntimeError as exc:  # --value-head on without a head: cannot judge (exit 2)
        return SolveResult("error", False, 0, [], 0, 0, 0, {}, 0.0, error=str(exc))
    rcfg.value_fn, rcfg.prior_fn, rcfg.prune_below = vf, pf, cut
    run = rollout_solve(env, model, rcfg, goal=getattr(args, "goal", "") or "")
    wall = cfg.budget.max_wall_s
    try:
        r = await (asyncio.wait_for(run, timeout=wall) if wall else run)
    except asyncio.TimeoutError:
        return SolveResult("budget:wall", False, 0, [], 0, 0, 0, {}, float(wall or 0.0),
                           strategy_trace=["mcts_rollout(k=%d)" % k])
    v = r.verdicts
    if r.won:
        reason = "won"
    elif v and set(v) == {"llm_error"}:
        reason = "llm_error"
    elif r.expansions >= rcfg.max_expansions:
        reason = "budget:llm_calls"
    else:
        reason = "done"
    return SolveResult(
        finish_reason=reason,
        won=r.won,
        levels=1 if r.won else 0,
        level_actions=[r.test_runs] if r.won else [],
        actions=r.test_runs,
        turns=r.expansions,
        llm_calls=r.llm_calls if v.get("llm_error", 0) < r.llm_calls else 0,
        tokens=dict(r.tokens),
        wall_s=round(r.wall_s, 3),
        strategy_trace=["mcts_rollout(k=%d)" % k],
        stats={"rollout": r.summary(), "winner_path": r.winner_path},
    )


def _baseline(args: Any) -> list:
    from adk.evalharness.arc_agi3 import rhae
    from adk.evalharness.arc_agi3.env_arc import resolve_env_dir

    return list(rhae.load_baselines(resolve_env_dir(args.env_dir)).get(args.game, []))


def _emit(obj: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, default=str))


def _effective_preset(args: Any) -> str:
    raw_model = str(getattr(args, "model", "") or "").strip().lower()
    preset = str(getattr(args, "preset", "") or "balanced").strip().lower()
    if raw_model.startswith("aither-fusion-") and preset == "balanced":
        suffix = raw_model[len("aither-fusion-"):]
        if suffix in ("sovereign", "balanced", "max", "pinned"):
            return suffix
        if suffix == "standard":
            return "balanced"
    return preset


def _run_fusion_solve(args: Any, goal: str, *, as_json: bool, say: Any) -> int:
    from adk.fusion import FusionCenter, FusionTeamConfig, HostWorkspaceTarget

    preset = _effective_preset(args)
    overrides: Dict[str, Any] = {}
    if getattr(args, "wall_s", None):
        overrides["budget_seconds"] = float(args.wall_s)
    if preset == "pinned":
        if getattr(args, "model", None):
            overrides["model"] = str(args.model).strip()
        if getattr(args, "base_url", None):
            overrides["base_url"] = str(args.base_url).strip()
        if getattr(args, "effort", None) is not None:
            overrides["reasoning_effort"] = str(args.effort).strip().lower()
    cfg = FusionTeamConfig.from_preset(preset, **overrides)
    work_dir = str(getattr(args, "work_dir", ".") or ".")
    target = HostWorkspaceTarget(work_dir)
    say(
        "solve --fusion: preset=%s work_dir=%s local_only=%s budget_s=%s"
        % (cfg.preset, target.work_dir, not cfg.effective_allow_cloud_egress(), cfg.budget_seconds)
    )
    center = FusionCenter(cfg)
    res = asyncio.run(center.run(goal, target))
    exit_code = 0 if res.ignis_passed else 1
    out = dataclasses.asdict(res)
    out.update(exit_code=exit_code, won=bool(res.ignis_passed), preset=cfg.preset, work_dir=target.work_dir)
    if as_json:
        _emit(out, True)
    else:
        print(
            "fusion preset=%s ignis_passed=%s rounds=%d tool_calls=%d writes=%d "
            "cost_usd=%.4f wall_s=%.1f"
            % (
                cfg.preset,
                res.ignis_passed,
                res.rounds,
                res.tool_calls,
                res.writes,
                res.cost_usd,
                res.wall_seconds,
            )
        )
        if res.final_reply:
            print(res.final_reply[:1000])
    return exit_code


def _handle_resume_flow(args: Any, *, as_json: bool, say: Any) -> tuple[bool, int, str]:
    """Handle ``--resume-flow``. Returns ``(handled_completely, exit_code, context_note)``."""
    run_id = str(getattr(args, "resume_flow", "") or "").strip()
    if not run_id:
        return False, 0, ""

    try:
        from awflow.__main__ import inspect_run, resume_script  # type: ignore
    except ImportError as exc:
        msg = (
            f"awflow checkpoint resume unavailable ({exc}); "
            "install or upgrade aitherium-awflow (`pip install -U 'awdk[flow]'`)"
        )
        say(f"cannot judge (resume_flow): {msg}")
        _emit({"exit_code": 2, "stage": "resume_flow", "error": msg}, as_json)
        return True, 2, ""

    journal_dir = getattr(args, "journal_dir", None)
    script = getattr(args, "flow_script", None)
    if script:
        res = resume_script(
            run_id,
            script,
            entrypoint=getattr(args, "flow_entrypoint", "main") or "main",
            journal_dir=journal_dir,
        )
        info = inspect_run(run_id, journal_dir)
        out = {"ok": True, "exit_code": 0, "run_id": run_id, "result": res, "journal": info}
        if as_json:
            _emit(out, True)
        else:
            say(f"resumed awflow run_id={run_id} calls={info['call_count']} status={info['status']}")
        return True, 0, ""

    info = inspect_run(run_id, journal_dir)
    if not info.get("exists"):
        say(f"cannot judge (resume_flow): journal for run_id={run_id!r} not found at {info.get('journal_path')}")
        _emit({"exit_code": 2, "stage": "resume_flow", "error": f"missing journal for {run_id}", "journal": info}, as_json)
        return True, 2, ""

    if not getattr(args, "fusion", False) and not (getattr(args, "goal", "") or "").strip():
        out = {"ok": True, "exit_code": 0, "run_id": run_id, "journal": info}
        if as_json:
            _emit(out, True)
        else:
            say(
                f"awflow run_id={run_id} status={info['status']} calls={info['call_count']} "
                f"phase={info['last_phase'] or '-'} resumable={info['resumable']}"
            )
        return True, 0, ""

    note = (
        f"\n\n[Resumed awflow run {run_id}: status={info['status']}, "
        f"calls={info['call_count']}, last_phase={info['last_phase'] or '-'}]"
    )
    return False, 0, note


def cmd_solve(args: Any) -> int:
    as_json = bool(getattr(args, "json", False))
    say = (lambda *a: print(*a, file=sys.stderr)) if as_json else print

    if not (getattr(args, "goal", "") or "").strip() and getattr(args, "prompt", None):
        args.goal = str(args.prompt)

    def cannot(stage: str, exc: BaseException) -> int:
        say("cannot judge (%s): %s" % (stage, exc))
        _emit({"exit_code": 2, "stage": stage, "error": str(exc)}, as_json)
        return 2

    if getattr(args, "resume_flow", None):
        try:
            handled, rc, flow_note = _handle_resume_flow(args, as_json=as_json, say=say)
            if handled:
                return rc
            if flow_note:
                args.goal = ((getattr(args, "goal", "") or "") + flow_note).strip()
        except Exception as exc:  # noqa: BLE001
            return cannot("resume_flow", exc)

    raw_model = str(getattr(args, "model", "") or "").strip().lower()
    use_fusion = bool(getattr(args, "fusion", False)) or raw_model.startswith("aither-fusion")
    if use_fusion:
        goal = (getattr(args, "goal", "") or "").strip()
        if not goal:
            return cannot("fusion", ValueError("--fusion requires a prompt or --goal"))
        try:
            return _run_fusion_solve(args, goal, as_json=as_json, say=say)
        except Exception as exc:  # noqa: BLE001
            return cannot("fusion", exc)

    try:
        cfg = _config(args)
        env = ENVIRONMENTS[args.env](args)
    except ImportError as exc:
        return cannot(
            "env",
            ImportError("%s -- install the extra: pip install 'awdk[reason,arc]'" % exc),
        )
    except Exception as exc:  # noqa: BLE001 - ArcUnavailableError, held-out seed, bad args
        return cannot("env", exc)
    def _close_env(target: Any) -> None:
        close_fn = getattr(target, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:  # noqa: BLE001 - cleanup must not mask run outcome
                _log.debug("env.close() failed", exc_info=True)

    try:
        model = build_backend(args)
        label = resolve_label(model)
    except Exception as exc:  # noqa: BLE001 - a dead backend is exit 2
        _close_env(env)
        return cannot("backend", exc)
    p1 = _classify_solve_intent(args, env, model)
    _apply_solve_intent_metadata(model, p1)
    if getattr(args, "env", None) == "debug":
        cfg = dataclasses.replace(cfg, max_tokens=_debug_max_tokens_for_effort(p1["effort"]))
    b = cfg.budget
    say(
        "solve: env=%s mode=%s prism=%s door=%s model=%s p1_intent=%s effort=L%d depth=%s "
        "intent_src=%s budget(calls=%s actions=%s wall_s=%s)"
        % (args.env, args.mode, args.prism, getattr(args, "door", "off"), label,
           p1["intent"], p1["effort"], p1["reasoning_depth"], p1["source"],
           b.max_llm_calls, b.max_actions, b.max_wall_s)
    )
    live = tee = None
    if args.env == "arc":
        from adk.evalharness.arc_agi3 import live as live_mod

        live = live_mod.from_args(
            getattr(args, "live_url", None),
            model=label,
            mode=args.mode,
            policy="solve",
            games=[args.game],
            say=say,
        )
        if live is not None:
            env = live_mod.LiveEnv(env, live, args.game, int(args.seed))
            tee = live_mod.LoopTee(live, args.game)
    try:
        k = _rollout_width(args, env)
        if k:
            say("solve: batched MCTS rollout k=%d (effort-gated L7-L10 debug step)" % k)
            res = asyncio.run(_rollout(env, model, cfg, args, k))
        else:
            res = asyncio.run(_play(env, model, cfg, args.goal, tee))
    finally:
        if live is not None:
            try:
                live.post(
                    live_mod.score_event(
                        args.game,
                        int(args.seed),
                        env.level_actions,
                        _baseline(args),
                        int(env.actions),
                    )
                )
            except Exception:  # noqa: BLE001 - the sink never breaks a run
                _log.debug("the live sink failed; the run continues without it", exc_info=True)
            live_mod.finish(live, say=say)
        _close_env(env)
    out = dataclasses.asdict(res)
    out.update(
        exit_code=res.exit_code,
        model=label,
        effort=p1["effort"],
        intent=p1["intent"],
        reasoning_depth=p1["reasoning_depth"],
        intent_source=p1["source"],
    )
    if as_json:
        _emit(out, True)
    else:
        print(
            "finish=%s won=%s levels=%d level_actions=%s actions=%d turns=%d llm_calls=%d "
            "wall_s=%.1f"
            % (
                res.finish_reason,
                res.won,
                res.levels,
                res.level_actions,
                res.actions,
                res.turns,
                res.llm_calls,
                res.wall_s,
            )
        )
        active = [h.name for h in res.hypotheses if h.status == "active"]
        if active:
            print("active hypotheses: %s" % ", ".join(active))
        if res.error:
            print("error: %s" % res.error)
        if res.log_path:
            print("log: %s" % res.log_path)
    return res.exit_code
