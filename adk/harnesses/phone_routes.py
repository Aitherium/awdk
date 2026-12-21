"""FastAPI routes & bidirectional WebSocket relay for the shared Virtual Phone Twin UI.

Mounted on:
  - ``adk.harnesses.daemon`` (:8362): ``GET /phone-twin``, ``/desk/phone/*``, ``WS /desk/phone/stream``
  - ``adk.server`` (``adk serve`` / console): ``GET /phone-twin``, ``/api/phone/*``, ``WS /api/phone/stream``

Proxies cleanly to the local ``awdesk`` loopback bridge (``http://127.0.0.1:47931/phone/*`` and
``ws://127.0.0.1:47931/phone/stream``), respecting ``AWDESK_BRIDGE_URL``, NEVER forwarding foreign
``Origin`` headers upstream, and degrading fail-soft to ``{"ok": false, "status": "offline", ...}``
whenever ``awdesk`` is closed or restarting.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
from typing import Any, Callable, Optional

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse

from adk.desk_bridge import get_bridge_url
from adk.phone_twin import load_phone_twin_html

logger = logging.getLogger("adk.harnesses.phone_routes")

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_LOOPBACK_ORIGIN_RE = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d{1,5})?$")
_EXTENSION_ORIGIN_RE = re.compile(r"^(?:chrome|moz|safari-web)-extension://[A-Za-z0-9._-]+$")
_PROXY_HEADERS = frozenset({
    "x-forwarded-for",
    "cf-connecting-ip",
    "forwarded",
    "x-real-ip",
    "true-client-ip",
    "via",
})
_MAX_WS_FRAME_BYTES = 4 * 1024 * 1024
_DEFAULT_HTTP_TIMEOUT = 10.0


def resolve_phone_bridge_url(get_bridge_url_fn: Optional[Callable[[], str]] = None) -> str:
    """Resolve the upstream awdesk bridge base URL (respecting ``AWDESK_BRIDGE_URL``)."""
    for env_key in ("AWDESK_BRIDGE_URL", "AWDESK_PHONE_BASE_URL"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val.rstrip("/")
    if get_bridge_url_fn is not None:
        return str(get_bridge_url_fn()).rstrip("/")
    return get_bridge_url().rstrip("/")


def resolve_phone_ws_url(get_bridge_url_fn: Optional[Callable[[], str]] = None) -> str:
    """Resolve the upstream awdesk WebSocket stream URL (``ws://127.0.0.1:47931/phone/stream``)."""
    base = resolve_phone_bridge_url(get_bridge_url_fn)
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://"):]
    else:
        ws_base = base
    return f"{ws_base.rstrip('/')}/phone/stream"


def _is_allowed_origin(
    origin: str,
    allowed_origins_fn: Optional[Callable[[], list[str]]] = None,
) -> bool:
    """Allow empty Origin, loopback origins, browser extensions, or configured daemon origins."""
    orig = (origin or "").strip()
    if not orig:
        return True
    if _LOOPBACK_ORIGIN_RE.match(orig):
        return True
    if _EXTENSION_ORIGIN_RE.match(orig):
        return True
    if allowed_origins_fn is not None:
        try:
            if orig in (allowed_origins_fn() or ()):
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def _is_genuine_loopback(client_host: str, headers: Any) -> bool:
    if (client_host or "").strip() not in _LOOPBACK_HOSTS:
        return False
    for h in _PROXY_HEADERS:
        if (headers.get(h) or "").strip():
            return False
    return True


def _extract_bearer(headers: Any, query_params: Any) -> str:
    auth = (headers.get("authorization") or "").strip()
    if auth:
        scheme, _, value = auth.partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            return value.strip()
    q_tok = (query_params.get("token") or "").strip() if query_params is not None else ""
    return q_tok


def _offline_payload(route: str, error: str) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ok": False,
        "status": "offline",
        "error": error or "awdesk phone bridge offline",
    }
    if route == "status":
        base.update({
            "headline": "Virtual Phone Twin offline",
            "model": "",
            "deviceId": "",
            "transport": "",
            "lanAddrs": [],
            "meshAddr": "",
            "port": 47938,
            "meshListening": False,
            "mirrorState": "stopped",
            "notificationsCount": 0,
            "appsCount": 0,
            "notifications": [],
            "apps": [],
            "pinnedPhones": [],
        })
    elif route == "qr":
        base.update({
            "code": "",
            "expiresAt": 0,
            "uri": "",
            "qrDataUrl": "",
            "lanAddrs": [],
            "meshAddr": "",
            "port": 47938,
            "meshListening": False,
        })
    elif route == "apps":
        base.update({"apps": [], "count": 0})
    elif route == "notifications":
        base.update({"notifications": [], "count": 0})
    elif route == "snapshot":
        base.update({"available": False})
    return base


