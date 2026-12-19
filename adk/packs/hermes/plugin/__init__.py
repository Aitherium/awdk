"""AitherOS thin-orchestrator plugin for Hermes Agent v1.0+ (stdlib-only).

Registers 5 low-token orchestration tools under toolset ``aitheros`` so Hermes can
run as a fast, $0-cloud local dispatcher driving Aither, awdk, AitherOS Fusion,
Genesis, and Aitherium without dumping 60+ raw MCP schemas into local context.
"""

from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_ROUTER_URL = lambda: (
    os.environ.get("AWROUTER_URL")
    or os.environ.get("AITHER_ROUTER_URL")
    or "https://127.0.0.1:8150"
).rstrip("/")
_AWZEAL_URL = lambda: os.environ.get("AITHER_AWZEAL_URL", "http://127.0.0.1:8126").rstrip("/")
_AWSH_URL = lambda: os.environ.get("AITHER_AWSH_URL", "http://127.0.0.1:8362").rstrip("/")
_GATEWAY_URL = lambda: os.environ.get("AITHER_GATEWAY_URL", "http://127.0.0.1:8182/mcp").rstrip("/")


def _ssl_context(url: str) -> ssl.SSLContext | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        return None
    if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


def _http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    hdrs = {
        "Accept": "application/json, text/event-stream",
        "X-Priority": "critical",
        "X-Caller-Priority": "0",
    }
    if headers:
        hdrs.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context(url)) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return {"ok": True, "http_status": resp.status}
            # Support SSE-framed JSON-RPC responses from Streamable HTTP MCP
            if raw.startswith("data:") or "\ndata:" in raw:
                for line in reversed(raw.splitlines()):
                    if line.startswith("data:"):
                        body = line[5:].strip()
                        if body and body != "[DONE]":
                            return json.loads(body)
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        return {"ok": False, "http_status": exc.code, "error": body or str(exc), "url": url}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "url": url}


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _handle_fusion(args: dict[str, Any], **_kwargs: Any) -> str:
    task = str(args.get("task") or "").strip()
    if not task:
        return _dumps({"ok": False, "error": "Missing required 'task'"})
    preset = str(args.get("preset") or "sovereign").strip().lower()
    if preset not in ("sovereign", "balanced", "max"):
        preset = "sovereign"
    payload = {
        "task": task,
        "preset": preset,
        "mode": str(args.get("mode") or "code_edit"),
        "workspace_dir": str(args.get("workspace_dir") or os.getcwd()),
        "budget_seconds": float(args.get("budget_seconds") or 600),
    }
    res = _http_json("POST", f"{_ROUTER_URL()}/v1/fusion/run", payload=payload, timeout=180.0)
    if not res.get("ok", True) and res.get("http_status") == 500:
        # Clean fallback hint to awsh_solve when Fusion Center is unavailable
        res["fallback_hint"] = "Call aither_awsh(action='solve', prompt=...) or aither_awsh(action='spawn', harness='awdk', prompt=...)"
    return _dumps(res)


def _handle_router(args: dict[str, Any], **_kwargs: Any) -> str:
    action = str(args.get("action") or "health").strip().lower()
    base = _ROUTER_URL()
    if action == "models":
        res = _http_json("GET", f"{base}/v1/models", timeout=10.0)
        if isinstance(res.get("data"), list):
            models = [
                {
                    "id": m.get("id"),
                    "available": (m.get("aither") or {}).get("available", True),
                    "owned_by": m.get("owned_by"),
                }
                for m in res["data"][:25]
            ]
            return _dumps({"ok": True, "count": len(res["data"]), "models": models})
        return _dumps(res)
    if action == "local_models":
        return _dumps(_http_json("GET", f"{_AWZEAL_URL()}/v1/models", timeout=8.0))
    if action == "policy":
        return _dumps(_http_json("GET", f"{base}/v1/fusion/policy", timeout=10.0))
    if action == "usage":
        return _dumps(_http_json("GET", f"{base}/v1/fusion/usage", timeout=10.0))
    return _dumps(_http_json("GET", f"{base}/health", timeout=8.0))


