"""Standalone Harbor ``BaseInstalledAgent`` adapter for AitherOS Fusion.

Designed for unattended third-party benchmark harnesses — specifically the
Artificial Analysis Coding Agent Index v2.1 (Terminal-Bench 4.1,
SWE-Atlas-QnA-AA, and private FrontierCode-AA 2.0) — with **zero dependency on
any private LAN or home GPU host**.

Usage with Harbor CLI::

    harbor run \\
      --agent-import-path adk.harbor_adapter:AitherFusionHarborAgent \\
      --model aither-fusion \\
      --dataset terminal-bench@4.1

Environment variables honored (BYOK / cloud-only or hybrid local+cloud):

- ``OPENROUTER_API_KEY`` / ``OPENAI_API_KEY`` / ``ANTHROPIC_API_KEY`` / ``DEEPSEEK_API_KEY``
- ``AITHER_FUSION_MODE``: ``auto`` (default), ``cloud``, or ``sovereign``
- ``AITHER_FUSION_FAST_URL`` / ``AITHER_FUSION_FAST_MODEL`` (optional local Tier-0 endpoint)
- ``AITHER_FUSION_STRONG_URL`` / ``AITHER_FUSION_STRONG_MODEL`` (default OpenRouter DeepSeek-V4.1-Flash)
- ``AITHER_FUSION_CLOSER_URL`` / ``AITHER_FUSION_CLOSER_MODEL`` (default OpenRouter Gemini 4 Neon)
- ``AITHER_FUSION_MAX_COST_USD`` (per-trial hard cap, default ``3.50``)

Every turn emits structured JSONL telemetry to ``/logs/agent/fusion-turns.jsonl``
recording ``turn``, ``model``, ``tier``, ``effort``, ``prompt_tokens``,
``completion_tokens``, ``cached_tokens``, ``cost_usd``, and ``elapsed_ms`` so
evaluators can audit exact per-turn model routing and API cost.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:  # Optional Harbor BaseAgent subclassing when harbor>=0.25 is installed
    from harbor.agents.base import BaseAgent as _HarborBaseAgent  # type: ignore
except Exception:  # pragma: no cover - offline/unit-test environments without harbor installed
    class _HarborBaseAgent:  # type: ignore[no-redef]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass


DEFAULT_STRONG_URL = "https://openrouter.ai/api/v1"
DEFAULT_STRONG_MODEL = "deepseek/deepseek-v4.1-flash"
DEFAULT_CLOSER_URL = "https://openrouter.ai/api/v1"
DEFAULT_CLOSER_MODEL = "google/gemini-4-neon"
DEFAULT_MAX_COST_USD = 3.50
DEFAULT_BUDGET_SECONDS = 3500


@dataclass
class TurnTelemetry:
    """Per-turn model routing & token accounting record for Harbor / AA."""

    turn: int
    model: str
    tier: str
    effort: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float = 0.0
    elapsed_ms: float = 0.0
    action: str = ""
    timestamp: float = field(default_factory=time.time)

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


@dataclass
class FusionHarborConfig:
    """Self-contained runtime configuration for unattended Harbor evaluation."""

    fusion_mode: str = "auto"
    fast_url: str = ""
    fast_model: str = "aitherzeal-35b"
    strong_url: str = DEFAULT_STRONG_URL
    strong_model: str = DEFAULT_STRONG_MODEL
    closer_url: str = DEFAULT_CLOSER_URL
    closer_model: str = DEFAULT_CLOSER_MODEL
    api_key_env: str = "OPENROUTER_API_KEY"
    max_trial_cost_usd: float = DEFAULT_MAX_COST_USD
    budget_seconds: int = DEFAULT_BUDGET_SECONDS
    enable_verbatim_gate: bool = True

    @classmethod
    def from_env(cls, overrides: Optional[Dict[str, Any]] = None) -> "FusionHarborConfig":
        ov = overrides or {}
        mode = str(ov.get("fusion_mode") or os.environ.get("AITHER_FUSION_MODE") or "auto").strip().lower()
        fast_url = str(ov.get("fast_url") or os.environ.get("AITHER_FUSION_FAST_URL") or "").strip()
        strong_url = str(ov.get("strong_url") or os.environ.get("AITHER_FUSION_STRONG_URL") or DEFAULT_STRONG_URL).strip()
        strong_model = str(ov.get("strong_model") or os.environ.get("AITHER_FUSION_STRONG_MODEL") or DEFAULT_STRONG_MODEL).strip()
        closer_url = str(ov.get("closer_url") or os.environ.get("AITHER_FUSION_CLOSER_URL") or DEFAULT_CLOSER_URL).strip()
        closer_model = str(ov.get("closer_model") or os.environ.get("AITHER_FUSION_CLOSER_MODEL") or DEFAULT_CLOSER_MODEL).strip()
        api_key_env = str(ov.get("api_key_env") or os.environ.get("AITHER_FUSION_API_KEY_ENV") or "OPENROUTER_API_KEY").strip()
        max_cost = float(ov.get("max_trial_cost_usd") or os.environ.get("AITHER_FUSION_MAX_COST_USD") or DEFAULT_MAX_COST_USD)
        budget_s = int(ov.get("budget_seconds") or os.environ.get("AITHER_FUSION_BUDGET_SECONDS") or DEFAULT_BUDGET_SECONDS)

        # In unattended cloud mode (no local fast_url provided), route Tier-0 to strong_url
        if not fast_url and mode != "sovereign":
            fast_url = strong_url
            fast_model = strong_model
        else:
            fast_model = str(ov.get("fast_model") or os.environ.get("AITHER_FUSION_FAST_MODEL") or "aitherzeal-35b").strip()

        return cls(
            fusion_mode=mode,
            fast_url=fast_url,
            fast_model=fast_model,
            strong_url=strong_url,
            strong_model=strong_model,
            closer_url=closer_url,
            closer_model=closer_model,
            api_key_env=api_key_env,
            max_trial_cost_usd=max(0.0, max_cost),
            budget_seconds=max(60, budget_s),
            enable_verbatim_gate=bool(ov.get("enable_verbatim_gate", True)),
        )


def select_turn_route(
    cfg: FusionHarborConfig,
    *,
    turn_index: int,
    effort: int,
    stuck_loops: int = 0,
    spent_usd: float = 0.0,
) -> Tuple[str, str, str]:
    """Deterministic per-turn model selector returning ``(tier, base_url, model)``.

    - Turns 0..1 or low effort (``effort <= 4``): Tier-0 fast worker (local ``awzeal`` if configured, else fast cloud)
    - Standard coding/debug turns (``5 <= effort <= 7``): Tier-1 strong coder (DeepSeek-V4.1-Flash)
    - Deep synthesis / verification / stuck recovery (``effort >= 8`` or ``stuck_loops >= 2``):
      Tier-2 frontier closer (Gemini 4 Neon), subject to ``max_trial_cost_usd`` budget cap.
    """
    if cfg.fusion_mode == "sovereign":
        return ("tier0_local", cfg.fast_url, cfg.fast_model)

    budget_exhausted = cfg.max_trial_cost_usd > 0 and spent_usd >= cfg.max_trial_cost_usd
    if budget_exhausted:
        return ("tier0_budget_cap", cfg.fast_url, cfg.fast_model)

    if effort >= 8 or stuck_loops >= 2:
        return ("tier2_closer", cfg.closer_url, cfg.closer_model)
    if turn_index <= 1 and effort <= 4:
        return ("tier0_fast", cfg.fast_url, cfg.fast_model)
    return ("tier1_strong", cfg.strong_url, cfg.strong_model)


class HarborEnvironmentTarget:
    """Adapts a Harbor ``BaseEnvironment`` into an ``adk.fusion.ExecutionTarget``."""

    def __init__(self, environment: Any, work_dir: str = "/app") -> None:
        self._env = environment
        self.work_dir = work_dir

    async def exec(self, command: str, *, timeout: int = 180) -> Tuple[int, str]:
        res = await self._env.exec(command=command, timeout_sec=timeout)
        rc = getattr(res, "return_code", 0)
        stdout = getattr(res, "stdout", "") or ""
        stderr = getattr(res, "stderr", "") or ""
        combined = stdout + ("\n" + stderr if stderr else "")
        return int(rc), combined

    async def read_file(self, path: str) -> str:
        rc, out = await self.exec(f"cat -- {path!r}")
        return out if rc == 0 else ""

    async def write_file(self, path: str, content: str) -> Tuple[int, str]:
        import base64

        b64 = base64.b64encode((content or "").encode("utf-8")).decode("ascii")
        return await self.exec(
            f"python3 -c \"import base64, pathlib; p=pathlib.Path({path!r}); "
            f"p.parent.mkdir(parents=True, exist_ok=True); "
            f"p.write_bytes(base64.b64decode({b64!r}))\""
        )


class AitherFusionHarborAgent(_HarborBaseAgent):
    """Harbor-compatible agent entrypoint (``adk.harbor_adapter:AitherFusionHarborAgent``).

    Implements Harbor's ``name()``, ``version()``, ``setup(environment)``, and
    ``run(instruction, environment, context)`` contract (subclassing
    ``harbor.agents.base.BaseAgent`` when installed, with a clean offline base
    so unit tests and CLI smoke checks work everywhere).
    """

    def __init__(
        self,
        logs_dir: Optional[Path] = None,
        model_name: str = "aither-fusion",
        **kwargs: Any,
    ) -> None:
        self.logs_dir = Path(logs_dir) if logs_dir is not None else Path("/logs/agent")
        self.model_name = model_name
        self.config = FusionHarborConfig.from_env(kwargs)
        self.turns: List[TurnTelemetry] = []

    @staticmethod
    def name() -> str:
        return "aither-fusion"

    def version(self) -> str:
        return "2.2.0"

    def _build_team_config(self) -> Any:
        """Translate ``FusionHarborConfig`` into an ``adk.fusion.FusionTeamConfig``."""
        from adk.fusion import FusionTeamConfig  # type: ignore

        mode = (self.config.fusion_mode or "auto").strip().lower()
        preset = "sovereign" if mode == "sovereign" else "balanced"
        overrides: Dict[str, Any] = {
            "budget_seconds": self.config.budget_seconds,
            "max_trial_cost_usd": 0.0 if preset == "sovereign" else self.config.max_trial_cost_usd,
            "require_fairy_approval_for_cloud": False,
            "allow_antigravity_escalation": False,
            "enable_neurons": False,
            "enable_swarm_blackboard": False,
            "enable_expedition_bridge": False,
        }
        if preset == "sovereign":
            if self.config.fast_url:
                overrides["fast_base_url"] = self.config.fast_url
                overrides["local_base_url"] = self.config.fast_url
                overrides["architect_base_url"] = self.config.fast_url
            if self.config.fast_model:
                for k in (
                    "scout_model",
                    "fast_model",
                    "architect_model",
                    "builder_model",
                    "verifier_model",
                    "closer_model",
                ):
                    overrides[k] = self.config.fast_model
        else:
            overrides["local_first_builder"] = bool(
                self.config.fast_url and self.config.fast_url != self.config.strong_url
            )
            overrides["allow_cloud_egress"] = True
            overrides["fast_base_url"] = self.config.fast_url or self.config.strong_url
            overrides["local_base_url"] = self.config.fast_url or self.config.strong_url
            overrides["architect_base_url"] = self.config.strong_url
            overrides["cloud_base_url"] = self.config.strong_url
            overrides["tier2_base_url"] = self.config.closer_url or self.config.strong_url
            overrides["cloud_api_key_env"] = self.config.api_key_env
            overrides["tier2_api_key_env"] = self.config.api_key_env
            overrides["scout_model"] = self.config.fast_model
            overrides["fast_model"] = self.config.fast_model
            overrides["architect_model"] = self.config.strong_model
            overrides["builder_model"] = self.config.strong_model
            overrides["verifier_model"] = self.config.strong_model
            overrides["closer_model"] = self.config.closer_model
        return FusionTeamConfig.from_preset(preset, **overrides)

    async def setup(self, environment: Any) -> None:
        """Verify container workspace is accessible; zero external package install needed."""
        if hasattr(environment, "exec"):
            await environment.exec(command="mkdir -p /logs/agent /tmp/.aither-cai", timeout_sec=30)

    def record_turn(self, telemetry: TurnTelemetry) -> None:
        self.turns.append(telemetry)
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            with (self.logs_dir / "fusion-turns.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(telemetry.to_json() + "\n")
        except OSError:
            pass

    def usage_summary(self) -> Dict[str, Any]:
        """Aggregate token & cost summary in Artificial Analysis / Harbor format."""
        return {
            "agent": self.name(),
            "version": self.version(),
            "fusion_mode": self.config.fusion_mode,
            "turns": len(self.turns),
            "n_input_tokens": sum(t.prompt_tokens for t in self.turns),
            "n_output_tokens": sum(t.completion_tokens for t in self.turns),
            "n_cache_tokens": sum(t.cached_tokens for t in self.turns),
            "cost_usd": round(sum(t.cost_usd for t in self.turns), 6),
            "models_used": sorted({t.model for t in self.turns}),
        }

    async def run(self, instruction: str, environment: Any, context: Any) -> None:
        """Execute a Harbor task via ``adk.fusion.FusionCenter`` and populate ``context``."""
        t0 = time.monotonic()
        target = HarborEnvironmentTarget(environment)
        usage_recorded = False
        try:
            from adk.fusion import FusionCenter, _estimate_usd  # type: ignore

            team_cfg = self._build_team_config()

            def _on_usage(lane: str, model: str, in_tok: int, cache_tok: int, out_tok: int) -> None:
                nonlocal usage_recorded
                usage_recorded = True
                usd = 0.0 if self.config.fusion_mode == "sovereign" else float(
                    _estimate_usd(model, in_tok, cache_tok, out_tok)
                )
                self.record_turn(
                    TurnTelemetry(
                        turn=len(self.turns),
                        model=str(model or self.config.strong_model),
                        tier=str(lane or "fusion_center"),
                        effort=6,
                        prompt_tokens=max(0, int(in_tok or 0)),
                        completion_tokens=max(0, int(out_tok or 0)),
                        cached_tokens=max(0, int(cache_tok or 0)),
                        cost_usd=round(usd, 6),
                        elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2),
                        action=f"fusion:{lane}",
                    )
                )

            center = FusionCenter(team_cfg, on_usage=_on_usage)
            result = await center.run(instruction, target)
            answer = str(
                getattr(result, "final_reply", "")
                or getattr(result, "summary", "")
                or getattr(result, "answer", "")
                or ""
            )
            if not usage_recorded:
                tokens_by_lane = getattr(result, "tokens_by_lane", None) or {}
                in_tot = sum(int(v.get("input_tokens", 0) or 0) for v in tokens_by_lane.values() if isinstance(v, dict))
                cache_tot = sum(int(v.get("cached_tokens", 0) or 0) for v in tokens_by_lane.values() if isinstance(v, dict))
                out_tot = sum(int(v.get("output_tokens", 0) or 0) for v in tokens_by_lane.values() if isinstance(v, dict))
                self.record_turn(
                    TurnTelemetry(
                        turn=len(self.turns),
                        model=self.config.fast_model if self.config.fusion_mode == "sovereign" else self.config.strong_model,
                        tier="fusion_center",
                        effort=6,
                        prompt_tokens=in_tot,
                        completion_tokens=out_tot,
                        cached_tokens=cache_tot,
                        cost_usd=round(float(getattr(result, "cost_usd", 0.0) or 0.0), 6),
                        elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2),
                        action="fusion_run",
                    )
                )
            if answer and "/logs/agent/answer.txt" in instruction:
                await target.write_file("/logs/agent/answer.txt", answer)
        except Exception as exc:
            self.record_turn(
                TurnTelemetry(
                    turn=len(self.turns),
                    model=self.config.strong_model,
                    tier="error",
                    effort=1,
                    elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2),
                    action=f"error:{type(exc).__name__}",
                )
            )
            raise
        finally:
            summary = self.usage_summary()
            if context is not None:
                for k in ("n_input_tokens", "n_output_tokens", "n_cache_tokens", "cost_usd"):
                    if hasattr(context, k):
                        setattr(context, k, summary[k])
                if hasattr(context, "metadata") and isinstance(context.metadata, dict):
                    context.metadata["aither_fusion"] = summary
