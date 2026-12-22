"""Agent loop — a supervised host process that emits AitherEvents to the spine.

This module implements the core agent loop lifecycle:
- Registers as a room participant with session_start AitherEvent
- Draws context from the ContextWell each cycle (GET /well)
- Emits pillar-stamped AitherEvents for its work
- Writes liveness to ~/.aither/adk-up.json

The loop is stoppable via a signal handler and does not orphan processes.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import signal
import sys
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Optional

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore[assignment]

from adk.deliberative_loop import (
    CandidateProposal,
    DeliberativeConfig,
    DeliberativeHaltController,
    DeliberativeOutcome,
)
from adk.wm_runtime import (
    WorldModelRuntimeConfig,
    WorldModelRuntimeHook,
    WorldModelVerdict,
    stable_digest,
)

# Import from AitherOS library if available; otherwise use fallback
try:
    aitheros_path = (Path(__file__).parents[2] / "AitherOS").resolve()
    if str(aitheros_path) not in sys.path:
        sys.path.insert(0, str(aitheros_path))
    from lib.core.AitherEventSpine import (
        Actor,
        ActorKind,
        AitherEvent,
        Pillar,
        Tier,
    )
except ImportError:
    # Fallback: define minimal stubs
    class ActorKind(str, Enum):
        ADK_AGENT = "adk_agent"

    # The pillar vocabulary is NOT hand-copied here: it is built from the generated
    # mirror of the spine's Pillar enum, so a rename reaches a monorepo-less install
    # the moment the mirror is regenerated.
    from adk.aither_events_generated import PILLARS as _SPINE_PILLARS

    Pillar = Enum(  # type: ignore[misc]
        "Pillar", {value.upper(): value for value in _SPINE_PILLARS}, type=str
    )

    class Tier(str, Enum):
        HOST = "host"
        FLEET = "fleet"

    @dataclass
    class Actor:
        kind: ActorKind
        id: str
        name: str = ""
        #: Kept identical to lib.core.AitherEventSpine.Actor on purpose: a
        #: fallback that drops a field the real one carries is how a stranger's
        #: install loses data the monorepo keeps.
        title: str = ""

        def to_dict(self) -> Dict[str, Any]:
            out = {"kind": self.kind.value, "id": self.id, "name": self.name or self.id}
            if self.title:
                out["title"] = self.title
            return out

    @dataclass
    class AitherEvent:
        type: str
        actor: Actor
        pillar: Optional[Pillar] = None
        tier: Tier = Tier.HOST
        room: str = "main"
        session: str = ""
        payload: Dict[str, Any] = field(default_factory=dict)

        def to_dict(self) -> Dict[str, Any]:
            return {
                "type": self.type,
                "actor": self.actor.to_dict(),
                "pillar": self.pillar.value if self.pillar else None,
                "tier": self.tier.value,
                "room": self.room,
                "session": self.session,
                "payload": self.payload,
            }


AITHER_HOME = Path.home() / ".aither"
STATUS_PATH = AITHER_HOME / "adk-up.json"


def _ensure_dirs() -> None:
    AITHER_HOME.mkdir(parents=True, exist_ok=True)


def _read_agent_status(agent_name: str) -> Optional[dict]:
    """Read the status dict for a specific agent."""
    if not STATUS_PATH.exists():
        return None
    try:
        data = json.loads(STATUS_PATH.read_text(encoding="utf-8"))
        agents = data.get("agents", {})
        return agents.get(agent_name)
    except (json.JSONDecodeError, OSError):
        return None


def _write_agent_status(agent_name: str, status: dict) -> None:
    """Write or update an agent's entry in the status file."""
    _ensure_dirs()
    try:
        if STATUS_PATH.exists():
            data = json.loads(STATUS_PATH.read_text(encoding="utf-8"))
        else:
            data = {"agents": {}}

        if "agents" not in data:
            data["agents"] = {}

        data["agents"][agent_name] = status
        STATUS_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError as e:
        print(f"[{agent_name}] failed to write status: {e}", file=sys.stderr)


def _clear_agent_status(agent_name: str) -> None:
    """Remove an agent's entry from the status file."""
    _ensure_dirs()
    try:
        if STATUS_PATH.exists():
            data = json.loads(STATUS_PATH.read_text(encoding="utf-8"))
            if "agents" in data and agent_name in data["agents"]:
                del data["agents"][agent_name]
            STATUS_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError as e:
        print(f"[{agent_name}] failed to clear status: {e}", file=sys.stderr)


