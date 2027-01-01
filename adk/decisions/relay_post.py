"""Post decision cards to the relay as ONE structured message, and keep it current.

Every surface used to render its own copy of a card -- the card window, a DM, the
desk deck, the terminal -- and answering on one left the others asking a question
that was already settled. The relay is the one place the desk, the browser, a
phone and a terminal all read, so a card becomes a single ``decision_card``
message in the owner-only ``#decisions`` channel:

* **raise**  -- :func:`post_card` (called by ``notify``) sends the card. The relay
  stores it as one message whose options render as buttons; a reply in its
  thread or a button press is forwarded to the relay's daemon answer path --
  only when that daemon holds this very card (the relay checks; a card raised
  on another machine is shown there but answered on the machine that raised it).
* **close**  -- :func:`sync_card` (called by every store transition: answer,
  cancel, resolve, deadline) sends the new state, so the relay message flips to
  "Answered: ..." wherever it is open. The relay also polls for this itself, so a
  push lost to a closed laptop lid is repaired rather than permanent.

Constraints, same as the rest of this package:

* **stdlib only**, and it NEVER raises -- the card is durable before any of this
  runs, so a relay that is down costs a message, never a raise or an answer.
* **no secret in a card on the wire**: the payload is ``to_dict_safe()``, so a
  credential card's answer is the marker string and never a value; the relay
  additionally refuses to make a credential card answerable at all.
* **the bearer is the identity**: the same session bearer the ``awrelay`` CLI
  reads. A relay URL with no bearer is reported as skipped, never posted
  anonymously.
* **off under pytest** unless a test names the relay explicitly, because a
  developer's shell usually has ``AWRELAY_URL`` set and a test suite must never
  post into a real owner channel.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import ssl
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from adk.decisions.store import DecisionCard

#: What the relay calls this message.
MESSAGE_TYPE = "decision_card"

#: The relay route that creates or updates a card message (idempotent by id).
ROUTE = "/v1/decision-cards"

#: Explicit non-urllib User-Agent: Cloudflare answers Python's default urllib
#: User-Agent with HTTP 403 "error code: 1010" before reaching the relay origin.
logger = logging.getLogger(__name__)
RELAY_USER_AGENT = (
    os.getenv("AITHER_RELAY_USER_AGENT", "aither-relay/1.0").strip() or "aither-relay/1.0"
)

#: Default relay origin when a machine has Aither auth configured.
DEFAULT_RELAY_URL = "https://relay.aitherium.com/api/relay"

#: Default hub decisions API (AitherVeil -> Genesis -> owner hub harness daemon).
DEFAULT_HUB_URL = "https://app.aitherium.com/api/decisions"

#: Local-to-hub card id map file inside the decisions store directory.
MESH_LINKS_FILENAME = ".mesh-links.json"

#: Seconds a post may take. Short on purpose: it runs on the raise path.
TIMEOUT_SECONDS = float(os.getenv("AITHER_DECISIONS_ROOM_TIMEOUT", "4"))

#: Seconds a spoke->hub mirror post may take.
HUB_TIMEOUT_SECONDS = float(os.getenv("AITHER_DECISIONS_HUB_TIMEOUT", "6"))

#: Alias kept for backwards compatibility with callers importing USER_AGENT.
USER_AGENT = RELAY_USER_AGENT

_OFF = ("0", "false", "no", "off")

#: An opener: (urllib Request, timeout) -> (status, body text). Injectable for tests.
Opener = Callable[[urllib.request.Request, float], "tuple[int, str]"]


def _under_pytest() -> bool:
    return bool(os.getenv("PYTEST_CURRENT_TEST")) or "pytest" in sys.modules


def _relay_config_file() -> Path:
    return Path.home() / ".aither" / "relay.json"


def _auth_file() -> Path:
    explicit = os.getenv("AITHER_AUTH_FILE", "").strip()
    return Path(explicit).expanduser() if explicit else Path.home() / ".aither" / "auth.json"


def _normalize_relay_base(raw: str) -> str:
    base = (raw or "").strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    return base


def relay_url() -> str:
    """The relay origin, or "" when posting is off.

    ``AITHER_DECISIONS_ROOM_URL`` wins; otherwise ``AWRELAY_URL``, then
    ``~/.aither/relay.json``, then ``DEFAULT_RELAY_URL``.
    ``AITHER_DECISIONS_ROOM=0`` turns the channel off outright.
    """
    if os.getenv("AITHER_DECISIONS_ROOM", "").strip().lower() in _OFF:
        return ""
    explicit = os.getenv("AITHER_DECISIONS_ROOM_URL", "").strip()
    if explicit:
        return _normalize_relay_base(explicit)
    if _under_pytest():
        return ""
    env_url = os.getenv("AWRELAY_URL", "").strip()
    if env_url:
        return _normalize_relay_base(env_url)
    try:
        cfg = json.loads(_relay_config_file().read_text(encoding="utf-8"))
        if isinstance(cfg, dict) and str(cfg.get("url") or "").strip():
            return _normalize_relay_base(str(cfg["url"]))
    except (OSError, ValueError) as exc:
        logger.debug("relay config file unreadable: %s", exc)
    return DEFAULT_RELAY_URL


def _bearer_file() -> Path:
    return Path.home() / ".aither" / "session-bearer"


def _auth_json_token() -> str:
    """Read the active OIDC/platform access token from ``~/.aither/auth.json``."""
    if _under_pytest() and not os.getenv("AITHER_AUTH_FILE", "").strip():
        return ""
    try:
        raw = json.loads(_auth_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(raw, dict):
        return ""
    profiles = raw.get("profiles")
    active = raw.get("active_profile")
    prof = profiles.get(active) if isinstance(profiles, dict) and active else None
    if isinstance(prof, dict):
        tok = str(prof.get("access_token") or prof.get("token") or "").strip()
        if tok:
            return tok
    return str(raw.get("access_token") or raw.get("token") or "").strip()


def _candidate_tokens(explicit_token: Optional[str] = None) -> list[str]:
    """Ordered unique bearer candidates: explicit -> env -> session-bearer -> auth.json."""
    if explicit_token is not None:
        return [explicit_token] if explicit_token else []
    seen: list[str] = []
    for name in ("AITHER_DECISIONS_ROOM_TOKEN", "AWRELAY_TOKEN"):
        value = os.getenv(name, "").strip()
        if value and value not in seen:
            seen.append(value)
    try:
        file_tok = _bearer_file().read_text(encoding="utf-8").strip()
        if file_tok and file_tok not in seen:
            seen.append(file_tok)
    except OSError as exc:
        logger.debug("session-bearer file unreadable: %s", exc)
    auth_tok = _auth_json_token()
    if auth_tok and auth_tok not in seen:
        seen.append(auth_tok)
    return seen


def relay_token() -> str:
    """The primary bearer to post with: explicit env, session-bearer, then auth.json."""
    cands = _candidate_tokens()
    return cands[0] if cands else ""


def hub_url() -> str:
    """The cross-mesh hub decisions API URL, or '' when disabled or on the hub itself.

    On spoke machines (laptops, secondary workstations), cards raised locally are
    mirrored to the hub (AitherVeil/Genesis -> owner hub daemon) so the phone app,
    ``/decide``, ``#decisions`` relay, and hub desktop all receive and can answer them.
    """
    if os.getenv("AITHER_DECISIONS_HUB", "").strip().lower() in _OFF:
        return ""
    if os.getenv("AITHER_DECISIONS_IS_HUB", "").strip().lower() in ("1", "true", "yes", "on"):
        return ""
    explicit = os.getenv("AITHER_DECISIONS_HUB_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    if _under_pytest():
        return ""
    # Skip mirroring on the primary Windows hub host unless explicitly opted in.
    if os.name == "nt":
        return ""
    return DEFAULT_HUB_URL


def hub_token() -> str:
    """Bearer for the hub decisions API: explicit env first, then auth.json, then session-bearer."""
    explicit = os.getenv("AITHER_DECISIONS_HUB_TOKEN", "").strip()
    if explicit:
        return explicit
    auth_tok = _auth_json_token()
    if auth_tok:
        return auth_tok
    try:
        return _bearer_file().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _links_path(store_dir: Optional[Path] = None) -> Path:
    base = store_dir if store_dir is not None else (Path.home() / ".aither" / "decisions")
    return base / MESH_LINKS_FILENAME


def load_mesh_links(store_dir: Optional[Path] = None) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(_links_path(store_dir).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    except (OSError, ValueError) as exc:
        logger.debug("relay config file unreadable: %s", exc)
    return {}


def save_mesh_links(links: dict[str, dict[str, Any]], store_dir: Optional[Path] = None) -> None:
    p = _links_path(store_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(links, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def record_mesh_link(local_id: str, hub_id: str, *, origin: str = "",
                     direction: str = "spoke", store_dir: Optional[Path] = None) -> None:
    if not local_id or not hub_id:
        return
    links = load_mesh_links(store_dir)
    links[local_id] = {
        "hub_id": hub_id,
        "origin": origin or card_origin(),
        "direction": direction,
    }
    try:
        save_mesh_links(links, store_dir)
    except OSError as exc:
        logger.debug("session-bearer file unreadable: %s", exc)


def _hub_already_holds_card(
    base: str,
    card_id: str,
    bearer: str,
    opener: Optional[Opener] = None,
) -> bool:
    """Return True when the hub already holds this exact local card id.

    On the hub host itself ``https://app.aitherium.com/api/decisions`` routes back
    to the same local store. Skipping ``POST /raise`` prevents creating a second
    self-mirror card (which ``RC006`` duplicate reconciliation would withdraw along
    with the original).
    """
    cid = str(card_id or "").strip()
    if not cid:
        return False
    import urllib.parse as _urlparse

    root = base[:-6] if base.endswith("/raise") else base
    probe_url = f"{root.rstrip('/')}/{_urlparse.quote(cid, safe='')}"
    req = urllib.request.Request(probe_url, method="GET")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", RELAY_USER_AGENT)
    req.add_header("Authorization", f"Bearer {bearer}")
    try:
        status, body = (opener or _default_opener)(req, min(HUB_TIMEOUT_SECONDS, 4.0))
    except (urllib.error.URLError, OSError, ValueError):
        return False
    if status != 200 or not body:
        return False
    try:
        parsed = json.loads(body)
    except ValueError:
        return False
    if not isinstance(parsed, dict):
        return False
    hub_card = parsed.get("decision") if isinstance(parsed.get("decision"), dict) else parsed
    return str((hub_card or {}).get("id") or "").strip() == cid


def mirror_to_hub(
    card: DecisionCard,
    *,
    opener: Optional[Opener] = None,
    url: Optional[str] = None,
    token: Optional[str] = None,
    store_dir: Optional[Path] = None,
    check_self_hub: Optional[bool] = None,
) -> Optional[str]:
    """Mirror a locally raised spoke card to the mesh hub so phone + other desktops see it.

    Returns ``None`` on success or an error/skip string (``off:...`` when disabled).
    Idempotent by ``dedupe_key = mesh:<origin>:<local_id>``. Never raises.
    """
    base = hub_url() if url is None else url.rstrip("/")
    if not base:
        return "off: hub mirroring disabled"
    dedupe = str(getattr(card, "dedupe_key", "") or "").strip()
    if dedupe.startswith(("hub-mirror:", "mesh:")):
        return "off: card already hub-synced"
    if not card.is_open:
        return "off: card is not open"
    bearer = hub_token() if token is None else token
    if not bearer:
        return "off: no hub bearer (~/.aither/auth.json missing)"
    should_check_self = (opener is None) if check_self_hub is None else bool(check_self_hub)
    if should_check_self and _hub_already_holds_card(base, card.id, bearer, opener=opener):
        return "off: card already on hub"

    origin = card_origin()
    data = card.to_dict_safe()
    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    facts = list(data.get("facts") or [])
    origin_fact = f"Origin node: {origin} (local card: {card.id})"
    if origin_fact not in facts:
        facts.append(origin_fact)
    options = [
        {
            "key": str(o.get("key") or ""),
            "label": str(o.get("label") or o.get("key") or ""),
            "consequence": str(o.get("consequence") or o.get("label") or ""),
            "recommended": bool(o.get("recommended")),
        }
        for o in (data.get("options") or [])
        if isinstance(o, dict) and o.get("key")
    ]
    kind = str(data.get("kind") or "decision")
    recommended_key = str(card.recommended_key() or "")
    payload_dict: dict[str, Any] = {
        "title": str(data.get("title") or card.id),
        "kind": kind,
        "urgency": str(data.get("urgency") or "normal"),
        "summary": str(data.get("summary") or ""),
        "facts": facts[:20],
        "options": options,
        "default": str(data.get("default_key") or ""),
        "raised_by": str(source.get("agent") or "mesh-spoke"),
        "agent": str(source.get("agent") or "mesh-spoke"),
        "session_id": str(source.get("session_id") or "") or None,
        "cwd": str(source.get("cwd") or "") or None,
        "via": f"mesh:{origin}",
        "dedupe_key": f"mesh:{origin}:{card.id}",
    }
    if recommended_key:
        payload_dict["recommend"] = recommended_key
    if kind == "credential":
        secret_name = str(data.get("secret_name") or "").strip()
        if secret_name:
            payload_dict["secret_name"] = secret_name
        cred_fmt = str(data.get("credential_format") or "").strip()
        if cred_fmt:
            payload_dict["credential_format"] = cred_fmt
        cred_desc = str(data.get("credential_description") or "").strip()
        if cred_desc:
            payload_dict["credential_description"] = cred_desc
    endpoint = base if base.endswith("/raise") else f"{base}/raise"
    try:
        raw_payload = json.dumps(payload_dict).encode("utf-8")
    except (TypeError, ValueError) as exc:
        return f"hub payload not serialisable: {exc}"
    req = urllib.request.Request(endpoint, data=raw_payload, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", RELAY_USER_AGENT)
    req.add_header("Authorization", f"Bearer {bearer}")
    try:
        status, body = (opener or _default_opener)(req, HUB_TIMEOUT_SECONDS)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return f"hub unreachable: {exc}"
    if status >= 400:
        return f"hub HTTP {status}: {body[:160]}"
    try:
        parsed = json.loads(body) if body else {}
        hub_card = parsed.get("decision") if isinstance(parsed.get("decision"), dict) else parsed
        hub_id = str((hub_card or {}).get("id") or parsed.get("id") or "").strip()
        if hub_id:
            record_mesh_link(card.id, hub_id, origin=origin, direction="spoke", store_dir=store_dir)
    except ValueError as exc:
        logger.debug("hub raise response body not JSON: %s", exc)
    return None


def card_origin() -> str:
    """Which machine raised the card: ``AITHER_DECISIONS_ORIGIN`` or the hostname.

    The relay renders a card from ITS daemon's copy and answers it there; a card
    its daemon does not hold is shown as raised elsewhere and never withdrawn on
    a 404 -- the origin is how the owner can tell which machine is asking.
    """
    raw = os.getenv("AITHER_DECISIONS_ORIGIN", "").strip() or socket.gethostname()
    return "".join(ch for ch in raw if ch.isalnum() or ch in "_.:-")[:96]


_RELAY_KINDS = frozenset({"decision", "blocked", "info", "credential"})


def _relay_kind(raw_kind: Any) -> str:
    """Normalize card kinds onto the core relay wire vocabulary so approval/custom
    kinds never fail with HTTP 400 on either older or newer AitherRelay deployments."""
    k = str(raw_kind or "decision").strip().lower()
    if k in _RELAY_KINDS:
        return k
    return "decision"


def card_wire(card: DecisionCard) -> dict[str, Any]:
    """The card in the relay's wire shape, built from the SAFE serialisation."""
    data = card.to_dict_safe()
    source = data.get("source") or {}
    options = [
        {
            "key": o.get("key", ""),
            "label": o.get("label", ""),
            "consequence": o.get("consequence", ""),
            "recommended": bool(o.get("recommended")),
        }
        for o in data.get("options") or []
    ]
    return {
        "type": MESSAGE_TYPE,
        "id": data.get("id", ""),
        "title": data.get("title", ""),
        "summary": data.get("summary", ""),
        "facts": list(data.get("facts") or [])[:8],
        "kind": _relay_kind(data.get("kind", "decision")),
        "urgency": data.get("urgency", "normal"),
        "options": options,
        "recommended": card.recommended_key(),
        "default": data.get("default_key", ""),
        "session": source.get("session_id", "") if isinstance(source, dict) else "",
        "origin": card_origin(),
        "agent": source.get("agent", "") if isinstance(source, dict) else "",
        "deadline": data.get("deadline"),
        "created_at": data.get("created_at"),
        "status": data.get("status", "open"),
        "answer": data.get("answer"),
        "answered_by": data.get("answered_by"),
        "answered_via": data.get("answered_surface") or data.get("answered_via"),
    }


