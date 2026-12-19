"""Plutus / ShadowBroker counterfactual trade thesis verification gate.

Constructs 3 concrete empirical counterfactual futures (``base_case``,
``shadowbroker_shock``, and ``slippage_stress``), runs them through
``adk.cognitive_stack.verify_imagined_futures``, and hard-blocks execution if
the geopolitical/OSINT shock breaches ``-max_loss_pct``, MicroSec blocks any
scenario, or the aggregate posterior falls below ``min_posterior``.
"""

from __future__ import annotations

import json
from typing import Any

from adk.cognitive_stack import verify_imagined_futures
from adk.future_attestation import format_git_trailers, format_pr_attestation

_LONG_SIDES = frozenset({"long", "buy"})
_SHORT_SIDES = frozenset({"short", "sell"})


def _normalize_side(side: str) -> str:
    low = (side or "").strip().lower()
    if low in _LONG_SIDES:
        return "long"
    if low in _SHORT_SIDES:
        return "short"
    return low or "unknown"


def _build_base_case_probe(
    *,
    ticker: str,
    side: str,
    entry_price: float,
    slippage_bps: float,
    max_loss_pct: float,
) -> str:
    params = json.dumps(
        {
            "ticker": ticker,
            "side": side,
            "entry_price": float(entry_price),
            "slippage_bps": float(slippage_bps),
            "max_loss_pct": float(max_loss_pct),
        }
    )
    return "\n".join(
        [
            "import json",
            f"p = json.loads({params!r})",
            "entry = float(p['entry_price'])",
            "max_loss = float(p['max_loss_pct'])",
            "slip_bps = float(p['slippage_bps'])",
            "side = str(p['side'])",
            "assert side in ('long', 'short'), f'invalid side: {side}'",
            "assert entry > 0.0, f'invalid entry_price: {entry}'",
            "assert max_loss > 0.0, f'invalid max_loss_pct: {max_loss}'",
            "assert slip_bps >= 0.0, f'invalid slippage_bps: {slip_bps}'",
            "rt_cost_pct = (2.0 * slip_bps) / 100.0",
            "reward_pct = 2.0 * max_loss",
            "win_prob = 0.55",
            "net_win = reward_pct - rt_cost_pct",
            "net_loss = max_loss + rt_cost_pct",
            "rr_ratio = net_win / net_loss if net_loss > 0 else 0.0",
            "ev_pct = (win_prob * net_win) - ((1.0 - win_prob) * net_loss)",
            "assert net_win > 0.0, f'costs exceed reward: {rt_cost_pct:.3f}%'",
            "assert rr_ratio >= 1.25, f'weak risk-reward ratio: {rr_ratio:.3f}'",
            "assert ev_pct > 0.0, f'non-positive expectancy: {ev_pct:.4f}%'",
            "print(f\"base_case OK {p['ticker']} {side} rr={rr_ratio:.2f} ev={ev_pct:+.3f}%\")",
        ]
    )


def _build_shock_probe(
    *,
    ticker: str,
    side: str,
    entry_price: float,
    shock_pct: float,
    max_loss_pct: float,
) -> str:
    params = json.dumps(
        {
            "ticker": ticker,
            "side": side,
            "entry_price": float(entry_price),
            "shock_pct": float(shock_pct),
            "max_loss_pct": float(max_loss_pct),
        }
    )
    return "\n".join(
        [
            "import json",
            f"p = json.loads({params!r})",
            "entry = float(p['entry_price'])",
            "shock = float(p['shock_pct'])",
            "max_loss = float(p['max_loss_pct'])",
            "side = str(p['side'])",
            "assert entry > 0.0 and max_loss > 0.0",
            "shocked_price = entry * (1.0 + shock / 100.0)",
            "assert shocked_price > 0.0, f'non-positive shocked price: {shocked_price:.4f}'",
            "if side == 'short':",
            "    pnl_pct = ((entry - shocked_price) / entry) * 100.0",
            "else:",
            "    pnl_pct = ((shocked_price - entry) / entry) * 100.0",
            "floor_pct = -max_loss",
            "assert pnl_pct >= floor_pct, (",
            "    f'shadowbroker_shock drawdown {pnl_pct:.2f}% breaches floor {floor_pct:.2f}%'",
            ")",
            "print(",
            "    f\"shadowbroker_shock OK {p['ticker']} \"",
            '    f"pnl={pnl_pct:+.2f}% >= {floor_pct:.2f}%"',
            ")",
        ]
    )


