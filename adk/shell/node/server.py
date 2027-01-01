"""
awnode MCP Server -- Lightweight local MCP over streamable-http.

Two modes:
- **proxy**: Forwards list_tools / call_tool to the cloud gateway at
  mcp.aitherium.com, authenticating with the user's portal token.
- **standalone**: Registers a minimal set of local development tools
  (file I/O, git, shell) that work without any cloud connection.

Start via CLI:
    aither mcp node                      # proxy mode (default)
    aither mcp node --mode standalone    # local-only, no account needed
    aither mcp node --port 9000          # custom port
"""

import asyncio
import hmac
import json
import logging
import os
import secrets
import stat
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import httpx

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8182
CLOUD_GATEWAY_URL = os.environ.get(
    "AITHER_MCP_GATEWAY", "https://mcp.aitherium.com/mcp"
)
CLOUD_MANIFEST_URL = os.environ.get(
    "AITHER_MCP_MANIFEST", "https://mcp.aitherium.com/tools/manifest"
)

_LOOPBACK_HOST_NAMES = frozenset({"127.0.0.1", "localhost", "[::1]"})


def _parse_host_header(host_header: str) -> Optional[str]:
    """Return normalized hostname from an HTTP Host header, or None if malformed."""
    raw = (host_header or "").strip().lower()
    if not raw or any(ch in raw for ch in (" ", "\t", "\r", "\n", "/", "@", "\\")):
        return None
    if raw.startswith("["):
        end = raw.find("]")
        if end < 0:
            return None
        name = raw[: end + 1]
        rest = raw[end + 1 :]
        if rest and (not rest.startswith(":") or not rest[1:].isdigit()):
            return None
        return name
    if ":" in raw:
        name, port_part = raw.split(":", 1)
        if not port_part.isdigit():
            return None
        return name or None
    return raw


def _allowed_host_names() -> frozenset:
    extra = set()
    for item in os.environ.get("AITHER_NODE_ALLOWED_HOSTS", "").split(","):
        parsed = _parse_host_header(item)
        if parsed and parsed != "*":
            extra.add(parsed)
    return _LOOPBACK_HOST_NAMES | frozenset(extra)


def _host_header_allowed(host_header: str, scope: Optional[Dict[str, Any]] = None) -> bool:
    name = _parse_host_header(host_header)
    if not name:
        return False
    srv = scope.get("server") if scope else None
    if name == "testserver" and isinstance(srv, (list, tuple)) and srv and srv[0] == "testserver":
        return True
    return name in _allowed_host_names()


def _node_mcp_token_path() -> Path:
    explicit = os.environ.get("AITHER_NODE_MCP_TOKEN_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    aither_home = Path(os.environ.get("AITHER_HOME", str(Path.home() / ".aither"))).expanduser()
    return aither_home / "node-mcp-token"


def _ensure_node_mcp_token() -> str:
    """Return the required Bearer token for the local 8182/mcp endpoint.

    Uses AITHER_MCP_KEY / AITHER_NODE_MCP_TOKEN if set, else mints/reads an
    owner-only (0600) per-user random secret file at ~/.aither/node-mcp-token.
    """
    for env_var in ("AITHER_MCP_KEY", "AITHER_NODE_MCP_TOKEN"):
        val = os.environ.get(env_var, "").strip()
        if val:
            return val

    path = _node_mcp_token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path.parent, 0o700)
        try:
            if stat.S_IMODE(path.stat().st_mode) & 0o077:
                path.unlink()
        except FileNotFoundError:
            logger.debug("node MCP token file %s not yet present", path)

    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        logger.debug("node MCP token file %s already exists", path)
    else:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(secrets.token_urlsafe(32) + "\n")
        if os.name == "posix":
            os.chmod(path, 0o600)

    token = path.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError(f"Node MCP token file {path} is empty")
    return token


class _MCPNodeSecurityGuard:
    """Pure-ASGI guard enforcing Host, Origin, and Bearer auth on local MCP HTTP."""

    def __init__(self, asgi_app, token: str):
        self.app = asgi_app
        self.token = token

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            raw_headers = scope.get("headers") or ()
            host_headers = [
                v.decode("latin-1") for k, v in raw_headers if k.lower() == b"host"
            ]
            headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in raw_headers
            }

            # 1) Block browser cross-origin requests (MCP clients are not browsers)
            if (headers.get("origin") or "").strip():
                await self._deny(scope, send, 403, "browser origin not permitted")
                return

            # 2) Strict Host header allowlist (DNS-rebinding protection)
            host_header = host_headers[0] if len(host_headers) == 1 else ""
            if not _host_header_allowed(host_header, scope):
                await self._deny(scope, send, 403, "host header not permitted")
                return

            # 3) Mandatory Bearer authentication on /mcp and all non-health routes
            path = scope.get("path", "")
            if path != "/health":
                auth = (headers.get("authorization") or "").strip()
                presented = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                if not presented or not self.token or not hmac.compare_digest(
                    presented.encode("utf-8", "surrogateescape"),
                    self.token.encode("utf-8", "surrogateescape"),
                ):
                    await self._deny(scope, send, 401, "unauthorized: valid Bearer token required")
                    return

        await self.app(scope, receive, send)

    @staticmethod
    async def _deny(scope, send, status_code: int, message: str) -> None:
        if scope.get("type") == "websocket":
            await send({"type": "websocket.close", "code": 4403 if status_code == 403 else 4401})
            return
        from starlette.responses import JSONResponse
        resp = JSONResponse({"error": message}, status_code=status_code)
        await resp(scope, None, send)


