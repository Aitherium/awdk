#!/usr/bin/env python3
"""Stdio MCP server for the awrouter (Aither Router) Antigravity plugin.

Exposes:
  - router_mode
  - router_models
  - router_presets
  - router_policy_get
  - router_policy_set
  - router_usage
  - router_doctor
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import errno
import http.client
import ipaddress
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

SERVER_NAME = "aither-router"
CANONICAL_SERVER_NAME = "awrouter"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"

DEFAULT_ROUTER_URL = "https://127.0.0.1:8150"
HOSTED_ROUTER_URL = "https://api.aitherium.com"

DOCTOR_TARGETS = [
    {"name": "router", "label": "awrouter (:8150)", "url": "https://127.0.0.1:8150/health"},
    {"name": "local_primary", "label": "Local primary inference (:8126)", "url": "http://127.0.0.1:8126/health"},
    {"name": "local_vision", "label": "Local vision/companion (:8098)", "url": "http://127.0.0.1:8098/health"},
]


def _doctor_targets() -> list[dict[str, str]]:
    """Build live health probe targets from loopback defaults + explicit env peers."""
    router_url = _router_base_url()
    targets: list[dict[str, str]] = [
        {"name": "router", "label": f"awrouter ({router_url})", "url": f"{router_url}/health"},
        {"name": "local_primary", "label": "Local primary inference (:8126)", "url": "http://127.0.0.1:8126/health"},
        {"name": "local_vision", "label": "Local vision/companion (:8098)", "url": "http://127.0.0.1:8098/health"},
    ]
    raw_extra = os.environ.get("AWROUTER_DOCTOR_TARGETS", "").strip()
    if raw_extra:
        try:
            parsed = json.loads(raw_extra)
            if isinstance(parsed, list):
                for idx, item in enumerate(parsed):
                    if isinstance(item, dict) and item.get("url"):
                        targets.append({
                            "name": str(item.get("name") or f"custom_{idx}"),
                            "label": str(item.get("label") or item["url"]),
                            "url": str(item["url"]),
                        })
                    elif isinstance(item, str) and item.strip():
                        u = item.strip().rstrip("/")
                        targets.append({"name": f"custom_{idx}", "label": u, "url": u if u.endswith("/health") else f"{u}/health"})
        except Exception:
            for idx, entry in enumerate(raw_extra.split(",")):
                u = entry.strip().rstrip("/")
                if u:
                    targets.append({"name": f"custom_{idx}", "label": u, "url": u if u.endswith("/health") else f"{u}/health"})
    dgx_url = os.environ.get("AITHER_AWZEAL35_DGX_URL", "").strip().rstrip("/")
    if dgx_url:
        targets.append({"name": "remote_engineer", "label": f"Remote engineer peer ({dgx_url})", "url": f"{dgx_url}/health"})
    apex_url = os.environ.get("AITHER_APEX_URL", "").strip().rstrip("/")
    if apex_url:
        targets.append({"name": "remote_apex", "label": f"Remote apex peer ({apex_url})", "url": f"{apex_url}/health"})
    return targets

_TAILNET_NET = ipaddress.ip_network("100.64.0.0/10")


def _router_base_url() -> str:
    raw = (
        os.environ.get("AWROUTER_URL")
        or os.environ.get("AITHER_ROUTER_URL")
        or os.environ.get("AITHER_MICROSCHEDULER_URL")
        or DEFAULT_ROUTER_URL
    ).strip()
    return raw.rstrip("/") if raw else DEFAULT_ROUTER_URL


def _classify_host(url: str) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    scope = "public"
    if host in ("127.0.0.1", "localhost", "::1"):
        scope = "loopback"
    elif host.endswith(".local") or host.endswith(".lan") or host.endswith(".internal"):
        scope = "lan"
    elif host.endswith(".ts.net"):
        scope = "tailnet"
    else:
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_loopback:
                scope = "loopback"
            elif ip in _TAILNET_NET:
                scope = "tailnet"
            elif ip.is_private or ip.is_link_local:
                scope = "lan"
        except ValueError:
            scope = "public"

    is_self_hosted = scope in ("loopback", "lan", "tailnet")
    return {
        "base_url": url,
        "host": host,
        "network_scope": scope,
        "mode": "self_hosted" if is_self_hosted else "hosted",
        "billing": "unmetered" if is_self_hosted else "metered",
        "metered": not is_self_hosted,
        "estimated_router_fee_usd": 0.0 if is_self_hosted else None,
        "pricing_label": (
            "$0 unmetered (self-hosted)"
            if is_self_hosted
            else f"hosted metered ({host or HOSTED_ROUTER_URL})"
        ),
    }


def _ssl_context_for(url: str) -> ssl.SSLContext | None:
    if not url.startswith("https://"):
        return None
    info = _classify_host(url)
    if info["mode"] == "self_hosted":
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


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


def _iter_exc_chain(exc: BaseException):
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
        if any(m in str(cur).lower() for m in _CERT_VERIFY_MARKERS):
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
        msg = str(cur).lower()
        if "connection reset by peer" in msg or "errno 104" in msg:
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


def _is_tls_scheme_mismatch(exc: BaseException) -> bool:
    if _is_cert_verification_error(exc):
        return False
    for cur in _iter_exc_chain(exc):
        if isinstance(cur, (ssl.SSLError, http.client.BadStatusLine, http.client.RemoteDisconnected)):
            return True
        msg = str(cur).lower()
        if any(m in msg for m in _TLS_MISMATCH_MARKERS):
            return True
        reason = getattr(cur, "reason", None)
        if isinstance(reason, str) and any(m in reason.lower() for m in _TLS_MISMATCH_MARKERS):
            return True
    return False


def _should_retry_alternate_scheme(url: str, exc: BaseException) -> bool:
    if _is_cert_verification_error(exc):
        return False
    if _is_tls_scheme_mismatch(exc):
        return True
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme.lower() == "http":
        if _is_connection_reset_error(exc):
            return True
        if (parsed.port == 8150 or ":8150" in url) and _is_timeout_error(exc):
            return True
    return False


def _alternate_scheme_url(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https":
        return urllib.parse.urlunparse(parsed._replace(scheme="http"))
    if parsed.scheme == "http":
        return urllib.parse.urlunparse(parsed._replace(scheme="https"))
    return None


def _http_json(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    tenant_id: str | None = None,
    workspace_id: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    headers = {
        "Accept": "application/json",
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if tenant_id:
        headers["X-Aither-Tenant"] = tenant_id
    if workspace_id:
        headers["X-Aither-Workspace"] = workspace_id
    api_key = os.environ.get("AITHER_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    candidates = [url]
    alt = _alternate_scheme_url(url)
    if alt:
        candidates.append(alt)

    for idx, target in enumerate(candidates):
        req = urllib.request.Request(target, data=data, headers=headers, method=method.upper())
        ctx = _ssl_context_for(target)
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
                try:
                    body = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError:
                    body = {"raw": raw[:2000]}
                return {
                    "ok": 200 <= resp.status < 300,
                    "http_status": resp.status,
                    "latency_ms": elapsed_ms,
                    "url": target,
                    "data": body,
                }
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            try:
                err_body = json.loads(raw) if raw.strip() else raw
            except json.JSONDecodeError:
                err_body = raw[:1000]
            return {
                "ok": False,
                "http_status": exc.code,
                "latency_ms": elapsed_ms,
                "url": target,
                "error": err_body or str(exc),
            }
        except Exception as exc:
            if idx == 0 and len(candidates) > 1 and _should_retry_alternate_scheme(target, exc):
                continue
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            return {
                "ok": False,
                "http_status": 0,
                "latency_ms": elapsed_ms,
                "url": target,
                "error": f"{type(exc).__name__}: {exc}",
            }
    return {"ok": False, "http_status": 0, "latency_ms": 0.0, "url": url, "error": "unreachable"}


def _default_tenant(args: dict[str, Any]) -> str:
    return str(args.get("tenant_id") or os.environ.get("AITHER_TENANT_ID") or "tnt_default").strip()


def _default_workspace(args: dict[str, Any]) -> str:
    return str(args.get("workspace_id") or os.environ.get("AITHER_WORKSPACE_ID") or "ws_default").strip()


def tool_router_mode(args: dict[str, Any]) -> dict[str, Any]:
    url = str(args.get("router_url") or _router_base_url()).strip().rstrip("/")
    info = _classify_host(url)
    info["ok"] = True
    health = _http_json("GET", f"{url}/health", timeout=4.0)
    info["reachable"] = bool(health.get("ok"))
    info["http_status"] = health.get("http_status", 0)
    info["latency_ms"] = health.get("latency_ms")
    if health.get("ok"):
        info["health"] = health.get("data")
    else:
        info["health_error"] = health.get("error")
    info["hosted_fallback_url"] = HOSTED_ROUTER_URL
    return info


def tool_router_models(args: dict[str, Any]) -> dict[str, Any]:
    base_url = _router_base_url()
    available_only = bool(args.get("available_only", False))
    res = _http_json("GET", f"{base_url}/v1/models", timeout=10.0)
    if not res.get("ok"):
        return res
    payload = res.get("data") or {}
    models = payload.get("data") if isinstance(payload, dict) else []
    if not isinstance(models, list):
        models = []
    available = [
        m.get("id")
        for m in models
        if isinstance(m, dict) and (m.get("aither") or {}).get("available") is True
    ]
    lora_aliases = [
        m.get("id")
        for m in models
        if isinstance(m, dict) and (m.get("aither") or {}).get("virtual_lora") is True
    ]
    filtered = (
        [m for m in models if isinstance(m, dict) and (m.get("aither") or {}).get("available") is True]
        if available_only
        else models
    )
    return {
        "ok": True,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "base_url": base_url,
        "total_count": len(models),
        "available_count": len(available),
        "available_models": available,
        "lora_aliases": lora_aliases,
        "models": filtered,
    }


def tool_router_presets(args: dict[str, Any]) -> dict[str, Any]:
    base_url = _router_base_url()
    res = _http_json("GET", f"{base_url}/v1/fusion/presets", timeout=10.0)
    if not res.get("ok"):
        return res
    data = res.get("data") or {}
    return {
        "ok": True,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "base_url": base_url,
        **(data if isinstance(data, dict) else {"data": data}),
    }


def tool_router_policy_get(args: dict[str, Any]) -> dict[str, Any]:
    base_url = _router_base_url()
    tid = _default_tenant(args)
    wid = _default_workspace(args)
    qs = urllib.parse.urlencode({"tenant_id": tid, "workspace_id": wid})
    res = _http_json(
        "GET",
        f"{base_url}/v1/fusion/policy?{qs}",
        tenant_id=tid,
        workspace_id=wid,
        timeout=10.0,
    )
    if not res.get("ok"):
        return res
    data = res.get("data") or {}
    return {
        "ok": True,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "base_url": base_url,
        **(data if isinstance(data, dict) else {"data": data}),
    }


def tool_router_policy_set(args: dict[str, Any]) -> dict[str, Any]:
    base_url = _router_base_url()
    tid = _default_tenant(args)
    wid = _default_workspace(args)
    body: dict[str, Any] = {
        "tenant_id": tid,
        "workspace_id": wid,
    }
    preset = str(args.get("preset") or "").strip().lower()
    if preset:
        body["preset"] = preset
        body["apply_preset_defaults"] = True
    if "allow_cloud_egress" in args and args["allow_cloud_egress"] is not None:
        body["allow_cloud_egress"] = bool(args["allow_cloud_egress"])

    res = _http_json(
        "PUT",
        f"{base_url}/v1/fusion/policy",
        payload=body,
        tenant_id=tid,
        workspace_id=wid,
        timeout=10.0,
    )
    if not res.get("ok"):
        return res
    data = res.get("data") or {}
    return {
        "ok": True,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "base_url": base_url,
        **(data if isinstance(data, dict) else {"data": data}),
    }


def tool_router_usage(args: dict[str, Any]) -> dict[str, Any]:
    base_url = _router_base_url()
    tid = _default_tenant(args)
    wid = _default_workspace(args)
    qs = urllib.parse.urlencode({"tenant_id": tid, "workspace_id": wid})
    res = _http_json(
        "GET",
        f"{base_url}/v1/fusion/usage?{qs}",
        tenant_id=tid,
        workspace_id=wid,
        timeout=10.0,
    )
    if not res.get("ok"):
        return res
    data = res.get("data") or {}
    return {
        "ok": True,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "base_url": base_url,
        **(data if isinstance(data, dict) else {"data": data}),
    }


def _probe_target(target: dict[str, str]) -> dict[str, Any]:
    res = _http_json("GET", target["url"], timeout=3.5)
    body = res.get("data") if isinstance(res.get("data"), dict) else {}
    summary: dict[str, Any] = {
        "name": target["name"],
        "label": target["label"],
        "url": target["url"],
        "ok": bool(res.get("ok")),
        "http_status": res.get("http_status", 0),
        "latency_ms": res.get("latency_ms"),
    }
    if res.get("ok"):
        for key in ("status", "service", "engine", "model", "vision", "uptime_sec", "uptime_s", "last_single_tps"):
            if key in body:
                summary[key] = body[key]
    else:
        summary["error"] = res.get("error")
    return summary


def tool_router_doctor(args: dict[str, Any]) -> dict[str, Any]:
    targets = _doctor_targets()
    with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
        probes = list(pool.map(_probe_target, targets))
    healthy = sum(1 for p in probes if p["ok"])
    mode_info = _classify_host(_router_base_url())
    return {
        "ok": healthy == len(probes),
        "mode": mode_info["mode"],
        "pricing_label": mode_info["pricing_label"],
        "healthy_count": healthy,
        "total_count": len(probes),
        "all_healthy": healthy == len(probes),
        "endpoints": probes,
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "router_mode",
        "description": "Detect whether awrouter is running in free self-hosted mode (loopback/LAN/Tailnet -> $0 unmetered) or hosted metered mode (https://api.aitherium.com), and probe /health.",
        "schema": {
            "type": "object",
            "properties": {
                "router_url": {
                    "type": "string",
                    "description": "Optional router URL override to classify and probe (defaults to AWROUTER_URL / AITHER_ROUTER_URL / https://127.0.0.1:8150).",
                }
            },
            "additionalProperties": False,
        },
        "fn": tool_router_mode,
    },
    {
        "name": "router_models",
        "description": "List models registered on awrouter via GET /v1/models, including local/cloud availability and backend health.",
        "schema": {
            "type": "object",
            "properties": {
                "available_only": {
                    "type": "boolean",
                    "description": "When true, return only currently available models (default: false).",
                    "default": False,
                }
            },
            "additionalProperties": False,
        },
        "fn": tool_router_models,
    },
    {
        "name": "router_presets",
        "description": "Fetch live Aither Fusion routing presets (sovereign, balanced, max) and benchmark cost data via GET /v1/fusion/presets.",
        "schema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "fn": tool_router_presets,
    },
    {
        "name": "router_policy_get",
        "description": "Read the active Fusion routing policy for a tenant and workspace via GET /v1/fusion/policy.",
        "schema": {
            "type": "object",
            "properties": {
                "tenant_id": {"type": "string", "description": "Tenant ID (default: tnt_default).", "default": "tnt_default"},
                "workspace_id": {"type": "string", "description": "Workspace ID (default: ws_default).", "default": "ws_default"},
            },
            "additionalProperties": False,
        },
        "fn": tool_router_policy_get,
    },
    {
        "name": "router_policy_set",
        "description": "Update the Fusion routing preset and/or cloud egress policy for a tenant and workspace via PUT /v1/fusion/policy.",
        "schema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": ["sovereign", "balanced", "max"],
                    "description": "Fusion preset to activate.",
                },
                "tenant_id": {"type": "string", "description": "Tenant ID (default: tnt_default).", "default": "tnt_default"},
                "workspace_id": {"type": "string", "description": "Workspace ID (default: ws_default).", "default": "ws_default"},
                "allow_cloud_egress": {
                    "type": "boolean",
                    "description": "Explicitly allow or forbid cloud egress (overrides preset default when provided).",
                },
            },
            "additionalProperties": False,
        },
        "fn": tool_router_policy_set,
    },
    {
        "name": "router_usage",
        "description": "Fetch Fusion run count, 24h spend, local share, and savings telemetry via GET /v1/fusion/usage.",
        "schema": {
            "type": "object",
            "properties": {
                "tenant_id": {"type": "string", "description": "Tenant ID (default: tnt_default).", "default": "tnt_default"},
                "workspace_id": {"type": "string", "description": "Workspace ID (default: ws_default).", "default": "ws_default"},
            },
            "additionalProperties": False,
        },
        "fn": tool_router_usage,
    },
    {
        "name": "router_doctor",
        "description": (
            "Run a live parallel health probe across the configured awrouter URL, "
            "local loopback inference endpoints (:8126, :8098), and any explicitly "
            "configured remote peers (AWROUTER_DOCTOR_TARGETS, AITHER_AWZEAL35_DGX_URL, AITHER_APEX_URL)."
        ),
        "schema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "fn": tool_router_doctor,
    },
]

BY_NAME = {t["name"]: t for t in TOOLS}


def _handle(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    mid = msg.get("id")

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}

    if isinstance(method, str) and method.startswith("notifications/"):
        return None

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "tools": [
                    {
                        "name": t["name"],
                        "description": t["description"],
                        "inputSchema": t["schema"],
                    }
                    for t in TOOLS
                ]
            },
        }

    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name", "")
        tool = BY_NAME.get(name)
        if tool is None:
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32601, "message": f"Unknown tool: {name!r}"},
            }
        try:
            out = tool["fn"](params.get("arguments") or {})
        except Exception as exc:
            out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "content": [
                    {"type": "text", "text": json.dumps(out, indent=2, default=str)}
                ]
            },
        }

    if mid is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": mid,
        "error": {"code": -32601, "message": f"Unknown method: {method!r}"},
    }


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = _handle(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