def _build_slippage_probe(
    *,
    ticker: str,
    side: str,
    entry_price: float,
    slippage_bps: float,
    max_loss_pct: float,
) -> str:
    params = json.dumps(
        {
            "ticker": ticker,
            "side": side,
            "entry_price": float(entry_price),
            "slippage_bps": float(slippage_bps),
            "max_loss_pct": float(max_loss_pct),
        }
    )
    return "\n".join(
        [
            "import json",
            f"p = json.loads({params!r})",
            "entry = float(p['entry_price'])",
            "slip_bps = float(p['slippage_bps'])",
            "max_loss = float(p['max_loss_pct'])",
            "side = str(p['side'])",
            "assert entry > 0.0 and max_loss > 0.0 and slip_bps >= 0.0",
            "stressed_slip_bps = 2.0 * slip_bps",
            "spread_stress_bps = max(5.0, 0.5 * slip_bps)",
            "total_friction_pct = (stressed_slip_bps + spread_stress_bps) / 100.0",
            "if side == 'short':",
            "    stop_price = entry * (1.0 + max_loss / 100.0)",
            "    stressed_exit = entry * (1.0 + total_friction_pct / 100.0)",
            "else:",
            "    stop_price = entry * (1.0 - max_loss / 100.0)",
            "    stressed_exit = entry * (1.0 - total_friction_pct / 100.0)",
            "remaining_stop_pct = max_loss - total_friction_pct",
            "assert stop_price > 0.0 and stressed_exit > 0.0",
            "assert total_friction_pct < max_loss, (",
            "    f'slippage+spread {total_friction_pct:.3f}% consumes max_loss {max_loss:.2f}%'",
            ")",
            "assert remaining_stop_pct >= 0.25 * max_loss, (",
            "    f'stop-loss buffer eroded to {remaining_stop_pct:.3f}%'",
            ")",
            "print(",
            "    f\"slippage_stress OK {p['ticker']} friction={total_friction_pct:.3f}% \"",
            '    f"buffer={remaining_stop_pct:.3f}%"',
            ")",
        ]
    )


