"""``aitherd broker`` -- privileged host control broker over AF_UNIX only.

Security architecture:
  * Transport: socket-activated or direct ``AF_UNIX`` ``SOCK_STREAM`` at
    ``/run/aitherd/broker.sock`` (mode ``0660``, ``root:aitherd``). Zero TCP/UDP
    sockets are ever created.
  * Framing: newline-delimited JSON (NDJSON), hard-capped at 64 KiB per request.
  * Authentication: kernel ``SO_PEERCRED`` on every accepted connection; fails
    closed unless ``peer.uid == 0`` or ``peer.uid == uid("aitherd")`` (or an
    explicit test allowlist).
  * Execution: exact 34-verb literal ``argv`` allowlist with ``shell=False``,
    scrubbed ``child_env()``, zero ``/home/*`` or ``/var/home/*`` lookups,
    secrets accepted exclusively via ``stdin`` pipe and scrubbed from all
    responses and append-only audit logs (``/var/log/awnix/broker-audit.jsonl``).
  * Desktop UX forwarding: ``desktop.ux_forward`` resolves the active graphical
    seat via ``systemd-logind`` (never scanning ``/home/*``), validates the
    action enum ``{scroll, voice, posture, display}``, and drops privileges via
    ``setpriv --reuid=<uid> --regid=<gid> --clear-groups`` before connecting to
    ``/run/user/<uid>/aither/user.sock`` ``POST /desktop-ux/<action>``.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import errno
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

from adk.aitherd.feeds_policy import (
    DEFAULT_FEEDS_INCOMING_DIR,
    DEFAULT_FEEDS_PUBKEY_FILE,
    DEFAULT_FEEDS_STAGED_DIR,
    DEFAULT_FEEDS_STATE_FILE,
    FEED_DOMAINS,
    FeedpackVerificationError,
    import_incoming_feedpacks,
    verify_and_import_feedpack,
)
from adk.restartable_units import UNIT_RE, restartable_units

log = logging.getLogger("adk.aitherd.broker")

DEFAULT_BROKER_SOCK = "/run/aitherd/broker.sock"
DEFAULT_AUDIT_LOG = "/var/log/awnix/broker-audit.jsonl"
DEFAULT_LOCK_PATH = "/usr/share/awnix/components.lock.json"
DEFAULT_RESTARTABLE_UNITS = "/etc/aither/restartable-units"
DEFAULT_PLACEMENT_DIR = "/etc/aither/placement"
DEFAULT_PLACEMENT_KEY = "/etc/aither/placement/node.key"
DEFAULT_PLACEMENT_STATE = "/var/lib/aitherd/placement-state.json"
PLACEMENT_SCHEMA = "aither-placement/v1"
PLACEMENT_MODES: Tuple[str, ...] = ("observe", "enforce-absent", "enforce-edge", "enforce")
PLACEMENT_SIGN_ROUTES: Dict[str, Tuple[str, ...]] = {
    "GET": ("/manifest", "/bundle", "/secrets"),
    "POST": ("/report", "/heartbeat"),
}
PLACEMENT_TIMESTAMP_SKEW_S = 300
PLACEMENT_OPS: FrozenSet[str] = frozenset({"sign_request", "verify_manifest", "converge"})
DEFAULT_TOOL_DIRS: Tuple[str, ...] = (
    "/usr/libexec/awnix",
    "/usr/local/bin",
    "/usr/bin",
    "/usr/sbin",
)

MAX_FRAME_BYTES = 64 * 1024
MAX_LICENSE_BYTES = 16 * 1024
MAX_STDIN_JSON_BYTES = 32 * 1024
REQUEST_READ_TIMEOUT = 15.0
STDOUT_TAIL_LIMIT = 4000
SD_LISTEN_FDS_START = 3

# Hardened regex validators -- every user value fills at most one whole argv element.
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
STEP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MESH_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{16,4096}$")
MEDIA_ROOTS: Tuple[str, ...] = ("/run/media/", "/var/mnt/", "/media/")
MEDIA_PATH_RE = re.compile(r"^/[A-Za-z0-9._/@+-]{1,1024}$")
LICENSE_RE = re.compile(r"^AITHER1\.[A-Za-z0-9_-]+={0,2}\.[A-Za-z0-9_-]+={0,2}$")
EULA_DECISION_RE = re.compile(r"^(?:decline|accept:[0-9a-f]{64})$")
TZ_RE = re.compile(r"^[A-Za-z0-9_+][A-Za-z0-9_+.-]*(?:/[A-Za-z0-9_+][A-Za-z0-9_+.-]*){0,2}$")
NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
HEX_64_RE = re.compile(r"^[0-9a-f]{64}$")
PLACEMENT_PATH_RE = re.compile(r"^/[A-Za-z0-9._/@:-]{0,512}$")
SHELL_META_RE = re.compile(r"[;&|`$()<>\\\"'*?\[\]{}~!\x00-\x1f\x7f]")

_SENSITIVE_PARAM_KEYS: FrozenSet[str] = frozenset(
    {
        "token",
        "secret",
        "password",
        "passwd",
        "license",
        "key",
        "credential",
        "auth",
        "bearer",
        "cookie",
        "stdin",
        "payload",
    }
)

DESKTOP_UX_ACTIONS: Tuple[str, ...] = ("scroll", "voice", "posture", "display")
SELFHEAL_UNITS: Tuple[str, ...] = (
    "aither-headscale.service",
    "aither-headscale-caddy.service",
    "tailscaled.service",
)

# Defense-in-depth RSU001 deny list: never remotely restartable even if misconfigured on disk.
NEVER_RESTARTABLE_UNITS: FrozenSet[str] = frozenset(
    {
        "aitherd-broker.service",
        "aitherd-broker.socket",
        "aitherd-host.service",
        "aitherd-core.service",
        "aitherd-agent.service",
        "aitherd-console-tls-init.service",
        "aither-secrets.service",
        "aither-tunnel.service",
        "sshd.service",
        "dbus-broker.service",
        "systemd-journald.service",
        "NetworkManager.service",
    }
)

# Literal read-status argv map selected strictly by enum key (zero user interpolation).
READ_STATUS_SECTIONS: Dict[str, Tuple[str, ...]] = {
    "license": ("aitheros", "status", "--json"),
    "updates": ("awnix-update", "status", "--json"),
    "components": ("awnix-component", "list", "--json"),
    "endpoints": ("awnix-endpoints", "show", "--json"),
    "setup": ("awnix-setup", "--status", "--json"),
    "mesh": ("awnix-mesh", "status", "--json"),
    "renewal": ("awnix-renewal", "status", "--json"),
    "offline-update": ("awnix-offline-update", "status", "--json"),
    "eula": ("aither-eula", "status", "--json"),
    "fleet": ("awnix-fleet", "status", "--json"),
}

# Exact 34-verb literal argv allowlist.
BROKER_VERBS: Dict[str, Dict[str, Any]] = {
    # 1-7: update.*
    "update.check": {
        "argv": ("awnix-update", "check"),
        "timeout": 900,
    },
    "update.apply": {
        "argv": ("awnix-update", "apply"),
        "detached": True,
        "timeout": 60,
    },
    "update.rollback": {
        "argv": ("awnix-update", "rollback"),
        "detached": True,
        "timeout": 60,
    },
    "update.channel": {
        "argv": ("awnix-update", "channel", "{channel}"),
        "params": {"channel": ("enum", ("stable", "beta"))},
        "timeout": 60,
    },
    "update.auto_apply": {
        "argv": ("awnix-update", "auto-apply", "{value}"),
        "params": {"value": ("enum", ("on", "off"))},
        "timeout": 60,
    },
    "update.offline_scan": {
        "argv": ("awnix-offline-update", "scan", "--json"),
        "timeout": 300,
    },
    "update.offline_stage": {
        "argv": ("awnix-offline-update", "stage", "{bundle}", "--json"),
        "params": {"bundle": ("media-path",)},
        "timeout": 1800,
    },
    # 8-10: license.*
    "license.import": {
        "argv": ("aitheros", "license", "import", "-", "--json"),
        "stdin_kind": "license",
        "stdin_required": True,
        "secret_stdin": True,
        "timeout": 120,
    },
    "license.refresh": {
        "argv": ("aitheros", "license", "refresh", "--json"),
        "timeout": 120,
    },
    "license.evaluate": {
        "argv": ("awnix-renewal", "evaluate"),
        "timeout": 60,
    },
    # 11-13: component.*
    "component.install": {
        "argv": ("awnix-component", "install", "{id}", "--json"),
        "params": {"id": ("component",)},
        "timeout": 1800,
    },
    "component.remove": {
        "argv": ("awnix-component", "remove", "{id}", "--json"),
        "params": {"id": ("component",)},
        "timeout": 600,
    },
    "component.rollback": {
        "argv": ("awnix-component", "rollback", "{id}", "--json"),
        "params": {"id": ("component",)},
        "timeout": 600,
    },
    # 14: awpack.sync
    "awpack.sync": {
        "argv": ("awpack-sync", "sync"),
        "timeout": 900,
    },
    # 15-17: mesh.*
    "mesh.join": {
        "argv": ("awnix-mesh", "join", "-"),
        "stdin_kind": "mesh-token",
        "stdin_required": True,
        "secret_stdin": True,
        "timeout": 180,
    },
    "mesh.leave": {
        "argv": ("awnix-mesh", "leave"),
        "timeout": 120,
    },
    "mesh.retry": {
        "argv": ("awnix-mesh", "retry", "--quiet"),
        "timeout": 180,
    },
    # 18-20: enroll / beacon / endpoints
    "enroll.reconcile": {
        "argv": ("awnix-enroll", "reconcile", "--quiet", "--auto"),
        "timeout": 1800,
    },
    "beacon.refresh": {
        "argv": ("adk", "awconnect", "beacon", "enable"),
        "timeout": 60,
    },
    "endpoints.probe": {
        "argv": ("awnix-endpoints", "probe", "--json"),
        "timeout": 120,
    },
    # 21-22: setup.*
    "setup.rerun": {
        "argv": ("awnix-setup", "--reset", "--yes"),
        "timeout": 60,
    },
    "setup.apply_step": {
        "argv": ("awnix-setup", "--apply-step", "{step_id}", "--stdin-json"),
        "params": {"step_id": ("setup-step",)},
        "stdin_kind": "json-object",
        "stdin_required": False,
        "secret_stdin": True,
        "timeout": 120,
    },
    # 23: eula.accept
    "eula.accept": {
        "argv": ("aither-eula", "accept", "{decision}"),
        "params": {"decision": ("eula-decision",)},
        "timeout": 60,
    },
    # 24-25: console.*
    "console.prepare_net": {
        "argv": ("awnix-console", "prepare"),
        "timeout": 60,
    },
    "console.refresh_issue": {
        "argv": ("awnix-console-issue.sh",),
        "timeout": 30,
    },
    # 26-27: selfheal.*
    "selfheal.nic_tune": {
        "argv": ("aither-spark-selfheal", "--nic-only"),
        "timeout": 60,
    },
    "selfheal.restart_service": {
        "argv": ("systemctl", "restart", "{unit}"),
        "params": {"unit": ("enum", SELFHEAL_UNITS)},
        "timeout": 60,
    },
    # 28-29: fleet.*
    "fleet.restart_lane": {
        "argv": ("systemctl", "restart", "{unit}"),
        "params": {"unit": ("restartable-unit",)},
        "timeout": 60,
    },
    "fleet.converge": {
        "special": "fleet-converge",
        "stdin_kind": "json-object",
        "stdin_required": False,
        "secret_stdin": True,
        "timeout": 300,
    },
    # 30: desktop.timezone
    "desktop.timezone": {
        "special": "desktop-timezone",
        "params": {"timezone": ("timezone",)},
        "timeout": 60,
    },
    # 31: read.status
    "read.status": {
        "special": "read-status",
        "params": {"section": ("enum", tuple(sorted(READ_STATUS_SECTIONS)))},
        "timeout": 60,
    },
    # 32: desktop.ux_forward
    "desktop.ux_forward": {
        "special": "desktop-ux-forward",
        "params": {"action": ("enum", DESKTOP_UX_ACTIONS)},
        "stdin_kind": "json-object",
        "stdin_required": False,
        "secret_stdin": True,
        "timeout": 30,
    },
    # 33-34: feeds.*
    "feeds.sync": {
        "argv": ("awnix-feeds", "sync", "{domain}", "--json"),
        "params": {"domain": ("enum", FEED_DOMAINS)},
        "timeout": 300,
    },
    "feeds.import": {
        "special": "feeds-import",
        "params": {"bundle": ("feeds-bundle",)},
        "timeout": 120,
    },
}

assert len(BROKER_VERBS) == 34, f"expected 34 broker verbs, got {len(BROKER_VERBS)}"

EXIT_STATUS_MAP: Dict[int, Tuple[int, str]] = {
    0: (200, "ok"),
    1: (409, "refused"),
    2: (503, "unavailable"),
    3: (402, "not-entitled"),
}

_REDACT_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AITHER1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+"), "AITHER1.<redacted>"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,})"), "<redacted-token>"),
    (re.compile(r"(x-access-token:)[^\s\"']+"), r"\1<redacted>"),
    (re.compile(r"(Authorization:\s*Bearer\s+)[^\s\"']+", re.IGNORECASE), r"\1<redacted>"),
    (
        re.compile(
            r"(\"(?:token|auth|password|secret|license|key|credential|bearer|cookie)\"\s*:\s*\")[^\"]*",
            re.IGNORECASE,
        ),
        r"\1<redacted>",
    ),
)

_FORBIDDEN_TOOL_PREFIXES: Tuple[str, ...] = ("/home/", "/var/home/")


class BrokerValidationError(Exception):
    """Raised when a broker request fails schema or policy validation."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclasses.dataclass(frozen=True)
