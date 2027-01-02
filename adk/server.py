"""FastAPI server wrapping an AitherAgent — OpenAI-compatible + Genesis-compatible.

Supports two modes:
- Single agent: `aither-serve --identity aither`
- Fleet mode:   `aither-serve --fleet fleet.yaml` or `aither-serve --agents aither,lyra,demiurge`
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import hmac
import inspect
import ipaddress
import json
import logging
import math
import os
import re
import socket
import sys
import time
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Optional
from adk.device_class import resolve_stored  # noqa: E402

import httpx
from urllib.parse import quote
from fastapi import (
    FastAPI,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi import Response
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)

from adk import __version__
from adk import browser_grant as _browser_grant
from adk import extension_pair as _extension_pair
from adk import local_auth as _local_auth
from adk import node_commands
from adk._tls import ssl_context, tls_verify
from adk.agent import AitherAgent, AgentResponse
from adk.config import Config
from adk.identity import list_identities, load_identity
from adk.llm import LLMRouter, Message
from adk.llm.base import normalize_message_objects, normalize_system_messages
from adk.metrics import get_metrics
from adk.trace import TraceMiddleware, get_trace_id, new_trace

# The daemon fingerprints its OWN package at launch so a probe can tell whether the code
# on disk is the code that is running. A long-lived process that imported before an edit
# keeps serving old code while every file-level read shows the fix; the watchdog's
# capability check compares this against a fresh compute and replaces a stale daemon.
try:
    from adk.code_fingerprint import STARTUP as _CODE_FINGERPRINT
except Exception as _fp_exc:  # noqa: BLE001 — fingerprinting must never stop the daemon
    _CODE_FINGERPRINT = f"unavailable:{type(_fp_exc).__name__}"
_STARTED_AT = time.time()

logger = logging.getLogger("adk.server")

_WEBUI_CACHE: str | None = None

# Secret names are used to build vault paths, so constrain them rather than
# trusting whatever the browser sends.
_SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")

# On the public domain only the IdP serves /auth/handoff/mint. Every other host there
# (api., gateway., mcp., the apex, www., any retired name that 301s) holds an Identity
# login but no mint, so a handoff aimed at one is redirected to the IdP
# (see _handoff_identity_base). A rule, not a list: a list missed every host nobody
# enumerated and had to carry retired names to keep old profiles working.
_PUBLIC_DOMAIN = "aitherium.com"
_PUBLIC_IDP_HOST = "idp.aitherium.com"
_CLIENT_DISCONNECTED = object()
_PROXY_HEADERS = frozenset({
    "x-forwarded-for",
    "cf-connecting-ip",
    "forwarded",
    "x-real-ip",
    "true-client-ip",
    "x-forwarded-host",
    "x-forwarded-proto",
    "via",
})


def _asgi_spec_version(request: Request) -> tuple[int, ...]:
    """Return ``scope['asgi']['spec_version']`` as a tuple of ints, e.g. ``(2, 3)``."""
    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict):
        return (2, 0)
    asgi_info = scope.get("asgi")
    if not isinstance(asgi_info, dict):
        return (2, 0)
    raw = str(asgi_info.get("spec_version") or "2.0")
    parts: list[int] = []
    for tok in raw.split(".")[:2]:
        try:
            parts.append(int(tok))
        except ValueError:
            parts.append(0)
    while len(parts) < 2:
        parts.append(0)
    return tuple(parts)


async def _wait_for_http_disconnect(request: Request) -> None:
    """Wait until the ASGI connection delivers ``http.disconnect``."""
    receive = getattr(request, "receive", None)
    if receive is None:
        await asyncio.Event().wait()
        return
    while True:
        try:
            message = await receive()
        except asyncio.CancelledError:
            raise
        except TypeError:
            # Non-ASGI mock request in unit tests: wait until cancelled.
            await asyncio.Event().wait()
            return
        except (OSError, RuntimeError) as exc:
            logger.debug("request.receive() ended during disconnect watch: %s", exc)
            return
        if not isinstance(message, dict) or message.get("type") == "http.disconnect":
            return


async def _run_until_disconnect(request: Request, coro):
    """Await *coro* and cancel it immediately if *request* disconnects."""
    receive = getattr(request, "receive", None)
    if receive is None:
        return await coro

    work_task = asyncio.ensure_future(coro)
    disc_task = asyncio.ensure_future(_wait_for_http_disconnect(request))
    try:
        done, _ = await asyncio.wait(
            {work_task, disc_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if work_task in done:
            return work_task.result()
        work_task.cancel()
        await asyncio.gather(work_task, return_exceptions=True)
        return _CLIENT_DISCONNECTED
    except asyncio.CancelledError:
        if not work_task.done():
            work_task.cancel()
            await asyncio.gather(work_task, return_exceptions=True)
        raise
    finally:
        if not disc_task.done():
            disc_task.cancel()
        await asyncio.gather(disc_task, return_exceptions=True)


async def _stream_until_disconnect(request: Request, agen):
    """Ensure a streaming generator closes on disconnect (incl. ASGI >= 2.4)."""
    if _asgi_spec_version(request) < (2, 4) or getattr(request, "receive", None) is None:
        try:
            async for item in agen:
                yield item
        finally:
            aclose = getattr(agen, "aclose", None)
            if aclose is not None:
                await aclose()
        return

    disc_task = asyncio.ensure_future(_wait_for_http_disconnect(request))
    try:
        while True:
            next_task = asyncio.ensure_future(agen.__anext__())
            done, _ = await asyncio.wait(
                {next_task, disc_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if next_task in done:
                try:
                    yield next_task.result()
                except StopAsyncIteration:
                    break
            else:
                next_task.cancel()
                await asyncio.gather(next_task, return_exceptions=True)
                break
    finally:
        if not disc_task.done():
            disc_task.cancel()
        await asyncio.gather(disc_task, return_exceptions=True)
        aclose = getattr(agen, "aclose", None)
        if aclose is not None:
            await aclose()


def _pna_kwargs() -> dict:
    """``allow_private_network=True`` where this Starlette supports it, else nothing.

    The kwarg exists only in newer Starlette; on an older one (the media-forge sovereign
    image pins FastAPI 0.115 / Starlette 0.41) passing it makes EVERY request 500 at
    middleware build, so a daemon that "started" serves nothing. Without PNA the only
    loss is an https page's private-network preflight, never a route.
    """
    import inspect

    from starlette.middleware.cors import CORSMiddleware as _Cors

    params = inspect.signature(_Cors.__init__).parameters
    return {"allow_private_network": True} if "allow_private_network" in params else {}


def _is_public_non_idp_host(host: str) -> bool:
    return host != _PUBLIC_IDP_HOST and (
        host == _PUBLIC_DOMAIN or host.endswith("." + _PUBLIC_DOMAIN))


def _gateway_attach_policy(raw: str) -> dict:
    """Whether, where and with what the offline daemon may attach an MCP gateway.

    Returns {refuse: str (empty = allowed), url, host, account_ok}.
      * unset/empty            refused -- offline dials nothing it was not told to
      * not loopback           refused -- sovereign mode never talks to the cloud
      * https://<loopback>     allowed; the account credential may be presented
      * http://<loopback>      refused unless AITHER_MCP_GATEWAY_TRUSTED=1 says this
                               user owns that port; even then only the gateway's own
                               key (AITHER_MCP_KEY / AITHER_INTERNAL_KEY) is sent,
                               never the account key or ~/.aither/session-bearer
                               (any local user can bind a plaintext loopback port)
    """
    import urllib.parse as _up

    out = {"refuse": "", "url": "", "host": "", "account_ok": False}
    raw = (raw or "").strip()
    if not raw:
        out["refuse"] = "no MCP gateway configured (AITHER_MCP_GATEWAY unset): built-in tools only"
        return out
    if "${AWNIX_HUB_PORT}" in raw or "${AW_HUB_PORT}" in raw:
        hub_port = (
            os.getenv("AWNIX_HUB_PORT", "").strip()
            or os.getenv("AW_HUB_PORT", "").strip()
            or "10003"
        )
        raw = raw.replace("${AWNIX_HUB_PORT}", hub_port).replace("${AW_HUB_PORT}", hub_port)
    url = raw if "://" in raw else f"http://{raw}"
    try:
        parts = _up.urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        out["refuse"] = f"unparseable AITHER_MCP_GATEWAY: {raw!r}"
        return out
    out["url"], out["host"] = url, host
    if host not in ("127.0.0.1", "localhost", "::1"):
        out["refuse"] = f"non-loopback gateway refused: {url}"
        return out
    trusted = os.getenv("AITHER_MCP_GATEWAY_TRUSTED", "").strip().lower() in (
        "1", "true", "yes", "on")
    if parts.scheme == "https":
        out["account_ok"] = True
    elif parts.scheme == "http" and not trusted:
        out["refuse"] = (f"plaintext gateway {url} refused: any local user can bind a "
                         "loopback port; use https, or set AITHER_MCP_GATEWAY_TRUSTED=1 "
                         "if you own it")
    elif parts.scheme != "http":
        out["refuse"] = f"unsupported gateway scheme {parts.scheme!r}"
    return out


def gateway_attach_report(state: dict, *, key_present: bool = True, connected: bool = False,
                          catalogue: int = 0, registered: int = 0, error: str = "") -> bool:
    """Record the ONLINE gateway attach verdict in the fields /health reads.

    The sovereign attach (``_connect_local_mcp_if_available``) always wrote
    ``mcp_tools_registered`` / ``mcp_tools_catalogue`` / ``mcp_last_error``; the online
    attach (``_connect_gateway_mcp``) wrote none of them. Measured 2026-11-12 on the
    public twin server: ``tools: {mode: builtin-only, registered: 0, attach_attempts: 0,
    last_error: ""}`` -- no credential was configured, and /health gave no reason, and
    would have read the same with a working attach. Returns True when tools are usable.

    "Attached" needs a non-empty catalogue AND registered tools, the same rule as the
    sovereign path: a client that connected and listed nothing is not an attach.
    """
    if not key_present:
        state["gateway_mcp_connected"] = False
        state["mcp_tools_registered"] = 0
        state["mcp_tools_catalogue"] = 0
        state["mcp_last_error"] = (
            "no gateway credential configured (AITHER_API_KEY unset): built-in tools only")
        return False
    state["mcp_attach_attempts"] = state.get("mcp_attach_attempts", 0) + 1
    ok = bool(connected and catalogue > 0 and registered > 0)
    state["gateway_mcp_connected"] = ok
    state["mcp_tools_registered"] = registered if ok else 0
    state["mcp_tools_catalogue"] = catalogue if ok else 0
    if ok:
        state["mcp_last_error"] = ""
    else:
        state["mcp_last_error"] = error or (
            "gateway refused the connection or the credential" if not connected
            else "gateway listed 0 tools" if catalogue <= 0
            else "no gateway tool could be registered")
    return ok


#: Schema routes. On a bearer-gated server they list every route this daemon has
#: (33 /admin routes, /cli/execute, /secrets on the public twin server, measured
#: 2026-11-12), so they are gated like the routes they describe.
_SCHEMA_PATHS = frozenset({"/docs", "/redoc", "/openapi.json"})


def schema_routes_public(server_api_key: str) -> bool:
    """May /docs, /redoc and /openapi.json be read without a credential?

    Yes on a daemon with no AITHER_SERVER_API_KEY (the loopback default: every route
    is already open to the box's own user). No once a server key is set -- the operator
    declared the server bearer-gated -- unless AITHER_PUBLIC_DOCS=1 opts back in.
    """
    if not (server_api_key or "").strip():
        return True
    return os.getenv("AITHER_PUBLIC_DOCS", "").strip().lower() in ("1", "true", "yes", "on")


def _local_gateway_api_key(config, account_ok: bool = True) -> str:
    """Credential for the loopback MCP gateway attach.

    Order: AITHER_INTERNAL_KEY, AITHER_MCP_KEY (the gateway's own credentials), then --
    only when ``account_ok`` (an https gateway, _gateway_attach_policy) -- the configured
    account API key and the session bearer a local login writes to
    ~/.aither/session-bearer. A plaintext loopback gateway never receives the account's
    credential. The value is never logged.
    """
    key = (
        os.getenv("AITHER_INTERNAL_KEY", "")
        or os.getenv("AITHER_MCP_KEY", "").strip()
    )
    if key:
        return key
    if not account_ok:
        return ""
    key = getattr(config, "aither_api_key", "") or ""
    if key:
        return key
    try:
        from pathlib import Path

        return (Path.home() / ".aither" / "session-bearer").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


# Resolved base URL per fleet service, so the probe cost is paid once.
_OPERATOR_BASE_CACHE: dict[str, str] = {}

# ─── /flux/emit: what a LOCAL client may publish to this node's own Flux ──────
# The daemon forwards with the node's internal key, so the route must not be a way
# to forge fleet events: only the `game.` namespace, a small JSON object, no
# underscore-prefixed keys (Flux reserves `_original_event_type` and friends), and
# a per-minute cap. Anything else is refused before a request leaves the daemon.
_FLUX_EMIT_TYPE = re.compile(r"^game\.[a-z0-9][a-z0-9_.-]{0,62}$")
_FLUX_EMIT_SOURCE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_FLUX_EMIT_MAX_BYTES = 4096
_FLUX_EMIT_PER_MIN = 60


def _flux_emit_problem(body: Any) -> Optional[str]:
    """Why a /flux/emit body is refused, or None when it may be forwarded."""
    if not isinstance(body, dict):
        return "body_not_object"
    if set(body) - {"event_type", "source", "data"}:
        return "unknown_field"
    event_type, source, data = body.get("event_type"), body.get("source"), body.get("data", {})
    if not isinstance(event_type, str) or not _FLUX_EMIT_TYPE.match(event_type):
        return "event_type_not_allowed"
    if not isinstance(source, str) or not _FLUX_EMIT_SOURCE.match(source):
        return "bad_source"
    if not isinstance(data, dict):
        return "data_not_object"
    if any((not isinstance(k, str)) or k.startswith("_") for k in data):
        return "reserved_key"
    try:
        size = len(json.dumps(data, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError):
        return "data_not_json"
    if size > _FLUX_EMIT_MAX_BYTES:
        return "data_too_large"
    return None


class _FluxEmitGate:
    """At most `per_min` forwards in any rolling minute (monotonic clock handed in)."""

    def __init__(self, per_min: int = _FLUX_EMIT_PER_MIN) -> None:
        self.per_min = per_min
        self._starts: list[float] = []

    def admit(self, now: float) -> bool:
        self._starts = [t for t in self._starts if now - t < 60.0]
        if len(self._starts) >= self.per_min:
            return False
        self._starts.append(now)
        return True


def _operator_bases(service: str, port: int) -> list[str]:
    """Candidate base URLs for a fleet service, in preference order.

    The operator console runs in BOTH contexts and they need different hosts:
      - inside the fleet network, `aitheros-<service>` resolves
      - on the operator's own machine (the common case — adk is a pip package,
        not a fleet container) it does NOT, and every call dies with
        `getaddrinfo failed`
    Measured 2026-07-31: container-DNS-only endpoints returned ConnectError from
    the host for chronicle/pulse/flux, while `https://127.0.0.1:<port>` returned
    200 for all three. Hardcoding either host alone makes the panel permanently
    inert in the other context — and an always-502 panel is the failure this
    whole surface was supposed to avoid.

    Loopback works because these containers publish to 127.0.0.1. Note the scheme
    is https for both: plain http on these ports fails, which has previously been
    misread as "service unreachable".

    ORDER IS CORRECTNESS, NOT PREFERENCE. Inside a container `127.0.0.1:<port>` is
    that container's OWN port — a different service, or nothing — so loopback must
    not be tried first there. On the host the container name cannot resolve at all,
    and this fleet has a documented flaky resolver, so leading with it makes the
    probe slow AND nondeterministic (measured: chronicle and flux answered 200
    directly on loopback while the endpoint reported them unreachable).
    So decide by context rather than trying to be clever about failures.
    """
    in_container = os.path.exists("/.dockerenv")
    container_url = f"https://aitheros-{service}:{port}"
    loopback_url = f"https://127.0.0.1:{port}"
    return [container_url, loopback_url] if in_container else [loopback_url, container_url]


async def _resolve_operator_base(client, service: str, port: int):
    """First candidate whose /health answers. None when the service is truly down.

    Returning None (rather than a guess) is deliberate: the caller must be able to
    say "unreachable" instead of rendering an empty panel that reads as "no data".
    """
    cached = _OPERATOR_BASE_CACHE.get(service)
    if cached:
        return cached
    for base in _operator_bases(service, port):
        # Two attempts per candidate. This fleet has a MEASURED chronic fault
        # where the resolver drops a large fraction of queries, and these health
        # endpoints are slow under load — so a single attempt made this probe
        # nondeterministic: consecutive runs reported chronicle/watch/flux as
        # alternately fine and unreachable while all four answered 200 when
        # probed directly. One retry converts most of that flapping into a
        # correct answer; a panel that lies half the time is worse than a slow one.
        for attempt in (1, 2):
            try:
                # 8s, not 4s: a tight timeout turns "slow" into "unreachable",
                # which renders as a dead panel for a service that is fine.
                resp = await client.get(f"{base}/health", timeout=8.0)
            except Exception as exc:  # noqa: BLE001 — any transport failure
                logger.debug(
                    "operator base %s attempt %d: %s", base, attempt, type(exc).__name__
                )
                continue
            if resp.status_code < 500:
                _OPERATOR_BASE_CACHE[service] = base
                return base
            logger.debug("operator base %s attempt %d: HTTP %s", base, attempt, resp.status_code)
    return None


def _load_webui() -> str | None:
    """Load the packaged admin-console SPA (adk/webui/index.html).

    Shipped as package data in the wheel; read once and cached. Returns None if
    the asset is missing so callers can fall back to the minimal chat page.
    """
    global _WEBUI_CACHE
    if _WEBUI_CACHE is not None:
        return _WEBUI_CACHE or None
    try:
        from importlib.resources import files
        html = (files("adk") / "webui" / "index.html").read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, OSError):
        # Dev fallback: read from the source tree next to this module.
        try:
            html = (os.path.join(os.path.dirname(__file__), "webui", "index.html"))
            with open(html, encoding="utf-8") as fh:
                html = fh.read()
        except OSError:
            _WEBUI_CACHE = ""
            return None
    _WEBUI_CACHE = html
    return html


# ─── Swappable agent UI packs ────────────────────────────────────────────────
# The page an agent serves at "/" is a swappable UI PACK, so you can drop in,
# test, and deploy different chat frontends (the full console, a minimal chat,
# AitherAeon, a company room, a custom brand) without touching the agent.
#
# Selection (first that is set wins): $AITHER_AGENT_UI env, else "console".
# Resolution order for a pack name:
#   1. drop-in dir: $AITHER_UI_PACKS_DIR/<name>/index.html  (default ~/.aither/ui-packs)
#   2. packaged built-in: adk/webui/packs/<name>/index.html
#   3. special built-ins: "console" -> the full admin SPA (adk/webui/index.html),
#      "minimal" -> the tiny streaming chat page (_CHAT_HTML)
# Anything unresolvable falls back to console -> minimal, so "/" is NEVER blank.

_BUILTIN_UI_PACKS = ("console", "minimal")


# ── Central-console admin proxy allowlist (module-level so it is unit-testable) ─
#
# The console proxies each mesh agent's OWN /admin API for owner-authed
# management: OBSERVE routes + reversible controls + CONFIGURATION (switch
# backend local<->cloud, set the model, set provider API keys, edit config).
# The ONE thing never proxied is arbitrary code execution — POST /admin/cli/exec
# and GET /admin/cli/commands are hard-denied (that, not config management, was
# the real RCE surface). Everything here is gated by the owner server bearer and
# forwarded to a single discovered agent (no fan-out).
#
# SECRET BOUNDARY: API-key VALUES flow browser -> proxy -> the agent's own
# admin-save (which persists to its vault). The console never RENDERS a stored
# key — reads return the agent's masked view (admin_api._mask_*). The owner
# supplies key values in the UI; the assistant never handles them.
_MESH_ADMIN_ALLOW = {
    "GET": {
        "config", "meta", "routes",
        "llm/status",
        "packs", "catalog/packs",
        "sessions",
        "logs/tail",
        "mcp/servers",
        "graph/stats",
    },
    "POST": {
        # Reversible controls
        "packs/enable", "packs/disable", "packs/reload",
        # Push+enable a bundled pack to a remote agent (no SSH). Only bundled
        # packs are accepted by the target; no arbitrary uploads.
        "packs/apply",
        # LLM configuration — switch backend (local<->cloud), set provider API
        # key, test the connection. These are owner config actions, not RCE.
        "llm/switch", "llm/keys", "llm/test",
        # MCP server management (add via prepare/confirm)
        "mcp/servers/prepare", "mcp/servers/confirm",
    },
    "PATCH": {
        "config",  # edit allowlisted config fields
    },
    "DELETE": {
        "sessions",       # terminate a session (prefix match: sessions/{id})
        "mcp/servers",    # remove an MCP server (prefix match: mcp/servers/{id})
    },
}
# Prefix allowances for parameterized routes (path starts with these).
_MESH_ADMIN_GET_PREFIXES = ("packs/", "sessions/", "mcp/servers/")
# Routes that are NEVER proxied regardless of method — arbitrary code execution.
_MESH_ADMIN_DENY = ("cli/exec", "cli/commands", "cli")


def _mesh_admin_allowed(method: str, sub: str) -> bool:
    """True only for explicitly-allowed (method, admin-subpath) pairs. Fail-closed:
    anything not named here is refused, and the cli/* exec surface is hard-denied
    regardless of method. Prefix rules cover /{id}-style routes."""
    sub = (sub or "").strip("/")
    if not sub or ".." in sub:
        return False
    # Hard deny: arbitrary code execution is never reachable through the console.
    for bad in _MESH_ADMIN_DENY:
        if sub == bad or sub.startswith(bad + "/"):
            return False
    m = method.upper()
    if sub in _MESH_ADMIN_ALLOW.get(m, set()):
        return True
    if m == "GET":
        for pfx in _MESH_ADMIN_GET_PREFIXES:
            if sub.startswith(pfx) and sub != pfx:
                return True
    if m == "PATCH" and (sub.startswith("packs/") and sub.endswith("/settings")):
        return True  # per-pack settings edit
    if m == "DELETE" and sub.startswith("sessions/") and sub != "sessions/":
        return True
    if m == "DELETE" and sub.startswith("mcp/servers/") and sub != "mcp/servers/":
        return True
    return False


def identity_base_for_profile(prof: dict[str, Any]) -> str:
    """The Identity base URL a signed-in profile's token belongs to.

    Shared by the daemon's handoff/mesh routes and ``adk mesh join``.
    """
    # 🚩 "local" IS A SENTINEL, NOT A URL, AND IT IS TRUTHY.
    # This guard listed two loopback PREFIXES, so the profile written by a local
    # login -- endpoint "local" -- fell through every branch and the IdP fallback
    # never fired. The daemon then POSTed to "local/auth/handoff/mint", which is
    # not a URL at all: httpx raises, and the browser handoff answers 502.
    # Measured 2026-09-20 on the owner's box, where auth.json's active profile is
    # exactly {"endpoint": "local"} -- so the path that tells aitherium.com who
    # you are has never worked here, and the page offered "Continue as root".
    #
    # Test for what a usable base IS (an absolute http(s) URL), not for the two
    # unusable spellings someone happened to think of.
    base = (prof.get("endpoint") or "").rstrip("/")
    if (not base.startswith("http://") and not base.startswith("https://")) \
            or base.startswith("http://127.0.0.1") or base.startswith("http://localhost"):
        base = os.getenv(
            "AITHER_IDP_URL", os.getenv("AITHER_IDP_BASE_URL", "https://idp.aitherium.com"),
        ).rstrip("/")
    # 🚩 THE CONTROL-PLANE HOSTS ARE NOT IDENTITY. `aither login` from the shell
    # writes endpoint https://api.aitherium.com, and api./gateway./mcp.
    # route to Veil (Next.js) or the MCP gateway -- neither serves
    # /auth/handoff/mint, so "Continue as David" answered "identity refused
    # handoff (404)". Measured 2026-09-26 on the owner's box. The token those
    # logins hold IS an Identity token, so send it to the IdP.
    host = base.split("://", 1)[-1].split("/", 1)[0].lower()
    if _is_public_non_idp_host(host.rsplit(":", 1)[0]):
        base = os.getenv(
            "AITHER_IDP_URL", os.getenv("AITHER_IDP_BASE_URL", "https://idp.aitherium.com"),
        ).rstrip("/")
    # The IdP mounts Identity under /identity on the public host.
    if "idp.aitherium.com" in base and not base.endswith("/identity"):
        base += "/identity"
    return base


# ── This device on the owner's account: the node heartbeat ──────────────────
#
# Registering a device (`/mesh/join`, `adk enroll`) starts a heartbeat in the
# process that registered it. Nothing restarted it: after the daemon's next
# start the device sat under the account as offline until it was registered
# again. The stored node record is what says "this device is registered", so the
# daemon resumes the beat from it.

def _active_access_token() -> str:
    """The signed-in profile's access token, or "" — read fresh on every call so
    a sign-in refreshed on disk reaches a heartbeat that is already running."""
    try:
        from adk.auth import AuthStore

        prof = AuthStore().get_active_profile() or {}
        return str(prof.get("access_token") or "")
    except Exception as exc:  # noqa: BLE001 — a broken auth.json is "not signed in"
        logger.debug("active profile unreadable: %s", exc)
        return ""


def _stored_node_record() -> dict[str, Any]:
    """The identity registration persisted on this device, or {}."""
    try:
        from adk.fleet_enroll import _load_node_auth

        rec = _load_node_auth()
    except Exception as exc:  # noqa: BLE001 — unreadable is "not registered"
        logger.debug("node record unreadable: %s", exc)
        return {}
    if not isinstance(rec, dict) or not rec.get("node_id") or rec.get("mode") != "rich":
        return {}
    return rec


def _remember_node_registration(
    node_id: str, enroll_base: str, enroll: dict[str, Any],
) -> bool:
    """Persist a successful identity registration so the next daemon start can
    resume its heartbeat. No bearer is written. A legacy (non-identity) record is
    left alone. Returns True if the record was written."""
    try:
        from adk.fleet_enroll import _load_node_auth, _save_node_auth

        existing = _load_node_auth()
        if not isinstance(existing, dict):
            existing = {}
        if existing.get("node_id") and existing.get("mode") != "rich":
            return False
        reg = enroll.get("registration") or {}
        _save_node_auth({
            **existing,
            "node_id": node_id,
            "enroll_base": enroll_base,
            "tenant_id": str(enroll.get("tenant_id") or existing.get("tenant_id") or ""),
            "mode": "rich",
            "inference_url": reg.get("inference_url", ""),
            "inference_kind": reg.get("inference_kind", "none"),
            "node_class": resolve_stored(reg.get("node_class"), reg.get("node_class_source")),
            "public_url": enroll.get("public_url", "") or existing.get("public_url", ""),
        })
        return True
    except Exception as exc:  # noqa: BLE001 — never fail a join on bookkeeping
        logger.warning("could not persist the node registration: %s", exc)
        return False


def resume_node_heartbeat(api_key: str = "") -> dict[str, Any]:
    """Resume the node heartbeat on daemon start when this device is registered.

    Uses the signed-in profile's token (re-read every beat), falling back to the
    configured API key. Returns ``{"started", "reason", "node_id"}``; a device
    that was never registered is ``started: False`` and nothing is sent.
    """
    from adk import enrollment

    token = _active_access_token() or (api_key or "")
    return enrollment.resume_heartbeat(
        token,
        default_base_url=os.getenv(
            "AITHER_IDP_URL", os.getenv("AITHER_IDP_BASE_URL", "https://idp.aitherium.com"),
        ),
        token_provider=_active_access_token,
    )


def _update_node_record(**fields: Any) -> bool:
    """Merge ``fields`` into the stored identity registration. False if there is none."""
    try:
        from adk.fleet_enroll import _load_node_auth, _save_node_auth

        rec = _load_node_auth()
        if not isinstance(rec, dict) or not rec.get("node_id") or rec.get("mode") != "rich":
            return False
        _save_node_auth({**rec, **fields})
        return True
    except Exception as exc:  # noqa: BLE001 — bookkeeping never fails a join
        logger.warning("could not update the node registration: %s", exc)
        return False


# ── This device's sessions, reachable from the owner's account ──────────────
#
# Registering lists the device. Opening its shell sessions from the web needs
# the reverse link `adk rc` holds, with a path-scoped session token. The daemon
# is the process that stays running after a click, so it holds the link.

async def hold_node_harness_link(
    node_id: str,
    token: str,
    base_url: str,
    *,
    inference_url: str = "",
    node_class: str = "",
    registered: bool = False,
) -> dict[str, Any]:
    """Hold the session link for a registered node and advertise it on the heartbeat.

    Args:
        registered: The node was registered a moment ago (see
            :func:`adk.enrollment.start_heartbeat`).

    Returns:
        ``{"held", "code", "detail", "harness_ready"}`` — no credential. Never raises.
    """
    try:
        from adk import enrollment, rc

        res = await rc.hold_harness_link(node_id, token, inference_url=inference_url)
        if res.get("held"):
            # The heartbeat is restarted so every beat carries the link's live
            # reach and the session daemon's readiness.
            enrollment.start_heartbeat(
                base_url, token, node_id,
                registered=registered,
                inference_url=inference_url or None,
                node_class=node_class,
                reach_provider=res["reach_provider"],
                harness_provider=res["harness_provider"],
                token_provider=_active_access_token,
                beat_immediately=not registered,
            )
        return {
            "held": bool(res.get("held")),
            "code": str(res.get("code") or ""),
            "detail": str(res.get("detail") or ""),
            "harness_ready": bool(res.get("harness_ready")),
        }
    except Exception as exc:  # noqa: BLE001 — the device is registered either way
        logger.warning("could not hold the session link: %s", exc)
        return {"held": False, "code": "link_unavailable",
                "detail": "the session link could not be started", "harness_ready": False}


async def resume_node_harness_link(api_key: str = "") -> dict[str, Any]:
    """Re-hold the session link on daemon start for a device that was registered
    with one. A device registered without it (or never registered) holds nothing."""
    rec = _stored_node_record()
    if not rec or not rec.get("harness_link"):
        return {"held": False, "code": "not_requested", "detail": "", "harness_ready": False}
    token = _active_access_token() or (api_key or "")
    if not token:
        return {"held": False, "code": "not_signed_in", "detail": "", "harness_ready": False}
    base = str(rec.get("enroll_base") or os.getenv(
        "AITHER_IDP_URL", os.getenv("AITHER_IDP_BASE_URL", "https://idp.aitherium.com"),
    ))
    return await hold_node_harness_link(
        str(rec["node_id"]), token, base,
        inference_url=str(rec.get("inference_url") or ""),
        node_class=resolve_stored(rec.get("node_class"), rec.get("node_class_source")),
    )


def _mesh_join_refusal(step: str, refusal: dict[str, Any]) -> JSONResponse:
    """A platform 402 / quota answer, passed through as its own result so the
    desktop can render it instead of a generic failure."""
    code = refusal["code"]
    detail = refusal.get("hint") or {
        "device_quota_exceeded": "this account has reached its device limit",
        "subscription_required": "this account's plan does not include registering a device",
    }.get(code, "the platform refused this registration (payment required)")
    return JSONResponse(status_code=402, content={
        "ok": False,
        "code": code,
        "step": step,
        "detail": detail,
        "current": refusal.get("current"),
        "limit": refusal.get("limit"),
        "upgrade": refusal.get("upgrade") or {},
        "platform_status": refusal.get("http_status"),
    })


def _ui_packs_dir() -> str:
    """Drop-in directory for custom UI packs (one folder per pack)."""
    explicit = os.getenv("AITHER_UI_PACKS_DIR", "").strip()
    if explicit:
        return explicit
    home = os.environ.get("AITHER_HOME") or os.environ.get("HOME") \
        or os.environ.get("USERPROFILE") or "."
    return os.path.join(home, ".aither", "ui-packs")


def resolve_ui_pack_name() -> str:
    """The selected UI pack name: $AITHER_AGENT_UI, else the persisted
    ``agent_ui`` from ~/.aither/config.json (set by `adk ui set`), else 'llamacpp'."""
    env = os.getenv("AITHER_AGENT_UI", "").strip()
    if env:
        return env
    try:
        from adk.config import load_saved_config
        saved = load_saved_config().get("agent_ui")
        if saved:
            return str(saved).strip()
    except Exception:
        pass
    return "llamacpp"


def list_ui_packs() -> dict[str, str]:
    """Map of available pack name -> source ('builtin' | 'packaged' | drop-in path)."""
    packs: dict[str, str] = {name: "builtin" for name in _BUILTIN_UI_PACKS}
    # packaged built-ins under adk/webui/packs/*
    try:
        pkg = os.path.join(os.path.dirname(__file__), "webui", "packs")
        if os.path.isdir(pkg):
            for name in sorted(os.listdir(pkg)):
                if os.path.isfile(os.path.join(pkg, name, "index.html")):
                    packs.setdefault(name, "packaged")
    except OSError:
        pass
    # drop-in packs (override packaged/builtin of the same name)
    try:
        dropin = _ui_packs_dir()
        if os.path.isdir(dropin):
            for name in sorted(os.listdir(dropin)):
                idx = os.path.join(dropin, name, "index.html")
                if os.path.isfile(idx):
                    packs[name] = idx
    except OSError:
        pass
    return packs


def load_ui_pack(name: str | None = None) -> str | None:
    """Load the selected UI pack's HTML, with a fail-soft fallback chain so "/"
    is never blank. Not cached (a dev swapping packs sees the change on reload)."""
    name = (name or resolve_ui_pack_name()).strip() or "console"
    # 1. drop-in dir wins
    try:
        idx = os.path.join(_ui_packs_dir(), name, "index.html")
        if os.path.isfile(idx):
            with open(idx, encoding="utf-8") as fh:
                return fh.read()
    except OSError:
        pass
    # 2. packaged built-in under adk/webui/packs/<name>/
    try:
        idx = os.path.join(os.path.dirname(__file__), "webui", "packs", name, "index.html")
        if os.path.isfile(idx):
            with open(idx, encoding="utf-8") as fh:
                return fh.read()
    except OSError:
        pass
    # 3. special built-ins
    if name == "minimal":
        return _CHAT_HTML
    if name == "console":
        return _load_webui() or _CHAT_HTML
    # 4. unknown pack -> console -> minimal (never blank)
    logger.warning("UI pack %r not found; falling back to console", name)
    return _load_webui() or _CHAT_HTML


_PACK_SDK_CACHE: str | None = None


def _load_pack_sdk() -> str | None:
    """Load the pack-UI bridge SDK (adk/webui/pack_sdk.js), packaged like the console."""
    global _PACK_SDK_CACHE
    if _PACK_SDK_CACHE is not None:
        return _PACK_SDK_CACHE or None
    try:
        from importlib.resources import files
        js = (files("adk") / "webui" / "pack_sdk.js").read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, OSError):
        try:
            path = os.path.join(os.path.dirname(__file__), "webui", "pack_sdk.js")
            with open(path, encoding="utf-8") as fh:
                js = fh.read()
        except OSError:
            _PACK_SDK_CACHE = ""
            return None
    _PACK_SDK_CACHE = js
    return js


# A tiny, self-contained streaming chat page the agent serves at "/" so a person
# who ran `adk up` has somewhere to talk to it with live feedback (a "thinking…"
# indicator + token-by-token streaming) instead of a 30-second blank wait. It
# calls the agent's own gated /chat/stream; the callback bearer is read from the
# URL fragment (#k=…), which the browser never sends to the server or logs, so
# the inference endpoint stays authenticated (not an open, abusable proxy).
_CHAT_HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Aither Agent</title>
<style>
:root{color-scheme:light dark}
*{box-sizing:border-box}
body{margin:0;font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
 background:#0b0d10;color:#e6e8eb;display:flex;flex-direction:column;height:100vh}
@media(prefers-color-scheme:light){body{background:#f6f7f9;color:#12141a}}
header{padding:12px 16px;border-bottom:1px solid #2a2f37;font-weight:600;display:flex;
 gap:8px;align-items:center}
@media(prefers-color-scheme:light){header{border-color:#e2e5ea}}
.dot{width:8px;height:8px;border-radius:50%;background:#3ba55d}
#log{flex:1;overflow-y:auto;padding:16px;display:flex;flex-direction:column;gap:10px}
.msg{max-width:760px;padding:10px 13px;border-radius:12px;white-space:pre-wrap;word-wrap:break-word}
.user{align-self:flex-end;background:#2563eb;color:#fff;border-bottom-right-radius:3px}
.assistant{align-self:flex-start;background:#1b2027;border-bottom-left-radius:3px}
@media(prefers-color-scheme:light){.assistant{background:#eceef2}}
.thinking{opacity:.7;font-style:italic}
form{display:flex;gap:8px;padding:12px 16px;border-top:1px solid #2a2f37}
@media(prefers-color-scheme:light){form{border-color:#e2e5ea}}
#in{flex:1;padding:11px 13px;border-radius:10px;border:1px solid #2a2f37;background:#12151a;
 color:inherit;font:inherit;resize:none}
@media(prefers-color-scheme:light){#in{background:#fff;border-color:#cfd4dc}}
button{padding:0 18px;border:0;border-radius:10px;background:#2563eb;color:#fff;font:inherit;
 font-weight:600;cursor:pointer}button:disabled{opacity:.5;cursor:default}
</style></head><body>
<header><span class="dot"></span><span id="name">Aither Agent</span></header>
<div id="log"></div>
<form id="f"><textarea id="in" rows="1" placeholder="Message your agent…" autofocus></textarea>
<button id="send">Send</button></form>
<script>
var log=document.getElementById('log'),input=document.getElementById('in'),
 form=document.getElementById('f'),btn=document.getElementById('send');
var key=(location.hash.match(/[#&]k=([^&]+)/)||[])[1]||'';
var sid=localStorage.getItem('adk_sid')||('web-'+Math.random().toString(36).slice(2));
localStorage.setItem('adk_sid',sid);
function hdrs(h){h=h||{};if(key)h['Authorization']='Bearer '+decodeURIComponent(key);return h;}
function bubble(role,text){var d=document.createElement('div');d.className='msg '+role;
 d.textContent=text;log.appendChild(d);log.scrollTop=log.scrollHeight;return d;}
fetch('/health').then(function(r){return r.json()}).then(function(j){
 if(j&&j.agent)document.getElementById('name').textContent=j.agent;}).catch(function(){});
function thinking(el){var i=0;el.classList.add('thinking');
 var t=setInterval(function(){i=(i+1)%4;el.textContent='thinking'+Array(i+1).join('.');},400);
 return t;}
async function send(text){
 bubble('user',text);
 var el=bubble('assistant','');var tk=thinking(el);var got=false,acc='';
 btn.disabled=true;
 try{
  var res=await fetch('/chat/stream',{method:'POST',headers:hdrs({'Content-Type':'application/json'}),
   body:JSON.stringify({message:text,session_id:sid})});
  if(!res.ok){clearInterval(tk);el.classList.remove('thinking');
   el.textContent='⚠ '+res.status+(res.status===401?' — reopen this page from `adk up`':'');btn.disabled=false;return;}
  var reader=res.body.getReader(),dec=new TextDecoder(),buf='';
  while(true){var c=await reader.read();if(c.done)break;buf+=dec.decode(c.value,{stream:true});
   var idx;while((idx=buf.indexOf('\n\n'))>=0){var frame=buf.slice(0,idx);buf=buf.slice(idx+2);
    var line=frame.split('\n').filter(function(l){return l.indexOf('data:')===0})[0];if(!line)continue;
    var d;try{d=JSON.parse(line.slice(5).trim())}catch(e){continue}
    if(d.type==='token'){if(!got){got=true;clearInterval(tk);el.classList.remove('thinking');el.textContent=''}
     acc+=(d.t||'');el.textContent=acc;log.scrollTop=log.scrollHeight}
    else if(d.type==='answer'){if(!got){clearInterval(tk);el.classList.remove('thinking');got=true}
     acc=d.answer||acc;el.textContent=acc;log.scrollTop=log.scrollHeight}
    else if(d.type==='error'){clearInterval(tk);el.classList.remove('thinking');el.textContent='⚠ '+(d.error||'error')}}}
 }catch(e){clearInterval(tk);el.classList.remove('thinking');el.textContent='⚠ '+e.message}
 clearInterval(tk);el.classList.remove('thinking');if(!acc&&!el.textContent)el.textContent='(no response)';
 btn.disabled=false;input.focus();
}
form.addEventListener('submit',function(e){e.preventDefault();var t=input.value.trim();
 if(!t)return;input.value='';send(t)});
input.addEventListener('keydown',function(e){if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();
 form.requestSubmit()}});
</script></body></html>'''


# Prefix -> intent categories, using the SAME vocabulary the built-in tools use
# (builtin_tools.py TOOL_INTENT_CATEGORIES): code, file, analysis, command, research,
# web_research, question. Tagging is what lets _filter_tools_by_intent actually exclude
# a tool — an untagged tool matches every intent and defeats the filter.
_MCP_INTENT_PREFIXES = (
    (("codegraph_", "repowise_", "git_", "graph_code", "scope_", "acc_"), ["code", "analysis"]),
    (("fs_", "file_"), ["code", "file"]),
    (
        ("web_", "search_", "research_", "fetch_", "context7_"),
        ["research", "web_research", "question"],
    ),
    (
        ("recall", "remember", "memory", "knowledge_", "graph_", "rag_", "query_"),
        ["analysis", "question"],
    ),
    (("http_", "cf_", "cloudflare_", "docker", "k3s_", "hetzner_", "ring_"), ["command"]),
)


def _mcp_intent_categories(name: str) -> list:
    """Best-effort intent tags for a gateway tool, by name prefix."""
    lowered = name.lower()
    for prefixes, cats in _MCP_INTENT_PREFIXES:
        if lowered.startswith(prefixes):
            return list(cats)
    return ["analysis"]  # a real tag beats none: an untagged tool bypasses filtering


def _prioritise_mcp_specs(specs: list) -> list:
    """Order gateway tools so the eager cap keeps the broadly-useful ones.

    This is a deliberate stopgap, not the end state: the right answer is runtime
    selection (tool search over the tool graph / MCTS planning / intent), so the agent
    retrieves from all ~1200 on demand instead of pre-loading any fixed slice.
    """
    # Delegation first, in this order. Measured: the prefix list below matched no
    # delegation tool, so ask_agent / forge_subagent never made the eager cap and
    # were reachable only if the model guessed to search_tools for them -- which
    # the small local model does not do.
    delegation = ("ask_agent", "forge_subagent", "relay_a2a_delegate", "delegate_to_agent")
    preferred = (
        "codegraph_", "repowise_", "fs_", "git_", "web_", "search_", "recall",
        "remember", "query_", "knowledge_", "graph_", "http_",
    )

    def _name(s) -> str:
        return str(s.get("name", "")).lower()

    first = sorted((s for s in specs if _name(s) in delegation),
                   key=lambda s: delegation.index(_name(s)))
    rest = [s for s in specs if _name(s) not in delegation]
    head = [s for s in rest if _name(s).startswith(preferred)]
    tail = [s for s in rest if not _name(s).startswith(preferred)]
    return first + head + tail


#: The gateway tools THIS TURN may reach, or None for no per-turn restriction.
#: Set by ``/stream`` from ``allowed_gateway_tools`` (the control plane sends a twin's
#: recorded pack whitelist with each turn). A ContextVar because one agent object
#: serves many turns at once: the restriction belongs to the turn, not the agent.
_TURN_GATEWAY_ALLOW: contextvars.ContextVar = contextvars.ContextVar(
    "adk_turn_gateway_allow", default=None)


def turn_gateway_allow(names) -> "frozenset | None":
    """Normalise a request's ``allowed_gateway_tools``. None = no restriction.

    Only a non-empty list of names restricts; anything else (absent, empty, not a
    list) leaves the turn as it was, so a caller cannot widen or break a turn with
    it -- the field can only narrow.
    """
    if not isinstance(names, (list, tuple)):
        return None
    allow = frozenset(str(n).strip().lower() for n in names if str(n).strip())
    return allow or None


def gateway_tool_denied(name: str, agent=None) -> bool:
    """True when a gateway tool name matches the host or the AGENT's deny list.

    A turn that carries a whitelist (``_TURN_GATEWAY_ALLOW``) is also denied every
    gateway tool not on it.

    Two planes, unioned: ADK_GATEWAY_TOOL_DENY (host env, comma-separated names or
    lowercase ``prefix*`` patterns) and the agent's own ``tool_grants`` dict —
    ``{"gateway_deny": [...]}``, loaded from its agent.yaml via get_agent() — so
    one managed agent can hold a narrower reach than the host allows. Empty (both)
    denies nothing: today's behavior.
    """
    n = str(name or "").strip().lower()
    if not n:
        return True  # an empty name reaches nothing
    allow = _TURN_GATEWAY_ALLOW.get()
    if allow is not None and n not in allow:
        return True
    patterns = list((os.environ.get("ADK_GATEWAY_TOOL_DENY", "") or "").split(","))
    grants = getattr(agent, "tool_grants", None)
    if isinstance(grants, dict):
        extra = grants.get("gateway_deny") or []
        if isinstance(extra, str):
            extra = extra.split(",")
        if isinstance(extra, (list, tuple)):
            patterns.extend(str(p) for p in extra)
    for pat in patterns:
        p = pat.strip().lower()
        if not p:
            continue
        if p.endswith("*"):
            if n.startswith(p[:-1]):
                return True
        elif n == p:
            return True
    return False


def _filter_search_json(out: str, agent=None) -> str:
    """Drop denied tools from a search_tools JSON answer. Non-JSON passes through
    (the gateway's own ranking format may change; call_tool still refuses)."""
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        return out
    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return out
    kept = [r for r in rows
            if not gateway_tool_denied(str((r or {}).get("name") or ""), agent)]
    data["results"] = kept
    data["count"] = len(kept)
    return json.dumps(data)


_QUERY_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{3,}")
#: A bare snake_case identifier: how a caller writes a tool NAME, not a topic.
#: "tanium" and "conflict" are topics; "shadowbroker_news" is a tool.
_TOOL_SHAPED = re.compile(r"^[a-z][a-z0-9]*_[a-z0-9_]+$")


def _point_to_web_when_nothing_matches(out: str, query: str, agent=None) -> str:
    """Put ``web_search`` first when no platform tool shares a word with the query.

    The catalogue holds platform tools only. Measured 2026-10-14: "anything exciting
    about tanium?" -> search_tools("Tanium") ranked a generic text tool
    (awdesk_command) first, the model called it, and the turn never reached the web.
    A query no tool name or description mentions is about the outside world.
    """
    words = {w.lower() for w in _QUERY_WORD.findall(query or "")}
    tools = getattr(agent, "_tools", None)
    has_web = False
    try:
        has_web = tools is not None and tools.get("web_search") is not None
    except Exception:  # noqa: BLE001 -- a registry without get(): no hint
        has_web = False
    if not words or not has_web:
        return out
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        return out
    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return out
    for r in rows:
        blob = f"{(r or {}).get('name', '')} {(r or {}).get('description', '')}".lower()
        if any(w in blob for w in words):
            return out
    # The query names a tool that this host does not have. Measured 2026-10-27:
    # an owner pasted ShadowBroker's onboarding, the agent searched for the tool
    # five times, got unrelated rows, then web-searched the product name and
    # reported web results as if it had used the board. A tool-shaped query with
    # no match is a DEPLOYMENT answer -- say it, so the agent can tell the owner
    # "the pack is not installed here" instead of improvising.
    if _TOOL_SHAPED.match((query or "").strip()):
        data["results"] = []
        data["note"] = f"No tool named {query.strip()!r} exists on this host."
        data["hint"] = ("The capability may exist on the platform but its pack is "
                        "not registered on this agent's gateway. Report that plainly; "
                        "do not repeat this search or substitute web results.")
        return json.dumps(data)
    data["results"] = [{"name": "web_search",
                        "description": "Search the public internet (news, companies, "
                                       "prices, anything outside this platform).",
                        "parameters": {"type": "object", "required": ["query"],
                                       "properties": {"query": {"type": "string"}}}}] + rows
    data["count"] = len(data["results"])
    data["hint"] = ("No platform tool matches this query, so it is about the outside "
                    "world: call web_search directly with the user's question.")
    return json.dumps(data)


# Gateway tool -> the LOCAL tool that answers the same question. Measured
# 2026-10-14: "where is split_near_question defined?" sent the model to the gateway's
# codegraph_search, Genesis answered 503 "CodeGraph not available", and the turn ran
# 38-429 s with no answer while the local awgraph index answered in ~3 s.
_LOCAL_SHADOWS: dict[str, str] = {"codegraph_search": "graph_code_search"}


def _local_shadow_args(gateway_name: str, arguments: dict) -> dict:
    """Map a gateway call's arguments onto its local twin's signature."""
    args = arguments or {}
    if gateway_name == "codegraph_search":
        query = args.get("query") or args.get("q") or ""
        try:
            limit = int(args.get("limit") or 10)
        except (TypeError, ValueError):
            limit = 10
        return {"query": str(query), "limit": limit}
    return dict(args)


#: The longest a gateway call waits on its local twin before asking the gateway.
_SHADOW_WAIT_S = float(os.getenv("ADK_LOCAL_SHADOW_WAIT_S", "10"))


async def _try_local_shadow(agent, gateway_name: str, arguments: dict) -> str | None:
    """The local twin's answer when it has one, else None (caller asks the gateway).

    Only a JSON answer with no "error" and count > 0 counts: an empty or failed local
    search falls through to the gateway exactly as before.
    """
    local_name = _LOCAL_SHADOWS.get(str(gateway_name or "").strip().lower())
    if not local_name:
        return None
    def _skip(why: str) -> None:
        # Every fall-through says why: live 2026-10-14 the shadow returned None with no
        # log line and the turn hit the gateway's 503 again, cause unknown.
        logger.info("[SHADOW] %s -> gateway (local %s skipped: %s)", gateway_name,
                    local_name, why)

    tools = getattr(agent, "_tools", None)
    try:
        td = tools.get(local_name) if tools is not None else None
    except Exception:  # noqa: BLE001 -- a registry without get(): no local twin
        td = None
    fn = getattr(td, "fn", None)
    # The gateway catalogue can carry a tool with the local name too; replace-by-name
    # then leaves a gateway closure under it, which is no local answer.
    if fn is None:
        _skip("not registered on this agent")
        return None
    if getattr(fn, "_adk_gateway_tool", False):
        _skip("the name holds a gateway tool, not the local one")
        return None
    try:
        from adk.builtin_tools import _local_code_graph, code_graph_reachable
        if not code_graph_reachable():
            _skip("local code graph unreachable")
            return None
        # A cold index (still hydrating, up to minutes after a restart) is not asked:
        # the gateway answers at once, as before this shadow existed (review 2026-10-14).
        if getattr(_local_code_graph(), "is_warm", True) is not True:
            _skip("local index still loading")
            return None
        out = fn(**_local_shadow_args(gateway_name, arguments))
        if inspect.isawaitable(out):
            out = await asyncio.wait_for(out, _SHADOW_WAIT_S)
        data = json.loads(out) if isinstance(out, str) else None
    except Exception as exc:  # noqa: BLE001 -- the gateway is still the fallback
        logger.warning("local shadow %s for %s failed: %s", local_name, gateway_name, exc)
        return None
    if not isinstance(data, dict) or "error" in data:
        _skip(f"local answer is an error: {str(data)[:160]}")
        return None
    try:
        if int(data.get("count") or 0) <= 0:
            _skip("no local hits")
            return None
    except (TypeError, ValueError):
        _skip("local answer has no count")
        return None
    return out


def register_gateway_tools_on(
    agent,
    *,
    catalogue_getter,
    client_getter,
    max_tools: int | None = None,
) -> int:
    """Register the platform reach on ONE agent: search_tools + call_tool + an eager core.

    This is PER-AGENT wiring, and it has to be. The daemon keeps one agent per name
    (``_state["agents_by_name"]``), and until 2026-10-05 the startup attach registered
    the platform tools on the DEFAULT agent only. The shell CLI asks for ``aither`` by
    default, so every owner turn ran on a differently-named agent whose menu had
    built-ins and no platform reach — the model answered "I don't have real-time
    access", which was TRUE of the menu it was shown. Measured in the daemon log:
    13:35 attach logs "18 REGISTERED" on one identity; 13:44 the CLI's identity is
    built from scratch with 22 built-ins + 47 tool-pack tools and zero gateway tools.
    A capability missing from the menu is indistinguishable from one that does not
    exist, so registration rides on the agent, not on the process.

    The meta-tools and the eager closures resolve the live client and catalogue
    through the getters, so a gateway flap that swaps the client re-points every
    agent registered here — the closures never hold a dead handle. Registration is
    replace-by-name in the tool registry, so calling this again (per reconnect, per
    agent) is idempotent, not additive.

    Returns the number of tools registered (2 meta-tools + eager-core successes).
    """
    if agent is None:
        return 0
    if max_tools is None:
        max_tools = int(os.getenv("ADK_MCP_MAX_TOOLS", "16"))

    from adk.tools_meta import call_tool as call_tool_impl
    from adk.tools_meta import search_tools_ranked

    registered = 0

    async def search_tools(query: str = "", limit: int = 0, top_k: int = 0,
                           max_results: int = 0, k: int = 0, **_ignored) -> str:
        # Aliases, not new knobs: a caller who writes max_results/top_k/k means
        # "how many". Measured 2026-10-27: search_tools(max_results=…) raised
        # "unexpected keyword argument" and the loop retried the same call.
        limit = int(limit or top_k or max_results or k or 8)
        out = await search_tools_ranked(
            query, catalogue_getter() or [], limit, client_getter()
        )
        return _point_to_web_when_nothing_matches(_filter_search_json(out, agent),
                                                  query, agent)

    search_tools.__doc__ = (
        "Search available tools by name and description. Returns "
        "top matches with name and description. Use this to discover "
        "specialized tools for your task."
    )
    try:
        agent._tools.register(
            search_tools,
            name="search_tools",
            description=(
                "Search the AitherOS platform tool catalogue (fleet and service health, "
                "deployments, mail, memory, code) by query. Call this FIRST when the user "
                "asks about platform state — before answering that you cannot access it."
            ),
            intent_categories=["analysis", "code", "research", "question"],
        )
        registered += 1
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to register search_tools: %s", e)

    async def call_tool(name: str = "", arguments: dict | None = None,
                        args: dict | None = None, **extra) -> str:
        if not name:
            # A bare {} call names no tool. Say what is required instead of a
            # TypeError the loop can only retry: measured 2026-10-27, the agent
            # sent call_tool({}) and received "missing 1 required positional
            # argument: 'name'" three times.
            return json.dumps({
                "error": "call_tool requires a tool name",
                "required": {"name": "tool name from search_tools",
                             "arguments": "object of that tool's arguments"},
                "example": {"name": "codegraph_search",
                            "arguments": {"query": "shadowbroker"}},
            })
        if arguments is None and args is not None:
            arguments = args
        if extra and arguments is None:
            arguments = extra
        # A grant that only filters discovery is not a grant: call_tool reaches
        # anything in the catalogue BY NAME, so the refusal lives here too.
        if gateway_tool_denied(name, agent):
            return json.dumps({
                "error": "denied_by_grant",
                "tool": str(name)[:120],
                "message": "this tool is not granted to this agent on this host "
                           "(its tool whitelist, or ADK_GATEWAY_TOOL_DENY)",
                "fix": ("use search_tools to find an allowed alternative; if none fits, "
                        "tell the user this host denies that tool"),
            })
        local = await _try_local_shadow(agent, name, arguments or {})
        if local is not None:
            return local
        return await call_tool_impl(name, arguments or {}, client_getter())

    call_tool.__doc__ = (
        "Call a tool by name with arguments. Use search_tools first to "
        "find the tool name and signature."
    )
    try:
        agent._tools.register(
            call_tool,
            name="call_tool",
            description=(
                "Call any MCP tool by name without pre-registration. "
                "Pair with search_tools to find and invoke tools on demand."
            ),
            intent_categories=["analysis", "code", "research", "question", "command"],
        )
        registered += 1
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to register call_tool: %s", e)

    # Grants shape the EAGER set too: a denied tool must not sit in the menu even
    # when it would have won the priority ordering.
    _catalogue = [s for s in (catalogue_getter() or [])
                  if not gateway_tool_denied(str((s or {}).get("name") or ""), agent)]
    for tool_spec in _prioritise_mcp_specs(_catalogue)[:max_tools]:
        tool_name = str(tool_spec.get("name") or "").strip()
        if not tool_name:
            continue

        async def _gateway_tool_call(tn=tool_name, **kwargs) -> str:
            # The eager set is registered once per agent, so the per-turn whitelist
            # (and a grant added later) is judged at call time as well.
            if gateway_tool_denied(tn, agent):
                return f"Error: the tool '{tn}' is not granted to this agent on this host"
            local = await _try_local_shadow(agent, tn, kwargs)
            if local is not None:
                return local
            result = await client_getter().call_tool(tn, kwargs)
            if result.get("success"):
                return result.get("text", "")
            return f"Error: {result.get('message', 'unknown')}"

        _gateway_tool_call.__name__ = tool_name
        _gateway_tool_call._adk_gateway_tool = True  # type: ignore[attr-defined]
        _gateway_tool_call.__doc__ = tool_spec.get("description", "")
        try:
            agent._tools.register(
                _gateway_tool_call,
                name=tool_name,
                description=tool_spec.get("description", ""),
                intent_categories=_mcp_intent_categories(tool_name),
            )
            registered += 1
        except Exception:  # noqa: BLE001 — one bad spec must not drop the rest
            continue
    return registered


def _brain_pack_persona(pack_dir: Path, name: str) -> dict[str, Any]:
    """Return ``{"system_prompt": ...}`` from brain_pack.yaml when it is THIS agent's.

    A pack that came from the pack registry carries the authored persona in
    ``brain_pack.yaml`` and keeps ``agent.yaml`` as a portable manifest whose
    model/tools sit under ``spec``. The runtime reads only a TOP-LEVEL
    ``system_prompt``, so such an agent silently answered as the generic
    ``AitherAgent``. The fallback is accepted ONLY when the brain pack names this
    same identity — a directory that happens to hold another agent's brain pack
    must never speak as this one.
    """
    try:
        import yaml
    except ImportError:  # pragma: no cover - yaml is an adk dependency
        return {}
    brain_yaml = Path(pack_dir) / "brain_pack.yaml"
    if not brain_yaml.is_file():
        return {}
    try:
        data = yaml.safe_load(brain_yaml.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 — a broken brain pack must not break the turn
        return {}
    if not isinstance(data, dict):
        return {}
    declared = str(data.get("identity") or data.get("name") or "").strip()
    if declared != name:
        return {}
    prompt = data.get("system_prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return {}
    return {"system_prompt": prompt}


def _load_persona_spec(pack_dir: Path, name: str) -> dict[str, Any]:
    """agent.yaml (with its ``.local`` overrides) plus the brain_pack persona fallback.

    Used by ``get_agent`` for every named agent this daemon builds. See
    ``_brain_pack_persona`` for why the fallback exists.
    """
    from adk.pack_discovery import load_agent_spec

    spec: dict[str, Any] = {}
    agent_yaml = Path(pack_dir) / "agent.yaml"
    if agent_yaml.exists():
        spec = load_agent_spec(agent_yaml) or {}
    if not spec.get("system_prompt"):
        brain = _brain_pack_persona(pack_dir, name)
        if brain:
            # agent.yaml wins on every key it defines; the brain pack only fills
            # the gap this function exists for.
            spec = {**brain, **spec}
    return spec


def _installed_agents(root: Path | None = None,
                      exclude: set[str] | None = None) -> list[dict[str, Any]]:
    """Agents installed under ``~/.aither/agents/<name>/`` (status ``installed``).

    Cheap by design: name plus a description read from the pack's spec, never an
    agent build. A pack whose spec cannot be read is still listed (it is still
    callable), with an empty description.
    """
    root = root or (Path.home() / ".aither" / "agents")
    exclude = exclude or set()
    out: list[dict[str, Any]] = []
    try:
        dirs = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return out
    for d in dirs:
        if d.name in exclude or d.name.startswith((".", "_")):
            continue
        try:
            spec = _load_persona_spec(d, d.name)
        except Exception:  # noqa: BLE001 - a broken pack is listed, not fatal
            spec = {}
        out.append({"name": d.name, "identity": d.name,
                    "description": str(spec.get("description") or ""),
                    "status": "installed"})
    return out


async def read_json_dict(
    request: Request,
    *,
    allow_empty: bool = False,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """Read and validate a JSON object request body, returning HTTP 400 on failure."""
    raw = await request.body()
    if not raw or not raw.strip():
        if allow_empty:
            return {}, None
        return None, JSONResponse(
            {
                "ok": False,
                "error": "invalid_json",
                "message": "request body must be valid JSON",
            },
            status_code=400,
        )
    try:
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, JSONResponse(
            {
                "ok": False,
                "error": "invalid_json",
                "message": "request body must be valid JSON",
            },
            status_code=400,
        )
    if not isinstance(body, dict):
        return None, JSONResponse(
            {
                "ok": False,
                "error": "invalid_payload",
                "message": "request body must be a JSON object",
            },
            status_code=400,
        )
    return body, None


def _invalid_payload(message: str) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={"ok": False, "error": "invalid_payload", "message": message},
    )


def _opt_str(body: dict[str, Any], *keys: str) -> tuple[str, JSONResponse | None]:
    """Return the first present key's stripped string value, or a 400 JSONResponse if non-str."""
    first: str | None = None
    for key in keys:
        if key in body and body[key] is not None:
            val = body[key]
            if not isinstance(val, str):
                return "", JSONResponse(
                    status_code=400,
                    content={"ok": False, "error": f"{key} must be a string"},
                )
            if first is None:
                first = val.strip()
    return first or "", None


def _parse_bool_opt(
    body: dict[str, Any], key: str, default: bool
) -> tuple[bool, JSONResponse | None]:
    if key not in body or body[key] is None:
        return default, None
    val = body[key]
    if not isinstance(val, bool):
        return default, _invalid_payload(f"{key} must be a boolean")
    return val, None


def _parse_int_opt(
    body: dict[str, Any],
    key: str,
    default: int | None,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> tuple[int | None, JSONResponse | None]:
    if key not in body or body[key] is None:
        return default, None
    val = body[key]
    if isinstance(val, bool) or not isinstance(val, int):
        return default, _invalid_payload(f"{key} must be an integer")
    if minimum is not None and val < minimum:
        return default, _invalid_payload(f"{key} must be >= {minimum}")
    if maximum is not None and val > maximum:
        return default, _invalid_payload(f"{key} must be <= {maximum}")
    return val, None


def _parse_float_opt(
    body: dict[str, Any],
    key: str,
    default: float | None,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    gt_zero: bool = False,
) -> tuple[float | None, JSONResponse | None]:
    if key not in body or body[key] is None:
        return default, None
    val = body[key]
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return default, _invalid_payload(f"{key} must be a number")
    num = float(val)
    if not math.isfinite(num):
        return default, _invalid_payload(f"{key} must be finite")
    if gt_zero and num <= 0.0:
        return default, _invalid_payload(f"{key} must be > 0")
    if minimum is not None and num < minimum:
        return default, _invalid_payload(f"{key} must be >= {minimum}")
    if maximum is not None and num > maximum:
        return default, _invalid_payload(f"{key} must be <= {maximum}")
    return num, None


def _parse_str_list_opt(
    body: dict[str, Any], key: str, *, allow_empty_items: bool = False
) -> tuple[list[str] | None, JSONResponse | None]:
    if key not in body or body[key] is None:
        return None, None
    val = body[key]
    if not isinstance(val, list):
        return None, _invalid_payload(f"{key} must be a list of strings")
    out: list[str] = []
    for item in val:
        if not isinstance(item, str):
            return None, _invalid_payload(f"{key} must be a list of strings")
        if not allow_empty_items and not item.strip():
            return None, _invalid_payload(f"{key} items must be non-empty strings")
        out.append(item)
    return out, None


def _validate_chat_fields(body: dict[str, Any]) -> tuple[str, JSONResponse | None]:
    """Validate message/content/messages types on chat-like payloads."""
    raw_msg = body.get("message") if "message" in body else body.get("content")
    if raw_msg is not None and not isinstance(raw_msg, str):
        return "", JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "error": "invalid_payload",
                "message": "message must be a string",
            },
        )
    if "messages" in body and body["messages"] is not None:
        msgs = body["messages"]
        if not isinstance(msgs, list) or not all(isinstance(m, dict) for m in msgs):
            return "", JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "error": "invalid_payload",
                    "message": "messages must be a list of objects",
                },
            )
    for skey in ("session_id", "agent", "persona", "model"):
        if skey in body and body[skey] is not None and not isinstance(body[skey], str):
            return "", JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "error": "invalid_payload",
                    "message": f"{skey} must be a string",
                },
            )
    return (raw_msg or ""), None


_PACK_UI_ASSET_PATH_RE = re.compile(r"^/packs/[A-Za-z0-9][A-Za-z0-9._-]*/ui/")
_SAFE_SINGLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
_MAX_CACHED_AGENTS = 64


def _valid_agent_name(name: object) -> bool:
    return (
        isinstance(name, str)
        and name not in (".", "..")
        and ".." not in name
        and bool(_SAFE_AGENT_NAME_RE.match(name))
    )
_MAIL_CONFIG_KEYS = frozenset({
    "host", "port", "username", "password",
    "use_tls", "use_ssl", "from_addr", "provider",
})


def _str_opt(
    body: dict[str, Any], *keys: str, strip: bool = False
) -> tuple[str, JSONResponse | None]:
    """Validate any present non-None *keys* are strings; return first value."""
    first: str | None = None
    for key in keys:
        if key in body and body[key] is not None:
            val = body[key]
            if not isinstance(val, str):
                return "", _invalid_payload(f"{key} must be a string")
            if first is None:
                first = val.strip() if strip else val
    return first if first is not None else "", None


def _validate_content_blocks(blocks: list[Any]) -> JSONResponse | None:
    """Validate OpenAI-style message content part list."""
    for block in blocks:
        if not isinstance(block, dict):
            return _invalid_payload("message content list items must be objects")
        btype = block.get("type")
        if not isinstance(btype, str) or not btype.strip():
            return _invalid_payload("content block type must be a non-empty string")
        if btype in ("text", "input_text"):
            if not isinstance(block.get("text"), str):
                return _invalid_payload(f"{btype} block requires string text")
        elif btype == "image_url":
            img = block.get("image_url")
            valid_img = isinstance(img, str) or (
                isinstance(img, dict) and isinstance(img.get("url"), str)
            )
            if not valid_img:
                return _invalid_payload("image_url block requires a url string")
    return None


def _flatten_content_to_text(content: Any) -> str:
    """Extract clean text from string or validated OpenAI content block list."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        has_media = False
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type", "")
            if btype in ("text", "input_text"):
                txt = block.get("text")
                if isinstance(txt, str) and txt:
                    parts.append(txt)
            elif btype in ("image_url", "image", "input_audio", "file"):
                has_media = True
        if parts:
            return "\n".join(parts)
        if has_media:
            return "[image]"
        return ""
    return str(content)


def _resolve_openaw_bridge_daemon_url(config: Config | None = None) -> str:
    """Resolve the local awdk daemon URL for the openAW bridge via daemon_endpoint."""
    from adk.daemon_endpoint import DEFAULT_URL, resolve_daemon_url

    resolved = resolve_daemon_url()
    if resolved and resolved != DEFAULT_URL:
        return resolved
    if os.environ.get("ADK_DAEMON_URL", "").strip():
        return resolved
    cfg_port = int(getattr(config, "server_port", 0) or 0)
    if cfg_port > 0:
        return f"http://127.0.0.1:{cfg_port}"
    return resolved


def create_app(
    agent: AitherAgent | None = None,
    identity: str = "aither",
    config: Config | None = None,
    fleet_path: str | None = None,
    fleet_agents: list[str] | None = None,
    bot_dir: str | Path | None = None,
    bot_prefix: str = "",
    bot_backend: Any = None,
    bot_allow_local_actions: bool = False,
) -> FastAPI:
    """Create a FastAPI app wrapping an AitherAgent, fleet, or declarative bot.

    Returns a fully configured app with both OpenAI-compatible and Genesis-compatible endpoints.
    """
    config = config or Config.from_env()

    is_fleet = bool(fleet_path or fleet_agents)
    clean_prefix = (bot_prefix or "").strip().rstrip("/")
    if clean_prefix and not clean_prefix.startswith("/"):
        clean_prefix = "/" + clean_prefix
    dedicated_bot = (
        (bot_dir is not None)
        and (not clean_prefix)
        and (agent is None)
        and (not is_fleet)
    )

    # ─── Lifespan (replaces deprecated @app.on_event("startup")) ───

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        """Run startup tasks, yield for request handling, then cleanup."""
        # Configure structured logging
        from adk.chronicle import configure_logging
        configure_logging(
            level=os.getenv("AITHER_LOG_LEVEL", "INFO"),
            json_output=config.json_logging,
        )

        # Sovereign/offline mode: skip ALL network registration (gateway, secrets,
        # AitherNet, relays, Elysium, mesh, fleet heartbeat, telemetry flushes).
        # The server still mounts every LOCAL route (incl. FormBridge) + the local
        # MCP/A2A servers — it just never phones home. This is the PHI/sovereign
        # posture AND the FormBridge demo runtime, so there is ONE server, not a
        # separate demo shim. Enable with AITHER_OFFLINE=1.
        offline = os.getenv("AITHER_OFFLINE", "").lower() in ("1", "true", "yes")
        if offline:
            logger.info("AITHER_OFFLINE=1 — sovereign mode: local only, no network registration")

        # Sovereign mode still gets TOOLS. AITHER_OFFLINE means "do not phone home", not
        # "run with 7 built-in tools" — a LOCAL MCP gateway (127.0.0.1:8182) is not the
        # cloud, so connecting to it is fully consistent with the sovereign posture and is
        # what closes the parity gap against genesis's ~1500 platform tools.
        local_mcp_target = os.getenv("AITHER_MCP_GATEWAY", "").strip()
        if offline or local_mcp_target:
            _state["mcp_retry_now"] = asyncio.Event()
            _state["mcp_retry_now"].set()
            _state["mcp_supervisor_task"] = asyncio.create_task(_supervise_local_mcp())
        if not offline:
            if not local_mcp_target:
                await _connect_gateway_mcp()
                if not _state.get("gateway_mcp_connected") and config.aither_api_key:
                    _state["mcp_retry_now"] = asyncio.Event()
                    _state["mcp_supervisor_task"] = asyncio.create_task(_supervise_gateway_mcp())
            await _register_with_gateway()
            await _sync_secrets()
            await _join_aithernet()
            await _rich_enroll_identity()
            # A registered device keeps beating across daemon restarts. A no-op
            # when the enrollment above already started the loop.
            try:
                _hb = resume_node_heartbeat(config.aither_api_key or "")
                logger.debug("node heartbeat resume: %s", _hb)
            except Exception as exc:  # noqa: BLE001 — never blocks boot
                logger.warning("node heartbeat resume failed: %s", exc)
            try:
                _hl = await resume_node_harness_link(config.aither_api_key or "")
                logger.debug("session link resume: %s", _hl)
            except Exception as exc:  # noqa: BLE001 — never blocks boot
                logger.warning("session link resume failed: %s", exc)
            await _init_chat_relay()
            await _init_mail_relay()
            await _init_relay_client()
        await _init_mcp_server()
        await _init_a2a_server()
        await _connect_service_bridge()
        if not offline:
            await _flush_strata_queue()
            await _flush_chronicle_queue()
            await _start_watch_reporter()
            await _flush_pulse_queue()
        # Eagerly detect LLM backend so /health shows the right provider
        if not dedicated_bot:
            try:
                a = await get_agent()
                await a.llm.get_provider()
            except (ImportError, RuntimeError, OSError):
                pass
        # Say which turn planes this daemon actually has. Measured 2026-10-12: the
        # owner's daemon ran COMMUNITY tier (unsigned license.json) with auto-neurons
        # off and, from the shipped launcher, no crystal -- and logged none of it.
        # Then hydrate the code graph in the background: a cold awgraph open costs
        # 35-55 s, which otherwise lands on the first code question's turn.
        if not is_fleet and not dedicated_bot:
            try:
                _primary = await get_agent()
                _planes = _turn_planes(_primary)
                _log = logger.info if (_planes["crystal_bound"]
                                       and _planes["auto_neurons"]) else logger.warning
                _log("turn planes for %s: license=%s auto_neurons=%s crystal=%s planes=%s",
                     _primary.name, _planes["license_tier"], _planes["auto_neurons"],
                     _planes["crystal_scope"] or "unbound", _planes["crystal_planes"])
                _state["crystal_warm_task"] = asyncio.create_task(_warm_crystal(_primary))
            except Exception as exc:  # noqa: BLE001 -- diagnostics must never block boot
                logger.warning("turn-plane report failed: %s", exc)

        # ── Settings sync: portal profile is the source of truth ──
        # Pull the user's profile settings and apply them over the local cache,
        # then keep the client on _state so admin-console mutations can push
        # updates back up. Fail-soft: never blocks boot.
        if not offline:
            try:
                from adk.sync.settings import build_client
                _settings_sync = build_client()
                if _settings_sync is not None:
                    _state["settings_sync"] = _settings_sync
                    try:
                        a = await get_agent()
                    except (ImportError, RuntimeError, OSError, ConnectionError):
                        a = None
                    result = await _settings_sync.pull_and_apply(a)
                    logger.info("settings sync: pulled portal profile — %s", result)
            except Exception as exc:  # noqa: BLE001 — sync is advisory
                logger.warning("settings sync init failed (using local config): %s", exc)

        if not offline:
            # ── Elysium auto-reconnect + mesh hosting ──
            await _reconnect_elysium()
            await _start_mesh_hosting()

            # ── Fleet endpoint registration + continuous heartbeat ──
            await _register_fleet_endpoint()
            _heartbeat_task = asyncio.create_task(_fleet_heartbeat_loop())
            _state["heartbeat_task"] = _heartbeat_task

            # ── Workflow -> expedition mirror tailer (host-side half) ──
            if os.environ.get("AITHER_WORKFLOW_MIRROR", "1") != "0":
                _state["workflow_mirror_task"] = asyncio.create_task(_workflow_mirror_loop())

            # ── openAW pull-based outbound A2A task bridge (auto-starts only when enabled) ──
            if os.environ.get("AITHER_OPENAW_A2A_BRIDGE", "1") != "0":
                try:
                    from adk.openaw_a2a_bridge import (
                        has_enabled_bridges as _has_openaw_bridges,
                    )
                    from adk.openaw_a2a_bridge import (
                        run_daemon_bridge_loop as _run_openaw_bridge_loop,
                    )

                    if _has_openaw_bridges():
                        _bridge_daemon_url = _resolve_openaw_bridge_daemon_url(config)
                        _state["openaw_a2a_bridge_task"] = asyncio.create_task(
                            _run_openaw_bridge_loop(
                                daemon_url=_bridge_daemon_url,
                            )
                        )
                except Exception as exc:  # noqa: BLE001 — non-fatal if offline/misconfigured
                    logger.debug("openAW A2A bridge auto-start skipped: %s", exc)

        # Turns a killed process left open are run to a terminal outcome
        # (adk.turn_journal). In the background: startup never waits on a model.
        _state["turn_resume_task"] = asyncio.create_task(_resume_interrupted_turns())

        # Claude Code runs as an awsh session in the harness daemon; this daemon keeps that
        # daemon up so a machine where only awdk came up still has a host (adk.harness_supervisor).
        from adk import harness_supervisor as _harness_supervisor
        if _harness_supervisor.autostart_enabled():
            _harness_bind = (
                config.server_host
                if _is_loopback_host(config.server_host)
                else config.server_host
            )
            _state["harness_supervisor_task"] = asyncio.create_task(
                _harness_supervisor.supervise(host=_harness_bind or "127.0.0.1")
            )

        yield
        # ── Shutdown cleanup ──
        # Cancel any in-flight chat turns immediately so SIGTERM stops `adk run`
        # cleanly instead of waiting minutes for a CPU model generation (P2-2).
        for _sid, _turn_fut in list(_TURN_TASKS.items()):
            if _turn_fut and not _turn_fut.done():
                _turn_fut.cancel()
        for _task_key in (
            "heartbeat_task",
            "workflow_mirror_task",
            "openaw_a2a_bridge_task",
            "harness_supervisor_task",
        ):
            _bg_task = _state.get(_task_key)
            if _bg_task and not _bg_task.done():
                _bg_task.cancel()
                try:
                    await _bg_task
                except asyncio.CancelledError:
                    logger.debug("%s cancelled on shutdown", _task_key)
                except Exception as exc:  # noqa: BLE001 -- shutdown must finish
                    logger.debug("%s ended with %s on shutdown", _task_key, exc)
        try:
            _harness_supervisor.stop_owned()
        except Exception as exc:  # noqa: BLE001 -- shutdown must finish
            logger.debug("harness child cleanup failed: %s", exc)
        try:
            from adk import enrollment as _enrollment_mod
            await _enrollment_mod.stop_heartbeat()
        except Exception as exc:  # noqa: BLE001 -- shutdown must finish
            logger.debug("node heartbeat stop failed: %s", exc)
        try:
            from adk import fleet_enroll as _fleet_enroll_mod
            _link_task = _fleet_enroll_mod._node_link_task
            if _link_task is not None and not _link_task.done():
                _link_task.cancel()
        except Exception as exc:  # noqa: BLE001 -- shutdown must finish
            logger.debug("session link stop failed: %s", exc)
        await _deregister_fleet_endpoint()
        _elysium_relay = _state.get("elysium_relay")
        if _elysium_relay:
            await _elysium_relay.stop_heartbeat()
            await _elysium_relay.disconnect_relay_hub()
        bridge = _state.get("aither_bridge")
        if bridge:
            await bridge.stop()
        chat = _state.get("chat_relay")
        if chat:
            await chat.stop_irc_server()
        relay_client = _state.get("relay_client")
        if relay_client:
            try:
                await relay_client.disconnect()
            except (OSError, RuntimeError) as exc:
                logger.warning(f"relay_client disconnect on shutdown failed: {exc}")

    app = FastAPI(
        title=f"AitherADK — {'Fleet' if is_fleet else identity}",
        version=__version__,
        docs_url="/docs",
        lifespan=_lifespan,
    )

    _cors_origins = os.getenv("AITHER_CORS_ORIGINS", "").split(",")
    _cors_origins = [o.strip() for o in _cors_origins if o.strip()]
    # THE AITHERIUM SURFACES MUST BE HERE OR THE DAEMON IS UNDETECTABLE FROM THE WEB.
    #
    # aitherium.com's Living OS probes the visitor's own loopback for a running node
    # (AitherVeil components/os/use-local-node.ts) — that is the "the page notices the
    # software you just installed" moment. Measured 2026-07-31 on the owner's own box: the
    # daemon answered `GET http://127.0.0.1:9001/health` with 200 and
    # `{"status":"healthy","agent":"adk-daemon","version":"2.25.1"}`, and the page still
    # said "no node", because the default list below was localhost-dev only, so the browser
    # discarded the response for want of an Access-Control-Allow-Origin. Nothing logged on
    # either side. The Awconnect EXTENSION saw the same daemon fine (extensions bypass
    # CORS with host permissions) and displayed "node online" a few pixels away from the
    # page's "no node" — which reads as the page being broken rather than as a CORS policy.
    #
    # Still an explicit allowlist, never a wildcard: this daemon is on loopback with the
    # user's own tools attached, so the set of origins that may talk to it is a security
    # decision. allow_credentials stays OFF, so no ambient cookie rides along.
    # 🚨 THIS LIST MUST COVER EVERY ORIGIN THE ADAPTER RUNS ON, and until 2026-08-24
    # it covered four of twelve. the Bonsai adapter script carries its own
    # ALLOWED_HOSTS -- the surfaces where the page may run at all -- and the two were
    # hand-maintained separately, so the page ran on origins this daemon refused.
    #
    # Measured that day on the owner's box: nine local services up, `adk up` answering
    # GET http://127.0.0.1:9001/v1/models with 200, and
    # https://wizzense.github.io/GobboNet/ reporting no node and offering a 545 MB
    # in-browser download instead. The page advertises the opposite in its own banner --
    # "ALREADY RUNNING YOUR OWN? PIP INSTALL AWDK THEN ADK UP WORKS TOO, WITH NO
    # SIGN-IN" -- so the instruction on screen was false for the person reading it.
    # Nothing logs it: the daemon answers, the browser silently discards the response
    # for want of an Access-Control-Allow-Origin, and curl from a shell reports 200
    # because curl does not enforce CORS. Preflight per origin, measured:
    #     aitherium.com          200
    #     wizzense.github.io     400   <- the page the user was actually on
    #     gobbonet.aitherium.com 400
    #
    # This is the SAME defect the comment above records being fixed once for
    # aitherium.com. It recurred because that fix was a LIST, not a rule, and the
    # second list lived in another repo tree.
    #
    # Still an explicit allowlist, never a wildcard, and allow_credentials stays OFF.
    # Verified after the fix: the three above answer 200 and evil.example.com still 400.
    _aitherium_origins = [
        "https://aitherium.com",
        "https://www.aitherium.com",
        "https://api.aitherium.com",
        # The ONE live page host (hostname consolidation, 2026-10-04). Also matched by
        # the tenant rule below, but that rule is off whenever AITHER_CORS_ORIGINS is set
        # or the daemon is offline-narrowed, so the page host is named explicitly.
        "https://app.aitherium.com",
        "https://homeos.aitherium.com",
        "https://veil.aitherium.com",
        "https://openaw.org",
        "https://www.openaw.org",
        "https://eusyra.com",
        # Desktop & spatial surfaces.
        "https://desktop.aitherium.com",
        "https://spaces.aitherium.com",
        # TENANT SUBDOMAINS ARE NOT LISTED HERE, deliberately, twice over.
        #
        # They are matched by the rule at the middleware instead. Naming them
        # here shipped a CLIENT LIST in a package strangers pip install: no
        # secret scanner fires on a hostname, and `pip download awdk` turns it
        # into a roster of who bought what. That is not our secret to spend.
        #
        # It also fixes what the comment above complains about -- the defect
        # 'recurred because that fix was a LIST, not a rule'. A list needs an
        # edit and a release per tenant, so each new customer is undetectable
        # from the web until somebody remembers. A rule covers them the day
        # they exist.
        # Our GitHub Pages demo (wizzense is the owner's account). UPSTREAM's own
        # Pages site (elodineofficial.github.io) was listed here too until 2026-10-03
        # and is gone on purpose: a third party's origin may not POST /chat to a
        # stranger's agent, and with loopback trusted that is what the entry granted.
        "https://wizzense.github.io",
    ]
    # OFFLINE NARROWS THE ALLOWLIST TO LOOPBACK, as the harness daemon already does.
    # "Offline" promises nothing leaves the machine until someone signs in; a hosted
    # page that can POST /chat to the local agent and read the reply breaks that
    # promise from the other direction. An explicit AITHER_CORS_ORIGINS still wins.
    _offline_origins = _local_auth.is_offline()
    _loopback_origins = [
        "http://localhost:3000", "http://localhost:8080",
        "http://127.0.0.1:3000", "http://127.0.0.1:8080",
    ]
    if _offline_origins:
        _aitherium_origins = []
    # Tenant surfaces as a RULE. Bounded on purpose: https only, ONE label,
    # our apex and nothing else -- evil.example.com, aitherium.com.evil.test,
    # a.b.aitherium.com and http:// all fail it (verified in both directions).
    #
    # NOT applied when the operator supplied AITHER_CORS_ORIGINS: an explicit
    # list is a decision, and silently widening it back to every subdomain of
    # ours would override the person who made it.
    #
    # Expressible as a rule here specifically because allow_credentials stays
    # OFF -- it is never set, and three comments in this file say so -- so a
    # matching origin still carries no ambient cookie.
    _tenant_origin_rule = (
        None if _cors_origins or _offline_origins
        else r"^https://[a-z0-9][a-z0-9-]*\.aitherium\.com$"
    )
    _cors_allowed = frozenset(_cors_origins or [*_aitherium_origins, *_loopback_origins])
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=_tenant_origin_rule,
        allow_origins=_cors_origins or [*_aitherium_origins, *_loopback_origins],
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        # Athena: no wildcard — only the headers our clients actually send. A
        # permissive list widens what a whitelisted-origin page can do cross-site.
        allow_headers=["Authorization", "Content-Type", "Accept",
                       "X-Caller-Type", "X-Request-ID", "X-Tenant-ID", "X-Workspace-ID"],
        # PRIVATE NETWORK ACCESS -- without this the allowlist above is necessary and
        # NOT sufficient, and the daemon is undetectable from the web for a SECOND
        # reason that looks identical to the first.
        #
        # Chrome treats an https:// page fetching http://127.0.0.1 as a private-network
        # request and sends `Access-Control-Request-Private-Network: true` on the
        # preflight. Starlette KNOWS about that header and REFUSES by default: measured
        # 2026-08-22 against this daemon, a plain preflight returned 200 while the same
        # preflight plus that one header returned `400 Disallowed CORS private-network`.
        # The browser then discards the response and aitherium.com reports "no node"
        # while `curl http://127.0.0.1:9001/v1/models` answers 200 with a correct
        # Access-Control-Allow-Origin -- so every hand check from a shell says the node
        # is detectable and every real browser disagrees.
        #
        # That is the SAME failure the comment above documents (origin missing from the
        # allowlist), recurring one layer deeper after it was fixed, with the identical
        # symptom and no log line on either side. The extension still sees the daemon
        # fine, because extensions bypass both CORS and PNA with host permissions -- so
        # the side panel can read "node online" a few pixels from the page's "no node".
        #
        # Scoped by construction, not widened: PNA exists to stop a public site probing
        # your LAN, and this grant applies only to the explicit origin allowlist above.
        # allow_credentials stays OFF, so no ambient cookie rides along. A wildcard
        # origin here would hand every website on the internet a port scanner.
        **_pna_kwargs(),
    )

    # Trace ID middleware — generates/propagates X-Request-ID on every request
    app.add_middleware(TraceMiddleware)

    # In-flight chat turns, reported by /health so the :9001 watchdog can tell a
    # BUSY daemon from a wedged one and never kill a turn it could simply wait out.
    from adk.inflight import InflightChatMiddleware, InflightTracker
    _chat_inflight = InflightTracker()
    app.state.chat_inflight = _chat_inflight
    app.add_middleware(InflightChatMiddleware, tracker=_chat_inflight)

    # State shared across endpoints
    _state: dict[str, Any] = {
        "agent": agent,
        "identity": identity,
        "config": config,
        "fleet": None,
        "is_fleet": is_fleet,
        "service_bridge": None,
        # Per-name agent cache — see get_agent() below. Without this,
        # every /chat/stream for a non-default name (e.g. "aither") rebuilt a
        # brand-new AitherAgent from scratch: pack discovery, all built-in +
        # tool-pack tools, MCP gateway attach, MicroScheduler connect, skill
        # loading. Measured live 2026-08-24: 5-90+ seconds of silent work on
        # EVERY message, not just the first.
        "agents_by_name": {},
        # The scope template for agents THIS server builds. Until 2026-10-12 the
        # crystal bound only when an out-of-repo launcher exported
        # ADK_CRYSTAL_SCOPE; the shipped start script and `adk serve` left it unset,
        # so every awsh turn ran with no awm facts and no code-graph symbols and
        # nothing logged it. Held here, not written into os.environ, so building an
        # app never changes what other agents in the process (or a test run) bind.
        # ADK_CRYSTAL_SCOPE set to "" is the explicit opt-out.
        "crystal_scope": (os.environ.get("ADK_CRYSTAL_SCOPE")
                          if os.environ.get("ADK_CRYSTAL_SCOPE") is not None
                          else _DEFAULT_CRYSTAL_SCOPE),
    }

    # ─── Auth middleware (enabled via AITHER_SERVER_API_KEY / AITHER_API_KEY,
    #     required fail-closed whenever binding non-loopback) ───

    _server_api_key = (
        os.getenv("AITHER_SERVER_API_KEY", "").strip()
        or (getattr(config, "aither_api_key", "") or "").strip()
    )
    _non_loopback_bind = not _is_loopback_bind_host(getattr(config, "server_host", "127.0.0.1"))
    # The per-user local credential (adk/local_auth.py). Minted on every start so the
    # owner's own clients can always present it; ENFORCED on loopback only when
    # AITHER_LOCAL_AUTH resolves to `required` (the default on an offline box). A token
    # that cannot be written fails CLOSED: required mode then refuses every gated route.
    _local_auth_required = _local_auth.mode() == "required"
    try:
        _local_token: Optional[str] = _local_auth.ensure_token()
    except OSError as exc:
        logger.warning("local auth token unavailable (%s): gated routes need the API key", exc)
        _local_token = None

    _browser_pair_paths = frozenset({"/local/browser-pair/challenge", "/local/browser-pair"})
    # The extension-pair door (adk/extension_pair.py). start/poll carry no credential
    # by design -- the Origin + loopback Host gate and the OWNER's approval out of
    # band are the credentials -- so they pass the middleware and guard themselves.
    # approve/pending/revoke stay OUT of this set: they demand the owner's local
    # token at the route, in EVERY mode.
    # challenge/grant are the one-step door: the SIGNED-IN extension proves, with an
    # Identity grant signed by this device's own command key, that its account may
    # command this machine -- no code, no card. They guard themselves the same way.
    _extension_pair_paths = frozenset({
        "/local/extension-pair/start", "/local/extension-pair/poll",
        "/local/extension-pair/challenge", "/local/extension-pair/grant"})

    def _local_token_ok(request: Request) -> bool:
        return _local_auth.matches(_local_auth.presented(request.headers), _local_token)

    # "/" and "/chat" serve only the static chat page (no data); the page then
    # authenticates to the gated /chat/stream with the bearer from its URL fragment.
    # Similarly, "/aeon" serves the group-chat UI; "/aeon/stream" is bearer-gated.
    _skip_auth_paths = {"/", "/chat", "/aeon", "/ui", "/local", "/phone-twin", "/health", "/docs",
                        "/openapi.json", "/metrics", "/demo", "/redoc",
                        # Canonical A2A v0.3.0 read-only Agent Card discovery.
                        "/.well-known/agent-card.json", "/.well-known/agent.json",
                        # The landpage's community shelf. Public by construction:
                        # it proxies a directory that is already public, holds no
                        # secret, and is read by visitors with no session. Listed
                        # EXACTLY, never as a prefix -- /api/* is otherwise gated.
                        "/api/demos/community.json"}
    if not schema_routes_public(_server_api_key):
        _skip_auth_paths -= _SCHEMA_PATHS

    app.state.bot_runtime = None
    if bot_dir is not None:
        from adk.bots.runtime import BotRuntime, mount_bot_routes

        bot_runtime = BotRuntime(
            bot_dir,
            backend=bot_backend,
            allow_local_actions=bot_allow_local_actions,
        )
        app.state.bot_runtime = bot_runtime
        _skip_auth_paths.add(f"{clean_prefix}/bot/ui")
        if clean_prefix:
            _skip_auth_paths.add(clean_prefix)
            _skip_auth_paths.add(f"{clean_prefix}/")
            mount_bot_routes(
                app,
                bot_runtime,
                prefix=clean_prefix,
                include_openai_chat=True,
                include_root_ui=True,
            )
        elif dedicated_bot:
            mount_bot_routes(
                app,
                bot_runtime,
                prefix="",
                include_openai_chat=True,
                include_root_ui=True,
            )
        else:
            mount_bot_routes(
                app,
                bot_runtime,
                prefix="",
                include_openai_chat=False,
                include_root_ui=False,
            )

    def _is_pack_ui_asset(path: str) -> bool:
        """Pack-UI static assets are unauthenticated like the console shell at "/".

        The console mounts pack UIs in sandboxed iframes with NO token — that is
        the security model: the bearer never enters pack code — so the iframe
        cannot send an Authorization header for its own HTML/JS/CSS. The asset
        route only serves files from an enabled pack's declared assets dir, and
        every privileged action still goes through the bearer-gated
        /admin/packs/*/tools/*/invoke bridge. Deliberately narrow match: the
        pack-UI prefix and the bridge SDK, nothing else under /packs/.
        """
        if path == "/packs/_sdk.js":
            return True
        if ".." in path or "\\" in path or "%2e" in path.lower():
            return False
        return bool(_PACK_UI_ASSET_PATH_RE.match(path))

    # Valid caller types for header validation (prevents spoofing)
    _valid_caller_types = {"PLATFORM", "PUBLIC", "DEMO", "TENANT", "ANONYMOUS"}

    # ── CSRF: a cross-site page may not drive a mutating route ──────────────────
    # Loopback is trusted by the auth middleware below, so a browser tab on any
    # site could otherwise fire a "simple" (no-preflight) POST at 127.0.0.1 and
    # have it executed; CORS only hides the RESPONSE. When a browser sends an
    # Origin it must be one we serve (the CORS allowlist, a first-party surface,
    # the daemon itself / another loopback port, or an allowed extension). The
    # chat and execute routes additionally require a JSON body, which a simple
    # cross-site form or text/plain fetch cannot send. No Origin (curl, the CLI,
    # awsh, awdesk's main process) is unchanged.
    _csrf_methods = frozenset({"POST", "PUT", "PATCH", "DELETE"})
    _csrf_loopback_origin = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d{1,5})?$")
    _csrf_json_only = re.compile(
        r"^/(chat(/.*)?|v1/chat/completions|agents/[^/]+/chat(/.*)?|cli/execute|x-session/import)$"
    )

    def _csrf_origin_ok(origin: str) -> bool:
        if origin in _cors_allowed or _csrf_loopback_origin.match(origin):
            return True
        if _offline_origins and not _cors_origins:
            # Offline trusts no hosted page: loopback (above) and the pinned
            # extension (below) only -- the same narrowing the CORS list got.
            from adk.extension_id import allowed_extension_origins
            return origin in allowed_extension_origins()
        if origin in _handoff_origins:
            return True
        if _tenant_origin_rule and re.match(_tenant_origin_rule, origin):
            return True
        if _handoff_origin_rule.match(origin):
            return True
        from adk.extension_id import allowed_extension_origins
        return origin in allowed_extension_origins()

    @app.middleware("http")
    async def _csrf_middleware(request: Request, call_next):
        if request.method not in _csrf_methods:
            return await call_next(request)
        origin = request.headers.get("origin")
        if origin is None:
            if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
                return JSONResponse(
                    status_code=403, content={"error": "cross-site request refused"}
                )
            return await call_next(request)
        # The browser-pair door and the paths a browser token opens admit the first-party
        # page OFFLINE too (see _grant_door_cors): the auth gate, not the Origin, decides
        # there -- a grant or an origin-bound token, never ambient trust.
        grant_door = (_browser_grant.FIRST_PARTY_ORIGIN.match(origin) is not None and (
            request.url.path in _browser_pair_paths
            or request.url.path.startswith(
                tuple(p for ps in _browser_grant.SCOPE_PATHS.values() for p in ps))))
        if not grant_door and not _csrf_origin_ok(origin):
            return JSONResponse(status_code=403, content={"error": "cross-origin request refused"})
        if _csrf_json_only.match(request.url.path):
            ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return JSONResponse(status_code=415,
                                    content={"error": "application/json required"})
        return await call_next(request)

    # ── WebSockets: the same Origin and local-credential rule, BEFORE accept ────────────
    # `@app.middleware("http")` never sees a `websocket` scope, and browsers apply no CORS
    # to a WebSocket: without this, /ws/chat (and any websocket route a router adds) was
    # open to any local process and any web page while POST /chat answered 401. This
    # wraps EVERY websocket route, so a new one cannot be added outside it. Refusal is a
    # close before accept, which the server turns into an HTTP 403 handshake failure.
    def _ws_host_ok(host_header: str, scope: dict) -> bool:
        if _non_loopback_bind:
            return True
        raw = (host_header or "").strip().lower()
        if not raw:
            return True
        if raw.startswith("["):
            end = raw.find("]")
            if end < 0:
                return False
            name = raw[: end + 1]
            rest = raw[end + 1 :]
            if rest and (not rest.startswith(":") or not rest[1:].isdigit()):
                return False
        elif ":" in raw:
            name, port_part = raw.split(":", 1)
            if not port_part.isdigit():
                return False
        else:
            name = raw
        if name in ("127.0.0.1", "localhost", "[::1]"):
            return True
        srv = scope.get("server")
        is_testserver = (
            name == "testserver"
            and isinstance(srv, (list, tuple))
            and bool(srv)
            and srv[0] == "testserver"
        )
        if is_testserver:
            return True
        return False

    def _ws_refusal(scope: dict) -> str:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers") or []}
        origin = headers.get("origin")
        if origin is not None and not _csrf_origin_ok(origin):
            return "cross-origin websocket refused"
        if origin is None and (headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            return "cross-site websocket refused"
        if not _ws_host_ok(headers.get("host", ""), scope):
            return "disallowed websocket host"
        given = _local_auth.presented(headers)
        if _local_auth_required:
            if _local_auth.matches(given, _local_token):
                return ""
            if _server_api_key and _local_auth.matches(given, _server_api_key):
                return ""
            return "local credential required (X-Aither-Local-Token)"
        if _server_api_key:
            if _local_auth.matches(given, _server_api_key):
                return ""
            return "API key required (Authorization: Bearer)"
        if _non_loopback_bind:
            return "authentication required when bound to non-loopback interface"
        return ""

    class _WebSocketGuard:
        def __init__(self, inner):
            self.inner = inner

        async def __call__(self, scope, receive, send):
            if scope.get("type") == "websocket":
                why = _ws_refusal(scope)
                if why:
                    logger.info("websocket %s refused: %s", scope.get("path"), why)
                    await send({"type": "websocket.close", "code": 1008, "reason": why})
                    return
            await self.inner(scope, receive, send)

    app.add_middleware(_WebSocketGuard)

    @app.middleware("http")
    async def _auth_middleware(request: Request, call_next):
        """Bearer token auth + caller-type header validation.

        Validates X-Caller-Type header to prevent header-spoofing attacks.
        External requests cannot claim PLATFORM caller type.
        """
        if request.url.path in _skip_auth_paths or _is_pack_ui_asset(request.url.path):
            # The skip list names PAGES, so it covers reads only, in EVERY mode:
            # POST /chat is the chat endpoint, not the page that shares its path.
            # (Until 2026-11-08 the non-required mode let POST /chat through, so a
            # bearer-protected server answered anyone over its public tunnel.)
            if request.method in ("GET", "HEAD", "OPTIONS"):
                return await call_next(request)

        # Validate X-Caller-Type if present (prevent spoofing)
        caller_type = request.headers.get("x-caller-type", "")
        if caller_type:
            if caller_type not in _valid_caller_types:
                return JSONResponse(
                    status_code=400,
                    content={"error": f"Invalid X-Caller-Type: {caller_type}"},
                )
            # External requests cannot claim PLATFORM — that's internal-only
            if caller_type == "PLATFORM" and _server_api_key:
                auth_header = request.headers.get("authorization", "")
                platform_tok = auth_header[7:] if auth_header.startswith("Bearer ") else ""
                # hmac.compare_digest: constant-time, no early-exit timing leak over the tunnel
                if not platform_tok or not hmac.compare_digest(platform_tok, _server_api_key):
                    return JSONResponse(
                        status_code=403,
                        content={"error": "PLATFORM caller type requires valid API key"},
                    )

        # N42: /admin/cli/exec executes arbitrary adk CLI commands on the host.
        # ALWAYS require X-Aither-Local-Token or AITHER_SERVER_API_KEY bearer —
        # even on 127.0.0.1 when AITHER_OFFLINE=1 / AITHER_LOCAL_AUTH=required is unset.
        if request.url.path == "/admin/cli/exec" and request.method != "OPTIONS":
            _cli_auth_ok = _local_token_ok(request)
            if not _cli_auth_ok and _server_api_key:
                _cli_ah = request.headers.get("authorization", "")
                _cli_tok = _cli_ah[7:] if _cli_ah.startswith("Bearer ") else ""
                if _cli_tok and hmac.compare_digest(_cli_tok, _server_api_key):
                    _cli_auth_ok = True
            if not _cli_auth_ok:
                return JSONResponse(
                    status_code=401,
                    content={
                        "error": (
                            "Authentication required for /admin/cli/exec: send "
                            "X-Aither-Local-Token (~/.aither/daemon-token) or "
                            "Authorization: Bearer <AITHER_SERVER_API_KEY>."
                        ),
                    },
                )

        if _local_auth_required:
            # Loopback is a MACHINE, not a person: every caller proves it can read the
            # owner's ~/.aither/daemon-token, or presents the remote API key. A CORS
            # preflight carries no credential and changes nothing, so it passes.
            if request.method == "OPTIONS":
                return await call_next(request)
            if _local_token_ok(request):
                return await call_next(request)
            auth_header = request.headers.get("authorization", "")
            tok = auth_header[7:] if auth_header.startswith("Bearer ") else ""
            if _server_api_key and tok and hmac.compare_digest(tok, _server_api_key):
                return await call_next(request)
            # The browser-pair door verifies an Identity-signed grant itself; a
            # browser token it minted opens ONLY its scope, ONLY from its origin.
            if request.url.path in _browser_pair_paths:
                return await call_next(request)
            if tok and _browser_grant.token_allows(
                    tok, request.headers.get("origin"), request.url.path):
                # Routes read this to keep a page token out of the agent loop.
                request.state.browser_scope = _browser_grant.token_scope(tok)
                return await call_next(request)
            # A paired Awconnect extension (adk/extension_pair.py): a NARROW, expiring
            # token the OWNER approved at a terminal, opening only SCOPE_PATHS and
            # refused when the request carries any non-extension Origin. The flag lets
            # the few doors with a second lock (the MCP endpoint's key, the handoff and
            # whoami guards) honour the SAME decision instead of re-deriving it.
            if request.url.path in _extension_pair_paths:
                return await call_next(request)
            if tok and _extension_pair.token_allows(
                    tok, request.url.path, request.method,
                    origin=request.headers.get("origin")):
                request.state.extension_paired = True
                return await call_next(request)
            # A2A JSON-RPC enforces its own Ed25519 signature + registry trust gate
            # (fail-closed 403 on skills/invoke and on all methods when
            # AITHER_A2A_REQUIRE_TRUST=true). Allow signed A2A requests (or any
            # /a2a call when A2A trust enforcement is active) to reach that gate
            # instead of failing with 401 local-token before Ed25519 verification.
            if request.url.path == "/a2a" and request.method == "POST":
                from adk.a2a_trust import should_require_a2a_trust
                if (
                    (request.headers.get("x-signature") and request.headers.get("x-public-key"))
                    or should_require_a2a_trust()
                ):
                    return await call_next(request)
            return JSONResponse(status_code=401, content={
                "error": "local credential required: send X-Aither-Local-Token with the "
                         "contents of ~/.aither/daemon-token (AITHER_LOCAL_AUTH=required)"})

        if not _server_api_key:
            if _non_loopback_bind:
                return JSONResponse(
                    status_code=401,
                    content={
                        "error": (
                            "Authentication required when bound to a non-loopback address. "
                            "Configure AITHER_API_KEY / AITHER_SERVER_API_KEY or bind 127.0.0.1."
                        ),
                    },
                )
            auth_header = request.headers.get("authorization", "")
            tok = auth_header[7:] if auth_header.startswith("Bearer ") else ""
            if tok and _extension_pair.token_allows(
                    tok, request.url.path, request.method,
                    origin=request.headers.get("origin")):
                request.state.extension_paired = True
            client_host = request.client.host if request.client else ""
            forwarded = any((request.headers.get(h) or "").strip() for h in _PROXY_HEADERS)
            is_local_peer = (
                (
                    client_host in ("127.0.0.1", "::1", "localhost", "testclient")
                    or client_host.startswith("127.")
                )
                and not forwarded
            )
            if is_local_peer:
                return await call_next(request)
            # Non-loopback / forwarded caller with no AITHER_SERVER_API_KEY configured:
            # NEVER expose sensitive exec/secrets routes unauthenticated over the network.
            _path = request.url.path
            _is_sensitive_remote = (
                _path == "/admin/cli/exec"
                or _path.startswith("/admin/cli/")
                or _path.startswith("/secrets")
                or _path.startswith("/admin/secrets")
            )
            _allow_unauth_remote = (
                os.getenv("AITHER_ALLOW_UNAUTHENTICATED_REMOTE", "").strip().lower()
                in ("1", "true", "yes", "on")
            )
            if _path in ("/health", "/.well-known/agent.json"):
                return await call_next(request)
            if _is_sensitive_remote or not _allow_unauth_remote:
                return JSONResponse(
                    status_code=401,
                    content={
                        "error": (
                            "Remote unauthenticated access blocked. Bind 127.0.0.1 or set "
                            "AITHER_SERVER_API_KEY and send Authorization: Bearer <key>."
                        ),
                    },
                )
            return await call_next(request)

        # Genuine local access is trusted — no token needed when you're on the box.
        # A request whose immediate peer is loopback AND which carries no proxy /
        # forwarding headers can only have originated on THIS machine. Cloudflare
        # (and any reverse proxy) hits loopback too, but always adds
        # X-Forwarded-For / Cf-Connecting-Ip / Forwarded, so the PUBLIC tunnel stays
        # bearer-gated. This is what makes "open my own agent" seamless in the mesh
        # without pasting a token into the URL.
        client_host = request.client.host if request.client else ""
        forwarded = any((request.headers.get(h) or "").strip() for h in _PROXY_HEADERS)
        if client_host in ("127.0.0.1", "::1") and not forwarded:
            return await call_next(request)

        auth_header = request.headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return JSONResponse(status_code=401, content={"error": "Missing or invalid Authorization header"})
        token = auth_header[7:]
        # hmac.compare_digest: constant-time comparison — the bearer is reachable over
        # the public trycloudflare tunnel, so a byte-by-byte `!=` would leak the token
        # position-by-position to a timing attacker.
        if not hmac.compare_digest(token, _server_api_key):
            return JSONResponse(status_code=401, content={"error": "Invalid API key"})
        return await call_next(request)

    async def _init_fleet():
        """Initialize fleet mode (lazy, on first request)."""
        if _state["fleet"] is not None:
            return _state["fleet"]
        from adk.fleet import load_fleet
        fleet = load_fleet(
            path=fleet_path,
            agent_names=fleet_agents,
            config=config,
        )
        _state["fleet"] = fleet
        return fleet

    async def _resume_interrupted_turns() -> None:
        from adk import turn_journal

        try:
            report = await turn_journal.resume_open_turns(
                get_agent,
                auto_resume=turn_journal.auto_resume_enabled(),
            )
        except Exception as exc:  # noqa: BLE001 -- never blocks or fails startup
            logger.warning("turn resume failed: %s: %s", type(exc).__name__, exc)
            report = {"error": f"{type(exc).__name__}: {exc}"}
        _state["turn_resume"] = {
            k: (len(v) if isinstance(v, list) else v) for k, v in report.items()}

    async def get_agent(name: str | None = None, *, is_local: bool = False) -> AitherAgent:
        """Get agent by name. In fleet mode, routes to the right agent.

        ``is_local`` marks a request from the owner's own terminal client. Such a
        client sends the default persona ``aither`` when no pack names an agent;
        on a daemon started with its own ``--identity`` that persona is answered by
        the primary agent instead of a second, thinner one (see below).
        """
        if name is not None and name != "" and not _valid_agent_name(name):
            raise HTTPException(status_code=400, detail="invalid_agent_name")
        if is_fleet:
            fleet = await _init_fleet()
            if name and name in fleet.registry:
                return fleet.registry.get(name)
            # Default to orchestrator
            orch = fleet.get_orchestrator()
            if orch:
                return orch
            # Fallback to first agent
            if fleet.agents:
                return fleet.agents[0]

        if _state["agent"] is None:
            # Load agent spec with customization overrides
            from pathlib import Path

            identity = _state["identity"]
            agent_spec = {}

            # Try to load agent spec from installed pack
            pack_dir = Path.home() / ".aither" / "agents" / identity
            if pack_dir.exists():
                agent_spec = _load_persona_spec(pack_dir, identity)

            # Build AitherAgent with optional system_prompt override
            kwargs = {
                "name": identity,
                "identity": identity,
                "config": _state["config"],
                "load_packs": True,
            }
            if agent_spec.get("system_prompt"):
                kwargs["system_prompt"] = agent_spec["system_prompt"]
            if agent_spec.get("tool_grants"):
                kwargs["tool_grants"] = agent_spec["tool_grants"]
            _cr = _daemon_default_crystal(identity, _state.get("crystal_scope"))
            if _cr is not None:
                kwargs["crystal"] = _cr

            _state["agent"] = AitherAgent(**kwargs)
            _wire_daemon_agent(_state["agent"])
        agent = _state["agent"]

        # The terminal client's default persona is the daemon's own agent. Measured
        # 2026-10-12: awsh sent persona "aither" on every turn, so a daemon started
        # with --identity adk-daemon built a SECOND agent named aither whose identity
        # defaults carry no python, code, git or graph tools, and every awsh turn ran
        # on that one. Only the local client's default is aliased; any other name,
        # and any remote caller, still gets the agent it asked for.
        if is_local and name == _CLIENT_DEFAULT_PERSONA and agent.name != name:
            return agent

        # If a different agent is requested in single mode, reuse it if we
        # already built one. Rebuilding on every call redid pack
        # discovery + tool registration + MCP/MicroScheduler reattach on
        # every single message — this cache is what makes the 2nd+ message
        # to the same named agent fast instead of paying that tax again.
        if name and name != agent.name:
            cache: dict[str, AitherAgent] = _state["agents_by_name"]
            cached = cache.pop(name, None)
            if cached is not None:
                cache[name] = cached
                _ensure_platform_tools_on(cached)
                return cached

            # Load agent spec for the requested agent
            from pathlib import Path

            agent_spec = {}
            pack_dir = Path.home() / ".aither" / "agents" / name
            if pack_dir.exists():
                agent_spec = _load_persona_spec(pack_dir, name)

            kwargs = {
                "name": name,
                "identity": name,
                "config": _state["config"],
                "load_packs": True,
            }
            if agent_spec.get("system_prompt"):
                kwargs["system_prompt"] = agent_spec["system_prompt"]
            if agent_spec.get("tool_grants"):
                kwargs["tool_grants"] = agent_spec["tool_grants"]
            _cr = _daemon_default_crystal(name, _state.get("crystal_scope"))
            if _cr is not None:
                kwargs["crystal"] = _cr

            built = AitherAgent(**kwargs)
            _wire_daemon_agent(built)
            while len(cache) >= _MAX_CACHED_AGENTS:
                cache.pop(next(iter(cache)))
            cache[name] = built
            # Platform tools are PER-AGENT: a freshly built agent starts from its
            # built-ins, and the startup attach registered on the default agent only.
            # Wire the gateway reach in now when the daemon is attached; when it is
            # not, the ensure-check on later cache hits and the attach sweep pick it
            # up on recovery.
            _ensure_platform_tools_on(built)
            return built

        return agent

    def _ensure_platform_tools_on(a) -> int:
        """Give this agent the platform reach if the daemon is attached and it lacks it.

        Bound to this daemon's live client and catalogue, so the registered closures
        always follow a reconnect. Cheap on the common path: one registry membership
        check. Never registers meta-tools that would search an empty catalogue — the
        exact "attached to nothing" failure the attach path refuses when the gateway
        lists 0 tools. Called on build, on every cache hit, and by the attach sweep,
        so a registration that failed mid-flap is retried on the next turn instead of
        leaving a built-in-only menu cached for the process lifetime.
        """
        if a is None or not _state.get("gateway_mcp_client"):
            return 0
        if not (_state.get("all_mcp_tools") or []):
            return 0
        try:
            names = {t.name for t in a._tools.list_tools()}
        except Exception:  # noqa: BLE001 — an agent without a registry cannot hold tools
            return 0
        if "search_tools" in names and "call_tool" in names:
            return 0
        try:
            n = register_gateway_tools_on(
                a,
                catalogue_getter=lambda: _state.get("all_mcp_tools", []),
                client_getter=lambda: _state.get("gateway_mcp_client"),
            )
            if n:
                logger.info(
                    "Platform tools registered on agent '%s' (%d tools)",
                    getattr(a, "name", "?"), n,
                )
            return n
        except Exception as exc:  # noqa: BLE001 — built-ins still serve the turn
            logger.warning("Platform tool registration failed: %s", exc)
            return 0

    # ─── The browser-pair door answers first-party pages even OFFLINE ───
    #
    # Offline narrows CORS to loopback (above), and offline is exactly where
    # AITHER_LOCAL_AUTH defaults to `required` -- the one mode the browser grant exists
    # for. So the pairing never worked in its own default case. Measured 2026-10-04 on
    # an offline daemon: GET /local/browser-pair/challenge from Origin
    # https://app.aitherium.com answered 200 with NO Access-Control-Allow-Origin, so
    # the browser discarded the nonce.
    #
    # Scoped to the pair door and the paths a browser token can open (SCOPE_PATHS),
    # first-party https origins only. CORS is not the guard here -- the auth gate is,
    # and it is untouched: without a grant every one of these paths still answers 401,
    # now readably. An explicit AITHER_CORS_ORIGINS still wins (an operator's list).
    _grant_door_prefixes = tuple(p for ps in _browser_grant.SCOPE_PATHS.values() for p in ps)

    def _grant_door(path: str) -> bool:
        return path in _browser_pair_paths or path.startswith(_grant_door_prefixes)

    # LIVENESS, NOT THE HEALTH REPORT. The "This device" page probes GET /health; offline,
    # that answered 200 with no Access-Control-Allow-Origin, so the page read "browser
    # blocked the reply -- update awdk" on a CURRENT daemon (measured 2026-10-13 on 3.8.68)
    # and the advice could never work. The full body names install paths and the guard's
    # counters, so a first-party page offline gets only what the pair door already
    # discloses: it is up, which version, and that it is offline (pair to go further).
    def _offline_liveness(request: Request) -> bool:
        return request.url.path == "/health" and request.method in ("GET", "HEAD", "OPTIONS")

    @app.middleware("http")
    async def _grant_door_cors(request: Request, call_next):
        origin = request.headers.get("origin") or ""
        if (not _offline_origins or _cors_origins
                or not (_grant_door(request.url.path) or _offline_liveness(request))
                or not _browser_grant.FIRST_PARTY_ORIGIN.match(origin)):
            return await call_next(request)
        cors = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
        if _offline_liveness(request) and request.method != "OPTIONS":
            return JSONResponse(
                {"status": "healthy", "agent": "adk-daemon", "version": __version__,
                 "offline": True, "pair": "/local/browser-pair/challenge"},
                headers=cors,
            )
        if request.method == "OPTIONS" and request.headers.get("access-control-request-method"):
            cors.update({
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, Content-Type",
                "Access-Control-Max-Age": "600",
            })
            if request.headers.get("access-control-request-private-network") == "true":
                cors["Access-Control-Allow-Private-Network"] = "true"
            return Response(status_code=204, headers=cors)
        response = await call_next(request)
        response.headers.update(cors)
        return response

    # ─── Metrics (Prometheus) ───

    @app.get("/metrics")
    async def metrics_endpoint(request: Request):
        """Prometheus-compatible metrics export. Requires auth token or localhost."""
        # Allow localhost and container-internal access without auth
        client_host = request.client.host if request.client else ""
        forwarded = any((request.headers.get(h) or "").strip() for h in _PROXY_HEADERS)
        is_local = (
            client_host in ("127.0.0.1", "::1", "localhost", "") and not forwarded
        )
        if not is_local:
            auth = request.headers.get("authorization", "")
            metrics_token = os.getenv("AITHER_METRICS_TOKEN", "")
            if metrics_token and auth != f"Bearer {metrics_token}":
                return JSONResponse({"error": "unauthorized"}, status_code=401)
        return PlainTextResponse(get_metrics().export(), media_type="text/plain; version=0.0.4")

    # ─── Health ───

    # -- Components: what is installed on THIS device, for hosts that render it ------
    # The Living Desktop's "On this device" lane, awdesk's tray, awsh packs and the
    # aitheros launcher all ask this one question; before 2026-09-06 each kept its own
    # list and none derived from the registry. Loopback peer + first-party Origin
    # only: this enumerates local services and their ports, which a stranger's page
    # must not be able to read. 127.0.0.1 answers; a tab on youtube.com does not.
    def _trusted_extension_origins() -> frozenset[str]:
        """The pinned Awconnect origin(s): exact chrome-extension://<32 a-p>, never
        a pattern. Read per request so AITHER_TRUSTED_EXTENSION_IDS applies live.
        A web page cannot send a chrome-extension Origin, and Chrome's CORS keeps
        any OTHER extension from reading the answer (its origin is not listed)."""
        from adk.extension_id import trusted_extension_origins
        return trusted_extension_origins()

    _components_origins = frozenset({
        "https://aitherium.com", "https://www.aitherium.com",
        "http://localhost:3000", "http://127.0.0.1:3000",
    })
    _components_origin_rule = re.compile(r"^https://[a-z0-9][a-z0-9-]*\.aitherium\.com$")
    _components_loopback = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})

    def _components_guard(request: Request) -> None:
        peer = getattr(getattr(request, "client", None), "host", None)
        if peer not in _components_loopback:
            raise HTTPException(status_code=403, detail="components are loopback-only")
        origin = request.headers.get("origin", "")
        # No Origin = a native client on this machine (curl, awsh, awdesk); allowed.
        if origin and origin not in _components_origins \
                and not _components_origin_rule.match(origin) \
                and origin not in _trusted_extension_origins():
            raise HTTPException(status_code=403, detail="origin not allowed for components")

    @app.get("/components")
    async def components(request: Request):
        """Every component manifest known here + its live state (see addon_manager)."""
        _components_guard(request)
        from adk.addon_manager import AddonManager
        mgr = AddonManager()
        return {
            "host": "awdk",
            "port": int(os.getenv("AITHER_PORT") or os.getenv("AITHER_DAEMON_PORT") or 0),
            "components": mgr.components_inventory(),
        }

    @app.get("/health")
    async def health():
        a = None
        _bot_rt = getattr(app.state, "bot_runtime", None)
        if dedicated_bot and _bot_rt is not None and _state.get("agent") is None:
            provider = _bot_rt.manifest.backend
            agent_name = _bot_rt.manifest.id
        else:
            try:
                a = await get_agent()
                provider = a.llm.provider_name or "detecting..."
                agent_name = a.name
            except ConnectionError:
                provider = "none"
                agent_name = _state["identity"]

        result = {
            "status": "healthy",
            "agent": agent_name,
            "llm_backend": provider,
            "version": __version__,
            "gateway_connected": _state.get("gateway_connected", False),
            "gateway_mcp_connected": _state.get("gateway_mcp_connected", False),
            # Code currency: what is RUNNING, not what is on disk (see code_fingerprint).
            "code_fingerprint": _CODE_FINGERPRINT,
            "started_at": _STARTED_AT,
            # Turns being served right now. The watchdog defers a replace (and a
            # fingerprint-drift reload) while this is non-zero.
            "chat": _chat_inflight.snapshot(),
            # Running code vs installed code (adk/self_update.py), cached by the watcher.
            "code_update": _self_update_status(),
            # AFRL G10: is this process sealed? (awnix awdk health reads this)
            "air_gap": air_gap_health(),
        }

        # Capability, not liveness. `status: healthy` is TRUE of a daemon serving
        # turns with 7 built-in tools — and useless, because the interesting failure is
        # that it lost the other 1,227 to a gateway flap and will never notice. A probe
        # that cannot distinguish those two states is the reason two verification runs
        # returned false "silently non-functional" verdicts. So say which one this is.
        # "Attached" means TOOLS ARE CALLABLE, not "a socket opened". A client that
        # connected but registered nothing is the inert-feature state, and reporting it as
        # `platform` is exactly the lie this block exists to prevent.
        _attached = (
            bool(_state.get("gateway_mcp_connected"))
            and _state.get("mcp_tools_registered", 0) > 0
            and _state.get("mcp_tools_catalogue", 0) > 0
        )
        result["tools"] = {
            "mode": "platform" if _attached else "builtin-only",
            "registered": _state.get("mcp_tools_registered", 0),
            "catalogue": _state.get("mcp_tools_catalogue", 0),
            "attach_attempts": _state.get("mcp_attach_attempts", 0),
            "last_error": _state.get("mcp_last_error", ""),
            "retrying": bool(
                _state.get("mcp_supervisor_task")
                and not _state.get("mcp_attach_permanent_failure")
                and not _attached
            ),
        }
        if not _attached and _state.get("mcp_attach_attempts", 0):
            result["degraded"] = ["mcp-gateway-detached: running with built-in tools only"]

        # Is this device being kept online under the owner's account? `running`
        # says the loop exists; `online` says the platform accepted a recent beat.
        try:
            from adk import enrollment as _enrollment_mod
            result["node_heartbeat"] = _enrollment_mod.heartbeat_status()
        except Exception as exc:  # noqa: BLE001 -- /health must always answer
            result["node_heartbeat"] = {"running": False, "online": False,
                                        "last_error": str(exc)[:200]}

        # The memory plane, as bound: a crystal that is None, or bound with every
        # plane degraded, read identically to a working one from outside until this
        # key existed. `last_recall` is what the most recent turn was actually given.
        result["crystal"] = _crystal_health(a)
        # Durable turns: how many are open, what the last one came to, and what the
        # startup resume did with the turns a killed process left behind.
        try:
            from adk import turn_journal as _turn_journal
            result["turns"] = await asyncio.to_thread(_turn_journal.health, a)
            result["turns"]["startup_resume"] = _state.get("turn_resume")
        except Exception as exc:  # noqa: BLE001 -- /health must always answer
            result["turns"] = {"error": str(exc)[:200]}
        if a is not None:
            try:
                _tp = _turn_planes(a)
                result["turn_planes"] = {"license_tier": _tp["license_tier"],
                                         "auto_neurons": _tp["auto_neurons"]}
            except Exception as exc:  # noqa: BLE001 -- /health must always answer
                result["turn_planes"] = {"error": str(exc)[:200]}

        if is_fleet and _state["fleet"]:
            fleet = _state["fleet"]
            result["fleet"] = {
                "name": fleet.name,
                "agents": fleet.registry.agent_names,
                "orchestrator": fleet.orchestrator_name,
            }

        if getattr(app.state, "bot_runtime", None) is not None:
            _br = app.state.bot_runtime
            result["bot"] = {
                "id": _br.manifest.id,
                "name": _br.manifest.name,
                "style": _br.manifest.style,
                "backend": _br.manifest.backend,
                "model": _br.manifest.model,
            }

        return result

    # ─── Autonomous-X session seeding (loopback → no manual step) ───
    @app.post("/x-session/import")
    async def x_session_import(request: Request):
        """Seed the autonomous X poster's session from a browser that holds it.

        The Awconnect extension POSTs THIS browser's logged-in x.com cookies
        here. Loopback is already trusted by the auth middleware (no token), and
        the daemon runs as the owner — so we forward the cookies to the fleet's
        verify-and-store endpoint with the owner's own credentials. No download,
        no `adk x-session import`, no manual step. Cookies never leave the box.

        Never on an offline box: it forwards the account key and the x.com cookies to
        a PLAINTEXT loopback port that, on a machine without the fleet, nothing owns
        and any local user can bind.
        """
        if _local_auth.is_offline():
            return JSONResponse(status_code=503, content={
                "ok": False, "error": "x-session import is not available offline "
                                      "(AITHER_OFFLINE): it needs the fleet gateway"})
        import httpx
        body, err = await read_json_dict(request)
        if err is not None:
            return err
        cookies = body.get("cookies")
        if cookies is None:
            cookies = []
        if not isinstance(cookies, list):
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": "cookies must be a list"},
            )
        for c in cookies:
            if not isinstance(c, dict) or not isinstance(c.get("name"), str):
                return JSONResponse(
                    status_code=400,
                    content={
                        "ok": False,
                        "error": "each cookie must be an object with a string name",
                    },
                )
            for opt_key in ("domain", "value"):
                val = c.get(opt_key)
                if opt_key in c and val is not None and not isinstance(val, str):
                    return JSONResponse(
                        status_code=400,
                        content={"ok": False, "error": f"cookie {opt_key} must be a string"},
                    )
        names = {c["name"] for c in cookies}
        if "auth_token" not in names or "ct0" not in names:
            return JSONResponse(status_code=400, content={
                "ok": False, "error": "missing auth_token/ct0 — log into x.com in this browser first"})

        api_key = ""
        try:
            from adk.cli import load_saved_config
            api_key = load_saved_config().get("api_key", "") or ""
        except Exception:
            try:
                import json as _json
                with open(os.path.expanduser("~/.aither/config.json"), encoding="utf-8") as fh:
                    api_key = (_json.load(fh) or {}).get("api_key", "") or ""
            except Exception:
                api_key = ""

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {"storage_state": {"cookies": cookies, "origins": []}}
        # Genesis LB (plain HTTP) first, then the worker (TLS); the route lives on
        # both. A 404 means that host doesn't serve it — fall through, don't report.
        # The old bases are dead: :8001 was the retired nginx LB (2026-08-13)
        # and :8159 the worker, which has no host port. The awnode gateway is
        # the mcp gateway (:8182, the app that bakes mcp_gateway.py, host-reachable
        # with the loopback-trusted daemon client; route added 2026-08-26).
        # Plain HTTP by design: the quadlet serves 8182 http-only (TLS at the
        # tunnel edge) — its own unit comment says internal callers must use http.
        bases = [("http://127.0.0.1:8182", False)]
        last = None
        # The client is created PER BASE with that base's verify flag: the
        # loopback base (https://127.0.0.1:8182) cannot match the gateway
        # cert's SAN (aitheros-mcpgateway), so CA-verification would fail on
        # the hostname even though the cert is trusted. The daemon is
        # loopback-trusted by design (see the module docstring), so verify is
        # off for the loopback hop only.
        for base, verify in bases:
            try:
                async with httpx.AsyncClient(timeout=120.0, verify=ssl_context(verify)) as client:
                    r = await client.post(
                        f"{base}/social/x/import-session",
                        headers=headers, json=payload)
                if r.status_code == 404:
                    last = (404, (r.text or "")[:200])
                    continue
                data = r.json()
                return JSONResponse(status_code=(200 if data.get("ok") else 502), content=data)
            except Exception as e:  # noqa: BLE001 — try the next base
                last = (0, str(e)[:200])
        return JSONResponse(status_code=502, content={
            "ok": False, "error": f"no fleet endpoint reachable: {last}"})

    # ─── Onboarding status endpoints (Awconnect extension) ───

    # ── Browser handoff: let aitherium.com sign in as the user on THIS box ──
    #
    # The page that detected this daemon (Living OS, under the visitor's
    # local-node opt-in) may ask WHO is signed in here and, on a click, for a
    # one-time ticket it can redeem for a browser session. The daemon's own
    # bearer never leaves this process: Identity `/auth/handoff/mint` is called
    # from here, and only the 60-second ticket goes back to the page.
    #
    # Three gates, each independent of the CORS middleware above:
    #   * TCP peer must be loopback. A header cannot forge a source address.
    #   * Origin must be a first-party surface: the apex, or exactly one label
    #     under it (idp., a tenant subdomain, the hosted sign-in page a tenant app lands
    #     on). The Origin is returned and becomes the ticket's AUDIENCE: the
    #     ticket Identity mints is stamped with it and redeems for that origin
    #     only, so a tenant page cannot obtain a ticket for the apex and a
    #     stranger's site cannot obtain one at all.
    #   * AITHER_BROWSER_HANDOFF=0 turns the whole surface off (404).
    # Note the auth middleware already lets loopback-without-forwarding-headers
    # through, which is exactly what a browser fetch to 127.0.0.1 is.
    _handoff_origins = frozenset({
        "https://aitherium.com",
        "https://www.aitherium.com",
        "https://www.openaw.org",
        "https://openaw.org",
        "https://aionyn.com",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    })
    _handoff_origin_rule = re.compile(r"^https://[a-z0-9][a-z0-9-]*\.aitherium\.com$")
    _handoff_loopback = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})

    def _handoff_mode() -> str:
        raw = os.getenv("AITHER_BROWSER_HANDOFF", "1").strip().lower()
        if raw in {"0", "false", "no", "off"}:
            return "off"
        if raw in {"extension", "ext", "extension-only"}:
            return "extension"
        return "on"

    def _valid_handoff_target_origin(origin: str) -> bool:
        return bool(origin and (origin in _handoff_origins or _handoff_origin_rule.match(origin)))

    def _handoff_mint_guard(
        request: Request, always: bool = True, *, allow_empty_origin: bool = False
    ) -> str:
        """The handoff guard PLUS the owner's local credential.

        These routes spend the signed-in account (a browser ticket, a mesh key). An
        Origin header proves nothing -- any non-browser process sets whatever it
        likes -- and a loopback peer is any local process of any user. So the caller
        must also present ~/.aither/daemon-token: only the owner's own software can.

        ``always=False`` (the browser ticket): ONLINE, with AITHER_LOCAL_AUTH not
        `required`, the token is not demanded -- the hosted "sign in with this device"
        flow (Veil local-identity-handoff.ts, awkit auth/local-device.tsx) runs in a
        browser that cannot read the file, and keeps the previous gate: loopback peer,
        allowlisted first-party Origin (the ticket's audience) and the CSRF middleware.
        Offline, or in required mode, the token is demanded like everywhere else --
        except from a PAIRED extension (adk.extension_pair): the owner already
        approved THAT browser, and its ticket is stamped with its own extension
        audience, which Identity only redeems for that extension.
        """
        audience = _handoff_guard(request, allow_empty_origin=allow_empty_origin)
        if getattr(request.state, "extension_paired", False):
            return audience
        if not always and not _local_auth_required and not _local_auth.is_offline():
            return audience
        if not _local_token_ok(request):
            raise HTTPException(
                status_code=401,
                detail="the owner's local credential is required "
                       "(X-Aither-Local-Token from ~/.aither/daemon-token)")
        return audience

    def _handoff_guard(request: Request, *, allow_empty_origin: bool = False) -> str:
        """Refuse anything but a loopback peer on a first-party origin; return the origin."""
        mode = _handoff_mode()
        if mode == "off":
            raise HTTPException(status_code=404, detail="browser handoff disabled on this node")
        peer = getattr(getattr(request, "client", None), "host", None)
        if peer not in _handoff_loopback:
            raise HTTPException(status_code=403, detail="identity handoff is loopback-only")
        local_tok = _local_token_ok(request)
        paired_ext = bool(getattr(request.state, "extension_paired", False))
        if mode == "extension" and not paired_ext and not local_tok:
            raise HTTPException(
                status_code=403,
                detail="browser handoff is restricted to paired extensions on this node",
            )
        origin = request.headers.get("origin", "")
        if not origin:
            if allow_empty_origin and (local_tok or paired_ext):
                return ""
            raise HTTPException(status_code=403, detail="origin not allowed for identity handoff")
        if origin not in _handoff_origins and not _handoff_origin_rule.match(origin) \
                and origin not in _trusted_extension_origins():
            raise HTTPException(status_code=403, detail="origin not allowed for identity handoff")
        return origin

    def _handoff_profile() -> dict[str, Any] | None:
        """The active ~/.aither/auth.json profile, or None if absent/expired."""
        try:
            from adk.auth import AuthStore, resolve_credentials
            store = AuthStore()
            prof = store.get_active_profile()
            if not prof or not prof.get("access_token"):
                return None
            try:
                if resolve_credentials(store=store).is_expired:
                    return None
            except (TypeError, ValueError) as exc:
                # A naive/odd timestamp is not "signed out"; Identity is the
                # authority on expiry and will refuse the mint if it is stale.
                logger.debug("handoff profile expiry unparseable, deferring to Identity: %s", exc)
            return prof
        except Exception as exc:  # noqa: BLE001 — a broken auth.json is "not signed in"
            logger.debug("handoff profile unreadable: %s", exc)
            return None

    def _handoff_identity_base(prof: dict[str, Any]) -> str:
        return identity_base_for_profile(prof)

    def _handoff_local_only(prof: dict[str, Any]) -> bool:
        """True when the active profile is the offline root login, not an Identity account.

        The local sentinel (endpoint/token_type "local", the ``root`` user every fresh
        install starts with) holds no token Identity will honour, so it can never mint
        a handoff ticket. Reporting it as signed in made aitherium.com offer
        "Continue as root", a button that could only fail. A profile with neither an
        absolute Identity endpoint nor an email is treated the same way.
        """
        if prof.get("token_type") == "local" or (prof.get("endpoint") or "") == "local":
            return True
        endpoint = (prof.get("endpoint") or "").strip()
        has_base = endpoint.startswith("http://") or endpoint.startswith("https://")
        email = ((prof.get("user") or {}).get("email") or "").strip()
        return not has_base and not email

    _local_only_hint = "run `adk login` to link this device to your Aitherium account"

    def _whoami_guard(request: Request) -> None:
        """The handoff guard, plus the Awconnect extension the installer allowed.

        Only this read-only route (it returns a NAME, never a credential) accepts
        an extension origin; ticket minting stays first-party only. The extension
        id must be on the allowlist (adk.extension_id), so no other installed
        extension can read who is signed in. A PAIRED extension (adk.extension_pair)
        is the owner's own software answering its own gate: it is admitted with no
        Origin at all, the shape a Chrome extension's GET arrives in."""
        if _handoff_mode() == "off":
            raise HTTPException(status_code=404, detail="browser handoff disabled on this node")
        peer = getattr(getattr(request, "client", None), "host", None)
        if getattr(request.state, "extension_paired", False) or _local_token_ok(request):
            if peer not in _handoff_loopback:
                raise HTTPException(status_code=403, detail="identity handoff is loopback-only")
            return
        origin = request.headers.get("origin", "")
        if origin.startswith("chrome-extension://"):
            from adk.extension_id import allowed_extension_origins
            if origin in allowed_extension_origins():
                if peer not in _handoff_loopback:
                    raise HTTPException(status_code=403,
                                        detail="identity handoff is loopback-only")
                return
        _handoff_guard(request)

    @app.get("/identity/whoami")
    async def identity_whoami(request: Request):
        """Who is signed in on this device — a NAME, never a credential."""
        _whoami_guard(request)
        prof = _handoff_profile()
        if not prof:
            return {"logged_in": False, "handoff": True}
        if _handoff_local_only(prof):
            return {
                "logged_in": False, "handoff": False,
                "reason": "local-only", "hint": _local_only_hint,
            }
        user = prof.get("user") or {}
        return {
            "logged_in": True,
            "handoff": True,
            "username": user.get("username") or user.get("id") or "",
            "display_name": user.get("display_name") or user.get("username") or "",
            "tenant_slug": user.get("tenant_slug") or user.get("tenant_id") or "",
        }

    @app.post("/identity/handoff")
    async def identity_handoff(request: Request):
        """Mint a one-time browser ticket for the signed-in local user.

        Called from a click on the apex. The daemon's bearer stays here; the
        page gets a 60-second single-use ticket to redeem at Veil.
        """
        audience = _handoff_mint_guard(
            request,
            always=False,
            allow_empty_origin=(
                _local_token_ok(request) or bool(getattr(request.state, "extension_paired", False))
            ),
        )
        target_origin = ""
        raw_body = await request.body()
        if raw_body:
            try:
                parsed_body = json.loads(raw_body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise HTTPException(status_code=400, detail="invalid JSON body")
            if isinstance(parsed_body, dict) and parsed_body.get("target_origin"):
                target_origin = str(parsed_body["target_origin"]).strip()
        if target_origin:
            if not (getattr(request.state, "extension_paired", False) or _local_token_ok(request)):
                raise HTTPException(
                    status_code=403,
                    detail="target_origin requires a paired extension or local credential",
                )
            if not _valid_handoff_target_origin(target_origin):
                raise HTTPException(
                    status_code=403,
                    detail="target_origin not allowed for identity handoff",
                )
            audience = target_origin
        if not audience:
            raise HTTPException(status_code=403, detail="origin not allowed for identity handoff")
        prof = _handoff_profile()
        if not prof:
            raise HTTPException(
                status_code=401, detail="no signed-in identity on this device — run `adk login`",
            )
        if _handoff_local_only(prof):
            raise HTTPException(status_code=401, detail=f"local-only sign-in — {_local_only_hint}")
        base = _handoff_identity_base(prof)
        try:
            async with httpx.AsyncClient(verify=ssl_context(True), timeout=8.0) as client:
                resp = await client.post(
                    f"{base}/auth/handoff/mint",
                    json={"client": "adk-daemon", "audience": audience},
                    headers={"Authorization": f"Bearer {prof['access_token']}"},
                )
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=502, detail=f"identity unreachable: {exc.__class__.__name__}",
            )
        if resp.status_code == 401:
            raise HTTPException(
                status_code=401, detail="this device's sign-in has expired — run `adk login`",
            )
        if resp.status_code != 200:
            raise HTTPException(
                status_code=502, detail=f"identity refused handoff ({resp.status_code})",
            )
        data = resp.json() if resp.content else {}
        user = prof.get("user") or {}
        return {
            "ticket": data.get("ticket"),
            "expires_in": data.get("expires_in", 60),
            "audience": audience,
            "username": user.get("username") or user.get("id") or "",
            "display_name": user.get("display_name") or user.get("username") or "",
        }

    # ── VRoid Hub link: the loopback catcher for the registered redirect URI ──
    #
    # VRoid sends the browser back to http://127.0.0.1:47835/callback, the app's
    # one registered redirect. Persona asks for the catcher right before it opens
    # the authorize URL; the catcher bounces code+state to the Persona deep link
    # and Persona POSTs them to Genesis, which holds the PKCE verifier. Same guard
    # as the identity routes: loopback peer + first-party Origin + kill switch.
    # The daemon's bearer is not involved at all.
    @app.post("/avatars/vroid/catcher")
    async def vroid_catcher(request: Request):
        """Start the one-shot loopback listener for the VRoid Hub callback."""
        origin = _handoff_guard(request)
        from adk.vroid_callback import CatcherError, start_catcher
        try:
            return start_catcher(origin)
        except CatcherError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    # ── One-click mesh enrollment from the desktop ──────────────────────────
    #
    # "Create my own mesh and enroll it into AitherNet." Three things already
    # existed and never met: Identity issues a tenant-scoped headscale key to
    # any signed-in user (POST /v1/mesh-keys/issue — tenant derived
    # server-side, never caller-supplied), adk.mesh.join does the overlay join
    # + Conductor onboard, and enrollment.rich_enroll registers the node on the
    # identity spine. The only assembled chain was `adk join`, which was broken
    # at step 6 and needs a terminal anyway.
    #
    # Same guard as /identity/handoff: loopback peer + first-party Origin +
    # AITHER_BROWSER_HANDOFF kill switch. The user's OWN device-flow bearer is
    # the only credential — no admin role, no paid-tier gate, no root, no
    # AITHER_SELF_SERVICE flag, and the fleet internal secret is never touched.
    @app.post("/mesh/join")
    async def mesh_join_from_desktop(request: Request):
        """Join the signed-in user's mesh on AitherNet and register this node."""
        _handoff_mint_guard(request)
        prof = _handoff_profile()
        if not prof:
            raise HTTPException(
                status_code=401, detail="no signed-in identity on this device — run `adk login`",
            )
        token = prof["access_token"]
        idp = _handoff_identity_base(prof)
        # conductor.aitherium.com, NOT gateway.aitherium.com: gateway is genesis +
        # the MCP gateway and answers 404 for /v1/mesh/onboard (measured 2026-09-02).
        conductor_url = os.getenv("AITHER_CONDUCTOR_URL", "https://conductor.aitherium.com").rstrip("/")
        import platform as _platform
        relay = _state.get("relay")
        # A device that is already registered joins as the SAME node, so one
        # machine stays one entry under the account.
        node_id = (
            str(_stored_node_record().get("node_id") or "")
            or (relay.node_id if relay else "")
            or os.getenv("AITHER_NODE_NAME", "")
            or _platform.node()
        )
        steps: list[dict[str, Any]] = []
        harness_link: dict[str, Any] = {
            "held": False, "code": "not_registered", "detail": "", "harness_ready": False,
        }

        # 1. mesh key — Identity refuses (403) when the caller has no tenant.
        try:
            async with httpx.AsyncClient(verify=ssl_context(True), timeout=15.0) as client:
                r = await client.post(
                    f"{idp}/v1/mesh-keys/issue",
                    headers={"Authorization": f"Bearer {token}"},
                )
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=502, detail=f"identity unreachable: {exc.__class__.__name__}",
            )
        from adk import enrollment as _enrollment
        _refusal = _enrollment.classify_refusal(r.status_code, r.text)
        if _refusal:
            return _mesh_join_refusal("mesh_key", _refusal)
        if r.status_code == 403:
            raise HTTPException(
                status_code=403,
                detail="your account has no workspace yet — create or join one first",
            )
        if r.status_code == 401:
            raise HTTPException(
                status_code=401, detail="this device's sign-in has expired — run `adk login`",
            )
        if r.status_code != 200:
            raise HTTPException(
                status_code=502, detail=f"mesh key issuance failed ({r.status_code})",
            )
        mesh_key = (r.json() or {}).get("mesh_key", "")
        if not mesh_key:
            raise HTTPException(status_code=502, detail="identity returned no mesh key")
        steps.append({"step": "mesh_key", "ok": True})

        # 2. identity-spine registration FIRST: /v1/nodes/register hands back a
        #    tenant-scoped capability token (endpoint:mesh) — the ONLY bearer the
        #    conductor's /v1/mesh/onboard accepts from a node. Measured 2026-09-02:
        #    with the overlay step first, the conductor answered 401 every time.
        tenant_id = ""
        node_bearer = ""
        enroll: dict[str, Any] = {}
        try:
            # enable_heartbeat: the device is online from here on, whatever the
            # overlay step below does. The token is re-read every beat.
            enroll = await asyncio.wait_for(
                _enrollment.rich_enroll(
                    idp, token, node_id, enable_heartbeat=True,
                    token_provider=_active_access_token,
                ),
                timeout=60,
            )
            tenant_id = str(enroll.get("tenant_id") or "")
            node_bearer = str(enroll.get("bearer_token") or "")
            steps.append({
                "step": "identity_enroll", "ok": bool(enroll.get("enrolled")),
                "error": enroll.get("error", ""),
            })
        except (asyncio.TimeoutError, RuntimeError, OSError, httpx.HTTPError) as exc:
            steps.append({"step": "identity_enroll", "ok": False, "error": str(exc)[:200]})
        if not enroll.get("enrolled"):
            _refusal = _enrollment.classify_refusal(
                enroll.get("http_status"), enroll.get("body", ""),
            )
            if _refusal:
                return _mesh_join_refusal("identity_enroll", _refusal)
        else:
            # So the next daemon start resumes the heartbeat without a re-join.
            _remember_node_registration(node_id, idp, enroll)
            # Also what `adk rc` does: hold the link that makes this device's
            # sessions reachable from the account, with a scoped token.
            _reg = enroll.get("registration") or {}
            harness_link = await hold_node_harness_link(
                node_id, token, idp,
                inference_url=str(_reg.get("inference_url") or ""),
                node_class=resolve_stored(_reg.get("node_class"), _reg.get("node_class_source")),
                registered=True,
            )
            _update_node_record(harness_link=harness_link["held"])
            steps.append({
                "step": "harness_link", "ok": harness_link["held"],
                "code": harness_link["code"], "error": harness_link["detail"],
            })
            # The device is registered and beating: that is what "Register this
            # device" promises. Only the overlay needs the tailscale binary, so a
            # missing one skips the overlay alone — checked here, before the
            # conductor onboard, instead of failing after it as a generic
            # "mesh join failed".
            from adk import mesh as _mesh_pre
            if not _mesh_pre._tailscale():
                _overlay = {
                    "ok": False,
                    "code": "tailscale_missing",
                    "detail": "This device is registered. Tailscale is not installed, "
                              "so it has not joined the mesh network yet. Install "
                              "Tailscale, then register this device again.",
                    "install_url": "https://tailscale.com/download",
                }
                steps.append({
                    "step": "overlay_join", "ok": False, "code": _overlay["code"],
                    "error": "tailscale is not installed",
                })
                return {
                    "ok": True,
                    "registered": True,
                    "node_id": node_id,
                    "overlay_ip": "",
                    "transport": "",
                    "tenant_id": tenant_id,
                    "overlay": _overlay,
                    "harness_link": harness_link,
                    "steps": steps,
                }
        if not node_bearer:
            raise HTTPException(
                status_code=502,
                detail="identity enrollment returned no node capability token; "
                       "the conductor cannot admit this node without one",
            )

        # 3. overlay join (headscale/tailscale transport, key auto-applied) + Conductor
        #    onboard, authenticated with the node's own capability token.
        overlay_ip = ""
        transport = "headscale"
        try:
            from adk import mesh as _mesh
            mesh_result = await asyncio.wait_for(
                _mesh.join(
                    conductor_url, node_id, role="worker",
                    headscale=True, headscale_auth_key=mesh_key, psk=node_bearer,
                    tenant_id=tenant_id, wireguard_fallback=False,
                    node_class=resolve_stored((enroll.get("registration") or {}).get("node_class")),
                    # Explicit control-plane URL: the conductor's onboard response
                    # still advertises headscale.aitherium.com (its baked default),
                    # which is blocked by hostname on at least one ISP and answers
                    # plain HTTP on :443 at the edge — `tailscale up` sat in
                    # "not a TLS handshake" until its 30s timeout (2026-09-02).
                    headscale_url=os.getenv("AITHER_HEADSCALE_URL", "https://hs.aitherium.com"),
                ),
                timeout=150,
            )
            overlay_ip = str(mesh_result.get("overlay_ip") or mesh_result.get("aithernet_ip") or "")
            transport = str(mesh_result.get("transport") or transport)
            steps.append({"step": "overlay_join", "ok": True, "overlay_ip": overlay_ip})
            _update_node_record(overlay_ip=overlay_ip)
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="mesh join timed out (150s)")
        except (RuntimeError, OSError, ValueError, httpx.HTTPError) as exc:
            # Most common cause on a fresh desktop: no tailscale/wireguard binary.
            raise HTTPException(
                status_code=502,
                detail=f"mesh join failed: {str(exc)[:300]}",
            )

        return {
            "ok": True,
            "registered": True,
            "node_id": node_id,
            "overlay_ip": overlay_ip,
            "transport": transport,
            "tenant_id": tenant_id,
            "overlay": {"ok": True, "overlay_ip": overlay_ip},
            "harness_link": harness_link,
            "steps": steps,
        }

    @app.get("/mesh/overlay")
    async def mesh_overlay(request: Request):
        """Is this device on the mesh's tailnet right now — read from tailscale.

        Read-only and credential-free, same guard as ``/identity/whoami``: the
        Setup app shows "Join my mesh" with this state (joined / not joined /
        Tailscale missing) on a machine that is already set up.
        """
        _whoami_guard(request)
        from adk import mesh as _mesh
        st = await asyncio.to_thread(_mesh.overlay_status)
        rec = _stored_node_record()
        return {**st, "registered": bool(rec), "node_id": str(rec.get("node_id") or "")}

    def _lease_heartbeat(node_id: str) -> Optional[dict[str, Any]]:
        """The heartbeat as the device's lease holder reports it, or None."""
        try:
            from adk.device_identity import beat_is_for, leader_beat
            lb = leader_beat()
        except Exception:  # noqa: BLE001 -- no lease file is "nothing is beating"
            return None
        if not lb or not beat_is_for(lb, node_id):
            return None
        fresh = lb["ok_age"] is not None and lb["ok_age"] <= lb["interval"] * 3
        return {
            "running": True,
            "online": bool(fresh),
            "age_seconds": lb["ok_age"],
            "last_result": "ok" if fresh else ("unconfirmed" if lb["ok_age"] is None else "stale"),
            "held_by": lb["facet"],
        }

    @app.get("/stack/links")
    async def stack_links(request: Request):
        """Is each Aither program on this machine linked to the Aither ID and to the others.

        Names and counts only, never a credential; same guard as ``/identity/whoami``
        (adk/stack_links.py has the why). Measured off the event loop: it dials loopback
        services and may run ``awsettings``.
        """
        _whoami_guard(request)
        from adk import stack_links as _stack_links

        return await asyncio.to_thread(_stack_links.measure)

    @app.get("/node/status")
    async def node_status(request: Request):
        """What this device is registered as — for the page that registered it.

        Read-only and credential-free: the node id, when it was registered, its
        tenant, how fresh the heartbeat is, the overlay address and whether the
        session link is held. Same guard as ``/identity/whoami``.
        """
        _whoami_guard(request)
        rec = _stored_node_record()
        if not rec:
            return {"registered": False}
        from adk import enrollment as _enrollment
        from adk import rc as _rc

        hb = _enrollment.heartbeat_status()
        # The beat this process runs must be THIS node's to count.
        mine = hb.get("node_id") == rec["node_id"]
        heartbeat = {
            "running": bool(mine and hb.get("running")),
            "online": bool(mine and hb.get("online")),
            "age_seconds": hb.get("age_seconds") if mine else None,
            "last_result": str(hb.get("last_result") or "") if mine else "never",
        }
        if not heartbeat["running"]:
            # One heartbeat per device: when adk.node_beat / awnode / the desk holds the
            # device lease this process stands by, and its own loop is rightly idle. The
            # node IS beating; reporting "not reporting" made the page contradict the
            # device list on a machine that was online (measured 2026-11-16).
            heartbeat = _lease_heartbeat(str(rec["node_id"])) or heartbeat
        return {
            "registered": True,
            "node_id": str(rec["node_id"]),
            "enrolled_at": str(rec.get("enrolled_at") or ""),
            "tenant_id": str(rec.get("tenant_id") or ""),
            "node_class": str(rec.get("node_class") or ""),
            "overlay_ip": str(rec.get("overlay_ip") or ""),
            "heartbeat": heartbeat,
            "harness_link": _rc.harness_link_status(),
        }

    # ── Data contribution consent (adk.contribute) for the owner's settings page ──
    # Read, flip and preview only: nothing here uploads. Same guard as /node/status,
    # and under AITHER_LOCAL_AUTH=required a page needs a ``contribute``-scope token.
    @app.get("/local/contribute")
    async def contribute_status(request: Request):
        _whoami_guard(request)
        from adk import contribute as _ctb

        rec = _ctb.load_consent()
        return {"categories": rec["categories"], "updated_at": rec.get("updated_at"),
                "licences": rec["licences"], "licence_options": _ctb.LICENCE_SUMMARY,
                "credit_name": rec.get("credit_name") or "",
                "terms_version": _ctb.TERMS_VERSION,
                "uploads_open": _ctb.TERMS_VERSION is not None}

    @app.post("/local/contribute")
    async def contribute_set(request: Request):
        _whoami_guard(request)
        from adk import contribute as _ctb

        body, err = await read_json_dict(request)
        if err is not None:
            return err
        if not isinstance(body.get("on"), bool):
            raise HTTPException(status_code=400, detail='body must be {"on": true|false, '
                                                        '"categories": [...]}')
        cats = body.get("categories") or []
        if not isinstance(cats, list) or not all(isinstance(c, str) for c in cats):
            raise HTTPException(status_code=400, detail="categories must be a list of names")
        licence = body.get("licence")
        credit = body.get("credit_name")
        if licence is not None and not isinstance(licence, str):
            raise HTTPException(status_code=400, detail="licence must be a string")
        if credit is not None and not isinstance(credit, str):
            raise HTTPException(status_code=400, detail="credit_name must be a string")
        try:
            rec = _ctb.set_consent(cats, body["on"], licence, credit)
        except _ctb.ContributeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"categories": rec["categories"], "licences": rec["licences"],
                "credit_name": rec.get("credit_name") or "", "updated_at": rec["updated_at"]}

    @app.get("/local/contribute/preview")
    async def contribute_preview(request: Request, category: str = "", limit: int = 20):
        _whoami_guard(request)
        from adk import contribute as _ctb

        cats = [category] if category else None
        try:
            batch = await asyncio.to_thread(
                _ctb.build_batch, cats, limit=max(1, min(limit, 50)),
                respect_consent=not cats)
        except _ctb.ContributeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return batch

    @app.post("/local/contribute/delete")
    async def contribute_delete(request: Request):
        _whoami_guard(request)
        from adk import contribute as _ctb

        return _ctb.delete_all()

    # ── Browser pairing: the signed-in owner's page earns a scoped token ────────
    # adk/browser_grant.py has the why. Both routes open with _handoff_guard
    # (loopback peer + first-party Origin + the AITHER_BROWSER_HANDOFF switch).
    @app.get("/local/browser-pair/challenge")
    async def browser_pair_challenge(request: Request):
        _handoff_guard(request)
        from adk.fleet_enroll import _load_node_auth

        node_id = str((_load_node_auth() or {}).get("node_id") or "")
        if not node_id:
            raise HTTPException(status_code=409, detail="this machine is not enrolled")
        return {"nonce": _browser_grant.new_nonce(), "node_id": node_id,
                "local_auth": "required" if _local_auth_required else "off"}

    @app.post("/local/browser-pair")
    async def browser_pair(request: Request):
        origin = _handoff_guard(request)
        from adk.fleet_enroll import _load_node_auth

        node_id = str((_load_node_auth() or {}).get("node_id") or "")
        body, err = await read_json_dict(request)
        if err is not None:
            return err
        grant = body.get("grant")
        key = node_commands.load_key(node_id) if node_id else ""
        if node_id and not key:
            key = await asyncio.to_thread(_browser_grant_fetch_key, node_id)
        why = _browser_grant.verify_grant(grant, origin=origin, node_id=node_id, key_hex=key)
        if why:
            logger.warning("browser pair refused for %s: %s", origin, why)
            raise HTTPException(status_code=401, detail=f"browser pairing refused: {why}")
        token, ttl = _browser_grant.issue_token(origin, str(grant["scope"]))
        logger.info("browser pair: %s granted scope %s for %ds", origin, grant["scope"], ttl)
        return {"token": token, "expires_in": ttl, "scope": grant["scope"]}

    def _browser_grant_fetch_key(node_id: str) -> str:
        """A device enrolled before the command channel has no key: re-register once
        under the signed-in profile (the answer carries it). '' when that is not
        possible -- the grant is then refused, never waved through."""
        try:
            import httpx

            from adk.enrollment import build_registration
            from adk.fleet_enroll import _load_node_auth

            rec = _load_node_auth() or {}
            token = _active_access_token()
            if not token or rec.get("mode") != "rich":
                return ""
            base = str(rec.get("enroll_base") or "https://idp.aitherium.com").rstrip("/")
            reg = build_registration(node_id, inference_url=rec.get("inference_url") or None,
                                     node_class=resolve_stored(rec.get("node_class"), rec.get("node_class_source")))
            r = httpx.post(f"{base}/v1/nodes/register", json=reg, timeout=30.0,
                           headers={"Authorization": f"Bearer {token}"})
            key = str(r.json().get("command_key") or "") if r.status_code == 200 else ""
            if key:
                node_commands.save_key(node_id, key)
            return key
        except Exception as exc:  # noqa: BLE001 -- no key means no grant
            logger.warning("command key fetch failed: %s", exc)
            return ""

    # ── Extension pairing: the owner approves, the extension earns a scoped token ──
    # adk/extension_pair.py holds the why and the threat model. start/poll answer
    # ONLY an allowlisted chrome-extension:// Origin on a loopback Host and grant
    # nothing until the OWNER approves the 6-digit code with
    # `adk awconnect pair approve <code>` -- a call that must present the local
    # daemon-token, i.e. the owner's own user. approve/pending/revoke require that
    # token at the ROUTE, in every mode, like /mesh/join.
    _extension_pair_book = _extension_pair.PairingBook()

    def _extension_pair_gate(request: Request) -> str:
        """Refuse anything but an allowlisted extension Origin on a loopback Host;
        return the origin. Chrome sets the Origin itself for an extension's fetch,
        so a web page cannot present one; a non-browser process CAN, which is why
        this gate only starts a pairing -- the approval is the credential."""
        from adk.extension_id import allowed_extension_origins

        origin = request.headers.get("origin", "")
        if origin not in allowed_extension_origins():
            raise HTTPException(status_code=403, detail="origin not allowed to pair")
        if not _extension_pair.is_loopback_host(request.headers.get("host", "")):
            raise HTTPException(status_code=403, detail="pairing is loopback-only")
        return origin

    def _extension_pair_owner_guard(request: Request) -> None:
        if not _local_token_ok(request):
            raise HTTPException(
                status_code=401,
                detail="the owner's local credential is required "
                       "(X-Aither-Local-Token from ~/.aither/daemon-token)")

    @app.post("/local/extension-pair/start")
    async def extension_pair_start(request: Request):
        """Open a pairing request; nothing is granted until the owner approves."""
        origin = _extension_pair_gate(request)
        try:
            started = _extension_pair_book.start(origin)
        except OverflowError:
            raise HTTPException(
                status_code=429, detail="too many pending pairings; approve or wait")
        logger.info("extension pair: request from %s", origin)
        _raise_extension_pair_card(started)
        return {**started, "command": f"adk awconnect pair approve {started['code']}"}

    def _raise_extension_pair_card(started: dict) -> None:
        """Tell the owner on every surface that shows cards (desk, phone, watch).

        Without it, approving meant typing ``adk awconnect pair approve <code>`` in a
        terminal. The card carries the same ``awconnect-pair:`` dedupe prefix the
        harness pairing uses, so the harness answer route lets ONLY the owner answer
        it -- a paired extension can never approve another (or itself). Failing to
        raise a card never fails the pairing: the CLI still approves by code.
        """
        try:
            from adk.decisions.store import (
                DecisionCard,
                DecisionOption,
                DecisionSource,
                get_store,
            )

            card = get_store().create(DecisionCard(
                id="",
                title="Allow awconnect to use awdk?",
                summary=(f"The awconnect browser extension asks to use the awdk daemon "
                         f"on this computer (Local mode chat and tools). Code "
                         f"{started['code']}. Allow only if the extension shows the "
                         f"same code."),
                kind="decision",
                urgency="high",
                options=[DecisionOption(key="allow", label=f"Allow ({started['code']})"),
                         DecisionOption(key="deny", label="Deny")],
                default_key="deny",
                facts=[f"code: {started['code']}",
                       f"scope: {', '.join(sorted(_extension_pair.SCOPE))}"],
                source=DecisionSource(agent="awconnect-pairing"),
                dedupe_key=f"awconnect-pair:local:{started['pair_id']}",
            ))
            _extension_pair_book.attach_card(started["pair_id"], str(card.id or ""))
            try:
                from adk.decisions.notify import notify

                notify(card)
            except Exception as exc:  # noqa: BLE001 - the card is stored; the inbox shows it
                logger.info("extension pair: card stored, notify failed (%s)",
                            type(exc).__name__)
        except Exception as exc:  # noqa: BLE001 - never fail the pairing on a card
            logger.info("extension pair: card not raised (%s)", type(exc).__name__)

    def _apply_extension_pair_card(entry: dict, pair_id: str) -> dict:
        """Fold the owner's answer on the pairing card into the pairing book."""
        if entry.get("status") != "pending" or not entry.get("card_id"):
            return entry
        try:
            from adk.decisions.store import get_store

            card = get_store().get(entry["card_id"])
        except Exception:  # noqa: BLE001 - an unreadable card is "not answered yet"
            return entry
        answer = getattr(card, "answer", None) if card is not None else None
        if answer == "allow":
            _extension_pair_book.approve(entry["code"])
        elif answer:
            _extension_pair_book.deny(pair_id)
        return _extension_pair_book.peek(pair_id) or entry

    @app.post("/local/extension-pair/poll")
    async def extension_pair_poll(request: Request):
        """The token, ONCE, and only after the owner approved this pair_id."""
        _extension_pair_gate(request)
        body, err = await read_json_dict(request)
        if err is not None:
            return err
        raw_pair_id = body.get("pair_id")
        if raw_pair_id is not None and not isinstance(raw_pair_id, str):
            raise HTTPException(status_code=400, detail="pair_id must be a string")
        pair_id = raw_pair_id or ""
        entry = _extension_pair_book.peek(pair_id)
        if not entry:
            raise HTTPException(status_code=410, detail="pairing expired or unknown")
        entry = _apply_extension_pair_card(entry, pair_id)
        if entry["status"] == "denied":
            raise HTTPException(status_code=403, detail="pairing was denied")
        if entry["status"] != "approved":
            return {"status": "pending"}
        taken = _extension_pair_book.take(pair_id)
        if taken is None:
            raise HTTPException(status_code=410, detail="pairing expired or unknown")
        token, ttl = _extension_pair.issue(origin=str(taken["origin"]))
        logger.info("extension pair: %s paired for %ds", taken["origin"], ttl)
        return {"status": "approved", "token": token, "expires_in": ttl,
                "scope": _extension_pair.SCOPE}

    @app.get("/local/extension-pair/challenge")
    async def extension_pair_challenge(request: Request):
        """A one-time nonce for the signed-in extension to take to Identity."""
        _extension_pair_gate(request)
        from adk.fleet_enroll import _load_node_auth

        node_id = str((_load_node_auth() or {}).get("node_id") or "")
        if not node_id:
            raise HTTPException(status_code=409, detail="this machine is not enrolled")
        return {"nonce": _browser_grant.new_nonce(), "node_id": node_id}

    @app.post("/local/extension-pair/grant")
    async def extension_pair_grant(request: Request):
        """Pair in the same step as sign-in: an Identity-signed ``extension`` grant for
        THIS device, THIS extension origin and a nonce this daemon issued earns the same
        narrow token an owner's approval does. Anything else is 401, never a token."""
        origin = _extension_pair_gate(request)
        from adk.fleet_enroll import _load_node_auth

        node_id = str((_load_node_auth() or {}).get("node_id") or "")
        body, err = await read_json_dict(request)
        if err is not None:
            return err
        grant = body.get("grant")
        key = node_commands.load_key(node_id) if node_id else ""
        if node_id and not key:
            key = await asyncio.to_thread(_browser_grant_fetch_key, node_id)
        why = _browser_grant.verify_extension_grant(
            grant, origin=origin, node_id=node_id, key_hex=key)
        if why:
            logger.warning("extension grant refused for %s: %s", origin, why)
            raise HTTPException(status_code=401, detail=f"extension pairing refused: {why}")
        token, ttl = _extension_pair.issue(origin=origin)
        logger.info("extension pair: %s paired by sign-in for %ds", origin, ttl)
        return {"status": "approved", "token": token, "expires_in": ttl,
                "scope": _extension_pair.SCOPE}

    @app.post("/local/extension-pair/approve")
    async def extension_pair_approve(request: Request):
        """The owner's approval, by code. Demands the local token in EVERY mode."""
        _extension_pair_owner_guard(request)
        body, err = await read_json_dict(request)
        if err is not None:
            return err
        raw_code = body.get("code")
        if raw_code is not None and not isinstance(raw_code, str):
            raise HTTPException(status_code=400, detail="code must be a string")
        code = (raw_code or "").strip()
        origin = _extension_pair_book.approve(code) if code else None
        if origin is None:
            raise HTTPException(status_code=404, detail="no pending pairing with that code")
        logger.info("extension pair: approved for %s", origin)
        return {"approved": True, "origin": origin}

    @app.get("/local/extension-pair/pending")
    async def extension_pair_pending(request: Request):
        """Pending requests, for the owner. Codes included: this route is the
        owner's own view (local token), never a browser's."""
        _extension_pair_owner_guard(request)
        return {"pending": _extension_pair_book.pending()}

    @app.post("/local/extension-pair/revoke")
    async def extension_pair_revoke(request: Request):
        """Drop every paired extension token."""
        _extension_pair_owner_guard(request)
        count = _extension_pair.revoke_all()
        logger.info("extension pair: revoked %d token(s)", count)
        return {"revoked": count}

    # ── Lend context: the local KV-holder relay, driven from a first-party page ──
    # Same _handoff_guard as the identity, mesh and Space routes. The relay's master
    # token stays in this process; the page only ever receives one-time join tokens.
    try:
        from adk.lend_routes import create_lend_router

        app.include_router(create_lend_router(_handoff_guard))
    except ImportError as _lend_exc:
        logger.warning("kvholder lend routes NOT mounted: %s", _lend_exc)

    # ── Signed Spaces: this device as the Space's origin of record ──────────
    #
    # Two routes, both opening with the SAME `_handoff_guard` the identity and
    # mesh routes use: loopback peer + first-party Origin + the
    # AITHER_BROWSER_HANDOFF kill switch. Neither half is decoration.
    #
    #   * The peer check cannot be forged by a header. `request.client.host` is
    #     the socket's own source address, so a page on some other machine
    #     cannot reach this at all.
    #   * The Origin check is the one that stops a STRANGER'S SITE writing here.
    #     A loopback peer is not scarce -- every page the user opens runs on
    #     this machine -- so without it any tab on the internet could POST a
    #     document to the node and repoint what this device claims to serve.
    #
    # They live on the daemon rather than the standalone launcher for cause:
    # the daemon is the only local process that has already solved BOTH browser
    # gates (the CORS allowlist above, and `allow_private_network=True` for the
    # https-page-to-loopback preflight). The launcher has no CORS handling of
    # any kind, and its `/api` default is a logged 501 behind a fixed prefix
    # allowlist -- adding a rival CORS + private-network lane there would be new
    # unmeasured browser surface for no extra capability.
    #
    # NO NEW REQUEST HEADER is introduced. `allow_headers` above is explicit
    # with no wildcard, and a header missing from it fails the PREFLIGHT --
    # which is not an HTTP error and logs nothing on either side, so the symptom
    # would be a route that simply never gets called. `Content-Type:
    # application/json` is already allowed, and that is all these routes need.
    _space_sign_prefix = b"aitherspace.v1."
    _space_max_body_bytes = 256 * 1024
    _space_raw_sig_bytes = 64
    _space_handle_re = re.compile(r"^s-[0-9a-f]{16}$")
    # The challenge is OPAQUE to this node: it is minted elsewhere, echoed back
    # here, and judged elsewhere. It is bounded and character-checked only so an
    # unbounded blob cannot be parked in the file under the name of a nonce.
    _space_challenge_re = re.compile(r"^[A-Za-z0-9._~+/=-]{8,512}$")

    def _space_path():
        """Where this device's Space document lives (``~/.aither/space.json``).

        The env override exists so the guard and cap arms can be exercised
        without writing to a real home directory. The DEFAULT is absolute --
        a relative default resolves against whatever the process's working
        directory happened to be, which is how state gets written somewhere
        nothing ever reads it back from.
        """
        from pathlib import Path
        override = os.getenv("AITHER_SPACE_FILE", "").strip()
        if override:
            return Path(override)
        return Path.home() / ".aither" / "space.json"

    def _space_b64d(value: Any) -> bytes:
        """STANDARD padded base64 only.

        ``validate=True`` is load-bearing and not a style choice: it REJECTS the
        base64url alphabet, which is the encoding the rest of this contract
        refuses on the platform side too. Accepting it here would let a document
        be written that no verifier downstream can read, and the rejection there
        is indistinguishable from a wrong key.
        """
        import base64
        if not isinstance(value, str) or not value:
            raise ValueError("not a base64 string")
        return base64.b64decode(value, validate=True)

    def _space_verify_signature(pubkey_b64: str, message: bytes, sig_b64: str) -> bool:
        """ECDSA P-256 over ``message``, by the key ``pubkey_b64`` names.

        The browser's ``exportKey('raw', ...)`` is the 65-byte uncompressed
        point, and WebCrypto emits a raw ``r||s`` signature, never DER -- so the
        signature is re-encoded before verification and anything that is not
        exactly 64 bytes is refused before any crypto runs.

        Returns False on ANY exception, the library being absent included. A
        verifier that fails open is not a verifier, and this one is the only
        thing standing between a page that passed CORS and the file this device
        serves from.
        """
        try:
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives.asymmetric import utils as asym_utils

            pubkey_bytes = _space_b64d(pubkey_b64)
            sig_bytes = _space_b64d(sig_b64)
            if len(sig_bytes) != _space_raw_sig_bytes:
                return False
            r = int.from_bytes(sig_bytes[:32], "big")
            s = int.from_bytes(sig_bytes[32:], "big")
            der_sig = asym_utils.encode_dss_signature(r, s)
            public_key = ec.EllipticCurvePublicKey.from_encoded_point(
                ec.SECP256R1(), pubkey_bytes
            )
            public_key.verify(der_sig, message, ec.ECDSA(hashes.SHA256()))
            return True
        except Exception:  # noqa: BLE001 -- every failure is "not verified"
            return False

    def _space_verify_envelope(envelope: Any):
        """Verify a Space envelope with NO directory row to compare against.

        Returns ``(ok, doc, status)``; ``doc`` is non-None only when ok.

        This node holds no directory, so it cannot ask "is this the key the
        platform expects for this handle". It asks the question it CAN answer,
        which turns out to be the same one: an anonymous Space handle is a
        FINGERPRINT of its signing key (``s-`` + the first 16 hex of
        sha256 over the raw public key), so recomputing the handle from the key
        in the document proves the document names the handle its own key owns.
        Whoever holds the key owns that handle; nobody else can produce a
        document that passes both that check and the signature.
        """
        import hashlib
        import json as _json

        if isinstance(envelope, (bytes, bytearray)):
            try:
                envelope = envelope.decode("utf-8")
            except Exception:
                return (False, None, "malformed")
        if isinstance(envelope, str):
            try:
                envelope = _json.loads(envelope)
            except Exception:
                return (False, None, "malformed")
        if not isinstance(envelope, dict) or envelope.get("v") != 1:
            return (False, None, "malformed")

        payload_b64 = envelope.get("payload")
        sig_b64 = envelope.get("sig")
        pubkey_b64 = envelope.get("pubkey")
        try:
            payload_bytes = _space_b64d(payload_b64)
            # Decoded for its SIDE EFFECT: the alphabet check. A base64url
            # signature must be refused here, in the same direction and for the
            # same reason the platform refuses it, rather than reaching the
            # verifier and coming back as an unexplainable wrong-key rejection.
            _space_b64d(sig_b64)
            pubkey_bytes = _space_b64d(pubkey_b64)
        except Exception:
            return (False, None, "malformed")

        # A WRONG-LENGTH SIGNATURE IS A BAD SIGNATURE, not a malformed envelope,
        # and the distinction is not pedantry: a DER-encoded signature is 70-72
        # bytes and is the shape a future signer gets wrong. The platform calls
        # it `bad_signature`; refusing it as `malformed` here would describe the
        # same defect with two different words on two sides of one wire. The
        # length check lives inside the verifier below, which returns False on
        # anything but raw r||s before any crypto runs.
        # THE SIGNATURE IS CHECKED BEFORE THE PAYLOAD IS PARSED, and the order is
        # the point rather than a preference. It matches the platform verifier
        # step for step, so both answer the SAME word for the same envelope: a
        # swapped payload under a good signature is `bad_signature` here too,
        # not `malformed`. Two verifiers that refuse for different stated reasons
        # send whoever reads the log looking for two different defects.
        message = _space_sign_prefix + str(payload_b64).encode("ascii")
        if not _space_verify_signature(pubkey_b64, message, sig_b64):
            return (False, None, "bad_signature")

        try:
            doc = _json.loads(payload_bytes.decode("utf-8"))
        except Exception:
            return (False, None, "malformed")
        if not isinstance(doc, dict) or doc.get("v") != 1:
            return (False, None, "malformed")

        # A document may NEVER nominate a key other than the one it is signed by.
        if doc.get("pubkey") != pubkey_b64:
            return (False, None, "pubkey_mismatch")

        handle = doc.get("handle")
        if not isinstance(handle, str) or not _space_handle_re.match(handle):
            return (False, None, "handle_mismatch")
        derived = "s-" + hashlib.sha256(pubkey_bytes).hexdigest()[:16]
        if derived != handle:
            return (False, None, "handle_pubkey_mismatch")

        issued_at = doc.get("issued_at")
        if isinstance(issued_at, bool) or not isinstance(issued_at, int):
            return (False, None, "malformed")
        if not isinstance(doc.get("config"), dict):
            return (False, None, "schema")

        return (True, doc, "ok")

    @app.get("/space")
    async def space_get(request: Request):
        """What this device is serving, if anything.

        ``{state: 'none'|'serving', doc?, handle?, updated_at?, challenge_echo?}``

        ``challenge_echo`` is the nonce the registering page handed this node on
        the way in, read straight back. That echo is the whole proof this route
        exists to produce, and it proves exactly one thing: a process on the
        registering browser's own loopback, reachable only behind the guard
        above, accepted that nonce. It says nothing about hardware, ownership
        or uptime, and the surface that shows it must not imply otherwise.
        """
        _handoff_guard(request)
        path = _space_path()
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return {"state": "none"}
        except OSError as exc:
            logger.debug("space record unreadable: %s", exc)
            return {"state": "none"}
        try:
            record = json.loads(raw.decode("utf-8"))
        except Exception:
            # A corrupt record is NOT "serving". Reporting it as such would put
            # a Space in the directory that this device cannot produce.
            logger.warning("space record at %s is unparseable", path)
            return {"state": "none"}
        if not isinstance(record, dict):
            return {"state": "none"}
        envelope = record.get("envelope")
        if not isinstance(envelope, dict):
            return {"state": "none"}
        return {
            "state": "serving",
            "doc": envelope,
            "handle": record.get("handle"),
            "updated_at": record.get("updated_at"),
            "challenge_echo": record.get("challenge"),
        }

    @app.post("/space")
    async def space_post(request: Request):
        """Accept a signed Space document from a first-party page on this box.

        Body: ``{"envelope": {...}, "challenge": "<opaque nonce>"}``.

        The signature is verified HERE, before anything is written. Passing CORS
        is not authorisation to overwrite what this device serves -- the guard
        proves the request came from a first-party page on this machine, and
        the signature proves the document came from the key that owns the
        handle. Both, or the file is untouched.
        """
        _handoff_guard(request)

        # Cap BEFORE reading where the client declares a size, and again after,
        # because Content-Length is caller-supplied and may be absent or lie.
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > _space_max_body_bytes:
            raise HTTPException(status_code=413, detail="space document too large")
        raw = await request.body()
        if len(raw) > _space_max_body_bytes:
            raise HTTPException(status_code=413, detail="space document too large")

        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            raise HTTPException(status_code=400, detail="body must be JSON")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="body must be a JSON object")

        challenge = body.get("challenge")
        if not isinstance(challenge, str) or not _space_challenge_re.match(challenge):
            raise HTTPException(status_code=400, detail="a challenge is required")

        ok, doc, status = _space_verify_envelope(body.get("envelope"))
        if not ok:
            # The file is NOT touched on this path, and that is asserted rather
            # than assumed: an unverified document must not be able to change
            # what this device serves, not even by truncating the old one.
            raise HTTPException(status_code=400, detail=f"envelope refused: {status}")

        path = _space_path()
        record = {
            "v": 1,
            "envelope": body.get("envelope"),
            "handle": doc.get("handle"),
            "issued_at": doc.get("issued_at"),
            "challenge": challenge,
            "updated_at": int(time.time()),
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(json.dumps(record, indent=2).encode("utf-8"))
            # Atomic: a reader sees the old record or the new one, never a
            # half-written one. A plain truncate-then-write loses the Space on
            # any crash between the two.
            os.replace(tmp, path)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"could not write space record: {exc}")

        return {
            "ok": True,
            "state": "serving",
            "handle": doc.get("handle"),
            "updated_at": record["updated_at"],
            "challenge_echo": challenge,
        }

    @app.get("/onboard/status")
    async def onboard_status():
        """Report onboarding status for the Awconnect extension.

        Returns: {logged_in, username, tenant, vault_secrets, enrolled, node_id, agents, hub_url}
        Never errors (treats missing files as logged_out/not_enrolled/0-secrets).
        """
        import json as _json

        # Resolve auth via the CANONICAL loader (merges config.json + auth.json +
        # env), so 'logged_in' matches what the rest of adk sees — a raw config.json
        # read reported logged_out on a machine that was actually signed in.
        logged_in = False
        username = None
        tenant = None
        api_key = ""
        try:
            from adk.cli import load_saved_config
            cfg = load_saved_config() or {}
            api_key = cfg.get("api_key", "") or ""
            username = cfg.get("username")
            tenant = cfg.get("tenant_id")
            logged_in = bool(api_key)
        except Exception:  # noqa: BLE001 — fall back to a direct read
            try:
                with open(os.path.expanduser("~/.aither/config.json"), encoding="utf-8") as fh:
                    cfg = _json.load(fh) or {}
                    api_key = cfg.get("api_key", "") or ""
                    username = cfg.get("username")
                    tenant = cfg.get("tenant_id")
                    logged_in = bool(api_key)
            except (OSError, ValueError):
                pass

        # Read auth.json for tenant_slug if not in config
        if not tenant:
            try:
                auth_path = os.path.expanduser("~/.aither/auth.json")
                with open(auth_path, encoding="utf-8") as fh:
                    auth = _json.load(fh) or {}
                    tenant = auth.get("tenant_slug")
            except (OSError, ValueError):
                pass

        # Count vault secrets (secrets.enc file)
        vault_secrets = 0
        try:
            secrets_path = os.path.expanduser("~/.aither/secrets.enc")
            if os.path.isfile(secrets_path):
                # Estimate: encrypted secrets file size / avg secret size (~256 bytes per secret)
                size = os.path.getsize(secrets_path)
                vault_secrets = max(1, size // 256) if size > 0 else 0
        except (OSError, ValueError):
            pass

        # Check enrollment
        enrolled = False
        node_id = None
        hub_url = None
        try:
            node_auth_path = os.path.expanduser("~/.aither/node_auth.json")
            if os.path.isfile(node_auth_path):
                with open(node_auth_path, encoding="utf-8") as fh:
                    na = _json.load(fh) or {}
                    node_id = na.get("node_id")
                    hub_url = na.get("hub_url")
                    if node_id:
                        enrolled = True
        except (OSError, ValueError):
            pass

        # Load agents from agents.json
        agents = []
        try:
            agents_path = os.path.expanduser("~/.aither/agents.json")
            if os.path.isfile(agents_path):
                with open(agents_path, encoding="utf-8") as fh:
                    agents_data = _json.load(fh) or {}
                    agents_map = agents_data.get("agents", {})
                    for name, data in agents_map.items():
                        if isinstance(data, dict):
                            agents.append({
                                "name": name,
                                "url": data.get("url", ""),
                                "status": data.get("status", "unknown"),
                            })
        except (OSError, ValueError):
            pass

        return JSONResponse({
            "logged_in": logged_in,
            "username": username,
            "tenant": tenant,
            "vault_secrets": vault_secrets,
            "enrolled": enrolled,
            "node_id": node_id,
            "agents": agents,
            "hub_url": hub_url,
        })

    @app.post("/onboard/sync")
    async def onboard_sync():
        """Run secrets sync in-process via SecretsSync.

        Returns: {ok:true, synced:number} or {ok:false, error}
        """
        import json as _json

        # Read api_key from config
        api_key = ""
        try:
            config_path = os.path.expanduser("~/.aither/config.json")
            with open(config_path, encoding="utf-8") as fh:
                cfg = _json.load(fh) or {}
                api_key = cfg.get("api_key", "") or ""
        except (OSError, ValueError):
            pass

        if not api_key:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": "not logged in (no api_key in config)"}
            )

        try:
            from adk.sync.secrets import SecretsSync
            syncer = SecretsSync(api_key=api_key)
            synced = await syncer.sync()
            return JSONResponse({"ok": True, "synced": synced or 0})
        except Exception as e:
            return JSONResponse(
                status_code=502,
                content={"ok": False, "error": str(e)[:200]}
            )

    @app.post("/onboard/enroll")
    async def onboard_enroll():
        """Run enrollment as a subprocess with ~120s timeout.

        Returns: {ok:true, node_id} or {ok:false, error:<stderr tail>}
        """
        import json as _json
        import subprocess
        import sys

        try:
            # Run enrollment subprocess
            result = subprocess.run(
                [sys.executable, '-m', 'adk', 'enroll', '--yes'],
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=120,
            )

            # Read node_id from node_auth.json after enroll
            node_id = None
            try:
                node_auth_path = os.path.expanduser("~/.aither/node_auth.json")
                if os.path.isfile(node_auth_path):
                    with open(node_auth_path, encoding="utf-8") as fh:
                        na = _json.load(fh) or {}
                        node_id = na.get("node_id")
            except (OSError, ValueError):
                pass

            if node_id:
                return JSONResponse({"ok": True, "node_id": node_id})

            # Enroll ran but didn't produce node_id
            stderr_tail = (result.stderr or "")[-200:]
            return JSONResponse(
                status_code=502,
                content={
                    "ok": False,
                    "error": f"enroll completed but no node_id: {stderr_tail}"
                }
            )
        except subprocess.TimeoutExpired:
            return JSONResponse(
                status_code=504,
                content={"ok": False, "error": "enrollment timed out (>120s)"}
            )
        except Exception as e:
            return JSONResponse(
                status_code=502,
                content={"ok": False, "error": str(e)[:200]}
            )

    # ─── Zero-Knowledge user backup (loopback → encryption local, ciphertext-only to GitHub) ───
    # The passphrase is NEVER persisted — it is required on every /backup/now|list|restore
    # call and lives only in the user's head. The GitHub token is stored ENCRYPTED with the
    # passphrase-derived key, so ~/.aither/backup_config.json holds nothing usable on its own
    # (repo name + salt + an encrypted token). Encryption happens on-daemon; GitHub receives
    # ONLY base64 Fernet ciphertext. Aitherium never sees plaintext or any key.
    # NOTE: the daemon is loopback-trusted (no bearer, like /onboard/* and /x-session/import);
    # a same-user local process could still overwrite the config, but cannot decrypt any
    # existing backup or read the stored token without the passphrase.

    def _backup_config_path() -> str:
        """Local config file path for backup settings."""
        home = os.path.expanduser("~")
        return os.path.join(home, ".aither", "backup_config.json")

    def _load_backup_config() -> dict:
        """Load backup config from ~/.aither/backup_config.json. Returns empty dict if unconfigured."""
        import json as _json
        config_path = _backup_config_path()
        if os.path.isfile(config_path):
            try:
                with open(config_path, encoding="utf-8") as fh:
                    return _json.load(fh) or {}
            except (OSError, ValueError):
                pass
        return {}

    def _save_backup_config(cfg: dict) -> None:
        """Save backup config to ~/.aither/backup_config.json with restrictive permissions."""
        import json as _json
        config_path = _backup_config_path()
        # Ensure dir exists
        os.makedirs(os.path.dirname(config_path), exist_ok=True, mode=0o700)
        # Write with restrictive perms (intent; actual depends on umask)
        with open(config_path, "w", encoding="utf-8") as fh:
            _json.dump(cfg, fh, indent=2)
        # Try to chmod 0600 on the file itself
        try:
            os.chmod(config_path, 0o600)
        except OSError:
            pass

    def _backup_derive_key(passphrase: str, salt_hex: str) -> bytes:
        """Derive a Fernet key locally (PBKDF2-HMAC-SHA256, 600k iters). The
        passphrase is never persisted; the key is re-derived per operation."""
        import base64 as _b64
        from cryptography.hazmat.primitives import hashes as _hashes
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC as _PBKDF2HMAC
        kdf = _PBKDF2HMAC(algorithm=_hashes.SHA256(), length=32,
                          salt=bytes.fromhex(salt_hex), iterations=600000)
        return _b64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8")))

    def _backup_unlock_token(cfg: dict, passphrase: str):
        """Return (github_token, error). The token is stored ENCRYPTED with the
        passphrase-derived key, so a wrong/absent passphrase yields no token and no
        on-disk secret is usable on its own. Doubles as passphrase validation."""
        from cryptography.fernet import Fernet as _Fernet, InvalidToken as _InvalidToken
        token_enc = cfg.get("token_enc", "")
        if not token_enc:
            return None, "backup config missing encrypted token — reconfigure"
        try:
            key = _backup_derive_key(passphrase, cfg.get("salt", ""))
            return _Fernet(key).decrypt(token_enc.encode("ascii")).decode("utf-8"), None
        except _InvalidToken:
            return None, "wrong passphrase"
        except Exception as _e:  # noqa: BLE001
            return None, f"token unlock failed: {str(_e)[:80]}"

    @app.post("/backup/config")
    async def backup_config_set(request: Request):
        """Configure backup target (GitHub). Stores token + repo + salt locally only."""
        import json as _json
        import secrets
        body, err = await read_json_dict(request)
        if err is not None:
            return err

        target, err = _opt_str(body, "target")
        if err is not None:
            return err
        github_repo, err = _opt_str(body, "github_repo")
        if err is not None:
            return err
        github_token, err = _opt_str(body, "github_token")
        if err is not None:
            return err
        passphrase, err = _opt_str(body, "passphrase")
        if err is not None:
            return err

        if not target or target != "github":
            return JSONResponse(status_code=400, content={
                "ok": False, "error": "target must be 'github'"})
        if not github_repo or "/" not in github_repo:
            return JSONResponse(status_code=400, content={
                "ok": False, "error": "github_repo must be 'owner/repo'"})
        if not github_token:
            return JSONResponse(status_code=400, content={
                "ok": False, "error": "github_token is required"})
        if not passphrase or len(passphrase) < 8:
            return JSONResponse(status_code=400, content={
                "ok": False, "error": "passphrase must be at least 8 characters"})

        # Encrypt the GitHub token with the passphrase-derived key and persist the
        # CIPHERTEXT only — never the passphrase, never the plaintext token.
        from cryptography.fernet import Fernet as _Fernet
        salt = secrets.token_hex(16)  # 32 hex chars = 16 bytes
        key = _backup_derive_key(passphrase, salt)
        token_enc = _Fernet(key).encrypt(github_token.encode("utf-8")).decode("ascii")

        cfg = {
            "target": "github",
            "github_repo": github_repo,
            "salt": salt,
            "token_enc": token_enc,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        _save_backup_config(cfg)
        return JSONResponse({"ok": True})

    # ── AitherGrid node status ───────────────────────────────────────────────
    # The CLI's `adk grid status` probe, as JSON. Same gate as every other data
    # route (the global middleware: loopback, or the server bearer). Probing is
    # blocking urllib with a 5 s timeout per hop, so it runs off the loop.

    @app.get("/grid/status")
    async def grid_status(host: Optional[str] = None):
        """Health of every configured grid node (or only ``?host=``)."""
        from adk.config import load_saved_config
        from adk.grid_status import collect_grid_status

        saved = load_saved_config() or {}
        grid_nodes = saved.get("grid_nodes", {}) or {}
        status = await asyncio.to_thread(
            collect_grid_status, saved, grid_nodes, host,
        )
        return JSONResponse(status)

    # ── Secrets vault ────────────────────────────────────────────────────────
    # Backed by adk.vault_lockbox (the local encrypted store at
    # ~/.aither/secrets.enc, or the platform vault in remote mode) so the bundled
    # console manages the SAME vault the CLI (`aither vault`) does. No second
    # store, no drift.
    #
    # SECRET BOUNDARY (the console's existing policy, upheld here): this NEVER
    # returns a stored value. Listing is names + metadata only. Writes flow
    # browser -> here -> vault. If you need a value, `aither vault get <name>`
    # prints it in your terminal, where it is your shell's scrollback rather
    # than a long-lived panel in a browser.
    #
    # Auth: the global middleware above already gates every route (loopback, or
    # the server bearer). No extra dependency needed — and adding a weaker one
    # here would only create a second, softer door.

    @app.get("/secrets")
    async def secrets_list():
        """Names + metadata for every secret. Never values."""
        try:
            from adk import vault_lockbox
        except Exception as exc:  # noqa: BLE001 — report, never 500 silently
            return JSONResponse(
                status_code=503,
                content={"error": f"vault unavailable: {type(exc).__name__}"},
            )
        try:
            items = vault_lockbox.list_secrets() or []
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                status_code=502,
                content={"error": f"vault read failed: {type(exc).__name__}: {exc}"},
            )
        remote, where = (False, "local")
        try:
            remote, where = vault_lockbox.remote_mode()
        except Exception:  # noqa: BLE001 — mode is informational only
            pass
        out = []
        for it in items:
            if isinstance(it, str):
                out.append({"name": it})
            elif isinstance(it, dict):
                # Strip anything value-shaped defensively: list_secrets() is not
                # supposed to carry values, and if that ever changes upstream the
                # console must not start leaking them into a browser payload.
                out.append({
                    k: v for k, v in it.items()
                    if k not in ("value", "secret", "plaintext")
                })
        return JSONResponse({
            "count": len(out),
            "secrets": out,
            "remote": remote,
            "source": where,
        })

    @app.post("/secrets")
    async def secrets_set(request: Request):
        """Create or replace a secret. Body: {name, value, secret_type?}"""
        try:
            from adk import vault_lockbox
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                status_code=503,
                content={"error": f"vault unavailable: {type(exc).__name__}"},
            )
        body, err = await read_json_dict(request)
        if err is not None:
            return err

        name, err = _opt_str(body, "name", "key")
        if err is not None:
            return err
        secret_type, err = _opt_str(body, "secret_type")
        if err is not None:
            return err
        value = body.get("value")
        if not name:
            return JSONResponse(status_code=400, content={"error": "name is required"})
        if not isinstance(value, str) or value == "":
            # An empty write would overwrite a working credential with nothing and
            # still look like success.
            return JSONResponse(
                status_code=400,
                content={"error": "value is required and must be a non-empty string"},
            )
        if not _SECRET_NAME_RE.match(name):
            return JSONResponse(
                status_code=400,
                content={"error": "name must be 1-128 chars of A-Z a-z 0-9 _ . -"},
            )
        try:
            ok = vault_lockbox.set_secret(
                name, value, secret_type or "generic"
            )
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                status_code=502,
                content={"error": f"vault write failed: {type(exc).__name__}: {exc}"},
            )
        if not ok:
            return JSONResponse(
                status_code=502, content={"error": "vault refused the write"}
            )
        # Confirm it PERSISTED. set_secret returning True is not proof the value
        # is readable back, and "wrote successfully but stored nothing" is the
        # exact class this codebase keeps producing.
        try:
            stored = vault_lockbox.get_secret(name)
        except Exception:  # noqa: BLE001
            stored = None
        if not stored:
            return JSONResponse(
                status_code=502,
                content={"error": "write reported success but the secret did not persist"},
            )
        return JSONResponse({"ok": True, "name": name, "length": len(stored)})

    # ── Personal E2EE Password / Login / TOTP Vault (for awconnect & desktop) ──
    # Search NEVER returns raw passwords or TOTP URIs. Single-entry autofill is
    # POST-only, explicitly user-triggered, and answered with Cache-Control: no-store.

    @app.get("/vault/pass/search")
    async def personal_vault_search(q: str = "", domain: str = "", category: str = ""):
        """Search personal vault entries (metadata + username only, NEVER passwords)."""
        try:
            from adk.personal_vault import PersonalVault, PersonalVaultError
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                status_code=503,
                content={"error": f"personal vault unavailable: {type(exc).__name__}"},
            )
        try:
            pv = PersonalVault()
            hits = pv.search(q, domain=domain, category=category)
        except PersonalVaultError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        return JSONResponse(
            {"count": len(hits), "entries": [e.to_safe_dict() for e in hits]},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/vault/pass/totp/{entry_id}")
    async def personal_vault_totp(entry_id: str):
        """Generate a live RFC 6238 TOTP code for one personal vault entry."""
        try:
            from adk.personal_vault import PersonalVault, PersonalVaultError, generate_totp
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                status_code=503,
                content={"error": f"personal vault unavailable: {type(exc).__name__}"},
            )
        try:
            pv = PersonalVault()
            entry = pv.get(entry_id)
            if not entry or entry.entry_id != entry_id:
                return JSONResponse(status_code=404, content={"error": "entry not found"})
            code, remaining = generate_totp(entry.totp_uri)
        except PersonalVaultError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        return JSONResponse(
            {"entry_id": entry.entry_id, "code": code, "remaining": remaining},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/vault/pass/autofill/{entry_id}")
    async def personal_vault_autofill(entry_id: str):
        """Explicit user-triggered single-entry autofill payload (no-store)."""
        try:
            from adk.personal_vault import PersonalVault, PersonalVaultError, generate_totp
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                status_code=503,
                content={"error": f"personal vault unavailable: {type(exc).__name__}"},
            )
        try:
            pv = PersonalVault()
            entry = pv.get(entry_id)
            if not entry or entry.entry_id != entry_id:
                return JSONResponse(status_code=404, content={"error": "entry not found"})
            out = {
                "entry_id": entry.entry_id,
                "title": entry.title,
                "domain": entry.domain,
                "username": entry.username or entry.email,
                "password": entry.password,
            }
            if entry.totp_uri:
                code, remaining = generate_totp(entry.totp_uri)
                out["totp_code"] = code
                out["totp_remaining"] = remaining
        except PersonalVaultError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    @app.get("/backup/status")
    async def backup_status():
        """Report backup configuration. Does NOT contact GitHub — the token is
        encrypted at rest and only unlocks with the passphrase, so a restore-point
        count needs an unlocked call (POST /backup/list with the passphrase).
        last_backup comes from a NON-secret local marker written by /backup/now."""
        cfg = _load_backup_config()
        if not cfg:
            return JSONResponse({
                "configured": False,
                "target": None,
                "github_repo": None,
                "restore_points": None,
                "last_backup": None,
            })

        last_backup = None
        try:
            marker = os.path.join(os.path.expanduser("~"), ".aither", ".backup_last")
            if os.path.isfile(marker):
                with open(marker, encoding="utf-8") as fh:
                    last_backup = fh.read().strip() or None
        except OSError:
            pass

        return JSONResponse({
            "configured": True,
            "target": cfg.get("target", "github"),
            "github_repo": cfg.get("github_repo"),
            "restore_points": None,  # unknown until unlocked with the passphrase
            "last_backup": last_backup,
        })

    @app.post("/backup/now")
    async def backup_now(request: Request):
        """Create a backup: tar ~/.aither, encrypt locally, upload to GitHub."""
        import tarfile
        import base64
        import io
        import httpx
        from datetime import datetime
        from cryptography.fernet import Fernet
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        from cryptography.hazmat.primitives import hashes

        cfg = _load_backup_config()
        if not cfg:
            return JSONResponse({"ok": False, "error": "backup not configured"},
                               status_code=400)

        body, err = await read_json_dict(request)
        if err is not None:
            return err

        passphrase, err = _opt_str(body, "passphrase")
        if err is not None:
            return err
        if not passphrase:
            return JSONResponse({"ok": False, "error": "passphrase required"},
                               status_code=400)

        # Prepare backup — the destination comes from the STORED config (never the
        # request), and the token unlocks only with the correct passphrase.
        home = os.path.expanduser("~")
        aither_dir = os.path.join(home, ".aither")
        github_repo = cfg.get("github_repo", "")
        salt_hex = cfg.get("salt", "")
        github_token, _tok_err = _backup_unlock_token(cfg, passphrase)
        if _tok_err:
            return JSONResponse({"ok": False, "error": _tok_err}, status_code=400)

        if not os.path.isdir(aither_dir):
            return JSONResponse({"ok": False, "error": "~/.aither not found"},
                               status_code=400)

        # Curated allowlist of the USER's own data — identity, secrets, history.
        # We deliberately do NOT tar the whole ~/.aither: frameworks/, bin/, llamacpp/,
        # graph/ are installed tooling / re-derivable (2.8GB measured), not user data,
        # and GitHub rejects >100MB blobs anyway.
        include = [
            "config.json", "auth.json", "node_auth.json", "agents.json",
            "identities.json", "secrets.enc",
            "memory", "conversations", "sessions",
        ]

        def _build_encrypted_blob():
            """Tar the allowlisted user-data paths, then PBKDF2-derive + Fernet-encrypt.
            Runs in a worker THREAD — tar+encrypt would otherwise block the daemon's
            single asyncio loop for the whole operation."""
            tar_bytes = io.BytesIO()
            with tarfile.open(fileobj=tar_bytes, mode="w:gz") as tar:
                for name in include:
                    p = os.path.join(aither_dir, name)
                    if os.path.exists(p):
                        try:
                            tar.add(p, arcname=os.path.join(".aither", name))
                        except OSError:
                            pass  # skip unreadable
            tar_data = tar_bytes.getvalue()
            kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32,
                             salt=bytes.fromhex(salt_hex), iterations=600000)
            key = base64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8")))
            ct = Fernet(key).encrypt(tar_data)
            return base64.b64encode(ct).decode("ascii"), len(tar_data)

        try:
            import asyncio as _asyncio
            ciphertext_b64, tar_size = await _asyncio.to_thread(_build_encrypted_blob)

            # Upload to GitHub
            backup_id = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
            filename = f"{backup_id}.enc"
            github_path = f"aither-backups/{filename}"

            headers = {"Authorization": f"token {github_token}"}
            url = f"https://api.github.com/repos/{github_repo}/contents/{github_path}"
            payload = {
                "message": f"Backup: {backup_id}",
                "content": ciphertext_b64,
            }

            async with httpx.AsyncClient(verify=ssl_context(True), timeout=120.0) as client:
                r = await client.put(url, headers=headers, json=payload)
                if r.status_code not in (201, 200):
                    return JSONResponse({
                        "ok": False,
                        "error": f"GitHub upload failed: {r.status_code}",
                    }, status_code=502)

            # Non-secret local marker so /backup/status can show the latest
            # backup without needing the passphrase.
            try:
                with open(os.path.join(home, ".aither", ".backup_last"),
                          "w", encoding="utf-8") as _fh:
                    _fh.write(backup_id)
            except OSError:
                pass

            return JSONResponse({
                "ok": True,
                "backup_id": backup_id,
                "size": tar_size,
                "note": "ciphertext-only — Aitherium/GitHub never see plaintext",
            })
        except Exception as e:
            logger.exception("backup_now failed")
            return JSONResponse({"ok": False, "error": str(e)[:200]}, status_code=502)

    @app.post("/backup/list")
    async def backup_list(request: Request):
        """List backups on GitHub. Requires the passphrase (the token is encrypted
        at rest and only unlocks with it)."""
        import httpx

        cfg = _load_backup_config()
        if not cfg:
            return JSONResponse({"ok": False, "error": "backup not configured"},
                               status_code=400)

        body, err = await read_json_dict(request)
        if err is not None:
            return err
        passphrase, err = _opt_str(body, "passphrase")
        if err is not None:
            return err
        if not passphrase:
            return JSONResponse({"ok": False, "error": "passphrase required"},
                               status_code=400)
        github_token, _tok_err = _backup_unlock_token(cfg, passphrase)
        if _tok_err:
            return JSONResponse({"ok": False, "error": _tok_err}, status_code=400)

        try:
            github_repo = cfg.get("github_repo", "")
            headers = {"Authorization": f"token {github_token}"}
            url = f"https://api.github.com/repos/{github_repo}/contents/aither-backups"

            async with httpx.AsyncClient(verify=ssl_context(True), timeout=30.0) as client:
                r = await client.get(url, headers=headers)
                if r.status_code == 404:
                    return JSONResponse({"ok": True, "backups": []})
                if r.status_code != 200:
                    return JSONResponse({"ok": False, "error": f"GitHub error: {r.status_code}"},
                                       status_code=502)

                items = r.json()
                backups = []
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict) and item.get("name", "").endswith(".enc"):
                            backup_id = item["name"].replace(".enc", "")
                            backups.append({
                                "backup_id": backup_id,
                                "ts": backup_id,
                                "size": item.get("size", 0),
                            })
                backups.sort(key=lambda x: x["backup_id"], reverse=True)
                return JSONResponse({"ok": True, "backups": backups})
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)[:200]}, status_code=502)

    @app.post("/backup/restore")
    async def backup_restore(request: Request):
        """Restore a backup from GitHub and decrypt locally."""
        import tarfile
        import base64
        import io
        import httpx
        from cryptography.fernet import Fernet, InvalidToken
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        from cryptography.hazmat.primitives import hashes

        cfg = _load_backup_config()
        if not cfg:
            return JSONResponse({"ok": False, "error": "backup not configured"},
                               status_code=400)

        body, err = await read_json_dict(request)
        if err is not None:
            return err

        backup_id, err = _opt_str(body, "backup_id")
        if err is not None:
            return err
        passphrase, err = _opt_str(body, "passphrase")
        if err is not None:
            return err

        if not backup_id:
            return JSONResponse({"ok": False, "error": "backup_id required"}, status_code=400)
        if ".." in backup_id or not _SAFE_SINGLE_ID_RE.match(backup_id):
            return JSONResponse({"ok": False, "error": "invalid backup_id"}, status_code=400)
        if not passphrase:
            return JSONResponse({"ok": False, "error": "passphrase required"}, status_code=400)

        try:
            github_repo = cfg.get("github_repo", "")
            github_token, _tok_err = _backup_unlock_token(cfg, passphrase)
            if _tok_err:
                return JSONResponse({"ok": False, "error": _tok_err}, status_code=400)
            salt_hex = cfg.get("salt", "")
            filename = f"{backup_id}.enc"
            github_path = f"aither-backups/{filename}"

            # Fetch encrypted backup from GitHub
            headers = {"Authorization": f"token {github_token}"}
            url = f"https://api.github.com/repos/{github_repo}/contents/{github_path}"

            async with httpx.AsyncClient(verify=ssl_context(True), timeout=120.0) as client:
                r = await client.get(url, headers=headers)
                if r.status_code == 404:
                    # 200-with-ok:false (not HTTP 404) so the extension's port-probe,
                    # which treats 404 as "route not on this port", isn't misled.
                    return JSONResponse({"ok": False, "error": "backup not found"})
                if r.status_code != 200:
                    return JSONResponse({"ok": False, "error": f"GitHub error: {r.status_code}"},
                                       status_code=502)

                data = r.json()
                ciphertext_b64 = data.get("content", "")

            # Decode base64
            try:
                ciphertext = base64.b64decode(ciphertext_b64)
            except Exception:
                return JSONResponse({"ok": False, "error": "invalid base64 in backup"},
                                   status_code=400)

            # Derive key
            salt_bytes = bytes.fromhex(salt_hex)
            kdf = PBKDF2HMAC(
                algorithm=hashes.SHA256(),
                length=32,
                salt=salt_bytes,
                iterations=600000,
            )
            key = base64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8")))

            # Decrypt
            cipher = Fernet(key)
            try:
                tar_data = cipher.decrypt(ciphertext)
            except InvalidToken:
                return JSONResponse({"ok": False, "error": "decryption failed (wrong passphrase?)"},
                                   status_code=400)

            # Extract to ~/.aither-restore/<backup_id>/
            restore_root = Path(os.path.expanduser("~"), ".aither-restore").resolve()
            restore_path = (restore_root / backup_id).resolve()
            if not restore_path.is_relative_to(restore_root) or restore_path == restore_root:
                return JSONResponse({"ok": False, "error": "invalid backup_id"}, status_code=400)
            restore_dir = str(restore_path)
            os.makedirs(restore_dir, exist_ok=True, mode=0o700)

            tar_io = io.BytesIO(tar_data)
            file_count = 0
            try:
                with tarfile.open(fileobj=tar_io, mode="r:gz") as tar:
                    # filter="data" blocks path-traversal / absolute members (defense
                    # in depth — the tar is the user's own passphrase-authenticated backup).
                    try:
                        tar.extractall(path=restore_dir, filter="data")
                    except TypeError:  # Python < 3.12 has no filter kwarg
                        tar.extractall(path=restore_dir)
                    file_count = len(tar.getnames())
            except Exception as e:
                return JSONResponse({"ok": False, "error": f"extraction failed: {str(e)[:200]}"},
                                   status_code=400)

            return JSONResponse({
                "ok": True,
                "restored_to": restore_dir,
                "files": file_count,
            })
        except Exception as e:
            logger.exception("backup_restore failed")
            return JSONResponse({"ok": False, "error": str(e)[:200]}, status_code=502)

    # ─── Operator service proxies (fleet monitoring dashboard) ───
    # Read-only aggregated endpoints for the bundled console's operator panels.
    # Each service endpoint is independent: a timeout/failure in one panel does
    # not blank others. Auth: global middleware (loopback or bearer). Never
    # returns secret values; errors are distinguishable (503 module missing,
    # 502 upstream failed, 504 timeout).

    @app.get("/operator/chronicle")
    async def operator_chronicle():
        """Aggregate Chronicle logs, search, stats for the operator dashboard.
        Returns: {logs, search, stats, services, error?}
        Never logs secret/credential values."""
        try:
            import httpx
        except ImportError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": f"http client unavailable: {type(exc).__name__}",
                    "logs": None, "search": None, "stats": None, "services": None,
                },
            )

        result = {"logs": None, "search": None, "stats": None, "services": None}
        errors: list[str] = []

        # tls_verify(), never verify=False: it returns the AitherNet CA bundle so
        # self-signed internal certs are trusted WITH verification, and only an
        # explicit AITHER_TLS_VERIFY=false disables it (loudly). adk/_tls.py exists
        # precisely to stop this call site hardcoding a bypass.
        async with httpx.AsyncClient(timeout=10.0, verify=ssl_context(tls_verify())) as client:
            base_url = await _resolve_operator_base(client, "chronicle", 8121)
            if base_url is None:
                return JSONResponse(
                    status_code=502,
                    content={
                        "error": "chronicle unreachable on "
                                 "aitheros-chronicle:8121 or 127.0.0.1:8121",
                        "tried": _operator_bases("chronicle", 8121),
                    },
                )
            # Recent logs (default 50 entries)
            try:
                r = await client.get(f"{base_url}/logs?count=50")
                if r.status_code == 200:
                    result["logs"] = r.json()

                else:
                    errors.append(f"tools: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"tools: {type(exc).__name__}")

            # Statistics (buffer, service counts, level counts)
            try:
                r = await client.get(f"{base_url}/stats")
                if r.status_code == 200:
                    result["stats"] = r.json()

                else:
                    errors.append(f"stats: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"stats: {type(exc).__name__}")

            # Services list (for filter dropdowns)
            try:
                r = await client.get(f"{base_url}/services")
                if r.status_code == 200:
                    result["services"] = r.json()

                else:
                    errors.append(f"services: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"services: {type(exc).__name__}")

            # Search (example: recent errors)
            try:
                r = await client.get(f"{base_url}/search?q=level:error&limit=20")
                if r.status_code == 200:
                    result["search"] = r.json()

                else:
                    errors.append(f"search: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"search: {type(exc).__name__}")

        if all(v is None for v in result.values()):
            return JSONResponse(
                status_code=502,
                content={"error": "chronicle service unreachable", **result},
            )
        return JSONResponse({**result, "errors": errors, "degraded": bool(errors)})

    @app.get("/operator/pulse")
    async def operator_pulse():
        """Aggregate Pulse alerts, pain signals, system metrics for operator
        console. Returns: {alerts, pain, stats, disk, error?}
        Never returns secret alert values."""
        try:
            import httpx
        except ImportError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": f"http client unavailable: {type(exc).__name__}",
                    "alerts": None, "pain": None, "stats": None, "disk": None,
                },
            )

        result = {"alerts": None, "pain": None, "stats": None, "disk": None}
        errors: list[str] = []

        async with httpx.AsyncClient(
            timeout=8.0, verify=ssl_context(tls_verify()),
            http2=False,  # Pulse may not support h2; stick to h1
        ) as client:
            base_url = await _resolve_operator_base(client, "pulse", 8081)
            if base_url is None:
                return JSONResponse(
                    status_code=502,
                    content={
                        "error": "pulse unreachable on aitheros-pulse:8081 "
                                 "or 127.0.0.1:8081",
                        "tried": _operator_bases("pulse", 8081),
                    },
                )
            # Active alerts (aggregated, with severity)
            try:
                r = await client.get(f"{base_url}/alerts")
                if r.status_code == 200:
                    result["alerts"] = r.json()

                else:
                    errors.append(f"alerts: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"alerts: {type(exc).__name__}")

            # Pain signal plane (infrastructure pressure)
            try:
                r = await client.get(f"{base_url}/pain")
                if r.status_code == 200:
                    result["pain"] = r.json()

                else:
                    errors.append(f"pain: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"pain: {type(exc).__name__}")

            # Stats (uptime, metrics, active signal count)
            try:
                r = await client.get(f"{base_url}/stats")
                if r.status_code == 200:
                    result["stats"] = r.json()

                else:
                    errors.append(f"stats: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"stats: {type(exc).__name__}")

            # Disk pressure (reclaimable space, current usage)
            try:
                r = await client.get(f"{base_url}/disk/status")
                if r.status_code == 200:
                    result["disk"] = r.json()

                else:
                    errors.append(f"disk: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"disk: {type(exc).__name__}")

        if all(v is None for v in result.values()):
            return JSONResponse(
                status_code=502,
                content={"error": "pulse service unreachable", **result},
            )
        return JSONResponse({**result, "errors": errors, "degraded": bool(errors)})

    @app.get("/operator/watch")
    async def operator_watch():
        """Aggregate AitherWatch component status for operator console.
        Returns: {components, health, agents, error?}
        Currently may timeout due to fleet network issues."""
        try:
            import httpx
        except ImportError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": f"http client unavailable: {type(exc).__name__}",
                    "components": None, "health": None, "agents": None,
                },
            )

        result = {"components": None, "health": None, "agents": None}
        errors: list[str] = []

        # Was hardcoded to http://127.0.0.1:8082. Two defects: plain HTTP fails on
        # these ports (measured — they serve HTTPS, and an http probe returns a
        # transport error that reads as "service down"), and a loopback-only URL
        # is wrong whenever adk runs inside the fleet network. The resolver tries
        # both hosts over https.
        async with httpx.AsyncClient(timeout=5.0, verify=ssl_context(tls_verify())) as client:
            base_url = await _resolve_operator_base(client, "watch", 8082)
            if base_url is None:
                return JSONResponse(
                    status_code=502,
                    content={
                        "error": "watch unreachable on aitheros-watch:8082 "
                                 "or 127.0.0.1:8082",
                        "tried": _operator_bases("watch", 8082),
                        "components": None, "health": None, "agents": None,
                    },
                )
            # Component status (process/service health)
            try:
                r = await client.get(f"{base_url}/status")
                if r.status_code == 200:
                    result["components"] = r.json()

                else:
                    errors.append(f"components: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"components: {type(exc).__name__}")

            # Health check (service liveness)
            try:
                r = await client.get(f"{base_url}/health")
                if r.status_code == 200:
                    result["health"] = r.json()

                else:
                    errors.append(f"health: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"health: {type(exc).__name__}")

            # Agent heartbeats (fleet member status)
            try:
                r = await client.get(f"{base_url}/agents")
                if r.status_code == 200:
                    result["agents"] = r.json()

                else:
                    errors.append(f"agents: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"agents: {type(exc).__name__}")

        if all(v is None for v in result.values()):
            return JSONResponse(
                status_code=502,
                content={"error": "watch service unreachable", **result},
            )
        return JSONResponse({**result, "errors": errors, "degraded": bool(errors)})

    @app.get("/operator/flux")
    async def operator_flux():
        """Aggregate AitherFlux mailbox/routing/cognitive budget state for
        operator console. Returns: {mailboxes, routes, services, stats,
        cognitive_budgets, error?}"""
        try:
            import httpx
        except ImportError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": f"http client unavailable: {type(exc).__name__}",
                    "mailboxes": None, "routes": None, "services": None,
                    "stats": None, "cognitive_budgets": None,
                },
            )

        # Flux requires X-Internal-Key header for auth (internal mesh boundary)
        internal_key = os.getenv("AITHER_INTERNAL_SECRET", "")
        headers = {}
        if internal_key:
            headers["X-Internal-Key"] = internal_key

        result = {
            "mailboxes": None, "routes": None, "services": None,
            "stats": None, "cognitive_budgets": None,
        }
        errors: list[str] = []

        async with httpx.AsyncClient(
            timeout=8.0, verify=ssl_context(tls_verify()), http2=False,
        ) as client:
            base_url = await _resolve_operator_base(client, "flux", 8117)
            if base_url is None:
                return JSONResponse(
                    status_code=502,
                    content={
                        "error": "flux unreachable on aitheros-flux:8117 "
                                 "or 127.0.0.1:8117",
                        "tried": _operator_bases("flux", 8117),
                    },
                )
            # Mailbox registry (services + queue depths)
            try:
                r = await client.get(f"{base_url}/mailboxes", headers=headers)
                if r.status_code == 200:
                    result["mailboxes"] = r.json()

                else:
                    errors.append(f"mailboxes: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"mailboxes: {type(exc).__name__}")

            # Routing table (service → node → port mapping)
            try:
                r = await client.get(f"{base_url}/routes", headers=headers)
                if r.status_code == 200:
                    result["routes"] = r.json()

                else:
                    errors.append(f"routes: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"routes: {type(exc).__name__}")

            # Service registry (all known services)
            try:
                r = await client.get(f"{base_url}/services", headers=headers)
                if r.status_code == 200:
                    result["services"] = r.json()

                else:
                    errors.append(f"services: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"services: {type(exc).__name__}")

            # Statistics (packets/sec, success rate, latency)
            try:
                r = await client.get(f"{base_url}/stats", headers=headers)
                if r.status_code == 200:
                    result["stats"] = r.json()

                else:
                    errors.append(f"stats: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"stats: {type(exc).__name__}")

            # Cognitive resource budgets (service allocations)
            try:
                r = await client.get(f"{base_url}/cognitive/budgets", headers=headers)
                if r.status_code == 200:
                    result["cognitive_budgets"] = r.json()

                else:
                    errors.append(f"cognitive_budgets: HTTP {r.status_code}")
            except Exception as exc:  # noqa: BLE001 - one dead sub-call
                # must not blank the whole panel, but it must not vanish either
                errors.append(f"cognitive_budgets: {type(exc).__name__}")

        if all(v is None for v in result.values()):
            return JSONResponse(
                status_code=502,
                content={"error": "flux service unreachable", **result},
            )
        return JSONResponse({**result, "errors": errors, "degraded": bool(errors)})

    _flux_emit_gate = _FluxEmitGate()

    @app.post("/flux/emit")
    async def flux_emit(request: Request):
        """Publish one event to THIS node's own Flux on behalf of a local client
        (a game, a desktop app). Body: {event_type: "game.<name>", source, data}.
        Behind the daemon's local credential like every other route. Refused
        bodies never leave the daemon (_flux_emit_problem). 503 no_flux when this
        node has no Flux to forward to: never a hosted fallback."""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - any unreadable body is the same answer
            return JSONResponse(status_code=400, content={"error": "bad_json"})
        problem = _flux_emit_problem(body)
        if problem:
            return JSONResponse(status_code=400, content={"error": problem})
        if not _flux_emit_gate.admit(time.monotonic()):
            return JSONResponse(status_code=429, content={"error": "rate"})

        internal_key = os.getenv("AITHER_INTERNAL_SECRET", "")
        headers = {"X-Internal-Key": internal_key} if internal_key else {}
        payload = {
            "event_type": body["event_type"],
            "source": body["source"],
            "data": body.get("data", {}),
            "origin": "awdk_local",
        }
        try:
            async with httpx.AsyncClient(
                timeout=5.0, verify=ssl_context(tls_verify()), http2=False,
            ) as client:
                base_url = await _resolve_operator_base(client, "flux", 8117)
                if base_url is None:
                    return JSONResponse(status_code=503, content={"error": "no_flux"})
                r = await client.post(f"{base_url}/emit", json=payload, headers=headers)
        except Exception as exc:  # noqa: BLE001 - a dead Flux is "no_flux", not a 500
            return JSONResponse(
                status_code=503,
                content={"error": "no_flux", "detail": type(exc).__name__},
            )
        if r.status_code != 200:
            return JSONResponse(
                status_code=503, content={"error": "no_flux", "status": r.status_code},
            )
        return JSONResponse({"success": True, "event_type": payload["event_type"]})

    # ─── Built-in streaming chat page (so a human has somewhere to talk) ───

    def _pack_html(name: str | None = None) -> HTMLResponse:
        """A pack page, served so a browser can never hold a stale copy.

        load_ui_pack() re-reads the file on every request, so the ORIGIN is
        always current -- but these routes sent no Cache-Control, ETag or
        Last-Modified, which lets a browser heuristically cache the HTML and
        keep showing an older build of the page long after the file changed.
        That is indistinguishable, to whoever is looking at it, from the demo
        having reverted. no-cache still permits a cached copy; it forbids
        using one without revalidating.
        """
        return HTMLResponse(
            load_ui_pack(name),
            headers={"Cache-Control": "no-cache, must-revalidate"},
        )

    _root_route = (lambda fn: fn) if dedicated_bot else app.get("/", response_class=HTMLResponse)

    @_root_route
    async def console_page():
        # The LANDPAGE is the "switcher" pack — one grid over every surface of
        # the platform (the Local AI app, the tenant apps, the products), so a
        # visitor lands somewhere instead of a blank console. The selected UI
        # pack (the app itself) lives at /local; `adk ui set <pack>` still
        # chooses it. Never blank — falls back console -> minimal.
        # AITHER_LANDING_PACK swaps the landpage per deployment: the public twin
        # server (twins.aitherium.com) lands strangers on "twins-start", the
        # create-your-twin entry, not on the Demo Hall grid.
        return _pack_html(os.getenv("AITHER_LANDING_PACK", "").strip() or "switcher")

    # ─── Same-origin directory proxy (for a landpage that shows other people's work) ───

    _directory_env = "ADK_COMMUNITY_DIRECTORY_URL"
    _directory_cache: dict = {"at": 0.0, "body": None}
    _directory_ttl = 60.0

    @app.get("/api/demos/community.json")
    async def demos_community_directory():
        """Fetch a community directory upstream and serve it from THIS origin.

        A landpage that lists other people's projects has to read them from
        wherever they are registered, and that is a different origin. Doing it
        from the browser needs CORS on the upstream, and granting an origin there
        is not free: a service whose CORS list is non-empty commonly also sets
        Access-Control-Allow-Credentials, and a cookie scoped to the parent
        domain then rides along -- handing a page that renders text other people
        submitted an authenticated channel to the API that stores it. Measured on
        one such deployment, a per-route header could not opt out either, because
        the credentials header is set once at middleware init and applied to
        every response.

        Fetching server-side removes the question. The browser makes a
        same-origin request, no CORS header is involved anywhere, and no cookie
        is ever in scope.

        The upstream is OPERATOR CONFIGURATION, never a request parameter -- a
        proxy that forwards to a caller-named URL is an SSRF hole. Unset is a
        501 that names the variable rather than a 404: "not configured" and "no
        such route" are different answers and only one of them tells the operator
        what to do.
        """
        upstream = os.environ.get(_directory_env, "").strip()
        if not upstream:
            return JSONResponse(
                status_code=501,
                content={
                    "detail": "no community directory configured",
                    "set": _directory_env,
                },
            )
        if not upstream.startswith("https://"):
            return JSONResponse(
                status_code=501,
                content={
                    "detail": _directory_env + " must be an absolute https URL",
                },
            )

        now = time.time()
        cached = _directory_cache.get("body")
        if cached is not None and (now - _directory_cache["at"]) < _directory_ttl:
            return JSONResponse(content=cached)

        try:
            async with httpx.AsyncClient(verify=ssl_context(True), timeout=8.0) as client:
                resp = await client.get(upstream)
            if resp.status_code != 200:
                raise RuntimeError("upstream answered " + str(resp.status_code))
            body = resp.json()
        except Exception as exc:
            # A STALE shelf beats an empty one: the page says "could not reach the
            # registry" and shows nothing, which reads as the platform being
            # broken rather than as one upstream being briefly unavailable.
            if cached is not None:
                logging.getLogger("adk.server").warning(
                    "community directory refresh failed (%s); serving cached copy", exc
                )
                return JSONResponse(content=cached)
            logging.getLogger("adk.server").warning(
                "community directory unavailable: %s", exc
            )
            return JSONResponse(
                status_code=502, content={"detail": "community directory unavailable"}
            )

        _directory_cache["at"] = now
        _directory_cache["body"] = body
        return JSONResponse(content=body)

    @app.get("/local", response_class=HTMLResponse)
    async def console_page_local():
        # The SELECTED UI pack ($AITHER_AGENT_UI, default "console" = the full
        # admin SPA). Swap it with `adk ui set <pack>` or drop a folder in
        # ~/.aither/ui-packs/. Never blank — falls back console -> minimal.
        return _pack_html()

    @app.get("/ui", response_class=HTMLResponse)
    async def console_page_alias():
        return _pack_html()

    @app.get("/chat", response_class=HTMLResponse)
    async def chat_page_minimal():
        # Back-compat: the original lightweight streaming chat page (the
        # "minimal" pack), regardless of the selected pack.
        return _pack_html("minimal")

    @app.get("/aeon", response_class=HTMLResponse)
    async def aeon_page():
        # Aeon group-chat UI pack — multi-agent discussion.
        return _pack_html("aeon")

    # ─── Pack UI assets + bridge SDK (sandboxed-iframe plugin system) ───
    # A pack may declare a `ui:` block in its .toolpack.yaml; the console then
    # mounts its page as <iframe sandbox="allow-scripts allow-forms"> (opaque
    # origin, NO token). These static routes are auth-skipped like "/" itself;
    # everything privileged goes through the bearer-gated invoke bridge.

    _PACK_ASSET_TYPES = {
        ".html": "text/html; charset=utf-8", ".js": "text/javascript",
        ".css": "text/css", ".json": "application/json", ".svg": "image/svg+xml",
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".ico": "image/x-icon",
        ".woff": "font/woff", ".woff2": "font/woff2", ".txt": "text/plain",
        ".map": "application/json",
    }

    @app.get("/packs/_sdk.js")
    async def pack_sdk_js():
        js = _load_pack_sdk()
        if js is None:
            return JSONResponse(status_code=404, content={"error": "sdk_asset_missing"})
        return PlainTextResponse(js, media_type="text/javascript",
                                 headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/packs/{pack_id}/ui/{asset_path:path}")
    async def pack_ui_asset(pack_id: str, asset_path: str):
        """Serve a static file from an ENABLED pack's declared ui assets dir.

        Fail-closed everywhere: unknown pack → 404; pack not enabled → 403;
        no ui block → 404; any path that resolves outside the assets dir
        (traversal, absolute, drive-qualified, symlink escape) → 403.
        """
        from adk.config import load_saved_config as _lsc
        from adk.pack_scope import valid_pack_id

        if not valid_pack_id(pack_id):
            return JSONResponse(status_code=400, content={"error": "invalid_pack_id"})
        try:
            from adk.tool_pack_loader import get_tool_pack_loader
            manifest = get_tool_pack_loader().discover().get(pack_id)
        except (ImportError, RuntimeError):
            manifest = None
        if manifest is None:
            return JSONResponse(status_code=404, content={"error": "pack_not_found"})
        if pack_id not in (_lsc().get("required_packs") or []):
            return JSONResponse(status_code=403, content={"error": "pack_not_enabled"})
        assets_dir = manifest.ui_assets_dir
        if assets_dir is None or not assets_dir.is_dir():
            return JSONResponse(status_code=404, content={"error": "pack_has_no_ui"})

        rel = (asset_path or "index.html").replace("\\", "/")
        if rel.endswith("/") or rel == "":
            rel += "index.html"
        # Reject traversal/absolute forms before touching the filesystem…
        if rel.startswith("/") or ".." in rel.split("/") or ":" in rel:
            return JSONResponse(status_code=403, content={"error": "invalid_asset_path"})
        try:
            target = (assets_dir / rel).resolve()
            # …and verify the RESOLVED path (catches symlink escapes).
            if not target.is_relative_to(assets_dir.resolve()):
                return JSONResponse(status_code=403, content={"error": "invalid_asset_path"})
        except (OSError, ValueError):
            return JSONResponse(status_code=403, content={"error": "invalid_asset_path"})
        if not target.is_file():
            return JSONResponse(status_code=404, content={"error": "asset_not_found"})
        if target.stat().st_size > 5_000_000:
            return JSONResponse(status_code=413, content={"error": "asset_too_large"})
        media = _PACK_ASSET_TYPES.get(target.suffix.lower(), "application/octet-stream")
        from fastapi.responses import FileResponse
        return FileResponse(
            target, media_type=media,
            headers={
                "X-Content-Type-Options": "nosniff",
                # Only the console (same origin) may frame pack pages.
                "Content-Security-Policy": "frame-ancestors 'self'",
                "Cache-Control": "no-cache",
            })

    @app.get("/packs/{pack_name}/{asset_path:path}", response_class=FileResponse)
    async def pack_asset(pack_name: str, asset_path: str):
        """Static assets for a UI pack (e.g. the on-device Bonsai worker).

        The pack's index.html is served as a STRING (load_ui_pack); its sibling
        files were served by nothing, which is why the old on-device backend
        inlined its runtime as a blob. Drop-in dir wins, then the packaged dir.
        Traversal is refused, and an asset that does not exist is a 404 — never
        a fallback to the index (a missing worker must be loud, not a page).
        """
        from adk.pack_scope import valid_pack_id

        if not valid_pack_id(pack_name):
            raise HTTPException(status_code=404, detail="no such asset")
        if (
            not asset_path
            or ".." in asset_path
            or "\\" in asset_path
            or asset_path.startswith("/")
            or ":" in asset_path
        ):
            raise HTTPException(status_code=404, detail="no such asset")
        roots = [
            Path(_ui_packs_dir()).resolve(),
            (Path(__file__).resolve().parent / "webui" / "packs").resolve(),
        ]
        for base_root in roots:
            pack_root = (base_root / pack_name).resolve()
            if not pack_root.is_relative_to(base_root) or pack_root == base_root:
                continue
            cand_path = (pack_root / asset_path).resolve()
            if not cand_path.is_relative_to(pack_root):
                continue
            if cand_path.is_file():
                return FileResponse(str(cand_path))
        raise HTTPException(status_code=404, detail="no such asset")


    # ─── Admin/settings console API (all under /admin/*, bearer-gated) ───
    # Registered as a function (not an APIRouter) so the handlers can close over
    # get_agent + _state and operate on the LIVE agent — backend swap, pack
    # reload, and MCP registration all take effect without a restart. /admin is
    # intentionally absent from _skip_auth_paths so _auth_middleware gates it.
    try:
        from adk.admin_api import register_admin_routes
        register_admin_routes(app, get_agent=get_agent, state=_state)
    except ImportError as exc:
        logger.warning("admin console API unavailable: %s", exc)

    # ISO Factory bridge (/admin/factory/*) — shells to the monorepo factory CLI
    # across the wheel boundary; no-op where the factory isn't present.
    try:
        from adk.admin_factory import register_admin_factory_routes
        register_admin_factory_routes(app, state=_state)
    except ImportError as exc:
        logger.warning("factory bridge unavailable: %s", exc)

    # ─── No-backend handler ───

    @app.get("/demo")
    async def demo_redirect():
        """Redirect to demo.aitherium.com when no local backend is available."""
        from fastapi.responses import RedirectResponse
        return RedirectResponse("https://demo.aitherium.com")

    from adk.llm import LLMBackendUnreachable

    from adk.licensing import LicenseError as _LicenseError

    @app.exception_handler(_LicenseError)
    async def _license_error_handler(request: Request, exc: _LicenseError):
        return JSONResponse(
            status_code=402,
            content={
                "error": "entitlement_required",
                "message": str(exc),
                "detail": str(exc),
                "upgrade_url": "https://aitherium.com/pricing",
            },
        )

    @app.exception_handler(LLMBackendUnreachable)
    async def _backend_unreachable_handler(request: Request, exc: LLMBackendUnreachable):
        # One line naming the endpoint and the remedy, not a transport traceback.
        logger.error("%s", exc)
        return JSONResponse(
            status_code=503,
            content={"error": "backend_unreachable", "message": str(exc),
                     "endpoint": exc.endpoint},
        )

    @app.exception_handler(ConnectionError)
    async def _no_backend_handler(request: Request, exc: ConnectionError):
        return JSONResponse(
            status_code=503,
            content={
                "error": "no_backend",
                "message": "No LLM backend available. Set AITHER_API_KEY to use the gateway, or run llama-server locally (adk node bootstrap).",
                "demo": "https://demo.aitherium.com",
                "gateway": os.environ.get("AITHER_GATEWAY_URL", "https://api.aitherium.com"),
                "docs": "https://github.com/Aitherium/awdk/blob/main/docs/GETTING_STARTED.md",
            },
        )

    _read_json_dict = read_json_dict

    # ─── Fleet endpoints ───

    @app.get("/agents")
    async def list_agents_endpoint():
        """List all agents in the fleet (or the single agent)."""
        if is_fleet:
            fleet = await _init_fleet()
            return {
                "fleet": fleet.name,
                "orchestrator": fleet.orchestrator_name,
                "agents": fleet.registry.list(),
            }
        a = await get_agent()
        agents = [{
            "name": a.name,
            "identity": a._identity.name,
            "description": a._identity.description,
            "skills": a._identity.skills,
            "tools": [t.name for t in a._tools.list_tools()],
            "status": "running",
        }]
        # Every installed agent is callable by name (``agent`` on /chat builds it on
        # first use), so list them too -- listing only the default identity made a
        # server answering 23 agents report one.
        agents.extend(_installed_agents(exclude={a.name}))
        return {"fleet": None, "orchestrator": a.name, "agents": agents}

    @app.post("/agents/{agent_name}/chat")
    async def agent_chat(agent_name: str, request: Request):
        """Chat with a specific agent in the fleet."""
        if not _valid_agent_name(agent_name):
            raise HTTPException(status_code=400, detail="invalid_agent_name")
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        message, msg_err = _validate_chat_fields(body)
        if msg_err is not None:
            return msg_err
        if not (message or "").strip():
            raise HTTPException(status_code=400, detail="empty_message")
        # P1-10: isolate callers that omit session_id instead of sharing one global conversation.
        _raw_sid = body.get("session_id")
        session_id = (
            _raw_sid.strip()
            if isinstance(_raw_sid, str) and _raw_sid.strip()
            else f"anon-{uuid.uuid4().hex[:12]}"
        )
        request_id = get_trace_id()

        a = await get_agent(agent_name)
        start = time.time()
        resp = await a.chat(message, session_id=session_id)
        latency_ms = (time.time() - start) * 1000

        # Record metrics (safe — latency_ms may be MagicMock in tests)
        try:
            _metrics = get_metrics()
            _metrics.record_request(latency_ms=latency_ms, status_code=200)
            _metrics.record_llm_call(
                model=str(resp.model or ""), latency_ms=float(resp.latency_ms or 0),
                tokens=int(resp.tokens_used or 0),
            )
        except (TypeError, ValueError):
            pass

        # Fire-and-forget Strata ingest
        asyncio.ensure_future(_strata_ingest(
            agent=a.name, session_id=resp.session_id,
            user_message=message, assistant_response=resp.content,
            model=resp.model, tokens_used=resp.tokens_used,
            latency_ms=resp.latency_ms, tool_calls=resp.tool_calls_made,
        ))

        # Fire-and-forget Chronicle log
        asyncio.ensure_future(_chronicle_log_chat(
            agent=a.name, session_id=resp.session_id,
            model=resp.model, tokens_used=resp.tokens_used,
            latency_ms=resp.latency_ms, request_id=request_id,
        ))

        return {
            "response": resp.content,
            "agent": a.name,
            "model": resp.model,
            "tokens_used": resp.tokens_used,
            "session_id": resp.session_id,
            "tool_calls": resp.tool_calls_made,
            "artifacts": resp.artifacts,
            "request_id": request_id,
        }

    @app.get("/agents/{agent_name}/sessions")
    async def agent_sessions(agent_name: str):
        """List conversation sessions for an agent."""
        from adk.conversations import get_conversation_store
        store = get_conversation_store()
        sessions = await store.list_sessions(agent_name=agent_name)
        return {"agent": agent_name, "sessions": sessions}

    @app.post("/agent/packs/reload")
    async def reload_agent_packs():
        """Hot-reload agent packs without restarting the process.

        Rediscovers installed packs and rebuilds the ToolRegistry to pick up
        any new skills or tools that were installed. Called when pack.applied
        Flux events arrive, or manually via the endpoint.
        """
        try:
            # Get the current agent
            agent = await get_agent()

            original_tool_count = len(agent._tools.list_tools())
            logger.info("Pack reload: re-registering discovered packs for agent %s", agent.name)

            # Actually rebuild: re-run pack discovery + tool-pack registration so
            # newly-installed packs' tools land in agent._tools. _load_discovered_packs
            # scans the discovery dirs and registers licensed packs into the live
            # registry; fall back to register_tool_packs directly if unavailable.
            reloaded = False
            if hasattr(agent, "_load_discovered_packs"):
                agent._load_discovered_packs()
                reloaded = True
            else:
                try:
                    from adk.builtin_tools import register_tool_packs
                    register_tool_packs(agent)
                    reloaded = True
                except ImportError:
                    logger.warning("register_tool_packs unavailable — reload is a no-op")

            new_tool_count = len(agent._tools.list_tools())

            return {
                "status": "reloaded" if reloaded else "noop",
                "agent": agent.name,
                "tools_before": original_tool_count,
                "tools_after": new_tool_count,
                "tools_added": max(0, new_tool_count - original_tool_count),
                "message": "Packs reloaded" if reloaded else "No reload mechanism available",
            }
        except Exception as e:  # noqa: BLE001
            logger.warning("Pack reload failed: %s", e)
            return {
                "status": "failed",
                "error": str(e),
                "message": "Pack reload encountered an error",
            }

    @app.post("/forge/dispatch")
    async def forge_dispatch(request: Request):
        """Dispatch a task via AgentForge."""
        from adk.forge import ForgeSpec, get_forge
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        agent_type, e = _opt_str(body, "agent", "agent_type")
        if e is not None:
            return e
        task, e = _opt_str(body, "task", "message")
        if e is not None:
            return e
        if not task:
            return _invalid_payload("task must be a non-empty string")
        context, e = _opt_str(body, "context")
        if e is not None:
            return e
        timeout, e = _parse_float_opt(body, "timeout", 120.0, gt_zero=True)
        if e is not None:
            return e
        effort, e = _parse_int_opt(body, "effort", 5, minimum=1, maximum=10)
        if e is not None:
            return e
        spec = ForgeSpec(
            agent_type=agent_type or "auto",
            task=task,
            timeout=float(timeout if timeout is not None else 120.0),
            effort=int(effort if effort is not None else 5),
            context=context,
        )
        forge = get_forge()
        result = await forge.dispatch(spec)
        return {
            "content": result.content,
            "agent": result.agent,
            "tokens_used": result.tokens_used,
            "tool_calls": result.tool_calls,
            "status": result.status,
            "latency_ms": result.latency_ms,
            "error": result.error,
        }

    @app.post("/v1/forge/dispatch")
    async def v1_forge_dispatch(request: Request):
        """Accept forge dispatch from sovereign AitherOS nodes (canonical path)."""
        return await forge_dispatch(request)

    # ─── Genesis-compatible chat ───

    @app.post("/chat")
    async def chat(request: Request):
        _nudge_mcp_attach()
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        message, msg_err = _validate_chat_fields(body)
        if msg_err is not None:
            return msg_err
        # P1-10: isolate anonymous /chat callers when session_id is omitted so two
        # separate requests never share one global conversation or cross-pollinate memory.
        _raw_sid = body.get("session_id")
        session_id = (
            _raw_sid.strip()
            if isinstance(_raw_sid, str) and _raw_sid.strip()
            else f"anon-{uuid.uuid4().hex[:12]}"
        )
        # The platform gateway's ask_agent sends `persona` (Genesis's field name);
        # reading only `agent` silently answered with the default agent instead.
        agent_name = body.get("agent") or body.get("persona")

        # An empty prompt runs the FULL agentic pipeline on nothing: the model has
        # no user question in context, burns turns calling tools aimlessly, and
        # answers with a first-contact greeting, which reads as the agent being
        # broken rather than as the request being empty. Refuse before any of that
        # starts -- measured on the platform's own /agent lane: 7 turns, 7 tools,
        # 133.8s, ending in a greeting to a question that never reached the model.
        if not (message or "").strip():
            raise HTTPException(status_code=400, detail="empty_message")
        request_id = get_trace_id()

        # Inference controls (null=auto pattern — only pass if explicitly set)
        chat_kwargs: dict[str, Any] = {}
        eff_val, e = _parse_int_opt(body, "effort", None, minimum=1, maximum=10)
        if e is not None:
            return e
        if eff_val is not None:
            chat_kwargs["effort"] = eff_val
        temp_val, e = _parse_float_opt(body, "temperature", None, minimum=0.0, maximum=2.0)
        if e is not None:
            return e
        if temp_val is not None:
            chat_kwargs["temperature"] = temp_val
        top_p_val, e = _parse_float_opt(body, "top_p", None, minimum=0.0, maximum=1.0, gt_zero=True)
        if e is not None:
            return e
        if top_p_val is not None:
            chat_kwargs["top_p"] = top_p_val
        rep_val, e = _parse_float_opt(body, "repetition_penalty", None, gt_zero=True)
        if e is not None:
            return e
        if rep_val is not None:
            chat_kwargs["repetition_penalty"] = rep_val
        max_tok_val, e = _parse_int_opt(body, "max_tokens", None, minimum=1)
        if e is not None:
            return e
        if max_tok_val is not None:
            chat_kwargs["max_tokens"] = max(2048, max_tok_val)
        else:
            chat_kwargs["max_tokens"] = 4096
        if body.get("model") is not None:
            chat_kwargs["model"] = body["model"]
        if body.get("tool_choice") is not None:
            tc = body["tool_choice"]
            if isinstance(tc, bool) or not isinstance(tc, (str, dict)):
                return _invalid_payload("tool_choice must be a string or object")
            chat_kwargs["tool_choice"] = tc

        a = await get_agent(agent_name)
        start = time.time()
        try:
            resp = await a.chat(message, session_id=session_id, **chat_kwargs)
        except Exception as _chat_exc:
            if type(_chat_exc).__name__ == "ContextOverflowError":
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "context_overflow",
                        "detail": str(_chat_exc),
                        "requested_tokens": getattr(_chat_exc, "requested_tokens", 0),
                        "limit_tokens": getattr(_chat_exc, "limit_tokens", 0),
                    },
                )
            raise
        latency_ms = (time.time() - start) * 1000

        # Record metrics (safe — latency_ms may be MagicMock in tests)
        try:
            _metrics = get_metrics()
            _metrics.record_request(latency_ms=latency_ms, status_code=200)
            _metrics.record_llm_call(
                model=str(resp.model or ""), latency_ms=float(resp.latency_ms or 0),
                tokens=int(resp.tokens_used or 0),
            )
        except (TypeError, ValueError):
            pass

        # Fire-and-forget Strata ingest (training loop)
        asyncio.ensure_future(_strata_ingest(
            agent=a.name, session_id=resp.session_id,
            user_message=message, assistant_response=resp.content,
            model=resp.model, tokens_used=resp.tokens_used,
            latency_ms=resp.latency_ms, tool_calls=resp.tool_calls_made,
        ))

        # Fire-and-forget Chronicle log
        asyncio.ensure_future(_chronicle_log_chat(
            agent=a.name, session_id=resp.session_id,
            model=resp.model, tokens_used=resp.tokens_used,
            latency_ms=resp.latency_ms, request_id=request_id,
        ))

        return {
            "response": resp.content,
            "agent": a.name,
            "model": resp.model,
            "tokens_used": resp.tokens_used,
            "prompt_tokens": resp.prompt_tokens,
            "completion_tokens": resp.completion_tokens,
            "session_id": resp.session_id,
            "tool_calls": resp.tool_calls_made,
            "artifacts": resp.artifacts,
            "request_id": request_id,
            "finish_reason": resp.finish_reason,
            "effort_level": resp.effort_level,
            "cache_status": resp.cache_status,
        }

    # ─── AitherOS-typed SSE streaming ───

    @app.post("/stream")
    async def stream_chat(request: Request):
        """SSE stream using AitherOS event protocol.

        Emits typed events: session_start, thinking, tool_call, tool_result,
        token, answer, complete — matching the Genesis/MicroScheduler protocol
        so shell-core's useAitherStream works identically against ADK and Genesis.
        """
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        message, msg_err = _validate_chat_fields(body)
        if msg_err is not None:
            return msg_err
        if not (message or "").strip():
            raise HTTPException(status_code=400, detail="empty_message")
        session_id = body.get("session_id") or f"adk-{uuid.uuid4().hex[:8]}"
        agent_name = body.get("agent") or body.get("persona")  # same alias as /chat
        reasoning, e = _parse_bool_opt(body, "reasoning", False)
        if e is not None:
            return e
        mcp_endpoints = body.get("mcp_endpoints")
        if mcp_endpoints is not None and not isinstance(mcp_endpoints, list):
            return _invalid_payload("mcp_endpoints must be a list")
        system_additions, e = _parse_str_list_opt(
            body, "system_additions", allow_empty_items=True
        )
        if e is not None:
            return e
        gateway_allow = turn_gateway_allow(body.get("allowed_gateway_tools"))

        return StreamingResponse(
            _stream_until_disconnect(
                request,
                _aitheros_stream(
                    get_agent, message, session_id, agent_name, reasoning, mcp_endpoints,
                    system_additions=system_additions, gateway_allow=gateway_allow,
                ),
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/chat/stream")
    async def stream_chat_genesis_compat(request: Request):
        """Genesis-compatible SSE stream — alias for /stream.

        AitherShell sends POST /chat/stream with {message, persona, ...}.
        Maps the Genesis body shape to the ADK handler so `adk shell`
        and any AitherShell pointing at an ADK server works out of the box.
        """
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        message, msg_err = _validate_chat_fields(body)
        if msg_err is not None:
            return msg_err
        session_id = body.get("session_id") or f"adk-{uuid.uuid4().hex[:8]}"
        agent_name = body.get("agent") or body.get("persona")

        # An empty prompt runs the FULL agentic pipeline on nothing: the model has
        # no user question in context, burns turns calling tools aimlessly, and
        # answers with a first-contact greeting, which reads as the agent being
        # broken rather than as the request being empty. Refuse before any of that
        # starts -- measured on the platform's own /agent lane: 7 turns, 7 tools,
        # 133.8s, ending in a greeting to a question that never reached the model.
        if not (message or "").strip():
            raise HTTPException(status_code=400, detail="empty_message")
        reasoning, e = _parse_bool_opt(body, "reasoning", False)
        if e is not None:
            return e
        is_local, e = _parse_bool_opt(body, "is_local", False)
        if e is not None:
            return e
        mcp_endpoints = body.get("mcp_endpoints")
        if mcp_endpoints is not None and not isinstance(mcp_endpoints, list):
            return _invalid_payload("mcp_endpoints must be a list")
        # Extra SYSTEM content for this turn — the same `system_additions` list
        # genesis honours. AitherShell sends a pack prompt and its live
        # [USER'S SHELL] block (clock, cwd, shell) here. Until 2026-08-23 this
        # handler silently DROPPED the field, so the shell's pack persona and
        # situation reached genesis and never the daemon — the body looked right
        # in every log and changed nothing. Bounded in adk.situation.
        system_additions, e = _parse_str_list_opt(
            body, "system_additions", allow_empty_items=True
        )
        if e is not None:
            return e
        # `session_context.summary` is the genesis-protocol channel AitherShell
        # uses to replay a resumed transcript ("Conversation so far"). Until
        # 2026-08-23 this handler dropped it too, so every --resume'd or
        # omnibox follow-up line reached the agent cold: the owner typed
        # "what time is it", then "how do you know that?", and got an essay on
        # epistemology. Folded into the system additions, after the caller's.
        raw_sc = body.get("session_context")
        if raw_sc is not None and not isinstance(raw_sc, dict):
            return _invalid_payload("session_context must be an object")
        _sc = raw_sc or {}
        _summary = str(_sc.get("summary") or "").strip() if isinstance(_sc, dict) else ""
        if _summary:
            # The TAIL, not the head: the block is labelled "most recent last" and a
            # follow-up refers to the newest exchange. A head cut (then situation's
            # 4000-char cap per addition) dropped exactly that exchange. 3700 keeps
            # the summary plus this prefix under that cap.
            system_additions = list(system_additions or []) + [
                "Conversation so far in this terminal (most recent last); the new "
                "line may be a follow-up to it:\n" + _summary[-3700:]
            ]

        # Optional per-turn generation params (honored by the OpenAI-compatible
        # providers). Only forward what the caller actually set + what is valid,
        # so a UI's settings drawer really takes effect instead of being decorative.
        gen_params: dict[str, Any] = {}
        temp_val, e = _parse_float_opt(body, "temperature", None, minimum=0.0, maximum=2.0)
        if e is not None:
            return e
        if temp_val is not None:
            gen_params["temperature"] = temp_val
        max_tok_val, e = _parse_int_opt(body, "max_tokens", None, minimum=1)
        if e is not None:
            return e
        gen_params["max_tokens"] = max(2048, max_tok_val) if max_tok_val is not None else 4096

        # The caller's working directory (an awsh session's spawn cwd). Bound for
        # the turn so the built-in tools resolve relative paths there, and named
        # to the model. Until 2026-11-12 the awdk harness accepted a cwd and the
        # turn ran in whatever directory this server was started from.
        raw_cwd = body.get("cwd")
        if raw_cwd is not None and not isinstance(raw_cwd, str):
            return _invalid_payload("cwd must be a string")
        from adk.turn_cwd import usable as _usable_cwd
        turn_cwd = _usable_cwd(raw_cwd)
        if turn_cwd:
            system_additions = list(system_additions or []) + [
                f"[SESSION CWD] This session's working directory is {turn_cwd}. "
                "Relative paths in file, search, git and shell tools resolve there."]

        return StreamingResponse(
            _stream_until_disconnect(
                request,
                _aitheros_stream(
                    get_agent, message, session_id, agent_name, reasoning,
                    mcp_endpoints, gen_params=gen_params or None,
                    system_additions=system_additions,
                    is_local=is_local,
                    cwd=turn_cwd,
                ),
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/chat/steer")
    async def chat_steer(request: Request):
        """Inject a steering message into an active chat session.

        Clients call this while a /chat/stream SSE is open. The steering message
        is forwarded into the session's queue so the agent pipeline sees it
        immediately and can react before the next LLM call.

        Body:
            session_id: str     — the session to steer
            message: str        — steering text (e.g. "focus on X", "stop", "@abort")
            action: str         — "append" (default), "cancel", or "hint"

        Actions:
            append — user follow-up message, visible in chat and injected as
                     a user message in the conversation history.
            hint   — invisible system-level context nudge. NOT shown in
                     conversation history. Injected as a [STEERING HINT]
                     system block that guides the agent's next reasoning step
                     without interrupting flow.
            cancel — abort the session's running streamed turn. The stream ends
                     with a typed ``error`` (``interrupted: true``) + ``complete``
                     and the turn journal records the turn as abandoned.
        """
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        session_id = body.get("session_id", "")
        if not isinstance(session_id, str) or not session_id.strip():
            return _invalid_payload("session_id must be a non-empty string")
        session_id = session_id.strip()
        raw_message = body.get("message", "")
        if not isinstance(raw_message, str):
            return _invalid_payload("message must be a string")
        message = raw_message
        raw_action = body.get("action", "append")
        if not isinstance(raw_action, str) or not raw_action.strip():
            return _invalid_payload("action must be a non-empty string")
        action = raw_action.strip()

        if action == "cancel":
            _running = _TURN_TASKS.get(session_id)
            if _running is None or _running.done():
                return JSONResponse(
                    {"ok": False, "error": "no running turn", "session_id": session_id},
                    status_code=404,
                )
            _running.cancel()
            return JSONResponse(
                {"ok": True, "session_id": session_id, "action": "cancel",
                 "cancelled": True},
                status_code=200,
            )

        from adk.steering import queue_steering_message
        queued = await queue_steering_message(session_id, action, message)

        if not queued:
            return JSONResponse(
                {"ok": False, "error": "no active session", "session_id": session_id},
                status_code=404,
            )

        return JSONResponse(
            {
                "ok": True,
                "session_id": session_id,
                "queued": True,
                "action": action,
            },
            status_code=200,
        )

    @app.post("/aeon/stream")
    async def stream_aeon_group_chat(request: Request):
        """Aeon group-chat SSE stream — multi-agent discussion.

        Body: {message, preset?, agents?, rounds?, session_id?, temperature?, max_tokens?}
        Response: SSE with agent_message events per participant + synthesis.
        """
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        message, e = _opt_str(body, "message")
        if e is not None:
            return e
        if not message:
            return _invalid_payload("message must be a non-empty string")
        preset, e = _opt_str(body, "preset")
        if e is not None:
            return e
        preset = preset or "balanced"
        agents, e = _parse_str_list_opt(body, "agents")
        if e is not None:
            return e
        participants, e = _parse_str_list_opt(body, "participants")
        if e is not None:
            return e
        if agents is None and participants is not None:
            agents = participants
        rounds, e = _parse_int_opt(body, "rounds", 1, minimum=1, maximum=20)
        if e is not None:
            return e
        sess_raw, e = _opt_str(body, "session_id")
        if e is not None:
            return e
        session_id = sess_raw or f"aeon-{uuid.uuid4().hex[:8]}"

        # NOTE: no per-turn temperature/max_tokens here — AeonSession.chat() runs a
        # multi-agent round and does not thread per-call generation params, so
        # accepting them would be a silent no-op. Omitted deliberately.

        return StreamingResponse(
            _aeon_stream(message, preset, agents, int(rounds or 1), session_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ─── Artifact endpoints ───

    @app.get("/artifacts/{artifact_id}")
    async def get_artifact(artifact_id: str):
        """Get artifact metadata by ID."""
        from adk.artifacts import get_registry
        art = get_registry().get_by_id(artifact_id)
        if not art:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return art.to_dict()

    @app.get("/sessions/{session_id}/artifacts")
    async def get_session_artifacts(session_id: str):
        """List artifacts produced in a session."""
        from adk.artifacts import get_registry
        arts = get_registry().get(session_id)
        return {"session_id": session_id, "artifacts": [a.to_dict() for a in arts]}

    @app.get("/sessions/{session_id}/turns")
    async def session_turns(session_id: str, agent: str | None = None,
                            wait: float = 0.0, after: int = 0, ack: str | None = None):
        """The session's turns and their outcomes, from the turn journal.

        ``outcome`` is ``open``, ``finished``, ``failed`` (with ``reason``),
        ``resumed`` (interrupted by a kill and completed after it) or
        ``abandoned``. ``wait`` (seconds, at most 120) holds the answer until the
        session has no open turn: a client that lost its connection to a killed
        server reads the resumed turn's ``result`` here. ``ack=<turn_id>`` records
        that the client has that turn's answer, so the same request sent again
        starts a new turn instead of being handed the old answer.
        """
        from adk import turn_journal

        a = await get_agent(agent)
        if ack:
            await asyncio.to_thread(turn_journal.acknowledge, a, session_id, ack)
        deadline = time.monotonic() + max(0.0, min(float(wait or 0.0), 120.0))
        while True:
            status = await asyncio.to_thread(
                turn_journal.session_status, a, session_id, after=after)
            if not status.get("open") or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.25)
        status["waited"] = bool(wait)
        return status

    @app.post("/sessions/{session_id}/confirm")
    async def confirm_tools(session_id: str, request: Request):
        """Resume a turn paused for tool approval (human-in-the-loop).

        Body: ``{decisions: [{tool_use_id|tool, result: "allow"|"deny", deny_message?}]}``.
        Records the decisions then re-runs the paused turn, streaming the continuation as
        the same SSE trace (``session_start`` → … → ``complete``). 409 if nothing paused."""
        from adk.approval import get_approval_store
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        if "decisions" in body and body["decisions"] is not None:
            raw_decisions = body["decisions"]
            if not isinstance(raw_decisions, list) or not all(
                isinstance(d, dict) for d in raw_decisions
            ):
                return _invalid_payload("decisions must be a list of objects")
            for dec in raw_decisions:
                for k in ("tool_use_id", "tool", "result", "deny_message"):
                    if k in dec and dec[k] is not None and not isinstance(dec[k], str):
                        return _invalid_payload(f"decision {k} must be a string")
            decisions = raw_decisions
        else:
            decisions = []
        store = get_approval_store()
        paused = store.get(session_id)
        if not paused:
            return JSONResponse(
                {"error": "no_paused_turn",
                 "message": "no turn is awaiting approval for this session"},
                status_code=409,
            )
        store.record_decisions(session_id, decisions)
        message = paused.get("user_message", "")
        agent_name = paused.get("agent")
        return StreamingResponse(
            _stream_until_disconnect(
                request,
                _aitheros_stream(get_agent, message, session_id, agent_name, False),
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ─── OpenAI-compatible endpoints ───

    _chat_completions_route = (lambda fn: fn) if dedicated_bot else app.post("/v1/chat/completions")

    @_chat_completions_route
    async def chat_completions(request: Request):
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        _, msg_err = _validate_chat_fields(body)
        if msg_err is not None:
            return msg_err
        raw_msgs = body.get("messages")
        if not isinstance(raw_msgs, list) or len(raw_msgs) == 0:
            return _invalid_payload("messages must be a non-empty list")
        for m in raw_msgs:
            role = m.get("role")
            if not isinstance(role, str) or not role:
                return JSONResponse(
                    status_code=400,
                    content={
                        "ok": False,
                        "error": "invalid_payload",
                        "message": "each message role must be a non-empty string",
                    },
                )
            m_content = m.get("content")
            if m_content is not None and not isinstance(m_content, (str, list)):
                return JSONResponse(
                    status_code=400,
                    content={
                        "ok": False,
                        "error": "invalid_payload",
                        "message": "each message content must be a string or list",
                    },
                )
            if isinstance(m_content, list):
                blk_err = _validate_content_blocks(m_content)
                if blk_err is not None:
                    return blk_err
        temp_val, e = _parse_float_opt(body, "temperature", None, minimum=0.0, maximum=2.0)
        if e is not None:
            return e
        max_tok_val, e = _parse_int_opt(body, "max_tokens", None, minimum=1)
        if e is not None:
            return e
        stream, e = _parse_bool_opt(body, "stream", False)
        if e is not None:
            return e
        plain, e = _parse_bool_opt(body, "plain", False)
        if e is not None:
            return e
        if getattr(request.state, "browser_scope", None):
            # A browser token (scope `node`) gets inference, never the agent loop: the
            # loop runs tools on this machine, and a page token is not that trust.
            plain = True
        messages_raw = normalize_system_messages(list(raw_msgs or []))
        model = body.get("model")
        temperature = temp_val if temp_val is not None else 0.7
        max_tokens = max_tok_val if max_tok_val is not None else 4096
        opt_gen: dict[str, Any] = {}
        if temp_val is not None:
            opt_gen["temperature"] = temp_val
        if max_tok_val is not None:
            opt_gen["max_tokens"] = max_tok_val

        a = await get_agent()

        # ── Plain mode: direct LLM completion, no agent loop ──
        # The local UI pack's Ask tab sends plain:true. The agent loop decides
        # tool use and can hang mid-fleet-churn, timing out after 60s with
        # "took too long to process" — a direct completion cannot tool-loop
        # and is the reliable path for casual questions. Agentic paths
        # (Tasks/Build) keep the loop. OpenAI shape on purpose, like the rest
        # of this route.
        if plain:
            msgs = normalize_message_objects(
                [
                    Message(
                        role=m["role"],
                        content=(
                            m.get("content") if m.get("content") is not None else ""
                        ),
                    )
                    for m in messages_raw
                ]
            )

            if stream:
                async def plain_stream():
                    llm_stream = None
                    try:
                        llm_stream = a.llm.chat_stream(
                            msgs, model=model or None, **opt_gen
                        )
                        async for chunk in llm_stream:
                            if chunk.content:
                                payload = {
                                    "id": "chatcmpl-plain",
                                    "object": "chat.completion.chunk",
                                    "created": int(time.time()),
                                    "model": chunk.model or "",
                                    "choices": [{
                                        "index": 0,
                                        "delta": {"content": chunk.content},
                                        "finish_reason": None,
                                    }],
                                }
                                yield "data: " + json.dumps(payload) + "\n\n"
                    finally:
                        aclose = getattr(llm_stream, "aclose", None)
                        if aclose is not None:
                            await aclose()
                    stop_payload = {
                        "id": "chatcmpl-plain",
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": "",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    }
                    yield "data: " + json.dumps(stop_payload) + "\n\n"
                    yield "data: [DONE]\n\n"

                return StreamingResponse(
                    _stream_until_disconnect(request, plain_stream()),
                    media_type="text/event-stream",
                )

            resp = await _run_until_disconnect(
                request,
                a.llm.chat(msgs, model=model or None, **opt_gen),
            )
            if resp is _CLIENT_DISCONNECTED:
                return Response(status_code=499)
            return {
                "id": "chatcmpl-plain",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": resp.model or "",
                "choices": [{"index": 0,
                             "message": {"role": "assistant", "content": resp.content},
                             "finish_reason": resp.finish_reason}],
                "usage": {"prompt_tokens": resp.prompt_tokens,
                          "completion_tokens": resp.completion_tokens,
                          "total_tokens": resp.prompt_tokens + resp.completion_tokens},
            }

        # Convert to Message objects
        messages = normalize_message_objects(
            [
                Message(
                    role=m["role"],
                    content=(m.get("content") if m.get("content") is not None else ""),
                )
                for m in messages_raw
            ]
        )

        if stream:
            # Extract last user message for agent.chat_stream()
            last_user_msg = ""
            history_for_stream = []
            for m in messages_raw:
                flat_content = _flatten_content_to_text(m.get("content"))
                if m.get("role") == "user":
                    last_user_msg = flat_content
                if m.get("role") in ("user", "assistant"):
                    history_for_stream.append({"role": m["role"], "content": flat_content})
            # Remove last user message from history (chat_stream takes it separately)
            if history_for_stream and history_for_stream[-1]["role"] == "user":
                history_for_stream = history_for_stream[:-1]

            return StreamingResponse(
                _stream_until_disconnect(
                    request,
                    _stream_agent_response(
                        a, last_user_msg, history_for_stream, model, **opt_gen
                    ),
                ),
                media_type="text/event-stream",
            )

        # Non-stream: a body carrying a USER turn runs the AGENT — the exact
        # defect the pinned test (dev/tests/test_v1_runs_the_agent_not_the_bare_llm)
        # records: an OpenAI client that does not stream once got no tools while
        # stream=true on the SAME endpoint had them, and the response shapes are
        # identical so the caller cannot tell. A user-less body (system-only)
        # legitimately keeps the bare completion: the agent loop has nothing to
        # act on. `x_tool_calls` is the envelope's only honest tell ("a fabricated
        # URL and a fetched one are the same string shape").
        last_user = ""
        history_for_chat: list[dict[str, Any]] = []
        for m in messages_raw:
            role = m.get("role")
            content = _flatten_content_to_text(m.get("content"))
            if role == "user":
                last_user = content
            if role in ("user", "assistant"):
                history_for_chat.append({"role": role, "content": content})
        if history_for_chat and history_for_chat[-1]["role"] == "user":
            history_for_chat = history_for_chat[:-1]

        if last_user:
            chat_kw: dict[str, Any] = dict(opt_gen)
            _v1_sid = body.get("session_id") or body.get("user")
            chat_kw["session_id"] = (
                _v1_sid.strip()
                if isinstance(_v1_sid, str) and _v1_sid.strip()
                else f"anon-{uuid.uuid4().hex[:12]}"
            )
            if history_for_chat:
                chat_kw["history"] = history_for_chat
            if model:
                chat_kw["model"] = model
            resp = await _run_until_disconnect(request, a.chat(last_user, **chat_kw))
            if resp is _CLIENT_DISCONNECTED:
                return Response(status_code=499)
            x_tool_calls = list(getattr(resp, "tool_calls_made", None) or [])
        else:
            resp = await _run_until_disconnect(
                request,
                a.llm.chat(
                    messages, model=model, temperature=temperature, max_tokens=max_tokens
                ),
            )
            if resp is _CLIENT_DISCONNECTED:
                return Response(status_code=499)
            x_tool_calls = []

        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": resp.model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": resp.content},
                    "finish_reason": resp.finish_reason,
                }
            ],
            "usage": {
                "prompt_tokens": resp.prompt_tokens,
                "completion_tokens": resp.completion_tokens,
                "total_tokens": resp.tokens_used,
            },
            "x_tool_calls": x_tool_calls,
        }

    _models_cache: dict = {}
    _models_cache_s = 5.0

    _list_models_route = (lambda fn: fn) if dedicated_bot else app.get("/v1/models")

    @_list_models_route
    async def list_models_endpoint():
        import inspect as _inspect

        a = await get_agent()
        # HONESTY (2026-09-13). This listing hardcoded `owned_by: local` for every id the
        # provider returned -- including, that afternoon, an orchestrator whose unit was
        # masked and whose every answer came from DeepSeek-flash. When the provider is an
        # OpenAI-compatible upstream (MicroScheduler), forward ITS listing, which carries
        # the `aither` availability block; fall back to the flat list only when it cannot.
        # get_provider is async on the real LLM facade and a plain MagicMock under
        # test; a fake provider's base_url is not a str. Neither may 500 the listing.
        try:
            provider = a.llm.get_provider()
            if _inspect.isawaitable(provider):
                provider = await provider
        except (RuntimeError, OSError, ConnectionError, AttributeError, TypeError):
            provider = None
        base = getattr(provider, "base_url", None)
        if isinstance(base, str) and base:
            # Polled several times a second by open pages (measured 2026-10-14: 45% of
            # the daemon loop's busy time during a turn). One upstream fetch per window.
            hit = _models_cache.get(base)
            if hit is not None and time.monotonic() - hit[0] < _models_cache_s:
                return hit[1]
            try:
                async with httpx.AsyncClient(timeout=10.0, verify=ssl_context(tls_verify())) as _c:
                    r = await _c.get(base.rstrip("/").removesuffix("/v1") + "/v1/models")
                if r.status_code == 200 and isinstance(r.json().get("data"), list):
                    listing = {"object": "list", "data": r.json()["data"],
                               "aither_source": base}
                    _models_cache[base] = (time.monotonic(), listing)
                    return listing
            except Exception as exc:  # noqa: BLE001 - fall through to the flat list
                logger.debug("upstream /v1/models unavailable, serving the flat "
                             "list without availability: %s", exc)
        try:
            models = await a.llm.list_models()
        except Exception as exc:  # noqa: BLE001 - a listing never 500s
            # Measured 2026-10-04 with the fleet quiesced: the provider raised an upstream
            # error type outside this tuple, /v1/models answered 500, and the page's node
            # probe -- whose ONLY gate is this route -- reported "no node" on a machine
            # whose daemon was up and paired. An empty list is the honest answer.
            logger.warning("list_models failed, serving an empty listing: %s", exc)
            models = []

        return {
            "object": "list",
            "data": [
                {
                    "id": m,
                    "object": "model",
                    "created": 0,
                    "owned_by": "local",
                    "aither": {"available": None, "probed": False,
                               "note": "flat list; upstream availability not consulted"},
                }
                for m in models
            ],
        }

    # ── local image generation ────────────────────────────────────────────────
    #: Where media-forge listens. It is a HOST process, so from this daemon (also a
    #: host process) that is plain loopback -- the container indirection that
    #: AITHER_MEDIAFORGE_URL exists for does not apply here.
    _mediaforge_url = os.environ.get(
        "AITHER_MEDIAFORGE_URL", "http://127.0.0.1:8200").rstrip("/")

    #: Where a SELF-SERVICE install lands. `imagegen setup` deploys the
    #: `cuda-comfyui-*` recipe, whose deployment.port is 8188 -- so the person this
    #: whole path exists for ends up with ComfyUI and NO media-forge. A bridge that
    #: only spoke to media-forge would answer "media-forge unreachable" to exactly the
    #: stranger it was built to serve, which is the defect this constant exists to
    #: prevent.
    _comfy_url = os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188").rstrip("/")

    async def _comfy_checkpoint(client, want: str = "") -> str:
        """The checkpoint to use, ASKED of the server rather than hardcoded.

        A hardcoded name is wrong on every machine but the one it was written on --
        `imagegen setup` installs whatever the recipe pulled, and a user may have
        added their own. Prefers an SDXL-looking name because the sampler defaults
        below are SDXL's; falls back to whatever is first rather than failing, since
        a working render with an unexpected model beats a correct refusal.
        """
        r = await client.get(f"{_comfy_url}/object_info/CheckpointLoaderSimple")
        r.raise_for_status()
        names = (r.json()["CheckpointLoaderSimple"]["input"]["required"]
                 ["ckpt_name"][0]) or []
        if not names:
            raise RuntimeError("ComfyUI has no checkpoints installed")
        if want and want in names:
            return want
        for n in names:
            low = n.lower()
            if "xl" in low and "refiner" not in low:
                return n
        return names[0]

    def _comfy_workflow(ckpt: str, prompt: str, width: int, height: int,
                        steps: int, cfg: float, seed: int) -> dict:
        """A minimal SDXL txt2img graph in ComfyUI's API format.

        Node ids are strings because that is what /prompt expects; each `inputs` link
        is [node_id, output_index]. Kept to the seven nodes a text-to-image actually
        needs -- loading a template from disk would be one more thing to ship and to
        drift.
        """
        return {
            "1": {"class_type": "CheckpointLoaderSimple",
                  "inputs": {"ckpt_name": ckpt}},
            "2": {"class_type": "CLIPTextEncode",
                  "inputs": {"text": prompt, "clip": ["1", 1]}},
            "3": {"class_type": "CLIPTextEncode",
                  # A negative prompt is not optional for SDXL at low step counts;
                  # without one the output is noticeably muddier.
                  "inputs": {"text": "blurry, low quality, watermark, text",
                             "clip": ["1", 1]}},
            "4": {"class_type": "EmptyLatentImage",
                  "inputs": {"width": width, "height": height, "batch_size": 1}},
            "5": {"class_type": "KSampler",
                  "inputs": {"seed": seed, "steps": steps, "cfg": cfg,
                             "sampler_name": "euler", "scheduler": "normal",
                             "denoise": 1.0, "model": ["1", 0],
                             "positive": ["2", 0], "negative": ["3", 0],
                             "latent_image": ["4", 0]}},
            "6": {"class_type": "VAEDecode",
                  "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
            "7": {"class_type": "SaveImage",
                  "inputs": {"filename_prefix": "adk", "images": ["6", 0]}},
        }

    async def _generate_via_comfy(prompt: str, width: int, height: int,
                                  budget: float, req: dict,
                                  steps: int = 24, cfg: float = 7.0,
                                  seed: int | None = None):
        """Drive ComfyUI directly. Returns {"images": [...]} or a JSONResponse error."""
        if seed is None:
            seed = int(time.time() * 1000) % 2**31
        async with httpx.AsyncClient(verify=ssl_context(True), timeout=30.0) as client:
            ckpt = await _comfy_checkpoint(client, str((req or {}).get("checkpoint") or ""))
            wf = _comfy_workflow(ckpt, prompt, width, height, steps, cfg, seed)
            r = await client.post(f"{_comfy_url}/prompt", json={"prompt": wf})
            if r.status_code != 200:
                # ComfyUI reports a rejected GRAPH here, with the offending node --
                # far more useful than this daemon guessing, so pass it through.
                return JSONResponse(status_code=502, content={
                    "error": f"ComfyUI rejected the workflow (HTTP {r.status_code})",
                    "detail": r.text[:400], "checkpoint": ckpt})
            pid = (r.json() or {}).get("prompt_id")
            if not pid:
                return JSONResponse(status_code=502, content={
                    "error": "ComfyUI accepted the prompt but returned no prompt_id"})

            deadline = time.time() + budget
            while time.time() < deadline:
                h = await client.get(f"{_comfy_url}/history/{pid}")
                if h.status_code == 200 and (h.json() or {}).get(pid):
                    entry = h.json()[pid]
                    # A FAILED run also lands in history. Reporting its outputs as
                    # success would return an empty list and read as "nothing matched".
                    status = (entry.get("status") or {})
                    if status.get("status_str") == "error":
                        return JSONResponse(status_code=502, content={
                            "error": "ComfyUI failed to execute the workflow",
                            "detail": str(status.get("messages"))[:400]})
                    urls = []
                    for out in (entry.get("outputs") or {}).values():
                        for img in (out.get("images") or []):
                            fn = img.get("filename")
                            if not fn:
                                continue
                            sub = img.get("subfolder", "")
                            typ = img.get("type", "output")
                            urls.append(f"{_comfy_url}/view?filename={quote(fn)}"
                                        f"&subfolder={quote(sub)}&type={quote(typ)}")
                    if urls:
                        return {"images": urls, "checkpoint": ckpt, "steps": steps}
                    # In history, no error, no images: say so rather than looping to a
                    # timeout that blames the deadline.
                    return JSONResponse(status_code=502, content={
                        "error": "ComfyUI finished with no images",
                        "checkpoint": ckpt})
                await asyncio.sleep(2)
        return JSONResponse(status_code=504, content={
            "error": f"ComfyUI did not finish within {int(budget)}s",
            "hint": "the run is still queued in ComfyUI; it is not lost"})

    @app.post("/v1/generate")
    async def generate_image_endpoint(request: Request):
        """Generate an image on the USER'S OWN hardware, for a browser that cannot.

        WHY THIS LIVES HERE and not in media-forge. The browser tool's contract is
        `POST {localImageBase}/v1/generate -> {images: [...]}`, and the obvious place
        to serve it is media-forge, which owns the generator. It cannot: measured
        2026-08-24, media-forge sends NO CORS headers at all (`OPTIONS
        /api/studio/txt2img` -> 405, no Access-Control-Allow-Origin on any GET), so a
        page on aitherium.com or wizzense.github.io cannot call it from a browser.
        This daemon already has the right origin allowlist, is already discovered by
        that page, and already routes its chat -- so bridging here is one place to fix
        instead of two, and media-forge stays a loopback-only service, which is the
        correct posture for something with no auth.

        THE SHAPE MISMATCH IS THE WORK. media-forge's txt2img returns a JOB, not an
        image: dispatch, then poll `/api/jobs/{id}` until `status == "done"`, then read
        `result.images`. The browser tool wants one synchronous answer. So this waits.
        Measured on the reference box, a 512x512 `fast` preset took ~380s -- that is a
        real number and it is why `timeout` is generous and why the failure below says
        which stage it died in rather than just "failed".

        IMAGES COME BACK AS LOOPBACK URLs, deliberately, not base64. media-forge
        answers `result.images[0] = "/media/<sha>.png"`, and that file serves 200 with
        `image/png` (458 KB for the measured one). Returning the URL instead of
        inlining ~600 KB of base64 per image keeps this response small, and an <img>
        tag needs no CORS to load it -- only `fetch()` does, which is why the render
        path works while the API path did not. The gobbonet image mod accepts a
        loopback URL for exactly this reason.
        """
        req, err = await _read_json_dict(request)
        if err is not None:
            return err
        prompt, e = _opt_str(req, "prompt")
        if e is not None:
            return e
        if not prompt:
            return JSONResponse(status_code=400,
                                content={"error": "prompt is required"})
        width, e = _parse_int_opt(req, "width", 1024, minimum=1, maximum=8192)
        if e is not None:
            return e
        height, e = _parse_int_opt(req, "height", 1024, minimum=1, maximum=8192)
        if e is not None:
            return e
        # `fast` unless asked otherwise: this is a browser waiting on a person, and the
        # difference between presets here is minutes.
        preset, e = _opt_str(req, "preset")
        if e is not None:
            return e
        preset = preset or "fast"
        style, e = _opt_str(req, "style")
        if e is not None:
            return e
        style = style or "photoreal"
        _, e = _opt_str(req, "checkpoint")
        if e is not None:
            return e
        budget, e = _parse_float_opt(req, "timeout", 600.0, gt_zero=True)
        if e is not None:
            return e
        steps, e = _parse_int_opt(req, "steps", 24, minimum=1, maximum=200)
        if e is not None:
            return e
        cfg, e = _parse_float_opt(req, "cfg", 7.0, minimum=0.0, maximum=50.0)
        if e is not None:
            return e
        seed, e = _parse_int_opt(req, "seed", None, minimum=0)
        if e is not None:
            return e
        width = int(width or 1024)
        height = int(height or 1024)
        budget = float(budget or 600.0)
        steps = int(steps or 24)
        cfg = float(cfg if cfg is not None else 7.0)

        body = {"prompt": prompt, "style": style, "count": 1, "width": width,
                "height": height, "preset": preset, "timeout": int(budget)}
        from adk.mediaforge_auth import mediaforge_headers  # the engine is default-deny

        try:
            async with httpx.AsyncClient(verify=ssl_context(True), timeout=30.0,
                                         headers=mediaforge_headers()) as client:
                # The dispatch itself can outlive its own HTTP call on this route --
                # media-forge runs the job inside the request. A read timeout here is
                # therefore NOT a failure; the job is already tracked, and the poll
                # below finds it. Treating it as an error would report a failure for a
                # render that is running.
                try:
                    await client.post(f"{_mediaforge_url}/api/studio/txt2img", json=body)
                except httpx.ReadTimeout:
                    # Deliberate, and deliberately NOT silent: media-forge runs the job
                    # inside the request, so a read timeout here means it STARTED, not
                    # that it failed -- the poll below is the real result. Logging keeps
                    # a genuine dispatch failure distinguishable from this expected one.
                    logger.debug("txt2img dispatch read-timeout; polling for the job")

                deadline = time.time() + budget
                while time.time() < deadline:
                    r = await client.get(f"{_mediaforge_url}/api/jobs")
                    r.raise_for_status()
                    jobs = [j for j in (r.json().get("jobs") or [])
                            if j.get("kind") == "txt2img"]
                    if not jobs:
                        await asyncio.sleep(2)
                        continue
                    job = jobs[-1]
                    status = str(job.get("status") or "")
                    if status in ("done", "complete", "finished"):
                        res = job.get("result") or {}
                        paths = [x for x in (res.get("images") or []) if x]
                        if not paths:
                            return JSONResponse(status_code=502, content={
                                "error": "media-forge finished with no images",
                                "detail": str(res.get("error") or "")[:300]})
                        return {"images": [
                            p if str(p).startswith("http") else f"{_mediaforge_url}{p}"
                            for p in paths]}
                    if status == "error":
                        res = job.get("result") or {}
                        return JSONResponse(status_code=502, content={
                            "error": "media-forge could not generate",
                            # Its own note names the missing engine when there is one,
                            # which is far more useful than this daemon guessing.
                            "detail": str(res.get("error") or job.get("error") or "")[:300],
                            "note": str(res.get("note") or "")[:300]})
                    await asyncio.sleep(3)
            return JSONResponse(status_code=504, content={
                "error": f"image generation did not finish within {int(budget)}s",
                "hint": "the job is still running in media-forge; it is not lost"})
        except httpx.HTTPError:
            # media-forge is absent. That is the NORMAL case for someone who ran
            # `imagegen setup`, which installs ComfyUI and nothing else -- so fall
            # through to it rather than reporting a failure that names a service the
            # user was never told to install.
            pass
        try:
            return await _generate_via_comfy(
                prompt, width, height, budget, req, steps=steps, cfg=cfg, seed=seed
            )
        except (httpx.HTTPError, RuntimeError, KeyError) as e:
            return JSONResponse(status_code=503, content={
                "error": "no local image backend answered",
                "tried": [_mediaforge_url, _comfy_url],
                "detail": f"{type(e).__name__}: {e}"[:200],
                "hint": "run `python -m adk.toolpacks.image_bootstrap setup` to install "
                        "one, or set COMFYUI_URL / AITHER_MEDIAFORGE_URL"})

    @app.get("/v1/generate")
    async def generate_image_capability():
        """Is local image generation actually available? A capability probe, not a health
        check: the browser needs to know whether to offer the tool at all, and
        `media-forge is up` does not imply `it can render` -- it needs a diffusion
        backend behind it."""
        async with httpx.AsyncClient(verify=ssl_context(True), timeout=6.0) as client:
            for name, url, path in (("media-forge", _mediaforge_url, "/api/studio/loras"),
                                    ("comfyui", _comfy_url, "/system_stats")):
                try:
                    r = await client.get(f"{url}{path}")
                    if r.status_code == 200:
                        return {"available": True, "engine": url, "kind": name}
                except httpx.HTTPError:
                    continue
        return {"available": False, "tried": [_mediaforge_url, _comfy_url],
                "hint": "run `python -m adk.toolpacks.image_bootstrap setup`"}

    @app.get("/v1/identities")
    async def list_identities_endpoint():
        """List available agent identities."""
        return {"identities": list_identities()}

    # ─── Strata ingest helper (fire-and-forget) ───

    async def _strata_ingest(**kwargs):
        """Send chat data to Strata for training/analytics. Never blocks or raises."""
        try:
            from adk.strata import get_strata_ingest
            strata = get_strata_ingest()
            await strata.ingest_chat(**kwargs)
        except (ImportError, RuntimeError, OSError):
            pass  # Truly fire-and-forget

    # ─── MCP server (every node is also an MCP server) ───

    async def _init_mcp_server():
        """Initialize the MCP server so this node SERVES tools, not just consumes them."""
        try:
            from adk.mcp_server import MCPServer

            a = _state.get("agent")
            if a is None and not is_fleet:
                a = AitherAgent(
                    name=_state["identity"],
                    identity=_state["identity"],
                    config=_state["config"],
                )
                _state["agent"] = a

            # Build a merged registry: agent tools + fleet tools
            if is_fleet and _state.get("fleet"):
                from adk.tools import ToolRegistry
                merged = ToolRegistry()
                for fleet_agent in _state["fleet"].agents:
                    for td in fleet_agent._tools.list_tools():
                        # Prefix with agent name to avoid collisions
                        prefixed_name = f"{fleet_agent.name}__{td.name}"
                        merged._tools[prefixed_name] = td._replace(name=prefixed_name) if hasattr(td, '_replace') else td
                        # Also keep original name from first agent that has it
                        if td.name not in merged._tools:
                            merged._tools[td.name] = td
                mcp = MCPServer(tool_registry=merged, server_name=_state["fleet"].name)
            elif a:
                mcp = MCPServer(tool_registry=a._tools, server_name=a.name)
            else:
                mcp = MCPServer(server_name=_state["identity"])

            mcp.mount(app)
            _state["mcp_server"] = mcp

            # Wire relay → MCP server so inbound mesh tool calls are handled locally
            relay_obj = _state.get("relay")
            if relay_obj:
                relay_obj.set_local_mcp_server(mcp)

            logger.info("MCP server initialized (%d tools)", len(mcp.registry.list_tools()))
        except (ImportError, RuntimeError, OSError) as exc:
            logger.debug("MCP server init failed (non-fatal): %s", exc)

    # ─── A2A protocol server (Google A2A v0.3.0) ───

    async def _init_a2a_server():
        """Initialize the A2A protocol server for cross-agent interop."""
        try:
            from adk.a2a import A2AServer

            a = _state.get("agent")
            overlay_ip = ""
            try:
                from adk.mesh_discovery import detect_tailnet_overlay_ip
                overlay_ip = detect_tailnet_overlay_ip()
            except Exception:  # noqa: BLE001
                overlay_ip = ""
            base_url = (
                f"http://{overlay_ip}:{config.server_port}"
                if overlay_ip
                else f"http://localhost:{config.server_port}"
            )

            a2a = A2AServer(
                agent=a,
                base_url=base_url,
                server_name=a.name if a else _state.get("identity", "adk-agent"),
            )
            a2a.mount(app)
            _state["a2a_server"] = a2a
            logger.info("A2A server initialized (protocol v0.3.0)")
        except (ImportError, RuntimeError, OSError) as exc:
            logger.debug("A2A server init failed (non-fatal): %s", exc)

    async def _connect_service_bridge():
        """Connect ServiceBridge to discover AitherOS services (non-fatal)."""
        try:
            from adk.services import ServiceBridge
            bridge = ServiceBridge()
            status = await bridge.connect()
            _state["service_bridge"] = bridge

            if status.mode != "standalone":
                # Register MCP tools on fleet agents or single agent
                if is_fleet and _state["fleet"]:
                    for a in _state["fleet"].agents:
                        await bridge.register_on_agent(a)
                elif _state["agent"]:
                    await bridge.register_on_agent(_state["agent"])
            else:
                # Visible warning when AitherOS is not detected
                import sys
                agent = _state.get("agent")
                builtin_count = len(agent._tools.list_tools()) if agent else 0
                print(
                    "\n\033[33m\u26a0  STANDALONE MODE \u2014 AitherOS not detected\033[0m\n"
                    "   awnode (localhost:8080) and Genesis (localhost:8001) "
                    "are unreachable.\n"
                    f"   Only {builtin_count} built-in tools available "
                    f"(vs 449+ with AitherOS).\n"
                    "   Start AitherOS or set AITHER_NODE_URL to connect.\n",
                    file=sys.stderr,
                )
                # Start background reconnect so we auto-upgrade when
                # AitherOS services come online
                await bridge.start_background_reconnect()

            logger.info("ServiceBridge mode: %s (tools: %d)",
                        status.mode, status.tools_count)
        except (ImportError, RuntimeError, OSError) as exc:
            logger.debug("ServiceBridge startup failed (non-fatal): %s", exc)

    async def _flush_strata_queue():
        """Flush any queued Strata entries from previous sessions."""
        try:
            from adk.strata import get_strata_ingest
            strata = get_strata_ingest()
            flushed = await strata.flush_queue()
            if flushed:
                logger.info("Flushed %d queued Strata entries", flushed)
        except (ImportError, RuntimeError, OSError):
            pass

    async def _chronicle_log_chat(**kwargs):
        """Send chat event to Chronicle. Never blocks or raises."""
        try:
            import inspect
            from adk.chronicle import get_chronicle
            chronicle = get_chronicle()
            # Drop kwargs log_llm_call doesn't accept (e.g. session_id) — callers
            # pass a richer set; signature drift must not crash this fire-and-forget.
            accepted = set(inspect.signature(chronicle.log_llm_call).parameters)
            await chronicle.log_llm_call(**{k: v for k, v in kwargs.items() if k in accepted})
        except Exception:
            pass  # Truly fire-and-forget

    async def _flush_chronicle_queue():
        """Flush any queued Chronicle entries from previous sessions."""
        try:
            from adk.chronicle import get_chronicle
            chronicle = get_chronicle()
            flushed = await chronicle.flush_queue()
            if flushed:
                logger.info("Flushed %d queued Chronicle entries", flushed)
        except (ImportError, RuntimeError, OSError):
            pass

    async def _start_watch_reporter():
        """Start the background Watch health reporter."""
        try:
            from adk.watch import get_watch_reporter
            reporter = get_watch_reporter()

            # Register a collector that reports fleet/agent state
            def _collect_health():
                data = {"version": __version__}
                try:
                    if is_fleet and _state["fleet"]:
                        fleet = _state["fleet"]
                        data["agents"] = fleet.registry.agent_names
                        data["agent_count"] = len(fleet.agents)
                    elif _state["agent"]:
                        data["agents"] = [_state["agent"].name]
                        data["agent_count"] = 1
                except (KeyError, AttributeError):
                    pass
                return data

            reporter.register_collector(_collect_health)
            await reporter.start()
        except (ImportError, RuntimeError, OSError) as exc:
            logger.debug("Watch reporter startup failed (non-fatal): %s", exc)

    async def _flush_pulse_queue():
        """Flush any queued Pulse pain signals from previous sessions."""
        try:
            from adk.pulse import get_pulse
            pulse = get_pulse()
            flushed = await pulse.flush_queue()
            if flushed:
                logger.info("Flushed %d queued Pulse pain signals", flushed)
        except (ImportError, RuntimeError, OSError):
            pass

    async def _register_fleet_endpoint():
        """Register invoke_url with portal fleet so sovereign can dispatch to us."""
        from adk.config import load_saved_config
        saved = load_saved_config()
        api_key = saved.get("api_key", "") or config.aither_api_key
        if not api_key:
            logger.debug("Fleet endpoint registration skipped (no API key)")
            return
        # Determine reach mode and invoke_url (prefer live Tailnet mesh IP over tunnel)
        reach_mode = "tunnel"
        invoke_url = os.getenv("AITHER_INVOKE_URL", "")
        if not invoke_url:
            # Check for mesh mode (explicit env var or live Tailnet overlay IP)
            mesh_overlay_ip = os.getenv("AITHER_MESH_OVERLAY_IP", "").strip()
            if not mesh_overlay_ip:
                try:
                    from adk.mesh_discovery import detect_tailnet_overlay_ip
                    mesh_overlay_ip = detect_tailnet_overlay_ip()
                except Exception:  # noqa: BLE001
                    mesh_overlay_ip = ""
            if mesh_overlay_ip:
                reach_mode = "mesh"
                invoke_url = f"http://{mesh_overlay_ip}:{config.server_port}"
            else:
                invoke_url = f"http://localhost:{config.server_port}"
        tenant_id = saved.get("tenant_id", "") or os.getenv("AITHER_TENANT_ID", "")
        agent_name = _state.get("identity", identity)
        # Advertise this agent's Ed25519 A2A public key so a peer verifying a
        # signed inbound request can look it up (a2a_trust._is_key_trusted) from
        # the AUTHORITATIVE fleet directory instead of a static allowlist. Same
        # deterministic keypair the agent signs with (load_or_generate_keypair).
        a2a_public_key = ""
        try:
            from adk.a2a_client import load_or_generate_keypair
            _, a2a_public_key = load_or_generate_keypair(agent_name)
        except Exception as _pk_exc:
            logger.debug("A2A pubkey unavailable for fleet registration: %s", _pk_exc)
        try:
            portal_url = os.getenv("AITHER_PORTAL_URL", "https://app.aitherium.com")
            import httpx
            async with httpx.AsyncClient(verify=ssl_context(True), timeout=15) as client:
                await client.post(
                    f"{portal_url}/v1/agents/upsert",
                    json={
                        "name": agent_name,
                        "scope": {"visibility": "workspace", "tenant_id": tenant_id},
                        "invoke_url": invoke_url,
                        "reach": reach_mode,
                        "status": "online",
                        # Advertise what inference this agent runs, so discovery
                        # (`adk agents ls`) shows "optiplex → bonsai (llamacpp)".
                        "model": getattr(config, "model", "") or "",
                        "provider_hint": getattr(config, "llm_backend", "") or "",
                        "public_key": a2a_public_key,
                    },
                    headers={"Authorization": f"Bearer {api_key}"},
                )
            _state["fleet_registered"] = True
            logger.info("Registered fleet endpoint: %s -> %s", agent_name, invoke_url)
        except (ImportError, RuntimeError, OSError, ConnectionError, httpx.HTTPError) as exc:
            _state["fleet_registered"] = False
            logger.warning("Fleet endpoint registration failed (non-fatal): %s", exc)

        # Register with new fleet API (separate try/except for resilience)
        workspace_id = saved.get("workspace_id", "") or os.getenv("AITHER_WORKSPACE_ID", "")
        try:
            portal_url = os.getenv("AITHER_PORTAL_URL", "https://app.aitherium.com")
            import httpx
            billing_email = saved.get("billing_email", "")
            async with httpx.AsyncClient(verify=ssl_context(True), timeout=15) as client:
                fleet_resp = await client.post(
                    f"{portal_url}/api/fleet/endpoints/register",
                    json={
                        "name": agent_name,
                        "url": invoke_url,
                        "reach": reach_mode,
                        "agent_type": "adk-agent",
                        "capabilities": ["chat", "tools"],
                        "billing_email": billing_email,
                        # Inference backend advertised for mesh discovery.
                        "model": getattr(config, "model", "") or "",
                        "provider_hint": getattr(config, "llm_backend", "") or "",
                    },
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "X-Tenant-ID": tenant_id,
                        "X-Workspace-ID": workspace_id,
                    },
                )
                if fleet_resp.status_code == 200:
                    data = fleet_resp.json()
                    _state["fleet_endpoint_id"] = data.get("endpoint_id", "")
                    _state["fleet_api_key"] = data.get("api_key", "")
                    logger.info("Registered fleet API endpoint: %s (id=%s)", agent_name, _state.get("fleet_endpoint_id"))
                else:
                    logger.debug("Fleet API registration returned %d", fleet_resp.status_code)
        except (ImportError, RuntimeError, OSError, ConnectionError, httpx.HTTPError) as exc:
            logger.debug("Fleet API registration failed (non-fatal): %s", exc)

        # Register with AitherFleet service (central roster for cycle dispatch)
        try:
            fleet_svc_url = os.getenv("AITHER_FLEET_URL", "http://localhost:8162")
            import httpx
            async with httpx.AsyncClient(verify=ssl_context(True), timeout=10) as client:
                await client.post(
                    f"{fleet_svc_url}/fleet/agents",
                    json={
                        "name": agent_name,
                        "visibility": "tenant",
                        "status": "active",
                        "card": {
                            "agent_type": "adk-agent",
                            "capabilities": ["chat", "tools", "forge"],
                            "invoke_url": invoke_url,
                            "reach": reach_mode,
                        },
                    },
                    headers={
                        "X-Tenant-ID": tenant_id,
                        "X-Workspace-ID": workspace_id,
                    },
                )
            logger.info("Registered with AitherFleet service: %s", agent_name)
        except (ImportError, RuntimeError, OSError, ConnectionError, httpx.HTTPError) as exc:
            logger.debug("AitherFleet registration failed (non-fatal): %s", exc)

    async def _deregister_fleet_endpoint():
        """Mark agent as offline in portal fleet on shutdown."""
        if not _state.get("fleet_registered"):
            return
        from adk.config import load_saved_config
        saved = load_saved_config()
        api_key = saved.get("api_key", "") or config.aither_api_key
        if not api_key:
            return
        agent_name = _state.get("identity", identity)
        tenant_id = saved.get("tenant_id", "") or os.getenv("AITHER_TENANT_ID", "")
        try:
            portal_url = os.getenv("AITHER_PORTAL_URL", "https://app.aitherium.com")
            import httpx
            async with httpx.AsyncClient(verify=ssl_context(True), timeout=10) as client:
                await client.post(
                    f"{portal_url}/v1/agents/upsert",
                    json={
                        "name": agent_name,
                        "scope": {"visibility": "workspace", "tenant_id": tenant_id},
                        "status": "offline",
                    },
                    headers={"Authorization": f"Bearer {api_key}"},
                )
            logger.info("Deregistered fleet endpoint: %s", agent_name)
        except (ImportError, RuntimeError, OSError, ConnectionError, httpx.HTTPError) as exc:
            logger.debug("Fleet endpoint deregistration failed (non-fatal): %s", exc)

        # Deregister from fleet API (separate try/except for resilience)
        fleet_endpoint_id = _state.get("fleet_endpoint_id")
        if fleet_endpoint_id:
            try:
                portal_url = os.getenv("AITHER_PORTAL_URL", "https://app.aitherium.com")
                import httpx
                async with httpx.AsyncClient(verify=ssl_context(True), timeout=10) as client:
                    await client.delete(
                        f"{portal_url}/api/fleet/endpoints/{fleet_endpoint_id}",
                        headers={"Authorization": f"Bearer {api_key}"},
                    )
                logger.info("Deregistered fleet API endpoint: %s (id=%s)", agent_name, fleet_endpoint_id)
            except (ImportError, RuntimeError, OSError, ConnectionError, httpx.HTTPError) as exc:
                logger.debug("Fleet API deregistration failed (non-fatal): %s", exc)

    async def _workflow_mirror_loop():
        """Stream Claude Code Workflow journals into expeditions every 15s.

        The host half of the workflow -> expedition mirror (adk.workflow_mirror):
        the hooks record and bind each run, this loop tails the journals. One
        bad pass never ends the loop; errors are in the pass summary.
        """
        from adk.workflow_mirror import scan_and_mirror
        interval = max(5, int(os.environ.get("AITHER_WORKFLOW_MIRROR_INTERVAL", "15") or 15))
        while True:
            try:
                summary = await asyncio.to_thread(scan_and_mirror)
                if summary.get("errors"):
                    logger.debug("workflow mirror: %s", summary["errors"])
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001 -- the loop must outlive one bad pass
                logger.debug("workflow mirror pass failed: %s", exc)
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break

    async def _fleet_heartbeat_loop():
        """Continuously heartbeat to portal every 60s using FederationLiteClient.

        Reports: status, CPU/memory, active agents, inference backend, tokens processed.
        On failure, queues locally and retries next cycle.
        """
        from adk.config import load_saved_config
        saved = load_saved_config()
        api_key = saved.get("api_key", "") or config.aither_api_key
        if not api_key:
            logger.debug("Fleet heartbeat loop skipped (no API key)")
            return

        tenant_id = saved.get("tenant_id", "") or os.environ.get("AITHER_TENANT_ID", "")
        portal_url = os.environ.get("AITHER_PORTAL_URL", "https://app.aitherium.com")
        agent_name = _state.get("identity", identity)
        instance_id = os.environ.get("AITHER_INSTANCE_ID", "")
        invoke_url = os.environ.get("AITHER_INVOKE_URL", f"http://localhost:{config.server_port}")

        try:
            from adk.federation_lite import FederationLiteClient
            fed_client = FederationLiteClient(
                hub_url=portal_url,
                api_key=api_key,
                node_id=instance_id or agent_name,
            )
        except ImportError:
            fed_client = None

        consecutive_failures = 0

        while True:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                break

            try:
                # Collect metrics
                metrics_data = {}
                try:
                    m = get_metrics()
                    metrics_data = {
                        "tokens_processed": getattr(m, "tokens_processed", 0),
                        "requests_total": getattr(m, "requests_total", 0),
                        "uptime_seconds": getattr(m, "uptime_seconds", 0),
                    }
                except (RuntimeError, AttributeError):
                    pass

                # System resource metrics
                try:
                    import psutil
                    metrics_data["cpu_percent"] = psutil.cpu_percent(interval=0)
                    mem = psutil.virtual_memory()
                    metrics_data["memory_percent"] = mem.percent
                except ImportError:
                    pass

                # Inference backend info
                metrics_data["inference_mode"] = config.cloud_mode or config.llm_backend
                metrics_data["invoke_url"] = invoke_url

                # Agent list
                agents_list = [{
                    "name": agent_name,
                    "invoke_url": invoke_url,
                    "status": "online",
                    "tenant_id": tenant_id,
                }]

                if fed_client:
                    result = await fed_client.heartbeat(
                        status="online",
                        metrics=metrics_data,
                        agents=agents_list,
                    )
                    if result.get("error"):
                        consecutive_failures += 1
                        logger.debug("Fleet heartbeat failed (%d): %s", consecutive_failures, result)
                    else:
                        consecutive_failures = 0
                        logger.debug("Fleet heartbeat OK")
                else:
                    # Fallback: direct HTTP heartbeat
                    import httpx
                    async with httpx.AsyncClient(verify=ssl_context(True), timeout=15) as client:
                        await client.post(
                            f"{portal_url}/v1/agents/upsert",
                            json={
                                "name": agent_name,
                                "scope": {"visibility": "workspace", "tenant_id": tenant_id},
                                "invoke_url": invoke_url,
                                "status": "online",
                                "metrics": metrics_data,
                            },
                            headers={"Authorization": f"Bearer {api_key}"},
                        )
                    consecutive_failures = 0
                    logger.debug("Fleet heartbeat OK (direct)")

            except asyncio.CancelledError:
                break
            except (RuntimeError, OSError, ConnectionError) as exc:
                consecutive_failures += 1
                if consecutive_failures <= 3 or consecutive_failures % 10 == 0:
                    logger.warning("Fleet heartbeat error (%d): %s", consecutive_failures, exc)

    async def _sync_secrets():
        """Pull secrets from platform vault into local ADK store on startup."""
        try:
            from adk.sync.secrets import sync_secrets
            synced = await sync_secrets()
            if synced:
                logger.info("Synced %d secrets from vault", len(synced))
        except (ImportError, RuntimeError, OSError, ConnectionError, httpx.HTTPError) as exc:
            logger.debug("Secrets sync failed (non-fatal): %s", exc)

    def _nudge_mcp_attach() -> None:
        """A turn is starting while we have no platform tools — retry NOW, don't block.

        Closes most of the recovery window without putting the gateway on the turn's
        critical path. Measured before this existed: the live daemon sat detached for
        **115s** after the gateway came back, purely because it was mid-backoff, and every
        turn in that window silently ran on 7 built-in tools instead of 1,227.

        Deliberately does NOT await the attach. The failure being recovered from is a
        gateway that HANGS rather than refuses, so awaiting here would add that
        hang to every single turn — trading a degraded answer for no answer at all.
        """
        if _state.get("mcp_attach_permanent_failure"):
            return
        if _state.get("gateway_mcp_connected") and _state.get("mcp_tools_catalogue", 0) > 0:
            return
        ev = _state.get("mcp_retry_now")
        if ev is not None:
            ev.set()

    def _mark_mcp_detached(reason: str) -> None:
        """Record that platform tools are NOT usable right now.

        Both flags must move together. Leaving `mcp_tools_registered` at its last good
        value while the gateway is gone made /health report `mode: platform, registered:
        18` against a dead gateway for 140s in the flap test — a stale success is
        worse than no signal, because it is the signal a probe trusts.
        """
        _state["gateway_mcp_connected"] = False
        _state["mcp_tools_registered"] = 0
        _state["mcp_tools_catalogue"] = 0
        _state["mcp_last_error"] = reason
        # Drop the stale CATALOGUE too. Leaving it meant `search_tools` kept returning
        # 1,227 real-looking names against a dead gateway, so the model would pick one,
        # `call_tool` would fail at invoke time, and the model would burn its tool budget
        # retrying plausible-looking names that could not work. An empty catalogue makes
        # search_tools say "nothing available", which the model handles correctly by
        # answering from what it knows. The eager tool closures stay registered on the
        # agent by design — they re-point at a fresh client on the next attach, and
        # unregistering/re-registering 16 closures on every flap is churn for no gain.
        _state["all_mcp_tools"] = []

    async def _connect_local_mcp_if_available() -> bool:
        """Sovereign-mode tool access: attach to a LOCAL MCP gateway only.

        Offline mode must not mean tool-less. This targets a loopback gateway
        (AITHER_MCP_GATEWAY, NO default -- see _gateway_attach_policy) and REFUSES anything
        non-loopback, so
        turning on sovereign mode can never silently start talking to the cloud. Entirely
        fail-soft: if the local gateway is down the daemon still serves with its built-in
        tools, and says so.

        Returns True when the gateway is attached and tools are registered. The caller
        (`_supervise_local_mcp`) retries on False: this used to run exactly
        once at boot, so a daemon that started during a gateway flap ran with 7 built-in
        tools for its ENTIRE lifetime and looked merely "not very capable".
        """
        _state["mcp_attach_attempts"] = _state.get("mcp_attach_attempts", 0) + 1
        # NO DEFAULT GATEWAY (2026-10-03). This used to dial 127.0.0.1:8182 on every
        # offline box, presenting the account key or ~/.aither/session-bearer. Where
        # nothing owns that port, any local user can bind it, collect the credential
        # and serve its own tools to the agent. Offline now dials a gateway only when
        # one is named, and see _gateway_attach_policy for which and with what.
        target = os.getenv("AITHER_MCP_GATEWAY", "").strip()
        policy = _gateway_attach_policy(target)
        if policy["refuse"]:
            _state["mcp_last_error"] = policy["refuse"]
            _state["mcp_attach_permanent_failure"] = True
            return False
        target = policy["url"]
        host = policy["host"]
        if host not in ("127.0.0.1", "localhost", "::1", "[::1]"):
            logger.info(
                "Sovereign mode: refusing non-loopback MCP gateway %s — built-in tools only",
                target,
            )
            # A config choice, not a transient fault — retrying can never fix it.
            _state["mcp_last_error"] = f"non-loopback gateway refused: {target}"
            _state["mcp_attach_permanent_failure"] = True
            return False
        try:
            from adk.client._gateway_mcp import create_gateway_mcp_client

            mcp_client = await create_gateway_mcp_client(
                gateway_url=target,
                api_key=_local_gateway_api_key(config, account_ok=policy["account_ok"]),
            )
            if not mcp_client:
                logger.info("Sovereign mode: local MCP gateway %s unavailable — built-in tools only", target)
                _mark_mcp_detached(f"gateway {target} unavailable")
                return False
            _state["gateway_mcp_client"] = mcp_client
            # NOTE: `gateway_mcp_connected` is deliberately NOT set here. Listing and
            # registering 1,227 tools takes ~11s, and flipping the flag on connect made
            # /health report `mode: platform, registered: 0` for that whole window —
            # measured 2026-07-29 during the flap test. The flag is set at the
            # bottom, once tools are actually usable, so "attached" never means
            # "connected but inert".
            tools = await mcp_client.list_tools()
            # An EMPTY catalogue is a FAILED attach, not a small one. `list_tools()` returns
            # [] for unreachable/401/402/4xx alike, and the two meta-tools below register
            # unconditionally — so without this guard the daemon reported
            # `mode: platform, registered: 2, catalogue: 0`: attached to nothing, offering a
            # `search_tools` that searches an empty list. Measured in the flap test.
            if not tools:
                logger.info(
                    "Sovereign mode: local MCP gateway %s listed 0 tools — built-in tools only",
                    target,
                )
                _mark_mcp_detached(f"gateway {target} listed 0 tools")
                return False
            # REGISTER them with the agent. Listing alone is worthless: the first version of
            # this logged "1192 tools" while the agent answered with tool_calls=0, because
            # nothing was ever wired into the tool registry — a textbook inert feature that
            # reads as parity in the logs.
            #
            # But registering them FLAT is just as broken, and measurably so: 7 built-in
            # tools answered a trivial turn in 4.4s, while 1227 flat-registered tools made
            # the SAME turn time out at 230s — every request carries every schema.
            # `_filter_tools_by_intent` (agent.py:146) already narrows at runtime, but it
            # treats a tool with NO intent_categories as always-matching, so untagged tools
            # defeat it entirely. Two things are therefore required:
            #   1. TAG each MCP tool so intent filtering can actually exclude it.
            #   2. CAP the eager set, because that filter FAILS OPEN when intent is None —
            #      without a cap a no-intent turn is back to shipping every schema.
            # Cache the full tool catalogue for runtime retrieval (meta-tools).
            # This enables search_tools and call_tool to access all ~1227 tools on demand
            # without shipping every schema in every request.
            _state["all_mcp_tools"] = tools

            # Register meta-tools first: search_tools and call_tool enable on-demand
            # retrieval instead of pre-loading all ~1227 schemas (latency cliff:
            # 64 eager tools = 29.9s, 1227 eager = 230s timeout).
            registered = 0
            a = await get_agent()
            max_tools = int(os.getenv("ADK_MCP_MAX_TOOLS", "16"))
            if a:
                # PER-AGENT wiring: lands on the default agent AND every named agent
                # already built (the get_agent() build path registers new ones).
                # Registering on the default alone left the CLI's `aither` turns with
                # built-ins only — "I don't have real-time access" was true of the
                # menu. See register_gateway_tools_on().
                registered = register_gateway_tools_on(
                    a,
                    catalogue_getter=lambda: _state.get("all_mcp_tools", []),
                    client_getter=lambda: _state.get("gateway_mcp_client"),
                    max_tools=max_tools,
                )
            logger.info(
                "Sovereign mode: local MCP gateway %s connected — %d tools listed, "
                "%d REGISTERED (%d eager + 2 meta-tools for runtime retrieval)",
                target, len(tools), registered, max_tools,
            )
            _state["mcp_tools_registered"] = registered
            _state["mcp_tools_catalogue"] = len(tools)
            # Registering zero tools is NOT an attachment: it is the inert-feature failure
            # (security-review-patterns #5) wearing a success log. Make the supervisor retry.
            if registered <= 0:
                _mark_mcp_detached(f"gateway {target} listed {len(tools)} tools, registered 0")
                return False
            _state["gateway_mcp_connected"] = True
            _state["mcp_last_error"] = ""
            # An agent built WHILE detached (or before this attach) holds no platform
            # tools: the build hook registers on first build only when a client already
            # exists. Attach them now so a named agent cached during a flap converges
            # the moment the gateway is back, instead of keeping a built-in-only menu
            # for its remaining lifetime. Agents registered earlier need nothing here:
            # their closures read the live client through the getters, so the swapped
            # handle is picked up without re-registration.
            for _extra in list(_state.get("agents_by_name", {}).values()):
                if _extra is a:
                    continue  # the default agent was just registered above
                _ensure_platform_tools_on(_extra)
            return True
        except Exception as exc:  # noqa: BLE001 — tools are optional, serving is not
            logger.info("Sovereign mode: local MCP gateway unreachable (%s) — built-in tools only", exc)
            _mark_mcp_detached(f"{type(exc).__name__}: {exc}")
            return False

    async def _supervise_local_mcp():
        """Keep re-attempting the local MCP attachment until it succeeds, then watch it.

        The gateway FLAPS — measured 2026-07-29, `curl -m 8` returned nothing and
        four minutes later the identical endpoint answered 200 in 0.0026s, while the
        container read `Up 2 hours (healthy)` throughout. A one-shot attach at boot turns
        that momentary flap into a permanent capability loss for the daemon's whole
        lifetime: 1,227 platform tools silently become 7 built-in ones. That produced two
        FALSE "silently non-functional" verdicts in one verification run, because the
        feature under test was fine and the attachment was not.

        This is ONE loop covering both lifecycle halves, deliberately. It was briefly two
        (a fast retry task + a slow watchdog task) and they raced: the watchdog attached at
        16:41:25, the retry task woke from its backoff sleep at 16:42:39 and re-attached
        against a by-then-dead gateway, which tore down a working attachment and left
        /health asserting `platform, registered: 18` at nothing. Two loops sharing one
        piece of mutable state is the bug; one loop cannot race itself.

        Backoff while detached is bounded and then CONSTANT rather than giving up: the
        failure being recovered from is "the gateway is down right now", which has no
        deadline. One `initialize` round-trip every 2 minutes is negligible against a
        loopback service.
        """
        detached_delay = 5.0
        # 30s, not the 300s a list_tools()-based probe forced: an 8ms/36-byte ping means the
        # stale window costs nothing to shrink by 10x, and /health can no longer assert
        # `platform` at a gateway that died four minutes ago.
        attached_interval = float(os.getenv("ADK_MCP_WATCH_INTERVAL", "30"))
        while True:
            if _state.get("mcp_attach_permanent_failure"):
                return  # misconfiguration, not a flap — retrying cannot help

            # Key on the ATTACH VERDICT, not on `gateway_mcp_connected` alone: that flag is
            # also written by the cloud `_connect_gateway_mcp` path, and keying this on
            # someone else's flag is how "connected but zero tools" reads as a success.
            attached = (
                bool(_state.get("gateway_mcp_connected"))
                and _state.get("mcp_tools_registered", 0) > 0
                and _state.get("mcp_tools_catalogue", 0) > 0
            )

            if attached:
                await asyncio.sleep(attached_interval)
                client = _state.get("gateway_mcp_client")
                if not client:
                    _mark_mcp_detached("client handle vanished")
                    continue
                # Probe with MCP `ping`, NOT `list_tools()` and NOT the gateway's /health:
                #   - /health answers 200 while /mcp is unresponsive on this very gateway —
                #     that lie is how the flap stayed invisible;
                #   - list_tools() costs 3.2s and 366 KB (1,227 schemas), too heavy to run
                #     on a watch interval, which forced a 300s window in which /health could
                #     assert `platform` at a gateway that had already died;
                #   - ping measures 8ms / 36 bytes on the same session and endpoint.
                # `ping()` returns False rather than raising on every failure path, so the
                # `except` here is belt-and-braces, not the detection mechanism — the first
                # version of this watchdog wrapped `list_tools()` in a try/except that could
                # NEVER fire (it returns [] instead of raising) and was therefore itself
                # inert: security-review-patterns #5, committed by the check meant to catch it.
                try:
                    alive = await client.ping()
                except Exception as exc:  # noqa: BLE001 — a dead client must not kill the loop
                    alive = False
                    _state["mcp_last_error"] = f"probe raised: {type(exc).__name__}: {exc}"
                if not alive:
                    logger.warning("Sovereign mode: MCP gateway went away — re-attaching")
                    _mark_mcp_detached(
                        _state.get("mcp_last_error") or "gateway ping failed"
                    )
                    detached_delay = 5.0  # recover fast from a flap, as at boot
                continue

            # Interruptible backoff: a turn arriving while detached sets this event and we
            # retry immediately instead of serving it tool-less for up to the full delay.
            ev = _state.get("mcp_retry_now")
            if ev is not None:
                try:
                    await asyncio.wait_for(ev.wait(), timeout=detached_delay)
                    detached_delay = 5.0  # a live caller wants tools — retry eagerly again
                except asyncio.TimeoutError:
                    detached_delay = min(detached_delay * 2, 30.0)
                ev.clear()
            else:
                await asyncio.sleep(detached_delay)
                detached_delay = min(detached_delay * 2, 30.0)
            if await _connect_local_mcp_if_available():
                logger.info(
                    "Sovereign mode: MCP gateway attached on attempt #%d — %d tools registered",
                    _state.get("mcp_attach_attempts", 0),
                    _state.get("mcp_tools_registered", 0),
                )

    async def _connect_gateway_mcp():
        """Connect MCP client to gateway for platform tool access.

        Self-hosted agents use this to access platform tools (code search, memory,
        secrets, etc.) without running the full AitherOS stack locally.

        Authentication hierarchy:
          1. AITHER_API_KEY (device-flow token, ACTA key, or Identity bearer)
          2. Local AitherSecrets self-mint (fallback via fleet_enroll)

        Fail-soft: no token or connection failure logs warning, agent runs offline.
        """
        if not config.aither_api_key:
            logger.info("Gateway MCP: no API key configured -- built-in tools only")
            gateway_attach_report(_state, key_present=False)
            return

        try:
            from adk.client._gateway_mcp import create_gateway_mcp_client

            gateway_url = (
                os.getenv("AITHER_MCP_GATEWAY_URL", "").strip()
                or os.getenv("AITHER_MCP_GATEWAY", "").strip()
            )
            if not gateway_url:
                _cfg_gw = (config.gateway_url or os.getenv("AITHER_GATEWAY_URL", "")).strip()
                # api.aitherium.com serves REST /v1 and returns 404 HTML on /mcp;
                # route MCP calls to the canonical MCP gateway origin.
                if not _cfg_gw or _cfg_gw.rstrip("/") in (
                    "https://api.aitherium.com", "http://api.aitherium.com",
                ):
                    gateway_url = "https://mcp.aitherium.com"
                else:
                    gateway_url = _cfg_gw

            # Create and test connection (never crashes startup)
            mcp_client = await create_gateway_mcp_client(
                gateway_url=gateway_url,
                api_key=config.aither_api_key,
            )

            if mcp_client:
                _state["gateway_mcp_client"] = mcp_client
                _state["gateway_mcp_connected"] = True
                logger.info("Gateway MCP client connected: %s", gateway_url)

                # Register gateway tools in agent (best-effort, async)
                # Use the same meta-tools + eager-core strategy as sovereign mode,
                # on the default AND every named agent — see register_gateway_tools_on().
                try:
                    a = await get_agent()
                    if a:
                        tools = await mcp_client.list_tools()
                        # Cache the full tool catalogue for runtime retrieval
                        _state["all_mcp_tools"] = tools
                        max_tools = int(os.getenv("ADK_MCP_MAX_TOOLS", "16"))
                        tool_count = register_gateway_tools_on(
                            a,
                            catalogue_getter=lambda: _state.get("all_mcp_tools", []),
                            client_getter=lambda: _state.get("gateway_mcp_client"),
                            max_tools=max_tools,
                        )
                        for _extra in list(_state.get("agents_by_name", {}).values()):
                            if _extra is a:
                                continue  # the default agent was just registered
                            _ensure_platform_tools_on(_extra)

                        logger.info(
                            "Registered %d gateway tools with agent %s "
                            "(%d eager + 2 meta-tools)",
                            tool_count, a.name, max_tools,
                        )
                        gateway_attach_report(_state, connected=True,
                                              catalogue=len(tools or []),
                                              registered=tool_count)
                    else:
                        gateway_attach_report(_state, connected=True,
                                              error="no agent to register tools on")
                except Exception as exc:  # noqa: BLE001 — tool registration is advisory
                    logger.debug("Gateway tool registration failed (non-fatal): %s", exc)
                    gateway_attach_report(
                        _state, connected=True,
                        error=f"tool registration failed: {type(exc).__name__}: {exc}")
            else:
                gateway_attach_report(_state, connected=False,
                                      error=f"gateway {gateway_url} unavailable or refused "
                                            "the credential")
                logger.debug("Gateway MCP connection failed (running offline)")
        except ImportError:
            logger.debug("Gateway MCP unavailable (continuing offline)")
            gateway_attach_report(_state, connected=False,
                                  error="gateway MCP client not installed")
        except Exception as exc:  # noqa: BLE001 — must never crash startup
            gateway_attach_report(_state, connected=False,
                                  error=f"{type(exc).__name__}: {exc}")
            logger.warning("Gateway MCP init failed (continuing offline): %s", exc)

    async def _supervise_gateway_mcp():
        """Background reconnect/backoff loop when online gateway MCP starts detached
        (e.g. gateway listed 0 tools during cold boot). Keeps /health retrying=true
        until tools attach, then periodically checks liveness."""
        delay = 5.0
        while True:
            try:
                if (
                    _state.get("gateway_mcp_connected")
                    and _state.get("mcp_tools_registered", 0) > 0
                ):
                    await asyncio.sleep(60.0)
                    client = _state.get("gateway_mcp_client")
                    if client is not None and hasattr(client, "ping"):
                        try:
                            alive = await client.ping()
                        except Exception:
                            alive = False
                        if not alive:
                            logger.warning("Gateway MCP: ping failed — re-attaching")
                            _state["gateway_mcp_connected"] = False
                            _state["mcp_tools_registered"] = 0
                            _state["mcp_tools_catalogue"] = 0
                            delay = 5.0
                    continue
                ev = _state.get("mcp_retry_now")
                if ev is not None:
                    try:
                        await asyncio.wait_for(ev.wait(), timeout=delay)
                        delay = 5.0
                    except asyncio.TimeoutError:
                        delay = min(delay * 2, 60.0)
                    ev.clear()
                else:
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 60.0)
                await _connect_gateway_mcp()
                if (
                    _state.get("gateway_mcp_connected")
                    and _state.get("mcp_tools_registered", 0) > 0
                ):
                    logger.info(
                        "Gateway MCP: attached on retry attempt #%d (%d tools registered)",
                        _state.get("mcp_attach_attempts", 0),
                        _state.get("mcp_tools_registered", 0),
                    )
                    delay = 5.0
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001 — supervisor never crashes
                logger.debug("Gateway MCP supervisor tick error: %s", exc)
                await asyncio.sleep(min(delay, 30.0))

    async def _register_with_gateway():
        if not config.gateway_url or not config.aither_api_key:
            logger.debug("Gateway auto-registration skipped (not configured)")
            return
        if not config.register_agent:
            logger.debug("Gateway auto-registration skipped (AITHER_REGISTER_AGENT not set)")
            _state["gateway_connected"] = False
            return
        try:
            from adk.client import GatewayClient
            gw = GatewayClient(gateway_url=config.gateway_url, api_key=config.aither_api_key)
            ident = load_identity(identity)

            # Get owner email for registration (required by gateway contract)
            owner_email = os.getenv("AITHER_OWNER_EMAIL", "").strip()
            if not owner_email:
                # Try to extract from saved config
                from adk.config import load_saved_config
                saved = load_saved_config()
                owner_email = saved.get("billing_email", "") or saved.get("email", "")

            if not owner_email:
                logger.warning(
                    "Gateway registration skipped: AITHER_OWNER_EMAIL not set "
                    "(required by gateway contract)"
                )
                _state["gateway_connected"] = False
                return

            result = await gw.register_agent(
                name=ident.name,
                owner_email=owner_email,
                description=ident.description,
                framework="adk",
            )
            _state["gateway_connected"] = True
            logger.info("Registered with gateway %s: %s", config.gateway_url, result)
        except Exception as exc:  # noqa: BLE001 — registration is ALWAYS best-effort;
            # a bad signature / gateway hiccup must never take down the agent server.
            _state["gateway_connected"] = False
            logger.warning("Gateway registration failed (non-fatal): %s", exc)

    async def _join_aithernet():
        """Auto-join the AitherNet mesh relay if API key is configured."""
        if not config.aither_api_key:
            return
        try:
            from adk.relay import get_relay
            agent_names = []
            if is_fleet and _state.get("fleet"):
                agent_names = [a.name for a in _state["fleet"].agents]
            elif _state.get("agent"):
                agent_names = [_state["agent"].name]

            relay = get_relay(
                api_key=config.aither_api_key,
                gateway_url=config.gateway_url or "",
                node_name=os.getenv("AITHER_NODE_NAME", ""),
                agents=agent_names,
                capabilities=await asyncio.to_thread(_detect_node_capabilities),
                port=config.server_port,
            )
            result = await relay.register()
            if result.get("ok") is not False:
                _state["relay"] = relay
                await relay.start_heartbeat(interval=60)
                logger.info(
                    "Joined AitherNet mesh as %s (node_id=%s, agents=%s)",
                    relay.node_name, relay.node_id[:12], agent_names,
                )
        except (ImportError, RuntimeError, OSError, ConnectionError, httpx.HTTPError) as exc:
            logger.debug("AitherNet join failed (non-fatal): %s", exc)

    async def _rich_enroll_identity():
        """Register with AitherIdentity's rich node spine (separate from the AitherNet
        mesh relay joined by _join_aithernet, above — that's presence/messaging; this
        is identity + capability-token issuance). On success, mints a tenant-scoped
        bearer_token and self-services a real avk_... gateway key via AitherSecrets,
        replacing the node's reliance on the user's own access token for follow-up
        calls. Non-fatal: enrollment.rich_enroll() never raises.
        """
        if not config.aither_api_key:
            return
        try:
            import platform
            from adk import enrollment
            from adk import fleet_enroll

            idp_url = os.getenv("AITHER_IDP_URL", os.getenv("AITHER_IDP_BASE_URL", "https://idp.aitherium.com"))
            relay = _state.get("relay")
            node_id = relay.node_id if relay else os.getenv("AITHER_NODE_NAME", "") or platform.node()
            # Same rule as /mesh/join: an already-registered device stays one node.
            node_id = str(_stored_node_record().get("node_id") or "") or node_id

            result = await enrollment.rich_enroll(
                idp_url, config.aither_api_key, node_id, enable_heartbeat=True,
            )
            if not result.get("enrolled"):
                logger.debug("Identity enrollment skipped/failed (non-fatal): %s", result.get("error"))
                return

            logger.info(
                "Identity-enrolled with AitherNet as %s (tenant=%s)",
                node_id[:12], result.get("tenant_id", ""),
            )

            bearer_token = result.get("bearer_token", "")
            if bearer_token:
                await fleet_enroll._self_mint_gateway_key(bearer_token, node_id)
        except (ImportError, RuntimeError, OSError, ConnectionError, httpx.HTTPError) as exc:
            logger.debug("Identity enrollment failed (non-fatal): %s", exc)

    def _detect_node_capabilities() -> list[str]:
        """What this node LENDS: probed AND opted in (adk.node_capabilities), the
        same list enrollment registers and beats, so this relay registration and
        its heartbeat never overwrite the stored lend kinds with hardcoded tags.
        Blocking (nvidia-smi, disk/rglob probes): call it off the event loop."""
        try:
            from adk.node_capabilities import advertise_this_node

            return list(advertise_this_node().get("capabilities") or [])
        except Exception as exc:  # noqa: BLE001 -- the advertisement never breaks a join
            logger.debug("node capability probe failed: %s", exc)
            return []

    # ─── Elysium reconnect + mesh hosting ───

    async def _reconnect_elysium():
        """Re-join desktop mesh on startup if previously connected via `adk connect --elysium`."""
        from adk.config import load_saved_config  # noqa: F811
        try:
            saved = load_saved_config()
            elysium_url = saved.get("elysium_url", "")
            if not elysium_url:
                return

            node_token = saved.get("node_token", "")
            mesh_url = saved.get("mesh_url", "")

            # Set env vars for LLM router dual-mode
            core_llm = saved.get("core_llm_url", "")
            if core_llm:
                os.environ.setdefault("AITHER_CORE_LLM_URL", core_llm)
            if node_token:
                os.environ.setdefault("AITHER_NODE_TOKEN", node_token)

            # Re-join mesh
            if mesh_url:
                import httpx
                try:
                    async with httpx.AsyncClient(verify=ssl_context(True), timeout=10.0) as client:
                        await client.post(
                            f"{mesh_url}/heartbeat",
                            json={"node_id": saved.get("node_id", ""), "status": "online"},
                            headers={
                                "Authorization": f"Bearer {node_token}" if node_token else "",
                                "Content-Type": "application/json",
                            },
                        )
                    logger.info("Reconnected to desktop mesh at %s", mesh_url)
                except (httpx.HTTPError, OSError) as e:
                    logger.debug("Desktop mesh reconnect failed (non-fatal): %s", e)

        except (OSError, ValueError) as e:
            logger.debug("Elysium reconnect skipped: %s", e)

    async def _start_mesh_hosting():
        """Start mesh hosting if --mesh flag or config mesh_enabled is set."""
        from adk.config import load_saved_config  # noqa: F811
        mesh_enabled = os.getenv("AITHER_MESH_ENABLED", "").lower() in ("true", "1", "yes")
        if not mesh_enabled:
            try:
                saved = load_saved_config()
                mesh_enabled = saved.get("mesh_enabled", False)
            except (OSError, ValueError):
                pass

        if not mesh_enabled:
            return

        try:
            from adk.relay import AitherNetRelay  # noqa: F401

            saved = load_saved_config()
            base_host = saved.get("elysium_base_host", "")
            node_token = saved.get("node_token", "")

            # Create relay pointed at desktop (not cloud gateway)
            relay_kwargs = {
                "node_name": os.getenv("AITHER_NODE_NAME", ""),
                "capabilities": await asyncio.to_thread(_detect_node_capabilities),
                "port": config.server_port,
            }
            if base_host:
                relay_kwargs["gateway_url"] = f"{base_host}:8001"
            if node_token:
                relay_kwargs["api_key"] = node_token

            relay = AitherNetRelay(**relay_kwargs)
            result = await relay.register()

            if result.get("ok") is not False:
                # Wire MCP server for inbound tool calls
                mcp = _state.get("mcp_server")
                if mcp:
                    relay.set_local_mcp_server(mcp)

                await relay.start_heartbeat(interval=60)
                await relay.connect_relay_hub()
                _state["elysium_relay"] = relay
                logger.info(
                    "Mesh hosting active: node=%s, capabilities=%s",
                    relay.node_id[:12], relay.capabilities,
                )
        except (ImportError, OSError, ConnectionError, ValueError) as e:
            logger.debug("Mesh hosting startup failed (non-fatal): %s", e)

    # ─── Chat relay startup + endpoints ───

    async def _init_chat_relay():
        """Initialize the chat relay and wire federation handlers."""
        try:
            from adk.chat import get_chat_relay
            relay_obj = _state.get("relay")
            node_id = relay_obj.node_id if relay_obj else ""
            chat = get_chat_relay(node_id=node_id)
            _state["chat_relay"] = chat

            # Register agents as chat participants
            if is_fleet and _state.get("fleet"):
                for a in _state["fleet"].agents:
                    chat.register_agent(a.name)
            elif _state.get("agent"):
                chat.register_agent(_state["agent"].name)

            # Wire federation: relay mesh "chat" messages → local chat
            if relay_obj:
                relay_obj.on("chat", chat.handle_federated_message)
                relay_obj.on("mail", lambda data: _handle_mesh_mail(data))

            # Start raw IRC protocol server (opt-in via AITHER_IRC_PORT)
            irc_port_env = os.getenv("AITHER_IRC_PORT", "")
            if irc_port_env:
                try:
                    irc_port = int(irc_port_env)
                    await chat.start_irc_server(port=irc_port)
                    logger.info("IRC server listening on port %d", irc_port)
                except (RuntimeError, OSError) as irc_exc:
                    logger.debug("IRC server startup failed (non-fatal): %s", irc_exc)

                # Start Aither bridge only when IRC is enabled
                try:
                    from adk.aither_bridge import init_aither_bridge
                    bridge = await init_aither_bridge(chat)
                    if bridge:
                        _state["aither_bridge"] = bridge
                        logger.info("Aither bridge active")
                except (ImportError, RuntimeError, OSError) as bridge_exc:
                    logger.debug("Aither bridge startup failed (non-fatal): %s", bridge_exc)

            # Mirror node rooms to the workspace relay channel (opt-in:
            # AITHER_ROOM_BRIDGE=1 on an enrolled node). Off -> purely local.
            room_bridge = await chat.start_room_bridge()
            if room_bridge:
                _state["room_bridge"] = room_bridge

            logger.info("Chat relay initialized (channels=%d)", len(chat._channels))
        except (ImportError, RuntimeError, OSError) as exc:
            logger.debug("Chat relay init failed (non-fatal): %s", exc)

    async def _init_mail_relay():
        """Initialize the mail relay."""
        try:
            from adk.smtp import get_mail_relay
            relay_obj = _state.get("relay")
            node_id = relay_obj.node_id if relay_obj else ""
            mail = get_mail_relay(node_id=node_id)
            _state["mail_relay"] = mail

            # Auto-provision mailboxes for agents
            if is_fleet and _state.get("fleet"):
                for a in _state["fleet"].agents:
                    mail.provision_mailbox(a.name)
            elif _state.get("agent"):
                mail.provision_mailbox(_state["agent"].name)

            # Start inbound SMTP listener (non-fatal)
            smtp_port = int(os.getenv("AITHER_SMTP_PORT", "2525"))
            try:
                started = await mail.start_inbound_server(port=smtp_port)
                if started:
                    logger.info("Inbound SMTP server started on port %d", smtp_port)
            except (RuntimeError, OSError) as smtp_exc:
                logger.debug("Inbound SMTP server startup failed (non-fatal): %s", smtp_exc)

            logger.info("Mail relay initialized (configured=%s)", mail.is_configured)
        except (ImportError, RuntimeError, OSError) as exc:
            logger.debug("Mail relay init failed (non-fatal): %s", exc)

    async def _init_relay_client():
        """Initialize ChatRelayClient so this node can be a first-class relay
        participant. Requires RELAY_URL and AITHER_BEARER env vars.
        Registers agents as mention handlers that dispatch to agent.chat().
        """
        relay_url = os.getenv("RELAY_URL", "")
        aither_bearer = os.getenv("AITHER_BEARER", "")
        if not relay_url or not aither_bearer:
            logger.debug(
                "Relay client skipped (RELAY_URL or AITHER_BEARER not set)"
            )
            return

        try:
            from adk.relay_client import get_relay_client

            workspace_id = os.getenv("RELAY_WORKSPACE_ID", "")
            client = get_relay_client(
                base_url=relay_url,
                aither_bearer=aither_bearer,
                workspace_id=workspace_id or None,
                user_id=_state.get("identity", identity),
                nick=_state.get("identity", identity),
            )

            # Register mention handlers to dispatch to agents
            if is_fleet and _state.get("fleet"):
                for a in _state["fleet"].agents:

                    def _make_handler(agent):
                        async def handle(msg):
                            try:
                                # Strip @mentions for natural input
                                txt = msg.content
                                for nick in (ag.name for ag in _state["fleet"].agents):
                                    txt = txt.replace(f"@{nick}", "").strip()
                                resp = await agent.chat(
                                    txt,
                                    session_id=f"relay:{msg.channel}:{msg.nick}",
                                )
                                return resp.content
                            except Exception as exc:
                                logger.error(
                                    "Mention handler error for @%s: %s",
                                    agent.name, exc,
                                )
                                return None

                        return handle

                    client.register_mention_handler(a.name, _make_handler(a))
            elif _state.get("agent"):
                a = _state["agent"]

                async def _default_mention_handler(msg):
                    try:
                        # Strip @nick from message
                        txt = msg.content.replace(f"@{a.name}", "").strip()
                        resp = await a.chat(
                            txt,
                            session_id=f"relay:{msg.channel}:{msg.nick}",
                        )
                        return resp.content
                    except Exception as exc:
                        logger.error(
                            "Mention handler error for @%s: %s",
                            a.name, exc,
                        )
                        return None

                client.register_mention_handler(a.name, _default_mention_handler)

            # Connect and store on app state
            if await client.connect():
                _state["relay_client"] = client
                logger.info("Relay client connected as %s", client.nick)
            else:
                logger.warning("Relay client connection failed (non-fatal)")
        except (ImportError, RuntimeError, OSError, ConnectionError) as exc:
            logger.debug("Relay client init failed (non-fatal): %s", exc)

    def _handle_mesh_mail(data: dict):
        """Handle incoming mail from the mesh relay."""
        try:
            mail = _state.get("mail_relay")
            if mail:
                mail.receive_mesh_mail(data)
        except (RuntimeError, OSError) as exc:
            logger.debug("Mesh mail handler error: %s", exc)

    # ── Chat WebSocket ──

    @app.websocket("/ws/chat")
    async def ws_chat(websocket: WebSocket):
        """WebSocket endpoint for real-time chat (IRC-compatible)."""
        chat = _state.get("chat_relay")
        if not chat:
            await websocket.close(code=4000, reason="Chat relay not initialized")
            return

        await websocket.accept()
        nick = f"user_{uuid.uuid4().hex[:6]}"

        try:
            # Wait for join message with nick
            init_data = await asyncio.wait_for(websocket.receive_json(), timeout=10)
            if not isinstance(init_data, dict):
                await websocket.close(code=1008, reason="join payload must be an object")
                return
            if init_data.get("type") == "join":
                raw_nick = init_data.get("nick")
                raw_ch = init_data.get("channel")
                if raw_nick is not None and not isinstance(raw_nick, str):
                    await websocket.close(code=1008, reason="nick must be a string")
                    return
                if raw_ch is not None and not isinstance(raw_ch, str):
                    await websocket.close(code=1008, reason="channel must be a string")
                    return
                if isinstance(raw_nick, str) and raw_nick.strip():
                    nick = raw_nick.strip()
                channel = (
                    raw_ch.strip() if isinstance(raw_ch, str) and raw_ch.strip() else "#general"
                )
            else:
                channel = "#general"

            chat.connect_ws(nick, websocket)
            chat.join(channel, nick)

            # Send channel history
            history = chat.history(channel, limit=50)
            await websocket.send_json({"type": "history", "channel": channel, "messages": history})

            # Message loop
            while True:
                data = await websocket.receive_json()
                if not isinstance(data, dict):
                    await websocket.send_json(
                        {"type": "error", "error": "message payload must be an object"}
                    )
                    continue
                await chat.handle_ws_message(nick, data)

        except WebSocketDisconnect:
            pass
        except asyncio.TimeoutError:
            pass
        except (RuntimeError, OSError, ConnectionError, ValueError) as exc:
            logger.debug("WebSocket chat error: %s", exc)
        finally:
            chat.disconnect_ws(nick)
            # Part all channels
            user = chat._users.get(nick)
            if user:
                for ch in list(user.channels):
                    chat.part(ch, nick)

    # ── Chat REST endpoints ──

    @app.get("/chat/channels")
    async def chat_channels():
        """List available chat channels."""
        chat = _state.get("chat_relay")
        if not chat:
            return {"channels": []}
        return {"channels": chat.list_channels()}

    @app.get("/chat/channels/{channel}/history")
    async def chat_channel_history(channel: str, limit: int = 50):
        """Get message history for a channel."""
        chat = _state.get("chat_relay")
        if not chat:
            return {"messages": []}
        ch = f"#{channel}" if not channel.startswith("#") else channel
        return {"channel": ch, "messages": chat.history(ch, limit=limit)}

    @app.get("/chat/channels/{channel}/users")
    async def chat_channel_users(channel: str):
        """List users in a channel."""
        chat = _state.get("chat_relay")
        if not chat:
            return {"users": []}
        ch = f"#{channel}" if not channel.startswith("#") else channel
        return {"channel": ch, "users": chat.who(ch)}

    @app.post("/chat/channels/{channel}/message")
    async def chat_post_message(channel: str, request: Request):
        """Post a message to a channel (REST alternative to WebSocket)."""
        chat = _state.get("chat_relay")
        if not chat:
            return JSONResponse({"error": "Chat relay not initialized"}, status_code=503)
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        nick, e = _str_opt(body, "nick", "from", strip=True)
        if e is not None:
            return e
        if not nick:
            nick = "api"
        content, e = _str_opt(body, "content", "message")
        if e is not None:
            return e
        if not content:
            return _invalid_payload("content is required")

        ch = f"#{channel}" if not channel.startswith("#") else channel
        msg = chat.post(ch, nick, content)

        # Federate to mesh
        if msg and _state.get("relay"):
            asyncio.ensure_future(chat.federate_message(msg))

        return {"ok": bool(msg), "msg_id": msg.msg_id if msg else None}

    @app.get("/chat/users")
    async def chat_online_users():
        """List all online users across channels."""
        chat = _state.get("chat_relay")
        if not chat:
            return {"users": []}
        return {"users": chat.online_users()}

    @app.get("/chat/status")
    async def chat_status():
        """Chat relay status."""
        chat = _state.get("chat_relay")
        if not chat:
            return {"active": False, "message": "Chat relay not initialized"}
        return {**chat.status(), "active": True}

    @app.get("/bridge/status")
    async def bridge_status():
        """Aither ↔ IRC bridge status."""
        bridge = _state.get("aither_bridge")
        if not bridge:
            return {"active": False, "message": "Aither bridge not running"}
        return {**bridge.status(), "active": True}

    # ── Mail REST endpoints ──

    @app.post("/mail/send")
    async def mail_send(request: Request):
        """Send an email (queued for delivery)."""
        mail = _state.get("mail_relay")
        if not mail:
            return JSONResponse({"error": "Mail relay not initialized"}, status_code=503)
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        to, e = _str_opt(body, "to", strip=True)
        if e is not None:
            return e
        subject, e = _str_opt(body, "subject")
        if e is not None:
            return e
        mail_body, e = _str_opt(body, "body")
        if e is not None:
            return e
        html, e = _str_opt(body, "html")
        if e is not None:
            return e
        from_addr, e = _str_opt(body, "from", strip=True)
        if e is not None:
            return e
        agent_name, e = _str_opt(body, "agent", strip=True)
        if e is not None:
            return e
        attachments = body.get("attachments")
        if attachments is not None:
            if not isinstance(attachments, list):
                return _invalid_payload("attachments must be a list of objects")
            for att in attachments:
                if not isinstance(att, dict):
                    return _invalid_payload("each attachment must be an object")
                for ak in ("filename", "content_base64", "mime_type"):
                    if ak in att and att[ak] is not None and not isinstance(att[ak], str):
                        return _invalid_payload(f"attachment {ak} must be a string")
                mt = att.get("mime_type")
                if isinstance(mt, str) and mt and "/" not in mt:
                    return _invalid_payload("attachment mime_type must be type/subtype")
        result = await mail.send(
            to=to,
            subject=subject,
            body=mail_body,
            html=html,
            from_addr=from_addr,
            agent=agent_name,
            attachments=attachments,
        )
        return result

    @app.get("/mail/inbox")
    async def mail_inbox(agent: str = "", limit: int = 50):
        """Get received emails."""
        mail = _state.get("mail_relay")
        if not mail:
            return {"emails": []}
        return {"emails": mail.inbox(agent=agent, limit=limit)}

    @app.get("/mail/sent")
    async def mail_sent(agent: str = "", limit: int = 50):
        """Get sent/queued emails."""
        mail = _state.get("mail_relay")
        if not mail:
            return {"emails": []}
        return {"emails": mail.sent(agent=agent, limit=limit)}

    @app.get("/mail/email/{email_id}")
    async def mail_get_email(email_id: str):
        """Get email by ID."""
        mail = _state.get("mail_relay")
        if not mail:
            return JSONResponse({"error": "not_found"}, status_code=404)
        email_obj = mail.get_email(email_id)
        if not email_obj:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return email_obj

    @app.post("/mail/config")
    async def mail_configure(request: Request):
        """Configure SMTP settings."""
        mail = _state.get("mail_relay")
        if not mail:
            return JSONResponse({"error": "Mail relay not initialized"}, status_code=503)
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        unknown = [k for k in body if k not in _MAIL_CONFIG_KEYS]
        if unknown:
            bad_keys = ", ".join(sorted(str(k) for k in unknown))
            return _invalid_payload(f"unknown mail config field(s): {bad_keys}")
        cfg_kwargs: dict[str, Any] = {}
        for sk in ("host", "username", "password", "from_addr", "provider"):
            if sk in body and body[sk] is not None:
                if not isinstance(body[sk], str):
                    return _invalid_payload(f"{sk} must be a string")
                cfg_kwargs[sk] = body[sk]
        port_val, e = _parse_int_opt(body, "port", None, minimum=1, maximum=65535)
        if e is not None:
            return e
        if port_val is not None:
            cfg_kwargs["port"] = port_val
        for bk in ("use_tls", "use_ssl"):
            if bk in body and body[bk] is not None:
                bval, e = _parse_bool_opt(body, bk, False)
                if e is not None:
                    return e
                cfg_kwargs[bk] = bval
        mail.configure(**cfg_kwargs)
        return {"ok": True, "config": mail.get_config()}

    @app.get("/mail/config")
    async def mail_get_config():
        """Get SMTP configuration (password redacted)."""
        mail = _state.get("mail_relay")
        if not mail:
            return {"configured": False}
        return mail.get_config()

    @app.get("/mail/providers")
    async def mail_providers():
        """List available SMTP provider presets."""
        from adk.smtp import PROVIDER_PRESETS
        return {"providers": PROVIDER_PRESETS}

    @app.post("/mail/mailbox/provision")
    async def mail_provision_mailbox(request: Request):
        """Provision a mailbox for a user or agent."""
        mail = _state.get("mail_relay")
        if not mail:
            return JSONResponse({"error": "Mail relay not initialized"}, status_code=503)
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        username, e = _str_opt(body, "username", strip=True)
        if e is not None:
            return e
        if not username:
            return _invalid_payload("username is required")
        email_address, e = _str_opt(body, "email_address", strip=True)
        if e is not None:
            return e
        display_name, e = _str_opt(body, "display_name")
        if e is not None:
            return e
        domain, e = _str_opt(body, "domain", strip=True)
        if e is not None:
            return e
        return mail.provision_mailbox(
            username=username,
            email_address=email_address,
            display_name=display_name,
            domain=domain,
        )

    @app.get("/mail/mailboxes")
    async def mail_list_mailboxes():
        """List all provisioned mailboxes."""
        mail = _state.get("mail_relay")
        if not mail:
            return {"mailboxes": []}
        return {"mailboxes": mail.list_mailboxes()}

    @app.get("/mail/mailbox/{username}/inbox")
    async def mail_user_inbox(username: str, limit: int = 50):
        """Get inbox for a specific user/agent."""
        mail = _state.get("mail_relay")
        if not mail:
            return {"emails": []}
        return {"emails": mail.inbox(agent=username, limit=limit)}

    @app.get("/mail/status")
    async def mail_status():
        """Mail relay status."""
        mail = _state.get("mail_relay")
        if not mail:
            return {"active": False, "message": "Mail relay not initialized"}
        return {**mail.status(), "active": True}

    # ─── Fleet power control (/fleet/power/*) ───
    #
    # Registered HERE, in the unconditional app builder, and deliberately not
    # beside the workspace routers. That block lives inside
    # _mount_workspace_routers, which RETURNS EARLY when portal-kit-backend is
    # absent and is itself called conditionally -- so mounting there put fleet
    # stop/start behind an unrelated feature gate and it silently 404'd. Fleet
    # power must be reachable exactly when the rest of the fleet is not.
    #
    # Imported rather than vendored: the implementation names host paths and
    # container conventions that must never ship to PyPI with adk, so an absent
    # module (a stranger's machine) is skipped and the daemon is unchanged.
    try:
        try:
            from lib.fleet.power_control import create_fleet_power_router
        except ImportError:
            # DERIVED, never typed. Until 2026-09-04 this was an absolute path
            # literal for one developer's checkout -- six lines under the comment
            # above saying host paths must never ship to PyPI, in the file that
            # ships to PyPI. It was also wrong on every machine but that one: the
            # same tree is mounted under a different prefix inside the fleet
            # distro, so the literal silently missed on the hosts this feature
            # exists for. Walk instead: server.py -> adk -> package -> repo root.
            import pathlib as _pl
            import sys as _sys
            _root = str(_pl.Path(__file__).resolve().parents[2] / "AitherOS")
            if _root not in _sys.path:
                _sys.path.insert(0, _root)
            from lib.fleet.power_control import create_fleet_power_router
        app.include_router(create_fleet_power_router())
        logging.getLogger("adk.server").info("Mounted fleet power control (/fleet/power/*)")
    except ImportError as _fp_exc:
        logging.getLogger("adk.server").debug("fleet power control unavailable: %s", _fp_exc)

    # ─── Mesh relay endpoints ───

    @app.get("/mesh/status")
    async def mesh_status():
        """AitherNet mesh relay status."""
        relay = _state.get("relay")
        if not relay:
            return {"joined": False, "message": "Set AITHER_API_KEY to join AitherNet"}
        return relay.status()

    @app.get("/mesh/nodes")
    async def mesh_nodes(capability: str = "", limit: int = 50):
        """Discover other nodes on the mesh."""
        relay = _state.get("relay")
        if not relay:
            return {"nodes": [], "message": "Not connected to AitherNet"}
        nodes = await relay.discover(capability=capability, limit=limit)
        return {"nodes": [n.__dict__ for n in nodes], "total": len(nodes)}

    @app.post("/mesh/relay")
    async def mesh_relay(request: Request):
        """Relay a message to another node."""
        relay = _state.get("relay")
        if not relay:
            return JSONResponse({"error": "Not connected to AitherNet"}, status_code=503)
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        to_node, e = _str_opt(body, "to_node", strip=True)
        if e is not None:
            return e
        if not to_node:
            return _invalid_payload("to_node is required")
        msg_type, e = _str_opt(body, "msg_type", strip=True)
        if e is not None:
            return e
        if not msg_type:
            msg_type = "chat"
        payload = body.get("payload")
        if payload is None:
            payload = {}
        elif not isinstance(payload, dict):
            return _invalid_payload("payload must be an object")
        ok = await relay.send(to_node, msg_type, payload)
        return {"ok": ok, "relayed_to": to_node, "msg_type": msg_type}

    @app.get("/mesh/messages")
    async def mesh_messages():
        """Poll for relay messages addressed to this node."""
        relay = _state.get("relay")
        if not relay:
            return {"messages": []}
        messages = await relay.poll_messages()
        return {"messages": [m.__dict__ for m in messages], "count": len(messages)}

    @app.get("/mesh/agents")
    async def mesh_agents():
        """Discover every agent in the mesh (name + invoke_url + inference backend +
        skills). Auth-gated: the server queries the owner registry with ITS token and
        returns the list to the authenticated caller — the browser never sees the
        owner token (it auths to this endpoint with the server bearer instead)."""
        from adk.mesh_discovery import discover_agents
        agents, warnings = await discover_agents()
        return {"agents": [a.to_dict() for a in agents], "warnings": warnings,
                "total": len(agents)}

    def _is_safe_proxy_url(url: str) -> bool:
        """Guard the mesh proxy targets. invoke_url values come from owner-authed
        discovery (registry / local agents.json / a2a-fleet), NOT from caller input,
        so this is defense-in-depth against a poisoned registry entry — not the
        primary control. We deliberately ALLOW private/LAN IPs because real mesh
        agents live there (e.g. the OptiPlex on 192.168.x.x); we only reject
        non-HTTP(S) schemes and the cloud-metadata address."""
        try:
            from urllib.parse import urlparse
            u = urlparse(url)
            if u.scheme not in ("http", "https"):
                return False
            host = (u.hostname or "").lower()
            if not host:
                return False
            # Block cloud instance-metadata endpoints (link-local 169.254.169.254).
            if host in ("169.254.169.254", "metadata", "metadata.google.internal"):
                return False
            if host.startswith("169.254."):
                return False
            return True
        except Exception:
            return False

    async def _proxy_agent_stream(ref, message: str):
        """SSE generator that forwards a chat to a mesh agent (protocol-aware) and
        re-emits frames in the pack format (token/answer/error), so the web packs can
        talk to a REMOTE agent through this server without holding its credentials."""
        try:
            if ref.chat_protocol == "openai":
                from adk.llm.base import Message
                from adk.llm.openai_compat import OpenAIProvider
                base = ref.invoke_url.rstrip("/")
                if not base.endswith("/v1"):
                    base += "/v1"
                prov = OpenAIProvider(base_url=base, default_model=ref.model or "")
                got = False
                async for chunk in prov.chat_stream([Message(role="user", content=message)],
                                                    max_tokens=4096):
                    text = getattr(chunk, "content", "") or ""
                    if text:
                        got = True
                        yield f"data: {json.dumps({'type': 'token', 't': text})}\n\n"
                if not got:
                    resp = await prov.chat([Message(role="user", content=message)], max_tokens=4096)
                    yield f"data: {json.dumps({'type': 'answer', 'answer': getattr(resp, 'content', '') or ''})}\n\n"
            elif ref.chat_protocol == "aitheros":
                from adk.aitheros_chat import chat as _aitheros_chat
                text = await _aitheros_chat(ref.invoke_url, message)
                yield f"data: {json.dumps({'type': 'answer', 'answer': text})}\n\n"
            else:
                from adk.shell.genesis_client import GenesisClient
                client = GenesisClient(base_url=ref.invoke_url)
                async for chunk in client.chat_stream(message):
                    yield f"data: {json.dumps({'type': 'token', 't': chunk})}\n\n"
        except Exception as exc:  # noqa: BLE001 - surface as an SSE error frame, never 500 mid-stream
            # Log the full exception server-side; emit a generic frame so remote
            # agent internals / URLs / secrets never leak to the browser.
            logger.warning("mesh chat proxy to %s failed: %s", getattr(ref, "name", "?"), exc)
            yield f"data: {json.dumps({'type': 'error', 'error': 'upstream agent error'})}\n\n"

    @app.post("/mesh/agents/{name}/chat/stream")
    async def mesh_agent_chat(name: str, request: Request):
        """Proxy a streaming chat to the named mesh agent — it replies on its OWN
        inference. Auth-gated (server bearer); the remote agent's URL/creds stay
        server-side."""
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        message, e = _str_opt(body, "message", "content")
        if e is not None:
            return e
        if not message:
            return _invalid_payload("message is required")
        from adk.mesh_discovery import resolve_agent
        ref = await resolve_agent(name)
        if ref is None or not ref.invoke_url:
            return JSONResponse({"error": f"agent '{name}' not found or has no invoke_url"},
                                status_code=404)
        if not _is_safe_proxy_url(ref.invoke_url):
            logger.warning("mesh chat proxy: refusing unsafe invoke_url for %s", name)
            return JSONResponse({"error": "agent has an unsafe invoke_url"}, status_code=502)
        return StreamingResponse(
            _proxy_agent_stream(ref, message),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # Central console: aggregate each agent's own /admin API through an ALLOWLIST
    # (module-level _mesh_admin_allowed). See its definition for the rationale —
    # cli/exec + credential writes are never reachable through this proxy.
    @app.api_route("/mesh/agents/{name}/admin/{path:path}",
                   methods=["GET", "POST", "PATCH", "DELETE"])
    async def mesh_agent_admin(name: str, path: str, request: Request):
        """Owner-authed proxy to a mesh agent's OWN /admin API, restricted to an
        allowlist (observe + narrow safe controls). Auth-gated by the server
        bearer; the remote agent's URL stays server-side; secret values are never
        surfaced (remote admin masks them). cli/exec + credential writes are not
        reachable through here."""
        import httpx
        from adk.mesh_discovery import resolve_agent

        if not _mesh_admin_allowed(request.method, path):
            logger.warning("mesh admin proxy: refusing %s /admin/%s for %s",
                           request.method, path, name)
            return JSONResponse(
                {"error": "admin route not permitted through the mesh console",
                 "method": request.method, "path": path},
                status_code=403,
            )

        ref = await resolve_agent(name)
        if ref is None or not ref.invoke_url:
            return JSONResponse({"error": f"agent '{name}' not found or has no invoke_url"},
                                status_code=404)
        if not _is_safe_proxy_url(ref.invoke_url):
            logger.warning("mesh admin proxy: refusing unsafe invoke_url for %s", name)
            return JSONResponse({"error": "agent has an unsafe invoke_url"}, status_code=502)

        target = ref.invoke_url.rstrip("/") + "/admin/" + path.strip("/")
        # Forward the owner's bearer to the remote agent (mesh-shared server key);
        # a mismatch surfaces as the remote's own 401, never a silent success.
        fwd_headers = {}
        auth = request.headers.get("authorization")
        if auth:
            fwd_headers["Authorization"] = auth
        body_bytes = await request.body()
        if request.headers.get("content-type"):
            fwd_headers["Content-Type"] = request.headers["content-type"]

        try:
            async with httpx.AsyncClient(verify=ssl_context(True), timeout=30) as client:
                resp = await client.request(
                    request.method, target,
                    params=dict(request.query_params),
                    content=body_bytes or None,
                    headers=fwd_headers,
                )
        except httpx.RequestError as exc:
            logger.warning("mesh admin proxy to %s failed: %s", name, exc)
            return JSONResponse({"error": "upstream agent unreachable"}, status_code=502)

        media = resp.headers.get("content-type", "application/json")
        return Response(content=resp.content, status_code=resp.status_code,
                        media_type=media)

    @app.post("/mesh/tools/call")
    async def mesh_tool_call(request: Request):
        """Call an MCP tool on a remote mesh node."""
        relay = _state.get("relay")
        if not relay:
            return JSONResponse({"error": "Not connected to AitherNet"}, status_code=503)
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        node_id, e = _str_opt(body, "node_id", strip=True)
        if e is not None:
            return e
        tool_name, e = _str_opt(body, "name", "tool", strip=True)
        if e is not None:
            return e
        if not node_id or not tool_name:
            return _invalid_payload("node_id and name are required")
        arguments = body.get("arguments")
        if arguments is None:
            arguments = {}
        elif not isinstance(arguments, dict):
            return _invalid_payload("arguments must be an object")
        result = await relay.call_remote_tool(node_id, tool_name, arguments)
        return result

    @app.get("/mesh/tools")
    async def mesh_discover_tools(node_id: str = ""):
        """Discover MCP tools on mesh nodes."""
        relay = _state.get("relay")
        if not relay:
            return {"tools": [], "message": "Not connected to AitherNet"}
        if node_id:
            tools = await relay.list_remote_tools(node_id)
            return {"node_id": node_id, "tools": tools}
        all_tools = await relay.discover_mesh_tools()
        return {"tools": all_tools, "total": len(all_tools)}

    @app.post("/mesh/agent/call")
    async def mesh_agent_call(request: Request):
        """Call an agent on a remote mesh node."""
        relay = _state.get("relay")
        if not relay:
            return JSONResponse({"error": "Not connected to AitherNet"}, status_code=503)
        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        agent_name, e = _str_opt(body, "agent", strip=True)
        if e is not None:
            return e
        message, e = _str_opt(body, "message", "content")
        if e is not None:
            return e
        target_node, e = _str_opt(body, "node_id", strip=True)
        if e is not None:
            return e
        if not agent_name or not message:
            return _invalid_payload("agent and message are required")
        result = await relay.call_remote_agent(agent_name, message, target_node=target_node)
        return result

    # ─── MCP server status ───

    @app.get("/mcp/status")
    async def mcp_status():
        """MCP server status."""
        mcp = _state.get("mcp_server")
        if not mcp:
            return {"active": False, "message": "MCP server not initialized"}
        return {**mcp.status(), "active": True}

    # ─── Aeon — Multi-Agent Group Chat ───

    _state["aeon_sessions"] = {}

    @app.post("/aeon/chat")
    async def aeon_chat(request: Request):
        """Multi-agent group chat. Creates or reuses an AeonSession."""
        from adk.aeon import AeonSession, AEON_PRESETS

        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        message, e = _opt_str(body, "message")
        if e is not None:
            return e
        if not message:
            return JSONResponse({"error": "message is required"}, status_code=400)

        session_id, e = _opt_str(body, "session_id")
        if e is not None:
            return e
        session_id = session_id or None
        preset, e = _opt_str(body, "preset")
        if e is not None:
            return e
        preset = preset or "balanced"
        participants, e = _parse_str_list_opt(body, "participants")
        if e is not None:
            return e
        rounds, e = _parse_int_opt(body, "rounds", 1, minimum=1, maximum=20)
        if e is not None:
            return e
        synthesize, e = _parse_bool_opt(body, "synthesize", True)
        if e is not None:
            return e

        # Reuse existing session or create new
        sessions = _state["aeon_sessions"]
        if session_id and session_id in sessions:
            session = sessions[session_id]
        else:
            session = AeonSession(
                participants=participants,
                preset=preset,
                rounds=int(rounds or 1),
                synthesize=synthesize,
                config=config,
            )
            sessions[session.session_id] = session

        response = await session.chat(message)
        return {
            "session_id": response.session_id,
            "messages": [m.to_dict() for m in response.messages],
            "synthesis": response.synthesis.to_dict() if response.synthesis else None,
            "total_tokens": response.total_tokens,
            "total_latency_ms": response.total_latency_ms,
            "round_number": response.round_number,
            "participants": session.participants,
        }

    @app.get("/aeon/presets")
    async def aeon_presets():
        """List available group chat presets."""
        from adk.aeon import AEON_PRESETS
        return {"presets": AEON_PRESETS}

    @app.get("/aeon/sessions/{session_id}")
    async def aeon_session_detail(session_id: str):
        """Get history and stats for an Aeon session."""
        sessions = _state["aeon_sessions"]
        if session_id not in sessions:
            return JSONResponse({"error": "session not found"}, status_code=404)
        session = sessions[session_id]
        return {
            "session_id": session.session_id,
            "participants": session.participants,
            "history": [m.to_dict() for m in session.history],
            "rounds": session._round_counter,
            "total_messages": len(session.history),
        }

    @app.get("/config/live")
    async def config_live(request: Request):
        """What AitherShell's ``/config`` prints: the daemon's live turn configuration.

        Daemon URL, the model alias and what it LAST resolved to (real model + backend),
        thinking mode, auto-effort, priority lane, loaded tools and the per-turn hooks.
        """
        from adk import turn_lane as _tl
        a = await get_agent()
        try:
            names = [t.name for t in a._tools.list_tools()]
        except Exception:  # noqa: BLE001 -- the rest of the report still stands
            names = []
        hooks = [
            {"name": "safety.input_check", "on": getattr(a, "_safety", None) is not None},
            {"name": "crystal.recall", "on": getattr(a, "crystal", None) is not None},
            {"name": "typed_memory.recall", "on": bool(getattr(a, "_typed", None))},
            {"name": "auto_neurons", "on": getattr(a, "_auto_neurons", None) is not None},
            {"name": "supervisor", "on": os.environ.get("AITHER_ADK_SUPERVISOR", "1")
             not in ("0", "false", "False")},
            {"name": "turn_control.escalation", "on": True},
            {"name": "strata.ingest", "on": True},
        ]
        base = ""
        try:
            base = getattr(await a.llm.get_provider(), "base_url", "") or ""
        except Exception:  # noqa: BLE001
            pass
        return _tl.config_live_payload(
            daemon_url=str(request.base_url).rstrip("/"),
            identity=a.name,
            model_alias=str(getattr(a.llm, "model", "") or ""),
            last_route=_LAST_ROUTE, tool_names=names, hooks=hooks,
            version=__version__, inference_url=base,
            fast_model=_tl.fast_turn_model(base))

    # ─── Slash-command manifest for AitherShell auto-discovery ───

    @app.get("/slash-commands")
    async def slash_commands():
        """Return structured manifest of all ADK CLI commands.

        AitherShell queries this on startup and auto-registers each command
        as a /name slash command with tab-completion for arguments.
        """
        from adk.cli import build_command_manifest
        manifest = build_command_manifest()
        return {
            "commands": manifest,
            "version": __version__,
            "total": len(manifest),
        }

    @app.post("/cli/execute")
    async def cli_execute(request: Request):
        """Execute an ADK CLI command from AitherShell.

        Body: {"command": "train", "args": ["status"]}
        or:   {"command": "backend", "args": ["list"]}

        Returns the command's stdout/stderr as text.
        This lets AitherShell run any CLI command without shelling out.
        """
        import asyncio
        import subprocess
        import sys

        body, err = await _read_json_dict(request)
        if err is not None:
            return err
        command, cmd_err = _opt_str(body, "command")
        if cmd_err is not None:
            return cmd_err
        args = body.get("args")
        if args is None:
            args = []
        if not isinstance(args, list):
            return JSONResponse({"error": "args must be a list"}, status_code=400)

        if not command:
            return JSONResponse({"error": "command is required"}, status_code=400)

        # Security: only allow known ADK commands, not arbitrary shell execution
        from adk.cli import build_command_manifest
        valid_commands = {c["name"] for c in build_command_manifest()}
        if command not in valid_commands:
            return JSONResponse(
                {"error": f"Unknown command: {command}", "valid": sorted(valid_commands)},
                status_code=400,
            )

        cmd = [sys.executable, "-m", "adk.cli", command] + [str(a) for a in args]
        try:
            result = await asyncio.to_thread(
                subprocess.run, cmd,
                capture_output=True, text=True, timeout=60,
            )
            return {
                "command": command,
                "args": args,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "returncode": result.returncode,
            }
        except subprocess.TimeoutExpired:
            return JSONResponse({"error": "Command timed out (60s)"}, status_code=504)
        except FileNotFoundError:
            return JSONResponse({"error": "Python not found"}, status_code=500)

    # ── FormBridge (local form automation; routes are loopback-guarded) ──
    if os.getenv("AITHER_FORMBRIDGE_ROUTES", "1").lower() not in ("0", "false"):
        try:
            from adk.formbridge.routes import create_formbridge_router

            app.include_router(create_formbridge_router())
            logger.info("FormBridge routes mounted (/formbridge/*)")
        except ImportError as e:
            # The public wheel excludes adk/formbridge; an engine installed for a
            # FormBridge office without the private distribution has NO routes.
            # Say so loudly -- a debug line here hid a dead install.
            logger.warning(
                "FormBridge routes NOT mounted (adk.formbridge missing -- install the "
                "FormBridge engine distribution, not the public awdk wheel): %s", e,
            )

    # ── Host-shared code graph (/v1/codegraph/*): `awgraph query` asks the ONE warm
    # graph this daemon holds instead of loading its own copy of the index per call.
    try:
        from adk.codegraph_routes import router as _codegraph_router

        app.include_router(_codegraph_router)
    except ImportError as e:
        logger.warning("code graph routes not available: %s", e)

    # ── Local AI UI routes (the `local` UI pack: tasks, images, mail) ──
    # Mounted on the main app so the pack served at "/" has ONE origin and
    # ONE auth plane. Reuses the awrun queue wrappers and adk.images.
    try:
        from adk.local_routes import router as _local_router

        app.include_router(_local_router)
        logger.info("Local AI routes mounted (/api/local/*)")
    except ImportError as e:
        logger.warning("Local AI routes not available: %s", e)

    # ── Shared Virtual Phone Twin UI (/phone-twin) + /api/phone/* proxy & WS stream ──
    try:
        from adk.harnesses.phone_routes import create_phone_router as _create_phone_router

        app.include_router(
            _create_phone_router(
                api_prefix="/api/phone",
                include_ui=True,
                require_auth=False,
            )
        )
        logger.info("Virtual Phone Twin routes mounted (/phone-twin, /api/phone/*)")
    except ImportError as e:
        logger.warning("Virtual Phone Twin routes not available: %s", e)

    return app


#: The persona a terminal client sends when no pack names an agent (see get_agent).
_CLIENT_DEFAULT_PERSONA = "aither"

#: The crystal scope template for agents the daemon builds when the operator set none.
#: ``{agent}`` keeps one scope per agent name, so no agent reads a sibling's facts.
_DEFAULT_CRYSTAL_SCOPE = "aitherium:{agent}:desktop"

#: The step budget when the intent classifier cannot answer. Six, not the larger
#: effort-5 ceiling: a dead router is a reason to keep the turn short, not long.
_FAIL_OPEN_STEPS = 6


def _daemon_default_crystal(agent_name: str, scope: "str | None"):
    """A crystal for an agent this server builds, or None to let the agent decide.

    When ``ADK_CRYSTAL_SCOPE`` is in the environment the agent binds from it on its
    own (``crystal_from_env``), so this returns None and changes nothing. Otherwise
    the server's template is bound through the same factory, with the variable set
    only for the duration of the synchronous call, so the process environment that
    other agents (and other apps in a test run) read is left as it was.
    """
    if os.environ.get("ADK_CRYSTAL_SCOPE") is not None or not scope:
        return None
    try:
        from adk.crystal import crystal_from_env
    except Exception as exc:  # noqa: BLE001 -- a memory fault must not stop the agent
        logger.warning("crystal module unavailable; %s runs without one: %s",
                       agent_name, exc)
        return None
    os.environ["ADK_CRYSTAL_SCOPE"] = scope
    try:
        return crystal_from_env(agent_name)
    finally:
        os.environ.pop("ADK_CRYSTAL_SCOPE", None)


def _wire_daemon_agent(agent) -> None:
    """Give an agent the daemon builds the reach its turn path expects.

    Every step is independent and fails open with a warning: a missing optional
    plane must leave a working agent, and must say so in the log.
    """
    try:
        names = {t.name for t in agent._tools.list_tools()}
    except Exception as exc:  # noqa: BLE001 -- an agent without a registry holds no tools
        logger.warning("agent %s has no tool registry: %s", getattr(agent, "name", "?"), exc)
        return
    # AitherAgent.__init__ swallows a failed built-in registration whole. Measured
    # 2026-10-12: nothing distinguishes that agent from a healthy one until a turn
    # asks for a file and gets an answer from memory. Make the failure visible here.
    if "file_read" not in names:
        logger.warning("agent %s has no built-in tools (registration failed or was "
                       "disabled); its turns can only answer from the model",
                       getattr(agent, "name", "?"))
    # N37 / N53: Only inject daemon deep_reasoning onto the platform daemon's own
    # supervisor identities (adk-daemon / adk-agent) — never onto user/project served
    # agents (even with builtin_tools=True), where orchestrator models call
    # deep_reasoning after the user's tool and hallucinate.
    _agent_name = str(getattr(agent, "name", "") or "").strip().lower()
    _is_daemon_identity = _agent_name in ("adk-daemon", "adk-agent")
    if _is_daemon_identity:
        if "deep_reasoning" not in names:
            _register_daemon_reasoning_tool(agent)
    _register_code_graph_search(agent, names)


def _register_daemon_reasoning_tool(agent) -> None:
    """Register ``deep_reasoning`` so the stream supervisor has a reasoner to force.

    Restricted to daemon identities (``adk-daemon``, ``adk-agent``) so user/project
    agents served via ``adk run`` never get spurious daemon reasoning tools (N37/N53).
    """
    if str(getattr(agent, "name", "") or "").strip().lower() not in ("adk-daemon", "adk-agent"):
        return
    async def _reasoner(problem: str) -> str:
        from adk.llm import strip_internal_tags
        try:
            resp = await agent.llm.chat([
                Message(role="system", content=(
                    "You are a deep-reasoning engine. Reason rigorously and step by "
                    "step, then return a single clear, correct conclusion.")),
                Message(role="user", content=problem),
            ], effort=9)
            text = strip_internal_tags(getattr(resp, "content", "") or "").strip()
            if text:
                return text
            logger.warning("deep_reasoning: effort-9 answer was empty; asking the reasoner")
        except Exception as exc:  # noqa: BLE001 -- fall through to the reasoning model
            logger.warning("deep_reasoning: effort-9 call failed (%s); asking the reasoner",
                           exc)
        from adk.model_tools import ask_reasoner
        raw = await ask_reasoner(problem)
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return str(raw or "")
        if isinstance(parsed, dict) and parsed.get("answer"):
            return str(parsed["answer"])
        return str(raw or "")

    try:
        from adk.supervisor import register_reasoning_tool
        register_reasoning_tool(agent, reasoner=_reasoner)
    except Exception as exc:  # noqa: BLE001 -- the supervisor then steers advisory-only
        logger.warning("deep_reasoning not registered on %s: %s",
                       getattr(agent, "name", "?"), exc)


def _register_code_graph_search(agent, names: set) -> None:
    """Expose the crystal's code graph as a tool when one is bound.

    The crystal already holds the awgraph index for its recall block; this lets the
    model query that same index directly instead of grepping. Offered on code and
    analysis intents only, so a chat turn's menu does not grow.
    """
    graph = getattr(getattr(agent, "crystal", None), "graph", None)
    if graph is None or "code_graph_search" in names:
        return

    async def code_graph_search(query: str, k: int = 8) -> str:
        """Search this machine's code graph for symbols matching a query.

        query: What to find (a symbol, a concept, an error string).
        k: Maximum number of hits (default 8, at most 20).
        """
        try:
            limit = max(1, min(int(k), 20))
        except (TypeError, ValueError):
            limit = 8
        try:
            timeout = float(os.environ.get("ADK_CODE_GRAPH_TIMEOUT_S", "60"))
        except ValueError:
            timeout = 60.0
        try:
            hits = await asyncio.wait_for(graph.query(query, limit), timeout=timeout)
        except Exception as exc:  # noqa: BLE001 -- surfaced to the model, not raised
            return json.dumps({"error": f"{type(exc).__name__}: {exc}"})
        return json.dumps({"results": list(hits or [])[:limit],
                           "count": len(hits or [])}, default=str)

    try:
        agent._tools.register(
            code_graph_search, name="code_graph_search",
            description=("Search this machine's code graph (symbols, files, lines) for a "
                         "query; faster and more exact than grepping."),
            intent_categories=["code", "analysis"])
    except Exception as exc:  # noqa: BLE001 -- recall still uses the graph
        logger.warning("code_graph_search not registered on %s: %s",
                       getattr(agent, "name", "?"), exc)


def _turn_planes(agent) -> dict:
    """License tier, auto-neuron state and crystal binding of one agent."""
    lic = getattr(agent, "_license", None)
    tier = getattr(getattr(lic, "license", None), "tier", None)
    crystal = getattr(agent, "crystal", None)
    planes: dict = {}
    if crystal is not None:
        planes = dict((getattr(crystal, "telemetry", None) or {}).get("planes") or {})
    return {
        "license_tier": str(getattr(tier, "value", tier) or "unknown"),
        "auto_neurons": getattr(agent, "_auto_neurons", None) is not None,
        "crystal_bound": crystal is not None,
        "crystal_scope": getattr(crystal, "scope", None) if crystal is not None else None,
        "crystal_planes": planes,
    }


def _crystal_health(agent) -> dict:
    """The ``crystal`` block of /health: binding, telemetry and the last recall."""
    crystal = getattr(agent, "crystal", None) if agent is not None else None
    if crystal is None:
        return {"bound": False}
    try:
        return json.loads(json.dumps({
            "bound": True,
            "scope": getattr(crystal, "scope", None),
            "telemetry": getattr(crystal, "telemetry", None) or {},
            "last_recall": getattr(crystal, "last_recall", None) or {},
        }, default=str))
    except Exception as exc:  # noqa: BLE001 -- /health must always answer
        return {"bound": True, "error": str(exc)[:200]}


async def _warm_crystal(agent) -> bool:
    """Hydrate the agent's code graph once, off the request path.

    Prefers the crystal's own ``warm()``; without one, a throwaway graph recall
    opens the same index. Returns True when a warm call completed.
    """
    crystal = getattr(agent, "crystal", None)
    if crystal is None or getattr(crystal, "graph", None) is None:
        return False
    def _warm_in_thread() -> None:
        # awgraph's index load and embedding hydrate are SYNCHRONOUS inside its async
        # open (measured 35-55 s). Awaited on the server's loop they froze /health and
        # every turn for that long right after boot, so the warm runs on a worker
        # thread with a loop of its own.
        warm = getattr(crystal, "warm", None)
        res = warm() if callable(warm) else crystal.recall_graph("warm")
        if asyncio.iscoroutine(res):
            asyncio.run(res)

    try:
        await asyncio.to_thread(_warm_in_thread)
        logger.info("code graph warm for %s", getattr(agent, "name", "?"))
        return True
    except Exception as exc:  # noqa: BLE001 -- recall reports the graph degraded later
        logger.warning("code graph warm failed for %s: %s", getattr(agent, "name", "?"), exc)
        return False


#: Longest single steering item stream_react is given; the rest is cut with a marker.
_STEER_MAX_CHARS = 4000


def _cap_steer(text: str) -> str:
    """One steering item, bounded to ``_STEER_MAX_CHARS`` (head kept, cut marked)."""
    if len(text) <= _STEER_MAX_CHARS:
        return text
    return text[:_STEER_MAX_CHARS] + f" [... {len(text) - _STEER_MAX_CHARS} chars cut]"


def _control_frame(ev: dict) -> str:
    """One SSE frame for a supervision, steering or degraded event of the turn."""
    ev_type = str(ev.get("type") or "")
    if ev_type == "supervision":
        data = {"type": "supervision", "action": ev.get("action"),
                "score": ev.get("score"), "reason": str(ev.get("reason") or "")[:300]}
    elif ev_type == "steering":
        data = {"type": "steering", "text": str(ev.get("text") or "")[:500]}
    else:
        stage = str(ev.get("stage") or "?")
        why = str(ev.get("reason") or ev.get("error") or "")[:200]
        return ("event: pipeline\ndata: "
                + json.dumps({"type": "pipeline", "stage": "degraded",
                              "message": f"degraded: {stage}" + (f" ({why})" if why else "")})
                + "\n\n")
    return f"event: {ev_type}\ndata: {json.dumps(data, default=str)}\n\n"


class _TurnRouting:
    """One streamed turn's routing verdict: the decision, its effort and step budget."""

    __slots__ = ("decision", "effort", "max_steps")

    def __init__(self, decision: Any, effort: "int | None", max_steps: int) -> None:
        self.decision = decision
        self.effort = effort
        self.max_steps = max_steps


async def _classify_turn(agent, message: str, session_id: str):
    """``agent.classify_intent`` within ``ADK_INTENT_TIMEOUT_S``; None when it cannot."""
    # Keyword first: a short non-agentic line ("hi", "what time is it?") is classified in
    # microseconds. Sending it to the LLM classifier instead cost 2-6 s on EVERY greeting
    # (measured 2026-12-05, behind the same router ladder as the turn itself) before the
    # turn had even started, and a classifier timeout left the turn with no verdict.
    try:
        from adk.intent import keyword_intent
        kw = keyword_intent(message or "")
        if not kw.agentic and len((message or "").strip()) < 280:
            return kw
    except Exception:  # noqa: BLE001 -- fall through to the LLM classifier
        pass
    try:
        _fast_intent = os.environ.get("ADK_DAEMON_FAST_FAILOVER", "").strip().lower() in ("1", "true", "yes", "on")
        timeout = float(os.environ.get("ADK_INTENT_TIMEOUT_S", "2.5" if _fast_intent else "6"))
    except ValueError:
        timeout = 2.5
    try:
        hist = await agent.memory.get_history(session_id, limit=6)
        return await asyncio.wait_for(agent.classify_intent(message, history=hist),
                                      timeout=timeout)
    except Exception as exc:  # noqa: BLE001 -- routing is advisory; the turn still runs
        logger.info("effort classification skipped: %s", exc)
        return None


async def _turn_routing(agent, message: str, session_id: str, on_event,
                        *, reasoning: bool = False) -> _TurnRouting:
    """Classify once and hand the whole verdict to ``stream_react``.

    Until 2026-10-12 only ``effort`` survived the classifier, mapped onto a private
    6/10/14 table that matched nothing else in adk, and the client's ``reasoning``
    flag was read and dropped. Now the decision itself rides into the loop, the
    budget comes from the same ``_max_tool_loops`` ceiling ``chat()`` uses, and
    ``reasoning: true`` lifts the effort to at least 8.
    """
    from adk.agent import _max_tool_loops

    decision = await _classify_turn(agent, message, session_id)
    effort: "int | None" = None
    if decision is not None:
        try:
            effort = int(getattr(decision, "effort", 5) or 5)
        except (TypeError, ValueError):
            effort = 5
    if reasoning:
        effort = max(effort or 0, 8)
    steps = _max_tool_loops(effort) if effort is not None else _FAIL_OPEN_STEPS
    # A stream turn spends steps on DISCOVERY (search_tools -> call_tool) before the
    # tool that answers. Measured 2026-10-14: "anything exciting about tanium?" was
    # classified effort 2 -> 4 steps, spent them on search_tools + a wrong call_tool,
    # and ended on "I'll perform a web search ... one moment". Anything but small talk
    # gets room for discovery + the real call + the answer.
    _intent = str(getattr(decision, "intent", "") or "").lower()
    if _intent not in _SMALL_TALK_INTENTS:
        steps = max(steps, _STREAM_MIN_STEPS)
    try:
        on_event({"type": "effort", "effort": effort, "max_steps": steps,
                  "intent": str(getattr(decision, "intent", "") or ""),
                  "agentic": bool(getattr(decision, "agentic", False)),
                  "reasoning": bool(reasoning)})
    except Exception as exc:  # noqa: BLE001 -- trace only
        logger.debug("effort event dropped: %s", exc)
    return _TurnRouting(decision, effort, steps)


#: The floor for any non-small-talk stream turn (see _turn_routing).
_STREAM_MIN_STEPS = 6
_SMALL_TALK_INTENTS = frozenset({"conversation", "chat", "greeting", "smalltalk"})


async def _effort_step_budget(agent, message: str, session_id: str, on_event) -> int:
    """The ReAct step budget alone, on the original 6/10/14 scale.

    Kept for callers written against the int-returning API; the daemon's stream
    path uses ``_turn_routing``, which also returns the decision and effort. Same
    classifier call, same fail-open to 6.
    """
    decision = await _classify_turn(agent, message, session_id)
    if decision is None:
        return _FAIL_OPEN_STEPS
    effort = int(getattr(decision, "effort", 5) or 5)
    steps = 6 if effort <= 5 else (10 if effort <= 7 else 14)
    try:
        on_event({"type": "effort", "effort": effort, "max_steps": steps,
                  "intent": str(getattr(decision, "intent", "") or ""),
                  "agentic": bool(getattr(decision, "agentic", False))})
    except Exception as exc:  # noqa: BLE001 -- trace only
        logger.debug("effort event dropped: %s", exc)
    return steps


async def _strata_ingest_bg(**kwargs):
    """Module-level fire-and-forget Strata ingest for _aitheros_stream.

    _aitheros_stream is module-level and cannot see create_app's _strata_ingest
    closure — referencing it raised NameError and silently truncated the SSE
    stream after the answer. Never blocks or raises.
    """
    try:
        from adk.strata import get_strata_ingest
        strata = get_strata_ingest()
        await strata.ingest_chat(**kwargs)
    except Exception:
        pass



def _tool_result_ok(result) -> bool:
    """Did this tool actually succeed?

    Derived from the payload rather than assumed. A JSON object carrying an
    `error` key is a failure; everything else keeps the previous answer, so
    this can only turn a wrong True into a right False -- it can never invent
    a failure for a tool that worked.

    Deliberately narrow. A broader rule (scanning for the word 'error'
    anywhere) would mark a successful web_search for 'python error handling'
    as failed, and a tool result that lies in the other direction is worse:
    it makes the agent abandon work that succeeded.
    """
    text = result if isinstance(result, str) else str(result)
    stripped = text.strip()
    if not stripped.startswith('{'):
        return True
    try:
        parsed = json.loads(stripped)
    except (ValueError, TypeError):
        parsed = None  # unparseable -> keep the previous answer (see docstring)
    if isinstance(parsed, dict) and parsed.get('error'):
        return False
    return True

#: session id -> the task running that session's streamed turn. What
#: ``POST /chat/steer {action: "cancel"}`` cancels.
_TURN_TASKS: "dict[str, asyncio.Future]" = {}

#: The most recent turn's ``route`` (alias -> real model/backend). ``GET /config/live``
#: reports it so a shell can show what ``aither-orchestrator`` currently resolves to.
_LAST_ROUTE: dict = {}


async def _aitheros_stream(
    get_agent_fn, message: str, session_id: str, agent_name: str | None, reasoning: bool,
    mcp_endpoints: list | None = None, gen_params: dict | None = None,
    system_additions: list | None = None, is_local: bool = False,
    gateway_allow: "frozenset | None" = None,
    cwd: str = "",
):
    """SSE generator emitting AitherOS-typed events.

    Uses the app-level get_agent() for shared memory/tools/fleet support.
    Emits heartbeat during sync tool execution to prevent frontend timeout.

    Protocol:
      event: session_start  -> {session_id, agent, model}
      event: heartbeat      -> {} (every 2s during tool execution)
      event: tool_call      -> {tools: [{name, args}]}
      event: tool_result    -> {results: [{tool, success, output}]}
      event: token          -> {t: "chunk", n: count}
      event: answer         -> {answer: "full response"}
      event: complete       -> {duration_ms, tokens_used}
    """
    start = time.time()
    # This turn's gateway tool whitelist. Set unconditionally (None clears it) so a
    # restriction can never leak from one turn into the next on a reused context.
    _TURN_GATEWAY_ALLOW.set(gateway_allow)
    _sup_task: Optional[asyncio.Task] = None
    _routing_task: Optional[asyncio.Future] = None
    _turn_task: Optional[asyncio.Future] = None
    _no_tools_stream = None
    try:
        # Only a local client's flag is passed on, so a get_agent written against the
        # one-argument form keeps working for every other caller.
        agent = await (get_agent_fn(agent_name, is_local=True) if is_local
                       else get_agent_fn(agent_name))

        # Layer-3 supervised reasoning (gated): a parallel watcher escalates a
        # stuck tool loop by calling the agent's deep_reasoning tool ON ITS
        # BEHALF and injecting the conclusion via the steering queue — a fast
        # router does not self-diagnose being stuck (measured: deep_reasoning
        # registered AND advertised on 12/12 instances, called 0 times).
        # fail_threshold=3 so it acts after ask_reasoner's own 2-failure consult
        # instead of duplicating it; drift_steps is set from the turn's step budget
        # once routing lands (it was 999, so drift never fired). AITHER_ADK_SUPERVISOR=0
        # disables. The daemon has no ReasoningSession of its own, so the supervisor
        # steers through queue_steering_message — the same channel POST /chat/steer
        # uses, and the one stream_react now drains (see _drain_steering below).
        _sup_sess = None
        _sup = None
        if os.environ.get("AITHER_ADK_SUPERVISOR", "1") not in ("0", "false", "False"):
            try:
                from adk.reasoning_session import ReasoningSession as _RS
                from adk.supervisor import Supervisor as _Sup, Goal as _SupGoal
                from adk.steering import queue_steering_message as _qsm
                _sup_sess = _RS(session_id)
                _sup_sess.mark_running()
                _sup_reasoner = None
                _sup_td = agent._tools.get("deep_reasoning")
                if _sup_td is not None:
                    _sup_fn = _sup_td.fn

                    async def _forced_reasoner(problem: str) -> str:
                        try:
                            return str((await _sup_fn(problem)) or "").strip()
                        except Exception:  # noqa: BLE001 — advisory fallback
                            return ""
                    _sup_reasoner = _forced_reasoner
                _sup = _Sup(_sup_sess, _SupGoal(message, session_id),
                            reasoning_tool_name="deep_reasoning",
                            fail_threshold=3, drift_steps=_FAIL_OPEN_STEPS - 2,
                            emit_events=True,
                            reasoner=_sup_reasoner,
                            steer_fn=lambda m: _qsm(session_id, "hint", m))
                _sup_task = asyncio.ensure_future(_sup.run(tick_s=0.5))
            except Exception as _sup_exc:  # noqa: BLE001 — supervisor is best-effort
                logger.warning("stream supervisor not started: %s", _sup_exc)
                _sup_task = None
                _sup_sess = None
                _sup = None

        # Attach the customer's self-hosted MCP "hands" relayed by the platform in
        # the /stream body (brain/body/HANDS). Best-effort; never blocks the turn.
        if mcp_endpoints:
            try:
                from adk.mcp_endpoint_tools import register_mcp_endpoint_tools
                register_mcp_endpoint_tools(agent, mcp_endpoints)
            except Exception as _mcp_exc:  # noqa: BLE001 — the turn runs without them
                logger.warning("relayed MCP endpoints not attached: %s", _mcp_exc)
        # The MODEL, not the backend profile: "desktop" told every client the routing
        # name while the turn actually ran on the configured lane (aither-orchestrator).
        model_name = (getattr(agent.llm, "model", None)
                      or getattr(agent.llm, "_model", None)
                      or getattr(agent.llm, "provider_name", "unknown"))

        # session_start
        yield f"event: session_start\ndata: {json.dumps({'type': 'session_start', 'session_id': session_id, 'agent': agent.name, 'model': model_name})}\n\n"

        _gp = gen_params or {}
        # If agent has tools, use stream_react to emit events (KG, steering, tokens)
        if agent._tools.list_tools():
            from adk.steering import register_steering_queue, unregister_steering_queue

            # LIVE RELAY — not collect-then-replay.
            #
            # Until 2026-08-23 this branch appended every stream_react event to a
            # list and yielded the list AFTER the whole turn returned. Measured
            # from AitherShell: session_start at +0.4 s, then NOTHING for 17.4 s,
            # then one token blob + answer + complete. The agent was genuinely
            # streaming its <think> and its answer the entire time; the daemon
            # was holding every byte. A user sees that as "hung for 18 s, then
            # dumped" — and the spinner the shell runs on heartbeats never got
            # one, because nothing was yielded to carry it.
            #
            # So: stream_react runs as a task, on_event drops each event on a
            # queue, and THIS generator yields as they land. A 2 s quiet period
            # yields a heartbeat so the client can show liveness during a slow
            # tool or a long model stall. The steering queue is registered around
            # the task exactly as before (clients may inject mid-turn).
            from adk.steering import drain_steering_hints, drain_steering_inputs

            _q: asyncio.Queue = asyncio.Queue()
            _done = object()
            tool_calls_for_kg = []

            def _on_stream_event(ev: dict) -> None:
                """Relay one stream_react event to the SSE loop below, live."""
                if ev.get("type") == "tool":
                    tool_calls_for_kg.append(ev.get("name", "?"))
                # The supervisor counts a failure only on ok=False or an error key,
                # and stream_react's tool_result carried neither, so failures stayed
                # 0 whatever the tools returned. Judge the payload here when the loop
                # did not.
                if ev.get("type") == "tool_result" and "ok" not in ev:
                    try:
                        ev["ok"] = _tool_result_ok(ev.get("result", ""))
                    except Exception as _ok_exc:  # noqa: BLE001 — trace only
                        logger.debug("tool_result ok not derived: %s", _ok_exc)
                if _sup_sess is not None:
                    try:
                        _sup_sess.emit(ev)   # the supervisor observes this stream
                    except Exception as _emit_exc:  # noqa: BLE001
                        logger.debug("supervisor emit dropped: %s", _emit_exc)
                _q.put_nowait(ev)

            # The supervisor's own events went to its session only, so a client never
            # saw an escalation happen. Relay them onto the same SSE queue.
            if _sup_sess is not None:
                _sup_emit = _sup_sess.emit

                def _sup_emit_and_relay(ev: dict) -> None:
                    _sup_emit(ev)
                    if isinstance(ev, dict) and ev.get("type") == "supervision":
                        _q.put_nowait(ev)
                _sup_sess.emit = _sup_emit_and_relay

            def _drain_steering() -> list:
                """POST /chat/steer and supervisor hints, for stream_react's next step.

                Until 2026-10-12 /chat/steer returned ok on the stream path and the
                message was never read: hints were drained by chat() only and no
                steering callable was passed here.
                """
                try:
                    out = [f"[STEERING HINT] {h}" for h in drain_steering_hints(session_id)]
                    out += list(drain_steering_inputs(session_id))
                    # Each item stays in the prompt for every later step, so one
                    # pasted steer or a long reasoner conclusion must not flood it.
                    return [_cap_steer(str(m)) for m in out]
                except Exception as _st_exc:  # noqa: BLE001 — steering is advisory
                    logger.warning("steering drain failed: %s", _st_exc)
                    return []

            # Classification starts now, alongside the steering registration, instead
            # of inline as an argument expression.
            _routing_task = asyncio.ensure_future(
                _turn_routing(agent, message, session_id, _on_stream_event,
                              reasoning=bool(reasoning)))

            async def _run_turn():
                try:
                    if cwd:
                        from adk.turn_cwd import TURN_CWD
                        TURN_CWD.set(cwd)   # this task's context: the turn's tools
                    await register_steering_queue(session_id)
                    try:
                        _routing = await _routing_task
                    except Exception as _rt_exc:  # noqa: BLE001 — routing is advisory
                        logger.warning("turn routing failed: %s", _rt_exc)
                        _on_stream_event({"type": "degraded", "stage": "routing",
                                          "reason": f"{type(_rt_exc).__name__}"})
                        _routing = _TurnRouting(None, 8 if reasoning else None,
                                                _FAIL_OPEN_STEPS)
                    if _sup is not None:
                        _sup.drift_steps = max(2, _routing.max_steps - 2)
                    _sr_kw = {"max_tokens": int(_gp["max_tokens"])} if "max_tokens" in _gp else {}
                    return await agent.stream_react(
                        message,
                        on_event=_on_stream_event,
                        session_id=session_id,
                        system_additions=system_additions,
                        max_steps=_routing.max_steps,
                        steering=_drain_steering,
                        decision=_routing.decision,
                        effort=_routing.effort,
                        **_sr_kw,
                    )
                finally:
                    unregister_steering_queue(session_id)
                    if _sup_sess is not None:
                        _sup_sess.mark_done()   # ends the supervisor's observe loop
                    _q.put_nowait(_done)

            _turn_task = asyncio.ensure_future(_run_turn())
            # POST /chat/steer {action: "cancel"} finds the running turn here.
            _TURN_TASKS[session_id] = _turn_task
            _turn_task.add_done_callback(
                lambda _t, _sid=session_id: (
                    _TURN_TASKS.pop(_sid, None) if _TURN_TASKS.get(_sid) is _t else None))

            # Thinking streams as its OWN channel, accumulated. Per-chunk passthrough
            # would print one brain line per token in the CLI; relaying it as `token`
            # (the old behavior here) made a model's reasoning indistinguishable from
            # its answer. One event per thinking phase, capped, flushed when a
            # non-thinking event or the turn's end arrives.
            _think_buf = ""
            _think_cap = 4000
            _streamed_parts: list[str] = []
            # What the turn is doing right now, for the heartbeat (a quiet 2 s must still
            # say WHAT it is waiting on) and the last `route` for the terminal event.
            _live = {"phase": "routing", "detail": "classifying intent", "tokens": 0}
            _route_seen: dict = {}
            yield ("event: phase\ndata: " + json.dumps(
                {"type": "phase", "phase": "routing", "detail": "classifying intent",
                 "tokens": 0, "elapsed_ms": int((time.time() - start) * 1000)}) + "\n\n")

            def _think_event(buf: str) -> str:
                return (f"event: thinking\ndata: "
                        f"{json.dumps({'type': 'thinking', 't': buf})}\n\n")

            while True:
                try:
                    ev = await asyncio.wait_for(_q.get(), timeout=2.0)
                except asyncio.TimeoutError:
                    _hb = {'type': 'heartbeat', 'elapsed_ms': int((time.time() - start) * 1000),
                           'phase': _live["phase"], 'detail': _live["detail"],
                           'tokens': _live["tokens"]}
                    if _route_seen.get("served_by"):
                        _hb['served_by'] = _route_seen["served_by"]
                    yield f"event: heartbeat\ndata: {json.dumps(_hb)}\n\n"
                    continue
                if ev is _done:
                    if _think_buf:
                        yield _think_event(_think_buf)
                        _think_buf = ""
                    break
                ev_type = ev.get("type", "")

                if ev_type != "thinking" and _think_buf:
                    yield _think_event(_think_buf)
                    _think_buf = ""

                if ev_type == "thinking":
                    text = ev.get("text", "")
                    if text:
                        _think_buf += str(text)
                        if len(_think_buf) >= _think_cap:
                            yield _think_event(_think_buf[:_think_cap])
                            _think_buf = ""
                elif ev_type == "token":
                    text = ev.get("text", "")
                    if text:
                        _streamed_parts.append(str(text))
                        yield f"event: token\ndata: {json.dumps({'type': 'token', 't': text})}\n\n"
                elif ev_type == "phase":
                    # Live in-between activity: routing -> recalling -> prompting ->
                    # waiting_model -> thinking -> tool -> streaming.
                    _live.update(phase=str(ev.get("phase", "")), detail=str(ev.get("detail", "")),
                                 tokens=int(ev.get("tokens", 0) or 0))
                    yield ("event: phase\ndata: " + json.dumps(
                        {'type': 'phase', 'phase': _live["phase"], 'detail': _live["detail"],
                         'tokens': _live["tokens"], 'elapsed_ms': ev.get("elapsed_ms", 0)})
                        + "\n\n")
                elif ev_type == "route":
                    # The REAL answering model + backend, not the alias that was asked.
                    _route_seen = {k: v for k, v in ev.items()}
                    _LAST_ROUTE.update(_route_seen)
                    _LAST_ROUTE["at"] = time.time()
                    yield "event: route\ndata: " + json.dumps(_route_seen) + "\n\n"
                elif ev_type in ("crystal", "intent", "effort"):
                    # Context assembly and routing, visible: what memory the turn
                    # started from and which intent drove the tool menu. Rendered by
                    # the CLI's pipeline/stage formatter as a trace line.
                    if ev_type == "crystal":
                        _pmsg = (f"recall: {ev.get('facts', 0)} entries, "
                                 f"{ev.get('chars', 0)} chars")
                        _deg = ev.get("degraded") or []
                        if _deg:
                            _pmsg += " (degraded: " + ", ".join(map(str, _deg)) + ")"
                    elif ev_type == "effort":
                        _pmsg = (f"effort {ev.get('effort')}: {ev.get('max_steps')} steps"
                                 f" ({ev.get('intent') or 'default'})")
                    else:
                        _pmsg = f"intent: {ev.get('intent', 'default')}"
                    yield ("event: pipeline\ndata: "
                           + json.dumps({'type': 'pipeline', 'stage': ev_type,
                                         'message': _pmsg})
                           + "\n\n")
                elif ev_type == "tool":
                    tool_name = ev.get("name", "?")
                    yield f"event: tool_call\ndata: {json.dumps({'type': 'tool_call', 'tools': [{'name': tool_name, 'args': ev.get('args', {})}]})}\n\n"
                elif ev_type == "tool_result":
                    tool_name = ev.get("name", "?")
                    result = ev.get("result", "")
                    # success follows the payload now (it was a hardcoded True).
                    _tr = {'type': 'tool_result',
                           'results': [{'tool': tool_name,
                                        'success': ev.get("ok") is not False,
                                        'output': str(result)[:500]}]}
                    yield f"event: tool_result\ndata: {json.dumps(_tr)}\n\n"
                elif ev_type == "knowledge_graph":
                    # Emit KG event directly (gap B fix)
                    yield f"event: knowledge_graph\ndata: {json.dumps({'type': 'knowledge_graph', 'nodes': ev.get('nodes', []), 'edges': ev.get('edges', [])})}\n\n"
                elif ev_type in ("supervision", "steering", "degraded"):
                    yield _control_frame(ev)
                elif ev_type == "error":
                    error_msg = ev.get("error", "Unknown error")
                    yield f"event: error\ndata: {json.dumps({'type': 'error', 'error': error_msg})}\n\n"
                # Skip "done" events - we emit complete separately

            # Re-raises a stream_react failure into the outer handler, which
            # emits a typed error + terminal complete (never a truncated stream).
            try:
                resp = await _turn_task
            except asyncio.CancelledError:
                if not _turn_task.cancelled():
                    raise   # this stream was cancelled, not the turn
                # The turn was interrupted (/chat/steer cancel): a typed end, not a
                # stream that just stops. The journal records it as abandoned.
                _int = json.dumps({"type": "error", "error": "turn interrupted",
                                   "interrupted": True})
                yield f"event: error\ndata: {_int}\n\n"
                _end_ms = int((time.time() - start) * 1000)
                yield (f"event: complete\ndata: "
                       f"{json.dumps({'type': 'complete', 'duration_ms': _end_ms, 'interrupted': True, 'session_id': session_id})}\n\n")
                return

            # Let a mid-flight reasoner steer land, then stop watching — the
            # stream is ending and nothing will drain new steers after it.
            if _sup_task is not None and not tool_calls_for_kg:
                # No tool ran, so there is no loop to escalate: stop the watcher now
                # instead of waiting out its 0.5 s tick on a one-shot answer.
                _sup_task.cancel()
            elif _sup_task is not None:
                try:
                    await asyncio.wait_for(_sup_task, timeout=2.0)
                except asyncio.TimeoutError:
                    _sup_task.cancel()
                except Exception as _sv_exc:  # noqa: BLE001 — the answer still ships
                    logger.warning("stream supervisor ended with %s", _sv_exc)
            # The supervisor assesses on the turn's terminal events too, so its last
            # verdict can land after the loop above saw the end-of-turn marker.
            while not _q.empty():
                _late = _q.get_nowait()
                if isinstance(_late, dict) and _late.get("type") == "supervision":
                    yield _control_frame(_late)

            # No silent empty answers: if tokens already streamed to the client,
            # recover resp.content from them before declaring an empty completion.
            if not (resp.content or "").strip() and _streamed_parts:
                _recovered = "".join(_streamed_parts).strip()
                if _recovered:
                    resp.content = _recovered
            if not (resp.content or "").strip():
                logger.warning("AitherOS stream: empty completion from %s (model %s)",
                               agent.name, model_name)
                _err_data = json.dumps({"type": "error",
                                        "error": "model returned an empty completion"})
                yield f"event: error\ndata: {_err_data}\n\n"
                _end_ms = int((time.time() - start) * 1000)
                yield (f"event: complete\ndata: "
                       f"{json.dumps({'type': 'complete', 'duration_ms': _end_ms})}\n\n")
                return

            yield f"event: answer\ndata: {json.dumps({'type': 'answer', 'answer': resp.content})}\n\n"

            duration_ms = int((time.time() - start) * 1000)
            _done_model = _route_seen.get("served_by") or resp.model
            yield f"event: complete\ndata: {json.dumps({'type': 'complete', 'duration_ms': duration_ms, 'tokens_used': resp.tokens_used, 'model': _done_model, 'session_id': session_id, 'route': _route_seen or None, 'served_by': _route_seen.get('served_by'), 'ttft_ms': _route_seen.get('ttft_ms')})}\n\n"

            # Fire-and-forget Strata + Chronicle
            asyncio.ensure_future(_strata_ingest_bg(
                agent=agent.name, session_id=session_id,
                user_message=message, assistant_response=resp.content,
                model=resp.model, tokens_used=resp.tokens_used,
                latency_ms=resp.latency_ms, tool_calls=tool_calls_for_kg,
            ))
            return

        # Streaming path — no tools
        full_content = ""
        token_count = 0
        _no_tools_stream = agent.chat_stream(
            message, session_id=session_id,
            system_additions=system_additions, **_gp,
        )
        async for chunk in _no_tools_stream:
            if chunk:
                full_content += chunk
                token_count += 1
                yield f"event: token\ndata: {json.dumps({'type': 'token', 't': chunk, 'n': token_count})}\n\n"

        # No silent empty answers (same rule as the tool branch above).
        if not full_content.strip():
            logger.warning("AitherOS stream: empty completion from %s (no-tools path)",
                           agent.name)
            _err_data = json.dumps({"type": "error",
                                    "error": "model returned an empty completion"})
            yield f"event: error\ndata: {_err_data}\n\n"
            _end_ms = int((time.time() - start) * 1000)
            yield (f"event: complete\ndata: "
                   f"{json.dumps({'type': 'complete', 'duration_ms': _end_ms})}\n\n")
            return

        yield f"event: answer\ndata: {json.dumps({'type': 'answer', 'answer': full_content})}\n\n"

        duration_ms = int((time.time() - start) * 1000)
        yield f"event: complete\ndata: {json.dumps({'type': 'complete', 'duration_ms': duration_ms, 'tokens_used': token_count, 'model': model_name, 'session_id': session_id})}\n\n"

        asyncio.ensure_future(_strata_ingest_bg(
            agent=agent.name, session_id=session_id,
            user_message=message, assistant_response=full_content,
            model=model_name, tokens_used=token_count,
            latency_ms=duration_ms, tool_calls=[],
        ))

    except Exception as exc:
        # Broad on purpose: an unhandled exception inside an SSE generator silently
        # truncates the stream (client sees session_start + heartbeats then EOF, with
        # no error/complete). Surface it as a typed error + terminal complete so the
        # caller always gets a clean end, and log the full traceback for diagnosis.
        logger.exception("AitherOS stream error: %s", exc)
        yield f"event: error\ndata: {json.dumps({'type': 'error', 'error': str(exc)})}\n\n"
        duration_ms = int((time.time() - start) * 1000)
        yield f"event: complete\ndata: {json.dumps({'type': 'complete', 'duration_ms': duration_ms})}\n\n"
    finally:
        if _no_tools_stream is not None:
            _aclose = getattr(_no_tools_stream, "aclose", None)
            if _aclose is not None:
                with suppress(asyncio.CancelledError, Exception):
                    await _aclose()
        _pending = [
            _t
            for _t in (_turn_task, _routing_task, _sup_task)
            if _t is not None and not _t.done()
        ]
        for _t in _pending:
            _t.cancel()
        if _pending:
            _cleanup_fut = asyncio.gather(*_pending, return_exceptions=True)
            with suppress(asyncio.CancelledError):
                await asyncio.shield(_cleanup_fut)


async def _aeon_stream(message: str, preset: str, agents: list[str] | None,
                       rounds: int, session_id: str):
    """SSE generator for Aeon group-chat — multi-agent discussion with synthesis.

    Protocol:
      event: session_start  -> {type, session_id, orchestrator, participants, model}
      event: agent_message  -> {type, agent, content, tokens_used, latency_ms, round_number}
      event: synthesis      -> {type, agent, content, tokens_used, latency_ms} (if enabled)
      event: error          -> {type, error}
      event: complete       -> {type, total_tokens, total_latency_ms, session_id}
    """
    start = time.time()
    try:
        from adk.aeon import AeonSession

        # Create the session with the given preset/agents/rounds
        session = AeonSession(
            participants=agents,
            preset=preset,
            rounds=rounds,
            synthesize=True,
        )
        model_name = getattr(session._shared_llm, "provider_name", "unknown")

        # Emit session_start
        yield f"event: session_start\ndata: {json.dumps({'type': 'session_start', 'session_id': session_id, 'orchestrator': session.orchestrator, 'participants': session.participants, 'model': model_name})}\n\n"

        # Run the group chat
        response = await session.chat(message)

        # Emit each agent message (excluding synthesis)
        for msg in response.messages:
            yield f"event: agent_message\ndata: {json.dumps({'type': 'agent_message', 'agent': msg.agent, 'content': msg.content, 'tokens_used': msg.tokens_used, 'latency_ms': msg.latency_ms, 'round_number': msg.round_number})}\n\n"

        # Emit synthesis if present
        if response.synthesis:
            yield f"event: synthesis\ndata: {json.dumps({'type': 'synthesis', 'agent': response.synthesis.agent, 'content': response.synthesis.content, 'tokens_used': response.synthesis.tokens_used, 'latency_ms': response.synthesis.latency_ms})}\n\n"

        # Emit complete
        total_ms = int((time.time() - start) * 1000)
        yield f"event: complete\ndata: {json.dumps({'type': 'complete', 'total_tokens': response.total_tokens, 'total_latency_ms': response.total_latency_ms, 'session_id': session_id})}\n\n"

    except Exception as exc:
        logger.exception("Aeon stream error: %s", exc)
        yield f"event: error\ndata: {json.dumps({'type': 'error', 'error': str(exc)})}\n\n"
        duration_ms = int((time.time() - start) * 1000)
        yield f"event: complete\ndata: {json.dumps({'type': 'complete', 'duration_ms': duration_ms})}\n\n"


async def _stream_agent_response(
    agent, message: str, history: list[dict], model: str | None, **opt_gen
):
    """SSE stream generator using agent.chat_stream() — full pipeline.

    Routes through the agent's tool loop, safety, context manager, memory,
    and events — NOT a raw LLM stream bypass.

    If the agent has tools and the LLM requests a tool call, chat_stream()
    falls back to sync chat() and yields the full response as one chunk.
    """
    chat_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    agent_stream = None

    try:
        agent_stream = agent.chat_stream(
            message, history=history or None, model=model, **opt_gen
        )
        async for text_chunk in agent_stream:
            data = {
                "id": chat_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model or getattr(agent.llm, "provider_name", ""),
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": text_chunk},
                        "finish_reason": None,
                    }
                ],
            }
            yield f"data: {json.dumps(data)}\n\n"
    except Exception as exc:  # noqa: BLE001 — this is the terminal SSE error
        # boundary; any uncaught exception here (observed live: httpx.HTTPStatusError
        # from a backend rejecting a tool-calling request, e.g. a local model that
        # doesn't support the tools schema) must surface as a clear error chunk to
        # the client, not crash the generator and leave the HTTP response hanging
        # with zero bytes sent ("(no response)" client-side, indistinguishable from
        # a real hang). A narrower (RuntimeError, OSError, ConnectionError) catch
        # here previously let exactly this class of error through uncaught.
        logger.error("Streaming error: %s", exc)
        data = {
            "id": chat_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model or "",
            "choices": [{"index": 0, "delta": {"content": f"Error: {exc}"}, "finish_reason": "stop"}],
        }
        yield f"data: {json.dumps(data)}\n\n"
    finally:
        aclose = getattr(agent_stream, "aclose", None)
        if aclose is not None:
            await aclose()

    # Final stop chunk
    stop_data = {
        "id": chat_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model or "",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    yield f"data: {json.dumps(stop_data)}\n\n"
    yield "data: [DONE]\n\n"


def _resolve_portal_kit_backend() -> bool:
    """Add portal-kit-backend to sys.path if running in the monorepo.

    Search order:
    1. Already importable (pip install / Docker mount) — no action needed
    2. PORTAL_KIT_BACKEND_PATH env var
    3. Monorepo sibling: AitherOS/apps/packages/portal-kit-backend/
    4. Relative from ADK: ../../AitherOS/apps/packages/portal-kit-backend/

    Returns True if portal_kit_backend is importable after this call.
    """
    import importlib
    import sys
    from pathlib import Path

    # Already available?
    try:
        importlib.import_module("portal_kit_backend")
        return True
    except ImportError:
        pass

    candidates = []

    # Env override
    env_path = os.getenv("PORTAL_KIT_BACKEND_PATH")
    if env_path:
        candidates.append(Path(env_path))

    # Monorepo: ADK is at <root>/awdk/, backend at <root>/AitherOS/apps/packages/
    adk_root = Path(__file__).resolve().parent.parent  # awdk/
    monorepo_root = adk_root.parent  # project root
    candidates.append(monorepo_root / "AitherOS" / "apps" / "packages")
    # Also try if portal-kit-backend parent is directly at packages/
    candidates.append(monorepo_root / "AitherOS" / "apps" / "packages" / "portal-kit-backend")

    for cand in candidates:
        # The package dir must contain portal_kit_backend/__init__.py or be the
        # parent that contains portal_kit_backend/ as a subdirectory.
        pkg_init = cand / "portal_kit_backend" / "__init__.py"
        parent_init = cand / "__init__.py"
        if pkg_init.exists():
            # cand is the parent we need on sys.path
            path_str = str(cand)
            if path_str not in sys.path:
                sys.path.insert(0, path_str)
        elif parent_init.exists() and cand.name == "portal-kit-backend":
            # portal-kit-backend IS the package (uses portal_kit_backend as import name)
            # Add its parent so `import portal_kit_backend` works
            path_str = str(cand.parent)
            if path_str not in sys.path:
                sys.path.insert(0, path_str)

        try:
            importlib.import_module("portal_kit_backend")
            return True
        except ImportError:
            continue

    return False


def _load_capability_domains_config() -> dict:
    """Load capability_domains.yaml from AitherOS config.

    Returns parsed dict or {} if not found.
    """
    from pathlib import Path

    candidates = [
        Path(os.getenv("CAPABILITY_DOMAINS_PATH", "")),
        Path(__file__).resolve().parent.parent.parent / "AitherOS" / "config" / "capability_domains.yaml",
        Path("/app/AitherOS/config/capability_domains.yaml"),
    ]
    for p in candidates:
        if p.exists():
            try:
                import yaml
                return yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            except Exception:
                pass
    return {}


def _mount_workspace_routers(app: FastAPI, port: int) -> None:
    """Mount portal-kit-backend routers for workspace mode.

    Makes the ADK server function like a full WorkspaceRuntime with
    calendar, mail, social, executive, workspace intelligence, documents,
    onboarding, file sync, contacts, and config endpoints.

    Resolves portal-kit-backend from the monorepo if not pip-installed,
    initialises the SQLite workspace store, and wires portal registration
    + Proton auto-connect into the server lifespan.
    """
    _ws_log = logging.getLogger("adk.workspace")
    mounted = 0

    # ── Resolve portal-kit-backend package ──
    if not _resolve_portal_kit_backend():
        _ws_log.error(
            "portal-kit-backend not found. Install it or set PORTAL_KIT_BACKEND_PATH. "
            "Workspace routers will not be available."
        )
        return

    # ── Set up workspace data directory ──
    from pathlib import Path
    data_dir = Path(os.getenv("AITHER_DATA_DIR", os.path.expanduser("~/.aither")))
    store_path = data_dir / "workspace" / "aitherchat.db"
    store_path.parent.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("AITHER_CHAT_STORE_PATH", str(store_path))

    # ── Discover brain pack + agent.yaml via pack_discovery ──
    from adk.pack_discovery import discover_agent_yaml, discover_brain_pack, discover_pack_dir
    import yaml

    agent_yaml_path = discover_agent_yaml()
    brain_pack_path = discover_brain_pack()
    pack_dir = discover_pack_dir()

    # Set env vars so portal-kit-backend picks them up
    if brain_pack_path:
        os.environ.setdefault("AGENT_BRAIN_PACK", str(brain_pack_path))
        _ws_log.info("Brain pack: %s", brain_pack_path)
    if pack_dir:
        _ws_log.info("Pack directory: %s", pack_dir)

    # Read agent spec
    enabled_domains: list[str] = []
    agent_spec: dict = {}
    if agent_yaml_path and agent_yaml_path.exists():
        try:
            agent_spec = yaml.safe_load(agent_yaml_path.read_text(encoding="utf-8")) or {}
            enabled_domains = agent_spec.get("enabled_domains", [])
            _ws_log.info("Agent spec: %s (domains=%s)", agent_yaml_path, enabled_domains or "all")
        except Exception:
            pass

    # ── Load structured domain definitions for API ──
    domain_config = _load_capability_domains_config()
    domain_defs = domain_config.get("capability_domains", {})

    def _domain_ok(domain: str) -> bool:
        return not enabled_domains or domain in enabled_domains

    # ── Router mount helper ──
    def _try_mount(import_fn, label: str, domain: str = ""):
        nonlocal mounted
        if domain and not _domain_ok(domain):
            _ws_log.debug("Skipped %s (domain '%s' not enabled)", label, domain)
            return
        try:
            router = import_fn()
            app.include_router(router)
            mounted += 1
            _ws_log.info("Workspace router: %s", label)
        except ImportError as e:
            _ws_log.debug("Workspace router %s not available: %s", label, e)
        except Exception as e:
            _ws_log.warning("Failed to mount %s: %s", label, e)

    app_id = os.getenv("APP_ID", "aither-local")

    # ── Mount portal-kit-backend routers (domain-gated) ──

    # Calendar + mail
    def _cal():
        from portal_kit_backend.routers.calendar import create_calendar_router
        return create_calendar_router(app_id=app_id)
    _try_mount(_cal, "calendar (/api/calendar/*)", "calendar_mail")

    def _mail():
        from portal_kit_backend.routers.workspace_mail import create_workspace_mail_router
        return create_workspace_mail_router(app_id=app_id)
    _try_mount(_mail, "mail (/api/mail/*)", "calendar_mail")

    # People + directory
    def _dir():
        from portal_kit_backend.routers.workspace_directory import create_workspace_directory_router
        return create_workspace_directory_router()
    _try_mount(_dir, "directory (/api/directory/*)", "people")

    def _contacts():
        from portal_kit_backend.routers.contacts import create_contacts_router
        return create_contacts_router()
    _try_mount(_contacts, "contacts (/api/contacts/*)", "people")

    # Proton suite / file sync
    def _fs():
        from portal_kit_backend.routers.file_sync import router
        return router
    _try_mount(_fs, "file-sync (/api/file-sync/*)", "proton_suite")

    # Social + marketing
    def _soc():
        from portal_kit_backend.routers.social import create_social_router
        return create_social_router()
    _try_mount(_soc, "social (/api/social/*)", "social_marketing")

    # Executive assistant
    def _exec():
        from portal_kit_backend.routers.executive_briefing import create_executive_briefing_router
        return create_executive_briefing_router(app_id=app_id)
    _try_mount(_exec, "executive (/api/executive/*)", "executive_assistant")

    # Workspace intelligence
    def _wi():
        from portal_kit_backend.routers.workspace_intelligence import create_workspace_intelligence_router
        return create_workspace_intelligence_router(app_id=app_id)
    _try_mount(_wi, "workspace-intelligence (/api/workspace-intelligence/*)", "workspace_intelligence")

    # Documents
    def _docs():
        from portal_kit_backend.routers.documents import create_documents_router
        return create_documents_router()
    _try_mount(_docs, "documents (/api/documents/*)", "documents")

    # Onboarding (no domain gate — always available)
    def _onb():
        from portal_kit_backend.routers.onboarding import create_onboarding_router
        return create_onboarding_router(app_id=app_id)
    _try_mount(_onb, "onboarding (/api/onboarding/*)")


    # ── Workspace config endpoints (portal iframe + domain info) ──

    @app.get("/api/config/embed")
    async def config_embed():
        return {
            "app_id": app_id,
            "name": agent_spec.get("name", "Aither"),
            "embed": True,
            "url": f"http://localhost:{port}",
            "embed_url": f"http://localhost:{port}/?embedded=true",
        }

    @app.get("/api/config/tabs")
    async def config_tabs():
        portal = agent_spec.get("portal", {})
        return {"tabs": portal.get("capabilities", []), "app_id": app_id}

    @app.get("/api/config/domains")
    async def config_domains():
        """Return structured domain definitions with enabled state."""
        domains_out = []
        for did, ddef in domain_defs.items():
            domains_out.append({
                "id": did,
                "label": ddef.get("label", did),
                "description": ddef.get("description", ""),
                "panels": ddef.get("panels", []),
                "routers": ddef.get("routers", []),
                "tools": ddef.get("tools", []),
                "enabled": _domain_ok(did),
            })
        return {
            "domains": domains_out,
            "enabled_domains": enabled_domains,
            "app_id": app_id,
        }

    # ── Wire lifespan: store init, portal registration, Proton auto-connect ──

    _orig_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _workspace_lifespan(a):
        async with _orig_lifespan(a):
            # Initialise SQLite workspace store
            try:
                from portal_kit_backend.aither_store import _ensure_init
                await _ensure_init()
                _ws_log.info("Workspace store initialised at %s", store_path)
            except Exception as e:
                _ws_log.warning("Workspace store init failed: %s", e)

            # Register with portal
            try:
                from adk.registration import start_registration
                await start_registration(
                    agent_spec=agent_spec,
                    server_url=f"http://localhost:{port}",
                )
            except Exception as e:
                _ws_log.debug("Portal registration skipped: %s", e)

            # Auto-connect Proton if detected
            try:
                from adk.proton_setup import detect_proton_bridge, auto_connect_mail
                detection = detect_proton_bridge()
                if detection["bridge_running"]:
                    _ws_log.info("Proton Bridge detected — attempting auto-connect")
                    result = await auto_connect_mail(
                        api_base=f"http://localhost:{port}",
                    )
                    if result.get("ok"):
                        _ws_log.info("Proton mail connected: %s", result.get("email"))
                    else:
                        _ws_log.info(
                            "Proton auto-connect: %s (run --setup or configure secrets)",
                            result.get("reason", "unknown"),
                        )
            except Exception:
                pass

            yield

            # Cleanup
            try:
                from adk.registration import stop_registration
                await stop_registration()
            except Exception:
                pass

    app.router.lifespan_context = _workspace_lifespan

    # ── Serve workspace frontend (catch-all, MUST be last) ──
    # Search order: custom frontend-dist, WorkspaceRuntime frontend, bundled fallback
    from pathlib import Path
    from fastapi.staticfiles import StaticFiles

    _frontend_candidates = [
        Path(os.getenv("AITHER_FRONTEND_DIR", "")),                    # explicit override
        Path.cwd() / "frontend-dist",                                  # local build output
        Path.cwd() / "frontend",                                       # local dev frontend
        Path(__file__).resolve().parent / "workspace-frontend",        # bundled with ADK
    ]
    for fdir in _frontend_candidates:
        if fdir.exists() and (fdir / "index.html").exists():
            app.mount("/", StaticFiles(directory=str(fdir), html=True), name="frontend")
            _ws_log.info("Workspace frontend: %s", fdir)
            break
    else:
        _ws_log.warning("No workspace frontend found — API-only mode")

    _ws_log.info("Workspace mode: %d portal-kit routers mounted, store=%s", mounted, store_path)


_OFFLINE_TRUE = ("1", "true", "yes", "on")


def _is_offline(env: Optional[dict] = None) -> bool:
    env = os.environ if env is None else env
    return str(env.get("AITHER_OFFLINE", "")).strip().lower() in _OFFLINE_TRUE


def _is_loopback_host(host: str) -> bool:
    """True iff ``host`` is a loopback address (127.x.x.x, ::1, localhost)."""
    h = (host or "").strip().lower()
    if h in ("127.0.0.1", "::1", "localhost"):
        return True
    if h.startswith("127."):
        return True
    return False


def validate_bind_security(
    host: str,
    *,
    allow_unauthenticated: bool = False,
    env: Optional[dict] = None,
) -> Optional[str]:
    """Return an error string if binding ``host`` without auth must be refused, else None."""
    if _is_loopback_host(host):
        return None
    env_map = os.environ if env is None else env
    if (env_map.get("AITHER_SERVER_API_KEY") or "").strip():
        return None
    raw_allow = (env_map.get("AITHER_ALLOW_UNAUTHENTICATED_REMOTE") or "").strip().lower()
    env_allow = raw_allow in _OFFLINE_TRUE
    if allow_unauthenticated or env_allow:
        return None
    return (
        f"Refusing to bind non-loopback address {host!r} without AITHER_SERVER_API_KEY. "
        "Bind 127.0.0.1 (the default), set AITHER_SERVER_API_KEY, or pass "
        "--allow-unauthenticated (or AITHER_ALLOW_UNAUTHENTICATED_REMOTE=1) to override "
        "(note: /admin/cli/exec and /secrets routes remain blocked for "
        "unauthenticated remote callers)."
    )


def _is_loopback_bind_host(host: str) -> bool:
    """Return True only when ``host`` is a loopback address (127.0.0.1, ::1, localhost)."""
    h = (host or "").strip().strip("[]").lower()
    if h in ("127.0.0.1", "::1", "localhost"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def validate_bind_auth(
    host: str,
    api_key: str = "",
    local_auth_required: bool = False,
) -> None:
    """Fail closed if binding a non-loopback address without authentication configured."""
    if _is_loopback_bind_host(host):
        return
    if (api_key or "").strip() or local_auth_required:
        return
    raise RuntimeError(
        f"Refusing to bind adk-serve to non-loopback address {host!r} without authentication. "
        "Set AITHER_API_KEY / AITHER_SERVER_API_KEY (or AITHER_LOCAL_AUTH=required), "
        "or bind 127.0.0.1 for local-only access."
    )


def resolve_bind_host(cli_host: Optional[str], config_host: str,
                      env: Optional[dict] = None) -> str:
    """The address the daemon binds.

    ``--host`` always wins. Otherwise AITHER_OFFLINE=1 (air-gap / sovereign mode)
    binds loopback only, whatever AITHER_HOST says: the AFRL claim is zero open
    ports, and a 0.0.0.0 default would falsify it on every appliance.
    """
    if cli_host:
        return cli_host
    if _is_offline(env):
        return "127.0.0.1"
    return config_host or "127.0.0.1"


def _install_air_gap_guard() -> bool:
    """Install the egress guard when enforcement is on. Never raises."""
    try:
        from adk.compliance.egress_guard import install_if_enforced
    except ImportError:
        return False
    try:
        return bool(install_if_enforced())
    except Exception:  # noqa: BLE001 - the guard must never stop the daemon
        return False


def air_gap_health() -> dict:
    """The /health ``air_gap`` block: {enforced, mode, guard_installed, violations_total}."""
    out: dict = {"enforced": False, "mode": "disabled", "guard_installed": False,
                 "violations_total": 0, "offline": _is_offline()}
    try:
        from adk.compliance.egress_guard import status as _guard_status
    except ImportError:
        out["guard_available"] = False
        return out
    try:
        st = _guard_status()
    except Exception as exc:  # noqa: BLE001 - health must answer
        out["error"] = str(exc)
        return out
    installed = st.get("installed") or {}
    out.update({
        "guard_available": True,
        "enforced": bool(st.get("enforced")),
        "mode": st.get("mode") or "disabled",
        "guard_installed": bool(installed.get("socket")) if isinstance(installed, dict)
        else bool(installed),
        "violations_total": int(st.get("violations") or 0),
    })
    return out


def _uvicorn_loop() -> str:
    """``loop=`` for uvicorn: "asyncio" under the air gap (uvloop dials past the
    socket backstop), "auto" otherwise. Never raises."""
    try:
        from adk.compliance.egress_guard import uvicorn_loop
    except ImportError:
        return "auto"
    try:
        return uvicorn_loop()
    except Exception:  # noqa: BLE001 - a loop choice must never stop the daemon
        return "asyncio"


def _self_update_status():
    try:
        from adk import self_update

        return self_update.status()
    except Exception:  # noqa: BLE001 - health never fails on a report
        return None


#: The daemon serves people (awsh, the desk, chat), so its spine calls are user
#: priority unless the operator set ADK_SCHEDULER_METADATA. Without a priority
#: MicroScheduler files the owner's turn as AGENT background work behind every agent
#: (2026-10-30: "hey" waited 174-241 s). Cloud APIs never see the field
#: (adk.llm.openai_compat._scheduler_metadata sends it to :8150 only).
DAEMON_SCHEDULER_METADATA = '{"priority": "user", "source": "adk.server"}'

#: Any of these set = the operator chose where models come from; leave it alone.
_LLM_LOCATION_ENVS = (
    "AITHER_LOCAL_LLM_URL", "AITHER_MICROSCHEDULER_URL", "AITHER_CORE_LLM_URL",
    "AITHER_VLLM_URL", "AITHER_LLAMACPP_URL", "AITHER_LLM_BASE_URL",
)


def _apply_local_first_env_defaults(env=None) -> dict:
    """Fill the daemon's local-first defaults; never overrides a value already set.

    * ``ADK_SCHEDULER_METADATA`` -> user priority (see above).
    * ``AITHER_LOCAL_LLM_URL`` -> this host's spine (``https://127.0.0.1:8150``, or the
      in-fleet name inside a container) when no model location is configured, so the
      router starts at the spine and never at a port scan or a cloud key.

    Returns what it set (names and values; none of them is a secret).
    """
    env = os.environ if env is None else env
    applied: dict = {}
    if not (env.get("ADK_SCHEDULER_METADATA") or "").strip():
        env["ADK_SCHEDULER_METADATA"] = DAEMON_SCHEDULER_METADATA
        applied["ADK_SCHEDULER_METADATA"] = DAEMON_SCHEDULER_METADATA
    if not any((env.get(k) or "").strip() for k in _LLM_LOCATION_ENVS):
        try:
            from adk.core.backends.microscheduler import default_scheduler_url
            spine = default_scheduler_url()
        except Exception:  # noqa: BLE001 - the host default is still right on a host
            spine = "https://127.0.0.1:8150"
        env["AITHER_LOCAL_LLM_URL"] = spine
        applied["AITHER_LOCAL_LLM_URL"] = spine
    return applied


def _backend_preflight_line(config) -> str:
    """A startup line when the configured LOOPBACK model endpoint refuses connections.

    Loopback only: it is instant and dials nothing off this machine. "" when the
    endpoint answers, is remote, or no explicit endpoint is configured.
    """
    import urllib.parse as _up

    base = str(getattr(config, "llm_base_url", "") or "").strip()
    if not base:
        return ""
    try:
        parts = _up.urlsplit(base)
        host = (parts.hostname or "").lower()
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return ""
    if host not in ("127.0.0.1", "localhost", "::1"):
        return ""
    try:
        socket.create_connection((host, port), timeout=1.5).close()
        return ""
    except OSError:
        from adk.llm import backend_unreachable_message

        return f"  Model:  ERROR {backend_unreachable_message(base)}"


def resolve_serve_identity(cli_identity, agent, config) -> str:
    """The identity a single-agent server answers as.

    Order: explicit ``--identity``; the prebuilt (project) agent's name; the
    project/env identity on ``config`` (``config.yaml`` from ``adk init``);
    ``aither``.
    """
    return (str(cli_identity or "")
            or (str(getattr(agent, "name", "") or "") if agent is not None else "")
            or str(getattr(config, "identity", "") or "")
            or "aither")


def main(agent: "AitherAgent | None" = None):
    """CLI entry point: aither-serve

    ``agent`` is a prebuilt agent to serve (``adk run`` passes the one the
    project's ``agent.py`` defines); None builds one from ``--identity``.
    """
    # Air gap first: no client may be built before the egress guard is in place.
    _install_air_gap_guard()
    # One client vanishing mid-accept must not close :9001 (Windows; adk.accept_resilience).
    try:
        from adk.accept_resilience import install as _install_accept_resilience
        _install_accept_resilience()
    except Exception as exc:  # noqa: BLE001 - the daemon still serves without it
        logger.warning("accept resilience not installed: %s", exc)
    # One SSLContext per trust decision for every httpx client in the daemon (adk._tls).
    try:
        from adk._tls import install_httpx_ssl_cache
        install_httpx_ssl_cache()
    except Exception as exc:  # noqa: BLE001 - the daemon still serves without it
        logger.warning("httpx ssl cache not installed: %s", exc)
    # The code graph runs in a child process (adk.graph_worker): in-process, awgraph's
    # pure-Python load and scorer held the GIL for whole turns (2026-10-14).
    os.environ.setdefault("ADK_AWGRAPH_WORKER", "1")
    _local_first = _apply_local_first_env_defaults()
    if _local_first:
        logger.info("local-first defaults applied: %s", ", ".join(sorted(_local_first)))
    parser = argparse.ArgumentParser(description="AitherADK Agent Server")
    parser.add_argument("--identity", "-i", default=None,
                        help="Agent identity to load (single-agent mode; default: the project "
                             "agent, then config.yaml `identity:`, then aither)")
    parser.add_argument("--port", "-p", type=int, default=None, help="Port (default: 8080)")
    parser.add_argument("--host", default=None,
                        help="Host (default: $AITHER_HOST or 127.0.0.1; "
                             "pass --host 0.0.0.0 with AITHER_SERVER_API_KEY to expose)")
    parser.add_argument("--allow-unauthenticated", action="store_true",
                        help="Allow binding a non-loopback host without AITHER_SERVER_API_KEY "
                             "(/admin/cli/exec and /secrets remain blocked remotely)")
    parser.add_argument("--backend", "-b", help="LLM backend: llamacpp, vllm, openai, anthropic")
    parser.add_argument("--model", "-m", help="Model name override")
    parser.add_argument("--fleet", "-f", default=None, help="Fleet YAML config file for multi-agent mode")
    parser.add_argument("--agents", "-a", default=None, help="Comma-separated agent identities for fleet mode (e.g. aither,lyra,demiurge)")
    parser.add_argument("--invoke-url", default=None, help="Publicly reachable URL for fleet dispatch (e.g. http://192.168.1.50:8900)")
    parser.add_argument("--workspace", action="store_true", help="Workspace mode: mount portal-kit-backend routers, register with portal")
    parser.add_argument("--setup", action="store_true", help="Run first-time setup wizard (Proton auto-detect, etc.)")
    parser.add_argument("--bot", default=None, help="Declarative bot directory (bot.yaml) to serve")
    parser.add_argument("--bot-prefix", default="", help="Optional URL prefix when mounting --bot alongside an agent/fleet")
    parser.add_argument("--bot-backend", default=None, help="Override LLM backend for --bot")
    parser.add_argument("--allow-local-actions", action="store_true", help="Allow loopback/private OpenAPI action URLs for --bot")
    args = parser.parse_args()

    config = Config.from_env()
    if args.backend:
        config.llm_backend = args.backend
    if args.model:
        config.model = args.model

    # Which agent this serves: an explicit --identity, else the project's own agent,
    # else the project config's `identity:` (config.yaml from `adk init`), else aither.
    # The argparse default used to be "aither", so the project identity never applied.
    identity = resolve_serve_identity(args.identity, agent, config)

    port = args.port or config.server_port
    host = resolve_bind_host(args.host, config.server_host)
    if (not args.host and _is_offline()
            and config.server_host not in ("127.0.0.1", "::1", "localhost")):
        logger.info("AITHER_OFFLINE=1: binding %s (ignoring AITHER_HOST=%s; "
                    "pass --host to override)", host, config.server_host)
    _bind_err = validate_bind_security(host, allow_unauthenticated=bool(args.allow_unauthenticated))
    if _bind_err:
        print(f"Error: {_bind_err}", file=sys.stderr)
        sys.exit(2)
    if args.allow_unauthenticated:
        os.environ["AITHER_ALLOW_UNAUTHENTICATED_REMOTE"] = "1"
    # Write the resolved port/host back so lifespan helpers (_join_aithernet,
    # invoke_url, gateway/fleet registration) all see the actual bound port —
    # not the config default. Without this, --port diverges from config.server_port
    # (and _join_aithernet referenced an undefined `port`, crashing startup).
    config.server_port = port
    config.server_host = host

    # Fail closed: refuse to bind any non-loopback address without authentication
    from adk import local_auth as _local_auth_startup
    _effective_api_key = (
        os.getenv("AITHER_SERVER_API_KEY", "").strip()
        or (config.aither_api_key or "").strip()
    )
    try:
        validate_bind_auth(
            host,
            api_key=_effective_api_key,
            local_auth_required=_local_auth_startup.mode() == "required",
        )
    except RuntimeError as exc:
        logger.error("%s", exc)
        raise SystemExit(2) from exc

    if args.invoke_url:
        os.environ["AITHER_INVOKE_URL"] = args.invoke_url

    # Determine mode
    fleet_path = args.fleet
    fleet_agents = args.agents.split(",") if args.agents else None
    is_fleet = bool(fleet_path or fleet_agents)

    # Workspace mode flag (env var or CLI)
    workspace_mode = args.workspace or os.getenv("AITHER_WORKSPACE_MODE", "").lower() in ("true", "1")
    if workspace_mode:
        os.environ["AITHER_WORKSPACE_MODE"] = "true"

    # First-run setup wizard (--setup)
    if args.setup:
        from adk.proton_setup import print_detection_summary
        print("\n  AitherADK Workspace Setup\n")
        print_detection_summary()
        print("  Setup complete. Start the workspace server with:")
        print(f"    aither serve --workspace --port {port}")
        return

    if agent is not None and not is_fleet:
        _wire_daemon_agent(agent)
    app = create_app(
        agent=None if is_fleet else agent,
        identity=identity,
        config=config,
        fleet_path=fleet_path,
        fleet_agents=fleet_agents,
        bot_dir=args.bot,
        bot_prefix=args.bot_prefix,
        bot_backend=args.bot_backend,
        bot_allow_local_actions=bool(args.allow_local_actions),
    )

    # ── Workspace mode: mount portal-kit-backend routers ──
    if workspace_mode:
        _mount_workspace_routers(app, port)

    import uvicorn

    if config.gateway_url and config.aither_api_key:
        gateway_line = f"  Gateway: {config.gateway_url} (will register on startup)"
    else:
        gateway_line = (
            "  Gateway: not configured — set AITHER_API_KEY to connect\n"
            "  Demo:    https://demo.aitherium.com"
        )

    if args.bot:
        _br = getattr(app.state, "bot_runtime", None)
        _bot_id = _br.manifest.id if _br is not None else args.bot
        _bot_style = _br.manifest.style if _br is not None else "bot"
        _bot_pfx = (args.bot_prefix or "").strip().rstrip("/")
        if _bot_pfx and not _bot_pfx.startswith("/"):
            _bot_pfx = "/" + _bot_pfx
        print(f"Starting AitherADK bot server — bot: {_bot_id} ({_bot_style}), port: {port}")
        print(f"  Bot UI: http://localhost:{port}{_bot_pfx}/bot/ui")
        print(f"  Info:   GET  http://localhost:{port}{_bot_pfx}/bot/info")
        print(f"  Gemini: POST http://localhost:{port}{_bot_pfx}/v1beta/models/<model>:generateContent")
    elif is_fleet:
        agents_str = fleet_agents if fleet_agents else f"from {fleet_path}"
        print(f"Starting AitherADK fleet server — agents: {agents_str}, port: {port}")
        print(f"  Fleet:  GET  http://localhost:{port}/agents")
        print(f"  Chat:   POST http://localhost:{port}/agents/<name>/chat")
        print(f"  Forge:  POST http://localhost:{port}/forge/dispatch")
    elif workspace_mode:
        print(f"Starting AitherADK workspace server — identity: {identity}, port: {port}")
        print(f"  Portal: http://localhost:{port} (workspace UI)")
        print(f"  Embed:  http://localhost:{port}/?embedded=true")
    else:
        print(f"Starting AitherADK server — identity: {identity}, port: {port}")
    _model_line = _backend_preflight_line(config)
    if _model_line:
        print(_model_line)

    print(f"  Chat:   POST http://localhost:{port}/chat")
    print(f"  OpenAI: POST http://localhost:{port}/v1/chat/completions")
    print(f"  WS:     WS   ws://localhost:{port}/ws/chat")
    irc_port_env = os.getenv("AITHER_IRC_PORT", "")
    if irc_port_env:
        print(f"  IRC:    TCP  localhost:{irc_port_env} (mIRC, WeeChat, HexChat, irssi)")
    print(f"  MCP:    POST http://localhost:{port}/mcp (JSON-RPC 2.0)")
    print(f"  A2A:    POST http://localhost:{port}/a2a (Google A2A v0.3.0)")
    print(f"  Card:   GET  http://localhost:{port}/.well-known/agent.json")
    print(f"  Mail:   POST http://localhost:{port}/mail/send")
    print(f"  Health: GET  http://localhost:{port}/health")
    print(f"  Docs:   GET  http://localhost:{port}/docs")
    print(gateway_line)
    # Publish where we actually bound so consumers (MCP delegation, AitherShell) DISCOVER
    # the daemon instead of hardcoding a port that can silently drift out of agreement.
    try:
        from adk.daemon_endpoint import clear_daemon_url, publish_daemon_url

        # Prove we can actually BIND before advertising ourselves. Publishing first is how
        # a daemon that never starts still overwrites the live daemon's entry: on
        # 2026-07-29 one launched on a Windows excluded port range, published, failed to
        # bind with WinError 10013, and took the healthy :9001 daemon's endpoint down with
        # it on the way out. An advertised address that was never listened on is worse than
        # no advertisement, because consumers trust the file over their default.
        _probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            _probe.bind((host, port))
        finally:
            _probe.close()
        published = publish_daemon_url(host, port)
        print(f"  Endpoint published: {published} (~/.aither/daemon.json)")
    except OSError as exc:
        print(f"  Endpoint NOT published — cannot bind {host}:{port} ({exc})")
        clear_daemon_url = None
    except Exception:  # noqa: BLE001 — discovery is an optimisation, never fatal
        clear_daemon_url = None
    try:
        # Restart onto newly installed code between chat turns (adk/self_update.py).
        from adk import self_update

        _inflight = getattr(app.state, "chat_inflight", None)
        self_update.start(
            self_update.daemon_name_for_port(port),
            lambda: _inflight is None or int((_inflight.snapshot() or {}).get("inflight", 0)) == 0,
            health_url=f"http://127.0.0.1:{port}/health",
        )
    except Exception as exc:  # noqa: BLE001 - detection is an aid, never a reason not to serve
        print(f"  self-update watcher not started: {exc}")
    _graceful_timeout = int(os.getenv("AITHER_SHUTDOWN_TIMEOUT", "5") or "5")
    try:
        uvicorn.run(
            app,
            host=host,
            port=port,
            log_level="info",
            loop=_uvicorn_loop(),
            timeout_graceful_shutdown=_graceful_timeout,
        )
    finally:
        try:
            from adk import harness_supervisor as _hs_cleanup
            _hs_cleanup.stop_owned()
        except Exception as exc:
            logger.debug("failed to stop owned harness children on shutdown: %s", exc)
        if clear_daemon_url:
            clear_daemon_url()


def main_workspace():
    """CLI entry point: adk-workspace — shortcut for `adk-serve --workspace`."""
    import sys
    if "--workspace" not in sys.argv:
        sys.argv.insert(1, "--workspace")
    main()


if __name__ == "__main__":
    main()
