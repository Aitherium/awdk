"""Native ``awdk`` CLI commands for Aither Model Forge, Company Brain, and 4-Tier OS.

Provides three top-level ``adk`` command families plus shared LoRA hotload helpers
reused by ``awzeal lora``:

  1. ``adk forge <xray|build|train|deploy|unload|list|hotload|hotload-unload|sandbox-mint>``
     Customer & operator CLI for AitherModelForge (:8242) and awzeal LoRA hotload (:8126),
     coexisting cleanly with legacy Agent Forge dispatch (``adk forge "<task>"``).

  2. ``adk brain <compile|status>``
     Tenant Company Brain cartridge compilation via live Genesis (:8001) or ``--local``
     in-process ``CompanyBrainCompiler``.

  3. ``adk tier <get|set|plan>``
     Canonical 4-tier sovereign OS posture (``homeos | aitheros | upriseos | fairies``)
     wired to ``awsettings`` ``os.tier`` (``~/.aither/os-tier.json``) and Model Forge
     ``/api/forge/os-tiers`` + ``/api/forge/os-tiers/route``.

Security invariants (fail-closed):
  - Strict trusted-host SSRF guard on all internal/hotload/mint endpoints: unwraps
    IPv4-mapped IPv6 addresses BEFORE checking allowlists/blocklists; blocks protected
    production peers (``100.64.0.6``, ``100.64.0.7``, and hashed peer hostnames),
    link-local/metadata (``169.254.0.0/16``), and RFC 5737 documentation IPs
    (``203.0.113.0/24`` etc.); never attaches internal host secrets to untrusted URLs.
  - ``sandbox-mint --out <path>`` writes ``0600`` owner-only files via ``O_CREAT|O_EXCL|O_NOFOLLOW``
    and ``adk._private_file.restrict_owner_only``, refuses symlinks, ``sealed/`` dirs, and
    ancestors containing ``awseal.json``, and NEVER echoes raw secrets to stdout/stderr.
  - LoRA hotload resolves symlinks before checking ``.gguf``, foreign-tenant paths, and
    ``awseal.json`` cryptographic verification.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from adk._private_file import restrict_owner_only, write_private_text
from adk._tls import tls_verify

logger = logging.getLogger("adk.model_forge_cli")

DEFAULT_MODEL_FORGE_URL = "http://127.0.0.1:8242"
DEFAULT_AWZEAL_ENGINE_URL = "http://127.0.0.1:8126"
DEFAULT_GENESIS_URL = "https://127.0.0.1:8001"
AWSETTINGS_OS_TIER_ENV = "AWSETTINGS_OS_TIER_FILE"
FLEET_CA_BUNDLE_PATH = Path("/etc/aither/tls/ca-bundle-with-fleet.pem")

OS_TIER_ORDER: Tuple[str, ...] = ("homeos", "aitheros", "upriseos", "fairies")

OS_TIER_ALIASES: Dict[str, str] = {
    "homeos": "homeos",
    "home-os": "homeos",
    "home_os": "homeos",
    "home": "homeos",
    "edge": "homeos",
    "aitheros": "aitheros",
    "aither-os": "aitheros",
    "aither_os": "aitheros",
    "aither": "aitheros",
    "workstation": "aitheros",
    "upriseos": "upriseos",
    "uprise-os": "upriseos",
    "uprise_os": "upriseos",
    "uprise": "upriseos",
    "uprizeos": "upriseos",
    "uprize-os": "upriseos",
    "uprize_os": "upriseos",
    "uprize": "upriseos",
    "enterprise": "upriseos",
    "fairies": "fairies",
    "fairiesos": "fairies",
    "fairies-os": "fairies",
    "fairies_os": "fairies",
    "hpc": "fairies",
}

#: Canonical offline fallback profiles mirroring ``os_tier_profiles.py``.
CANONICAL_OS_TIER_PROFILES: Dict[str, Dict[str, Any]] = {
    "homeos": {
        "tier_id": "homeos",
        "rank": 1,
        "display_name": "HomeOS",
        "vram_range_gb": [4, 12],
        "recommended_models": ["AitherBits-4B-Omni", "AitherCore-3B-Omni"],
        "brain": "Hearth Tier-1 Brain",
        "escalation_next": "aitheros",
        "b2_spend_gate": False,
    },
    "aitheros": {
        "tier_id": "aitheros",
        "rank": 2,
        "display_name": "AitherOS",
        "vram_range_gb": [12, 32],
        "recommended_models": ["AitherZeal-35B-v3-Omni", "AitherCore-14B-Omni"],
        "brain": "Personal + Repo Brain + CodeGraph + ForgeIDE",
        "escalation_next": "upriseos",
        "b2_spend_gate": False,
    },
    "upriseos": {
        "tier_id": "upriseos",
        "rank": 3,
        "display_name": "UpriseOS",
        "vram_range_gb": [64, 128],
        "recommended_models": ["AitherZeal-35B-v3-Omni", "AitherGale-95B"],
        "brain": "Tenant Company Brain + Nexus + Strata + Auto-Ontology",
        "escalation_next": "fairies",
        "b2_spend_gate": False,
    },
    "fairies": {
        "tier_id": "fairies",
        "rank": 4,
        "display_name": "Fairies",
        "vram_range_gb": [192, 1024],
        "recommended_models": ["AitherGale-422B", "AitherApex-552B"],
        "brain": "Distributed QAT/Omni Grafting + Swarm100K",
        "escalation_next": None,
        "b2_spend_gate": True,
    },
}

MODEL_FORGE_SUBCOMMANDS: frozenset[str] = frozenset({
    "xray",
    "build",
    "train",
    "deploy",
    "unload",
    "list",
    "hotload",
    "hotload-unload",
    "sandbox-mint",
    "dispatch",
})

#: Protected production tenants that CLI sandbox minting/hotload must never target.
#: Operators may add extra protected tenant IDs via AITHER_PROTECTED_PROD_TENANTS (comma-separated).
PROTECTED_PROD_TENANTS: frozenset[str] = frozenset({
    "tnt_aitherium",
})

def _protected_prod_tenants() -> frozenset[str]:
    extra = {
        t.strip().lower()
        for t in os.environ.get("AITHER_PROTECTED_PROD_TENANTS", "").split(",")
        if t.strip()
    }
    return PROTECTED_PROD_TENANTS | extra


#: SHA-256 digests of additional protected production tenant IDs (hashed so
#: customer identifiers are never shipped in plaintext inside the PyPI wheel).
_PROTECTED_PROD_TENANT_SHA256: frozenset[str] = frozenset({
    "7f4d9a308edec2397fc36b58ffe0ca41853fa7b963de794ff460754ac1d3e3b6",
})

#: Protected production peers blocked from all Model Forge / awzeal CLI traffic.
BLOCKED_PEER_IPS: frozenset[str] = frozenset({
    "100.64.0.6",
    "100.64.0.7",
})

BLOCKED_PEER_HOSTNAMES: frozenset[str] = frozenset({
    "metadata.google.internal",
    "metadata.aws.internal",
})

#: SHA-256 digests of protected peer hostname labels (hashed so customer hostnames
#: are never shipped in plaintext inside the PyPI wheel).
_BLOCKED_PEER_HOSTNAME_SHA256: frozenset[str] = frozenset({
    "de60b6bd2858df52a224e47e3bfa603f81e304723ed91dadeb3afb6e8b6aceb5",
    "e2e95088257d7781ee5bd30e85692b6168e1d4cd4442afd333d7482aa8975386",
})


def _sha256_lower(value: str) -> str:
    return hashlib.sha256(value.strip().lower().encode("utf-8")).hexdigest()


def _is_protected_prod_tenant(tenant_id: str) -> bool:
    low = (tenant_id or "").strip().lower()
    if not low:
        return False
    return low in _protected_prod_tenants() or _sha256_lower(low) in _PROTECTED_PROD_TENANT_SHA256


def _is_blocked_peer_hostname(clean: str) -> bool:
    if clean in BLOCKED_PEER_HOSTNAMES or any(
        clean.startswith(f"{peer}.") for peer in BLOCKED_PEER_HOSTNAMES
    ):
        return True
    first_label = clean.split(".", 1)[0]
    return (
        _sha256_lower(clean) in _BLOCKED_PEER_HOSTNAME_SHA256
        or _sha256_lower(first_label) in _BLOCKED_PEER_HOSTNAME_SHA256
    )

_BLOCKED_CIDRS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)

_TRUSTED_CIDRS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)

_TRUSTED_LOCAL_HOSTNAMES: frozenset[str] = frozenset({
    "localhost",
    "host.docker.internal",
    "host.containers.internal",
})

_TENANT_FORGE_RE = re.compile(r"(?:^|/)forge/([a-z0-9][a-z0-9._-]{1,63})/", re.IGNORECASE)
_TENANT_COLON_RE = re.compile(r"^tenant:([a-z0-9][a-z0-9._-]{1,63}):", re.IGNORECASE)
_TENANT_DIR_RE = re.compile(r"(?:^|/)tenants/([a-z0-9][a-z0-9._-]{1,63})/", re.IGNORECASE)
_TENANT_DOUBLE_DASH_RE = re.compile(
    r"(?:^|/)((?:tnt|tenant)_[a-z0-9][a-z0-9._-]{0,61})--", re.IGNORECASE
)
_SLUG_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SAFE_METADATA_KEYS: frozenset[str] = frozenset({
    "token_id",
    "token_prefix",
    "token_type",
    "token_count",
    "tokens_per_sec",
    "max_tokens",
    "raw_token_redacted",
    "secret_redacted",
})
_SECRET_KEY_MARKERS: Tuple[str, ...] = (
    "token",
    "secret",
    "forge_key",
    "api_key",
    "password",
    "authorization",
    "private_key",
)


# ---------------------------------------------------------------------------
# OS Tier & Tenant Normalization
# ---------------------------------------------------------------------------


def normalize_os_tier(raw: str) -> str:
    """Normalize an OS tier name or alias (e.g. ``UpRizeOS`` -> ``upriseos``)."""
    key = str(raw or "").strip().lower()
    if not key:
        raise ValueError("OS tier must be non-empty")
    resolved = OS_TIER_ALIASES.get(key)
    if resolved is None:
        expected = ", ".join(OS_TIER_ORDER)
        raise ValueError(f"Unknown OS tier {raw!r}; expected one of: {expected}")
    return resolved


def extract_lora_tenant_owner(adapter_ref: Optional[str]) -> Optional[str]:
    """Return owning ``tenant_id`` embedded in a LoRA path or alias, or ``None``."""
    ref = str(adapter_ref or "").strip().replace("\\", "/")
    if not ref:
        return None
    for pat in (_TENANT_FORGE_RE, _TENANT_COLON_RE, _TENANT_DIR_RE, _TENANT_DOUBLE_DASH_RE):
        match = pat.search(ref)
        if match:
            return match.group(1).strip().lower()
    return None


def _normalize_tenant_id(raw: str) -> str:
    tid = str(raw or "").strip()
    if not tid:
        return ""
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$", tid):
        raise ValueError(f"Invalid tenant_id {raw!r}")
    return tid


# ---------------------------------------------------------------------------
# Strict Trusted-Host SSRF Guard & Internal Secret Resolution
# ---------------------------------------------------------------------------


def _parse_ip_unwrapped(host: str) -> Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Parse ``host`` as an IP address, unwrapping IPv4-mapped IPv6 addresses first."""
    clean = host.strip().strip("[]")
    if "%" in clean:
        clean = clean.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(clean)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_blocked_host(host: str) -> Optional[str]:
    """Return a block reason if ``host`` targets a forbidden IP/peer, else ``None``."""
    clean = host.strip().strip("[]").rstrip(".").lower()
    if not clean:
        return "empty host"
    if _is_blocked_peer_hostname(clean):
        return f"protected or blocked host {clean!r}"

    ip = _parse_ip_unwrapped(clean)
    if ip is not None:
        if str(ip) in BLOCKED_PEER_IPS:
            return f"protected production peer {ip}"
        for cidr in _BLOCKED_CIDRS:
            if ip.version == cidr.version and ip in cidr:
                return f"blocked IP range {cidr} ({ip})"
    return None