class PeerCred:
    pid: int
    uid: int
    gid: int


@dataclasses.dataclass(frozen=True)
class GraphicalSession:
    session_id: str
    uid: int
    gid: int
    user: str
    session_type: str


@dataclasses.dataclass
class BrokerConfig:
    """Configuration for ``BrokerServer`` and ``dispatch_request``."""

    socket_path: str = DEFAULT_BROKER_SOCK
    audit_log_path: str = DEFAULT_AUDIT_LOG
    lock_path: str = DEFAULT_LOCK_PATH
    restartable_units_path: str = DEFAULT_RESTARTABLE_UNITS
    placement_dir: str = DEFAULT_PLACEMENT_DIR
    placement_key_path: str = DEFAULT_PLACEMENT_KEY
    placement_state_path: str = DEFAULT_PLACEMENT_STATE
    placement_cap_path: str = ""
    feeds_incoming_dir: str = DEFAULT_FEEDS_INCOMING_DIR
    feeds_staging_dir: str = DEFAULT_FEEDS_STAGED_DIR
    feeds_pubkey_path: str = DEFAULT_FEEDS_PUBKEY_FILE
    feeds_state_path: str = DEFAULT_FEEDS_STATE_FILE
    feeds_allow_operator_only: bool = False
    tool_dirs: Tuple[str, ...] = DEFAULT_TOOL_DIRS
    allowed_uids: Optional[FrozenSet[int]] = None
    socket_group: str = "aitherd"
    socket_mode: int = 0o660
    max_frame_bytes: int = MAX_FRAME_BYTES
    # Injectable hooks for hermetic testing (production defaults use real OS primitives).
    session_resolver: Optional[Callable[[], Optional[GraphicalSession]]] = None
    ux_socket_template: str = "/run/user/{uid}/aither/user.sock"
    subprocess_runner: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None
    clock: Optional[Callable[[], float]] = None


def _is_sensitive_key(key: str) -> bool:
    low = key.strip().lower()
    if low in _SENSITIVE_PARAM_KEYS:
        return True
    return any(tok in low for tok in _SENSITIVE_PARAM_KEYS)


def _collect_json_secrets(obj: Any, out: List[str], *, sensitive_ctx: bool = False) -> None:
    """Recursively collect string secrets from nested JSON dicts/lists for redaction."""
    if isinstance(obj, str):
        s = obj.strip()
        min_len = 3 if sensitive_ctx else 6
        if len(s) >= min_len:
            out.append(s)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            child_sensitive = sensitive_ctx or (isinstance(k, str) and _is_sensitive_key(k))
            _collect_json_secrets(v, out, sensitive_ctx=child_sensitive)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _collect_json_secrets(item, out, sensitive_ctx=sensitive_ctx)


def redact(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub known secret shapes and any explicit secret values from text."""
    out = text
    # Sort longest-first so shorter substrings don't prevent full-secret replacement.
    unique_secrets = sorted(
        {s for s in extra_secrets if s and len(s) >= 3},
        key=len,
        reverse=True,
    )
    for secret in unique_secrets:
        out = out.replace(secret, "<redacted>")
    for rx, repl in _REDACT_PATTERNS:
        out = rx.sub(repl, out)
    return out


def child_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Return a minimal scrubbed environment for privileged child commands."""
    env: Dict[str, str] = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": "/root",
        "PYTHONUSERBASE": "/nonexistent",
        "PYTHONDONTWRITEBYTECODE": "1",
        "AWNIX_CALLER": "aitherd-broker",
    }
    if extra:
        for k, v in extra.items():
            if k in ("LD_PRELOAD", "LD_LIBRARY_PATH", "PYTHONPATH"):
                continue
            env[k] = v
    return env


def unprivileged_child_env(uid: int) -> Dict[str, str]:
    """Return a scrubbed environment for ``setpriv`` desktop UX forwarder."""
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": "/nonexistent",
        "PYTHONUSERBASE": "/nonexistent",
        "PYTHONDONTWRITEBYTECODE": "1",
        "XDG_RUNTIME_DIR": f"/run/user/{int(uid)}",
        "AWNIX_CALLER": "aitherd-broker-ux",
    }


def _is_forbidden_home_path(path: str) -> bool:
    norm = os.path.normpath(path)
    real = os.path.realpath(path)
    for candidate in (norm, real):
        for prefix in _FORBIDDEN_TOOL_PREFIXES:
            root = prefix.rstrip("/")
            if candidate == root or candidate.startswith(prefix):
                return True
    return False


def resolve_tool(name: str, dirs: Sequence[str]) -> Optional[List[str]]:
    """Resolve an allowlisted executable from system directories only.

    Never resolves binaries located under ``/home/*`` or ``/var/home/*``.
    """
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    for d in dirs:
        if not d or _is_forbidden_home_path(d):
            continue
        candidate = os.path.join(d, name)
        if _is_forbidden_home_path(candidate):
            continue
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return [candidate]
    return None


def default_allowed_uids() -> FrozenSet[int]:
    """Allowed peer UIDs: root (0) and the ``aitherd`` system account if present."""
    uids = {0}
    with suppress(ImportError, KeyError):
        import pwd  # noqa: PLC0415

        uids.add(int(pwd.getpwnam("aitherd").pw_uid))
    return frozenset(uids)


def get_peer_credentials(conn: socket.socket) -> PeerCred:
    """Query Linux kernel ``SO_PEERCRED`` for a connected AF_UNIX peer.

    Fails closed with ``PermissionError`` if credentials cannot be verified.
    """
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is None:
        raise PermissionError("SO_PEERCRED not supported on this platform")
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
        pid, uid, gid = struct.unpack("3i", raw)
    except OSError as exc:
        raise PermissionError(f"SO_PEERCRED lookup failed: {exc}") from exc
    if uid < 0 or gid < 0:
        raise PermissionError("SO_PEERCRED returned invalid credentials")
    return PeerCred(pid=int(pid), uid=int(uid), gid=int(gid))


