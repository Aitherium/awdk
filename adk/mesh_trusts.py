"""Unified Mesh Creation & openAW Control Plane / Trust Management CLI (`adk mesh`).

Provides three first-class subcommand trees under ``adk mesh``:

- ``adk mesh init`` — delegates cleanly to ``awtunnel mesh init`` to bootstrap a
  self-hosted Headscale control plane (or prints exact install guidance and exits 2
  when ``awtunnel`` is not installed).
- ``adk mesh planes {list,create,delete}`` — manages multi-plane Sovereign Mesh
  control planes via openAW's ``/api/mesh/planes`` REST API.
- ``adk mesh trusts {list,create,bundle,killswitch,delete}`` — manages fail-closed
  One-Way Sovereign Mesh Trusts, compiled nftables/split-DNS bundles, and instant
  kill-switch controls via openAW's ``/api/mesh/trusts`` REST API.

Security invariants (fail closed):
- Always sends ``User-Agent: awdk-cli/1.0`` (never Python's default ``Python-urllib``
  which Cloudflare blocks with Error 1010) and ``Origin: <base-origin>`` on writes.
- Strict HTTPS-only + SSRF validation on ``--base-url`` and ``--server-url``
  (blocks cleartext ``http://``, loopback, RFC1918 private, CGNAT, link-local /
  cloud metadata, embedded userinfo credentials, and DNS-rebinding private IPs).
- Strict no-redirect HTTP handler: refuses all 3xx responses so Bearer credentials
  are never leaked or redirected across origins.
- Strict ID allow-lists (``pln_...``, ``trs_...``) before interpolating URL paths.
- Never prints or logs Bearer credentials.
"""

from __future__ import annotations

import argparse
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

DEFAULT_OPENAW_BASE_URL = "https://www.openaw.org"
USER_AGENT = "awdk-cli/1.0"
DEFAULT_TIMEOUT_S = 20.0
MAX_RESPONSE_BYTES = 1024 * 1024  # 1 MiB response cap
AWTUNNEL_INSTALL_CMD = "pip install awtunnel && awtunnel mesh init"

VALID_PLANE_ROLES = ("operator", "sovereign")
VALID_PLANE_STATUSES = ("active", "inactive")
VALID_INIT_RUNTIMES = ("auto", "podman", "docker")

_PLANE_ID_RE = re.compile(r"^pln_[A-Za-z0-9_-]{1,64}$")
_TRUST_ID_RE = re.compile(r"^trs_[A-Za-z0-9_-]{1,64}$")
_DNS_DOMAIN_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_SINGLE_PORT_RE = re.compile(r"^(\d{1,5})$")
_RANGE_PORT_RE = re.compile(r"^(\d{1,5})-(\d{1,5})$")
_OBFUSCATED_IP_LABEL_RE = re.compile(r"^(?:0x[0-9a-f]+|0[0-7]+|\d+)$")
_CONTROL_OR_SPACE_RE = re.compile(r"[\s\x00-\x1f\x7f]")

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_RFC1918_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_FORBIDDEN_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "metadata.azure.com",
        "instance-data",
    }
)
_FORBIDDEN_HOST_SUFFIXES = (".localhost", ".localdomain", ".internal")
_LOCAL_PLACEHOLDER_TOKENS = frozenset({"aither_root_local"})
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

HttpTransport = Callable[
    [str, str, Mapping[str, str], Optional[bytes], float],
    Tuple[int, bytes],
]
SubprocessRunner = Callable[[Sequence[str]], Any]


class MeshValidationError(ValueError):
    """Fail-closed validation error for URLs, IDs, ports, CIDRs, or CLI flags."""


class MeshAuthError(RuntimeError):
    """Raised when no valid openAW / adk Bearer credential is available."""


class RedirectBlockedError(RuntimeError):
    """Raised when an HTTP endpoint responds with a 3xx redirect (fail closed)."""


