"""Consolidated RC1 UI routers (``/ui/console/*``, ``/ui/strata/*``, ``/ui/mission/*``).

Replaces three ad-hoc loopback HTTP servers inside ``aitherd-user``:
  - ``/ui/console/*`` (retiring ``awnix-console-ui`` ``:9444``)
  - ``/ui/strata/*``  (retiring ``awnix-strata-server`` ``:9445``)
  - ``/ui/mission/*`` (retiring ``awnix-mission-control-server`` ``:9446``)

Security invariants:
  - Strictly preserves ``Secure`` (and ``HttpOnly`` / ``SameSite``) flags on ALL
    proxied ``Set-Cookie`` headers — NEVER strips ``; Secure``!
  - Zero hardcoded user paths (uses ``Path.home()`` / explicit configured root).
  - Strictly enforces root containment on ``/ui/strata/api/list`` (rejects path
    traversal escaping the allowed root with HTTP ``403``).
  - Served ONLY through ``aitherd-user``'s domain-authenticated middleware
    (``user.sock`` ``0600`` or ``X-Aither-Local-Token``, hard ``Origin`` ``403``).
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

#: Legacy RC1 UI TCP ports retired by absorption into ``aitherd-user``.
RETIRED_UI_PORTS: Tuple[int, int, int] = (9444, 9445, 9446)

DEFAULT_CONSOLE_BACKEND = "https://127.0.0.1:9443"

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def validate_loopback_console_backend(raw_url: str) -> str:
    """Strictly validate ``console_backend`` to ``http``/``https`` on loopback only.

    Fail-closed against SSRF (``http://169.254.169.254``, remote hosts) and
    arbitrary urllib schemes (``file:///etc``).
    """
    text = str(raw_url or "").strip()
    if not text or any(ch in text for ch in ("\r", "\n", "\x00", " ")):
        raise ValueError(f"invalid console_backend URL: {raw_url!r}")
    parsed = urllib.parse.urlsplit(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"console_backend must use http or https scheme, got {scheme!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("console_backend must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("console_backend must not contain query or fragment")
    host = (parsed.hostname or "").strip().lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"console_backend must target loopback (127.0.0.1/localhost/::1), got {host!r}"
        )
    # Validate port parses cleanly if present
    _ = parsed.port
    return text.rstrip("/")


def preserve_set_cookie_headers(raw_cookies: Sequence[str]) -> List[Tuple[str, str]]:
    """Preserve every ``Set-Cookie`` header verbatim — NEVER strip ``Secure``!

    Drops any cookie value containing CR/LF/NUL control characters to prevent
    header splitting while keeping ``Secure``, ``HttpOnly``, and ``SameSite``
    attributes 100% intact.
    """
    out: List[Tuple[str, str]] = []
    for cookie in raw_cookies:
        text = str(cookie or "").strip()
        if not text:
            continue
        if any(ch in text for ch in ("\r", "\n", "\x00")):
            continue
        out.append(("Set-Cookie", text))
    return out


def _resolve_console_tls_context() -> ssl.SSLContext:
    for cand in (
        os.environ.get("SSL_CERT_FILE", "").strip(),
        "/etc/aither/tls/ca-bundle-with-fleet.pem",
        "/etc/aither/tls/combined-ca-bundle.pem",
        "/etc/aither/tls/ca-chain.pem",
    ):
        if cand and os.path.isfile(cand):
            return ssl.create_default_context(cafile=cand)
    return ssl.create_default_context()


BackendProxyFn = Callable[
    [str, str, bytes, Mapping[str, str]],
    Tuple[int, bytes, str, List[Tuple[str, str]]],
]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow redirects server-side (prevents SSRF and preserves 3xx Set-Cookie)."""

    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        return None


def _default_console_proxy(
    method: str,
    url: str,
    body: bytes,
    req_headers: Mapping[str, str],
) -> Tuple[int, bytes, str, List[Tuple[str, str]]]:
    parsed = urllib.parse.urlsplit(url)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    validate_loopback_console_backend(base_url)

    def _clean_hdr(val: Optional[str]) -> str:
        s = (val or "").strip()
        if not s or any(ch in s for ch in ("\r", "\n", "\x00")):
            return ""
        return s

    hdrs: Dict[str, str] = {"Accept": "application/json"}
    ctype_in = _clean_hdr(req_headers.get("content-type"))
    if ctype_in:
        hdrs["Content-Type"] = ctype_in
    cookie_in = _clean_hdr(req_headers.get("cookie"))
    if cookie_in:
        hdrs["Cookie"] = cookie_in
    console_hdr = _clean_hdr(req_headers.get("x-awnix-console"))
    if console_hdr:
        hdrs["X-Awnix-Console"] = console_hdr
    auth_in = _clean_hdr(req_headers.get("authorization"))
    if auth_in:
        hdrs["Authorization"] = auth_in

    # Satisfy aitherd-host's same-origin CSRF contract on cookie-authenticated mutations
    # strictly against the already-validated loopback console_backend.
    if cookie_in and method.upper() not in ("GET", "HEAD", "OPTIONS"):
        hdrs["Origin"] = f"{parsed.scheme.lower()}://{parsed.netloc}"

    req = urllib.request.Request(
        url,
        data=body if body else None,
        headers=hdrs,
        method=method,
    )
    handlers: List[Any] = [_NoRedirectHandler()]
    if url.startswith("https://"):
        handlers.append(urllib.request.HTTPSHandler(context=_resolve_console_tls_context()))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=8.0) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type") or "application/json"
            cookies = preserve_set_cookie_headers(resp.headers.get_all("Set-Cookie") or [])
            return int(resp.status), raw, ctype, cookies
    except urllib.error.HTTPError as exc:
        err_body = exc.read()
        extra: List[Tuple[str, str]] = []
        if exc.headers is not None:
            loc = exc.headers.get("Location")
            if loc and not any(ch in loc for ch in ("\r", "\n", "\x00")):
                extra.append(("Location", loc))
            extra.extend(preserve_set_cookie_headers(exc.headers.get_all("Set-Cookie") or []))
        ctype = (
            exc.headers.get("Content-Type") if exc.headers is not None else None
        ) or "application/json"
        return int(exc.code), err_body, ctype, extra
    except Exception as exc:  # noqa: BLE001
        return 502, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json", []


class UserUIRouter:
    """Handles ``/ui/console/*``, ``/ui/strata/*``, and ``/ui/mission/*`` in ``aitherd-user``."""

    def __init__(
        self,
        *,
        home: Optional[Path] = None,
        env: Optional[Mapping[str, str]] = None,
        strata_root: Optional[Path] = None,
        console_backend: Optional[str] = None,
        console_proxy_fn: Optional[BackendProxyFn] = None,
        snapshot_provider: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> None:
        self.home = Path(home) if home is not None else Path.home()
        self.strata_root = (Path(strata_root) if strata_root is not None else self.home).resolve()
        src_env = os.environ if env is None else env
        raw_backend = (
            console_backend
            if console_backend is not None
            else ((src_env.get("AWNIX_CONSOLE_BACKEND") or "").strip() or DEFAULT_CONSOLE_BACKEND)
        )
        self.console_backend = validate_loopback_console_backend(raw_backend)
        self._console_proxy_fn = console_proxy_fn or _default_console_proxy
        self._snapshot_provider = snapshot_provider

    async def handle(
        self,
        *,
        method: str,
        path: str,
        query: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> Tuple[int, bytes, str, List[Tuple[str, str]]]:
        """Dispatch ``/ui/*``; returns ``(status, body, content_type, extra_headers)``."""
        if path in ("/ui", "/ui/") and method == "GET":
            index_doc = {
                "ok": True,
                "surfaces": ["console", "strata", "mission"],
                "retired_ports": list(RETIRED_UI_PORTS),
            }
            return 200, json.dumps(index_doc).encode("utf-8"), "application/json", []
        if path == "/ui/console" or path.startswith("/ui/console/"):
            return await self._handle_console(
                method=method,
                sub_path=path[len("/ui/console") :] or "/",
                query=query,
                headers=headers,
                body=body,
            )
        if path == "/ui/strata" or path.startswith("/ui/strata/"):
            return self._handle_strata(
                method=method,
                sub_path=path[len("/ui/strata") :] or "/",
                query=query,
            )
        if path == "/ui/mission" or path.startswith("/ui/mission/"):
            return self._handle_mission(
                method=method,
                sub_path=path[len("/ui/mission") :] or "/",
            )
        return (
            404,
            json.dumps({"error": "ui_route_not_found", "path": path}).encode("utf-8"),
            "application/json",
            [],
        )

    async def _handle_console(
        self,
        *,
        method: str,
        sub_path: str,
        query: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> Tuple[int, bytes, str, List[Tuple[str, str]]]:
        if sub_path in ("/", "/index.html") and method == "GET":
            html_body = (
                "<!doctype html><html><head><title>AitherOS Console</title></head>"
                "<body><main data-surface='ui-console'>"
                "AitherOS Console (aitherd-user)</main></body></html>"
            ).encode("utf-8")
            return 200, html_body, "text/html; charset=utf-8", []
        if sub_path == "/health" and method == "GET":
            data = {"ok": True, "surface": "ui-console", "retired_port": 9444}
            return 200, json.dumps(data).encode("utf-8"), "application/json", []
        if sub_path == "/api/snapshot" and method == "GET":
            snap = self._snapshot_provider() if self._snapshot_provider is not None else {}
            data = {"ok": True, "surface": "ui-console", "runtime": snap}
            return 200, json.dumps(data).encode("utf-8"), "application/json", []
        if sub_path == "/console-api" or sub_path.startswith("/console-api/"):
            tail = sub_path[len("/console-api") :] or "/"
            if any(ch in tail for ch in ("\r", "\n", "\x00", "\\")) or ".." in tail.split("/"):
                return (
                    400,
                    json.dumps({"error": "invalid_console_api_path"}).encode("utf-8"),
                    "application/json",
                    [],
                )
            url = f"{self.console_backend}/api{tail}"
            if query:
                url = f"{url}?{query}"
            status, raw, ctype, raw_extra = await asyncio.to_thread(
                self._console_proxy_fn,
                method,
                url,
                body,
                headers,
            )
            # Defense in depth: re-pass Set-Cookie headers through preserve_set_cookie_headers
            # and drop any hop-by-hop / framing headers from upstream responses.
            _blocked_hdrs = frozenset(
                {"content-length", "transfer-encoding", "connection", "content-type"}
            )
            safe_extra: List[Tuple[str, str]] = []
            raw_cookies: List[str] = []
            for k, v in raw_extra:
                lk = str(k or "").strip().lower()
                if not lk or any(ch in lk for ch in ("\r", "\n", "\x00", ":", " ")):
                    continue
                if lk == "set-cookie":
                    raw_cookies.append(v)
                elif lk not in _blocked_hdrs and not any(ch in v for ch in ("\r", "\n", "\x00")):
                    safe_extra.append((k, v))
            safe_extra.extend(preserve_set_cookie_headers(raw_cookies))
            return status, raw, ctype, safe_extra
        return (
            404,
            json.dumps({"error": "not_found", "path": sub_path}).encode("utf-8"),
            "application/json",
            [],
        )

    def _resolve_contained_strata_path(self, rel: str) -> Optional[Path]:
        clean = (rel or "").strip()
        if not clean or clean == "/":
            return self.strata_root
        if "\x00" in clean:
            return None
        cand = Path(clean)
        target = cand.resolve() if cand.is_absolute() else (self.strata_root / clean).resolve()
        try:
            target.relative_to(self.strata_root)
        except ValueError:
            return None
        return target

    def _handle_strata(
        self,
        *,
        method: str,
        sub_path: str,
        query: str,
    ) -> Tuple[int, bytes, str, List[Tuple[str, str]]]:
        if sub_path in ("/", "/index.html") and method == "GET":
            html_body = (
                "<!doctype html><html><head><title>AitherStrata Files</title></head>"
                "<body><main data-surface='ui-strata'>"
                "AitherStrata Files (aitherd-user)</main></body></html>"
            ).encode("utf-8")
            return 200, html_body, "text/html; charset=utf-8", []
        if sub_path == "/health" and method == "GET":
            data = {
                "ok": True,
                "surface": "ui-strata",
                "retired_port": 9445,
                "root": str(self.strata_root),
            }
            return 200, json.dumps(data).encode("utf-8"), "application/json", []
        if sub_path == "/api/list" and method == "GET":
            qs = urllib.parse.parse_qs(query, keep_blank_values=False)
            rel = (qs.get("path") or [""])[0]
            target = self._resolve_contained_strata_path(rel)
            if target is None:
                return (
                    403,
                    json.dumps(
                        {"error": "path_outside_root", "detail": "strata path escapes home root"}
                    ).encode("utf-8"),
                    "application/json",
                    [],
                )
            if not target.is_dir():
                return (
                    404,
                    json.dumps({"error": "not_a_directory"}).encode("utf-8"),
                    "application/json",
                    [],
                )
            entries: List[Dict[str, Any]] = []
            try:
                for child in sorted(
                    target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())
                )[:200]:
                    try:
                        is_dir = child.is_dir()
                        size = child.stat().st_size if child.is_file() else 0
                    except OSError:
                        is_dir = False
                        size = 0
                    entries.append(
                        {
                            "name": child.name,
                            "is_dir": is_dir,
                            "size": size,
                        }
                    )
            except OSError as exc:
                return 500, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json", []
            data = {"ok": True, "path": str(target), "entries": entries}
            return 200, json.dumps(data).encode("utf-8"), "application/json", []
        return (
            404,
            json.dumps({"error": "not_found", "path": sub_path}).encode("utf-8"),
            "application/json",
            [],
        )

    def _handle_mission(
        self,
        *,
        method: str,
        sub_path: str,
    ) -> Tuple[int, bytes, str, List[Tuple[str, str]]]:
        if sub_path in ("/", "/index.html") and method == "GET":
            html_body = (
                "<!doctype html><html><head><title>AitherOS Mission Control</title></head>"
                "<body><main data-surface='ui-mission'>"
                "Mission Control (aitherd-user)</main></body></html>"
            ).encode("utf-8")
            return 200, html_body, "text/html; charset=utf-8", []
        if sub_path in ("/health", "/api/health") and method == "GET":
            data = {"ok": True, "surface": "ui-mission", "retired_port": 9446}
            return 200, json.dumps(data).encode("utf-8"), "application/json", []
        if sub_path == "/api/status" and method == "GET":
            snap = self._snapshot_provider() if self._snapshot_provider is not None else {}
            data = {"ok": True, "surface": "ui-mission", "runtime": snap}
            return 200, json.dumps(data).encode("utf-8"), "application/json", []
        return (
            404,
            json.dumps({"error": "not_found", "path": sub_path}).encode("utf-8"),
            "application/json",
            [],
        )
