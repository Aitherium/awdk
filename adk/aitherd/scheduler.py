"""Airgap-aware internal scheduler for ``aitherd host``.

Replaces scattered host timers/path/dispatcher units with one in-process
scheduler that delegates every privileged action to ``aitherd-broker`` over
``/run/aitherd/broker.sock``:
  * Airgap detection: reads ``AWNIX_PROFILE`` and ``/usr/lib/awnix/profile``
    once at startup; when ``airgap`` is active, ALL outbound jobs (periodic,
    one-shot, inotify-triggered, and D-Bus-triggered) are globally disabled
    while offline-safe local jobs (``license.evaluate``) continue to run.
  * Jobs: all 8 legacy host timer jobs (``aither-license``,
    ``aither-license-lifecycle``, ``awnix-update``, ``awpack-sync``,
    ``awnix-mesh``, ``awnix-reconcile``, ``aither-beacon-refresh``,
    ``aither-spark-selfheal``), ``fleet-converge``, 2 inotify file triggers
    (``/var/lib/aither/license/incoming.lic``,
    ``/var/lib/awnix/mesh/pending.json``), ``login1`` ``PrepareForSleep`` wake
    trigger, NetworkManager connectivity trigger, and one-shot
    ``awnix-tz-auto`` (via ``desktop.timezone`` ``{"timezone": "auto"}``).
  * Non-blocking bounded concurrency: dispatches distinct jobs concurrently
    via a bounded ``ThreadPoolExecutor`` so slow jobs (e.g. ``awpack-sync``
    900s, ``enroll-reconcile`` 1800s) never head-of-line block fast periodic
    jobs (``selfheal-nic`` 30s) or watch triggers.
  * Single-flight & coalescing deduplication: prevents concurrent duplicate
    broker calls for the same job, coalesces rapid burst triggers across
    boot/sleep/NM flaps, and preserves a dirty/trailing-rerun bit for watch
    events so spool writes arriving mid-flight or inside the coalesce window
    are collapsed into one follow-up pass rather than dropped.
  * Boot spool pickup & permission diagnostics: triggers watch jobs on startup
    if a spool file already exists and is non-empty, performs a post-attach
    existence check when a newly created parent directory is watched, and
    distinguishes ``ENOENT`` from ``EACCES``/``EPERM`` (logging once per path
    and exposing ``watch_errors`` in ``status()``).
  * Sentinel: writes ``/run/aitherd/scheduler.active`` (mode ``0644``) on
    startup (activating the 1-release rollback bridge on legacy host units)
    and removes it cleanly on shutdown.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import ctypes.util
import dataclasses
import datetime
import errno
import json
import logging
import os
import re
import select
import struct
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from adk.aitherd.broker import DEFAULT_TOOL_DIRS, BrokerClient, resolve_tool
from adk.aitherd.feeds_policy import (
    DEFAULT_FEEDS_INCOMING_DIR,
    FEED_DOMAINS,
    FEED_REGISTRY,
)

log = logging.getLogger("adk.aitherd.scheduler")

DEFAULT_PROFILE_FILE = "/usr/lib/awnix/profile"
DEFAULT_ACTIVE_FILE = "/run/aitherd/scheduler.active"
DEFAULT_INCOMING_LIC = "/var/lib/aither/license/incoming.lic"
DEFAULT_MESH_PENDING = "/var/lib/awnix/mesh/pending.json"
DEFAULT_TZ_AUTO_DONE = "/var/lib/awnix/tz-auto.done"
DEFAULT_COALESCE_WINDOW_SECONDS = 2.0
DEFAULT_MAX_WORKERS = 4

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
    watch_dir: Optional[str] = None
    watch_suffix: str = ""
    dbus_triggers: Tuple[str, ...] = ()
    oneshot: bool = False
    done_marker: Optional[str] = None
    legacy_unit: str = ""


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
    tz_auto_done_path: str = DEFAULT_TZ_AUTO_DONE,
    feeds_incoming_dir: str = DEFAULT_FEEDS_INCOMING_DIR,
) -> List[ScheduledJob]:
    """Canonical host-plane job set covering all 8 legacy timers, watches,
    wake/NM hooks, fleet-converge, airgap-gated feed syncs, offline ``.feedpack``
    import watch, and one-shot ``awnix-tz-auto``."""
    jobs = [
        ScheduledJob(
            name="update-check",
            verb="update.check",
            interval_seconds=6 * 3600.0,
            outbound=True,
            legacy_unit="awnix-update.timer",
        ),
        ScheduledJob(
            name="license-refresh",
            verb="license.refresh",
            interval_seconds=45 * 60.0,
            outbound=True,
            watch_path=incoming_lic_path,
            legacy_unit="aither-license.timer",
        ),
        ScheduledJob(
            name="license-evaluate",
            verb="license.evaluate",
            interval_seconds=24 * 3600.0,
            outbound=False,
            legacy_unit="aither-license-lifecycle.timer",
        ),
        ScheduledJob(
            name="awpack-sync",
            verb="awpack.sync",
            interval_seconds=15 * 60.0,
            outbound=True,
            dbus_triggers=("login1.resume", "nm.online"),
            legacy_unit="awpack-sync.timer",
        ),
        ScheduledJob(
            name="mesh-retry",
            verb="mesh.retry",
            interval_seconds=10 * 60.0,
            outbound=True,
            watch_path=mesh_pending_path,
            dbus_triggers=("login1.resume", "nm.online"),
            legacy_unit="awnix-mesh.timer",
        ),
        ScheduledJob(
            name="enroll-reconcile",
            verb="enroll.reconcile",
            interval_seconds=15 * 60.0,
            outbound=True,
            dbus_triggers=("nm.online",),
            legacy_unit="awnix-reconcile.timer",
        ),
        ScheduledJob(
            name="beacon-refresh",
            verb="beacon.refresh",
            interval_seconds=15 * 60.0,
            outbound=True,
            legacy_unit="aither-beacon-refresh.timer",
        ),
        ScheduledJob(
            name="selfheal-nic",
            verb="selfheal.nic_tune",
            interval_seconds=30.0,
            outbound=True,
            legacy_unit="aither-spark-selfheal.timer",
        ),
        ScheduledJob(
            name="fleet-converge",
            verb="fleet.converge",
            interval_seconds=15 * 60.0,
            outbound=True,
            legacy_unit="awnix-fleet-checkin.timer",
        ),
        ScheduledJob(
            name="tz-auto",
            verb="desktop.timezone",
            params={"timezone": "auto"},
            interval_seconds=None,
            outbound=True,
            oneshot=True,
            done_marker=tz_auto_done_path,
            dbus_triggers=("nm.online",),
            legacy_unit="awnix-tz-auto.service",
        ),
    ]
    for domain in FEED_DOMAINS:
        pol = FEED_REGISTRY[domain]
        jobs.append(
            ScheduledJob(
                name=f"feeds-sync-{domain}",
                verb="feeds.sync",
                params={"domain": domain},
                interval_seconds=pol.sync_interval_seconds,
                outbound=True,
            )
        )
    # Offline-safe airgap inotify watcher for signed `.feedpack` drops.
    jobs.append(
        ScheduledJob(
            name="feeds-import-staged",
            verb="feeds.import",
            params={"bundle": "staged"},
            interval_seconds=None,
            outbound=False,
            watch_dir=feeds_incoming_dir,
            watch_suffix=".feedpack",
        )
    )
    return jobs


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

    def watch_dir(self, directory: str) -> Tuple[str, int]:
        """Attach an inotify watch on ``directory``.

        Returns ``(state, errno_val)`` where ``state`` is one of:
        ``"already"``, ``"attached"``, ``"enoent"``, ``"eacces"``, ``"error"``.
        """
        if not self.available or self.fd < 0 or self._libc is None:
            return "error", errno.ENOSYS
        if directory in self._dir_to_wd:
            return "already", 0
        try:
            st = os.stat(directory)
        except FileNotFoundError:
            return "enoent", errno.ENOENT
        except PermissionError as exc:
            return "eacces", exc.errno or errno.EACCES
        except OSError as exc:
            return "error", exc.errno or errno.EIO

        if not os.path.isdir(directory):
            return "enoent", errno.ENOTDIR
        _ = st  # verified accessible directory stat

        ctypes.set_errno(0)
        wd = int(
            self._libc.inotify_add_watch(
                self.fd,
                os.fsencode(directory),
                _IN_CLOSE_WRITE | _IN_MOVED_TO,
            )
        )
        if wd < 0:
            err = ctypes.get_errno() or errno.EIO
            if err in (errno.EACCES, errno.EPERM):
                return "eacces", err
            if err in (errno.ENOENT, errno.ENOTDIR):
                return "enoent", err
            return "error", err

        self._wd_to_dir[wd] = directory
        self._dir_to_wd[directory] = wd
        return "attached", 0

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


_GDBUS_STATE_RE = re.compile(r"StateChanged\s*\(\s*(?:uint32\s+)?(\d+)")
_GDBUS_SLEEP_RE = re.compile(r"PrepareForSleep\s*\(\s*(true|false)\b", re.IGNORECASE)
_BUSCTL_MATCH_SLEEP = (
    "type='signal',interface='org.freedesktop.login1.Manager',member='PrepareForSleep'"
)
_BUSCTL_MATCH_NM = (
    "type='signal',interface='org.freedesktop.NetworkManager',member='StateChanged'"
)


def parse_busctl_monitor_line(line: str) -> Optional[str]:
    """Parse one ``busctl monitor --json=short`` (or plain-text) line.

    Returns ``"resume"`` for ``PrepareForSleep(false)``, ``"online"`` for
    NetworkManager ``StateChanged(>=70)``, or ``None``.
    """
    text = line.strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError:
            return None
        if not isinstance(obj, dict):
            return None
        member = str(obj.get("member") or "")
        payload = obj.get("payload")
        data = payload.get("data") if isinstance(payload, dict) else None
        if member == "PrepareForSleep" and isinstance(data, list) and data:
            if data[0] is False:
                return "resume"
        elif member == "StateChanged" and isinstance(data, list) and data:
            val = data[0]
            if isinstance(val, int) and not isinstance(val, bool) and val >= 70:
                return "online"
        return None

    # Plain-text fallback if busctl omits JSON formatting.
    if "PrepareForSleep" in text and re.search(r"\bfalse\b", text, re.IGNORECASE):
        return "resume"
    m_state = re.search(r"StateChanged.*\b(\d+)\b", text)
    if m_state and int(m_state.group(1)) >= 70:
        return "online"
    return None


def parse_gdbus_monitor_line(line: str) -> Optional[str]:
    """Parse one ``gdbus monitor`` line into ``"resume"``, ``"online"``, or ``None``."""
    text = line.strip()
    if not text:
        return None
    m_sleep = _GDBUS_SLEEP_RE.search(text)
    if m_sleep and m_sleep.group(1).lower() == "false":
        return "resume"
    m_state = _GDBUS_STATE_RE.search(text)
    if m_state and int(m_state.group(1)) >= 70:
        return "online"
    return None


class _DBusHookManager:
    """D-Bus listener for ``login1.PrepareForSleep`` and ``NetworkManager.StateChanged``.

    Tries three backends in priority order:
      1. ``jeepney`` (pure-Python, uses unprivileged ``AddMatch`` on system bus);
      2. ``busctl --system monitor --json=short`` (stdlib subprocess fallback);
      3. ``gdbus monitor --system`` (unprivileged ``AddMatch`` fallback when
         ``busctl monitor`` requires ``BecomeMonitor`` privileges).
    Degrades cleanly to ``"unavailable"`` when no system bus is reachable.
    """

    def __init__(
        self,
        on_resume: Callable[[], None],
        on_network_online: Callable[[], None],
        *,
        tool_dirs: Sequence[str] = DEFAULT_TOOL_DIRS,
        busctl_cmd: Optional[Sequence[str]] = None,
        gdbus_cmd: Optional[Sequence[str]] = None,
        prefer_busctl: bool = False,
    ) -> None:
        self._on_resume = on_resume
        self._on_network_online = on_network_online
        self._tool_dirs = tuple(tool_dirs)
        self._busctl_cmd = list(busctl_cmd) if busctl_cmd is not None else None
        self._gdbus_cmd = list(gdbus_cmd) if gdbus_cmd is not None else None
        self._prefer_busctl = bool(prefer_busctl)
        self.mode: str = "unavailable"
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._procs: List[subprocess.Popen[str]] = []
        self._conn: Any = None

    def _dispatch_signal(self, sig: Optional[str]) -> None:
        if sig == "resume":
            self._on_resume()
        elif sig == "online":
            self._on_network_online()

    def _start_jeepney(self) -> bool:
        try:
            from jeepney import MatchRule, message_bus  # noqa: PLC0415
            from jeepney.io.blocking import open_dbus_connection  # noqa: PLC0415
        except ImportError:
            return False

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
            t = threading.Thread(
                target=self._loop_jeepney, name="aitherd-dbus-jeepney", daemon=True
            )
            t.start()
            self._threads.append(t)
            return True
        except Exception as exc:  # noqa: BLE001
            log.info("D-Bus jeepney backend unavailable: %s", exc)
            return False

    def _spawn_monitor_proc(self, cmd: List[str]) -> Optional[subprocess.Popen[str]]:
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
            )
        except OSError as exc:
            log.info("D-Bus monitor command unavailable (%s): %s", cmd[0], exc)
            return None
        # Give fast-failing commands (e.g., BecomeMonitor EACCES) a brief moment to report exit.
        deadline = time.monotonic() + 0.08
        while time.monotonic() < deadline:
            rc = proc.poll()
            if rc is not None:
                if rc != 0:
                    with suppress(OSError):
                        if proc.stdout:
                            proc.stdout.close()
                    return None
                break
            time.sleep(0.01)
        return proc

    def _read_proc_loop(
        self,
        proc: subprocess.Popen[str],
        parser: Callable[[str], Optional[str]],
    ) -> None:
        stream = proc.stdout
        if stream is None:
            return
        try:
            for raw_line in stream:
                if self._stop.is_set():
                    break
                sig = parser(raw_line)
                if sig is not None:
                    self._dispatch_signal(sig)
        except (OSError, ValueError):
            return

    def _start_busctl(self) -> bool:
        if self._busctl_cmd is not None:
            cmd = list(self._busctl_cmd)
        else:
            found = resolve_tool("busctl", self._tool_dirs)
            if not found:
                return False
            cmd = found + [
                "--system",
                "monitor",
                "--json=short",
                f"--match={_BUSCTL_MATCH_SLEEP}",
                f"--match={_BUSCTL_MATCH_NM}",
            ]
        proc = self._spawn_monitor_proc(cmd)
        if proc is None:
            return False
        self._procs.append(proc)
        self.mode = "busctl"
        t = threading.Thread(
            target=self._read_proc_loop,
            args=(proc, parse_busctl_monitor_line),
            name="aitherd-dbus-busctl",
            daemon=True,
        )
        t.start()
        self._threads.append(t)
        return True

    def _start_gdbus(self) -> bool:
        if self._gdbus_cmd is not None:
            cmds = [list(self._gdbus_cmd)]
        else:
            found = resolve_tool("gdbus", self._tool_dirs)
            if not found:
                return False
            cmds = [
                found
                + [
                    "monitor",
                    "--system",
                    "--dest",
                    "org.freedesktop.login1",
                    "--object-path",
                    "/org/freedesktop/login1",
                ],
                found
                + [
                    "monitor",
                    "--system",
                    "--dest",
                    "org.freedesktop.NetworkManager",
                    "--object-path",
                    "/org/freedesktop/NetworkManager",
                ],
            ]
        started = 0
        for idx, cmd in enumerate(cmds):
            proc = self._spawn_monitor_proc(cmd)
            if proc is None:
                continue
            self._procs.append(proc)
            t = threading.Thread(
                target=self._read_proc_loop,
                args=(proc, parse_gdbus_monitor_line),
                name=f"aitherd-dbus-gdbus-{idx}",
                daemon=True,
            )
            t.start()
            self._threads.append(t)
            started += 1
        if started > 0:
            self.mode = "gdbus"
            return True
        return False

    def start(self) -> str:
        if (
            not self._prefer_busctl
            and self._busctl_cmd is None
            and self._gdbus_cmd is None
            and self._start_jeepney()
        ):
            return self.mode
        if self._gdbus_cmd is None and self._start_busctl():
            return self.mode
        if self._start_gdbus():
            return self.mode
        self.mode = "unavailable"
        return self.mode

    def _loop_jeepney(self) -> None:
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
        for proc in self._procs:
            with suppress(OSError):
                if proc.poll() is None:
                    proc.terminate()
        for proc in self._procs:
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                with suppress(OSError):
                    proc.kill()
                with suppress(OSError, subprocess.SubprocessError):
                    proc.wait(timeout=1.0)
            with suppress(OSError):
                if proc.stdout:
                    proc.stdout.close()
        self._procs.clear()
        for t in self._threads:
            t.join(timeout=2.0)
        self._threads.clear()


def _is_nonempty_file(path: str) -> Tuple[bool, Optional[int]]:
    """Return ``(exists_and_nonempty, permission_errno_or_none)``."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return False, None
    except PermissionError as exc:
        return False, exc.errno or errno.EACCES
    except OSError:
        return False, None
    return (os.path.isfile(path) and st.st_size > 0), None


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
        coalesce_window_seconds: float = DEFAULT_COALESCE_WINDOW_SECONDS,
        max_workers: int = DEFAULT_MAX_WORKERS,
        enable_dbus: bool = True,
        enable_inotify: bool = True,
        dbus_busctl_cmd: Optional[Sequence[str]] = None,
        dbus_gdbus_cmd: Optional[Sequence[str]] = None,
        dbus_prefer_busctl: bool = False,
    ) -> None:
        self.broker = broker_client or BrokerClient()
        self.active_file = active_file
        self.clock = clock
        self.tick_seconds = max(0.05, float(tick_seconds))
        self.coalesce_window_seconds = max(0.0, float(coalesce_window_seconds))
        self.max_workers = max(1, int(max_workers))
        self.enable_dbus = enable_dbus
        self.enable_inotify = enable_inotify
        self._dbus_busctl_cmd = dbus_busctl_cmd
        self._dbus_gdbus_cmd = dbus_gdbus_cmd
        self._dbus_prefer_busctl = bool(dbus_prefer_busctl)

        # Evaluate airgap profile ONCE at startup to globally gate all outbound jobs.
        self.airgap, self.airgap_source = detect_airgap(
            profile_file=profile_file,
            environ=environ,
        )

        job_list = list(default_jobs() if jobs is None else jobs)
        self._jobs: Dict[str, ScheduledJob] = {j.name: j for j in job_list}
        self._last_run: Dict[str, float] = {}
        self._last_dispatched_at: Dict[str, float] = {}
        self._last_result: Dict[str, JobRunResult] = {}
        self._in_flight: Set[str] = set()
        self._queued_jobs: Set[str] = set()
        self._dirty_watch: Dict[str, str] = {}
        self._trailing_timers: Dict[str, threading.Timer] = {}
        self._deduped_counts: Dict[str, int] = {}
        self._oneshot_completed: Set[str] = set()
        self._watch_errors: Dict[str, str] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._threads: List[threading.Thread] = []
        self._executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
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

    def _is_oneshot_done(self, job: ScheduledJob) -> bool:
        if not job.oneshot:
            return False
        if job.name in self._oneshot_completed:
            return True
        if job.done_marker and os.path.exists(job.done_marker):
            self._oneshot_completed.add(job.name)
            return True
        return False

    def _record_watch_eacces(self, path: str, err_no: int) -> None:
        msg = f"EACCES ({os.strerror(err_no)}) watching {path}"
        should_warn = False
        with self._lock:
            if path not in self._watch_errors:
                should_warn = True
            self._watch_errors[path] = msg
        if should_warn:
            log.warning("aitherd scheduler: %s (periodic fallback still active)", msg)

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
                        "oneshot": j.oneshot,
                        "legacy_unit": j.legacy_unit,
                        "enabled": not (self.airgap and j.outbound),
                        "interval_seconds": j.interval_seconds,
                        "watch_path": j.watch_path,
                        "watch_dir": j.watch_dir,
                        "watch_suffix": j.watch_suffix,
                        "dbus_triggers": list(j.dbus_triggers),
                        "in_flight": j.name in self._in_flight,
                        "dirty_watch": j.name in self._dirty_watch,
                        "deduped_count": self._deduped_counts.get(j.name, 0),
                        "last_dispatched": last.dispatched if last else None,
                        "last_skipped": last.skipped if last else None,
                        "last_reason": last.reason if last else "",
                        "last_at": last.at if last else None,
                    }
                )
        return out

    def status(self) -> Dict[str, Any]:
        with self._lock:
            in_flight = sorted(self._in_flight)
            deduped_total = sum(self._deduped_counts.values())
            watch_errors = dict(self._watch_errors)
        return {
            "active": self._running,
            "airgap": self.airgap,
            "airgap_source": self.airgap_source,
            "outbound_enabled": not self.airgap,
            "active_file": self.active_file,
            "started_at": self._started_at,
            "inotify_mode": self._inotify_mode,
            "dbus_mode": self._dbus_mode,
            "coalesce_window_seconds": self.coalesce_window_seconds,
            "max_workers": self.max_workers,
            "in_flight": in_flight,
            "deduped_total": deduped_total,
            "watch_errors": watch_errors,
            "jobs": self.list_jobs(),
        }

    def _schedule_trailing_watch(self, job_name: str, delay_seconds: float, reason: str) -> None:
        """Schedule at most one trailing watch execution after the coalesce window."""
        with self._lock:
            self._dirty_watch[job_name] = reason
            if job_name in self._trailing_timers or self._stop_event.is_set():
                return

            def _fire() -> None:
                with self._lock:
                    self._trailing_timers.pop(job_name, None)
                    dirty_reason = self._dirty_watch.pop(job_name, None)
                    has_exec = self._executor is not None
                if dirty_reason is None or self._stop_event.is_set():
                    return
                if has_exec:
                    self._submit_async(
                        job_name,
                        reason=f"trailing:{dirty_reason}",
                        force=True,
                        is_watch=True,
                    )
                else:
                    self.trigger_job(
                        job_name,
                        reason=f"trailing:{dirty_reason}",
                        force=True,
                        is_watch=True,
                    )

            timer = threading.Timer(max(0.01, delay_seconds), _fire)
            timer.daemon = True
            self._trailing_timers[job_name] = timer
            timer.start()

    def _submit_async(
        self,
        job_name: str,
        *,
        reason: str,
        force: bool = False,
        is_watch: bool = False,
    ) -> None:
        """Non-blocking submission onto the bounded worker pool."""
        if self._stop_event.is_set():
            return
        with self._lock:
            if job_name in self._in_flight:
                if is_watch:
                    self._dirty_watch[job_name] = reason
                self._deduped_counts[job_name] = self._deduped_counts.get(job_name, 0) + 1
                return
            if job_name in self._queued_jobs:
                if is_watch:
                    self._dirty_watch[job_name] = reason
                self._deduped_counts[job_name] = self._deduped_counts.get(job_name, 0) + 1
                return
            executor = self._executor
            if executor is None:
                return
            self._queued_jobs.add(job_name)

        def _runner() -> None:
            with self._lock:
                self._queued_jobs.discard(job_name)
            if self._stop_event.is_set():
                return
            try:
                self.trigger_job(job_name, reason=reason, force=force, is_watch=is_watch)
            except Exception as exc:  # noqa: BLE001
                log.warning("scheduler async job %s failed: %s", job_name, exc)

        try:
            executor.submit(_runner)
        except RuntimeError:
            with self._lock:
                self._queued_jobs.discard(job_name)

    def trigger_job(
        self,
        name: str,
        *,
        reason: str = "manual",
        force: bool = False,
        is_watch: bool = False,
    ) -> JobRunResult:
        """Dispatch a single job to ``aitherd-broker`` with airgap cutoff,
        single-flight + burst-window coalescing, and dirty trailing watch rerun."""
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

        coalesced_res: Optional[JobRunResult] = None
        schedule_trailing = False
        remaining = 0.0
        with self._lock:
            if not force and self._is_oneshot_done(job):
                res = JobRunResult(
                    job=job.name,
                    verb=job.verb,
                    dispatched=False,
                    skipped=True,
                    reason="oneshot:already-done",
                )
                self._last_result[job.name] = res
                return res

            # Single-flight lock: never run two concurrent broker invocations for the same job.
            if job.name in self._in_flight:
                self._deduped_counts[job.name] = self._deduped_counts.get(job.name, 0) + 1
                if is_watch:
                    self._dirty_watch[job.name] = reason
                res = JobRunResult(
                    job=job.name,
                    verb=job.verb,
                    dispatched=False,
                    skipped=True,
                    reason=f"dedup:in-flight ({reason})",
                )
                self._last_result[job.name] = res
                return res

            # Coalescing burst window across rapid boot / sleep-resume / NM-flap storms.
            now = self.clock()
            last_disp = self._last_dispatched_at.get(job.name)
            if (
                not force
                and self.coalesce_window_seconds > 0.0
                and last_disp is not None
                and (now - last_disp) < self.coalesce_window_seconds
            ):
                self._deduped_counts[job.name] = self._deduped_counts.get(job.name, 0) + 1
                remaining = self.coalesce_window_seconds - (now - last_disp)
                coalesced_res = JobRunResult(
                    job=job.name,
                    verb=job.verb,
                    dispatched=False,
                    skipped=True,
                    reason=f"dedup:coalesced ({reason})",
                )
                self._last_result[job.name] = coalesced_res
                schedule_trailing = is_watch
            else:
                self._in_flight.add(job.name)
                self._dirty_watch.pop(job.name, None)

        if coalesced_res is not None:
            if schedule_trailing:
                self._schedule_trailing_watch(job.name, remaining, reason)
            return coalesced_res

        current_reason = reason
        final_res: Optional[JobRunResult] = None
        try:
            while True:
                resp = self.broker.call(job.verb, dict(job.params))
                done_ts = self.clock()
                final_res = JobRunResult(
                    job=job.name,
                    verb=job.verb,
                    dispatched=True,
                    skipped=False,
                    reason=current_reason,
                    response=resp,
                )
                with self._lock:
                    self._last_run[job.name] = done_ts
                    self._last_dispatched_at[job.name] = done_ts
                    self._last_result[job.name] = final_res
                    if job.oneshot and (resp.get("ok") is True or resp.get("available") is False):
                        self._oneshot_completed.add(job.name)
                    # Collapse any burst of mid-flight watch events into one trailing pass
                    # while keeping _in_flight held (strict single-flight).
                    dirty_reason = self._dirty_watch.pop(job.name, None)
                    if dirty_reason is None or self._stop_event.is_set():
                        break
                    current_reason = f"trailing:{dirty_reason}"
            assert final_res is not None
            return final_res
        finally:
            with self._lock:
                self._in_flight.discard(job.name)

    def run_due_jobs(
        self,
        *,
        now: Optional[float] = None,
        async_dispatch: bool = False,
    ) -> List[JobRunResult]:
        """Run (or submit asynchronously) all due periodic jobs and pending one-shots."""
        ts = self.clock() if now is None else now
        results: List[JobRunResult] = []
        for job in list(self._jobs.values()):
            if self.airgap and job.outbound:
                continue
            if job.oneshot:
                with self._lock:
                    already_done = self._is_oneshot_done(job)
                    last_attempt = self._last_run.get(job.name)
                if not already_done and (last_attempt is None or (ts - last_attempt) >= 60.0):
                    if async_dispatch:
                        self._submit_async(job.name, reason="oneshot")
                    else:
                        results.append(self.trigger_job(job.name, reason="oneshot"))
                continue
            if job.interval_seconds is None or job.interval_seconds <= 0:
                continue
            with self._lock:
                last = self._last_run.get(job.name)
            if last is None or (ts - last) >= job.interval_seconds:
                if async_dispatch:
                    self._submit_async(job.name, reason="periodic")
                else:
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

    def _submit_dbus_event(self, event_name: str) -> None:
        """Non-blocking concurrent dispatch for background D-Bus callbacks."""
        for job in list(self._jobs.values()):
            if event_name in job.dbus_triggers:
                self._submit_async(job.name, reason=f"dbus:{event_name}")

    def _trigger_dbus_event(self, event_name: str) -> List[JobRunResult]:
        matching = [j for j in self._jobs.values() if event_name in j.dbus_triggers]
        if len(matching) <= 1:
            return [self.trigger_job(j.name, reason=f"dbus:{event_name}") for j in matching]
        # Dispatch distinct matching jobs concurrently so a slow job never stalls peers.
        workers = min(len(matching), self.max_workers)
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="aitherd-dbus"
        ) as pool:
            futs = [
                pool.submit(self.trigger_job, j.name, reason=f"dbus:{event_name}") for j in matching
            ]
            return [f.result() for f in futs]

    def _write_active_marker(self) -> None:
        if not self.active_file:
            return
        parent = os.path.dirname(self.active_file)
        if parent:
            os.makedirs(parent, mode=0o755, exist_ok=True)
            with suppress(OSError):
                os.chmod(parent, 0o755)
        payload = {
            "active": True,
            "pid": os.getpid(),
            "started_at": self._started_at,
            "airgap": self.airgap,
            "airgap_source": self.airgap_source,
            "outbound_enabled": not self.airgap,
            "inotify_mode": self._inotify_mode,
            "dbus_mode": self._dbus_mode,
            "coalesce_window_seconds": self.coalesce_window_seconds,
            "jobs_enabled": [
                j.name for j in self._jobs.values() if not (self.airgap and j.outbound)
            ],
        }
        tmp = f"{self.active_file}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        # Explicitly chmod 0644 even under UMask=0077 so systemd/NM/diagnostics can read it.
        os.chmod(tmp, 0o644)
        os.replace(tmp, self.active_file)

    def _remove_active_marker(self) -> None:
        if not self.active_file:
            return
        with suppress(OSError):
            os.unlink(self.active_file)

    def _periodic_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_due_jobs(async_dispatch=True)
            except Exception as exc:  # noqa: BLE001
                log.warning("scheduler periodic tick error: %s", exc)
            self._stop_event.wait(self.tick_seconds)

    def _check_existing_spool(
        self,
        norm_path: str,
        jobs_for_path: Sequence[ScheduledJob],
        *,
        reason: str,
    ) -> None:
        """If ``norm_path`` already exists and is non-empty, trigger its watch jobs."""
        exists_nonempty, perm_err = _is_nonempty_file(norm_path)
        if perm_err is not None:
            self._record_watch_eacces(os.path.dirname(norm_path), perm_err)
            return
        if not exists_nonempty:
            return
        with suppress(OSError):
            st = os.stat(norm_path)
            self._mtime_cache[norm_path] = (int(st.st_mtime_ns), int(st.st_size))
        for job in jobs_for_path:
            self._submit_async(job.name, reason=reason, is_watch=True)

    def _check_existing_dir_spool(
        self,
        norm_dir: str,
        jobs_for_dir: Sequence[ScheduledJob],
        *,
        reason: str,
    ) -> None:
        """If ``norm_dir`` already contains matching non-empty files, trigger its jobs."""
        try:
            entries = sorted(os.listdir(norm_dir))
        except FileNotFoundError:
            return
        except PermissionError as exc:
            self._record_watch_eacces(norm_dir, exc.errno or errno.EACCES)
            return
        except OSError:
            return

        for job in jobs_for_dir:
            suffix = job.watch_suffix
            matched_any = False
            for name in entries:
                if name.startswith("."):
                    continue
                if suffix and not name.endswith(suffix):
                    continue
                full = os.path.join(norm_dir, name)
                exists_nonempty, perm_err = _is_nonempty_file(full)
                if perm_err is not None:
                    self._record_watch_eacces(norm_dir, perm_err)
                    continue
                if not exists_nonempty:
                    continue
                with suppress(OSError):
                    st = os.stat(full)
                    self._mtime_cache[full] = (int(st.st_mtime_ns), int(st.st_size))
                matched_any = True
            if matched_any:
                self._submit_async(job.name, reason=reason, is_watch=True)

    def _watch_loop(self) -> None:
        watched: Dict[str, List[ScheduledJob]] = {}
        by_dir: Dict[str, List[str]] = {}
        dir_jobs: Dict[str, List[ScheduledJob]] = {}
        all_watch_dirs: Set[str] = set()

        for job in self._jobs.values():
            if self.airgap and job.outbound:
                continue
            if job.watch_path:
                norm = os.path.normpath(job.watch_path)
                watched.setdefault(norm, []).append(job)
                parent = os.path.dirname(norm)
                by_dir.setdefault(parent, []).append(norm)
                all_watch_dirs.add(parent)
            if job.watch_dir:
                norm_d = os.path.normpath(job.watch_dir)
                dir_jobs.setdefault(norm_d, []).append(job)
                all_watch_dirs.add(norm_d)

        if not watched and not dir_jobs:
            return

        bridge = self._inotify
        eacces_dirs: Set[str] = set()

        # Initial watch attach + boot-time spool pickup (non-empty pre-existing files).
        if bridge is not None and bridge.available:
            for parent in sorted(all_watch_dirs):
                state, err_no = bridge.watch_dir(parent)
                if state == "eacces":
                    eacces_dirs.add(parent)
                    self._record_watch_eacces(parent, err_no)
                    continue
                if state == "attached":
                    for norm in by_dir.get(parent, ()):
                        self._check_existing_spool(norm, watched[norm], reason="boot-spool")
                    if parent in dir_jobs:
                        self._check_existing_dir_spool(
                            parent, dir_jobs[parent], reason="boot-spool"
                        )
        else:
            for norm, jobs_for_path in watched.items():
                self._check_existing_spool(norm, jobs_for_path, reason="boot-spool")
            for norm_d, jobs_for_dir in dir_jobs.items():
                self._check_existing_dir_spool(norm_d, jobs_for_dir, reason="boot-spool")

        while not self._stop_event.is_set():
            if bridge is not None and bridge.available:
                for parent in sorted(all_watch_dirs):
                    if parent in eacces_dirs:
                        continue
                    state, err_no = bridge.watch_dir(parent)
                    if state == "eacces":
                        eacces_dirs.add(parent)
                        self._record_watch_eacces(parent, err_no)
                    elif state == "attached":
                        # Post-attach existence check closes the race where dir + file
                        # were created within a single poll interval.
                        for norm in by_dir.get(parent, ()):
                            self._check_existing_spool(
                                norm, watched[norm], reason="inotify:post-attach"
                            )
                        if parent in dir_jobs:
                            self._check_existing_dir_spool(
                                parent, dir_jobs[parent], reason="inotify:post-attach"
                            )

                for changed_path in bridge.poll_changed_paths(timeout=0.25):
                    norm = os.path.normpath(changed_path)
                    for job in watched.get(norm, ()):
                        self._submit_async(job.name, reason="inotify", is_watch=True)
                    parent_d = os.path.dirname(norm)
                    base_name = os.path.basename(norm)
                    if not base_name.startswith("."):
                        for job in dir_jobs.get(parent_d, ()):
                            if not job.watch_suffix or base_name.endswith(job.watch_suffix):
                                self._submit_async(job.name, reason="inotify", is_watch=True)
            else:
                for norm, jobs_for_path in watched.items():
                    parent = os.path.dirname(norm)
                    if parent in eacces_dirs:
                        continue
                    try:
                        st = os.stat(norm)
                        sig = (int(st.st_mtime_ns), int(st.st_size))
                    except FileNotFoundError:
                        continue
                    except PermissionError as exc:
                        eacces_dirs.add(parent)
                        self._record_watch_eacces(parent, exc.errno or errno.EACCES)
                        continue
                    except OSError:
                        continue
                    prev = self._mtime_cache.get(norm)
                    if prev != sig and sig[1] > 0:
                        self._mtime_cache[norm] = sig
                        for job in jobs_for_path:
                            self._submit_async(job.name, reason="watch-poll", is_watch=True)
                for norm_d, jobs_for_dir in dir_jobs.items():
                    if norm_d in eacces_dirs:
                        continue
                    try:
                        entries = sorted(os.listdir(norm_d))
                    except FileNotFoundError:
                        continue
                    except PermissionError as exc:
                        eacces_dirs.add(norm_d)
                        self._record_watch_eacces(norm_d, exc.errno or errno.EACCES)
                        continue
                    except OSError:
                        continue
                    for job in jobs_for_dir:
                        triggered = False
                        for name in entries:
                            if name.startswith("."):
                                continue
                            if job.watch_suffix and not name.endswith(job.watch_suffix):
                                continue
                            full = os.path.join(norm_d, name)
                            try:
                                st = os.stat(full)
                                sig = (int(st.st_mtime_ns), int(st.st_size))
                            except OSError:
                                continue
                            if self._mtime_cache.get(full) != sig and sig[1] > 0:
                                self._mtime_cache[full] = sig
                                triggered = True
                        if triggered:
                            self._submit_async(job.name, reason="watch-poll", is_watch=True)
                self._stop_event.wait(min(self.tick_seconds, 0.5))

    def start(self) -> None:
        """Start worker pool, periodic, inotify, and D-Bus threads and write active marker."""
        if self._running:
            return
        self._stop_event.clear()
        self._started_at = _now_iso()
        self._running = True
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="aitherd-job",
        )

        # Seed last_run to now so startup does not fire every long-interval job synchronously.
        now = self.clock()
        with self._lock:
            for job in self._jobs.values():
                if not job.oneshot:
                    self._last_run.setdefault(job.name, now)

        has_active_watches = any(
            (j.watch_path or j.watch_dir) and not (self.airgap and j.outbound)
            for j in self._jobs.values()
        )
        if self.enable_inotify and has_active_watches:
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
                on_resume=lambda: self._submit_dbus_event("login1.resume"),
                on_network_online=lambda: self._submit_dbus_event("nm.online"),
                busctl_cmd=self._dbus_busctl_cmd,
                gdbus_cmd=self._dbus_gdbus_cmd,
                prefer_busctl=self._dbus_prefer_busctl,
            )
            self._dbus_mode = self._dbus.start()
        else:
            self._dbus_mode = "airgap-disabled" if self.airgap else "disabled"

        pt = threading.Thread(target=self._periodic_loop, name="aitherd-periodic", daemon=True)
        pt.start()
        self._threads.append(pt)

        self._write_active_marker()

    def stop(self) -> None:
        """Stop all scheduler threads, cancel pending timers, shut down pool, and remove marker."""
        self._stop_event.set()
        with self._lock:
            timers = list(self._trailing_timers.values())
            self._trailing_timers.clear()
            self._dirty_watch.clear()
        for tmr in timers:
            tmr.cancel()

        if self._dbus is not None:
            self._dbus.stop()
            self._dbus = None
        if self._inotify is not None:
            self._inotify.close()
            self._inotify = None
        for t in self._threads:
            t.join(timeout=2.0)
        self._threads.clear()
        if self._executor is not None:
            self._executor.shutdown(wait=True, cancel_futures=True)
            self._executor = None
        self._running = False
        self._remove_active_marker()