class MeshAPIError(RuntimeError):
    """Raised when an openAW mesh API endpoint returns an HTTP or protocol error."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.status = int(status)
        self.code = str(code or "api_error")
        self.message = str(message or f"HTTP {status}")
        self.payload = payload or {}


# ---------------------------------------------------------------------------
# Fail-closed validation helpers
# ---------------------------------------------------------------------------


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if ``ip`` is non-public (loopback, private, CGNAT, link-local, metadata)."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return True
    return False


def _is_rfc1918_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True strictly for RFC1918 private LAN IPv4 addresses."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return isinstance(ip, ipaddress.IPv4Address) and any(ip in net for net in _RFC1918_NETS)


def _try_parse_ip(host: str) -> Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    raw = host.split("%", 1)[0].strip("[]")
    try:
        return ipaddress.ip_address(raw)
    except ValueError:
        return None


def _is_obfuscated_numeric_host(host: str) -> bool:
    """Detect integer/octal/hex IPv4 hostnames (e.g. 2130706433, 0x7f000001, 0177.0.0.1)."""
    labels = [lbl for lbl in host.split(".") if lbl]
    if not labels:
        return True
    return all(_OBFUSCATED_IP_LABEL_RE.match(lbl) is not None for lbl in labels)


def validate_https_url(
    raw_url: str,
    *,
    field_name: str = "URL",
    allow_path: bool = False,
) -> str:
    """Fail-closed HTTPS + anti-SSRF validator for ``--base-url`` and ``--server-url``.

    Refuses:
    - non-``https://`` schemes (cleartext ``http://``, ``file://``, ``ftp://``, etc.)
    - embedded credentials (``user:pass@host``)
    - query strings, fragments, whitespace, control characters, or ``..`` path segments
    - loopback, link-local / cloud metadata, RFC1918 private, CGNAT (``100.64.0.0/10``),
      multicast, reserved, unspecified, and obfuscated numeric IPv4 literals
    - forbidden internal hostnames (``localhost``, ``*.localhost``, ``*.internal``, metadata hosts)
    """
    cleaned = str(raw_url or "").strip()
    if not cleaned:
        raise MeshValidationError(f"{field_name} is required and must be a valid https:// URL")
    if _CONTROL_OR_SPACE_RE.search(cleaned):
        raise MeshValidationError(f"{field_name} contains invalid whitespace or control characters")

    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError as exc:
        raise MeshValidationError(f"Invalid {field_name}: {exc}") from exc

    if parsed.scheme.lower() != "https":
        raise MeshValidationError(
            f"Refusing non-HTTPS {field_name} ({parsed.scheme or 'missing scheme'}://): "
            "only https:// URLs are permitted"
        )
    if parsed.username is not None or parsed.password is not None:
        raise MeshValidationError(f"Refusing {field_name} with embedded credentials")
    if parsed.query or parsed.fragment:
        raise MeshValidationError(f"Refusing {field_name} with query string or fragment")

    try:
        port = parsed.port
    except ValueError as exc:
        raise MeshValidationError(f"Invalid port in {field_name}: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise MeshValidationError(f"Port out of range in {field_name}: {port}")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise MeshValidationError(f"{field_name} is missing a hostname")
    if host in _FORBIDDEN_HOSTS or any(host.endswith(sfx) for sfx in _FORBIDDEN_HOST_SUFFIXES):
        raise MeshValidationError(
            f"Refusing internal/metadata host {host!r} in {field_name} (SSRF protection)"
        )

    ip_obj = _try_parse_ip(host)
    if ip_obj is not None:
        if _is_blocked_ip(ip_obj):
            raise MeshValidationError(
                f"Refusing non-public IP address {host!r} in {field_name} (SSRF protection)"
            )
    elif _is_obfuscated_numeric_host(host):
        raise MeshValidationError(
            f"Refusing obfuscated numeric host {host!r} in {field_name} (SSRF protection)"
        )

    raw_path = parsed.path or ""
    if ".." in raw_path.split("/"):
        raise MeshValidationError(f"Refusing path traversal in {field_name}")
    norm_path = raw_path.rstrip("/")
    if not allow_path and norm_path:
        raise MeshValidationError(
            f"{field_name} must not contain a path ({norm_path!r}); pass the origin only"
        )

    host_fmt = f"[{host}]" if ":" in host else host
    netloc = f"{host_fmt}:{port}" if port is not None else host_fmt
    return f"https://{netloc}{norm_path}"


def validate_init_server_url(raw_url: str) -> str:
    """Validate optional ``--server-url`` passed to ``adk mesh init`` (self-hosted Headscale).

    Allows public ``https://`` URLs and home-LAN RFC1918 ``http://`` URLs (matching
    ``awtunnel mesh init``), while blocking non-HTTP schemes, userinfo, metadata/link-local
    IPs, loopback, and cleartext ``http://`` against public hosts.
    """
    cleaned = str(raw_url or "").strip()
    if not cleaned:
        return ""
    if _CONTROL_OR_SPACE_RE.search(cleaned):
        raise MeshValidationError("--server-url contains invalid whitespace or control characters")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError as exc:
        raise MeshValidationError(f"Invalid --server-url: {exc}") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise MeshValidationError(
            f"Refusing unsupported scheme {scheme!r} in --server-url (use https:// or LAN http://)"
        )
    if parsed.username is not None or parsed.password is not None:
        raise MeshValidationError("Refusing --server-url with embedded credentials")
    if parsed.query or parsed.fragment:
        raise MeshValidationError("Refusing --server-url with query string or fragment")
    try:
        port = parsed.port
    except ValueError as exc:
        raise MeshValidationError(f"Invalid port in --server-url: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise MeshValidationError(f"Port out of range in --server-url: {port}")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise MeshValidationError("--server-url is missing a hostname")
    if host in _FORBIDDEN_HOSTS or any(host.endswith(sfx) for sfx in _FORBIDDEN_HOST_SUFFIXES):
        raise MeshValidationError(
            f"Refusing internal/metadata host {host!r} in --server-url (SSRF protection)"
        )

    ip_obj = _try_parse_ip(host)
    if ip_obj is not None:
        if (
            ip_obj.is_link_local
            or ip_obj.is_loopback
            or ip_obj.is_unspecified
            or ip_obj.is_multicast
        ):
            raise MeshValidationError(
                f"Refusing loopback/link-local/metadata IP {host!r} in --server-url"
            )
        if scheme == "http" and not _is_rfc1918_ip(ip_obj):
            raise MeshValidationError(
                f"Refusing cleartext http:// for non-LAN IP {host!r} in --server-url; use https://"
            )
    else:
        if _is_obfuscated_numeric_host(host):
            raise MeshValidationError(f"Refusing obfuscated numeric host {host!r} in --server-url")
        if scheme == "http":
            raise MeshValidationError(
                f"Refusing cleartext http:// for hostname {host!r} in --server-url; use https://"
            )

    norm_path = (parsed.path or "").rstrip("/")
    if ".." in norm_path.split("/"):
        raise MeshValidationError("Refusing path traversal in --server-url")
    host_fmt = f"[{host}]" if ":" in host else host
    netloc = f"{host_fmt}:{port}" if port is not None else host_fmt
    return f"{scheme}://{netloc}{norm_path}"


def _assert_public_dns_resolution(hostname: str, port: int) -> None:
    """Resolve ``hostname`` and fail closed if any resolved IP is non-public (anti-SSRF)."""
    ip_obj = _try_parse_ip(hostname)
    if ip_obj is not None:
        if _is_blocked_ip(ip_obj):
            raise MeshValidationError(
                f"Refusing outbound connection to non-public IP {hostname!r} (SSRF protection)"
            )
        return
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise MeshAPIError(0, "dns_error", f"Could not resolve host {hostname!r}: {exc}") from exc
    if not infos:
        raise MeshAPIError(0, "dns_error", f"Host {hostname!r} resolved to no addresses")
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        resolved_ip = _try_parse_ip(addr)
        if resolved_ip is None or _is_blocked_ip(resolved_ip):
            raise MeshValidationError(
                f"Refusing outbound connection: {hostname!r} resolved to non-public IP {addr!r} "
                "(SSRF protection)"
            )


def validate_plane_id(plane_id: str) -> str:
    cleaned = str(plane_id or "").strip()
    if not _PLANE_ID_RE.match(cleaned):
        raise MeshValidationError(
            f"Invalid plane ID {plane_id!r}: expected format 'pln_<alphanumeric>'"
        )
    return cleaned


def validate_trust_id(trust_id: str) -> str:
    cleaned = str(trust_id or "").strip()
    if not _TRUST_ID_RE.match(cleaned):
        raise MeshValidationError(
            f"Invalid trust ID {trust_id!r}: expected format 'trs_<alphanumeric>'"
        )
    return cleaned


def validate_dns_domain(raw_domain: str) -> str:
    cleaned = str(raw_domain or "").strip().lower()
    if cleaned.startswith("*."):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip(".")[:120]
    if not _DNS_DOMAIN_RE.match(cleaned):
        raise MeshValidationError(
            f"Invalid DNS domain {raw_domain!r}: "
            "expected a domain such as 'home.mesh' or 'acme.mesh'"
        )
    return cleaned


def validate_cidr(raw_cidr: str) -> str:
    cleaned = str(raw_cidr or "").strip()
    if not cleaned or cleaned.lower() == "auto":
        return "auto"
    if "/" not in cleaned:
        raise MeshValidationError(
            f"Invalid CIDR {raw_cidr!r}: "
            "expected IPv4 CIDR with prefix (e.g. 100.65.0.0/16) or 'auto'"
        )
    try:
        net = ipaddress.IPv4Network(cleaned, strict=False)
    except ValueError as exc:
        raise MeshValidationError(
            f"Invalid IPv4 CIDR {raw_cidr!r}: expected e.g. 100.65.0.0/16 or 'auto'"
        ) from exc
    if not (1 <= net.prefixlen <= 32):
        raise MeshValidationError(f"Invalid CIDR prefix length in {raw_cidr!r}: must be 1..32")
    return str(net)


def parse_allowed_ports(raw_ports: str | Sequence[str]) -> List[str]:
    """Parse and validate allowed ports / port ranges matching openAW ``normalizeCustomPorts``."""
    tokens: List[str] = []
    if isinstance(raw_ports, str):
        tokens = [tok.strip() for tok in raw_ports.split(",") if tok.strip()]
    else:
        for item in raw_ports:
            for tok in str(item).split(","):
                s = tok.strip()
                if s:
                    tokens.append(s)

    if not tokens:
        raise MeshValidationError(
            "Provide at least one valid port or range (e.g. 22,8199,47984-48010)"
        )

    out: List[str] = []
    seen: set[str] = set()
    for tok in tokens:
        m_single = _SINGLE_PORT_RE.match(tok)
        if m_single:
            port = int(m_single.group(1))
            if not (1 <= port <= 65535):
                raise MeshValidationError(f"Invalid port {tok!r}: must be 1..65535")
            norm = str(port)
            if norm not in seen:
                seen.add(norm)
                out.append(norm)
            continue

        m_range = _RANGE_PORT_RE.match(tok)
        if m_range:
            start_p = int(m_range.group(1))
            end_p = int(m_range.group(2))
            if not (1 <= start_p < end_p <= 65535):
                raise MeshValidationError(
                    f"Invalid port range {tok!r}: expected start < end within 1..65535"
                )
            norm = f"{start_p}-{end_p}"
            if norm not in seen:
                seen.add(norm)
                out.append(norm)
            continue

        raise MeshValidationError(
            f"Invalid port specification {tok!r}: "
            "expected single port (e.g. 22) or range (e.g. 47984-48010)"
        )

    if len(out) > 12:
        raise MeshValidationError("At most 12 allowed port entries may be specified per trust")
    return out


# ---------------------------------------------------------------------------
# Auth token resolution (~/.aither/auth.json)
# ---------------------------------------------------------------------------


def resolve_auth_path(
    auth_path: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Resolve the path to ``auth.json`` (explicit path, ``$AITHER_HOME``, or ``~/.aither``)."""
    if auth_path is not None:
        return Path(auth_path)
    environ = env if env is not None else os.environ
    aither_home = (environ.get("AITHER_HOME") or "").strip()
    if aither_home:
        return Path(aither_home).expanduser() / "auth.json"
    return Path.home() / ".aither" / "auth.json"