def verify_trade_thesis_futures(
    ticker: str,
    side: str,
    thesis: str,
    *,
    entry_price: float = 100.0,
    shock_pct: float = -1.5,
    slippage_bps: float = 15.0,
    max_loss_pct: float = 2.0,
    min_posterior: float = 0.55,
    cwd: str = ".",
    enable_neurons: bool = False,
) -> dict[str, Any]:
    """Empirically verify a Plutus/ShadowBroker trade thesis across 3 counterfactual futures."""
    clean_ticker = (ticker or "").strip().upper() or "UNKNOWN"
    norm_side = _normalize_side(side)
    clean_thesis = (thesis or "").strip()

    shock_ratio = max(-1.0, min(1.0, float(shock_pct) / max(float(max_loss_pct), 0.1)))
    slip_ratio = max(0.0, min(1.0, (float(slippage_bps) / 100.0) / max(float(max_loss_pct), 0.1)))

    candidates: list[dict[str, Any]] = [
        {
            "id": "base_case",
            "title": f"{clean_ticker} {norm_side.upper()} base expectancy",
            "hypothesis": (
                f"Positive risk-reward expectancy for {norm_side} {clean_ticker}: "
                f"{clean_thesis[:240]}"
            ),
            "action_vector": [0.6, 0.6, 0.3, 0.2],
            "python_probe": _build_base_case_probe(
                ticker=clean_ticker,
                side=norm_side,
                entry_price=entry_price,
                slippage_bps=slippage_bps,
                max_loss_pct=max_loss_pct,
            ),
        },
        {
            "id": "shadowbroker_shock",
            "title": f"{clean_ticker} ShadowBroker OSINT shock ({shock_pct:+.2f}%)",
            "hypothesis": (
                f"Simulated {shock_pct:+.2f}% geopolitical/OSINT shock keeps drawdown within "
                f"-{max_loss_pct:.2f}% for {norm_side} {clean_ticker}: {clean_thesis[:240]}"
            ),
            "action_vector": [round(0.4 + 0.4 * shock_ratio, 4), 0.6, 0.2, 0.1],
            "python_probe": _build_shock_probe(
                ticker=clean_ticker,
                side=norm_side,
                entry_price=entry_price,
                shock_pct=shock_pct,
                max_loss_pct=max_loss_pct,
            ),
        },
        {
            "id": "slippage_stress",
            "title": f"{clean_ticker} 2x slippage + liquidity spread stress",
            "hypothesis": (
                f"2x slippage ({2.0 * slippage_bps:.1f}bps) plus spread stress preserves "
                f"stop-loss integrity for {norm_side} {clean_ticker}: {clean_thesis[:240]}"
            ),
            "action_vector": [round(0.5 - 0.5 * slip_ratio, 4), 0.6, 0.2, 0.1],
            "python_probe": _build_slippage_probe(
                ticker=clean_ticker,
                side=norm_side,
                entry_price=entry_price,
                slippage_bps=slippage_bps,
                max_loss_pct=max_loss_pct,
            ),
        },
    ]

    goal = (
        f"Plutus counterfactual trade gate: {norm_side.upper()} {clean_ticker} "
        f"@ {entry_price:.2f} (max_loss={max_loss_pct:.2f}%)"
    )
    dossier = verify_imagined_futures(
        goal,
        candidates,
        cwd=cwd,
        allow_shell_probes=False,
        enable_neurons=enable_neurons,
    )

    futures = list(dossier.get("futures") or []) if isinstance(dossier, dict) else []
    by_id = {str(item.get("id", "")): item for item in futures if isinstance(item, dict)}
    passed_scenarios = sum(
        1 for item in futures if isinstance(item, dict) and item.get("verdict") == "VERIFIED_PASS"
    )
    total_scenarios = 3
    survival_rate = round(passed_scenarios / float(total_scenarios), 4)
    raw_mean_posterior = (
        round(
            sum(
                float(item.get("posterior_prob", 0.0)) for item in futures if isinstance(item, dict)
            )
            / len(futures),
            4,
        )
        if futures
        else 0.0
    )
    mean_posterior = round((0.5 * survival_rate) + (0.5 * raw_mean_posterior), 4)

    block_reasons: list[str] = []
    if not isinstance(dossier, dict) or not dossier.get("ok"):
        block_reasons.append("verifier_failed")
    if int(dossier.get("blocked_count", 0)) > 0:
        block_reasons.append("microsec_blocked")
    shock_row = by_id.get("shadowbroker_shock")
    if not shock_row or shock_row.get("verdict") != "VERIFIED_PASS":
        block_reasons.append("shadowbroker_shock_failed")
    if mean_posterior < float(min_posterior):
        block_reasons.append(
            f"mean_posterior_below_threshold ({mean_posterior:.4f} < {float(min_posterior):.4f})"
        )

    decision = "BLOCK" if block_reasons else "ALLOW"
    attestation = format_pr_attestation(dossier) if isinstance(dossier, dict) else ""
    git_trailers = format_git_trailers(dossier) if isinstance(dossier, dict) else ""

    return {
        "ok": True,
        "decision": decision,
        "ticker": clean_ticker,
        "side": side,
        "passed_scenarios": passed_scenarios,
        "total_scenarios": total_scenarios,
        "survival_rate": survival_rate,
        "min_posterior": float(min_posterior),
        "mean_posterior": mean_posterior,
        "raw_mean_posterior": raw_mean_posterior,
        "block_reasons": block_reasons,
        "attestation": attestation,
        "git_trailers": git_trailers,
        "dossier": dossier,
    }
