"""Gateway MCP Client for self-hosted agents.

Wires the agent's MCP client to the gateway (mcp.aitherium.com) authenticated as the owner.
This allows self-hosted agents to access platform tools and secrets.

Authentication hierarchy:
  1. Device-flow token (aither_pat_*) from AitherIdentity — preferred for self-hosted
  2. ACTA key (aither_sk_live_*) — cloud billing-backed
  3. Identity Bearer token — internal admin
  4. Local AitherSecrets self-mint (fallback only)

Fail-closed: no token => log error, MCP stays disabled (agent still runs locally).
"""

from __future__ import annotations

import logging
import os
import urllib.parse
from pathlib import Path
from typing import Optional

import httpx

from adk._tls import ssl_context

logger = logging.getLogger("adk.client.gateway_mcp")

# The device-flow bearer the local MCP stdio bridge re-reads on EVERY reconnect
# (CLAUDE.md, dispatch rung 1). mint_session_bearer.py rewrites it, so reading the file
# rather than caching an env var is what lets a re-mint reach a running daemon.
SESSION_BEARER_FILE = os.path.join(os.path.expanduser("~"), ".aither", "session-bearer")


def _aw_hub_token_file() -> Path:
    hub_home = (os.environ.get("AW_HUB_HOME") or "").strip()
    base = Path(hub_home).expanduser() if hub_home else (Path.home() / ".aither" / "aw-hub")
    return base / "token"


