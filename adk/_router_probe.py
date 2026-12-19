"""Stdlib-only :8150 router/standby HTTP<->HTTPS scheme negotiation helpers.

Containerized ``AitherMicroScheduler.py`` serves HTTPS on ``:8150``, whereas
standby ``lib.fusion_service:build_fusion_standby_app`` and ``awrouter serve``
serve plain HTTP on ``:8150``. This module lets ``awdk`` callers default to
``https://127.0.0.1:8150`` while transparently falling back to ``http://`` (or
from ``http://`` to ``https://``) whenever a TLS/protocol framing mismatch
occurs, without weakening certificate validation on remote public hosts.
"""

from __future__ import annotations

import errno
import http.client
import ipaddress
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterator, Mapping, Optional

DEFAULT_ROUTER_URL = "https://127.0.0.1:8150"
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")

_TLS_MISMATCH_MARKERS = (
    "wrong_version_number",
    "wrong version number",
    "packet length too long",
    "http_request",
    "http request",
    "eof occurred in violation of protocol",
    "unexpected_eof_while_reading",
    "record layer failure",
    "sslv3_alert",
    "tlsv1_alert",
    "bad status line",
    "remote end closed connection",
)

_CERT_VERIFY_MARKERS = (
    "certificate verify failed",
    "certificate_verify_failed",
    "hostname mismatch",
    "self-signed certificate",
    "self signed certificate",
)


def _iter_exc_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        yield cur
        reason = getattr(cur, "reason", None)
        if isinstance(reason, BaseException):
            stack.append(reason)
        for attr in ("__cause__", "__context__"):
            nxt = getattr(cur, attr, None)
            if isinstance(nxt, BaseException):
                stack.append(nxt)


def _is_cert_verification_error(exc: BaseException) -> bool:
    for cur in _iter_exc_chain(exc):
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        if any(marker in str(cur).lower() for marker in _CERT_VERIFY_MARKERS):
            return True
        reason = getattr(cur, "reason", None)
        if isinstance(reason, str) and any(m in reason.lower() for m in _CERT_VERIFY_MARKERS):
            return True
    return False


def _is_connection_reset_error(exc: BaseException) -> bool:
    for cur in _iter_exc_chain(exc):
        if isinstance(cur, (ConnectionResetError, BrokenPipeError, EOFError)):
            return True
        if isinstance(cur, OSError) and getattr(cur, "errno", None) in (
            errno.ECONNRESET,
            errno.EPIPE,
        ):
            return True
        if type(cur).__name__ in (
            "ReadError",
            "RemoteProtocolError",
            "BrokenResourceError",
            "EndOfStream",
        ):
            return True
        msg = str(cur).lower()
        if (
            "connection reset by peer" in msg
            or "errno 104" in msg
            or "brokenresourceerror" in msg
            or "endofstream" in msg
        ):
            return True
    return False


def _is_timeout_error(exc: BaseException) -> bool:
    for cur in _iter_exc_chain(exc):
        if isinstance(cur, TimeoutError):
            return True
        if type(cur).__name__ in (
            "TimeoutException",
            "ReadTimeout",
            "ConnectTimeout",
            "WriteTimeout",
            "PoolTimeout",
        ):
            return True
        if "timed out" in str(cur).lower():
            return True
    return False


def normalize_router_base_url(url: str) -> str:
    """Normalize a router base URL by stripping trailing slashes and a bare ``/v1`` suffix."""
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.path.rstrip("/").lower() == "/v1":
        cleaned = urllib.parse.urlunparse(parsed._replace(path="")).rstrip("/")
    return cleaned


def router_base_url_from_env(env: Optional[Mapping[str, str]] = None) -> str:
    """Resolve the configured router URL from env, defaulting to ``https://127.0.0.1:8150``."""
    env_map = os.environ if env is None else env
    for key in ("AWROUTER_URL", "AITHER_ROUTER_URL", "AITHER_MICROSCHEDULER_URL"):
        raw = normalize_router_base_url(env_map.get(key) or "")
        if raw:
            return raw
    return DEFAULT_ROUTER_URL


def alternate_router_scheme_url(url: str) -> Optional[str]:
    """Flip ``https://`` <-> ``http://`` on a router URL, or return ``None``."""
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        return None
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme == "https":
        return urllib.parse.urlunparse(parsed._replace(scheme="http")).rstrip("/")
    if parsed.scheme == "http":
        return urllib.parse.urlunparse(parsed._replace(scheme="https")).rstrip("/")
    return None


def is_tls_scheme_mismatch(exc: BaseException) -> bool:
    """Return ``True`` when *exc* indicates an ``https://`` <-> ``http://`` framing mismatch.

    Certificate verification errors (``ssl.SSLCertVerificationError`` and
    related messages) are explicitly excluded so untrusted TLS peers never
    downgrade to plaintext ``http://``.
    """
    if _is_cert_verification_error(exc):
        return False
    for cur in _iter_exc_chain(exc):
        if isinstance(cur, (ssl.SSLError, http.client.BadStatusLine, http.client.RemoteDisconnected)):
            return True
        msg = str(cur).lower()
        if any(marker in msg for marker in _TLS_MISMATCH_MARKERS):
            return True
        reason = getattr(cur, "reason", None)
        if isinstance(reason, str) and any(m in reason.lower() for m in _TLS_MISMATCH_MARKERS):
            return True
    return False


