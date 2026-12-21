"""Compatibility forwarding shim — delegates cleanly to ``adk.packs.awsh.plugin``."""

from __future__ import annotations

from adk.packs.awsh.plugin import (
    _AWSH_URL,
    _AWZEAL_URL,
    _GATEWAY_URL,
    _ROUTER_URL,
    _TOOLS,
    _http_json,
    _mcp_rpc,
    register,
)

__all__ = [
    "_AWSH_URL",
    "_AWZEAL_URL",
    "_GATEWAY_URL",
    "_ROUTER_URL",
    "_TOOLS",
    "_http_json",
    "_mcp_rpc",
    "register",
]