async def _proxy_json_route(
    method: str,
    route: str,
    *,
    body: Optional[dict[str, Any]] = None,
    params: Optional[dict[str, str]] = None,
    get_bridge_url_fn: Optional[Callable[[], str]] = None,
    timeout: float = _DEFAULT_HTTP_TIMEOUT,
) -> JSONResponse:
    """Forward one JSON route to awdesk ``/phone/<route>`` without sending any Origin header."""
    base = resolve_phone_bridge_url(get_bridge_url_fn)
    url = f"{base}/phone/{route.lstrip('/')}"
    headers = {
        "Accept": "application/json",
        "User-Agent": "awdk-phone-twin-proxy/1.0",
    }
    if method.upper() == "POST":
        headers["Content-Type"] = "application/json"
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.request(
                method.upper(),
                url,
                json=body if body is not None else ({} if method.upper() == "POST" else None),
                params=params or None,
                headers=headers,
            )
    except httpx.RequestError as exc:
        return JSONResponse(
            status_code=200,
            content=_offline_payload(route, f"awdesk unreachable ({type(exc).__name__})"),
            headers={"Cache-Control": "no-store"},
        )

    try:
        parsed = resp.json()
    except ValueError:
        parsed = {"ok": 200 <= resp.status_code < 300, "raw": resp.text[:2000]}
    if not isinstance(parsed, dict):
        parsed = {"ok": 200 <= resp.status_code < 300, "data": parsed}
    if 200 <= resp.status_code < 300:
        parsed.setdefault("ok", True)
        return JSONResponse(
            status_code=resp.status_code,
            content=parsed,
            headers={"Cache-Control": "no-store"},
        )
    if resp.status_code in (502, 503, 504):
        out = _offline_payload(route, str(parsed.get("error") or f"HTTP {resp.status_code}"))
        out.update(parsed)
        out["ok"] = False
        return JSONResponse(
            status_code=200,
            content=out,
            headers={"Cache-Control": "no-store"},
        )
    parsed.setdefault("ok", False)
    return JSONResponse(
        status_code=resp.status_code,
        content=parsed,
        headers={"Cache-Control": "no-store"},
    )