def resolve_auth_token(
    explicit_token: str = "",
    *,
    auth_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Resolve the caller's openAW / adk opaque Bearer token (never returns local placeholder).

    Precedence:
    1. Explicit ``--token`` / ``--auth-token`` flag
    2. Environment variable: ``OPENAW_TOKEN``, ``AITHER_AUTH_TOKEN``, ``AITHER_TOKEN``
    3. ``~/.aither/auth.json`` -> ``profiles[active_profile].access_token``
       (or top-level ``access_token`` when non-profile format is used)
    4. ``~/.aither/session-bearer`` sibling file written by ``adk login``
    """
    direct = str(explicit_token or "").strip()
    if direct and direct not in _LOCAL_PLACEHOLDER_TOKENS:
        return direct

    environ = env if env is not None else os.environ
    for var in ("OPENAW_TOKEN", "AITHER_AUTH_TOKEN", "AITHER_TOKEN"):
        val = str(environ.get(var) or "").strip()
        if val and val not in _LOCAL_PLACEHOLDER_TOKENS:
            return val

    a_file = resolve_auth_path(auth_path=auth_path, env=environ)
    if a_file.is_file():
        try:
            data = json.loads(a_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            profiles = data.get("profiles")
            active = str(data.get("active_profile") or "").strip()
            if isinstance(profiles, dict) and active and active != "local":
                prof = profiles.get(active)
                if isinstance(prof, dict):
                    tok = str(prof.get("access_token") or "").strip()
                    if tok and tok not in _LOCAL_PLACEHOLDER_TOKENS:
                        return tok
            top_tok = str(data.get("access_token") or "").strip()
            if top_tok and top_tok not in _LOCAL_PLACEHOLDER_TOKENS:
                return top_tok

    bearer_file = a_file.parent / "session-bearer"
    if bearer_file.is_file():
        try:
            tok = bearer_file.read_text(encoding="utf-8").strip()
            if tok and tok not in _LOCAL_PLACEHOLDER_TOKENS:
                return tok
        except OSError:
            return ""

    return ""


# ---------------------------------------------------------------------------
# Fail-closed HTTPS no-redirect HTTP client
# ---------------------------------------------------------------------------


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect blocker: refuse every 3xx redirect to protect Bearer tokens."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise RedirectBlockedError(
            f"Refused HTTP {code} redirect to {newurl!r} (redirects are disabled for security)"
        )


def _build_tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _default_http_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: Optional[bytes],
    timeout: float,
) -> Tuple[int, bytes]:
    validated_url = validate_https_url(url, field_name="request URL", allow_path=True)
    parsed = urllib.parse.urlsplit(validated_url)
    _assert_public_dns_resolution(parsed.hostname or "", parsed.port or 443)

    req = urllib.request.Request(
        validated_url,
        data=body,
        headers=dict(headers),
        method=method.upper(),
    )
    opener = urllib.request.build_opener(
        _NoRedirectHandler(),
        urllib.request.HTTPSHandler(context=_build_tls_context()),
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            if 300 <= status < 400:
                raise RedirectBlockedError(
                    f"Refused HTTP {status} redirect from {validated_url!r}"
                )
            return status, resp.read(MAX_RESPONSE_BYTES)
    except RedirectBlockedError:
        raise
    except urllib.error.HTTPError as exc:
        if 300 <= int(exc.code) < 400:
            loc = exc.headers.get("Location", "") if exc.headers else ""
            raise RedirectBlockedError(
                f"Refused HTTP {exc.code} redirect to {loc!r} (redirects are disabled for security)"
            ) from None
        data = b""
        with suppress(OSError):
            data = exc.read(MAX_RESPONSE_BYTES)
        return int(exc.code), data
    except urllib.error.URLError as exc:
        raise MeshAPIError(0, "network_error", f"Request failed: {exc.reason}") from None
    except OSError as exc:
        raise MeshAPIError(0, "network_error", f"Network error: {exc}") from None


class OpenAWMeshClient:
    """Fail-closed HTTPS client for openAW ``/api/mesh/planes`` and ``/api/mesh/trusts``."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_OPENAW_BASE_URL,
        token: str = "",
        auth_path: Optional[Path] = None,
        timeout: float = DEFAULT_TIMEOUT_S,
        transport: Optional[HttpTransport] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.base_url = validate_https_url(base_url, field_name="--base-url", allow_path=False)
        parsed = urllib.parse.urlsplit(self.base_url)
        self.origin = f"{parsed.scheme}://{parsed.netloc}"
        self._token = resolve_auth_token(token, auth_path=auth_path, env=env)
        self.timeout = float(timeout)
        self._transport: HttpTransport = transport or _default_http_transport

    def __repr__(self) -> str:
        return f"OpenAWMeshClient(base_url={self.base_url!r}, authenticated={bool(self._token)})"

    def _build_headers(self, method: str, *, has_body: bool) -> Dict[str, str]:
        if not self._token:
            raise MeshAuthError(
                "Not authenticated. Run 'adk login' or set OPENAW_TOKEN / pass --token."
            )
        headers: Dict[str, str] = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Authorization": f"Bearer {self._token}",
        }
        if method.upper() in _WRITE_METHODS:
            headers["Origin"] = self.origin
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        verb = method.upper()
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = self._build_headers(verb, has_body=(body is not None))
        url = f"{self.base_url}{path}"

        status, raw = self._transport(verb, url, headers, body, self.timeout)
        if 300 <= status < 400:
            raise RedirectBlockedError(
                f"Refused HTTP {status} redirect from {url!r} (redirects are disabled for security)"
            )

        data: Dict[str, Any] = {}
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    data = parsed
                else:
                    data = {"data": parsed}
            except ValueError:
                text_snippet = raw.decode("utf-8", errors="replace").strip()[:240]
                if status >= 400:
                    raise MeshAPIError(
                        status,
                        "http_error",
                        f"HTTP {status}: {text_snippet or 'empty response'}",
                    ) from None
                raise MeshAPIError(
                    status,
                    "invalid_json",
                    f"Unexpected non-JSON response (HTTP {status})",
                ) from None

        if status >= 400 or data.get("ok") is False:
            err = data.get("error")
            if isinstance(err, dict):
                code = str(err.get("code") or f"http_{status}")
                msg = str(err.get("message") or f"HTTP {status}")
            elif isinstance(err, str) and err:
                code = f"http_{status}"
                msg = err
            else:
                code = f"http_{status}"
                msg = str(data.get("message") or f"HTTP {status}")
            raise MeshAPIError(status, code, msg, payload=data)

        return data

    # -- Control Planes (/api/mesh/planes) ----------------------------------

    def list_planes(self) -> Dict[str, Any]:
        return self._request("GET", "/api/mesh/planes")

    def create_plane(
        self,
        *,
        name: str,
        server_url: str,
        dns_domain: str,
        role: str = "sovereign",
        cidr: str = "auto",
        status: str = "active",
    ) -> Dict[str, Any]:
        clean_name = str(name or "").strip()
        if len(clean_name) < 2 or len(clean_name) > 80:
            raise MeshValidationError("Plane --name must be between 2 and 80 characters")
        clean_server_url = validate_https_url(
            server_url, field_name="--server-url", allow_path=True
        )
        clean_dns = validate_dns_domain(dns_domain)
        clean_role = str(role or "sovereign").strip().lower()
        if clean_role not in VALID_PLANE_ROLES:
            raise MeshValidationError(
                f"Invalid --role {role!r}: expected one of {', '.join(VALID_PLANE_ROLES)}"
            )
        clean_cidr = validate_cidr(cidr)
        clean_status = str(status or "active").strip().lower()
        if clean_status not in VALID_PLANE_STATUSES:
            raise MeshValidationError(
                f"Invalid --status {status!r}: expected one of {', '.join(VALID_PLANE_STATUSES)}"
            )
        body = {
            "name": clean_name,
            "server_url": clean_server_url,
            "dns_domain": clean_dns,
            "role": clean_role,
            "cidr": clean_cidr,
            "status": clean_status,
        }
        return self._request("POST", "/api/mesh/planes", body)

    def delete_plane(self, plane_id: str) -> Dict[str, Any]:
        pid = validate_plane_id(plane_id)
        return self._request("DELETE", f"/api/mesh/planes/{pid}")

    # -- Trusts (/api/mesh/trusts) ------------------------------------------

    def list_trusts(self) -> Dict[str, Any]:
        return self._request("GET", "/api/mesh/trusts")

    def create_trust(
        self,
        *,
        source_plane_id: str,
        target_plane_id: str,
        label: str = "",
        allowed_ports: Optional[Sequence[str] | str] = None,
        expires_in_hours: Optional[int] = None,
        expires_at: str = "",
    ) -> Dict[str, Any]:
        src = validate_plane_id(source_plane_id)
        dst = validate_plane_id(target_plane_id)
        if src == dst:
            raise MeshValidationError(
                "--source-plane and --target-plane must be distinct control planes"
            )
        if expires_in_hours is not None and str(expires_at or "").strip():
            raise MeshValidationError("Specify only one of --expires-in-hours or --expires-at")

        payload: Dict[str, Any] = {
            "source_plane_id": src,
            "target_plane_id": dst,
            "direction": "one_way",
        }
        clean_label = str(label or "").strip()[:120]
        if clean_label:
            payload["label"] = clean_label
        if allowed_ports is not None and allowed_ports != "" and allowed_ports != []:
            payload["allowed_ports"] = parse_allowed_ports(allowed_ports)
        if expires_in_hours is not None:
            hrs = int(expires_in_hours)
            if not (1 <= hrs <= 8760):
                raise MeshValidationError("--expires-in-hours must be between 1 and 8760")
            payload["expires_in_hours"] = hrs
        elif str(expires_at or "").strip():
            raw_exp = str(expires_at).strip()
            try:
                datetime.fromisoformat(raw_exp.replace("Z", "+00:00"))
            except ValueError as exc:
                raise MeshValidationError(
                    f"Invalid --expires-at timestamp {raw_exp!r}: expected ISO-8601 format"
                ) from exc
            payload["expires_at"] = raw_exp

        return self._request("POST", "/api/mesh/trusts", payload)

    def get_trust_bundle(self, trust_id: str) -> Dict[str, Any]:
        tid = validate_trust_id(trust_id)
        return self._request("GET", f"/api/mesh/trusts/{tid}/bundle")

    def set_trust_killswitch(
        self,
        trust_id: str,
        *,
        active: Optional[bool] = None,
    ) -> Dict[str, Any]:
        tid = validate_trust_id(trust_id)
        body: Dict[str, Any] = {} if active is None else {"active": bool(active)}
        return self._request("POST", f"/api/mesh/trusts/{tid}/killswitch", body)

    def delete_trust(self, trust_id: str) -> Dict[str, Any]:
        tid = validate_trust_id(trust_id)
        return self._request("DELETE", f"/api/mesh/trusts/{tid}")


