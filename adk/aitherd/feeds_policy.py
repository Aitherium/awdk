"""Airgap-aware feed policy, ``awwall`` allowlists, ``awseal`` Ed25519 ``.feedpack``
import, and freshness-SLA / CAPTCHA-canary health evaluation for ``aitherd``.

Public-safe host control-plane policy covering the 6 canonical intelligence
feed domains (``osint``, ``research``, ``tax``, ``law``, ``civics``, ``threat``):

  * **Per-feed ``awwall`` egress allowlists:** strict exact-host HTTPS allowlist
    per domain with zero wildcards, zero private/RFC1918/CGNAT/loopback hosts,
    and zero operator-only/Tor/Reticulum/relay hosts on customer appliances.
  * **Tenant / Visibility classification:** ``public_appliance`` vs
    ``operator_only`` so operator-only feeds/bundles can NEVER be enabled or
    imported onto customer appliances by default.
  * **Freshness SLA + CAPTCHA / Cloudflare canary detection:** detects HTTP
    non-200, ``cf-mitigated``, Cloudflare/reCAPTCHA/hCaptcha interstitial HTML
    returned with HTTP ``200``, empty/truncated payloads, and stale ages past
    ``max_age_seconds`` so feeds flip to ``degraded``/``poisoned``/``stale``
    (never fake-green!).
  * **Airgapped ``awseal`` Ed25519 ``.feedpack`` import:** verifies Ed25519
    signatures over canonical SHA-256 manifests (using ``awseal`` when
    installed, falling back to ``cryptography`` Ed25519), enforces zip/tar-bomb
    and path-traversal defenses, rejects unsigned/tampered/operator-only-on-
    customer bundles fail-closed, and extracts atomically into a read-only
    staging directory (``0555`` dirs, ``0444`` files).
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import hmac
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import stat
import tarfile
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

DEFAULT_FEEDS_INCOMING_DIR = "/var/lib/aither/feeds/incoming"
DEFAULT_FEEDS_STAGED_DIR = "/var/lib/aither/feeds/verified"
DEFAULT_FEEDS_STATE_FILE = "/var/lib/aither/feeds/health.json"
DEFAULT_FEEDS_PUBKEY_FILE = "/etc/aither/feeds-signing.pub"

FEED_VISIBILITY_PUBLIC = "public_appliance"
FEED_VISIBILITY_OPERATOR = "operator_only"
VALID_VISIBILITIES = frozenset({FEED_VISIBILITY_PUBLIC, FEED_VISIBILITY_OPERATOR})

FEED_DOMAINS: Tuple[str, ...] = (
    "osint",
    "research",
    "tax",
    "law",
    "civics",
    "threat",
)

FEEDPACK_SCHEMA = "aither-feedpack/v1"
AWWALL_EGRESS_SCHEMA = "awwall-egress/v1"

MAX_FEEDPACK_BYTES = 64 * 1024 * 1024
MAX_FEEDPACK_UNCOMPRESSED_BYTES = 128 * 1024 * 1024
MAX_FEEDPACK_MEMBERS = 256

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SAFE_MEMBER_RE = re.compile(r"^[A-Za-z0-9._/-]{1,256}$")

_FORBIDDEN_HOST_SUFFIXES: Tuple[str, ...] = (
    ".onion",
    ".i2p",
    ".internal",
    ".local",
    ".localhost",
    ".lan",
    ".home.arpa",
)
_FORBIDDEN_HOST_TOKENS: Tuple[str, ...] = (
    "reticulum",
    "private-relay",
    "infonet",
    "torproxy",
    "tor-proxy",
    "tor-exit",
    "darknet",
)

# Case-insensitive CAPTCHA, bot-wall, and WAF interstitial signatures.
_CAPTCHA_BODY_SIGNALS: Tuple[Tuple[str, str], ...] = (
    ("cf-mitigated", "cf-mitigated"),
    ("just a moment...", "cloudflare_just_a_moment"),
    ("attention required! | cloudflare", "cloudflare_attention_required"),
    ("checking your browser before accessing", "cloudflare_browser_check"),
    ("cf-browser-verification", "cloudflare_browser_verification"),
    ("challenges.cloudflare.com/turnstile", "cloudflare_turnstile"),
    ("cf-turnstile", "cloudflare_turnstile"),
    ("g-recaptcha", "google_recaptcha"),
    ("recaptcha/api.js", "google_recaptcha"),
    ("h-captcha", "hcaptcha"),
    ("hcaptcha.com/1/api.js", "hcaptcha"),
    ("verify you are human", "human_verification_gate"),
    ("please enable javascript and cookies to continue", "js_cookie_challenge"),
    ("_cf_chl_opt", "cloudflare_chl_opt"),
)

_HTML_MARKERS: Tuple[str, ...] = ("<!doctype html", "<html", "<head>", "<title>")

_STATE_LOCK = threading.Lock()


class FeedPolicyError(ValueError):
    """Raised when a feed domain, URL, or egress policy violates security constraints."""


class FeedpackVerificationError(Exception):
    """Raised when an offline ``.feedpack`` bundle fails verification or policy checks."""


@dataclasses.dataclass(frozen=True)
class FeedPolicy:
    """Declarative egress, visibility, and freshness-SLA policy for one feed domain."""

    domain: str
    visibility: str
    allowed_hosts: Tuple[str, ...]
    sync_interval_seconds: float
    max_age_seconds: float
    expected_formats: Tuple[str, ...] = ("json", "xml")
    min_payload_bytes: int = 32
    description: str = ""


# Canonical public-appliance feed registry (strictly public, verifiable sources).
FEED_REGISTRY: Dict[str, FeedPolicy] = {
    "osint": FeedPolicy(
        domain="osint",
        visibility=FEED_VISIBILITY_PUBLIC,
        allowed_hosts=(
            "api.gdeltproject.org",
            "api.reliefweb.int",
            "feeds.reuters.com",
            "www.gdacs.org",
        ),
        sync_interval_seconds=3600.0,
        max_age_seconds=12 * 3600.0,
        expected_formats=("json", "xml", "rss", "atom"),
        min_payload_bytes=32,
        description="Public open-source event and disaster feeds (GDELT, ReliefWeb, GDACS, RSS)",
    ),
    "research": FeedPolicy(
        domain="research",
        visibility=FEED_VISIBILITY_PUBLIC,
        allowed_hosts=(
            "api.semanticscholar.org",
            "export.arxiv.org",
            "huggingface.co",
        ),
        sync_interval_seconds=6 * 3600.0,
        max_age_seconds=48 * 3600.0,
        expected_formats=("json", "xml", "atom"),
        min_payload_bytes=32,
        description=(
            "Public scientific and ML research indexes (arXiv, Semantic Scholar, HF Papers)"
        ),
    ),
    "tax": FeedPolicy(
        domain="tax",
        visibility=FEED_VISIBILITY_PUBLIC,
        allowed_hosts=(
            "api.federalregister.gov",
            "www.federalregister.gov",
            "www.irs.gov",
        ),
        sync_interval_seconds=24 * 3600.0,
        max_age_seconds=14 * 86400.0,
        expected_formats=("json", "xml", "rss"),
        min_payload_bytes=32,
        description="Official tax bulletins, IRS guidance, and Federal Register tax notices",
    ),
    "law": FeedPolicy(
        domain="law",
        visibility=FEED_VISIBILITY_PUBLIC,
        allowed_hosts=(
            "api.govinfo.gov",
            "www.courtlistener.com",
            "www.federalregister.gov",
        ),
        sync_interval_seconds=12 * 3600.0,
        max_age_seconds=7 * 86400.0,
        expected_formats=("json", "xml", "atom"),
        min_payload_bytes=32,
        description="Public statutory, regulatory, and judicial records (CourtListener, GovInfo)",
    ),
    "civics": FeedPolicy(
        domain="civics",
        visibility=FEED_VISIBILITY_PUBLIC,
        allowed_hosts=(
            "api.congress.gov",
            "www.federalregister.gov",
            "www.govtrack.us",
        ),
        sync_interval_seconds=6 * 3600.0,
        max_age_seconds=48 * 3600.0,
        expected_formats=("json", "xml"),
        min_payload_bytes=32,
        description="Legislative bills, roll-call votes, and civic rulemaking feeds",
    ),
    "threat": FeedPolicy(
        domain="threat",
        visibility=FEED_VISIBILITY_PUBLIC,
        allowed_hosts=(
            "api.osv.dev",
            "services.nvd.nist.gov",
            "urlhaus-api.abuse.ch",
            "www.cisa.gov",
        ),
        sync_interval_seconds=3600.0,
        max_age_seconds=6 * 3600.0,
        expected_formats=("json",),
        min_payload_bytes=32,
        description="Public vulnerability and threat advisories (CISA KEV, NVD, OSV, URLhaus)",
    ),
}


def _now_iso(ts: Optional[float] = None) -> str:
    dt = (
        datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
        if ts is not None
        else datetime.datetime.now(datetime.timezone.utc)
    )
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _is_sha256_hex(value: str) -> bool:
    return bool(isinstance(value, str) and _SHA256_RE.match(value.strip().lower()))


def is_forbidden_appliance_host(host: str) -> bool:
    """Return True if ``host`` is private, IP-literal, Tor/I2P, or operator-only."""
    clean = (host or "").strip().lower().rstrip(".")
    if not clean or "*" in clean:
        return True
    if clean == "localhost":
        return True
    with suppress(ValueError):
        ipaddress.ip_address(clean.split("%", 1)[0])
        return True
    if not _HOSTNAME_RE.match(clean):
        return True
    if any(clean.endswith(sfx) for sfx in _FORBIDDEN_HOST_SUFFIXES):
        return True
    if any(tok in clean for tok in _FORBIDDEN_HOST_TOKENS):
        return True
    return False


def _verify_builtin_registry_invariants() -> None:
    if tuple(FEED_REGISTRY.keys()) != FEED_DOMAINS:
        raise RuntimeError("FEED_REGISTRY keys must match FEED_DOMAINS")
    for domain, pol in FEED_REGISTRY.items():
        if pol.visibility not in VALID_VISIBILITIES:
            raise RuntimeError(f"invalid visibility for feed {domain!r}: {pol.visibility!r}")
        if not pol.allowed_hosts:
            raise RuntimeError(f"feed {domain!r} must declare at least one allowed host")
        for host in pol.allowed_hosts:
            if pol.visibility == FEED_VISIBILITY_PUBLIC and is_forbidden_appliance_host(host):
                raise RuntimeError(f"forbidden appliance host {host!r} in public feed {domain!r}")


_verify_builtin_registry_invariants()


# --------------------------------------------------------------------------- awwall policy


def get_feed_policy(
    domain: str,
    *,
    registry: Optional[Mapping[str, FeedPolicy]] = None,
    allow_operator_only: bool = False,
) -> FeedPolicy:
    """Resolve one feed domain's policy, enforcing visibility isolation."""
    reg = FEED_REGISTRY if registry is None else registry
    clean = (domain or "").strip().lower()
    pol = reg.get(clean)
    if pol is None:
        raise FeedPolicyError(f"unknown feed domain: {domain!r}")
    if pol.visibility == FEED_VISIBILITY_OPERATOR and not allow_operator_only:
        raise FeedPolicyError(
            f"feed domain {clean!r} is operator_only and disabled on customer appliances"
        )
    return pol


