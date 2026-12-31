"""Plane-3 Ops routes on awsh daemon (:8362) for the unified cognitive stack & MicroSec.

Exposes:
  - ``GET  /ops/cognitive-stack``   — live probe of all 12 bricks & umbrellas + AWWM v2 fast plane
  - ``POST /ops/neurons/fire``      — parallel ``awneuron`` swarm context firing
  - ``GET  /ops/model/status``      — unified ``awmodel`` status
  - ``POST /ops/model/imagine``     — unified ``awmodel`` CVaR rollout
  - ``GET  /ops/engine/status``     — unified ``awengine`` status
  - ``POST /ops/engine/dream``      — unified ``awengine`` sensory dream
  - ``POST /ops/microsec/triage``     — zero-libc MicroSec triage verdict
  - ``POST /ops/futures/verify``       — real-time future testing (WM + MicroSec + Neurons + probes)
  - ``POST /ops/futures/mcts-verify``  — Causal VoI + multi-step empirical MCTS pruning
  - ``GET  /ops/futures/receipts``     — recent signed empirical future receipts
  - ``GET  /ops/futures/stream``       — live SSE observatory stream of ``FutureEventBus`` events
  - ``POST /ops/futures/fleet-verify`` — speculative multi-peer fan-out with local failover
  - ``POST /ops/futures/dream``        — proxy AWWM v2 dream consolidation & emit SSE event
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator, Callable

from fastapi import Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from adk.cognitive_stack import (
    fire_neuron_swarm,
    list_future_receipts,
    probe_cognitive_stack,
    probe_edge_microswarms,
    run_edge_swarm_triage,
    run_mcts_empirical_verify,
    run_microsec_triage,
    verify_imagined_futures,
)

logger = logging.getLogger("adk.harnesses.cognitive_stack_ops")


class NeuronFireRequest(BaseModel):
    query: str
    only: list[str] = Field(default_factory=list)
    fire_all: bool = False
    cwd: str = "."


class ModelImagineRequest(BaseModel):
    state: list[float]
    action_seqs: list[list[float]]
    horizon: int = 4
    num_modes: int = 4
    cvar_alpha: float = 0.25


class EngineDreamRequest(BaseModel):
    query: str
    horizon: int = 4


class MicroSecTriageRequest(BaseModel):
    payload: str
    edge_offload: bool = False
    swarm: str = "swarm10k"


class VerifyFuturesRequest(BaseModel):
    goal: str
    candidates: list[dict[str, Any]]
    cwd: str = "."
    allow_shell_probes: bool = True
    enable_neurons: bool = True
    probe_timeout_s: float = 8.0


class MctsVerifyFuturesRequest(BaseModel):
    goal: str
    branches: list[dict[str, Any]] = Field(default_factory=list)
    candidates: list[dict[str, Any]] = Field(default_factory=list)
    top_k: int = 3
    max_depth: int = 2
    cwd: str = "."
    allow_shell_probes: bool = True
    enable_neurons: bool = True
    probe_timeout_s: float = 8.0


class FleetVerifyFuturesRequest(BaseModel):
    goal: str
    candidates: list[dict[str, Any]]
    peers: list[str] | None = None
    cwd: str = "."
    allow_shell_probes: bool = True
    enable_neurons: bool = True
    probe_timeout_s: float = 8.0
    peer_timeout_s: float = 3.0
    enable_fuzz: bool = False


class FuturesDreamRequest(BaseModel):
    epochs: int | None = None
    lr: float | None = None
    min_samples: int | None = None
    fast_url: str | None = None
    timeout_s: float = 10.0
    payload: dict[str, Any] = Field(default_factory=dict)


def mount(app: Any, auth: Callable[..., Any], require_owner: Callable[..., Any]) -> None:
    """Mount cognitive-stack, neuron-swarm, model, engine, and MicroSec routes."""
    del require_owner

    @app.get("/ops/cognitive-stack", dependencies=[Depends(auth)])
    async def cognitive_stack_status() -> dict[str, Any]:
        return probe_cognitive_stack(include_live_planes=True)

    @app.post("/ops/neurons/fire", dependencies=[Depends(auth)])
    async def cognitive_neurons_fire(body: NeuronFireRequest) -> dict[str, Any]:
        return fire_neuron_swarm(
            body.query,
            only=body.only or None,
            fire_all=body.fire_all,
            cwd=body.cwd,
        )

    @app.get("/ops/model/status", dependencies=[Depends(auth)])
    async def unified_model_status() -> dict[str, Any]:
        try:
            from awmodel import UnifiedWorldModel  # type: ignore[import-not-found]

            return UnifiedWorldModel().status().to_dict()
        except ImportError:
            st = probe_cognitive_stack(include_live_planes=True)
            return {"ok": st["ok"], "fallback": "cognitive_stack", "planes": st.get("planes", {})}

    @app.post("/ops/model/imagine", dependencies=[Depends(auth)])
    async def unified_model_imagine(body: ModelImagineRequest) -> dict[str, Any]:
        try:
            from awmodel import UnifiedWorldModel  # type: ignore[import-not-found]

            res = UnifiedWorldModel().imagine(
                body.state,
                body.action_seqs,
                horizon=body.horizon,
                num_modes=body.num_modes,
                cvar_alpha=body.cvar_alpha,
            )
            return res.to_dict()
        except ImportError as exc:
            logger.debug("awmodel not installed for /ops/model/imagine: %s", exc)
            return {"ok": False, "error": "awmodel not installed", "fix": "pip install awmodel"}

    @app.get("/ops/engine/status", dependencies=[Depends(auth)])
    async def unified_engine_status() -> dict[str, Any]:
        try:
            from awengine import WorldEngineFacade  # type: ignore[import-not-found]

            return WorldEngineFacade().status().to_dict()
        except ImportError as exc:
            logger.debug("awengine not installed for /ops/engine/status: %s", exc)
            return {
                "ok": False,
                "error": "awengine not installed",
                "fix": "awengine is not published on PyPI yet (install from AitherOS monorepo)",
            }

    @app.post("/ops/engine/dream", dependencies=[Depends(auth)])
    async def unified_engine_dream(body: EngineDreamRequest) -> dict[str, Any]:
        try:
            from awengine import WorldEngineFacade  # type: ignore[import-not-found]

            return WorldEngineFacade().dream(body.query, horizon=body.horizon).to_dict()
        except ImportError as exc:
            logger.debug("awengine not installed for /ops/engine/dream: %s", exc)
            return {
                "ok": False,
                "error": "awengine not installed",
                "fix": "awengine is not published on PyPI yet (install from AitherOS monorepo)",
            }

    @app.post("/ops/microsec/triage", dependencies=[Depends(auth)])
    async def microsec_triage(body: MicroSecTriageRequest) -> dict[str, Any]:
        if body.edge_offload:
            return await asyncio.to_thread(run_edge_swarm_triage, body.payload, swarm=body.swarm)
        return run_microsec_triage(body.payload)

    @app.get("/ops/swarms/micro", dependencies=[Depends(auth)])
    async def micro_swarms_status() -> dict[str, Any]:
        stack = probe_cognitive_stack(include_live_planes=False)
        bricks = stack.get("bricks") or {}
        edge = await asyncio.to_thread(probe_edge_microswarms, timeout_s=0.6)
        return {
            "ok": True,
            "microsec": bricks.get("microsec") or {},
            "awneuron": bricks.get("awneuron") or {},
            "edge_swarms": edge,
        }

    @app.post("/ops/swarms/micro/triage", dependencies=[Depends(auth)])
    async def micro_swarms_triage(body: MicroSecTriageRequest) -> dict[str, Any]:
        if body.edge_offload:
            return await asyncio.to_thread(run_edge_swarm_triage, body.payload, swarm=body.swarm)
        return run_microsec_triage(body.payload)

    @app.post("/ops/futures/verify", dependencies=[Depends(auth)])
    async def futures_verify(body: VerifyFuturesRequest) -> dict[str, Any]:
        return await asyncio.to_thread(
            verify_imagined_futures,
            body.goal,
            body.candidates,
            cwd=body.cwd,
            allow_shell_probes=body.allow_shell_probes,
            enable_neurons=body.enable_neurons,
            probe_timeout_s=body.probe_timeout_s,
        )

    @app.post("/ops/futures/mcts-verify", dependencies=[Depends(auth)])
    async def futures_mcts_verify(body: MctsVerifyFuturesRequest) -> dict[str, Any]:
        items = body.branches or body.candidates
        return await asyncio.to_thread(
            run_mcts_empirical_verify,
            body.goal,
            items,
            top_k=body.top_k,
            max_depth=body.max_depth,
            cwd=body.cwd,
            allow_shell_probes=body.allow_shell_probes,
            enable_neurons=body.enable_neurons,
            probe_timeout_s=body.probe_timeout_s,
        )

    @app.get("/ops/futures/receipts", dependencies=[Depends(auth)])
    async def futures_receipts(limit: int = 20) -> dict[str, Any]:
        return await asyncio.to_thread(list_future_receipts, limit=limit)

    @app.get("/ops/futures/stream", dependencies=[Depends(auth)])
    async def futures_stream(
        since_seq: int = 0,
        snapshot: bool = False,
        limit: int = 50,
    ) -> StreamingResponse:
        try:
            from awmodel.fleet_fanout import (  # type: ignore[import-not-found]
                get_future_event_bus,
            )

            bus = get_future_event_bus()
            stream = bus.subscribe(since_seq=since_seq, snapshot=snapshot, limit=limit)
        except ImportError:

            async def _missing_awmodel() -> AsyncIterator[str]:
                yield 'event: error\ndata: {"ok":false,"error":"awmodel not installed"}\n\n'

            stream = _missing_awmodel()

        return StreamingResponse(
            stream,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/ops/futures/fleet-verify", dependencies=[Depends(auth)])
    async def futures_fleet_verify(body: FleetVerifyFuturesRequest) -> dict[str, Any]:
        try:
            from awmodel.fleet_fanout import (  # type: ignore[import-not-found]
                MeshSpeculativeDispatcher,
            )
        except ImportError as exc:
            logger.debug(
                "awmodel.fleet_fanout not installed for /ops/futures/fleet-verify: %s", exc
            )
            return {"ok": False, "error": "awmodel not installed", "fix": "pip install awmodel"}

        dispatcher = MeshSpeculativeDispatcher(
            peers=body.peers,
            peer_timeout_s=body.peer_timeout_s,
            cwd=body.cwd,
            probe_timeout_s=body.probe_timeout_s,
            allow_shell_probes=body.allow_shell_probes,
            enable_neurons=body.enable_neurons,
            enable_fuzz=body.enable_fuzz,
        )
        return await dispatcher.dispatch(body.goal, body.candidates, peers=body.peers)

    @app.post("/ops/futures/dream", dependencies=[Depends(auth)])
    async def futures_dream(body: FuturesDreamRequest | None = None) -> dict[str, Any]:
        try:
            from awmodel.fleet_fanout import (  # type: ignore[import-not-found]
                trigger_worldmodel_dream,
            )
        except ImportError as exc:
            logger.debug("awmodel.fleet_fanout not installed for /ops/futures/dream: %s", exc)
            return {"ok": False, "error": "awmodel not installed", "fix": "pip install awmodel"}

        payload: dict[str, Any] = {}
        fast_url: str | None = None
        timeout_s = 10.0
        if body is not None:
            payload.update(body.payload)
            if body.epochs is not None:
                payload["epochs"] = body.epochs
            if body.lr is not None:
                payload["lr"] = body.lr
            if body.min_samples is not None:
                payload["min_samples"] = body.min_samples
            fast_url = body.fast_url
            timeout_s = body.timeout_s

        return await asyncio.to_thread(
            trigger_worldmodel_dream,
            payload,
            fast_url=fast_url,
            timeout_s=timeout_s,
        )