def is_trusted_internal_url(url: str) -> bool:
    """Return True ONLY for explicit loopback / RFC1918 / non-prod AitherMesh URLs."""
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host or _is_blocked_host(host) is not None:
        return False
    if host in _TRUSTED_LOCAL_HOSTNAMES or host.endswith(".localhost"):
        return True
    ip = _parse_ip_unwrapped(host)
    if ip is None:
        return False
    return any(ip.version == cidr.version and ip in cidr for cidr in _TRUSTED_CIDRS)


def validate_service_url(url: str, *, allow_public: bool = False) -> str:
    """Validate a service base URL against SSRF, blocked peers, and malformed schemes."""
    raw = str(url or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise ValueError("Service URL must be a clean single-line HTTP(S) URL")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme {parsed.scheme!r}; expected http or https")
    if parsed.username or parsed.password:
        raise ValueError("URL credentials (user:pass@host) are forbidden")
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise ValueError(f"Service URL is missing a hostname: {raw!r}")

    blocked = _is_blocked_host(host)
    if blocked is not None:
        raise PermissionError(f"SSRF guard blocked target {host!r}: {blocked}")

    if is_trusted_internal_url(raw):
        return raw.rstrip("/")

    if not allow_public:
        raise PermissionError(
            f"SSRF guard rejected untrusted host {host!r}; only loopback, RFC1918, "
            "or non-prod AitherMesh (100.64.0.0/10 minus .6/.7) hosts are allowed."
        )
    if parsed.scheme != "https":
        raise PermissionError(
            f"Remote non-local endpoint {host!r} requires https:// (refused plaintext http://)"
        )
    return raw.rstrip("/")


def _read_internal_key_from_host() -> str:
    """Read local operator/internal service secret from env or owner-only files."""
    for env_name in ("AITHER_INTERNAL_SECRET", "AITHER_INTERNAL_KEY", "AWZEAL_ADMIN_TOKEN"):
        val = (os.environ.get(env_name) or "").strip()
        if val:
            return val

    home_dir = os.environ.get("HOME") or os.environ.get("USERPROFILE") or ""
    if home_dir:
        key_file = Path(home_dir) / ".aither" / "internal_key.txt"
        if key_file.is_file() and not key_file.is_symlink():
            try:
                val = key_file.read_text(encoding="utf-8", errors="replace").strip()
                if val:
                    return val
            except OSError as exc:
                logger.debug("Could not read %s: %s", key_file, exc)

    env_file = Path("/etc/aither/aitheros-microscheduler.env")
    if env_file.is_file() and not env_file.is_symlink():
        try:
            for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                if k.strip() in ("AITHER_INTERNAL_SECRET", "AITHER_INTERNAL_KEY"):
                    cleaned = v.strip().strip('"').strip("'")
                    if cleaned:
                        return cleaned
        except OSError as exc:
            logger.debug("Could not read %s: %s", env_file, exc)
    return ""


def resolve_internal_headers(url: str) -> Dict[str, str]:
    """Return internal auth headers ONLY when ``url`` passes the trusted-host check.

    Uses ``X-Internal-Key`` and ``X-Aither-Internal-Secret`` (never ``Authorization: Bearer``,
    which Model Forge reserves for customer sandbox tokens).
    """
    if not is_trusted_internal_url(url):
        return {}
    secret = _read_internal_key_from_host()
    if not secret:
        return {}
    return {
        "X-Internal-Key": secret,
        "X-Aither-Internal-Secret": secret,
    }


def load_token_from_file(token_file: str) -> str:
    """Read a customer sandbox bearer token from a local file without echoing it."""
    raw_path = str(token_file or "").strip()
    if not raw_path:
        return ""
    path = Path(raw_path).expanduser()
    if path.is_symlink():
        raise PermissionError(f"Refusing to read token from symlink: {path}")
    if not path.is_file():
        raise FileNotFoundError(f"Token file not found: {path}")
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        raise ValueError(f"Token file is empty: {path}")
    if text.startswith("{"):
        try:
            doc = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"Malformed JSON in token file {path}: {exc}") from exc
        if isinstance(doc, dict):
            for key in ("token", "forge_key", "api_key", "bearer_token"):
                val = str(doc.get(key) or "").strip()
                if val:
                    return val
        raise ValueError(f"Token JSON file {path} is missing a token field")
    return text.splitlines()[0].strip()


# ---------------------------------------------------------------------------
# Secret Redaction & Symlink-Safe 0600 Token Writer
# ---------------------------------------------------------------------------


def redact_secrets(obj: Any) -> Any:
    """Recursively redact raw secret/token values before printing to stdout/stderr."""
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl not in _SAFE_METADATA_KEYS and any(m in kl for m in _SECRET_KEY_MARKERS):
                out[k] = "<redacted>"
            else:
                out[k] = redact_secrets(v)
        return out
    if isinstance(obj, list):
        return [redact_secrets(item) for item in obj]
    return obj


_OS_ROOT_SYMLINKS: frozenset[str] = frozenset({
    "/root",
    "/home",
    "/var",
    "/tmp",
    "/etc",
})


def _has_symlink_component(path: Path) -> bool:
    """Return True if ``path`` or any non-OS-root ancestor component is a symlink."""
    if path.is_symlink():
        return True
    cur = path.parent
    checked: set[str] = set()
    while True:
        key = str(cur)
        if key in checked:
            break
        checked.add(key)
        if cur.is_symlink() and key not in _OS_ROOT_SYMLINKS:
            return True
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def _validate_private_output_path(out_path: Path) -> Path:
    """Refuse symlinks, ``sealed/`` directories, and ancestors containing ``awseal.json``."""
    raw_str = str(out_path).strip()
    if not raw_str:
        raise ValueError("Output path (--out) is required")
    expanded = out_path.expanduser()
    if expanded.exists() and expanded.is_dir():
        raise ValueError(f"Output path must be a file, not a directory: {expanded}")
    if _has_symlink_component(expanded):
        raise PermissionError(f"Refusing symlink in output path: {expanded}")

    abs_path = Path(os.path.abspath(str(expanded)))
    resolved_parent = Path(os.path.realpath(str(abs_path.parent)))
    resolved_target = resolved_parent / abs_path.name

    for candidate in (abs_path, resolved_target):
        for part in candidate.parts:
            if part.lower() == "sealed":
                raise PermissionError(
                    f"Refusing to write secret inside sealed/ directory: {abs_path}"
                )
        cur = candidate.parent
        while True:
            if (cur / "awseal.json").exists():
                raise PermissionError(
                    f"Refusing to write secret inside awseal-signed directory "
                    f"({cur}): {abs_path}"
                )
            if cur.parent == cur:
                break
            cur = cur.parent
    return resolved_target


def write_sandbox_token_file(
    out_path: Path | str,
    payload: Mapping[str, Any],
    *,
    raw_only: bool = False,
    force: bool = False,
) -> Path:
    """Atomically write a minted sandbox token as ``0600`` owner-only with symlink refusal."""
    target = _validate_private_output_path(Path(out_path))
    token_val = str(payload.get("token") or payload.get("forge_key") or "").strip()
    if not token_val:
        raise ValueError("Server response did not contain a sandbox token to save")

    if raw_only:
        content = token_val + "\n"
    else:
        content = json.dumps(dict(payload), indent=2, sort_keys=True) + "\n"

    target.parent.mkdir(parents=True, exist_ok=True)
    if _has_symlink_component(target):
        raise PermissionError(f"Refusing symlink in output path: {target}")

    if force:
        if target.is_symlink():
            raise PermissionError(f"Refusing to overwrite symlink: {target}")
        write_private_text(target, content)
        return target

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(target), flags, 0o600)
    try:
        try:
            restrict_owner_only(target)
        except Exception:
            os.close(fd)
            fd = -1
            try:
                target.unlink()
            except OSError as exc:
                logger.debug("Cleanup failed for %s: %s", target, exc)
            raise
        os.write(fd, content.encode("utf-8"))
        os.fsync(fd)
    finally:
        if fd >= 0:
            os.close(fd)
    return target


# ---------------------------------------------------------------------------
# TLS-Aware HTTP JSON Transport
# ---------------------------------------------------------------------------