# ── Auth helpers ──────────────────────────────────────────────────────────

def _load_token() -> Optional[str]:
    """Load the user's portal token from ~/.aither/portal.token or env."""
    env_key = os.environ.get("AITHER_API_KEY", "").strip()
    if env_key:
        return env_key

    aither_home = Path(
        os.environ.get("AITHER_HOME", str(Path.home() / ".aither"))
    )

    portal_token = aither_home / "portal.token"
    if portal_token.is_file():
        token = portal_token.read_text(encoding="utf-8").strip()
        if token:
            return token

    auth_json = aither_home / "auth.json"
    if auth_json.is_file():
        try:
            data = json.loads(auth_json.read_text(encoding="utf-8"))
            profile = data.get("profiles", {}).get(data.get("active_profile", ""), {})
            token = profile.get("access_token", "")
            if not token:
                token = data.get("access_token") or data.get("token", "")
            if token:
                return token.strip()
        except (json.JSONDecodeError, KeyError):
            pass

    return None


# ── Proxy mode ────────────────────────────────────────────────────────────

class ProxyMCPNode:
    """Proxies MCP tool requests to the AitherOS cloud gateway."""

    def __init__(self, gateway_url: str, manifest_url: str, token: str):
        self.gateway_url = gateway_url.rstrip("/")
        self.manifest_url = manifest_url.rstrip("/")
        self.token = token
        self._client: Optional[httpx.AsyncClient] = None
        self._cached_tools: Optional[List[Dict[str, Any]]] = None

    async def start(self) -> None:
        self._client = httpx.AsyncClient(
            timeout=60.0,
            headers={
                "Authorization": f"Bearer {self.token}",
                "User-Agent": "awnode/1.0",
            },
        )

    async def stop(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    async def list_tools(self) -> List[Dict[str, Any]]:
        """Fetch tool manifest from the cloud gateway."""
        if self._cached_tools is not None:
            return self._cached_tools

        assert self._client is not None
        try:
            resp = await self._client.get(self.manifest_url)
            if resp.status_code == 401:
                logger.error("Authentication failed (401). Run 'aither login' to refresh your token.")
                return []
            if resp.status_code == 403:
                logger.error("Access denied (403). Your account may not have MCP access.")
                return []
            resp.raise_for_status()
            data = resp.json()
            # Manifest may be {tools: [...]} or a raw list
            tools = data.get("tools", data) if isinstance(data, dict) else data
            self._cached_tools = tools
            return tools
        except httpx.HTTPStatusError as e:
            logger.error("Failed to fetch tool manifest: %s", e)
            return []
        except httpx.ConnectError:
            logger.error("Cannot reach cloud gateway at %s", self.manifest_url)
            return []

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> str:
        """Forward a tool call to the cloud gateway via MCP protocol."""
        assert self._client is not None
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        try:
            resp = await self._client.post(self.gateway_url, json=payload)
            if resp.status_code == 401:
                return "Error: authentication failed (401). Run 'aither login' to refresh your token."
            resp.raise_for_status()
            data = resp.json()
            # MCP response: {result: {content: [{type, text}]}}
            result = data.get("result", data)
            if isinstance(result, dict) and "content" in result:
                parts = result["content"]
                return "\n".join(p.get("text", str(p)) for p in parts)
            return json.dumps(result, indent=2)
        except httpx.HTTPStatusError as e:
            return f"Error: gateway returned {e.response.status_code}: {e.response.text[:500]}"
        except httpx.ConnectError:
            return f"Error: cannot reach cloud gateway at {self.gateway_url}"
        except Exception as e:
            return f"Error: {e}"


# ── Server setup ──────────────────────────────────────────────────────────

def _build_mcp_app(mode: str, port: int):
    """Build the MCP Server and Starlette app.

    Returns:
        (starlette_app, cleanup_coro) tuple.
    """
    try:
        from mcp.server import Server
        from mcp.server.streamable_http import StreamableHTTPServerTransport
        from mcp.types import TextContent, Tool
    except ImportError:
        print(
            "Error: the 'mcp' package is required. Install it with:\n"
            "  pip install mcp\n",
            file=sys.stderr,
        )
        sys.exit(1)

    try:
        from starlette.applications import Starlette
        from starlette.routing import Mount
    except ImportError:
        print(
            "Error: the 'starlette' package is required. Install it with:\n"
            "  pip install starlette\n",
            file=sys.stderr,
        )
        sys.exit(1)

    server = Server("aither-node")
    proxy: Optional[ProxyMCPNode] = None
    local_tool_map: Dict[str, Any] = {}

    if mode == "proxy":
        token = _load_token()
        if not token:
            print(
                "Error: no auth token found.\n"
                "  Run 'aither login' to authenticate, or use --mode standalone.\n",
                file=sys.stderr,
            )
            sys.exit(1)
        proxy = ProxyMCPNode(
            gateway_url=CLOUD_GATEWAY_URL,
            manifest_url=CLOUD_MANIFEST_URL,
            token=token,
        )
    else:
        # Standalone: import local tools
        from adk.shell.node.local_tools import TOOL_DEFINITIONS
        for defn in TOOL_DEFINITIONS:
            local_tool_map[defn["name"]] = defn

    # ── MCP handlers ──────────────────────────────────────────────────

    @server.list_tools()
    async def handle_list_tools() -> List[Tool]:
        if proxy:
            raw_tools = await proxy.list_tools()
            tools = []
            for t in raw_tools:
                tools.append(Tool(
                    name=t.get("name", "unknown"),
                    description=t.get("description", ""),
                    inputSchema=t.get("inputSchema", t.get("input_schema", {"type": "object", "properties": {}})),
                ))
            return tools
        else:
            return [
                Tool(
                    name=defn["name"],
                    description=defn["description"],
                    inputSchema=defn["inputSchema"],
                )
                for defn in local_tool_map.values()
            ]

    @server.call_tool()
    async def handle_call_tool(name: str, arguments: Dict[str, Any]) -> Sequence[TextContent]:
        if proxy:
            result_text = await proxy.call_tool(name, arguments)
            return [TextContent(type="text", text=result_text)]
        else:
            defn = local_tool_map.get(name)
            if not defn:
                return [TextContent(
                    type="text",
                    text=f"Error: unknown tool '{name}'. Available: {', '.join(local_tool_map.keys())}",
                )]
            fn = defn["fn"]
            try:
                result = fn(**arguments)
                return [TextContent(type="text", text=result)]
            except TypeError as e:
                return [TextContent(type="text", text=f"Error: invalid arguments: {e}")]
            except Exception as e:
                return [TextContent(type="text", text=f"Error: {e}")]

    # ── Starlette app with streamable-http transport ──────────────────

    try:
        from mcp.server.transport_security import TransportSecuritySettings
        transport = StreamableHTTPServerTransport(
            mcp_endpoint="/mcp",
            is_stateless=True,
            security_settings=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=[
                    "127.0.0.1", "localhost", "[::1]",
                    "127.0.0.1:*", "localhost:*", "[::1]:*",
                ],
                allowed_origins=[],
            ),
        )
    except (ImportError, TypeError):
        transport = StreamableHTTPServerTransport(
            mcp_endpoint="/mcp",
            is_stateless=True,
        )

    async def handle_mcp(scope, receive, send):
        await transport.handle(scope, receive, send)

    # Connect server to transport on startup
    async def on_startup():
        if proxy:
            await proxy.start()
            tools = await proxy.list_tools()
            logger.info("Proxy mode: %d tools from cloud gateway", len(tools))
        else:
            logger.info("Standalone mode: %d local tools", len(local_tool_map))

        # Run the MCP server session in background
        asyncio.create_task(server.run(transport))

    async def on_shutdown():
        if proxy:
            await proxy.stop()

    app = Starlette(
        routes=[Mount("/mcp", app=handle_mcp)],
        on_startup=[on_startup],
        on_shutdown=[on_shutdown],
    )

    # Add a simple health endpoint
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def health(request):
        tool_count = len(local_tool_map) if not proxy else (len(proxy._cached_tools or []))
        return JSONResponse({
            "status": "ok",
            "mode": mode,
            "tools": tool_count,
            "port": port,
        })

    app.routes.insert(0, Route("/health", health))

    # Mandatory Host, Origin, and Bearer auth guard on the MCP server
    mcp_token = _ensure_node_mcp_token()
    app.add_middleware(_MCPNodeSecurityGuard, token=mcp_token)

    return app


def run_node(mode: str = "proxy", port: int = DEFAULT_PORT) -> None:
    """Start the awnode MCP server.

    Args:
        mode: 'proxy' to forward to cloud gateway, 'standalone' for local tools.
        port: HTTP port to listen on (default: 8182).
    """
    try:
        import uvicorn
    except ImportError:
        print(
            "Error: uvicorn is required. Install it with:\n"
            "  pip install uvicorn\n",
            file=sys.stderr,
        )
        sys.exit(1)

    banner = (
        f"\n"
        f"  awnode MCP Server\n"
        f"  Mode: {mode}\n"
        f"  Port: {port}\n"
        f"  MCP endpoint: http://localhost:{port}/mcp\n"
        f"  Health check: http://localhost:{port}/health\n"
    )
    if mode == "proxy":
        banner += f"  Gateway: {CLOUD_GATEWAY_URL}\n"
    else:
        from adk.shell.node.local_tools import TOOL_DEFINITIONS
        banner += f"  Tools: {len(TOOL_DEFINITIONS)} local tools\n"
    banner += "\n"
    print(banner)

    app = _build_mcp_app(mode=mode, port=port)

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=port,
        log_level="info",
        access_log=False,
    )