def build_awwall_policy(
    *,
    domains: Optional[Sequence[str]] = None,
    include_operator_only: bool = False,
    registry: Optional[Mapping[str, FeedPolicy]] = None,
) -> Dict[str, Any]:
    """Emit a deterministic ``awwall`` outbound HTTPS allowlist for configured feeds."""
    reg = FEED_REGISTRY if registry is None else registry
    selected_names: List[str]
    if domains is not None:
        selected_names = [str(d).strip().lower() for d in domains]
    else:
        selected_names = [
            name
            for name, pol in reg.items()
            if include_operator_only or pol.visibility == FEED_VISIBILITY_PUBLIC
        ]

    domain_rules: Dict[str, Dict[str, Any]] = {}
    all_hosts: set[str] = set()
    for name in selected_names:
        pol = get_feed_policy(name, registry=reg, allow_operator_only=include_operator_only)
        clean_hosts: List[str] = []
        for raw_host in pol.allowed_hosts:
            host = raw_host.strip().lower().rstrip(".")
            if pol.visibility == FEED_VISIBILITY_PUBLIC and is_forbidden_appliance_host(host):
                raise FeedPolicyError(
                    f"refusing forbidden appliance host {host!r} in public feed {name!r}"
                )
            clean_hosts.append(host)
            all_hosts.add(host)
        domain_rules[name] = {
            "visibility": pol.visibility,
            "scheme": "https",
            "ports": [443],
            "hosts": sorted(set(clean_hosts)),
            "sync_interval_seconds": pol.sync_interval_seconds,
            "max_age_seconds": pol.max_age_seconds,
        }

    return {
        "schema": AWWALL_EGRESS_SCHEMA,
        "default_action": "deny",
        "visibility_scope": (
            "all" if include_operator_only else FEED_VISIBILITY_PUBLIC
        ),
        "hosts": sorted(all_hosts),
        "domains": domain_rules,
    }


def format_awwall_hosts(
    *,
    domains: Optional[Sequence[str]] = None,
    include_operator_only: bool = False,
    registry: Optional[Mapping[str, FeedPolicy]] = None,
) -> str:
    """Format allowed outbound feed hosts one per line for ``awwall`` rule ingestion."""
    policy = build_awwall_policy(
        domains=domains,
        include_operator_only=include_operator_only,
        registry=registry,
    )
    return "\n".join(policy["hosts"]) + ("\n" if policy["hosts"] else "")


