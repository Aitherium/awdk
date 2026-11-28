"""Scan a site's agent readiness: remotely (isitagentready.com) or locally (offline).

Both scanners return the same normalized shape, keyed by the public scanner's
check ids (``"<group>.<check>"``)::

    {"discovery.a2aAgentCard": "fail", ..., "checks": {<same map>},
     "evidence": {<id>: "..."}, "raw": <scanner payload or None>, "source": "remote"}

``scan_local`` reuses the ten agent_ready probes and adds DNS-AID (DoH SVCB with
the AD flag), Web Bot Auth, the A2A card (+AP2), ACP, UCP, x402 and MPP. A check
that could not reach the site is ``neutral`` or ``fail``, never ``pass``.

Injected callables keep it testable and keyless:

* ``http(method, url, headers=None, body=None, timeout=15)`` returns
  ``(status, lower-cased headers, body bytes, error string)`` and never raises.
* ``doh(name, rtype)`` returns a DNS JSON answer (``{"Status", "AD", "Answer"}``).
"""
from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..agent_ready import tools as _ar

SCANNER_URL = "https://isitagentready.com/api/scan"
DOH_URL = "https://cloudflare-dns.com/dns-query"
_UA = "adk-agentic-web/1.0 (+https://github.com/Aitherium/awdk)"

PASS, FAIL, NEUTRAL = "pass", "fail", "neutral"

Http = Callable[..., Tuple[int, Dict[str, str], bytes, str]]
Doh = Callable[[str, str], Dict[str, Any]]

#: agent_ready probe name -> public scanner id
AGENT_READY_IDS = {
    "contentSignals": "botAccessControl.contentSignals",
    "linkHeaders": "discoverability.linkHeaders",
    "markdownNegotiation": "contentAccessibility.markdownNegotiation",
    "apiCatalog": "discovery.apiCatalog",
    "oauthDiscovery": "discovery.oauthDiscovery",
    "oauthProtectedResource": "discovery.oauthProtectedResource",
    "authMd": "discovery.authMd",
    "mcpServerCard": "discovery.mcpServerCard",
    "a2aAgentCard": "discovery.a2aAgentCard",
    "agentSkills": "discovery.agentSkills",
}

AP2_URI_PREFIX = "https://github.com/google-agentic-commerce/AP2"


