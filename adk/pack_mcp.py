"""ToolPack loader helper & stdio MCP server for enabled local packs.

Exposes:
  - ``load_enabled_pack_tools(target, *, packs_dir=None)`` used by
    ``adk tools list``, ``adk.server``, and this module's stdio MCP entrypoint.
  - ``python -m adk.pack_mcp`` stdio JSON-RPC 2.0 server mounted by ``awnode.hub``
    as the ``toolpacks`` brick so ``adk pack enable`` + ``POST /reload`` makes
    pack tools live over local MCP (:10003 / :47933).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("adk.pack_mcp")

_DROPIN_SUFFIXES = (
    Path(".aither") / "packs",
    Path(".aither") / "toolpacks",
    Path(".aitheros") / "packs",
)
_SYSTEM_PACK_DIR = Path("/usr/share/awnix/packs")


class _RegistryAdapter:
    """Adapt a bare ToolRegistry to ToolPackLoader.register_on_adk_agent()."""

    def __init__(self, registry: Any) -> None:
        self._tools = registry
        self.tools = registry
        self.tool_registry = registry
        self.name = getattr(registry, "agent_name", "") or "pack_mcp"


def _is_relative_safe(rp: Path, base: Path) -> bool:
    try:
        return rp.is_relative_to(base.resolve())
    except (OSError, ValueError) as exc:
        logger.debug("pack_mcp: path check skipped for %s (%s)", base, exc)
        return False


def _is_dropin_pack(pack_path: Path, explicit_dir: Path | None) -> bool:
    try:
        rp = pack_path.resolve()
    except OSError:
        rp = pack_path
    if explicit_dir is not None and _is_relative_safe(rp, explicit_dir):
        return True
    if _SYSTEM_PACK_DIR.exists() and _is_relative_safe(rp, _SYSTEM_PACK_DIR):
        return True
    home = Path.home()
    for rel in _DROPIN_SUFFIXES:
        if _is_relative_safe(rp, home / rel):
            return True
    return False


def _enabled_pack_ids(saved: dict[str, Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for pid in saved.get("required_packs") or []:
        s = str(pid or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    for var in ("AITHER_TOOL_PACKS", "AITHER_REQUIRED_PACKS"):
        raw = os.environ.get(var, "")
        for part in raw.split(","):
            s = part.strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
    return out


def _manifest_explicitly_disabled(manifest: Any) -> bool:
    if getattr(manifest, "enabled", True) is False:
        return True
    raw_path = getattr(manifest, "path", None)
    if not raw_path:
        return False
    mf_path = Path(raw_path) / ".toolpack.yaml"
    if mf_path.is_file():
        try:
            import yaml  # noqa: PLC0415

            data = yaml.safe_load(mf_path.read_text(encoding="utf-8")) or {}
            if isinstance(data, dict) and data.get("enabled") is False:
                return True
        except Exception as exc:
            logger.debug("pack_mcp: failed reading %s (%s)", mf_path, exc)
    return False


def load_enabled_pack_tools(
    target: Any,
    *,
    packs_dir: str | Path | None = None,
    include_dropin: bool = True,
) -> dict[str, int]:
    """Discover and register enabled tool packs onto ``target`` (agent or ToolRegistry).

    Returns ``{pack_id: registered_tool_count}`` for each pack attempted.
    """
    from adk.config import load_saved_config
    from adk.tool_pack_loader import ToolPackLoader

    if target is None:
        return {}
    from adk.tools import ToolRegistry

    # ToolRegistry itself has `_tools` (initially `{}`), so distinguish a bare
    # ToolRegistry (instance or .register + .list_tools) from an agent object.
    is_bare_registry = isinstance(target, ToolRegistry) or (
        hasattr(target, "register") and hasattr(target, "list_tools")
    )
    if not is_bare_registry and (
        getattr(target, "_tools", None) is not None
        or getattr(target, "tools", None) is not None
        or getattr(target, "tool_registry", None) is not None
    ):
        adapter = target
    else:
        adapter = _RegistryAdapter(target)

    explicit = Path(packs_dir).expanduser() if packs_dir else None
    extra = [explicit] if explicit else None
    loader = ToolPackLoader(extra_dirs=extra, enforce_entitlements=False)
    manifests = loader.discover()

    saved = load_saved_config()
    disabled = {str(p).strip() for p in (saved.get("disabled_packs") or []) if str(p).strip()}
    explicit_ids = _enabled_pack_ids(saved)

    selected: list[Any] = []
    selected_ids: set[str] = set()

    for pid in explicit_ids:
        if pid in disabled:
            continue
        m = manifests.get(pid)
        if m is not None and pid not in selected_ids and not _manifest_explicitly_disabled(m):
            selected.append(m)
            selected_ids.add(pid)

    if include_dropin:
        for pid, m in manifests.items():
            if pid in selected_ids or pid in disabled:
                continue
            if not _is_dropin_pack(m.path, explicit):
                continue
            if _manifest_explicitly_disabled(m):
                continue
            selected.append(m)
            selected_ids.add(pid)

    counts: dict[str, int] = {}
    for manifest in selected:
        allowed, reason = loader.check_license(manifest)
        if not allowed:
            logger.info("pack_mcp: pack %s skipped (%s)", manifest.id, reason)
            continue
        n = loader.register_on_adk_agent(manifest, adapter)
        counts[manifest.id] = int(n or 0)
    return counts


def _build_registry() -> tuple[Any, dict[str, int]]:
    from adk.tools import ToolRegistry

    reg = ToolRegistry()
    reg.agent_name = "pack_mcp"
    counts = load_enabled_pack_tools(reg)
    return reg, counts


async def _invoke_tool(td: Any, arguments: dict[str, Any]) -> Any:
    if td.is_async or inspect.iscoroutinefunction(td.fn):
        return await td.fn(**arguments)
    res = td.fn(**arguments)
    if inspect.isawaitable(res):
        return await res
    return res


def _format_result(value: Any) -> dict[str, Any]:
    if isinstance(value, dict) and isinstance(value.get("content"), list):
        return value
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, indent=2, default=str)
    return {"content": [{"type": "text", "text": text}]}


async def _handle_message(msg: dict[str, Any], state: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    mid = msg.get("id")

    if method in ("notifications/initialized", "notifications/cancelled"):
        return None

    if not isinstance(method, str):
        if mid is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "error": {"code": -32600, "message": "Invalid Request: method must be a string"},
        }

    raw_params = msg.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        if mid is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "error": {"code": -32602, "message": "Invalid params: params must be an object"},
        }
    params: dict[str, Any] = {} if raw_params is None else raw_params

    if method == "initialize":
        proto = params.get("protocolVersion")
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": proto if isinstance(proto, str) else "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "adk-pack-mcp", "version": "1.0.0"},
            },
        }

    if method == "ping":
        if mid is None:
            return None
        return {"jsonrpc": "2.0", "id": mid, "result": {}}

    if method == "tools/list":
        reg, _counts = _build_registry()
        state["registry"] = reg
        tools = [
            {
                "name": td.name,
                "description": td.description or f"Tool: {td.name}",
                "inputSchema": td.parameters or {"type": "object", "properties": {}},
            }
            for td in sorted(reg.list_tools(), key=lambda x: x.name)
        ]
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": tools}}

    if method == "tools/call":
        raw_name = params.get("name")
        if not isinstance(raw_name, str) or not raw_name:
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {
                    "code": -32602,
                    "message": "Invalid params: tool name must be a non-empty string",
                },
            }
        name = raw_name
        reg = state.get("registry")
        if reg is None:
            reg, _counts = _build_registry()
            state["registry"] = reg
        td = reg.get(name)
        if td is None:
            reg, _counts = _build_registry()
            state["registry"] = reg
            td = reg.get(name)
        if td is None:
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32601, "message": f"unknown pack tool {name!r}"},
            }
        raw_args = params.get("arguments")
        args = {} if raw_args is None else raw_args
        if not isinstance(args, dict):
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32602, "message": "arguments must be an object"},
            }
        try:
            out = await _invoke_tool(td, args)
            return {"jsonrpc": "2.0", "id": mid, "result": _format_result(out)}
        except Exception as exc:  # noqa: BLE001 -- return MCP error text cleanly
            err_msg = json.dumps({"error": f"{type(exc).__name__}: {exc}"})
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "content": [{"type": "text", "text": err_msg}],
                    "isError": True,
                },
            }

    if mid is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": mid,
        "error": {"code": -32601, "message": f"unknown method {method!r}"},
    }


async def _serve_stdio() -> int:
    from adk.stdio_compat import ThreadStdinReader, ThreadStdoutWriter

    reader = ThreadStdinReader(sys.stdin.buffer)
    writer = ThreadStdoutWriter(sys.stdout.buffer)
    state: dict[str, Any] = {}
    while True:
        raw = await reader.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        try:
            resp = await _handle_message(msg, state)
        except Exception as exc:  # noqa: BLE001 -- keep stdio server alive on malformed/failed request
            logger.exception("pack_mcp: unhandled error handling %r", msg.get("method"))
            mid = msg.get("id")
            resp = (
                None
                if mid is None
                else {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {"code": -32603, "message": f"internal error: {exc}"},
                }
            )
        if resp is not None:
            writer.write((json.dumps(resp, default=str) + "\n").encode("utf-8"))
            await writer.drain()
    return 0


def main() -> int:
    return asyncio.run(_serve_stdio())


if __name__ == "__main__":
    sys.exit(main())