def validate_feed_url(
    domain: str,
    url: str,
    *,
    allow_operator_only: bool = False,
    registry: Optional[Mapping[str, FeedPolicy]] = None,
) -> str:
    """Validate that ``url`` is HTTPS on port 443 and strictly in ``domain``'s allowlist."""
    pol = get_feed_policy(domain, registry=registry, allow_operator_only=allow_operator_only)
    parsed = urlsplit((url or "").strip())
    if parsed.scheme.lower() != "https":
        raise FeedPolicyError(f"feed URL must use https:// (got {parsed.scheme!r})")
    if parsed.username or parsed.password:
        raise FeedPolicyError("feed URL must not embed credentials")
    if parsed.port not in (None, 443):
        raise FeedPolicyError(f"feed URL must use port 443 (got {parsed.port!r})")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise FeedPolicyError("feed URL is missing hostname")
    if pol.visibility == FEED_VISIBILITY_PUBLIC and is_forbidden_appliance_host(host):
        raise FeedPolicyError(f"feed host {host!r} is forbidden on public appliances")
    allowed = {h.strip().lower().rstrip(".") for h in pol.allowed_hosts}
    if host not in allowed:
        raise FeedPolicyError(
            f"host {host!r} is not in awwall egress allowlist for feed {pol.domain!r}"
        )
    return url.strip()


# --------------------------------------------------------------------------- CAPTCHA / SLA health


@dataclasses.dataclass(frozen=True)
class FeedContentVerdict:
    """Result of canary + CAPTCHA/Cloudflare + truncation inspection on a feed payload."""

    ok: bool
    status: str  # "healthy" | "degraded" | "poisoned"
    reason: str
    sha256: str
    size_bytes: int
    matched_signals: Tuple[str, ...] = ()


def inspect_feed_payload(
    domain: str,
    body: bytes,
    *,
    http_status: int = 200,
    headers: Optional[Mapping[str, str]] = None,
    min_bytes: Optional[int] = None,
    registry: Optional[Mapping[str, FeedPolicy]] = None,
) -> FeedContentVerdict:
    """Inspect a fetched feed response for HTTP errors, CAPTCHAs, WAF blocks, or truncation.

    Never returns ``healthy`` for Cloudflare challenges, CAPTCHA HTML returned
    with HTTP ``200``, empty/truncated bodies, or malformed JSON/XML payloads.
    """
    reg = FEED_REGISTRY if registry is None else registry
    pol = reg.get((domain or "").strip().lower())
    threshold = (
        int(min_bytes)
        if min_bytes is not None
        else (pol.min_payload_bytes if pol is not None else 32)
    )
    raw = body if isinstance(body, (bytes, bytearray)) else bytes(body)
    digest = hashlib.sha256(raw).hexdigest()
    size = len(raw)

    norm_headers = {str(k).strip().lower(): str(v).strip() for k, v in (headers or {}).items()}
    matched: List[str] = []

    if "cf-mitigated" in norm_headers:
        matched.append(f"header:cf-mitigated={norm_headers['cf-mitigated']}")

    # Inspect head slice for CAPTCHA / Cloudflare challenge markers even on HTTP 200.
    sample = raw[:65536].decode("utf-8", errors="replace")
    sample_low = sample.lower()
    for needle, label in _CAPTCHA_BODY_SIGNALS:
        if needle in sample_low and label not in matched:
            matched.append(label)

    if matched:
        return FeedContentVerdict(
            ok=False,
            status="poisoned",
            reason=f"captcha/challenge detected: {', '.join(matched)}",
            sha256=digest,
            size_bytes=size,
            matched_signals=tuple(matched),
        )

    if int(http_status) != 200:
        return FeedContentVerdict(
            ok=False,
            status="degraded",
            reason=f"non-200 HTTP status ({http_status})",
            sha256=digest,
            size_bytes=size,
        )

    stripped = raw.strip()
    if len(stripped) < threshold:
        return FeedContentVerdict(
            ok=False,
            status="degraded",
            reason=f"empty or truncated payload ({len(stripped)} < {threshold} bytes)",
            sha256=digest,
            size_bytes=size,
        )

    ctype = norm_headers.get("content-type", "").lower()
    looks_html = "text/html" in ctype or any(
        sample_low.lstrip().startswith(m) for m in _HTML_MARKERS
    )
    if pol is not None and "html" not in pol.expected_formats and looks_html:
        return FeedContentVerdict(
            ok=False,
            status="poisoned",
            reason="unexpected HTML interstitial returned for structured feed",
            sha256=digest,
            size_bytes=size,
            matched_signals=("unexpected_html_response",),
        )

    # Structural truncation check for JSON payloads.
    if "application/json" in ctype or stripped[:1] in (b"{", b"["):
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return FeedContentVerdict(
                ok=False,
                status="degraded",
                reason=f"malformed or truncated JSON payload: {exc}",
                sha256=digest,
                size_bytes=size,
            )
        if parsed in ({}, []):
            return FeedContentVerdict(
                ok=False,
                status="degraded",
                reason="empty JSON feed payload",
                sha256=digest,
                size_bytes=size,
            )

    return FeedContentVerdict(
        ok=True,
        status="healthy",
        reason="ok",
        sha256=digest,
        size_bytes=size,
    )


