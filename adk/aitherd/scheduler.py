"""Airgap-aware internal scheduler for ``aitherd host``.

Replaces scattered host timers/path/dispatcher units with one in-process
scheduler that delegates every privileged action to ``aitherd-broker`` over
``/run/aitherd/broker.sock``:
  * Airgap detection: reads ``AWNIX_PROFILE`` and ``/usr/lib/awnix/profile``
    once at startup; when ``airgap`` is active, ALL outbound jobs (periodic,
    inotify-triggered, and D-Bus-triggered) are globally disabled.
  * Periodic jobs: monotonic interval tracking.
  * File watches: Linux ``inotify`` via ``ctypes`` (zero external deps,
    watches parent directory for ``IN_CLOSE_WRITE | IN_MOVED_TO`` on
    ``incoming.lic`` and ``pending.json``) with mtime-polling fallback.
  * D-Bus hooks: optional ``login1`` ``PrepareForSleep`` and NetworkManager
    connectivity hooks with graceful degradation when D-Bus bindings or the
    system bus are absent.
  * Sentinel: writes ``/run/aitherd/scheduler.active`` when enabled and removes
    it cleanly on shutdown.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import dataclasses
import datetime
import json
import logging
import os
import select
import struct
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from adk.aitherd.broker import BrokerClient

log = logging.getLogger("adk.aitherd.scheduler")

DEFAULT_PROFILE_FILE = "/usr/lib/awnix/profile"
DEFAULT_ACTIVE_FILE = "/run/aitherd/scheduler.active"
DEFAULT_INCOMING_LIC = "/var/lib/aither/license/incoming.lic"
DEFAULT_MESH_PENDING = "/var/lib/awnix/mesh/pending.json"

# Linux inotify constants
_IN_CLOSE_WRITE = 0x00000008
_IN_MOVED_TO = 0x00000080
_IN_NONBLOCK = 0o0004000
_IN_CLOEXEC = 0o2000000
_INOTIFY_EVENT_HDR = struct.Struct("iIII")


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def detect_airgap(
    *,
    profile_file: str = DEFAULT_PROFILE_FILE,
    environ: Optional[Dict[str, str]] = None,
) -> Tuple[bool, str]:
    """Check ``AWNIX_PROFILE`` env and ``/usr/lib/awnix/profile`` for airgap mode."""
    env = os.environ if environ is None else environ
    env_profile = env.get("AWNIX_PROFILE", "").strip().lower()
    if env_profile == "airgap":
        return True, "env:AWNIX_PROFILE"

    effective_file = env.get("AWNIX_PROFILE_FILE", "").strip() or profile_file
    if effective_file:
        try:
            text = Path(effective_file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            low = line.lower()
            if low == "airgap":
                return True, f"file:{effective_file}"
            if "=" in line:
                k, _, v = line.partition("=")
                if (
                    k.strip().upper() == "AWNIX_PROFILE"
                    and v.strip().strip("\"'").lower() == "airgap"
                ):
                    return True, f"file:{effective_file}"
    return False, "none"


@dataclasses.dataclass(frozen=True)
class ScheduledJob:
    """Declarative definition of a host-plane scheduled job."""

    name: str
    verb: str
    params: Dict[str, str] = dataclasses.field(default_factory=dict)
    interval_seconds: Optional[float] = None
    outbound: bool = True
    watch_path: Optional[str] = None
    dbus_triggers: Tuple[str, ...] = ()


@dataclasses.dataclass
class JobRunResult:
    """Result of evaluating or dispatching a single scheduled job."""

    job: str
    verb: str
    dispatched: bool
    skipped: bool = False
    reason: str = ""
    response: Optional[Dict[str, Any]] = None
    at: str = dataclasses.field(default_factory=_now_iso)


def default_jobs(
    *,
    incoming_lic_path: str = DEFAULT_INCOMING_LIC,
    mesh_pending_path: str = DEFAULT_MESH_PENDING,
) -> List[ScheduledJob]:
    """Canonical host-plane job set (outbound vs offline-safe clearly tagged)."""
    return [
        ScheduledJob(
            name="update-check",
            verb="update.check",
            interval_seconds=6 * 3600.0,
            outbound=True,
        ),
        ScheduledJob(
            name="license-refresh",
            verb="license.refresh",
            interval_seconds=45 * 60.0,
            outbound=True,
            watch_path=incoming_lic_path,
        ),
        ScheduledJob(
            name="license-evaluate",
            verb="license.evaluate",
            interval_seconds=3600.0,
            outbound=False,
        ),
        ScheduledJob(
            name="awpack-sync",
            verb="awpack.sync",
            interval_seconds=30 * 60.0,
            outbound=True,
            dbus_triggers=("login1.resume",),
        ),
        ScheduledJob(
            name="mesh-retry",
            verb="mesh.retry",
            interval_seconds=15 * 60.0,
            outbound=True,
            watch_path=mesh_pending_path,
            dbus_triggers=("login1.resume", "nm.online"),
        ),
        ScheduledJob(
            name="enroll-reconcile",
            verb="enroll.reconcile",
            interval_seconds=15 * 60.0,
            outbound=True,
            dbus_triggers=("nm.online",),
        ),
        ScheduledJob(
            name="beacon-refresh",
            verb="beacon.refresh",
            interval_seconds=10 * 60.0,
            outbound=True,
        ),
        ScheduledJob(
            name="selfheal-nic",
            verb="selfheal.nic_tune",
            interval_seconds=5 * 60.0,
            outbound=True,
        ),
        ScheduledJob(
            name="fleet-converge",
            verb="fleet.converge",
            interval_seconds=15 * 60.0,
            outbound=True,
        ),
    ]


class _InotifyBridge:
    """Minimal ctypes wrapper around Linux inotify (stdlib only)."""

    def __init__(self) -> None:
        self._libc: Any = None
        self.fd: int = -1
        self._wd_to_dir: Dict[int, str] = {}
        self._dir_to_wd: Dict[str, int] = {}
        self.available: bool = False
        self._init_inotify()

    def _init_inotify(self) -> None:
        if not sys.platform.startswith("linux"):
            return
        try:
            libc_name = ctypes.util.find_library("c") or "libc.so.6"
            libc = ctypes.CDLL(libc_name, use_errno=True)
            libc.inotify_init1.argtypes = [ctypes.c_int]
            libc.inotify_init1.restype = ctypes.c_int
            libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            libc.inotify_add_watch.restype = ctypes.c_int
            fd = int(libc.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC))
            if fd < 0:
                return
            self._libc = libc
            self.fd = fd
            self.available = True
        except (OSError, AttributeError):
            self.available = False
            self.fd = -1

    def watch_dir(self, directory: str) -> bool:
        if not self.available or self.fd < 0 or self._libc is None:
            return False
        if directory in self._dir_to_wd:
            return True
        if not os.path.isdir(directory):
            return False
        wd = int(
            self._libc.inotify_add_watch(
                self.fd,
                os.fsencode(directory),
                _IN_CLOSE_WRITE | _IN_MOVED_TO,
            )
        )
        if wd < 0:
            return False
        self._wd_to_dir[wd] = directory
        self._dir_to_wd[directory] = wd
        return True

    def poll_changed_paths(self, timeout: float = 0.25) -> List[str]:
        if not self.available or self.fd < 0:
            return []
        try:
            readable, _, _ = select.select([self.fd], [], [], timeout)
        except (OSError, ValueError):
            return []
        if not readable:
            return []
        try:
            buf = os.read(self.fd, 16384)
        except BlockingIOError:
            return []
        except OSError:
            return []

        changed: List[str] = []
        offset = 0
        hdr_size = _INOTIFY_EVENT_HDR.size
        while offset + hdr_size <= len(buf):
            wd, _mask, _cookie, name_len = _INOTIFY_EVENT_HDR.unpack_from(buf, offset)
            offset += hdr_size
            raw_name = buf[offset : offset + name_len]
            offset += name_len
            name = raw_name.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            parent = self._wd_to_dir.get(wd)
            if parent and name:
                changed.append(os.path.join(parent, name))
        return changed

    def close(self) -> None:
        if self.fd >= 0:
            with suppress(OSError):
                os.close(self.fd)
            self.fd = -1
        self.available = False
        self._wd_to_dir.clear()
        self._dir_to_wd.clear()


class _DBusHookManager:
    """Optional D-Bus listener for login1 PrepareForSleep and NetworkManager.

    Degrades cleanly without error when optional D-Bus libraries or the system
    bus are absent.
    """

    def __init__(
        self,
        on_resume: Callable[[], None],
        on_network_online: Callable[[], None],
    ) -> None:
        self._on_resume = on_resume
        self._on_network_online = on_network_online
        self.mode: str = "unavailable"
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._conn: Any = None

    def start(self) -> str:
        # Try optional jeepney blocking connection to system bus; fall back cleanly if absent.
        try:
            from jeepney import MatchRule, message_bus  # noqa: PLC0415
            from jeepney.io.blocking import open_dbus_connection  # noqa: PLC0415
        except ImportError:
            self.mode = "unavailable"
            return self.mode

        try:
            conn = open_dbus_connection(bus="SYSTEM")
            bus_proxy = message_bus.MessageBus()
            for rule in (
                MatchRule(
                    type="signal",
                    interface="org.freedesktop.login1.Manager",
                    member="PrepareForSleep",
                ),
                MatchRule(
                    type="signal",
                    interface="org.freedesktop.NetworkManager",
                    member="StateChanged",
                ),
            ):
                conn.send_and_get_reply(bus_proxy.AddMatch(rule))
            self._conn = conn
            self.mode = "jeepney"
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
            return self.mode
        except Exception as exc:  # noqa: BLE001
            log.info("D-Bus system hooks unavailable, continuing without them: %s", exc)
            self.mode = "unavailable"
            return self.mode

    def _loop(self) -> None:
        conn = self._conn
        if conn is None:
            return
        while not self._stop.is_set():
            try:
                msg = conn.receive(timeout=1.0)
            except TimeoutError:
                continue
            except Exception:  # noqa: BLE001
                break
            header = getattr(msg, "header", None)
            fields = getattr(header, "fields", {}) if header else {}
            member = fields.get(3, "")
            body = getattr(msg, "body", ())
            if member == "PrepareForSleep" and body and body[0] is False:
                self._on_resume()
            elif member == "StateChanged" and body and int(body[0]) >= 70:
                # NM_STATE_CONNECTED_GLOBAL == 70
                self._on_network_online()

    def stop(self) -> None:
        self._stop.set()
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception as exc:  # noqa: BLE001
                log.debug("error closing D-Bus connection: %s", exc)
            self._conn = None


class HostScheduler:
    """Unified airgap-aware scheduler running inside unprivileged ``aitherd host``."""

    def __init__(
        self,
        broker_client: Optional[BrokerClient] = None,
        *,
        jobs: Optional[Sequence[ScheduledJob]] = None,
        profile_file: str = DEFAULT_PROFILE_FILE,
        active_file: str = DEFAULT_ACTIVE_FILE,
        environ: Optional[Dict[str, str]] = None,
        clock: Callable[[], float] = time.monotonic,
        tick_seconds: float = 1.0,
        enable_dbus: bool = True,
        enable_inotify: bool = True,
    ) -> None:
        self.broker = broker_client or BrokerClient()
        self.active_file = active_file
        self.clock = clock
        self.tick_seconds = max(0.05, float(tick_seconds))
        self.enable_dbus = enable_dbus
        self.enable_inotify = enable_inotify

        # Evaluate airgap profile ONCE at startup to globally gate all outbound jobs.
        self.airgap, self.airgap_source = detect_airgap(
            profile_file=profile_file,
            environ=environ,
        )

        job_list = list(default_jobs() if jobs is None else jobs)
        self._jobs: Dict[str, ScheduledJob] = {j.name: j for j in job_list}
        self._last_run: Dict[str, float] = {}
        self._last_result: Dict[str, JobRunResult] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._threads: List[threading.Thread] = []
        self._inotify: Optional[_InotifyBridge] = None
        self._dbus: Optional[_DBusHookManager] = None
        self._running = False
        self._started_at: Optional[str] = None
        self._inotify_mode = "disabled"
        self._dbus_mode = "disabled"
        self._mtime_cache: Dict[str, Tuple[int, int]] = {}

    @property
    def running(self) -> bool:
        return self._running

    def list_jobs(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        with self._lock:
            for j in self._jobs.values():
                last = self._last_result.get(j.name)
                out.append(
                    {
                        "name": j.name,
                        "verb": j.verb,
                        "outbound": j.outbound,
                        "enabled": not (self.airgap and j.outbound),
                        "interval_seconds": j.interval_seconds,
                        "watch_path": j.watch_path,
                        "dbus_triggers": list(j.dbus_triggers),
                        "last_dispatched": last.dispatched if last else None,
                        "last_skipped": last.skipped if last else None,
                        "last_reason": last.reason if last else "",
                        "last_at": last.at if last else None,
                    }
                )
        return out

    def status(self) -> Dict[str, Any]:
        return {
            "active": self._running,
            "airgap": self.airgap,
            "airgap_source": self.airgap_source,
            "outbound_enabled": not self.airgap,
            "active_file": self.active_file,
            "started_at": self._started_at,
            "inotify_mode": self._inotify_mode,
            "dbus_mode": self._dbus_mode,
            "jobs": self.list_jobs(),
        }

    def trigger_job(self, name: str, *, reason: str = "manual") -> JobRunResult:
        """Dispatch a single job to ``aitherd-broker``, respecting the airgap lock."""
        job = self._jobs.get(name)
        if job is None:
            raise KeyError(f"unknown scheduler job: {name!r}")

        if self.airgap and job.outbound:
            res = JobRunResult(
                job=job.name,
                verb=job.verb,
                dispatched=False,
                skipped=True,
                reason=f"airgap ({self.airgap_source})",
            )
            with self._lock:
                self._last_result[job.name] = res
            return res

        resp = self.broker.call(job.verb, dict(job.params))
        now = self.clock()
        res = JobRunResult(
            job=job.name,
            verb=job.verb,
            dispatched=True,
            skipped=False,
            reason=reason,
            response=resp,
        )
        with self._lock:
            self._last_run[job.name] = now
            self._last_result[job.name] = res
        return res

    def run_due_jobs(self, *, now: Optional[float] = None) -> List[JobRunResult]:
        """Run all periodic jobs whose interval has elapsed."""
        ts = self.clock() if now is None else now
        results: List[JobRunResult] = []
        for job in list(self._jobs.values()):
            if job.interval_seconds is None or job.interval_seconds <= 0:
                continue
            if self.airgap and job.outbound:
                continue
            with self._lock:
                last = self._last_run.get(job.name)
            if last is None or (ts - last) >= job.interval_seconds:
                results.append(self.trigger_job(job.name, reason="periodic"))
        return results

    def on_prepare_for_sleep(self, going_to_sleep: bool) -> List[JobRunResult]:
        """D-Bus ``login1.PrepareForSleep`` hook (triggers on wake when ``False``)."""
        if going_to_sleep:
            return []
        return self._trigger_dbus_event("login1.resume")

    def on_network_connectivity_change(self, online: bool) -> List[JobRunResult]:
        """D-Bus NetworkManager connectivity hook (triggers when transitioning online)."""
        if not online:
            return []
        return self._trigger_dbus_event("nm.online")

    def _trigger_dbus_event(self, event_name: str) -> List[JobRunResult]:
        results: List[JobRunResult] = []
        for job in list(self._jobs.values()):
            if event_name in job.dbus_triggers:
                results.append(self.trigger_job(job.name, reason=f"dbus:{event_name}"))
        return results

    def _write_active_marker(self) -> None:
        if not self.active_file:
            return
        parent = os.path.dirname(self.active_file)
        if parent:
            os.makedirs(parent, mode=0o755, exist_ok=True)
        payload = {
            "active": True,
            "pid": os.getpid(),
            "started_at": self._started_at,
            "airgap": self.airgap,
            "airgap_source": self.airgap_source,
            "outbound_enabled": not self.airgap,
            "inotify_mode": self._inotify_mode,
            "dbus_mode": self._dbus_mode,
            "jobs_enabled": [
                j.name for j in self._jobs.values() if not (self.airgap and j.outbound)
            ],
        }
        tmp = f"{self.active_file}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, self.active_file)

    def _remove_active_marker(self) -> None:
        if not self.active_file:
            return
        with suppress(OSError):
            os.unlink(self.active_file)

    def _periodic_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_due_jobs()
            except Exception as exc:  # noqa: BLE001
                log.warning("scheduler periodic tick error: %s", exc)
            self._stop_event.wait(self.tick_seconds)

    def _watch_loop(self) -> None:
        watched: Dict[str, List[ScheduledJob]] = {}
        for job in self._jobs.values():
            if not job.watch_path:
                continue
            if self.airgap and job.outbound:
                continue
            norm = os.path.normpath(job.watch_path)
            watched.setdefault(norm, []).append(job)
            # Record initial mtime so pre-existing files don't storm in poll mode.
            with suppress(OSError):
                st = os.stat(norm)
                self._mtime_cache[norm] = (int(st.st_mtime_ns), int(st.st_size))

        if not watched:
            return

        bridge = self._inotify
        while not self._stop_event.is_set():
            if bridge is not None and bridge.available:
                for path in watched:
                    bridge.watch_dir(os.path.dirname(path))
                for changed_path in bridge.poll_changed_paths(timeout=0.25):
                    norm = os.path.normpath(changed_path)
                    for job in watched.get(norm, ()):
                        self.trigger_job(job.name, reason="inotify")
            else:
                # Polling fallback when inotify is unavailable.
                for norm, jobs_for_path in watched.items():
                    try:
                        st = os.stat(norm)
                        sig = (int(st.st_mtime_ns), int(st.st_size))
                    except OSError:
                        continue
                    prev = self._mtime_cache.get(norm)
                    if prev != sig and sig[1] > 0:
                        self._mtime_cache[norm] = sig
                        for job in jobs_for_path:
                            self.trigger_job(job.name, reason="watch-poll")
                self._stop_event.wait(min(self.tick_seconds, 0.5))

    def start(self) -> None:
        """Start periodic, inotify, and optional D-Bus threads and write active marker."""
        if self._running:
            return
        self._stop_event.clear()
        self._started_at = _now_iso()
        self._running = True

        # Seed last_run to now so startup does not fire every long-interval job synchronously.
        now = self.clock()
        with self._lock:
            for job in self._jobs.values():
                self._last_run.setdefault(job.name, now)

        if self.enable_inotify and not (
            self.airgap and all(j.outbound for j in self._jobs.values() if j.watch_path)
        ):
            bridge = _InotifyBridge()
            self._inotify = bridge
            self._inotify_mode = "inotify" if bridge.available else "poll-fallback"
            wt = threading.Thread(target=self._watch_loop, name="aitherd-watch", daemon=True)
            wt.start()
            self._threads.append(wt)
        else:
            self._inotify_mode = "airgap-disabled" if self.airgap else "disabled"

        if self.enable_dbus and not self.airgap:
            self._dbus = _DBusHookManager(
                on_resume=lambda: self.on_prepare_for_sleep(False),
                on_network_online=lambda: self.on_network_connectivity_change(True),
            )
            self._dbus_mode = self._dbus.start()
        else:
            self._dbus_mode = "airgap-disabled" if self.airgap else "disabled"

        pt = threading.Thread(target=self._periodic_loop, name="aitherd-periodic", daemon=True)
        pt.start()
        self._threads.append(pt)

        self._write_active_marker()

    def stop(self) -> None:
        """Stop all scheduler threads and remove ``/run/aitherd/scheduler.active``."""
        self._stop_event.set()
        if self._dbus is not None:
            self._dbus.stop()
            self._dbus = None
        if self._inotify is not None:
            self._inotify.close()
            self._inotify = None
        for t in self._threads:
            t.join(timeout=2.0)
        self._threads.clear()
        self._running = False
        self._remove_active_marker()