async def _proxy_snapshot_route(
    params: dict[str, str],
    *,
    get_bridge_url_fn: Optional[Callable[[], str]] = None,
    timeout: float = _DEFAULT_HTTP_TIMEOUT,
) -> Response:
    """Forward ``GET /phone/snapshot`` (JSON metadata OR raw image bytes when ``?raw=1``)."""
    raw_flag = str(params.get("raw") or "").strip().lower() in ("1", "true")
    if not raw_flag:
        return await _proxy_json_route(
            "GET",
            "snapshot",
            params=params or None,
            get_bridge_url_fn=get_bridge_url_fn,
            timeout=timeout,
        )

    base = resolve_phone_bridge_url(get_bridge_url_fn)
    url = f"{base}/phone/snapshot"
    headers = {
        "Accept": "image/jpeg, image/png, application/json, */*",
        "User-Agent": "awdk-phone-twin-proxy/1.0",
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.get(url, params={"raw": "1"}, headers=headers)
    except httpx.RequestError as exc:
        return JSONResponse(
            status_code=503,
            content=_offline_payload("snapshot", f"awdesk unreachable ({type(exc).__name__})"),
            headers={"Cache-Control": "no-store"},
        )

    ctype = (resp.headers.get("content-type") or "application/octet-stream").split(";", 1)[0].strip()
    return Response(
        content=resp.content,
        status_code=resp.status_code,
        media_type=ctype,
        headers={"Cache-Control": "no-store"},
    )


def _open_upstream_ws(ws_url: str, ws_connect: Optional[Callable[..., Any]] = None):
    """Build a ``websockets.connect(...)`` async context manager without any Origin header."""
    if ws_connect is not None:
        return ws_connect(ws_url)
    import websockets  # noqa: PLC0415

    connect_fn = websockets.connect
    kwargs: dict[str, Any] = {
        "origin": None,
        "compression": None,
        "max_size": _MAX_WS_FRAME_BYTES,
        "open_timeout": 5,
        "ping_interval": 20,
        "ping_timeout": 20,
    }
    try:
        params = inspect.signature(connect_fn).parameters
        if "proxy" in params:
            kwargs["proxy"] = None
    except (TypeError, ValueError):
        pass
    return connect_fn(ws_url, **kwargs)


async def _relay_phone_stream(
    websocket: WebSocket,
    *,
    get_bridge_url_fn: Optional[Callable[[], str]] = None,
    ws_connect: Optional[Callable[..., Any]] = None,
) -> None:
    """Bidirectionally relay binary H.264 + JSON text frames between client and awdesk."""
    await websocket.accept()
    ws_url = resolve_phone_ws_url(get_bridge_url_fn)
    try:
        cm = _open_upstream_ws(ws_url, ws_connect=ws_connect)
    except Exception as exc:  # noqa: BLE001
        try:
            await websocket.send_text(
                json.dumps({
                    "kind": "session",
                    "connected": False,
                    "state": "offline",
                    "error": f"websocket relay unavailable ({type(exc).__name__})",
                })
            )
            await websocket.close(code=1013)
        except Exception:  # noqa: BLE001
            pass
        return

    try:
        async with cm as upstream:
            async def _upstream_to_client() -> None:
                async for msg in upstream:
                    if isinstance(msg, (bytes, bytearray)):
                        await websocket.send_bytes(bytes(msg))
                    else:
                        await websocket.send_text(str(msg))

            async def _client_to_upstream() -> None:
                while True:
                    event = await websocket.receive()
                    etype = event.get("type")
                    if etype == "websocket.disconnect":
                        break
                    raw_bytes = event.get("bytes")
                    raw_text = event.get("text")
                    if raw_bytes is not None:
                        await upstream.send(raw_bytes)
                    elif raw_text is not None:
                        await upstream.send(raw_text)

            t_up = asyncio.create_task(_upstream_to_client())
            t_dn = asyncio.create_task(_client_to_upstream())
            try:
                done, pending = await asyncio.wait(
                    {t_up, t_dn},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    try:
                        task.result()
                    except (WebSocketDisconnect, asyncio.CancelledError):
                        pass
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("phone WS relay leg ended: %s", exc)
            finally:
                for task in (t_up, t_dn):
                    if not task.done():
                        task.cancel()
    except Exception as exc:  # noqa: BLE001
        logger.debug("phone WS upstream %s unavailable: %s", ws_url, exc)
        try:
            await websocket.send_text(
                json.dumps({
                    "kind": "session",
                    "connected": False,
                    "state": "offline",
                    "error": f"awdesk stream unreachable ({type(exc).__name__})",
                })
            )
            await websocket.close(code=1013)
        except Exception:  # noqa: BLE001
            pass
    else:
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass


def create_phone_router(
    *,
    api_prefix: str = "/desk/phone",
    include_ui: bool = True,
    require_auth: bool = True,
    resolve_principal: Optional[Callable[[str, str], Any]] = None,
    bearer: str = "",
    allowed_origins_fn: Optional[Callable[[], list[str]]] = None,
    get_bridge_url_fn: Optional[Callable[[], str]] = None,
    ws_connect: Optional[Callable[..., Any]] = None,
) -> APIRouter:
    """Create a FastAPI router serving the canonical Phone Twin UI, HTTP proxy, and WS stream."""
    prefix = "/" + api_prefix.strip("/")
    router = APIRouter(tags=["phone-twin"])

    def _check_http_access(request: Request) -> None:
        if not require_auth:
            return
        origin = request.headers.get("origin") or ""
        if not _is_allowed_origin(origin, allowed_origins_fn):
            raise HTTPException(status_code=403, detail="origin not allowed")
        client_host = request.client.host if request.client else ""
        is_local = _is_genuine_loopback(client_host, request.headers)
        tok = _extract_bearer(request.headers, request.query_params)
        if tok:
            if resolve_principal is None:
                return
            principal = resolve_principal(tok, bearer)
            if principal is None:
                raise HTTPException(status_code=403, detail="invalid token")
            if not principal.may_reach(request.url.path, request.method):
                raise HTTPException(
                    status_code=403,
                    detail=f"principal {principal.id!r} is not scoped to {request.url.path}",
                )
            return
        if is_local:
            return
        raise HTTPException(status_code=401, detail="missing bearer token")

    def _check_ws_access(websocket: WebSocket) -> tuple[bool, str]:
        if not require_auth:
            return True, ""
        origin = websocket.headers.get("origin") or ""
        if not _is_allowed_origin(origin, allowed_origins_fn):
            return False, "origin not allowed"
        client_host = websocket.client.host if websocket.client else ""
        is_local = _is_genuine_loopback(client_host, websocket.headers)
        tok = _extract_bearer(websocket.headers, websocket.query_params)
        if tok:
            if resolve_principal is None:
                return True, ""
            principal = resolve_principal(tok, bearer)
            if principal is None:
                return False, "invalid token"
            if not principal.may_reach(websocket.url.path, "GET"):
                return False, f"principal {principal.id!r} not scoped to {websocket.url.path}"
            return True, ""
        if is_local:
            return True, ""
        return False, "missing bearer token"

    async def _read_optional_json(request: Request) -> dict[str, Any]:
        raw = await request.body()
        if not raw or not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="body must be a JSON object")
        return data

    if include_ui:
        @router.get("/phone-twin", response_class=HTMLResponse)
        async def phone_twin_ui() -> HTMLResponse:
            """Serve the canonical shared Virtual Phone Twin HTML+CSS+JS UI."""
            return HTMLResponse(
                content=load_phone_twin_html(),
                status_code=200,
                headers={"Cache-Control": "no-store"},
            )

    @router.get(f"{prefix}/status")
    async def phone_status_route(request: Request) -> JSONResponse:
        _check_http_access(request)
        return await _proxy_json_route("GET", "status", get_bridge_url_fn=get_bridge_url_fn)

    @router.post(f"{prefix}/open")
    async def phone_open_route(request: Request) -> JSONResponse:
        _check_http_access(request)
        body = await _read_optional_json(request)
        return await _proxy_json_route("POST", "open", body=body, get_bridge_url_fn=get_bridge_url_fn)

    @router.get(f"{prefix}/qr")
    async def phone_qr_get_route(request: Request) -> JSONResponse:
        _check_http_access(request)
        params: dict[str, str] = {}
        if "refresh" in request.query_params:
            params["refresh"] = request.query_params["refresh"]
        return await _proxy_json_route(
            "GET", "qr", params=params or None, get_bridge_url_fn=get_bridge_url_fn
        )

    @router.post(f"{prefix}/qr")
    async def phone_qr_post_route(request: Request) -> JSONResponse:
        _check_http_access(request)
        body = await _read_optional_json(request)
        return await _proxy_json_route("POST", "qr", body=body, get_bridge_url_fn=get_bridge_url_fn)

    @router.get(f"{prefix}/apps")
    async def phone_apps_route(request: Request) -> JSONResponse:
        _check_http_access(request)
        params: dict[str, str] = {}
        if "refresh" in request.query_params:
            params["refresh"] = request.query_params["refresh"]
        return await _proxy_json_route(
            "GET", "apps", params=params or None, get_bridge_url_fn=get_bridge_url_fn
        )

    @router.post(f"{prefix}/app/open")
    async def phone_app_open_route(request: Request) -> JSONResponse:
        _check_http_access(request)
        body = await _read_optional_json(request)
        return await _proxy_json_route("POST", "app/open", body=body, get_bridge_url_fn=get_bridge_url_fn)

    @router.get(f"{prefix}/notifications")
    async def phone_notifications_route(request: Request) -> JSONResponse:
        _check_http_access(request)
        return await _proxy_json_route("GET", "notifications", get_bridge_url_fn=get_bridge_url_fn)

    @router.post(f"{prefix}/action")
    async def phone_action_route(request: Request) -> JSONResponse:
        _check_http_access(request)
        body = await _read_optional_json(request)
        return await _proxy_json_route("POST", "action", body=body, get_bridge_url_fn=get_bridge_url_fn)

    @router.post(f"{prefix}/pin-desktop")
    async def phone_pin_desktop_route(request: Request) -> JSONResponse:
        _check_http_access(request)
        body = await _read_optional_json(request)
        return await _proxy_json_route(
            "POST", "pin-desktop", body=body, get_bridge_url_fn=get_bridge_url_fn
        )

    @router.get(f"{prefix}/snapshot")
    async def phone_snapshot_route(request: Request) -> Response:
        _check_http_access(request)
        params = {k: v for k, v in request.query_params.items() if k != "token"}
        return await _proxy_snapshot_route(params, get_bridge_url_fn=get_bridge_url_fn)

    @router.websocket(f"{prefix}/stream")
    async def phone_stream_ws(websocket: WebSocket) -> None:
        ok, reason = _check_ws_access(websocket)
        if not ok:
            logger.debug("phone WS %s rejected: %s", websocket.url.path, reason)
            await websocket.close(code=1008)
            return
        await _relay_phone_stream(
            websocket,
            get_bridge_url_fn=get_bridge_url_fn,
            ws_connect=ws_connect,
        )

    return router


class _PhoneCorsAndFrameMiddleware:
    """ASGI middleware granting loopback/extension CORS & iframe-friendly headers for Phone Twin."""

    def __init__(
        self,
        app: Any,
        *,
        api_prefix: str = "/desk/phone",
        allowed_origins_fn: Optional[Callable[[], list[str]]] = None,
    ) -> None:
        self.app = app
        self.api_prefix = "/" + api_prefix.strip("/")
        self.allowed_origins_fn = allowed_origins_fn

    def _matches(self, path: str) -> bool:
        return path == "/phone-twin" or path == self.api_prefix or path.startswith(self.api_prefix + "/")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        if not self._matches(path):
            await self.app(scope, receive, send)
            return

        req_headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in (scope.get("headers") or [])
        }
        origin = (req_headers.get("origin") or "").strip()
        method = str(scope.get("method") or "GET").upper()

        if origin and not _is_allowed_origin(origin, self.allowed_origins_fn):
            resp = JSONResponse(status_code=403, content={"ok": False, "error": "origin not allowed"})
            await resp(scope, receive, send)
            return

        if method == "OPTIONS" and origin:
            cors_headers = {
                "Access-Control-Allow-Origin": origin,
                "Vary": "Origin",
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, Content-Type",
                "Access-Control-Allow-Credentials": "true",
                "Access-Control-Max-Age": "600",
            }
            if req_headers.get("access-control-request-private-network") == "true":
                cors_headers["Access-Control-Allow-Private-Network"] = "true"
            resp = Response(status_code=204, headers=cors_headers)
            await resp(scope, receive, send)
            return

        async def _send_wrapper(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                raw_hdrs: list[tuple[bytes, bytes]] = list(message.get("headers") or [])
                if path == "/phone-twin":
                    raw_hdrs = [
                        (k, v) for (k, v) in raw_hdrs if k.lower() != b"x-frame-options"
                    ]
                if origin:
                    raw_hdrs = [
                        (k, v)
                        for (k, v) in raw_hdrs
                        if k.lower() not in (
                            b"access-control-allow-origin",
                            b"access-control-allow-credentials",
                        )
                    ]
                    raw_hdrs.append((b"access-control-allow-origin", origin.encode("latin-1")))
                    raw_hdrs.append((b"access-control-allow-credentials", b"true"))
                    if not any(k.lower() == b"vary" for (k, _) in raw_hdrs):
                        raw_hdrs.append((b"vary", b"Origin"))
                message = {**message, "headers": raw_hdrs}
            await send(message)

        await self.app(scope, receive, _send_wrapper)


def mount_phone_routes(
    app: Any,
    *,
    api_prefix: str = "/desk/phone",
    include_ui: bool = True,
    require_auth: bool = True,
    resolve_principal: Optional[Callable[[str, str], Any]] = None,
    bearer: str = "",
    allowed_origins_fn: Optional[Callable[[], list[str]]] = None,
    get_bridge_url_fn: Optional[Callable[[], str]] = None,
    ws_connect: Optional[Callable[..., Any]] = None,
) -> None:
    """Mount Phone Twin routes + loopback/iframe-friendly CORS middleware on a FastAPI app."""
    router = create_phone_router(
        api_prefix=api_prefix,
        include_ui=include_ui,
        require_auth=require_auth,
        resolve_principal=resolve_principal,
        bearer=bearer,
        allowed_origins_fn=allowed_origins_fn,
        get_bridge_url_fn=get_bridge_url_fn,
        ws_connect=ws_connect,
    )
    app.include_router(router)
    app.add_middleware(
        _PhoneCorsAndFrameMiddleware,
        api_prefix=api_prefix,
        allowed_origins_fn=allowed_origins_fn,
    )
