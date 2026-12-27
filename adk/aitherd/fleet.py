"""Absorbed fleet placement & endpoint heartbeat modules for ``aitherd host``.

Replaces standalone ``aither-node-agent.service`` and ``aither-endpoint.service``
inside unprivileged ``aitherd-host`` with strict privilege separation:

  * **FleetPlacementModule (``aither-node-agent``):**
    - Completely inert unless ``/etc/aither/placement/agent.env`` exists.
    - Runs poll, heartbeat, and read-only host inventory collection strictly
      inside unprivileged ``aitherd-host``.
    - NEVER opens or reads ``/etc/aither/placement/node.key`` (or any key file).
    - Delegates HMAC request signing, manifest HMAC verification + replay
      protection, convergence, and ``RSU001`` lane restarts exclusively to
      privileged ``aitherd-broker`` over ``/run/aitherd/broker.sock``
      (``fleet.converge`` and ``fleet.restart_lane``).
  * **EndpointHeartbeatModule (``aither-endpoint``):**
    - Runs ``adk node beat`` cadence inside ``aitherd-host`` when enabled and
      NOT airgapped.
  * **Global Airgap Gate + Rollback Bridge Sentinel:**
    - Evaluates ``AWNIX_PROFILE=airgap`` / ``/usr/lib/awnix/profile`` once at
      startup; when airgap is active, BOTH modules are silenced immediately.
    - Writes mode ``0644`` ``/run/aitherd/fleet.active`` atomically on startup
      and unlinks it cleanly on shutdown so legacy units guarded with
      ``ConditionPathExists=!/run/aitherd/fleet.active`` stay skipped while
      preserving 1-release ``bootc rollback`` compatibility.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import ipaddress
import json
import logging
import os
import platform
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from adk.aitherd.broker import (
    DEFAULT_BROKER_SOCK,
    DEFAULT_TOOL_DIRS,
    BrokerClient,
    _is_forbidden_home_path,
    resolve_tool,
)
from adk.aitherd.scheduler import DEFAULT_PROFILE_FILE, detect_airgap

log = logging.getLogger("adk.aitherd.fleet")

DEFAULT_AGENT_ENV = "/etc/aither/placement/agent.env"
DEFAULT_ENDPOINT_ENV = "/etc/awnix/endpoint.env"
DEFAULT_FLEET_ACTIVE_FILE = "/run/aitherd/fleet.active"
DEFAULT_FLEET_INTERVAL_S = 30.0
DEFAULT_ENDPOINT_INTERVAL_S = 60.0

MANIFEST_SCHEMA = "aither-placement/v1"
REPORT_SCHEMA = "aither-placement-report/v1"
PLACEMENT_MODES: Tuple[str, ...] = ("observe", "enforce-absent", "enforce-edge", "enforce")

_FALSE_STRINGS = frozenset({"0", "false", "no", "off", "disabled"})
_HTTP_TIMEOUT_S = 15.0


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_env_file(path: str) -> Dict[str, str]:
    """Parse a systemd-style ``KEY=VALUE`` env file without shell expansion."""
    out: Dict[str, str] = {}
    if not path:
        return out
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def effective_mode(*values: Optional[str]) -> str:
    """Return the weakest placement mode across all provided sources."""
    rank = len(PLACEMENT_MODES) - 1
    for val in values:
        if val is None:
            continue
        clean = str(val).strip().lower()
        rank = min(rank, PLACEMENT_MODES.index(clean) if clean in PLACEMENT_MODES else 0)
    return PLACEMENT_MODES[rank]


def _normalize_arch(machine: str) -> str:
    m = (machine or "").strip().lower()
    if m in ("x86_64", "amd64"):
        return "amd64"
    if m in ("aarch64", "arm64"):
        return "arm64"
    return m or "unknown"


def _read_proc_meminfo_mb(meminfo_path: str = "/proc/meminfo") -> Tuple[int, int]:
    total_kb = 0
    avail_kb = 0
    try:
        text = Path(meminfo_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0, 0
    for line in text.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                total_kb = int(parts[1])
        elif line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                avail_kb = int(parts[1])
    return total_kb // 1024, avail_kb // 1024


def _read_proc_uptime_s(uptime_path: str = "/proc/uptime") -> float:
    try:
        raw = Path(uptime_path).read_text(encoding="utf-8", errors="replace").split()
        if raw:
            return round(float(raw[0]), 2)
    except (OSError, ValueError):
        return 0.0
    return 0.0


def collect_host_inventory(
    *,
    meminfo_path: str = "/proc/meminfo",
    uptime_path: str = "/proc/uptime",
) -> Dict[str, Any]:
    """Collect unprivileged, read-only host inventory for placement reports."""
    mem_total_mb, mem_avail_mb = _read_proc_meminfo_mb(meminfo_path)
    return {
        "hostname": socket.gethostname(),
        "arch": _normalize_arch(platform.machine()),
        "platform": sys.platform,
        "cpu_count": int(os.cpu_count() or 1),
        "mem_total_mb": mem_total_mb,
        "mem_available_mb": mem_avail_mb,
        "uptime_s": _read_proc_uptime_s(uptime_path),
        "collected_at": _now_iso(),
    }


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so signed requests never follow redirects to login pages."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _is_loopback_host(hostname: Optional[str]) -> bool:
    """Return True strictly for loopback hostnames/IPs (``localhost``, ``127/8``, ``::1``)."""
    if not hostname:
        return False
    low = hostname.strip().lower()
    if low == "localhost":
        return True
    try:
        return bool(ipaddress.ip_address(low.split("%", 1)[0]).is_loopback)
    except ValueError:
        return False


def _validate_placement_url(url: str) -> urllib.parse.SplitResult:
    """Validate placement URL scheme: HTTPS anywhere, cleartext HTTP strictly on loopback."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme == "https":
        if not parsed.hostname:
            raise ValueError("placement HTTPS URL is missing a hostname")
        return parsed
    if parsed.scheme == "http":
        if not _is_loopback_host(parsed.hostname):
            raise ValueError(
                f"refusing cleartext http:// placement URL for non-loopback host "
                f"{parsed.hostname!r}"
            )
        return parsed
    raise ValueError(f"unsupported placement URL scheme: {parsed.scheme!r}")