class FeedHealthStore:
    """Atomic JSON persistence and freshness-SLA evaluator for all feed domains."""

    def __init__(
        self,
        state_path: str = DEFAULT_FEEDS_STATE_FILE,
        *,
        clock: Callable[[], float] = time.time,
        registry: Optional[Mapping[str, FeedPolicy]] = None,
    ) -> None:
        self.state_path = state_path
        self.clock = clock
        self.registry = FEED_REGISTRY if registry is None else registry

    def _load(self) -> Dict[str, Any]:
        if not self.state_path or not os.path.isfile(self.state_path):
            return {"version": 1, "domains": {}}
        try:
            data = json.loads(Path(self.state_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "domains": {}}
        if not isinstance(data, dict) or not isinstance(data.get("domains"), dict):
            return {"version": 1, "domains": {}}
        return data

    def _save(self, data: Dict[str, Any]) -> None:
        if not self.state_path:
            return
        parent = os.path.dirname(self.state_path)
        if parent:
            parent_existed = os.path.isdir(parent)
            os.makedirs(parent, mode=0o755, exist_ok=True)
            if not parent_existed:
                os.chmod(parent, 0o755)
        tmp = f"{self.state_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        raw = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, raw)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o644)
        os.replace(tmp, self.state_path)

    def record_fetch(
        self,
        domain: str,
        verdict: FeedContentVerdict,
        *,
        source_mode: str = "online",
        bundle_id: str = "",
        at: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Record a feed sync or offline import verdict atomically."""
        clean = (domain or "").strip().lower()
        if clean not in self.registry:
            raise FeedPolicyError(f"unknown feed domain: {domain!r}")
        now = float(self.clock() if at is None else at)
        with _STATE_LOCK:
            data = self._load()
            domains = data.setdefault("domains", {})
            prev = domains.get(clean) if isinstance(domains.get(clean), dict) else {}
            entry: Dict[str, Any] = {
                "domain": clean,
                "visibility": self.registry[clean].visibility,
                "last_fetch_epoch": now,
                "last_fetch_at": _now_iso(now),
                "last_status": verdict.status,
                "last_reason": verdict.reason,
                "last_sha256": verdict.sha256,
                "last_size_bytes": verdict.size_bytes,
                "matched_signals": list(verdict.matched_signals),
                "source_mode": source_mode,
                "bundle_id": bundle_id,
                "last_ok_epoch": now if verdict.ok else prev.get("last_ok_epoch"),
                "last_ok_at": _now_iso(now) if verdict.ok else prev.get("last_ok_at"),
                "last_ok_sha256": verdict.sha256 if verdict.ok else prev.get("last_ok_sha256"),
            }
            domains[clean] = entry
            data["updated_at"] = _now_iso(now)
            self._save(data)
            return entry

    def evaluate_health(
        self,
        *,
        now: Optional[float] = None,
        include_operator_only: bool = False,
    ) -> Dict[str, Any]:
        """Compute per-feed freshness SLA, degradation/poisoning state, and summary."""
        ts = float(self.clock() if now is None else now)
        data = self._load()
        stored = data.get("domains") if isinstance(data.get("domains"), dict) else {}

        domain_reports: Dict[str, Dict[str, Any]] = {}
        healthy_domains: List[str] = []
        degraded_domains: List[str] = []
        stale_domains: List[str] = []

        for name, pol in self.registry.items():
            if not include_operator_only and pol.visibility == FEED_VISIBILITY_OPERATOR:
                continue
            rec = stored.get(name) if isinstance(stored.get(name), dict) else {}
            last_status = str(rec.get("last_status") or "never_fetched")
            last_ok_epoch = rec.get("last_ok_epoch")
            age_s: Optional[float] = None
            if isinstance(last_ok_epoch, (int, float)):
                age_s = max(0.0, round(ts - float(last_ok_epoch), 2))
            stale = age_s is None or age_s > pol.max_age_seconds
            poisoned = last_status == "poisoned"

            if last_status in ("degraded", "poisoned"):
                eff_status = "degraded"
                degraded_domains.append(name)
            elif stale:
                eff_status = "stale"
                stale_domains.append(name)
            else:
                eff_status = "healthy"
                healthy_domains.append(name)

            domain_reports[name] = {
                "domain": name,
                "visibility": pol.visibility,
                "status": eff_status,
                "raw_status": last_status,
                "poisoned": poisoned,
                "stale": stale,
                "sla_ok": eff_status == "healthy",
                "age_seconds": age_s,
                "max_age_seconds": pol.max_age_seconds,
                "sync_interval_seconds": pol.sync_interval_seconds,
                "last_fetch_at": rec.get("last_fetch_at"),
                "last_ok_at": rec.get("last_ok_at"),
                "last_sha256": rec.get("last_sha256"),
                "last_ok_sha256": rec.get("last_ok_sha256"),
                "last_reason": rec.get("last_reason", ""),
                "matched_signals": list(rec.get("matched_signals") or []),
                "source_mode": rec.get("source_mode"),
                "bundle_id": rec.get("bundle_id", ""),
                "allowed_hosts": list(pol.allowed_hosts),
            }

        if degraded_domains:
            overall = "degraded"
        elif stale_domains:
            overall = "stale"
        else:
            overall = "healthy"

        return {
            "ok": overall == "healthy",
            "overall_status": overall,
            "evaluated_at": _now_iso(ts),
            "healthy_domains": sorted(healthy_domains),
            "degraded_domains": sorted(degraded_domains),
            "stale_domains": sorted(stale_domains),
            "domains": domain_reports,
        }


# --------------------------------------------------------------------------- awseal .feedpack


def _load_ed25519_public_key_hex(pubkey_path: str = "", expected_public_key: str = "") -> str:
    """Resolve trusted Ed25519 public key as 64-char lowercase hex (raw hex or PEM)."""
    raw_in = (expected_public_key or "").strip()
    if not raw_in:
        if not pubkey_path or not pubkey_path.strip():
            raise FeedpackVerificationError("trusted Ed25519 public key is required")
        p = pubkey_path.strip()
        if os.path.islink(p):
            raise FeedpackVerificationError(f"refusing symlink at pubkey path: {p}")
        if not os.path.isfile(p):
            raise FeedpackVerificationError(f"trusted pubkey file not found: {p}")
        try:
            raw_in = Path(p).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise FeedpackVerificationError(f"unreadable pubkey file: {exc}") from exc

    if raw_in.startswith("-----BEGIN "):
        try:
            from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: PLC0415
                Ed25519PublicKey,
            )
        except ImportError as exc:
            raise FeedpackVerificationError(
                "cryptography is required to parse PEM Ed25519 public keys"
            ) from exc
        try:
            key_obj = serialization.load_pem_public_key(raw_in.encode("ascii"))
        except Exception as exc:  # noqa: BLE001
            raise FeedpackVerificationError(f"invalid PEM public key: {exc}") from exc
        if not isinstance(key_obj, Ed25519PublicKey):
            raise FeedpackVerificationError("public key is not Ed25519")
        pub_raw = key_obj.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return pub_raw.hex().lower()

    low = raw_in.lower()
    if len(low) == 64 and _SHA256_RE.match(low):
        return low
    raise FeedpackVerificationError("trusted Ed25519 public key must be 64-char hex or PEM")


def _compute_tree_digest(file_digests: Mapping[str, str]) -> str:
    clean = {str(k): str(v).strip().lower() for k, v in file_digests.items()}
    return hashlib.sha256(
        json.dumps(clean, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest().lower()


def _verify_awseal_envelope(
    seal_doc: Any,
    actual_files: Mapping[str, str],
    expect_public_key_hex: str,
) -> str:
    """Verify canonical ``awseal`` v1 Ed25519 signature over ``actual_files``.

    Uses ``awseal`` when installed and falls back cleanly to ``cryptography``
    Ed25519 (matching ``adk.aithercore_local`` canonical wire format).
    """
    if not isinstance(seal_doc, dict) or seal_doc.get("version") != 1:
        raise FeedpackVerificationError("invalid or unsupported awseal signature envelope")

    for req_key in ("tree_digest", "files", "public_key", "signature", "created"):
        if not seal_doc.get(req_key):
            raise FeedpackVerificationError(f"awseal envelope missing required field {req_key!r}")

    sealed_files = seal_doc["files"]
    if not isinstance(sealed_files, dict) or not sealed_files:
        raise FeedpackVerificationError("awseal envelope has empty 'files' map")

    norm_sealed: Dict[str, str] = {}
    for fk, fv in sealed_files.items():
        fv_s = str(fv or "").strip().lower()
        if not _is_sha256_hex(fv_s):
            raise FeedpackVerificationError(f"invalid sha256 digest in awseal for {fk!r}")
        norm_sealed[str(fk)] = fv_s

    norm_actual = {str(k): str(v).strip().lower() for k, v in actual_files.items()}
    if set(norm_sealed.keys()) != set(norm_actual.keys()):
        raise FeedpackVerificationError(
            "awseal files map does not match archive contents exactly"
        )
    for fk, actual_sha in norm_actual.items():
        if not hmac.compare_digest(actual_sha, norm_sealed[fk]):
            raise FeedpackVerificationError(f"awseal SHA-256 mismatch for {fk!r}")

    computed_tree = _compute_tree_digest(norm_actual)
    want_tree = str(seal_doc["tree_digest"]).strip().lower()
    if not hmac.compare_digest(computed_tree, want_tree):
        raise FeedpackVerificationError("awseal tree_digest mismatch")

    pub_hex = str(seal_doc["public_key"]).strip().lower()
    if not hmac.compare_digest(pub_hex, expect_public_key_hex.lower()):
        raise FeedpackVerificationError("awseal public_key does not match trusted key")

    # Prefer `awseal` brick when installed.
    try:
        import awseal  # type: ignore[import-not-found]  # noqa: PLC0415
        from awseal import (  # type: ignore[import-not-found]  # noqa: PLC0415
            digest as awseal_digest,
        )
    except ImportError:
        awseal = None
        awseal_digest = None

    if awseal is not None and awseal_digest is not None:
        try:
            seal_obj = awseal.from_dict(seal_doc)
        except awseal_digest.SealError as exc:
            raise FeedpackVerificationError(f"malformed awseal document: {exc}") from exc
        if awseal.tree_digest(seal_obj.files) != seal_obj.tree_digest:
            raise FeedpackVerificationError("awseal tree_digest mismatch")
        res = awseal.verify_files(seal_obj, norm_actual, expect_key=expect_public_key_hex.lower())
        if not res.get("ok"):
            raise FeedpackVerificationError(
                f"awseal verification failed (signature_ok={res.get('signature_ok')}, "
                f"content_ok={res.get('content_ok')}, key_trusted={res.get('key_trusted')})"
            )
        return "awseal"

    # Fallback: `cryptography` Ed25519 (hard dependency of `awdk`).
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: PLC0415
            Ed25519PublicKey,
        )
    except ImportError as exc:
        raise FeedpackVerificationError(
            "cryptography is required to verify awseal Ed25519 signatures"
        ) from exc

    sig_hex = str(seal_doc["signature"]).strip().lower()
    try:
        pub_raw = bytes.fromhex(pub_hex)
        sig_raw = bytes.fromhex(sig_hex)
    except ValueError as exc:
        raise FeedpackVerificationError(f"invalid hex in awseal key/signature: {exc}") from exc
    if len(pub_raw) != 32 or len(sig_raw) != 64:
        raise FeedpackVerificationError("invalid Ed25519 public_key or signature length")

    payload = {
        "version": 1,
        "tree_digest": seal_doc["tree_digest"],
        "files": sealed_files,
        "created": seal_doc["created"],
        "subject": seal_doc.get("subject", ""),
        "meta": seal_doc.get("meta") or {},
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    try:
        Ed25519PublicKey.from_public_bytes(pub_raw).verify(sig_raw, canonical)
    except Exception as exc:  # noqa: BLE001
        raise FeedpackVerificationError(f"Ed25519 signature verification failed: {exc}") from exc
    return "cryptography"


def _normalize_archive_member(name: str) -> str:
    raw = (name or "").strip()
    if raw.startswith("./"):
        raw = raw[2:]
    if not raw or raw.startswith("/") or "\\" in raw or "\x00" in raw:
        raise FeedpackVerificationError(f"illegal archive member path: {name!r}")
    parts = raw.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise FeedpackVerificationError(f"path traversal in archive member: {name!r}")
    if not _SAFE_MEMBER_RE.match(raw):
        raise FeedpackVerificationError(f"unsafe characters in archive member: {name!r}")
    return raw


def create_signed_feedpack(
    bundle_path: str | Path,
    *,
    domain: str,
    files: Mapping[str, bytes],
    private_key_hex: str,
    visibility: str = FEED_VISIBILITY_PUBLIC,
    bundle_id: Optional[str] = None,
    created_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a canonical Ed25519 ``awseal``-signed ``.feedpack`` tar.gz archive."""
    from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: PLC0415
        Ed25519PrivateKey,
    )

    clean_domain = (domain or "").strip().lower()
    if clean_domain not in FEED_REGISTRY:
        raise FeedPolicyError(f"unknown feed domain: {domain!r}")
    if visibility not in VALID_VISIBILITIES:
        raise FeedPolicyError(f"invalid visibility: {visibility!r}")
    if not files:
        raise ValueError("feedpack must contain at least one payload file")

    priv_raw = bytes.fromhex(private_key_hex.strip())
    if len(priv_raw) != 32:
        raise ValueError("Ed25519 private_key_hex must be 32 bytes (64 hex chars)")
    priv = Ed25519PrivateKey.from_private_bytes(priv_raw)
    pub_hex = (
        priv.public_key()
        .public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        .hex()
        .lower()
    )

    bid = (bundle_id or f"{clean_domain}-{int(time.time())}-{secrets.token_hex(4)}").strip()
    if not _BUNDLE_ID_RE.match(bid):
        raise ValueError(f"invalid bundle_id: {bid!r}")
    created = created_at or _now_iso()

    data_entries: Dict[str, bytes] = {}
    data_digests: Dict[str, str] = {}
    for rel_name, content in files.items():
        clean_rel = _normalize_archive_member(rel_name)
        member_name = clean_rel if clean_rel.startswith("data/") else f"data/{clean_rel}"
        member_name = _normalize_archive_member(member_name)
        blob = bytes(content)
        data_entries[member_name] = blob
        data_digests[member_name] = hashlib.sha256(blob).hexdigest().lower()

    manifest_obj = {
        "schema": FEEDPACK_SCHEMA,
        "bundle_id": bid,
        "domain": clean_domain,
        "visibility": visibility,
        "created_at": created,
        "files": dict(sorted(data_digests.items())),
    }
    manifest_bytes = (
        json.dumps(manifest_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    ).encode("utf-8")

    sealed_files = {
        "feedpack.manifest.json": hashlib.sha256(manifest_bytes).hexdigest().lower(),
        **data_digests,
    }
    tree_digest = _compute_tree_digest(sealed_files)
    sign_payload = {
        "version": 1,
        "tree_digest": tree_digest,
        "files": dict(sorted(sealed_files.items())),
        "created": created,
        "subject": f"feedpack:{clean_domain}:{bid}",
        "meta": {"domain": clean_domain, "visibility": visibility, "bundle_id": bid},
    }
    canonical = json.dumps(
        sign_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    sig_hex = priv.sign(canonical).hex().lower()
    seal_doc = {
        **sign_payload,
        "public_key": pub_hex,
        "signature": sig_hex,
    }
    seal_bytes = (
        json.dumps(seal_doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    ).encode("utf-8")

    dest = Path(bundle_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dest, "w:gz") as tf:
        all_items: List[Tuple[str, bytes]] = [
            ("feedpack.manifest.json", manifest_bytes),
            ("awseal.json", seal_bytes),
            *sorted(data_entries.items()),
        ]
        for member_name, blob in all_items:
            info = tarfile.TarInfo(name=member_name)
            info.size = len(blob)
            info.mode = 0o444
            info.mtime = 0
            tf.addfile(info, io.BytesIO(blob))

    return {
        "bundle_path": str(dest),
        "bundle_id": bid,
        "domain": clean_domain,
        "visibility": visibility,
        "public_key": pub_hex,
        "tree_digest": tree_digest,
        "files": sorted(data_entries.keys()),
    }


@dataclasses.dataclass(frozen=True)
class FeedpackImportResult:
    """Verified outcome of offline ``.feedpack`` inspection/import."""

    ok: bool
    bundle_id: str
    domain: str
    visibility: str
    tree_digest: str
    public_key: str
    verifier: str
    files: Tuple[str, ...]
    staging_path: str = ""


def _inspect_and_verify_feedpack_members(
    bundle_path: str | Path,
    *,
    pubkey_path: str = DEFAULT_FEEDS_PUBKEY_FILE,
    expected_public_key: str = "",
    allow_operator_only: bool = False,
    on_poisoned: Optional[Callable[[str, str, FeedContentVerdict], None]] = None,
    max_uncompressed_bytes: int = MAX_FEEDPACK_UNCOMPRESSED_BYTES,
) -> Tuple[FeedpackImportResult, Dict[str, bytes], bytes]:
    """Read, validate, and Ed25519-verify a ``.feedpack`` archive entirely in memory."""
    bpath = str(bundle_path or "").strip()
    if not bpath:
        raise FeedpackVerificationError("bundle path is required")
    if os.path.islink(bpath):
        raise FeedpackVerificationError(f"refusing symlink bundle: {bpath}")
    if not os.path.isfile(bpath):
        raise FeedpackVerificationError(f"feedpack bundle not found: {bpath}")
    bsize = os.path.getsize(bpath)
    if bsize <= 0 or bsize > MAX_FEEDPACK_BYTES:
        raise FeedpackVerificationError(
            f"feedpack size {bsize} outside allowed bounds (1..{MAX_FEEDPACK_BYTES})"
        )

    trusted_pub_hex = _load_ed25519_public_key_hex(pubkey_path, expected_public_key)

    members_bytes: Dict[str, bytes] = {}
    total_uncompressed = 0
    try:
        with tarfile.open(bpath, "r:*") as tf:
            infos = tf.getmembers()
            if len(infos) > MAX_FEEDPACK_MEMBERS:
                raise FeedpackVerificationError(
                    f"feedpack exceeds max member count ({MAX_FEEDPACK_MEMBERS})"
                )
            for info in infos:
                if info.isdir():
                    # Validate directory names too so no traversal directories sneak in.
                    if info.name not in (".", "./"):
                        _normalize_archive_member(info.name.rstrip("/"))
                    continue
                if not info.isreg():
                    raise FeedpackVerificationError(
                        f"refusing non-regular member (symlink/hardlink/device): {info.name!r}"
                    )
                norm_name = _normalize_archive_member(info.name)
                if norm_name in members_bytes:
                    raise FeedpackVerificationError(f"duplicate archive member: {norm_name!r}")
                if norm_name not in ("awseal.json", "feedpack.manifest.json") and not (
                    norm_name.startswith("data/") and len(norm_name) > 5
                ):
                    raise FeedpackVerificationError(
                        f"member outside allowed layout: {norm_name!r}"
                    )
                remaining = max_uncompressed_bytes - total_uncompressed
                if int(info.size) < 0 or int(info.size) > remaining:
                    raise FeedpackVerificationError("feedpack uncompressed size limit exceeded")
                fh = tf.extractfile(info)
                if fh is None:
                    raise FeedpackVerificationError(f"cannot read archive member: {norm_name!r}")
                blob = fh.read(remaining + 1)
                if len(blob) > remaining:
                    raise FeedpackVerificationError("feedpack uncompressed size limit exceeded")
                total_uncompressed += len(blob)
                members_bytes[norm_name] = blob
    except FeedpackVerificationError:
        raise
    except (OSError, tarfile.TarError) as exc:
        raise FeedpackVerificationError(f"corrupt or unreadable feedpack archive: {exc}") from exc

    if "awseal.json" not in members_bytes:
        raise FeedpackVerificationError("unsigned feedpack rejected (missing awseal.json)")
    if "feedpack.manifest.json" not in members_bytes:
        raise FeedpackVerificationError("feedpack missing feedpack.manifest.json")

    try:
        seal_doc = json.loads(members_bytes["awseal.json"].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FeedpackVerificationError(f"malformed awseal.json: {exc}") from exc

    actual_files = {
        name: hashlib.sha256(blob).hexdigest().lower()
        for name, blob in members_bytes.items()
        if name != "awseal.json"
    }
    verifier = _verify_awseal_envelope(seal_doc, actual_files, trusted_pub_hex)

    try:
        manifest = json.loads(members_bytes["feedpack.manifest.json"].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FeedpackVerificationError(f"malformed feedpack.manifest.json: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != FEEDPACK_SCHEMA:
        raise FeedpackVerificationError(
            f"feedpack manifest schema must be {FEEDPACK_SCHEMA!r}"
        )

    domain = str(manifest.get("domain") or "").strip().lower()
    if domain not in FEED_REGISTRY:
        raise FeedpackVerificationError(f"unknown feedpack domain: {domain!r}")

    visibility = str(manifest.get("visibility") or "").strip()
    if visibility not in VALID_VISIBILITIES:
        raise FeedpackVerificationError(f"invalid feedpack visibility: {visibility!r}")
    if visibility == FEED_VISIBILITY_OPERATOR and not allow_operator_only:
        raise FeedpackVerificationError(
            "operator_only feedpack refused on customer/public appliance"
        )

    bundle_id = str(manifest.get("bundle_id") or "").strip()
    if not _BUNDLE_ID_RE.match(bundle_id):
        raise FeedpackVerificationError(f"invalid feedpack bundle_id: {bundle_id!r}")

    manifest_files = manifest.get("files")
    if not isinstance(manifest_files, dict) or not manifest_files:
        raise FeedpackVerificationError("feedpack manifest 'files' must be a non-empty object")

    data_members = {k: v for k, v in members_bytes.items() if k.startswith("data/")}
    if set(manifest_files.keys()) != set(data_members.keys()):
        raise FeedpackVerificationError(
            "feedpack manifest files map does not match data/* members"
        )
    for rel, want_sha in manifest_files.items():
        actual_sha = actual_files[rel]
        if not _is_sha256_hex(str(want_sha)) or not hmac.compare_digest(
            actual_sha, str(want_sha).strip().lower()
        ):
            raise FeedpackVerificationError(f"feedpack manifest SHA-256 mismatch for {rel!r}")

    # Canary / CAPTCHA check across all signed data payloads.
    for rel, blob in sorted(data_members.items()):
        verdict = inspect_feed_payload(domain, blob, http_status=200)
        if verdict.status == "poisoned":
            if on_poisoned is not None:
                on_poisoned(domain, bundle_id, verdict)
            raise FeedpackVerificationError(
                f"feedpack payload {rel!r} failed canary inspection: {verdict.reason}"
            )

    result = FeedpackImportResult(
        ok=True,
        bundle_id=bundle_id,
        domain=domain,
        visibility=visibility,
        tree_digest=str(seal_doc["tree_digest"]).strip().lower(),
        public_key=trusted_pub_hex,
        verifier=verifier,
        files=tuple(sorted(data_members.keys())),
    )
    return result, data_members, members_bytes["feedpack.manifest.json"]


def verify_feedpack(
    bundle_path: str | Path,
    *,
    pubkey_path: str = DEFAULT_FEEDS_PUBKEY_FILE,
    expected_public_key: str = "",
    allow_operator_only: bool = False,
    max_uncompressed_bytes: int = MAX_FEEDPACK_UNCOMPRESSED_BYTES,
) -> FeedpackImportResult:
    """Verify an offline ``.feedpack`` bundle without extracting it to disk."""
    res, _data, _manifest = _inspect_and_verify_feedpack_members(
        bundle_path,
        pubkey_path=pubkey_path,
        expected_public_key=expected_public_key,
        allow_operator_only=allow_operator_only,
        max_uncompressed_bytes=max_uncompressed_bytes,
    )
    return res


def _chmod_tree_readonly(root: Path) -> None:
    """Lock extracted staging tree strictly read-only (``0444`` files, ``0555`` dirs)."""
    for dirpath, _dirnames, filenames in os.walk(root, topdown=False):
        for fn in filenames:
            os.chmod(os.path.join(dirpath, fn), 0o444)
        os.chmod(dirpath, 0o555)


def _rmtree_readonly(path: Path) -> None:
    """Remove a previously read-only staging directory cleanly."""
    if not path.exists():
        return
    for dirpath, dirnames, _filenames in os.walk(path, topdown=True):
        with suppress(OSError):
            os.chmod(dirpath, 0o700)
        for dn in dirnames:
            with suppress(OSError):
                os.chmod(os.path.join(dirpath, dn), 0o700)
    shutil.rmtree(path)


def verify_and_import_feedpack(
    bundle_path: str | Path,
    *,
    pubkey_path: str = DEFAULT_FEEDS_PUBKEY_FILE,
    expected_public_key: str = "",
    staging_dir: str = DEFAULT_FEEDS_STAGED_DIR,
    allow_operator_only: bool = False,
    state_path: Optional[str] = DEFAULT_FEEDS_STATE_FILE,
    clock: Callable[[], float] = time.time,
    max_uncompressed_bytes: int = MAX_FEEDPACK_UNCOMPRESSED_BYTES,
) -> FeedpackImportResult:
    """Verify an Ed25519 ``.feedpack`` and atomically extract it into read-only staging."""
    if os.path.islink(staging_dir):
        raise FeedpackVerificationError(f"refusing symlink staging dir: {staging_dir}")

    def _record_poisoned(dom: str, bid: str, verdict: FeedContentVerdict) -> None:
        if state_path:
            FeedHealthStore(state_path=state_path, clock=clock).record_fetch(
                dom,
                verdict,
                source_mode="offline_feedpack",
                bundle_id=bid,
            )

    res, data_members, manifest_bytes = _inspect_and_verify_feedpack_members(
        bundle_path,
        pubkey_path=pubkey_path,
        expected_public_key=expected_public_key,
        allow_operator_only=allow_operator_only,
        on_poisoned=_record_poisoned,
        max_uncompressed_bytes=max_uncompressed_bytes,
    )

    domain_dir = Path(staging_dir) / res.domain
    domain_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(domain_dir, 0o755)

    final_dir = domain_dir / res.bundle_id
    tmp_dir = domain_dir / f".tmp-{res.bundle_id}-{os.getpid()}-{secrets.token_hex(4)}"
    tmp_dir.mkdir(mode=0o700)
    try:
        (tmp_dir / "feedpack.manifest.json").write_bytes(manifest_bytes)
        root_real = tmp_dir.resolve()
        for rel, blob in sorted(data_members.items()):
            dest_file = (tmp_dir / rel).resolve()
            if not dest_file.is_relative_to(root_real):
                raise FeedpackVerificationError(f"extraction path escape blocked: {rel!r}")
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            dest_file.write_bytes(blob)
        _chmod_tree_readonly(tmp_dir)
        if final_dir.exists():
            _rmtree_readonly(final_dir)
        os.replace(tmp_dir, final_dir)
    except Exception:
        _rmtree_readonly(tmp_dir)
        raise

    if state_path:
        store = FeedHealthStore(state_path=state_path, clock=clock)
        total_bytes = sum(len(b) for b in data_members.values())
        store.record_fetch(
            res.domain,
            FeedContentVerdict(
                ok=True,
                status="healthy",
                reason=f"offline feedpack {res.bundle_id} verified ({res.verifier})",
                sha256=res.tree_digest,
                size_bytes=total_bytes,
            ),
            source_mode="offline_feedpack",
            bundle_id=res.bundle_id,
        )

    return dataclasses.replace(res, staging_path=str(final_dir))


def import_incoming_feedpacks(
    incoming_dir: str = DEFAULT_FEEDS_INCOMING_DIR,
    *,
    pubkey_path: str = DEFAULT_FEEDS_PUBKEY_FILE,
    expected_public_key: str = "",
    staging_dir: str = DEFAULT_FEEDS_STAGED_DIR,
    allow_operator_only: bool = False,
    state_path: Optional[str] = DEFAULT_FEEDS_STATE_FILE,
    archive_processed: bool = True,
    clock: Callable[[], float] = time.time,
) -> Dict[str, Any]:
    """Scan ``incoming_dir`` for ``*.feedpack`` bundles, verify, and import each."""
    if not incoming_dir or not os.path.isdir(incoming_dir):
        return {"ok": True, "imported": [], "rejected": []}
    imported: List[Dict[str, Any]] = []
    rejected: List[Dict[str, str]] = []

    def _move_to_bucket(bucket: str, src_path: str, entry_name: str) -> None:
        if not archive_processed:
            return
        qdir = os.path.join(incoming_dir, bucket)
        with suppress(OSError):
            existed = os.path.isdir(qdir)
            os.makedirs(qdir, mode=0o750, exist_ok=True)
            if not existed:
                os.chmod(qdir, 0o750)
            os.replace(src_path, os.path.join(qdir, entry_name))

    for entry in sorted(os.listdir(incoming_dir)):
        if entry.startswith(".") or not entry.endswith(".feedpack"):
            continue
        full = os.path.join(incoming_dir, entry)
        if os.path.islink(full) or not os.path.isfile(full):
            rejected.append({"bundle": entry, "error": "not a regular file"})
            if os.path.islink(full):
                _move_to_bucket(".rejected", full, entry)
            continue
        try:
            res = verify_and_import_feedpack(
                full,
                pubkey_path=pubkey_path,
                expected_public_key=expected_public_key,
                staging_dir=staging_dir,
                allow_operator_only=allow_operator_only,
                state_path=state_path,
                clock=clock,
            )
            imported.append(dataclasses.asdict(res))
            _move_to_bucket(".processed", full, entry)
        except FeedpackVerificationError as exc:
            rejected.append({"bundle": entry, "error": str(exc)})
            _move_to_bucket(".rejected", full, entry)
    return {
        "ok": len(rejected) == 0,
        "imported": imported,
        "rejected": rejected,
    }


# --------------------------------------------------------------------------- CLI


def _cmd_feeds_awwall(args: argparse.Namespace) -> int:
    domains = [args.domain] if getattr(args, "domain", "") else None
    include_op = bool(getattr(args, "include_operator_only", False))
    if args.format == "hosts":
        print(
            format_awwall_hosts(domains=domains, include_operator_only=include_op),
            end="",
        )
    else:
        policy = build_awwall_policy(domains=domains, include_operator_only=include_op)
        print(json.dumps(policy, indent=2, sort_keys=True))
    return 0


def _cmd_feeds_health(args: argparse.Namespace) -> int:
    store = FeedHealthStore(state_path=args.state_file)
    report = store.evaluate_health(
        include_operator_only=bool(getattr(args, "include_operator_only", False))
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"overall_status  {report['overall_status']}")
        for name, info in sorted(report["domains"].items()):
            print(
                f"{name:12} status={info['status']:8} stale={info['stale']} "
                f"poisoned={info['poisoned']} sha256={info['last_sha256'] or '-'}"
            )
    return 0 if report["overall_status"] == "healthy" else 1


def _cmd_feeds_import(args: argparse.Namespace) -> int:
    try:
        res = verify_and_import_feedpack(
            args.bundle,
            pubkey_path=args.pubkey,
            staging_dir=args.staging_dir,
            allow_operator_only=bool(args.allow_operator_only),
            state_path=args.state_file,
        )
    except (FeedpackVerificationError, FeedPolicyError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        else:
            print(f"aitherd feeds import: REFUSED: {exc}")
        return 1

    if args.json:
        print(json.dumps(dataclasses.asdict(res), indent=2, sort_keys=True))
    else:
        print(
            f"aitherd feeds import: OK domain={res.domain} bundle={res.bundle_id} "
            f"staging={res.staging_path}"
        )
    return 0


def _cmd_feeds_verify(args: argparse.Namespace) -> int:
    try:
        res = verify_feedpack(
            args.bundle,
            pubkey_path=args.pubkey,
            allow_operator_only=bool(args.allow_operator_only),
        )
    except (FeedpackVerificationError, FeedPolicyError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        else:
            print(f"aitherd feeds verify: REFUSED: {exc}")
        return 1

    if args.json:
        print(json.dumps(dataclasses.asdict(res), indent=2, sort_keys=True))
    else:
        print(
            f"aitherd feeds verify: OK domain={res.domain} bundle={res.bundle_id} "
            f"verifier={res.verifier}"
        )
    return 0


def _cmd_feeds_list(args: argparse.Namespace) -> int:
    include_op = bool(getattr(args, "include_operator_only", False))
    rows = [
        dataclasses.asdict(pol)
        for pol in FEED_REGISTRY.values()
        if include_op or pol.visibility == FEED_VISIBILITY_PUBLIC
    ]
    if args.json:
        print(json.dumps({"domains": rows}, indent=2, sort_keys=True))
    else:
        for row in rows:
            print(
                f"{row['domain']:10} visibility={row['visibility']:16} "
                f"hosts={','.join(row['allowed_hosts'])}"
            )
    return 0


def register_subcommand(subparsers: Any) -> None:
    """Register the ``feeds`` subcommand group on ``aitherd``."""
    p = subparsers.add_parser(
        "feeds",
        help="Airgap-aware feed egress policy (awwall), health SLA, and signed .feedpack import",
    )
    fsub = p.add_subparsers(dest="feeds_cmd", required=True)

    aw_p = fsub.add_parser("awwall", help="Export per-feed awwall outbound HTTPS allowlist")
    aw_p.add_argument("--format", choices=("json", "hosts"), default="json")
    aw_p.add_argument("--domain", default="", help="Restrict output to one feed domain")
    aw_p.add_argument("--include-operator-only", action="store_true")
    aw_p.set_defaults(func=_cmd_feeds_awwall)

    h_p = fsub.add_parser("health", help="Show per-feed freshness SLA and canary health")
    h_p.add_argument("--state-file", default=DEFAULT_FEEDS_STATE_FILE)
    h_p.add_argument("--include-operator-only", action="store_true")
    h_p.add_argument("--json", action="store_true")
    h_p.set_defaults(func=_cmd_feeds_health)

    imp_p = fsub.add_parser("import", help="Verify and import an offline Ed25519 .feedpack bundle")
    imp_p.add_argument("--bundle", required=True, help="Path to .feedpack tar.gz bundle")
    imp_p.add_argument(
        "--pubkey",
        default=DEFAULT_FEEDS_PUBKEY_FILE,
        help=f"Trusted Ed25519 public key file (default: {DEFAULT_FEEDS_PUBKEY_FILE})",
    )
    imp_p.add_argument("--staging-dir", default=DEFAULT_FEEDS_STAGED_DIR)
    imp_p.add_argument("--state-file", default=DEFAULT_FEEDS_STATE_FILE)
    imp_p.add_argument("--allow-operator-only", action="store_true")
    imp_p.add_argument("--json", action="store_true")
    imp_p.set_defaults(func=_cmd_feeds_import)

    ver_p = fsub.add_parser("verify", help="Verify an offline Ed25519 .feedpack without extracting")
    ver_p.add_argument("--bundle", required=True, help="Path to .feedpack tar.gz bundle")
    ver_p.add_argument(
        "--pubkey",
        default=DEFAULT_FEEDS_PUBKEY_FILE,
        help=f"Trusted Ed25519 public key file (default: {DEFAULT_FEEDS_PUBKEY_FILE})",
    )
    ver_p.add_argument("--allow-operator-only", action="store_true")
    ver_p.add_argument("--json", action="store_true")
    ver_p.set_defaults(func=_cmd_feeds_verify)

    ls_p = fsub.add_parser("list", help="List configured feed domains and visibility classes")
    ls_p.add_argument("--include-operator-only", action="store_true")
    ls_p.add_argument("--json", action="store_true")
    ls_p.set_defaults(func=_cmd_feeds_list)


def is_readonly_tree(path: str | Path) -> bool:
    """Return True if ``path`` and all its files have zero write bits set."""
    root = Path(path)
    if not root.is_dir():
        return False
    for dirpath, _dirnames, filenames in os.walk(root):
        if stat.S_IMODE(os.stat(dirpath).st_mode) & 0o222:
            return False
        for fn in filenames:
            if stat.S_IMODE(os.stat(os.path.join(dirpath, fn)).st_mode) & 0o222:
                return False
    return True


__all__ = [
    "AWWALL_EGRESS_SCHEMA",
    "DEFAULT_FEEDS_INCOMING_DIR",
    "DEFAULT_FEEDS_PUBKEY_FILE",
    "DEFAULT_FEEDS_STAGED_DIR",
    "DEFAULT_FEEDS_STATE_FILE",
    "FEEDPACK_SCHEMA",
    "FEED_DOMAINS",
    "FEED_REGISTRY",
    "FEED_VISIBILITY_OPERATOR",
    "FEED_VISIBILITY_PUBLIC",
    "FeedContentVerdict",
    "FeedHealthStore",
    "FeedPolicy",
    "FeedPolicyError",
    "FeedpackImportResult",
    "FeedpackVerificationError",
    "MAX_FEEDPACK_BYTES",
    "MAX_FEEDPACK_MEMBERS",
    "MAX_FEEDPACK_UNCOMPRESSED_BYTES",
    "VALID_VISIBILITIES",
    "build_awwall_policy",
    "create_signed_feedpack",
    "format_awwall_hosts",
    "get_feed_policy",
    "import_incoming_feedpacks",
    "inspect_feed_payload",
    "is_forbidden_appliance_host",
    "is_readonly_tree",
    "register_subcommand",
    "validate_feed_url",
    "verify_and_import_feedpack",
    "verify_feedpack",
]
