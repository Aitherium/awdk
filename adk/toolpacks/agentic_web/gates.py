"""Hard gates: the changes this pack never makes on its own.

* ``dnssec_enable`` and ``registrar_ds`` -- enabling DNSSEC or changing the DS at
  the registrar can take a whole domain offline when it goes wrong. They always
  raise a decision card and are NEVER executed, even when approved: the pack
  emits the instructions and a human does it.
* ``live_payment`` -- a wallet address, a facilitator, an AP2 role marked
  ``required: true``, or x402/MPP on a revenue route. Applies only with an
  answered ``approve`` decision.
* ``customer_domain_publish`` -- anything published on a domain that is not one
  of ours. Applies only with an answered ``approve`` decision.

Everything else (well-known JSON, DNS-AID records, the JWKS, the skills index,
the MCP card on our own domain) is reversible and passes with no card.

Cards go through the platform's decisions plane by the injected transport;
the default transport speaks MCP JSON-RPC ``tools/call decisions_raise`` to a
local gateway, using a bearer read from a file, never from arguments.
"""
from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional

DNSSEC_ENABLE = "dnssec_enable"
REGISTRAR_DS = "registrar_ds"
LIVE_PAYMENT = "live_payment"
CUSTOMER_DOMAIN_PUBLISH = "customer_domain_publish"

HARD_GATES = (DNSSEC_ENABLE, REGISTRAR_DS, LIVE_PAYMENT, CUSTOMER_DOMAIN_PUBLISH)
#: Approved or not, these are instructions for a human, never an API call.
NEVER_EXECUTE = (DNSSEC_ENABLE, REGISTRAR_DS)

#: Our own domains (and their subdomains). Extend with AGENTIC_WEB_OWN_DOMAINS.
OWN_DOMAINS = ("aitherium.com",)

AP2_URI_PREFIX = "https://github.com/google-agentic-commerce/AP2"

INSTRUCTIONS = {
    DNSSEC_ENABLE: (
        "Enable DNSSEC for the zone in the DNS provider's dashboard (Cloudflare: DNS > "
        "Settings > Enable DNSSEC). This only publishes DNSKEY; nothing validates until "
        "the DS record is at the registrar."),
    REGISTRAR_DS: (
        "Copy the DS record (key tag, algorithm 13, digest type 2, digest) from the DNS "
        "provider into the registrar's DNSSEC panel. A wrong DS makes the whole domain "
        "fail to resolve for validating resolvers; remove the DS first to roll back."),
}


class GateRequired(PermissionError):  # noqa: N818 - contract name
    """A gated change was asked for without an answered 'approve' decision."""

    def __init__(self, kind: str, summary: str, card: Optional[Dict[str, Any]] = None):
        super().__init__(f"{kind}: {summary}")
        self.kind = kind
        self.summary = summary
        self.card = card or {}


def own_domains() -> tuple:
    extra = [d.strip().lower() for d in os.environ.get("AGENTIC_WEB_OWN_DOMAINS", "").split(",")
             if d.strip()]
    return tuple(OWN_DOMAINS) + tuple(extra)


def is_own_domain(domain: str) -> bool:
    d = (domain or "").strip().lower().rstrip(".")
    return any(d == o or d.endswith("." + o) for o in own_domains())


def _json_after(change: Dict[str, Any]) -> Any:
    after = change.get("after")
    if isinstance(after, (bytes, bytearray)):
        after = after.decode("utf-8", "replace")
    if isinstance(after, str):
        try:
            return json.loads(after)
        except ValueError:
            return None
    return after


def _ap2_required(doc: Any) -> bool:
    if not isinstance(doc, dict):
        return False
    caps = doc.get("capabilities")
    exts = list((caps.get("extensions") if isinstance(caps, dict) else None) or [])
    if isinstance(doc.get("extensions"), list):
        exts += doc["extensions"]
    return any(isinstance(e, dict) and str(e.get("uri", "")).startswith(AP2_URI_PREFIX)
               and bool(e.get("required")) for e in exts)


def _x402_live(doc: Any) -> bool:
    if not isinstance(doc, dict) or "accepts" not in doc:
        return False
    for a in doc.get("accepts") or []:
        extra = (a or {}).get("extra") or {}
        if not extra.get("test_mode"):
            return True
    return False