def _validate_ca_file(ca_file: str) -> str:
    """Validate an optional ``AITHER_PLACEMENT_CA_FILE`` path and fail closed on errors."""
    clean = (ca_file or "").strip()
    if not clean:
        return ""
    if _is_forbidden_home_path(clean):
        raise ValueError("refusing placement CA file under /home or /var/home")
    real = os.path.realpath(clean)
    if _is_forbidden_home_path(real):
        raise ValueError("refusing placement CA file resolving under /home or /var/home")
    if not os.path.isfile(real) or not os.access(real, os.R_OK):
        raise ValueError(f"placement CA file is missing or unreadable: {clean}")
    return real


def _build_placement_ssl_context(ca_file: str = "") -> ssl.SSLContext:
    """Create a TLSv1.2+ ``SSLContext``, loading ``AITHER_PLACEMENT_CA_FILE`` when configured."""
    real_ca = _validate_ca_file(ca_file)
    try:
        ctx = (
            ssl.create_default_context(cafile=real_ca)
            if real_ca
            else ssl.create_default_context()
        )
    except (OSError, ssl.SSLError) as exc:
        raise ValueError(f"cannot load placement CA file {ca_file!r}: {exc}") from exc
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _default_http_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: Optional[bytes],
    timeout: float,
    *,
    ca_file: str = "",
) -> Tuple[int, bytes]:
    parsed = _validate_placement_url(url)
    req = urllib.request.Request(
        url,
        data=body,
        headers=dict(headers),
        method=method.upper(),
    )
    handlers: List[Any] = [_NoRedirectHandler()]
    if parsed.scheme == "https":
        handlers.append(urllib.request.HTTPSHandler(context=_build_placement_ssl_context(ca_file)))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)), resp.read(256 * 1024)
    except urllib.error.HTTPError as exc:
        data = b""
        with suppress(OSError):
            data = exc.read(64 * 1024)
        return int(exc.code), data


HttpTransport = Callable[
    [str, str, Mapping[str, str], Optional[bytes], float],
    Tuple[int, bytes],
]