# ---------------------------------------------------------------------------
# `adk mesh init` delegation to `awtunnel mesh init`
# ---------------------------------------------------------------------------


def find_awtunnel_command(
    *,
    which: Optional[Callable[[str], Optional[str]]] = None,
    find_spec: Optional[Callable[[str], Any]] = None,
) -> Optional[List[str]]:
    """Return the argv prefix to invoke ``awtunnel``, or ``None`` if not installed."""
    which_fn = which or shutil.which
    exe = which_fn("awtunnel")
    if exe:
        return [exe]
    spec_fn = find_spec or importlib.util.find_spec
    try:
        if spec_fn("awtunnel") is not None:
            return [sys.executable, "-m", "awtunnel"]
    except (ImportError, ValueError):
        return None
    return None


def _emit_awtunnel_missing(*, as_json: bool) -> int:
    msg = f"awtunnel is not installed. Run: {AWTUNNEL_INSTALL_CMD}"
    if as_json:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "awtunnel_not_installed",
                    "message": msg,
                    "install_command": AWTUNNEL_INSTALL_CMD,
                },
                indent=2,
            )
        )
    else:
        print(f"ERROR: {msg}", file=sys.stderr)
    return 2


def run_mesh_init_cli(
    args: argparse.Namespace,
    *,
    runner: Optional[SubprocessRunner] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    find_spec: Optional[Callable[[str], Any]] = None,
) -> int:
    """Delegate ``adk mesh init`` to ``awtunnel mesh init``."""
    as_json = bool(getattr(args, "json", False))

    raw_server_url = str(getattr(args, "server_url", "") or "").strip()
    validated_server_url = ""
    if raw_server_url:
        try:
            validated_server_url = validate_init_server_url(raw_server_url)
        except MeshValidationError as exc:
            if as_json:
                err_payload = {
                    "ok": False,
                    "error": "invalid_server_url",
                    "message": str(exc),
                }
                print(json.dumps(err_payload, indent=2))
            else:
                print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    prefix = find_awtunnel_command(which=which, find_spec=find_spec)
    if not prefix:
        return _emit_awtunnel_missing(as_json=as_json)

    argv: List[str] = [*prefix, "mesh", "init"]
    if validated_server_url:
        argv.extend(["--server-url", validated_server_url])
    for attr, flag in (
        ("listen", "--listen"),
        ("user", "--user"),
        ("base_domain", "--base-domain"),
        ("data_dir", "--data-dir"),
        ("container", "--container"),
        ("runtime", "--runtime"),
    ):
        val = str(getattr(args, attr, "") or "").strip()
        if val:
            argv.extend([flag, val])
    if getattr(args, "no_derp", False):
        argv.append("--no-derp")
    if getattr(args, "dry_run", False):
        argv.append("--dry-run")
    if as_json:
        argv.append("--json")

    run_fn = runner or (lambda cmd: subprocess.run(list(cmd), check=False))
    try:
        proc = run_fn(argv)
    except FileNotFoundError:
        return _emit_awtunnel_missing(as_json=as_json)
    except OSError as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": "exec_failed", "message": str(exc)}, indent=2))
        else:
            print(f"ERROR: failed to execute awtunnel: {exc}", file=sys.stderr)
        return 2
    return int(getattr(proc, "returncode", 0))


