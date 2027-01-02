"""openAW Fleet Bridge: Live Heartbeat, Two-Way Decision Cards, DAG Dispatch, Mail Drain.

Extends the pull-based NAT-safe ``adk.openaw_a2a_bridge`` daemon loop with four
sovereign host-to-openAW fleet capabilities:

1. **Live Fleet Heartbeat** — Periodically probes local host/GPU/``awdk``/``awsh``
   (:8362) readiness and posts to ``POST <origin>/api/workspaces/<slug>/connections``.
2. **Two-Way Decision Card Bridge** — Polls
   ``GET <origin>/api/workspaces/<slug>/decisions?status=pending``, creates deduped
   local ``adk.decisions`` cards (``dedupe_key="openaw:<slug>:<card_id>"``) so
   awdesk fairy, phone, and Discord prompt the owner, and immediately syncs local
   resolutions back via ``POST <origin>/api/workspaces/<slug>/decisions/<id>/resolve``
   to auto-resume paused openAW A2A DAGs.
3. **DAG -> Local Harness Dispatch** — Routes claimed ``openaw_mesh_a2a_tasks`` whose
   ``metadata.dag_id`` or ``metadata.runner == "awsh"`` is set to local ``awsh``
   (:8362) or ``awdk`` (:8099) with explicit untrusted-peer framing so PATCHing
   completion advances downstream openAW A2A DAG waves.
4. **Opt-in AitherMail Outbox Drain** — When a bridge entry explicitly sets
   ``mail_bridge: true``, drains
   ``GET <origin>/api/workspaces/<slug>/fleet/mail/outbox``, enforces a strict
   recipient allowlist + header-injection guard, relays via local
   ``https://127.0.0.1:8205/mail/send`` with CA-verified TLS (``adk._tls``), and
   acknowledges via ``POST .../fleet/mail/outbox/<msg_id>/ack``.

Security invariants (fail closed):
- All outbound openAW calls use ``openaw_request_json`` (HTTPS-only + anti-SSRF DNS
  checks + ``adk.mesh_trusts._NoRedirectHandler`` + Bearer auth + CSRF headers).
- Zero secrets are ever logged, returned, or written to ``mesh_bridges.json`` or
  ``openaw_fleet_state.json`` (both persisted atomically with POSIX mode ``0o600``).
- All local endpoints (``awdk``, ``awsh``, ``AitherMail``) are strictly restricted
  to loopback addresses with redirects disabled.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from adk.local_auth import headers_for, is_loopback_url
from adk.mesh_trusts import (
    USER_AGENT,
    HttpTransport,
    MeshAPIError,
    MeshAuthError,
    MeshValidationError,
    RedirectBlockedError,
    _NoRedirectHandler,
)
from adk.openaw_a2a_bridge import (
    DEFAULT_DAEMON_TIMEOUT_S,
    DEFAULT_TIMEOUT_S,
    MAX_RESPONSE_BYTES,
    _aither_home_dir,
    _dispatch_to_local_daemon,
    _now_iso,
    _scrub_secret,
    _write_private_text,
    bridge_store_path,
    frame_untrusted_peer_prompt,
    load_mesh_bridges,
    openaw_request_json,
    resolve_openaw_bearer,
    upsert_mesh_bridge,
    validate_openaw_origin,
)

logger = logging.getLogger("adk.openaw_fleet_bridge")

DEFAULT_AWDK_LIVE_PORT = 8099
DEFAULT_AWSH_PORT = 8362
DEFAULT_AITHERMAIL_URL = "https://127.0.0.1:8205"
DEFAULT_HEARTBEAT_INTERVAL_S = 60.0
DEFAULT_LOCAL_PROBE_TIMEOUT_S = 2.5
DEFAULT_MAIL_TIMEOUT_S = 20.0
FLEET_STATE_SCHEMA_VERSION = 1

_WORKSPACE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,80}$")
_CONTROL_RE = re.compile(r"[\r\n\x00-\x1f\x7f]")
_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)

_APPROVE_CHOICES = frozenset({"approve", "approved", "yes", "allow", "confirm", "accept"})
_REJECT_CHOICES = frozenset({"reject", "rejected", "no", "deny", "cancel", "decline"})

LocalHttpTransport = Callable[
    [str, str, Mapping[str, str], Optional[bytes], float],
    Tuple[int, bytes],
]
GpuProbeFn = Callable[[], List[Dict[str, Any]]]
DecisionNotifierFn = Callable[[Any], Any]


# ---------------------------------------------------------------------------
# Strict validators & endpoint resolvers
# ---------------------------------------------------------------------------


def validate_workspace_slug(raw_slug: str) -> str:
    """Validate an openAW workspace slug before URL interpolation."""
    slug = str(raw_slug or "").strip().lower()
    if slug.startswith("w/"):
        slug = slug[2:].strip()
    if not _WORKSPACE_SLUG_RE.match(slug):
        raise MeshValidationError(
            f"Invalid workspace slug {raw_slug!r}: expected lowercase [a-z0-9_-]"
        )
    return slug


def _validate_safe_id(raw_id: str, *, field_name: str = "id") -> str:
    cleaned = str(raw_id or "").strip()
    if not _SAFE_ID_RE.match(cleaned):
        raise MeshValidationError(f"Invalid {field_name}: {raw_id!r}")
    return cleaned


def _clean_single_line(raw: Any, max_len: int = 260) -> str:
    text = _CONTROL_RE.sub(" ", str(raw or ""))
    text = re.sub(r"\s{2,}", " ", text).strip()
    return text[:max_len]


def _validate_loopback_base_url(
    raw_url: str,
    *,
    field_name: str,
    require_https: bool = False,
) -> str:
    cleaned = str(raw_url or "").strip().rstrip("/")
    if not cleaned:
        raise MeshValidationError(f"{field_name} is required")
    if _CONTROL_RE.search(cleaned) or " " in cleaned:
        raise MeshValidationError(f"{field_name} contains invalid whitespace/control chars")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError as exc:
        raise MeshValidationError(f"Invalid {field_name}: {exc}") from exc
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise MeshValidationError(f"Unsupported scheme in {field_name}: {scheme!r}")
    if require_https and scheme != "https":
        raise MeshValidationError(f"{field_name} must use https://")
    if parsed.username is not None or parsed.password is not None:
        raise MeshValidationError(f"Refusing embedded credentials in {field_name}")
    if parsed.query or parsed.fragment:
        raise MeshValidationError(f"Refusing query/fragment in {field_name}")
    if ".." in (parsed.path or "").split("/"):
        raise MeshValidationError(f"Refusing path traversal in {field_name}")
    if not is_loopback_url(cleaned):
        raise MeshValidationError(
            f"Refusing non-loopback {field_name} {cleaned!r} (SSRF protection)"
        )
    return cleaned


def _tcp_listening(host: str, port: int, timeout: float = 0.25) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        return sock.connect_ex((host, int(port))) == 0
    except OSError:
        return False
    finally:
        sock.close()


def resolve_local_daemon_url(
    explicit: Optional[str] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    probe_8099: bool = True,
) -> str:
    """Resolve the local ``awdk`` daemon URL via ``adk.daemon_endpoint`` (preferring live :8099).

    Never hardcodes legacy :9001 when a live daemon is listening on :8099.
    """
    if explicit and str(explicit).strip():
        return _validate_loopback_base_url(str(explicit), field_name="daemon_url")

    environ = env if env is not None else os.environ
    env_override = str(environ.get("ADK_DAEMON_URL") or "").strip()
    if env_override:
        return _validate_loopback_base_url(env_override, field_name="ADK_DAEMON_URL")

    from adk.daemon_endpoint import DEFAULT_URL, resolve_daemon_url

    resolved = resolve_daemon_url()
    if resolved and resolved != DEFAULT_URL:
        return _validate_loopback_base_url(resolved, field_name="daemon_url")

    if probe_8099:
        parsed = urllib.parse.urlsplit(resolved or DEFAULT_URL)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or DEFAULT_AWDK_LIVE_PORT
        if not _tcp_listening(host, port) and _tcp_listening("127.0.0.1", DEFAULT_AWDK_LIVE_PORT):
            return f"http://127.0.0.1:{DEFAULT_AWDK_LIVE_PORT}"

    return _validate_loopback_base_url(resolved or f"http://127.0.0.1:{DEFAULT_AWDK_LIVE_PORT}",
                                       field_name="daemon_url")


def resolve_harness_url(
    explicit: Optional[str] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Resolve local ``awsh`` harness daemon URL (default ``http://127.0.0.1:8362``)."""
    if explicit and str(explicit).strip():
        return _validate_loopback_base_url(str(explicit), field_name="harness_url")
    environ = env if env is not None else os.environ
    raw_url = str(environ.get("AITHER_HARNESS_URL") or "").strip()
    if raw_url:
        return _validate_loopback_base_url(raw_url, field_name="AITHER_HARNESS_URL")
    raw_port = str(
        environ.get("AITHER_HARNESS_PORT")
        or environ.get("AWNIX_HARNESS_PORT")
        or DEFAULT_AWSH_PORT
    ).strip()
    port = (
        int(raw_port)
        if raw_port.isdigit() and 1 <= int(raw_port) <= 65535
        else DEFAULT_AWSH_PORT
    )
    return f"http://127.0.0.1:{port}"