@dataclasses.dataclass(frozen=True)
class FleetPlacementConfig:
    """Non-secret configuration parsed from ``/etc/aither/placement/agent.env``.

    Intentionally NEVER reads or stores ``node.key`` contents; key operations
    are performed exclusively by privileged ``aitherd-broker``.
    """

    node_id: str
    placement_url: str
    mode: str = "observe"
    interval_seconds: float = DEFAULT_FLEET_INTERVAL_S
    pulse_enabled: bool = False
    pulse_url: str = ""
    ca_file: str = ""
    configured_key_ref: str = ""

    @classmethod
    def from_env_file(cls, path: str = DEFAULT_AGENT_ENV) -> Optional["FleetPlacementConfig"]:
        """Load config if ``agent.env`` exists; return ``None`` (inert) when absent."""
        if not path or not os.path.isfile(path):
            return None
        env = parse_env_file(path)
        node_id = (env.get("AITHER_NODE_ID") or f"node-{socket.gethostname()}").strip()
        placement_url = (env.get("AITHER_PLACEMENT_URL") or "").strip().rstrip("/")
        raw_mode = (env.get("AITHER_PLACEMENT_MODE") or "observe").strip().lower()
        mode = raw_mode if raw_mode in PLACEMENT_MODES else "observe"
        raw_interval = (env.get("HEARTBEAT_SECONDS") or "").strip()
        interval = DEFAULT_FLEET_INTERVAL_S
        if raw_interval:
            with suppress(ValueError):
                interval = max(5.0, float(raw_interval))
        raw_pulse = (env.get("AITHER_NODE_PULSE") or "0").strip().lower()
        pulse_enabled = raw_pulse not in _FALSE_STRINGS
        pulse_url = (env.get("FLEET_PULSE_URL") or "").strip().rstrip("/")
        ca_file = (env.get("AITHER_PLACEMENT_CA_FILE") or "").strip()
        # Record the configured key reference purely as metadata; never open/read it here.
        key_ref = (env.get("AITHER_PLACEMENT_KEY_FILE") or "").strip()
        return cls(
            node_id=node_id,
            placement_url=placement_url,
            mode=mode,
            interval_seconds=interval,
            pulse_enabled=pulse_enabled,
            pulse_url=pulse_url,
            ca_file=ca_file,
            configured_key_ref=key_ref,
        )


@dataclasses.dataclass
class FleetPollResult:
    """Outcome of a single ``FleetPlacementModule`` poll/converge cycle."""

    dispatched: bool
    skipped: bool = False
    ok: bool = True
    reason: str = ""
    generation: Optional[int] = None
    effective_mode: str = "observe"
    inventory: Optional[Dict[str, Any]] = None
    broker_response: Optional[Dict[str, Any]] = None
    report_status: Optional[int] = None
    at: str = dataclasses.field(default_factory=_now_iso)