def _default_opener(req: urllib.request.Request, timeout: float) -> "tuple[int, str]":
    # Default trust store (plus SSL_CERT_FILE when the host sets one) -- never an
    # unverified context: a card names what an agent is about to do.
    context = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except OSError:
            body = ""
        return exc.code, body


def post_card(card: DecisionCard, *, opener: Optional[Opener] = None,
              url: Optional[str] = None, token: Optional[str] = None) -> Optional[str]:
    """Create or update the card's relay message. Returns an error string, or None.

    "skipped" reasons start with ``off:`` so a caller can tell "not configured"
    from "tried and failed" -- the second one is worth surfacing, the first is not.
    Automatically sends an explicit ``User-Agent`` (avoiding Cloudflare 1010 blocks)
    and falls back to the next bearer candidate (e.g. ``~/.aither/auth.json``) if
    the first bearer is rejected with HTTP 401/403.
    """
    base = relay_url() if url is None else _normalize_relay_base(url)
    if not base:
        return "off: no relay configured"
    tokens = _candidate_tokens(token)
    if not tokens:
        return "off: no relay identity (session bearer missing)"
    try:
        payload = json.dumps({"card": card_wire(card)}).encode("utf-8")
    except (TypeError, ValueError) as exc:
        return f"card not serialisable: {exc}"
    last_error: Optional[str] = None
    for idx, bearer in enumerate(tokens):
        req = urllib.request.Request(base + ROUTE, data=payload, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", RELAY_USER_AGENT)
        req.add_header("Authorization", f"Bearer {bearer}")
        try:
            status, body = (opener or _default_opener)(req, TIMEOUT_SECONDS)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return f"relay unreachable: {exc}"
        if status < 400:
            return None
        last_error = f"relay HTTP {status}: {body[:160]}"
        if status in (401, 403) and idx + 1 < len(tokens):
            continue
        return last_error
    return last_error


def sync_card(card: DecisionCard, *, wait: bool = False,
              opener: Optional[Opener] = None) -> Optional[threading.Thread]:
    """Push a state transition to the relay WITHOUT holding up the transition.

    Runs in a daemon thread: an answer from the card window must not wait on a
    network round trip. Losing the push is safe -- the relay reconciles open
    cards against the daemon on its own clock. ``wait=True`` is for tests.
    Returns the thread, or None when the channel is off.
    """
    if not relay_url():
        return None

    def _run() -> None:
        error = post_card(card, opener=opener)
        if error and not error.startswith("off:"):
            print(f"[decisions] relay sync for {card.id} failed: {error}", file=sys.stderr)

    thread = threading.Thread(target=_run, name=f"relay-sync-{card.id}", daemon=True)
    thread.start()
    if wait:
        thread.join(TIMEOUT_SECONDS + 1)
    return thread