def _load_lock_component_ids(lock_path: str) -> Optional[FrozenSet[str]]:
    try:
        with open(lock_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    comps = data.get("components") if isinstance(data, dict) else None
    if not isinstance(comps, list):
        return None
    return frozenset(c["id"] for c in comps if isinstance(c, dict) and isinstance(c.get("id"), str))


def _reject_shell_metachars(name: str, value: str) -> None:
    if SHELL_META_RE.search(value):
        raise BrokerValidationError(422, f"'{name}' contains forbidden characters")


def validate_request(
    verb: str,
    params: Any,
    stdin_data: Any,
    config: BrokerConfig,
) -> Tuple[Dict[str, str], Optional[str]]:
    """Validate verb, params, and stdin against the 34-verb schema."""
    if not isinstance(verb, str) or verb not in BROKER_VERBS:
        raise BrokerValidationError(404, f"unknown broker verb: {verb!r}")

    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise BrokerValidationError(422, "'params' must be a JSON object")

    spec = BROKER_VERBS[verb]
    expected_params: Dict[str, Tuple[Any, ...]] = spec.get("params", {})

    # Reject unknown keys or attempts to smuggle secrets in params instead of stdin.
    extra_keys = sorted(set(params.keys()) - set(expected_params.keys()))
    if extra_keys:
        if spec.get("secret_stdin") and any(
            k in ("license", "token", "secret", "password", "stdin") for k in extra_keys
        ):
            raise BrokerValidationError(
                422,
                f"secrets for '{verb}' must be supplied via 'stdin', never 'params'",
            )
        raise BrokerValidationError(
            422,
            f"unexpected parameter(s) for '{verb}': {', '.join(extra_keys)}",
        )

    validated: Dict[str, str] = {}
    for pname, kind in expected_params.items():
        raw_val = params.get(pname)
        if not isinstance(raw_val, str):
            raise BrokerValidationError(422, f"'{pname}' is required and must be a string")
        val = raw_val.strip()
        if not val:
            raise BrokerValidationError(422, f"'{pname}' must not be empty")
        _reject_shell_metachars(pname, raw_val)

        ktype = kind[0]
        if ktype == "enum":
            allowed_vals = kind[1]
            if val not in allowed_vals:
                raise BrokerValidationError(
                    422, f"'{pname}' must be one of {', '.join(allowed_vals)}"
                )
        elif ktype == "component":
            if not ID_RE.match(val):
                raise BrokerValidationError(422, f"'{pname}' is not a valid component id")
            ids = _load_lock_component_ids(config.lock_path)
            if ids is None:
                raise BrokerValidationError(503, "component lock file is unreadable")
            if val not in ids:
                raise BrokerValidationError(422, f"component '{val}' is not in lock file")
        elif ktype == "media-path":
            if ".." in raw_val.split("/") or not MEDIA_PATH_RE.match(raw_val):
                raise BrokerValidationError(422, f"'{pname}' is not a valid removable-media path")
            norm = os.path.normpath(raw_val)
            if not norm.startswith(MEDIA_ROOTS):
                raise BrokerValidationError(
                    422,
                    f"'{pname}' must reside under {', '.join(r.rstrip('/') for r in MEDIA_ROOTS)}",
                )
            real = os.path.realpath(raw_val)
            if real != norm or not real.startswith(MEDIA_ROOTS):
                raise BrokerValidationError(
                    422, f"'{pname}' must not traverse symlinks outside removable media"
                )
            val = norm
        elif ktype == "setup-step":
            if not STEP_ID_RE.match(val):
                raise BrokerValidationError(422, f"'{pname}' is not a valid setup step id")
        elif ktype == "eula-decision":
            if not EULA_DECISION_RE.match(val):
                raise BrokerValidationError(
                    422, f"'{pname}' must be 'decline' or 'accept:<64-hex-sha256>'"
                )
        elif ktype == "restartable-unit":
            if not UNIT_RE.match(val):
                raise BrokerValidationError(
                    422, f"RSU002: '{val}' is not a valid systemd service unit"
                )
            if val in NEVER_RESTARTABLE_UNITS:
                raise BrokerValidationError(
                    403, f"RSU001: unit '{val}' is protected and never restartable"
                )
            allowed_units = restartable_units(Path(config.restartable_units_path))
            if val not in allowed_units:
                raise BrokerValidationError(
                    403,
                    f"RSU001: unit '{val}' is not listed in {config.restartable_units_path}",
                )
        elif ktype == "feeds-bundle":
            if val == "staged":
                validated[pname] = "staged"
                continue
            if ".." in raw_val.split("/") or not MEDIA_PATH_RE.match(raw_val):
                raise BrokerValidationError(422, f"'{pname}' is not a valid feedpack bundle path")
            if not raw_val.endswith(".feedpack"):
                raise BrokerValidationError(422, f"'{pname}' must have a .feedpack suffix")
            if _is_forbidden_home_path(raw_val) or _is_forbidden_home_path(
                config.feeds_incoming_dir
            ):
                raise BrokerValidationError(
                    403, f"'{pname}' refuses paths under /home or /var/home"
                )
            norm_root = os.path.normpath(config.feeds_incoming_dir)
            norm = os.path.normpath(raw_val)
            if not norm.startswith(norm_root + os.sep):
                raise BrokerValidationError(
                    403,
                    f"'{pname}' must reside inside {config.feeds_incoming_dir}",
                )
            rel_parts = os.path.relpath(norm, norm_root).split(os.sep)
            cursor = norm_root
            for part in rel_parts:
                cursor = os.path.join(cursor, part)
                if os.path.islink(cursor):
                    raise BrokerValidationError(
                        403,
                        f"'{pname}' refuses symlinks inside {config.feeds_incoming_dir}",
                    )
            real_root = os.path.realpath(norm_root)
            real = os.path.realpath(norm)
            if not real.startswith(real_root + os.sep) or _is_forbidden_home_path(real):
                raise BrokerValidationError(
                    403,
                    f"'{pname}' escapes {config.feeds_incoming_dir}",
                )
            val = real
        elif ktype == "timezone":
            if val == "auto":
                validated[pname] = "auto"
                continue
            if ".." in val or not TZ_RE.match(val):
                raise BrokerValidationError(422, f"'{pname}' is not a valid IANA timezone")
            try:
                from zoneinfo import ZoneInfo, ZoneInfoNotFoundError  # noqa: PLC0415
            except ModuleNotFoundError:
                log.debug("zoneinfo unavailable; skipping IANA lookup for %r", val)
            else:
                try:
                    ZoneInfo(val)
                except ZoneInfoNotFoundError as exc:
                    raise BrokerValidationError(
                        422, f"'{pname}' is not a known IANA timezone"
                    ) from exc
        else:
            raise BrokerValidationError(500, f"unknown validator kind: {ktype}")
        validated[pname] = val

    # Validate stdin.
    stdin_kind = spec.get("stdin_kind")
    stdin_required = bool(spec.get("stdin_required", False))
    validated_stdin: Optional[str] = None

    if stdin_kind is None:
        if stdin_data is not None and stdin_data != "":
            raise BrokerValidationError(422, f"verb '{verb}' does not accept stdin")
    else:
        if stdin_data is None or stdin_data == "":
            if stdin_required:
                raise BrokerValidationError(422, f"verb '{verb}' requires non-empty 'stdin'")
            validated_stdin = "{}" if stdin_kind == "json-object" else None
        else:
            if not isinstance(stdin_data, str):
                raise BrokerValidationError(422, "'stdin' must be a string")
            if "\x00" in stdin_data:
                raise BrokerValidationError(422, "'stdin' must not contain NUL bytes")
            if stdin_kind == "license":
                cleaned = stdin_data.strip()
                if len(cleaned.encode("utf-8")) > MAX_LICENSE_BYTES:
                    raise BrokerValidationError(413, "license envelope exceeds 16 KiB")
                if not LICENSE_RE.match(cleaned):
                    raise BrokerValidationError(
                        422, "invalid AITHER1.<payload>.<signature> license envelope"
                    )
                validated_stdin = cleaned + "\n"
            elif stdin_kind == "mesh-token":
                cleaned = stdin_data.strip()
                if not MESH_TOKEN_RE.match(cleaned):
                    raise BrokerValidationError(422, "invalid mesh enroll token")
                validated_stdin = cleaned + "\n"
            elif stdin_kind == "json-object":
                raw_bytes = stdin_data.encode("utf-8")
                if len(raw_bytes) > MAX_STDIN_JSON_BYTES:
                    raise BrokerValidationError(413, "stdin JSON payload exceeds 32 KiB")
                try:
                    parsed_obj = json.loads(stdin_data)
                except ValueError as exc:
                    raise BrokerValidationError(422, f"stdin must be valid JSON: {exc}") from exc
                if not isinstance(parsed_obj, dict):
                    raise BrokerValidationError(422, "stdin JSON payload must be an object")
                validated_stdin = json.dumps(parsed_obj, separators=(",", ":"))
            else:
                raise BrokerValidationError(500, f"unknown stdin_kind: {stdin_kind}")

    return validated, validated_stdin


def resolve_active_graphical_session(
    tool_dirs: Sequence[str] = DEFAULT_TOOL_DIRS,
    runner: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
) -> Optional[GraphicalSession]:
    """Resolve the active graphical seat UID/GID via ``systemd-logind`` (``loginctl``).

    Never reads ``/home/*`` and never returns UID 0.
    """
    run = runner or subprocess.run
    loginctl = resolve_tool("loginctl", list(tool_dirs) + ["/usr/bin", "/bin"])
    if loginctl is None:
        return None
    try:
        listing = run(
            loginctl + ["list-sessions", "--no-legend"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            env=child_env(),
            shell=False,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listing.returncode != 0:
        return None

    for line in listing.stdout.splitlines():
        parts = line.split()
        if not parts:
            continue
        sid = parts[0].strip()
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$", sid):
            continue
        try:
            detail = run(
                loginctl
                + [
                    "show-session",
                    "-p",
                    "Type",
                    "-p",
                    "State",
                    "-p",
                    "Active",
                    "-p",
                    "User",
                    "-p",
                    "Name",
                    "--",
                    sid,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                env=child_env(),
                shell=False,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if detail.returncode != 0:
            continue
        props: Dict[str, str] = {}
        for pline in detail.stdout.splitlines():
            if "=" in pline:
                k, _, v = pline.partition("=")
                props[k.strip()] = v.strip()
        stype = props.get("Type", "").lower()
        active = props.get("Active", "").lower() == "yes"
        state = props.get("State", "").lower()
        uid_str = props.get("User", "")
        if stype not in ("wayland", "x11") or not (active and state == "active"):
            continue
        if not uid_str.isdigit():
            continue
        uid = int(uid_str)
        if uid <= 0:
            continue
        gid = uid
        username = props.get("Name", "")
        with suppress(ImportError, KeyError):
            import pwd  # noqa: PLC0415

            pw = pwd.getpwuid(uid)
            gid = int(pw.pw_gid)
            username = username or pw.pw_name
        return GraphicalSession(
            session_id=sid,
            uid=uid,
            gid=gid,
            user=username or str(uid),
            session_type=stype,
        )
    return None


def build_ux_forward_argv(
    session: GraphicalSession,
    action: str,
    socket_path: str,
    *,
    setpriv_bin: str = "/usr/bin/setpriv",
    python_bin: Optional[str] = None,
) -> List[str]:
    """Build the privilege-dropped ``setpriv`` argv for ``desktop.ux_forward``."""
    if session.uid <= 0 or session.gid <= 0:
        raise BrokerValidationError(403, "refusing desktop.ux_forward for root/zero uid or gid")
    if action not in DESKTOP_UX_ACTIONS:
        raise BrokerValidationError(422, f"invalid desktop.ux_forward action: {action!r}")
    py = python_bin or sys.executable
    return [
        setpriv_bin,
        f"--reuid={int(session.uid)}",
        f"--regid={int(session.gid)}",
        "--clear-groups",
        py,
        "-m",
        "adk.aitherd.broker",
        "--ux-forward-child",
        "--socket",
        socket_path,
        "--action",
        action,
    ]


class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP/1.1 connection over ``AF_UNIX`` ``SOCK_STREAM`` (zero TCP/UDP)."""

    def __init__(self, unix_socket_path: str, timeout: float = 10.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._unix_socket_path = unix_socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._unix_socket_path)
        self.sock = sock


def run_ux_forward_child(
    socket_path: str,
    action: str,
    payload: Optional[bytes] = None,
    *,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, Any]]:
    """Minimal unprivileged HTTP-over-UDS forwarder to ``/desktop-ux/<action>``."""
    if action not in DESKTOP_UX_ACTIONS:
        return 1, {"ok": False, "error": f"invalid action {action!r}"}
    if payload is None:
        raw = sys.stdin.buffer.read(MAX_FRAME_BYTES + 1)
    else:
        raw = payload
    if len(raw) > MAX_FRAME_BYTES:
        return 1, {"ok": False, "error": "payload exceeds 64 KiB"}
    if not raw.strip():
        raw = b"{}"
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return 1, {"ok": False, "error": f"invalid json payload: {exc}"}
    if not isinstance(parsed, dict):
        return 1, {"ok": False, "error": "payload must be a JSON object"}

    body_bytes = json.dumps(parsed, separators=(",", ":")).encode("utf-8")
    conn = _UnixHTTPConnection(socket_path, timeout=timeout)
    try:
        conn.request(
            "POST",
            f"/desktop-ux/{action}",
            body=body_bytes,
            headers={
                "Host": "localhost",
                "Content-Type": "application/json",
                "Content-Length": str(len(body_bytes)),
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        resp_bytes = resp.read(MAX_FRAME_BYTES)
        try:
            resp_json: Any = json.loads(resp_bytes.decode("utf-8", errors="replace"))
        except ValueError:
            resp_json = {"raw": resp_bytes.decode("utf-8", errors="replace")[:STDOUT_TAIL_LIMIT]}
        if 200 <= resp.status < 300:
            return 0, {"ok": True, "http_status": resp.status, "response": resp_json}
        return 1, {"ok": False, "http_status": resp.status, "response": resp_json}
    except OSError as exc:
        return 2, {"ok": False, "error": f"user socket unavailable: {exc}"}
    finally:
        conn.close()


def append_audit_record(audit_log_path: str, record: Dict[str, Any]) -> None:
    """Append a single redacted JSONL entry to the broker audit log (0600, O_APPEND)."""
    if not audit_log_path:
        return
    try:
        parent = os.path.dirname(audit_log_path)
        if parent:
            os.makedirs(parent, mode=0o750, exist_ok=True)
        line = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(audit_log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError as exc:
        log.warning("broker audit write failed (%s): %s", audit_log_path, exc)


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_json_stdout(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except ValueError:
        last = stripped.rsplit("\n", 1)[-1]
        try:
            return json.loads(last)
        except ValueError:
            return None


_PLACEMENT_STATE_LOCK = threading.Lock()


def _effective_placement_mode(*values: Optional[str]) -> str:
    rank = len(PLACEMENT_MODES) - 1
    for val in values:
        if val is None:
            continue
        clean = str(val).strip().lower()
        rank = min(rank, PLACEMENT_MODES.index(clean) if clean in PLACEMENT_MODES else 0)
    return PLACEMENT_MODES[rank]


def _resolve_confined_placement_path(path: str, root_dir: str) -> str:
    """Resolve a placement file path and refuse home paths or symlink escapes."""
    if not path or not root_dir:
        raise BrokerValidationError(403, "placement path is not configured")
    if _is_forbidden_home_path(path) or _is_forbidden_home_path(root_dir):
        raise BrokerValidationError(403, "refusing placement key/config under /home or /var/home")
    real_root = os.path.realpath(root_dir)
    real_path = os.path.realpath(path)
    if real_path != real_root and not real_path.startswith(real_root + os.sep):
        raise BrokerValidationError(
            403, "placement file escapes configured placement directory"
        )
    return real_path


def _load_placement_key(config: BrokerConfig, secrets_to_scrub: List[str]) -> bytes:
    """Load the host placement HMAC key strictly inside ``aitherd-broker``."""
    real_key = _resolve_confined_placement_path(config.placement_key_path, config.placement_dir)
    if not os.path.isfile(real_key):
        raise BrokerValidationError(503, "placement node key is not provisioned")
    try:
        raw = Path(real_key).read_bytes().strip()
    except OSError as exc:
        raise BrokerValidationError(503, f"placement node key is unreadable: {exc}") from exc
    if len(raw) < 16:
        raise BrokerValidationError(500, "placement node key is empty or too short")
    decoded = raw.decode("utf-8", errors="replace")
    if decoded:
        secrets_to_scrub.append(decoded)
    return raw


def _read_placement_cap_mode(config: BrokerConfig) -> Optional[str]:
    cap_path = config.placement_cap_path or os.path.join(config.placement_dir, "mode.cap")
    if not cap_path or not os.path.exists(cap_path):
        return None
    try:
        real_cap = _resolve_confined_placement_path(cap_path, config.placement_dir)
        text = Path(real_cap).read_text(encoding="utf-8", errors="replace")
    except (BrokerValidationError, OSError):
        return "observe"
    for line in text.splitlines():
        clean = line.strip().lower()
        if clean and not clean.startswith("#"):
            return clean if clean in PLACEMENT_MODES else "observe"
    return None


def _check_replay_floor_unlocked(
    state_path: str,
    generation: int,
    sig_hex: str,
) -> None:
    """Verify monotonic manifest generation against broker-owned replay state (read-only)."""
    if _is_forbidden_home_path(state_path):
        raise BrokerValidationError(403, "refusing placement state under /home or /var/home")
    floor_gen: Optional[int] = None
    floor_sig = ""
    if os.path.isfile(state_path):
        try:
            state = json.loads(Path(state_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BrokerValidationError(
                503, f"placement replay state unreadable: {exc}"
            ) from exc
        if isinstance(state, dict) and isinstance(state.get("floor_generation"), int):
            floor_gen = int(state["floor_generation"])
            floor_sig = str(state.get("floor_sig") or "")

    if floor_gen is not None:
        if generation < floor_gen:
            raise BrokerValidationError(
                403,
                f"manifest generation {generation} rejected (replay floor is {floor_gen})",
            )
        if (
            generation == floor_gen
            and floor_sig
            and not hmac.compare_digest(floor_sig.lower(), sig_hex.lower())
        ):
            raise BrokerValidationError(
                403,
                f"manifest generation {generation} rejected (conflicting signature)",
            )


def _check_replay_floor(
    state_path: str,
    generation: int,
    sig_hex: str,
) -> None:
    """Read-only replay floor check without mutating ``placement-state.json``."""
    with _PLACEMENT_STATE_LOCK:
        _check_replay_floor_unlocked(state_path, generation, sig_hex)


def _commit_replay_floor(
    state_path: str,
    node_id: str,
    generation: int,
    sig_hex: str,
) -> None:
    """Atomically re-verify and persist monotonic replay floor (mode ``0600``)."""
    with _PLACEMENT_STATE_LOCK:
        _check_replay_floor_unlocked(state_path, generation, sig_hex)
        if generation <= 0:
            return
        parent = os.path.dirname(state_path)
        if parent:
            os.makedirs(parent, mode=0o750, exist_ok=True)
        tmp = f"{state_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        payload = {
            "floor_generation": generation,
            "floor_sig": sig_hex.lower(),
            "node_id": node_id,
            "updated_at": _now_iso(),
        }
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(
                fd,
                (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode(
                    "utf-8"
                ),
            )
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, state_path)


def _validate_rsu001_unit(raw_unit: Any, config: BrokerConfig) -> str:
    """Validate a unit against RSU002 syntax, protected denylist, and RSU001 allowlist."""
    if not isinstance(raw_unit, str) or not raw_unit.strip():
        raise BrokerValidationError(422, "RSU002: unit name must be a non-empty string")
    val = raw_unit.strip()
    _reject_shell_metachars("unit", raw_unit)
    if not UNIT_RE.match(val):
        raise BrokerValidationError(
            422, f"RSU002: '{val}' is not a valid systemd service unit"
        )
    if val in NEVER_RESTARTABLE_UNITS:
        raise BrokerValidationError(
            403, f"RSU001: unit '{val}' is protected and never restartable"
        )
    allowed_units = restartable_units(Path(config.restartable_units_path))
    if val not in allowed_units:
        raise BrokerValidationError(
            403,
            f"RSU001: unit '{val}' is not listed in {config.restartable_units_path}",
        )
    return val


def _handle_fleet_converge(
    validated_stdin: Optional[str],
    config: BrokerConfig,
    timeout: int,
    secrets_to_scrub: List[str],
) -> Dict[str, Any]:
    """Handle ``fleet.converge``: legacy checkin OR broker-signed placement ops."""
    payload: Dict[str, Any] = json.loads(validated_stdin) if validated_stdin else {}

    # Empty stdin preserves exact Phase 1/2 behavior: `awnix-fleet-checkin run`.
    if not payload:
        prefix = resolve_tool("awnix-fleet-checkin", config.tool_dirs)
        if prefix is None:
            return {
                "ok": False,
                "verb": "fleet.converge",
                "status": 501,
                "state": "unavailable",
                "exit": None,
                "result": None,
                "available": False,
                "detail": "awnix-fleet-checkin is not installed",
            }
        return _execute_subprocess(
            "fleet.converge",
            prefix + ["run"],
            timeout=timeout,
            stdin_data=None,
            env=child_env(),
            secret_values=secrets_to_scrub,
            runner=config.subprocess_runner,
        )

    op = payload.get("op")
    if not isinstance(op, str) or op not in PLACEMENT_OPS:
        raise BrokerValidationError(
            422,
            f"fleet.converge 'op' must be one of {', '.join(sorted(PLACEMENT_OPS))}",
        )

    key_bytes = _load_placement_key(config, secrets_to_scrub)
    key_secrets = [key_bytes.decode("utf-8", errors="replace")]

    if op == "sign_request":
        allowed_keys = {"op", "node_id", "method", "path", "timestamp", "body_sha256"}
        extra = sorted(set(payload.keys()) - allowed_keys)
        if extra:
            raise BrokerValidationError(422, f"unexpected sign_request fields: {', '.join(extra)}")
        node_id = payload.get("node_id")
        if not isinstance(node_id, str) or not NODE_ID_RE.match(node_id):
            raise BrokerValidationError(422, "invalid placement node_id")
        method = payload.get("method")
        if not isinstance(method, str) or not method.strip():
            raise BrokerValidationError(422, "invalid placement HTTP method")
        method_up = method.strip().upper()
        allowed_suffixes = PLACEMENT_SIGN_ROUTES.get(method_up)
        if allowed_suffixes is None:
            raise BrokerValidationError(
                403,
                f"sign_request HTTP method {method_up!r} is not permitted for placement signing",
            )
        path = payload.get("path")
        if (
            not isinstance(path, str)
            or not PLACEMENT_PATH_RE.match(path)
            or ".." in path.split("/")
        ):
            raise BrokerValidationError(422, "invalid placement HTTP path")
        if not any(path == sfx or path.endswith(sfx) for sfx in allowed_suffixes):
            raise BrokerValidationError(
                403,
                f"sign_request route ({method_up} {path!r}) is outside placement allowlist",
            )
        now_ts = int((config.clock or time.time)())
        raw_ts = payload.get("timestamp")
        if raw_ts is None:
            ts = now_ts
        else:
            if isinstance(raw_ts, bool) or not isinstance(raw_ts, int) or raw_ts <= 0:
                raise BrokerValidationError(422, "timestamp must be a positive integer")
            if abs(raw_ts - now_ts) > PLACEMENT_TIMESTAMP_SKEW_S:
                raise BrokerValidationError(
                    403,
                    f"sign_request timestamp outside allowed +/-{PLACEMENT_TIMESTAMP_SKEW_S}s skew",
                )
            ts = raw_ts
        body_sha = payload.get("body_sha256")
        if not isinstance(body_sha, str) or not HEX_64_RE.match(body_sha.lower()):
            raise BrokerValidationError(422, "body_sha256 must be a 64-character hex digest")

        to_sign = "\n".join([method_up, path, str(ts), body_sha.lower()]).encode("utf-8")
        sig = hmac.new(key_bytes, to_sign, hashlib.sha256).hexdigest()
        return {
            "ok": True,
            "verb": "fleet.converge",
            "status": 200,
            "state": "ok",
            "exit": 0,
            "result": {
                "op": "sign_request",
                "headers": {
                    "X-Aither-Node": node_id,
                    "X-Aither-Timestamp": str(ts),
                    "X-Aither-Signature": sig,
                },
            },
        }

    # verify_manifest / converge (unsigned caller restart_units are strictly forbidden)
    allowed_keys = (
        {"op", "node_id", "mode", "manifest"}
        if op == "verify_manifest"
        else {"op", "node_id", "mode", "manifest", "run_checkin"}
    )
    extra = sorted(set(payload.keys()) - allowed_keys)
    if extra:
        raise BrokerValidationError(422, f"unexpected {op} fields: {', '.join(extra)}")

    node_id = payload.get("node_id")
    if not isinstance(node_id, str) or not NODE_ID_RE.match(node_id):
        raise BrokerValidationError(422, "invalid placement node_id")

    manifest = payload.get("manifest")
    if not isinstance(manifest, dict):
        raise BrokerValidationError(422, "manifest must be a JSON object")

    if manifest.get("schema") != PLACEMENT_SCHEMA:
        raise BrokerValidationError(
            422, f"manifest schema must be {PLACEMENT_SCHEMA!r}"
        )

    if manifest.get("node") != node_id:
        raise BrokerValidationError(403, "manifest node mismatch")

    actual_sig = manifest.get("sig")
    if not isinstance(actual_sig, str) or not HEX_64_RE.match(actual_sig.lower()):
        raise BrokerValidationError(403, "manifest signature missing or malformed")

    canonical = json.dumps(
        {k: v for k, v in manifest.items() if k != "sig"},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    expected_sig = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(actual_sig.lower(), expected_sig.lower()):
        raise BrokerValidationError(403, "manifest HMAC signature verification failed")

    gen = manifest.get("generation")
    if isinstance(gen, bool) or not isinstance(gen, int) or gen < 0:
        raise BrokerValidationError(422, "manifest generation must be a non-negative integer")

    # Read-only replay check first; never mutate replay state before full validation passes.
    _check_replay_floor(config.placement_state_path, gen, actual_sig)

    caller_mode = payload.get("mode")
    manifest_mode = manifest.get("mode") if isinstance(manifest.get("mode"), str) else None
    cap_mode = _read_placement_cap_mode(config)
    eff_mode = _effective_placement_mode(
        caller_mode if isinstance(caller_mode, str) else "observe",
        manifest_mode,
        cap_mode,
    )

    if op == "verify_manifest":
        return {
            "ok": True,
            "verb": "fleet.converge",
            "status": 200,
            "state": "ok",
            "exit": 0,
            "result": {
                "op": "verify_manifest",
                "verified": True,
                "node_id": node_id,
                "generation": gen,
                "effective_mode": eff_mode,
                "converged": False,
                "restarted": [],
            },
        }

    # Read restart_units strictly from the HMAC-verified manifest (never caller payload).
    raw_units: List[Any] = []
    man_units = manifest.get("restart_units")
    if man_units is not None:
        if not isinstance(man_units, list):
            raise BrokerValidationError(422, "manifest restart_units must be a list of unit names")
        raw_units.extend(man_units)

    # Deduplicate preserving order.
    dedup_units: List[Any] = []
    seen_units: set[str] = set()
    for item in raw_units:
        key_item = item.strip() if isinstance(item, str) else repr(item)
        if key_item not in seen_units:
            seen_units.add(key_item)
            dedup_units.append(item)

    if eff_mode == "observe":
        _commit_replay_floor(config.placement_state_path, node_id, gen, actual_sig)
        return {
            "ok": True,
            "verb": "fleet.converge",
            "status": 200,
            "state": "ok",
            "exit": 0,
            "result": {
                "op": "converge",
                "verified": True,
                "node_id": node_id,
                "generation": gen,
                "effective_mode": "observe",
                "converged": False,
                "restarted": [],
                "planned_restarts": [str(u) for u in dedup_units],
            },
        }

    # Fail-closed RSU001 validation across EVERY unit BEFORE committing replay floor or mutating.
    validated_units = [_validate_rsu001_unit(u, config) for u in dedup_units]
    _commit_replay_floor(config.placement_state_path, node_id, gen, actual_sig)

    restarted: List[str] = []
    if eff_mode == "enforce" and validated_units:
        systemctl = resolve_tool("systemctl", config.tool_dirs)
        if systemctl is None:
            return {
                "ok": False,
                "verb": "fleet.converge",
                "status": 501,
                "state": "unavailable",
                "exit": None,
                "result": {
                    "verified": True,
                    "generation": gen,
                    "effective_mode": eff_mode,
                    "restarted": restarted,
                },
                "available": False,
                "detail": "systemctl is not installed",
            }
        for unit in validated_units:
            r_resp = _execute_subprocess(
                "fleet.converge",
                systemctl + ["restart", unit],
                timeout=min(timeout, 60),
                stdin_data=None,
                env=child_env(),
                secret_values=key_secrets,
                runner=config.subprocess_runner,
            )
            if not r_resp.get("ok"):
                return {
                    "ok": False,
                    "verb": "fleet.converge",
                    "status": int(r_resp.get("status", 500)),
                    "state": str(r_resp.get("state", "error")),
                    "exit": r_resp.get("exit"),
                    "result": {
                        "verified": True,
                        "generation": gen,
                        "effective_mode": eff_mode,
                        "restarted": restarted,
                        "failed_unit": unit,
                    },
                    "detail": redact(
                        str(r_resp.get("detail") or f"failed to restart {unit}"),
                        key_secrets,
                    ),
                }
            restarted.append(unit)

    checkin_res: Optional[Dict[str, Any]] = None
    if bool(payload.get("run_checkin", False)):
        prefix = resolve_tool("awnix-fleet-checkin", config.tool_dirs)
        if prefix is None:
            return {
                "ok": False,
                "verb": "fleet.converge",
                "status": 501,
                "state": "unavailable",
                "exit": None,
                "result": {
                    "verified": True,
                    "generation": gen,
                    "effective_mode": eff_mode,
                    "restarted": restarted,
                },
                "available": False,
                "detail": "awnix-fleet-checkin is not installed",
            }
        c_resp = _execute_subprocess(
            "fleet.converge",
            prefix + ["run"],
            timeout=timeout,
            stdin_data=None,
            env=child_env(),
            secret_values=key_secrets,
            runner=config.subprocess_runner,
        )
        if not c_resp.get("ok"):
            return c_resp
        checkin_res = c_resp.get("result")

    return {
        "ok": True,
        "verb": "fleet.converge",
        "status": 200,
        "state": "ok",
        "exit": 0,
        "result": {
            "op": "converge",
            "verified": True,
            "node_id": node_id,
            "generation": gen,
            "effective_mode": eff_mode,
            "converged": True,
            "restarted": restarted,
            "checkin": checkin_res,
        },
    }


def _execute_subprocess(
    verb: str,
    cmd: List[str],
    *,
    timeout: int,
    stdin_data: Optional[str],
    env: Dict[str, str],
    secret_values: Iterable[str],
    detached: bool = False,
    runner: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
) -> Dict[str, Any]:
    run = runner or subprocess.run
    try:
        io_kwargs: Dict[str, Any] = (
            {"input": stdin_data} if stdin_data is not None else {"stdin": subprocess.DEVNULL}
        )
        proc = run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            shell=False,
            check=False,
            **io_kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        out_raw = exc.stdout if isinstance(exc.stdout, str) else ""
        return {
            "ok": False,
            "verb": verb,
            "status": 504,
            "state": "error",
            "exit": None,
            "result": None,
            "stdout_tail": redact(out_raw[-STDOUT_TAIL_LIMIT:], secret_values),
            "detail": f"timed out after {timeout}s",
        }
    except OSError as exc:
        return {
            "ok": False,
            "verb": verb,
            "status": 501,
            "state": "unavailable",
            "exit": None,
            "result": None,
            "available": False,
            "stdout_tail": "",
            "detail": redact(f"cannot execute: {exc}", secret_values),
        }

    rc = int(proc.returncode)
    status, state = EXIT_STATUS_MAP.get(rc, (500, "error"))
    clean_stdout = redact(proc.stdout or "", secret_values)
    clean_stderr = redact(proc.stderr or "", secret_values)
    result = _parse_json_stdout(clean_stdout)
    if detached and rc == 0 and result is None:
        result = {"scheduled": True}
    resp: Dict[str, Any] = {
        "ok": rc == 0,
        "verb": verb,
        "status": status,
        "state": state,
        "exit": rc,
        "result": result,
        "stdout_tail": clean_stdout[-STDOUT_TAIL_LIMIT:],
    }
    if clean_stderr:
        resp["detail"] = clean_stderr[-STDOUT_TAIL_LIMIT:]
    return resp


def dispatch_request(
    req: Any,
    peer: PeerCred,
    config: BrokerConfig,
) -> Dict[str, Any]:
    """Validate, execute, and audit one broker NDJSON request."""
    t0 = time.monotonic()
    verb = req.get("verb") if isinstance(req, dict) else None
    params = req.get("params") if isinstance(req, dict) else None
    stdin_raw = req.get("stdin") if isinstance(req, dict) else None

    secrets_to_scrub: List[str] = []
    if isinstance(stdin_raw, str) and stdin_raw.strip():
        secrets_to_scrub.append(stdin_raw.strip())
        # Recursively extract string values from nested stdin JSON dicts/lists.
        with suppress(ValueError):
            maybe_obj = json.loads(stdin_raw)
            _collect_json_secrets(maybe_obj, secrets_to_scrub, sensitive_ctx=True)
    if isinstance(params, dict):
        for k, v in params.items():
            if isinstance(k, str) and _is_sensitive_key(k):
                _collect_json_secrets(v, secrets_to_scrub, sensitive_ctx=True)

    def _audit(resp: Dict[str, Any], *, allowed: bool) -> Dict[str, Any]:
        duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
        safe_params: Dict[str, str] = {}
        if isinstance(params, dict):
            for k, v in params.items():
                if isinstance(k, str):
                    if _is_sensitive_key(k):
                        safe_params[k] = "<redacted>"
                    else:
                        safe_params[k] = redact(str(v), secrets_to_scrub)[:256]
        record: Dict[str, Any] = {
            "ts": _now_iso(),
            "peer_pid": peer.pid,
            "peer_uid": peer.uid,
            "peer_gid": peer.gid,
            "verb": verb if isinstance(verb, str) else "<invalid>",
            "params": safe_params,
            "stdin_bytes": len(stdin_raw.encode("utf-8")) if isinstance(stdin_raw, str) else 0,
            "stdin_redacted": bool(stdin_raw),
            "allowed": allowed,
            "status": int(resp.get("status", 500)),
            "exit": resp.get("exit"),
            "duration_ms": duration_ms,
            "detail": redact(str(resp.get("detail", "")), secrets_to_scrub)[:512],
        }
        append_audit_record(config.audit_log_path, record)
        return resp

    if not isinstance(req, dict):
        return _audit(
            {
                "ok": False,
                "verb": "",
                "status": 400,
                "state": "error",
                "exit": None,
                "result": None,
                "detail": "request must be a JSON object",
            },
            allowed=False,
        )

    allowed_req_keys = {"verb", "params", "stdin"}
    unknown_top = sorted(set(req.keys()) - allowed_req_keys)
    if unknown_top:
        return _audit(
            {
                "ok": False,
                "verb": str(verb or ""),
                "status": 422,
                "state": "error",
                "exit": None,
                "result": None,
                "detail": f"unexpected request field(s): {', '.join(unknown_top)}",
            },
            allowed=False,
        )

    try:
        validated_params, validated_stdin = validate_request(verb or "", params, stdin_raw, config)
    except BrokerValidationError as exc:
        return _audit(
            {
                "ok": False,
                "verb": str(verb or ""),
                "status": exc.status,
                "state": "unavailable" if exc.status == 503 else "error",
                "exit": None,
                "result": None,
                "detail": redact(exc.detail, secrets_to_scrub),
            },
            allowed=False,
        )

    assert isinstance(verb, str)
    spec = BROKER_VERBS[verb]
    timeout = int(spec.get("timeout", 60))
    special = spec.get("special")

    # Special verb 29: fleet.converge -> legacy checkin OR broker-signed placement ops.
    if special == "fleet-converge":
        try:
            resp = _handle_fleet_converge(
                validated_stdin,
                config,
                timeout,
                secrets_to_scrub,
            )
        except BrokerValidationError as exc:
            return _audit(
                {
                    "ok": False,
                    "verb": verb,
                    "status": exc.status,
                    "state": "unavailable" if exc.status == 503 else "error",
                    "exit": None,
                    "result": None,
                    "detail": redact(exc.detail, secrets_to_scrub),
                },
                allowed=False,
            )
        return _audit(resp, allowed=True)

    # Special verb 30: desktop.timezone -> literal `awnix-tz-auto` for "auto",
    # or `awnix-timezone set <IANA-tz>` for an explicit validated timezone.
    if special == "desktop-timezone":
        tz = validated_params["timezone"]
        template_argv = ["awnix-tz-auto"] if tz == "auto" else ["awnix-timezone", "set", tz]
        prefix = resolve_tool(template_argv[0], config.tool_dirs)
        if prefix is None:
            return _audit(
                {
                    "ok": False,
                    "verb": verb,
                    "status": 501,
                    "state": "unavailable",
                    "exit": None,
                    "result": None,
                    "available": False,
                    "detail": f"{template_argv[0]} is not installed",
                },
                allowed=True,
            )
        cmd = prefix + template_argv[1:]
        resp = _execute_subprocess(
            verb,
            cmd,
            timeout=timeout,
            stdin_data=None,
            env=child_env(),
            secret_values=secrets_to_scrub,
            runner=config.subprocess_runner,
        )
        return _audit(resp, allowed=True)

    # Special verb 31: read.status -> literal table lookup by validated section enum.
    if special == "read-status":
        section = validated_params["section"]
        template_argv = list(READ_STATUS_SECTIONS[section])
        prefix = resolve_tool(template_argv[0], config.tool_dirs)
        if prefix is None:
            return _audit(
                {
                    "ok": False,
                    "verb": verb,
                    "status": 501,
                    "state": "unavailable",
                    "exit": None,
                    "result": None,
                    "available": False,
                    "detail": f"{template_argv[0]} is not installed",
                },
                allowed=True,
            )
        cmd = prefix + template_argv[1:]
        resp = _execute_subprocess(
            verb,
            cmd,
            timeout=timeout,
            stdin_data=None,
            env=child_env(),
            secret_values=secrets_to_scrub,
            runner=config.subprocess_runner,
        )
        return _audit(resp, allowed=True)

    # Special verb 32: desktop.ux_forward -> logind + setpriv -> user.sock /desktop-ux/*
    if special == "desktop-ux-forward":
        action = validated_params["action"]
        resolver = config.session_resolver or (
            lambda: resolve_active_graphical_session(
                config.tool_dirs, runner=config.subprocess_runner
            )
        )
        session = resolver()
        if session is None:
            return _audit(
                {
                    "ok": False,
                    "verb": verb,
                    "status": 503,
                    "state": "unavailable",
                    "exit": None,
                    "result": None,
                    "detail": "no active graphical user session found via systemd-logind",
                },
                allowed=True,
            )
        if session.uid <= 0 or session.gid <= 0:
            return _audit(
                {
                    "ok": False,
                    "verb": verb,
                    "status": 403,
                    "state": "error",
                    "exit": None,
                    "result": None,
                    "detail": "refusing desktop.ux_forward for root/zero uid or gid",
                },
                allowed=False,
            )
        setpriv = resolve_tool("setpriv", list(config.tool_dirs) + ["/usr/bin", "/bin"])
        if setpriv is None:
            return _audit(
                {
                    "ok": False,
                    "verb": verb,
                    "status": 501,
                    "state": "unavailable",
                    "exit": None,
                    "result": None,
                    "available": False,
                    "detail": "setpriv is not installed",
                },
                allowed=True,
            )
        sock_path = config.ux_socket_template.format(uid=int(session.uid))
        cmd = build_ux_forward_argv(
            session,
            action,
            sock_path,
            setpriv_bin=setpriv[0],
        )
        resp = _execute_subprocess(
            verb,
            cmd,
            timeout=timeout,
            stdin_data=validated_stdin,
            env=unprivileged_child_env(session.uid),
            secret_values=secrets_to_scrub,
            runner=config.subprocess_runner,
        )
        return _audit(resp, allowed=True)

    # Special verb 34: feeds.import -> offline Ed25519 .feedpack verification & read-only staging.
    if special == "feeds-import":
        bundle_arg = validated_params["bundle"]
        for check_path in (
            config.feeds_incoming_dir,
            config.feeds_staging_dir,
            config.feeds_pubkey_path,
            config.feeds_state_path,
        ):
            if check_path and _is_forbidden_home_path(check_path):
                return _audit(
                    {
                        "ok": False,
                        "verb": verb,
                        "status": 403,
                        "state": "error",
                        "exit": None,
                        "result": None,
                        "detail": "refusing feeds path under /home or /var/home",
                    },
                    allowed=False,
                )
        try:
            if bundle_arg == "staged":
                res_obj = import_incoming_feedpacks(
                    config.feeds_incoming_dir,
                    pubkey_path=config.feeds_pubkey_path,
                    staging_dir=config.feeds_staging_dir,
                    allow_operator_only=config.feeds_allow_operator_only,
                    state_path=config.feeds_state_path,
                    clock=config.clock or time.time,
                )
                ok_flag = bool(res_obj.get("ok", False))
                return _audit(
                    {
                        "ok": ok_flag,
                        "verb": verb,
                        "status": 200 if ok_flag else 403,
                        "state": "ok" if ok_flag else "refused",
                        "exit": 0 if ok_flag else 1,
                        "result": res_obj,
                        "detail": "" if ok_flag else "one or more feedpacks rejected",
                    },
                    allowed=True,
                )
            imp_res = verify_and_import_feedpack(
                bundle_arg,
                pubkey_path=config.feeds_pubkey_path,
                staging_dir=config.feeds_staging_dir,
                allow_operator_only=config.feeds_allow_operator_only,
                state_path=config.feeds_state_path,
                clock=config.clock or time.time,
            )
            return _audit(
                {
                    "ok": True,
                    "verb": verb,
                    "status": 200,
                    "state": "ok",
                    "exit": 0,
                    "result": dataclasses.asdict(imp_res),
                },
                allowed=True,
            )
        except FeedpackVerificationError as exc:
            return _audit(
                {
                    "ok": False,
                    "verb": verb,
                    "status": 403,
                    "state": "refused",
                    "exit": 1,
                    "result": None,
                    "detail": redact(str(exc), secrets_to_scrub),
                },
                allowed=True,
            )

    # Standard literal argv verbs.
    argv: List[str] = []
    for elem in spec["argv"]:
        if elem.startswith("{") and elem.endswith("}"):
            argv.append(validated_params[elem[1:-1]])
        else:
            argv.append(elem)

    prefix = resolve_tool(argv[0], config.tool_dirs)
    if prefix is None:
        return _audit(
            {
                "ok": False,
                "verb": verb,
                "status": 501,
                "state": "unavailable",
                "exit": None,
                "result": None,
                "available": False,
                "detail": f"{argv[0]} is not installed",
            },
            allowed=True,
        )
    cmd = prefix + argv[1:]
    detached = bool(spec.get("detached", False))
    if detached:
        sr = resolve_tool("systemd-run", list(config.tool_dirs) + ["/usr/bin", "/bin"])
        if sr is None:
            return _audit(
                {
                    "ok": False,
                    "verb": verb,
                    "status": 501,
                    "state": "unavailable",
                    "exit": None,
                    "result": None,
                    "available": False,
                    "detail": "systemd-run is not installed",
                },
                allowed=True,
            )
        unit = f"aitherd-broker-{verb.replace('.', '-')}-{int(time.time())}"
        cmd = (
            sr
            + [
                "--no-block",
                "--collect",
                "--unit",
                unit,
                "--description",
                f"aitherd broker {verb}",
            ]
            + cmd
        )

    resp = _execute_subprocess(
        verb,
        cmd,
        timeout=timeout,
        stdin_data=validated_stdin,
        env=child_env(),
        secret_values=secrets_to_scrub,
        detached=detached,
        runner=config.subprocess_runner,
    )
    return _audit(resp, allowed=True)


def adopt_systemd_unix_socket(*, fd: int = SD_LISTEN_FDS_START) -> Optional[socket.socket]:
    """Adopt systemd socket-activated ``AF_UNIX`` ``SOCK_STREAM`` listener if present.

    Verifies the real kernel socket domain via ``SO_DOMAIN`` and type via
    ``SO_TYPE`` (never trusting ``socket.fromfd``'s caller-supplied family).
    """
    listen_pid = os.environ.get("LISTEN_PID", "").strip()
    listen_fds = os.environ.get("LISTEN_FDS", "").strip()
    if not listen_pid.isdigit() or not listen_fds.isdigit():
        return None
    if int(listen_pid) != os.getpid() or int(listen_fds) < 1:
        return None
    sock = socket.fromfd(fd, socket.AF_UNIX, socket.SOCK_STREAM)
    so_domain = getattr(socket, "SO_DOMAIN", 39)
    try:
        real_domain = int(sock.getsockopt(socket.SOL_SOCKET, so_domain))
        real_type = int(sock.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE)) & 0xF
    except OSError as exc:
        sock.close()
        raise RuntimeError(
            f"aitherd broker could not verify kernel socket domain/type: {exc}"
        ) from exc
    if real_domain != socket.AF_UNIX or real_type != socket.SOCK_STREAM:
        sock.close()
        raise RuntimeError(
            "aitherd broker refuses non-AF_UNIX/SOCK_STREAM activated socket "
            f"(kernel domain={real_domain}, type={real_type})"
        )
    return sock


def _read_bounded_line(conn: socket.socket, max_bytes: int) -> Tuple[Optional[bytes], bool]:
    """Read one newline-terminated NDJSON frame up to ``max_bytes``.

    Returns ``(line_bytes, exceeded)``.
    """
    buf = bytearray()
    while True:
        chunk = conn.recv(min(4096, max_bytes + 1 - len(buf)))
        if not chunk:
            if not buf:
                return None, False
            return bytes(buf), False
        buf.extend(chunk)
        nl = buf.find(b"\n")
        if nl != -1:
            if nl > max_bytes:
                return None, True
            return bytes(buf[:nl]), False
        if len(buf) > max_bytes:
            return None, True


class BrokerServer:
    """Multi-threaded AF_UNIX NDJSON server enforcing SO_PEERCRED and 64 KiB cap."""

    def __init__(
        self,
        config: Optional[BrokerConfig] = None,
        *,
        use_systemd_socket: bool = False,
    ) -> None:
        self.config = config or BrokerConfig()
        self.allowed_uids: FrozenSet[int] = (
            self.config.allowed_uids
            if self.config.allowed_uids is not None
            else default_allowed_uids()
        )
        self._stop_event = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._owns_socket_path = False
        self._use_systemd_socket = use_systemd_socket

    def bind(self) -> None:
        """Acquire the AF_UNIX listening socket (systemd-activated or direct bind)."""
        if self._use_systemd_socket:
            adopted = adopt_systemd_unix_socket()
            if adopted is not None:
                adopted.settimeout(0.5)
                self._sock = adopted
                self._owns_socket_path = False
                return

        sock_path = self.config.socket_path
        parent = os.path.dirname(sock_path)
        if parent:
            os.makedirs(parent, mode=0o755, exist_ok=True)
        if os.path.exists(sock_path):
            with suppress(OSError):
                os.unlink(sock_path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o077)
        try:
            sock.bind(sock_path)
        finally:
            os.umask(old_umask)

        with suppress(OSError):
            os.chmod(sock_path, self.config.socket_mode)
        if os.geteuid() == 0 and self.config.socket_group:
            with suppress(ImportError, KeyError, OSError):
                import grp  # noqa: PLC0415

                gid = grp.getgrnam(self.config.socket_group).gr_gid
                os.chown(sock_path, 0, gid)

        sock.listen(64)
        sock.settimeout(0.5)
        self._sock = sock
        self._owns_socket_path = True

    def _send_json(self, conn: socket.socket, payload: Dict[str, Any]) -> None:
        raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with suppress(OSError):
            conn.sendall(raw)

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(REQUEST_READ_TIMEOUT)
            try:
                peer = get_peer_credentials(conn)
            except PermissionError as exc:
                append_audit_record(
                    self.config.audit_log_path,
                    {
                        "ts": _now_iso(),
                        "peer_pid": -1,
                        "peer_uid": -1,
                        "peer_gid": -1,
                        "verb": "<auth>",
                        "params": {},
                        "stdin_bytes": 0,
                        "stdin_redacted": False,
                        "allowed": False,
                        "status": 403,
                        "exit": None,
                        "duration_ms": 0.0,
                        "detail": str(exc),
                    },
                )
                self._send_json(
                    conn,
                    {"ok": False, "status": 403, "state": "error", "detail": str(exc)},
                )
                return

            if peer.uid not in self.allowed_uids:
                detail = f"peer uid {peer.uid} is not permitted to invoke aitherd broker"
                append_audit_record(
                    self.config.audit_log_path,
                    {
                        "ts": _now_iso(),
                        "peer_pid": peer.pid,
                        "peer_uid": peer.uid,
                        "peer_gid": peer.gid,
                        "verb": "<auth>",
                        "params": {},
                        "stdin_bytes": 0,
                        "stdin_redacted": False,
                        "allowed": False,
                        "status": 403,
                        "exit": None,
                        "duration_ms": 0.0,
                        "detail": detail,
                    },
                )
                self._send_json(
                    conn,
                    {"ok": False, "status": 403, "state": "error", "detail": detail},
                )
                return

            line, exceeded = _read_bounded_line(conn, self.config.max_frame_bytes)
            if exceeded:
                detail = f"request frame exceeds {self.config.max_frame_bytes} bytes"
                append_audit_record(
                    self.config.audit_log_path,
                    {
                        "ts": _now_iso(),
                        "peer_pid": peer.pid,
                        "peer_uid": peer.uid,
                        "peer_gid": peer.gid,
                        "verb": "<frame>",
                        "params": {},
                        "stdin_bytes": 0,
                        "stdin_redacted": False,
                        "allowed": False,
                        "status": 413,
                        "exit": None,
                        "duration_ms": 0.0,
                        "detail": detail,
                    },
                )
                self._send_json(
                    conn,
                    {"ok": False, "status": 413, "state": "error", "detail": detail},
                )
                return
            if line is None:
                return

            try:
                req = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                detail = f"malformed JSON request: {exc}"
                append_audit_record(
                    self.config.audit_log_path,
                    {
                        "ts": _now_iso(),
                        "peer_pid": peer.pid,
                        "peer_uid": peer.uid,
                        "peer_gid": peer.gid,
                        "verb": "<json>",
                        "params": {},
                        "stdin_bytes": 0,
                        "stdin_redacted": False,
                        "allowed": False,
                        "status": 400,
                        "exit": None,
                        "duration_ms": 0.0,
                        "detail": detail,
                    },
                )
                self._send_json(
                    conn,
                    {"ok": False, "status": 400, "state": "error", "detail": detail},
                )
                return

            resp = dispatch_request(req, peer, self.config)
            self._send_json(conn, resp)
        except OSError as exc:
            log.debug("broker client connection closed: %s", exc)
        finally:
            with suppress(OSError):
                conn.close()

    def serve_forever(self) -> None:
        if self._sock is None:
            self.bind()
        assert self._sock is not None
        while not self._stop_event.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError as exc:
                if self._stop_event.is_set() or exc.errno == errno.EBADF:
                    break
                continue
            t = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
            t.start()

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._sock is not None:
            with suppress(OSError):
                self._sock.close()
            self._sock = None
        if self._owns_socket_path and self.config.socket_path:
            with suppress(OSError):
                os.unlink(self.config.socket_path)


class BrokerClient:
    """NDJSON client for talking to ``aitherd-broker`` over ``AF_UNIX``."""

    def __init__(
        self,
        socket_path: str = DEFAULT_BROKER_SOCK,
        *,
        timeout: float = 60.0,
        max_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        self.socket_path = socket_path
        self.timeout = timeout
        self.max_frame_bytes = max_frame_bytes

    def call(
        self,
        verb: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        stdin: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"verb": verb, "params": params or {}}
        if stdin is not None:
            payload["stdin"] = stdin
        wire = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        if len(wire) - 1 > self.max_frame_bytes:
            raise BrokerValidationError(
                413, f"outbound request exceeds {self.max_frame_bytes} bytes"
            )
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
            sock.sendall(wire)
            raw = bytearray()
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw.extend(chunk)
                if b"\n" in chunk or len(raw) > 1024 * 1024:
                    break
            line = bytes(raw).split(b"\n", 1)[0]
            if not line:
                return {
                    "ok": False,
                    "verb": verb,
                    "status": 503,
                    "state": "unavailable",
                    "detail": "empty response from aitherd broker",
                }
            return json.loads(line.decode("utf-8"))
        except OSError as exc:
            return {
                "ok": False,
                "verb": verb,
                "status": 503,
                "state": "unavailable",
                "detail": f"cannot reach aitherd broker at {self.socket_path}: {exc}",
            }
        finally:
            sock.close()


def _cmd_broker(args: argparse.Namespace) -> int:
    if getattr(args, "ux_forward_child", False):
        rc, body = run_ux_forward_child(args.socket, args.action)
        sys.stdout.write(json.dumps(body, separators=(",", ":")) + "\n")
        return rc

    if getattr(args, "list_verbs", False):
        for verb in sorted(BROKER_VERBS):
            print(verb)
        return 0

    cfg = BrokerConfig(
        socket_path=args.socket,
        audit_log_path=args.audit_log,
        lock_path=args.lock_path,
        restartable_units_path=args.restartable_units,
        placement_dir=getattr(args, "placement_dir", DEFAULT_PLACEMENT_DIR),
        placement_key_path=getattr(args, "placement_key", DEFAULT_PLACEMENT_KEY),
        placement_state_path=getattr(args, "placement_state", DEFAULT_PLACEMENT_STATE),
        feeds_incoming_dir=getattr(args, "feeds_incoming_dir", DEFAULT_FEEDS_INCOMING_DIR),
        feeds_staging_dir=getattr(args, "feeds_staging_dir", DEFAULT_FEEDS_STAGED_DIR),
        feeds_pubkey_path=getattr(args, "feeds_pubkey", DEFAULT_FEEDS_PUBKEY_FILE),
        feeds_state_path=getattr(args, "feeds_state", DEFAULT_FEEDS_STATE_FILE),
    )
    server = BrokerServer(cfg, use_systemd_socket=bool(args.systemd_socket))
    server.bind()
    try:
        with suppress(KeyboardInterrupt):
            server.serve_forever()
    finally:
        server.shutdown()
    return 0


def register_subcommand(subparsers: Any) -> None:
    """Register the ``broker`` subcommand on ``aitherd``."""
    p = subparsers.add_parser(
        "broker",
        help="Run the privileged AF_UNIX host broker (34-verb allowlist, zero TCP/UDP)",
    )
    p.add_argument(
        "--socket",
        default=DEFAULT_BROKER_SOCK,
        help=f"AF_UNIX socket path (default: {DEFAULT_BROKER_SOCK})",
    )
    p.add_argument(
        "--systemd-socket",
        action="store_true",
        help="Adopt systemd socket-activated AF_UNIX listener when LISTEN_FDS>=1",
    )
    p.add_argument(
        "--audit-log",
        default=DEFAULT_AUDIT_LOG,
        help=f"Append-only JSONL audit log (default: {DEFAULT_AUDIT_LOG})",
    )
    p.add_argument(
        "--lock-path",
        default=DEFAULT_LOCK_PATH,
        help=f"Component lock JSON path (default: {DEFAULT_LOCK_PATH})",
    )
    p.add_argument(
        "--restartable-units",
        default=DEFAULT_RESTARTABLE_UNITS,
        help=f"RSU001 restartable units allowlist (default: {DEFAULT_RESTARTABLE_UNITS})",
    )
    p.add_argument(
        "--placement-dir",
        default=DEFAULT_PLACEMENT_DIR,
        help=f"Placement config/key root directory (default: {DEFAULT_PLACEMENT_DIR})",
    )
    p.add_argument(
        "--placement-key",
        default=DEFAULT_PLACEMENT_KEY,
        help=f"Placement HMAC key path (default: {DEFAULT_PLACEMENT_KEY})",
    )
    p.add_argument(
        "--placement-state",
        default=DEFAULT_PLACEMENT_STATE,
        help=f"Placement replay-floor state path (default: {DEFAULT_PLACEMENT_STATE})",
    )
    p.add_argument(
        "--feeds-incoming-dir",
        default=DEFAULT_FEEDS_INCOMING_DIR,
        help=f"Incoming offline .feedpack drop directory (default: {DEFAULT_FEEDS_INCOMING_DIR})",
    )
    p.add_argument(
        "--feeds-staging-dir",
        default=DEFAULT_FEEDS_STAGED_DIR,
        help=f"Verified read-only .feedpack staging root (default: {DEFAULT_FEEDS_STAGED_DIR})",
    )
    p.add_argument(
        "--feeds-pubkey",
        default=DEFAULT_FEEDS_PUBKEY_FILE,
        help=f"Trusted Ed25519 .feedpack public key (default: {DEFAULT_FEEDS_PUBKEY_FILE})",
    )
    p.add_argument(
        "--feeds-state",
        default=DEFAULT_FEEDS_STATE_FILE,
        help=f"Feed freshness-SLA health state JSON (default: {DEFAULT_FEEDS_STATE_FILE})",
    )
    p.add_argument(
        "--list-verbs",
        action="store_true",
        help="Print the 34 allowlisted broker verbs and exit",
    )
    p.add_argument(
        "--ux-forward-child",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--action",
        default="",
        help=argparse.SUPPRESS,
    )
    p.set_defaults(func=_cmd_broker)


def _module_main(argv: Optional[Sequence[str]] = None) -> int:
    """Direct module entrypoint used by ``python -m adk.aitherd.broker --ux-forward-child``."""
    ap = argparse.ArgumentParser(prog="aitherd-broker")
    ap.add_argument("--ux-forward-child", action="store_true")
    ap.add_argument("--socket", default=DEFAULT_BROKER_SOCK)
    ap.add_argument("--action", default="")
    ap.add_argument("--systemd-socket", action="store_true")
    ap.add_argument("--audit-log", default=DEFAULT_AUDIT_LOG)
    ap.add_argument("--lock-path", default=DEFAULT_LOCK_PATH)
    ap.add_argument("--restartable-units", default=DEFAULT_RESTARTABLE_UNITS)
    ap.add_argument("--placement-dir", default=DEFAULT_PLACEMENT_DIR)
    ap.add_argument("--placement-key", default=DEFAULT_PLACEMENT_KEY)
    ap.add_argument("--placement-state", default=DEFAULT_PLACEMENT_STATE)
    ap.add_argument("--feeds-incoming-dir", default=DEFAULT_FEEDS_INCOMING_DIR)
    ap.add_argument("--feeds-staging-dir", default=DEFAULT_FEEDS_STAGED_DIR)
    ap.add_argument("--feeds-pubkey", default=DEFAULT_FEEDS_PUBKEY_FILE)
    ap.add_argument("--feeds-state", default=DEFAULT_FEEDS_STATE_FILE)
    ap.add_argument("--list-verbs", action="store_true")
    ns = ap.parse_args(list(argv) if argv is not None else sys.argv[1:])
    return _cmd_broker(ns)


if __name__ == "__main__":
    sys.exit(_module_main())