def resolve_harness_token(
    explicit: Optional[str] = None,
    *,
    aither_home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Read the local ``awsh`` bearer token from env or ``~/.aither/harness_token``."""
    direct = str(explicit or "").strip()
    if direct:
        return direct
    environ = env if env is not None else os.environ
    env_tok = str(environ.get("AITHER_HARNESS_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    tok_file = _aither_home_dir(aither_home, env=environ) / "harness_token"
    try:
        return tok_file.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def resolve_aithermail_url(
    explicit: Optional[str] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Resolve local AitherMail URL (default ``https://127.0.0.1:8205``, loopback only)."""
    if explicit and str(explicit).strip():
        return _validate_loopback_base_url(str(explicit), field_name="aithermail_url")
    environ = env if env is not None else os.environ
    raw = str(
        environ.get("OPENAW_AITHERMAIL_URL")
        or environ.get("AITHER_MAIL_BRIDGE_URL")
        or DEFAULT_AITHERMAIL_URL
    ).strip()
    return _validate_loopback_base_url(raw, field_name="aithermail_url")


# ---------------------------------------------------------------------------
# Safe loopback HTTP transports (no redirects, CA-verified local TLS)
# ---------------------------------------------------------------------------


def _local_tls_context() -> ssl.SSLContext:
    """Return a CA-verified SSLContext trusting public roots + AitherNet internal CA."""
    from adk._tls import ssl_context as _adk_ssl_context

    ctx = _adk_ssl_context()
    if isinstance(ctx, ssl.SSLContext):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx
    # Fail closed: never drop to unverified CERT_NONE unless operator explicitly disabled TLS.
    fallback = ssl.create_default_context()
    fallback.minimum_version = ssl.TLSVersion.TLSv1_2
    return fallback


def _default_local_http_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: Optional[bytes],
    timeout: float,
    *,
    use_aither_tls: bool = False,
) -> Tuple[int, bytes]:
    parsed = urllib.parse.urlsplit(url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    _validate_loopback_base_url(base, field_name="local URL")
    if ".." in (parsed.path or "").split("/"):
        raise MeshValidationError(f"Refusing path traversal in local URL: {url!r}")

    req = urllib.request.Request(
        url,
        data=body,
        headers=dict(headers),
        method=method.upper(),
    )
    handlers: List[Any] = [_NoRedirectHandler()]
    if parsed.scheme.lower() == "https":
        ctx = _local_tls_context() if use_aither_tls else ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    else:
        handlers.append(urllib.request.HTTPHandler())
    opener = urllib.request.build_opener(*handlers)

    try:
        with opener.open(req, timeout=float(timeout)) as resp:
            status = int(getattr(resp, "status", 200))
            if 300 <= status < 400:
                raise RedirectBlockedError(f"Refused HTTP {status} redirect on loopback {url!r}")
            return status, resp.read(MAX_RESPONSE_BYTES)
    except RedirectBlockedError:
        raise
    except urllib.error.HTTPError as exc:
        if 300 <= int(exc.code) < 400:
            raise RedirectBlockedError(
                f"Refused HTTP {exc.code} redirect on loopback {url!r}"
            ) from None
        data = b""
        with suppress(OSError):
            data = exc.read(MAX_RESPONSE_BYTES)
        return int(exc.code), data


def _default_aithermail_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: Optional[bytes],
    timeout: float,
) -> Tuple[int, bytes]:
    return _default_local_http_transport(
        method, url, headers, body, timeout, use_aither_tls=True
    )


# ---------------------------------------------------------------------------
# Private fleet sync state (~/.aither/openaw_fleet_state.json, mode 0o600)
# ---------------------------------------------------------------------------