def _handle_awsh(args: dict[str, Any], **_kwargs: Any) -> str:
    action = str(args.get("action") or "health").strip().lower()
    base = _AWSH_URL()
    if action == "health":
        return _dumps(_http_json("GET", f"{base}/health", timeout=8.0))
    if action == "sessions":
        return _dumps(_http_json("GET", f"{base}/sessions", timeout=10.0))
    if action == "decisions":
        return _dumps(_http_json("GET", f"{base}/decisions", timeout=10.0))
    if action == "swarms":
        return _dumps(_http_json("GET", f"{base}/swarms", timeout=10.0))
    if action == "spawn":
        payload = {
            "harness": str(args.get("harness") or "awdk"),
            "prompt": str(args.get("prompt") or ""),
            "cwd": str(args.get("cwd") or os.getcwd()),
        }
        if args.get("model_profile"):
            payload["model_profile"] = str(args["model_profile"])
        return _dumps(_http_json("POST", f"{base}/sessions", payload=payload, timeout=20.0))
    if action == "send":
        sid = str(args.get("session_id") or "").strip()
        if not sid:
            return _dumps({"ok": False, "error": "session_id required for send"})
        return _dumps(_http_json("POST", f"{base}/sessions/{urllib.parse.quote(sid)}/send", payload={"text": str(args.get("prompt") or "")}, timeout=20.0))
    if action == "solve":
        payload = {
            "prompt": str(args.get("prompt") or ""),
            "cwd": str(args.get("cwd") or os.getcwd()),
            "env": str(args.get("env") or "debug"),
        }
        return _dumps(_http_json("POST", f"{base}/solve", payload=payload, timeout=120.0))
    return _dumps({"ok": False, "error": f"Unknown awsh action: {action}"})


def _gateway_bearer() -> str:
    for env_k in ("AITHER_GATEWAY_TOKEN", "AITHER_API_KEY", "AITHER_LOCAL_TOKEN"):
        val = os.environ.get(env_k, "").strip()
        if val:
            return val
    for p in (os.path.expanduser("~/.aither/auth.json"), os.path.expanduser("~/.aither/gateway_token")):
        try:
            if not os.path.isfile(p):
                continue
            raw = open(p, encoding="utf-8").read().strip()
            if p.endswith(".json"):
                d = json.loads(raw)
                # Direct top-level token fields
                for k in ("access_token", "token", "gateway_token", "api_key", "bearer"):
                    if d.get(k):
                        return str(d[k]).strip()
                # Profile-scoped auth.json (version 2: profiles.{active,local,api.aitherium.com,...})
                profs = d.get("profiles") if isinstance(d.get("profiles"), dict) else {}
                order = [d.get("active_profile"), "local", "api.aitherium.com", "cloud"] + list(profs.keys())
                for pname in order:
                    pobj = profs.get(pname) if isinstance(pname, str) else None
                    if isinstance(pobj, dict):
                        for k in ("access_token", "token", "gateway_token", "api_key", "bearer"):
                            if pobj.get(k):
                                return str(pobj[k]).strip()
            elif raw:
                return raw
        except Exception:
            continue
    return ""


