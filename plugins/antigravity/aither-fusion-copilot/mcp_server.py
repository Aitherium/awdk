#!/usr/bin/env python3
"""Stdio MCP server for the Aither Fusion Copilot Antigravity plugin.

Exposes:
  - fusion_run
  - fusion_policy
  - fusion_usage
  - fusion_deliver_deal
  - fusion_deep_research
"""
from __future__ import annotations

import asyncio
import errno
import http.client
import ipaddress
import json
import os
from pathlib import Path
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

SERVER_NAME = "aither-fusion-copilot"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"

DEFAULT_ROUTER_URL = "https://127.0.0.1:8150"
_TAILNET_NET = ipaddress.ip_network("100.64.0.0/10")

_REPO_ROOT_CANDIDATES = [
    Path("/var/mnt/c/AitherOS-Fresh"),
    Path("/mnt/c/AitherOS-Fresh"),
]


def _ensure_aither_paths() -> None:
    env_root = os.environ.get("AITHER_ROOT", "").strip()
    roots = [Path(env_root)] if env_root else []
    roots.extend(_REPO_ROOT_CANDIDATES)
    for root in roots:
        for sub in ("AitherOS", "awdk"):
            candidate = root / sub
            if candidate.is_dir():
                s = str(candidate)
                if s not in sys.path:
                    sys.path.insert(0, s)


def _router_base_url() -> str:
    raw = (
        os.environ.get("AWROUTER_URL")
        or os.environ.get("AITHER_ROUTER_URL")
        or os.environ.get("AITHER_MICROSCHEDULER_URL")
        or DEFAULT_ROUTER_URL
    ).strip()
    return raw.rstrip("/") if raw else DEFAULT_ROUTER_URL