def _build_ssl_context(url: str) -> Optional[ssl.SSLContext]:
    """Build an ``ssl.SSLContext`` honoring ``adk._tls.tls_verify()`` + fleet CA bundle."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        return None
    verify = tls_verify()
    if verify is False:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    if isinstance(verify, str) and Path(verify).is_file():
        return ssl.create_default_context(cafile=verify)
    if is_trusted_internal_url(url) and FLEET_CA_BUNDLE_PATH.is_file():
        return ssl.create_default_context(cafile=str(FLEET_CA_BUNDLE_PATH))
    return ssl.create_default_context()


def http_json_request(
    method: str,
    url: str,
    *,
    payload: Optional[Mapping[str, Any]] = None,
    headers: Optional[Mapping[str, str]] = None,
    timeout: float = 30.0,
) -> Tuple[int, Any]:
    """Execute an HTTP(S) JSON request with verified TLS and structured error decoding."""
    req_headers: Dict[str, str] = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data: Optional[bytes] = None
    if payload is not None:
        data = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
    ctx = _build_ssl_context(url)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:  # noqa: S310
            raw = resp.read().decode("utf-8", errors="replace")
            if not raw.strip():
                return int(resp.status), {}
            try:
                return int(resp.status), json.loads(raw)
            except ValueError:
                return int(resp.status), {"raw": raw}
    except urllib.error.HTTPError as exc:
        raw_err = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            body: Any = json.loads(raw_err) if raw_err.strip() else {"error": str(exc.reason)}
        except ValueError:
            body = {"error": raw_err[:400] or str(exc.reason)}
        return int(exc.code), body


def _service_headers(
    base_url: str,
    *,
    tenant_id: str = "",
    token_file: str = "",
    os_tier: str = "",
    include_internal: bool = True,
) -> Dict[str, str]:
    """Assemble request headers without ever leaking internal keys to untrusted hosts."""
    hdrs: Dict[str, str] = {}
    if include_internal:
        hdrs.update(resolve_internal_headers(base_url))
    if token_file:
        bearer = load_token_from_file(token_file)
        if bearer:
            hdrs["Authorization"] = f"Bearer {bearer}"
            hdrs.pop("X-Internal-Key", None)
            hdrs.pop("X-Aither-Internal-Secret", None)
    if tenant_id:
        hdrs["X-Aither-Tenant"] = tenant_id
    if os_tier:
        hdrs["X-Aither-OS-Tier"] = normalize_os_tier(os_tier)
    return hdrs


# ---------------------------------------------------------------------------
# LoRA Path, Tenant Isolation & awseal Verification (Shared with awzeal lora)
# ---------------------------------------------------------------------------


_AWSEAL_DEFAULT_EXCLUDES: frozenset[str] = frozenset({
    "__pycache__",
    ".git",
    ".ruff_cache",
    ".pytest_cache",
    ".DS_Store",
    ".mypy_cache",
    "awseal.json",
})


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _verify_awseal_in_process_crypto(
    bundle_dir: Path,
    lora_name: str,
    seal_file: Path,
    expected_pubkey: str,
) -> Dict[str, Any]:
    """Fail-closed Ed25519 + SHA-256 + tree_digest verification via ``cryptography``."""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PublicKey,
        )
    except ImportError as exc:
        raise PermissionError(
            "Cannot cryptographically verify awseal.json: awseal CLI/package and "
            "cryptography are unavailable; install awseal or pass --no-verify-awseal "
            "for unsigned local dev."
        ) from exc

    try:
        doc = json.loads(seal_file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        raise PermissionError(f"Malformed awseal.json at {seal_file}: {exc}") from exc

    if not isinstance(doc, dict) or doc.get("version") != 1:
        raise PermissionError(f"Unsupported or invalid awseal version at {seal_file}")
    for req in ("tree_digest", "files", "public_key", "signature", "created"):
        if not doc.get(req):
            raise PermissionError(f"Incomplete awseal.json at {seal_file}: missing {req!r}")
    files_map = doc["files"]
    if not isinstance(files_map, dict) or not files_map:
        raise PermissionError(f"Invalid awseal.json files map at {seal_file}")
    if lora_name not in files_map:
        raise PermissionError(
            f"LoRA file {lora_name!r} is not covered by awseal.json at {seal_file}"
        )

    doc_pub = str(doc.get("public_key") or "").strip().lower()
    if not doc_pub:
        raise PermissionError(f"awseal.json at {seal_file} is missing public_key")
    if expected_pubkey and doc_pub != expected_pubkey.strip().lower():
        raise PermissionError(f"awseal public key mismatch for {bundle_dir}")

    # Stream-hash every file under bundle_dir and verify exact file + tree_digest match.
    actual_files: Dict[str, str] = {}
    for entry in sorted(bundle_dir.rglob("*"), key=lambda x: x.relative_to(bundle_dir).as_posix()):
        if not entry.is_file():
            continue
        rel = entry.relative_to(bundle_dir)
        if _AWSEAL_DEFAULT_EXCLUDES & set(rel.parts):
            continue
        actual_files[rel.as_posix()] = _sha256_file(entry)

    if actual_files.get(lora_name) != files_map.get(lora_name):
        raise PermissionError(
            f"awseal SHA-256 mismatch for {lora_name!r} in {bundle_dir}"
        )
    canonical_files = json.dumps(actual_files, sort_keys=True, separators=(",", ":"))
    actual_tree_digest = hashlib.sha256(canonical_files.encode("utf-8")).hexdigest()
    if actual_files != files_map or actual_tree_digest != str(doc["tree_digest"]):
        raise PermissionError(
            f"awseal tree_digest mismatch for {bundle_dir} (artifact modified after sealing)"
        )

    payload = {
        "version": doc["version"],
        "tree_digest": doc["tree_digest"],
        "files": files_map,
        "created": doc["created"],
        "subject": doc.get("subject", ""),
        "meta": doc.get("meta") or {},
    }
    canonical_payload = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    try:
        pub_obj = Ed25519PublicKey.from_public_bytes(bytes.fromhex(doc_pub))
        sig_bytes = bytes.fromhex(str(doc["signature"]).strip())
        pub_obj.verify(sig_bytes, canonical_payload)
    except Exception as exc:
        raise PermissionError(
            f"awseal Ed25519 signature verification failed for {bundle_dir}: {exc}"
        ) from exc

    return {
        "verified": True,
        "skipped": False,
        "seal_file": str(seal_file),
        "verifier": "cryptography_ed25519",
        "public_key": doc_pub,
    }


def _verify_awseal_bundle(
    resolved: Path,
    *,
    awseal_pubkey: str = "",
) -> Dict[str, Any]:
    """Fail-closed cryptographic verification of ``awseal.json`` beside ``resolved``."""
    seal_file = resolved.parent / "awseal.json"
    if not seal_file.is_file() or seal_file.is_symlink():
        raise PermissionError(
            f"awseal.json missing next to {resolved}; seal the cartridge directory with "
            "`awseal sign <dir>` or pass `--no-verify-awseal` for unsigned local dev."
        )
    pubkey = str(awseal_pubkey or os.environ.get("AWSEAL_PUBKEY") or "").strip()

    awseal_bin = shutil.which("awseal")
    if awseal_bin:
        cmd = [awseal_bin, "verify", "--json"]
        if pubkey:
            cmd.extend(["--key", pubkey])
        cmd.append(str(resolved.parent))
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            raise PermissionError(
                f"awseal verification failed for {resolved.parent} "
                f"(exit {proc.returncode}): {detail}"
            )
        return {
            "verified": True,
            "skipped": False,
            "seal_file": str(seal_file),
            "verifier": "awseal_cli",
        }

    # Tier 2: in-process `awseal` Python library when CLI binary is not on PATH.
    try:
        import awseal as _awseal_mod  # type: ignore[import-not-found]
    except ImportError:
        _awseal_mod = None
    if _awseal_mod is not None and hasattr(_awseal_mod, "verify"):
        try:
            res = _awseal_mod.verify(resolved.parent, expect_key=pubkey or None)
        except Exception as exc:
            raise PermissionError(
                f"awseal verification failed for {resolved.parent}: {exc}"
            ) from exc
        if not (
            isinstance(res, dict)
            and res.get("ok") is True
            and res.get("signature_ok") is True
            and res.get("content_ok") is True
            and (not pubkey or res.get("key_trusted") is True)
        ):
            raise PermissionError(
                f"awseal verification failed for {resolved.parent}: {res}"
            )
        return {
            "verified": True,
            "skipped": False,
            "seal_file": str(seal_file),
            "verifier": "awseal_py",
            "public_key": str(res.get("public_key") or ""),
        }

    # Tier 3: fail-closed in-process Ed25519 + SHA-256 + tree_digest via cryptography.
    return _verify_awseal_in_process_crypto(
        resolved.parent, resolved.name, seal_file, pubkey
    )


def validate_lora_path_and_seal(
    lora_path: str,
    *,
    tenant_id: str = "",
    verify_awseal: bool = True,
    awseal_pubkey: str = "",
) -> Dict[str, Any]:
    """Resolve symlinks, enforce `.gguf` + tenant isolation, and verify ``awseal.json``."""
    raw = str(lora_path or "").strip()
    if not raw:
        raise ValueError("LoRA path is required")
    p = Path(raw).expanduser()
    try:
        resolved = p.resolve(strict=True)
    except OSError as exc:
        raise FileNotFoundError(f"LoRA file not found: {p}") from exc

    if not resolved.is_file():
        raise ValueError(f"LoRA path is not a regular file: {resolved}")
    if resolved.suffix.lower() != ".gguf":
        raise ValueError(
            f"Refusing non-GGUF LoRA file after symlink resolution: {resolved.name}"
        )

    eff_tenant = _normalize_tenant_id(tenant_id) if tenant_id else ""
    path_owner = extract_lora_tenant_owner(str(resolved))
    if eff_tenant and path_owner and path_owner != eff_tenant.lower():
        raise PermissionError(
            f"CROSS_TENANT_LORA_FORBIDDEN: path belongs to {path_owner!r}, "
            f"not tenant {eff_tenant!r}"
        )
    if eff_tenant and not _is_protected_prod_tenant(eff_tenant) and _is_protected_prod_tenant(
        path_owner or ""
    ):
        raise PermissionError(
            f"CROSS_TENANT_LORA_FORBIDDEN: protected tenant artifact {path_owner!r}"
        )

    seal_info: Dict[str, Any] = {
        "verified": False,
        "skipped": not verify_awseal,
        "seal_file": None,
    }
    if verify_awseal:
        seal_info = _verify_awseal_bundle(resolved, awseal_pubkey=awseal_pubkey)

    # On ostree/bootc Linux hosts (/srv -> /var/srv), containers mount at /srv/...
    # Preserve the canonical /srv/... prefix when it points to the exact same inode.
    wire_path = str(resolved)
    if wire_path.startswith("/var/srv/"):
        srv_alias = Path("/srv/" + wire_path[len("/var/srv/"):])
        try:
            if srv_alias.is_file() and os.path.samefile(srv_alias, resolved):
                wire_path = str(srv_alias)
        except OSError as exc:
            logger.debug("Could not compare /srv alias %s: %s", srv_alias, exc)

    return {
        "resolved_path": str(resolved),
        "wire_path": wire_path,
        "name": resolved.stem,
        "path_owner": path_owner,
        "awseal": seal_info,
    }


def lora_list(awzeal_url: str = "") -> Tuple[int, Dict[str, Any]]:
    """List hot-loaded LoRA adapters from a trusted local/mesh ``awzeal`` engine."""
    raw_url = (awzeal_url or os.environ.get("AITHER_AWZEAL_URL") or DEFAULT_AWZEAL_ENGINE_URL)
    base = validate_service_url(raw_url, allow_public=False)
    hdrs = resolve_internal_headers(base)
    code, body = http_json_request("GET", f"{base}/lora-adapters", headers=hdrs, timeout=15.0)
    if isinstance(body, list):
        adapters = body
    elif isinstance(body, dict):
        adapters = body.get("adapters") or body.get("data") or body.get("loras") or []
    else:
        adapters = []
    ok = 200 <= code < 300
    return code, {
        "ok": ok,
        "http_status": code,
        "awzeal_url": base,
        "count": len(adapters) if isinstance(adapters, list) else 0,
        "adapters": adapters if isinstance(adapters, list) else [],
        **({} if ok else {"error": body}),
    }


def lora_load(
    lora_path: str,
    *,
    name: str = "",
    tenant_id: str = "",
    scale: float = 1.0,
    awzeal_url: str = "",
    verify_awseal: bool = True,
    awseal_pubkey: str = "",
) -> Tuple[int, Dict[str, Any]]:
    """Verify symlink/tenant/awseal locally and hotload a LoRA into ``awzeal``."""
    raw_url = (awzeal_url or os.environ.get("AITHER_AWZEAL_URL") or DEFAULT_AWZEAL_ENGINE_URL)
    base = validate_service_url(raw_url, allow_public=False)
    checked = validate_lora_path_and_seal(
        lora_path,
        tenant_id=tenant_id,
        verify_awseal=verify_awseal,
        awseal_pubkey=awseal_pubkey,
    )
    payload: Dict[str, Any] = {
        "path": checked.get("wire_path") or checked["resolved_path"],
        "name": (name or checked["name"]).strip(),
        "tenant_id": _normalize_tenant_id(tenant_id) if tenant_id else "",
        "scale": float(scale),
        "verify_awseal": bool(verify_awseal),
    }
    if awseal_pubkey:
        payload["awseal_pubkey"] = str(awseal_pubkey).strip()

    hdrs = resolve_internal_headers(base)
    code, body = http_json_request(
        "POST", f"{base}/v1/loras/load", payload=payload, headers=hdrs, timeout=30.0
    )
    ok = 200 <= code < 300
    result: Dict[str, Any] = {
        "ok": ok,
        "http_status": code,
        "awzeal_url": base,
        "path": checked["resolved_path"],
        "name": payload["name"],
        "awseal": checked["awseal"],
        "response": redact_secrets(body),
    }
    if isinstance(body, dict) and body.get("id") is not None:
        result["id"] = body["id"]
    return code, result


def lora_unload(lora_id: str, *, awzeal_url: str = "") -> Tuple[int, Dict[str, Any]]:
    """Unload a hot-loaded LoRA adapter by id from a trusted ``awzeal`` engine."""
    raw_url = (awzeal_url or os.environ.get("AITHER_AWZEAL_URL") or DEFAULT_AWZEAL_ENGINE_URL)
    base = validate_service_url(raw_url, allow_public=False)
    clean_id = str(lora_id or "").strip()
    if not clean_id or not _SLUG_SAFE_RE.match(clean_id):
        raise ValueError(f"Invalid LoRA adapter id: {lora_id!r}")
    encoded = urllib.parse.quote(clean_id, safe="")
    hdrs = resolve_internal_headers(base)
    code, body = http_json_request(
        "DELETE", f"{base}/v1/loras/{encoded}", headers=hdrs, timeout=20.0
    )
    return code, {
        "ok": 200 <= code < 300,
        "http_status": code,
        "awzeal_url": base,
        "id": clean_id,
        "response": redact_secrets(body),
    }


# ---------------------------------------------------------------------------
# OS Tier Settings Storage (awsettings os.tier <-> ~/.aither/os-tier.json)
# ---------------------------------------------------------------------------


def resolve_os_tier_file(explicit_file: str = "") -> Path:
    """Resolve the active ``os-tier.json`` settings path."""
    if explicit_file:
        return Path(explicit_file).expanduser()
    env_file = (os.environ.get(AWSETTINGS_OS_TIER_ENV) or "").strip()
    if env_file:
        return Path(env_file).expanduser()
    return Path.home() / ".aither" / "os-tier.json"


def _read_awsettings_cli_os_tier() -> Optional[str]:
    """Query ``awsettings --user get os.tier`` when the binary is installed."""
    exe = shutil.which("awsettings")
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "--user", "get", "os.tier"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("awsettings get os.tier failed: %s", exc)
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    if not out or out.lower().startswith("unset"):
        return None
    val = out.splitlines()[-1].strip().strip('"').strip("'")
    if "=" in val:
        val = val.split("=", 1)[1].strip().strip('"').strip("'")
    try:
        return normalize_os_tier(val)
    except ValueError:
        return None


def _sync_awsettings_cli_os_tier(canonical_tier: str) -> Dict[str, Any]:
    """Mirror canonical OS tier to ``awsettings --user set os.tier <tier>`` if installed."""
    exe = shutil.which("awsettings")
    if not exe:
        return {"synced": False, "reason": "awsettings_not_found"}
    try:
        proc = subprocess.run(
            [exe, "--user", "set", "os.tier", canonical_tier],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"synced": False, "reason": str(exc)}
    return {
        "synced": proc.returncode == 0,
        "returncode": proc.returncode,
        "detail": (proc.stdout or proc.stderr or "").strip()[:200],
    }


def read_local_os_tier(explicit_file: str = "") -> Dict[str, Any]:
    """Read active OS tier from env, ``os-tier.json``, and ``awsettings``."""
    path = resolve_os_tier_file(explicit_file)
    defaults: Dict[str, Any] = {
        "version": 1,
        "tier": "aitheros",
        "auto_escalate": True,
        "auto_pull_omni": True,
        "require_awseal": True,
        "b2_spend_gate": True,
        "escalation_target": None,
        "awzeal_url": DEFAULT_AWZEAL_ENGINE_URL,
    }
    source = "default"
    present = False
    settings = dict(defaults)

    if path.is_file():
        present = True
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            try:
                raw = json.loads(text)
            except ValueError as exc:
                raise ValueError(f"Malformed os-tier JSON at {path}: {exc}") from exc
            if not isinstance(raw, dict):
                raise ValueError(f"Expected JSON object in {path}")
            for k, v in raw.items():
                if k == "tier" and v is not None:
                    settings["tier"] = normalize_os_tier(str(v))
                elif k == "escalation_target":
                    settings["escalation_target"] = (
                        normalize_os_tier(str(v))
                        if v is not None and str(v).strip()
                        else None
                    )
                else:
                    settings[k] = v
            source = "os_tier_file"

    if source == "default" and not explicit_file:
        cli_tier = _read_awsettings_cli_os_tier()
        if cli_tier:
            settings["tier"] = cli_tier
            source = "awsettings_cli"

    env_override = (os.environ.get("AITHER_OS_TIER") or "").strip()
    effective_tier = str(settings["tier"])
    if env_override:
        effective_tier = normalize_os_tier(env_override)
        source = "env:AITHER_OS_TIER"

    return {
        "tier": effective_tier,
        "configured_tier": str(settings["tier"]),
        "source": source,
        "path": str(path),
        "present": present,
        "settings": settings,
        "profile": CANONICAL_OS_TIER_PROFILES[effective_tier],
    }


def write_local_os_tier(
    tier: str,
    *,
    explicit_file: str = "",
    sync_awsettings: bool = True,
) -> Dict[str, Any]:
    """Validate and atomically persist canonical ``os.tier`` posture."""
    canonical = normalize_os_tier(tier)
    path = _validate_private_output_path(resolve_os_tier_file(explicit_file))
    previous = "aitheros"
    merged: Dict[str, Any] = {
        "version": 1,
        "tier": canonical,
        "auto_escalate": True,
        "auto_pull_omni": True,
        "require_awseal": True,
        "b2_spend_gate": True,
        "escalation_target": None,
        "awzeal_url": DEFAULT_AWZEAL_ENGINE_URL,
    }
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8", errors="replace") or "{}")
            if isinstance(existing, dict):
                if existing.get("tier"):
                    previous = normalize_os_tier(str(existing["tier"]))
                merged.update(existing)
        except ValueError as exc:
            raise ValueError(f"Malformed os-tier JSON at {path}: {exc}") from exc
    merged["tier"] = canonical
    write_private_text(path, json.dumps(merged, indent=2, sort_keys=True) + "\n")

    awsettings_sync: Dict[str, Any] = {"synced": False, "reason": "skipped"}
    if sync_awsettings and not explicit_file:
        awsettings_sync = _sync_awsettings_cli_os_tier(canonical)

    return {
        "ok": True,
        "tier": canonical,
        "previous_tier": previous,
        "path": str(path),
        "settings": merged,
        "profile": CANONICAL_OS_TIER_PROFILES[canonical],
        "awsettings_sync": awsettings_sync,
    }


# ---------------------------------------------------------------------------
# Output Formatting Helpers
# ---------------------------------------------------------------------------


def _emit(payload: Any, *, as_json: bool, text_lines: Sequence[str] = ()) -> None:
    safe = redact_secrets(payload)
    if as_json:
        print(json.dumps(safe, indent=2, ensure_ascii=False))
        return
    if text_lines:
        for line in text_lines:
            print(line)
    else:
        print(json.dumps(safe, indent=2, ensure_ascii=False))


def _forge_base_url(args: argparse.Namespace, *, allow_public: bool = False) -> str:
    raw = (
        getattr(args, "url", "")
        or getattr(args, "forge_url", "")
        or os.environ.get("AITHER_MODELFORGE_URL")
        or DEFAULT_MODEL_FORGE_URL
    )
    allow_remote = bool(getattr(args, "allow_remote", False)) or allow_public
    return validate_service_url(raw, allow_public=allow_remote)


def _genesis_base_url(args: argparse.Namespace) -> str:
    raw = (
        getattr(args, "genesis_url", "")
        or os.environ.get("AITHER_GENESIS_URL")
        or DEFAULT_GENESIS_URL
    )
    allow_remote = bool(getattr(args, "allow_remote", False))
    return validate_service_url(raw, allow_public=allow_remote)


# ---------------------------------------------------------------------------
# `adk forge` Handlers
# ---------------------------------------------------------------------------


def cmd_forge_xray(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        base = _forge_base_url(args)
        tenant = _normalize_tenant_id(getattr(args, "tenant", ""))
        hdrs = _service_headers(
            base,
            tenant_id=tenant,
            token_file=getattr(args, "token_file", ""),
        )
        payload = {
            "repo_id": str(args.repo_or_path).strip(),
            "lane": str(getattr(args, "lane", "sovereign_local") or "sovereign_local"),
            "profile": str(getattr(args, "profile", "mixed_v3_hadamard") or "mixed_v3_hadamard"),
            "audio_graft": bool(getattr(args, "audio_graft", False)),
            "lora_source": str(getattr(args, "lora_source", "none") or "none"),
            "compute_lane": str(getattr(args, "compute_lane", "auto") or "auto"),
        }
        code, body = http_json_request(
            "POST", f"{base}/api/forge/xray", payload=payload, headers=hdrs, timeout=45.0
        )
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1

    ok = 200 <= code < 300
    lines: List[str] = []
    if ok and isinstance(body, dict):
        lines = [
            f"Model X-Ray : {body.get('repo_id', payload['repo_id'])}",
            f"Architecture: {body.get('architecture', 'unknown')} "
            f"(params={body.get('params_b', '?')}B)",
            f"Lane/Profile: {payload['lane']} / {payload['profile']}",
            f"Est. VRAM   : {body.get('estimated_vram_gb', body.get('vram_gb', '?'))} GB",
        ]
    else:
        lines = [f"Error (HTTP {code}): {redact_secrets(body)}"]
    _emit(body, as_json=as_json, text_lines=lines)
    return 0 if ok else 1


def cmd_forge_build(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        base = _forge_base_url(args)
        tenant = _normalize_tenant_id(getattr(args, "tenant", ""))
        os_tier = normalize_os_tier(args.os_tier) if getattr(args, "os_tier", "") else ""
        hdrs = _service_headers(
            base,
            tenant_id=tenant,
            token_file=getattr(args, "token_file", ""),
            os_tier=os_tier,
        )
        payload: Dict[str, Any] = {
            "tenant_id": tenant,
            "role": str(getattr(args, "role", "") or getattr(args, "name", "") or "expert"),
            "name": str(getattr(args, "name", "") or getattr(args, "role", "") or "expert"),
            "base_model": str(getattr(args, "base_model", "") or ""),
            "compression_profile": str(
                getattr(args, "compression_profile", "") or "h128_ptq2_a32"
            ),
            "lane": str(getattr(args, "lane", "") or "sovereign_local"),
            "vision_mmproj": bool(getattr(args, "vision_mmproj", False)),
            "audio_proj": bool(getattr(args, "audio_proj", False)),
            "dry_run": bool(getattr(args, "dry_run", False)),
        }
        if os_tier:
            payload["os_tier"] = os_tier
        if getattr(args, "dataset", ""):
            payload["dataset_jsonl"] = str(Path(args.dataset).expanduser())
        if getattr(args, "company_brain_bundle", ""):
            payload["company_brain_bundle"] = str(Path(args.company_brain_bundle).expanduser())
        if getattr(args, "rank", 0):
            payload["rank"] = int(args.rank)
        if getattr(args, "steps", 0):
            payload["steps"] = int(args.steps)

        code, body = http_json_request(
            "POST",
            f"{base}/api/forge/build-cartridge",
            payload=payload,
            headers=hdrs,
            timeout=120.0,
        )
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1

    ok = 200 <= code < 300
    lines: List[str] = []
    if ok and isinstance(body, dict):
        lines = [
            f"Build Status: {body.get('status', 'ok')} (job_id={body.get('job_id', '-')})",
            f"Tenant/Role : {body.get('tenant_id', tenant)} / {payload['role']}",
            f"Artifact    : {body.get('lora_gguf_path', body.get('artifact_path', '-'))}",
        ]
    else:
        lines = [f"Error (HTTP {code}): {redact_secrets(body)}"]
    _emit(body, as_json=as_json, text_lines=lines)
    return 0 if ok else 1


def cmd_forge_deploy(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        base = _forge_base_url(args)
        tenant = _normalize_tenant_id(getattr(args, "tenant", ""))
        os_tier = normalize_os_tier(args.os_tier) if getattr(args, "os_tier", "") else ""
        hdrs = _service_headers(
            base,
            tenant_id=tenant,
            token_file=getattr(args, "token_file", ""),
            os_tier=os_tier,
        )
        slug = str(getattr(args, "slug", "") or "").strip()
        gguf = str(getattr(args, "gguf", "") or "").strip()
        job_id = str(getattr(args, "job_id", "") or "").strip()
        if not slug or (not gguf and not job_id):
            raise ValueError("--slug and either --gguf or --job-id are required")
        payload: Dict[str, Any] = {
            "slug": slug,
            "gguf_path": gguf,
            "job_id": job_id,
            "tenant_id": tenant,
            "lane": str(getattr(args, "lane", "sovereign_local") or "sovereign_local"),
            "register_router": not bool(getattr(args, "no_router", False)),
            "strata_publish": not bool(getattr(args, "no_strata", False)),
            "dry_run": bool(getattr(args, "dry_run", False)),
        }
        if os_tier:
            payload["os_tier"] = os_tier
        for attr, key in (
            ("lora", "lora_path"),
            ("mmproj", "mmproj_path"),
            ("audio_proj", "audio_proj_path"),
            ("whisper_gguf", "whisper_gguf_path"),
            ("existing_endpoint", "existing_endpoint_url"),
        ):
            val = getattr(args, attr, "")
            if val:
                payload[key] = str(val)
        if getattr(args, "port", None) is not None:
            payload["port"] = int(args.port)

        code, body = http_json_request(
            "POST", f"{base}/api/forge/deploy", payload=payload, headers=hdrs, timeout=60.0
        )
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1

    ok = 200 <= code < 300
    lines: List[str] = []
    if ok and isinstance(body, dict):
        lines = [
            f"Deployed    : {body.get('model_id', slug)}",
            f"Endpoint    : {body.get('openai_endpoint', body.get('endpoint', '-'))}",
            f"LoRA Adapter: {body.get('lora_adapter_id', '-')}",
            f"OS Tier     : {body.get('os_tier', os_tier or '-')}",
        ]
    else:
        lines = [f"Error (HTTP {code}): {redact_secrets(body)}"]
    _emit(body, as_json=as_json, text_lines=lines)
    return 0 if ok else 1


def cmd_forge_unload(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        base = _forge_base_url(args)
        tenant = _normalize_tenant_id(getattr(args, "tenant", ""))
        slug = str(args.slug or "").strip()
        if not slug or not _SLUG_SAFE_RE.match(slug):
            raise ValueError(f"Invalid deployment slug: {slug!r}")
        hdrs = _service_headers(
            base,
            tenant_id=tenant,
            token_file=getattr(args, "token_file", ""),
        )
        encoded = urllib.parse.quote(slug, safe="")
        query = f"?tenant_id={urllib.parse.quote(tenant, safe='')}" if tenant else ""
        code, body = http_json_request(
            "DELETE",
            f"{base}/api/forge/deployments/{encoded}{query}",
            headers=hdrs,
            timeout=30.0,
        )
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1

    ok = 200 <= code < 300
    lines = (
        [f"Unloaded deployment: {slug}"]
        if ok
        else [f"Error (HTTP {code}): {redact_secrets(body)}"]
    )
    _emit(body, as_json=as_json, text_lines=lines)
    return 0 if ok else 1


def cmd_forge_list(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        base = _forge_base_url(args)
        tenant = _normalize_tenant_id(getattr(args, "tenant", ""))
        hdrs = _service_headers(
            base,
            tenant_id=tenant,
            token_file=getattr(args, "token_file", ""),
        )
        query = f"?tenant_id={urllib.parse.quote(tenant, safe='')}" if tenant else ""
        code, deps_body = http_json_request(
            "GET", f"{base}/api/forge/deployments{query}", headers=hdrs, timeout=20.0
        )
        out: Any = deps_body
        if getattr(args, "jobs", False) and 200 <= code < 300:
            j_code, jobs_body = http_json_request(
                "GET", f"{base}/api/forge/jobs{query}", headers=hdrs, timeout=20.0
            )
            out = {
                "ok": True,
                "deployments": deps_body,
                "jobs": jobs_body if 200 <= j_code < 300 else {"error": jobs_body},
            }
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1

    ok = 200 <= code < 300
    lines: List[str] = []
    if ok:
        dep_items = (
            deps_body.get("deployments", [])
            if isinstance(deps_body, dict)
            else (deps_body if isinstance(deps_body, list) else [])
        )
        lines.append(f"Model Forge Deployments ({len(dep_items)}) [{base}]:")
        if not dep_items:
            lines.append("  (none)")
        for item in dep_items:
            if isinstance(item, dict):
                mid = item.get("model_id") or item.get("slug") or "?"
                st = item.get("status") or "active"
                ep = item.get("openai_endpoint") or item.get("endpoint") or ""
                lines.append(f"  - {mid} [{st}] {ep}")
    else:
        lines = [f"Error (HTTP {code}): {redact_secrets(deps_body)}"]
    _emit(out, as_json=as_json, text_lines=lines)
    return 0 if ok else 1


def cmd_forge_hotload(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        code, res = lora_load(
            args.lora_path,
            name=getattr(args, "name", "") or "",
            tenant_id=getattr(args, "tenant", "") or "",
            scale=float(getattr(args, "scale", 1.0)),
            awzeal_url=getattr(args, "awzeal_url", "") or "",
            verify_awseal=not bool(getattr(args, "no_verify_awseal", False)),
            awseal_pubkey=getattr(args, "awseal_pubkey", "") or "",
        )
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1

    ok = bool(res.get("ok"))
    lines = (
        [
            f"Hotloaded LoRA: {res.get('name')} (id={res.get('id', '?')})",
            f"  path   : {res.get('path')}",
            f"  awseal : verified={res.get('awseal', {}).get('verified')}",
            f"  engine : {res.get('awzeal_url')}",
        ]
        if ok
        else [f"Error (HTTP {code}): {redact_secrets(res)}"]
    )
    _emit(res, as_json=as_json, text_lines=lines)
    return 0 if ok else 1


def cmd_forge_hotload_unload(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        code, res = lora_unload(
            args.lora_id,
            awzeal_url=getattr(args, "awzeal_url", "") or "",
        )
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1

    ok = bool(res.get("ok"))
    lines = (
        [f"Unloaded LoRA id={res['id']} from {res['awzeal_url']}"]
        if ok
        else [f"Error (HTTP {code}): {redact_secrets(res)}"]
    )
    _emit(res, as_json=as_json, text_lines=lines)
    return 0 if ok else 1


def cmd_forge_sandbox_mint(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        base = _forge_base_url(args, allow_public=False)
        if not is_trusted_internal_url(base):
            raise PermissionError("sandbox-mint is restricted to trusted internal endpoints")
        tenant = _normalize_tenant_id(args.tenant)
        if not tenant:
            raise ValueError("--tenant is required")
        if _is_protected_prod_tenant(tenant):
            raise PermissionError(
                f"Refusing to mint sandbox token for protected tenant {tenant!r}"
            )
        out_arg = str(getattr(args, "out", "") or "").strip()
        if not out_arg:
            raise ValueError(
                "--out <path> is required (raw sandbox tokens are never printed to stdout)"
            )
        # Pre-validate destination BEFORE calling server so we fail fast on symlinks/sealed/.
        _validate_private_output_path(Path(out_arg))

        hdrs = resolve_internal_headers(base)
        payload: Dict[str, Any] = {
            "tenant_id": tenant,
            "label": str(getattr(args, "label", "") or f"cli-{tenant}"),
            "ttl_hours": float(getattr(args, "ttl_hours", 168.0)),
            "rpm_limit": int(getattr(args, "rpm_limit", 30)),
            "max_concurrent_jobs": int(getattr(args, "max_concurrent_jobs", 1)),
            "max_disk_gb": float(getattr(args, "max_disk_gb", 2.0)),
            "max_jobs": int(getattr(args, "max_jobs", 20)),
            "suppress_raw_token": False,
        }
        code, body = http_json_request(
            "POST",
            f"{base}/api/forge/sandbox/mint",
            payload=payload,
            headers=hdrs,
            timeout=30.0,
        )
        if not (200 <= code < 300) or not isinstance(body, dict):
            safe_err = redact_secrets(body)
            _emit(
                {"ok": False, "http_status": code, "error": safe_err},
                as_json=as_json,
                text_lines=[f"Error (HTTP {code}): {safe_err}"],
            )
            return 1

        saved = write_sandbox_token_file(
            out_arg,
            body,
            raw_only=bool(getattr(args, "raw", False)),
            force=bool(getattr(args, "force", False)),
        )
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1

    summary = {
        "ok": True,
        "tenant_id": body.get("tenant_id", tenant),
        "token_id": body.get("token_id", ""),
        "label": body.get("label", payload["label"]),
        "expires_at": body.get("expires_at", ""),
        "output_path": str(saved),
        "permissions": "0600",
        "raw_token_redacted": True,
    }
    lines = [
        f"Minted sandbox token for tenant '{summary['tenant_id']}'",
        f"  token_id    : {summary['token_id'] or '-'}",
        f"  expires_at  : {summary['expires_at'] or '-'}",
        f"  saved_to    : {summary['output_path']} (mode 0600, raw secret redacted)",
    ]
    _emit(summary, as_json=as_json, text_lines=lines)
    return 0


# ---------------------------------------------------------------------------
# `adk brain` Handlers (Genesis Company Brain + `--local` Compiler Fallback)
# ---------------------------------------------------------------------------


def _compile_company_brain_local(args: argparse.Namespace, tenant: str) -> Dict[str, Any]:
    """Run ``CompanyBrainCompiler`` in-process when ``--local`` is requested."""
    aitheros_root = (os.environ.get("AITHEROS_ROOT") or "").strip()
    candidates = [
        Path(aitheros_root) if aitheros_root else None,
        Path(__file__).resolve().parents[2] / "AitherOS",
        Path("/opt/AitherOS"),
    ]
    for cand in candidates:
        if cand is not None and (
            cand / "lib" / "knowledge" / "company_brain_compiler.py"
        ).is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            break

    try:
        from lib.knowledge.company_brain_compiler import (  # type: ignore[import-not-found]
            CompanyBrainCompiler,
        )
    except ImportError as exc:
        raise RuntimeError(
            "CompanyBrainCompiler requires an AitherOS monorepo checkout on PYTHONPATH"
        ) from exc

    out_dir = getattr(args, "output_dir", "") or ""
    compiler = CompanyBrainCompiler(
        output_dir=Path(out_dir).expanduser() if out_dir else None,
    )
    res = compiler.compile_tenant(
        tenant_id=tenant,
        role=str(getattr(args, "role", "tenant-expert") or "tenant-expert"),
        include_strata=not bool(getattr(args, "no_strata", False)),
        include_lyrawiki=not bool(getattr(args, "no_lyrawiki", False)),
        include_auto_ontology=not bool(getattr(args, "no_auto_ontology", False)),
        include_nexus=not bool(getattr(args, "no_nexus", False)),
        include_awmine=bool(getattr(args, "include_awmine", False)),
    )
    if hasattr(res, "to_dict"):
        return dict(res.to_dict())
    if isinstance(res, dict):
        return res
    return {"ok": True, "tenant_id": tenant, "result": str(res)}


def cmd_brain_compile(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        tenant = _normalize_tenant_id(args.tenant)
        if not tenant:
            raise ValueError("--tenant is required")
        if bool(getattr(args, "local", False)):
            res = _compile_company_brain_local(args, tenant)
            lines = [
                f"Company Brain compiled locally for tenant '{tenant}'",
                f"  bundle : {res.get('bundle_path', res.get('output_path', '-'))}",
                f"  rows   : {res.get('total_rows', res.get('row_count', '-'))}",
            ]
            _emit(res, as_json=as_json, text_lines=lines)
            return 0

        base = _genesis_base_url(args)
        base_id = str(getattr(args, "base_id", "") or tenant).strip()
        encoded_base = urllib.parse.quote(base_id, safe="")
        hdrs = _service_headers(
            base,
            tenant_id=tenant,
            token_file=getattr(args, "token_file", ""),
        )
        payload: Dict[str, Any] = {
            "why": str(getattr(args, "why", "") or "adk brain compile"),
            "tenant_id": tenant,
            "role": str(getattr(args, "role", "tenant-expert") or "tenant-expert"),
            "include_strata": not bool(getattr(args, "no_strata", False)),
            "include_lyrawiki": not bool(getattr(args, "no_lyrawiki", False)),
            "include_auto_ontology": not bool(getattr(args, "no_auto_ontology", False)),
            "include_nexus": not bool(getattr(args, "no_nexus", False)),
            "include_awmine": bool(getattr(args, "include_awmine", False)),
            "trigger_replication": not bool(getattr(args, "no_replication", False)),
            "schema_filter": str(getattr(args, "schema_filter", "") or ""),
        }
        code, body = http_json_request(
            "POST",
            f"{base}/company-brain/bases/{encoded_base}/compile-cartridge",
            payload=payload,
            headers=hdrs,
            timeout=120.0,
        )
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1

    ok = 200 <= code < 300
    lines = (
        [
            f"Company Brain compiled via Genesis ({base_id} / {tenant})",
            f"  bundle_id : {body.get('bundle_id', '-') if isinstance(body, dict) else '-'}",
            f"  rows      : {body.get('total_rows', '-') if isinstance(body, dict) else '-'}",
        ]
        if ok
        else [f"Error (HTTP {code}): {redact_secrets(body)}"]
    )
    _emit(body, as_json=as_json, text_lines=lines)
    return 0 if ok else 1


def cmd_brain_status(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    tenant = ""
    try:
        tenant = _normalize_tenant_id(getattr(args, "tenant", ""))
        if bool(getattr(args, "local", False)):
            roots = [
                Path.home() / ".aither" / "company-brain",
                Path("/srv/aither-models/company-brain"),
            ]
            bundles: List[str] = []
            for root in roots:
                if root.is_dir():
                    for p in sorted(root.rglob("*.json")):
                        if tenant and tenant.lower() not in str(p).lower():
                            continue
                        bundles.append(str(p))
            payload = {"ok": True, "mode": "local", "tenant_id": tenant, "bundles": bundles}
            lines = [f"Local Company Brain bundles ({len(bundles)}):"] + [
                f"  - {b}" for b in bundles[:25]
            ]
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0

        base = _genesis_base_url(args)
        hdrs = _service_headers(
            base,
            tenant_id=tenant,
            token_file=getattr(args, "token_file", ""),
        )
        base_id = str(getattr(args, "base_id", "") or tenant).strip()
        if base_id:
            enc = urllib.parse.quote(base_id, safe="")
            code, body = http_json_request(
                "GET", f"{base}/company-brain/bases/{enc}/bundles", headers=hdrs, timeout=20.0
            )
        else:
            code, body = http_json_request(
                "GET", f"{base}/company-brain/bases", headers=hdrs, timeout=20.0
            )
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1

    ok = 200 <= code < 300
    lines: List[str] = []
    if ok and isinstance(body, dict):
        items = body.get("bundles") or body.get("bases") or []
        kind = "bundles" if "bundles" in body else "bases"
        lines.append(f"Company Brain {kind} ({len(items)}) [{base}]:")
        for item in items[:25]:
            if isinstance(item, dict):
                ident = item.get("bundle_id") or item.get("base_id") or item.get("id") or "?"
                title = item.get("title") or item.get("status") or ""
                lines.append(f"  - {ident} {title}".rstrip())
    else:
        lines = [f"Error (HTTP {code}): {redact_secrets(body)}"]
    _emit(body, as_json=as_json, text_lines=lines)
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# `adk tier` Handlers (`get | set | plan`)
# ---------------------------------------------------------------------------


def cmd_tier_get(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        local = read_local_os_tier(getattr(args, "file", "") or "")
        live_profile: Optional[Dict[str, Any]] = None
        if not bool(getattr(args, "offline", False)):
            try:
                base = _forge_base_url(args)
                hdrs = resolve_internal_headers(base)
                q = urllib.parse.urlencode({"tier": local["tier"]})
                code, body = http_json_request(
                    "GET", f"{base}/api/forge/os-tiers?{q}", headers=hdrs, timeout=4.0
                )
                if 200 <= code < 300 and isinstance(body, dict):
                    live_profile = body
            except Exception as exc:
                logger.debug("Live :8242 os-tiers lookup skipped: %s", exc)
        out = {
            "ok": True,
            **local,
            "live_forge": live_profile,
        }
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1

    prof = local["profile"]
    lines = [
        f"Active OS Tier : {local['tier']} ({prof['display_name']})",
        f"Source         : {local['source']} ({local['path']})",
        f"Models         : {', '.join(prof['recommended_models'])}",
        f"Brain Posture  : {prof['brain']}",
        f"Escalation Next: {prof['escalation_next'] or 'top of ladder'}",
    ]
    _emit(out, as_json=as_json, text_lines=lines)
    return 0


def cmd_tier_set(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        res = write_local_os_tier(
            args.tier,
            explicit_file=getattr(args, "file", "") or "",
            sync_awsettings=not bool(getattr(args, "no_sync_awsettings", False)),
        )
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 2

    lines = [
        f"OS Tier updated: {res['previous_tier']} -> {res['tier']} "
        f"({res['profile']['display_name']})",
        f"Saved to       : {res['path']} (0600)",
        f"awsettings sync: {res['awsettings_sync'].get('synced')}",
    ]
    _emit(res, as_json=as_json, text_lines=lines)
    return 0


def cmd_tier_plan(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        local = read_local_os_tier(getattr(args, "file", "") or "")
        active_tier = (
            normalize_os_tier(args.tier) if getattr(args, "tier", "") else local["tier"]
        )
        task_profile = str(getattr(args, "task_profile", "") or "").strip()
        vram_gb = getattr(args, "vram_gb", None)
        b2_approved = bool(getattr(args, "b2_approved", False))

        live_tiers: Optional[Dict[str, Any]] = None
        route_decision: Optional[Dict[str, Any]] = None
        if not bool(getattr(args, "offline", False)):
            try:
                base = _forge_base_url(args)
                hdrs = resolve_internal_headers(base)
                q_params: Dict[str, str] = {"tier": active_tier}
                if task_profile:
                    q_params["task_profile"] = task_profile
                if vram_gb is not None:
                    q_params["local_vram_gb"] = str(vram_gb)
                code, body = http_json_request(
                    "GET",
                    f"{base}/api/forge/os-tiers?{urllib.parse.urlencode(q_params)}",
                    headers=hdrs,
                    timeout=5.0,
                )
                if 200 <= code < 300 and isinstance(body, dict):
                    live_tiers = body
                if task_profile or vram_gb is not None or b2_approved:
                    route_payload: Dict[str, Any] = {
                        "tier": active_tier,
                        "task_profile": {
                            "name": task_profile or "interactive",
                            "b2_spend_approved": b2_approved,
                        },
                    }
                    if vram_gb is not None:
                        route_payload["local_vram_gb"] = float(vram_gb)
                    r_code, r_body = http_json_request(
                        "POST",
                        f"{base}/api/forge/os-tiers/route",
                        payload=route_payload,
                        headers=hdrs,
                        timeout=5.0,
                    )
                    if 200 <= r_code < 300 and isinstance(r_body, dict):
                        route_decision = r_body
            except Exception as exc:
                logger.debug("Live :8242 os-tiers plan skipped: %s", exc)

        plan = {
            "ok": True,
            "active_tier": active_tier,
            "ladder": list(OS_TIER_ORDER),
            "settings": local["settings"],
            "profiles": CANONICAL_OS_TIER_PROFILES,
            "live_forge": live_tiers,
            "route_decision": route_decision,
            "b2_approved": b2_approved,
        }
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1

    lines = [
        f"AitherOS 4-Tier Escalation Plan (active: {active_tier})",
        "  Ladder: homeos -> aitheros -> upriseos -> fairies",
    ]
    for tid in OS_TIER_ORDER:
        p = CANONICAL_OS_TIER_PROFILES[tid]
        marker = "*" if tid == active_tier else " "
        models = ", ".join(p["recommended_models"])
        gate = " [B2 gate]" if p["b2_spend_gate"] else ""
        lines.append(
            f"  {marker} {tid:<10s} {p['vram_range_gb'][0]:>3}-{p['vram_range_gb'][1]:<4} GB  "
            f"{models}{gate}"
        )
    if route_decision:
        target = route_decision.get("target_tier") or route_decision.get("tier") or active_tier
        lines.append(f"  Route Decision: target_tier={target} (b2_approved={b2_approved})")
    _emit(plan, as_json=as_json, text_lines=lines)
    return 0


# ---------------------------------------------------------------------------
# Parser Wiring & Legacy `adk forge "<task>"` Compatibility
# ---------------------------------------------------------------------------


def normalize_forge_argv(raw_argv: Sequence[str]) -> List[str]:
    """Preserve backward-compatible ``adk forge "<task>"`` alongside Model Forge subcommands."""
    argv = list(raw_argv)
    if not argv or argv[0] != "forge":
        return argv
    rest = argv[1:]
    if not rest or rest[0] in ("-h", "--help"):
        return argv
    if rest[0] in MODEL_FORGE_SUBCOMMANDS:
        return argv
    # Rewrite legacy `adk forge "<task>" [--agent ...]` -> `adk forge dispatch "<task>" ...`
    return ["forge", "dispatch", *rest]


def register_parsers(sub: Any) -> None:
    """Register ``adk forge``, ``adk brain``, and ``adk tier`` onto top-level ``adk``."""
    # 1. adk forge (Model Forge + backward-compatible legacy Agent Forge dispatch)
    forge_p = sub.add_parser(
        "forge",
        help="Aither Model Forge (xray|build|deploy|unload|list|hotload|mint) & Agent Forge",
    )
    forge_sub = forge_p.add_subparsers(dest="forge_command")

    # Legacy Agent Forge dispatch
    disp_p = forge_sub.add_parser(
        "dispatch",
        help="Dispatch agent task to Genesis /forge/dispatch (legacy `adk forge <task>`)",
    )
    disp_p.add_argument("task", help="Task description (quoted string)")
    disp_p.add_argument(
        "--agent", default="demiurge", help="Agent to dispatch to (default: demiurge)"
    )
    disp_p.add_argument("--effort", type=int, default=5, help="Effort level 1-10 (default: 5)")
    disp_p.add_argument("--watch", action="store_true", dest="watch", help="Stream progress")
    disp_p.add_argument(
        "--no-watch", action="store_false", dest="watch", help="Don't stream progress"
    )
    disp_p.set_defaults(watch=True)

    def _add_common_forge_flags(
        p: argparse.ArgumentParser, *, allow_remote: bool = True
    ) -> None:
        p.add_argument(
            "--url", default="", help=f"Model Forge URL (default: {DEFAULT_MODEL_FORGE_URL})"
        )
        p.add_argument("--tenant", default="", help="Tenant ID (X-Aither-Tenant)")
        p.add_argument("--token-file", default="", help="Path to 0600 sandbox token file")
        if allow_remote:
            p.add_argument(
                "--allow-remote",
                action="store_true",
                help="Allow public HTTPS Model Forge URL (never sends internal host secrets)",
            )
        p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    xray_p = forge_sub.add_parser(
        "xray", help="Inspect model architecture, VRAM, and compression fit"
    )
    xray_p.add_argument("repo_or_path", help="Hugging Face repo ID or local GGUF/model path")
    xray_p.add_argument(
        "--lane", default="sovereign_local", help="Execution lane (default: sovereign_local)"
    )
    xray_p.add_argument(
        "--profile", default="mixed_v3_hadamard", help="Quantization/compression profile"
    )
    xray_p.add_argument(
        "--audio-graft", action="store_true", help="Include Whisper 12.5Hz audio graft"
    )
    xray_p.add_argument("--lora-source", default="none", help="LoRA data source hint")
    xray_p.add_argument("--compute-lane", default="auto", help="Compute lane (auto|local_gpu|cpu)")
    _add_common_forge_flags(xray_p)

    build_p = forge_sub.add_parser(
        "build",
        aliases=["train"],
        help="Build & train a tenant Expert LoRA / Omni cartridge on Model Forge",
    )
    build_p.add_argument("--role", default="", help="Expert role slug (e.g. support-analyst)")
    build_p.add_argument("--name", default="", help="Cartridge name")
    build_p.add_argument("--base-model", default="", help="Base model ID or local GGUF path")
    build_p.add_argument(
        "--compression-profile",
        default="h128_ptq2_a32",
        help="Compression profile (h128_ptq2_a32 | zipf_mckp_v3)",
    )
    build_p.add_argument("--dataset", default="", help="Local JSONL training dataset path")
    build_p.add_argument(
        "--company-brain-bundle", default="", help="Compiled Company Brain bundle path"
    )
    build_p.add_argument("--os-tier", default="", help="OS tier (homeos|aitheros|upriseos|fairies)")
    build_p.add_argument(
        "--vision-mmproj", action="store_true", help="Graft Vision mmproj companion"
    )
    build_p.add_argument("--audio-proj", action="store_true", help="Graft Whisper audio projector")
    build_p.add_argument(
        "--lane", default="sovereign_local", help="Build lane (default: sovereign_local)"
    )
    build_p.add_argument("--rank", type=int, default=0, help="Optional LoRA rank override")
    build_p.add_argument("--steps", type=int, default=0, help="Optional training steps override")
    build_p.add_argument("--dry-run", action="store_true", help="Validate plan without training")
    _add_common_forge_flags(build_p)

    dep_p = forge_sub.add_parser("deploy", help="Deploy a forged model / LoRA cartridge")
    dep_p.add_argument("--slug", required=True, help="Deployment slug")
    dep_p.add_argument("--gguf", default="", help="Local GGUF model path")
    dep_p.add_argument("--job-id", default="", help="Completed forge build job ID")
    dep_p.add_argument("--lora", default="", help="LoRA adapter .gguf path")
    dep_p.add_argument("--mmproj", default="", help="Vision mmproj .gguf path")
    dep_p.add_argument("--audio-proj", default="", help="Audio projector path")
    dep_p.add_argument("--whisper-gguf", default="", help="Whisper GGUF path")
    dep_p.add_argument("--port", type=int, default=None, help="Dedicated serving port override")
    dep_p.add_argument(
        "--os-tier", default="", help="OS tier posture (homeos|aitheros|upriseos|fairies)"
    )
    dep_p.add_argument("--lane", default="sovereign_local", help="Deployment lane")
    dep_p.add_argument(
        "--existing-endpoint", default="", help="Existing awzeal endpoint for LoRA hotload"
    )
    dep_p.add_argument(
        "--no-router", action="store_true", help="Skip MicroScheduler (:8150) registration"
    )
    dep_p.add_argument("--no-strata", action="store_true", help="Skip Strata manifest publish")
    dep_p.add_argument(
        "--dry-run", action="store_true", help="Validate deployment without starting"
    )
    _add_common_forge_flags(dep_p)

    un_p = forge_sub.add_parser("unload", help="Unload / remove a deployed Model Forge model")
    un_p.add_argument("slug", help="Deployment slug to unload")
    _add_common_forge_flags(un_p)

    ls_p = forge_sub.add_parser("list", help="List Model Forge deployments (and optionally jobs)")
    ls_p.add_argument("--jobs", action="store_true", help="Also list recent forge build jobs")
    _add_common_forge_flags(ls_p)

    hl_p = forge_sub.add_parser(
        "hotload", help="Verify awseal and hot-mount a LoRA .gguf onto awzeal (:8126)"
    )
    hl_p.add_argument("lora_path", help="Path to local .lora.gguf file")
    hl_p.add_argument("--name", default="", help="Adapter display name")
    hl_p.add_argument(
        "--tenant", default="", help="Owning tenant ID (enforces tenant path isolation)"
    )
    hl_p.add_argument("--scale", type=float, default=1.0, help="LoRA scale factor (default: 1.0)")
    hl_p.add_argument(
        "--awzeal-url",
        default="",
        help=f"Trusted awzeal engine URL (default: {DEFAULT_AWZEAL_ENGINE_URL})",
    )
    hl_p.add_argument("--awseal-pubkey", default="", help="Expected publisher Ed25519 pubkey hex")
    hl_p.add_argument(
        "--no-verify-awseal",
        action="store_true",
        help="Skip local awseal signature requirement (unsigned local dev only)",
    )
    hl_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    hlu_p = forge_sub.add_parser(
        "hotload-unload", help="Unload a hot-mounted LoRA adapter from awzeal (:8126)"
    )
    hlu_p.add_argument("lora_id", help="Loaded LoRA adapter ID")
    hlu_p.add_argument(
        "--awzeal-url",
        default="",
        help=f"Trusted awzeal engine URL (default: {DEFAULT_AWZEAL_ENGINE_URL})",
    )
    hlu_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    mint_p = forge_sub.add_parser(
        "sandbox-mint",
        help="Operator-only: mint a tenant sandbox token to a 0600 file (never prints secret)",
    )
    mint_p.add_argument("--tenant", required=True, help="Target tenant ID (non-prod)")
    mint_p.add_argument(
        "--out", required=True, help="Output file path (created 0600; symlinks refused)"
    )
    mint_p.add_argument("--label", default="", help="Token label")
    mint_p.add_argument(
        "--ttl-hours", type=float, default=168.0, help="Token TTL in hours (default: 168)"
    )
    mint_p.add_argument(
        "--rpm-limit", type=int, default=30, help="Requests/minute limit (default: 30)"
    )
    mint_p.add_argument("--max-concurrent-jobs", type=int, default=1, help="Max concurrent jobs")
    mint_p.add_argument(
        "--max-disk-gb", type=float, default=2.0, help="Disk quota in GiB (default: 2.0)"
    )
    mint_p.add_argument("--max-jobs", type=int, default=20, help="Max total jobs (default: 20)")
    mint_p.add_argument("--raw", action="store_true", help="Write raw token string instead of JSON")
    mint_p.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing regular file (still refuses symlinks)",
    )
    mint_p.add_argument(
        "--url", default="", help=f"Trusted Model Forge URL (default: {DEFAULT_MODEL_FORGE_URL})"
    )
    mint_p.add_argument(
        "--json", action="store_true", help="Machine-readable redacted JSON summary"
    )

    # 2. adk brain (Company Brain compile | status)
    brain_p = sub.add_parser(
        "brain",
        help="Compile and inspect Tenant Company Brain cartridges (Genesis :8001 or --local)",
    )
    brain_sub = brain_p.add_subparsers(dest="brain_command")

    bc_p = brain_sub.add_parser("compile", help="Compile a tenant Company Brain cartridge bundle")
    bc_p.add_argument("--tenant", required=True, help="Tenant ID to compile")
    bc_p.add_argument(
        "--base-id", default="", help="Genesis Company Brain base_id (default: tenant)"
    )
    bc_p.add_argument("--role", default="tenant-expert", help="Target LoRA expert role")
    bc_p.add_argument("--why", default="adk brain compile", help="Audit reason recorded by Genesis")
    bc_p.add_argument("--output-dir", default="", help="Output directory when using --local")
    bc_p.add_argument(
        "--local", action="store_true", help="Compile locally via CompanyBrainCompiler"
    )
    bc_p.add_argument(
        "--genesis-url", default="", help=f"Genesis URL (default: {DEFAULT_GENESIS_URL})"
    )
    bc_p.add_argument("--token-file", default="", help="Optional bearer token file")
    bc_p.add_argument("--allow-remote", action="store_true", help="Allow remote HTTPS Genesis URL")
    bc_p.add_argument("--no-strata", action="store_true", help="Exclude Strata documents")
    bc_p.add_argument("--no-lyrawiki", action="store_true", help="Exclude LyraWiki pages")
    bc_p.add_argument("--no-auto-ontology", action="store_true", help="Exclude Auto-Ontology")
    bc_p.add_argument("--no-nexus", action="store_true", help="Exclude Nexus knowledge")
    bc_p.add_argument("--include-awmine", action="store_true", help="Include awmine dataset slices")
    bc_p.add_argument("--no-replication", action="store_true", help="Skip mesh replication trigger")
    bc_p.add_argument("--schema-filter", default="", help="Optional ontology schema filter")
    bc_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    bs_p = brain_sub.add_parser("status", help="Inspect Company Brain bases and compiled bundles")
    bs_p.add_argument("--tenant", default="", help="Optional tenant ID filter")
    bs_p.add_argument("--base-id", default="", help="Specific Company Brain base_id")
    bs_p.add_argument("--local", action="store_true", help="Inspect local compiled bundle files")
    bs_p.add_argument(
        "--genesis-url", default="", help=f"Genesis URL (default: {DEFAULT_GENESIS_URL})"
    )
    bs_p.add_argument("--token-file", default="", help="Optional bearer token file")
    bs_p.add_argument("--allow-remote", action="store_true", help="Allow remote HTTPS Genesis URL")
    bs_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # 3. adk tier (get | set | plan)
    tier_p = sub.add_parser(
        "tier",
        help="Manage sovereign 4-tier OS posture (homeos | aitheros | upriseos | fairies)",
    )
    tier_sub = tier_p.add_subparsers(dest="tier_command")

    tg_p = tier_sub.add_parser("get", help="Show active OS tier from awsettings / os-tier.json")
    tg_p.add_argument("--file", default="", help="Override os-tier.json path")
    tg_p.add_argument(
        "--forge-url", default="", help=f"Model Forge URL (default: {DEFAULT_MODEL_FORGE_URL})"
    )
    tg_p.add_argument("--offline", action="store_true", help="Skip live :8242 enrichment")
    tg_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    ts_p = tier_sub.add_parser("set", help="Set active OS tier (homeos|aitheros|upriseos|fairies)")
    ts_p.add_argument(
        "tier", help="Target OS tier (homeos|aitheros|upriseos|fairies; UpRizeOS accepted)"
    )
    ts_p.add_argument("--file", default="", help="Override os-tier.json path")
    ts_p.add_argument(
        "--no-sync-awsettings",
        action="store_true",
        help="Skip `awsettings --user set os.tier`",
    )
    ts_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    tp_p = tier_sub.add_parser(
        "plan", help="Show 4-tier escalation plan and optional routing decision"
    )
    tp_p.add_argument("--tier", default="", help="Simulate starting from a specific OS tier")
    tp_p.add_argument(
        "--task-profile", default="", help="Task profile to route (e.g. hpc_qat, coding)"
    )
    tp_p.add_argument("--vram-gb", type=float, default=None, help="Local GPU VRAM in GB")
    tp_p.add_argument(
        "--b2-approved", action="store_true", help="Mark B2 Decision Card spend as approved"
    )
    tp_p.add_argument("--file", default="", help="Override os-tier.json path")
    tp_p.add_argument(
        "--forge-url", default="", help=f"Model Forge URL (default: {DEFAULT_MODEL_FORGE_URL})"
    )
    tp_p.add_argument("--offline", action="store_true", help="Use offline canonical profiles only")
    tp_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # 4. adk fairies (domains | catalog | plan | shard-bench | status)
    fr_p = sub.add_parser(
        "fairies",
        help="FAIRIES AI/LLM/Inference mesh training & sharded eval scheduler (default AI domain)",
    )
    fr_sub = fr_p.add_subparsers(dest="fairies_command")

    def _add_fairies_common_flags(
        p: argparse.ArgumentParser, *, allow_offline: bool = True
    ) -> None:
        p.add_argument("--forge-url", default="", help="Model Forge URL")
        p.add_argument("--tenant", default="", help="Optional tenant ID scope")
        p.add_argument("--token-file", default="", help="Path to sandbox/bearer token file")
        p.add_argument("--allow-remote", action="store_true", help="Allow non-loopback Forge URL")
        if allow_offline:
            p.add_argument("--offline", action="store_true", help="Run locally without Forge HTTP")
        p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    fd_p = fr_sub.add_parser(
        "domains",
        help="Show canonical 4-domain ownership (fairies|uprizeos|aitheros|homeos)",
    )
    _add_fairies_common_flags(fd_p, allow_offline=True)

    fc_p = fr_sub.add_parser(
        "catalog",
        help="List farmable QAT recipes & LoRA cartridges grouped by FAIRIES VRAM lane",
    )
    _add_fairies_common_flags(fc_p, allow_offline=True)

    fp_p = fr_sub.add_parser(
        "plan",
        help="Dry-run VRAM-tiered FAIRIES mesh training schedule across owned GPUs",
    )
    fp_p.add_argument("--nodes-json", required=True, help="JSON file of mesh GPU nodes")
    fp_p.add_argument("--jobs-json", required=True, help="JSON file of FAIRIES jobs")
    fp_p.add_argument("--enforce-capacity", action="store_true", help="Cap active jobs per node")
    _add_fairies_common_flags(fp_p, allow_offline=True)

    fs_p = fr_sub.add_parser(
        "shard-bench",
        help="Build throughput-weighted sharded AitherBench plan across eligible mesh GPUs",
    )
    fs_p.add_argument("--nodes-json", required=True, help="JSON file of mesh GPU nodes")
    fs_p.add_argument("--model", required=True, help="Served model ID (e.g. aitherzeal-35b-v2.2)")
    fs_p.add_argument("--min-vram-gb", type=float, default=9.5, help="Min VRAM per shard node")
    fs_p.add_argument("--output-dir", default="/tmp/fairies_aitherbench", help="Shard output dir")
    _add_fairies_common_flags(fs_p, allow_offline=True)

    fst_p = fr_sub.add_parser("status", help="Inspect live FAIRIES mesh node pool & job queue")
    _add_fairies_common_flags(fst_p, allow_offline=False)


def _load_fairies_monorepo_module(module_name: str, rel_parts: Tuple[str, ...]) -> Any:
    """Probe AitherOS monorepo roots before dynamically importing an optional local module."""
    import importlib

    aitheros_root = (os.environ.get("AITHEROS_ROOT") or "").strip()
    candidates = [
        Path(aitheros_root) if aitheros_root else None,
        Path(__file__).resolve().parents[2] / "AitherOS",
        Path("/opt/AitherOS"),
    ]
    for cand in candidates:
        if cand is not None and cand.joinpath(*rel_parts).is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            break
    return importlib.import_module(module_name)


def _try_fairies_live_request(
    args: argparse.Namespace,
    method: str,
    path: str,
    *,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 6.0,
) -> Tuple[str, int, Any]:
    """Call live Model Forge fail-closed on SSRF/HTTP errors.

    Allows offline fallback ONLY on dial/network errors. Returns ``(outcome, status_code, body)``
    where ``outcome`` is one of:
      - ``"ok"``: live server returned 2xx JSON dict
      - ``"http_error"``: live server answered with non-2xx (MUST NOT fall back offline)
      - ``"unreachable"``: network/dial error (caller may fall back offline)
    Raises ``PermissionError`` / ``ValueError`` directly on SSRF or invalid URL/tenant.
    """
    # Validate URL & tenant OUTSIDE the network-error catch so SSRF/protected-peer
    # rejections fail closed instead of silently falling back to offline mode.
    base = _forge_base_url(args)
    tenant = _normalize_tenant_id(getattr(args, "tenant", ""))
    hdrs = _service_headers(
        base,
        tenant_id=tenant,
        token_file=getattr(args, "token_file", ""),
        os_tier="fairies",
    )
    try:
        code, resp = http_json_request(
            method, f"{base}{path}", payload=payload, headers=hdrs, timeout=timeout
        )
    except (OSError, urllib.error.URLError) as exc:
        logger.debug("live %s unreachable, eligible for offline fallback: %s", path, exc)
        return "unreachable", 0, None
    if 200 <= code < 300 and isinstance(resp, dict):
        return "ok", code, resp
    if code == 0:
        return "unreachable", 0, None
    return "http_error", code, resp


def _offline_fairies_domains() -> Dict[str, Any]:
    try:
        otp = _load_fairies_monorepo_module(
            "lib.cognitive.os_tier_profiles", ("lib", "cognitive", "os_tier_profiles.py")
        )
        return {"ok": True, **otp.get_product_domain_ownership()}
    except ImportError:
        return {
            "ok": True,
            "schema_version": "aitheros.product_domains.v1",
            "default_ai_inference_tier": "fairies",
            "domains": {
                "fairies": {
                    "tier_id": "fairies",
                    "display_name": "FAIRIES",
                    "audience": "AI / LLM / Inference / Training / Mesh GPU Compute",
                    "default_for_llm_ai_inference": True,
                },
                "uprizeos": {
                    "tier_id": "uprizeos",
                    "display_name": "UprizeOS",
                    "audience": "Enterprise Services & Apps",
                    "default_for_llm_ai_inference": False,
                },
                "aitheros": {
                    "tier_id": "aitheros",
                    "display_name": "AitherOS",
                    "audience": "Developer Services & Apps, awdk, awsh",
                    "default_for_llm_ai_inference": False,
                },
                "homeos": {
                    "tier_id": "homeos",
                    "display_name": "HomeOS",
                    "audience": "Personal Services & Apps, Families",
                    "default_for_llm_ai_inference": False,
                },
            },
        }


def cmd_fairies_domains(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    body: Optional[Dict[str, Any]] = None
    if not getattr(args, "offline", False):
        try:
            outcome, code, resp = _try_fairies_live_request(
                args, "GET", "/api/fairies/domains", timeout=4.0
            )
        except Exception as exc:
            _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
            return 1
        if outcome == "ok":
            body = resp
        elif outcome == "http_error":
            _emit(
                resp if isinstance(resp, dict) else {"ok": False, "status": code, "error": resp},
                as_json=as_json,
                text_lines=[f"Error (HTTP {code}): {redact_secrets(resp)}"],
            )
            return 1
    if body is None:
        body = _offline_fairies_domains()
    domains = body.get("domains") if isinstance(body.get("domains"), dict) else {}
    lines = [
        f"Default LLM/AI/Inference Tier: {body.get('default_ai_inference_tier', 'fairies')}"
    ]
    for tid in ("fairies", "uprizeos", "aitheros", "homeos"):
        d = domains.get(tid) or {}
        lines.append(f"  {tid:<10} | {d.get('audience', '-')}")
    _emit(body, as_json=as_json, text_lines=lines)
    return 0


def cmd_fairies_catalog(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    body: Optional[Dict[str, Any]] = None
    if not getattr(args, "offline", False):
        try:
            outcome, code, resp = _try_fairies_live_request(
                args, "GET", "/api/fairies/mesh/catalog", timeout=6.0
            )
        except Exception as exc:
            _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
            return 1
        if outcome == "ok":
            body = resp
        elif outcome == "http_error":
            _emit(
                resp if isinstance(resp, dict) else {"ok": False, "status": code, "error": resp},
                as_json=as_json,
                text_lines=[f"Error (HTTP {code}): {redact_secrets(resp)}"],
            )
            return 1
    if body is None:
        try:
            fms = _load_fairies_monorepo_module(
                "lib.training.fairies_mesh_scheduler",
                ("lib", "training", "fairies_mesh_scheduler.py"),
            )
            body = {"ok": True, **fms.discover_farmable_catalog()}
        except ImportError as exc:
            err_msg = (
                "Offline catalog requires an AitherOS monorepo checkout (set AITHEROS_ROOT) "
                f"or a live Model Forge server (--forge-url): {exc}"
            )
            _emit(
                {"ok": False, "error": err_msg},
                as_json=as_json,
                text_lines=[f"Error: {err_msg}"],
            )
            return 2
    lines = [
        f"FAIRIES Catalog (owner={body.get('owner_tier', 'fairies')}, "
        f"recipes={body.get('recipes_scanned', 0)}, "
        f"cartridges={body.get('cartridges_scanned', 0)})"
    ]
    for lane in body.get("lanes") or []:
        lines.append(
            f"  {lane.get('lane', '-'):<20} count={lane.get('count', 0)}"
        )
    _emit(body, as_json=as_json, text_lines=lines)
    return 0


def cmd_fairies_plan(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        nodes = json.loads(Path(args.nodes_json).read_text(encoding="utf-8"))
        jobs = json.loads(Path(args.jobs_json).read_text(encoding="utf-8"))
        payload = {
            "nodes": nodes,
            "jobs": jobs,
            "enforce_capacity": bool(getattr(args, "enforce_capacity", False)),
        }
        body: Optional[Dict[str, Any]] = None
        if not getattr(args, "offline", False):
            outcome, code, resp = _try_fairies_live_request(
                args, "POST", "/api/fairies/mesh/plan", payload=payload, timeout=10.0
            )
            if outcome == "ok":
                body = resp
            elif outcome == "http_error":
                err_obj = (
                    resp
                    if isinstance(resp, dict)
                    else {"ok": False, "status": code, "error": resp}
                )
                _emit(
                    err_obj,
                    as_json=as_json,
                    text_lines=[f"Error (HTTP {code}): {redact_secrets(resp)}"],
                )
                return 1
        if body is None:
            try:
                fms = _load_fairies_monorepo_module(
                    "lib.training.fairies_mesh_scheduler",
                    ("lib", "training", "fairies_mesh_scheduler.py"),
                )
            except ImportError as exc:
                err_msg = (
                    "Offline FAIRIES planning requires an AitherOS monorepo checkout "
                    f"(set AITHEROS_ROOT) or a live Model Forge server (--forge-url): {exc}"
                )
                _emit(
                    {"ok": False, "error": err_msg},
                    as_json=as_json,
                    text_lines=[f"Error: {err_msg}"],
                )
                return 2
            plan = fms.plan_fairies_mesh_schedule(
                jobs,
                nodes,
                enforce_capacity=bool(getattr(args, "enforce_capacity", False)),
            )
            body = {"ok": True, **plan.to_dict()}
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1
    lines = [
        f"FAIRIES Mesh Plan: assigned={body.get('assigned_count', 0)} "
        f"unassigned={body.get('unassigned_count', 0)} "
        f"spend=${body.get('total_hourly_spend_usd', 0.0):.2f}/hr"
    ]
    for asgn in body.get("assignments") or []:
        lines.append(
            f"  {asgn.get('job_id')} [{asgn.get('vram_lane')}] -> "
            f"{asgn.get('node_id')} ({asgn.get('node_gpu_name')}, {asgn.get('node_vram_gb')}GB)"
        )
    _emit(body, as_json=as_json, text_lines=lines)
    return 0


def cmd_fairies_shard_bench(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        nodes = json.loads(Path(args.nodes_json).read_text(encoding="utf-8"))
        payload = {
            "nodes": nodes,
            "model": args.model,
            "min_vram_gb": float(args.min_vram_gb),
            "output_dir": args.output_dir,
            "raw_weights": True,
        }
        body: Optional[Dict[str, Any]] = None
        if not getattr(args, "offline", False):
            outcome, code, resp = _try_fairies_live_request(
                args, "POST", "/api/fairies/mesh/shard-bench", payload=payload, timeout=10.0
            )
            if outcome == "ok":
                body = resp
            elif outcome == "http_error":
                err_obj = (
                    resp
                    if isinstance(resp, dict)
                    else {"ok": False, "status": code, "error": resp}
                )
                _emit(
                    err_obj,
                    as_json=as_json,
                    text_lines=[f"Error (HTTP {code}): {redact_secrets(resp)}"],
                )
                return 1
        if body is None:
            try:
                fms = _load_fairies_monorepo_module(
                    "lib.training.fairies_mesh_scheduler",
                    ("lib", "training", "fairies_mesh_scheduler.py"),
                )
            except ImportError as exc:
                err_msg = (
                    "Offline sharded AitherBench planning requires an AitherOS monorepo checkout "
                    f"(set AITHEROS_ROOT) or a live Model Forge server (--forge-url): {exc}"
                )
                _emit(
                    {"ok": False, "error": err_msg},
                    as_json=as_json,
                    text_lines=[f"Error: {err_msg}"],
                )
                return 2
            splan = fms.plan_sharded_aitherbench(
                nodes,
                model=args.model,
                min_vram_gb=float(args.min_vram_gb),
                output_dir=args.output_dir,
            )
            body = {"ok": True, **splan.to_dict()}
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1
    shards = body.get("shards") or []
    lines = [
        f"FAIRIES Sharded AitherBench: model={body.get('model')} "
        f"items={body.get('total_items')} shards={len(shards)} "
        f"fp={body.get('suite_fingerprint') or '-'}"
    ]
    for sh in shards:
        lines.append(
            f"  shard {sh.get('shard_index')}: {sh.get('node_id')} "
            f"({sh.get('item_count')} items, weight={sh.get('tps_weight')})"
        )
    _emit(body, as_json=as_json, text_lines=lines)
    return 0 if shards else 2


def cmd_fairies_status(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        base = _forge_base_url(args)
        tenant = _normalize_tenant_id(getattr(args, "tenant", ""))
        hdrs = _service_headers(
            base,
            tenant_id=tenant,
            token_file=getattr(args, "token_file", ""),
            os_tier="fairies",
        )
        code, body = http_json_request(
            "GET", f"{base}/api/fairies/mesh/status", headers=hdrs, timeout=6.0
        )
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=as_json, text_lines=[f"Error: {exc}"])
        return 1
    ok = 200 <= code < 300 and isinstance(body, dict)
    lines = (
        [
            f"FAIRIES Mesh Status: online_nodes={body.get('nodes_online', 0)}/"
            f"{body.get('nodes_total', 0)} jobs={body.get('job_counts', {})}"
        ]
        if ok
        else [f"Error (HTTP {code}): {redact_secrets(body)}"]
    )
    _emit(body, as_json=as_json, text_lines=lines)
    return 0 if ok else 1


def dispatch_forge(args: argparse.Namespace, legacy_dispatch_fn: Any) -> int:
    """Route ``adk forge <subcommand>`` to Model Forge or legacy Agent Forge."""
    subcmd = getattr(args, "forge_command", None)
    if subcmd == "dispatch":
        return int(legacy_dispatch_fn(args))
    handlers = {
        "xray": cmd_forge_xray,
        "build": cmd_forge_build,
        "train": cmd_forge_build,
        "deploy": cmd_forge_deploy,
        "unload": cmd_forge_unload,
        "list": cmd_forge_list,
        "hotload": cmd_forge_hotload,
        "hotload-unload": cmd_forge_hotload_unload,
        "sandbox-mint": cmd_forge_sandbox_mint,
    }
    handler = handlers.get(subcmd or "")
    if handler is None:
        print(
            "Usage: adk forge {xray|build|train|deploy|unload|list|hotload|"
            'hotload-unload|sandbox-mint|"<agent task>"}',
            file=sys.stderr,
        )
        return 1
    return handler(args)


def dispatch_brain(args: argparse.Namespace) -> int:
    """Route ``adk brain <compile|status>``."""
    subcmd = getattr(args, "brain_command", None)
    if subcmd == "compile":
        return cmd_brain_compile(args)
    if subcmd == "status":
        return cmd_brain_status(args)
    print("Usage: adk brain {compile --tenant <id> | status}", file=sys.stderr)
    return 1


def dispatch_tier(args: argparse.Namespace) -> int:
    """Route ``adk tier <get|set|plan>``."""
    subcmd = getattr(args, "tier_command", None)
    if subcmd == "get":
        return cmd_tier_get(args)
    if subcmd == "set":
        return cmd_tier_set(args)
    if subcmd == "plan":
        return cmd_tier_plan(args)
    print("Usage: adk tier {get | set <homeos|aitheros|uprizeos|fairies> | plan}", file=sys.stderr)
    return 1


def dispatch_fairies(args: argparse.Namespace) -> int:
    """Route ``adk fairies <domains|catalog|plan|shard-bench|status>``."""
    subcmd = getattr(args, "fairies_command", None)
    handlers = {
        "domains": cmd_fairies_domains,
        "catalog": cmd_fairies_catalog,
        "plan": cmd_fairies_plan,
        "shard-bench": cmd_fairies_shard_bench,
        "status": cmd_fairies_status,
    }
    handler = handlers.get(subcmd or "")
    if handler is None:
        print(
            "Usage: adk fairies {domains|catalog|plan|shard-bench|status}",
            file=sys.stderr,
        )
        return 1
    return handler(args)