class AgentLoop:
    """A supervised host-tier agent loop that emits onto the spine."""

    def __init__(
        self,
        name: str,
        daemon_url: str = "http://127.0.0.1:8362",
        daemon_token: str = "",
        room: str = "main",
        wm_hook: Optional[WorldModelRuntimeHook] = None,
        wm_config: Optional[WorldModelRuntimeConfig] = None,
        deliberative_config: Optional[DeliberativeConfig] = None,
    ):
        """Initialize the agent loop.

        Args:
            name: Agent name (used as actor_id)
            daemon_url: URL of the harness daemon
            daemon_token: Bearer token for the daemon (reads from env if empty)
            room: Room name to emit into (default: "main")
            wm_hook: Optional pre-built WorldModelRuntimeHook instance
            wm_config: Optional WorldModelRuntimeConfig override
        """
        self.name = name
        self.daemon_url = daemon_url.rstrip("/")
        self.daemon_token = daemon_token or os.environ.get("AITHER_HARNESS_TOKEN", "")
        self.room = room
        self.actor_id = f"agent-{name}"
        self.session_id = str(uuid.uuid4())
        self.should_stop = False
        self._client: Optional[Any] = None
        self._wm_hook: WorldModelRuntimeHook = (
            wm_hook
            if wm_hook is not None
            else WorldModelRuntimeHook.from_env(config=wm_config, session_id=self.session_id)
        )
        self._deliberative: DeliberativeHaltController = DeliberativeHaltController(
            config=deliberative_config,
            wm_hook=self._wm_hook,
        )
        self._iteration_count: int = 0
        self._wm_context_hints: list[dict[str, Any]] = []
        self._macro_subgoals: list[dict[str, Any]] = []
        self._last_state_hash: str = ""
        self._last_macro_turn: int = -1

    async def _get_client(self) -> Any:
        """Get or create the async HTTP client."""
        if self._client is None:
            if httpx is None:
                raise RuntimeError("httpx is required for AgentLoop HTTP transport")
            headers = {}
            if self.daemon_token:
                headers["Authorization"] = f"Bearer {self.daemon_token}"
            self._client = httpx.AsyncClient(
                base_url=self.daemon_url,
                headers=headers,
                timeout=30.0,
            )
        return self._client

    async def _emit_event(
        self,
        event_type: str,
        pillar: Optional[Pillar] = None,
        payload: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Emit an AitherEvent to the daemon.

        Returns True on success, False on failure.
        """
        try:
            client = await self._get_client()
            actor = Actor(kind=ActorKind.ADK_AGENT, id=self.actor_id, name=self.name)

            body = {
                "type": event_type,
                "actor": actor.to_dict(),
                "room": self.room,
                "tier": Tier.HOST.value,
                "session": self.session_id,
                "payload": payload or {},
            }
            if pillar:
                body["pillar"] = pillar.value

            response = await client.post("/events", json=body)
            return response.status_code in (200, 201)
        except Exception as exc:
            print(f"[{self.name}] emit_event failed: {exc}", file=sys.stderr)
            return False

    async def _draw_well(self) -> Optional[dict[str, Any]]:
        """Draw context from the well.

        Returns the well state dict, or None on failure.
        """
        try:
            client = await self._get_client()
            response = await client.get(
                "/well",
                params={"cwd": str(Path.cwd()), "actor": self.actor_id},
            )
            if response.status_code == 200:
                return response.json()
            return None
        except Exception as exc:
            print(f"[{self.name}] draw_well failed: {exc}", file=sys.stderr)
            return None

    async def _fetch_room_events(self, since: int = 0, limit: int = 10) -> Optional[list]:
        """Fetch recent events from the room."""
        try:
            client = await self._get_client()
            response = await client.get(
                f"/rooms/{self.room}/events",
                params={"since": since, "limit": limit},
            )
            if response.status_code == 200:
                data = response.json()
                return data.get("events", [])
            return None
        except Exception:
            return None

    async def before_tool_call(
        self,
        tool_name: str,
        args: Optional[dict[str, Any]] = None,
        *,
        state: Any = None,
        mutating: Optional[bool] = None,
    ) -> WorldModelVerdict:
        """Run the World Models v2 pre-action imagination gate off the event loop."""
        if not self._wm_hook.enabled:
            return self._wm_hook.before_tool_call(
                tool_name, args, state=state, mutating=mutating
            )
        verdict = await asyncio.to_thread(
            self._wm_hook.before_tool_call,
            tool_name,
            args,
            state=state,
            mutating=mutating,
        )
        hint = verdict.to_context_injection()
        if hint is not None:
            self._wm_context_hints.append(hint)
            if len(self._wm_context_hints) > 16:
                self._wm_context_hints = self._wm_context_hints[-16:]
        return verdict

    async def execute_tool_call(
        self,
        tool_name: str,
        args: Optional[dict[str, Any]] = None,
        executor: Optional[Callable[[str, dict[str, Any]], Any]] = None,
        *,
        state: Any = None,
        mutating: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Execute a tool call wrapped by the WM v2 pre-action gate and async tap.

        In ``"gate"`` mode, risky mutating calls are blocked and return a concise
        ``world_model_warning`` / VoI probe hint without invoking ``executor``.
        In ``"observe"`` mode (or when disabled/offline), execution proceeds
        normally and any risk hint is surfaced in the returned dict and loop context.
        """
        call_args = dict(args or {})
        state_before = self._last_state_hash or stable_digest(
            state if state is not None else {"iteration": self._iteration_count}
        )
        verdict = await self.before_tool_call(
            tool_name,
            call_args,
            state=state if state is not None else state_before,
            mutating=mutating,
        )
        hint = verdict.to_context_injection()

        if not verdict.allow:
            return {
                "ok": False,
                "gated": True,
                "result": None,
                "verdict": verdict.to_dict(),
                "world_model_warning": hint,
            }

        t0 = time.perf_counter()
        ok = True
        result: Any = None
        error: Optional[str] = None
        if executor is not None:
            try:
                maybe_coro = executor(tool_name, call_args)
                result = await maybe_coro if inspect.isawaitable(maybe_coro) else maybe_coro
            except Exception as exc:
                ok = False
                error = str(exc)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        state_after = stable_digest(
            {"tool": tool_name, "ok": ok, "result": result, "error": error}
        )
        self._last_state_hash = state_after
        self._wm_hook.after_tool_call(
            state_before=state_before,
            tool_name=tool_name,
            args=call_args,
            state_after=state_after,
            ok=ok,
            elapsed_ms=elapsed_ms,
        )

        out: dict[str, Any] = {
            "ok": ok,
            "gated": False,
            "result": result,
            "verdict": verdict.to_dict(),
            "world_model_warning": hint,
        }
        if error is not None:
            out["error"] = error
        return out

    async def deliberate(
        self,
        prompt: str,
        propose_fn: Callable[..., CandidateProposal],
        *,
        state: Any = None,
        probe_fn: Optional[Callable[[str], str]] = None,
        verify_fn: Optional[Callable[[CandidateProposal], tuple[bool, str]]] = None,
        domain: str = "agent_loop",
    ) -> DeliberativeOutcome:
        """Run the Spine + MoLoRA + AWWM v2 + Brier-calibrated deliberation loop off-thread."""
        resolved_state = (
            state
            if state is not None
            else self._last_state_hash or {"iteration": self._iteration_count}
        )
        return await asyncio.to_thread(
            self._deliberative.run,
            prompt,
            propose_fn,
            state=resolved_state,
            probe_fn=probe_fn,
            verify_fn=verify_fn,
            domain=domain,
        )

    def record_deliberation_outcome(self, prediction_id: str, correct: bool) -> float:
        """Resolve a prior deliberation prediction against ground truth in the Brier ledger."""
        return self._deliberative.ledger.record_outcome(prediction_id, correct=correct)

    async def maybe_plan_macro_subgoals(
        self,
        goal: str = "",
        *,
        state: Any = None,
        estimated_steps: Optional[int] = None,
        force: bool = False,
    ) -> list[dict[str, Any]]:
        """Plan Level-1 macro-subgoal checkpoints for long-horizon tasks."""
        if not self._wm_hook.should_plan_macro(
            estimated_steps=estimated_steps,
            turn_count=self._iteration_count,
            force=force,
        ):
            return []
        subgoals = await asyncio.to_thread(
            self._wm_hook.plan_macro_subgoals,
            goal,
            state=state,
            estimated_steps=estimated_steps,
            turn_count=self._iteration_count,
            force=force,
        )
        serialized = [sg.to_dict() for sg in subgoals]
        if serialized:
            self._macro_subgoals = serialized
        return serialized

    async def _loop_iteration(self) -> None:
        """One iteration of the agent loop."""
        self._iteration_count += 1
        state_before = self._last_state_hash or stable_digest(
            {"iteration": self._iteration_count - 1}
        )

        # Draw context
        t0 = time.perf_counter()
        well = await self._draw_well()
        draw_ms = (time.perf_counter() - t0) * 1000.0
        state_after = stable_digest(well)

        if self._wm_hook.enabled:
            est_steps: Optional[int] = None
            goal_text = ""
            if isinstance(well, dict):
                raw_steps = well.get("estimated_steps")
                if raw_steps is None and isinstance(well.get("task"), dict):
                    raw_steps = well["task"].get("estimated_steps")
                    goal_text = str(well["task"].get("goal") or "")
                else:
                    goal_text = str(well.get("goal") or "")
                if isinstance(raw_steps, int) and not isinstance(raw_steps, bool):
                    est_steps = raw_steps

            stride = self._wm_hook.config.macro_stride
            due_for_macro = (
                self._last_macro_turn < 0
                or (self._iteration_count - self._last_macro_turn) >= stride
            )
            if due_for_macro and self._wm_hook.should_plan_macro(
                estimated_steps=est_steps,
                turn_count=self._iteration_count,
            ):
                planned = await self.maybe_plan_macro_subgoals(
                    goal=goal_text or f"room:{self.room}",
                    state=well,
                    estimated_steps=est_steps,
                )
                if planned:
                    self._last_macro_turn = self._iteration_count

            self._wm_hook.after_tool_call(
                state_before=state_before,
                tool_name="draw_well",
                args={"room": self.room},
                state_after=state_after,
                ok=well is not None,
                elapsed_ms=draw_ms,
            )

        self._last_state_hash = state_after

        tick_payload: dict[str, Any] = {
            "agent_name": self.name,
            "session_id": self.session_id,
            "well_ready": well is not None,
            "tier": "host",
        }
        if self._wm_context_hints:
            tick_payload["world_model_warnings"] = list(self._wm_context_hints[-3:])
        if self._macro_subgoals:
            tick_payload["macro_subgoals"] = list(self._macro_subgoals)

        # Emit a tick event
        await self._emit_event(
            "agent_tick",
            pillar=Pillar.ORCHESTRATION,
            payload=tick_payload,
        )

        # Check if there are any new events in the room
        events = await self._fetch_room_events(limit=5)
        if events:
            await self._emit_event(
                "agent_observe",
                pillar=Pillar.CONTEXT,
                payload={
                    "event_count": len(events),
                    "latest_types": [e.get("type") for e in events[:3]],
                }
            )

    async def run(self, interval: float = 5.0) -> None:
        """Run the agent loop.

        Args:
            interval: Seconds between loop iterations
        """
        print(f"[{self.name}] Starting agent loop (actor_id={self.actor_id})")

        _ensure_dirs()
        pid = os.getpid()
        _write_agent_status(self.name, {
            "pid": pid,
            "name": self.name,
            "actor_id": self.actor_id,
            "session_id": self.session_id,
            "started_at": time.time(),
            "room": self.room,
        })

        # Emit session_start to register with the room
        await self._emit_event(
            "session_start",
            pillar=Pillar.ORCHESTRATION,
            payload={
                "agent_name": self.name,
                "session_id": self.session_id,
                "actor_id": self.actor_id,
                "tier": "host",
            }
        )

        print(f"[{self.name}] Registered with room '{self.room}'")
        print(f"[{self.name}] Status file: {STATUS_PATH}")

        iteration = 0
        try:
            while not self.should_stop:
                try:
                    await self._loop_iteration()
                    iteration += 1
                    await asyncio.sleep(interval)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    print(f"[{self.name}] Loop iteration {iteration} failed: {exc}",
                          file=sys.stderr)
                    await asyncio.sleep(interval)
        finally:
            # Emit session_end to deregister
            await self._emit_event(
                "session_end",
                pillar=Pillar.ORCHESTRATION,
                payload={
                    "agent_name": self.name,
                    "session_id": self.session_id,
                    "iterations": iteration,
                    "tier": "host",
                }
            )

            # Cleanup
            self._wm_hook.close(timeout_s=1.0)
            if self._client:
                await self._client.aclose()

            _clear_agent_status(self.name)
            print(f"[{self.name}] Stopped after {iteration} iterations")


async def async_main(
    agent_name: str,
    daemon_url: str = "http://127.0.0.1:8362",
    daemon_token: str = "",
    room: str = "main",
    interval: float = 5.0,
) -> int:
    """Run an agent loop (async entry point).

    Returns 0 on clean exit, non-zero on error.
    """
    loop = AgentLoop(
        name=agent_name,
        daemon_url=daemon_url,
        daemon_token=daemon_token,
        room=room,
    )

    # Install signal handler for graceful shutdown
    def signal_handler(sig: int, frame: Any) -> None:
        print(f"\n[{agent_name}] Received signal {sig}, shutting down gracefully...")
        loop.should_stop = True

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        await loop.run(interval=interval)
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"[{agent_name}] Fatal error: {exc}", file=sys.stderr)
        return 1


def main(
    agent_name: str,
    daemon_url: str = "http://127.0.0.1:8362",
    daemon_token: str = "",
    room: str = "main",
    interval: float = 5.0,
) -> int:
    """Run an agent loop (sync entry point).

    Returns 0 on clean exit, non-zero on error.
    """
    return asyncio.run(async_main(
        agent_name=agent_name,
        daemon_url=daemon_url,
        daemon_token=daemon_token,
        room=room,
        interval=interval,
    ))
