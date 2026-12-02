"""``adk bench calibrate`` -- build, inspect, and plan with empirical capability profiles.

Ingests existing ``aitherbench``, coding, spicy-chat, or ``/v1/compute/status``
JSON artifacts (or invokes ``bench_against_endpoint.py`` against a live endpoint)
into ``~/.aither/capability_profiles.json`` and previews P3 MCTS routing plans.

Examples:
    adk bench calibrate --ingest bench_ab_bonsai.json bench_ab_deepseek.json
    adk bench calibrate --show --intent coding_multi --effort 7
    adk bench calibrate --url http://127.0.0.1:8098 --model aither-zeal-27b-5090 \\
        --label bonsai-2.5-27b --priority interactive
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

from adk.reasoning.capability_profiles import (
    CapabilityProfileStore,
    MCTSRoutePlanner,
    RouteState,
    RouteWorldModel,
)


def _find_bench_script() -> Optional[Path]:
    candidates = []
    env_root = os.environ.get("AITHEROS_ROOT", "").strip()
    if env_root:
        candidates.append(Path(env_root))
    here = Path(__file__).resolve()
    if len(here.parents) > 3:
        candidates.append(here.parents[3])
    candidates.append(Path.cwd())
    for root in candidates:
        cand = root / "AitherOS" / "dev" / "tools" / "pool" / "bench_against_endpoint.py"
        if cand.is_file():
            return cand
    return None


def register_parser(sub: Any) -> None:
    """Register ``adk bench calibrate`` under top-level CLI subparsers."""
    bench_p = sub.add_parser(
        "bench",
        help="Empirical model benchmarking and capability-profile calibration",
    )
    bench_sub = bench_p.add_subparsers(dest="bench_command")

    cal = bench_sub.add_parser(
        "calibrate",
        help="Ingest benchmark JSONs or run aitherbench to build capability_profiles.json",
    )
    cal.add_argument(
        "--ingest",
        nargs="+",
        default=None,
        metavar="JSON",
        help="One or more benchmark JSON files (aitherbench, coding, spicy, compute status)",
    )
    cal.add_argument(
        "--url",
        default="",
        help="Run aitherbench against this OpenAI-compatible endpoint and update profiles",
    )
    cal.add_argument("--model", default="", help="Model id to send when running against --url")
    cal.add_argument("--label", default="", help="Profile model_id label (default: --model or 'model')")
    cal.add_argument("--dimensions", default="", help="Comma-separated aitherbench dimension subset")
    cal.add_argument("--max-tokens", type=int, default=1024, help="Max tokens per aitherbench item")
    cal.add_argument("--priority", default="interactive", help="Lane priority header (default: interactive)")
    cal.add_argument(
        "--profiles",
        default="",
        help="Path to capability_profiles.json (default: ~/.aither/capability_profiles.json)",
    )
    cal.add_argument("--model-id", default="", help="Override model_id when ingesting a single file")
    cal.add_argument("--show", action="store_true", help="Print calibrated profiles")
    cal.add_argument("--intent", default="", help="Preview MCTS route plan for this intent")
    cal.add_argument("--effort", type=int, default=5, help="Effort tier (1-10) for --intent preview")
    cal.add_argument("--ctx-tokens", type=int, default=2048, help="Context tokens for --intent preview")
    cal.add_argument("--tool-count", type=int, default=0, help="Tool count for --intent preview")
    cal.add_argument("--explore", action="store_true", help="Enable UCB1 exploration for --intent preview")
    cal.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")


def cmd_bench(args: Any) -> int:
    sub_cmd = getattr(args, "bench_command", None)
    if sub_cmd == "calibrate":
        return cmd_bench_calibrate(args)
    print("Usage: adk bench calibrate [--ingest FILE ...] [--url URL ...] [--show]", file=sys.stderr)
    return 1


def cmd_bench_calibrate(args: Any) -> int:
    as_json = bool(getattr(args, "json", False))
    profiles_arg = (getattr(args, "profiles", "") or "").strip()
    store = CapabilityProfileStore(profiles_arg or None)

    ingested_files = getattr(args, "ingest", None) or []
    url = (getattr(args, "url", "") or "").strip()

    # 1. Optional live aitherbench invocation against --url
    if url:
        script = _find_bench_script()
        if script is None:
            print(
                "Error: bench_against_endpoint.py not found. "
                "Set AITHEROS_ROOT or use --ingest with existing benchmark JSONs.",
                file=sys.stderr,
            )
            return 2
        label = (getattr(args, "label", "") or getattr(args, "model", "") or "model").strip()
        cmd = [
            sys.executable,
            str(script),
            "--url",
            url,
            "--label",
            label,
            "--max-tokens",
            str(int(getattr(args, "max_tokens", 1024) or 1024)),
            "--update-profiles",
            str(store.path),
        ]
        model = (getattr(args, "model", "") or "").strip()
        if model:
            cmd += ["--model", model]
        dims = (getattr(args, "dimensions", "") or "").strip()
        if dims:
            cmd += ["--dimensions", dims]
        prio = (getattr(args, "priority", "") or "").strip()
        if prio:
            cmd += ["--priority", prio]
        proc = subprocess.run(cmd, check=False)
        if proc.returncode != 0:
            return proc.returncode
        store.load()

    # 2. Ingest local benchmark JSON files
    if ingested_files:
        override_id = (getattr(args, "model_id", "") or "").strip()
        for fpath in ingested_files:
            try:
                store.ingest_file(fpath, model_id=override_id if len(ingested_files) == 1 else "")
            except Exception as exc:  # noqa: BLE001
                print(f"Error ingesting {fpath}: {exc}", file=sys.stderr)
                return 2
        if not store.save():
            print(f"Error saving capability profiles to {store.path}", file=sys.stderr)
            return 1

    intent = (getattr(args, "intent", "") or "").strip()
    plan_dict = None
    if intent:
        wm = RouteWorldModel(store)
        planner = MCTSRoutePlanner(store, world_model=wm)
        plan = planner.plan(
            RouteState(
                intent=intent,
                effort=int(getattr(args, "effort", 5) or 5),
                ctx_tokens=int(getattr(args, "ctx_tokens", 2048) or 2048),
                tool_count=int(getattr(args, "tool_count", 0) or 0),
            ),
            explore=bool(getattr(args, "explore", False)),
        )
        plan_dict = plan.to_dict()

    profiles = store.list_profiles()
    if as_json:
        out: dict[str, Any] = {
            "profiles_path": str(store.path),
            "models": {p.model_id: p.to_dict() for p in profiles},
        }
        if plan_dict is not None:
            out["plan"] = plan_dict
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0

    print(f"Capability profiles: {store.path} ({len(profiles)} model(s))")
    for p in profiles:
        ab = f"{p.aitherbench_overall:.4f}" if p.aitherbench_overall is not None else "-"
        tps = f"{p.decode_tps:.1f} tok/s" if p.decode_tps > 0 else "-"
        top_intents = sorted(p.intent_scores.items(), key=lambda kv: -kv[1])[:4]
        top_str = ", ".join(f"{k}={v:.2f}" for k, v in top_intents) or "uncalibrated"
        print(f"  - {p.model_id:26s} ab={ab:6s} speed={tps:12s} ctx={p.max_context_tokens:6d}  [{top_str}]")

    if plan_dict is not None:
        steps_str = " -> ".join(
            f"{s['model']}({s['mode']}@L{s['effort_step']})" for s in plan_dict["steps"]
        )
        print()
        print(f"MCTS Plan (intent={intent}): {steps_str}")
        print(
            f"  p_pass={plan_dict['expected_p_pass']:.3f}  "
            f"est_wall={plan_dict['expected_wall_s']:.1f}s  "
            f"utility={plan_dict['utility']:.4f}"
        )
        print(f"  reason: {plan_dict['reason']}")

    return 0


__all__ = ["register_parser", "cmd_bench", "cmd_bench_calibrate"]