def classify(change: Dict[str, Any]) -> Optional[str]:
    """The hard-gate kind a change falls under, or None when it is reversible."""
    kind = str(change.get("kind") or "").lower()
    key = str(change.get("path_or_record") or "").lower()
    if kind in (DNSSEC_ENABLE, "dnssec") or key.startswith("dnssec:"):
        return DNSSEC_ENABLE
    if kind in (REGISTRAR_DS, "ds") or key.startswith("ds:") or change.get("type") == "DS":
        return REGISTRAR_DS
    meta = change.get("meta") or {}
    if kind in ("wallet", "facilitator", LIVE_PAYMENT) or meta.get("wallet") \
            or meta.get("facilitator") or meta.get("revenue_route"):
        return LIVE_PAYMENT
    doc = _json_after(change)
    if _ap2_required(doc) or _x402_live(doc):
        return LIVE_PAYMENT
    domain = str(change.get("domain") or "")
    if (domain and not is_own_domain(domain)) or meta.get("customer"):
        return CUSTOMER_DOMAIN_PUBLISH
    return None


# ---------------------------------------------------------------- transport
Transport = Callable[[str, Dict[str, Any]], Dict[str, Any]]


def _bearer() -> str:
    p = Path(os.environ.get("AITHER_SESSION_BEARER_FILE")
             or Path.home() / ".aither" / "session-bearer")
    try:
        return p.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def mcp_transport(url: str = "") -> Transport:
    """A transport that calls ``decisions_*`` tools on an MCP gateway over JSON-RPC."""
    endpoint = url or os.environ.get("AGENTIC_WEB_MCP_URL", "http://127.0.0.1:8182/mcp")

    def call(tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": tool, "arguments": args}}).encode()
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        tok = _bearer()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 - local gateway
                raw = r.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001 - surfaced to the caller as an error
            return {"error": f"{type(exc).__name__}: {exc}"}
        if raw.lstrip().startswith("event:") or "\ndata:" in raw:
            raw = next((ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")),
                       "{}")
        try:
            msg = json.loads(raw)
            text = msg["result"]["content"][0]["text"]
            return json.loads(text)
        except (ValueError, KeyError, IndexError, TypeError):
            return {"error": "unreadable gateway reply"}

    return call


def raise_card(kind: str, summary: str, http: Optional[Transport] = None,
               facts: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Raise one decision card for a hard gate. Returns the card (or ``{"error"}``)."""
    if kind not in HARD_GATES:
        raise ValueError(f"{kind!r} is not a hard gate")
    transport = http or mcp_transport()
    facts = list(facts or [])
    if kind in NEVER_EXECUTE:
        facts.append("This pack will NOT execute it even if approved: " + INSTRUCTIONS[kind])
        options = [{"key": "approve", "label": "I will do it by hand",
                    "consequence": "You follow the instructions; the pack only re-scans."},
                   {"key": "reject", "label": "Not now", "consequence": "Nothing changes."}]
    else:
        options = [{"key": "approve", "label": "Approve",
                    "consequence": "The pack applies this change."},
                   {"key": "reject", "label": "Reject",
                    "consequence": "Nothing is published."}]
    return transport("decisions_raise", {
        "title": f"agentic-web: {kind.replace('_', ' ')} -- {summary}"[:200],
        "summary": summary, "facts": facts, "options": options, "default": "reject",
        "kind": "decision", "urgency": "normal", "agent": "web-readiness"})


def decision_approved(decision_id: str, http: Optional[Transport] = None) -> bool:
    if not decision_id:
        return False
    card = (http or mcp_transport())("decisions_get", {"decision_id": decision_id})
    if not isinstance(card, dict):
        return False
    card = card.get("card", card) if isinstance(card.get("card"), dict) else card
    return str(card.get("status")) == "answered" and str(card.get("answer")) == "approve"


def require(kind: str, summary: str, decision_id: str = "",
            http: Optional[Transport] = None) -> None:
    """Pass only for an approved decision; never passes for a NEVER_EXECUTE kind."""
    if kind in NEVER_EXECUTE:
        raise GateRequired(kind, summary + " (instructions only; never executed)")
    if not decision_approved(decision_id, http):
        raise GateRequired(kind, summary)
