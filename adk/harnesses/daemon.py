"""The AitherShell harness daemon — one API for every front-end.

This is what makes "AitherShell on my desktop" and "AitherShell on
aitherium.com" the same thing rather than two lookalikes: both are clients of
this daemon. The desktop CLI talks to it over loopback; the browser talks to it
through AitherTunnel. A session started in one is visible and attachable in the
other, because there is exactly one manager behind this API.

Security posture (fail-closed, per .claude/rules/security-review-patterns.md)
----------------------------------------------------------------------------
This daemon spawns coding agents with filesystem access. It is therefore
treated as a privileged surface:

- It REFUSES to start without a bearer token. There is no "no auth in dev"
  mode — that is how an unauthenticated port ends up exposed through a tunnel.
- Every route except ``/health`` denies on missing (401) or wrong (403)
  credentials, and the comparison is constant-time.
- CORS is an explicit ALLOWLIST. ``*`` is rejected outright when credentials
  are involved, and the allowlist is printed at startup so an over-broad one is
  visible rather than discovered later.
- ``cwd`` is validated against an allowlist of roots when
  ``AITHER_HARNESS_ALLOWED_ROOTS`` is set, so a tunnel-exposed daemon cannot be
  pointed at ``C:\\`` by a caller. Unset means "this host is trusted", which is
  the desktop default and is stated in ``/health`` rather than assumed.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses as _dataclasses
import hashlib
import hmac
import json
import logging

logger = logging.getLogger(__name__)
import math
import os
import re
import secrets
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from adk.desk_bridge import get_bridge_url
from adk.harnesses.character_recall import register as register_character_recall
from adk.harnesses.manager import ManagerError, SessionManager, default_manager
from adk.harnesses.models import ProfileError, list_profiles
from adk.harnesses.owner_steer import load_owner_verifier
from adk.harnesses.registry import get as get_harness
from adk.harnesses.rooms import DEFAULT_ROOM, RoomError, default_registry
from adk.harnesses.session import SessionConfig
from adk.harnesses.spool import default_tailer
from adk.harnesses.steer_dispatch import SwarmSlotRegistry, frame_peer_text
from adk.harnesses.steer_dispatch import register as register_steer_dispatcher
from adk.harnesses.thread_subs import default_thread_subscriptions

# The thread router is an OPT-IN feature registered only when
# ``AITHER_THREAD_ROUTER=1``, so a missing ``thread_router`` module must not stop the
# daemon from booting: a path-scoped commit that ships ``daemon.py`` without it starts
# with the router unavailable and one stderr line, never an ImportError at import time.
# (``thread_subs`` above stays a hard import: the already-tracked ``steer_dispatch``
# imports it at module scope, so nothing here could make it optional.)
try:
    from adk.harnesses.thread_router import DEFAULT_MENTION_TOKENS
    from adk.harnesses.thread_router import register as register_thread_router
    THREAD_ROUTER_IMPORT_ERROR = ""
except ImportError as _thread_router_import_exc:  # optional feature: degrade, don't die
    THREAD_ROUTER_IMPORT_ERROR = (
        f"{type(_thread_router_import_exc).__name__}: {_thread_router_import_exc}")
    DEFAULT_MENTION_TOKENS: tuple[str, ...] = ()
    register_thread_router = None
# Work items are the durable record of what the router admitted. Optional for the same
# reason the router is: a build without the module must still boot, with the router
# running on the owner-plan stamp alone.
try:
    from adk.harnesses import work_items as _work_items_mod
    WORK_ITEMS_IMPORT_ERROR = ""
except ImportError as _work_items_import_exc:  # optional feature: degrade, don't die
    WORK_ITEMS_IMPORT_ERROR = (
        f"{type(_work_items_import_exc).__name__}: {_work_items_import_exc}")
    _work_items_mod = None
from adk.harnesses.transcript_bridge import default_bridge
from adk.harnesses.well import default_well

#: Bind address. Loopback-only was correct while the fleet ran on Docker Desktop, which
#: gave containers `host.docker.internal` straight to the Windows loopback. After the
#: podman cutover that path is GONE: genesis now runs in a podman container inside the
#: WSL2 distro, and a Windows-loopback socket is unreachable from there. Measured
#: 2026-08-11 from inside `aitheros-genesis` — `host.docker.internal`,
#: `host.containers.internal`, `gateway.containers.internal` and `10.0.2.2` ALL returned
#: 000, while the daemon answered 401 (i.e. alive) on the host's own 127.0.0.1. Genesis
#: therefore served `/api/v1/decisions/*` as a 503 "daemon unreachable" — the card
#: channel was mounted and inert.
#:
#: `0.0.0.0` is the fleet-reachable default rather than a specific interface because the
#: WSL2 gateway address is DHCP-assigned and changes across reboots, so pinning it would
#: break silently every restart. Exposure is bounded by the daemon's own bearer auth —
#: every route depends on `auth`, and an unauthenticated request gets 401, which is what
#: the 401 above actually demonstrates. Set AITHER_HARNESS_HOST=127.0.0.1 to restore
#: loopback-only on a machine that runs no containers.
DEFAULT_HOST = os.environ.get("AITHER_HARNESS_HOST", "127.0.0.1")

#: GET /decisions bounds (see ``list_decisions``): history defaults to the newest
#: 50; the open queue is unbounded unless the caller passes a limit.
_DECISIONS_HISTORY_LIMIT = 50
_DECISIONS_LIMIT_MAX = 500

#: What the SERVER binds to — deliberately separate from DEFAULT_HOST, which is what
#: CLIENTS connect to (`cli.py:_base_url` builds `http://{DEFAULT_HOST}:{PORT}`). Setting
#: one value to `0.0.0.0` would point every local client at a bind-all address, which is
#: not connectable. `daemon_endpoint.py` already draws this distinction the same way
#: (`advertised_host = DEFAULT_HOST if host in ("0.0.0.0", "::", "")`).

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


def _default_bind_host(env: Optional[dict] = None) -> str:
    """The bind address when nothing on the command line names one.

    Defaults to loopback (127.0.0.1) so a freshly started harness daemon never exposes
    a network listener uninvited. AITHER_OFFLINE always forces 127.0.0.1. Set
    AITHER_HARNESS_BIND_HOST or AITHER_HARNESS_HOST (or pass --host) to bind another
    interface when online.
    """
    env = os.environ if env is None else env
    if (env.get("AITHER_OFFLINE") or "").strip().lower() in ("1", "true", "yes", "on"):
        return "127.0.0.1"
    explicit = (env.get("AITHER_HARNESS_BIND_HOST") or env.get("AITHER_HARNESS_HOST") or "")
    if explicit.strip():
        return explicit.strip()
    return "127.0.0.1"


def _is_offline(env: Optional[dict] = None) -> bool:
    """AITHER_OFFLINE=1|true|yes|on: an air-gapped box (no cloud, no portal link)."""
    env = os.environ if env is None else env
    return (env.get("AITHER_OFFLINE") or "").strip().lower() in ("1", "true", "yes", "on")


def _resolve_hub_port(env: Optional[dict] = None) -> int:
    """Resolve the local aw-hub port (AW_HUB_PORT -> AWNIX_HUB_PORT -> harness+1 -> 47933)."""
    env = os.environ if env is None else env
    for key in ("AW_HUB_PORT", "AWNIX_HUB_PORT"):
        raw = (env.get(key) or "").strip()
        if raw.isdigit() and 1 <= int(raw) <= 65535:
            return int(raw)
    hraw = (env.get("AWNIX_HARNESS_PORT") or "").strip()
    if hraw.isdigit() and 1 <= int(hraw) < 65535:
        return int(hraw) + 1
    return 47933


DEFAULT_BIND_HOST = _default_bind_host()
DEFAULT_PORT = int(
    os.environ.get("AITHER_HARNESS_PORT") or os.environ.get("AWNIX_HARNESS_PORT") or "8362"
)
TOKEN_PATH = Path.home() / ".aither" / "harness_token"

#: OPTIONAL token->principal registry. Absent on every existing install, and its
#: absence is the pre-2026-09-06 behaviour exactly: one shared bearer, one
#: implicit owner. Present, it lets ONE daemon serve several callers and still
#: answer "who is this" -- which /workforce, per-tenant rooms and any
#: licensed-for-<agent> check need before they can mean anything.
#:
#: Shape (token is stored HASHED; the daemon never holds the plaintext):
#:   {"<sha256 hex of the bearer token>": {
#:       "principal":    "tenant:user",
#:       "plan":         "pro",
#:       "entitlements": ["atlas", "fleet"],
#:       "expires_at":   1788999999      # epoch seconds; 0/absent = no expiry
#:   }}
#: Overridable via AITHER_HARNESS_PRINCIPALS, like the host/port/token above.
#: Needed to exercise the registry without writing to a live ~/.aither, and it
#: lets an operator keep the file on a mounted secret volume instead of $HOME.
PRINCIPALS_PATH = Path(
    os.environ.get("AITHER_HARNESS_PRINCIPALS", "").strip()
    or (Path.home() / ".aither" / "harness_tokens.json")
)

#: Per-name in-flight slot for POST /wakes/{name}/run: name -> child pid. Held
#: until the CHILD exits (a reaper thread pops it), not until the request
#: returns, so a retry or a double-click cannot start a second run through this
#: window. Per daemon process only; awrise's own overlap policy stays the
#: cross-process authority.
_RUNNING: dict[str, int] = {}
_RUNNING_LOCK = threading.Lock()

#: Answer keys whose action is a RUN (as opposed to enable/disable), so the CARD
#: path can apply the same per-name in-flight refusal `/wakes/{name}/run` does.
#: Named here rather than derived from the argv, because the argv is built inside
#: card_recipes and this check has to happen before anything is built.
_WAKE_RUN_CHOICES = frozenset({"run_now", "run"})

#: What a card whose recipe THIS BUILD CANNOT CLASSIFY demands before it may be
#: raised or answered. Mirrors `card_recipes.UNKNOWN_RECIPE_ENTITLEMENT` and is
#: duplicated on purpose: the daemon must still deny when that module is absent
#: or broken, which is exactly when it cannot be imported to ask.
#: `test_the_unknown_recipe_entitlement_matches_the_registry` keeps the two equal.
UNKNOWN_RECIPE_ENTITLEMENT = "decisions:recipe:unknown"

#: Longest a /wakes/{name}/run caller may hold the request open. The handler
#: polls with asyncio.sleep (no worker thread is held), but an unbounded wait
#: still pins a connection; the child is never killed at the deadline.
WAKE_RUN_WAIT_MAX_S = 120.0
WAKE_RUN_WAIT_DEFAULT_S = 20.0

#: Browser origins allowed to call this daemon. AitherShell-in-the-browser is
#: served from these; anything else is refused.
DEFAULT_ORIGINS = (
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "https://aitherium.com",
    "https://www.aitherium.com",
    "https://api.aitherium.com",
    # The ONE live page host (hostname consolidation, 2026-10-04): the PWA, the Android app
    # and every signed-in desktop probe this daemon from app.aitherium.com.
    "https://app.aitherium.com",
    "https://homeos.aitherium.com",
    "https://studio.aitherium.com",
    "https://tunnel.aitherium.com",
    "https://openaw.org",
    "https://www.openaw.org",
    "https://openaw-preview.aitherium.com",
    "https://eusyra.com",
    # Vite dev server for the hub frontend.
    "http://127.0.0.1:5173",
)


def _is_loopback_origin(origin: str) -> bool:
    host = origin.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0].strip("[]")
    return host in ("localhost", "::1") or host.startswith("127.")


def allowed_origins() -> list[str]:
    raw = os.environ.get("AITHER_HARNESS_ALLOWED_ORIGINS", "")
    if not raw.strip():
        if _is_offline():
            # An offline (air-gapped) box trusts no public origin by default: only
            # pages served from this machine. An operator may still list origins.
            return [o for o in DEFAULT_ORIGINS if _is_loopback_origin(o)]
        return list(DEFAULT_ORIGINS)
    origins = [o.strip() for o in raw.split(",") if o.strip()]
    if "*" in origins:
        raise RuntimeError(
            "AITHER_HARNESS_ALLOWED_ORIGINS='*' is refused: this daemon spawns "
            "coding agents with filesystem access and uses bearer credentials. "
            "List the origins explicitly."
        )
    return origins


def allowed_roots() -> list[Path]:
    raw = os.environ.get("AITHER_HARNESS_ALLOWED_ROOTS", "")
    return [Path(p.strip()).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]


def resolve_token(explicit: str = "") -> str:
    """Resolve the daemon bearer token, minting and persisting one if needed.

    Order: explicit > env > on-disk. A generated token is written with
    owner-only permissions so it is not world-readable on a shared box.
    """
    if explicit:
        return explicit.strip()
    env_token = os.environ.get("AITHER_HARNESS_TOKEN", "").strip()
    if env_token:
        return env_token
    if TOKEN_PATH.exists():
        existing = TOKEN_PATH.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    token = secrets.token_urlsafe(32)
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_PATH.write_text(token, encoding="utf-8")
    try:
        os.chmod(TOKEN_PATH, stat.S_IRUSR | stat.S_IWUSR)
    except OSError as exc:
        sys.stderr.write(f"[harness] could not restrict {TOKEN_PATH}: {exc}\n")
    return token


class Principal:
    """Who is calling, and what they are allowed to reach.

    The daemon authenticated with ONE shared bearer, so it could prove a caller
    knew the secret and nothing else. That is why daemon.py refuses to relay
    comet-deploy over HTTP ("the daemon cannot tell which tenant queued this
    work") and why requires_plan: sits in every addon manifest unread -- there
    was no subject to check a plan against.

    OWNER IS NOT A BYPASS THAT GREW BY ACCIDENT. With no registry the daemon is
    single-user by construction: whoever holds the bearer already owns the box,
    the sessions and the filesystem those sessions can write to. Modelling that
    caller as a principal with "*" keeps ONE authorization path instead of
    sprinkling `if no_registry: allow` through the routes -- the shape where an
    unrelated later edit silently turns a check off for everyone.
    """

    __slots__ = ("id", "plan", "entitlements", "paths")

    def __init__(self, id: str, plan: str = "free", entitlements: frozenset = frozenset(),
                 paths: tuple = ()):
        self.id = id
        self.plan = plan
        self.entitlements = entitlements
        #: PATH SCOPE. Empty = unrestricted (the owner). Non-empty = this
        #: principal may reach ONLY these path prefixes, checked on every request
        #: before the handler runs.
        self.paths = tuple(paths or ())

    def has(self, entitlement: str) -> bool:
        return "*" in self.entitlements or entitlement in self.entitlements

    def may_reach(self, path: str, method: Optional[str] = None) -> bool:
        """Is ``path`` inside this principal's scope?

        FAIL CLOSED for a scoped principal: an unrecognised path is refused, so
        adding a route to this daemon never silently widens an existing token.
        That ordering matters -- the reverse-link token exists precisely so a
        remote caller CANNOT reach `/awrun/*`, `/rooms/*` or the fs routes, and a
        default-allow would hand it all of them the moment a new route lands.

        Matching is on whole path SEGMENTS (`/sessions` matches `/sessions` and
        `/sessions/x`, never `/sessions-admin`), and any `..` segment is refused
        outright rather than normalised -- normalising is where traversal bugs
        live.

        An entry may carry a METHOD prefix (``"GET /sessions"``): it then matches
        that method only (HEAD counts as GET). Without a known ``method`` such an
        entry matches nothing -- fail closed, never "any method".
        """
        if not self.paths:
            return True
        p = "/" + (path or "").strip("/")
        if ".." in p.split("/"):
            return False
        low = p.lower()
        verb = (method or "").strip().upper()
        if verb == "HEAD":
            verb = "GET"
        for allowed in self.paths:
            entry = str(allowed).strip()
            want, sep, rest = entry.partition(" ")
            if sep and not want.startswith("/"):
                if not verb or want.upper() != verb:
                    continue
                entry = rest
            a = "/" + entry.strip().strip("/").lower()
            if a == "/":
                continue
            if low == a or low.startswith(a + "/"):
                return True
        return False

    def __repr__(self) -> str:  # never render the token, only the subject
        return f"Principal(id={self.id!r}, plan={self.plan!r})"


#: The caller when no registry exists: the box's owner, everything allowed.
#: `paths=()` is the unrestricted marker -- the owner holds the box, the sessions
#: and the filesystem those sessions write to, so scoping them here would be
#: theatre. Every SCOPED principal is a registry entry with a non-empty `paths`.
OWNER_PRINCIPAL = Principal(id="owner", plan="owner", entitlements=frozenset({"*"}))

#: What a per-node reverse-link token may reach. This is the D1 contract: the
#: phone app needs the session list, one session's stream and input, the pending
#: decision cards, and the fleet status tile. It must NEVER get the daemon's ROOT
#: token, which can spawn a coding agent with filesystem access on this machine.
# ── what a picker may offer (the Agents app's Start, 2026-10-19) ──
#
# ``detect()`` reports a RELAY harness (Transport.HTTP_STREAM: aither, group) as
# installed unconditionally -- "availability is a service question answered by the
# caller". A remote picker has no other way to ask, so it offered Aither on a box with
# no Genesis route and the first turn died "ConnectError: Connection refused"
# (measured on spark). /sessions/startable answers the caller's question instead:
# what can THIS machine start right now. It lives under /sessions on purpose: it is
# read-only, and it is exactly what the link's existing /sessions scope (tunnel,
# proxy and scoped token alike) already lets the owner do the write half of.

_RELAY_PROBE_TTL = 120.0
_relay_probes: dict = {}
_relay_probe_lock = threading.Lock()


def _relay_base(harness_id: str) -> str:
    """Where a relay harness dials: `awdk` this host's own loop, the rest Genesis
    (the same choice ``SessionManager.create_session`` makes)."""
    from adk.harnesses.agents import ADK_URL, GENESIS_URL

    return ADK_URL if harness_id == "awdk" else GENESIS_URL


def _relay_reachable(base_url: str, now: Optional[float] = None) -> bool:
    """Does ``base_url``/health answer from this box? Cached per URL."""
    now = time.time() if now is None else now
    hit = _relay_probes.get(base_url)
    if hit and now - hit[0] < _RELAY_PROBE_TTL:
        return bool(hit[1])
    if not _relay_probe_lock.acquire(blocking=False):
        return bool(hit[1]) if hit else False
    try:
        import ssl
        import urllib.parse
        import urllib.request

        ok = False
        url = f"{base_url.rstrip('/')}/health"
        kwargs: dict[str, Any] = {"timeout": 2}
        if url.lower().startswith("https://"):
            host = (urllib.parse.urlparse(url).hostname or "").lower()
            if host in ("127.0.0.1", "localhost", "::1") or host.startswith(("10.89.", "100.64.")):
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                kwargs["context"] = ctx
        try:
            with urllib.request.urlopen(url, **kwargs) as resp:
                ok = 200 <= int(getattr(resp, "status", 0) or 0) < 500
        except Exception as e:  # noqa: BLE001 -- unreachable IS the answer
            logging.getLogger("adk.harnesses.daemon").debug("relay probe %s: %s", base_url, e)
        _relay_probes[base_url] = (now, ok)
        return ok
    finally:
        _relay_probe_lock.release()


def startable_harnesses(rows: list, *, may_drive, relay_ok) -> list:
    """The harnesses a picker should offer: installed, drivable by this caller, and --
    for a relay harness -- with its relay answering (``relay_ok(harness_id)``).
    ``[{id, label}]`` in registry order."""
    out = []
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("installed"):
            continue
        hid = str(r.get("id") or "")
        if not hid:
            continue
        if r.get("transport") == "http-stream" and not relay_ok(hid):
            continue
        if not may_drive(r):
            continue
        out.append({"id": hid, "label": str(r.get("label") or hid)})
    return out


#: Harnesses deferred when auto-picking a default for an omitted ``harness``
#: (e.g. ``awrise --executor session``): single-agent harnesses win over raw
#: shells or multi-agent rooms.
_AUTO_HARNESS_DEFER = frozenset({"group", "terminal", "sandbox"})


def resolve_default_harness(
    requested: str,
    *,
    explicit: bool,
    rows: list,
    may_drive,
    relay_ok,
    allow_non_local_auto: bool = False,
) -> tuple[str, str]:
    """Resolve the harness id for ``POST /sessions`` -> ``(harness_id, error_detail)``.

    Local-first Copilot Fusion policy:
    - Explicit non-empty harness names (other than ``"auto"``) are preserved so
      callers naming a specific harness keep exact semantics (and pass through
      the non-local Fairy escalation gate in ``POST /sessions``).
    - When the caller omitted ``harness`` or passed ``""`` / ``"auto"`` (e.g.
      ``awrise --executor session``), ALWAYS prefer startable **local $0**
      harnesses (``awdk``, ``aither``, ``harness2``, ...) and NEVER silently
      auto-route to non-local credit-consuming harnesses (``antigravity``,
      ``claude``, ``gemini``, ``codex``) unless ``allow_non_local_auto=True``.
      If only non-local harnesses are installed and no local relay answers,
      return a clear refusal naming the local relays and the Fairy escalation
      path so background wakes cannot burn Antigravity/cloud tokens.
    """
    from adk.fusion_gate import LOCAL_HARNESS_PRIORITY, is_non_local_harness

    raw = (requested or "").strip()
    if explicit and raw and raw.lower() != "auto":
        return raw, ""

    startable = startable_harnesses(rows, may_drive=may_drive, relay_ok=relay_ok)
    startable_ids = [h["id"] for h in startable]

    local_ids = [hid for hid in startable_ids if not is_non_local_harness(hid)]
    non_local_ids = [hid for hid in startable_ids if is_non_local_harness(hid)]

    for preferred in LOCAL_HARNESS_PRIORITY:
        if preferred in local_ids:
            return preferred, ""
    for hid in local_ids:
        if hid not in _AUTO_HARNESS_DEFER:
            return hid, ""
    if local_ids:
        return local_ids[0], ""

    if non_local_ids and not allow_non_local_auto:
        return "", (
            "no startable local harness on this host "
            f"(refusing to auto-route into non-local harness(es) {non_local_ids} "
            "without Fairy approval; start local awdk/aither relay or escalate via "
            "Copilot Fusion POST /v1/fusion/escalate)"
        )
    if non_local_ids and allow_non_local_auto:
        for hid in non_local_ids:
            if hid not in _AUTO_HARNESS_DEFER:
                return hid, ""
        return non_local_ids[0], ""

    installed_ids = [
        str(r.get("id") or "")
        for r in (rows or [])
        if isinstance(r, dict) and r.get("installed") and r.get("id")
    ]
    if installed_ids:
        return "", (
            "no startable harness on this host "
            f"(installed={installed_ids}, but none passed relay/entitlement checks; "
            "pass an explicit harness or start a local relay)"
        )
    return "", (
        "no startable harness installed on this host "
        "(install a supported CLI harness or start a local aither/awdk relay)"
    )


SCOPED_LINK_PATHS = (
    "/sessions", "/decisions", "/desk/fleet/status",
    "POST /voice/route", "/voice/active-target",
    # The OS IDE on an enrolled device (2026-10-10). Method-pinned, and the routes
    # additionally require the tunnel's owner verdict (``fs_owner`` in create_app):
    # the link may carry them only for the user who holds the link.
    "GET /fs/list", "GET /fs/read", "POST /fs/write", "GET /git/status", "GET /git/diff",
    "GET /rc/status",
)

#: Mirrors `adk.node_link.LINK_ACTOR_*` (pinned equal by a test; not imported, so
#: the daemon does not pull the websocket client in).
LINK_ACTOR_HEADER = "x-aither-link-actor"
LINK_ACTOR_OWNER = "owner"

#: Peer addresses a LOCAL-ONLY verb (``/sessions/{id}/focus``) accepts. Read at
#: request time, so a test can widen it for its in-process client without the
#: production list ever naming a test host.
LOCAL_CLIENT_HOSTS = ("127.0.0.1", "::1")


def _peer_principals_paths(primary: Path) -> list[Path]:
    """Counterpart WSL2 <-> Windows ``.aither/harness_tokens.json`` paths on the same host.

    On WSL2 machines where both Windows ``adk.harnesses.daemon`` (0.0.0.0:8362) and
    WSL2 ``adk.harnesses.daemon`` (127.0.0.1:8362 via wslrelay) run side-by-side,
    each daemon previously read its own ``~/.aither/harness_tokens.json``. Any brief
    WSL2 restart routed ``127.0.0.1:8362`` to the other daemon, which returned 403 and
    caused ``awconnect``/``awcopilot`` to wipe its saved pairing token and re-prompt.

    Skipped whenever ``AITHER_HARNESS_PRINCIPALS`` is explicitly set (test/custom mode).
    """
    if os.environ.get("AITHER_HARNESS_PRINCIPALS", "").strip():
        return []
    skip_users = {"public", "default", "default user", "all users", "defaultapppool"}
    peers: list[Path] = []
    seen: set[str] = {str(primary)}
    for root in (Path("/var/mnt/c/Users"), Path("/mnt/c/Users")):
        if not root.is_dir():
            continue
        try:
            for user_dir in sorted(root.iterdir()):
                if not user_dir.is_dir() or user_dir.name.lower() in skip_users:
                    continue
                cand = user_dir / ".aither" / "harness_tokens.json"
                if cand.is_file() and str(cand) not in seen:
                    seen.add(str(cand))
                    peers.append(cand)
        except OSError:
            continue
        break  # prefer /var/mnt/c/Users when both symlinks/mounts exist
    return peers


def _is_live_awconnect_entry(entry: Any, now: float) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("label") != "awconnect" and not str(entry.get("principal") or "").startswith("awconnect:"):
        return False
    exp = float(entry.get("expires_at") or 0)
    return exp == 0 or exp > now


def sync_peer_principals(primary: Path = None, peers: list[Path] = None) -> dict[str, int]:
    """Bidirectionally merge live ``awconnect`` token hashes across primary + peer registries.

    Only SHA-256 hashes (never plaintext tokens) are copied, and only live ``awconnect``
    principals are mirrored so host-specific owner/agent tokens stay isolated.
    """
    p = primary or PRINCIPALS_PATH
    peer_list = list(peers) if peers is not None else _peer_principals_paths(p)
    if not peer_list:
        return {"added_primary": 0, "added_peers": 0}
    now = time.time()
    all_paths = [p, *peer_list]
    loaded: dict[Path, dict] = {}
    awconnect_union: dict[str, dict] = {}
    for fp in all_paths:
        if fp.is_file():
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    loaded[fp] = data
                    for digest, entry in data.items():
                        if _is_live_awconnect_entry(entry, now) and digest not in awconnect_union:
                            awconnect_union[digest] = entry
            except (OSError, ValueError):
                continue
    added_primary = 0
    added_peers = 0
    for fp in all_paths:
        if fp not in loaded:
            continue
        missing = {k: v for k, v in awconnect_union.items() if k not in loaded[fp]}
        if not missing:
            continue
        try:
            with _registry_lock(fp):
                fresh = json.loads(fp.read_text(encoding="utf-8"))
                if not isinstance(fresh, dict):
                    continue
                changed = 0
                for k, v in missing.items():
                    if k not in fresh:
                        fresh[k] = v
                        changed += 1
                if changed:
                    _write_registry(fp, fresh)
                    if fp == p:
                        added_primary += changed
                    else:
                        added_peers += changed
        except (OSError, ValueError, TimeoutError):
            continue
    return {"added_primary": added_primary, "added_peers": added_peers}


def load_principals(path: Path = None) -> dict:
    """Read the token->principal registry. Unreadable or malformed = empty.

    A registry that fails to parse must NOT be treated as "deny everyone": that
    turns one typo into a daemon nobody can reach, including the owner holding
    the real bearer. It degrades to the single-bearer behaviour instead, and says
    so on stderr, because a loud downgrade is recoverable and a silent lockout is
    a support call.
    """
    p = path or PRINCIPALS_PATH
    reg: dict = {}
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                reg = dict(data)
        except (OSError, ValueError) as exc:
            sys.stderr.write(
                f"[harness] {p} is unreadable ({exc}); falling back to the single "
                f"shared bearer. Per-client identity is OFF until this parses.\n"
            )
            return {}
    # When using the default host registry, union live awconnect hashes from WSL2/Windows
    # peer registries so split-brain :8362 listeners never reject a valid paired extension.
    if path is None:
        now = time.time()
        for peer in _peer_principals_paths(p):
            try:
                pdata = json.loads(peer.read_text(encoding="utf-8"))
                if isinstance(pdata, dict):
                    for digest, entry in pdata.items():
                        if digest not in reg and _is_live_awconnect_entry(entry, now):
                            reg[digest] = entry
            except (OSError, ValueError):
                continue
    return reg


def mint_scoped_token(
    principal_id: str,
    paths: tuple = SCOPED_LINK_PATHS,
    *,
    ttl_days: int = 30,
    plan: str = "link",
    entitlements: tuple = (),
    path: Path = None,
    label: str = "",
) -> str:
    """Mint a PATH-SCOPED bearer for this daemon and persist its hash.

    Returns the plaintext token ONCE. The registry stores only sha256, so a
    reader of the file learns who exists, not how to authenticate as them.

    This exists so the reverse link never carries the daemon's ROOT token. That
    token can `POST /sessions` a coding agent with filesystem access on this
    machine; a phone that wants to read a session list must not be one stolen
    header away from that. The scope defaults to :data:`SCOPED_LINK_PATHS`.

    The registry is rewritten from a FRESH read every time, and expired entries
    are dropped on the way through, so the file cannot grow without bound and a
    concurrent mint cannot be clobbered by a stale in-memory copy.
    """
    target = path or PRINCIPALS_PATH
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.time()
    target.parent.mkdir(parents=True, exist_ok=True)
    with _registry_lock(target):
        _mint_locked(target, digest, principal_id, paths, plan, entitlements, ttl_days, now,
                     label=label)
    # Mirror freshly paired awconnect hashes to any WSL2/Windows peer harness_tokens.json
    # so both :8362 listeners accept the token immediately without split-brain 403 drops.
    if path is None and (label == "awconnect" or str(principal_id).startswith("awconnect:")):
        for peer in _peer_principals_paths(target):
            try:
                with _registry_lock(peer):
                    _mint_locked(peer, digest, principal_id, paths, plan, entitlements, ttl_days, now,
                                 label=label)
            except (OSError, ValueError, TimeoutError):
                continue
    return token


def _registry_lock(target: Path, timeout: float = 10.0):
    """An exclusive lock beside the registry (O_CREAT|O_EXCL, portable). Two tabs
    minting at once each read-modify-wrote the file with no lock; a read that hit
    the other's half-written file parsed as {} and the next write wiped every entry,
    phone-link tokens included. A lock older than 60 s is a crashed holder: taken over."""
    import contextlib

    lock = target.with_name(target.name + ".lock")

    @contextlib.contextmanager
    def _held():
        deadline = time.time() + timeout
        while True:
            try:
                fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
                break
            except FileExistsError:
                try:
                    if time.time() - lock.stat().st_mtime > 60:
                        lock.unlink()
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    raise TimeoutError(f"registry lock {lock} held for {timeout}s")
                time.sleep(0.05)
        try:
            yield
        finally:
            try:
                lock.unlink()
            except OSError:
                pass

    return _held()


def _write_registry(target: Path, reg: dict) -> None:
    """Write the registry atomically: a concurrent reader sees old or new, never half."""
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(reg, indent=2))
    os.replace(tmp, target)


def _mint_locked(target: Path, digest: str, principal_id: str, paths, plan: str,
                 entitlements, ttl_days, now: float, label: str = "") -> None:
    """Read STRICTLY, add one entry, write atomically. Called under the lock."""
    if target.exists():
        # load_principals() degrades a bad file to {} so the daemon stays reachable;
        # a WRITER must not, or rewriting that {} erases every principal.
        reg = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(reg, dict):
            raise ValueError(f"{target} is not a JSON object; refusing to rewrite it")
    else:
        reg = {}
    reg = {
        k: v for k, v in reg.items()
        if not (isinstance(v, dict) and v.get("expires_at")
                and float(v["expires_at"]) <= now)
    }
    reg[digest] = {
        "principal": principal_id,
        "plan": plan,
        "entitlements": list(entitlements),
        "paths": list(paths),
        "expires_at": now + ttl_days * 86400 if ttl_days else 0,
    }
    if label:
        reg[digest]["label"] = label
    _write_registry(target, reg)
    try:
        os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
    except OSError as exc:
        sys.stderr.write(f"[harness] could not restrict {target}: {exc}\n")


def revoke_label(label: str, *, path: Path = None) -> int:
    """Drop every registry entry carrying ``label``. Returns how many went.

    ``adk harness pair revoke`` uses it to unpair every Awconnect install at once;
    the owner bearer is not in the registry, so it can never be revoked here.
    """
    target = path or PRINCIPALS_PATH
    if not target.exists():
        return 0
    with _registry_lock(target):
        reg = load_principals(target)
        keep = {k: v for k, v in reg.items()
                if not (isinstance(v, dict) and v.get("label") == label)}
        removed = len(reg) - len(keep)
        if removed:
            _write_registry(target, keep)
    if removed:
        try:
            os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
        except OSError as exc:
            sys.stderr.write(f"[harness] could not restrict {target}: {exc}\n")
    return removed


#: The entitlement that lets a principal LABEL another principal as the answerer
#: of a decision card (Genesis names the human it authenticated). It is a label
#: only: attestation is the signed ``answer_receipt`` (awstorage.attest verifies
#: it), and neither this entitlement nor the ``*`` bearer confers any. Deliberately
#: NOT satisfied by ``*``: every agent on the host can read that bearer.
ATTEST_ENTITLEMENT = "decisions:attest"


def answerer_label(principal: "Principal", claimed_by: str = "") -> str:
    """The ``answered_by`` LABEL to record for an answer from ``principal``.

    A registry principal holding ``decisions:attest`` BY NAME may name who it
    authenticated; everything else is recorded as ``daemon:<principal id>``,
    whatever the body claimed. Never an attestation: see ATTEST_ENTITLEMENT.
    """
    who = str(claimed_by or "").strip()
    if ATTEST_ENTITLEMENT in (principal.entitlements or frozenset()) and who:
        return who[:200]
    return f"daemon:{principal.id}"


def is_owner(principal: "Principal") -> bool:
    """The unrestricted caller: the owner bearer, or an unscoped "*" entry."""
    return principal is OWNER_PRINCIPAL or (not principal.paths and principal.has("*"))


def resolve_principal(value: str, bearer: str, registry: dict = None) -> Optional[Principal]:
    """Map a presented bearer token to a Principal, or None if it is not valid.

    Registry entries are matched on sha256 of the presented token, so the file
    holds no usable secret: someone who reads it learns who exists, not how to
    authenticate as them.

    The owner bearer is checked SECOND but is never removed. Locking the operator
    out of their own daemon by adding a registry would make the feature something
    people avoid, and the owner already holds the box.
    """
    presented = (value or "").strip()
    if not presented:
        return None

    reg = load_principals() if registry is None else registry
    if reg:
        digest = hashlib.sha256(presented.encode("utf-8")).hexdigest()
        entry = reg.get(digest)
        if isinstance(entry, dict):
            expires = entry.get("expires_at") or 0
            if expires and float(expires) <= time.time():
                return None                      # expired: not "fall through to owner"
            return Principal(
                id=str(entry.get("principal") or "unknown"),
                plan=str(entry.get("plan") or "free"),
                entitlements=frozenset(entry.get("entitlements") or ()),
                paths=tuple(entry.get("paths") or ()),
            )

    # constant-time: a wrong token must not reveal how much of it was right
    if hmac.compare_digest(presented, bearer):
        return OWNER_PRINCIPAL
    return None


def validate_cwd(cwd: str) -> str:
    """Confirm ``cwd`` is inside an allowed root. Empty allowlist = host trusted."""
    if not cwd:
        return cwd
    roots = allowed_roots()
    if not roots:
        return cwd
    target = Path(cwd).expanduser().resolve()
    for root in roots:
        try:
            target.relative_to(root)
            return str(target)
        except ValueError:
            continue
    raise ManagerError(
        f"cwd {target} is outside the allowed roots for this daemon "
        f"({os.pathsep.join(str(r) for r in roots)})"
    )


SPAWN_PREFLIGHT_ENV = "AITHER_HARNESS_SPAWN_PREFLIGHT"


def _spawn_preflight_on(env: Optional[dict] = None) -> bool:
    env = os.environ if env is None else env
    return (env.get(SPAWN_PREFLIGHT_ENV) or "1").strip().lower() not in ("0", "false", "no", "off")


def local_profile_refusal(model_profile: str, env: Optional[dict] = None, check=None) -> str:
    """Why a session on ``model_profile`` must not start now, or "" when it may.

    Only a LOCAL (bridge) profile whose model the model spine reports as not served
    is refused; an unreachable spine or an unknown model cannot be judged and starts.
    ``AITHER_HARNESS_SPAWN_PREFLIGHT=0`` turns the check off.
    """
    if not (model_profile or "").strip() or not _spawn_preflight_on(env):
        return ""
    if check is None:
        from adk.harnesses.local_servable import spawn_refusal as check
    try:
        return str(check(model_profile) or "")
    except Exception as exc:  # noqa: BLE001 - a broken preflight never blocks a spawn
        sys.stderr.write(f"[harness] local-profile preflight failed: {exc}\n")
        return ""


def local_profile_availability(rows: list, env: Optional[dict] = None, annotate=None) -> list:
    """``/profiles`` rows with ``available`` on each local profile the spine can judge."""
    if not _spawn_preflight_on(env):
        return rows
    if annotate is None:
        from adk.harnesses.local_servable import annotate_profiles as annotate
    try:
        return annotate(rows)
    except Exception as exc:  # noqa: BLE001 - the list still answers without verdicts
        sys.stderr.write(f"[harness] local-profile availability failed: {exc}\n")
        return rows


def interrupt_refusal(state: str, transport: str) -> dict[str, str]:
    """Why ``interrupt`` did nothing, and what stops the session instead."""
    if state in ("exited", "failed"):
        reason = f"the session has already ended (state={state})"
    elif state in ("idle", "ready", "starting"):
        reason = f"no turn is running to interrupt (state={state})"
    else:
        reason = (f"the {transport or 'harness'} transport has no interrupt channel; "
                  "a running turn cannot be cancelled without ending the session")
    return {"state": state, "reason": reason,
            "to_end_it": "DELETE /sessions/{id} (awsh_end) stops the session"}


#: Harnesses whose brain is a model THIS box serves (the awdk loop on adk serve).
LOCAL_MODEL_HARNESSES = ("awdk",)
MODEL_REQUIRED_ENV = "AITHER_HARNESS_MODEL_REQUIRED"
MODEL_URL_ENV = "AITHER_HARNESS_MODEL_URL"


def _probe_models(url: str, timeout: float = 5.0) -> str:
    """GET ``<url>/models`` (the OpenAI-compatible listing). "" = answered, else why not."""
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(url.rstrip("/") + "/models", timeout=timeout) as resp:
            return "" if 200 <= resp.status < 300 else f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001 - every transport failure is the same verdict
        return f"{type(exc).__name__}: {exc}"[:200]


def local_model_refusal(harness: str, env: Optional[dict] = None, probe=_probe_models) -> str:
    """Why a local-model harness must not start now, or "" when it may.

    Off unless ``AITHER_HARNESS_MODEL_REQUIRED=1``. A sovereign appliance sets it so a
    builder lane whose local model is missing says so at ``POST /sessions`` (503,
    "blocked: no local model ..."), instead of starting a session whose every turn dies
    in the background while the caller waits hours for evidence that never comes.
    """
    env = os.environ if env is None else env
    if harness not in LOCAL_MODEL_HARNESSES:
        return ""
    if (env.get(MODEL_REQUIRED_ENV) or "").strip().lower() not in ("1", "true", "yes", "on"):
        return ""
    url = (env.get(MODEL_URL_ENV) or "").strip()
    if not url:
        return f"blocked: no local model ({MODEL_URL_ENV} is not set on this daemon)"
    why = probe(url)
    return f"blocked: no local model at {url} ({why})" if why else ""


try:  # pragma: no cover - import guard
    from pydantic import BaseModel, Field
except ImportError:  # The daemon needs fastapi+pydantic; the rest of the
    # package must stay importable without them so the CLI can still run
    # sessions in-process on a box with no web stack.
    BaseModel = None  # type: ignore[assignment]
    Field = None  # type: ignore[assignment]

try:  # pragma: no cover - import guard
    # MODULE level, and it has to be: this file uses `from __future__ import
    # annotations`, so every annotation is a STRING that FastAPI resolves against
    # the MODULE globals. `Request` imported only inside create_app() therefore
    # does not resolve -- FastAPI cannot tell it is the request object, treats it
    # as a query parameter, and every authed route answers 422 instead of 200.
    from fastapi import Request
except ImportError:
    Request = None  # type: ignore[assignment]


class DeviceFlowState:
    """In-memory tracker for device flow approvals (short-lived, cleaned up regularly)."""

    def __init__(self):
        self._state: dict[str, dict[str, Any]] = {}

    def get(self, device_code: str) -> Optional[dict[str, Any]]:
        """Get current state of a device code. Returns None if expired/unknown."""
        entry = self._state.get(device_code)
        if entry is None:
            return None
        if time.time() > entry.get("expires_at", 0):
            del self._state[device_code]
            return None
        return entry

    def set(self, device_code: str, status: str, expires_at: float) -> None:
        """Update state for a device code."""
        self._state[device_code] = {
            "status": status,
            "expires_at": expires_at,
            "updated_at": time.time(),
        }

    def cleanup(self) -> None:
        """Remove expired entries. Called periodically."""
        now = time.time()
        expired = [k for k, v in self._state.items() if now > v.get("expires_at", 0)]
        for k in expired:
            del self._state[k]


# Global device flow state (short-lived, renewed on each daemon restart).
_device_flow_state = DeviceFlowState()


if BaseModel is not None:

    class CreateSession(BaseModel):  # type: ignore[misc]
        """Request body for POST /sessions.

        Defined at MODULE level on purpose. This file uses
        ``from __future__ import annotations``, so every endpoint annotation is
        a string that FastAPI resolves against the endpoint's MODULE globals —
        a model defined inside ``create_app`` is invisible there, and FastAPI
        silently degrades it to a query parameter (a 422 that reads like a
        client bug rather than a wiring bug).
        """

        harness: str = "claude"
        cwd: str = ""
        model_profile: str = ""
        model: str = ""
        permission_mode: str = ""
        resume_session_id: str = ""
        system_prompt_append: str = ""
        add_dirs: list[str] = Field(default_factory=list)
        allowed_tools: list[str] = Field(default_factory=list)
        mcp_config: str = ""
        target: str = ""
        extra_args: list[str] = Field(default_factory=list)
        title: str = ""
        owner: str = ""
        #: Opt-in at spawn: may a PEER agent's steer be typed straight into this
        #: session's pty? Default off (``SessionConfig.allow_peer_input``); the owner
        #: still lands immediately either way.
        allow_peer_input: bool = False
        #: Relay-session fields. ``SessionConfig`` accepted ``agent`` and
        #: ``participants`` and the CLI sent them, but this model did not declare
        #: them, so ``model_dump()`` dropped both and EVERY ``--harness aither
        #: --agent atlas`` session ran as aither (measured 2026-09-21). A field that
        #: exists on the config must exist here -- check_door_relay.py DOOR001.
        agent: str = ""
        participants: list[str] = Field(default_factory=list)
        base_url: str = ""
        #: Opt-in connector env (``SessionConfig.connectors``): only ``["github"]``,
        #: which hands the child git/gh access as the connected account. Anything
        #: else is refused 400 at create; empty = no connector token at all.
        connectors: list[str] = Field(default_factory=list)
        #: Optional Antigravity multi-account selector (``agy-swap-rs --use-account``):
        #: slot number, alias, email, or ``"auto"`` to pick the healthiest pool.
        account: str = ""
        #: A skill or slash command from ``.claude/skills`` / ``.claude/commands``
        #: (cwd first, then ~), rendered into ``system_prompt_append``. Not a
        #: SessionConfig field: it is resolved here and never travels further.
        skill: str = ""
        skill_arguments: str = ""
        #: Copilot Fusion Fairy escalation gate fields. Autonomous wakes/agents
        #: requesting a non-local harness (antigravity/claude/gemini/codex) must
        #: present owner approval (``escalation_approved=True`` or an answered
        #: Fairy ``escalation_card_id``); otherwise POST /sessions raises a Fairy
        #: Decision Card and returns 409 instead of silently burning credits.
        escalation_approved: bool = False
        escalation_card_id: str = ""
        escalation_reason: str = ""
        require_fairy_approval: Optional[bool] = None
        #: Initial PTY dimensions for PTY_STREAM harnesses (aither-tui, awsh, terminal).
        #: Forwarded to SessionManager.create(rows=..., cols=...) so narrow mobile viewports
        #: spawn with the real column count from millisecond 0 instead of desktop 100x30.
        rows: Optional[int] = None
        cols: Optional[int] = None
        #: Optional initial prompt for direct Antigravity conversation spawn
        #: (``harness="antigravity"`` via ``agentapi new-conversation``) or
        #: immediate first-turn submission on daemon-managed harnesses
        #: (``awdk``, ``aither``, ``aither-tui``, ``claude``). Excluded from
        #: ``SessionConfig``.
        prompt: str = ""
        #: Alias for ``prompt`` accepted from desktop/mission-control dispatchers.
        initial_prompt: str = ""

    class AgyAccountAction(BaseModel):  # type: ignore[misc]
        """``POST /antigravity/accounts`` body for ``agy-swap-rs`` account operations."""

        action: str = "status"
        account: str = ""
        family: str = ""
        tag: str = ""
        reason: str = ""
        fallback_strategy: str = ""
        cooldown_minutes: int = 0
        refresh: bool = False
        force: bool = False
        apply: bool = False

    class AutopilotConfig(BaseModel):  # type: ignore[misc]
        """``POST /sessions/{id}/autopilot`` body. Module level for the same
        ``from __future__ import annotations`` reason as every model here."""

        enabled: bool
        text: str = "continue"
        max_steers: int = 20
        min_interval_s: float = 120.0

    class SendInput(BaseModel):  # type: ignore[misc]
        text: str
        #: True = deliver as a COMPLETE turn (a pty adds the Enter). False = raw
        #: keystrokes, which is what a terminal attach forwards.
        submit: bool = False

    class SessionMessage(BaseModel):  # type: ignore[misc]
        """``POST /sessions/{id}/message`` and ``/send`` body."""

        text: str = ""
        message: str = ""
        prompt: str = ""
        title: str = ""
        delivery: str = "auto"

    class VoiceRouteRequest(BaseModel):  # type: ignore[misc]
        """``POST /voice/route`` body: one spoken or typed utterance to route across sessions."""

        text: str
        surface: str = "voice"
        capture: str = "push-to-talk"
        speaker_verified: bool = False
        media_playing: bool = False
        context: dict[str, Any] = Field(default_factory=dict)

    class ActiveTargetBody(BaseModel):  # type: ignore[misc]
        """``POST /voice/active-target`` body: pin or clear the cross-surface voice target."""

        session_id: str = ""
        title: str = ""
        harness: str = ""
        cwd: str = ""
        surface: str = "ui"
        clear: bool = False

    class ResizeInput(BaseModel):  # type: ignore[misc]
        rows: int = 30
        cols: int = 100

    class WakeSessionBody(BaseModel):  # type: ignore[misc]
        """``POST /sessions/{id}/wake`` body: how many trailing log events to hand back."""

        tail: int = 200

    class ProvisionSandbox(BaseModel):  # type: ignore[misc]
        workspace_slug: str
        repos: list[str] = Field(default_factory=list)

    class AnswerDecision(BaseModel):  # type: ignore[misc]
        """Body for POST /decisions/{id}/answer.

        Module level for the reason documented on ``CreateSession`` above: with
        ``from __future__ import annotations`` a model defined inside
        ``create_app`` is invisible to FastAPI's resolver, which silently
        downgrades it to a query parameter and answers every POST with a 422 that
        reads like a client bug.
        """

        choice: str
        note: str = ""
        via: str = "api"
        #: Identity CLAIM a chat bridge attaches, same shape and same
        #: no-registry no-op semantics as ``WakeCreate.origin`` /
        #: ``WakeUpdate.origin`` (see ``_wake_reauthorize_origin``). Added so
        #: ANSWERING a spawning recipe card (wakes-add / wakes-set-command)
        #: gets the identical re-check RAISING one already gets --
        #: previously this model carried no origin field at all, so the
        #: "propose, then confirm" split had origin-narrowing on the propose
        #: half only. A caller (or an agent tool holding the same bearer,
        #: e.g. the awrise toolpack's ``awrise_confirm``) could raise a card
        #: through a narrowed/scoped principal and then answer it with no
        #: origin claim whatsoever, and nothing here would have noticed
        #: (security finding 2026-09-19). Optional and origin-narrowing only
        #: NARROWS what the bearer already allows, so a caller holding
        #: ``wakes:create``/``*`` outright (the default, no-registry
        #: deployment) is unaffected either way -- this closes the
        #: asymmetry for a hardened deployment (a principals registry +
        #: ``channels.json``), it does not by itself change what the shared,
        #: unscoped daemon bearer can do.
        origin: Optional["WakeOrigin"] = None
        #: LABELS from the answering surface. ``answered_by`` is honoured only from
        #: a principal holding ``decisions:attest`` by name (else
        #: ``daemon:<principal>``); ``answered_surface`` defaults to ``via``.
        answered_by: str = ""
        answered_surface: str = ""
        #: The attesting surface's SIGNED receipt ({alg, kid, receipt, sig}). Stored
        #: verbatim from any caller: the daemon cannot verify it and does not need
        #: to -- a receipt nobody can forge is worthless to an agent that attaches
        #: one, and verifiers check the signature. Any ``answer_attested`` boolean
        #: in the body is ignored (not a field).
        answer_receipt: Optional[dict] = None
        #: The VAULT receipt a credential card closes on: signed by the vault
        #: door (secure_prompt.vault_credential) over the card id, secret name,
        #: scope and the value's sha256. A credential card answered without a
        #: valid one is a 409 -- the marker alone is one constant string.
        credential_receipt: Optional[dict] = None

    class CancelDecision(BaseModel):  # type: ignore[misc]
        note: str = ""

    class ReviseDecision(BaseModel):  # type: ignore[misc]
        """``POST /decisions/{id}/revise``: the text of an OPEN card; None = keep."""

        title: Optional[str] = None
        summary: Optional[str] = None
        facts: Optional[list[str]] = None
        urgency: Optional[str] = None
        dedupe_key: Optional[str] = None

    class RaiseOption(BaseModel):  # type: ignore[misc]
        key: str
        label: str
        consequence: str = ""

    class RaiseDecision(BaseModel):  # type: ignore[misc]
        """Body for POST /decisions — raising a card from off-box.

        Module level for the same reason as ``AnswerDecision``: with
        ``from __future__ import annotations`` a model defined inside ``create_app``
        is invisible to FastAPI's resolver, which downgrades it to a query parameter
        and answers every POST with a 422 that reads like a client bug.

        No credential VALUE field exists here, and none may ever be added. A
        credential card names WHICH secret is wanted and WHY; the value goes
        owner -> masked field -> vault and is verified by read-back length only.
        """

        title: str
        kind: str = "decision"
        urgency: str = "normal"
        summary: str = ""
        facts: list[str] = Field(default_factory=list)
        options: list[RaiseOption] = Field(default_factory=list)
        default: str = ""
        #: A B2 card: an option that destroys or externally commits something.
        #: It can never be closed by an INFERRED answer (a default or a
        #: recommendation read out of "yes") -- the owner must name the option.
        irreversible: bool = False
        secret_name: str = ""
        credential_format: str = "password"
        credential_scope: str = "platform"
        credential_description: str = ""
        # ---- dedupe / card recipes ------------------------------------------
        # A producer that raises on EVERY failing pass (awrise's report policy is
        # the first) needs "one failing streak = one card, ever". The store has
        # that guard and keys it on ``dedupe_key``; until these three fields
        # existed here, every card raised through this route carried
        # ``dedupe_key=""`` and the guard at store.create() was skipped outright.
        # So the property held on the awask CLI path and nowhere else — and this
        # route is the one Discord, awdesk and AitherDesktop all reach through.
        #
        # ``card_recipe`` + ``recipe_vars`` are the other half: they name the
        # TEMPLATE, and the store's transition turns the owner's answer into the
        # action the recipe promised. A raise that names a recipe is built BY the
        # recipe (title, options, consequences, deadline, dedupe key and all), so
        # an off-box caller cannot invent an option key that maps to no action.
        dedupe_key: str = ""
        card_recipe: str = ""
        recipe_vars: dict[str, str] = Field(default_factory=dict)
        # The universe object this card concerns (``svc:Secrets``, ``platform``).
        # Unrelated to dedupe; an off-grammar value is stored as "".
        subject: str = ""
        # Generated UI (A2UI v0.9, ``adk.decisions.card_ui``). Every Button must
        # send ``answer:<an option key>`` of the card it rides on; anything else
        # is a 422 before the store is touched.
        ui: Optional[dict[str, Any]] = None
        # provenance — set by the caller that authenticated the raiser
        raised_by: str = ""
        agent: str = ""
        session_id: str = ""
        #: The RAISING process and the LONG-LIVED process that owns its terminal
        #: tab. Both are recorded so a card is bound to the session's life: when
        #: ``session_pid`` is gone, nobody is left to read the answer and the
        #: store's requester-gone sweep retires the card instead of leaving a
        #: zombie the owner can never answer (2026-11-20). ``0`` = not measured,
        #: which is never read as "gone". Until these fields existed every card
        #: raised through this route stored the DAEMON's own pid (the
        #: DecisionSource default), so the one honest liveness signal was lost.
        pid: int = 0
        session_pid: int = 0
        cwd: str = ""
        via: str = "api"

    class SteerDecision(BaseModel):  # type: ignore[misc]
        text: str
        via: str = "api"

    class AskCredential(BaseModel):  # type: ignore[misc]
        """Body for POST /decisions/ask-credential: WHICH secret and WHY.

        No value field, ever -- same rule as ``RaiseDecision``. The value goes
        owner -> masked field -> vault; the asker learns only stored/digest.
        """

        secret_name: str
        why: str = ""
        scope: str = "platform"
        description: str = ""
        agent: str = ""
        session_id: str = ""
        cwd: str = ""
        task: str = ""
        harness: str = ""
        wait_seconds: float = 0
        #: The universe object the ask concerns; "" = ``secret:<secret_name>``.
        subject: str = ""

    class FsWrite(BaseModel):  # type: ignore[misc]
        """Body for POST /fs/write -- the browser IDE saving a file."""

        path: str
        content: str
        expected_sha256: str = ""
        create: bool = False

    class ChatReply(BaseModel):  # type: ignore[misc]
        """Body for POST /decisions/chat-reply — a raw chat message from a DM bridge.

        The caller (the fleet's Discord service, a Telegram bot, ...) forwards the
        owner's message VERBATIM plus the sender identity it observed; this daemon
        re-authorizes against ~/.aither/decisions/channels.json via the tested
        fail-closed bridge, so a compromised or miswired forwarder cannot answer
        cards for a sender the owner never bound. ``is_direct_message`` has no
        default for the same reason ``DecisionChannelBridge.on_message`` gives it
        none: a forwarder that cannot prove DM-ness must say False and be denied.
        """

        platform: str
        user_id: str
        text: str
        is_direct_message: bool
        # The card the FORWARDER last showed the owner, so a bare "2" from the
        # phone resolves to the card they are looking at, not a guess.
        last_sent_card: str = ""

    class WakeOrigin(BaseModel):  # type: ignore[misc]
        """Identity CLAIM attached to a /wakes mutation by a chat bridge.

        The daemon re-checks it against the owner-bound ``channels.json`` through
        the same fail-closed ``authorize`` that ``/decisions/chat-reply`` uses. It
        can only NARROW what the bearer allows, never widen it. ``is_direct_message``
        has no default for the reason ``ChatReply`` gives it none.
        """

        model_config = {"extra": "forbid"}

        platform: str
        user_id: str
        is_direct_message: bool

    class WakeMutate(BaseModel):  # type: ignore[misc]
        """Optional body for POST /wakes/{name}/{enable|disable|run}.

        Module level for the reason documented on ``CreateSession``. ``extra`` is
        forbidden on purpose: scope (home, binary, argv, cwd, env) comes from the
        daemon's own process environment and never from the payload.
        """

        model_config = {"extra": "forbid"}

        note: str = ""
        origin: Optional[WakeOrigin] = None

    class WakeCreate(BaseModel):  # type: ignore[misc]
        """Body for POST /wakes — register a NEW wake.

        Module level for the reason ``CreateSession`` documents. ``command``,
        ``every`` and (when given) ``cwd`` are each payload-checked — non-empty,
        bounded, no control bytes — before any argv is built; the CLI's own
        grammar for ``every``/``timeout`` still runs inside the spawned process,
        so a payload-safe but malformed interval is a 502 (the CLI's exit code),
        never a silent daemon accept. ``extra`` is forbidden for the same reason
        ``WakeMutate`` forbids it: scope (home, binary, argv) never comes from
        the payload.
        """

        model_config = {"extra": "forbid"}

        name: str
        command: str
        every: str
        timeout: Optional[int] = None
        cwd: Optional[str] = None
        note: str = ""
        origin: Optional[WakeOrigin] = None

    class WakeUpdate(BaseModel):  # type: ignore[misc]
        """Body for PATCH /wakes/{name} — CHANGE an existing wake.

        At least one of ``command``/``every``/``timeout``/``cwd`` is required
        (400 "no fields to update" otherwise); each supplied field is validated
        exactly like ``WakeCreate`` validates it.
        """

        model_config = {"extra": "forbid"}

        command: Optional[str] = None
        every: Optional[str] = None
        timeout: Optional[int] = None
        cwd: Optional[str] = None
        note: str = ""
        origin: Optional[WakeOrigin] = None

    class CreateRoom(BaseModel):  # type: ignore[misc]
        id: str = DEFAULT_ROOM
        title: str = ""

    class PublishEvent(BaseModel):  # type: ignore[misc]
        """One AitherEvent from any producer. Module level for the reason above.

        Everything except ``type`` and ``actor`` is optional on the wire: ``seq`` is
        stamped by the room, and ``pillar`` is DERIVED from the event type when
        absent. That is what makes adding a producer a one-line change rather than an
        integration — it emits the event names it already has and lands in the right
        lane.

        ``to``/``hops`` (U15) are the addressing fields ``Room._normalise`` already
        validates via ``_normalise_addressing`` — but a pydantic model only forwards
        the keys it DECLARES, so before these two existed here every HTTP-posted
        addressed event was silently stripped to an unaddressed one before
        ``room.publish()`` ever saw ``to``/``hops``, and the room-side validation and
        the steer dispatcher (see ``steer_dispatch.py``) never ran for this producer.
        Defaults match ``_normalise_addressing``'s own "absent" case (``[]``/``0``)
        so an unaddressed POST is byte-identical to today's behaviour.
        """

        type: str
        actor: dict[str, Any]
        room: str = DEFAULT_ROOM
        pillar: Optional[str] = None
        tier: str = "host"
        session: str = ""
        stage: str = ""
        payload: dict[str, Any] = Field(default_factory=dict)
        correlation_id: str = ""
        causation_id: str = ""
        ts: float = 0.0
        v: int = 0
        id: str = ""
        to: list[str] = Field(default_factory=list)
        hops: int = 0

    class LinkDeviceCodeResponse(BaseModel):  # type: ignore[misc]
        """Response from POST /auth/link — initiates device flow.

        The daemon does NOT mint credentials; it only relays portal's device-flow
        endpoints and tracks approval status. The browser must navigate to
        verification_uri for the user to enter the code and approve.
        """

        user_code: str
        device_code: str
        verification_uri: str
        expires_in: int

    class LinkStatusResponse(BaseModel):  # type: ignore[misc]
        """Response from GET /auth/link/status/{device_code}."""

        status: str  # "pending" | "approved" | "denied" | "expired"
        expires_at: float  # Unix timestamp

    class SubmitRun(BaseModel):  # type: ignore[misc]
        """Body for POST /awrun/submit — see adk.builtin_tools.queue_submit for
        the field meaning per kind ("agent" needs task+agent, "ci" needs
        workflow, "comet-deploy" needs service_name and is trust-plane gated
        inside awrun itself, not here). Module level for the same
        ``from __future__ import annotations`` reason as every model above.
        """

        kind: str
        priority: int = 0
        paths: list[str] = Field(default_factory=list)
        task: str = ""
        agent: str = ""
        adk_args: list[str] = Field(default_factory=list)
        workflow: str = ""
        ref: str = ""
        inputs: dict[str, Any] = Field(default_factory=dict)
        service_name: str = ""
        target: str = ""
        spec: dict[str, Any] = Field(default_factory=dict)

    class BumpRun(BaseModel):  # type: ignore[misc]
        priority: int

    class PairPoll(BaseModel):  # type: ignore[misc]
        """Body for POST /pair/poll (Awconnect pairing)."""

        pair_id: str

    class PairApprove(BaseModel):  # type: ignore[misc]
        """Body for POST /pair/approve (owner only)."""

        code: str

    class SolveRequest(BaseModel):  # type: ignore[misc]
        """Body for POST /solve — bounded reasoning / workspace debug / fusion solve."""

        prompt: str = ""
        goal: str = ""
        task: str = ""
        env: str = ""
        cwd: str = ""
        workspace_dir: str = ""
        verify_cmd: str = ""
        test_cmd: str = ""
        effort: Optional[str] = None
        mode: str = ""
        game: str = ""
        env_dir: str = ""
        max_calls: Optional[int] = None
        max_actions: Optional[int] = None
        wall_s: Optional[float] = None
        timeout: Optional[float] = None
        tier: str = ""
        backend: str = ""
        model: str = ""
        run_dir: str = ""
        fusion: bool = False
        preset: str = ""

    class CodegraphQueryRequest(BaseModel):  # type: ignore[misc]
        """Body for POST /codegraph/query — AST / semantic / call-graph lookup."""

        q: str = ""
        query: str = ""
        k: int = 10
        limit: Optional[int] = None
        root: str = ""
        cwd: str = ""
        mode: str = "query"
        hints: str = ""


#: Fallback port on Windows when 127.0.0.1:8362 is already shadowed by WSL2's
#: ``wslrelay.exe`` loopback forwarding.
WINDOWS_WSL_FALLBACK_PORT = 8363


def _detect_windows_wslrelay_on_port(
    port: int = 8362,
    *,
    platform: Optional[str] = None,
    run: Optional[Any] = None,
) -> tuple[bool, str]:
    """Detect if ``127.0.0.1:<port>`` on Windows is occupied by ``wslrelay.exe``.

    Returns ``(True, detail)`` when a listening TCP socket on ``port`` belongs to
    WSL2's relay process so the native Windows daemon can shift to ``:8363``
    instead of colliding with or silently shadowing WSL2. Never raises.
    """
    if (platform or os.name) != "nt":
        return False, ""
    import subprocess as _subprocess

    runner = run or _subprocess.run
    flags = getattr(_subprocess, "CREATE_NO_WINDOW", 0)
    try:
        ns = runner(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            timeout=5,
            stdin=_subprocess.DEVNULL,
            creationflags=flags,
        )
    except Exception:  # noqa: BLE001 -- best-effort probe
        return False, ""
    if getattr(ns, "returncode", 1) != 0:
        return False, ""

    target_suffix = f":{int(port)}"
    pids: list[str] = []
    for raw_line in (getattr(ns, "stdout", "") or "").splitlines():
        parts = raw_line.split()
        if len(parts) < 5:
            continue
        proto, local_addr, _foreign, state, pid = parts[0], parts[1], parts[2], parts[3], parts[4]
        if proto.upper() != "TCP" or state.upper() != "LISTENING":
            continue
        if not local_addr.endswith(target_suffix):
            continue
        host_part = local_addr[: -len(target_suffix)].strip("[]")
        if host_part not in ("127.0.0.1", "0.0.0.0", "::1", "::"):
            continue
        if pid.isdigit() and pid not in pids:
            pids.append(pid)

    for pid in pids:
        try:
            tl = runner(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=5,
                stdin=_subprocess.DEVNULL,
                creationflags=flags,
            )
        except Exception:  # noqa: BLE001
            continue
        out = (getattr(tl, "stdout", "") or "").strip()
        if not out:
            continue
        image = out.splitlines()[0].split(",", 1)[0].strip().strip('"')
        low = image.lower()
        if low in ("wslrelay.exe", "wslhost.exe", "vmmem", "vmmemwsl"):
            return True, f"pid={pid} image={image}"
    return False, ""


def resolve_windows_bind_port(
    requested_port: int = 0,
    *,
    env: Optional[dict[str, str]] = None,
    platform: Optional[str] = None,
    wslrelay_probe: Optional[Any] = None,
) -> tuple[int, str]:
    """Resolve the daemon bind port, guarding against Windows ``wslrelay.exe`` on :8362.

    Order:
    1. Explicit ``requested_port > 0`` always wins.
    2. Explicit ``AITHER_HARNESS_PORT`` or ``AWNIX_HARNESS_PORT`` always wins.
    3. Default ``8362`` — except on Windows when ``127.0.0.1:8362`` is occupied by
       ``wslrelay.exe``, in which case native Windows shifts cleanly to ``:8363``.
    """
    if requested_port and int(requested_port) > 0:
        return int(requested_port), ""
    env_map = os.environ if env is None else env
    for key in ("AITHER_HARNESS_PORT", "AWNIX_HARNESS_PORT"):
        raw = (env_map.get(key) or "").strip()
        if raw.isdigit() and 1 <= int(raw) <= 65535:
            return int(raw), ""
    default_port = 8362
    plat = platform or os.name
    if plat == "nt":
        probe = wslrelay_probe or _detect_windows_wslrelay_on_port
        occupied, detail = probe(default_port)
        if occupied:
            note = (
                f"127.0.0.1:{default_port} is shadowed by wslrelay.exe ({detail}); "
                f"defaulting native Windows harness daemon to :{WINDOWS_WSL_FALLBACK_PORT} "
                f"(set AITHER_HARNESS_PORT to override)"
            )
            return WINDOWS_WSL_FALLBACK_PORT, note
    return default_port, ""


def _windows_session_id(*, platform: Optional[str] = None) -> Optional[int]:
    """Return the current Windows Terminal Services session id, or None off Windows."""
    if (platform or os.name) != "nt":
        return None
    try:
        import ctypes

        sid = ctypes.c_uint32(0)
        ok = ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))
        return int(sid.value) if ok else None
    except Exception:  # noqa: BLE001
        return None


def check_windows_session_zero(
    *,
    env: Optional[dict[str, str]] = None,
    platform: Optional[str] = None,
    session_id_probe: Optional[Any] = None,
) -> Optional[str]:
    """Refuse Windows Session 0 non-interactive daemon misconfig with a clear auto-fix hint.

    Returns an error message string when running in Windows Session 0 without
    ``AITHER_ALLOW_SESSION0=1``, else ``None``.
    """
    plat = platform or os.name
    if plat != "nt":
        return None
    env_map = os.environ if env is None else env
    if (env_map.get("AITHER_ALLOW_SESSION0") or "").strip().lower() in ("1", "true", "yes", "on"):
        return None
    probe = session_id_probe or _windows_session_id
    sid = probe()
    if sid == 0:
        return (
            "Refusing to start AitherShell harness daemon in Windows Session 0 "
            "(non-interactive service/Scheduled Task session: interactive PTYs, "
            "Windows Terminal, awdesk tray, and desktop window focus cannot attach). "
            "Auto-fix: re-register the Scheduled Task with LogonType=InteractiveToken "
            "(run only when user is logged on), or launch from an interactive user "
            "session via `adk harness up`, or set AITHER_ALLOW_SESSION0=1 for "
            "headless-only operation."
        )
    return None


def _normalize_router_root_url(url: str) -> str:
    """Strip trailing slashes and any OpenAI ``/v1`` suffix from a router root URL."""
    cleaned = (url or "").strip().rstrip("/")
    if cleaned.lower().endswith("/v1"):
        cleaned = cleaned[:-3].rstrip("/")
    return cleaned


def _fusion_router_url(env: Optional[dict[str, str]] = None) -> str:
    """Resolve the awrouter / MicroScheduler base URL for ``/v1/fusion/*`` proxying."""
    env_map = os.environ if env is None else env
    for key in ("AWROUTER_URL", "AITHER_ROUTER_URL", "AITHER_MICROSCHEDULER_URL"):
        raw = _normalize_router_root_url(env_map.get(key) or "")
        if raw:
            return raw
    return "https://127.0.0.1:8150"


def _is_internal_mesh_host(host: str) -> bool:
    """True for loopback, Podman/Aither internal 10.89/16, or RFC 6598 100.64.0.0/10 CGNAT."""
    import ipaddress

    cleaned = (host or "").strip().lower().strip("[]")
    if not cleaned:
        return False
    if cleaned in ("127.0.0.1", "localhost", "::1") or cleaned.startswith("10.89."):
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    return addr.version == 4 and addr.packed[0] == 100 and 64 <= addr.packed[1] <= 127


def _loopback_tls_verify(url: str, *, env: Optional[dict[str, str]] = None) -> Any:
    """Return an ``httpx`` ``verify=`` value appropriate for ``url``.

    Prefers the AitherNet CA bundle via ``adk._tls.tls_verify()`` so enrolled
    hosts perform full TLS verification. For loopback / private-mesh HTTPS URLs
    on fresh hosts with no CA bundle installed, degrades cleanly to ``False``
    unless ``AITHER_TLS_VERIFY=strict``.
    """
    if not (url or "").lower().startswith("https://"):
        return True
    env_map = os.environ if env is None else env
    explicit_flag = (env_map.get("AITHER_TLS_VERIFY") or "").strip().lower()
    try:
        from adk._tls import ssl_context, tls_verify

        v = tls_verify()
    except Exception:  # noqa: BLE001
        v = True
    if v is False:
        return False
    if isinstance(v, str):
        return ssl_context(v)
    if explicit_flag == "strict":
        return True
    host = (urlsplit(url).hostname or "").lower()
    if _is_internal_mesh_host(host):
        return False
    return True


def _workspace_git_diff(cwd: str, max_bytes: int = 32768) -> str:
    """Best-effort bounded ``git diff`` inside ``cwd`` (never raises)."""
    if not cwd or not os.path.isdir(cwd):
        return ""
    import subprocess as _subprocess

    try:
        res = _subprocess.run(
            ["git", "diff"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            stdin=_subprocess.DEVNULL,
            creationflags=getattr(_subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode != 0:
            return ""
        text = res.stdout or ""
        if len(text) > max_bytes:
            return text[:max_bytes] + "\n... [diff truncated] ..."
        return text
    except Exception:  # noqa: BLE001
        return ""


def _execute_bounded_solve(body: "SolveRequest", resolved_cwd: str) -> dict[str, Any]:
    """Run one bounded solve for ``POST /solve`` and return structured JSON.

    Invokes ``adk.reasoning.solve._shell.run_bounded_solve`` directly for
    standard bounded reasoning envs (``toy``/``arc``), and uses the exact same
    bounded subprocess contract (clamped limits, timeout + grace kill, JSON
    extraction, summary rendering) when extended workspace/debug/fusion params
    (``cwd``, ``verify_cmd``, ``effort``, ``mode``, ``env='debug'``, ``fusion``)
    are supplied.
    """
    import subprocess as _subprocess

    from adk.reasoning.solve import _shell

    prompt = (body.prompt or body.goal or body.task or "").strip()
    verify_cmd = (body.verify_cmd or body.test_cmd or "").strip()
    effort = str(body.effort).strip() if body.effort not in (None, "") else ""
    mode = (body.mode or "").strip()
    raw_env = (body.env or "").strip().lower()
    wall_raw = body.wall_s if body.wall_s is not None else body.timeout

    # Decide whether this goes straight through _shell.run_bounded_solve or extended CLI solve.
    direct_shell = (
        not body.fusion
        and not verify_cmd
        and (raw_env in _shell.ENVS or (not raw_env and not prompt))
    )

    if direct_shell:
        eff_env = raw_env or "toy"
        shell_args: dict[str, Any] = {"env": eff_env}
        if body.game:
            shell_args["game"] = body.game
        if body.env_dir:
            shell_args["env_dir"] = body.env_dir
        if body.max_calls is not None:
            shell_args["max_calls"] = body.max_calls
        if body.max_actions is not None:
            shell_args["max_actions"] = body.max_actions
        if wall_raw is not None:
            shell_args["wall_s"] = wall_raw
        if body.tier:
            shell_args["tier"] = body.tier
        if body.backend:
            shell_args["backend"] = body.backend
        if body.model:
            shell_args["model"] = body.model
        if body.run_dir:
            shell_args["run_dir"] = body.run_dir
        if resolved_cwd:
            shell_args["cwd"] = resolved_cwd
        if prompt:
            shell_args["prompt"] = prompt
        if effort:
            shell_args["effort"] = effort
        if mode:
            shell_args["mode"] = mode
        raw = _shell.run_bounded_solve(shell_args)
    else:
        # Clamp limits with the exact same ceiling constants as _shell.
        try:
            calls = int(_shell._clamp(body.max_calls, _shell.DEFAULTS["max_calls"], _shell.MAX_CALLS, integer=True))
            acts = int(_shell._clamp(body.max_actions, _shell.DEFAULTS["max_actions"], _shell.MAX_ACTIONS, integer=True))
            wall = float(_shell._clamp(wall_raw, _shell.DEFAULTS["wall_s"], _shell.MAX_WALL_S, integer=False))
        except ValueError as exc:
            raw = {"exit_code": 2, "error": f"bad arguments: {exc}"}
            eff_env = raw_env or ("fusion" if body.fusion else "debug")
        else:
            if body.fusion:
                eff_env = "fusion"
                if not prompt:
                    raw = {"exit_code": 2, "error": "bad arguments: prompt is required for fusion solve"}
                else:
                    argv = [
                        sys.executable, "-m", "adk.cli", "solve", prompt,
                        "--fusion",
                        "--preset", (body.preset or "sovereign").strip().lower(),
                        "--work-dir", resolved_cwd or os.getcwd(),
                        "--wall-s", "%g" % wall,
                        "--json",
                    ]
                    if effort:
                        argv += ["--effort", effort]
                    if body.model:
                        argv += ["--model", body.model]
                    raw = _run_solve_subprocess(argv, wall, _shell, cwd=resolved_cwd or None)
            else:
                eff_env = raw_env or "debug"
                valid_cli_envs = ("counter", "gridwalk", "arc", "system", "debug")
                if eff_env not in valid_cli_envs:
                    raw = {
                        "exit_code": 2,
                        "error": f"bad arguments: env must be one of {', '.join(valid_cli_envs)}, got {eff_env!r}",
                    }
                else:
                    argv = [
                        sys.executable, "-m", "adk.cli", "solve",
                        "--env", eff_env,
                        "--budget", str(calls),
                        "--max-actions", str(acts),
                        "--wall-s", "%g" % wall,
                        "--json",
                    ]
                    if eff_env == "debug" and resolved_cwd:
                        argv += ["--root", resolved_cwd]
                    if verify_cmd:
                        argv += ["--test-cmd", verify_cmd]
                    if prompt:
                        argv += ["--goal", prompt]
                    if effort:
                        argv += ["--effort", effort]
                    if mode in ("plain", "sase"):
                        argv += ["--mode", mode]
                    if body.game:
                        argv += ["--game", body.game]
                    if body.env_dir:
                        argv += ["--env-dir", body.env_dir]
                    if body.backend:
                        argv += ["--backend", body.backend]
                    if body.model:
                        argv += ["--model", body.model]
                    if body.run_dir:
                        argv += ["--run-dir", body.run_dir]
                    raw = _run_solve_subprocess(argv, wall, _shell, cwd=resolved_cwd or None)

    exit_code = int(raw.get("exit_code", 2))
    won = bool(raw.get("won", False))
    err = raw.get("error")
    if won:
        verdict = "won"
    elif exit_code == 2 or err:
        verdict = "error"
    else:
        verdict = "did_not_win"
    diff_text = _workspace_git_diff(resolved_cwd) if resolved_cwd else ""
    trace = raw.get("strategy_trace") if isinstance(raw.get("strategy_trace"), list) else (
        raw.get("trace") if isinstance(raw.get("trace"), list) else []
    )
    out: dict[str, Any] = dict(raw)
    out.update({
        "ok": bool(won or (exit_code == 0 and not err)),
        "verdict": verdict,
        "won": won,
        "exit_code": exit_code,
        "env": eff_env,
        "cwd": resolved_cwd or None,
        "verify_cmd": verify_cmd or None,
        "effort": effort or raw.get("effort"),
        "mode": mode or None,
        "diff": diff_text,
        "trace": trace,
        "summary": _shell.render_summary(raw),
    })
    return out


def _run_solve_subprocess(
    argv: list[str],
    wall: float,
    shell_mod: Any,
    *,
    cwd: Optional[str] = None,
) -> dict[str, Any]:
    """Execute bounded ``adk solve`` child process and normalize its JSON payload."""
    import subprocess as _subprocess

    try:
        proc = _subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=wall + shell_mod.GRACE_S,
            stdin=_subprocess.DEVNULL,
            creationflags=getattr(_subprocess, "CREATE_NO_WINDOW", 0),
        )
    except _subprocess.TimeoutExpired:
        return {
            "exit_code": 2,
            "error": (
                "adk solve did not finish within %gs (wall_s + %gs grace); killed"
                % (wall + shell_mod.GRACE_S, shell_mod.GRACE_S)
            ),
            "argv": argv[1:],
        }
    except OSError as exc:
        return {"exit_code": 2, "error": f"cannot start {argv[0]}: {exc}"}
    rc = int(proc.returncode)
    stdout, stderr = proc.stdout or "", proc.stderr or ""
    doc = shell_mod._last_json_object(stdout)
    if doc is None:
        return {
            "exit_code": rc if rc else 2,
            "error": "adk solve printed no JSON result",
            "stdout_tail": shell_mod._tail(stdout),
            "stderr_tail": shell_mod._tail(stderr),
        }
    out = shell_mod._summarise(doc, rc)
    for extra_k in ("final_reply", "preset", "cost_usd", "ignis_passed", "effort", "intent", "model", "rounds", "tool_calls"):
        if extra_k in doc and extra_k not in out:
            out[extra_k] = doc[extra_k]
    if rc == 2 and stderr.strip():
        out.setdefault("stderr_tail", shell_mod._tail(stderr))
    return out


def unified_diff(
    prev: dict[str, dict[str, Any]], cur: dict[str, dict[str, Any]],
) -> dict[str, list]:
    """What changed between two session-directory views keyed by row id.

    ``upserted`` carries every row that is new or differs in any field; ``removed``
    carries the ids that are gone. Applying both to ``prev`` yields ``cur``.
    """
    upserted = [row for sid, row in cur.items() if prev.get(sid) != row]
    removed = [sid for sid in prev if sid not in cur]
    return {"upserted": upserted, "removed": removed}


def recall_awm_context(cwd: str) -> str:
    """awm's scoped facts for ``cwd`` as prompt text, or "" (awm is optional)."""
    try:
        from awm.claude_hook import build
        from awm.cli import DEFAULT_DB
    except ImportError:
        return ""
    try:
        out = build(DEFAULT_DB, cwd=Path(cwd))
    except Exception as exc:  # noqa: BLE001 -- memory must never block a session start
        print(f"awm memory not injected: {type(exc).__name__}: {exc}", file=sys.stderr)
        return ""
    return ((out or {}).get("hookSpecificOutput") or {}).get("additionalContext", "")


def _self_update_status() -> Optional[dict[str, Any]]:
    try:
        from adk import self_update

        return self_update.status()
    except Exception:  # noqa: BLE001 - health never fails on a report
        return None


#: Permission modes a router-spawned worker may carry. ``bypassPermissions`` is
#: deliberately absent: an environment variable must never turn the first-message
#: listener into an auto-approving agent.
THREAD_ROUTER_PERMISSION_MODES = ("default", "acceptEdits", "plan")


def thread_router_permission_mode(environ: Optional[dict] = None) -> Optional[str]:
    """``AITHER_THREAD_ROUTER_PERMISSION_MODE``, validated.

    Returns ``""`` when unset (the harness's own default, today's behaviour), the mode
    when it is one of :data:`THREAD_ROUTER_PERMISSION_MODES`, and ``None`` when it is
    anything else -- the caller MUST refuse to start the router and log why.
    ``bypassPermissions`` can never arrive this way.
    """
    env = os.environ if environ is None else environ
    raw = str(env.get("AITHER_THREAD_ROUTER_PERMISSION_MODE") or "").strip()
    if not raw:
        return ""
    if raw in THREAD_ROUTER_PERMISSION_MODES:
        return raw
    sys.stderr.write(
        "[daemon] thread router refused: AITHER_THREAD_ROUTER_PERMISSION_MODE="
        f"{raw!r} is not one of {', '.join(THREAD_ROUTER_PERMISSION_MODES)}; "
        "bypassPermissions is never accepted from this env\n")
    return None


def thread_router_session_config(request: Any, *, harness: str,
                                 permission_mode: str) -> SessionConfig:
    """The ``SessionConfig`` a router-spawned worker starts from.

    Extracted from the spawn closure so the tool profile is testable without a daemon:
    ``permission_mode`` travels exactly as ``POST /sessions`` sends it, and the router
    never invents a looser one. A value outside the allowlist is refused here too, so
    no second caller can route ``bypassPermissions`` around the env check.
    """
    if permission_mode and permission_mode not in THREAD_ROUTER_PERMISSION_MODES:
        raise ValueError(
            f"permission mode {permission_mode!r} is not allowed for a router-spawned "
            f"worker (one of {', '.join(THREAD_ROUTER_PERMISSION_MODES)})")
    system_prompt_append = (
        "You were started by the thread router for "
        f"{request.surface}:{request.thread_id}. The request that opened this "
        "thread is in your steering mailbox; do that work, then reply in the "
        "room."
    )
    slot_id = str(getattr(request, "slot_id", "") or "").strip()
    pool = str(getattr(request, "pool", "") or "").strip()
    owns = tuple(getattr(request, "owns", ()) or ())
    must_not_touch = tuple(getattr(request, "must_not_touch", ()) or ())
    sibling_digests = tuple(getattr(request, "sibling_digests", ()) or ())
    worktree_path = str(getattr(request, "worktree_path", "") or "").strip()
    scope_lines: list[str] = []
    if slot_id:
        scope_lines.append(f"slot_id: {slot_id}")
    if pool:
        scope_lines.append(f"pool: {pool}")
    if owns:
        scope_lines.append(f"owns: {', '.join(owns)}")
    if must_not_touch:
        scope_lines.append(f"must_not_touch: {', '.join(must_not_touch)}")
    if worktree_path:
        scope_lines.append(f"worktree_path: {worktree_path}")
    if sibling_digests:
        scope_lines.append("sibling_digests: " + " | ".join(sibling_digests))
    if scope_lines:
        system_prompt_append += "\n\n[Swarm Scope]\n" + "\n".join(scope_lines)

    if harness not in ("aither", "awdk", "group"):
        from adk.reasoning_doctrine import with_doctrine

        system_prompt_append = with_doctrine(system_prompt_append)
    effective_cwd = validate_cwd(worktree_path) if worktree_path else validate_cwd(os.getcwd())
    is_swarm_slot = bool(slot_id or getattr(request, "surface", "") == "swarm")
    return SessionConfig(
        harness=harness,
        cwd=effective_cwd,
        title=request.title,
        system_prompt_append=system_prompt_append,
        permission_mode=permission_mode,
        allow_peer_input=is_swarm_slot,
    )


def _work_item_hooks(work_items: Any, policy: Any):
    """The router's two work-item callables: the admission gate and the recorder.

    Both are closures over the one store so a process cannot record an item in a
    different table from the one it admitted into. The gate is deterministic: it reads
    the request's surface, sender and actor kind, and the operator's policy. It never
    reads the message text -- outside text is data, not authority.
    """
    def admission(request: Any) -> dict:
        decision = work_items.check(
            policy,
            surface=request.surface,
            thread_id=request.thread_id,
            event_id=request.event_id,
            sender=request.sender,
            sender_id=request.sender_id,
            human=bool(getattr(request, "human", True)),
            addressed=bool(getattr(request, "addressed", True)),
        )
        return {
            "accepted": decision.kind == "accept",
            "observed": decision.kind == "would_accept",
            "reason": decision.reason,
        }

    def on_routed(request: Any, worker_id: str) -> None:
        item = work_items.by_event(
            request.surface, request.thread_id, request.event_id)
        if item is None:
            # The router accepted on its owner-plan stamp alone (no admission hook was
            # consulted); record the item so the lifecycle exists anyway.
            item = work_items.record(
                surface=request.surface,
                thread_id=request.thread_id,
                event_id=request.event_id,
                title=request.title,
                sender=request.sender,
                mandate=_work_items_mod.Mandate(
                    strength="explicit",
                    basis="addressed",
                    sender=str(request.sender_id or ""),
                    policy_version=str(getattr(policy, "version", "")),
                    scope="",
                    surface=request.surface,
                ),
            )
        work_items.start(item.id, worker_id)

    return admission, on_routed


def _work_item_view(item: Any) -> dict:
    """One work item as the panel reads it: the stage first, identifiers folded after."""
    name, action = _work_items_mod.stage(item)
    return {
        "id": item.id,
        "surface": item.surface,
        "thread_id": item.thread_id,
        "title": item.title,
        "status": item.status,
        "stage": name,
        "action": action,
        "report_state": item.report_state,
        "worker_id": item.worker_id,
        "attention": item.attention,
        "outcome": item.outcome,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
        "mandate": {
            "strength": item.mandate.strength,
            "basis": item.mandate.basis,
            "policy_version": item.mandate.policy_version,
        },
    }


_DPOP_ALLOWED_ALGS = frozenset({"ES256", "EdDSA", "RS256"})
_DPOP_PRIVATE_JWK_FIELDS = frozenset({"d", "p", "q", "dp", "dq", "qi", "oth", "k"})
_DPOP_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_DPOP_MAX_AGE_S = 60
_DPOP_CLOCK_SKEW_S = 5


class DPoPVerificationError(ValueError):
    """Raised when an RFC 9449 DPoP proof fails verification."""


@_dataclasses.dataclass(frozen=True)
class DPoPProof:
    """Verified RFC 9449 DPoP proof claims + RFC 7638 JWK thumbprint."""

    jkt: str
    jti: str
    htm: str
    htu: str
    iat: float
    alg: str


class _DPoPReplayCache:
    """Bounded, thread-safe TTL cache rejecting replayed DPoP ``jti`` values."""

    def __init__(self, ttl_s: float = 120.0, max_entries: int = 10_000) -> None:
        self._ttl_s = float(ttl_s)
        self._max_entries = int(max_entries)
        self._lock = threading.Lock()
        self._seen: dict[str, float] = {}

    def check_and_store(self, jti: str, now: float) -> bool:
        """Return True and record ``jti`` if unseen; return False on replay."""
        with self._lock:
            expired = [k for k, exp in self._seen.items() if exp <= now]
            for k in expired:
                del self._seen[k]
            if jti in self._seen:
                return False
            if len(self._seen) >= self._max_entries:
                oldest = min(self._seen, key=self._seen.__getitem__)
                del self._seen[oldest]
            self._seen[jti] = now + self._ttl_s
            return True


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    if not isinstance(segment, str) or not segment or not _DPOP_B64URL_RE.match(segment):
        raise DPoPVerificationError("malformed base64url segment")
    pad = "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(segment + pad)
    except Exception as exc:
        raise DPoPVerificationError(f"invalid base64url encoding: {exc}") from exc


def _normalize_htu(url: str) -> str:
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        raise DPoPVerificationError("invalid request URL for htu")
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path}"


def _dpop_jwk_thumbprint(jwk: dict[str, Any]) -> str:
    """Compute RFC 7638 SHA-256 JWK thumbprint (base64url without padding)."""
    kty = jwk.get("kty")
    if kty == "EC":
        required = ("crv", "kty", "x", "y")
    elif kty == "OKP":
        required = ("crv", "kty", "x")
    elif kty == "RSA":
        required = ("e", "kty", "n")
    else:
        raise DPoPVerificationError(f"unsupported JWK kty: {kty!r}")
    canonical: dict[str, str] = {}
    for key in required:
        val = jwk.get(key)
        if not isinstance(val, str) or not val:
            raise DPoPVerificationError(f"missing JWK field {key!r}")
        canonical[key] = val
    encoded = json.dumps(canonical, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return _b64url_encode(hashlib.sha256(encoded).digest())


def _verify_dpop_jws_signature(
    alg: str,
    jwk: dict[str, Any],
    signing_input: bytes,
    signature: bytes,
) -> None:
    """Verify JWS signature using the embedded public JWK via ``cryptography``."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    except ImportError as exc:  # pragma: no cover - cryptography is a core dep
        raise DPoPVerificationError(f"cryptography unavailable: {exc}") from exc

    kty = jwk.get("kty")
    try:
        if alg == "ES256":
            if kty != "EC" or jwk.get("crv") != "P-256":
                raise DPoPVerificationError("ES256 requires EC P-256 JWK")
            x_bytes = _b64url_decode(jwk.get("x", ""))
            y_bytes = _b64url_decode(jwk.get("y", ""))
            if len(x_bytes) != 32 or len(y_bytes) != 32:
                raise DPoPVerificationError("invalid P-256 coordinate length")
            if len(signature) != 64:
                raise DPoPVerificationError("ES256 signature must be 64 bytes (r||s)")
            pub = ec.EllipticCurvePublicNumbers(
                int.from_bytes(x_bytes, "big"),
                int.from_bytes(y_bytes, "big"),
                ec.SECP256R1(),
            ).public_key()
            der_sig = encode_dss_signature(
                int.from_bytes(signature[:32], "big"),
                int.from_bytes(signature[32:], "big"),
            )
            pub.verify(der_sig, signing_input, ec.ECDSA(hashes.SHA256()))
        elif alg == "EdDSA":
            if kty != "OKP" or jwk.get("crv") != "Ed25519":
                raise DPoPVerificationError("EdDSA requires OKP Ed25519 JWK")
            x_bytes = _b64url_decode(jwk.get("x", ""))
            if len(x_bytes) != 32:
                raise DPoPVerificationError("invalid Ed25519 public key length")
            pub = ed25519.Ed25519PublicKey.from_public_bytes(x_bytes)
            pub.verify(signature, signing_input)
        elif alg == "RS256":
            if kty != "RSA":
                raise DPoPVerificationError("RS256 requires RSA JWK")
            n_bytes = _b64url_decode(jwk.get("n", ""))
            e_bytes = _b64url_decode(jwk.get("e", ""))
            pub = rsa.RSAPublicNumbers(
                int.from_bytes(e_bytes, "big"),
                int.from_bytes(n_bytes, "big"),
            ).public_key()
            if pub.key_size < 2048:
                raise DPoPVerificationError("RSA key must be at least 2048 bits")
            pub.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        else:
            raise DPoPVerificationError(f"unsupported DPoP alg: {alg!r}")
    except DPoPVerificationError:
        raise
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise DPoPVerificationError(f"signature verification failed: {exc}") from exc


def verify_dpop_proof(
    proof_jwt: str,
    *,
    method: str,
    url: str,
    access_token: str,
    replay_cache: Optional[_DPoPReplayCache] = None,
    max_age_s: int = _DPOP_MAX_AGE_S,
    clock_skew_s: int = _DPOP_CLOCK_SKEW_S,
    now: Optional[float] = None,
) -> DPoPProof:
    """Verify an RFC 9449 DPoP proof JWT bound to ``access_token``, ``method``, and ``url``."""
    if not isinstance(proof_jwt, str) or not proof_jwt.strip():
        raise DPoPVerificationError("empty DPoP proof")
    parts = proof_jwt.strip().split(".")
    if len(parts) != 3:
        raise DPoPVerificationError("DPoP proof must be a 3-part JWS")
    header_b64, payload_b64, sig_b64 = parts

    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except DPoPVerificationError:
        raise
    except Exception as exc:
        raise DPoPVerificationError(f"malformed JWT JSON: {exc}") from exc
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise DPoPVerificationError("JWT header and payload must be JSON objects")

    typ = header.get("typ")
    if not isinstance(typ, str) or typ.lower() != "dpop+jwt":
        raise DPoPVerificationError(f"invalid typ: {typ!r}")

    alg = header.get("alg")
    if not isinstance(alg, str) or alg not in _DPOP_ALLOWED_ALGS:
        raise DPoPVerificationError(f"unsupported alg: {alg!r}")

    jwk = header.get("jwk")
    if not isinstance(jwk, dict):
        raise DPoPVerificationError("missing public jwk header")
    if _DPOP_PRIVATE_JWK_FIELDS.intersection(jwk):
        raise DPoPVerificationError("jwk must not include private key parameters")

    signature = _b64url_decode(sig_b64)
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    _verify_dpop_jws_signature(alg, jwk, signing_input, signature)
    jkt = _dpop_jwk_thumbprint(jwk)

    htm = payload.get("htm")
    expected_method = method.upper()
    if not isinstance(htm, str) or htm != expected_method:
        raise DPoPVerificationError(f"htm mismatch: got {htm!r}, expected {expected_method!r}")

    htu = payload.get("htu")
    if not isinstance(htu, str) or not htu or "?" in htu or "#" in htu:
        raise DPoPVerificationError("invalid htu claim")
    expected_htu = _normalize_htu(url)
    if _normalize_htu(htu) != expected_htu:
        raise DPoPVerificationError(f"htu mismatch: got {htu!r}, expected {expected_htu!r}")

    iat = payload.get("iat")
    if isinstance(iat, bool) or not isinstance(iat, (int, float)) or not math.isfinite(iat):
        raise DPoPVerificationError("invalid iat claim")
    ts = time.time() if now is None else float(now)
    if iat < ts - max_age_s or iat > ts + clock_skew_s:
        raise DPoPVerificationError("iat outside allowed freshness window")

    jti = payload.get("jti")
    if not isinstance(jti, str) or not jti.strip() or len(jti) > 256:
        raise DPoPVerificationError("invalid jti claim")

    ath = payload.get("ath")
    expected_ath = _b64url_encode(hashlib.sha256(access_token.encode("utf-8")).digest())
    if not isinstance(ath, str) or not hmac.compare_digest(ath, expected_ath):
        raise DPoPVerificationError("ath access token hash mismatch")

    if replay_cache is not None and not replay_cache.check_and_store(jti, ts):
        raise DPoPVerificationError("replayed DPoP jti")

    return DPoPProof(jkt=jkt, jti=jti, htm=htm, htu=expected_htu, iat=float(iat), alg=alg)


# ─────────────────────────────────────────────────────────────────────────────
# Antigravity two-way phone bridge (agentapi dispatch + native transcript)
# ─────────────────────────────────────────────────────────────────────────────

_AG_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_AG_META_BLOCK_RE = re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL)
_AG_SETTINGS_BLOCK_RE = re.compile(
    r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", re.DOTALL
)
_AG_SYS_MSG_RE = re.compile(
    r"<SYSTEM_MESSAGE>\s*((?:(?!<SYSTEM_MESSAGE>).)*?)\s*</SYSTEM_MESSAGE>", re.DOTALL
)
_AG_TRANSCRIPT_MAX_BYTES = 1024 * 1024
_AG_TRANSCRIPT_MAX_LINE_BYTES = 4 * 1024 * 1024
_AG_TRANSCRIPT_MAX_FIELD_CHARS = 4000
_AG_TRANSCRIPT_MAX_EVENTS = 400
_AG_SEND_TIMEOUT_S = 30.0
_AG_SPAWN_TIMEOUT_S = 30.0
_AG_RECENT_TTL_S = 300.0


def _ag_epoch(stamp: Any) -> float:
    from datetime import datetime

    if isinstance(stamp, (int, float)):
        return float(stamp)
    raw = str(stamp or "").strip()
    if not raw:
        return 0.0
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _antigravity_brain_dir() -> Path:
    override = os.environ.get("ANTIGRAVITY_BRAIN_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if app_data:
        return Path(app_data).expanduser() / "brain"
    return Path.home() / ".gemini" / "antigravity" / "brain"


def _antigravity_transcript_file(session_id: str, row_path: str = "") -> Optional[Path]:
    """Resolve the best readable Antigravity JSONL transcript for *session_id*.

    Prefers compact ``transcript.jsonl`` over huge ``transcript_full.jsonl`` when
    both sit in the same ``.system_generated/logs/`` directory so bounded tail
    reads capture far more conversation turns.
    """
    from adk.harnesses.session_verbs import SESSION_ID_RE

    if row_path:
        cand = Path(row_path)
        if cand.suffix.lower() == ".jsonl":
            if cand.name == "transcript_full.jsonl":
                compact = cand.with_name("transcript.jsonl")
                try:
                    if compact.is_file() and compact.stat().st_size > 0:
                        return compact
                except OSError as exc:
                    logger.debug("Compact Antigravity transcript stat skipped: %s", exc)
            if cand.is_file():
                return cand
    sid = str(session_id or "").strip()
    if not sid or sid in (".", "..") or not SESSION_ID_RE.match(sid):
        return None
    logs_dir = _antigravity_brain_dir() / sid / ".system_generated" / "logs"
    for fname in ("transcript.jsonl", "transcript_full.jsonl"):
        cand = logs_dir / fname
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
        except OSError:
            continue
    return None


def _parse_antigravity_conversation_id(raw: str) -> str:
    """Extract the conversation UUID from ``agentapi new-conversation`` JSON stdout."""
    text = (raw or "").strip()
    if not text:
        return ""
    candidates: list[Any] = []
    try:
        candidates.append(json.loads(text))
    except ValueError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    candidates.append(json.loads(line))
                except ValueError:
                    continue
    for obj in candidates:
        if not isinstance(obj, dict):
            continue
        resp = obj.get("response") if isinstance(obj.get("response"), dict) else {}
        raw_nc = resp.get("newConversation")
        new_conv = raw_nc if isinstance(raw_nc, dict) else {}
        conv = obj.get("conversation") if isinstance(obj.get("conversation"), dict) else {}
        for val in (
            new_conv.get("conversationId"),
            new_conv.get("conversation_id"),
            conv.get("id"),
            obj.get("conversationId"),
            obj.get("conversation_id"),
            obj.get("id"),
        ):
            cid = str(val or "").strip()
            if cid:
                return cid
    return ""


def _clean_antigravity_user_text(raw: str) -> str:
    s = str(raw or "")
    m = _AG_USER_REQ_RE.search(s)
    if m:
        s = m.group(1)
    else:
        s = _AG_META_BLOCK_RE.sub("", s)
        s = _AG_SETTINGS_BLOCK_RE.sub("", s)
    return s.strip()


def _clean_antigravity_system_text(raw: str) -> str:
    s = str(raw or "")
    m = _AG_SYS_MSG_RE.search(s)
    if m:
        s = m.group(1)
    return s.strip()


def _parse_antigravity_tool_args(args: Any) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    for key, val in list(args.items())[:24]:
        k = str(key)
        if isinstance(val, str):
            stripped = val.strip()
            if len(stripped) >= 2 and (
                (stripped[0] == '"' and stripped[-1] == '"')
                or (stripped[0] in "[{" and stripped[-1] in "]}")
            ):
                try:
                    decoded = json.loads(stripped)
                    val = decoded
                except ValueError as exc:
                    logger.debug("Non-JSON tool arg %r left as raw string: %s", k, exc)
        if isinstance(val, str) and len(val) > 1000:
            val = val[:999] + "…"
        out[k] = val
    return out


def _extract_ask_question(tool_calls: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Surface structured ``ask_question`` metadata for 1-tap option buttons on mobile."""
    for tc in tool_calls:
        name = str(tc.get("name") or "").lower()
        if "question" not in name:
            continue
        args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
        question = str(
            args.get("question")
            or args.get("Question")
            or args.get("prompt")
            or args.get("text")
            or args.get("title")
            or ""
        ).strip()
        raw_opts = (
            args.get("options")
            or args.get("Options")
            or args.get("choices")
            or args.get("Choices")
            or []
        )
        options: list[str] = []
        if isinstance(raw_opts, list):
            for opt in raw_opts[:12]:
                if isinstance(opt, str) and opt.strip():
                    options.append(opt.strip())
                elif isinstance(opt, dict):
                    label = str(
                        opt.get("label") or opt.get("text") or opt.get("value") or ""
                    ).strip()
                    if label:
                        options.append(label)
        if question or options:
            return {"question": question, "options": options}
    return None


def read_antigravity_transcript(
    path: Path,
    session_id: str,
    *,
    since: int = -1,
    limit: int = 256 * 1024,
    max_messages: int = 0,
) -> dict[str, Any]:
    """Read and normalize an Antigravity ``transcript.jsonl`` into messages + events.

    Bounded in bytes, line length, and field length (mirroring ``transcript_tail``)
    so arbitrarily large conversation transcripts never block the daemon.
    """
    from adk.harnesses.transcript_tail import TranscriptUnavailable

    target = Path(path)
    if target.suffix.lower() != ".jsonl" or not target.is_file():
        raise TranscriptUnavailable(f"no readable transcript for session {session_id!r}")
    limit = max(1, min(int(limit), _AG_TRANSCRIPT_MAX_BYTES))
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise TranscriptUnavailable(str(exc)) from exc

    tail = since is None or since < 0 or since > size
    start = max(0, size - limit) if tail else int(since)
    messages: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    skipped = 0

    def _clip(text: str) -> str:
        return text if len(text) <= _AG_TRANSCRIPT_MAX_FIELD_CHARS else (
            text[: _AG_TRANSCRIPT_MAX_FIELD_CHARS - 1] + "…"
        )

    try:
        with target.open("rb") as handle:
            if tail and start > 0:
                handle.seek(start - 1)
                if handle.read(1) != b"\n":
                    handle.readline(_AG_TRANSCRIPT_MAX_LINE_BYTES)
            else:
                handle.seek(start)
            offset = handle.tell()
            first = offset
            while offset - first < limit and len(events) < _AG_TRANSCRIPT_MAX_EVENTS:
                line = handle.readline(_AG_TRANSCRIPT_MAX_LINE_BYTES + 1)
                if not line:
                    break
                if not line.endswith(b"\n"):
                    if len(line) <= _AG_TRANSCRIPT_MAX_LINE_BYTES:
                        break
                    dropped, complete = len(line), False
                    while True:
                        chunk = handle.readline(_AG_TRANSCRIPT_MAX_LINE_BYTES)
                        if not chunk:
                            break
                        dropped += len(chunk)
                        if chunk.endswith(b"\n"):
                            complete = True
                            break
                    if not complete:
                        break
                    offset += dropped
                    skipped += 1
                    continue
                line_start = offset
                offset += len(line)
                try:
                    entry = json.loads(line.decode("utf-8", errors="replace"))
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(entry, dict):
                    continue

                rtype = str(entry.get("type") or "").upper()
                source = str(entry.get("source") or "").upper()
                created_at = str(entry.get("created_at") or entry.get("timestamp") or "")
                ts = _ag_epoch(created_at)
                step_index = entry.get("step_index")
                seq_base = line_start

                if rtype == "USER_INPUT" or source == "USER_EXPLICIT":
                    text = _clip(_clean_antigravity_user_text(entry.get("content") or ""))
                    if not text:
                        continue
                    messages.append({
                        "role": "user",
                        "text": text,
                        "tool_calls": [],
                        "ts": ts,
                        "created_at": created_at,
                        "step_index": step_index,
                    })
                    events.append({
                        "seq": seq_base,
                        "session_id": session_id,
                        "ts": ts,
                        "kind": "turn.started",
                        "text": text,
                        "tool": "",
                        "tool_use_id": "",
                        "data": {"step_index": step_index},
                        "turn": 0,
                    })
                    continue

                if rtype == "PLANNER_RESPONSE":
                    text = _clip(str(entry.get("content") or entry.get("response") or "").strip())
                    thinking = _clip(str(entry.get("thinking") or "").strip())
                    raw_tcs = entry.get("tool_calls")
                    tool_calls: list[dict[str, Any]] = []
                    if isinstance(raw_tcs, list):
                        for tc in raw_tcs:
                            if not isinstance(tc, dict):
                                continue
                            tname = str(tc.get("name") or "").strip()
                            if not tname:
                                continue
                            tool_calls.append({
                                "name": tname,
                                "args": _parse_antigravity_tool_args(tc.get("args")),
                            })
                    if not (text or tool_calls or thinking):
                        continue
                    msg: dict[str, Any] = {
                        "role": "assistant",
                        "text": text,
                        "tool_calls": tool_calls,
                        "ts": ts,
                        "created_at": created_at,
                        "step_index": step_index,
                    }
                    if thinking:
                        msg["thinking"] = thinking
                    model = str(entry.get("model") or "").strip()
                    if model:
                        msg["model"] = model
                    ask_q = _extract_ask_question(tool_calls)
                    if ask_q:
                        msg["ask_question"] = ask_q
                    messages.append(msg)

                    ev_i = 0
                    if thinking:
                        events.append({
                            "seq": seq_base + ev_i,
                            "session_id": session_id,
                            "ts": ts,
                            "kind": "thinking.delta",
                            "text": thinking,
                            "tool": "",
                            "tool_use_id": "",
                            "data": {"step_index": step_index},
                            "turn": 0,
                        })
                        ev_i += 1
                    if text:
                        events.append({
                            "seq": seq_base + ev_i,
                            "session_id": session_id,
                            "ts": ts,
                            "kind": "text.delta",
                            "text": text,
                            "tool": "",
                            "tool_use_id": "",
                            "data": {"step_index": step_index, "model": model},
                            "turn": 0,
                        })
                        ev_i += 1
                    for tc in tool_calls:
                        events.append({
                            "seq": seq_base + ev_i,
                            "session_id": session_id,
                            "ts": ts,
                            "kind": "tool.call",
                            "text": "",
                            "tool": tc["name"],
                            "tool_use_id": "",
                            "data": {"input": tc["args"], "step_index": step_index},
                            "turn": 0,
                        })
                        ev_i += 1
                    continue

                if rtype == "SYSTEM_MESSAGE" or source in ("SYSTEM", "SYSTEM_SDK"):
                    text = _clip(_clean_antigravity_system_text(entry.get("content") or ""))
                    if not text:
                        continue
                    messages.append({
                        "role": "system",
                        "text": text,
                        "tool_calls": [],
                        "ts": ts,
                        "created_at": created_at,
                        "step_index": step_index,
                    })
                    events.append({
                        "seq": seq_base,
                        "session_id": session_id,
                        "ts": ts,
                        "kind": "notice",
                        "text": text,
                        "tool": "",
                        "tool_use_id": "",
                        "data": {"step_index": step_index, "source": source},
                        "turn": 0,
                    })
                    continue

                if rtype == "GENERIC" and entry.get("error"):
                    err_text = _clip(str(entry.get("error") or "").strip())
                    if err_text:
                        messages.append({
                            "role": "system",
                            "text": f"Tool error: {err_text}",
                            "tool_calls": [],
                            "ts": ts,
                            "created_at": created_at,
                            "step_index": step_index,
                        })
                        events.append({
                            "seq": seq_base,
                            "session_id": session_id,
                            "ts": ts,
                            "kind": "error",
                            "text": err_text,
                            "tool": "",
                            "tool_use_id": "",
                            "data": {"step_index": step_index},
                            "turn": 0,
                        })
    except OSError as exc:
        raise TranscriptUnavailable(f"read {target.name}: {exc}") from exc

    if max_messages and max_messages > 0 and len(messages) > max_messages:
        messages = messages[-max_messages:]

    return {
        "messages": messages,
        "events": events,
        "next": offset,
        "size": size,
        "more": offset < size,
        "truncated": bool(tail and first > 0),
        "skipped_lines": skipped,
    }


def _dispatch_antigravity_send_message(
    session_id: str,
    text: str,
    *,
    title: str = "",
    row: Optional[dict[str, Any]] = None,
    authority: str = "owner",
    sender: str = "owner",
) -> tuple[bool, dict[str, Any]]:
    """Dispatch ``agentapi send-message <id> <text>`` asynchronously (non-blocking).

    Validates binary + hub credentials synchronously so missing dependencies fall
    back cleanly to the steering mailbox before returning an HTTP receipt.
    """
    import subprocess

    from adk.harnesses.registry import resolve_agentapi_binary, resolve_antigravity_hub_env

    binary = resolve_agentapi_binary()
    if not binary:
        return False, {"fallback_reason": "agentapi binary not found"}
    hub_env = resolve_antigravity_hub_env()
    if not (hub_env.get("ANTIGRAVITY_LS_ADDRESS") and hub_env.get("ANTIGRAVITY_CSRF_TOKEN")):
        return False, {"fallback_reason": "antigravity language server hub not available"}

    argv = [binary, "send-message"]
    if title:
        argv.append(f"--title={title[:96]}")
    argv += [session_id, text]

    child_env = dict(os.environ)
    child_env.update(hub_env)
    popen_kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(  # noqa: S603 - fixed binary + validated session_id, no shell
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
            text=True,
            encoding="utf-8",
            errors="replace",
            **popen_kwargs,
        )
    except OSError as exc:
        return False, {"fallback_reason": f"agentapi spawn failed: {exc}"}

    def _reap() -> None:
        try:
            out, err = proc.communicate(timeout=_AG_SEND_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.communicate(timeout=5)
            except Exception as kill_err:
                logger.debug("agentapi send-message kill cleanup failed: %s", kill_err)
            sys.stderr.write(
                f"[harness] agentapi send-message timed out for {session_id}\n"
            )
            if row is not None:
                try:
                    from adk.harnesses.session_verbs import deliver_message

                    deliver_message(row, text, authority=authority, sender=sender)
                except Exception as fb_err:
                    logger.debug("Timeout steer-mailbox fallback failed: %s", fb_err)
            return
        if proc.returncode != 0:
            detail = (err or out or "").strip().splitlines()
            snippet = detail[0][:160] if detail else f"rc={proc.returncode}"
            sys.stderr.write(
                f"[harness] agentapi send-message failed for {session_id}: {snippet}\n"
            )
            if row is not None:
                try:
                    from adk.harnesses.session_verbs import deliver_message

                    deliver_message(row, text, authority=authority, sender=sender)
                except Exception as fb_err:
                    logger.debug("Non-zero agentapi steer-mailbox fallback failed: %s", fb_err)

    threading.Thread(
        target=_reap, name=f"ag-send-{session_id[:8]}", daemon=True
    ).start()
    return True, {"pid": proc.pid}


def _spawn_antigravity_conversation(
    prompt: str,
    *,
    model: str = "",
    title: str = "",
    cwd: str = "",
) -> tuple[Optional[dict[str, Any]], int, str]:
    """Spawn a new Antigravity conversation via ``agentapi new-conversation``.

    Returns ``(receipt_dict, 200, "")`` on success or ``(None, http_status, detail)``.
    """
    import subprocess

    from adk.harnesses.registry import (
        derive_antigravity_title,
        resolve_agentapi_binary,
        resolve_antigravity_hub_env,
    )

    binary = resolve_agentapi_binary()
    if not binary:
        return None, 503, "agentapi binary not installed on this host"
    hub_env = resolve_antigravity_hub_env()
    if not (hub_env.get("ANTIGRAVITY_LS_ADDRESS") and hub_env.get("ANTIGRAVITY_CSRF_TOKEN")):
        return None, 503, "Antigravity language server hub is not running on this host"

    effective_title = derive_antigravity_title(prompt, title) if (title or prompt) else ""
    argv = [binary, "new-conversation"]
    if model:
        argv.append(f"--model={model.strip()}")
    if effective_title:
        argv.append(f"--title={effective_title}")
    argv.append(prompt)

    child_env = dict(os.environ)
    child_env.update(hub_env)
    run_kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(  # noqa: S603 - fixed binary, argv list, no shell
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=child_env,
            cwd=cwd or None,
            timeout=_AG_SPAWN_TIMEOUT_S,
            check=False,
            **run_kwargs,
        )
    except subprocess.TimeoutExpired:
        return None, 504, "agentapi new-conversation timed out"
    except OSError as exc:
        return None, 503, f"failed to launch agentapi: {exc}"

    cid = _parse_antigravity_conversation_id(proc.stdout or "")
    if proc.returncode != 0 or not cid:
        raw_err = (proc.stderr or proc.stdout or "").strip()
        snippet = raw_err[:240] if raw_err else f"rc={proc.returncode}"
        return None, 502, f"agentapi new-conversation failed: {snippet}"

    tx_path = str(
        _antigravity_brain_dir() / cid / ".system_generated" / "logs" / "transcript.jsonl"
    )
    receipt = {
        "ok": True,
        "id": cid,
        "conversation_id": cid,
        "harness_session_id": cid,
        "harness": "antigravity",
        "harness_label": "Google Antigravity",
        "origin": "discovered",
        "state": "busy",
        "status": "working",
        "title": effective_title or f"Antigravity {cid[:8]}",
        "model": model.strip(),
        "cwd": cwd or str(_antigravity_brain_dir() / cid / "scratch"),
        "steerable": True,
        "steer_capability": "direct",
        "delivery_mode": "agentapi_new_conversation",
        "transcript_path": tx_path,
    }
    return receipt, 200, ""


def create_app(
    manager: Optional[SessionManager] = None,
    token: str = "",
    port: Optional[int] = None,
):
    """Build the FastAPI app. Raises if no token can be resolved (fail-closed)."""
    if BaseModel is None:
        raise RuntimeError("fastapi and pydantic are required: pip install fastapi uvicorn")
    from fastapi import Depends, FastAPI, Header, HTTPException, Query
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import StreamingResponse
    from starlette.concurrency import run_in_threadpool

    mgr = manager or default_manager()
    configured_port = int(port) if port and int(port) > 0 else None
    bearer = resolve_token(token)
    if not bearer:
        raise RuntimeError("harness daemon refuses to start without a bearer token")
    origins = allowed_origins()
    dpop_replay_cache = _DPoPReplayCache()

    app = FastAPI(title="AitherShell Harness Daemon", version="1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "DPoP"],
        # PRIVATE NETWORK ACCESS (2026-09-29). An https:// page (aitherium.com's
        # "This device" panel) probing http://127.0.0.1:8362 makes Chrome send
        # `Access-Control-Request-Private-Network: true` on the preflight, and
        # Starlette answers `400 Disallowed CORS private-network` unless this is
        # set -- measured on this daemon while :9001 (adk/server.py, which already
        # sets it) answered 200. The grant is scoped by the explicit origin
        # allowlist above (a wildcard is refused at startup), and every route but
        # /health still needs the bearer, so this makes the daemon DETECTABLE,
        # not drivable.
        **_pna_kwargs(),
    )

    def auth(
        request: Request,
        authorization: str = Header(default=""),
        dpop: str = Header(default="", alias="DPoP"),
    ) -> Principal:
        """Authenticate, and RETURN who it was.

        Accepts ``Authorization: Bearer <token>`` (default) and RFC 9449
        ``Authorization: DPoP <token>`` paired with a ``DPoP: <JWT>`` proof
        header. Set ``AITHER_REQUIRE_DPOP=1`` to reject plain Bearer tokens.

        Returns a Principal rather than None so a route can ask "who is this"
        without a second lookup. Existing routes use
        ``dependencies=[Depends(auth)]``, which discards the return value, so
        every one of them keeps its current behaviour untouched; a route that
        wants the subject declares ``principal: Principal = Depends(auth)``.

        Status codes are deliberately unchanged: 401 for missing/malformed
        credentials or invalid DPoP proof, 403 for a token that is well-formed
        but not accepted. The browser client refreshes on 401 (see the hub token
        comment below), so turning a rejected token into a 401 would put it into
        a refresh loop against a token that will never work.
        """
        if not authorization:
            raise HTTPException(status_code=401, detail="missing bearer token")
        scheme, _, value = authorization.partition(" ")
        scheme_lower = scheme.lower()
        require_dpop = os.environ.get("AITHER_REQUIRE_DPOP", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        if scheme_lower == "bearer":
            if not value:
                raise HTTPException(status_code=401, detail="malformed Authorization header")
            if require_dpop:
                raise HTTPException(status_code=401, detail="DPoP authentication required")
        elif scheme_lower == "dpop":
            if not value:
                raise HTTPException(status_code=401, detail="malformed Authorization header")
            if not dpop:
                raise HTTPException(status_code=401, detail="missing DPoP proof header")
            try:
                proof = verify_dpop_proof(
                    dpop,
                    method=request.method,
                    url=str(request.url),
                    access_token=value,
                    replay_cache=dpop_replay_cache,
                )
            except DPoPVerificationError as exc:
                raise HTTPException(status_code=401, detail=f"invalid DPoP proof: {exc}")
            request.state.dpop_jkt = proof.jkt
        else:
            raise HTTPException(status_code=401, detail="malformed Authorization header")
        principal = resolve_principal(value, bearer)
        if principal is None:
            raise HTTPException(status_code=403, detail="invalid token")
        # PATH SCOPE (D1). A scoped token -- the per-node one `adk rc` mints for
        # the reverse link -- is refused on anything outside its own list, BEFORE
        # the handler runs. 403, not 404: a caller holding a valid credential for
        # a narrower surface should learn it was refused, not that the route is
        # missing, or it will retry forever against a decision that never changes.
        if not principal.may_reach(request.url.path, request.method):
            raise HTTPException(
                status_code=403,
                detail=f"principal {principal.id!r} is not scoped to "
                       f"{request.url.path}",
            )
        return principal

    def require_entitlement(name: str):
        """Dependency factory gating a route on an entitlement.

        Unused by default: with no registry every caller is OWNER_PRINCIPAL and
        holds "*", so adding this to a route changes nothing until an operator
        actually writes harness_tokens.json. That ordering is the point -- the
        gate ships and proves itself before anyone's access depends on it.
        """
        def check(principal: Principal = Depends(auth)) -> Principal:
            if not principal.has(name):
                raise HTTPException(
                    status_code=403,
                    detail=f"principal {principal.id!r} lacks entitlement {name!r}",
                )
            return principal
        return check

    # ── unauthenticated liveness ────────────────────────────────────────────

    # Which harnesses are installed is a PATH walk plus a pty probe per harness:
    # cheap once, not on every liveness probe. Measured before this cache: /health
    # took 3-15 s while a directory rebuild held the worker threads, so a probe
    # meant to say "alive" said "dead". Refreshed off the request path.
    installed_cache: dict[str, Any] = {"ids": mgr.available_harness_ids(), "at": time.time()}
    installed_lock = threading.Lock()

    def _installed_harness_ids() -> list[str]:
        if time.time() - installed_cache["at"] > 300 and installed_lock.acquire(blocking=False):
            installed_cache["at"] = time.time()

            def _refresh() -> None:
                try:
                    installed_cache["ids"] = mgr.available_harness_ids()
                finally:
                    installed_lock.release()

            threading.Thread(target=_refresh, name="harness-detect", daemon=True).start()
        return list(installed_cache["ids"])

    def _node_link_status() -> Optional[dict[str, Any]]:
        try:
            from adk.fleet_enroll import active_node_link

            link = active_node_link()
            status = getattr(link, "status", None)
            return status() if callable(status) else None
        except Exception:  # noqa: BLE001 -- liveness never fails on a side report
            return None

    @app.get("/health")
    def health() -> dict[str, Any]:
        """Liveness. Reads only in-memory state: no disk, no process probes."""
        from adk.harnesses.session_directory import default_directory

        roots = allowed_roots()
        directory_stats = getattr(default_directory(), "stats", None)
        return {
            "ok": True,
            "service": "aithershell-harness",
            "sessions": len(mgr.list_sessions()),
            "harnesses_installed": _installed_harness_ids(),
            "directory": directory_stats() if callable(directory_stats) else None,
            "cors_origins": origins,
            # Stated explicitly so "this host is trusted" is a visible posture,
            # never an unnoticed default on a tunnel-exposed daemon.
            "cwd_restricted": bool(roots),
            "allowed_roots": [str(r) for r in roots],
            # The spool tailer is the only path Claude Code tabs reach the room by.
            # If it dies the room simply goes quiet, which reads as "no agents are
            # working" — so its liveness is reported in the CHEAPEST probe there is,
            # not left to be discovered by noticing an absence.
            "spool": default_tailer().stats(),
            "transcripts": default_bridge().stats(),
            "well": default_well().stats(),
            # The reverse link to the tunnel (phone / aitherium.com reach). None
            # when this process holds no link. Its failures used to live only in
            # the log: 1,079 retries and nothing on any probe (2026-09-30).
            "node_link": _node_link_status(),
            # Which code this process runs and whether newer code is installed
            # (adk/self_update.py). Cached state only; the watcher does the probing.
            "code_update": _self_update_status(),
            # Whether local-model harnesses are gated on a reachable model (no probe here:
            # /health stays cheap; POST /sessions is where the model is checked).
            "model_required": bool(local_model_refusal("awdk", probe=lambda _u: "")),
            "model_url": (os.environ.get(MODEL_URL_ENV) or "").strip() or None,
            "port": configured_port or DEFAULT_PORT,
            "aw_hub_port": _resolve_hub_port(),
            "swarm_capacity": {
                "swarms_endpoint": "/swarms",
                "ui_url": (os.environ.get("AITHER_SWARM_UI_URL") or "https://app.aitherium.com/swarm").strip(),
                "swarm_harnesses": [
                    h for h in ("claude", "codex", "gemini", "aither", "awdk")
                    if h in _installed_harness_ids()
                ],
                "active_sessions": len(mgr.list_sessions()),
            },
        }

    # ── Canonical A2A v0.3.0 Discovery & JSON-RPC ──────────────────────────

    @app.get("/.well-known/agent-card.json")
    def a2a_agent_card(request: Request) -> dict[str, Any]:
        """Canonical A2A v0.3.0 Agent Card for aithershell-harness."""
        base_url = str(request.base_url).rstrip("/")
        harnesses = _installed_harness_ids()
        pub_key = ""
        try:
            from adk.a2a_identity import get_a2a_public_key
            pub_key = get_a2a_public_key() or ""
        except Exception:
            try:
                p = Path(os.environ.get("AITHER_A2A_IDENTITY_DIR") or (Path.home() / ".aither" / "a2a")) / "public_key"
                if p.is_file():
                    val = p.read_text(encoding="utf-8").strip()
                    if len(val) == 64:
                        pub_key = val
            except OSError:
                pass
        card: dict[str, Any] = {
            "protocolVersion": "0.3.0",
            "name": "aithershell-harness",
            "description": "AitherOS AitherShell Harness Daemon — session & swarm orchestrator",
            "url": base_url,
            "version": "1.0.0",
            "provider": {"organization": "Aitherium", "url": "https://aitherium.com"},
            "capabilities": {
                "streaming": False,
                "pushNotifications": False,
                "stateTransitionHistory": True,
            },
            "authentication": {"schemes": ["bearer"]},
            "defaultInputModes": ["text/plain", "application/json"],
            "defaultOutputModes": ["text/plain", "application/json"],
            "skills": [
                {
                    "id": f"harness:{h}",
                    "name": f"harness:{h}",
                    "description": f"AitherShell harness runner: {h}",
                    "tags": ["harness", "awsh", h],
                }
                for h in harnesses
            ],
            "interfaces": [
                {"url": f"{base_url}/a2a", "transport": "JSONRPC"},
            ],
            "preferredTransport": "JSONRPC",
        }
        if pub_key:
            card["public_key"] = pub_key
        return card

    @app.get("/.well-known/agent.json")
    def a2a_agent_card_legacy():
        """Legacy /.well-known/agent.json -> 308 redirect to canonical agent-card.json."""
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url="/.well-known/agent-card.json", status_code=308)

    @app.post("/a2a", dependencies=[Depends(auth)])
    async def a2a_jsonrpc(request: Request):
        """Canonical A2A JSON-RPC 2.0 endpoint (message/send, tasks/send)."""
        import uuid as _uuid
        from datetime import datetime, timezone
        from fastapi.responses import JSONResponse

        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                status_code=200,
            )
        if not isinstance(body, dict):
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
                status_code=200,
            )
        req_id = body.get("id")
        method = str(body.get("method") or "").strip()
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        if method not in ("message/send", "tasks/send"):
            return JSONResponse(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}},
                status_code=200,
            )
        message = params.get("message") if isinstance(params.get("message"), dict) else {}
        chunks = [
            p.get("text", "").strip()
            for p in (message.get("parts") or [])
            if isinstance(p, dict) and isinstance(p.get("text"), str) and p.get("text", "").strip()
        ]
        text = "\n".join(chunks) or str(params.get("text") or "").strip()
        if not text:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "No text content in message"}},
                status_code=200,
            )
        task_id = str(params.get("id") or message.get("taskId") or f"harness-{_uuid.uuid4().hex[:12]}")
        context_id = str(message.get("contextId") or params.get("contextId") or params.get("sessionId") or f"ctx-{task_id}")
        harnesses = _installed_harness_ids()
        reply_text = (
            f"aithershell-harness ({len(mgr.list_sessions())} sessions, "
            f"harnesses={','.join(harnesses)}) received: {text}"
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        agent_msg = {
            "kind": "message",
            "role": "agent",
            "messageId": f"msg-{_uuid.uuid4().hex[:12]}",
            "taskId": task_id,
            "parts": [{"kind": "text", "type": "text", "text": reply_text}],
        }
        task_obj = {
            "id": task_id,
            "contextId": context_id,
            "kind": "task",
            "status": {"state": "completed", "timestamp": now_iso, "message": agent_msg},
            "artifacts": [
                {
                    "artifactId": f"art-{_uuid.uuid4().hex[:8]}",
                    "name": "aithershell-harness-response",
                    "parts": [{"kind": "text", "type": "text", "text": reply_text}],
                }
            ],
            "history": [agent_msg],
            "metadata": {"service": "aithershell-harness", "harnesses": harnesses},
        }
        result = dict(task_obj)
        result["task"] = task_obj
        result["message"] = agent_msg
        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": result})

    # ── the HUB contract (Aither Hub — gobbonet) ───────────────────────────
    # The hub is a browser page on the user's machine. It cannot hold
    # ~/.aither/harness_token — that file stays machine-only — so it mints a
    # short-lived HUB token through a route that is public like /health but
    # triple-gated: the Origin must be an allowed origin (the CORS plane
    # already refuses random sites), the Host must be loopback (DNS-rebinding
    # guard: a random website's fetch carries the browser's cookies but the
    # Host header is ITS host, which fails here), and the token expires in
    # 15 minutes. The browser holds it in sessionStorage and refreshes on 401.
    import secrets as _secrets
    import time as _time
    hub_tokens: dict[str, float] = {}  # token -> expires_at

    def hub_auth(authorization: str = Header(default="")) -> None:
        if not authorization:
            raise HTTPException(status_code=401, detail="missing bearer token")
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() != "bearer" or not value:
            raise HTTPException(status_code=401, detail="malformed Authorization header")
        expires = hub_tokens.get(value.strip())
        if expires is None or _time.time() > expires:
            raise HTTPException(status_code=401, detail="hub token missing or expired")
        now = _time.time()
        for t in [t for t, e in hub_tokens.items() if now > e]:
            hub_tokens.pop(t, None)

    @app.post("/hub/token")
    def hub_token(request: Request) -> dict[str, Any]:
        origin = request.headers.get("origin", "")
        host = request.headers.get("host", "")
        if not origin or origin not in origins:
            raise HTTPException(status_code=403, detail="origin not allowed")
        hostname = host.split(":")[0].strip("[]").lower()
        if hostname not in ("127.0.0.1", "localhost", "::1"):
            raise HTTPException(status_code=403, detail="loopback host required")
        tok = _secrets.token_urlsafe(32)
        hub_tokens[tok] = _time.time() + 15 * 60
        return {
            "token": tok,
            "expires_at": hub_tokens[tok],
            "scope": ["sessions:read", "sessions:write", "decisions:read",
                      "decisions:write", "rooms:read", "rooms:write"],
        }

    @app.get("/hub/manifest", dependencies=[Depends(hub_auth)])
    def hub_manifest() -> dict[str, Any]:
        # The surfaces this daemon serves the hub. Declared here so the hub
        # auto-registers them while the daemon is present and unregisters on
        # node loss (honest labelling — never claim online when offline).
        return {
            "panels": [
                {"id": "sessions", "title": "Sessions", "icon": "🖥️",
                 "auth": "local", "statusSourceId": "daemon"},
                {"id": "decisions", "title": "Decisions", "icon": "🗳️",
                 "auth": "local", "statusSourceId": "decisions"},
            ],
            "statusSources": [
                {"id": "daemon", "label": "harness daemon",
                 "degrade": "no harness daemon on this machine"},
                {"id": "decisions", "label": "decision cards",
                 "degrade": "daemon unreachable - cards cannot load"},
            ],
            "rooms": [],
        }

    # ── PAIRING (Awconnect) ────────────────────────────────────────────────
    # The browser extension gets a NARROW registry token, never the root bearer
    # and never a CORS grant: an MV3 extension with host permissions is not
    # subject to CORS, so this adds no chrome-extension origin to the CORS list.
    # The gate is the exact pinned Origin + a loopback Host (DNS-rebinding guard)
    # + an owner approval out of band. See adk.harnesses.pairing.
    from adk.harnesses import pairing as _pairing

    pair_book = _pairing.PairingBook()

    def _pair_gate(request: Request) -> str:
        origin = request.headers.get("origin", "")
        if not origin or origin not in _pairing.trusted_extension_origins():
            raise HTTPException(status_code=403, detail="origin not allowed to pair")
        if not _pairing.is_loopback_host(request.headers.get("host", "")):
            raise HTTPException(status_code=403, detail="loopback host required")
        return origin

    def _require_owner(principal: Principal = Depends(auth)) -> Principal:
        if not is_owner(principal):
            raise HTTPException(status_code=403, detail="owner credential required")
        return principal

    @app.post("/pair/start")
    def pair_start(request: Request) -> dict[str, Any]:
        origin = _pair_gate(request)
        try:
            started = pair_book.start(origin)
        except OverflowError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        # The card is how the owner hears about it; failing to raise one must not
        # fail the pairing, since the CLI and awdesk can still approve by code.
        try:
            from adk.decisions.store import DecisionCard, DecisionOption, DecisionSource

            card = _store_and_notify(DecisionCard(
                id="",
                title="Allow awconnect?",
                summary=(f"The awconnect browser extension asks to pair with this "
                         f"machine. Code {started['code']}. Allow only if the "
                         f"extension shows the same code."),
                kind="decision",
                urgency="high",
                options=[DecisionOption(key="allow", label=f"Allow ({started['code']})"),
                         DecisionOption(key="deny", label="Deny")],
                default_key="deny",
                facts=[f"code: {started['code']}",
                       "scope: decisions, read sessions, read rooms"],
                source=DecisionSource(agent="awconnect-pairing"),
                dedupe_key=f"awconnect-pair:{started['pair_id']}",
            ))
            pair_book.attach_card(started["pair_id"], str(card.get("id") or ""))
        except Exception as exc:  # noqa: BLE001 - never fail the pairing on notify
            sys.stderr.write(f"[harness] pairing card not raised: {type(exc).__name__}\n")
        return started

    @app.post("/pair/poll")
    def pair_poll(body: PairPoll, request: Request) -> dict[str, Any]:
        _pair_gate(request)
        entry = pair_book.peek(body.pair_id)
        if entry is None:
            raise HTTPException(status_code=410, detail="pairing expired or unknown")
        if entry["status"] == "pending" and entry.get("card_id"):
            try:
                from adk.decisions.store import get_store

                card = get_store().get(entry["card_id"])
            except Exception:  # noqa: BLE001
                card = None
            if card is not None and card.answer == "allow":
                pair_book.approve(entry["code"])
            elif card is not None and card.answer:
                pair_book.deny(body.pair_id)
            entry = pair_book.peek(body.pair_id) or entry
        if entry["status"] == "denied":
            raise HTTPException(status_code=403, detail="pairing denied")
        if entry["status"] != "approved":
            return {"status": "pending",
                    "expires_in": max(0, int(entry["expires_at"] - _time.time()))}
        taken = pair_book.take(body.pair_id)
        if taken is None:
            raise HTTPException(status_code=410, detail="pairing already completed")
        ext_id = str(taken["origin"]).rsplit("/", 1)[-1]
        tok = mint_scoped_token(
            f"awconnect:{ext_id}",
            paths=_pairing.AWCONNECT_PATHS,
            ttl_days=_pairing.AWCONNECT_TTL_DAYS,
            plan="awconnect",
            label=_pairing.LABEL,
        )
        return {"status": "approved", "token": tok,
                "scope": ["decisions:read", "decisions:write",
                          "sessions:read", "rooms:read"]}

    # ── one-step pairing: the signed-in extension proves who it is ──────────────
    # Same proof the awdk daemon takes (adk/browser_grant.verify_extension_grant):
    # Identity signs {device, person, extension origin, nonce} with THIS device's
    # command key, only for someone who may command it. No code and no card.
    @app.get("/pair/challenge")
    def pair_challenge(request: Request) -> dict[str, Any]:
        _pair_gate(request)
        from adk import browser_grant as _bg
        from adk.fleet_enroll import _load_node_auth

        node_id = str((_load_node_auth() or {}).get("node_id") or "")
        if not node_id:
            raise HTTPException(status_code=409, detail="this machine is not enrolled")
        return {"nonce": _bg.new_nonce(), "node_id": node_id}

    @app.post("/pair/grant")
    async def pair_grant(request: Request) -> dict[str, Any]:
        origin = _pair_gate(request)
        from adk import browser_grant as _bg
        from adk import node_commands as _nc
        from adk.fleet_enroll import _load_node_auth

        node_id = str((_load_node_auth() or {}).get("node_id") or "")
        try:
            body = await request.json()
        except ValueError:
            body = {}
        grant = body.get("grant") if isinstance(body, dict) else None
        key = _nc.load_key(node_id) if node_id else ""
        why = _bg.verify_extension_grant(grant, origin=origin, node_id=node_id, key_hex=key)
        if why:
            raise HTTPException(status_code=401, detail=f"extension pairing refused: {why}")
        ext_id = origin.rsplit("/", 1)[-1]
        tok = mint_scoped_token(
            f"awconnect:{ext_id}",
            paths=_pairing.AWCONNECT_PATHS,
            ttl_days=_pairing.AWCONNECT_TTL_DAYS,
            plan="awconnect",
            label=_pairing.LABEL,
        )
        return {"status": "approved", "token": tok,
                "scope": ["decisions:read", "decisions:write",
                          "sessions:read", "rooms:read"]}

    @app.post("/pair/approve")
    def pair_approve(body: PairApprove,
                     principal: Principal = Depends(_require_owner)) -> dict[str, Any]:
        origin = pair_book.approve(body.code)
        if origin is None:
            raise HTTPException(status_code=404, detail="no pending pairing with that code")
        return {"ok": True, "origin": origin}

    @app.get("/pair/pending")
    def pair_pending(principal: Principal = Depends(_require_owner)) -> dict[str, Any]:
        return {"pending": pair_book.pending()}

    @app.post("/pair/revoke")
    def pair_revoke(principal: Principal = Depends(_require_owner)) -> dict[str, Any]:
        return {"ok": True, "revoked": revoke_label(_pairing.LABEL)}

    # ── discovery ───────────────────────────────────────────────────────────

    @app.get("/harnesses")
    def harnesses(
        versions: bool = Query(default=False),
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        """List harnesses this CALLER may drive.

        Filtered, not annotated: a harness the caller cannot start should not
        appear in the picker at all, because an entry that 403s on click reads
        as a broken product rather than an unlicensed one. ``install_hint``
        already covers the other kind of absence -- "you do not have it" -- and
        the two are different problems with different fixes.

        With no principals registry every caller is OWNER_PRINCIPAL holding "*",
        and every shipped harness declares no entitlement, so this returns the
        same list it always did.
        """
        rows = mgr.harnesses(with_version=versions)
        return {
            "harnesses": [
                r for r in rows
                if not r.get("requires_entitlement")
                or principal.has(r["requires_entitlement"])
            ]
        }

    @app.get("/profiles", dependencies=[Depends(auth)])
    def profiles() -> dict[str, Any]:
        try:
            raw = list_profiles()
        except ProfileError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        rows = [
            {
                "id": name,
                "description": p.get("description", ""),
                "transport": p.get("transport", ""),
                "context_window": p.get("context_window"),
                "model": p.get("model", ""),
            }
            for name, p in raw.items()
        ]
        # A local (bridge) profile is only real while the active posture serves its
        # model; say so in the list a caller picks from, not nine seconds into a turn.
        return {"profiles": local_profile_availability(rows)}

    # ── Antigravity multi-account isolation & quota routing (agy-swap-rs) ───

    @app.get("/antigravity/accounts", dependencies=[Depends(auth)])
    def antigravity_accounts(
        refresh: bool = False,
        family: str = "",
    ) -> dict[str, Any]:
        from adk.harnesses.agy_swap import AgySwapError, summary

        try:
            return summary(refresh=refresh, family=family)
        except AgySwapError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/antigravity/accounts", dependencies=[Depends(auth)])
    def antigravity_accounts_action(body: AgyAccountAction) -> dict[str, Any]:
        from adk.harnesses import agy_swap

        action = (body.action or "status").strip().lower().replace("_", "-")
        try:
            if action == "status":
                return agy_swap.status()
            if action == "list":
                return agy_swap.list_accounts(tag=body.tag, refresh=body.refresh)
            if action == "limits":
                return agy_swap.limits(
                    account=body.account, family=body.family, refresh=body.refresh
                )
            if action == "recommend":
                return agy_swap.recommend(
                    family=body.family, apply=body.apply, refresh=body.refresh
                )
            if action == "resolve-route":
                return agy_swap.resolve_route(
                    family=body.family,
                    fallback_strategy=body.fallback_strategy,
                    refresh=body.refresh,
                )
            if action == "rotate-after-failure":
                return agy_swap.rotate_after_failure(
                    account=body.account,
                    family=body.family,
                    reason=body.reason,
                    cooldown_minutes=body.cooldown_minutes,
                    force_switch=body.force,
                    refresh=body.refresh,
                )
            if action == "next":
                return agy_swap.next_account(
                    family=body.family, force=body.force, refresh=body.refresh
                )
            if action == "switch":
                if not body.account.strip():
                    raise agy_swap.AgySwapError("switch requires account=<slot|alias|email>")
                return agy_swap.switch_account(body.account, force=body.force)
            raise HTTPException(
                status_code=400,
                detail=(
                    f"unknown action {body.action!r}; expected one of: "
                    "status, list, limits, recommend, resolve-route, "
                    "rotate-after-failure, next, switch"
                ),
            )
        except agy_swap.AgySwapError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ── sessions ────────────────────────────────────────────────────────────

    @app.post("/sessions")
    def create_session(
        body: CreateSession,
        request: Request,
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        if principal.plan == "link" and (
            request.headers.get(LINK_ACTOR_HEADER, "") != LINK_ACTOR_OWNER
        ):
            # Spawning a coding agent is the most powerful thing this daemon does.
            # Over the reverse link it is the OWNER's act or nobody's.
            raise HTTPException(
                status_code=403,
                detail="a link token may start a session only for the verified owner",
            )
        # Resolve omitted / auto harness to a startable harness on this host
        # (so e.g. `awrise --executor session` works on hosts without `claude`).
        explicit_harness = "harness" in getattr(body, "model_fields_set", set())
        harness_id, resolve_err = resolve_default_harness(
            body.harness,
            explicit=explicit_harness,
            rows=mgr.harnesses(),
            may_drive=lambda r: not r.get("requires_entitlement")
            or principal.has(r["requires_entitlement"]),
            relay_ok=lambda hid: _relay_reachable(_relay_base(hid)),
        )
        if resolve_err:
            raise HTTPException(status_code=400, detail=resolve_err)
        # Copilot Fusion Fairy Escalation Gate for non-local harnesses
        # (antigravity / claude / gemini / codex): autonomous wakes (`awrise`),
        # peer agents (`plan=="agent"`), or callers opting into the gate cannot
        # silently spawn a credit-burning harness without an approved Fairy card.
        from adk.fusion_gate import (
            APPROVAL_KEYS,
            check_fairy_card,
            is_non_local_harness,
            raise_fairy_escalation_card,
        )

        ua_low = (request.headers.get("user-agent") or "").lower()
        is_autonomous_caller = (
            "awrise" in ua_low
            or principal.plan == "agent"
            or bool(body.require_fairy_approval)
            or (
                body.require_fairy_approval is None
                and os.environ.get("AITHER_FORCE_HARNESS_FAIRY_GATE", "").strip() == "1"
            )
        )
        if is_non_local_harness(harness_id) and is_autonomous_caller:
            card_approved = False
            if body.escalation_card_id:
                c_status, c_key, _ = check_fairy_card(body.escalation_card_id, local_only=True)
                card_approved = c_status == "answered" and c_key in APPROVAL_KEYS
            if not (body.escalation_approved or card_approved):
                card_id, _doc, card_err = raise_fairy_escalation_card(
                    target=harness_id,
                    lane="harness_spawn",
                    reason=(
                        body.escalation_reason
                        or f"Autonomous caller ({principal.id or ua_low or 'agent'}) requested non-local harness '{harness_id}'."
                    ),
                    task_summary=body.title or body.cwd or f"Spawn {harness_id} session",
                    workspace_dir=body.cwd or "",
                    allow_antigravity=(harness_id == "antigravity"),
                    allow_task_grant=False,
                    agent=body.agent or principal.id or "awsh",
                    local_only=True,
                )
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "fairy_approval_required",
                        "harness": harness_id,
                        "card_id": card_id,
                        "card_error": card_err,
                        "hint": (
                            "Non-local harness invocation paused pending Fairy Decision Card approval. "
                            "Approve on the Fairy card or retry with escalation_approved=true."
                        ),
                    },
                )
        # Enforce here as well as in the listing. Filtering /harnesses shapes the
        # PICKER; it is not access control, because the harness id arrives in this
        # body and a caller can name one the list never offered. A gate that only
        # runs where the UI happens to look is decoration.
        try:
            spec = get_harness(harness_id)
        except Exception:
            spec = None
        refusal = local_model_refusal(harness_id)
        if refusal:
            raise HTTPException(status_code=503, detail=refusal)
        needed = getattr(spec, "requires_entitlement", "") if spec else ""
        if needed and not principal.has(needed):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"principal {principal.id!r} is not licensed for harness "
                    f"{harness_id!r} (requires entitlement {needed!r})"
                ),
            )
        if body.connectors:
            from adk.connectors import ENV_INJECTABLE

            refused = sorted({str(c).strip().lower() for c in body.connectors}
                             - set(ENV_INJECTABLE))
            if refused:
                raise HTTPException(
                    status_code=400,
                    detail=(f"connectors {refused} are never env-injected into a "
                            f"harness child; only {list(ENV_INJECTABLE)} (git/gh)"),
                )
        # A LOCAL model profile whose model the active posture does not serve is
        # refused here, naming the posture note and what IS served (409: the request
        # is fine, the fleet's current state is not). Not a substitution, not a
        # posture change -- see adk.harnesses.local_servable.
        parked = local_profile_refusal(body.model_profile)
        if parked:
            raise HTTPException(status_code=409, detail=parked)
        # A relay session that names an agent the roster does not know used to
        # start anyway and answer as aither. Refuse with the roster instead: a
        # wrong name is a typo the caller can fix, a silent fallback is not.
        if harness_id in ("aither", "awdk", "group"):
            from adk.harnesses.agents import AGENT_ROSTER

            known = [a["id"] for a in AGENT_ROSTER]
            named = ([body.agent] if body.agent else []) + list(body.participants)
            unknown = [a for a in named if a not in known]
            if unknown:
                raise HTTPException(
                    status_code=400,
                    detail=f"unknown agent(s) {unknown}; roster: {', '.join(known)}",
                )
        fields = body.model_dump(
            exclude={
                "skill",
                "skill_arguments",
                "escalation_approved",
                "escalation_card_id",
                "escalation_reason",
                "require_fairy_approval",
                "rows",
                "cols",
                "prompt",
                "initial_prompt",
            }
        )
        # Direct Antigravity conversation spawn when an initial prompt is provided
        # (e.g. mobile "+ New Thread" -> ``agentapi new-conversation``). Runs after
        # auth, link-owner, Fairy escalation gate, entitlement, and connector checks.
        initial_prompt = (body.prompt or body.initial_prompt or "").strip()
        if harness_id == "antigravity" and initial_prompt and not body.account:
            try:
                cwd = validate_cwd(body.cwd)
            except ManagerError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            receipt, status_code, err_detail = _spawn_antigravity_conversation(
                initial_prompt,
                model=body.model,
                title=body.title,
                cwd=cwd,
            )
            if receipt is None:
                raise HTTPException(status_code=status_code, detail=err_detail)
            now_ts = time.time()
            with _recent_antigravity_lock:
                _recent_antigravity[receipt["id"]] = (
                    now_ts,
                    _with_actions({
                        "id": receipt["id"],
                        "title": receipt["title"],
                        "name": receipt["title"],
                        "last_prompt": initial_prompt[:400],
                        "bridge_session_id": "",
                        "cwd": receipt["cwd"],
                        "harness": "antigravity",
                        "harness_label": "Antigravity",
                        "origin": "discovered",
                        "status": "working",
                        "last_activity_at": now_ts,
                        "last_activity_summary": initial_prompt[:80],
                        "transcript_path": receipt["transcript_path"],
                        "pid": 0,
                        "steer_capability": "direct",
                        "steerable": True,
                        "model": receipt["model"],
                        "branch": "",
                        "tokens_spent": 0,
                        "harness_session_id": receipt["id"],
                        "allow_peer_input": False,
                    }),
                )
                if len(_recent_antigravity) > 64:
                    oldest = sorted(_recent_antigravity.items(), key=lambda kv: kv[1][0])[:16]
                    for k, _ in oldest:
                        _recent_antigravity.pop(k, None)
            try:
                from adk.harnesses.session_directory import default_directory

                directory = default_directory()
                if getattr(directory, "refreshing", False):
                    directory._wake.set()
            except Exception as wake_err:
                logger.debug("SessionDirectory wake after spawn failed: %s", wake_err)
            return receipt
        fields["harness"] = harness_id
        # WHO STARTED IT, from the authenticated principal -- CreateSession declares
        # no such field, so a caller cannot name someone else as the spawner.
        fields["spawned_by"] = str(principal.id)
        if harness_id == "awdk" and body.agent:
            # adk serve has no identity store, so the roster's persona line is
            # the only way a named agent answers as itself on the local loop.
            # Measured 2026-09-21: `--agent atlas` on this harness answered as
            # "your helpful, warm test companion". Genesis loads the identity
            # itself, so the `aither` harness gets nothing here.
            from adk.harnesses.agents import persona_for

            persona = persona_for(body.agent)
            if persona:
                fields["system_prompt_append"] = (
                    persona + "\n\n" + (fields.get("system_prompt_append") or "").strip()
                ).strip()
        if harness_id not in ("aither", "awdk", "group"):
            # Every other harness (claude, codex, gemini, opencode, ...) is a
            # foreign agent: it gets the reasoning doctrine here. awdk adds it in
            # Agent._turn_system_prompt and Genesis in build_system_message, so
            # the agent harnesses are skipped to avoid a double copy.
            from adk.reasoning_doctrine import with_doctrine

            fields["system_prompt_append"] = with_doctrine(fields.get("system_prompt_append") or "")
            if getattr(spec, "prompt_carries_context", False):
                # Claude Code recalls awm through its own SessionStart hook; these
                # harnesses have none, so the same scoped facts ride in here.
                memory = recall_awm_context(body.cwd or os.getcwd())
                if memory:
                    fields["system_prompt_append"] += "\n\n" + memory
        if body.skill:
            from adk.harnesses import skills_local

            try:
                rendered = skills_local.resolve(
                    body.skill, body.skill_arguments, cwd=body.cwd or os.getcwd(),
                )
            except KeyError as exc:
                raise HTTPException(status_code=400, detail=str(exc.args[0])) from exc
            fields["system_prompt_append"] = (
                (fields.get("system_prompt_append") or "").rstrip() + "\n\n" + rendered
            ).strip()
        try:
            cwd = validate_cwd(body.cwd)
            if not (body.system_prompt_append or "").strip() and getattr(
                spec, "prompt_carries_context", False
            ):
                # No hook gives these harnesses the Claude Code SessionStart view of
                # where the last session stopped; the focus record does (adk.harnesses.focus).
                from adk.harnesses.focus import resume_line

                line = resume_line(os.path.abspath(cwd or os.getcwd()))
                if line:
                    fields["system_prompt_append"] = (
                        line + "\n\n" + (fields.get("system_prompt_append") or "")
                    ).strip()
            config = SessionConfig(**{**fields, "cwd": cwd})
            pty_rows = max(6, min(200, int(body.rows))) if body.rows is not None else 30
            pty_cols = max(20, min(400, int(body.cols))) if body.cols is not None else 100
            session = mgr.create(config, rows=pty_rows, cols=pty_cols)
        except ManagerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(
                status_code=503,
                detail=f"session storage unavailable: {exc}",
            ) from exc
        info = session.info()
        if initial_prompt:
            try:
                submitted = bool(session.submit(initial_prompt))
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "POST /sessions initial prompt submit failed for %s: %s",
                    session.id,
                    exc,
                )
                submitted = False
            info["prompt_submitted"] = submitted
        return info

    @app.get("/sessions", dependencies=[Depends(auth)])
    def list_sessions(owner: str = Query(default="")) -> dict[str, Any]:
        return {"sessions": mgr.list_sessions(owner=owner)}

    @app.get("/sessions/unified", dependencies=[Depends(auth)])
    def unified_sessions() -> dict[str, Any]:
        """List all sessions (daemon-owned + discovered interactive tabs).

        Returns a merged directory that includes:
        - Daemon sessions (full steering capability)
        - Discovered interactive Claude Code tabs (turn-boundary steering)

        Each entry includes:
        - id, title, cwd, harness, origin
        - status (idle/working/waiting-input/waiting-permission/exited)
        - last_activity_at (Unix timestamp)
        - last_activity_summary (one line of context)
        - transcript_path (for reading transcript)
        - steer_capability (full/turn-boundary/none)

        ``generated_at`` is when the rows were built and ``stale`` is True when a
        background refresh has fallen behind (or has not produced a first view
        yet). The rows come from a snapshot, so this never waits on a rebuild.
        """
        rows, meta = _unified_rows_with_meta()
        return {"sessions": rows, **meta}

    def _unified_rows() -> list[dict[str, Any]]:
        """The ``/sessions/unified`` rows, shared by the list and the stream."""
        return _unified_rows_with_meta()[0]

    def _unified_rows_with_meta() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        from adk.harnesses.session_directory import default_directory

        directory = default_directory()
        daemon_sessions = mgr.list_sessions()
        with_meta = getattr(directory, "list_with_meta", None)
        if callable(with_meta):
            unified, meta = with_meta(daemon_sessions)
        else:
            unified = directory.list_sessions_sync(daemon_sessions)
            meta = {"generated_at": time.time(), "stale": False}

        return [_with_actions(_unified_row(s)) for s in unified], meta

    _recent_antigravity: dict[str, tuple[float, dict[str, Any]]] = {}
    _recent_antigravity_lock = threading.Lock()

    def _unified_row(s: Any) -> dict[str, Any]:
        """One ``UnifiedSession`` as the wire row (contract v1)."""
        from adk.harnesses.session_directory import cached_last_prompt

        extras = s.extras or {}
        # `name` is the session's own short name: Claude Code's `<repo> <branch>
        # <HH:MM>` for a discovered tab, the spawn title for a daemon session.
        # The title's first " - " segment is that same name, so it is the fallback.
        name = str(extras.get("name") or "").strip() or (s.title or "").split(" - ")[0]
        steerable = bool(
            getattr(s, "steerable", False)
            or s.steer_capability in ("full", "direct")
        )
        last_prompt = cached_last_prompt(s.transcript_path)
        if not last_prompt:
            raw_lp = " ".join(str(extras.get("last_prompt") or "").split())
            last_prompt = raw_lp if len(raw_lp) <= 400 else raw_lp[:399] + "…"
        return {
            "id": s.id,
            "title": s.title,
            "name": name,
            # The last human prompt the refresher already found (no file read).
            "last_prompt": last_prompt,
            "bridge_session_id": str(extras.get("bridge_session_id") or ""),
            "cwd": s.cwd,
            "harness": s.harness,
            "harness_label": s.harness_label,
            "origin": s.origin,
            "status": s.status,
            "last_activity_at": s.last_activity_at,
            "last_activity_summary": s.last_activity_summary,
            "transcript_path": s.transcript_path,
            "pid": s.pid,
            "steer_capability": s.steer_capability,
            "steerable": steerable,
            "model": str(extras.get("model") or ""),
            # Cockpit grid columns: the branch the session works on and the
            # tokens it has spent (input + cache-creation + output).
            "branch": s.branch,
            "tokens_spent": s.tokens_spent,
            # The id the PROGRAM carries (claude-tty's --session-id). Every other
            # surface knows a tab by it; without it a client cannot resolve an
            # awsh-opened tab by the id its own transcript is named after.
            "harness_session_id": str(
                (s.extras or {}).get("harness_session_id") or ""
            ),
            # Which tabs opted in to PEER input on their pty at spawn. Only a
            # daemon-owned row can be True; a discovered tab has no config.
            "allow_peer_input": bool(
                (s.extras or {}).get("allow_peer_input") or False
            ),
        }

    def _with_actions(row: dict[str, Any]) -> dict[str, Any]:
        """Attach ``actions`` -- what a client may do to this row, and why not."""
        from adk.harnesses.session_verbs import row_actions

        actions = row_actions(row)
        if row.get("harness") == "antigravity":
            is_live = str(row.get("status") or "") not in ("exited", "failed")
            can_direct = bool(row.get("steerable")) and is_live
            actions["send"] = bool(actions.get("message") or can_direct)
            actions["steer"] = bool(actions.get("message") or can_direct)
            if can_direct:
                actions["message"] = True
                why_not = actions.get("why_not")
                if isinstance(why_not, dict):
                    why_not.pop("message", None)
                    if not actions.get("input"):
                        why_not["input"] = (
                            "Antigravity sessions use direct agentapi messaging via "
                            "POST /sessions/{id}/message or /send"
                        )
                    if not actions.get("interrupt"):
                        why_not["interrupt"] = (
                            "Antigravity conversations cannot be interrupted via agentapi"
                        )
        row["actions"] = actions
        return row

    def _unified_row_by_id(session_id: str) -> dict[str, Any]:
        """The unified row a verb addresses (its id or the program's id), or a 404."""
        for row in _unified_rows():
            if session_id in (row.get("id"), row.get("harness_session_id")):
                return row
        now_ts = time.time()
        with _recent_antigravity_lock:
            hit = _recent_antigravity.get(session_id)
            if hit is not None:
                if now_ts - hit[0] <= _AG_RECENT_TTL_S:
                    return dict(hit[1])
                _recent_antigravity.pop(session_id, None)
        tx_path = _antigravity_transcript_file(session_id, "")
        if tx_path is not None:
            from adk.harnesses.registry import resolve_agentapi_binary

            has_agentapi = bool(resolve_agentapi_binary())
            try:
                mtime = tx_path.stat().st_mtime
            except OSError:
                mtime = now_ts
            return _with_actions({
                "id": session_id,
                "title": f"Antigravity {session_id[:8]}",
                "name": f"Antigravity {session_id[:8]}",
                "last_prompt": "",
                "bridge_session_id": "",
                "cwd": str(_antigravity_brain_dir() / session_id / "scratch"),
                "harness": "antigravity",
                "harness_label": "Antigravity",
                "origin": "discovered",
                "status": "idle",
                "last_activity_at": mtime,
                "last_activity_summary": "",
                "transcript_path": str(tx_path),
                "pid": 0,
                "steer_capability": "direct" if has_agentapi else "turn-boundary",
                "steerable": has_agentapi,
                "model": "",
                "branch": "",
                "tokens_spent": 0,
                "harness_session_id": session_id,
                "allow_peer_input": False,
            })
        raise HTTPException(status_code=404, detail=f"no session {session_id!r} in the directory")

    @app.get("/sessions/startable")
    def sessions_startable(principal: Principal = Depends(auth)) -> dict[str, Any]:
        """What this machine can start right now (see ``startable_harnesses``).

        Registered before ``/sessions/{session_id}`` so the static path wins."""
        rows = mgr.harnesses()
        return {
            "harnesses": startable_harnesses(
                rows,
                may_drive=lambda r: not r.get("requires_entitlement")
                or principal.has(r["requires_entitlement"]),
                relay_ok=lambda hid: _relay_reachable(_relay_base(hid)),
            ),
        }

    @app.get("/sessions/profiles", dependencies=[Depends(auth)])
    def sessions_profiles() -> dict[str, Any]:
        """Read-only model profiles under ``/sessions`` for scoped remote links.

        Registered before ``/sessions/{session_id}`` so the static path wins and
        remote clients (``SCOPED_LINK_PATHS``) can populate per-session model
        selectors without widening the remote allowlist."""
        try:
            return profiles()
        except HTTPException as exc:
            if exc.status_code == 503:
                return {"profiles": [], "unavailable_reason": str(exc.detail)}
            raise

    @app.get("/sessions/agents", dependencies=[Depends(auth)])
    def sessions_agents() -> dict[str, Any]:
        """Read-only sovereign agent roster under ``/sessions`` for scoped remote links.

        Registered before ``/sessions/{session_id}`` so the static path wins and
        remote clients can populate Aither / Group session pickers without
        widening the remote allowlist."""
        from adk.harnesses.agents import AGENT_ROSTER

        return {"agents": AGENT_ROSTER}

    @app.post("/sessions/voice-route")
    def sessions_voice_route(
        body: VoiceRouteRequest,
        request: Request,
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        """Route one voice/natural-language utterance under ``/sessions`` for remote links.

        Registered before ``/sessions/{session_id}`` so the static path wins and
        remote browser/phone surfaces (proxied via ``/api/harness/{node}/sessions/*``)
        can steer or query sessions on enrolled machines without widening the tunnel
        path allowlist."""
        return voice_route_endpoint(body, request, principal)

    @app.get("/sessions/unified/stream", dependencies=[Depends(auth)])
    async def unified_stream(
        interval: float = Query(default=2.0, ge=0.25, le=60.0),
        max_frames: int = Query(default=0, ge=0),
    ):
        """Server-sent events over the whole session directory.

        The first frame is ``event: snapshot`` with every row (the same rows
        ``GET /sessions/unified`` returns). After that, a frame is sent only when
        something changed: ``event: diff`` with ``{"upserted": [rows], "removed":
        [ids]}``. A cockpit that applies the snapshot and then each diff holds the
        same list a poll would, without re-fetching every row every tick.
        ``max_frames`` > 0 ends the stream after that many data frames (a one-shot
        client, or a test); 0 streams until the client disconnects.
        """

        async def gen():
            prev: Optional[dict[str, dict[str, Any]]] = None
            frames = 0
            idle_ticks = 0
            while True:
                # Reads the directory's snapshot (the refresher thread owns the
                # transcript I/O). Still on the threadpool: without a refresher
                # the directory rebuilds inline.
                rows = await run_in_threadpool(_unified_rows)
                cur = {r["id"]: r for r in rows}
                if prev is None:
                    kind, payload = "snapshot", {"sessions": rows}
                else:
                    kind, payload = "diff", unified_diff(prev, cur)
                prev = cur
                if kind == "snapshot" or payload["upserted"] or payload["removed"]:
                    idle_ticks = 0
                    yield f"event: {kind}\ndata: {json.dumps(payload)}\n\n"
                    frames += 1
                    if max_frames and frames >= max_frames:
                        return
                else:
                    idle_ticks += 1
                    # Keep proxies (and the tunnel) from closing an idle stream.
                    if idle_ticks % 10 == 0:
                        yield ": keepalive\n\n"
                await asyncio.sleep(interval)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )


    @app.get("/sessions/{session_id}/wait", dependencies=[Depends(auth)])
    async def wait_session(
        session_id: str,
        until: str = Query(default="idle,exited,failed"),
        timeout: int = Query(default=30, ge=1, le=300),
    ) -> dict[str, Any]:
        """Long-poll until the session reaches one of ``until`` (1-300 s).

        Without this an orchestrating agent has two bad options: poll ``get_session`` in a
        loop, or sleep a guessed interval and hope. (herdr's blocked/idle pane states are
        the same idea in a terminal multiplexer; this is the API half.)

        Two CONSECUTIVE matching polls are required before returning -- a pty that reports
        idle between two writes of the same turn is a real flicker, and waking on one
        sample hands the caller a session that is busy again a millisecond later.
        ``until`` takes comma-separated values: starting, ready, busy, idle, exited,
        failed, or ``waiting`` (a peer process sitting on a prompt). Unknown values are a
        400 rather than a silent wait-forever. Returns 404 for an unknown session and 408
        when the timeout expires with no match.
        """
        wanted = {s.strip() for s in until.split(",") if s.strip()}
        valid = {"starting", "ready", "busy", "idle", "exited", "failed", "waiting"}
        unknown = sorted(wanted - valid)
        if not wanted or unknown:
            raise HTTPException(
                status_code=400,
                detail=f"until must be a non-empty subset of {sorted(valid)}; bad: {unknown}",
            )
        try:
            mgr.get_session(session_id)
        except ManagerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        start = time.time()
        streak = 0
        while True:
            info = mgr.get_session(session_id).info()
            state = str(info.get("state") or "")
            streak = streak + 1 if state in wanted else 0
            if streak >= 2:
                return {"session": info, "matched": state,
                        "waited_seconds": round(time.time() - start, 2)}
            if time.time() - start >= timeout:
                raise HTTPException(
                    status_code=408,
                    detail=f"session {session_id!r} did not reach {sorted(wanted)} "
                           f"within {timeout}s (state={state!r})",
                )
            await asyncio.sleep(0.25)

    @app.get("/sessions/{session_id}", dependencies=[Depends(auth)])
    def get_session(session_id: str) -> dict[str, Any]:
        try:
            return mgr.get_session(session_id).info()
        except ManagerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    def _peer_input_text(
        session, session_id: str, principal: Principal, text: str, request: Request = None,
    ) -> str:
        """The text a caller may put on this pty, or a 403.

        The steer dispatcher's tier-1 rule -- owner-plan AND (a human actor OR the
        target's opt-in) -- would be theatre if the direct door stayed open to any
        bearer that can reach ``/sessions``: a scoped ``plan="agent"`` token could
        type into any managed pty by POSTing here instead of publishing an event.
        So a non-owner principal is refused unless the target opted in at spawn, and
        its text is framed with the same provenance the dispatcher prepends, from
        the daemon's own principal id -- never a name the caller typed.
        """
        if principal.plan == "owner":
            return text
        if principal.plan == "link" and request is not None and (
            request.headers.get(LINK_ACTOR_HEADER, "") == LINK_ACTOR_OWNER
        ):
            # The machine's owner, typing from another device. The link bearer
            # lives only in this box's `adk rc` process; the header is set by
            # node_link from a tunnel FRAME field, after the tunnel matched the
            # caller to the USER holding the link (not merely the tenant).
            return text
        spawned_by = str(getattr(session.config, "spawned_by", "") or "")
        if spawned_by and spawned_by == str(principal.id):
            # THE SPAWNER. The principal that started this session chose its harness,
            # cwd, permission mode, argv and system prompt; typing its task into it
            # adds no reach it did not already have. Without this a session spawned
            # with defaults could never be prompted by the agent that spawned it
            # (measured 2026-11-12: mailbox only, stuck at turn 0), and the only way
            # through was allow_peer_input=true, which opens the pty to EVERY peer.
            # Still framed with provenance: the spawner is a peer, not the owner.
            return frame_peer_text(text, principal.id)
        if not getattr(session.config, "allow_peer_input", False):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"session {session_id!r} did not opt in to peer input "
                    f"(allow_peer_input at spawn); principal {principal.id!r} may "
                    "address it through its steering mailbox instead"
                ),
            )
        return frame_peer_text(text, principal.id)

    @app.post("/sessions/{session_id}/input")
    def send_input(
        session_id: str, body: SendInput, request: Request,
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        try:
            session = mgr.get_session(session_id)
        except ManagerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        text = _peer_input_text(session, session_id, principal, body.text, request)
        accepted = session.submit(text) if body.submit else session.send(text)
        if not accepted:
            raise HTTPException(
                status_code=409, detail=f"session {session.state} cannot accept input"
            )
        return {"ok": True, "turn": session.turn, "seq": session.last_seq}

    @app.post("/sessions/{session_id}/submit")
    def submit_input(
        session_id: str, body: SendInput, request: Request,
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        """``/input`` with the Enter key: one complete turn, whatever the transport."""
        try:
            session = mgr.get_session(session_id)
        except ManagerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        text = _peer_input_text(session, session_id, principal, body.text, request)
        if not session.submit(text):
            raise HTTPException(
                status_code=409, detail=f"session {session.state} cannot accept input"
            )
        return {"ok": True, "turn": session.turn, "seq": session.last_seq}

    def _speaks_as_owner(principal: Principal, request: Request) -> bool:
        """The owner at this box, or the owner verified at the far end of the link."""
        if principal.plan == "owner":
            return True
        return principal.plan == "link" and (
            request.headers.get(LINK_ACTOR_HEADER, "") == LINK_ACTOR_OWNER
        )

    def _deliver_session_message(
        session_id: str,
        body: SessionMessage,
        request: Request,
        principal: Principal,
        *,
        allow_daemon_submit: bool = False,
    ) -> dict[str, Any]:
        from adk.harnesses.session_verbs import MAX_MESSAGE_CHARS, deliver_message

        text = (body.text or body.message or body.prompt or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="refusing to send an empty message")
        if len(text) > MAX_MESSAGE_CHARS:
            raise HTTPException(
                status_code=413,
                detail=f"message is {len(text)} characters; the limit is {MAX_MESSAGE_CHARS}",
            )

        if allow_daemon_submit:
            try:
                daemon_session = mgr.get_session(session_id)
            except ManagerError:
                daemon_session = None
            if daemon_session is not None:
                framed = _peer_input_text(daemon_session, session_id, principal, text, request)
                if not daemon_session.submit(framed):
                    raise HTTPException(
                        status_code=409,
                        detail=f"session {daemon_session.state} cannot accept input",
                    )
                return {
                    "ok": True,
                    "session_id": daemon_session.id,
                    "authority": "owner" if _speaks_as_owner(principal, request) else "peer",
                    "delivery_mode": "daemon_submit",
                    "delivered_at": "immediate",
                    "turn": daemon_session.turn,
                    "seq": daemon_session.last_seq,
                }

        row = _unified_row_by_id(session_id)
        actions = row.get("actions") or {}
        if not actions.get("message"):
            raise HTTPException(
                status_code=409,
                detail=(actions.get("why_not") or {}).get("message")
                or "this session cannot take a message",
            )
        authority = "owner" if _speaks_as_owner(principal, request) else "peer"
        if authority == "peer":
            from adk.harnesses.session_verbs import PEER_MESSAGE_LIMITER

            wait = PEER_MESSAGE_LIMITER.retry_after(str(principal.id), str(row["id"]))
            if wait:
                raise HTTPException(
                    status_code=429,
                    detail=f"too many messages to this session; retry in {wait:.0f}s",
                    headers={"Retry-After": str(max(1, int(wait + 0.999)))},
                )

        fallback_reason = ""
        delivery_pref = (body.delivery or "auto").strip().lower()
        if (
            row.get("harness") == "antigravity"
            and authority == "owner"
            and delivery_pref != "mailbox"
        ):
            dispatched, info = _dispatch_antigravity_send_message(
                str(row["id"]),
                text,
                title=(body.title or "").strip(),
                row=row,
                authority=authority,
                sender=str(principal.id),
            )
            if dispatched:
                row_status = str(row.get("status") or "idle")
                return {
                    "ok": True,
                    "session_id": row["id"],
                    "authority": authority,
                    "delivery_mode": "agentapi_send_message",
                    "delivered_at": "immediate",
                    "while_busy": row_status in ("working", "busy", "running"),
                    "status": row_status,
                }
            fallback_reason = str(info.get("fallback_reason") or "")

        written = deliver_message(row, text, authority=authority, sender=principal.id)
        if written is None:
            raise HTTPException(
                status_code=400, detail=f"{session_id!r} is not a valid mailbox name",
            )
        receipt: dict[str, Any] = {
            "ok": True,
            "session_id": row["id"],
            "authority": authority,
            "file": written.name,
            "delivered_at": "next-prompt",
            "delivery_mode": "steer_mailbox",
        }
        if fallback_reason:
            receipt["fallback_reason"] = fallback_reason
        return receipt

    @app.post("/sessions/{session_id}/message")
    def message_session(
        session_id: str, body: SessionMessage, request: Request,
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        """Deliver a message to a session.

        For discovered Antigravity conversations (owner authority, ``agentapi``
        available), dispatches directly via ``agentapi send-message`` (non-blocking)
        so idle sessions wake immediately and running sessions receive the message
        in-band. Falls back cleanly to ``~/.aither/steer/<id>/`` mailbox if
        ``agentapi`` or the hub is unavailable, ``delivery="mailbox"``, or for
        Claude Code tabs and non-owner peers.
        """
        return _deliver_session_message(
            session_id, body, request, principal, allow_daemon_submit=False
        )

    @app.post("/sessions/{session_id}/send")
    def send_session_message(
        session_id: str, body: SessionMessage, request: Request,
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        """Unified send endpoint: ``agentapi send-message`` for Antigravity,
        ``submit()`` for live daemon sessions, or steering mailbox for tabs."""
        return _deliver_session_message(
            session_id, body, request, principal, allow_daemon_submit=True
        )

    @app.get("/sessions/{session_id}/transcript")
    def session_transcript(
        session_id: str, request: Request,
        since: int = Query(default=-1, ge=-1),
        limit: int = Query(default=256 * 1024, ge=1024, le=1024 * 1024),
        max_messages: int = Query(default=0, ge=0, le=500),
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        """A bounded slice of a session's transcript, as harness events (and
        structured ``messages`` for Antigravity conversations).

        ``/events`` and ``/stream`` resolve through the daemon's own manager, so a
        DISCOVERED tab had no readable body. This resolves through the unified
        directory instead and reads the transcript file the row names -- the path
        is the daemon's own discovery, never something the caller supplies.

        OWNER ONLY. A transcript carries whatever the owner pasted into the
        session, so the bearer alone is not enough: the caller must be the owner
        at this box or the owner verified at the far end of the link, the same
        rule that decides who writes an OWNER message. A scoped peer or agent
        token that can list ``/sessions`` is refused 403.

        ``since`` is the byte cursor a previous answer returned as ``next``;
        omitted, the answer is the tail. ``limit`` bounds the bytes of file one
        read consumes; ``more`` says another read has complete lines waiting.
        """
        from adk.harnesses.transcript_tail import TranscriptUnavailable, read_transcript

        if not _speaks_as_owner(principal, request):
            raise HTTPException(
                status_code=403,
                detail=f"principal {principal.id!r} may not read a session transcript",
            )
        row = _unified_row_by_id(session_id)
        if row.get("harness") == "antigravity":
            tx_file = _antigravity_transcript_file(
                str(row["id"]), str(row.get("transcript_path") or "")
            )
            if tx_file is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"session {session_id!r} has no transcript on this device",
                )
            try:
                result = read_antigravity_transcript(
                    tx_file,
                    str(row["id"]),
                    since=since,
                    limit=limit,
                    max_messages=max_messages,
                )
            except TranscriptUnavailable as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            return {
                "session_id": row["id"],
                "status": row.get("status") or "",
                "harness": "antigravity",
                **result,
            }

        path = str(row.get("transcript_path") or "")
        if not path:
            raise HTTPException(
                status_code=404,
                detail=f"session {session_id!r} has no transcript on this device",
            )
        try:
            result = read_transcript(
                path, str(row["id"]), str(row.get("cwd") or ""), since=since, limit=limit,
            )
        except TranscriptUnavailable as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"session_id": row["id"], "status": row.get("status") or "", **result}

    @app.post("/sessions/{session_id}/focus")
    def focus_session_route(
        session_id: str, request: Request,
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        """Raise a live session's terminal window, or reopen a stopped one.

        LOCAL ONLY: it moves windows on THIS desktop, so it is refused for a link
        principal (a remote caller, even the verified owner, is not looking at
        this screen) and for any non-owner principal, and for a request that did
        not come from loopback. A remote client gets ``remote_url`` from the row
        instead, when the session has one.
        """
        from adk.harnesses.session_verbs import focus_session

        if principal.plan != "owner":
            raise HTTPException(
                status_code=403,
                detail=f"principal {principal.id!r} may not move windows on this desktop",
            )
        client_host = (request.client.host if request.client else "") or ""
        if client_host not in LOCAL_CLIENT_HOSTS:
            raise HTTPException(status_code=403, detail="focus is local only")
        row = _unified_row_by_id(session_id)
        result = focus_session(row)
        if not result.get("ok") and result.get("mode") == "none" and not (
            row.get("actions") or {}
        ).get("focus"):
            raise HTTPException(status_code=409, detail=result.get("detail") or "cannot focus")
        return result

    def _browse_roots() -> Any:
        from adk.harnesses.fs import browse_roots

        return browse_roots([s.get("cwd", "") for s in mgr.list_sessions()])

    def fs_owner(request: Request, principal: Principal = Depends(auth)) -> Principal:
        """The filesystem and git verbs: the box's owner, or the owner over the link.

        A link token reaches these only because SCOPED_LINK_PATHS lists them; the
        tunnel's owner verdict (``LINK_ACTOR_HEADER``) is what says the caller is
        the person who holds that link, exactly as for starting a session. Any
        other scoped principal is refused even if its path list were widened.
        """
        if principal.plan == "owner":
            return principal
        if principal.plan == "link" and (
            request.headers.get(LINK_ACTOR_HEADER, "") == LINK_ACTOR_OWNER
        ):
            return principal
        raise HTTPException(
            status_code=403,
            detail=f"principal {principal.id!r} may not read or write files on this device",
        )

    @app.get("/fs/list", dependencies=[Depends(fs_owner)])
    def fs_list(path: str = Query(default="")) -> dict[str, Any]:
        from adk.harnesses.fs import FsDeniedError, list_dir

        try:
            return list_dir(path, _browse_roots())
        except FsDeniedError as exc:
            # 403 with the reason, never an empty listing. An empty listing
            # reads as "that folder is empty" and hides a containment refusal.
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.get("/fs/read", dependencies=[Depends(fs_owner)])
    def fs_read(path: str = Query(...)) -> dict[str, Any]:
        from adk.harnesses.fs import FsDeniedError, read_file

        try:
            return read_file(path, _browse_roots())
        except FsDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.post("/fs/write", dependencies=[Depends(fs_owner)])
    def fs_write(body: FsWrite) -> dict[str, Any]:
        from adk.harnesses.fs import (
            FsConflictError,
            FsDeniedError,
            FsNotFoundError,
            FsTooLargeError,
            write_file,
        )

        try:
            return write_file(body.path, body.content, _browse_roots(),
                              expected_sha256=body.expected_sha256, create=body.create)
        except FsConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FsNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FsTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except FsDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.get("/git/status", dependencies=[Depends(fs_owner)])
    def git_status_route(
        path: str = Query(default=""), untracked: int = Query(default=0, ge=0, le=1),
    ) -> dict[str, Any]:
        from adk.harnesses.fs import FsDeniedError
        from adk.harnesses.git_ops import git_status

        try:
            return git_status(path, _browse_roots(), untracked=bool(untracked))
        except FsDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.get("/git/diff", dependencies=[Depends(fs_owner)])
    def git_diff_route(
        path: str = Query(...), staged: int = Query(default=0, ge=0, le=1),
    ) -> dict[str, Any]:
        from adk.harnesses.fs import FsDeniedError
        from adk.harnesses.git_ops import git_diff

        try:
            return git_diff(path, _browse_roots(), staged=bool(staged))
        except FsDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.get("/workforce", dependencies=[Depends(auth)])
    def workforce() -> dict[str, Any]:
        """Aitherium Workforce roster, proxied from Genesis.

        Reported with an explicit ``available`` flag rather than an empty list:
        ``workforce.py`` itself notes the runtime is "frequently not" running,
        and an empty roster would read as "you have no agents" instead of
        "the Workforce service did not answer".
        """
        from adk.harnesses.agents import fetch_workforce

        roster, reason = fetch_workforce()
        return {"agents": roster, "available": bool(roster), "reason": reason}

    @app.post("/sandboxes", dependencies=[Depends(auth)])
    def provision_sandbox(body: ProvisionSandbox) -> dict[str, Any]:
        """Provision a dev workspace container and report how to get inside it.

        Returns the descriptor plus the ``container`` a ``sandbox`` session
        should target, so the caller does not have to know the naming
        convention. An empty ``container`` is reported honestly rather than
        guessed — a wrong name fails later as "no such container", which reads
        as a broken terminal instead of an uninterpretable provisioning result.
        """
        from adk.harnesses import sandbox as sandbox_mod

        try:
            descriptor = sandbox_mod.provision(body.workspace_slug, body.repos or None)
        except sandbox_mod.SandboxError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        container, reason = sandbox_mod.container_name(descriptor)
        # `reason` is returned, not swallowed: a provisioned workspace we cannot
        # exec into must say WHY, or the UI shows a sandbox that silently
        # refuses to open a terminal.
        return {"workspace": descriptor, "container": container, "container_reason": reason}

    @app.get("/sandboxes", dependencies=[Depends(auth)])
    def list_sandboxes() -> dict[str, Any]:
        from adk.harnesses import sandbox as sandbox_mod

        try:
            return {"sandboxes": sandbox_mod.mine()}
        except sandbox_mod.SandboxError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.delete("/sandboxes/{workspace_id}", dependencies=[Depends(auth)])
    def teardown_sandbox(workspace_id: str) -> dict[str, Any]:
        from adk.harnesses import sandbox as sandbox_mod

        try:
            return sandbox_mod.teardown(workspace_id)
        except sandbox_mod.SandboxError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/agents", dependencies=[Depends(auth)])
    def agents() -> dict[str, Any]:
        from adk.harnesses.agents import AGENT_ROSTER

        return {"agents": AGENT_ROSTER}

    # ── skills: what a session can be handed from disk ─────────────────────
    # Read from ``<cwd>/.claude`` then ``~/.claude`` on the HOST, which is where
    # the daemon runs -- no fleet, no mount. This is how a skill leaves Claude
    # Code: it is handed to the session as ``system_prompt_append``.
    @app.get("/skills", dependencies=[Depends(auth)])
    def skills(cwd: str = Query(default="")) -> dict[str, Any]:
        from adk.harnesses import skills_local

        base = cwd or os.getcwd()
        found = skills_local.discover(cwd=base)
        return {
            "skills": [s.describe() for s in found.values()],
            "roots": [str(r) for r in skills_local.default_roots(base)],
            "collisions": {
                name: [str(p) for p in paths]
                for name, paths in skills_local.collisions(cwd=base).items()
            },
        }

    @app.get("/skills/{name}", dependencies=[Depends(auth)])
    def skill_text(name: str, cwd: str = Query(default=""),
                   arguments: str = Query(default="")) -> dict[str, Any]:
        from adk.harnesses import skills_local

        base = cwd or os.getcwd()
        found = skills_local.discover(cwd=base)
        skill = found.get(name)
        if skill is None:
            raise HTTPException(
                status_code=404,
                detail=f"unknown skill {name!r}; {len(found)} known",
            )
        return {**skill.describe(), "text": skills_local.render(skill, arguments)}

    # ── awrun job queue (AWS-runner / CI / agent-run priority control) ─────────
    # Reuses adk.builtin_tools' existing queue_submit/queue_list/queue_status/
    # queue_bump/queue_cancel wrappers rather than talking to awrun.store
    # directly — those already carry the awrun[queue]-missing degradation
    # (returns {"error": "awrun not available", ...} instead of raising) and,
    # for kind="comet-deploy", the trust-plane gate (awrun.authz: resolves
    # AITHER_SESSION_BEARER, checks a permission, writes an awdit record).
    # Reimplementing against RunStore here would either drop that gate or
    # duplicate it out of step with the ADK tool version. Errors come back as
    # {"error": ...} in a 200 body — the same convention those wrappers
    # already use — rather than an HTTPException, since "awrun not installed"
    # and "no such run id" are domain answers, not transport failures.

    @app.post("/awrun/submit", dependencies=[Depends(auth)])
    def awrun_submit(body: SubmitRun) -> dict[str, Any]:
        # kind="comet-deploy" is refused HERE, before reaching queue_submit,
        # not merely documented as unsupported. queue_submit's trust-plane
        # gate resolves AITHER_SESSION_BEARER from os.environ — the DAEMON
        # PROCESS's own environment, since it was written for the ADK-tool
        # call path where the caller and the process are the same identity.
        # This HTTP route breaks that assumption: the daemon authenticates
        # ONE shared bearer token per `Depends(auth)`, not a distinct
        # session per caller, so there is no per-request identity here to
        # correctly forward into AITHER_SESSION_BEARER. Passing kind=
        # comet-deploy through unchanged would silently authorize as
        # whatever session (if any) happens to be set in the daemon
        # process's own environment — an identity NOT derived from the
        # actual caller of this route — the payload-derived-identity trap —
        # for the one kind that spends real money. Fail closed until the
        # daemon's auth model carries per-caller identity to forward.
        from adk.builtin_tools import awrun_gated_kinds, queue_submit

        if body.kind in awrun_gated_kinds():
            return {
                "error": f"{body.kind} is not available through the harness daemon's "
                         "/awrun/submit route — its trust-plane gate authorizes against "
                         "the daemon PROCESS's own AITHER_SESSION_BEARER, not the caller "
                         "of this HTTP request, and the daemon has no per-caller session "
                         "identity to forward correctly. Use `awrun submit --kind "
                         f"{body.kind}` (or the ADK tool) directly on the machine holding "
                         "the session, where the caller and the process are the same.",
            }

        return json.loads(queue_submit(
            body.kind, priority=body.priority, paths=body.paths or None,
            task=body.task, agent=body.agent, adk_args=body.adk_args or None,
            workflow=body.workflow, ref=body.ref, inputs=body.inputs or None,
            service_name=body.service_name, target=body.target, spec=body.spec or None,
        ))

    @app.get("/awrun/queue", dependencies=[Depends(auth)])
    def awrun_queue(kind: str = Query(default=""),
                     include_closed: bool = Query(default=False)) -> dict[str, Any]:
        from adk.builtin_tools import queue_list

        return {"runs": json.loads(queue_list(kind=kind, include_closed=include_closed))}

    @app.get("/awrun/status/{run_id}", dependencies=[Depends(auth)])
    def awrun_status(run_id: str) -> dict[str, Any]:
        from adk.builtin_tools import queue_status

        return json.loads(queue_status(run_id))

    @app.post("/awrun/bump/{run_id}", dependencies=[Depends(auth)])
    def awrun_bump(run_id: str, body: BumpRun) -> dict[str, Any]:
        from adk.builtin_tools import queue_bump

        return json.loads(queue_bump(run_id, body.priority))

    @app.post("/awrun/cancel/{run_id}", dependencies=[Depends(auth)])
    def awrun_cancel(run_id: str) -> dict[str, Any]:
        from adk.builtin_tools import queue_cancel

        return json.loads(queue_cancel(run_id))

    # ── decision cards ────────────────────────────────────────────────────────
    # The card store is on local disk, but the DAEMON is what makes it reachable
    # from anywhere: aitherium.com, AitherConnect, a phone through the tunnel and
    # the CLI all read this one endpoint, so a card raised by a background agent
    # is answerable from whichever surface the owner happens to be looking at.
    #
    # Route order matters — FastAPI matches in registration order, so the static
    # `/decisions/count` MUST precede `/decisions/{card_id}` or the parameterised
    # handler swallows it and returns "no such card: count".

    # ── images ──────────────────────────────────────────────────────────────
    # An agent that can write and run code but cannot draw a picture is missing
    # a sense. These route to whatever image server is ALREADY on loopback and
    # start nothing; see adk/images.py for why the probe asks the generation
    # route rather than /health.
    #
    # The path is the OpenAI shape on purpose: it is what every client already
    # speaks, including GobboNet's awdk lane, so the capability arrives without
    # anyone writing a bespoke client. Before this route existed that lane
    # probed /v1/images/generations, got 404, and correctly reported the daemon
    # as "running, but no image route" -- which is exactly what it was.

    @app.get("/v1/images/backends", dependencies=[Depends(auth)])
    async def image_backends() -> dict[str, Any]:
        from adk import images as _img

        lanes = await _img.discover()
        return {
            "backends": [ln.as_dict() for ln in lanes],
            "usable": [ln.id for ln in lanes if ln.up],
        }

    @app.post("/v1/images/generations", dependencies=[Depends(auth)])
    async def image_generate(body: dict[str, Any]) -> dict[str, Any]:
        from fastapi import HTTPException

        from adk import images as _img

        def _req_str(key: str, default: str = "") -> str:
            val = body.get(key)
            if val is None:
                return default
            if not isinstance(val, str):
                raise HTTPException(400, f"{key} must be a string")
            return val

        def _req_int(
            key: str, default: int, *, minimum: int = 1, maximum: int | None = None
        ) -> int:
            val = body.get(key)
            if val is None:
                return default
            if isinstance(val, bool):
                raise HTTPException(400, f"{key} must be an integer, not boolean")
            if isinstance(val, int):
                num = val
            elif isinstance(val, float):
                if not math.isfinite(val) or not val.is_integer():
                    raise HTTPException(400, f"{key} must be a finite integer")
                num = int(val)
            elif isinstance(val, str):
                s = val.strip()
                if not s:
                    raise HTTPException(400, f"{key} must be an integer")
                try:
                    num = int(s)
                except ValueError:
                    raise HTTPException(400, f"{key} must be an integer")
            else:
                raise HTTPException(400, f"{key} must be an integer")
            if num < minimum:
                raise HTTPException(400, f"{key} must be >= {minimum}")
            if maximum is not None and num > maximum:
                raise HTTPException(400, f"{key} must be <= {maximum}")
            return num

        def _req_float(
            key: str, default: float, *, minimum: float = 0.0, maximum: float = 50.0
        ) -> float:
            val = body.get(key)
            if val is None:
                return default
            if isinstance(val, bool) or not isinstance(val, (int, float, str)):
                raise HTTPException(400, f"{key} must be a finite number")
            if isinstance(val, str) and not val.strip():
                raise HTTPException(400, f"{key} must be a finite number")
            try:
                num = float(val)
            except (TypeError, ValueError):
                raise HTTPException(400, f"{key} must be a finite number")
            if not math.isfinite(num) or num < minimum or num > maximum:
                raise HTTPException(400, f"{key} must be between {minimum} and {maximum}")
            return num

        raw_size = body.get("size")
        size = "768x768" if raw_size is None else raw_size
        if not isinstance(size, str):
            raise HTTPException(400, f"size must look like 768x768, got {size!r}")
        try:
            w_s, h_s = size.lower().split("x", 1)
            width, height = int(w_s), int(h_s)
        except (ValueError, AttributeError):
            raise HTTPException(400, f"size must look like 768x768, got {size!r}")
        if not (1 <= width <= 8192 and 1 <= height <= 8192):
            raise HTTPException(400, "width and height must be between 1 and 8192")

        steps = _req_int("steps", 20, minimum=1, maximum=200)
        cfg = _req_float("cfg", 6.0, minimum=0.0, maximum=50.0)
        raw_seed = body.get("seed")
        seed = None if raw_seed is None else _req_int("seed", 0, minimum=0)

        req = _img.ImageRequest(
            prompt=_req_str("prompt"),
            negative=_req_str("negative_prompt"),
            width=width, height=height,
            steps=steps,
            cfg=cfg,
            seed=seed,
            model=_req_str("model"),
            backend=_req_str("backend"),
        )
        try:
            out = await _img.generate(req)
        except _img.ImageError as e:
            # 503, not 500: every ImageError here means "no local backend can
            # do this right now", which is a service-availability answer and
            # the message is written to be shown to a person. A 500 would read
            # as a bug in the daemon and send them to the wrong logs.
            raise HTTPException(503, str(e))

        return {
            "created": 0,
            "data": [{"b64_json": b} for b in out["images_b64"]],
            "backend": out["backend"],
            "model": out["model"],
        }

    @app.get("/decisions", dependencies=[Depends(auth)])
    def list_decisions(
        status: str = Query(default="open"),
        session_id: str = Query(default=""),
        limit: Optional[int] = Query(default=None),
        order: str = Query(default="age"),
    ) -> dict[str, Any]:
        # ``status=open`` is UNBOUNDED by default: every surface (desk, phone, Veil
        # through Genesis, the shell) polls it with no limit, and the OLDEST open
        # cards are the longest-blocking ones -- dropping them hides exactly what
        # the owner most needs to answer. History (any other status, or ``all``)
        # defaults to the newest 50: unbounded, ``status=all`` returned every card
        # on disk (194 KB measured 2026-10-14). An explicit ``limit`` is clamped to
        # 1..500, never refused (Genesis forwards its own default). For ``open`` it
        # keeps the OLDEST N, for history the N most recently CLOSED. ``total`` is the pre-limit
        # count. The window is returned oldest-first, the order surfaces render.
        from adk.decisions.store import get_store

        store = get_store()
        wanted = None if status == "all" else status
        open_queue = wanted == "open"
        if limit is not None:
            limit = max(1, min(limit, _DECISIONS_LIMIT_MAX))
        elif not open_queue:
            limit = _DECISIONS_HISTORY_LIMIT
        # ``order=queue``: the shared rank (store.rank -- credential/blocked,
        # urgency, age), the order a LIST walks. ``order=surface``: the ONE-CARD
        # order (store.surface_order -- needs-you kinds, then urgency, then
        # NEWEST first), which the desk's Inbox/Now stage and its "Needs you"
        # strip request so a live ask is never left behind a stale one.
        queue = order in ("queue", "surface")
        cards = store.list(status=wanted, session_id=session_id,
                           newest_first=not open_queue,
                           order=order if queue else "age")
        if open_queue:
            # ONLY ACTIONABLE CARDS. A permission grant whose session is provably
            # gone can never be answered into anything (see store.is_actionable);
            # counting it is what kept the desk at "58 decisions waiting" with a
            # dead session on top. The retirement sweep closes it, but a surface
            # must not have to wait for a sweep to stop counting it.
            cards = [c for c in cards if store.is_actionable(c)]
        if not open_queue and not queue:
            # History is ranked by when the card CLOSED (answered/expired/cancelled),
            # falling back to created_at for open cards under ``all``. Ranking by
            # created_at alone pushed an old card answered today out of the window,
            # and an act-once consumer polling status=answered never saw it.
            cards.sort(key=lambda c: c.answered_at or c.created_at, reverse=True)
        total = len(cards)
        if limit is not None:
            cards = cards[:limit]
        if not open_queue and not queue:
            cards = cards[::-1]
        return {
            "decisions": [c.to_dict() for c in cards],
            "count": len(cards),
            "total": total,
            "truncated": total > len(cards),
            "corrupt": store.corrupt_cards(),
        }

    @app.get("/attention", dependencies=[Depends(auth)])
    def attention(
        rev: str = Query(default=""),
        wait: int = Query(default=0, ge=0, le=25),
        width: int = Query(default=100, ge=20, le=400),
        limit: int = Query(default=3, ge=1, le=10),
    ) -> dict[str, Any]:
        """THE BEAM: what needs this person now, and nothing else.

        The one read every surface renders (awsh's top bar, awdesk, the Living
        Desktop, the phone, the status line, Genesis). Ranking and compression
        live in ``adk.decisions.beam``; liveness in ``adk.decisions.liveness``, so
        two surfaces can never disagree about what is first.

        ``rev`` is a cheap change token: pass the one you last saw with
        ``wait=<s>`` and the call long-polls until it changes (bounded at 25 s,
        which keeps a poller's thread cheap). A poller that passes no ``rev``
        gets the current beam immediately.

        Returns ``items`` (the asks a surface NAMES, head first) and ``segments``
        (the same, already a one-row string for a terminal surface), plus
        ``open`` / ``oldest_age_seconds`` for a count. Old asks stay in ``open``
        and are never headlined: red has to mean "now".
        """
        from adk.decisions import beam as beam_mod
        from adk.decisions import surprise_source
        from adk.decisions.liveness import live_waiting_session_ids
        from adk.decisions.store import get_store

        deadline = time.time() + max(0, min(wait, 25))

        def snapshot() -> dict[str, Any]:
            store = get_store()
            # A card nobody can answer is not "what needs this person now": the
            # beam is the one read every surface headlines, so an unanswerable
            # permission grant must not be its first item.
            cards = [c for c in store.list(status="open") if store.is_actionable(c)]
            now = time.time()
            # Surprise-bus interrupts join the SAME beam as card-shaped items: one
            # ranking (beam.ask_rank), never a second list.
            surprise_cards = surprise_source.attention_cards(now=now)
            cards = list(cards) + surprise_cards
            try:
                from adk.harnesses import wm_hooks as _wm_hooks_mod
            except ImportError as _wm_imp_exc:
                sys.stderr.write(f"[attention] wm_hooks unavailable: {_wm_imp_exc}\n")
            else:
                seen_keys = {
                    str(getattr(c, "dedupe_key", "") or "")
                    for c in surprise_cards
                    if getattr(c, "dedupe_key", "")
                }
                cards = cards + _wm_hooks_mod.pending_attention_cards(
                    now=now,
                    existing_dedupe_keys=seen_keys,
                )
            b = beam_mod.build(cards, now=now, live_session_ids=live_waiting_session_ids())
            fresh = b["fresh"]
            token = hashlib.sha1(
                "|".join(f"{c.id}:{c.answered_at or 0}"
                         for c in sorted(cards, key=lambda x: x.id)).encode()
            ).hexdigest()[:16]
            items = [{
                "id": c.id,
                "key": surprise_source.item_key(c),
                "title": c.title or c.summary or "(untitled)",
                "kind": c.kind,
                "urgency": c.urgency,
                "age_seconds": round(beam_mod.age_seconds(c, now), 1),
                "hot": beam_mod.is_hot(c),
                "options": [o.key for o in (c.options or [])],
            } for c in fresh[:limit]]
            return {
                "rev": token,
                "generated_at": round(now, 3),
                "open": b["open"],
                "oldest_age_seconds": round(b["oldest_age"], 1),
                "items": items,
                "segments": surprise_source.rekey(
                    beam_mod.compress(b, now=now, width=width, limit=limit), fresh),
            }

        out = snapshot()
        if wait and rev and rev == out["rev"]:
            while time.time() < deadline:
                time.sleep(min(2.0, max(0.0, deadline - time.time())))
                out = snapshot()
                if out["rev"] != rev:
                    break
        return out

    @app.get("/decisions/count", dependencies=[Depends(auth)])
    def count_decisions() -> dict[str, Any]:
        """Cheap enough for a browser badge to poll on a timer.

        Counts ONLY actionable cards (``store.is_actionable``): a permission
        grant for a provably dead session is not waiting on anybody, and
        including it is the "58 decisions waiting" the owner was staring at.
        """
        from adk.decisions.store import get_store

        store = get_store()
        cards = [c for c in store.list() if store.is_actionable(c)]
        urgent = [c for c in cards if c.urgency in ("high", "critical")]
        oldest = max((c.age_seconds for c in cards), default=0.0)
        return {
            "open": len(cards),
            "urgent": len(urgent),
            "oldest_age_seconds": round(oldest, 1),
        }

    @app.get("/decisions/needs-human", dependencies=[Depends(auth)])
    def needs_human_decisions() -> dict[str, Any]:
        """Filter: only cards that need an active human decision.

        Uses triage classification: a DECISION has options, a deadline, or is a
        credential/blocked card. CONTEXT cards are info-only (hourly digests,
        status updates, etc.) and are auto-acknowledged after 24 hours.

        Returns the same shape as /decisions but filtered to decisions only.
        """
        from adk.decisions.store import get_store
        from adk.decisions.triage import triage

        store = get_store()
        cards = [c for c in store.list() if store.is_actionable(c)]
        decisions = []
        for card in cards:
            classification, reason = triage(card.to_dict())
            if classification == "decision":
                decisions.append(card.to_dict())
        return {
            "decisions": decisions,
            "count": len(decisions),
            "triage_reason": ("filtered to decision-only (options, deadline, "
                              "credential, or blocked)"),
        }

    @app.get("/decisions/triage-patterns", dependencies=[Depends(auth)])
    def get_triage_patterns() -> dict[str, Any]:
        """Export triage patterns for desk-side classification.

        The desk reads this at runtime and classifies cards using the same rules
        as the daemon, without re-running Python. This keeps the two in sync.
        """
        from adk.decisions.triage import is_decision_pattern_json

        return is_decision_pattern_json()

    @app.get("/decisions/{card_id}/wait", dependencies=[Depends(auth)])
    async def wait_for_decision(
        card_id: str,
        timeout: int = Query(default=30, ge=1, le=300),  # 1–300 seconds
    ) -> dict[str, Any]:
        """Long-poll for a decision to be answered.

        Blocks for up to `timeout` seconds waiting for the card to be answered,
        cancelled, or expired. Returns immediately if the card is already closed.

        Useful for headless runs that need to wait on their own card.
        Returns 408 (Request Timeout) if the timeout expires with no answer.
        """
        from adk.decisions.store import DecisionError, get_store

        store = get_store()
        start = time.time()

        while True:
            try:
                card = store.get(card_id)
            except DecisionError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            if card is None:
                raise HTTPException(status_code=404, detail=f"no such card: {card_id}")

            # Card is closed (answered, expired, cancelled).
            if card.status != "open":
                return {
                    "card": card.to_dict(),
                    "waited_seconds": round(time.time() - start, 2),
                }

            # Timeout reached.
            elapsed = time.time() - start
            if elapsed >= timeout:
                raise HTTPException(
                    status_code=408,
                    detail=f"timeout waiting for {card_id} after {timeout}s",
                )

            # Wait a bit and retry. 0.5s polling is cheap and gives sub-second
            # responsiveness without hammering the store.
            await asyncio.sleep(0.5)

    # Shared across requests so the bridge's last-sent disambiguation survives
    # between two messages of one conversation. Lazy: the daemon must come up
    # even when adk.decisions.channels cannot import.
    _chat_bridge: dict[str, Any] = {}

    @app.post("/decisions/sync", dependencies=[Depends(auth)])
    def sync_decisions_mesh(pull_mirrors: bool = False) -> dict[str, Any]:
        """Trigger one bidirectional spoke <-> hub Decision Card sync pass."""
        from adk.decisions.mesh_sync import sync_once

        return sync_once(pull_hub_cards=bool(pull_mirrors))

    @app.post("/decisions/chat-reply", dependencies=[Depends(auth)])
    async def chat_reply(body: ChatReply) -> dict[str, Any]:
        """One inbound chat message from a DM bridge (Discord/Telegram/Slack).

        Registered BEFORE the `/decisions/{card_id}` family on purpose — the
        same route-order rule as `/decisions/count`. Authorization is the tested
        fail-closed path in ``adk.decisions.channels`` (bound owner, DM-only),
        driven by ``~/.aither/decisions/channels.json`` — the daemon bearer only
        proves the FORWARDER is ours, never that the SENDER may answer.
        """
        from adk.decisions.channels import DecisionChannelBridge

        bridge = _chat_bridge.get("bridge")
        if bridge is None:
            bridge = DecisionChannelBridge()
            _chat_bridge["bridge"] = bridge
        if body.last_sent_card:
            bridge.note_sent(body.platform, body.last_sent_card.strip().lower())

        text = (body.text or "").strip()
        # `steer` prefix (optionally after a card id) sends free text WITHOUT
        # closing the card — the chat bridge itself only answers.
        steer_match = re.match(
            r"^(?:(d-[a-z0-9]{4,12})\s+)?steer\s+(.+)$", text, re.IGNORECASE | re.DOTALL,
        )
        if steer_match:
            from adk.decisions.store import DecisionError

            card, problem = bridge.resolve_target(
                body.platform, steer_match.group(1) or "",
            )
            if card is None:
                return {"reply": problem or "no card to steer"}
            cfg = bridge.configs.get(body.platform)
            from adk.decisions.channels import authorize

            verdict = authorize(
                cfg, user_id=body.user_id, is_direct_message=body.is_direct_message,
            )
            if not verdict.allowed:
                return {"reply": "Not authorized."}
            try:
                bridge.store.steer(card.id, steer_match.group(2).strip(),
                                   via=body.platform)
            except DecisionError as exc:
                return {"reply": str(exc)}
            return {"reply": f"↪️ steered {card.id} — card stays open."}

        reply = await bridge.on_message(
            body.platform,
            "",  # channel id is not used by the bridge
            body.user_id,
            text,
            is_direct_message=body.is_direct_message,
        )
        return {"reply": reply or ""}

    def _recipe_entitlement_for(recipe_id: str) -> str:
        """What a caller must hold to raise or answer this recipe's cards.

        Fail-closed on EVERY way the lookup can go wrong, and the deny answer is
        the INITIAL value rather than something an except handler returns: an
        absent card_recipes module, a registry that raises, an unknown recipe id
        all leave `want` at the entitlement only "*" carries. A build with no
        card_recipes still gates the door — an answer would spawn nothing in THAT
        build, but a gate that disappears along with a module is not a gate.
        """
        want = UNKNOWN_RECIPE_ENTITLEMENT
        try:
            from adk.decisions.card_recipes import recipe_entitlement

            want = recipe_entitlement(recipe_id)
        except ImportError:
            # No registry in this build: DENY, said out loud rather than by
            # declining to overwrite (the shape a security lint exists for).
            want = UNKNOWN_RECIPE_ENTITLEMENT
        except Exception:  # noqa: BLE001 - a broken registry must not open the door
            want = UNKNOWN_RECIPE_ENTITLEMENT
        return want

    def _require_recipe(principal: Principal, recipe_id: str) -> None:
        """THE CARD DOOR MUST NOT BE A WAY AROUND THE ROUTE DOOR.

        Measured 2026-09-18: `POST /wakes/{name}/{enable,disable,run}` were the
        only routes carrying `wakes:mutate`, while `POST /decisions` (the recipe
        door) and `POST /decisions/{id}/answer` carried the bearer alone. The
        store's answer transition calls `card_recipes.apply_answer`, which spawns
        `awrise disable|run --name <job>` -- so a principal refused at
        `/wakes/nightly-sync/run` reached the identical spawn by raising a
        `wake-failed` card and answering it, from anywhere on the fleet network
        (this daemon binds 0.0.0.0 and genesis proxies /api/v1/decisions/*).

        BOTH halves are gated, not just the answer: raising a spawning card is a
        remote OFFER to spawn on the owner's host, and an unentitled caller must
        not be able to put one in front of them either.

        With no token registry every caller is the owner principal holding "*",
        so this changes nothing until an operator writes harness_tokens.json --
        the same ordering `require_entitlement` documents.
        """
        want = _recipe_entitlement_for(recipe_id)
        if want and not principal.has(want):
            raise HTTPException(
                status_code=403,
                detail=(f"principal {principal.id!r} lacks entitlement {want!r} "
                        f"(required by card recipe {recipe_id!r})"),
            )

    def _guard_recipe_answer(principal: Principal, card: Any, choice: str,
                              body: Any = None) -> Optional[str]:
        """The checks `_wake_prepare` applies, on the CARD path.

        The entitlement is checked for every recipe card. The rest apply only to
        an answer that actually spawns: the origin claim is re-checked (the
        literal same helper the RAISE side of every /wakes mutation applies --
        see the docstring below), then the job must still exist (a card
        outlives its job easily, and `awrise run --name <gone>` surfaces hours
        later as a confusing 502), and the same job must not already be
        running -- the per-name in-flight slot `/wakes/{name}/run` holds, plus
        the ledger's own view, which is the only one that sees a run this
        process did not start.

        Returns the resolved `via` (see `_wake_reauthorize_origin`) for a
        spawning answer, or ``None`` when this recipe/choice does not spawn --
        callers use that to record who ACTUALLY authorized the spawn, not just
        who held the bearer.
        """
        recipe_id = (getattr(card, "card_recipe", "") or "").strip()
        if not recipe_id:
            return None
        _require_recipe(principal, recipe_id)
        try:
            from adk.decisions.card_recipes import spawns_on
        except ImportError:
            return None
        if not spawns_on(recipe_id, choice):
            return None
        # RAISING a spawning card (POST /decisions with card_recipe=, and every
        # direct /wakes mutation) already re-authorizes an `origin` claim
        # against the owner-bound `channels.json` via `_wake_reauthorize_origin`.
        # ANSWERING one did not -- `AnswerDecision` carried no `origin` field at
        # all until this fix, so the two-step "propose, then confirm" split had
        # that re-check on the propose half only. A caller (or an agent tool
        # holding the daemon's own bearer, e.g. the awrise toolpack's
        # `awrise_confirm`) could raise a wakes-add/wakes-set-command card
        # through a channel-narrowed principal and then answer it itself with
        # no origin claim, closing the loop the split exists to prevent
        # (security finding 2026-09-19). This call is the identical helper,
        # never a lookalike, so it cannot drift from the raise side; it still
        # only NARROWS what the bearer already allows, so a caller holding
        # `wakes:create`/`*` outright (the default, no-registry deployment)
        # sees no behavioural change from this alone.
        via = _wake_reauthorize_origin(body, principal)
        variables = getattr(card, "recipe_vars", None)
        job = (variables or {}).get("job") if isinstance(variables, dict) else None
        if not isinstance(job, str) or not job:
            return via
        from adk.wakes import get_wake, read_jobs, valid_name

        if not valid_name(job):
            raise HTTPException(status_code=400, detail="invalid wake name on the card")
        jobs = read_jobs()
        if not jobs["installed"]:
            raise HTTPException(status_code=503, detail="awrise not installed")
        if jobs["error"]:
            raise HTTPException(status_code=503, detail=jobs["error"])
        if job not in jobs["jobs"]:
            raise HTTPException(status_code=404, detail=f"no such wake: {job}")
        if (choice or "").strip() in _WAKE_RUN_CHOICES:
            with _RUNNING_LOCK:
                live = _RUNNING.get(job)
            if live is not None:
                raise HTTPException(
                    status_code=409, detail={"error": "already running", "pid": live},
                )
            current = get_wake(job)
            if current is not None and current.get("running"):
                raise HTTPException(
                    status_code=409,
                    detail={"error": "already running",
                            "since": current.get("running_since")},
                )
        return via

    def _require_ui_binds(card: Any) -> None:
        """422 with every reason when a card's ``ui`` does not bind to its options."""
        from adk.decisions.card_ui import validate_bindings

        problems = validate_bindings(card)
        if problems:
            raise HTTPException(status_code=422,
                                detail="ui does not bind to this card: " + "; ".join(problems))

    def _store_and_notify(card: Any) -> dict[str, Any]:
        """Persist a built card and tell the owner. The tail BOTH raise doors share.

        Shared rather than duplicated because the notify half is the part that is
        easy to forget: a card that lands in the store and raises no window is
        the silent no-op this whole channel exists to prevent, and the recipe
        door would have been a second place to forget it.
        """
        from adk.decisions.store import DecisionError, get_store

        try:
            created = get_store().create(card)
        except DecisionError as exc:
            # 400, not 500: the store's validation IS the contract (a decision needs a
            # default, a credential card needs a secret_name and no options), and a
            # caller that violates it has sent a bad request, not hit a broken daemon.
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # A dedupe HIT returns the card that ALREADY exists — the store documents
        # this as "the object you get back is not the object you passed in", and
        # identity is the only way to tell, since a fresh card has its id minted
        # inside create(). The owner was already told about that card, so
        # notifying again is exactly the storm the key exists to prevent.
        if created is not card:
            return {**created.to_dict(), "deduped": True}

        # Deliver AND record, exactly as a local `adk decide ask` would. A bare
        # notify() only ATTEMPTED the channels; a high-urgency card whose every
        # channel was skipped (desk inbox only, popup off, no relay env) landed in
        # the store and reached nobody -- measured 2026-11-18 on d-43nk. The
        # delivery guarantee re-posts to the relay when no real push landed and
        # writes a receipt either way, which is what the daemon sweep reads.
        try:
            from adk.decisions.delivery import HIGH_URGENCY, deliver_on_raise

            result = deliver_on_raise(created)
        except Exception as exc:  # noqa: BLE001
            # The card IS stored; failing the request now would make the caller retry
            # and duplicate it. Report the degradation in the response instead of
            # swallowing it, so "raised but nobody was told" is visible.
            return {**created.to_dict(), "notify_error": f"{type(exc).__name__}: {exc}"}
        body = created.to_dict()
        if not result.ok and str(getattr(created, "urgency", "")).lower() in HIGH_URGENCY:
            # A high-urgency miss is a stated verdict, not silence: the card is in
            # the store and the delivery sweep will keep re-pushing it.
            body["delivery_error"] = result.describe()[:600]
        return body

    @app.post("/decisions", dependencies=[Depends(auth)])
    def raise_decision(body: RaiseDecision,
                       principal: Principal = Depends(auth)) -> dict[str, Any]:
        """RAISE a card from off-box.

        Until this existed the daemon could list, read, answer and cancel cards but not
        create one — the raise path was `adk decide ask` on the owner's own machine.
        Every other surface (AitherShell, the portal, AitherConnect, Relay, Room, and
        genesis's `/api/v1/decisions` proxy) could therefore SHOW a card and none could
        raise one, so "an agent anywhere reaches its owner" was not expressible. The
        genesis proxy was already written against this route; without it that proxy
        returns the daemon's 404 as "Decision not found", which reads as a missing card
        rather than a missing endpoint.
        """
        from adk.decisions.store import DecisionCard, DecisionOption, DecisionSource

        # Provenance is a contract, not decoration: ``session_id`` + the pid that
        # owns the session are what the requester-gone sweep proves death with.
        # ``pid`` defaults to 0 (not measured) rather than DecisionSource's
        # os.getpid() default, which here would record the DAEMON -- a process
        # that outlives every session and would make every card look alive.
        _source = DecisionSource(
            session_id=(body.session_id or "").strip(),
            agent=(body.raised_by or body.agent or "api").strip(),
            cwd=(body.cwd or "").strip(),
            pid=max(0, int(body.pid or 0)),
            session_pid=max(0, int(body.session_pid or 0)),
        )

        # ---- the RECIPE door -------------------------------------------------
        # Naming a recipe builds the whole card here, from code, so an off-box
        # caller supplies only VARIABLES. It cannot invent an option whose key
        # maps to no action, cannot widen the dedupe key, and cannot lengthen the
        # deadline — the properties the recipe layer exists to hold. A recipe
        # this build does not carry is a 400 and never a silently plain card,
        # because a plain card would be answered and do nothing.
        _recipe_id = (body.card_recipe or "").strip()
        if _recipe_id:
            # Gated BEFORE the recipe is built: an unentitled caller is refused,
            # and learns nothing about which recipes this build carries.
            _require_recipe(principal, _recipe_id)
            try:
                from adk.decisions.card_recipes import CardRecipeError, build_card
            except ImportError as exc:
                raise HTTPException(
                    status_code=400,
                    detail=("card recipes are not available in this build "
                            f"({exc}); raise a plain card instead"),
                ) from exc
            try:
                card = build_card(_recipe_id, dict(body.recipe_vars or {}),
                                  source=_source)
            except CardRecipeError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if (body.subject or "").strip() and hasattr(card, "subject"):
                card.subject = body.subject.strip()
            if body.ui is not None:
                card.ui = dict(body.ui)
                _require_ui_binds(card)
            return _store_and_notify(card)

        kwargs: dict[str, Any] = dict(
            id="",
            title=(body.title or "").strip(),
            summary=(body.summary or "").strip(),
            kind=body.kind,
            urgency=body.urgency,
            options=[DecisionOption(key=o.key, label=o.label,
                                    consequence=o.consequence)
                     for o in (body.options or [])],
            default_key=(body.default or "").strip(),
            facts=[f for f in (body.facts or []) if f.strip()],
            source=_source,
        )
        # Feature-detected like dedupe below: this daemon and the store can be
        # two vintages, and passing an unknown kwarg to DecisionCard would 500.
        if "irreversible" in set(getattr(DecisionCard, "__dataclass_fields__", {}) or {}):
            kwargs["irreversible"] = bool(body.irreversible)

        # DEDUPE IS FEATURE-DETECTED, AND FAIL-CLOSED WHEN ASKED FOR AND ABSENT.
        # Same shape and same reason as the credential block below: this daemon
        # and the store can be two different vintages. Silently dropping a
        # dedupe_key would turn "one failing streak = one card" into a card per
        # failing pass — the storm the key exists to prevent — and it would look
        # like the producer misbehaving rather than a version skew.
        _dedupe_fields = set(getattr(DecisionCard, "__dataclass_fields__", {}) or {})
        _want_dedupe = (body.dedupe_key or "").strip()
        if _want_dedupe and "dedupe_key" not in _dedupe_fields:
            raise HTTPException(
                status_code=400,
                detail=("this store build cannot dedupe cards (DecisionCard has no "
                        "dedupe_key); raising anyway would produce one card per "
                        "failing pass"),
            )
        if "dedupe_key" in _dedupe_fields:
            kwargs["dedupe_key"] = _want_dedupe
        # Feature-detected like dedupe_key, but never fail-closed: a subject is
        # where a card is DRAWN, so an older store dropping it loses nothing else.
        if "subject" in _dedupe_fields:
            kwargs["subject"] = (body.subject or "").strip()
        # A PLAIN card may still carry variables its producer reads back later
        # (the revenue governor's approved amount) -- without a recipe they map
        # to no action; they are data, stored verbatim.
        if body.recipe_vars and "recipe_vars" in _dedupe_fields:
            kwargs["recipe_vars"] = dict(body.recipe_vars)
        if body.ui is not None:
            if "ui" not in _dedupe_fields:
                raise HTTPException(
                    status_code=400,
                    detail="this store build cannot carry card ui; raise without it")
            kwargs["ui"] = dict(body.ui)

        # CREDENTIAL FIELDS ARE OPTIONAL AT THE STORE, AND THIS ROUTE MUST NOT DIE
        # WHEN THEY ARE ABSENT.
        #
        # Measured 2026-08-17: this handler passed secret_name / credential_format /
        # credential_scope / credential_description unconditionally, and the store's
        # DecisionCard in this tree declares NONE of them (zero occurrences of
        # "credential" in store.py). So every POST /decisions died with
        #
        #     TypeError: DecisionCard.__init__() got an unexpected keyword
        #                argument 'secret_name'
        #
        # before reaching the store — a hard 500 on the ONLY route that can create a
        # card. Every other surface could list, read, answer and cancel; none could
        # raise. "An agent anywhere reaches its owner" was not expressible, and the
        # failure looked like a broken daemon rather than a two-file version skew
        # (the credential feature lives in another worktree and never landed here).
        #
        # Feature-detected rather than assumed, and FAIL-CLOSED on the credential
        # path: an ordinary card raises fine, while a card that actually asks for a
        # secret is REFUSED with a clear 400 instead of being quietly stripped of the
        # field that says which secret it wants.
        _card_fields = set(getattr(DecisionCard, "__dataclass_fields__", {}) or {})
        _cred = {
            "secret_name": (body.secret_name or "").strip(),
            "credential_format": body.credential_format,
            "credential_scope": body.credential_scope,
            "credential_description": (body.credential_description or "").strip(),
        }
        _missing = [k for k in _cred if k not in _card_fields]
        if _missing and _cred["secret_name"]:
            raise HTTPException(
                status_code=400,
                detail=(
                    "credential cards are not supported by this store build "
                    f"(DecisionCard is missing {', '.join(sorted(_missing))}). "
                    "Raise a normal card, or land the credential fields in "
                    "adk/decisions/store.py first — silently dropping secret_name "
                    "would produce a card that asks for 'a secret' without saying "
                    "which one."
                ),
            )
        for _k, _v in _cred.items():
            if _k in _card_fields:
                kwargs[_k] = _v

        _card = DecisionCard(**kwargs)
        if getattr(_card, "ui", None) is not None:
            _require_ui_binds(_card)
        return _store_and_notify(_card)

    @app.post("/decisions/ask-credential", dependencies=[Depends(auth)])
    def ask_credential_route(body: AskCredential) -> dict[str, Any]:
        """``ask_credential`` without the wait: check the vault, raise or join, prompt.

        The caller (the gateway tool) polls ``GET /decisions/{id}`` for the
        close. ``wait_seconds`` only marks how long it will be polling, so the
        close does not ALSO steer a waiter whose own call is about to return it.
        Root bearer only: ``/decisions`` is outside every scoped agent token.
        """
        from adk.decisions.agent_tools import start_credential_ask

        return start_credential_ask(
            body.secret_name, body.scope, body.description, body.why,
            wait_seconds=max(0.0, float(body.wait_seconds or 0)),
            agent=(body.agent or "gateway").strip(), session_id=body.session_id,
            cwd=body.cwd, task=body.task, harness=body.harness,
            subject=body.subject,
        )

    @app.post("/decisions/{card_id}/steer", dependencies=[Depends(auth)])
    def steer_decision(card_id: str, body: SteerDecision) -> dict[str, Any]:
        """Free text to the raising session. Does NOT close the card."""
        from adk.decisions.store import DecisionError, get_store

        try:
            card = get_store().steer(card_id, body.text, via=body.via or "api")
        except DecisionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if card is None:
            raise HTTPException(status_code=404, detail=f"no such card: {card_id}")
        return card.to_dict()

    #: card id -> when its masked prompt was last launched. A phone tap, a /decide
    #: tap and an awconnect click for one card inside this window open ONE window.
    _prompt_launched_at: dict[str, float] = {}
    prompt_debounce_sec = 30.0

    @app.post("/decisions/{card_id}/prompt", dependencies=[Depends(auth)])
    def open_credential_prompt(card_id: str) -> dict[str, Any]:
        """Open a credential card's masked field ON THIS PC -- in the awdesk Inbox.

        The remote surfaces (the /decide page, a phone push action, awconnect) have
        no value field; this is their one button, and an owner pressing it is an
        explicit ask: the running desk brings its Inbox forward, a stopped one is
        STARTED with its own launcher. Never a Python window (owner, 2026-10-28).
        It carries no value in either direction: the desk's field writes the vault,
        which closes the card. 409 when the card is closed or not a credential
        ask; ``launched`` false (with why) when the desk could not show it.
        """
        from adk.decisions.secure_prompt import open_credential_surface
        from adk.decisions.store import DecisionError, get_store

        try:
            card = get_store().get(card_id)
        except DecisionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if card is None:
            raise HTTPException(status_code=404, detail=f"no such card: {card_id}")
        if (card.kind or "").strip().lower() != "credential":
            raise HTTPException(status_code=409,
                                detail=f"{card_id} is not a credential ask")
        if not card.is_open:
            raise HTTPException(status_code=409,
                                detail=f"{card_id} is already {card.status}")
        now = time.time()
        last = _prompt_launched_at.get(card.id, 0.0)
        if now - last < prompt_debounce_sec:
            return {"id": card.id, "launched": True, "secret_name": card.secret_name or "",
                    "surface": "desk",
                    "detail": (f"the masked field for {card.secret_name or card.id} was "
                               f"brought up in awdesk {int(now - last)}s ago")}
        shown = open_credential_surface(card, owner_initiated=True)
        launched = shown.surface == "desk"
        if launched:
            _prompt_launched_at[card.id] = now
        return {"id": card.id, "launched": launched, "detail": shown.detail,
                "secret_name": card.secret_name or "", "surface": shown.surface}

    @app.get("/decisions/{card_id}", dependencies=[Depends(auth)])
    def get_decision(card_id: str) -> dict[str, Any]:
        from adk.decisions.store import DecisionError, get_store

        try:
            card = get_store().get(card_id)
        except DecisionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if card is None:
            raise HTTPException(status_code=404, detail=f"no such card: {card_id}")
        return card.to_dict()

    @app.post("/decisions/{card_id}/answer", dependencies=[Depends(auth)])
    def answer_decision(card_id: str, body: AnswerDecision,
                        principal: Principal = Depends(auth)) -> dict[str, Any]:
        from adk.decisions.store import DecisionCard, DecisionError, get_store

        store = get_store()
        # READ BEFORE ANSWERING. The answer TRANSITION is what spawns the recipe's
        # action, so the capability check has to happen while the card is still
        # open -- afterwards the process is already started and a 403 would be a
        # lie. A card that does not exist falls through to store.answer(), which
        # owns the 404/409 wording.
        try:
            _existing = store.get(card_id)
        except DecisionError:
            _existing = None
        _recipe_via = None
        # A pairing card grants a token: only the owner may answer it, never a
        # scoped caller -- least of all a paired extension approving another.
        if (_existing is not None and not is_owner(principal)
                and str(getattr(_existing, "dedupe_key", "") or "").startswith("awconnect-pair:")):
            raise HTTPException(status_code=403,
                                detail="only the owner can answer a pairing card")
        if _existing is not None and (_existing.kind or "").strip().lower() == "credential":
            # A credential card closes ONLY on a signed vault receipt -- never on
            # the bare marker, which any caller holding the bearer (MCP
            # decisions_answer, Veil, a chat bridge) can send without storing
            # anything. The way to supply the value is the masked prompt.
            from adk.decisions import secure_prompt

            if (body.choice or "").strip() != DecisionCard.CREDENTIAL_ANSWER:
                # Free text on a credential card may BE the secret: refuse it
                # before anything else reads it, in the store's own words.
                raise HTTPException(
                    status_code=400,
                    detail=(f"credential card {card_id} closes only with "
                            f"{DecisionCard.CREDENTIAL_ANSWER!r} and a vault receipt "
                            "— the value goes to the vault via the masked prompt"))
            try:
                card = secure_prompt.close_with_receipt(
                    card_id, store, body.credential_receipt, via=body.via or "api")
            except DecisionError as exc:
                raise HTTPException(
                    status_code=409,
                    detail=(str(exc) + f" -- open the masked prompt with POST "
                            f"/decisions/{card_id}/prompt"),
                ) from exc
            delivered = store.deliver_answer(card)
            return {"decision": card.to_dict(),
                    "delivered_to_session": bool(delivered),
                    "mailbox": str(delivered) if delivered else ""}
        if _existing is not None:
            _recipe_via = _guard_recipe_answer(principal, _existing, body.choice, body)
        _by = answerer_label(principal, body.answered_by)
        try:
            card = store.answer(
                card_id, body.choice, note=body.note or "",
                # A spawning answer records who the origin re-check actually
                # resolved to (e.g. "owner:discord:12345"), the same provenance
                # `_wake_sync` records for a direct /wakes mutation -- never
                # the bare client-supplied `via` for that case, which would
                # hide exactly the identity this re-check exists to surface.
                via=_recipe_via or body.via or "api",
                # Delivered explicitly below (the response reports the path);
                # letting answer() deliver as well writes the mailbox twice.
                deliver=False,
                answered_by=_by,
                answered_surface=body.answered_surface or None,
                answer_receipt=body.answer_receipt,
            )
        except DecisionError as exc:
            # 409, not 400: answering an already-answered card is a LOST RACE, not
            # a malformed request. Two surfaces open at once is the normal case
            # here, and the loser needs to be told which answer won.
            message = str(exc)
            status = 409 if "already" in message else 400
            raise HTTPException(status_code=status, detail=message) from exc
        delivered = store.deliver_answer(card)
        return {
            "decision": card.to_dict(),
            # Explicit, because "recorded" and "reached the blocked session" are
            # different things and only the second one unblocks anybody.
            "delivered_to_session": bool(delivered),
            "mailbox": str(delivered) if delivered else "",
        }

    @app.post("/decisions/{card_id}/revise", dependencies=[Depends(auth)])
    def revise_decision(card_id: str, body: ReviseDecision) -> dict[str, Any]:
        """Rewrite an OPEN card's text in place; the id, options and status stay.

        A rolling producer (one card per sweep, updated each cycle) uses this so
        the owner keeps ONE card instead of a raise + withdraw on every change.
        404 no such card, 409 the card is closed (raise a new one), 400 a field
        the store refuses (bad urgency, a dedupe key another live card holds).
        """
        from adk.decisions.store import CardClosedError, DecisionError, get_store

        store = get_store()
        if store.get(card_id) is None:
            raise HTTPException(status_code=404, detail=f"no such card: {card_id}")
        try:
            card = store.revise(card_id, title=body.title, summary=body.summary,
                                facts=body.facts, urgency=body.urgency,
                                dedupe_key=body.dedupe_key)
        except CardClosedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except DecisionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return card.to_dict()

    @app.post("/decisions/{card_id}/cancel", dependencies=[Depends(auth)])
    def cancel_decision(card_id: str, body: CancelDecision) -> dict[str, Any]:
        from adk.decisions.store import DecisionError, get_store

        try:
            # The daemon's callers are the owner's surfaces (desk, phone, Veil),
            # never the raising session, so a blank reason is recorded as WHO
            # withdrew it rather than refused or left silent.
            card = get_store().cancel(
                card_id, note=(body.note or "").strip()
                or "dismissed by the owner from a desk surface (no reason given)",
                via="owner")
        except DecisionError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return card.to_dict()

    # ── awrise wakes: the ONE read/mutate window for the scheduler ──────────
    #
    # Reads come straight off AWRISE_HOME (jobs.json + ledger) through
    # ``adk.wakes``, imported lazily inside each handler so a broken import never
    # takes the daemon down. Mutations spawn the awrise CLI as an argv LIST and
    # propagate its exit code. Scope (home, binary) is the daemon's own process
    # environment; nothing in a payload can name a path, a binary or an argv.
    #
    # Route order matters: FastAPI matches in registration order, so the static
    # /wakes/count and /wakes/ledger are registered BEFORE /wakes/{name}.

    _wake_tail_bytes = 2048

    def _wake_tail(text: str) -> str:
        return (text or "")[-_wake_tail_bytes:]

    def _wake_file_tail(handle: Any) -> str:
        """Last 2 KiB of a temp file the child wrote to, decoded leniently."""
        try:
            handle.flush()
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _wake_tail_bytes))
            data = handle.read()
        except (OSError, ValueError):
            return ""
        if isinstance(data, bytes):
            return data.decode("utf-8", errors="replace")
        return str(data)

    def _wake_reauthorize_origin(body: Any, principal: Principal) -> str:
        """The origin re-authorization every ``/wakes`` mutation applies.

        Extracted so create/update run the LITERAL SAME check ``_wake_prepare``
        always has, rather than a lookalike that could drift from it. Returns
        the ``via`` string: the bare principal id, or ``principal:platform:user``
        once an origin claim has passed re-authorization against the owner-bound
        ``channels.json``. An origin claim can only NARROW what the bearer
        already allows, never widen it.
        """
        via = principal.id
        origin = getattr(body, "origin", None) if body is not None else None
        if origin is None:
            return via
        from adk.decisions.channels import ChannelConfigError, authorize, load_config

        try:
            configs = load_config()
        except ChannelConfigError as exc:
            raise HTTPException(
                status_code=403,
                detail={"error": "origin not authorized", "reason": str(exc)},
            ) from exc
        verdict = authorize(
            configs.get(origin.platform),
            user_id=origin.user_id,
            is_direct_message=origin.is_direct_message,
        )
        if not verdict.allowed:
            raise HTTPException(
                status_code=403,
                detail={"error": "origin not authorized", "reason": verdict.reason},
            )
        return f"{principal.id}:{origin.platform}:{origin.user_id}"

    def _wake_prepare(name: str, verb: str, principal: Principal,
                      body: Any) -> tuple[list[str], str]:
        """Everything that must hold BEFORE a spawn: name, origin, job, binary.

        Order: the name gate first (nothing else may touch a path or an argv
        with an unchecked name), then the origin re-authorization (an identity
        claim is refused before the daemon reveals whether the job exists), then
        job existence (a typo never reaches the CLI), then the binary.
        """
        from adk.wakes import build_argv, read_jobs, resolve_bin, valid_name

        if not valid_name(name):
            raise HTTPException(status_code=400, detail="invalid wake name")
        via = _wake_reauthorize_origin(body, principal)
        jobs = read_jobs()
        if not jobs["installed"]:
            raise HTTPException(status_code=503, detail="awrise not installed")
        if jobs["error"]:
            raise HTTPException(status_code=503, detail=jobs["error"])
        if name not in jobs["jobs"]:
            raise HTTPException(status_code=404, detail=f"no such wake: {name}")
        binary = resolve_bin()
        if binary is None:
            raise HTTPException(status_code=503, detail="awrise not installed")
        return build_argv(binary, verb, name), via

    def _wake_exec(argv: list[str], verb: str, *, timeout_s: float = 30.0
                   ) -> tuple[int, str, str, float]:
        """Run *argv* synchronously; a nonzero exit or a timeout becomes the
        HTTPException every ``/wakes`` mutation answers with. Returns
        ``(exit_code, stdout_tail, stderr_tail, duration_s)`` on success.
        """
        import subprocess

        started = time.monotonic()
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout_s, cwd=None, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(
                status_code=408, detail=f"awrise {verb} timed out after {int(timeout_s)}s",
            ) from exc
        except OSError as exc:
            raise HTTPException(
                status_code=503, detail=f"awrise not installed: {exc}",
            ) from exc
        duration = round(time.monotonic() - started, 3)
        stderr_tail = _wake_tail(proc.stderr)
        if proc.returncode != 0:
            raise HTTPException(
                status_code=502,
                detail={"error": f"awrise {verb} exited {proc.returncode}",
                        "exit_code": proc.returncode, "stderr_tail": stderr_tail},
            )
        return proc.returncode, _wake_tail(proc.stdout), stderr_tail, duration

    def _wake_sync(name: str, verb: str, principal: Principal, body: Any) -> dict[str, Any]:
        """enable/disable: a bounded synchronous spawn; the exit code is the answer."""
        argv, via = _wake_prepare(name, verb, principal, body)
        exit_code, stdout_tail, stderr_tail, duration = _wake_exec(argv, verb)
        return {
            "ok": True, "name": name, "action": verb, "exit_code": exit_code,
            "via": via, "argv": argv, "note": getattr(body, "note", "") or "",
            "stdout_tail": stdout_tail, "stderr_tail": stderr_tail,
            "duration_s": duration,
        }

    def _require_wakes_create(principal: Principal) -> None:
        """The STRICTER tier a command-carrying wake mutation spends.

        ``wakes:mutate`` is provisioned for turning an already owner-vetted job
        on/off (enable/disable/run) or reshaping WHEN/WHERE it runs
        (every/timeout/cwd on an existing job). It was never meant to cover
        WHAT a job runs — that is an arbitrary host command — so a principal
        holding only ``wakes:mutate`` may still raise/answer neither
        ``wakes-add`` nor ``wakes-set-command``. Same shape as
        ``require_entitlement``, called inline rather than as a route
        dependency because whether it applies to a PATCH depends on the BODY
        (a command change), not the route alone.
        """
        if not principal.has("wakes:create"):
            raise HTTPException(
                status_code=403,
                detail=f"principal {principal.id!r} lacks entitlement 'wakes:create'",
            )

    def _wake_validate_create(body: "WakeCreate", principal: Principal) -> str:
        """Everything that must hold before a CREATE is even OFFERED as a card.

        Same checks and the same order a synchronous ``add`` spawn used to
        apply immediately: name, then every payload field, then the
        network-touching origin re-authorization, then existence (a CREATE
        refuses a name that already exists, 409), then the binary. Moved in
        front of the card raise rather than a spawn — measured 2026-09-19: the
        prior version ran these checks and then spawned ``awrise add``
        SYNCHRONOUSLY on the same call, gated only by ``wakes:mutate`` (the
        same flat entitlement enable/disable/run use), with no owner
        confirmation before a caller's arbitrary command started running on a
        schedule. A malformed or already-taken name must still never reach the
        owner as something to decide about.
        """
        from adk.wakes import (
            MAX_COMMAND_LEN,
            MAX_CWD_LEN,
            MAX_EVERY_LEN,
            read_jobs,
            resolve_bin,
            valid_name,
            valid_payload,
        )

        if not valid_name(body.name):
            raise HTTPException(status_code=400, detail="invalid wake name")
        if not valid_payload(body.command, MAX_COMMAND_LEN):
            raise HTTPException(status_code=400, detail="invalid or oversized command")
        if not valid_payload(body.every, MAX_EVERY_LEN):
            raise HTTPException(status_code=400, detail="invalid or oversized every")
        if body.cwd is not None and not valid_payload(body.cwd, MAX_CWD_LEN):
            raise HTTPException(status_code=400, detail="invalid or oversized cwd")
        if body.timeout is not None and (
            isinstance(body.timeout, bool) or not isinstance(body.timeout, int)
            or body.timeout <= 0
        ):
            raise HTTPException(status_code=400, detail="timeout must be a positive integer")
        via = _wake_reauthorize_origin(body, principal)
        jobs = read_jobs()
        if not jobs["installed"]:
            raise HTTPException(status_code=503, detail="awrise not installed")
        if jobs["error"]:
            raise HTTPException(status_code=503, detail=jobs["error"])
        if body.name in jobs["jobs"]:
            raise HTTPException(status_code=409, detail=f"wake already exists: {body.name}")
        if resolve_bin() is None:
            raise HTTPException(status_code=503, detail="awrise not installed")
        return via

    def _wake_prepare_update(name: str, body: "WakeUpdate", principal: Principal
                             ) -> tuple[list[str], str]:
        """Everything that must hold BEFORE a synchronous ``set`` spawn — the
        every/timeout/cwd path ONLY. ``body.command`` is never read or built
        into an argv here: a command change is routed to
        ``_wake_validate_update_command`` + a card before this function is
        ever called, so a caller cannot reach a direct command spawn through
        this path even if it changed to accept one by accident — there is
        nothing here that would build it."""
        from adk.wakes import (
            MAX_CWD_LEN,
            MAX_EVERY_LEN,
            build_set_argv,
            read_jobs,
            resolve_bin,
            valid_name,
            valid_payload,
        )

        if not valid_name(name):
            raise HTTPException(status_code=400, detail="invalid wake name")
        if body.every is None and body.timeout is None and body.cwd is None:
            raise HTTPException(status_code=400, detail="no fields to update")
        if body.every is not None and not valid_payload(body.every, MAX_EVERY_LEN):
            raise HTTPException(status_code=400, detail="invalid or oversized every")
        if body.cwd is not None and not valid_payload(body.cwd, MAX_CWD_LEN):
            raise HTTPException(status_code=400, detail="invalid or oversized cwd")
        if body.timeout is not None and (
            isinstance(body.timeout, bool) or not isinstance(body.timeout, int)
            or body.timeout <= 0
        ):
            raise HTTPException(status_code=400, detail="timeout must be a positive integer")
        via = _wake_reauthorize_origin(body, principal)
        jobs = read_jobs()
        if not jobs["installed"]:
            raise HTTPException(status_code=503, detail="awrise not installed")
        if jobs["error"]:
            raise HTTPException(status_code=503, detail=jobs["error"])
        if name not in jobs["jobs"]:
            raise HTTPException(status_code=404, detail=f"no such wake: {name}")
        binary = resolve_bin()
        if binary is None:
            raise HTTPException(status_code=503, detail="awrise not installed")
        argv = build_set_argv(binary, name, command=None, every=body.every,
                              timeout=body.timeout, cwd=body.cwd)
        return argv, via

    def _wake_validate_update_command(name: str, body: "WakeUpdate", principal: Principal
                                      ) -> str:
        """Everything that must hold before a COMMAND-changing PATCH is even
        OFFERED as a card. Same shape as ``_wake_validate_create`` — existence
        is inverted (404, not 409) to match every other ``/wakes/{name}``
        route. Any every/timeout/cwd supplied ALONGSIDE the command in the
        same request is validated too and carried onto the same card, so one
        PATCH becomes one card and one eventual ``awrise set``, never two.
        """
        from adk.wakes import (
            MAX_COMMAND_LEN,
            MAX_CWD_LEN,
            MAX_EVERY_LEN,
            read_jobs,
            resolve_bin,
            valid_name,
            valid_payload,
        )

        if not valid_name(name):
            raise HTTPException(status_code=400, detail="invalid wake name")
        if not valid_payload(body.command, MAX_COMMAND_LEN):
            raise HTTPException(status_code=400, detail="invalid or oversized command")
        if body.every is not None and not valid_payload(body.every, MAX_EVERY_LEN):
            raise HTTPException(status_code=400, detail="invalid or oversized every")
        if body.cwd is not None and not valid_payload(body.cwd, MAX_CWD_LEN):
            raise HTTPException(status_code=400, detail="invalid or oversized cwd")
        if body.timeout is not None and (
            isinstance(body.timeout, bool) or not isinstance(body.timeout, int)
            or body.timeout <= 0
        ):
            raise HTTPException(status_code=400, detail="timeout must be a positive integer")
        via = _wake_reauthorize_origin(body, principal)
        jobs = read_jobs()
        if not jobs["installed"]:
            raise HTTPException(status_code=503, detail="awrise not installed")
        if jobs["error"]:
            raise HTTPException(status_code=503, detail=jobs["error"])
        if name not in jobs["jobs"]:
            raise HTTPException(status_code=404, detail=f"no such wake: {name}")
        if resolve_bin() is None:
            raise HTTPException(status_code=503, detail="awrise not installed")
        return via

    def _wake_raise_card(recipe_id: str, variables: dict[str, Any], *, action: str,
                         name: str) -> Any:
        """Build, store and notify a ``wakes-add``/``wakes-set-command`` card,
        and answer the HTTP call with 202 pending — the shape every ``/wakes``
        route that can no longer spawn directly shares. Nothing has been
        registered or changed yet: the job exists (or changes) only once the
        card raised here is ANSWERED, which runs through
        ``card_recipes.apply_answer`` behind the same ``wakes:create``
        entitlement (``_guard_recipe_answer`` on the answer route)."""
        from fastapi.responses import JSONResponse

        from adk.decisions.card_recipes import build_card

        card = build_card(recipe_id, variables)
        result = _store_and_notify(card)
        return JSONResponse(status_code=202, content={
            "ok": True, "pending": True, "action": action, "name": name, "card": result,
        })

    @app.get("/wakes", dependencies=[Depends(auth)])
    def list_wakes(state: str = Query(default="")) -> dict[str, Any]:
        """Every job with its last state, plus clock liveness. Never 5xx.

        ``installed: false`` when awrise has no jobs.json; ``clock_stale: true``
        when no ``tick`` row has landed in five minutes — a green job list with
        a dead clock is the failure this window exists to show.
        """
        from adk.wakes import snapshot

        if state and state not in ("failing", "running", "disabled"):
            raise HTTPException(status_code=400, detail="state must be failing|running|disabled")
        return snapshot(state=state or None)

    @app.post("/wakes")
    def create_wake(
        body: WakeCreate,
        principal: Principal = Depends(require_entitlement("wakes:create")),
    ) -> Any:
        """PROPOSE a new wake. Never spawns directly: this raises a
        ``wakes-add`` card and answers 202 pending. The job is not registered
        until the card is answered ``create`` — by this principal or anyone
        else holding ``wakes:create`` — which runs ``awrise add`` from
        ``card_recipes.apply_answer``, never from this route.

        Gated on ``wakes:create``, stricter than the ``wakes:mutate`` that
        gates enable/disable/run: this call PROPOSES an arbitrary host
        command on a schedule, not merely toggling a job the owner already
        vetted.
        """
        via = _wake_validate_create(body, principal)
        return _wake_raise_card("wakes-add", {
            "name": body.name, "command": body.command, "every": body.every,
            "cwd": body.cwd or "", "timeout": str(body.timeout) if body.timeout else "",
            "requested_by": via,
        }, action="add", name=body.name)

    @app.get("/wakes/count", dependencies=[Depends(auth)])
    def count_wakes() -> dict[str, Any]:
        from adk.wakes import snapshot

        snap = snapshot()
        return {k: snap[k] for k in ("count", "failing", "disabled", "running", "installed",
                                     "schema", "last_tick_at", "clock_stale")}

    @app.get("/wakes/ledger", dependencies=[Depends(auth)])
    def wakes_ledger(
        job: str = Query(default=""),
        limit: int = Query(default=50),
        since: str = Query(default=""),
        event: str = Query(default=""),
    ) -> dict[str, Any]:
        from adk.wakes import read_ledger, valid_name

        if job and not valid_name(job):
            raise HTTPException(status_code=400, detail="invalid wake name")
        return read_ledger(job=job or None, limit=limit, since=since or None,
                           event=event or None)

    @app.get("/wakes/{name}", dependencies=[Depends(auth)])
    def get_wake_detail(name: str) -> dict[str, Any]:
        """One job plus its last 10 ledger rows: state -> reason -> output tail.

        503 when awrise is not installed so a consumer can tell "no such job"
        from "no awrise"; 404 for a job that is not in jobs.json.
        """
        from adk.wakes import get_wake, read_jobs, valid_name

        if not valid_name(name):
            raise HTTPException(status_code=400, detail="invalid wake name")
        jobs = read_jobs()
        if not jobs["installed"]:
            raise HTTPException(status_code=503, detail="awrise not installed")
        if jobs["error"]:
            raise HTTPException(status_code=503, detail=jobs["error"])
        job = get_wake(name)
        if job is None:
            raise HTTPException(status_code=404, detail=f"no such wake: {name}")
        return job

    @app.patch("/wakes/{name}")
    def update_wake(
        name: str,
        body: WakeUpdate,
        principal: Principal = Depends(require_entitlement("wakes:mutate")),
    ) -> Any:
        """Change an existing wake.

        A ``command`` change is a DIFFERENT capability from every/timeout/cwd:
        it replaces WHAT the job runs, the same thing ``POST /wakes`` grants,
        so it never spawns directly either — it raises a ``wakes-set-command``
        card (202 pending), gated on ``wakes:create`` (checked here, in
        addition to the route's own ``wakes:mutate``, since whether the
        stricter tier applies depends on the body). every/timeout/cwd ALONE
        stay the existing synchronous ``awrise set`` under ``wakes:mutate`` —
        those change WHEN/WHERE a job runs, not what it runs, the same
        capability enable/disable/run already spend.
        """
        if body.command is not None:
            _require_wakes_create(principal)
            via = _wake_validate_update_command(name, body, principal)
            return _wake_raise_card("wakes-set-command", {
                "name": name, "command": body.command,
                "every": body.every or "", "cwd": body.cwd or "",
                "timeout": str(body.timeout) if body.timeout else "",
                "requested_by": via,
            }, action="set", name=name)

        argv, via = _wake_prepare_update(name, body, principal)
        exit_code, stdout_tail, stderr_tail, duration = _wake_exec(argv, "set")
        updated_fields = [field for field, value in (
            ("every", body.every), ("timeout", body.timeout), ("cwd", body.cwd),
        ) if value is not None]
        return {
            "ok": True, "name": name, "action": "set", "exit_code": exit_code,
            "via": via, "argv": argv, "note": body.note or "",
            "updated_fields": updated_fields,
            "stdout_tail": stdout_tail, "stderr_tail": stderr_tail,
            "duration_s": duration,
        }

    @app.post("/wakes/{name}/enable", dependencies=[Depends(auth)])
    def enable_wake(
        name: str,
        body: Optional[WakeMutate] = None,
        principal: Principal = Depends(require_entitlement("wakes:mutate")),
    ) -> dict[str, Any]:
        return _wake_sync(name, "enable", principal, body)

    @app.post("/wakes/{name}/disable", dependencies=[Depends(auth)])
    def disable_wake(
        name: str,
        body: Optional[WakeMutate] = None,
        principal: Principal = Depends(require_entitlement("wakes:mutate")),
    ) -> dict[str, Any]:
        return _wake_sync(name, "disable", principal, body)

    def _wake_spawn(name: str, argv: list[str]) -> dict[str, Any]:
        """Start ``awrise run`` detached from the request, reaped by a thread.

        stdout/stderr go to temp FILES (never PIPE — an unattended child must
        not block on a full pipe). The reaper waits for the child, collects the
        tails, unlinks the files and frees the per-name slot; the slot is held
        until the CHILD exits, not until the request returns.
        """
        import subprocess
        import tempfile

        out_f = tempfile.NamedTemporaryFile(prefix="awrise-out-", suffix=".log", delete=False)
        err_f = tempfile.NamedTemporaryFile(prefix="awrise-err-", suffix=".log", delete=False)
        holder: dict[str, Any] = {
            "pid": None, "exit_code": None, "stdout_tail": "", "stderr_tail": "",
            "done": threading.Event(),
        }

        def _cleanup() -> None:
            for handle in (out_f, err_f):
                try:
                    handle.close()
                except OSError:
                    continue
                try:
                    os.unlink(handle.name)
                except OSError:
                    continue

        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=out_f, stderr=err_f, cwd=None,
            )
        except OSError:
            _cleanup()
            raise
        holder["pid"] = proc.pid
        with _RUNNING_LOCK:
            _RUNNING[name] = proc.pid

        def _reap() -> None:
            try:
                holder["exit_code"] = proc.wait()
                holder["stdout_tail"] = _wake_file_tail(out_f)
                holder["stderr_tail"] = _wake_file_tail(err_f)
            finally:
                _cleanup()
                with _RUNNING_LOCK:
                    if _RUNNING.get(name) == proc.pid:
                        _RUNNING.pop(name, None)
                holder["done"].set()

        threading.Thread(target=_reap, name=f"awrise-reap-{name}", daemon=True).start()
        return holder

    @app.post("/wakes/{name}/run", dependencies=[Depends(auth)])
    async def run_wake(
        name: str,
        body: Optional[WakeMutate] = None,
        wait_s: float = Query(default=WAKE_RUN_WAIT_DEFAULT_S),
        principal: Principal = Depends(require_entitlement("wakes:mutate")),
    ) -> dict[str, Any]:
        """Fire one wake now. Waits up to ``wait_s`` (0..120) WITHOUT killing.

        200/502 with the exit code when the child finished inside the window;
        202 with the pid when it is still running (awrise writes the ``finished``
        row itself — read the outcome from ``GET /wakes/{name}``); 409 when this
        daemon already holds a live child for that name.
        """
        from fastapi.responses import JSONResponse

        argv, via = _wake_prepare(name, "run", principal, body)
        wait = min(max(float(wait_s), 0.0), WAKE_RUN_WAIT_MAX_S)
        with _RUNNING_LOCK:
            live = _RUNNING.get(name)
            if live is not None:
                raise HTTPException(
                    status_code=409, detail={"error": "already running", "pid": live},
                )
            _RUNNING[name] = 0  # reserve the slot until Popen hands back a pid
        try:
            holder = _wake_spawn(name, argv)
        except OSError as exc:
            with _RUNNING_LOCK:
                if _RUNNING.get(name) == 0:
                    _RUNNING.pop(name, None)
            raise HTTPException(
                status_code=502,
                detail={"error": f"awrise run could not start: {exc}", "exit_code": None,
                        "stderr_tail": ""},
            ) from exc
        except Exception:
            with _RUNNING_LOCK:
                if _RUNNING.get(name) == 0:
                    _RUNNING.pop(name, None)
            raise
        started = time.monotonic()
        deadline = started + wait
        done: threading.Event = holder["done"]
        while not done.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.25)
        if not done.is_set():
            return JSONResponse(status_code=202, content={
                "ok": True, "name": name, "action": "run", "running": True,
                "pid": holder["pid"], "exit_code": None, "via": via, "argv": argv,
                "note": getattr(body, "note", "") or "",
                "outcome": f"GET /wakes/{name} .recent",
            })
        exit_code = holder["exit_code"]
        if exit_code != 0:
            raise HTTPException(
                status_code=502,
                detail={"error": f"awrise run exited {exit_code}", "exit_code": exit_code,
                        "stderr_tail": holder["stderr_tail"]},
            )
        return {
            "ok": True, "name": name, "action": "run", "running": False,
            "pid": holder["pid"], "exit_code": exit_code, "via": via, "argv": argv,
            "note": getattr(body, "note", "") or "",
            "stdout_tail": holder["stdout_tail"], "stderr_tail": holder["stderr_tail"],
            "duration_s": round(time.monotonic() - started, 3),
        }

    @app.post("/sessions/{session_id}/resize", dependencies=[Depends(auth)])
    def resize(session_id: str, body: ResizeInput) -> dict[str, Any]:
        try:
            return {"resized": mgr.resize(session_id, body.rows, body.cols)}
        except ManagerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/sessions/{session_id}/interrupt", dependencies=[Depends(auth)])
    def interrupt(session_id: str) -> dict[str, Any]:
        try:
            done = bool(mgr.interrupt(session_id))
            out: dict[str, Any] = {"interrupted": done}
            if not done:
                # A bare false reads as "wrong id". Say which of the three it was.
                session = mgr.get_session(session_id)
                info = session.info()
                out.update(interrupt_refusal(str(info.get("state") or ""),
                                             str(info.get("transport") or "")))
                # A session that TRIED and failed knows why better than the transport.
                note = str(getattr(session, "interrupt_note", "") or "")
                if note:
                    out["reason"] = note
            return out
        except ManagerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/sessions/{session_id}", dependencies=[Depends(auth)])
    def stop_session(session_id: str) -> dict[str, Any]:
        try:
            return mgr.stop(session_id)
        except ManagerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/sessions/{session_id}/events")
    def events(
        session_id: str, request: Request,
        since: int = Query(default=0, ge=0),
        after: Optional[int] = Query(default=None, ge=0),
        limit: int = Query(default=0, ge=0, le=1000),
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        """THE positional read of a harness session log: ``?after=<seq>&limit=N``.

        Oldest first; ``next_after`` is the cursor for the next page and ``more`` says one
        is waiting. ``since`` is the older spelling of ``after``. Without ``limit`` a live
        session answers everything after the cursor (the pre-existing shape). A session
        the daemon no longer holds (restarted, reaped) is read from its ``events.jsonl``
        -- OWNER ONLY, the same rule as ``/transcript``, because the log carries
        whatever the owner typed into it.
        """
        cursor = since if after is None else after
        held = True
        try:
            mgr.get_session(session_id)
        except ManagerError:
            held = False
        if not held and not _speaks_as_owner(principal, request):
            raise HTTPException(
                status_code=403,
                detail=f"principal {principal.id!r} may not read a dormant session log",
            )
        reader = getattr(mgr, "read_events", None)
        if reader is None:
            raise HTTPException(status_code=404, detail=f"no such session: {session_id}")
        try:
            return reader(session_id, after=cursor, limit=limit)
        except ManagerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/sessions/{session_id}/wake")
    def wake_session(
        session_id: str, request: Request,
        body: Optional[WakeSessionBody] = None,
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        """Re-spawn a dead harness session from its own ``events.jsonl``. Idempotent.

        A live session answers ``woken: false`` untouched. A dead one comes back under
        the same id with its seq continuing and the log tail as resume context. OWNER
        ONLY: it starts a coding agent AND hands it the log, which is both the
        ``POST /sessions`` power and the ``/transcript`` read.
        """
        if not _speaks_as_owner(principal, request):
            raise HTTPException(
                status_code=403,
                detail=f"principal {principal.id!r} may not wake a session",
            )
        tail = max(0, min(int((body.tail if body else 200)), 2000))
        try:
            return mgr.wake(session_id, tail=tail)
        except ManagerError as exc:
            detail = str(exc)
            code = 404 if detail.startswith("no such session") else 400
            raise HTTPException(status_code=code, detail=detail) from exc

    @app.get("/sessions/{session_id}/stream", dependencies=[Depends(auth)])
    async def stream(session_id: str, since: int = Query(default=0)):
        """Server-sent events. Resumable via ``?since=`` after a reconnect."""
        try:
            session = mgr.get_session(session_id)
        except ManagerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        async def gen():
            cursor = since
            idle_ticks = 0
            while True:
                batch = session.events_since(cursor)
                if batch:
                    idle_ticks = 0
                    for event in batch:
                        cursor = event["seq"]
                        yield f"event: {event['kind']}\ndata: {json.dumps(event)}\n\n"
                        if event["kind"] == "session.exited":
                            return
                else:
                    idle_ticks += 1
                    # A comment frame keeps proxies (and Cloudflare, on the
                    # tunnel path) from closing an idle stream. Without it a
                    # long model turn looks like a dead connection.
                    if idle_ticks % 20 == 0:
                        yield ": keepalive\n\n"
                await asyncio.sleep(0.15)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ── rooms: the AitherAeon spine ─────────────────────────────────────────
    #
    # A session is one agent doing one thing; a room is where several of them are
    # visible together, every event filed under one of the six pillars. Producers
    # POST here from anywhere on the host -- Claude Code hooks, adk agent loops,
    # the kernel tick, a genesis SSE shim -- and every client reads one stream.

    rooms = default_registry()
    # Every spoken room event becomes its actor's memory (character_recall.py). Constructs
    # in microseconds; the lib import and the embedder run on its own worker thread, so
    # this line costs the boot path nothing.
    character_recall = register_character_recall(rooms)

    # Producers that must not block (Claude Code hooks run synchronously inside the
    # owner's session) append to a spool file instead of POSTing. Tailing it is
    # blocking file I/O, so it lives on its own thread — a blocking call on
    # the event loop is not "slow", it is an outage for every concurrent request.
    tailer = default_tailer()
    tailer.start()

    # Claude Code tabs reach the room by TAILING THE TRANSCRIPTS THEY ALREADY WRITE —
    # measured at zero cost to the session, versus ~224ms of interpreter startup per
    # tool call for the hook equivalent. It also covers sessions that were already
    # running before any of this existed, which a hook can never do.
    bridge = default_bridge()
    bridge.start()

    # SteerDispatcher (U15): the one listener that turns an ADDRESSED event (``to``)
    # into a delivered mailbox. Registered here, beside the tailer and the bridge, so
    # it covers every room created LATER too (``RoomRegistry.add_listener`` applies to
    # rooms not yet constructed) and the two producers above that never touch HTTP at
    # all — a dispatcher wired only into the ``/events`` route would miss both of them.
    # Constructed exactly ONCE per process: ``register()`` is idempotent per-callable
    # via ``Room.add_listener``, but two SEPARATE ``SteerDispatcher`` instances do not
    # share their delivered-event LRU, so registering a second one would double-deliver
    # every addressed event despite that guard.
    def _thread_subscriptions_or_none() -> Any:
        """The pass-through table, or None (feature off) when its file cannot open.

        A daemon that cannot open the subscription DB must still dispatch addressed
        events, so a failure here is one stderr line, never a failed startup.
        """
        try:
            return default_thread_subscriptions()
        except Exception as exc:  # sqlite/permissions -- degrade, never block boot
            sys.stderr.write(f"[daemon] thread subscriptions off: {exc}\n")
            return None

    def _list_unified_sessions_for_dispatch() -> list[dict[str, Any]]:
        """Real backing for the dispatcher's target resolver -- same source
        ``GET /sessions/unified`` reads. A resolver that raises must not crash dispatch
        of every OTHER target in the same event; ``steer_dispatch`` already wraps this
        call in try/except for that reason, so this stays a thin, honest passthrough.
        """
        from adk.harnesses.session_directory import default_directory

        unified = default_directory().list_sessions_sync(mgr.list_sessions())
        # pid / transcript_path / origin feed the owner-steer console tier: it types
        # only into a DISCOVERED tab whose turn has ended, and re-reads the pid from a
        # fresh listing immediately before typing (steer_dispatch, ruling 2026-09-28).
        rows = [{"id": s.id, "title": s.title, "pid": s.pid,
                 "transcript_path": s.transcript_path, "origin": s.origin}
                for s in unified]
        # A daemon-owned claude-tty is known to every OTHER surface by the id the
        # PROGRAM carries -- its --session-id, which is the transcript's name, the desk
        # stage's slot key and the room actor its bridge emits under -- and the
        # directory folds that discovered row INTO the daemon row. So the program id
        # must resolve here as well, or a steer from the desk is refused as "unknown
        # actor" for the very pty this tier was built to reach (measured 2026-09-19).
        for s in unified:
            alias = str((s.extras or {}).get("harness_session_id") or "")
            if alias and alias != s.id:
                rows.append({"id": alias, "title": s.title, "pid": s.pid,
                             "transcript_path": s.transcript_path, "origin": s.origin})
        return rows

    def _send_managed_input_for_dispatch(session_id: str, text: str) -> bool:
        """Real backing for the dispatcher's tier-1 (managed pty) delivery.

        Measured to miss almost always (``steer_dispatch``'s own docstring: every
        interactive Claude Code tab on this box today is ``origin=discovered``, never
        daemon-spawned) -- kept as a real tier so a caller that DID spawn its target
        through THIS daemon still gets immediate delivery instead of a queued one.
        """
        try:
            session = mgr.get_session(session_id)
        except ManagerError:
            session = _managed_session_by_harness_id(session_id)
            if session is None:
                return False
        # submit(), never send(): on a pty, send() leaves the text unsubmitted in the
        # input box while the receipt claims "the agent has it now" (2026-09-19).
        return bool(session.submit(text))

    def _managed_session_by_harness_id(harness_session_id: str):
        """A managed session addressed by the id the PROGRAM knows (claude-tty's
        --session-id, which is also the room actor id its transcript bridge emits under),
        not the daemon's own row id. Both must resolve, or a steer addressed to a tab by
        the id every other surface shows for it misses the pty it is sitting in."""
        wanted = str(harness_session_id or "")
        if not wanted:
            return None
        for info in mgr.list_sessions():
            if str(info.get("harness_session_id") or "") == wanted:
                try:
                    return mgr.get_session(str(info.get("id") or ""))
                except ManagerError:
                    return None
        return None

    def _console_deliver_for_owner_steer(pid: int, text: str, proc_start: int) -> tuple[bool, str]:
        """The console tier for an owner-steer event (steer_dispatch decides WHEN).

        Runs ``owner_steer type-draft`` in a CHILD process: it FreeConsole()s the caller
        to attach to the target's console, and the daemon must not lose its own. The
        child re-proves the process (creation time == ``proc_start``, a claude/node
        image) immediately before AttachConsole and types WITHOUT a submit key. Still
        behind the owner's console-typing opt-in (``console_input_enabled``). ``text``
        is already one sanitised line; it travels on stdin, never argv.
        """
        import subprocess

        request = json.dumps({"pid": int(pid), "proc_start": int(proc_start), "text": text})
        try:
            done = subprocess.run(  # noqa: S603 - fixed argv; the text is on stdin
                [sys.executable, "-m", "adk.harnesses.owner_steer", "type-draft"],
                # json.dumps is ASCII-only both ways, so the child's stdin codec cannot
                # mangle the owner's words.
                input=request, capture_output=True, text=True, timeout=20,
                encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            ok, why = json.loads((done.stdout or "").strip().splitlines()[-1])
            return bool(ok), str(why)
        except Exception as exc:  # noqa: BLE001 - a console miss falls back to the mailbox
            return False, f"console child failed: {type(exc).__name__}"

    def _tier1_opt_in_for_dispatch(session_id: str) -> bool:
        """Did this managed session opt in to PEER input on its pty at spawn?

        Resolves the same two ways ``_send_managed_input_for_dispatch`` does (the
        daemon's row id AND the program's ``harness_session_id``), because a target the
        pty tier can reach by one id must answer the opt-in question by that same id.
        Unknown id or a ``ManagerError`` is False: an unresolvable target did not opt in.
        """
        try:
            session = mgr.get_session(session_id)
        except ManagerError:
            session = _managed_session_by_harness_id(session_id)
            if session is None:
                return False
        return bool(getattr(session.config, "allow_peer_input", False))

    def _spawn_thread_worker(request: Any) -> Optional[str]:
        """Start one worker for a thread the router took ownership of.

        Uses the SAME ``SessionConfig`` -> ``mgr.create`` core ``POST /sessions`` uses,
        so a router-spawned worker is an ordinary managed session: visible in
        ``/sessions``, attachable, stoppable, and charged against the same session cap.
        It also applies the route's ENTITLEMENT and reasoning-DOCTRINE pre-flight. It
        does not re-run the route's connector/roster/skill checks because it derives
        none of those from a request: it asks for no connector, names no agent and
        renders no skill. The harness comes from the daemon's own env, and the router
        acts as the owner (the triggering event must carry the owner-plan stamp), so
        the entitlement is judged against OWNER_PRINCIPAL -- a harness this box is not
        licensed for is refused instead of silently spawned. Degrades to ``None``
        (thread_router logs it and publishes a receipt) rather than raising into a room
        listener.
        """
        harness = os.environ.get("AITHER_THREAD_ROUTER_HARNESS", "claude")
        try:
            spec = get_harness(harness)
        except Exception:  # an unknown harness is refused by mgr.create below anyway
            spec = None
        needed = getattr(spec, "requires_entitlement", "") if spec else ""
        if needed and not OWNER_PRINCIPAL.has(needed):
            sys.stderr.write(
                f"[daemon] thread router refuses harness {harness!r}: the owner "
                f"principal lacks entitlement {needed!r}\n"
            )
            return None
        # An explicit tool profile, validated the way an environment is allowed to be:
        # empty = today's behaviour, and anything outside the allowlist (above all
        # bypassPermissions) refuses the spawn rather than widening it.
        permission_mode = thread_router_permission_mode()
        if permission_mode is None:
            return None
        try:
            config = thread_router_session_config(
                request, harness=harness, permission_mode=permission_mode)
            return mgr.create(config).id
        except Exception as exc:  # noqa: BLE001 - a failed spawn is reported, never raised
            sys.stderr.write(
                f"[daemon] thread router spawn failed: {type(exc).__name__}: {exc}\n"
            )
            return None

    def _thread_router_int(name: str, default: int) -> int:
        try:
            return max(1, int(os.environ.get(name, "") or default))
        except ValueError:
            return default

    def _thread_router_mentions() -> tuple[str, ...]:
        """The tokens that address the router, from a comma-separated env var."""
        raw = os.environ.get("AITHER_THREAD_ROUTER_MENTIONS", "").strip()
        if not raw:
            return DEFAULT_MENTION_TOKENS
        tokens = tuple(t.strip() for t in raw.split(",") if t.strip())
        return tokens or DEFAULT_MENTION_TOKENS

    thread_subscriptions = _thread_subscriptions_or_none()
    swarm_registry = SwarmSlotRegistry()
    steer_dispatcher = register_steer_dispatcher(
        rooms,
        list_unified_sessions=_list_unified_sessions_for_dispatch,
        send_managed_input=_send_managed_input_for_dispatch,
        tier1_opt_in=_tier1_opt_in_for_dispatch,
        console_deliver=_console_deliver_for_owner_steer,
        # The gateway's owner-assertion PUBLIC key, read ONCE here -- never per request,
        # and never from the principals registry an agent tab can write.
        owner_verifier=load_owner_verifier(),
        # Subscription pass-through: follow-ups on a thread a session subscribed to
        # (GitHub PR, Discord thread, mail chain) reach its mailbox with no router turn.
        thread_subscriptions=thread_subscriptions,
        swarm_registry=swarm_registry,
        wake_session_fn=mgr.wake,
    )

    # ThreadRouter (the SLOW path): the one listener that decides who handles the FIRST
    # event on a thread nobody owns yet, by spawning a worker and subscribing it. DEFAULT
    # OFF (AITHER_THREAD_ROUTER=1 flips it) because this is the only listener that spends
    # compute: a restart must not quietly start spawning sessions before the owner has
    # decided it should. Enable it together with thread_subscriptions -- without the
    # table there is no way to check ownership or subscribe the worker.
    # The tool profile every router-spawned worker runs under. Empty = today's
    # behaviour (the harness's own default). An invalid value -- bypassPermissions
    # included -- refuses the router at startup; ``thread_router_permission_mode``
    # prints why, and the line below makes the consequence explicit.
    thread_router = None
    work_items = None
    if os.environ.get("AITHER_WORK_ITEMS", "0") == "1":
        # The durable work-item log is its own switch: an operator may want the record
        # without the router spending compute, and vice versa. A malformed policy is
        # refused at startup, never guessed at.
        if _work_items_mod is None:
            sys.stderr.write(
                "[daemon] work items unavailable: optional modules missing ("
                f"{WORK_ITEMS_IMPORT_ERROR or 'unknown import error'})\n")
        else:
            try:
                work_items = _work_items_mod.default_work_items()
                work_policy = _work_items_mod.policy_from_env()
            except Exception as exc:  # noqa: BLE001 - a bad policy must not half-start
                sys.stderr.write(
                    "[daemon] work items not started: invalid policy "
                    f"({type(exc).__name__}: {exc})\n")
                work_items = None
            else:
                app.state.work_items = work_items
                app.state.work_item_policy = work_policy
    if os.environ.get("AITHER_THREAD_ROUTER", "0") == "1":
        if register_thread_router is None:
            sys.stderr.write(
                "[daemon] thread router unavailable: optional modules missing ("
                f"{THREAD_ROUTER_IMPORT_ERROR or 'unknown import error'})\n"
            )
        elif thread_subscriptions is not None:
            # Judged ONLY when the router is actually being started: a stale value in a
            # shell must not log a refusal for a feature the operator never enabled.
            router_permission_mode = thread_router_permission_mode()
            if router_permission_mode is None:
                sys.stderr.write(
                    "[daemon] thread router not started: invalid "
                    "AITHER_THREAD_ROUTER_PERMISSION_MODE\n"
                )
            else:
                admission = None
                on_routed = None
                if work_items is not None:
                    admission, on_routed = _work_item_hooks(work_items, work_policy)
                thread_router = register_thread_router(
                    rooms,
                    # ORDERING IS LOAD-BEARING: the router subscribes the worker it
                    # spawns, so the dispatcher MUST be registered first. Reversed, the
                    # dispatcher's pass-through would see the brand-new subscriber on
                    # the same event and deliver the triggering text twice. register()
                    # refuses that order.
                    must_follow=steer_dispatcher,
                    thread_subscriptions=thread_subscriptions,
                    spawn=_spawn_thread_worker,
                    list_sessions=lambda: mgr.list_sessions(),
                    mention_tokens=_thread_router_mentions(),
                    max_workers=_thread_router_int("AITHER_THREAD_ROUTER_MAX_WORKERS", 4),
                    # A stranger must not be able to spawn compute: off unless the owner
                    # opts in.
                    allow_unstamped=(
                        os.environ.get("AITHER_THREAD_ROUTER_ALLOW_UNSTAMPED", "0")
                        == "1"),
                    admission=admission,
                    on_routed=on_routed,
                    swarm_registry=swarm_registry,
                )
    app.state.thread_router = thread_router

    @app.get("/work-items", dependencies=[Depends(auth)])
    def list_work_items(needs_person: bool = False, limit: int = 50) -> dict:
        """Open work items, person-stage first when asked.

        The panel's first question is "does anything need me now?"; the second is "what
        is the system doing?". ``needs_person=true`` answers only the first. ``enabled``
        is false when ``AITHER_WORK_ITEMS`` is off, so a caller can tell "nothing needs
        you" from "nothing is recorded".
        """
        if work_items is None:
            return {"enabled": False, "items": []}
        items = work_items.needs_person() if needs_person else work_items.open_items()
        capped = max(1, min(int(limit), 200))
        return {"enabled": True, "items": [_work_item_view(item) for item in items[:capped]]}


    # Cockpit autopilot: opt-in (OFF by default) per-session auto-steer. It reads the
    # same rows /sessions/unified serves and steers only through the managed-pty submit
    # above, so it can reach nothing the daemon does not own. Stall ALERTS are a
    # separate read-only watcher's job; this only continues finished turns.
    from adk.harnesses.autopilot import AutopilotWatch

    autopilot_watch = AutopilotWatch(
        list_rows=_unified_rows, submit=_send_managed_input_for_dispatch,
    )
    app.state.autopilot_watch = autopilot_watch
    if os.environ.get("AITHER_AUTOPILOT_WATCH", "1") != "0":
        autopilot_watch.start()

    @app.get("/sessions/{session_id}/autopilot", dependencies=[Depends(auth)])
    def get_autopilot(session_id: str) -> dict[str, Any]:
        return autopilot_watch.autopilot.get(session_id)

    @app.post("/sessions/{session_id}/autopilot")
    def put_autopilot(
        session_id: str, body: AutopilotConfig,
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        """Opt one managed session in to (or out of) auto-steer.

        OWNER only: autopilot types into a pty on a timer, which is exactly the
        power ``_peer_input_text`` withholds from a non-owner bearer. And only a
        session THIS daemon owns -- a discovered tab has no pty to submit to.
        Disabling an unknown id is allowed (it clears a stale entry).
        """
        if principal.plan != "owner":
            raise HTTPException(
                status_code=403,
                detail=f"principal {principal.id!r} may not configure autopilot",
            )
        try:
            mgr.get_session(session_id)
        except ManagerError as exc:
            if body.enabled:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            return autopilot_watch.autopilot.configure(
                session_id, enabled=body.enabled, text=body.text,
                max_steers=body.max_steers, min_interval_s=body.min_interval_s,
                by=principal.id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # The ambient context well. Background-computed so a draw is O(1) — an agent that
    # pays 2s of discovery before its first useful thought pays it on every turn.
    well = default_well(session_lister=mgr.list_sessions)
    well.start()

    @app.get("/character-recall/status", dependencies=[Depends(auth)])
    def character_recall_status() -> dict[str, Any]:
        """Read-only status for the character-recall listener: available/booting/off,
        counts (seen, utterances, indexed, unembedded, dropped), the party manifest it
        resolves personas through. A quiet room and a dead hook must not look alike."""
        return character_recall.status()

    @app.get("/well", dependencies=[Depends(auth)])
    def draw_well(
        cwd: str = Query(default=""),
        actor: str = Query(default=""),
        render: bool = Query(default=False),
    ) -> dict[str, Any]:
        """Draw the ambient snapshot. Never rebuilds inline.

        ``?render=1`` also returns the tagged-section form that
        ``AitherGraph.context_for`` emits, so a caller can paste it straight into a
        system prompt without knowing this endpoint's JSON shape.
        """
        snapshot = well.draw(cwd=cwd, actor=actor)
        if render:
            snapshot["rendered"] = well.render_context(cwd=cwd, actor=actor)
        return snapshot


    # ── desk: the owner's Desk bridge, reachable from inside the fleet ───────
    #
    # The desk bridge binds 127.0.0.1 on the Windows host and must keep doing so
    # (an agent command channel on the LAN is a worse trade than the gap it
    # closes). This daemon runs on that same host, already listens where every
    # container can reach it, and already checks the same bearer -- so it is the
    # natural bridge, and the desk grows no new exposure.
    #
    # Measured 2026-09-08, from the aitheros-mcpgateway container:
    #   host.docker.internal:8362   OPEN        <- this daemon
    #   host.docker.internal:47931  REFUSED     <- the desk, loopback-only
    #
    # ALLOWLISTED, never generic. An open forwarder on an authenticated daemon
    # would convert one bearer into reach over every service on the desk host's
    # loopback, which is a larger hole than the one being closed.

    # This daemon runs ON the desk's host, so it reads the port awdesk actually
    # bound rather than the constant: %APPDATA%\Desk\bridge-port.txt said 49031 on
    # 2026-11-07 while every caller knocked on the dead 47931. Resolved per CALL,
    # not cached here: awdesk's launcher writes that file and both start at logon
    # with no ordering, so a value read at import can be the previous boot's port.
    desk_surfaces = ("overlay", "app")

    def _desk_call(method: str, path: str, body: Any = None,
                   timeout: float = 60.0) -> dict[str, Any]:
        """One hop to the desk bridge, carrying this daemon's own bearer.

        Never raises: a desk that is not running is a NORMAL state (the owner
        closed it), and a 502 traceback would read as the daemon being broken.
        """
        import urllib.error  # noqa: PLC0415
        import urllib.request  # noqa: PLC0415

        desk_base = get_bridge_url()
        url = f"{desk_base}{path}"
        data = None
        headers = {"accept": "application/json"}
        tok = resolve_token()
        if tok:
            headers["authorization"] = f"Bearer {tok}"
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["content-type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                raw = resp.read().decode("utf-8", "replace")
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            status = exc.code
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "status": 0,
                "error": (
                    f"awdesk unreachable at {desk_base} ({type(exc).__name__}). The "
                    f"Desk app runs on the owner's Windows session; this daemon "
                    f"reaches it over loopback, so a failure here means Desk is not "
                    f"running -- not that the fleet lost a route."
                ),
            }
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {"raw": raw[:2000]}
        if isinstance(payload, dict):
            payload.setdefault("ok", 200 <= status < 300)
            payload["status"] = status
            return payload
        return {"ok": 200 <= status < 300, "status": status, "result": payload}

    @app.get("/desk/fleet/status", dependencies=[Depends(auth)])
    def desk_fleet_status() -> dict[str, Any]:
        """The desk's fleet verdict -- containers, masks, VRAM holders, doors."""
        return _desk_call("GET", "/fleet/status")

    @app.post("/desk/command", dependencies=[Depends(auth)])
    def desk_command(body: dict[str, Any]) -> dict[str, Any]:
        """Hand the desk a sentence, the way the Command window does."""
        text = str((body or {}).get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="text is required")
        return _desk_call("POST", "/command", {"text": text})

    @app.get("/desk/desktop/status", dependencies=[Depends(auth)])
    def desk_desktop_status() -> dict[str, Any]:
        """Which desktop surfaces are open (overlay, AitherDesktop app)."""
        return _desk_call("GET", "/desktop/status")

    @app.post("/desk/desktop/{surface}", dependencies=[Depends(auth)])
    def desk_desktop_open(surface: str) -> dict[str, Any]:
        """Raise one desktop surface. The segment is VALIDATED, not forwarded."""
        if surface not in desk_surfaces:
            raise HTTPException(
                status_code=404,
                detail=f"unknown desktop surface {surface!r}; "
                       f"expected one of {list(desk_surfaces)}",
            )
        return _desk_call("POST", f"/desktop/{surface}")

    # The rest of what the gateway's awdesk_* tools ask the desk (2026-11-09). The
    # fleet cannot reach the desk itself: awdesk binds 127.0.0.1 only, and from
    # a podman container host.docker.internal reaches 0.0.0.0 listeners like this
    # daemon's but REFUSES the desk's (measured from aitheros-mcpgateway: :8362
    # 200, :47931 and :49031 refused). So the gateway goes through these routes,
    # holding a bearer scoped to /desk (mint_scoped_token), never the root one.
    #: desk fleet action -> seconds the desk may take (fleet-control.cjs TIMEOUT_MS).
    #: A segment outside this table is never forwarded.
    desk_fleet_actions = {
        "gpu-sleep": 300.0, "gpu-wake": 300.0, "inference-status": 300.0,
        "inference-on": 3960.0, "inference-dgx": 2460.0, "inference-off": 2460.0,
    }

    @app.get("/desk/commands", dependencies=[Depends(auth)])
    def desk_commands() -> dict[str, Any]:
        """The desk's command palette rows (the tray and Ctrl+K list)."""
        return _desk_call("GET", "/commands", timeout=15.0)

    @app.post("/desk/commands/run", dependencies=[Depends(auth)])
    def desk_commands_run(body: dict[str, Any]) -> dict[str, Any]:
        """Run ONE palette row by id. Only ``id`` and ``arg`` are forwarded."""
        cid = str((body or {}).get("id") or "").strip()
        if not cid:
            raise HTTPException(status_code=400, detail="id is required")
        out: dict[str, Any] = {"id": cid}
        arg = (body or {}).get("arg")
        if arg not in (None, ""):
            out["arg"] = str(arg)
        return _desk_call("POST", "/commands/run", out, timeout=15.0)

    @app.post("/desk/fleet/{action}", dependencies=[Depends(auth)])
    def desk_fleet_action(action: str) -> dict[str, Any]:
        """One desk fleet verb (GPU sleep/wake, inference modes). VALIDATED."""
        limit = desk_fleet_actions.get(action)
        if limit is None:
            raise HTTPException(
                status_code=404,
                detail=f"unknown desk fleet action {action!r}; "
                       f"expected one of {sorted(desk_fleet_actions)}",
            )
        return _desk_call("POST", f"/fleet/{action}", timeout=limit)

    @app.get("/rooms", dependencies=[Depends(auth)])
    def list_rooms() -> dict[str, Any]:
        return {
            "rooms": rooms.list_rooms(),
            "producers": {"spool": tailer.stats(), "transcripts": bridge.stats()},
        }

    @app.post("/rooms", dependencies=[Depends(auth)])
    def create_room(body: CreateRoom) -> dict[str, Any]:
        try:
            return rooms.get_or_create(body.id, title=body.title).info()
        except RoomError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/rooms/{room_id}", dependencies=[Depends(auth)])
    def room_info(room_id: str) -> dict[str, Any]:
        try:
            room = rooms.get(room_id)
        except RoomError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if room is None:
            raise HTTPException(status_code=404, detail=f"no room {room_id!r}")
        return room.info()

    @app.post("/events")
    def publish_event(
        body: PublishEvent,
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        """Ingest one event. The room is created on first use, so a producer never
        has to know whether it is first -- a 404 here would make startup ordering a
        thing every producer had to get right.

        The ``Principal`` ``auth`` resolved is BOUND here and handed to the room as
        the event's ``auth`` stamp (out-of-band: ``Room._normalise`` builds it from
        this argument only and drops any ``auth`` the payload carried). This covers
        the HTTP producers only, and that is the correct scope: the spool tailer and
        the transcript bridge started above feed this same room via ``Room.publish``
        directly, get NO stamp, and therefore fail closed out of the steer
        dispatcher's tier 1 -- they are agent producers, and the mailbox is where an
        unvouched producer's words belong.
        """
        try:
            room = rooms.get_or_create(body.room)
            stamped = room.publish(
                body.model_dump(), auth=(principal.id, principal.plan)
            )
        except RoomError as exc:
            # 400 with the reason, never a silent accept. A producer sending a bad
            # envelope must learn it now, not by noticing an empty lane next week.
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # ``to`` echoed back is the NORMALISED list ``Room._normalise`` produced (deduped,
        # self-address and empty-list both already refused/collapsed) — never the raw
        # ``body.to``, which could still contain the producer's pre-dedup order. ``dispatch``
        # tells the caller, from the envelope alone, whether this event was addressed at
        # all (the dispatcher registered above ran synchronously inside ``room.publish()``
        # by the time this line executes; its aggregate outcome is ``GET /steer/dispatch``,
        # not repeated here per-event).
        to = stamped.get("to") or []
        return {
            "ok": True,
            "seq": stamped["seq"],
            "pillar": stamped["pillar"],
            "to": to,
            "dispatch": {"addressed": bool(to), "targets": len(to)},
        }

    @app.get("/steer/dispatch", dependencies=[Depends(auth)])
    def steer_dispatch_status() -> dict[str, Any]:
        """Read-only status for the addressed-event dispatcher registered at startup.

        Same auth convention as every other substantive GET in this file (``/harnesses``,
        ``/profiles``, ``/agents``) -- there is no existing PUBLIC read-route precedent
        for something this operationally sensitive (delivery targets, recent addressees),
        so this stays behind the bearer rather than joining ``/health``.
        """
        return steer_dispatcher.status()

    # ── contextual voice & session router (shared across awdesk/awsh/awconnect) ──
    from adk.harnesses.voice_router import (
        VoiceSessionRouter as _VoiceSessionRouter,
        microscheduler_intent_classifier as _voice_llm_classifier,
    )

    def _voice_list_decisions() -> list[dict[str, Any]]:
        from adk.decisions.store import get_store

        return [c.to_dict() for c in get_store().list(status="open")]

    def _voice_send_input(sid: str, text: str) -> dict[str, Any]:
        sess = mgr.get_session(sid)
        if not sess.submit(text):
            raise RuntimeError(f"session {sess.state} cannot accept input")
        return {"ok": True, "turn": sess.turn, "seq": sess.last_seq}

    def _voice_send_message(row: dict[str, Any], text: str, authority: str, sender: str) -> dict[str, Any]:
        from adk.harnesses.session_verbs import deliver_message

        written = deliver_message(row, text, authority=authority, sender=sender)
        if written is None:
            raise RuntimeError("could not write steering mailbox file")
        return {"ok": True, "file": written.name, "delivered_at": "next-prompt"}

    def _voice_focus(row: dict[str, Any]) -> dict[str, Any]:
        from adk.harnesses.session_verbs import focus_session

        return focus_session(row)

    def _voice_interrupt(sid: str) -> dict[str, Any]:
        sess = mgr.get_session(sid)
        ok = sess.interrupt()
        return {"ok": bool(ok), "session_id": sid}

    def _voice_create_session(spec: dict[str, Any]) -> dict[str, Any]:
        harness_id = str(spec.get("harness") or "claude")
        refusal = local_model_refusal(harness_id)
        if refusal:
            raise RuntimeError(refusal)
        cfg = SessionConfig(
            harness=harness_id,
            cwd=str(spec.get("cwd") or ""),
            initial_prompt=str(spec.get("prompt") or ""),
            spawned_by="voice-router",
        )
        sess = mgr.create(cfg)
        info = sess.info() if hasattr(sess, "info") else {"id": sess.id}
        return dict(info)

    def _voice_answer_decision(card_id: str, choice: str, note: str, via: str) -> dict[str, Any]:
        from adk.decisions.store import get_store

        store = get_store()
        card = store.answer(card_id, choice, note=note, via=via, deliver=False)
        delivered = store.deliver_answer(card)
        return {"decision": card.to_dict(), "delivered_to_session": bool(delivered)}

    # ── shared persona-to-device placement engine (used by voice_router & /personas/*) ──
    from adk.harnesses.persona_placement import PersonaDevicePlacer as _PersonaDevicePlacer

    persona_placer = _PersonaDevicePlacer()

    def _voice_persona_status() -> dict[str, Any]:
        return persona_placer.status()

    def _voice_persona_rebalance() -> dict[str, Any]:
        try:
            from adk.harnesses.mesh_discovery import (
                default_persona_workloads as _default_persona_workloads,
                discover_mesh_devices as _discover_mesh_devices,
            )
        except ImportError:
            snap = persona_placer.status()
            assigned = snap.get("assignments") or {}
            return {
                "ok": True,
                "plan": {
                    "assignments": assigned,
                    "migrations": [],
                    "kept": sorted(assigned.keys()),
                    "unassigned": snap.get("unassigned") or {},
                },
                "status": snap,
            }
        devices = _discover_mesh_devices()
        personas = _default_persona_workloads()
        plan = persona_placer.rebalance(personas, devices)
        return {
            "ok": True,
            "plan": plan.to_dict(),
            "devices": [d.to_dict() for d in devices],
            "status": persona_placer.status(devices),
        }

    def _voice_os_control(utterance: str, ctx: dict[str, Any]) -> Optional[dict[str, Any]]:
        import urllib.request as _urlreq

        sup_url = (os.environ.get("AITHER_OS_CONTROL_URL") or "").strip().rstrip("/")
        tier = str(
            (ctx or {}).get("os_tier")
            or (ctx or {}).get("tier")
            or os.environ.get("AITHER_OS_TIER", "aitheros")
        )
        sid = str((ctx or {}).get("session_id") or "voice")
        if sup_url:
            try:
                from lib.core.os_control_bridge import (
                    parse_os_control_utterance as _parse_os_utt,
                )
                from lib.core.os_control_bridge import (
                    verify_supervisor_readback as _verify_sup_rb,
                )
            except ImportError:
                _parse_os_utt = None
                _verify_sup_rb = None
            parsed_spec = _parse_os_utt(utterance) if _parse_os_utt is not None else None
            if _parse_os_utt is not None and parsed_spec is None:
                return None
            try:
                body_b = json.dumps(
                    {"utterance": utterance, "tier": tier, "session_id": sid}
                ).encode("utf-8")
                req_c = _urlreq.Request(
                    f"{sup_url}/os/control",
                    data=body_b,
                    headers={"Content-Type": "application/json", "Accept": "application/json"},
                    method="POST",
                )
                with _urlreq.urlopen(req_c, timeout=1.2) as r_c:
                    ctrl_doc = json.loads(r_c.read().decode("utf-8", "replace"))
                _state_req = _urlreq.Request(
                    f"{sup_url}/os/state", headers={"Accept": "application/json"}
                )
                with _urlreq.urlopen(_state_req, timeout=1.2) as r_s:
                    state_doc = json.loads(r_s.read().decode("utf-8", "replace"))
                if isinstance(ctrl_doc, dict) and ctrl_doc.get("matched", True):
                    ctrl_ok = bool(ctrl_doc.get("ok", True))
                    if _verify_sup_rb is not None and parsed_spec is not None:
                        rb_ok = bool(ctrl_ok and _verify_sup_rb(parsed_spec, state_doc, tier=tier))
                    else:
                        rb_ok = bool(ctrl_ok and isinstance(state_doc, dict))
                    return {
                        "schema": "aither.os_control.v1",
                        "ok": rb_ok,
                        "applied": rb_ok,
                        "reason": (
                            ""
                            if rb_ok
                            else (
                                "read_back_mismatch"
                                if ctrl_ok
                                else str(ctrl_doc.get("reason") or "supervisor_error")
                            )
                        ),
                        "verified_state": state_doc if isinstance(state_doc, dict) else {},
                        "read_back_match": rb_ok,
                        "receipt_id": str(ctrl_doc.get("receipt_id") or ""),
                        "control_id": str(
                            ctrl_doc.get("control_id")
                            or (parsed_spec or {}).get("control_id")
                            or ""
                        ),
                        "spoken_reply": (
                            str(
                                ctrl_doc.get("spoken_reply")
                                or ctrl_doc.get("summary")
                                or "Applied."
                            )
                            if rb_ok
                            else "OS control did not verify on read-back."
                        ),
                        "transport": "supervisor_http",
                    }
            except Exception as exc:
                logger.debug("Supervisor HTTP OS control fallback: %s", exc)
        try:
            from lib.core.os_control_bridge import dispatch_utterance as _bridge_dispatch
            return _bridge_dispatch(utterance, tier=tier, session_id=sid)
        except ImportError:
            return None

    voice_router = _VoiceSessionRouter(
        list_sessions=_unified_rows,
        list_decisions=_voice_list_decisions,
        send_input=_voice_send_input,
        send_message=_voice_send_message,
        focus_session_fn=_voice_focus,
        interrupt_session_fn=_voice_interrupt,
        create_session_fn=_voice_create_session,
        answer_decision_fn=_voice_answer_decision,
        persona_status_fn=_voice_persona_status,
        persona_rebalance_fn=_voice_persona_rebalance,
        os_control_fn=_voice_os_control,
        llm_classifier=_voice_llm_classifier,
    )

    @app.get("/voice/active-target", dependencies=[Depends(auth)])
    def get_voice_active_target() -> dict[str, Any]:
        """The currently pinned cross-surface voice session target, or null."""
        return {"active_target": voice_router.targets.get()}

    @app.post("/voice/active-target", dependencies=[Depends(auth)])
    def set_voice_active_target(body: ActiveTargetBody) -> dict[str, Any]:
        """Pin or clear the active voice session target shared by awdesk, awsh, and awconnect."""
        if body.clear or not (body.session_id or "").strip():
            voice_router.targets.clear()
            return {"ok": True, "active_target": None}
        sid = body.session_id.strip()
        row = next((r for r in _unified_rows() if str(r.get("id") or "") == sid), None)
        target = voice_router.targets.set(
            sid,
            title=body.title or str((row or {}).get("title") or sid[:12]),
            harness=body.harness or str((row or {}).get("harness") or ""),
            cwd=body.cwd or str((row or {}).get("cwd") or ""),
            surface=body.surface or "ui",
        )
        return {"ok": True, "active_target": target}

    @app.post("/voice/route")
    def voice_route_endpoint(
        body: VoiceRouteRequest,
        request: Request,
        principal: Principal = Depends(auth),
    ) -> dict[str, Any]:
        """Route one voice/natural-language utterance across all unified sessions & decisions.

        Authority comes strictly from the authenticated principal (never from the body):
        only the local owner (or verified owner over the link) may steer, interrupt, or
        spawn coding sessions; paired browser extensions can query live status, switch
        focus metadata, and answer non-owner-only decision cards.
        """
        authority = "owner" if _speaks_as_owner(principal, request) else "scoped"
        client_host = (request.client.host if request.client else "") or ""
        can_focus = principal.plan == "owner" and client_host in LOCAL_CLIENT_HOSTS
        return voice_router.route(
            body.text,
            surface=body.surface or "voice",
            capture=body.capture or "push-to-talk",
            speaker_verified=bool(body.speaker_verified),
            media_playing=bool(body.media_playing),
            authority=authority,
            sender=str(principal.id),
            can_focus_local=can_focus,
            context=body.context,
        )

    @app.post("/voice/os-control", dependencies=[Depends(auth)])
    async def voice_os_control_endpoint(request: Request) -> dict[str, Any]:
        """Direct `aither.os_control.v1` voice/text OS control apply + immediate read-back."""
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"invalid JSON body: {exc}") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="body must be a JSON object")
        tier = str(
            body.get("tier")
            or body.get("os_tier")
            or os.environ.get("AITHER_OS_TIER", "aitheros")
        )
        sid = str(body.get("session_id") or "voice")
        utterance = str(body.get("utterance") or body.get("text") or "").strip()
        if utterance:
            res = _voice_os_control(utterance, {"os_tier": tier, "session_id": sid})
            if res is None:
                return {
                    "schema": "aither.os_control.v1",
                    "ok": False,
                    "matched": False,
                    "applied": False,
                    "read_back_match": False,
                    "reason": "unmatched_utterance",
                }
            return res
        control_id = str(body.get("control_id") or "").strip()
        if not control_id:
            raise HTTPException(status_code=400, detail="utterance or control_id is required")
        try:
            from lib.core.os_control_bridge import dispatch_os_control
            return dispatch_os_control(
                {
                    "control_id": control_id,
                    "domain": str(body.get("domain") or control_id.split(".")[0]),
                    "action": str(body.get("action") or ""),
                    "params": body.get("params") if isinstance(body.get("params"), dict) else {},
                },
                tier=tier,
                session_id=sid,
            )
        except ImportError as exc:
            raise HTTPException(
                status_code=503, detail=f"os_control_bridge unavailable: {exc}"
            ) from exc

    @app.get("/voice/os-control/state", dependencies=[Depends(auth)])
    def voice_os_control_state_endpoint() -> dict[str, Any]:
        """Read current persisted OS control state."""
        try:
            from lib.core.os_control_bridge import get_os_control_state
            return {"schema": "aither.os_control.v1", "state": get_os_control_state()}
        except ImportError:
            return {"schema": "aither.os_control.v1", "state": {}}

    # ── local auth: browser sign-in via device flow ──────────────────────────────
    # The daemon is a loopback service reachable ONLY from the local machine.
    # Browser can initiate device-code flow here, and daemon relays to portal.
    # Portal mints the session after the user approves; daemon never mints anything.
    #
    # 🚨 The PEER ADDRESS is the gate here, not the Host header.
    #
    # This daemon binds 0.0.0.0 on purpose (DEFAULT_BIND_HOST above: genesis reaches
    # the harness across the WSL2 podman network), so these routes are exposed to
    # every host on that network, over plaintext HTTP. A Host-header check does NOT
    # contain them: `curl -H "Host: 127.0.0.1:8362" http://<lan-ip>:8362/auth/link`
    # satisfies it trivially. Only a BROWSER is bound by Host/Origin; an attacker
    # with a socket is not. That left the bearer -- sent in cleartext on that same
    # network -- as the sole protection, which is one sniffed request away from an
    # attacker initiating a device flow the user then unknowingly approves.
    #
    # A TCP source address cannot be forged the way a header can (a spoofed SYN
    # never completes the handshake), so the connection's peer is the real signal.
    # Host stays as a second, cheaper check: defence-in-depth, never the decision.
    _loopback_peers = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})

    def _validate_localhost_origin(request: Request, host: str = Header(default="")) -> None:
        """Reject anything whose TCP peer is not this machine's loopback."""
        peer = getattr(getattr(request, "client", None), "host", None)
        # Fail CLOSED: an unknown peer (no client info) is refused, never allowed.
        if peer not in _loopback_peers:
            raise HTTPException(
                status_code=403,
                detail="this endpoint is reachable from loopback only",
            )
        if not host:
            raise HTTPException(status_code=400, detail="missing Host header")
        # Resolve expected listening port from:
        # 1) explicit create_app(..., port=...) argument (e.g. from serve(port=...))
        # 2) real ASGI listening socket in request.scope["server"] (e.g. uvicorn on ephemeral port)
        # 3) module DEFAULT_PORT fallback (for TestClient server=("testserver", 80))
        scope = getattr(request, "scope", None)
        server = scope.get("server") if isinstance(scope, dict) else None
        if configured_port is not None:
            expected_port = configured_port
        elif (
            isinstance(server, (tuple, list))
            and len(server) >= 2
            and isinstance(server[1], int)
            and server[1] > 0
            and server[0] != "testserver"
        ):
            expected_port = server[1]
        else:
            expected_port = DEFAULT_PORT
        # Accept 127.0.0.1:PORT, localhost:PORT, and [::1]:PORT
        allowed_hosts = (
            f"127.0.0.1:{expected_port}",
            f"localhost:{expected_port}",
            f"[::1]:{expected_port}",
        )
        if host.strip().lower() not in allowed_hosts:
            raise HTTPException(
                status_code=403,
                detail=f"Host header {host} not allowed. "
                f"This endpoint is only reachable from localhost.",
            )

    @app.post("/auth/link", dependencies=[Depends(auth), Depends(_validate_localhost_origin)])
    async def link_device_code(host: str = Header(default="")) -> LinkDeviceCodeResponse:
        """Initiate device-code flow by calling portal's /auth/device/code.

        The daemon does NOT mint credentials. It only relays portal's response
        and tracks the device_code in memory for the /auth/link/status polling endpoint.
        """
        try:
            import httpx
        except ImportError:
            raise HTTPException(
                status_code=503,
                detail="httpx required for device flow (pip install httpx)",
            ) from None

        portal_url = "https://api.aitherium.com"
        portal_endpoint = f"{portal_url}/auth/device/code"

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.post(portal_endpoint)
                if not res.is_success:
                    raise HTTPException(
                        status_code=503,
                        detail=f"portal device flow failed: {res.status_code}",
                    )
                data = res.json()
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=503, detail=f"portal unreachable: {exc}"
            ) from exc

        device_code = data.get("device_code", "")
        expires_in = data.get("expires_in", 600)

        if not device_code:
            raise HTTPException(
                status_code=503, detail="portal returned no device_code"
            )

        # Track this device code in memory with expiration.
        expires_at = time.time() + expires_in
        _device_flow_state.set(device_code, "pending", expires_at)

        return LinkDeviceCodeResponse(
            user_code=data.get("user_code", ""),
            device_code=device_code,
            verification_uri=data.get("verification_uri", ""),
            expires_in=expires_in,
        )

    @app.get(
        "/auth/link/status/{device_code}",
        dependencies=[Depends(auth), Depends(_validate_localhost_origin)],
    )
    async def link_status(
        device_code: str, host: str = Header(default="")
    ) -> LinkStatusResponse:
        """Poll device-code approval status.

        Returns current state from memory (updated asynchronously by background polling).
        If status is 'pending', browser should retry after a short delay.
        """
        try:
            import httpx
        except ImportError:
            raise HTTPException(
                status_code=503,
                detail="httpx required for device flow (pip install httpx)",
            ) from None

        # Check cached state first
        cached = _device_flow_state.get(device_code)
        if cached and cached["status"] != "pending":
            return LinkStatusResponse(
                status=cached["status"], expires_at=cached["expires_at"]
            )

        # Poll portal for current status (may have changed since last check)
        portal_url = "https://api.aitherium.com"
        portal_endpoint = f"{portal_url}/auth/device/token"

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.post(
                    portal_endpoint,
                    json={"device_code": device_code},
                )
                if res.status_code == 200:
                    # Approved
                    _device_flow_state.set(device_code, "approved", time.time() + 600)
                    return LinkStatusResponse(
                        status="approved", expires_at=time.time() + 600
                    )
                elif res.status_code == 400:
                    # Check the error to determine if expired/denied
                    error_data = res.json() if res.text else {}
                    error_code = error_data.get("error", "")
                    if error_code == "expired_token":
                        _device_flow_state.set(device_code, "expired", time.time())
                        return LinkStatusResponse(status="expired", expires_at=time.time())
                    elif error_code == "access_denied":
                        _device_flow_state.set(device_code, "denied", time.time())
                        return LinkStatusResponse(status="denied", expires_at=time.time())
                    else:
                        # Still pending
                        return LinkStatusResponse(
                            status="pending", expires_at=time.time() + 600
                        )
                else:
                    # Unexpected response; return as pending
                    return LinkStatusResponse(
                        status="pending", expires_at=time.time() + 600
                    )
        except httpx.RequestError:
            # Portal unreachable; return current cached state or pending
            if cached:
                return LinkStatusResponse(
                    status=cached["status"], expires_at=cached["expires_at"]
                )
            return LinkStatusResponse(status="pending", expires_at=time.time() + 600)

    @app.get("/rooms/{room_id}/events", dependencies=[Depends(auth)])
    def room_events(
        room_id: str,
        since: int = Query(default=0),
        limit: int = Query(default=0),
    ) -> dict[str, Any]:
        try:
            room = rooms.get(room_id)
        except RoomError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if room is None:
            raise HTTPException(status_code=404, detail=f"no room {room_id!r}")
        return {
            "events": room.events_since(since, limit),
            "last_seq": room.last_seq,
            "pillars": room.pillar_counts(),
        }

    @app.get("/rooms/{room_id}/stream", dependencies=[Depends(auth)])
    async def room_stream(
        room_id: str,
        since: int = Query(default=0),
        pillar: str = Query(default=""),
    ):
        """Server-sent events for a room. Resumable via ``?since=``.

        ``?pillar=reasoning`` filters to one lane. The filter is applied to the
        FAN-OUT only -- ``seq`` still advances over every event, so a filtered client
        that reconnects with its last seq does not silently replay the whole room.
        """
        try:
            room = rooms.get_or_create(room_id)
        except RoomError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        wanted = {p.strip() for p in pillar.split(",") if p.strip()}

        async def gen():
            cursor = since
            idle_ticks = 0
            while True:
                batch = room.events_since(cursor)
                if batch:
                    idle_ticks = 0
                    for event in batch:
                        cursor = event["seq"]
                        if wanted and event.get("pillar") not in wanted:
                            continue
                        yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                else:
                    idle_ticks += 1
                    # Same reason as the session stream: an idle room must not look
                    # like a dead connection to a proxy on the tunnel path.
                    if idle_ticks % 20 == 0:
                        yield ": keepalive\n\n"
                await asyncio.sleep(0.15)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # The KV relay on this host, for the MCP gateway; owner-gated (adk.kvholder_mesh).
    from adk.harnesses.kvholder_routes import mount as mount_kvholder
    from adk.harnesses.posture_routes import mount as mount_posture

    owner_verifier = load_owner_verifier()
    mount_kvholder(app, auth, owner_verifier)
    # The host posture (shop / after / game / auto), for the gateway and the phone;
    # the set is owner-gated the same way (adk.harnesses.posture_routes).
    mount_posture(app, auth, owner_verifier)
    # Fleet model postures (awmodels status/plan/use), delegated from Genesis containers
    # so Genesis never needs raw host systemd/podman or Spark SSH keys.
    from adk.harnesses.model_posture_routes import mount as mount_model_postures

    mount_model_postures(app, auth)
    # The Windows desktop tools (adk.desktop.tools.DESKTOP_TOOLS), for the gateway's
    # mcp_desktop proxy; write-class tools act only with confirm=true.
    from adk.harnesses.desktop_routes import mount as mount_desktop

    mount_desktop(app, auth)

    # Create -> Plan -> Deploy: the same six-pillar engine Genesis runs, on this host.
    from adk.harnesses.create_routes import mount as mount_create

    mount_create(app, auth)

    # Automatic persona-to-device home placement across AitherMesh:
    # GET /personas/homes is read-only; POST /personas/assign & /personas/rebalance are owner-only.
    from adk.harnesses.persona_placement import mount as mount_persona_placement

    mount_persona_placement(app, auth, _require_owner, placer=persona_placer)

    # Live SwarmBoard bridge (/swarms/*) + local awsh harness worker delegation:
    # GET /swarms* & POST /swarms/{id}/steer use auth; launch/pause/control/delegate-harness are owner-only.
    from adk.harnesses.swarm_routes import mount as mount_swarms

    mount_swarms(
        app,
        auth,
        _require_owner,
        mgr=mgr,
        rooms=rooms,
        steer_dispatcher=steer_dispatcher,
        swarm_registry=swarm_registry,
    )

    # Remote Control status/off routes (M2: adk.harnesses.rc_routes):
    try:
        from adk.harnesses.rc_routes import mount as mount_rc

        mount_rc(app, auth, _require_owner)
    except ImportError:
        pass

    # Optional Plane-3 Ops mounts (guarded so missing sibling modules never brick :8362 boot):
    for _mod_name in (
        "adk.harnesses.host_hygiene",
        "adk.harnesses.blog_sync",
        "adk.harnesses.release_checkout",
        "adk.mesh_ssh",
        "adk.harnesses.nixmas_discord",
        "adk.harnesses.editorial_ops",
        "adk.harnesses.fleet_ops",
        "adk.harnesses.awdesk_sync_ops",
        "adk.harnesses.film_render_ops",
        "adk.harnesses.wm_fleet_predictor",
        "adk.harnesses.cognitive_stack_ops",
        "adk.harnesses.sre_ops",
    ):
        try:
            _ops_mod = __import__(_mod_name, fromlist=["mount"])
            _ops_mod.mount(app, auth, _require_owner)
        except ImportError as exc:
            logger.debug("Optional ops mount %s skipped: %s", _mod_name, exc)

    # ── Bounded reasoning/workspace solve (POST /solve) ─────────────────────
    @app.post("/solve", dependencies=[Depends(auth)])
    async def solve_endpoint(body: SolveRequest) -> dict[str, Any]:
        """Run a bounded ``adk solve`` task and return structured JSON (verdict/diff/trace)."""
        raw_cwd = (body.cwd or body.workspace_dir or "").strip()
        resolved_cwd = ""
        if raw_cwd:
            try:
                resolved_cwd = validate_cwd(raw_cwd)
            except ManagerError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            if not os.path.isdir(resolved_cwd):
                raise HTTPException(status_code=400, detail=f"cwd does not exist: {resolved_cwd}")
        return await run_in_threadpool(_execute_bounded_solve, body, resolved_cwd)

    # ── AitherOS Fusion proxy routes (/v1/fusion/* -> Aither Router :8150) ──
    # Proxies Fusion endpoints through the unified :8362 harness daemon so any
    # awsh / TUI / MCP client reaches Fusion over one bearer-authenticated surface
    # without leaking the harness daemon's own Authorization header upstream.
    async def _proxy_fusion(
        method: str,
        suffix: str,
        request: Request,
        body: Optional[dict[str, Any]] = None,
        timeout: float = 15.0,
    ) -> Any:
        import httpx
        from fastapi.responses import JSONResponse
        from adk._router_probe import alternate_router_scheme_url, should_retry_alternate_scheme

        base = _fusion_router_url()
        url = f"{base}/v1/fusion/{suffix.lstrip('/')}"
        fwd_headers: dict[str, str] = {}
        for hname in (
            "X-Aither-Tenant",
            "X-Aither-Workspace",
            "X-Awrouter-URL",
            "X-Aither-Router-URL",
            "X-Priority",
            "X-Caller-Priority",
        ):
            val = request.headers.get(hname)
            if val:
                fwd_headers[hname] = val
        params = dict(request.query_params) if request.query_params else None
        candidates: list[tuple[str, str]] = [(base, url)]
        alt_base = alternate_router_scheme_url(base)
        if alt_base:
            candidates.append((alt_base, f"{alt_base}/v1/fusion/{suffix.lstrip('/')}"))

        resp = None
        last_exc: Optional[Exception] = None
        for idx, (cand_base, cand_url) in enumerate(candidates):
            verify = _loopback_tls_verify(cand_url)
            try:
                async with httpx.AsyncClient(verify=verify, timeout=timeout, trust_env=False) as client:
                    resp = await client.request(
                        method,
                        cand_url,
                        json=body if body is not None else None,
                        params=params,
                        headers=fwd_headers,
                    )
                base = cand_base
                url = cand_url
                break
            except httpx.RequestError as exc:
                last_exc = exc
                if idx == 0 and len(candidates) > 1 and should_retry_alternate_scheme(cand_url, exc):
                    continue
                return JSONResponse(
                    status_code=502,
                    content={
                        "ok": False,
                        "error": f"fusion router unreachable at {cand_url}: {type(exc).__name__}: {exc}",
                        "router_url": cand_base,
                    },
                )
        if resp is None:
            return JSONResponse(
                status_code=502,
                content={
                    "ok": False,
                    "error": f"fusion router unreachable at {url}: {last_exc}",
                    "router_url": base,
                },
            )
        try:
            payload = resp.json()
        except ValueError:
            payload = {"ok": 200 <= resp.status_code < 300, "raw": resp.text[:2000]}
        return JSONResponse(status_code=resp.status_code, content=payload)

    @app.get("/v1/fusion/presets", dependencies=[Depends(auth)])
    async def fusion_presets_proxy(request: Request) -> Any:
        return await _proxy_fusion("GET", "presets", request, timeout=10.0)

    @app.get("/v1/fusion/policy", dependencies=[Depends(auth)])
    async def fusion_policy_get_proxy(request: Request) -> Any:
        return await _proxy_fusion("GET", "policy", request, timeout=10.0)

    @app.put("/v1/fusion/policy", dependencies=[Depends(auth)])
    async def fusion_policy_put_proxy(request: Request) -> Any:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"invalid JSON body: {exc}") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="body must be a JSON object")
        return await _proxy_fusion("PUT", "policy", request, body=body, timeout=15.0)

    @app.get("/v1/fusion/usage", dependencies=[Depends(auth)])
    async def fusion_usage_proxy(request: Request) -> Any:
        return await _proxy_fusion("GET", "usage", request, timeout=10.0)

    @app.get("/v1/fusion/microsec/status", dependencies=[Depends(auth)])
    async def fusion_microsec_status_proxy(request: Request) -> Any:
        resp = await _proxy_fusion("GET", "microsec/status", request, timeout=6.0)
        if getattr(resp, "status_code", 500) < 400:
            return resp
        from adk.cognitive_stack import probe_cognitive_stack, probe_edge_microswarms
        stack = probe_cognitive_stack(include_live_planes=False)
        bricks = stack.get("bricks") or {}
        edge = await asyncio.to_thread(probe_edge_microswarms, timeout_s=0.6)
        return {
            "ok": True,
            "via": "local-fallback",
            "microsec": bricks.get("microsec") or {},
            "awneuron": bricks.get("awneuron") or {},
            "edge_swarms": edge,
        }

    @app.post("/v1/fusion/microsec/triage", dependencies=[Depends(auth)])
    async def fusion_microsec_triage_proxy(request: Request) -> Any:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"invalid JSON body: {exc}") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="body must be a JSON object")
        resp = await _proxy_fusion("POST", "microsec/triage", request, body=body, timeout=10.0)
        if getattr(resp, "status_code", 500) < 400:
            return resp
        payload = str(body.get("payload") or body.get("command") or "")
        from adk.cognitive_stack import run_edge_swarm_triage, run_microsec_triage
        if body.get("edge_offload"):
            return await asyncio.to_thread(
                run_edge_swarm_triage, payload, swarm=str(body.get("swarm") or "swarm10k")
            )
        return run_microsec_triage(payload)

    @app.get("/v1/quota/summary", dependencies=[Depends(auth)])
    async def daemon_quota_summary(request: Request) -> dict[str, Any]:
        """Unified usage & quota summary combining local Fusion and Genesis/Router."""
        from adk.cli import _fusion_local_usage

        tid = str(request.headers.get("x-aither-tenant") or "tnt_default").strip() or "tnt_default"
        wid = str(request.headers.get("x-aither-workspace") or "ws_default").strip() or "ws_default"
        fusion_data: dict[str, Any] = _fusion_local_usage(tid, wid)
        try:
            f_resp = await _proxy_fusion("GET", "usage", request, timeout=3.0)
            if getattr(f_resp, "status_code", 500) == 200:
                parsed = json.loads(f_resp.body.decode("utf-8", "replace"))
                if isinstance(parsed, dict):
                    fusion_data = parsed
        except Exception as exc:
            logger.debug("Fusion usage proxy unavailable: %s", exc)

        genesis_quota: dict[str, Any] = {}
        genesis_url = (os.environ.get("AITHER_GENESIS_URL") or "").strip().rstrip("/")
        if genesis_url:
            try:
                import httpx

                verify = _loopback_tls_verify(genesis_url)
                async with httpx.AsyncClient(
                    verify=verify, timeout=2.0, trust_env=False
                ) as client:
                    gr = await client.get(f"{genesis_url}/v1/quota/summary")
                    if gr.status_code == 200:
                        gd = gr.json()
                        if isinstance(gd, dict):
                            genesis_quota = gd
            except Exception as exc:
                logger.debug("Genesis quota summary unavailable: %s", exc)
        return {
            "ok": True,
            "tenant_id": tid,
            "workspace_id": wid,
            "fusion": fusion_data,
            "genesis": genesis_quota,
        }

    @app.post("/v1/fusion/run", dependencies=[Depends(auth)])
    async def fusion_run_proxy(request: Request) -> Any:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"invalid JSON body: {exc}") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="body must be a JSON object")
        budget_s = float(body.get("budget_seconds") or 600.0)
        run_timeout = max(120.0, min(budget_s + 60.0, 1200.0))
        return await _proxy_fusion("POST", "run", request, body=body, timeout=run_timeout)

    # ── Code graph query surface (POST /codegraph/query, GET /codegraph/info) ──
    @app.get("/codegraph/info", dependencies=[Depends(auth)])
    async def harness_codegraph_info() -> dict[str, Any]:
        import importlib.util

        info: dict[str, Any] = {"root": None, "warm": False, "reason": "no code graph bound"}
        try:
            from adk import codegraph_routes

            info = await codegraph_routes.codegraph_info()
        except Exception as exc:  # noqa: BLE001
            info["reason"] = f"codegraph_routes unavailable: {type(exc).__name__}"
        info["awgraph_installed"] = bool(importlib.util.find_spec("awgraph"))
        return info

    @app.post("/codegraph/query", dependencies=[Depends(auth)])
    async def harness_codegraph_query(body: CodegraphQueryRequest) -> Any:
        """Query the semantic/AST/call graph via ``adk.codegraph_routes`` or ``awgraph``."""
        import importlib.util
        import subprocess as _subprocess

        from fastapi.responses import JSONResponse

        q = (body.q or body.query or "").strip()
        if not q:
            raise HTTPException(status_code=400, detail="empty_query")
        k_raw = body.limit if body.limit is not None else body.k
        k = max(1, min(int(k_raw or 10), 50))
        raw_root = (body.root or body.cwd or "").strip()
        effective_root = ""
        if raw_root:
            try:
                effective_root = validate_cwd(raw_root)
            except ManagerError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            if not os.path.isdir(effective_root):
                raise HTTPException(status_code=400, detail=f"root does not exist: {effective_root}")
        else:
            effective_root = os.getcwd()
        mode = (body.mode or "query").strip().lower()
        if mode not in ("query", "callers", "calls"):
            raise HTTPException(
                status_code=400,
                detail=f"invalid mode {mode!r}; expected one of query, callers, calls",
            )
        hints = (body.hints or "").strip()
        q_full = f"{q} {hints}".strip() if hints else q

        # Tier 1: warm in-process graph via adk.codegraph_routes (query mode only).
        if mode == "query":
            try:
                from adk import codegraph_routes

                res = await codegraph_routes.codegraph_query(
                    {"q": q_full, "k": k, "root": raw_root}
                )
                if isinstance(res, dict):
                    hits = res.get("hits") or []
                    return {"ok": True, "count": len(hits), **res}
                if isinstance(res, JSONResponse):
                    try:
                        parsed = json.loads(bytes(res.body).decode("utf-8", "replace"))
                    except ValueError:
                        parsed = {}
                    # Fall through to awgraph only when no in-process graph is bound.
                    if not (res.status_code == 503 and parsed.get("error") == "no_graph"):
                        return res
            except Exception as exc:  # noqa: BLE001
                logging.getLogger("adk.harnesses.daemon").debug(
                    "codegraph_routes delegation fell through: %s", exc
                )

        # Tier 2: host-shared awgraph daemon (e.g. adk serve :9001) — never duplicates index RAM.
        if mode == "query" and importlib.util.find_spec("awgraph"):
            try:
                from awgraph import shared as _awg_shared

                rows = await run_in_threadpool(_awg_shared.query, effective_root, q_full, k)
                if isinstance(rows, _awg_shared.Deferred):
                    return JSONResponse(
                        status_code=503,
                        content={"ok": False, "error": "deferred", "deferred": True, "reason": rows.reason},
                    )
                if isinstance(rows, list):
                    return {
                        "ok": True,
                        "hits": rows,
                        "count": len(rows),
                        "source": "awgraph-shared",
                        "root": effective_root,
                    }
            except Exception as exc:  # noqa: BLE001
                logging.getLogger("adk.harnesses.daemon").debug("awgraph.shared query failed: %s", exc)

        # Tier 3: awgraph CLI subprocess (supports query, callers, calls).
        if importlib.util.find_spec("awgraph"):
            argv = [sys.executable, "-m", "awgraph.cli", mode, q]
            if mode == "query":
                argv += ["-k", str(k), "--local"]
                if hints:
                    argv += ["--hints", hints]
            argv += ["--path", effective_root, "--json"]

            def _run_awgraph() -> Any:
                return _subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    stdin=_subprocess.DEVNULL,
                    creationflags=getattr(_subprocess, "CREATE_NO_WINDOW", 0),
                )

            try:
                proc = await run_in_threadpool(_run_awgraph)
            except _subprocess.TimeoutExpired:
                return JSONResponse(
                    status_code=504,
                    content={"ok": False, "error": "timeout", "detail": "awgraph query timed out (30s)"},
                )
            stdout = (proc.stdout or "").strip()
            stderr = (proc.stderr or "").strip()
            if proc.returncode == 0 and stdout:
                try:
                    data = json.loads(stdout)
                except ValueError:
                    data = None
                if isinstance(data, list):
                    return {
                        "ok": True,
                        "hits": data,
                        "count": len(data),
                        "mode": mode,
                        "source": "awgraph-cli",
                        "root": effective_root,
                    }
                if isinstance(data, dict):
                    hits = data.get("hits") if isinstance(data.get("hits"), list) else data.get("results") or []
                    return {
                        "ok": True,
                        "hits": hits,
                        "count": len(hits),
                        "mode": mode,
                        "source": "awgraph-cli",
                        "root": effective_root,
                        **data,
                    }
            return JSONResponse(
                status_code=503 if proc.returncode == 2 else 502,
                content={
                    "ok": False,
                    "error": "awgraph_failed",
                    "exit_code": proc.returncode,
                    "detail": (stderr or stdout)[:500],
                    "root": effective_root,
                },
            )

        return JSONResponse(
            status_code=503,
            content={
                "ok": False,
                "error": "no_graph",
                "detail": "codegraph unavailable (install awgraph or start adk serve)",
            },
        )

    # ── Shared Virtual Phone Twin UI & awdesk :47931 proxy + WS stream ──
    from adk.harnesses.phone_routes import mount_phone_routes as _mount_phone_routes

    _mount_phone_routes(
        app,
        api_prefix="/desk/phone",
        include_ui=True,
        require_auth=True,
        resolve_principal=resolve_principal,
        bearer=bearer,
        allowed_origins_fn=allowed_origins,
        get_bridge_url_fn=get_bridge_url,
    )

    # ── Live Browser/Desktop Context Bus & Shared Interactive Web Shell (/shell) ──
    from adk.harnesses.context_bus import (
        mount_context_and_shell_routes as _mount_context_and_shell_routes,
    )

    _mount_context_and_shell_routes(
        app,
        mgr=mgr,
        require_auth=True,
        resolve_principal=resolve_principal,
        bearer=bearer,
        allowed_origins_fn=allowed_origins,
        get_bridge_url_fn=get_bridge_url,
    )

    # Fix OpenAPI schema generation (P2-9): several sub-route modules use
    # `from __future__ import annotations` and annotate `-> JSONResponse` /
    # `-> StreamingResponse` while importing the response class inside the route
    # registration function, leaving Pydantic with an unresolved ForwardRef that
    # breaks GET /openapi.json with HTTP 500. Clear response_field for those raw
    # Starlette/FastAPI response return types so /openapi.json always succeeds.
    from fastapi.routing import APIRoute as _APIRoute

    _raw_response_names = frozenset({
        "JSONResponse", "StreamingResponse", "PlainTextResponse",
        "HTMLResponse", "Response", "RedirectResponse", "FileResponse",
    })
    for _route in app.routes:
        if not isinstance(_route, _APIRoute):
            continue
        _ep = getattr(_route, "endpoint", None)
        _ret = getattr(_ep, "__annotations__", {}).get("return")
        if isinstance(_ret, str) and _ret.strip() in _raw_response_names:
            _route.response_model = None
            _route.response_field = None
            _route.secure_cloned_response_field = None

    return app


def serve(host: str = "", port: int = 0, token: str = "") -> int:
    """Run the daemon. Prints the token location, never the token itself."""
    try:
        import uvicorn
    except ImportError:
        sys.stderr.write("uvicorn is required: pip install uvicorn fastapi\n")
        return 2

    session_err = check_windows_session_zero()
    if session_err:
        sys.stderr.write(f"[harness] {session_err}\n")
        return 2

    # Detached daemon + Windows Terminal as default terminal = every console
    # child (git, nvidia-smi) opens a tab. Install before anything spawns.
    from adk.harnesses._win_no_console import install as _hide_child_consoles

    _hide_child_consoles()
    bind_host = host or _default_bind_host()
    bind_port, port_note = resolve_windows_bind_port(port)
    if port_note:
        sys.stderr.write(f"[harness] {port_note}\n")
    hub_port = _resolve_hub_port()
    os.environ.setdefault("AW_HUB_PORT", str(hub_port))
    os.environ.setdefault("AW_HUB_HOME", str(Path.home() / ".aither" / "aw-hub"))
    app = create_app(token=token, port=bind_port)
    # A background thread owns every session-directory rebuild, so no request
    # (list, stream, health) ever waits on transcript I/O. Started here and not
    # in create_app so an embedded or test app keeps the inline behaviour.
    from adk.harnesses.session_directory import default_directory

    default_directory().start_refresher(default_manager().list_sessions)
    sys.stderr.write(
        f"AitherShell harness daemon on http://{bind_host}:{bind_port}\n"
        f"  token: {TOKEN_PATH} (or $AITHER_HARNESS_TOKEN)\n"
        f"  cors : {', '.join(allowed_origins())}\n"
    )
    # Opt-in (AITHER_AUTOLINK=1): sign in via the owner's phone and hold the
    # reverse link from HERE, so no terminal and no second supervisor are needed.
    from adk.autolink import start_autolink

    if _is_offline():
        # An offline box never dials a portal, whatever AITHER_AUTOLINK says.
        sys.stderr.write("  autolink: off (AITHER_OFFLINE)\n")
    elif start_autolink(f"http://127.0.0.1:{bind_port}"):
        sys.stderr.write("  autolink: on (sessions reachable at api.aitherium.com/code)\n")
    # One client reset during AcceptEx otherwise closes the listener for good
    # (the process lives on, deaf, and the starter never restarts it).
    from adk.harnesses._win_accept import install as _keep_listening

    _keep_listening()
    # A scheduled-task launch starts below-normal with LOW I/O and memory priority,
    # and every terminal and git child inherits it (proc_priority.py, measured 15 s+
    # for a 0.8 s git status). This daemon serves the person at the keyboard.
    from adk.harnesses.proc_priority import normalize_process_priority

    try:
        logging.getLogger("adk.harnesses.daemon").info(
            "process priority normalized: %s", normalize_process_priority())
    except Exception as exc:  # noqa: BLE001 - best effort; never block startup
        logging.getLogger("adk.harnesses.daemon").warning(
            "could not normalize process priority: %s", exc)
    # Restart onto newly installed code when no daemon-owned session is live
    # (measured 2026-10-02: a day on a deleted snapshot, /agents 500 behind a green
    # /health). A session that is still open holds the restart; /health says so.
    from adk import self_update

    def _no_live_session() -> bool:
        live = {"starting", "ready", "busy", "idle"}
        return not any(str(s.get("state", "")) in live for s in default_manager().list_sessions())

    # A secret already in the vault closes its own credential card: every 5 min,
    # names and lengths only (AITHER_CREDENTIAL_SWEEP=0 turns it off).
    from adk.decisions.secure_prompt import start_reconcile_sweep

    start_reconcile_sweep()
    # A high-urgency card that reached no real push surface on raise is re-pushed
    # here. This process serves the ONE store, so the sweep covers cards from ANY
    # raiser -- including a local `awask ask` that ran while this daemon was down.
    from adk.decisions.delivery import start_delivery_sweep

    start_delivery_sweep()
    # Continuously mirror spoke cards (including hook-raised cards) to the Hub
    # and pull answers made on Fairies / phone / other desktops back into this store.
    if not _is_offline():
        from adk.decisions.mesh_sync import start_mesh_sync_sweep

        start_mesh_sync_sweep()
    # Claude Code's http hooks fail OPEN when hookd is down (every guard silently
    # skipped), so this daemon keeps it up: one probe a minute, a start when it is deaf.
    from adk.harnesses import hookd

    def _keep_hookd() -> None:
        while True:
            try:
                hookd.ensure(hookd.PORT, 6)
            except Exception as exc:  # noqa: BLE001 - retried next minute
                logging.getLogger("adk.harnesses.daemon").warning("hookd ensure: %s", exc)
            time.sleep(60)

    if os.name == "nt" and os.environ.get("AITHER_HOOKD", "1") != "0":
        threading.Thread(target=_keep_hookd, name="hookd-keeper", daemon=True).start()
    self_update.start("harness-daemon", _no_live_session,
                      health_url=f"http://127.0.0.1:{bind_port}/health")
    uvicorn.run(app, host=bind_host, port=bind_port, log_level="warning")
    return 0


if __name__ == "__main__":
    # Without this, `python -m adk.harnesses.daemon` EXITS SILENTLY -- it
    # imports the module, defines serve(), and stops. Every recorded start of
    # this daemon has therefore been a `python -c "from ... import serve"`
    # incantation, which is why nothing supervises it and why it was found down
    # today. Bind 0.0.0.0 by default: the WSL socat bridge that publishes this
    # to containers dials the Windows host address, not loopback. "" defers to
    # DEFAULT_BIND_HOST, which is that 0.0.0.0 -- except on an AITHER_OFFLINE box,
    # where it is 127.0.0.1; a hardcoded default here would bypass that.
    import argparse as _argparse

    _ap = _argparse.ArgumentParser(prog="adk.harnesses.daemon",
                                   description="Run the AitherShell harness daemon.")
    _ap.add_argument("--host", default="")
    _ap.add_argument("--port", type=int, default=0)
    _args = _ap.parse_args()
    raise SystemExit(serve(host=_args.host, port=_args.port))