def _read_aw_hub_token() -> str:
    try:
        return _aw_hub_token_file().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _is_loopback_http_url(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return False
    host = (parts.hostname or "").strip("[]").lower()
    return parts.scheme == "http" and host in ("127.0.0.1", "localhost", "::1")


def _read_session_bearer() -> str:
    try:
        with open(SESSION_BEARER_FILE, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _resolve_gateway_token() -> str:
    """Pick the credential the gateway will actually accept.

    Measured 2026-09-10: the daemon was launched with AITHER_API_KEY set to an
    `aither_sk_live_*` ACTA key. The LOCAL gateway (127.0.0.1:8182) answered that key
    with 401 invalid_token on every single connect, so the daemon came up with
    `tools.mode=builtin-only, registered=0` -- which check_adk_daemon_capability.py
    correctly calls inert, so the watchdog killed and relaunched it, and the replacement
    got the same 401. That is a kill loop: :9001 was destroyed every ~3 minutes for hours
    and `awsh` was dead in the terminal every time the owner reached for it. The token
    that DID work (200) was sitting unread in ~/.aither/session-bearer the whole time.

    So the device-flow bearer file outranks the static key here. A static gateway key is
    break-glass (CLAUDE.md, secrets-access.md) and goes last, not first.
    """
    return (
        os.getenv("AITHER_MCP_KEY", "").strip()
        or _read_session_bearer()
        or os.getenv("AITHER_API_KEY", "").strip()
    )


def _resolve_gateway_key(gateway_url: str, api_key: Optional[str]) -> str:
    """Resolve the Bearer key for *gateway_url* without leaking session-bearer.

    Plaintext loopback HTTP URLs and explicit ``api_key=""`` callers must never
    fall back to ``~/.aither/session-bearer`` or ``AITHER_API_KEY`` (matching the
    ``adk.server`` loopback policy): only an explicit non-empty ``api_key`` or
    ``AITHER_INTERNAL_KEY`` / ``AITHER_MCP_KEY`` is honored.
    """
    if api_key:
        return api_key
    if _is_loopback_http_url(gateway_url) or api_key == "":
        return (
            os.getenv("AITHER_INTERNAL_KEY", "").strip()
            or os.getenv("AITHER_MCP_KEY", "").strip()
        )
    return _resolve_gateway_token()


#: Gateway tools that hand work to another agent or a swarm and wait for the result.
#: Measured: with the 30 s client default a forge_subagent / ask_agent run longer than
#: that failed with an HTTP timeout while the delegate kept working, and its answer
#: was lost. These get LONG_TOOL_TIMEOUT unless the caller passes its own.
LONG_TOOLS: frozenset[str] = frozenset({
    "forge_subagent", "ask_agent", "relay_a2a_delegate", "delegate_to_agent",
    "swarm_code", "swarm_code_async", "dispatch_swarm",
})
LONG_TOOL_TIMEOUT = 600.0


class GatewayMCPClient:
    """Connects self-hosted agent to gateway MCP endpoint.

    Usage:
        client = GatewayMCPClient(
            gateway_url="https://mcp.aitherium.com",
            api_key="aither_pat_xxxx"
        )
        await client.connect()
        tools = await client.list_tools()
        result = await client.call_tool("get_secret", {"name": "github_token"})
    """

    def __init__(
        self,
        gateway_url: str = "",
        api_key: Optional[str] = None,
        timeout: float = 30.0,
    ):
        """Initialize gateway MCP client.

        Args:
            gateway_url: MCP gateway endpoint (default: https://mcp.aitherium.com)
            api_key: Bearer token for authentication (aither_pat_*, aither_sk_live_*, etc.)
            timeout: HTTP request timeout in seconds
        """
        self.gateway_url = (
            gateway_url
            or os.getenv("AITHER_MCP_GATEWAY_URL")
            or os.getenv("AITHER_GATEWAY_URL", "https://mcp.aitherium.com")
        ).rstrip("/")
        self._is_loopback_hub = _is_loopback_http_url(self.gateway_url)
        self._allow_session_bearer = not self._is_loopback_hub and api_key != ""
        self.api_key = _resolve_gateway_key(self.gateway_url, api_key)
        self._hub_token = ""
        self._timeout = timeout
        self._connected = False
        self._request_id = 0
        # MCP StreamableHTTP session. The server issues an Mcp-Session-Id on `initialize`
        # and rejects every later call without it ("400 Bad Request: Missing session ID").
        self._session_id: str = ""
        self._last_init_error: Optional[dict] = None

    def _effective_hub_token(self) -> str:
        """Return the local aw-hub token when targeting a loopback HTTP hub without an API key."""
        if not self._is_loopback_hub or self.api_key:
            return ""
        tok = _read_aw_hub_token()
        if tok:
            self._hub_token = tok
        return self._hub_token

    def _has_auth(self) -> bool:
        return bool(self.api_key or self._effective_hub_token())

    def _next_id(self) -> int:
        """Generate next JSON-RPC request ID."""
        self._request_id += 1
        return self._request_id

    def _headers(self) -> dict[str, str]:
        """Build request headers.

        The Accept header is REQUIRED, not cosmetic: an MCP StreamableHTTP server rejects a
        request without it as ``406 Not Acceptable: Client must accept application/json``.
        Because list_tools() treats any >=400 as "no tools" and returns [], omitting it made
        the agent silently report ZERO tools while logging a successful connection — an
        inert tool surface that looks like parity. Measured against the local gateway
        (127.0.0.1:8182) 2026-07-29.
        """
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        else:
            hub_tok = self._effective_hub_token()
            if hub_tok:
                h["X-Aw-Hub-Token"] = hub_tok
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        return h

    async def _ensure_session(self) -> bool:
        """Perform the MCP `initialize` handshake and capture the session id.

        MCP StreamableHTTP is not plain JSON-RPC-over-POST: a client must `initialize`
        first, then send every subsequent request with the returned Mcp-Session-Id. Without
        this the gateway answers "400 Bad Request: Missing session ID", list_tools() maps
        that to [], and the agent runs with ZERO platform tools while reporting a healthy
        connection. Idempotent — a live session is reused.
        """
        if self._session_id:
            return True
        self._last_init_error = None
        try:
            async with httpx.AsyncClient(
                    verify=ssl_context(True),
                    timeout=self._timeout,
                    headers=self._headers(),
            ) as client:
                resp = await client.post(
                    f"{self.gateway_url}/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": self._next_id(),
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "clientInfo": {"name": "awdk", "version": "1.0"},
                        },
                    },
                )
                if resp.status_code == 401:
                    # A 401 here is usually a bearer that was re-minted under a
                    # long-lived daemon, so re-read the file before giving up. Without
                    # this the ONLY way to pick up a fresh token is a restart -- and the
                    # watchdog's restart is exactly what turned one stale token into a
                    # kill loop (see _resolve_gateway_token).
                    if self._is_loopback_hub and not self.api_key:
                        prev_hub = self._hub_token
                        fresh_hub = _read_aw_hub_token()
                        if fresh_hub and fresh_hub != prev_hub:
                            self._hub_token = fresh_hub
                            return await self._ensure_session()
                    if self._allow_session_bearer:
                        fresh = _read_session_bearer()
                        if fresh and fresh != self.api_key:
                            logger.info(
                                "MCP initialize 401 - retrying with the re-minted session bearer"
                            )
                            self.api_key = fresh
                            return await self._ensure_session()
                    logger.warning(
                        "MCP initialize failed (401): %s -- the gateway rejected this "
                        "credential. Re-mint with: python AitherOS/dev/tools/mint_session_bearer.py",
                        resp.text[:160],
                    )
                    self._last_init_error = {
                        "error": "auth_failed",
                        "message": "Invalid or expired token",
                    }
                    return False
                if resp.status_code == 402:
                    logger.warning("MCP initialize failed (402): insufficient balance")
                    self._last_init_error = {
                        "error": "insufficient_balance",
                        "message": "No Aitherium tokens",
                    }
                    return False
                if resp.status_code == 403:
                    logger.warning("MCP initialize failed (403): access denied")
                    self._last_init_error = {
                        "error": "access_denied",
                        "message": "Access denied",
                    }
                    return False
                if resp.status_code >= 400:
                    logger.warning(
                        "MCP initialize failed (%d): %s", resp.status_code, resp.text[:160]
                    )
                    self._last_init_error = {
                        "error": "gateway_error",
                        "status": resp.status_code,
                    }
                    return False
                # The id arrives as a response header, not in the JSON body.
                self._session_id = (
                    resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id") or ""
                )
                if not self._session_id:
                    logger.warning("MCP initialize returned no Mcp-Session-Id header")
                    return False
                # Best-effort: the spec expects this notification after initialize.
                try:
                    await client.post(
                        f"{self.gateway_url}/mcp",
                        headers=self._headers(),
                        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    )
                except httpx.HTTPError:
                    pass
                return True
        except httpx.HTTPError as exc:
            logger.warning("MCP initialize error: %s", exc)
            return False

    async def _post_mcp(self, client: httpx.AsyncClient, body: dict) -> httpx.Response:
        """POST one JSON-RPC message to ``/mcp``, surviving a gateway restart.

        A restarted gateway forgets every session and answers 404 "Session not found"
        to the old Mcp-Session-Id (the spec's signal to start a new session). Before
        this, the client kept sending the dead id and every twin's tool calls failed
        until the twin itself restarted (measured 2026-11-19). On a 404 for a request
        that CARRIED a session id: drop the id, ``initialize`` again once, replay once.
        """
        sent_sid = self._session_id
        resp = await client.post(f"{self.gateway_url}/mcp", json=body, headers=self._headers())
        if resp.status_code == 404 and sent_sid:
            logger.info("MCP session %s... expired (404) - re-initializing once", sent_sid[:8])
            self._session_id = ""
            if await self._ensure_session():
                resp = await client.post(
                    f"{self.gateway_url}/mcp", json=body, headers=self._headers())
        return resp

    async def connect(self) -> bool:
        """Test connection to gateway.

        Returns True if gateway is reachable and responds to /health.
        """
        try:
            async with httpx.AsyncClient(
                verify=ssl_context(True),
                timeout=self._timeout, headers=self._headers()
            ) as client:
                resp = await client.get(f"{self.gateway_url}/health")
            self._connected = resp.status_code == 200
            if self._connected:
                logger.info("Gateway MCP client connected: %s", self.gateway_url)
            else:
                logger.warning("Gateway returned %d", resp.status_code)
            return self._connected
        except httpx.ConnectError as exc:
            logger.warning("Gateway unreachable at %s: %s", self.gateway_url, exc)
            return False
        except Exception as exc:
            logger.warning("Gateway connection check failed: %s", exc)
            return False

    async def ping(self) -> bool:
        """Cheap liveness probe that exercises the REAL MCP path.

        `connect()` is not a substitute: it GETs `/health`, and this gateway can answer 200
        while `/mcp` is unresponsive. That mismatch can mask real problems. `list_tools()`
        does exercise `/mcp`, but it costs 3.2s and 366 KB (1,227 tool schemas), which is
        far too heavy to run on a watch interval.
        The JSON-RPC `ping` method measures **8ms / 36 bytes** against the same session
        and endpoint, so loss can be detected in seconds instead of minutes for free.

        Returns False on ANY failure — unreachable, auth, malformed, JSON-RPC error — so
        callers get a fail-closed liveness answer rather than an exception to forget.
        """
        if not self._has_auth():
            return False
        if not await self._ensure_session():
            return False
        try:
            async with httpx.AsyncClient(
                verify=ssl_context(True),
                timeout=self._timeout, headers=self._headers()
            ) as client:
                resp = await self._post_mcp(
                    client, {"jsonrpc": "2.0", "method": "ping", "id": self._next_id()},
                )
            if resp.status_code != 200:
                return False
            return "error" not in resp.json()
        except Exception as exc:  # noqa: BLE001 — a probe must answer, never raise
            logger.debug("Gateway ping failed: %s", exc)
            return False

    async def list_tools(self) -> list[dict]:
        """Discover available tools on gateway.

        Returns list of tool dicts with name, description, parameters.
        Filters by caller's tier and RBAC.
        """
        if not self._has_auth():
            logger.error("Cannot list tools: no API key or aw-hub token configured")
            return []
        if not await self._ensure_session():
            return []

        try:
            async with httpx.AsyncClient(
                verify=ssl_context(True),
                timeout=self._timeout, headers=self._headers()
            ) as client:
                resp = await self._post_mcp(
                    client,
                    {
                        "jsonrpc": "2.0",
                        "method": "tools/list",
                        "id": self._next_id(),
                    },
                )

            if resp.status_code == 401:
                logger.error("Authorization failed: invalid or expired token")
                return []
            if resp.status_code == 402:
                logger.warning("Insufficient balance (402)")
                return []
            if resp.status_code >= 400:
                logger.warning("Gateway returned %d: %s", resp.status_code, resp.text[:200])
                return []

            data = resp.json()

            # Check for JSON-RPC error
            if "error" in data:
                err = data["error"]
                logger.error(
                    "MCP error %d: %s",
                    err.get("code", -1),
                    err.get("message", ""),
                )
                return []

            tools = []
            for t in data.get("result", {}).get("tools", []):
                tools.append({
                    "name": t.get("name", ""),
                    "description": t.get("description", ""),
                    "parameters": t.get("inputSchema", {}),
                })
            return tools

        except httpx.ConnectError:
            logger.warning("Gateway unreachable")
            return []
        except Exception as exc:
            logger.warning("Tool discovery failed: %s", exc)
            return []

    async def search_tools(self, query: str, top_k: int = 8) -> list[dict] | None:
        """Semantic, entitlement-filtered tool search on the gateway.

        Returns ranked ``[{name, description, parameters}, ...]``, or None when
        the gateway cannot answer (no key, older gateway, network error) so the
        caller can fall back to its own keyword search.
        """
        if not self.api_key or not query.strip():
            return None
        try:
            async with httpx.AsyncClient(
                verify=ssl_context(True),
                timeout=self._timeout, headers=self._headers()
            ) as client:
                resp = await client.get(
                    f"{self.gateway_url}/v1/tools/search",
                    params={"query": query, "top_k": max(1, min(int(top_k), 50))},
                )
            if resp.status_code != 200:
                return None
            results = (resp.json() or {}).get("results")
            return results if isinstance(results, list) else None
        except Exception as exc:  # noqa: BLE001 — caller falls back
            logger.debug("gateway tool search failed: %s", exc)
            return None

    async def call_tool(self, name: str, arguments: dict | None = None,
                        timeout: float | None = None) -> dict:
        """Call a tool on the gateway.

        Args:
            name: Tool name
            arguments: Tool arguments dict
            timeout: Seconds for this call; None = LONG_TOOL_TIMEOUT for a
                LONG_TOOLS name, else the client's timeout.

        Returns:
            Result dict from MCP response (may contain error)
        """
        if not self._has_auth():
            return {"error": "no_api_key", "message": "API key not configured"}
        # Same StreamableHTTP rule as list_tools(): no session id -> "400 Missing session ID".
        if not await self._ensure_session():
            if self._last_init_error:
                err = dict(self._last_init_error)
                if err.get("error") == "access_denied":
                    err["message"] = f"Tool '{name}' not allowed"
                return err
            return {"error": "gateway_unreachable", "message": "MCP initialize failed"}

        if timeout is None:
            timeout = (max(LONG_TOOL_TIMEOUT, self._timeout) if name in LONG_TOOLS
                       else self._timeout)
        try:
            async with httpx.AsyncClient(
                verify=ssl_context(True),
                timeout=timeout, headers=self._headers()
            ) as client:
                resp = await self._post_mcp(
                    client,
                    {
                        "jsonrpc": "2.0",
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments or {}},
                        "id": self._next_id(),
                    },
                )

            if resp.status_code == 401:
                logger.error("Authorization failed")
                return {"error": "auth_failed", "message": "Invalid or expired token"}
            if resp.status_code == 402:
                logger.warning("Insufficient balance")
                return {"error": "insufficient_balance", "message": "No Aitherium tokens"}
            if resp.status_code == 403:
                logger.warning("Access denied to tool: %s", name)
                return {"error": "access_denied", "message": f"Tool '{name}' not allowed"}
            if resp.status_code >= 400:
                logger.warning("Gateway error %d: %s", resp.status_code, resp.text[:200])
                return {"error": "gateway_error", "status": resp.status_code}

            data = resp.json()

            # Check for JSON-RPC error
            if "error" in data:
                err = data["error"]
                return {
                    "error": "mcp_error",
                    "code": err.get("code", -1),
                    "message": err.get("message", ""),
                }

            result = data.get("result", {})
            content = result.get("content", [])

            # Extract text from content array
            texts = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    texts.append(part["text"])
                elif isinstance(part, str):
                    texts.append(part)

            return {
                "success": True,
                "text": "\n".join(texts) if texts else "",
                "content": content,
                "raw": result,
            }

        except httpx.ConnectError:
            logger.warning("Gateway unreachable")
            return {"error": "gateway_unreachable"}
        except Exception as exc:
            logger.warning("Tool call failed: %s", exc)
            return {"error": "call_failed", "message": str(exc)}