class FleetPlacementModule:
    """Unprivileged ``aither-node-agent`` loop running inside ``aitherd-host``.

    Inert unless ``/etc/aither/placement/agent.env`` exists and host is not in
    airgap mode. Delegates all HMAC signing, manifest HMAC verification,
    convergence, and ``RSU001`` unit restarts to ``aitherd-broker``.
    """

    def __init__(
        self,
        broker_client: Optional[BrokerClient] = None,
        *,
        agent_env_path: str = DEFAULT_AGENT_ENV,
        airgap: bool = False,
        airgap_source: str = "none",
        http_transport: Optional[HttpTransport] = None,
        inventory_collector: Optional[Callable[[], Dict[str, Any]]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.broker = broker_client or BrokerClient()
        self.agent_env_path = agent_env_path
        self.airgap = bool(airgap)
        self.airgap_source = airgap_source
        self._custom_http = http_transport
        self._collect_inventory = inventory_collector or collect_host_inventory
        self._clock = clock
        self._lock = threading.Lock()
        self._last_result: Optional[FleetPollResult] = None
        self._poll_count = 0

    def config(self) -> Optional[FleetPlacementConfig]:
        return FleetPlacementConfig.from_env_file(self.agent_env_path)

    @property
    def active(self) -> bool:
        return (not self.airgap) and (self.config() is not None)

    def _signed_headers(
        self,
        node_id: str,
        method: str,
        url: str,
        body: bytes = b"",
    ) -> Tuple[Optional[Dict[str, str]], str]:
        path = urllib.parse.urlsplit(url).path or "/"
        payload = {
            "op": "sign_request",
            "node_id": node_id,
            "method": method.upper(),
            "path": path,
            "timestamp": int(self._clock()),
            "body_sha256": hashlib.sha256(body or b"").hexdigest(),
        }
        resp = self.broker.call(
            "fleet.converge",
            {},
            stdin=json.dumps(payload, separators=(",", ":")),
        )
        if not resp.get("ok"):
            return None, str(resp.get("detail") or f"broker sign_request failed ({resp})")
        result = resp.get("result") or {}
        headers = result.get("headers") if isinstance(result, dict) else None
        if not isinstance(headers, dict):
            return None, "broker sign_request returned invalid headers"
        return {str(k): str(v) for k, v in headers.items()}, ""

    def restart_lane(self, unit: str) -> Dict[str, Any]:
        """Delegate an ``RSU001``-governed service restart to ``aitherd-broker``."""
        if self.airgap:
            return {
                "ok": False,
                "status": 409,
                "state": "refused",
                "detail": f"refused in airgap mode ({self.airgap_source})",
            }
        return self.broker.call("fleet.restart_lane", {"unit": unit})

    def _send_http(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: Optional[bytes],
        timeout: float,
        *,
        ca_file: str = "",
    ) -> Tuple[int, bytes]:
        if self._custom_http is not None:
            return self._custom_http(method, url, headers, body, timeout)
        return _default_http_transport(method, url, headers, body, timeout, ca_file=ca_file)

    def poll_once(self, *, run_checkin: bool = False) -> FleetPollResult:
        """Run one poll/inventory/broker-verified-converge cycle."""
        if self.airgap:
            res = FleetPollResult(
                dispatched=False,
                skipped=True,
                ok=True,
                reason=f"airgap ({self.airgap_source})",
            )
            with self._lock:
                self._last_result = res
            return res

        cfg = self.config()
        if cfg is None:
            res = FleetPollResult(
                dispatched=False,
                skipped=True,
                ok=True,
                reason="inert: agent.env absent",
            )
            with self._lock:
                self._last_result = res
            return res

        inventory = self._collect_inventory()

        # When no remote placement URL is configured, still collect inventory and
        # optionally delegate a local broker converge checkin.
        if not cfg.placement_url:
            broker_resp: Optional[Dict[str, Any]] = None
            ok = True
            reason = "local-inventory-only"
            if run_checkin:
                broker_resp = self.broker.call("fleet.converge", {})
                ok = bool(broker_resp.get("ok"))
                reason = "broker-checkin" if ok else str(broker_resp.get("detail") or "failed")
            res = FleetPollResult(
                dispatched=bool(run_checkin),
                skipped=not run_checkin,
                ok=ok,
                reason=reason,
                effective_mode=cfg.mode,
                inventory=inventory,
                broker_response=broker_resp,
            )
            with self._lock:
                self._poll_count += 1
                self._last_result = res
            return res

        manifest_url = f"{cfg.placement_url}/manifest"
        try:
            _validate_placement_url(manifest_url)
            if cfg.ca_file:
                _build_placement_ssl_context(cfg.ca_file)
        except ValueError as exc:
            res = FleetPollResult(
                dispatched=False,
                skipped=False,
                ok=False,
                reason=str(exc),
                effective_mode=cfg.mode,
                inventory=inventory,
            )
            with self._lock:
                self._poll_count += 1
                self._last_result = res
            return res

        headers, err = self._signed_headers(cfg.node_id, "GET", manifest_url, b"")
        if headers is None:
            res = FleetPollResult(
                dispatched=True,
                skipped=False,
                ok=False,
                reason=err,
                effective_mode=cfg.mode,
                inventory=inventory,
            )
            with self._lock:
                self._poll_count += 1
                self._last_result = res
            return res

        try:
            http_status, raw_manifest = self._send_http(
                "GET",
                manifest_url,
                headers,
                None,
                _HTTP_TIMEOUT_S,
                ca_file=cfg.ca_file,
            )
        except Exception as exc:  # noqa: BLE001
            res = FleetPollResult(
                dispatched=True,
                skipped=False,
                ok=False,
                reason=f"manifest fetch error: {exc}",
                effective_mode=cfg.mode,
                inventory=inventory,
            )
            with self._lock:
                self._poll_count += 1
                self._last_result = res
            return res

        if http_status != 200:
            res = FleetPollResult(
                dispatched=True,
                skipped=False,
                ok=False,
                reason=f"manifest fetch HTTP {http_status}",
                effective_mode=cfg.mode,
                inventory=inventory,
            )
            with self._lock:
                self._poll_count += 1
                self._last_result = res
            return res

        try:
            manifest = json.loads(raw_manifest.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            res = FleetPollResult(
                dispatched=True,
                skipped=False,
                ok=False,
                reason=f"manifest JSON decode failed: {exc}",
                effective_mode=cfg.mode,
                inventory=inventory,
            )
            with self._lock:
                self._poll_count += 1
                self._last_result = res
            return res

        if not isinstance(manifest, dict):
            res = FleetPollResult(
                dispatched=True,
                skipped=False,
                ok=False,
                reason="manifest payload is not a JSON object",
                effective_mode=cfg.mode,
                inventory=inventory,
            )
            with self._lock:
                self._poll_count += 1
                self._last_result = res
            return res

        # Delegate HMAC verification, replay protection, and convergence to aitherd-broker.
        converge_payload: Dict[str, Any] = {
            "op": "converge",
            "node_id": cfg.node_id,
            "mode": cfg.mode,
            "manifest": manifest,
            "run_checkin": bool(run_checkin),
        }
        broker_resp = self.broker.call(
            "fleet.converge",
            {},
            stdin=json.dumps(converge_payload, separators=(",", ":")),
        )
        broker_ok = bool(broker_resp.get("ok"))
        b_res = broker_resp.get("result") if isinstance(broker_resp.get("result"), dict) else {}
        eff_mode = str(b_res.get("effective_mode") or cfg.mode)
        generation = b_res.get("generation") if isinstance(b_res.get("generation"), int) else None

        # Submit signed heartbeat/inventory report back to placement controller.
        report_status: Optional[int] = None
        report_body = json.dumps(
            {
                "schema": REPORT_SCHEMA,
                "node": cfg.node_id,
                "mode": eff_mode,
                "generation": generation,
                "verified": bool(b_res.get("verified", False)),
                "converged": bool(b_res.get("converged", False)),
                "restarted": list(b_res.get("restarted") or []),
                "inventory": inventory,
                "broker_status": broker_resp.get("status"),
                "at": _now_iso(),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        report_url = f"{cfg.placement_url}/report"
        rep_headers, rep_err = self._signed_headers(cfg.node_id, "POST", report_url, report_body)
        if rep_headers is not None:
            rep_headers["Content-Type"] = "application/json"
            try:
                report_status, _ = self._send_http(
                    "POST",
                    report_url,
                    rep_headers,
                    report_body,
                    _HTTP_TIMEOUT_S,
                    ca_file=cfg.ca_file,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("fleet placement report POST failed: %s", exc)
        elif rep_err:
            log.warning("fleet placement report signing skipped: %s", rep_err)

        res = FleetPollResult(
            dispatched=True,
            skipped=False,
            ok=broker_ok,
            reason="" if broker_ok else str(broker_resp.get("detail") or "broker converge refused"),
            generation=generation,
            effective_mode=eff_mode,
            inventory=inventory,
            broker_response=broker_resp,
            report_status=report_status,
        )
        with self._lock:
            self._poll_count += 1
            self._last_result = res
        return res

    def status(self) -> Dict[str, Any]:
        cfg = self.config()
        with self._lock:
            last = self._last_result
            count = self._poll_count
        return {
            "active": self.active,
            "inert": cfg is None,
            "airgap": self.airgap,
            "agent_env_path": self.agent_env_path,
            "node_id": cfg.node_id if cfg else None,
            "mode": cfg.mode if cfg else None,
            "placement_url_configured": bool(cfg and cfg.placement_url),
            "interval_seconds": cfg.interval_seconds if cfg else DEFAULT_FLEET_INTERVAL_S,
            "poll_count": count,
            "last_ok": last.ok if last else None,
            "last_skipped": last.skipped if last else None,
            "last_reason": last.reason if last else "",
            "last_generation": last.generation if last else None,
            "last_at": last.at if last else None,
        }


@dataclasses.dataclass
class EndpointBeatResult:
    """Outcome of a single ``EndpointHeartbeatModule`` beat."""

    dispatched: bool
    skipped: bool = False
    ok: bool = True
    exit_code: Optional[int] = None
    reason: str = ""
    at: str = dataclasses.field(default_factory=_now_iso)


BeatRunner = Callable[[List[str], Dict[str, str], float], Tuple[int, str, str]]


def _default_beat_runner(
    cmd: List[str],
    env: Dict[str, str],
    timeout: float,
) -> Tuple[int, str, str]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        shell=False,
        check=False,
    )
    return int(proc.returncode), proc.stdout or "", proc.stderr or ""


class EndpointHeartbeatModule:
    """Absorbed ``aither-endpoint`` heartbeat runner inside ``aitherd-host``.

    Runs ``adk node beat`` on a bounded cadence when enabled and NOT airgapped.
    Globally silenced when ``airgap`` is active.
    """

    def __init__(
        self,
        *,
        endpoint_env_path: str = DEFAULT_ENDPOINT_ENV,
        airgap: bool = False,
        airgap_source: str = "none",
        enabled: bool = True,
        interval_seconds: float = DEFAULT_ENDPOINT_INTERVAL_S,
        beat_timeout_seconds: float = 30.0,
        environ: Optional[Mapping[str, str]] = None,
        beat_runner: Optional[BeatRunner] = None,
        adk_bin: Optional[str] = None,
        tool_dirs: Sequence[str] = DEFAULT_TOOL_DIRS,
    ) -> None:
        self.endpoint_env_path = endpoint_env_path
        self.airgap = bool(airgap)
        self.airgap_source = airgap_source
        self._explicit_enabled = bool(enabled)
        self._base_interval = max(5.0, float(interval_seconds))
        self.beat_timeout_seconds = max(5.0, float(beat_timeout_seconds))
        self._environ = dict(os.environ if environ is None else environ)
        self._beat_runner = beat_runner or _default_beat_runner
        self._adk_bin = adk_bin
        self._tool_dirs = tuple(tool_dirs)
        self._lock = threading.Lock()
        self._beat_count = 0
        self._last_result: Optional[EndpointBeatResult] = None

    def _effective_env(self) -> Dict[str, str]:
        file_env = parse_env_file(self.endpoint_env_path)
        merged = {
            "PATH": self._environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONUSERBASE": "/nonexistent",
        }
        for key in ("HOME", "XDG_RUNTIME_DIR", "AITHER_IDP_URL", "AITHER_IDP_BASE_URL"):
            if self._environ.get(key):
                merged[key] = self._environ[key]
        merged.update(file_env)
        for key in ("AITHER_ENDPOINT_ENABLED", "AITHER_ENDPOINT_INTERVAL_S"):
            if key in self._environ:
                merged[key] = self._environ[key]
        return merged

    @property
    def enabled(self) -> bool:
        if self.airgap or not self._explicit_enabled:
            return False
        env = self._effective_env()
        raw = env.get("AITHER_ENDPOINT_ENABLED", "").strip().lower()
        if raw in _FALSE_STRINGS:
            return False
        return True

    @property
    def interval_seconds(self) -> float:
        env = self._effective_env()
        raw = env.get("AITHER_ENDPOINT_INTERVAL_S", "").strip()
        if raw:
            with suppress(ValueError):
                return max(5.0, float(raw))
        return self._base_interval

    def _resolve_adk_cmd(self) -> Optional[List[str]]:
        if self._adk_bin:
            if _is_forbidden_home_path(self._adk_bin):
                return None
            return [self._adk_bin, "node", "beat"]
        found = resolve_tool("adk", self._tool_dirs)
        if found:
            return found + ["node", "beat"]
        return None

    def beat_once(self) -> EndpointBeatResult:
        """Execute a single ``adk node beat`` tick unless airgapped or disabled."""
        if self.airgap:
            res = EndpointBeatResult(
                dispatched=False,
                skipped=True,
                ok=True,
                reason=f"airgap ({self.airgap_source})",
            )
            with self._lock:
                self._last_result = res
            return res

        if not self.enabled:
            res = EndpointBeatResult(
                dispatched=False,
                skipped=True,
                ok=True,
                reason="disabled",
            )
            with self._lock:
                self._last_result = res
            return res

        cmd = self._resolve_adk_cmd()
        if cmd is None:
            res = EndpointBeatResult(
                dispatched=False,
                skipped=True,
                ok=False,
                reason="adk binary not installed",
            )
            with self._lock:
                self._last_result = res
            return res

        env = self._effective_env()
        try:
            rc, _out, err = self._beat_runner(cmd, env, self.beat_timeout_seconds)
            ok = rc == 0
            reason = "ok" if ok else (err.strip()[:200] or f"exit {rc}")
            res = EndpointBeatResult(
                dispatched=True,
                skipped=False,
                ok=ok,
                exit_code=rc,
                reason=reason,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            res = EndpointBeatResult(
                dispatched=True,
                skipped=False,
                ok=False,
                reason=str(exc)[:200],
            )
        with self._lock:
            self._beat_count += 1
            self._last_result = res
        return res

    def status(self) -> Dict[str, Any]:
        with self._lock:
            last = self._last_result
            count = self._beat_count
        return {
            "active": self.enabled,
            "airgap": self.airgap,
            "endpoint_env_path": self.endpoint_env_path,
            "endpoint_env_present": os.path.isfile(self.endpoint_env_path),
            "interval_seconds": self.interval_seconds,
            "beat_count": count,
            "last_ok": last.ok if last else None,
            "last_skipped": last.skipped if last else None,
            "last_exit_code": last.exit_code if last else None,
            "last_reason": last.reason if last else "",
            "last_at": last.at if last else None,
        }


class HostFleetManager:
    """Coordinates absorbed fleet placement + endpoint modules and ``fleet.active``."""

    def __init__(
        self,
        broker_client: Optional[BrokerClient] = None,
        *,
        agent_env_path: str = DEFAULT_AGENT_ENV,
        endpoint_env_path: str = DEFAULT_ENDPOINT_ENV,
        profile_file: str = DEFAULT_PROFILE_FILE,
        active_file: str = DEFAULT_FLEET_ACTIVE_FILE,
        enable_fleet: bool = True,
        enable_endpoint: bool = True,
        environ: Optional[Dict[str, str]] = None,
        http_transport: Optional[HttpTransport] = None,
        beat_runner: Optional[BeatRunner] = None,
        adk_bin: Optional[str] = None,
        tool_dirs: Sequence[str] = DEFAULT_TOOL_DIRS,
        inventory_collector: Optional[Callable[[], Dict[str, Any]]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.broker = broker_client or BrokerClient()
        self.active_file = active_file
        self.enable_fleet = bool(enable_fleet)
        self.enable_endpoint = bool(enable_endpoint)

        # Single airgap check evaluated once at startup; silences BOTH modules.
        self.airgap, self.airgap_source = detect_airgap(
            profile_file=profile_file,
            environ=environ,
        )

        self.placement = FleetPlacementModule(
            self.broker,
            agent_env_path=agent_env_path,
            airgap=self.airgap or (not self.enable_fleet),
            airgap_source=self.airgap_source if self.airgap else "disabled",
            http_transport=http_transport,
            inventory_collector=inventory_collector,
            clock=clock,
        )
        self.endpoint = EndpointHeartbeatModule(
            endpoint_env_path=endpoint_env_path,
            airgap=self.airgap,
            airgap_source=self.airgap_source,
            enabled=self.enable_endpoint,
            environ=environ,
            beat_runner=beat_runner,
            adk_bin=adk_bin,
            tool_dirs=tool_dirs,
        )

        self._stop_event = threading.Event()
        self._threads: List[threading.Thread] = []
        self._running = False
        self._started_at: Optional[str] = None

    @property
    def running(self) -> bool:
        return self._running

    def _write_active_marker(self) -> None:
        if not self.active_file:
            return
        parent = os.path.dirname(self.active_file)
        if parent:
            os.makedirs(parent, mode=0o755, exist_ok=True)
            with suppress(OSError):
                if os.stat(parent).st_uid == os.geteuid():
                    os.chmod(parent, 0o755)
        payload = {
            "active": True,
            "pid": os.getpid(),
            "started_at": self._started_at,
            "airgap": self.airgap,
            "airgap_source": self.airgap_source,
            "placement_active": self.placement.active,
            "endpoint_active": self.endpoint.enabled,
        }
        tmp = f"{self.active_file}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, self.active_file)

    def _remove_active_marker(self) -> None:
        if not self.active_file:
            return
        with suppress(OSError):
            os.unlink(self.active_file)

    def _placement_loop(self) -> None:
        while not self._stop_event.is_set():
            cfg = self.placement.config()
            interval = cfg.interval_seconds if cfg else DEFAULT_FLEET_INTERVAL_S
            if cfg is not None and not self.airgap:
                try:
                    self.placement.poll_once()
                except Exception as exc:  # noqa: BLE001
                    log.warning("fleet placement poll error: %s", exc)
            self._stop_event.wait(interval)

    def _endpoint_loop(self) -> None:
        while not self._stop_event.is_set():
            interval = self.endpoint.interval_seconds
            if self.endpoint.enabled and not self.airgap:
                try:
                    self.endpoint.beat_once()
                except Exception as exc:  # noqa: BLE001
                    log.warning("endpoint heartbeat error: %s", exc)
            self._stop_event.wait(interval)

    def start(self) -> None:
        """Write ``0644`` ``/run/aitherd/fleet.active`` and start active background loops."""
        if self._running:
            return
        self._stop_event.clear()
        self._started_at = _now_iso()
        self._running = True
        self._write_active_marker()

        if self.airgap:
            return

        if self.enable_fleet:
            t_place = threading.Thread(
                target=self._placement_loop,
                name="aitherd-fleet-placement",
                daemon=True,
            )
            t_place.start()
            self._threads.append(t_place)

        if self.enable_endpoint and self.endpoint.enabled:
            t_ep = threading.Thread(
                target=self._endpoint_loop,
                name="aitherd-endpoint-beat",
                daemon=True,
            )
            t_ep.start()
            self._threads.append(t_ep)

    def stop(self) -> None:
        """Stop background loops cleanly and remove ``/run/aitherd/fleet.active``."""
        self._stop_event.set()
        for t in self._threads:
            t.join(timeout=2.0)
        self._threads.clear()
        self._running = False
        self._remove_active_marker()

    def status(self) -> Dict[str, Any]:
        return {
            "active": self._running,
            "airgap": self.airgap,
            "airgap_source": self.airgap_source,
            "active_file": self.active_file,
            "active_file_present": bool(self.active_file and os.path.isfile(self.active_file)),
            "started_at": self._started_at,
            "placement": self.placement.status(),
            "endpoint": self.endpoint.status(),
        }


# --------------------------------------------------------------------------- CLI


def _cmd_fleet_status(args: argparse.Namespace) -> int:
    mgr = HostFleetManager(
        BrokerClient(args.broker_sock),
        agent_env_path=args.agent_env,
        endpoint_env_path=args.endpoint_env,
        profile_file=args.profile_file,
        active_file=args.fleet_active_file,
    )
    st = mgr.status()
    if args.json:
        print(json.dumps(st, indent=2, sort_keys=True))
    else:
        print(f"airgap          {st['airgap']} ({st['airgap_source']})")
        print(f"fleet_active    {st['active_file_present']} ({st['active_file']})")
        p_st = st["placement"]
        print(f"placement       active={p_st['active']} inert={p_st['inert']}")
        print(f"endpoint        active={st['endpoint']['active']}")
    return 0


def _cmd_fleet_poll(args: argparse.Namespace) -> int:
    mgr = HostFleetManager(
        BrokerClient(args.broker_sock),
        agent_env_path=args.agent_env,
        endpoint_env_path=args.endpoint_env,
        profile_file=args.profile_file,
        active_file=args.fleet_active_file,
    )
    res = mgr.placement.poll_once(run_checkin=bool(args.checkin))
    if args.json:
        print(json.dumps(dataclasses.asdict(res), indent=2, sort_keys=True))
    else:
        print(f"ok={res.ok} skipped={res.skipped} mode={res.effective_mode} reason={res.reason}")
    return 0 if res.ok else 1


def _cmd_fleet_beat(args: argparse.Namespace) -> int:
    mgr = HostFleetManager(
        BrokerClient(args.broker_sock),
        agent_env_path=args.agent_env,
        endpoint_env_path=args.endpoint_env,
        profile_file=args.profile_file,
        active_file=args.fleet_active_file,
    )
    res = mgr.endpoint.beat_once()
    if args.json:
        print(json.dumps(dataclasses.asdict(res), indent=2, sort_keys=True))
    else:
        print(f"ok={res.ok} skipped={res.skipped} exit={res.exit_code} reason={res.reason}")
    return 0 if res.ok else 1


def _add_common_fleet_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--broker-sock", default=DEFAULT_BROKER_SOCK)
    parser.add_argument("--agent-env", default=DEFAULT_AGENT_ENV)
    parser.add_argument("--endpoint-env", default=DEFAULT_ENDPOINT_ENV)
    parser.add_argument("--profile-file", default=DEFAULT_PROFILE_FILE)
    parser.add_argument("--fleet-active-file", default=DEFAULT_FLEET_ACTIVE_FILE)
    parser.add_argument("--json", action="store_true")


def register_subcommand(subparsers: Any) -> None:
    """Register the ``fleet`` subcommand group on ``aitherd``."""
    p = subparsers.add_parser(
        "fleet",
        help="Inspect or trigger absorbed fleet placement and endpoint heartbeat modules",
    )
    fsub = p.add_subparsers(dest="fleet_cmd", required=True)

    st_p = fsub.add_parser("status", help="Show fleet placement, endpoint, and airgap status")
    _add_common_fleet_args(st_p)
    st_p.set_defaults(func=_cmd_fleet_status)

    poll_p = fsub.add_parser("poll", help="Run one unprivileged placement poll cycle")
    _add_common_fleet_args(poll_p)
    poll_p.add_argument("--checkin", action="store_true", help="Also run broker checkin")
    poll_p.set_defaults(func=_cmd_fleet_poll)

    beat_p = fsub.add_parser("beat", help="Run one endpoint heartbeat tick")
    _add_common_fleet_args(beat_p)
    beat_p.set_defaults(func=_cmd_fleet_beat)


__all__ = [
    "DEFAULT_AGENT_ENV",
    "DEFAULT_ENDPOINT_ENV",
    "DEFAULT_ENDPOINT_INTERVAL_S",
    "DEFAULT_FLEET_ACTIVE_FILE",
    "DEFAULT_FLEET_INTERVAL_S",
    "EndpointBeatResult",
    "EndpointHeartbeatModule",
    "FleetPlacementConfig",
    "FleetPlacementModule",
    "FleetPollResult",
    "HostFleetManager",
    "MANIFEST_SCHEMA",
    "PLACEMENT_MODES",
    "REPORT_SCHEMA",
    "collect_host_inventory",
    "effective_mode",
    "parse_env_file",
    "register_subcommand",
]
