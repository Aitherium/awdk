"""Monotonic 60s ``awrise`` wake-clock inside ``aitherd-user``.

Replaces the 60s Python cold-start ``awrise.timer`` + ``awrise.service`` systemd
pair with an in-process monotonic asyncio clock loop. Due wakes are spawned as
detached child processes (``start_new_session=True``, ``--detach`` preserved,
``AITHER_OFFLINE=1`` respected, ``PYTHONUSERBASE=/nonexistent``) so slow wakes
never block the ``aitherd-user`` event loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger("adk.aitherd.user_awrise")

DEFAULT_TICK_INTERVAL_S = 60.0


@dataclass
class WakeSpec:
    """One scheduled wake job evaluated by :class:`AwriseClock`."""

    name: str
    argv: Tuple[str, ...]
    interval_s: float = 60.0
    detach: bool = True
    requires_network: bool = False
    enabled: bool = True
    next_due_monotonic: float = 0.0
    last_run_at: Optional[float] = None
    last_pid: Optional[int] = None
    run_count: int = 0
    env: Dict[str, str] = field(default_factory=dict)


@dataclass
class WakeLaunchRecord:
    """Audit record of a detached wake child spawn."""

    name: str
    pid: int
    argv: Tuple[str, ...]
    detached: bool
    offline: bool
    started_at: float


def _is_offline(env: Optional[Mapping[str, str]] = None) -> bool:
    src = os.environ if env is None else env
    return (src.get("AITHER_OFFLINE") or "").strip().lower() in ("1", "true", "yes", "on")


def default_awrise_bin() -> Optional[str]:
    for cand in (
        os.environ.get("AWRISE_BIN", "").strip(),
        "/usr/bin/awrise",
        "/usr/local/bin/awrise",
        shutil.which("awrise") or "",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


class AwriseClock:
    """Drift-free monotonic wake-clock loop spawning detached wake child processes."""

    def __init__(
        self,
        *,
        tick_interval_s: float = DEFAULT_TICK_INTERVAL_S,
        wakes: Optional[Sequence[WakeSpec]] = None,
        jobs_file: Optional[Path] = None,
        awrise_bin: Optional[str] = None,
        offline: Optional[bool] = None,
        env_base: Optional[Mapping[str, str]] = None,
        on_launch: Optional[Callable[[WakeLaunchRecord], Any]] = None,
    ) -> None:
        self.tick_interval_s = max(0.05, float(tick_interval_s))
        self._wakes: Dict[str, WakeSpec] = {w.name: w for w in (wakes or ())}
        self._jobs_file = Path(jobs_file) if jobs_file is not None else None
        self._awrise_bin = awrise_bin if awrise_bin is not None else default_awrise_bin()
        self._env_base = dict(os.environ if env_base is None else env_base)
        self.offline = _is_offline(self._env_base) if offline is None else bool(offline)
        self._on_launch = on_launch

        self._stop_event = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None
        self._active_procs: Dict[str, asyncio.subprocess.Process] = {}
        self._reap_tasks: List[asyncio.Task[Any]] = []
        self._default_wake: Optional[WakeSpec] = None
        self.launches: List[WakeLaunchRecord] = []
        self.skipped_offline: List[str] = []
        self.tick_count: int = 0
        self.last_tick_monotonic: Optional[float] = None
        self._next_tick_monotonic: Optional[float] = None

    def register_wake(self, spec: WakeSpec) -> None:
        self._wakes[spec.name] = spec

    def _load_jobs_file(self) -> List[WakeSpec]:
        if self._jobs_file is None or not self._jobs_file.is_file():
            return []
        try:
            doc = json.loads(self._jobs_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        items = doc.get("jobs") if isinstance(doc, dict) else (doc if isinstance(doc, list) else [])
        loaded: List[WakeSpec] = []
        for item in items or ():
            if not isinstance(item, dict) or not item.get("name"):
                continue
            raw_argv = item.get("argv")
            if not isinstance(raw_argv, list) or not raw_argv:
                continue
            loaded.append(
                WakeSpec(
                    name=str(item["name"]),
                    argv=tuple(str(x) for x in raw_argv),
                    interval_s=float(item.get("interval_s") or self.tick_interval_s),
                    detach=bool(item.get("detach", True)),
                    requires_network=bool(item.get("requires_network", False)),
                    enabled=bool(item.get("enabled", True)),
                )
            )
        return loaded

    def _effective_wakes(self, now_mono: float) -> List[WakeSpec]:
        for spec in self._load_jobs_file():
            if spec.name not in self._wakes:
                self._wakes[spec.name] = spec

        if self._wakes:
            return list(self._wakes.values())

        # Default fallback: cached so next_due_monotonic / run_count persist across ticks
        if self._awrise_bin:
            if self._default_wake is None:
                self._default_wake = WakeSpec(
                    name="awrise-run-due",
                    argv=(self._awrise_bin, "run-due", "--quiet", "--invoker", "aitherd-user"),
                    interval_s=self.tick_interval_s,
                    detach=True,
                    requires_network=False,
                    next_due_monotonic=0.0,
                )
            return [self._default_wake]
        return []

    def _build_child_argv(self, spec: WakeSpec) -> Tuple[str, ...]:
        argv = list(spec.argv)
        # Preserve `--detach` on awrise wake invocations when requested
        if (
            spec.detach
            and len(argv) >= 2
            and Path(argv[0]).name == "awrise"
            and argv[1] in ("run", "wake")
            and "--detach" not in argv
        ):
            argv.append("--detach")
        return tuple(argv)

    async def _watch_child(self, name: str, proc: asyncio.subprocess.Process) -> None:
        try:
            await proc.wait()
        except asyncio.CancelledError:
            raise
        finally:
            if self._active_procs.get(name) is proc:
                self._active_procs.pop(name, None)

    async def _spawn_detached(self, spec: WakeSpec) -> WakeLaunchRecord:
        argv = self._build_child_argv(spec)
        child_env = dict(self._env_base)
        child_env["PYTHONUSERBASE"] = "/nonexistent"
        child_env["AITHER_OFFLINE"] = "1" if self.offline else "0"
        child_env["AWRISE_INVOKER"] = "aitherd-user"
        child_env["AWRISE_DETACHED"] = "1" if spec.detach else "0"
        child_env.update(spec.env)

        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=child_env,
            start_new_session=bool(spec.detach),
        )
        self._active_procs[spec.name] = proc
        watcher = asyncio.create_task(
            self._watch_child(spec.name, proc),
            name=f"aitherd-user-awrise-reap-{spec.name}",
        )
        self._reap_tasks.append(watcher)
        watcher.add_done_callback(
            lambda t: self._reap_tasks.remove(t) if t in self._reap_tasks else None
        )
        now_wall = time.time()
        spec.last_run_at = now_wall
        spec.last_pid = proc.pid
        spec.run_count += 1
        rec = WakeLaunchRecord(
            name=spec.name,
            pid=int(proc.pid or 0),
            argv=argv,
            detached=bool(spec.detach),
            offline=self.offline,
            started_at=now_wall,
        )
        self.launches.append(rec)
        if self._on_launch is not None:
            try:
                self._on_launch(rec)
            except Exception as exc:  # noqa: BLE001
                logger.debug("awrise on_launch hook failed: %s", exc)
        return rec

    def _reap_finished(self) -> None:
        for name, proc in list(self._active_procs.items()):
            if proc.returncode is not None:
                self._active_procs.pop(name, None)

    async def tick_once(self, *, now_monotonic: Optional[float] = None) -> List[WakeLaunchRecord]:
        """Run one non-blocking wake-clock pass, spawning due wakes as detached children."""
        now_m = time.monotonic() if now_monotonic is None else float(now_monotonic)
        self._reap_finished()
        self.tick_count += 1
        self.last_tick_monotonic = now_m

        launched: List[WakeLaunchRecord] = []
        for spec in self._effective_wakes(now_m):
            if not spec.enabled:
                continue
            if spec.next_due_monotonic > now_m:
                continue
            # Respect AITHER_OFFLINE=1: never spawn network-requiring wakes offline
            if self.offline and spec.requires_network:
                self.skipped_offline.append(spec.name)
                spec.next_due_monotonic = now_m + max(0.05, spec.interval_s)
                continue
            # Single-flight per wake name: never overlap an already-running child
            existing = self._active_procs.get(spec.name)
            if existing is not None and existing.returncode is None:
                continue
            spec.next_due_monotonic = now_m + max(0.05, spec.interval_s)
            try:
                rec = await self._spawn_detached(spec)
                launched.append(rec)
            except OSError as exc:
                logger.debug("awrise wake %s spawn failed: %s", spec.name, exc)
        return launched

    def start(self, *, initial_delay_s: Optional[float] = None) -> None:
        """Start the monotonic wake-clock asyncio loop."""
        self._stop_event.clear()
        if self._task is not None and not self._task.done():
            return
        delay = (
            self.tick_interval_s if initial_delay_s is None else max(0.0, float(initial_delay_s))
        )
        self._next_tick_monotonic = time.monotonic() + delay
        self._task = asyncio.create_task(self._clock_loop(), name="aitherd-user-awrise-clock")

    async def _clock_loop(self) -> None:
        assert self._next_tick_monotonic is not None
        while not self._stop_event.is_set():
            now_m = time.monotonic()
            wait_s = max(0.0, self._next_tick_monotonic - now_m)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_s)
                return
            except asyncio.TimeoutError:
                logger.debug("awrise clock tick due")
            await self.tick_once()
            # Drift-free monotonic advance
            self._next_tick_monotonic += self.tick_interval_s
            now_after = time.monotonic()
            if self._next_tick_monotonic < now_after:
                self._next_tick_monotonic = now_after + self.tick_interval_s

    async def stop(self, *, terminate_children: bool = False) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        for rt in list(self._reap_tasks):
            rt.cancel()
        if self._reap_tasks:
            await asyncio.gather(*self._reap_tasks, return_exceptions=True)
        self._reap_tasks.clear()
        if terminate_children:
            for proc in list(self._active_procs.values()):
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.terminate()
            for proc in list(self._active_procs.values()):
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    with suppress(ProcessLookupError):
                        proc.kill()
            self._active_procs.clear()

    def status(self) -> Dict[str, Any]:
        self._reap_finished()
        return {
            "ok": True,
            "running": self._task is not None and not self._task.done(),
            "tick_interval_s": self.tick_interval_s,
            "tick_count": self.tick_count,
            "offline": self.offline,
            "active_wakes": {
                k: p.pid for k, p in self._active_procs.items() if p.returncode is None
            },
            "total_launches": len(self.launches),
            "skipped_offline_count": len(self.skipped_offline),
        }