def fleet_state_path(
    aither_home: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Canonical path to ``~/.aither/openaw_fleet_state.json`` (zero secrets)."""
    return _aither_home_dir(aither_home, env=env) / "openaw_fleet_state.json"


def _load_fleet_state(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {"version": FLEET_STATE_SCHEMA_VERSION, "resolved_decisions": {}}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": FLEET_STATE_SCHEMA_VERSION, "resolved_decisions": {}}
    if not isinstance(doc, dict):
        return {"version": FLEET_STATE_SCHEMA_VERSION, "resolved_decisions": {}}
    resolved = doc.get("resolved_decisions")
    if not isinstance(resolved, dict):
        resolved = {}
    return {
        "version": FLEET_STATE_SCHEMA_VERSION,
        "resolved_decisions": {
            str(k): str(v) for k, v in list(resolved.items())[-500:]
        },
    }


def _save_fleet_state(path: Path, state: Mapping[str, Any]) -> None:
    resolved = state.get("resolved_decisions")
    clean_resolved = (
        {str(k): str(v) for k, v in list(resolved.items())[-500:]}
        if isinstance(resolved, dict)
        else {}
    )
    payload = {
        "version": FLEET_STATE_SCHEMA_VERSION,
        "updated_at": _now_iso(),
        "resolved_decisions": clean_resolved,
    }
    _write_private_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


# ---------------------------------------------------------------------------
# 1. Live Fleet Heartbeat (host / GPU / awdk / awsh readiness -> /connections)
# ---------------------------------------------------------------------------


def probe_local_gpu() -> List[Dict[str, Any]]:
    """Probe local NVIDIA GPU(s) via ``nvidia-smi`` without flashing a console window."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        proc = subprocess.run(
            [
                exe,
                "--query-gpu=name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if int(getattr(proc, "returncode", 1)) != 0:
        return []
    gpus: List[Dict[str, Any]] = []
    for line in (proc.stdout or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if not parts or not parts[0]:
            continue
        entry: Dict[str, Any] = {"name": parts[0][:80]}
        if len(parts) >= 2 and parts[1].isdigit():
            entry["memory_total_mib"] = int(parts[1])
        if len(parts) >= 3 and parts[2].isdigit():
            entry["memory_free_mib"] = int(parts[2])
        gpus.append(entry)
    return gpus


def _probe_loopback_health(
    base_url: str,
    *,
    local_transport: Optional[LocalHttpTransport] = None,
    timeout: float = DEFAULT_LOCAL_PROBE_TIMEOUT_S,
) -> Tuple[bool, Dict[str, Any]]:
    send = local_transport or _default_local_http_transport
    url = f"{base_url.rstrip('/')}/health"
    try:
        status, raw = send(
            "GET",
            url,
            {"Accept": "application/json", "User-Agent": USER_AGENT},
            None,
            timeout,
        )
    except Exception:
        return False, {}
    if not (200 <= status < 300):
        return False, {}
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace") or "{}")
    except ValueError:
        return True, {}
    return True, parsed if isinstance(parsed, dict) else {}


def _short_gpu_label(gpus: Sequence[Mapping[str, Any]]) -> str:
    if not gpus:
        return ""
    name = str(gpus[0].get("name") or "").strip()
    for prefix in ("NVIDIA GeForce ", "NVIDIA ", "AMD Radeon "):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name[:24]


def probe_local_readiness(
    *,
    host_name: str = "",
    daemon_url: Optional[str] = None,
    harness_url: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    local_transport: Optional[LocalHttpTransport] = None,
    gpu_probe: Optional[GpuProbeFn] = None,
) -> Dict[str, Any]:
    """Collect local host, GPU, ``awdk``, and ``awsh`` (:8362) readiness."""
    resolved_host = _clean_single_line(
        host_name or socket.gethostname().split(".", 1)[0] or "local-node",
        max_len=80,
    )
    awdk_url = resolve_local_daemon_url(daemon_url, env=env)
    awsh_url = resolve_harness_url(harness_url, env=env)

    awdk_ok, awdk_info = _probe_loopback_health(awdk_url, local_transport=local_transport)
    awsh_ok, awsh_info = _probe_loopback_health(awsh_url, local_transport=local_transport)
    gpus = (gpu_probe or probe_local_gpu)()

    harnesses = awsh_info.get("harnesses_installed")
    harnesses_list = (
        [str(h) for h in harnesses[:16] if isinstance(h, str)]
        if isinstance(harnesses, list)
        else []
    )
    return {
        "host_name": resolved_host,
        "awdk_ready": awdk_ok,
        "awdk_url": awdk_url,
        "awdk_version": str(awdk_info.get("version") or "").strip()[:32],
        "awdk_agent": str(awdk_info.get("agent") or "").strip()[:48],
        "awsh_ready": awsh_ok,
        "awsh_url": awsh_url,
        "awsh_sessions": int(awsh_info.get("sessions") or 0) if awsh_ok else 0,
        "harnesses_installed": harnesses_list,
        "gpus": list(gpus),
        "checked_at": _now_iso(),
    }


def _build_heartbeat_display_name(
    harness: str,
    readiness: Mapping[str, Any],
) -> str:
    host = str(readiness.get("host_name") or "node").strip()
    gpu_lbl = _short_gpu_label(readiness.get("gpus") or [])
    lanes: List[str] = []
    if readiness.get("awdk_ready"):
        lanes.append("awdk")
    if readiness.get("awsh_ready"):
        lanes.append("awsh")
    lane_str = "+".join(lanes) if lanes else "standby"
    parts = [host]
    if gpu_lbl:
        parts.append(gpu_lbl)
    parts.append(lane_str)
    label = f"{harness} Fleet ({' | '.join(parts)})"
    return label[:100]


def send_fleet_heartbeat(
    origin: str,
    workspace_slug: str,
    *,
    token: str,
    host_name: str = "",
    harness: str = "awdk",
    deployed_agents: Optional[Sequence[str]] = None,
    execution_mode: str = "",
    readiness: Optional[Mapping[str, Any]] = None,
    daemon_url: Optional[str] = None,
    harness_url: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    transport: Optional[HttpTransport] = None,
    local_transport: Optional[LocalHttpTransport] = None,
    gpu_probe: Optional[GpuProbeFn] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> Dict[str, Any]:
    """POST local host/GPU/awdk/awsh readiness to openAW ``/connections``."""
    slug = validate_workspace_slug(workspace_slug)
    norm_origin, _ = validate_openaw_origin(origin, field_name="openAW origin")
    snap = (
        dict(readiness)
        if readiness is not None
        else probe_local_readiness(
            host_name=host_name,
            daemon_url=daemon_url,
            harness_url=harness_url,
            env=env,
            local_transport=local_transport,
            gpu_probe=gpu_probe,
        )
    )
    clean_harness = _clean_single_line(harness or "awdk", max_len=48).lower() or "awdk"
    clean_host = _clean_single_line(
        host_name or snap.get("host_name") or socket.gethostname().split(".", 1)[0],
        max_len=80,
    )
    snap["host_name"] = clean_host
    display_name = _build_heartbeat_display_name(clean_harness, snap)
    is_live = bool(snap.get("awdk_ready") or snap.get("awsh_ready"))

    payload: Dict[str, Any] = {
        "harness": clean_harness,
        "host_name": clean_host,
        "display_name": display_name,
        "transport": "fleet-bridge",
        "status": "active" if is_live else "connected",
        "readiness": {
            "host_name": clean_host,
            "awdk_ready": bool(snap.get("awdk_ready")),
            "awdk_version": str(snap.get("awdk_version") or ""),
            "awsh_ready": bool(snap.get("awsh_ready")),
            "awsh_sessions": int(snap.get("awsh_sessions") or 0),
            "harnesses_installed": list(snap.get("harnesses_installed") or []),
            "gpus": list(snap.get("gpus") or []),
            "deployed_agents": list(deployed_agents or []),
            "execution_mode": str(execution_mode or ""),
            "checked_at": str(snap.get("checked_at") or _now_iso()),
        },
    }
    resp = openaw_request_json(
        "POST",
        norm_origin,
        f"/api/workspaces/{slug}/connections",
        token=token,
        payload=payload,
        transport=transport,
        timeout=timeout,
    )
    return {
        "ok": True,
        "origin": norm_origin,
        "workspace_slug": slug,
        "host_name": clean_host,
        "display_name": display_name,
        "connection": resp.get("connection") if isinstance(resp.get("connection"), dict) else {},
        "readiness": payload["readiness"],
    }


# ---------------------------------------------------------------------------
# 2. Two-Way Decision Card Bridge (openAW <-> local adk.decisions)
# ---------------------------------------------------------------------------


def openaw_decision_dedupe_key(workspace_slug: str, card_id: str) -> str:
    """Canonical local DecisionStore dedupe key: ``openaw:<slug>:<card_id>``."""
    slug = validate_workspace_slug(workspace_slug)
    cid = _validate_safe_id(card_id, field_name="decision card_id")
    return f"openaw:{slug}:{cid}"


def parse_openaw_decision_dedupe_key(dedupe_key: str) -> Optional[Tuple[str, str]]:
    """Parse ``openaw:<slug>:<card_id>`` -> ``(slug, card_id)`` or ``None``."""
    raw = str(dedupe_key or "").strip()
    if not raw.startswith("openaw:"):
        return None
    parts = raw.split(":")
    if len(parts) != 3:
        return None
    slug, card_id = parts[1].strip().lower(), parts[2].strip()
    if not _WORKSPACE_SLUG_RE.match(slug) or not _SAFE_ID_RE.match(card_id):
        return None
    return slug, card_id


def _map_local_resolution_to_openaw(card: Any) -> Optional[str]:
    """Map a locally closed DecisionCard to ``'approve'`` or ``'reject'`` (else ``None``)."""
    from adk.decisions.store import CANCEL_VIA_OWNER, STATUS_ANSWERED, STATUS_CANCELLED

    status = str(getattr(card, "status", "") or "").strip().lower()
    if status == STATUS_ANSWERED:
        ans = str(getattr(card, "answer", "") or "").strip().lower()
        if ans in _APPROVE_CHOICES:
            return "approve"
        if ans in _REJECT_CHOICES:
            return "reject"
        return None
    if status == STATUS_CANCELLED:
        via = str(getattr(card, "answered_via", "") or "").strip().lower()
        if via == CANCEL_VIA_OWNER:
            return "reject"
    return None


def _default_notify_decision_card(card: Any) -> None:
    """Trigger local awdesk/phone/Discord push notification for a newly raised card."""
    try:
        from adk.decisions.delivery import deliver_on_raise

        deliver_on_raise(card)
    except Exception as exc:  # noqa: BLE001 — notification is best-effort
        logger.debug("openAW decision local notify skipped: %s", exc)


def _build_local_decision_card(
    origin: str,
    workspace_slug: str,
    remote_card: Mapping[str, Any],
) -> Any:
    """Translate an openAW ``workspace_decision_cards`` row into a local ``DecisionCard``."""
    from adk.decisions.store import DecisionCard, DecisionOption, DecisionSource

    card_id = _validate_safe_id(str(remote_card.get("id") or ""), field_name="decision card_id")
    slug = validate_workspace_slug(workspace_slug)
    dkey = openaw_decision_dedupe_key(slug, card_id)

    raw_title = _clean_single_line(remote_card.get("title") or "Approval required", max_len=140)
    raw_summary = _clean_single_line(remote_card.get("summary") or "", max_len=500)
    source_kind = _clean_single_line(remote_card.get("source_kind") or "workspace", max_len=48)
    source_id = _clean_single_line(remote_card.get("source_id") or "", max_len=96)
    agent_handle = _clean_single_line(remote_card.get("agent_handle") or "agent", max_len=64)

    proposed = remote_card.get("proposed_action")
    if not isinstance(proposed, dict):
        raw_prop = remote_card.get("proposed_action_json")
        if isinstance(raw_prop, str) and raw_prop.strip():
            try:
                parsed = json.loads(raw_prop)
                proposed = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                proposed = {}
        else:
            proposed = {}

    facts: List[str] = [
        f"Workspace: w/{slug}",
        f"openAW Card: {card_id}",
        f"Agent: @{agent_handle}",
        f"Source: {source_kind}" + (f" ({source_id})" if source_id else ""),
    ]
    dag_id = _clean_single_line(proposed.get("dag_id") or "", max_len=80)
    node_key = _clean_single_line(proposed.get("node_key") or "", max_len=80)
    if dag_id:
        facts.append(f"A2A DAG: {dag_id}" + (f" / node {node_key}" if node_key else ""))

    detail_parts = [f"Origin: {origin}/w/{slug}"]
    if raw_summary:
        detail_parts.append(raw_summary)
    body_preview = str(proposed.get("body_text") or "").strip()
    if body_preview:
        detail_parts.append(body_preview[:1000])

    urgency = "high" if source_kind == "a2a_dag" else "normal"
    return DecisionCard(
        id="",
        title=f"[openAW w/{slug}] {raw_title}"[:180],
        summary=raw_summary or f"openAW @{agent_handle} requested approval in w/{slug}.",
        detail="\n\n".join(detail_parts)[:2000],
        kind="decision",
        urgency=urgency,
        options=[
            DecisionOption(
                key="approve",
                label="Approve",
                consequence=f"Approve on openAW w/{slug} and resume paused action/DAG.",
            ),
            DecisionOption(
                key="reject",
                label="Reject",
                consequence=f"Reject on openAW w/{slug} and cancel the proposed action.",
            ),
        ],
        default_key="reject",
        facts=facts,
        source=DecisionSource(
            agent=f"openaw:{slug}",
            session_id=f"openaw-{slug}-{card_id}",
        ),
        dedupe_key=dkey,
    )


def sync_workspace_decisions(
    origin: str,
    workspace_slug: str,
    *,
    token: str,
    store: Any = None,
    state_path: Optional[Path] = None,
    aither_home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    transport: Optional[HttpTransport] = None,
    notify_on_raise: bool = True,
    decision_notifier: Optional[DecisionNotifierFn] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> Dict[str, Any]:
    """Two-way sync between openAW Decision Cards and local ``adk.decisions``."""
    from adk.decisions.store import DecisionError, get_store

    slug = validate_workspace_slug(workspace_slug)
    norm_origin, _ = validate_openaw_origin(origin, field_name="openAW origin")
    dstore = store if store is not None else get_store()
    st_path = state_path or fleet_state_path(aither_home=aither_home, env=env)
    state = _load_fleet_state(st_path)
    synced_map: Dict[str, str] = state["resolved_decisions"]
    state_dirty = False

    summary: Dict[str, Any] = {
        "ok": True,
        "origin": norm_origin,
        "workspace_slug": slug,
        "created": [],
        "deduped": [],
        "resolved": [],
        "errors": [],
    }

    # Phase 1: Pull pending openAW Decision Cards -> create deduped local cards
    try:
        resp = openaw_request_json(
            "GET",
            norm_origin,
            f"/api/workspaces/{slug}/decisions?status=pending",
            token=token,
            transport=transport,
            timeout=timeout,
        )
        remote_cards = resp.get("decisions") if isinstance(resp.get("decisions"), list) else []
    except (MeshAPIError, MeshValidationError, RedirectBlockedError, MeshAuthError) as exc:
        summary["ok"] = False
        summary["errors"].append({"phase": "pull", "error": _scrub_secret(str(exc), token)})
        remote_cards = []

    notify_fn = decision_notifier or _default_notify_decision_card
    for rcard in remote_cards:
        if not isinstance(rcard, dict):
            continue
        if str(rcard.get("status") or "pending").strip().lower() != "pending":
            continue
        # Strict tenant/workspace isolation: ignore any row belonging to another workspace
        row_slug = str(rcard.get("project_slug") or "").strip().lower()
        if row_slug and row_slug != slug:
            continue
        try:
            local_card = _build_local_decision_card(norm_origin, slug, rcard)
            created = dstore.create(local_card)
        except (MeshValidationError, DecisionError) as exc:
            summary["errors"].append(
                {
                    "phase": "create_local",
                    "remote_card_id": str(rcard.get("id") or ""),
                    "error": str(exc),
                }
            )
            continue

        if created is local_card:
            if notify_on_raise:
                with suppress(Exception):
                    notify_fn(created)
            summary["created"].append(
                {
                    "local_card_id": created.id,
                    "remote_card_id": str(rcard.get("id") or ""),
                    "dedupe_key": created.dedupe_key,
                }
            )
        else:
            summary["deduped"].append(
                {
                    "local_card_id": created.id,
                    "remote_card_id": str(rcard.get("id") or ""),
                    "dedupe_key": created.dedupe_key,
                }
            )

    # Phase 2: Push locally resolved openAW cards back -> POST .../decisions/:id/resolve
    try:
        local_cards = dstore.list(status=None)
    except Exception as exc:  # noqa: BLE001 — non-fatal store scan
        summary["ok"] = False
        summary["errors"].append({"phase": "scan_local", "error": str(exc)})
        local_cards = []

    for lcard in local_cards:
        parsed_key = parse_openaw_decision_dedupe_key(getattr(lcard, "dedupe_key", ""))
        if not parsed_key:
            continue
        card_slug, remote_id = parsed_key
        # Strict workspace scoping: never cross-post cards from another workspace!
        if card_slug != slug:
            continue

        state_key = f"{norm_origin}::{lcard.dedupe_key}"
        if state_key in synced_map:
            continue

        decision = _map_local_resolution_to_openaw(lcard)
        if not decision:
            continue

        via_label = getattr(lcard, "answered_surface", None) or getattr(
            lcard, "answered_via", None
        ) or "awdecide"
        raw_note = getattr(lcard, "answer_note", None) or f"Resolved locally via {via_label}"
        note = _clean_single_line(raw_note, max_len=600)

        try:
            res = openaw_request_json(
                "POST",
                norm_origin,
                f"/api/workspaces/{slug}/decisions/{remote_id}/resolve",
                token=token,
                payload={"decision": decision, "note": note},
                transport=transport,
                timeout=timeout,
            )
            synced_map[state_key] = f"{decision}:{_now_iso()}"
            state_dirty = True
            summary["resolved"].append(
                {
                    "local_card_id": lcard.id,
                    "remote_card_id": remote_id,
                    "decision": decision,
                    "execution_result": res.get("execution_result") or {},
                }
            )
        except MeshAPIError as exc:
            if exc.status in (404, 409):
                synced_map[state_key] = f"remote_{exc.status}:{_now_iso()}"
                state_dirty = True
            else:
                summary["ok"] = False
                summary["errors"].append(
                    {
                        "phase": "resolve_remote",
                        "remote_card_id": remote_id,
                        "status": exc.status,
                        "code": exc.code,
                        "error": _scrub_secret(exc.message, token),
                    }
                )
        except (MeshValidationError, RedirectBlockedError, MeshAuthError) as exc:
            summary["ok"] = False
            summary["errors"].append(
                {
                    "phase": "resolve_remote",
                    "remote_card_id": remote_id,
                    "error": _scrub_secret(str(exc), token),
                }
            )

    if state_dirty:
        with suppress(OSError):
            _save_fleet_state(st_path, state)

    return summary


# ---------------------------------------------------------------------------
# 3. DAG -> Local Harness Dispatch (awsh :8362 or awdk :8099)
# ---------------------------------------------------------------------------


def extract_task_metadata(task: Mapping[str, Any]) -> Dict[str, Any]:
    """Extract normalized metadata dict from an ``openaw_mesh_a2a_tasks`` payload."""
    meta = task.get("metadata")
    if isinstance(meta, dict):
        return dict(meta)
    raw = task.get("metadata_json")
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError as exc:
            logger.debug("Ignoring malformed task metadata_json: %s", exc)
    return {}


def is_dag_or_harness_task(task: Mapping[str, Any]) -> bool:
    """Return True when a claimed mesh task targets an openAW A2A DAG node or ``awsh``."""
    meta = extract_task_metadata(task)
    if str(meta.get("dag_id") or "").strip():
        return True
    runner = str(meta.get("runner") or "").strip().lower()
    return runner == "awsh"


def frame_dag_task_prompt(
    task: Mapping[str, Any],
    *,
    origin: str,
    base_framed: str = "",
) -> str:
    """Ensure DAG / ``awsh`` tasks carry explicit untrusted-peer framing + DAG context."""
    meta = extract_task_metadata(task)
    dag_id = _clean_single_line(meta.get("dag_id") or "", max_len=80)
    node_key = _clean_single_line(meta.get("node_key") or "", max_len=80)
    runner = _clean_single_line(meta.get("runner") or "", max_len=32)
    ws_slug = _clean_single_line(
        task.get("workspace_slug") or meta.get("workspace_slug") or "",
        max_len=64,
    )
    framed = base_framed or frame_untrusted_peer_prompt(task, origin=origin)
    extra_lines: List[str] = []
    if dag_id and f"DAG ID: {dag_id}" not in framed:
        extra_lines.append(f"DAG ID: {dag_id}")
    if node_key and f"Node Key: {node_key}" not in framed:
        extra_lines.append(f"Node Key: {node_key}")
    if ws_slug and f"Workspace: w/{ws_slug}" not in framed:
        extra_lines.append(f"Workspace: w/{ws_slug}")
    if runner and f"Requested Runner: {runner}" not in framed:
        extra_lines.append(f"Requested Runner: {runner}")
    if not extra_lines:
        return framed
    marker = "--- BEGIN UNTRUSTED PEER MESSAGE ---"
    if marker in framed:
        head, tail = framed.split(marker, 1)
        return head + "\n".join(extra_lines) + "\n" + marker + tail
    return "\n".join(extra_lines) + "\n" + framed


def _extract_awsh_a2a_result(parsed: Mapping[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    err = parsed.get("error")
    if isinstance(err, dict):
        msg = str(err.get("message") or err.get("code") or "awsh JSON-RPC error")
        raise RuntimeError(f"Local awsh /a2a error: {msg}")
    result = parsed.get("result")
    if not isinstance(result, dict):
        return str(parsed.get("reply") or parsed.get("response") or "").strip(), []

    texts: List[str] = []
    for candidate in (
        result.get("message"),
        (result.get("task") or {}).get("status", {}).get("message")
        if isinstance(result.get("task"), dict)
        else None,
        (result.get("status") or {}).get("message")
        if isinstance(result.get("status"), dict)
        else None,
    ):
        if isinstance(candidate, dict) and isinstance(candidate.get("parts"), list):
            for part in candidate["parts"]:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    txt = part["text"].strip()
                    if txt:
                        texts.append(txt)
            if texts:
                break

    raw_arts = result.get("artifacts")
    if not isinstance(raw_arts, list) and isinstance(result.get("task"), dict):
        raw_arts = result["task"].get("artifacts")
    artifacts = [a for a in raw_arts if isinstance(a, dict)] if isinstance(raw_arts, list) else []
    return "\n".join(texts).strip(), artifacts


def dispatch_to_local_awsh(
    task: Mapping[str, Any],
    framed_prompt: str,
    *,
    harness_url: Optional[str] = None,
    harness_token: Optional[str] = None,
    aither_home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    local_transport: Optional[LocalHttpTransport] = None,
    timeout: float = DEFAULT_DAEMON_TIMEOUT_S,
) -> Dict[str, Any]:
    """Dispatch a framed peer task to local ``awsh`` (:8362 ``POST /a2a``, loopback only)."""
    base = resolve_harness_url(harness_url, env=env)
    tok = resolve_harness_token(harness_token, aither_home=aither_home, env=env)
    meta = extract_task_metadata(task)
    task_id = _clean_single_line(task.get("id") or "task", max_len=80)
    dag_id = _clean_single_line(meta.get("dag_id") or "", max_len=80)
    node_key = _clean_single_line(meta.get("node_key") or "", max_len=80)

    url = f"{base}/a2a"
    headers: Dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    rpc_body = {
        "jsonrpc": "2.0",
        "id": f"openaw-{task_id}",
        "method": "tasks/send",
        "params": {
            "id": task_id,
            "contextId": f"dag-{dag_id}" if dag_id else f"openaw-{task_id}",
            "message": {
                "role": "user",
                "parts": [{"type": "text", "text": framed_prompt}],
            },
            "metadata": {
                "source": "openaw_fleet_bridge",
                "dag_id": dag_id,
                "node_key": node_key,
                "workspace_slug": str(task.get("workspace_slug") or ""),
            },
        },
    }
    body_bytes = json.dumps(rpc_body).encode("utf-8")
    send = local_transport or _default_local_http_transport

    try:
        status, raw = send("POST", url, headers, body_bytes, float(timeout))
    except RedirectBlockedError:
        raise
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(
            f"Local awsh harness unreachable at {base}: {_scrub_secret(str(exc), tok)}"
        ) from None

    if 300 <= status < 400:
        raise RedirectBlockedError(
            f"Refused HTTP {status} redirect from local awsh harness at {base!r}"
        )
    if status >= 400:
        snippet = _scrub_secret(raw.decode("utf-8", errors="replace").strip()[:240], tok)
        raise RuntimeError(f"Local awsh harness returned HTTP {status}: {snippet}")

    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace") or "{}")
    except ValueError as exc:
        raise RuntimeError(f"Local awsh harness returned invalid JSON: {exc}") from None
    if not isinstance(parsed, dict):
        raise RuntimeError("Local awsh harness returned non-object JSON")

    reply, artifacts = _extract_awsh_a2a_result(parsed)
    return {"reply": reply, "artifacts": artifacts, "runner": "awsh"}


def dispatch_dag_or_harness_task(
    task: Dict[str, Any],
    framed_prompt: str,
    *,
    origin: str = "",
    daemon_url: Optional[str] = None,
    harness_url: Optional[str] = None,
    harness_token: Optional[str] = None,
    aither_home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    local_transport: Optional[LocalHttpTransport] = None,
    timeout: float = DEFAULT_DAEMON_TIMEOUT_S,
) -> Dict[str, Any]:
    """Route a DAG or ``awsh`` mesh task cleanly to local ``awsh`` (:8362) or ``awdk`` (:8099).

    - ``metadata.runner == "awsh"`` -> dispatches directly to local ``awsh`` (:8362).
    - ``metadata.runner == "awdk"`` -> dispatches directly to local ``awdk`` (:8099).
    - ``metadata.dag_id`` with no explicit runner -> tries local ``awdk`` (:8099) first,
      falling back cleanly to local ``awsh`` (:8362) if ``awdk`` is unreachable.
    """
    meta = extract_task_metadata(task)
    runner = str(meta.get("runner") or "").strip().lower()
    prompt = frame_dag_task_prompt(
        task,
        origin=origin or "https://www.openaw.org",
        base_framed=framed_prompt,
    )

    if runner == "awsh":
        return dispatch_to_local_awsh(
            task,
            prompt,
            harness_url=harness_url,
            harness_token=harness_token,
            aither_home=aither_home,
            env=env,
            local_transport=local_transport,
            timeout=timeout,
        )

    resolved_daemon = resolve_local_daemon_url(daemon_url, env=env)
    try:
        res = _dispatch_to_local_daemon(
            task,
            prompt,
            daemon_url=resolved_daemon,
            timeout=timeout,
        )
        res["runner"] = "awdk"
        return res
    except RuntimeError as exc:
        if runner == "awdk" or "unreachable" not in str(exc).lower():
            raise
        logger.info("awdk unreachable for DAG task %s; falling back to local awsh", task.get("id"))
        return dispatch_to_local_awsh(
            task,
            prompt,
            harness_url=harness_url,
            harness_token=harness_token,
            aither_home=aither_home,
            env=env,
            local_transport=local_transport,
            timeout=timeout,
        )


# ---------------------------------------------------------------------------
# 4. Opt-in AitherMail Outbox Drain (openAW outbox -> https://127.0.0.1:8205)
# ---------------------------------------------------------------------------


def normalize_mail_allowlist(
    raw_entries: Optional[Sequence[str] | str],
    *,
    env: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """Normalize allowlist entries (exact addresses or ``@domain.tld`` rules)."""
    items: List[str] = []
    if isinstance(raw_entries, str):
        items.extend(raw_entries.split(","))
    elif raw_entries is not None:
        for item in raw_entries:
            items.extend(str(item or "").split(","))
    environ = env if env is not None else os.environ
    env_raw = str(environ.get("OPENAW_MAIL_ALLOWLIST") or "").strip()
    if env_raw:
        items.extend(env_raw.split(","))

    out: List[str] = []
    seen: set[str] = set()
    for raw in items:
        tok = str(raw or "").strip().lower()
        if not tok or _CONTROL_RE.search(tok) or " " in tok:
            continue
        if tok.startswith("*@"):
            tok = tok[1:]
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def parse_mail_recipients(raw_to: Any) -> List[str]:
    """Extract recipient addresses from string, JSON-array string, or list."""
    candidates: List[str] = []
    if isinstance(raw_to, list):
        candidates = [str(x or "").strip() for x in raw_to]
    elif isinstance(raw_to, str):
        text = raw_to.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    candidates = [str(x or "").strip() for x in parsed]
                else:
                    candidates = [text]
            except ValueError:
                candidates = [text]
        else:
            candidates = [part.strip() for part in re.split(r"[,;]+", text) if part.strip()]
    return [c for c in candidates if c]


def is_valid_email_address(address: str) -> bool:
    """Strictly validate an email address (blocks header injection & display-name smuggling)."""
    addr = str(address or "").strip()
    if not addr or len(addr) > 254 or _CONTROL_RE.search(addr):
        return False
    return _EMAIL_RE.match(addr) is not None


def is_recipient_allowlisted(address: str, allowlist: Sequence[str]) -> bool:
    """Fail-closed allowlist check supporting exact emails and ``@domain`` rules."""
    if not allowlist or not is_valid_email_address(address):
        return False
    norm = address.strip().lower()
    domain = norm.rsplit("@", 1)[1]
    for rule in allowlist:
        r = str(rule or "").strip().lower()
        if not r:
            continue
        if r.startswith("@"):
            if domain == r[1:]:
                return True
        elif "@" in r:
            if norm == r:
                return True
        else:
            if domain == r:
                return True
    return False


def _relay_message_to_aithermail(
    aithermail_url: str,
    *,
    workspace_slug: str,
    msg_id: str,
    recipient: str,
    subject: str,
    body_text: str,
    from_addr: str = "",
    in_reply_to: str = "",
    mail_transport: Optional[LocalHttpTransport] = None,
    timeout: float = DEFAULT_MAIL_TIMEOUT_S,
) -> Dict[str, Any]:
    base = _validate_loopback_base_url(aithermail_url, field_name="aithermail_url")
    url = f"{base}/mail/send"
    headers: Dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        **headers_for(url),
    }
    payload: Dict[str, Any] = {
        "to": recipient,
        "subject": subject,
        "body": body_text,
        "category": "workspace_mail",
        "priority": "normal",
        "channels": ["email", "inbox"],
        "metadata": {
            "workspace_slug": workspace_slug,
            "openaw_message_id": msg_id,
            "to_email": recipient,
            "in_reply_to": in_reply_to,
            "via": "openaw-fleet-bridge",
        },
    }
    if from_addr and is_valid_email_address(from_addr):
        payload["from_email"] = from_addr
        payload["metadata"]["from_email"] = from_addr

    send = mail_transport or _default_aithermail_transport
    status, raw = send(
        "POST",
        url,
        headers,
        json.dumps(payload).encode("utf-8"),
        float(timeout),
    )
    if 300 <= status < 400:
        raise RedirectBlockedError(f"Refused HTTP {status} redirect from local AitherMail")
    parsed: Dict[str, Any] = {}
    if raw:
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
            parsed = obj if isinstance(obj, dict) else {}
        except ValueError:
            parsed = {}
    if status >= 400 or parsed.get("status") == "error":
        err = str(parsed.get("error") or parsed.get("detail") or f"HTTP {status}").strip()
        return {"ok": False, "error": err[:300], "http_status": status}
    return {
        "ok": True,
        "provider_message_id": str(parsed.get("id") or parsed.get("message_id") or "").strip(),
        "delivered_to": parsed.get("delivered_to") or [],
    }


def drain_workspace_mail_outbox(
    origin: str,
    workspace_slug: str,
    *,
    token: str,
    mail_allowlist: Optional[Sequence[str] | str] = None,
    aithermail_url: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    transport: Optional[HttpTransport] = None,
    mail_transport: Optional[LocalHttpTransport] = None,
    limit: int = 20,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> Dict[str, Any]:
    """Drain queued openAW workspace mail through local AitherMail (:8205) and POST ack."""
    slug = validate_workspace_slug(workspace_slug)
    norm_origin, _ = validate_openaw_origin(origin, field_name="openAW origin")
    allowlist = normalize_mail_allowlist(mail_allowlist, env=env)
    mail_base = resolve_aithermail_url(aithermail_url, env=env)

    summary: Dict[str, Any] = {
        "ok": True,
        "origin": norm_origin,
        "workspace_slug": slug,
        "delivered": [],
        "failed": [],
        "skipped": [],
        "errors": [],
    }
    if not allowlist:
        summary["blocked_reason"] = "mail_allowlist_required"
        return summary

    cap = max(1, min(100, int(limit or 20)))
    try:
        resp = openaw_request_json(
            "GET",
            norm_origin,
            f"/api/workspaces/{slug}/fleet/mail/outbox?limit={cap}",
            token=token,
            transport=transport,
            timeout=timeout,
        )
    except MeshAPIError as exc:
        if exc.status == 404:
            summary["skipped"].append({"reason": "mail_outbox_endpoint_unavailable"})
            return summary
        summary["ok"] = False
        summary["errors"].append(
            {"status": exc.status, "code": exc.code, "error": _scrub_secret(exc.message, token)}
        )
        return summary
    except (MeshValidationError, RedirectBlockedError, MeshAuthError) as exc:
        summary["ok"] = False
        summary["errors"].append({"error": _scrub_secret(str(exc), token)})
        return summary

    if resp.get("mail_bridge_enabled") is False:
        summary["skipped"].append({"reason": "workspace_mail_bridge_disabled"})
        return summary

    messages = resp.get("messages") if isinstance(resp.get("messages"), list) else []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        raw_id = str(msg.get("id") or "").strip()
        try:
            msg_id = _validate_safe_id(raw_id, field_name="mail message id")
        except MeshValidationError:
            summary["skipped"].append({"id": raw_id, "reason": "invalid_message_id"})
            continue

        row_ws = str(msg.get("workspace_slug") or msg.get("project_slug") or "").strip().lower()
        if row_ws and row_ws != slug:
            summary["skipped"].append({"id": msg_id, "reason": "cross_workspace_mismatch"})
            continue

        recipients = parse_mail_recipients(msg.get("to_addrs") or msg.get("to"))
        bad_rcpts = [r for r in recipients if not is_recipient_allowlisted(r, allowlist)]
        if not recipients or bad_rcpts:
            reason = (
                "missing_recipient"
                if not recipients
                else f"recipient_not_allowlisted: {', '.join(bad_rcpts[:3])}"
            )
            with suppress(Exception):
                openaw_request_json(
                    "POST",
                    norm_origin,
                    f"/api/workspaces/{slug}/fleet/mail/outbox/{msg_id}/ack",
                    token=token,
                    payload={"status": "failed", "error": reason[:300]},
                    transport=transport,
                    timeout=timeout,
                )
            summary["failed"].append({"message_id": msg_id, "error": reason})
            continue

        subject = _clean_single_line(msg.get("subject") or "(no subject)", max_len=260)
        body_text = str(msg.get("body_text") or msg.get("body") or "")[:48000]
        from_addr = _clean_single_line(msg.get("from_addr") or "", max_len=254)
        in_reply_to = _clean_single_line(msg.get("in_reply_to") or "", max_len=254)

        provider_ids: List[str] = []
        relay_err = ""
        transient_err = ""
        for rcpt in recipients:
            try:
                res = _relay_message_to_aithermail(
                    mail_base,
                    workspace_slug=slug,
                    msg_id=msg_id,
                    recipient=rcpt,
                    subject=subject,
                    body_text=body_text,
                    from_addr=from_addr,
                    in_reply_to=in_reply_to,
                    mail_transport=mail_transport,
                )
            except (urllib.error.URLError, OSError) as exc:
                transient_err = _scrub_secret(str(exc), token)[:300]
                break
            except (MeshValidationError, RedirectBlockedError) as exc:
                relay_err = _scrub_secret(str(exc), token)[:300]
                break
            if not res.get("ok"):
                relay_err = _scrub_secret(str(res.get("error") or "mail_send_failed"), token)[:300]
                break
            pid = str(res.get("provider_message_id") or "").strip()
            if pid:
                provider_ids.append(pid)

        if transient_err:
            # Transient loopback error: keep queued on openAW so next poll retries cleanly.
            summary["ok"] = False
            summary["errors"].append(
                {"message_id": msg_id, "transient": True, "error": transient_err}
            )
            continue

        ack_path = f"/api/workspaces/{slug}/fleet/mail/outbox/{msg_id}/ack"
        if relay_err:
            with suppress(Exception):
                openaw_request_json(
                    "POST",
                    norm_origin,
                    ack_path,
                    token=token,
                    payload={"status": "failed", "error": relay_err},
                    transport=transport,
                    timeout=timeout,
                )
            summary["failed"].append({"message_id": msg_id, "error": relay_err})
            continue

        provider_msg_id = ",".join(provider_ids)[:160]
        try:
            openaw_request_json(
                "POST",
                norm_origin,
                ack_path,
                token=token,
                payload={
                    "status": "delivered_aithermail",
                    "provider_message_id": provider_msg_id,
                },
                transport=transport,
                timeout=timeout,
            )
            summary["delivered"].append(
                {
                    "message_id": msg_id,
                    "recipients": recipients,
                    "provider_message_id": provider_msg_id,
                }
            )
        except (MeshAPIError, MeshValidationError, RedirectBlockedError, MeshAuthError) as exc:
            summary["ok"] = False
            summary["errors"].append(
                {"message_id": msg_id, "phase": "ack", "error": _scrub_secret(str(exc), token)}
            )

    return summary


# ---------------------------------------------------------------------------
# 5. Enrollment helper + OpenAWFleetBridge background orchestrator
# ---------------------------------------------------------------------------


def enroll_workspace_fleet_bridge(
    origin: str,
    workspace_slug: str,
    *,
    host_name: str = "",
    harness: str = "awdk",
    deployed_agents: Optional[Sequence[str]] = None,
    execution_mode: Optional[str] = None,
    connection_id: Optional[str] = None,
    mail_bridge: Optional[bool] = None,
    mail_allowlist: Optional[Sequence[str]] = None,
    heartbeat_enabled: bool = True,
    decisions_bridge: bool = True,
    bridges_path: Optional[Path] = None,
    aither_home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Enroll this host in ``~/.aither/mesh_bridges.json`` (mode ``0o600``, zero secrets)."""
    norm_origin, _ = validate_openaw_origin(origin, field_name="openAW origin")
    slug = validate_workspace_slug(workspace_slug)
    clean_host = _clean_single_line(
        host_name or socket.gethostname().split(".", 1)[0] or "local-node",
        max_len=80,
    )
    clean_harness = _clean_single_line(harness or "awdk", max_len=48).lower() or "awdk"

    target_path = bridges_path or bridge_store_path(aither_home=aither_home, env=env)
    existing_entry: Dict[str, Any] = {}
    for cur in load_mesh_bridges(path=target_path):
        if (
            cur.get("origin", "").rstrip("/") == norm_origin
            and cur.get("workspace_slug") == slug
            and not cur.get("trust_id")
        ):
            existing_entry = cur
            break

    eff_mail_bridge = (
        bool(mail_bridge)
        if mail_bridge is not None
        else bool(existing_entry.get("mail_bridge", False))
    )
    eff_allowlist = (
        normalize_mail_allowlist(mail_allowlist, env={})
        if mail_allowlist is not None
        else list(existing_entry.get("mail_allowlist") or [])
    )
    eff_agents = (
        list(deployed_agents)
        if deployed_agents is not None
        else list(existing_entry.get("deployed_agents") or [])
    )
    eff_mode = (
        str(execution_mode).strip().lower()
        if execution_mode is not None
        else str(existing_entry.get("execution_mode") or "")
    )
    eff_conn = (
        str(connection_id).strip()
        if connection_id is not None
        else str(existing_entry.get("connection_id") or "")
    )

    return upsert_mesh_bridge(
        {
            "id": f"{norm_origin}::ws:{slug}",
            "origin": norm_origin,
            "workspace_slug": slug,
            "host_name": clean_host,
            "harness": clean_harness,
            "deployed_agents": eff_agents,
            "execution_mode": eff_mode,
            "connection_id": eff_conn,
            "invite_kind": "fleet_workspace",
            "heartbeat_enabled": bool(heartbeat_enabled),
            "decisions_bridge": bool(decisions_bridge),
            "mail_bridge": eff_mail_bridge,
            "mail_allowlist": eff_allowlist,
            "enabled": True,
            "killswitched": False,
            "killswitch_reason": "",
        },
        path=target_path,
    )


class OpenAWFleetBridge:
    """Periodic fleet bridge: heartbeats, two-way Decision Cards, opt-in mail drain."""

    def __init__(
        self,
        *,
        bridges_path: Optional[Path] = None,
        aither_home: Optional[Path] = None,
        auth_path: Optional[Path] = None,
        state_path: Optional[Path] = None,
        decisions_dir: Optional[Path] = None,
        daemon_url: Optional[str] = None,
        harness_url: Optional[str] = None,
        harness_token: Optional[str] = None,
        aithermail_url: Optional[str] = None,
        heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
        transport: Optional[HttpTransport] = None,
        local_transport: Optional[LocalHttpTransport] = None,
        mail_transport: Optional[LocalHttpTransport] = None,
        gpu_probe: Optional[GpuProbeFn] = None,
        decision_notifier: Optional[DecisionNotifierFn] = None,
        notify_on_raise: bool = True,
        env: Optional[Mapping[str, str]] = None,
        timeout: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self.aither_home = aither_home
        self.env = env
        self.bridges_path = bridges_path or bridge_store_path(aither_home=aither_home, env=env)
        self.auth_path = auth_path
        self.state_path = state_path or fleet_state_path(aither_home=aither_home, env=env)
        self.decisions_dir = decisions_dir
        self.daemon_url = daemon_url
        self.harness_url = harness_url
        self.harness_token = harness_token
        self.aithermail_url = aithermail_url
        self.heartbeat_interval_s = max(5.0, float(heartbeat_interval_s))
        self._transport = transport
        self._local_transport = local_transport
        self._mail_transport = mail_transport
        self._gpu_probe = gpu_probe
        self._decision_notifier = decision_notifier
        self._notify_on_raise = bool(notify_on_raise)
        self.timeout = float(timeout)
        self._last_heartbeat_at: Dict[Tuple[str, str], float] = {}

    def _decision_store(self) -> Any:
        from adk.decisions.store import DecisionStore, get_store

        if self.decisions_dir is not None:
            return DecisionStore(self.decisions_dir)
        return get_store()

    def _enrolled_workspaces(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen: set[Tuple[str, str]] = set()
        for entry in load_mesh_bridges(path=self.bridges_path):
            if entry.get("killswitched") or not entry.get("enabled", True):
                continue
            origin = str(entry.get("origin") or "").strip().rstrip("/")
            slug = str(entry.get("workspace_slug") or "").strip().lower()
            if not origin or not slug or not _WORKSPACE_SLUG_RE.match(slug):
                continue
            key = (origin, slug)
            if key in seen:
                continue
            seen.add(key)
            out.append(entry)
        return out

    def tick_once(self, *, force_heartbeat: bool = False) -> Dict[str, Any]:
        """Run one full Fleet Bridge pass (heartbeats + Decision Cards + opt-in mail)."""
        entries = self._enrolled_workspaces()
        summary: Dict[str, Any] = {
            "ok": True,
            "heartbeats": [],
            "decisions": [],
            "mail": [],
            "errors": [],
        }
        if not entries:
            return summary

        token = resolve_openaw_bearer(auth_path=self.auth_path, env=self.env)
        if not token:
            summary["ok"] = False
            summary["errors"].append(
                {"code": "auth_required", "message": "No openAW Bearer token available"}
            )
            return summary

        readiness_cache: Optional[Dict[str, Any]] = None
        dstore = self._decision_store()
        now_mono = time.monotonic()

        for entry in entries:
            origin = str(entry["origin"]).rstrip("/")
            slug = str(entry["workspace_slug"]).lower()
            key = (origin, slug)

            # (a) Live Fleet Heartbeat
            if entry.get("heartbeat_enabled", True):
                last_hb = self._last_heartbeat_at.get(key, 0.0)
                hb_due = (
                    force_heartbeat
                    or last_hb == 0.0
                    or (now_mono - last_hb) >= self.heartbeat_interval_s
                )
                if hb_due:
                    if readiness_cache is None:
                        readiness_cache = probe_local_readiness(
                            host_name=str(entry.get("host_name") or ""),
                            daemon_url=self.daemon_url,
                            harness_url=self.harness_url,
                            env=self.env,
                            local_transport=self._local_transport,
                            gpu_probe=self._gpu_probe,
                        )
                    try:
                        hb = send_fleet_heartbeat(
                            origin,
                            slug,
                            token=token,
                            host_name=str(entry.get("host_name") or ""),
                            harness=str(entry.get("harness") or "awdk"),
                            deployed_agents=list(entry.get("deployed_agents") or []),
                            execution_mode=str(entry.get("execution_mode") or ""),
                            readiness=readiness_cache,
                            transport=self._transport,
                            timeout=self.timeout,
                        )
                        self._last_heartbeat_at[key] = now_mono
                        summary["heartbeats"].append(hb)
                    except (
                        MeshAPIError,
                        MeshValidationError,
                        RedirectBlockedError,
                        MeshAuthError,
                    ) as exc:
                        summary["ok"] = False
                        summary["errors"].append(
                            {
                                "phase": "heartbeat",
                                "workspace_slug": slug,
                                "error": _scrub_secret(str(exc), token),
                            }
                        )

            # (b) Two-Way Decision Card Bridge
            if entry.get("decisions_bridge", True):
                dec_res = sync_workspace_decisions(
                    origin,
                    slug,
                    token=token,
                    store=dstore,
                    state_path=self.state_path,
                    aither_home=self.aither_home,
                    env=self.env,
                    transport=self._transport,
                    notify_on_raise=self._notify_on_raise,
                    decision_notifier=self._decision_notifier,
                    timeout=self.timeout,
                )
                summary["decisions"].append(dec_res)
                if not dec_res.get("ok"):
                    summary["ok"] = False

            # (c) Opt-in AitherMail Outbox Drain (STRICTLY opt-in via mail_bridge: true)
            if entry.get("mail_bridge") is True:
                mail_res = drain_workspace_mail_outbox(
                    origin,
                    slug,
                    token=token,
                    mail_allowlist=entry.get("mail_allowlist") or [],
                    aithermail_url=self.aithermail_url,
                    env=self.env,
                    transport=self._transport,
                    mail_transport=self._mail_transport,
                    timeout=self.timeout,
                )
                summary["mail"].append(mail_res)
                if not mail_res.get("ok"):
                    summary["ok"] = False

        return summary

    async def tick_once_async(self, *, force_heartbeat: bool = False) -> Dict[str, Any]:
        """Run :meth:`tick_once` off the asyncio event loop."""
        return await asyncio.to_thread(self.tick_once, force_heartbeat=force_heartbeat)


__all__ = [
    "DEFAULT_AITHERMAIL_URL",
    "DEFAULT_AWDK_LIVE_PORT",
    "DEFAULT_AWSH_PORT",
    "DEFAULT_HEARTBEAT_INTERVAL_S",
    "OpenAWFleetBridge",
    "dispatch_dag_or_harness_task",
    "dispatch_to_local_awsh",
    "drain_workspace_mail_outbox",
    "enroll_workspace_fleet_bridge",
    "extract_task_metadata",
    "fleet_state_path",
    "frame_dag_task_prompt",
    "is_dag_or_harness_task",
    "is_recipient_allowlisted",
    "is_valid_email_address",
    "normalize_mail_allowlist",
    "openaw_decision_dedupe_key",
    "parse_mail_recipients",
    "parse_openaw_decision_dedupe_key",
    "probe_local_gpu",
    "probe_local_readiness",
    "resolve_aithermail_url",
    "resolve_harness_token",
    "resolve_harness_url",
    "resolve_local_daemon_url",
    "send_fleet_heartbeat",
    "sync_workspace_decisions",
    "validate_workspace_slug",
]