def should_retry_alternate_scheme(url: str, exc: BaseException) -> bool:
    """Return ``True`` when *exc* justifies safely flipping *url*'s scheme.

    * Always returns ``False`` on certificate verification failures.
    * Retries either direction on explicit TLS/HTTP framing mismatches.
    * Treats ``ConnectionResetError`` (plaintext ``http://`` hitting OpenSSL
      TLS) and ``:8150`` ``TimeoutError`` as scheme-retry triggers ONLY when
      upgrading ``http://`` -> ``https://``, never when downgrading ``https://``
      -> ``http://``.
    """
    if _is_cert_verification_error(exc):
        return False
    if is_tls_scheme_mismatch(exc):
        return True
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme.lower() == "http":
        if _is_connection_reset_error(exc):
            return True
        if (parsed.port == 8150 or ":8150" in url) and _is_timeout_error(exc):
            return True
    return False


def is_loopback_host(url: str) -> bool:
    """Return ``True`` for loopback and RFC 6598 ``100.64.0.0/10`` CGNAT/Tailnet mesh hosts."""
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    if not host:
        return False
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return True
    return False


def ssl_context_for_router(url: str, *, allow_unverified_loopback: bool = True) -> Optional[ssl.SSLContext]:
    """Return an ``SSLContext`` for ``https://`` router URLs, else ``None``."""
    if not (url or "").lower().startswith("https://"):
        return None
    for cand in (
        os.environ.get("AITHER_CA_CERT"),
        os.environ.get("AITHER_CA_BUNDLE"),
        os.environ.get("SSL_CERT_FILE"),
        os.environ.get("REQUESTS_CA_BUNDLE"),
    ):
        path = (cand or "").strip()
        if path and os.path.isfile(path):
            return ssl.create_default_context(cafile=path)
    try:
        from adk._tls import tls_verify

        v = tls_verify()
        if isinstance(v, str) and os.path.isfile(v):
            return ssl.create_default_context(cafile=v)
        if isinstance(v, ssl.SSLContext):
            return v
    except Exception:  # noqa: BLE001
        pass
    if (
        allow_unverified_loopback
        and is_loopback_host(url)
        and (os.environ.get("AITHER_TLS_VERIFY") or "").strip().lower() != "strict"
    ):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


def _probe_once(url: str, *, timeout: float) -> tuple[bool, Optional[BaseException]]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    ctx = ssl_context_for_router(url)
    handlers: list[Any] = [urllib.request.ProxyHandler({})] if is_loopback_host(url) else []
    if ctx is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return (200 <= int(resp.status) < 500), None
    except urllib.error.HTTPError:
        return True, None
    except Exception as exc:  # noqa: BLE001
        return False, exc


def probe_router_8150(
    base_url: Optional[str] = None,
    *,
    path: str = "/health",
    timeout: float = 2.0,
) -> str:
    """Probe the configured router base URL and auto-negotiate ``https://`` <-> ``http://``."""
    primary = normalize_router_base_url(base_url or "") or router_base_url_from_env()
    clean_path = path if path.startswith("/") else f"/{path}"
    ok, exc = _probe_once(f"{primary}{clean_path}", timeout=timeout)
    if ok:
        return primary

    alt = alternate_router_scheme_url(primary)
    should_try_alt = bool(alt and exc is not None and should_retry_alternate_scheme(primary, exc))
    if should_try_alt and alt is not None:
        alt_ok, _ = _probe_once(f"{alt}{clean_path}", timeout=timeout)
        if alt_ok:
            return alt
    return primary


def urlopen_with_scheme_fallback(
    url: str,
    *,
    data: Optional[bytes] = None,
    headers: Optional[Mapping[str, str]] = None,
    method: str = "GET",
    timeout: float = 10.0,
    context: Optional[ssl.SSLContext] = None,
) -> tuple[str, int, bytes]:
    """Execute a stdlib HTTP/HTTPS request, retrying the alternate scheme on TLS mismatch."""
    candidates = [url]
    alt = alternate_router_scheme_url(url)
    if alt:
        candidates.append(alt)

    last_exc: Optional[BaseException] = None
    for idx, target in enumerate(candidates):
        req = urllib.request.Request(
            target,
            data=data,
            headers=dict(headers or {}),
            method=method.upper(),
        )
        ctx = context if (context is not None and target.startswith("https://")) else ssl_context_for_router(target)
        handlers: list[Any] = [urllib.request.ProxyHandler({})] if is_loopback_host(target) else []
        if ctx is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        opener = urllib.request.build_opener(*handlers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                return target, int(resp.status), resp.read()
        except urllib.error.HTTPError as exc:
            return target, int(exc.code), exc.read()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if idx == 0 and alt and should_retry_alternate_scheme(target, exc):
                continue
            raise
    assert last_exc is not None
    raise last_exc
