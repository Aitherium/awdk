"""In-process Context Bus, Attention Governor, and headless-safe Hyprland sensor.

Replaces the standalone ``awnix-contextd`` daemon and retires its unauthenticated
loopback TCP listener (``:9447``). Exposed strictly via ``aitherd-user`` over
``$XDG_RUNTIME_DIR/aither/user.sock`` (mode ``0600``, ``SO_PEERCRED`` verified)
and domain-authenticated ``/context/*`` + ``/events`` (requiring
``X-Aither-Local-Token`` on loopback TCP + hard HTTP ``403`` on ANY ``Origin``).

Headless-safe by construction: attaches Hyprland ``socket2`` ONLY when
``$XDG_RUNTIME_DIR/hypr`` exists, so SSH logins and lingering sessions boot with
zero graphical dependencies or error loops.
"""

from __future__ import annotations

import asyncio
import collections
import inspect
import json
import logging
import math
import os
import stat
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Set

logger = logging.getLogger("adk.aitherd.user_context")

#: Legacy TCP port retired by Phase 2 Track B absorption (never bound by aitherd-user).
RETIRED_CONTEXTD_PORT = 9447


def default_runtime_dir() -> Path:
    raw = (os.environ.get("XDG_RUNTIME_DIR") or "").strip()
    if raw:
        return Path(raw)
    return Path(f"/run/user/{os.getuid()}")


def _safe_nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return max(0, value)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _safe_finite_float(value: Any, default: float = 999.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num) or num < 0.0:
        return default
    return num