async def create_gateway_mcp_client(
    gateway_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Optional[GatewayMCPClient]:
    """Factory function to create and test gateway MCP client.

    Args:
        gateway_url: Override gateway URL
        api_key: Override API key

    Returns:
        Connected client, or None if no token available or connection failed.
        Never raises — fails soft.
    """
    # Resolve API key in order of preference. The session-bearer file is in the chain
    # (see _resolve_gateway_token) because a caller-supplied key can be the WRONG kind:
    # server.py passes config.aither_api_key, an `aither_sk_live_*` ACTA key, which the
    # LOCAL gateway rejects with 401 while the device-flow bearer in
    # ~/.aither/session-bearer answers 200. _ensure_session retries once with the file
    # on a 401 for exactly that case; this covers the case where there is no key at all.
    # Resolve gateway URL
    url = (
        gateway_url
        or os.getenv("AITHER_MCP_GATEWAY_URL", "")
        or os.getenv("AITHER_GATEWAY_URL", "")
        or "https://mcp.aitherium.com"
    )

    key = _resolve_gateway_key(url, api_key)
    hub_tok = _read_aw_hub_token() if (not key and _is_loopback_http_url(url)) else ""

    if not key and not hub_tok:
        logger.debug("Gateway MCP: no API key configured (not an error)")
        return None

    try:
        client = GatewayMCPClient(gateway_url=url, api_key=key)
        if await client.connect():
            return client
        else:
            logger.warning("Gateway MCP connection failed (continuing offline)")
            return None
    except Exception as exc:  # noqa: BLE001 — must never crash startup
        logger.warning("Gateway MCP client creation failed: %s (continuing offline)", exc)
        return None