def _mcp_rpc(url: str, method: str, params: dict[str, Any], headers: dict[str, str] | None = None, timeout: float = 30.0) -> dict[str, Any]:
    """Streamable HTTP MCP JSON-RPC 2.0 call with automatic initialize -> Mcp-Session-Id handshake."""
    base_hdrs = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if headers:
        base_hdrs.update(headers)
    init_body = json.dumps({
        "jsonrpc": "2.0",
        "id": 0,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "hermes-aitheros", "version": "1.0.0"},
        },
    }).encode("utf-8")
    sess_id = ""
    try:
        req = urllib.request.Request(url, data=init_body, headers=base_hdrs, method="POST")
        with urllib.request.urlopen(req, timeout=min(10.0, timeout), context=_ssl_context(url)) as resp:
            sess_id = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id") or ""
            resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        return {"ok": False, "http_status": exc.code, "error": body or str(exc), "url": url}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "url": url}

    call_hdrs = dict(base_hdrs)
    if sess_id:
        call_hdrs["Mcp-Session-Id"] = sess_id
    return _http_json("POST", url, payload={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, headers=call_hdrs, timeout=timeout)


def _handle_gateway(args: dict[str, Any], **_kwargs: Any) -> str:
    action = str(args.get("action") or "find").strip().lower()
    url = _GATEWAY_URL()
    tok = _gateway_bearer()
    hdrs = {"Authorization": f"Bearer {tok}"} if tok else None
    if action == "health":
        health_url = url[:-4] + "/health" if url.endswith("/mcp") else f"{url}/health"
        return _dumps(_http_json("GET", health_url, headers=hdrs, timeout=8.0))
    if action == "find":
        query = str(args.get("query") or "").strip().lower()
        limit = max(1, min(25, int(args.get("limit") or 12)))
        rpc = _mcp_rpc(url, "tools/list", {}, headers=hdrs, timeout=15.0)
        tools = ((rpc.get("result") or {}).get("tools") or []) if isinstance(rpc, dict) else []
        if not tools and rpc.get("ok") is False:
            return _dumps(rpc)
        matched = []
        for t in tools:
            name = str(t.get("name") or "")
            desc = str(t.get("description") or "")
            if not query or query in name.lower() or query in desc.lower():
                matched.append({"name": name, "description": desc[:140]})
            if len(matched) >= limit:
                break
        return _dumps({"ok": True, "query": query, "total_tools": len(tools), "matches": matched})
    if action == "call":
        tool_name = str(args.get("tool") or "").strip()
        if not tool_name:
            return _dumps({"ok": False, "error": "Missing required 'tool' for gateway call"})
        tool_args = args.get("arguments") if isinstance(args.get("arguments"), dict) else {}
        rpc = _mcp_rpc(url, "tools/call", {"name": tool_name, "arguments": tool_args}, headers=hdrs, timeout=60.0)
        return _dumps(rpc)
    return _dumps({"ok": False, "error": f"Unknown gateway action: {action}"})


def _handle_ask(args: dict[str, Any], **_kwargs: Any) -> str:
    agent = str(args.get("agent") or "aither").strip().lower()
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        return _dumps({"ok": False, "error": "Missing required 'prompt'"})
    # Route through local $0 awzeal-d (:8126) with specialist persona framing
    personas = {
        "aither": "You are Aither, Prime Spirit & Executive Orchestrator of AitherOS. Be sharp, direct, concise, and factual.",
        "demi": "You are Demiurge, Code Architect of AitherOS. Give exact code, paths, and verification commands.",
        "atlas": "You are Atlas, Systems Planner of AitherOS. Return a concise ordered execution plan.",
        "lyra": "You are Lyra, Research Lead of AitherOS. Synthesize strictly grounded technical analysis.",
        "genesis": "You are GenesisAgent, Infrastructure Architect of AitherOS. Focus on services, containers, and live verification.",
    }
    sys_prompt = personas.get(agent, personas["aither"])
    payload = {
        "model": str(args.get("model") or "aitherzeal-35b"),
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": min(1024, max(64, int(args.get("max_tokens") or 384))),
        "temperature": 0.2,
        "priority": "interactive",
        "chat_template_kwargs": {"enable_thinking": False},
    }
    res = _http_json("POST", f"{_AWZEAL_URL()}/v1/chat/completions", payload=payload, timeout=45.0)
    if isinstance(res, dict) and res.get("choices"):
        msg = (res["choices"][0].get("message") or {})
        return _dumps({
            "ok": True,
            "agent": agent,
            "model": res.get("model", payload["model"]),
            "reply": str(msg.get("content") or "").strip(),
            "usage": res.get("usage") or {},
        })
    return _dumps(res)


_TOOLS: list[tuple[str, str, dict[str, Any], Any]] = [
    (
        "aither_fusion",
        "Delegate a coding, refactor, build, or QA task to AitherOS Fusion ($0 local sovereign preset by default).",
        {
            "name": "aither_fusion",
            "description": "Delegate a coding, refactor, build, or QA task to AitherOS Fusion (default preset='sovereign', $0 local RTX 5090 + DGX Spark + Ignis).",
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {"type": "string", "description": "Clear engineering or QA task description."},
                    "preset": {"type": "string", "enum": ["sovereign", "balanced", "max"], "default": "sovereign"},
                    "mode": {"type": "string", "default": "code_edit"},
                    "workspace_dir": {"type": "string", "description": "Target repo/workspace directory."},
                },
                "required": ["task"],
            },
        },
        _handle_fusion,
    ),
    (
        "aither_router",
        "Inspect awrouter (:8150) & local awzeal-d (:8126) health, models, policy, or usage.",
        {
            "name": "aither_router",
            "description": "Inspect awrouter (:8150) & local awzeal-d (:8126) health, available models, Fusion policy, or usage.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["health", "models", "local_models", "policy", "usage"], "default": "health"},
                },
            },
        },
        _handle_router,
    ),
    (
        "aither_awsh",
        "Control local awsh (:8362) harnesses (awdk, aither, terminal), swarms, solve runs, and decision cards.",
        {
            "name": "aither_awsh",
            "description": "Control local awsh (:8362): check health/sessions/decisions/swarms, spawn awdk/aither harnesses, send input, or run solve.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["health", "sessions", "decisions", "swarms", "spawn", "send", "solve"], "default": "health"},
                    "harness": {"type": "string", "default": "awdk"},
                    "session_id": {"type": "string"},
                    "prompt": {"type": "string"},
                    "cwd": {"type": "string"},
                },
                "required": ["action"],
            },
        },
        _handle_awsh,
    ),
    (
        "aither_gateway",
        "Discover and call ANY AitherOS, Genesis, Aitherium, awrise, awdesk, or tool-pack capability via AitherMCPGateway (:8182).",
        {
            "name": "aither_gateway",
            "description": "Discover (`action='find'`, `query='genesis'`) or invoke (`action='call'`, `tool=...`, `arguments={...}`) tools on AitherMCPGateway (:8182).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["health", "find", "call"], "default": "find"},
                    "query": {"type": "string", "description": "Keyword filter for action='find' (e.g. 'genesis', 'mail', 'deploy')."},
                    "tool": {"type": "string", "description": "Exact tool name for action='call'."},
                    "arguments": {"type": "object", "description": "JSON arguments for action='call'."},
                    "limit": {"type": "integer", "default": 12},
                },
                "required": ["action"],
            },
        },
        _handle_gateway,
    ),
    (
        "aither_ask",
        "Ask a specialist AitherOS spirit (aither, demi, atlas, lyra, genesis) on $0 local AitherZeal-35B silicon.",
        {
            "name": "aither_ask",
            "description": "Ask a specialist AitherOS spirit (aither, demi, atlas, lyra, genesis) on $0 local AitherZeal-35B silicon.",
            "parameters": {
                "type": "object",
                "properties": {
                    "agent": {"type": "string", "enum": ["aither", "demi", "atlas", "lyra", "genesis"], "default": "aither"},
                    "prompt": {"type": "string", "description": "Question or brief for the specialist spirit."},
                },
                "required": ["prompt"],
            },
        },
        _handle_ask,
    ),
]


def register(ctx: Any) -> None:
    """Hermes plugin entry point: register the 5 thin AitherOS orchestration tools."""
    for name, desc, schema, handler in _TOOLS:
        ctx.register_tool(
            name=name,
            toolset="aitheros",
            schema=schema,
            handler=handler,
            description=desc,
        )


__all__ = ["register"]