def validate_context_state_updates(doc: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate and coerce ``POST /context/state`` fields; raises ``ValueError`` on bad types."""
    updates: Dict[str, Any] = {}
    for key in ("active_window", "workspace"):
        if key in doc:
            val = doc[key]
            if not isinstance(val, str) or "\x00" in val or len(val) > 512:
                raise ValueError(f"field {key!r} must be a string (<=512 chars, no NUL)")
            updates[key] = val
    if "fullscreen" in doc:
        val = doc["fullscreen"]
        if isinstance(val, bool):
            updates["fullscreen"] = int(val)
        elif isinstance(val, int) and 0 <= val <= 10:
            updates["fullscreen"] = val
        else:
            raise ValueError("field 'fullscreen' must be an integer 0..10 or boolean")
    for key in ("mic_busy", "audio_busy"):
        if key in doc:
            val = doc[key]
            if not isinstance(val, bool):
                raise ValueError(f"field {key!r} must be a boolean")
            updates[key] = val
    for key in ("focus_dwell_s", "idle_s"):
        if key in doc:
            val = doc[key]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"field {key!r} must be a finite non-negative number")
            fval = float(val)
            if not math.isfinite(fval) or fval < 0.0:
                raise ValueError(f"field {key!r} must be finite and >= 0")
            updates[key] = fval
    return updates


class AttentionGovernor:
    """Calm interrupt policy: never interrupts fullscreen, active mic, or cooldown."""

    def __init__(
        self,
        max_budget: int = 6,
        window_sec: float = 1800.0,
        cooldown_sec: float = 3.0,
    ) -> None:
        self.max_budget = max(1, int(max_budget))
        self.window_sec = float(window_sec)
        self.cooldown_sec = float(cooldown_sec)
        self._interrupt_ts: Deque[float] = collections.deque()
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_sec
        while self._interrupt_ts and self._interrupt_ts[0] < cutoff:
            self._interrupt_ts.popleft()

    def evaluate(
        self,
        ctx: Dict[str, Any],
        *,
        urgency: str = "normal",
        now: Optional[float] = None,
        consume: bool = False,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        urg = str(urgency or "normal").strip().lower()
        with self._lock:
            self._prune(ts)
            remaining = max(0, self.max_budget - len(self._interrupt_ts))

            if urg == "critical":
                if consume:
                    self._interrupt_ts.append(ts)
                    remaining = max(0, self.max_budget - len(self._interrupt_ts))
                return {
                    "ok": True,
                    "can_interrupt": True,
                    "reason": "critical_override",
                    "budget_remaining": remaining,
                    "urgency": urg,
                }

            if _safe_nonneg_int(ctx.get("fullscreen"), default=0) > 0:
                return {
                    "ok": True,
                    "can_interrupt": False,
                    "reason": "fullscreen_active",
                    "budget_remaining": remaining,
                    "urgency": urg,
                }

            if bool(ctx.get("mic_busy")):
                return {
                    "ok": True,
                    "can_interrupt": False,
                    "reason": "mic_or_call_active",
                    "budget_remaining": remaining,
                    "urgency": urg,
                }

            dwell = _safe_finite_float(ctx.get("focus_dwell_s"), default=999.0)
            idle_s = _safe_finite_float(ctx.get("idle_s"), default=999.0)
            if dwell < self.cooldown_sec or idle_s < self.cooldown_sec:
                return {
                    "ok": True,
                    "can_interrupt": False,
                    "reason": "recent_activity_cooldown",
                    "budget_remaining": remaining,
                    "urgency": urg,
                }

            if remaining <= 0:
                return {
                    "ok": True,
                    "can_interrupt": False,
                    "reason": "budget_exhausted",
                    "budget_remaining": 0,
                    "urgency": urg,
                }

            if consume:
                self._interrupt_ts.append(ts)
                remaining = max(0, self.max_budget - len(self._interrupt_ts))

            return {
                "ok": True,
                "can_interrupt": True,
                "reason": "clear",
                "budget_remaining": remaining,
                "urgency": urg,
            }


EventCallback = Callable[[Dict[str, Any]], Any]


class ContextBus:
    """In-process OS context bus + Attention Governor + optional lazy Hyprland sensor."""

    def __init__(
        self,
        runtime_dir: Optional[Path] = None,
        *,
        governor: Optional[AttentionGovernor] = None,
        ring_size: int = 256,
    ) -> None:
        self._runtime_dir = Path(runtime_dir) if runtime_dir is not None else default_runtime_dir()
        self.governor = governor or AttentionGovernor()
        self.started_at = time.time()
        self.hyprland_attached: bool = False
        self.hyprland_socket: Optional[str] = None
        self._hypr_task: Optional[asyncio.Task[None]] = None
        self._state: Dict[str, Any] = {
            "active_window": "",
            "workspace": "",
            "fullscreen": 0,
            "mic_busy": False,
            "audio_busy": False,
            "focus_dwell_s": 999.0,
            "idle_s": 999.0,
            "headless": True,
        }
        self._events: Deque[Dict[str, Any]] = collections.deque(maxlen=max(16, int(ring_size)))
        self._subscribers: Set[asyncio.Queue[Dict[str, Any]]] = set()
        self._callbacks: List[EventCallback] = []
        self._cb_tasks: Set[asyncio.Task[Any]] = set()

    def subscribe_callback(self, callback: EventCallback) -> None:
        """Register an in-process subscriber (sync or async) with zero HTTP polling."""
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    def unsubscribe_callback(self, callback: EventCallback) -> None:
        with suppress(ValueError):
            self._callbacks.remove(callback)

    def subscribe_queue(self, maxsize: int = 64) -> asyncio.Queue[Dict[str, Any]]:
        q: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        self._subscribers.add(q)
        return q

    def unsubscribe_queue(self, q: asyncio.Queue[Dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def update_state(self, **fields: Any) -> Dict[str, Any]:
        for k, v in fields.items():
            self._state[k] = v
        return dict(self._state)

    def evaluate_attention(
        self,
        *,
        urgency: str = "normal",
        now: Optional[float] = None,
        consume: bool = False,
    ) -> Dict[str, Any]:
        return self.governor.evaluate(self._state, urgency=urgency, now=now, consume=consume)

    def discover_hyprland_socket2(self) -> Optional[Path]:
        """Locate ``$XDG_RUNTIME_DIR/hypr/<sig>/.socket2.sock`` ONLY if Hyprland is live."""
        hypr_dir = self._runtime_dir / "hypr"
        if not hypr_dir.is_dir():
            return None
        sig = (os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or "").strip()
        candidates: List[Path] = []
        if sig:
            candidates.append(hypr_dir / sig / ".socket2.sock")
        try:
            for entry in sorted(hypr_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
                if entry.is_dir():
                    candidates.append(entry / ".socket2.sock")
        except OSError:
            return None
        for sock_path in candidates:
            try:
                if stat.S_ISSOCK(sock_path.stat().st_mode):
                    return sock_path
            except OSError:
                continue
        return None

    async def maybe_attach_hyprland(self) -> bool:
        """Lazily attach Hyprland ``socket2`` ONLY when ``$XDG_RUNTIME_DIR/hypr`` exists.

        Idempotent while an active reader task is already running; cleans up
        finished tasks and re-attaches when Hyprland starts later or restarts.
        """
        if self._hypr_task is not None:
            if not self._hypr_task.done():
                return True
            self._hypr_task = None

        sock2 = self.discover_hyprland_socket2()
        if sock2 is None:
            self.hyprland_attached = False
            self.hyprland_socket = None
            self._state["headless"] = True
            return False
        self.hyprland_socket = str(sock2)
        self._state["headless"] = False
        self.hyprland_attached = True
        self._hypr_task = asyncio.create_task(
            self._read_hypr_socket2(sock2),
            name="aitherd-user-hypr-socket2",
        )
        return True

    async def _read_hypr_socket2(self, sock_path: Path) -> None:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(sock_path)),
                timeout=2.0,
            )
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        break
                    text = line.decode("utf-8", errors="replace").strip()
                    if ">>" in text:
                        evt_type, _, payload = text.partition(">>")
                        if evt_type == "activewindow":
                            self._state["active_window"] = payload
                        elif evt_type == "workspace":
                            self._state["workspace"] = payload
                        elif evt_type == "fullscreen":
                            self._state["fullscreen"] = 1 if payload.strip() == "1" else 0
                        self.publish(f"hypr.{evt_type}", {"raw": payload}, source="hyprland")
            finally:
                writer.close()
                with suppress(OSError, asyncio.TimeoutError):
                    await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
        except asyncio.CancelledError:
            raise
        except (OSError, asyncio.TimeoutError) as exc:
            logger.debug("Hyprland socket2 closed: %s", exc)
        finally:
            self.hyprland_attached = False
            self.hyprland_socket = None
            self._state["headless"] = True

    def publish(
        self,
        event_type: str,
        payload: Dict[str, Any],
        *,
        source: str = "user",
    ) -> Dict[str, Any]:
        """Record event, fan out to SSE queues, and dispatch directly to in-process subscribers."""
        evt = {
            "ts": time.time(),
            "type": event_type,
            "source": source,
            "payload": payload,
        }
        self._events.append(evt)
        for q in list(self._subscribers):
            with suppress(asyncio.QueueFull):
                q.put_nowait(evt)
        for cb in list(self._callbacks):
            try:
                res = cb(evt)
                if inspect.isawaitable(res):
                    try:
                        loop = asyncio.get_running_loop()
                        task = loop.create_task(res)
                        self._cb_tasks.add(task)
                        task.add_done_callback(self._cb_tasks.discard)
                    except RuntimeError:
                        # No running loop (sync unit test): close unawaited coroutine cleanly
                        if inspect.iscoroutine(res):
                            res.close()
            except Exception as exc:  # noqa: BLE001 - one subscriber must never break the bus
                logger.debug("ContextBus callback error on %s: %s", event_type, exc)
        return evt

    def snapshot(self) -> Dict[str, Any]:
        attention = self.evaluate_attention(consume=False)
        return {
            "ok": True,
            "uptime_s": round(time.time() - self.started_at, 2),
            "hyprland_attached": self.hyprland_attached,
            "headless": bool(self._state.get("headless", True)),
            "retired_tcp_port": RETIRED_CONTEXTD_PORT,
            "subscribers": len(self._callbacks) + len(self._subscribers),
            "state": dict(self._state),
            "attention": attention,
            "recent_events": list(self._events)[-20:],
        }

    def format_sse_snapshot(self) -> bytes:
        snap = self.snapshot()
        return f"event: context\ndata: {json.dumps(snap, separators=(',', ':'))}\n\n".encode(
            "utf-8"
        )

    async def close(self) -> None:
        if self._hypr_task is not None:
            self._hypr_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._hypr_task
            self._hypr_task = None
        for task in list(self._cb_tasks):
            task.cancel()
        if self._cb_tasks:
            await asyncio.gather(*self._cb_tasks, return_exceptions=True)
        self._cb_tasks.clear()
