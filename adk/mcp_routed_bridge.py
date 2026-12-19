"""Standalone routed MCP stdio <-> HTTP bridge for ``awdk``.

Exposes 3 compact routed MCP tools over JSON-RPC stdio so clients (Hermes Agent,
Claude Code, Antigravity, Cursor, etc.) never dump 2,000+ upstream tool schemas
into their context window:

  - ``aither_find_tools`` — search the upstream gateway catalog by keyword/glob
  - ``aither_call``       — invoke any upstream gateway tool by name
  - ``aither_status``     — report gateway URL, liveness, cache count, and auth

Zero monorepo path assumptions — ships inside ``awdk`` and runs standalone via::

    python -m adk.mcp_routed_bridge --gateway http://127.0.0.1:8182/mcp --routed
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, IO, List, Optional, Tuple

import httpx


DEFAULT_LOCAL_GATEWAY = "http://127.0.0.1:8182/mcp"
DEFAULT_CLOUD_GATEWAY = "https://mcp.aitherium.com/mcp"
PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "aither-routed-bridge"
SERVER_VERSION = "1.0.0"

FIND_TOOLS_NAME = "aither_find_tools"
CALL_TOOL_NAME = "aither_call"
STATUS_TOOL_NAME = "aither_status"

_META_TOOL_NAMES = frozenset({
    FIND_TOOLS_NAME,
    CALL_TOOL_NAME,
    STATUS_TOOL_NAME,
    "aither_gateway_status",
})

FIND_TOOLS_SPEC: Dict[str, Any] = {
    "name": FIND_TOOLS_NAME,
    "description": (
        "Search all AitherOS MCP gateway tools by keyword, space-separated terms, "
        "or glob pattern. Returns matching tool names, descriptions, and inputSchema "
        "so you can invoke any tool via aither_call."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Keyword, space-separated terms, or glob (empty lists top tools).",
            },
            "limit": {
                "type": "integer",
                "description": "Maximum number of tools to return (default 20, max 100).",
            },
            "refresh": {
                "type": "boolean",
                "description": "If true, force a fresh tools/list fetch from the gateway.",
            },
        },
        "additionalProperties": False,
    },
}

CALL_TOOL_SPEC: Dict[str, Any] = {
    "name": CALL_TOOL_NAME,
    "description": (
        "Invoke any AitherOS MCP gateway tool by name through the routed bridge. "
        "Call aither_find_tools first when you need to discover a tool's exact name "
        "or inputSchema."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "tool": {
                "type": "string",
                "description": "Exact upstream tool name (from aither_find_tools).",
            },
            "arguments": {
                "type": "object",
                "description": "Arguments object matching the target tool's inputSchema.",
            },
        },
        "required": ["tool"],
        "additionalProperties": False,
    },
}

STATUS_TOOL_SPEC: Dict[str, Any] = {
    "name": STATUS_TOOL_NAME,
    "description": (
        "Answered locally by the AitherOS routed MCP bridge (never proxied). "
        "Reports gateway_url, gateway_live, cached_tools, bearer_present, "
        "bearer_source, last_error, and last_ok_at."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "probe": {
                "type": "boolean",
                "description": "If true, attempt a live gateway handshake before reporting status.",
            },
        },
        "additionalProperties": False,
    },
}


def routed_meta_tools() -> List[Dict[str, Any]]:
    """Return the 3 compact routed MCP tool definitions."""
    return [FIND_TOOLS_SPEC, CALL_TOOL_SPEC, STATUS_TOOL_SPEC]


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _log(msg: str) -> None:
    """Write diagnostic logs to stderr only — stdout is the JSON-RPC wire."""
    ts = time.strftime("%H:%M:%S")
    print(f"[routed-bridge {ts}] {msg}", file=sys.stderr, flush=True)


def _default_aither_dir() -> Path:
    env_home = os.environ.get("AITHER_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".aither"


def load_bearer_token(
    explicit_token: str = "",
    aither_dir: Optional[Path] = None,
) -> Tuple[str, str]:
    """Load the best available Aither Bearer token.

    Priority:
      1. ``explicit_token`` argument
      2. ``AITHER_API_KEY`` / ``AITHER_MCP_BEARER`` / ``AITHER_MCP_KEY`` env vars
      3. ``~/.aither/auth.json`` (active profile or top-level access_token/token/api_key)
      4. ``~/.aither/config.json`` (api_key/access_token/token)
      5. ``~/.aither/session-bearer`` (plain text token file)

    Returns ``(token, source_description)``. The source never contains the token.
    """
    if explicit_token and explicit_token.strip():
        return explicit_token.strip(), "explicit"

    for env_name in ("AITHER_API_KEY", "AITHER_MCP_BEARER", "AITHER_MCP_KEY"):
        val = (os.environ.get(env_name) or "").strip()
        if val:
            return val, f"env:{env_name}"

    base = aither_dir if aither_dir is not None else _default_aither_dir()

    auth_path = base / "auth.json"
    if auth_path.is_file():
        try:
            data = json.loads(auth_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            # Support adk login multi-profile layout as well as flat auth.json
            profiles = data.get("profiles")
            active = data.get("active_profile") or data.get("active")
            if isinstance(profiles, dict):
                profile_obj = profiles.get(active) if active else None
                if not isinstance(profile_obj, dict) and profiles:
                    profile_obj = next(
                        (v for v in profiles.values() if isinstance(v, dict)),
                        None,
                    )
                if isinstance(profile_obj, dict):
                    for key in ("access_token", "token", "api_key"):
                        tok = str(profile_obj.get(key) or "").strip()
                        if tok:
                            return tok, str(auth_path)
            for key in ("access_token", "token", "api_key"):
                tok = str(data.get(key) or "").strip()
                if tok:
                    return tok, str(auth_path)

    config_path = base / "config.json"
    if config_path.is_file():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            for key in ("api_key", "access_token", "token"):
                tok = str(data.get(key) or "").strip()
                if tok:
                    return tok, str(config_path)

    bearer_path = base / "session-bearer"
    if bearer_path.is_file():
        try:
            tok = bearer_path.read_text(encoding="utf-8").strip()
            if tok:
                return tok, str(bearer_path)
        except OSError:
            pass

    return "", "none"


def search_tools(
    tools: List[Dict[str, Any]],
    query: str = "",
    limit: int = 20,
) -> Dict[str, Any]:
    """Rank and filter upstream tools by exact match, glob, prefix, or keywords."""
    q = (query or "").strip().lower()
    try:
        cap = max(1, min(100, int(limit if limit is not None else 20)))
    except (TypeError, ValueError):
        cap = 20

    has_glob = any(ch in q for ch in "*?[")
    tokens = [tok for tok in re.split(r"[\s,/]+", q) if tok]

    scored: List[Tuple[int, str, Dict[str, Any]]] = []
    catalog_count = 0
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tname = str(tool.get("name") or "")
        if not tname or tname in _META_TOOL_NAMES:
            continue
        catalog_count += 1
        tlow = tname.lower()
        desc = str(tool.get("description") or "")
        dlow = desc.lower()

        score = 0
        if not q:
            score = 1
        elif tlow == q:
            score = 120
        elif has_glob and fnmatch.fnmatch(tlow, q):
            score = 95
        elif tlow.startswith(q):
            score = 85
        elif q in tlow:
            score = 70
        elif tokens:
            name_hits = sum(1 for tok in tokens if tok in tlow)
            desc_hits = sum(1 for tok in tokens if tok in dlow)
            all_hits = sum(1 for tok in tokens if tok in tlow or tok in dlow)
            if all_hits == len(tokens):
                score = 45 + name_hits * 12 + desc_hits * 3
            elif name_hits > 0:
                score = name_hits * 10 + desc_hits * 2
            elif desc_hits > 0:
                score = desc_hits * 2

        if score > 0:
            scored.append((score, tlow, tool))

    scored.sort(key=lambda item: (-item[0], item[1]))
    hits = [
        {
            "name": str(t.get("name") or ""),
            "description": str(t.get("description") or "")[:300],
            "inputSchema": t.get("inputSchema") or {"type": "object", "properties": {}},
        }
        for _, _, t in scored[:cap]
    ]
    return {
        "total_catalog": catalog_count,
        "matched": len(scored),
        "returned": len(hits),
        "tools": hits,
    }


def parse_sse_response(text: str, want_id: Any = None) -> Dict[str, Any]:
    """Parse a Streamable-HTTP ``text/event-stream`` body for a JSON-RPC response."""
    data_lines: List[str] = []
    last_msg: Optional[Dict[str, Any]] = None

    def _flush() -> Optional[Dict[str, Any]]:
        nonlocal last_msg
        if not data_lines:
            return None
        payload = "\n".join(data_lines)
        data_lines.clear()
        try:
            parsed = json.loads(payload)
        except ValueError:
            return None
        if not isinstance(parsed, dict):
            return None
        if "result" in parsed or "error" in parsed:
            last_msg = parsed
            if want_id is None or parsed.get("id") == want_id:
                return parsed
        return None

    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r\n")
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
            continue
        if line == "":
            found = _flush()
            if found is not None:
                return found

    found = _flush()
    if found is not None:
        return found
    if last_msg is not None:
        return last_msg
    raise GatewayError(f"SSE stream ended without a JSON-RPC response for id {want_id!r}")


class GatewayError(Exception):
    """HTTP or protocol error from the upstream MCP gateway."""


class SessionLostError(GatewayError):
    """Gateway forgot our Mcp-Session-Id (e.g. after restart)."""


class GatewayTransportError(GatewayError):
    """Network/socket/timeout failure talking to the upstream MCP gateway."""


class GatewayClient:
    """Minimal Streamable-HTTP MCP client for an AitherOS MCP gateway."""

    def __init__(
        self,
        gateway_url: str,
        *,
        explicit_token: str = "",
        aither_dir: Optional[Path] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        timeout: float = 120.0,
        verify_tls: bool = True,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.gateway_url = gateway_url
        self.explicit_token = explicit_token
        self.aither_dir = aither_dir
        self.extra_headers = dict(extra_headers or {})
        self.timeout = timeout
        self.verify_tls = verify_tls
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout,
            verify=verify_tls,
            follow_redirects=True,
        )
        self._lock = threading.Lock()
        self.session_id: Optional[str] = None
        self.protocol_version: str = PROTOCOL_VERSION
        self.gateway_live: bool = False
        self.last_error: str = ""
        self.last_ok_at: Optional[str] = None

    def close(self) -> None:
        if self._owns_client:
            try:
                self._client.close()
            except Exception:
                pass

    def bearer_info(self) -> Tuple[str, str]:
        return load_bearer_token(
            explicit_token=self.explicit_token,
            aither_dir=self.aither_dir,
        )

    def _headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.protocol_version,
            **self.extra_headers,
        }
        token, _ = self.bearer_info()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        with self._lock:
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id
        return headers

    def post(
        self,
        message: Dict[str, Any],
        *,
        timeout: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """POST one JSON-RPC message to the gateway and parse JSON or SSE reply."""
        headers = self._headers()
        try:
            resp = self._client.post(
                self.gateway_url,
                json=message,
                headers=headers,
                timeout=timeout or self.timeout,
            )
        except httpx.HTTPError as exc:
            self.gateway_live = False
            self.last_error = f"gateway unreachable: {exc}"
            raise GatewayTransportError(self.last_error) from exc

        if resp.status_code == 404 and self.session_id:
            raise SessionLostError("gateway session expired (HTTP 404)")
        if resp.status_code in (401, 403):
            self.gateway_live = False
            self.last_error = (
                f"gateway rejected credentials (HTTP {resp.status_code}) — "
                "run `adk login` or set AITHER_API_KEY"
            )
            raise GatewayError(self.last_error)
        if resp.status_code >= 400:
            detail = (resp.text or "")[:200]
            self.gateway_live = False
            self.last_error = f"HTTP {resp.status_code}: {detail}"
            raise GatewayError(self.last_error)

        sid = resp.headers.get("mcp-session-id")
        if sid:
            with self._lock:
                self.session_id = sid

        self.gateway_live = True
        self.last_error = ""
        self.last_ok_at = _iso_now()

        if resp.status_code == 202 or "id" not in message:
            return None

        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" in ctype:
            return parse_sse_response(resp.text, want_id=message.get("id"))

        body = resp.text.strip()
        if not body:
            return None
        try:
            parsed = resp.json()
        except ValueError as exc:
            raise GatewayError(f"non-JSON gateway response: {body[:200]!r}") from exc
        if not isinstance(parsed, dict):
            raise GatewayError(f"unexpected gateway payload type: {type(parsed).__name__}")
        return parsed

    def handshake(self) -> None:
        """Run MCP ``initialize`` + ``notifications/initialized`` against the gateway."""
        with self._lock:
            self.session_id = None

        init_msg = {
            "jsonrpc": "2.0",
            "id": "routed-bridge-init",
            "method": "initialize",
            "params": {
                "protocolVersion": self.protocol_version,
                "capabilities": {},
                "clientInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
        resp = self.post(init_msg, timeout=min(30.0, self.timeout))
        if not resp or "result" not in resp:
            err = f"gateway initialize failed: {json.dumps(resp)[:200]}"
            self.gateway_live = False
            self.last_error = err
            raise GatewayError(err)

        negotiated = (resp.get("result") or {}).get("protocolVersion")
        if isinstance(negotiated, str) and negotiated:
            self.protocol_version = negotiated

        self.post(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            timeout=min(10.0, self.timeout),
        )

    def ensure_session(self) -> None:
        if not self.gateway_live or not self.session_id:
            self.handshake()

    def list_tools(self) -> List[Dict[str, Any]]:
        """Fetch the full upstream tool catalog (handling cursor pagination)."""
        self.ensure_session()
        tools: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        for _ in range(50):
            params: Dict[str, Any] = {"cursor": cursor} if cursor else {}
            msg = {
                "jsonrpc": "2.0",
                "id": "routed-bridge-tools",
                "method": "tools/list",
                "params": params,
            }
            try:
                resp = self.post(msg, timeout=min(60.0, self.timeout))
            except SessionLostError:
                self.handshake()
                resp = self.post(msg, timeout=min(60.0, self.timeout))
            if not resp or "result" not in resp:
                raise GatewayError(f"tools/list failed: {json.dumps(resp)[:200]}")
            result = resp["result"]
            page_tools = result.get("tools") or []
            if isinstance(page_tools, list):
                tools.extend(t for t in page_tools if isinstance(t, dict))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(
        self,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        *,
        req_id: Any = "routed-bridge-call",
    ) -> Dict[str, Any]:
        """Forward a ``tools/call`` request with automatic session recovery and 1 retry."""
        self.ensure_session()
        msg = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": arguments if isinstance(arguments, dict) else {},
            },
        }
        retried_transport = False
        rehandshook = False
        while True:
            try:
                resp = self.post(msg)
                return resp if resp is not None else {"jsonrpc": "2.0", "id": req_id, "result": {}}
            except SessionLostError:
                if rehandshook:
                    raise
                rehandshook = True
                self.handshake()
            except GatewayTransportError:
                if retried_transport:
                    raise
                retried_transport = True
                self.handshake()


class RoutedMCPBridge:
    """Self-contained stdio MCP server fronting an HTTP MCP gateway in routed mode."""

    def __init__(
        self,
        gateway_url: str = DEFAULT_LOCAL_GATEWAY,
        *,
        routed: bool = True,
        explicit_token: str = "",
        aither_dir: Optional[Path] = None,
        cache_dir: Optional[Path] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        timeout: float = 120.0,
        verify_tls: bool = True,
        gateway_client: Optional[GatewayClient] = None,
    ) -> None:
        self.routed = routed
        self.gateway = gateway_client or GatewayClient(
            gateway_url,
            explicit_token=explicit_token,
            aither_dir=aither_dir,
            extra_headers=extra_headers,
            timeout=timeout,
            verify_tls=verify_tls,
        )
        base_cache = cache_dir if cache_dir is not None else (
            (aither_dir if aither_dir is not None else _default_aither_dir()) / "mcp-bridge-cache"
        )
        slug = hashlib.sha256(self.gateway.gateway_url.encode("utf-8")).hexdigest()[:12]
        self.cache_path = base_cache / f"routed-{slug}.json"
        self.tools: List[Dict[str, Any]] = self._load_cache()

    def _load_cache(self) -> List[Dict[str, Any]]:
        try:
            doc = json.loads(self.cache_path.read_text(encoding="utf-8"))
            tools = doc.get("tools")
            return [t for t in tools if isinstance(t, dict)] if isinstance(tools, list) else []
        except (OSError, ValueError):
            return []

    def _save_cache(self, tools: List[Dict[str, Any]]) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(
                json.dumps(
                    {
                        "gateway_url": self.gateway.gateway_url,
                        "ts": time.time(),
                        "tools": tools,
                    }
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            _log(f"cache write failed (non-fatal): {exc}")

    def refresh_tools(self) -> List[Dict[str, Any]]:
        tools = self.gateway.list_tools()
        self.tools = tools
        self._save_cache(tools)
        return tools

    def status_payload(self, *, probe: bool = False) -> Dict[str, Any]:
        if probe:
            try:
                self.gateway.handshake()
            except GatewayError:
                pass
        token, source = self.gateway.bearer_info()
        advertised = len(routed_meta_tools()) if self.routed else (len(self.tools) + 1)
        return {
            "gateway_url": self.gateway.gateway_url,
            "gateway_live": self.gateway.gateway_live,
            "routed": self.routed,
            "cached_tools": len(self.tools),
            "advertised_tools": advertised,
            "bearer_present": bool(token),
            "bearer_source": source,
            "session_active": bool(self.gateway.session_id),
            "last_error": self.gateway.last_error or None,
            "last_ok_at": self.gateway.last_ok_at,
        }

    @staticmethod
    def _ok_result(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _err_result(req_id: Any, code: int, message: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        err: Dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": req_id, "error": err}

    @staticmethod
    def _tool_json_reply(req_id: Any, payload: Dict[str, Any], *, is_error: bool = False) -> Dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
                "structuredContent": payload,
                "isError": is_error,
            },
        }

    def _handle_find_tools(self, req_id: Any, args: Dict[str, Any]) -> Dict[str, Any]:
        refresh = bool(args.get("refresh", False))
        fetch_error: Optional[str] = None
        if refresh or not self.tools:
            try:
                self.refresh_tools()
            except GatewayError as exc:
                fetch_error = str(exc)

        res = search_tools(
            self.tools,
            query=str(args.get("query") or ""),
            limit=args.get("limit", 20),
        )
        res["gateway_url"] = self.gateway.gateway_url
        res["gateway_live"] = self.gateway.gateway_live
        if fetch_error:
            res["warning"] = fetch_error
        return self._tool_json_reply(req_id, res, is_error=False)

    def _handle_call_tool(self, req_id: Any, args: Dict[str, Any]) -> Dict[str, Any]:
        target = str(args.get("tool") or "").strip()
        if not target:
            return self._err_result(req_id, -32602, "aither_call requires a non-empty 'tool' name")
        inner_args = args.get("arguments")
        if not isinstance(inner_args, dict):
            inner_args = {}

        if target == STATUS_TOOL_NAME:
            return self._tool_json_reply(
                req_id,
                self.status_payload(probe=bool(inner_args.get("probe", False))),
            )
        if target == FIND_TOOLS_NAME:
            return self._handle_find_tools(req_id, inner_args)

        return self._forward_upstream_call(req_id, target, inner_args)

    def _forward_upstream_call(
        self,
        req_id: Any,
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        try:
            resp = self.gateway.call_tool(tool_name, arguments, req_id=req_id)
        except GatewayError as exc:
            return self._err_result(
                req_id,
                -32000,
                f"AitherOS gateway call to '{tool_name}' failed ({self.gateway.gateway_url}): {exc}",
                data=self.status_payload(probe=False),
            )

        out: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        if "error" in resp:
            out["error"] = resp["error"]
        else:
            out["result"] = resp.get("result", {})
        return out

    def handle_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Process one JSON-RPC message and return the response dict (or None for notifications)."""
        method = msg.get("method")
        req_id = msg.get("id")
        if not isinstance(method, str) or not method:
            return None
        if req_id is None:
            return None  # notification (e.g. notifications/initialized)

        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if method == "initialize":
            requested = params.get("protocolVersion")
            if isinstance(requested, str) and requested:
                self.gateway.protocol_version = requested
            return self._ok_result(
                req_id,
                {
                    "protocolVersion": self.gateway.protocol_version,
                    "capabilities": {
                        "tools": {"listChanged": False},
                    },
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            )

        if method == "ping":
            return self._ok_result(req_id, {})

        if method == "tools/list":
            if self.routed:
                return self._ok_result(req_id, {"tools": routed_meta_tools()})
            if not self.tools:
                try:
                    self.refresh_tools()
                except GatewayError:
                    pass
            return self._ok_result(req_id, {"tools": [*self.tools, STATUS_TOOL_SPEC]})

        if method == "prompts/list":
            return self._ok_result(req_id, {"prompts": []})

        if method == "resources/list":
            return self._ok_result(req_id, {"resources": []})

        if method == "tools/call":
            call_name = str(params.get("name") or "").strip()
            call_args = params.get("arguments")
            if not isinstance(call_args, dict):
                call_args = {}

            if call_name == STATUS_TOOL_NAME:
                return self._tool_json_reply(
                    req_id,
                    self.status_payload(probe=bool(call_args.get("probe", False))),
                )
            if call_name == FIND_TOOLS_NAME:
                return self._handle_find_tools(req_id, call_args)
            if call_name == CALL_TOOL_NAME:
                return self._handle_call_tool(req_id, call_args)
            if not call_name:
                return self._err_result(req_id, -32602, "tools/call requires a tool name")
            return self._forward_upstream_call(req_id, call_name, call_args)

        return self._err_result(req_id, -32601, f"Method not found: {method}")

    def serve(
        self,
        stdin: Optional[IO[bytes]] = None,
        stdout: Optional[IO[bytes]] = None,
    ) -> int:
        """Run the stdio JSON-RPC loop until stdin closes."""
        in_stream = stdin if stdin is not None else sys.stdin.buffer
        out_stream = stdout if stdout is not None else sys.stdout.buffer

        _log(
            f"started (gateway={self.gateway.gateway_url}, routed={self.routed}, "
            f"cached_tools={len(self.tools)})"
        )
        try:
            for raw_line in in_stream:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    err = self._err_result(None, -32700, "Parse error")
                    out_stream.write((json.dumps(err, separators=(",", ":")) + "\n").encode("utf-8"))
                    out_stream.flush()
                    continue
                if not isinstance(msg, dict):
                    continue
                try:
                    reply = self.handle_message(msg)
                except Exception as exc:  # noqa: BLE001 - never crash the stdio loop
                    _log(f"unhandled error for {msg.get('method')}: {exc}")
                    reply = self._err_result(msg.get("id"), -32603, f"Bridge internal error: {exc}")
                if reply is not None:
                    out_stream.write((json.dumps(reply, separators=(",", ":")) + "\n").encode("utf-8"))
                    out_stream.flush()
        finally:
            self.gateway.close()
        return 0


def _parse_headers(raw_headers: List[str]) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    for item in raw_headers:
        if "=" in item:
            k, v = item.split("=", 1)
        elif ":" in item:
            k, v = item.split(":", 1)
        else:
            continue
        k = k.strip()
        if k:
            parsed[k] = v.strip()
    return parsed


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m adk.mcp_routed_bridge",
        description="Standalone routed stdio MCP bridge for AitherOS HTTP MCP gateways.",
    )
    parser.add_argument(
        "--gateway",
        "--upstream",
        dest="gateway",
        default=os.environ.get("AITHER_MCP_URL") or DEFAULT_LOCAL_GATEWAY,
        help=f"Upstream HTTP MCP gateway URL (default: {DEFAULT_LOCAL_GATEWAY}).",
    )
    parser.add_argument(
        "--routed",
        dest="routed",
        action="store_true",
        default=True,
        help="Expose 3 routed meta-tools (aither_find_tools, aither_call, aither_status).",
    )
    parser.add_argument(
        "--no-routed",
        dest="routed",
        action="store_false",
        help="Expose full upstream tool list instead of routed meta-tools.",
    )
    parser.add_argument(
        "--token",
        default="",
        help="Explicit Bearer token (defaults to AITHER_API_KEY or ~/.aither/auth.json|config.json).",
    )
    parser.add_argument(
        "--header",
        action="append",
        default=[],
        help="Extra HTTP header as Key=Value (repeatable).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="HTTP request timeout in seconds (default: 120).",
    )
    parser.add_argument(
        "--no-verify-tls",
        action="store_true",
        default=False,
        help="Disable TLS certificate verification for self-signed gateways.",
    )
    parser.add_argument(
        "--cache-dir",
        default="",
        help="Override disk cache directory for upstream tool catalog.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    bridge = RoutedMCPBridge(
        gateway_url=args.gateway,
        routed=args.routed,
        explicit_token=args.token,
        cache_dir=Path(args.cache_dir).expanduser() if args.cache_dir else None,
        extra_headers=_parse_headers(args.header),
        timeout=args.timeout,
        verify_tls=not args.no_verify_tls,
    )
    return bridge.serve()


if __name__ == "__main__":
    raise SystemExit(main())