def default_http(method: str, url: str, headers: Optional[Dict[str, str]] = None,
                 body: Optional[bytes] = None, timeout: int = 15
                 ) -> Tuple[int, Dict[str, str], bytes, str]:
    h = {"User-Agent": _UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - caller's URL
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read(), ""
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b"", ""
    except Exception as e:  # noqa: BLE001 - a dead site is a verdict
        return 0, {}, b"", f"{type(e).__name__}: {e}"


def default_doh(http: Http) -> Doh:
    def doh(name: str, rtype: str) -> Dict[str, Any]:
        q = urllib.parse.urlencode({"name": name, "type": rtype, "do": "1"})
        s, _, b, e = http("GET", f"{DOH_URL}?{q}", {"Accept": "application/dns-json"})
        if s != 200:
            return {"error": e or f"HTTP {s}"}
        try:
            return json.loads(b.decode("utf-8"))
        except ValueError:
            return {"error": "unreadable DoH answer"}
    return doh


def _base(url: str) -> str:
    return _ar._base(url)


def _host(url: str) -> str:
    return urllib.parse.urlsplit(_base(url)).hostname or ""


def _json(b: bytes) -> Any:
    try:
        return json.loads(b.decode("utf-8", "replace"))
    except ValueError:
        return None


# ---------------------------------------------------------------- remote
def normalize_remote(doc: Dict[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for group, checks in (doc.get("checks") or {}).items():
        for name, v in (checks or {}).items():
            status = str((v or {}).get("status") or NEUTRAL).lower()
            out[f"{group}.{name}"] = status if status in (PASS, FAIL, NEUTRAL) else NEUTRAL
    return out


def _result(checks: Dict[str, str], source: str, raw: Any = None,
            evidence: Optional[Dict[str, str]] = None, **extra: Any) -> Dict[str, Any]:
    res: Dict[str, Any] = dict(checks)
    res.update({"checks": dict(checks), "evidence": evidence or {}, "raw": raw,
                "source": source})
    res.update(extra)
    return res


def scan_remote(url: str, http: Optional[Http] = None) -> Dict[str, Any]:
    """POST the site to isitagentready.com and normalize its verdicts.

    This sends the URL to a third party. ``error`` is set and ``checks`` empty when the
    scanner could not answer: an empty scan is never read as a pass.
    """
    http = http or default_http
    base = _base(url)
    s, _, b, e = http("POST", SCANNER_URL, {"Content-Type": "application/json"},
                      json.dumps({"url": base}).encode(), 120)
    doc = _json(b) if s == 200 else None
    if not isinstance(doc, dict) or not isinstance(doc.get("checks"), dict):
        return _result({}, "remote", raw=doc, error=e or f"scanner answered HTTP {s}",
                       site=base)
    return _result(normalize_remote(doc), "remote", raw=doc, site=base,
                   level=doc.get("level"), levelName=doc.get("levelName"))


# ---------------------------------------------------------------- local checks
def _get(http: Http, base: str, path: str, accept: str = "") -> Tuple[int, Dict[str, str],
                                                                      bytes, str]:
    return http("GET", base + path, {"Accept": accept} if accept else {}, None, 15)


def _unreach(s: int, e: str) -> Optional[Tuple[str, str]]:
    return (NEUTRAL, f"unreachable ({e})") if s == 0 else None


def check_robots(http: Http, base: str) -> Tuple[str, str]:
    s, _, b, e = _get(http, base, "/robots.txt")
    if _unreach(s, e):
        return _unreach(s, e)  # type: ignore[return-value]
    ok = s == 200 and re.search(rb"(?im)^\s*user-agent\s*:", b) is not None
    return (PASS if ok else FAIL), f"HTTP {s}"


def check_sitemap(http: Http, base: str) -> Tuple[str, str]:
    s, _, b, e = _get(http, base, "/sitemap.xml")
    if _unreach(s, e):
        return _unreach(s, e)  # type: ignore[return-value]
    ok = s == 200 and (b"<urlset" in b or b"<sitemapindex" in b)
    return (PASS if ok else FAIL), f"HTTP {s}"


def check_dns_aid(doh: Doh, host: str) -> Tuple[str, str]:
    found, validated, errors = [], True, []
    for proto in ("a2a", "mcp", "index"):
        name = f"_{proto}._agents.{host}"
        for rtype in ("SVCB", "HTTPS"):
            ans = doh(name, rtype) or {}
            if ans.get("error"):
                errors.append(str(ans["error"]))
                continue
            recs = [a for a in (ans.get("Answer") or [])
                    if a.get("type") in (64, 65, "SVCB", "HTTPS")]
            # A proxied wildcard answers every label with target "." -- not DNS-AID.
            real = [a for a in recs if len(str(a.get("data", "")).split()) > 1
                    and str(a.get("data", "")).split()[1] != "."]
            if real:
                found.append(name)
                validated = validated and bool(ans.get("AD"))
    if not found:
        if errors and len(errors) >= 6:
            return NEUTRAL, f"DoH failed ({errors[0]})"
        return FAIL, "no SVCB/HTTPS records under _agents"
    if not validated:
        return FAIL, f"records found ({', '.join(found)}), but DNSSEC was not validated"
    return PASS, f"DNSSEC-validated records: {', '.join(found)}"


def check_web_bot_auth(http: Http, base: str) -> Tuple[str, str]:
    s, h, b, e = _get(http, base, "/.well-known/http-message-signatures-directory")
    if _unreach(s, e):
        return _unreach(s, e)  # type: ignore[return-value]
    if s == 404:
        return NEUTRAL, "no key directory published"
    doc = _json(b) if s == 200 else None
    keys = doc.get("keys") if isinstance(doc, dict) else None
    if not isinstance(keys, list) or not keys:
        return FAIL, f"HTTP {s}, no keys"
    bad = [k for k in keys if not isinstance(k, dict) or k.get("kty") != "OKP"
           or k.get("crv") != "Ed25519" or not k.get("x") or "d" in k]
    if bad:
        return FAIL, "a key is not a public OKP/Ed25519 JWK (or leaks 'd')"
    ct = h.get("content-type", "")
    if not ct.startswith("application/http-message-signatures-directory+json"):
        return FAIL, f"wrong content-type {ct!r}"
    return PASS, f"{len(keys)} Ed25519 key(s)"


def _card(http: Http, base: str) -> Tuple[int, str, Any]:
    s, _, b, e = _get(http, base, "/.well-known/agent-card.json")
    return s, e, (_json(b) if s == 200 else None)


def a2a_card_ok(doc: Any) -> Tuple[bool, str]:
    if not isinstance(doc, dict):
        return False, "no card"
    missing = [k for k in ("name", "version", "description") if not doc.get(k)]
    ifaces = doc.get("supportedInterfaces")
    if not isinstance(ifaces, list) or not ifaces or not all(
            isinstance(i, dict) and i.get("url") and (i.get("transport") or
                                                      i.get("protocolBinding"))
            for i in ifaces):
        missing.append("supportedInterfaces")
    skills = doc.get("skills")
    if not isinstance(skills, list) or not skills or not all(
            isinstance(x, dict) and x.get("id") and x.get("name") and "description" in x
            for x in skills):
        missing.append("skills")
    if not isinstance(doc.get("capabilities"), dict):
        missing.append("capabilities")
    return (not missing), ("missing " + ", ".join(missing)) if missing else "card ok"


def check_a2a(http: Http, base: str) -> Tuple[str, str]:
    s, e, doc = _card(http, base)
    if _unreach(s, e):
        return _unreach(s, e)  # type: ignore[return-value]
    ok, why = a2a_card_ok(doc)
    return (PASS if ok else FAIL), (why if doc else f"HTTP {s}")


def check_ap2(http: Http, base: str) -> Tuple[str, str]:
    s, e, doc = _card(http, base)
    if _unreach(s, e):
        return _unreach(s, e)  # type: ignore[return-value]
    if not isinstance(doc, dict):
        return FAIL, "AP2 requires an A2A Agent Card"
    caps = doc.get("capabilities")
    exts = list((caps.get("extensions") if isinstance(caps, dict) else None) or [])
    for x in exts:
        if isinstance(x, dict) and str(x.get("uri", "")).startswith(AP2_URI_PREFIX) and \
                (x.get("params") or {}).get("roles"):
            return PASS, f"AP2 roles {x['params']['roles']}"
    return FAIL, "no AP2 extension with params.roles on the card"


def check_acp(http: Http, base: str) -> Tuple[str, str]:
    s, _, b, e = _get(http, base, "/.well-known/acp.json")
    if _unreach(s, e):
        return _unreach(s, e)  # type: ignore[return-value]
    doc = _json(b) if s == 200 else None
    if not isinstance(doc, dict):
        return FAIL, f"HTTP {s}"
    proto = doc.get("protocol") or {}
    base_url = str(doc.get("api_base_url") or "")
    ok = (proto.get("name") == "acp" and bool(proto.get("version"))
          and re.match(r"^https?://[^/]+", base_url) is not None
          and isinstance(doc.get("transports"), list) and bool(doc["transports"])
          and bool(((doc.get("capabilities") or {}).get("services"))))
    return (PASS if ok else FAIL), ("acp ok" if ok else "acp.json is missing required fields")


def check_ucp(http: Http, base: str) -> Tuple[str, str]:
    s, _, b, e = _get(http, base, "/.well-known/ucp")
    if _unreach(s, e):
        return _unreach(s, e)  # type: ignore[return-value]
    doc = _json(b) if s == 200 else None
    ok = isinstance(doc, dict) and all(doc.get(k) for k in
                                       ("protocol_version", "services", "capabilities",
                                        "endpoints"))
    return (PASS if ok else FAIL), ("ucp ok" if ok else f"HTTP {s}, ucp missing fields")


def _openapi(http: Http, base: str) -> Tuple[int, str, Any]:
    s, _, b, e = _get(http, base, "/openapi.json")
    return s, e, (_json(b) if s == 200 else None)


def _ops(doc: Any) -> List[Tuple[str, str, Dict[str, Any]]]:
    out = []
    if isinstance(doc, dict):
        for path, item in (doc.get("paths") or {}).items():
            for method, op in (item or {}).items():
                if isinstance(op, dict):
                    out.append((path, method.upper(), op))
    return out


def check_mpp(http: Http, base: str) -> Tuple[str, str]:
    s, e, doc = _openapi(http, base)
    if _unreach(s, e):
        return _unreach(s, e)  # type: ignore[return-value]
    payable = [(p, m) for p, m, op in _ops(doc)
               if isinstance(op.get("x-payment-info"), dict)
               and op["x-payment-info"].get("amount") is not None]
    if payable:
        return PASS, f"{len(payable)} payable operation(s)"
    return FAIL, "no x-payment-info in /openapi.json"


def _x402_ok(s: int, h: Dict[str, str], b: bytes) -> bool:
    if s != 402:
        return False
    doc = _json(b)
    hdr = h.get("payment-required") or h.get("x-payment-required")
    if hdr and not isinstance(doc, dict):
        try:
            doc = json.loads(base64.b64decode(hdr))
        except (ValueError, TypeError):
            doc = None
    accepts = doc.get("accepts") if isinstance(doc, dict) else None
    return isinstance(accepts, list) and any(
        isinstance(a, dict) and a.get("scheme") and a.get("network") and a.get("payTo")
        for a in accepts)


def check_x402(http: Http, base: str, paths: Optional[List[str]] = None) -> Tuple[str, str]:
    s, e, doc = _openapi(http, base)
    if _unreach(s, e):
        return _unreach(s, e)  # type: ignore[return-value]
    cands = [(m, p) for p, m, op in _ops(doc) if op.get("x-payment-info") or op.get("x-x402")]
    cands += [("GET", p) for p in (paths or [])]
    for method, path in cands:
        rs, rh, rb, re_ = http(method, base + path, {"Accept": "application/json"},
                               b"{}" if method != "GET" else None, 15)
        if _x402_ok(rs, rh, rb):
            return PASS, f"402 with payment requirements at {method} {path}"
    return FAIL, "x402 payment protocol not detected"


def scan_local(url: str, http: Optional[Http] = None, doh: Optional[Doh] = None,
               x402_paths: Optional[List[str]] = None) -> Dict[str, Any]:
    """Probe the site ourselves, no third party. Same ids as scan_remote."""
    http = http or default_http
    doh = doh or default_doh(http)
    base = _base(url)
    checks: Dict[str, str] = {}
    evidence: Dict[str, str] = {}
    for name, fn in _ar._CHECKS.items():
        cid = AGENT_READY_IDS.get(name)
        if not cid:
            continue
        try:
            v = fn(base)
            checks[cid], evidence[cid] = v["status"], v.get("evidence", "")
        except Exception as exc:  # noqa: BLE001 - one broken probe is a fail
            checks[cid], evidence[cid] = FAIL, f"probe crashed: {exc}"
    extra = {
        "discoverability.robotsTxt": lambda: check_robots(http, base),
        "discoverability.sitemap": lambda: check_sitemap(http, base),
        "discoverability.dnsAid": lambda: check_dns_aid(doh, _host(base)),
        "botAccessControl.webBotAuth": lambda: check_web_bot_auth(http, base),
        "discovery.a2aAgentCard": lambda: check_a2a(http, base),
        "commerce.ap2": lambda: check_ap2(http, base),
        "commerce.acp": lambda: check_acp(http, base),
        "commerce.ucp": lambda: check_ucp(http, base),
        "commerce.x402": lambda: check_x402(http, base, x402_paths),
        "commerce.mpp": lambda: check_mpp(http, base),
    }
    for cid, fn in extra.items():
        try:
            checks[cid], evidence[cid] = fn()
        except Exception as exc:  # noqa: BLE001
            checks[cid], evidence[cid] = FAIL, f"check crashed: {exc}"
    return _result(checks, "local", evidence=evidence, site=base)


def scan(url: str, mode: str = "remote", http: Optional[Http] = None,
         doh: Optional[Doh] = None) -> Dict[str, Any]:
    mode = (mode or "remote").lower()
    if mode == "remote":
        return scan_remote(url, http)
    if mode == "local":
        return scan_local(url, http, doh)
    if mode == "both":
        return {"remote": scan_remote(url, http), "local": scan_local(url, http, doh)}
    raise ValueError("mode must be remote, local or both")


def verify(result: Dict[str, Any], expect: List[str]) -> Dict[str, Any]:
    """Which expected check ids pass in a scan result."""
    checks = result.get("checks") or {}
    missing = [c for c in expect if checks.get(c) != PASS]
    return {"ok": not missing and bool(checks), "passing": [c for c in expect if c not in missing],
            "not_passing": {c: checks.get(c, "absent") for c in missing}}