def _is_self_hosted(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    if host.endswith((".local", ".lan", ".internal", ".ts.net")):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local or (ip in _TAILNET_NET)
    except ValueError:
        return False


def _ssl_context_for(url: str) -> ssl.SSLContext | None:
    if not url.startswith("https://"):
        return None
    if _is_self_hosted(url):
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
    headers = {"Accept": "application/json"}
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
                    body = {"raw": raw[:4000]}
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


def tool_fusion_run(args: dict[str, Any]) -> dict[str, Any]:
    task = str(args.get("task") or "").strip()
    if not task:
        return {"ok": False, "error": "task is required"}
    base_url = _router_base_url()
    tid = _default_tenant(args)
    wid = _default_workspace(args)
    workspace_dir = str(args.get("workspace_dir") or os.getcwd()).strip()
    preset = str(args.get("preset") or "").strip().lower()
    mode = str(args.get("mode") or "code_edit").strip()
    budget_seconds = float(args.get("budget_seconds", 900.0) or 900.0)
    enable_neurons = bool(args.get("enable_neurons", True))
    enable_mcts_checkpoints = bool(args.get("enable_mcts_checkpoints", True))

    payload: dict[str, Any] = {
        "task": task,
        "workspace_dir": workspace_dir,
        "tenant_id": tid,
        "workspace_id": wid,
        "surface": "antigravity-fusion-copilot",
        "mode": mode,
        "budget_seconds": budget_seconds,
        "enable_neurons": enable_neurons,
        "enable_mcts_checkpoints": enable_mcts_checkpoints,
    }
    if preset:
        payload["preset"] = preset

    res = _http_json(
        "POST",
        f"{base_url}/v1/fusion/run",
        payload=payload,
        tenant_id=tid,
        workspace_id=wid,
        timeout=max(budget_seconds + 30.0, 120.0),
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


def tool_fusion_policy(args: dict[str, Any]) -> dict[str, Any]:
    base_url = _router_base_url()
    tid = _default_tenant(args)
    wid = _default_workspace(args)
    preset = str(args.get("preset") or "").strip().lower()
    has_egress = "allow_cloud_egress" in args and args["allow_cloud_egress"] is not None

    if preset or has_egress:
        body: dict[str, Any] = {"tenant_id": tid, "workspace_id": wid}
        if preset:
            body["preset"] = preset
            body["apply_preset_defaults"] = True
        if has_egress:
            body["allow_cloud_egress"] = bool(args["allow_cloud_egress"])
        res = _http_json(
            "PUT",
            f"{base_url}/v1/fusion/policy",
            payload=body,
            tenant_id=tid,
            workspace_id=wid,
            timeout=10.0,
        )
        action = "updated"
    else:
        qs = urllib.parse.urlencode({"tenant_id": tid, "workspace_id": wid})
        res = _http_json(
            "GET",
            f"{base_url}/v1/fusion/policy?{qs}",
            tenant_id=tid,
            workspace_id=wid,
            timeout=10.0,
        )
        action = "read"

    if not res.get("ok"):
        return res
    data = res.get("data") or {}
    return {
        "ok": True,
        "action": action,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "base_url": base_url,
        **(data if isinstance(data, dict) else {"data": data}),
    }


def tool_fusion_usage(args: dict[str, Any]) -> dict[str, Any]:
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


def tool_fusion_deliver_deal(args: dict[str, Any]) -> dict[str, Any]:
    deal_id = str(args.get("deal_id") or "").strip()
    if not deal_id:
        return {"ok": False, "error": "deal_id is required"}

    _ensure_aither_paths()
    try:
        from lib.orchestration.openaw_business_pipeline import run_openaw_business_pipeline
    except Exception as exc:
        return {"ok": False, "error": f"openaw_business_pipeline unavailable: {exc}"}

    project_slug = str(args.get("project_slug") or "").strip()
    task = str(args.get("task") or "").strip()
    workspace_dir = str(args.get("workspace_dir") or os.getcwd()).strip()
    preset = str(args.get("preset") or "").strip().lower()
    tenant_id = str(args.get("tenant_id") or "").strip()
    workspace_id = str(args.get("workspace_id") or "").strip()
    expedition_id = str(args.get("expedition_id") or "").strip()
    zeroauthy_token = str(args.get("zeroauthy_token") or "").strip()

    try:
        result = asyncio.run(
            run_openaw_business_pipeline(
                deal_id=deal_id,
                project_slug=project_slug,
                task=task,
                workspace_dir=workspace_dir,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                preset=preset,
                expedition_id=expedition_id,
                zeroauthy_token=zeroauthy_token,
            )
        )
        if isinstance(result, dict):
            return result
        return {"ok": True, "result": result}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def tool_fusion_deep_research(args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "query is required"}

    fusion_preset = str(args.get("fusion_preset") or "balanced").strip().lower()
    angles = int(args.get("angles", 3) or 3)
    tid = _default_tenant(args)
    wid = _default_workspace(args)

    _ensure_aither_paths()
    try:
        from adk.toolpacks import deep_research as dr_pack

        tools_mod = dr_pack._load_engine()
        session = dr_pack._build_session(tools_mod)
        fns = tools_mod.build_research_tools(session)
        dr_fn = None
        for fn in fns:
            name = getattr(fn, "__name__", "")
            if name in ("deep_research", "dr_deep_research"):
                dr_fn = fn
                break
        if dr_fn is None:
            return {"ok": False, "error": "deep_research function not found in deep_research v1.1.0 engine"}

        raw = asyncio.run(
            dr_fn(
                topic=query,
                angles=angles,
                use_fusion=True,
                fusion_preset=fusion_preset,
                tenant_id=tid,
                workspace_id=wid,
            )
        )
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return {"ok": True, "pack_version": "1.1.0", "use_fusion": True, "fusion_preset": fusion_preset, **parsed}
            except json.JSONDecodeError:
                pass
            return {"ok": True, "pack_version": "1.1.0", "use_fusion": True, "fusion_preset": fusion_preset, "report": raw}
        return {"ok": True, "pack_version": "1.1.0", "use_fusion": True, "fusion_preset": fusion_preset, "result": raw}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "fusion_run",
        "description": "Dispatch a coding or QA task to AitherOS Fusion (POST /v1/fusion/run) with Platform Neurons and MCTS checkpoints.",
        "schema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Engineering, build, or QA task description."},
                "workspace_dir": {"type": "string", "description": "Local workspace directory path (defaults to cwd)."},
                "preset": {
                    "type": "string",
                    "enum": ["sovereign", "balanced", "max"],
                    "description": "Optional Fusion preset override.",
                },
                "tenant_id": {"type": "string", "description": "Tenant ID (default: tnt_default).", "default": "tnt_default"},
                "workspace_id": {"type": "string", "description": "Workspace ID (default: ws_default).", "default": "ws_default"},
                "enable_neurons": {"type": "boolean", "description": "Fire Platform Neurons pre-flight (default: true).", "default": True},
                "enable_mcts_checkpoints": {"type": "boolean", "description": "Preserve MCTS checkpoints (default: true).", "default": True},
                "mode": {"type": "string", "description": "Execution mode, e.g. code_edit or qa (default: code_edit).", "default": "code_edit"},
                "budget_seconds": {"type": "number", "description": "Time budget in seconds (default: 900).", "default": 900.0},
            },
            "required": ["task"],
            "additionalProperties": False,
        },
        "fn": tool_fusion_run,
    },
    {
        "name": "fusion_policy",
        "description": "Read (GET /v1/fusion/policy) or update (PUT /v1/fusion/policy) the active Fusion routing preset for a tenant/workspace.",
        "schema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": ["sovereign", "balanced", "max"],
                    "description": "When provided, updates the policy to this preset via PUT /v1/fusion/policy; omit to read via GET.",
                },
                "tenant_id": {"type": "string", "description": "Tenant ID (default: tnt_default).", "default": "tnt_default"},
                "workspace_id": {"type": "string", "description": "Workspace ID (default: ws_default).", "default": "ws_default"},
                "allow_cloud_egress": {
                    "type": "boolean",
                    "description": "Optional explicit cloud egress override when updating policy.",
                },
            },
            "additionalProperties": False,
        },
        "fn": tool_fusion_policy,
    },
    {
        "name": "fusion_usage",
        "description": "Fetch Fusion 24h and cumulative run counts, spend, local token share, and savings telemetry via GET /v1/fusion/usage.",
        "schema": {
            "type": "object",
            "properties": {
                "tenant_id": {"type": "string", "description": "Tenant ID (default: tnt_default).", "default": "tnt_default"},
                "workspace_id": {"type": "string", "description": "Workspace ID (default: ws_default).", "default": "ws_default"},
            },
            "additionalProperties": False,
        },
        "fn": tool_fusion_usage,
    },
    {
        "name": "fusion_deliver_deal",
        "description": "Execute the unified openaw_business_pipeline (zeroauthy -> SalesCompel CRM -> openaw.org -> AitherOS Fusion) for a customer deal.",
        "schema": {
            "type": "object",
            "properties": {
                "deal_id": {"type": "string", "description": "SalesCompel Opportunity/Deal ID to ingest and deliver."},
                "project_slug": {"type": "string", "description": "Optional openaw.org project slug."},
                "task": {"type": "string", "description": "Optional explicit engineering/ops task prompt."},
                "workspace_dir": {"type": "string", "description": "Local workspace directory for Fusion execution."},
                "preset": {
                    "type": "string",
                    "enum": ["sovereign", "balanced", "max"],
                    "description": "Optional Fusion preset.",
                },
                "tenant_id": {"type": "string", "description": "Fallback tenant ID if no zeroauthy OIDC token is configured."},
                "workspace_id": {"type": "string", "description": "Fallback workspace ID if no zeroauthy OIDC token is configured."},
                "expedition_id": {"type": "string", "description": "Optional Expedition ID."},
                "zeroauthy_token": {"type": "string", "description": "Optional zeroauthy OIDC Bearer access token."},
            },
            "required": ["deal_id"],
            "additionalProperties": False,
        },
        "fn": tool_fusion_deliver_deal,
    },
    {
        "name": "fusion_deep_research",
        "description": "Run deep_research v1.1.0 multi-angle web sweep with AitherOS Fusion QA synthesis enabled (use_fusion=True).",
        "schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Research topic or question to investigate."},
                "fusion_preset": {
                    "type": "string",
                    "enum": ["sovereign", "balanced", "max"],
                    "description": "Fusion preset for QA synthesis (default: balanced).",
                    "default": "balanced",
                },
                "angles": {"type": "integer", "description": "Number of query angles (1-5, default: 3).", "default": 3},
                "tenant_id": {"type": "string", "description": "Tenant ID (default: tnt_default).", "default": "tnt_default"},
                "workspace_id": {"type": "string", "description": "Workspace ID (default: ws_default).", "default": "ws_default"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "fn": tool_fusion_deep_research,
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