# ---------------------------------------------------------------------------
# Argparse registration helpers
# ---------------------------------------------------------------------------


def _add_openaw_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--base-url",
        default="",
        help=(
            f"openAW API origin (default: {DEFAULT_OPENAW_BASE_URL} or $OPENAW_BASE_URL; "
            "HTTPS-only, SSRF-validated)"
        ),
    )
    parser.add_argument(
        "--token",
        "--auth-token",
        dest="token",
        default="",
        help=(
            "Bearer token override (default: $OPENAW_TOKEN / "
            "~/.aither/auth.json from 'adk login')"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )


def add_mesh_init_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``adk mesh init`` (delegates to ``awtunnel mesh init``)."""
    parser.add_argument(
        "--server-url",
        default="",
        help="Public HTTPS or LAN Headscale URL (e.g. https://mesh.example.com)",
    )
    parser.add_argument(
        "--listen",
        default="",
        help="Headscale listen address (default: 0.0.0.0:8080)",
    )
    parser.add_argument(
        "--user",
        default="",
        help="Default Headscale user/namespace (default: home)",
    )
    parser.add_argument(
        "--base-domain",
        default="",
        help="MagicDNS base domain (default: mesh.local)",
    )
    parser.add_argument(
        "--data-dir",
        default="",
        help="Host directory for Headscale config and SQLite DB",
    )
    parser.add_argument(
        "--container",
        default="",
        help="Container name for self-hosted Headscale",
    )
    parser.add_argument(
        "--runtime",
        choices=list(VALID_INIT_RUNTIMES),
        default="",
        help="Container runtime override (auto | podman | docker)",
    )
    parser.add_argument(
        "--no-derp",
        action="store_true",
        help="Disable embedded DERP relay",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned Headscale config and commands without starting",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )


def add_mesh_planes_arguments(parser: argparse.ArgumentParser) -> None:
    """Register subcommands for ``adk mesh planes {list,create,delete}``."""
    sub = parser.add_subparsers(dest="planes_action")

    p_list = sub.add_parser("list", help="List registered Sovereign Mesh control planes")
    _add_openaw_common_arguments(p_list)

    p_create = sub.add_parser(
        "create",
        help="Register or update a Sovereign Mesh control plane on openAW",
    )
    p_create.add_argument("--name", required=True, help="Plane display name (e.g. home-mesh)")
    p_create.add_argument(
        "--server-url",
        required=True,
        help="Headscale control server HTTPS URL (e.g. https://mesh.example.com)",
    )
    p_create.add_argument(
        "--dns-domain",
        required=True,
        help="MagicDNS base domain (e.g. home.mesh)",
    )
    p_create.add_argument(
        "--role",
        choices=list(VALID_PLANE_ROLES),
        default="sovereign",
        help="Control plane role (default: sovereign)",
    )
    p_create.add_argument(
        "--cidr",
        default="auto",
        help="Non-overlapping IPv4 CIDR (e.g. 100.65.0.0/16) or 'auto' (default: auto)",
    )
    p_create.add_argument(
        "--status",
        choices=list(VALID_PLANE_STATUSES),
        default="active",
        help="Initial plane status (default: active)",
    )
    _add_openaw_common_arguments(p_create)

    p_delete = sub.add_parser(
        "delete",
        help="Archive/delete an owned control plane (engages kill-switch on linked trusts)",
    )
    p_delete.add_argument("plane_id", help="Control plane ID (e.g. pln_abc123def456)")
    _add_openaw_common_arguments(p_delete)


def add_mesh_trusts_arguments(parser: argparse.ArgumentParser) -> None:
    """Register subcommands for ``adk mesh trusts {list,create,bundle,killswitch,delete}``."""
    sub = parser.add_subparsers(dest="trusts_action")

    p_list = sub.add_parser("list", help="List owned One-Way Sovereign Mesh trusts")
    _add_openaw_common_arguments(p_list)

    p_create = sub.add_parser(
        "create",
        help="Create a fail-closed One-Way Trust between two owned control planes",
    )
    p_create.add_argument(
        "--source-plane",
        "--source-plane-id",
        dest="source_plane_id",
        required=True,
        help="Source control plane ID (pln_...)",
    )
    p_create.add_argument(
        "--target-plane",
        "--target-plane-id",
        dest="target_plane_id",
        required=True,
        help="Target control plane ID (pln_...)",
    )
    p_create.add_argument(
        "--label",
        default="",
        help="Human-readable trust label",
    )
    p_create.add_argument(
        "--ports",
        "--allowed-ports",
        dest="allowed_ports",
        default="",
        help="Comma-separated allowed ports/ranges (e.g. 22,8199,47984-48010)",
    )
    p_create.add_argument(
        "--expires-in-hours",
        type=int,
        default=None,
        help="Optional trust expiration in hours (1-8760)",
    )
    p_create.add_argument(
        "--expires-at",
        default="",
        help="Optional ISO-8601 expiration timestamp",
    )
    _add_openaw_common_arguments(p_create)

    p_bundle = sub.add_parser(
        "bundle",
        help="Inspect compiled fail-closed nftables + split-DNS + kill-switch bundle",
    )
    p_bundle.add_argument("trust_id", help="Trust ID (e.g. trs_abc123def456)")
    _add_openaw_common_arguments(p_bundle)

    p_ks = sub.add_parser(
        "killswitch",
        help="Engage (--on), disengage (--off), or toggle a trust's instant kill-switch",
    )
    p_ks.add_argument("trust_id", help="Trust ID (e.g. trs_abc123def456)")
    ks_group = p_ks.add_mutually_exclusive_group()
    ks_group.add_argument(
        "--on",
        action="store_true",
        help="Engage kill-switch (immediately drops all cross-plane traffic)",
    )
    ks_group.add_argument(
        "--off",
        action="store_true",
        help="Disengage kill-switch (restores allowed one-way traffic)",
    )
    _add_openaw_common_arguments(p_ks)

    p_delete = sub.add_parser(
        "delete",
        help="Delete an owned Sovereign Mesh trust",
    )
    p_delete.add_argument("trust_id", help="Trust ID (e.g. trs_abc123def456)")
    _add_openaw_common_arguments(p_delete)


# ---------------------------------------------------------------------------
# Human-readable output formatters & CLI handlers
# ---------------------------------------------------------------------------


def _emit_error(
    code: str,
    message: str,
    *,
    as_json: bool,
    status: Optional[int] = None,
    exit_code: int = 1,
) -> int:
    if as_json:
        payload: Dict[str, Any] = {"ok": False, "error": code, "message": message}
        if status is not None:
            payload["status"] = status
        print(json.dumps(payload, indent=2))
    else:
        prefix = f"ERROR ({status}/{code})" if status else f"ERROR ({code})"
        print(f"{prefix}: {message}", file=sys.stderr)
    return exit_code


def _resolve_base_url_arg(args: argparse.Namespace) -> str:
    raw = str(getattr(args, "base_url", "") or "").strip()
    if raw:
        return raw
    env_url = str(os.getenv("OPENAW_BASE_URL", "") or "").strip()
    return env_url or DEFAULT_OPENAW_BASE_URL


def _build_client(
    args: argparse.Namespace,
    *,
    transport: Optional[HttpTransport] = None,
    auth_path: Optional[Path] = None,
) -> OpenAWMeshClient:
    return OpenAWMeshClient(
        base_url=_resolve_base_url_arg(args),
        token=str(getattr(args, "token", "") or ""),
        auth_path=auth_path,
        transport=transport,
    )


def run_mesh_planes_cli(
    args: argparse.Namespace,
    *,
    transport: Optional[HttpTransport] = None,
    auth_path: Optional[Path] = None,
) -> int:
    """Execute ``adk mesh planes {list,create,delete}``."""
    action = getattr(args, "planes_action", None)
    as_json = bool(getattr(args, "json", False))

    if action not in ("list", "create", "delete"):
        print("Usage: adk mesh planes [list|create|delete]", file=sys.stderr)
        return 1

    try:
        client = _build_client(args, transport=transport, auth_path=auth_path)
        if action == "list":
            res = client.list_planes()
            if as_json:
                print(json.dumps(res, indent=2))
                return 0
            planes = res.get("planes") or []
            print(f"\n  Sovereign Mesh Control Planes ({len(planes)})")
            print("  " + "=" * 86)
            if not planes:
                print("  (no control planes registered)")
            else:
                print(
                    f"  {'ID':<18} {'NAME':<18} {'ROLE':<10} "
                    f"{'CIDR':<16} {'DNS':<16} {'SERVER URL'}"
                )
                print("  " + "-" * 86)
                for pl in planes:
                    print(
                        f"  {str(pl.get('id', '')):<18} "
                        f"{str(pl.get('name', ''))[:18]:<18} "
                        f"{str(pl.get('role', '')):<10} "
                        f"{str(pl.get('cidr', '')):<16} "
                        f"{str(pl.get('dns_domain', ''))[:16]:<16} "
                        f"{str(pl.get('server_url', ''))}"
                    )
            if res.get("next_suggested_cidr"):
                print(f"\n  Next suggested CIDR: {res['next_suggested_cidr']}")
            print()
            return 0

        if action == "create":
            res = client.create_plane(
                name=str(getattr(args, "name", "") or ""),
                server_url=str(getattr(args, "server_url", "") or ""),
                dns_domain=str(getattr(args, "dns_domain", "") or ""),
                role=str(getattr(args, "role", "sovereign") or "sovereign"),
                cidr=str(getattr(args, "cidr", "auto") or "auto"),
                status=str(getattr(args, "status", "active") or "active"),
            )
            if as_json:
                print(json.dumps(res, indent=2))
                return 0
            plane = res.get("plane") or {}
            verb = "updated" if res.get("updated") else "created"
            print(f"\n  Control Plane {verb}: {plane.get('id', '')}")
            print(f"    Name:       {plane.get('name', '')}")
            print(f"    Role:       {plane.get('role', '')}")
            print(f"    CIDR:       {plane.get('cidr', '')}")
            print(f"    DNS Domain: {plane.get('dns_domain', '')}")
            print(f"    Server URL: {plane.get('server_url', '')}")
            print(f"    Status:     {plane.get('status', '')}")
            print()
            return 0

        # delete
        res = client.delete_plane(str(getattr(args, "plane_id", "") or ""))
        if as_json:
            print(json.dumps(res, indent=2))
            return 0
        pid = res.get("id") or getattr(args, "plane_id", "")
        print(
            f"  Control plane {pid} archived/deleted "
            "(fail-closed kill-switch engaged on any linked trusts)."
        )
        return 0

    except MeshValidationError as exc:
        return _emit_error("validation_error", str(exc), as_json=as_json, exit_code=2)
    except MeshAuthError as exc:
        return _emit_error("auth_required", str(exc), as_json=as_json, exit_code=1)
    except RedirectBlockedError as exc:
        return _emit_error("redirect_blocked", str(exc), as_json=as_json, exit_code=1)
    except MeshAPIError as exc:
        return _emit_error(exc.code, exc.message, as_json=as_json, status=exc.status, exit_code=1)


def run_mesh_trusts_cli(
    args: argparse.Namespace,
    *,
    transport: Optional[HttpTransport] = None,
    auth_path: Optional[Path] = None,
) -> int:
    """Execute ``adk mesh trusts {list,create,bundle,killswitch,delete}``."""
    action = getattr(args, "trusts_action", None)
    as_json = bool(getattr(args, "json", False))

    if action not in ("list", "create", "bundle", "killswitch", "delete"):
        print("Usage: adk mesh trusts [list|create|bundle|killswitch|delete]", file=sys.stderr)
        return 1

    try:
        client = _build_client(args, transport=transport, auth_path=auth_path)
        if action == "list":
            res = client.list_trusts()
            if as_json:
                print(json.dumps(res, indent=2))
                return 0
            trusts = res.get("trusts") or []
            print(f"\n  Sovereign Mesh Trusts ({len(trusts)})")
            print("  " + "=" * 92)
            if not trusts:
                print("  (no trusts configured)")
            else:
                print(
                    f"  {'ID':<18} {'STATE':<18} {'PLANES':<34} {'PORTS':<18} {'LABEL'}"
                )
                print("  " + "-" * 92)
                for tr in trusts:
                    killed = bool(tr.get("killswitch_active"))
                    state = "KILLED" if killed else str(tr.get("status", "active")).upper()
                    src = (tr.get("source_plane") or {}).get("name") or tr.get(
                        "source_plane_id", ""
                    )
                    dst = (tr.get("target_plane") or {}).get("name") or tr.get(
                        "target_plane_id", ""
                    )
                    route = f"{src} -> {dst}"[:34]
                    ports = ",".join(str(p) for p in (tr.get("allowed_ports") or []))[:18]
                    print(
                        f"  {str(tr.get('id', '')):<18} "
                        f"{state:<18} "
                        f"{route:<34} "
                        f"{ports:<18} "
                        f"{str(tr.get('label', ''))}"
                    )
            print()
            return 0

        if action == "create":
            raw_ports = str(getattr(args, "allowed_ports", "") or "").strip()
            res = client.create_trust(
                source_plane_id=str(getattr(args, "source_plane_id", "") or ""),
                target_plane_id=str(getattr(args, "target_plane_id", "") or ""),
                label=str(getattr(args, "label", "") or ""),
                allowed_ports=raw_ports if raw_ports else None,
                expires_in_hours=getattr(args, "expires_in_hours", None),
                expires_at=str(getattr(args, "expires_at", "") or ""),
            )
            if as_json:
                print(json.dumps(res, indent=2))
                return 0
            tr = res.get("trust") or {}
            print(f"\n  One-Way Trust created: {tr.get('id', '')}")
            print(f"    Label:      {tr.get('label', '')}")
            print(f"    Direction:  {tr.get('direction', 'one_way')}")
            print(
                f"    Planes:     {tr.get('source_plane_id', '')} -> "
                f"{tr.get('target_plane_id', '')}"
            )
            print(
                f"    Ports:      {', '.join(str(p) for p in (tr.get('allowed_ports') or []))}"
            )
            print(f"    Status:     {tr.get('status', 'active')}")
            if tr.get("expires_at"):
                print(f"    Expires At: {tr['expires_at']}")
            print()
            return 0

        if action == "bundle":
            res = client.get_trust_bundle(str(getattr(args, "trust_id", "") or ""))
            if as_json:
                print(json.dumps(res, indent=2))
                return 0
            bundle = res.get("bundle") or {}
            tr = res.get("trust") or {}
            ks_active = bool(bundle.get("killswitch_active", tr.get("killswitch_active", False)))
            tid = bundle.get("trust_id") or tr.get("id", "")
            print(f"\n  Compiled One-Way Trust Bundle: {tid}")
            print(f"  State: {'KILLED (ALL TRAFFIC BLOCKED)' if ks_active else 'ACTIVE (ONE-WAY)'}")
            src_p = bundle.get("source_plane") or {}
            dst_p = bundle.get("target_plane") or {}
            if src_p and dst_p:
                print(
                    f"  Route: {src_p.get('name', '')} ({src_p.get('cidr', '')}) -> "
                    f"{dst_p.get('name', '')} ({dst_p.get('cidr', '')})"
                )
            if bundle.get("nftables"):
                print("\n  --- nftables ---")
                print(bundle["nftables"])
            split_dns = bundle.get("split_dns") or {}
            if split_dns.get("snippet"):
                print("\n  --- split-horizon DNS ---")
                print(split_dns["snippet"])
            ks = bundle.get("killswitch") or {}
            if ks.get("scoped_command_off") or ks.get("command_off"):
                print("\n  --- kill-switch ---")
                print(f"  Off: {ks.get('scoped_command_off') or ks.get('command_off')}")
            print()
            return 0

        if action == "killswitch":
            on_flag = bool(getattr(args, "on", False))
            off_flag = bool(getattr(args, "off", False))
            if on_flag and off_flag:
                raise MeshValidationError("Cannot pass both --on and --off")
            active_arg: Optional[bool] = True if on_flag else (False if off_flag else None)
            res = client.set_trust_killswitch(
                str(getattr(args, "trust_id", "") or ""),
                active=active_arg,
            )
            if as_json:
                print(json.dumps(res, indent=2))
                return 0
            engaged = bool(res.get("killswitch_active"))
            tid = (res.get("trust") or {}).get("id") or getattr(args, "trust_id", "")
            state_txt = (
                "KILLED (kill-switch ENGAGED — all cross-plane traffic blocked)"
                if engaged
                else "ACTIVE (kill-switch DISENGAGED — allowed one-way traffic permitted)"
            )
            print(f"  Trust {tid}: {state_txt}")
            return 0

        # delete
        res = client.delete_trust(str(getattr(args, "trust_id", "") or ""))
        if as_json:
            print(json.dumps(res, indent=2))
            return 0
        tid = res.get("id") or getattr(args, "trust_id", "")
        print(f"  Trust {tid} deleted.")
        return 0

    except MeshValidationError as exc:
        return _emit_error("validation_error", str(exc), as_json=as_json, exit_code=2)
    except MeshAuthError as exc:
        return _emit_error("auth_required", str(exc), as_json=as_json, exit_code=1)
    except RedirectBlockedError as exc:
        return _emit_error("redirect_blocked", str(exc), as_json=as_json, exit_code=1)
    except MeshAPIError as exc:
        return _emit_error(exc.code, exc.message, as_json=as_json, status=exc.status, exit_code=1)
