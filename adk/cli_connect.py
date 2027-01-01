"""Universal workspace auto-wirer for ``adk connect <workspace>``.

Auto-detects installed local coding harnesses (Google Antigravity, Claude Code,
Codex, Cursor, Windsurf, Hermes), writes scoped ``--routed`` Streamable-HTTP
MCP configuration (``https://mcp.aitherium.com/w/<slug>/mcp``, 3 meta-tools
only, OAuth 2.1 / RFC 8707 — ZERO raw tokens ever written to disk or stdout),
wires the local Aither Stack (``awdk``, ``awsh``, ``awnode``, ``awdaemons``)
into ``~/.aither/stack_bindings.json`` and ``~/.aither/workspaces/<slug>.json``
(``0600``, zero secrets), ingests local ``mcp.json`` stdio/HTTP servers into
``~/.aither/connected_mcps.json`` (``0600``, ``awrun`` + ``awwall`` confined),
and verifies live ``aither_status``.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

_LOG = logging.getLogger(__name__)

DEFAULT_GATEWAY_URL = "https://mcp.aitherium.com"
DEFAULT_OIDC_ISSUER = "https://idp.aitherium.com/identity"
DEFAULT_WORKSPACE = "openaw"
INSTALL_COMMAND = (
    "curl -fsSL https://a30.sh/install -o aither-install.sh && sh aither-install.sh"
)
MCP_PROTOCOL_VERSION = "2025-06-18"
META_TOOLS = ("aither_find_tools", "aither_call", "aither_status")
HARNESS_ORDER = ("antigravity", "claude", "codex", "cursor", "windsurf", "hermes")
AITHER_STACK_ORDER = ("awdk", "awsh", "awnode", "awdaemons")

AITHER_DAEMON_SPECS: Tuple[Dict[str, Any], ...] = (
    {
        "id": "awdesk",
        "name": "awdesk",
        "port": 47931,
        "role": "Desktop bridge & local app launcher",
    },
    {
        "id": "aither-desktop",
        "name": "aither-desktop",
        "port": 47936,
        "role": "Living Desktop & spirit stage bridge",
    },
    {
        "id": "awnix-bridge",
        "name": "awnix-bridge",
        "port": 47942,
        "role": "awnix platform & connect control plane",
    },
    {
        "id": "aither-mcpgateway",
        "name": "AitherMCPGateway",
        "port": 8182,
        "role": "2-hop routed MCP gateway (2,022+ tools)",
    },
    {
        "id": "aither-worldmodel",
        "name": "AitherWorldModel",
        "port": 8197,
        "role": "Sovereign world-model & intent router",
    },
    {
        "id": "aither-microsec",
        "name": "AitherMicroSec",
        "port": 8240,
        "role": "Zero-libc security & threat gate",
    },
)

_RETIRED_MODEL_NAMES = frozenset({"deepseek-v4-flash-pool"})
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_.:/-]{1,128}$")
_SHELL_METACHAR_RE = re.compile(r"[;|&`><\r\n\x00]|\$\(")
_ARG_SHELL_INJECTION_RE = re.compile(r"[\r\n\x00]|`|\$\(|&&|\|\||;")
_DISALLOWED_SHELL_BINARIES = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "dash",
        "fish",
        "ksh",
        "csh",
        "tcsh",
        "ash",
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "wsl",
        "wsl.exe",
    }
)
_SHELL_EXEC_FLAGS = frozenset({"-c", "/c", "-command", "-encodedcommand", "-enc"})

_SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|key|pass|pwd|auth|cookie|cred|private|bearer|jwt|pat|dsn)",
    re.IGNORECASE,
)
_WRITE_VERB_RE = re.compile(
    r"(?:^|[._-])(draft|upsert|send|deploy|transition|delete|remove|drop|create|"
    r"update|write|put|post|patch|advance|publish|execute|exec|run|apply|install|"
    r"provision|revoke|rotate|charge|invoice|merge|push|commit|escalate|broadcast|"
    r"render|mutate|set|edit|modify|trigger|cancel|close|archive|approve|reject|"
    r"kill|restart|reboot|stop|start)(?:$|[._-])",
    re.IGNORECASE,
)
_READ_VERB_RE = re.compile(
    r"(?:^|[._-])(list|status|summary|search|find|get|read|fetch|lookup|audit|"
    r"check|verify|discover|discovery|health|healthz|inspect|info|describe|query|"
    r"count|diff|log|logs|show|view|metrics|stats|telemetry|ping|catalog|schema|"
    r"schemas|report|outline|scan)(?:$|[._-])",
    re.IGNORECASE,
)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_workspace_slug(raw: Optional[str]) -> str:
    """Normalize ``w/foo``, ``/w/foo``, or ``foo`` into a safe workspace slug."""
    val = str(raw or DEFAULT_WORKSPACE).strip().lower()
    val = re.sub(r"^/?w/", "", val)
    val = val.strip("/")
    if not val:
        val = DEFAULT_WORKSPACE
    if not _SLUG_RE.match(val):
        raise ValueError(
            f"Invalid workspace slug '{raw}'. "
            "Use lowercase alphanumeric, '-' or '_' (max 63 chars)."
        )
    return val


def normalize_gateway_url(raw: Optional[str]) -> str:
    """Validate and normalize the MCP gateway base URL (no embedded creds)."""
    url = str(raw or DEFAULT_GATEWAY_URL).strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ValueError(
            f"Invalid gateway URL '{raw}'. "
            "Expected https://mcp.aitherium.com or loopback http://."
        )
    if parsed.username or parsed.password:
        raise ValueError("Gateway URL must not contain embedded credentials.")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(
            "Plain HTTP gateway URL is only permitted for loopback "
            "(127.0.0.1 / localhost)."
        )
    # Strip trailing /mcp if caller passed the full endpoint
    path = parsed.path.rstrip("/")
    if path.endswith("/mcp"):
        path = path[:-4].rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def scoped_mcp_url(slug: str, gateway_url: str = DEFAULT_GATEWAY_URL) -> str:
    base = normalize_gateway_url(gateway_url)
    clean_slug = normalize_workspace_slug(slug)
    return f"{base}/w/{clean_slug}/mcp"


def server_key_for_workspace(slug: str) -> str:
    return f"aitherium-w-{normalize_workspace_slug(slug)}"


def classify_tool_access(tool_name: str) -> Dict[str, Any]:
    """Fail-closed Read-Auto vs Write-Gated tool classification."""
    name = str(tool_name or "").strip().lower()
    if name in ("aither_find_tools", "aither_status", "aither_gateway_status"):
        return {"access": "read", "requires_approval": False, "max_hops": 4}
    if not name or _WRITE_VERB_RE.search(name):
        return {"access": "write", "requires_approval": True, "max_hops": 0}
    if _READ_VERB_RE.search(name):
        return {"access": "read", "requires_approval": False, "max_hops": 4}
    return {"access": "write", "requires_approval": True, "max_hops": 0}


def validate_tool_name(raw_name: str) -> str:
    """Validate an MCP tool name against a strict allowlist regex."""
    name = str(raw_name or "").strip()
    if not _TOOL_NAME_RE.match(name):
        raise ValueError(
            f"Invalid MCP tool name {raw_name!r}; "
            "must match ^[a-zA-Z0-9_.:/-]{1,128}$."
        )
    return name


def validate_stdio_command(command: str, args: List[str]) -> Tuple[str, List[str]]:
    """Enforce ``arbitrary_shell_exec: False`` for local stdio MCP definitions."""
    cmd = str(command or "").strip()
    if not cmd or len(cmd) > 256:
        raise ValueError("Stdio command must be a non-empty binary name (max 256 chars).")
    if _SHELL_METACHAR_RE.search(cmd) or any(ch.isspace() for ch in cmd):
        raise ValueError(
            f"Blocked shell metacharacters or whitespace in stdio command {cmd!r}."
        )

    basename = Path(cmd.replace("\\", "/")).name.lower()
    if basename in _DISALLOWED_SHELL_BINARIES:
        raise ValueError(
            f"Blocked arbitrary shell wrapper {cmd!r}; invoke the MCP runtime directly."
        )

    clean_args: List[str] = []
    for raw_arg in args[:32]:
        arg = str(raw_arg)
        if len(arg) > 240:
            raise ValueError("Stdio argument exceeds 240 characters.")
        if _ARG_SHELL_INJECTION_RE.search(arg):
            raise ValueError(
                f"Blocked shell metacharacters in stdio argument {arg!r}."
            )
        clean_args.append(arg)

    # Also block indirect shell wrappers like `env bash -c ...`
    lowered_args = [Path(a.replace("\\", "/")).name.lower() for a in clean_args]
    for idx, token in enumerate(lowered_args):
        if token in _DISALLOWED_SHELL_BINARIES:
            next_tok = lowered_args[idx + 1] if idx + 1 < len(lowered_args) else ""
            if basename == "env" or next_tok in _SHELL_EXEC_FLAGS:
                raise ValueError(
                    f"Blocked indirect shell wrapper {token!r} in stdio args."
                )

    return cmd, clean_args


def validate_remote_mcp_url(raw_url: str) -> Tuple[bool, str]:
    """Strict SSRF validator for remote Streamable-HTTP MCP server URLs."""
    s = str(raw_url or "").strip()
    if not s or len(s) > 500 or any(ch in s for ch in ("\r", "\n", "\x00")):
        return False, "Remote MCP URL must be a valid https:// URL (max 500 chars)."
    parsed = urllib.parse.urlparse(s)
    if parsed.scheme != "https" or not parsed.hostname:
        return False, "Remote MCP URL must use https://."
    if parsed.username or parsed.password:
        return False, "Remote MCP URL must not contain embedded credentials."
    host = parsed.hostname.lower().strip("[]").rstrip(".")
    blocked_names = {
        "localhost",
        "0.0.0.0",
        "::",
        "::1",
        "127.0.0.1",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "169.254.169.254",
    }
    blocked_suffixes = (".local", ".localhost", ".internal", ".lan", ".home.arpa")
    if host in blocked_names or host.endswith(blocked_suffixes):
        return False, f"Blocked private/internal host '{host}'."
    if re.fullmatch(r"(?:0x[0-9a-f]+|\d+)", host) or re.match(r"^0[0-7]+\.", host):
        return False, f"Blocked obfuscated numeric host '{host}'."
    try:
        ip = ipaddress.ip_address(host)
    except ValueError as exc:
        _LOG.debug("Remote MCP host %r is a DNS hostname (not literal IP): %s", host, exc)
        ip = None

    if ip is not None:
        cgnat = ipaddress.ip_network("100.64.0.0/10")
        is_cgnat = isinstance(ip, ipaddress.IPv4Address) and ip in cgnat
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
            or is_cgnat
        ):
            return False, f"Blocked non-public IP address '{host}'."
    return True, s


def _aither_dir(home_dir: Optional[Path] = None) -> Path:
    env_home = os.environ.get("AITHER_HOME", "").strip()
    if env_home and home_dir is None:
        return Path(env_home).expanduser()
    base = Path(home_dir) if home_dir is not None else Path.home()
    return base / ".aither"


def _atomic_write_text(
    path: Path,
    content: str,
    *,
    mode: Optional[int] = None,
    backup: bool = True,
) -> Optional[Path]:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Optional[Path] = None
    if backup and path.is_file():
        backup_path = path.with_name(f"{path.name}.bak")
        try:
            shutil.copy2(path, backup_path)
        except OSError as exc:
            _LOG.debug("Backup copy skipped for %s: %s", path, exc)
            backup_path = None
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8", newline="\n")
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError as exc:
            _LOG.debug("chmod(%s, %o) skipped on temp file: %s", tmp, mode, exc)
    os.replace(tmp, path)
    if mode is not None:
        try:
            os.chmod(path, mode)
        except OSError as exc:
            _LOG.debug("chmod(%s, %o) skipped on target file: %s", path, mode, exc)
    return backup_path


def _default_loopback_probe(url: str, timeout: float = 1.0) -> Tuple[int, str]:
    """Safely probe a loopback HTTP health endpoint with a strict timeout."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "http" or host not in ("127.0.0.1", "localhost", "::1"):
        return 0, "blocked_non_loopback_probe"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "awdk-connect/1.0", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=min(max(float(timeout), 0.1), 1.2)) as resp:
            return int(resp.status), resp.read(16384).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        text = exc.read(4096).decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
        return int(exc.code), text
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
        _LOG.debug("Loopback probe failed for %s: %s", url, exc)
        return 0, str(exc)


def _safe_parse_json_obj(raw: str) -> Dict[str, Any]:
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError as exc:
        _LOG.debug("Non-JSON probe response ignored: %s", exc)
        return {}


def _load_stack_bindings_doc(store_path: Path) -> Dict[str, Any]:
    if not store_path.is_file():
        return {"schema": "aither.stack_bindings/v1", "workspaces": {}}
    try:
        parsed = json.loads(store_path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            workspaces = parsed.get("workspaces")
            if isinstance(workspaces, dict):
                return parsed
    except (OSError, ValueError) as exc:
        _LOG.debug("Ignoring unreadable stack bindings %s: %s", store_path, exc)
    return {"schema": "aither.stack_bindings/v1", "workspaces": {}}


def _bound_components_for_workspace(doc: Dict[str, Any], clean_slug: str) -> Dict[str, Any]:
    ws_map = doc.get("workspaces")
    if not isinstance(ws_map, dict):
        return {}
    entry = ws_map.get(clean_slug)
    if not isinstance(entry, dict):
        return {}
    comps = entry.get("components")
    return comps if isinstance(comps, dict) else {}


def _component_status(connected: bool, healthy: bool, detected: bool) -> str:
    if connected and healthy:
        return "connected"
    if connected:
        return "bound_offline"
    if healthy:
        return "live"
    if detected:
        return "detected"
    return "offline"


def probe_aither_stack(
    *,
    slug: str = DEFAULT_WORKSPACE,
    gateway_url: str = DEFAULT_GATEWAY_URL,
    home_dir: Optional[Path] = None,
    timeout: float = 1.0,
    http_probe: Optional[Callable[[str, float], Tuple[int, str]]] = None,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Probe local Aither Stack (``awdk``, ``awsh``, ``awnode``, ``awdaemons``).

    Never reads or returns raw secrets/tokens from ``~/.aither/auth.json``.
    """
    clean_slug = normalize_workspace_slug(slug)
    base_gw = normalize_gateway_url(gateway_url)
    mcp_url = scoped_mcp_url(clean_slug, base_gw)
    aither_dir = _aither_dir(home_dir)
    store_path = aither_dir / "stack_bindings.json"
    ws_cfg_path = aither_dir / "workspaces" / f"{clean_slug}.json"

    probe = http_probe or _default_loopback_probe
    finder = which_fn or shutil.which

    bindings_doc = _load_stack_bindings_doc(store_path)
    bound_map = _bound_components_for_workspace(bindings_doc, clean_slug)

    # 1. awdk (:8099) — check binary & auth.json presence ONLY (zero token read!)
    adk_bin = finder("adk")
    auth_present = (aither_dir / "auth.json").is_file()
    awdk_code, awdk_body = probe("http://127.0.0.1:8099/health", timeout)
    awdk_healthy = 200 <= awdk_code < 300
    awdk_data = _safe_parse_json_obj(awdk_body) if awdk_healthy else {}
    awdk_connected = bool(bound_map.get("awdk")) and ws_cfg_path.is_file()
    awdk_detected = bool(adk_bin) or auth_present or awdk_healthy
    awdk_detail_parts: List[str] = []
    if adk_bin:
        awdk_detail_parts.append("adk installed")
    if auth_present:
        awdk_detail_parts.append("auth.json present")
    if awdk_healthy:
        awdk_detail_parts.append(":8099 live")
    awdk_detail = " · ".join(awdk_detail_parts) or "Install via a30.sh/install"

    # 2. awsh (:8362)
    awsh_code, awsh_body = probe("http://127.0.0.1:8362/health", timeout)
    awsh_healthy = 200 <= awsh_code < 300
    awsh_data = _safe_parse_json_obj(awsh_body) if awsh_healthy else {}
    sessions_val = awsh_data.get("active_sessions")
    if sessions_val is None and isinstance(awsh_data.get("sessions"), list):
        sessions_val = len(awsh_data["sessions"])
    active_sessions = int(sessions_val or 0)
    awsh_bin = finder("awsh")
    awsh_connected = bool(bound_map.get("awsh"))
    awsh_detected = bool(awsh_bin) or awsh_healthy
    awsh_detail = (
        f":8362 live · {active_sessions} active session(s)"
        if awsh_healthy
        else ("awsh binary detected" if awsh_bin else "Offline on :8362")
    )

    # 3. awnode (:8150 router + :8126 awzeal)
    node_code, node_body = probe("http://127.0.0.1:8150/v1/models", timeout)
    zeal_code, _ = probe("http://127.0.0.1:8126/health", timeout)
    router_live = 200 <= node_code < 300
    zeal_live = 200 <= zeal_code < 300
    awnode_healthy = router_live or zeal_live
    models_doc = _safe_parse_json_obj(node_body) if router_live else {}
    active_models: List[str] = []
    for item in models_doc.get("data") or []:
        if isinstance(item, dict):
            mid = str(item.get("id") or "").strip()
            if mid and mid.lower() not in _RETIRED_MODEL_NAMES:
                active_models.append(mid)
    awnode_bin = finder("awnode")
    awnode_connected = bool(bound_map.get("awnode"))
    awnode_detected = bool(awnode_bin) or awnode_healthy
    spine_hint = ", ".join(active_models[:3]) if active_models else "aitherzeal-35b"
    awnode_detail = (
        f"router :8150 {'live' if router_live else 'down'} · "
        f"awzeal :8126 {'live' if zeal_live else 'down'} · {spine_hint}"
        if awnode_healthy
        else ("awnode binary detected" if awnode_bin else "Offline on :8150 / :8126")
    )

    # 4. awdaemons (6 canonical sovereign fleet daemons)
    daemons: List[Dict[str, Any]] = []
    for spec in AITHER_DAEMON_SPECS:
        d_code, _ = probe(f"http://127.0.0.1:{spec['port']}/health", timeout)
        daemons.append(
            {
                "id": spec["id"],
                "name": spec["name"],
                "port": spec["port"],
                "healthy": bool(200 <= d_code < 300),
                "role": spec["role"],
            }
        )
    live_daemons = sum(1 for d in daemons if d["healthy"])
    awdaemons_healthy = live_daemons > 0
    awdaemons_connected = bool(bound_map.get("awdaemons"))
    awdaemons_detail = f"{live_daemons}/{len(daemons)} sovereign daemons live"

    components: List[Dict[str, Any]] = [
        {
            "id": "awdk",
            "name": "awdk (Aither Dev Kit)",
            "role": "Workspace CLI, routed MCP auto-wirer, packs & skills",
            "port": 8099,
            "ports": [8099],
            "status": _component_status(awdk_connected, awdk_healthy, awdk_detected),
            "healthy": awdk_healthy,
            "connected": awdk_connected,
            "endpoint": "http://127.0.0.1:8099/health",
            "config_path": str(ws_cfg_path),
            "command": f"adk connect w/{clean_slug} --awdk",
            "detail": awdk_detail,
            "metrics": {
                "cli_installed": bool(adk_bin),
                "auth_configured": auth_present,
                "packs_count": int(awdk_data.get("packs") or 0),
            },
        },
        {
            "id": "awsh",
            "name": "awsh (Aither Shell)",
            "role": "Unified terminal & multi-harness session bridge",
            "port": 8362,
            "ports": [8362],
            "status": _component_status(awsh_connected, awsh_healthy, awsh_detected),
            "healthy": awsh_healthy,
            "connected": awsh_connected,
            "endpoint": "http://127.0.0.1:8362/health",
            "config_path": str(store_path),
            "command": f"adk connect w/{clean_slug} --awsh",
            "detail": awsh_detail,
            "metrics": {"active_sessions": active_sessions},
        },
        {
            "id": "awnode",
            "name": "awnode (Sovereign Mesh & GPU Node)",
            "role": "AitherMesh, local LLM router (:8150) & awzeal (:8126)",
            "port": 8150,
            "ports": [8150, 8126],
            "status": _component_status(awnode_connected, awnode_healthy, awnode_detected),
            "healthy": awnode_healthy,
            "connected": awnode_connected,
            "endpoint": "http://127.0.0.1:8150/v1/models",
            "config_path": str(store_path),
            "command": f"adk connect w/{clean_slug} --awnode",
            "detail": awnode_detail,
            "metrics": {
                "router_live": router_live,
                "awzeal_live": zeal_live,
                "models": active_models[:6],
            },
        },
        {
            "id": "awdaemons",
            "name": "awdaemons (Sovereign Fleet Daemons)",
            "role": "awdesk, aither-desktop, awnix-bridge, Gateway, WorldModel & MicroSec",
            "port": 8182,
            "ports": [d["port"] for d in daemons],
            "status": _component_status(
                awdaemons_connected, awdaemons_healthy, awdaemons_healthy
            ),
            "healthy": awdaemons_healthy,
            "connected": awdaemons_connected,
            "endpoint": "http://127.0.0.1:8182/health",
            "config_path": str(store_path),
            "command": f"adk connect w/{clean_slug} --awdaemons",
            "detail": awdaemons_detail,
            "metrics": {
                "live_daemons": live_daemons,
                "total_daemons": len(daemons),
            },
        },
    ]

    connected_count = sum(1 for c in components if c["connected"])
    healthy_count = sum(1 for c in components if c["healthy"])

    return {
        "ok": True,
        "workspace": clean_slug,
        "mcp_url": mcp_url,
        "stack_command": f"adk connect w/{clean_slug} --stack",
        "install_command": INSTALL_COMMAND,
        "store_path": str(store_path),
        "workspace_config_path": str(ws_cfg_path),
        "routed": True,
        "max_schema_cap": 8,
        "zero_secrets_on_disk": True,
        "connected_count": connected_count,
        "healthy_count": healthy_count,
        "total": len(components),
        "components": components,
        "daemons": daemons,
    }


def connect_aither_stack(
    *,
    slug: str = DEFAULT_WORKSPACE,
    components: Optional[Iterable[str]] = None,
    gateway_url: str = DEFAULT_GATEWAY_URL,
    home_dir: Optional[Path] = None,
    dry_run: bool = False,
    timeout: float = 1.0,
    http_probe: Optional[Callable[[str, float], Tuple[int, str]]] = None,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Bind Aither Stack components to ``w/<slug>`` in ``0600`` zero-secret config files."""
    clean_slug = normalize_workspace_slug(slug)
    base_gw = normalize_gateway_url(gateway_url)
    mcp_url = scoped_mcp_url(clean_slug, base_gw)
    aither_dir = _aither_dir(home_dir)
    store_path = aither_dir / "stack_bindings.json"
    ws_cfg_path = aither_dir / "workspaces" / f"{clean_slug}.json"

    if components is None:
        selected = list(AITHER_STACK_ORDER)
    else:
        raw_list = [str(c).strip().lower() for c in components if str(c).strip()]
        if not raw_list or "all" in raw_list:
            selected = list(AITHER_STACK_ORDER)
        else:
            invalid = [c for c in raw_list if c not in AITHER_STACK_ORDER]
            if invalid:
                expected = ", ".join(AITHER_STACK_ORDER)
                raise ValueError(
                    f"Unsupported Aither Stack component(s) {invalid!r}. "
                    f"Expected one of: {expected}"
                )
            selected = [c for c in AITHER_STACK_ORDER if c in raw_list]

    pre_probe = probe_aither_stack(
        slug=clean_slug,
        gateway_url=base_gw,
        home_dir=home_dir,
        timeout=timeout,
        http_probe=http_probe,
        which_fn=which_fn,
    )
    by_id = {c["id"]: c for c in pre_probe["components"]}
    now = _iso_now()

    bindings_doc = _load_stack_bindings_doc(store_path)
    workspaces = bindings_doc.get("workspaces")
    if not isinstance(workspaces, dict):
        workspaces = {}
    ws_entry = workspaces.get(clean_slug)
    if not isinstance(ws_entry, dict):
        ws_entry = {}
    comp_map = ws_entry.get("components")
    if not isinstance(comp_map, dict):
        comp_map = {}

    for comp_id in selected:
        info = by_id[comp_id]
        comp_map[comp_id] = {
            "id": comp_id,
            "connected": True,
            "endpoint": info["endpoint"],
            "port": info["port"],
            "ports": info["ports"],
            "routed": True,
            "max_schema_cap": 8,
            "connected_at": now,
        }

    workspaces[clean_slug] = {
        "workspace": clean_slug,
        "mcp_url": mcp_url,
        "gateway_url": base_gw,
        "routed": True,
        "meta_tools": list(META_TOOLS),
        "max_schema_cap": 8,
        "auth_mode": "oauth2.1_rfc8707",
        "zero_secrets_on_disk": True,
        "updated_at": now,
        "components": comp_map,
    }
    bindings_payload = {
        "schema": "aither.stack_bindings/v1",
        "updated_at": now,
        "routed": True,
        "max_schema_cap": 8,
        "zero_secrets_on_disk": True,
        "workspaces": workspaces,
    }
    ws_payload = {
        "schema": "aither.workspace_binding/v1",
        "workspace": clean_slug,
        "server_key": server_key_for_workspace(clean_slug),
        "mcp_url": mcp_url,
        "gateway_url": base_gw,
        "routed": True,
        "meta_tools": list(META_TOOLS),
        "max_schema_cap": 8,
        "auth_mode": "oauth2.1_rfc8707",
        "oauth_issuer": DEFAULT_OIDC_ISSUER,
        "zero_secrets_on_disk": True,
        "stack_components": sorted(comp_map.keys()),
        "updated_at": now,
    }

    rendered_bindings = json.dumps(bindings_payload, indent=2) + "\n"
    rendered_ws = json.dumps(ws_payload, indent=2) + "\n"

    if not dry_run:
        _atomic_write_text(store_path, rendered_bindings, mode=0o600, backup=True)
        _atomic_write_text(ws_cfg_path, rendered_ws, mode=0o600, backup=True)
        post_probe = probe_aither_stack(
            slug=clean_slug,
            gateway_url=base_gw,
            home_dir=home_dir,
            timeout=timeout,
            http_probe=http_probe,
            which_fn=which_fn,
        )
    else:
        post_probe = pre_probe

    return {
        "ok": True,
        "workspace": clean_slug,
        "mcp_url": mcp_url,
        "selected_components": selected,
        "store_path": str(store_path),
        "workspace_config_path": str(ws_cfg_path),
        "mode": "0600",
        "routed": True,
        "max_schema_cap": 8,
        "zero_secrets_on_disk": True,
        "written": not dry_run,
        "status": "would_update" if dry_run else "connected",
        "stack": post_probe,
        "preview_bindings": rendered_bindings if dry_run else None,
        "preview_workspace": rendered_ws if dry_run else None,
    }


def _routed_http_entry(mcp_url: str, gateway_base: str) -> Dict[str, Any]:
    """Build OAuth 2.1 / RFC 8707 routed Streamable-HTTP MCP server entry (zero raw tokens)."""
    return {
        "type": "http",
        "transport": "streamable-http",
        "url": mcp_url,
        "routed": True,
        "meta_tools": list(META_TOOLS),
        "max_schema_cap": 8,
        "auth": {
            "mode": "oauth2.1_rfc8707",
            "resource": gateway_base,
            "issuer": DEFAULT_OIDC_ISSUER,
        },
    }


def _upsert_codex_toml_http(text: str, section: str, mcp_url: str, gateway_base: str) -> str:
    block = (
        f"[mcp_servers.{section}]\n"
        f"url = {json.dumps(mcp_url)}\n"
        f'transport = "streamable-http"\n'
        f"routed = true\n"
        f"max_schema_cap = 8\n"
        f'auth_mode = "oauth2.1_rfc8707"\n'
        f"oauth_resource = {json.dumps(gateway_base)}\n"
    )
    pattern = re.compile(
        rf"(?ms)^\[mcp_servers\.{re.escape(section)}\]\r?\n.*?(?=^\[|\Z)"
    )
    if pattern.search(text):
        updated = pattern.sub(block + "\n", text, count=1)
        return updated.rstrip() + "\n"
    base = text.rstrip()
    return (base + "\n\n" + block) if base else block


def _upsert_hermes_yaml_http(text: str, server_key: str, mcp_url: str, gateway_base: str) -> str:
    try:
        import yaml  # type: ignore

        doc = yaml.safe_load(text) if text.strip() else {}
        if not isinstance(doc, dict):
            doc = {}
        servers = doc.get("mcp_servers")
        if not isinstance(servers, dict):
            servers = {}
            doc["mcp_servers"] = servers
        servers[server_key] = _routed_http_entry(mcp_url, gateway_base)
        return yaml.safe_dump(doc, sort_keys=False)
    except Exception as exc:
        _LOG.debug("Falling back to stdlib YAML serializer for %s: %s", server_key, exc)
        # Pure-stdlib YAML fallback when PyYAML is unavailable
        block = (
            f"  {server_key}:\n"
            f"    type: http\n"
            f"    transport: streamable-http\n"
            f"    url: {json.dumps(mcp_url)}\n"
            f"    routed: true\n"
            f"    max_schema_cap: 8\n"
            f"    meta_tools:\n"
            f"      - aither_find_tools\n"
            f"      - aither_call\n"
            f"      - aither_status\n"
            f"    auth_mode: oauth2.1_rfc8707\n"
            f"    oauth_resource: {json.dumps(gateway_base)}\n"
        )
        if not text.strip():
            return "mcp_servers:\n" + block
        if re.search(r"(?m)^mcp_servers:\s*$", text):
            pat = re.compile(rf"(?ms)^  {re.escape(server_key)}:\n(?:    .*\n)*")
            if pat.search(text):
                return pat.sub(block, text, count=1)
            return text.rstrip() + "\n" + block
        return text.rstrip() + "\n\nmcp_servers:\n" + block


def detect_harnesses(home_dir: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Detect installed coding harnesses and their canonical MCP config paths."""
    home = Path(home_dir) if home_dir is not None else Path.home()

    ag_dir = home / ".gemini" / "config"
    ag_plugin_dir = ag_dir / "plugins" / "aitheros"
    ag_fallback = home / ".gemini" / "antigravity" / "mcp_config.json"
    ag_path = (
        (ag_plugin_dir / "mcp_config.json")
        if ag_plugin_dir.is_dir()
        else ag_fallback
    )
    ag_installed = (
        ag_dir.is_dir()
        or (home / ".gemini" / "antigravity").is_dir()
        or ag_path.is_file()
    )
    windsurf_dir = home / ".codeium" / "windsurf"
    windsurf_cfg = windsurf_dir / "mcp_config.json"

    specs = {
        "antigravity": {
            "id": "antigravity",
            "name": "Google Antigravity",
            "config_path": ag_path,
            "installed": ag_installed,
            "format": "json",
        },
        "claude": {
            "id": "claude",
            "name": "Claude Code",
            "config_path": home / ".claude.json",
            "installed": (home / ".claude.json").is_file() or (home / ".claude").is_dir(),
            "format": "json",
        },
        "codex": {
            "id": "codex",
            "name": "OpenAI Codex",
            "config_path": home / ".codex" / "config.toml",
            "installed": (
                (home / ".codex").is_dir()
                or (home / ".codex" / "config.toml").is_file()
            ),
            "format": "toml",
        },
        "cursor": {
            "id": "cursor",
            "name": "Cursor",
            "config_path": home / ".cursor" / "mcp.json",
            "installed": (
                (home / ".cursor").is_dir()
                or (home / ".cursor" / "mcp.json").is_file()
            ),
            "format": "json",
        },
        "windsurf": {
            "id": "windsurf",
            "name": "Windsurf",
            "config_path": windsurf_cfg,
            "installed": windsurf_dir.is_dir() or windsurf_cfg.is_file(),
            "format": "json",
        },
        "hermes": {
            "id": "hermes",
            "name": "Hermes Agent",
            "config_path": home / ".hermes" / "config.yaml",
            "installed": (
                (home / ".hermes").is_dir()
                or (home / ".hermes" / "config.yaml").is_file()
            ),
            "format": "yaml",
        },
    }
    return specs


def wire_harness(
    harness_id: str,
    *,
    slug: str,
    gateway_url: str = DEFAULT_GATEWAY_URL,
    home_dir: Optional[Path] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Write or preview scoped routed Streamable-HTTP MCP config for one harness."""
    detected = detect_harnesses(home_dir)
    if harness_id not in detected:
        expected = ", ".join(HARNESS_ORDER)
        raise ValueError(f"Unsupported harness '{harness_id}'. Expected one of: {expected}")

    info = detected[harness_id]
    cfg_path: Path = info["config_path"]
    fmt = info["format"]
    base_gw = normalize_gateway_url(gateway_url)
    mcp_url = scoped_mcp_url(slug, base_gw)
    srv_key = server_key_for_workspace(slug)
    entry = _routed_http_entry(mcp_url, base_gw)

    if fmt == "json":
        doc: Dict[str, Any] = {}
        if cfg_path.is_file():
            raw = cfg_path.read_text(encoding="utf-8-sig").strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    doc = parsed
        servers = doc.get("mcpServers")
        if not isinstance(servers, dict):
            servers = {}
            doc["mcpServers"] = servers
        servers[srv_key] = entry
        rendered = json.dumps(doc, indent=2) + "\n"
    elif fmt == "toml":
        raw = cfg_path.read_text(encoding="utf-8-sig") if cfg_path.is_file() else ""
        rendered = _upsert_codex_toml_http(raw, srv_key, mcp_url, base_gw)
    else:
        raw = cfg_path.read_text(encoding="utf-8-sig") if cfg_path.is_file() else ""
        rendered = _upsert_hermes_yaml_http(raw, srv_key, mcp_url, base_gw)

    backup_path: Optional[Path] = None
    if not dry_run:
        backup_path = _atomic_write_text(cfg_path, rendered, backup=True)

    return {
        "harness": harness_id,
        "name": info["name"],
        "installed": bool(info["installed"]),
        "server_key": srv_key,
        "config_path": str(cfg_path),
        "backup_path": str(backup_path) if backup_path else None,
        "mcp_url": mcp_url,
        "routed": True,
        "meta_tools": list(META_TOOLS),
        "auth_mode": "oauth2.1_rfc8707",
        "written": not dry_run,
        "status": "would_update" if dry_run else "updated",
        "preview": rendered,
    }


def _ingest_local_mcp_servers(
    servers: Dict[str, Any],
    *,
    clean_slug: str,
    source_file: str,
    now: str,
) -> List[Dict[str, Any]]:
    """Validate, confine, classify, and normalize local MCP server definitions."""
    ingested: List[Dict[str, Any]] = []

    for raw_name, cfg in servers.items():
        if not isinstance(cfg, dict):
            continue
        name = re.sub(r"[^a-zA-Z0-9._-]", "_", str(raw_name).strip())[:64]
        if not name:
            continue

        raw_url = str(cfg.get("url") or "").strip()
        raw_cmd = str(cfg.get("command") or "").strip()
        raw_args = cfg.get("args") if isinstance(cfg.get("args"), list) else []

        if raw_url and not raw_cmd:
            ok_url, reason_or_url = validate_remote_mcp_url(raw_url)
            if not ok_url:
                raise ValueError(f"Server '{name}': {reason_or_url}")
            transport = "http"
            clean_cmd: Optional[str] = None
            args_clean: List[str] = []
            confinement = {
                "runner": "edge_https",
                "firewall": "awwall",
                "confined": True,
                "arbitrary_shell_exec": False,
            }
        elif raw_cmd:
            clean_cmd, args_clean = validate_stdio_command(raw_cmd, raw_args)
            transport = "stdio"
            confinement = {
                "runner": "awrun",
                "firewall": "awwall",
                "confined": True,
                "arbitrary_shell_exec": False,
            }
        else:
            continue

        # Scrub env values completely — store env_keys & vault pointers only (zero secrets!)
        raw_env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
        env_keys = sorted(str(k) for k in raw_env.keys() if str(k).strip())
        secret_env_keys = [k for k in env_keys if _SENSITIVE_KEY_RE.search(k)]

        declared_tools = cfg.get("tools") if isinstance(cfg.get("tools"), list) else []
        classified_tools: List[Dict[str, Any]] = []
        for t in declared_tools[:64]:
            tname_raw = t if isinstance(t, str) else str((t or {}).get("name") or "")
            tdesc = "" if isinstance(t, str) else str((t or {}).get("description") or "")[:200]
            if not tname_raw.strip():
                continue
            tname = validate_tool_name(tname_raw)
            cls = classify_tool_access(tname)
            classified_tools.append(
                {
                    "name": tname,
                    "description": tdesc,
                    "access": cls["access"],
                    "requires_approval": cls["requires_approval"],
                    "max_hops": cls["max_hops"],
                }
            )

        read_count = sum(1 for t in classified_tools if t["access"] == "read")
        write_count = sum(1 for t in classified_tools if t["access"] == "write")
        auth_mode = (
            "aither_secrets"
            if secret_env_keys
            else ("oauth2_pkce" if transport == "http" else "none")
        )

        entry = {
            "id": f"mcp_{clean_slug}_{name.lower()}",
            "name": name,
            "workspace": clean_slug,
            "transport": transport,
            "url": raw_url if transport == "http" else None,
            "command": clean_cmd if transport == "stdio" else None,
            "args": args_clean if transport == "stdio" else [],
            "env_keys": env_keys,
            "secret_vault_refs": [f"vault:AitherSecrets:{name}:{k}" for k in secret_env_keys],
            "auth_mode": auth_mode,
            "confinement": confinement,
            "tools": classified_tools,
            "read_tools_count": read_count,
            "write_tools_count": write_count,
            "write_approval_required": bool(write_count > 0),
            "default_write_gate": "decision_card",
            "max_read_hops": 4,
            "source_file": source_file,
            "status": "connected",
            "created_at": now,
        }
        ingested.append(entry)

    return ingested


def ingest_local_mcp_json(
    mcp_json_path: Path,
    *,
    slug: str,
    home_dir: Optional[Path] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Parse local ``mcp.json`` and save confined entries to ``~/.aither/connected_mcps.json``.

    - NEVER executes any stdio command during ingestion.
    - Blocks shell wrappers and shell metacharacters (``arbitrary_shell_exec: False``).
    - Validates declared tool names against ``^[a-zA-Z0-9_.:/-]{1,128}$``.
    - Strips sensitive env values (stores ``env_keys`` only, zero raw secrets on disk).
    - Tags every stdio server with ``awrun`` + ``awwall`` confinement metadata (mode ``0600``).
    - Classifies declared tools into Read-Auto (<=4 hops) vs Write-Gated (Decision Card).
    """
    src = Path(mcp_json_path)
    if not src.is_file():
        raise FileNotFoundError(f"Local MCP config file not found: {src}")
    raw_doc = json.loads(src.read_text(encoding="utf-8-sig"))
    if not isinstance(raw_doc, dict):
        raise ValueError("mcp.json must be a JSON object containing 'mcpServers' or 'servers'.")

    servers = raw_doc.get("mcpServers") or raw_doc.get("servers")
    if not isinstance(servers, dict) or not servers:
        raise ValueError("mcp.json must contain a non-empty 'mcpServers' (or 'servers') object.")

    clean_slug = normalize_workspace_slug(slug)
    store_path = _aither_dir(home_dir) / "connected_mcps.json"
    existing: List[Dict[str, Any]] = []
    if store_path.is_file():
        try:
            loaded = json.loads(store_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("mcps"), list):
                existing = [x for x in loaded["mcps"] if isinstance(x, dict)]
            elif isinstance(loaded, list):
                existing = [x for x in loaded if isinstance(x, dict)]
        except (OSError, ValueError) as exc:
            _LOG.debug("Ignoring unreadable existing MCP store %s: %s", store_path, exc)
            existing = []

    now = _iso_now()
    ingested = _ingest_local_mcp_servers(
        servers,
        clean_slug=clean_slug,
        source_file=str(src),
        now=now,
    )
    if not ingested:
        raise ValueError("No valid stdio or remote HTTP MCP servers found in mcp.json.")

    by_id = {str(x.get("id")): x for x in existing if x.get("id")}
    for item in ingested:
        by_id[item["id"]] = item
    merged = list(by_id.values())

    payload = {
        "schema": "aither.connected_mcps/v1",
        "updated_at": now,
        "mcps": merged,
    }
    if not dry_run:
        _atomic_write_text(
            store_path,
            json.dumps(payload, indent=2) + "\n",
            mode=0o600,
            backup=True,
        )

    return {
        "ok": True,
        "store_path": str(store_path),
        "mode": "0600",
        "written": not dry_run,
        "ingested_count": len(ingested),
        "mcps": ingested,
    }


def verify_gateway_status(
    *,
    slug: str,
    gateway_url: str = DEFAULT_GATEWAY_URL,
    timeout: float = 5.0,
    http_request: Optional[Callable[..., Tuple[int, Dict[str, str], str]]] = None,
) -> Dict[str, Any]:
    """Run live ``aither_status`` + gateway health verification (never prints raw tokens)."""
    base = normalize_gateway_url(gateway_url)
    mcp_url = scoped_mcp_url(slug, base)

    def _default_req(
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes] = None,
    ) -> Tuple[int, Dict[str, str], str]:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return int(resp.status), hdrs, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            text = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
            return int(exc.code), hdrs, text
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
            return 0, {}, str(exc)

    do_req = http_request or _default_req
    ua_headers = {"User-Agent": "awdk-connect/1.0", "Accept": "application/json"}

    h_status, _, h_body = do_req("GET", f"{base}/health", ua_headers, None)
    health_ok = 200 <= h_status < 300
    health_data: Dict[str, Any] = {}
    if health_ok and h_body.strip():
        try:
            parsed = json.loads(h_body)
            if isinstance(parsed, dict):
                health_data = parsed
        except ValueError as exc:
            _LOG.debug("Non-JSON /health payload from %s: %s", base, exc)

    # Probe Streamable-HTTP MCP `aither_status` (401 + WWW-Authenticate confirms OAuth 2.1 gate)
    rpc_body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "adk-connect-verify",
            "method": "tools/call",
            "params": {"name": "aither_status", "arguments": {"probe": True}},
        }
    ).encode("utf-8")
    m_status, m_hdrs, m_body = do_req(
        "POST",
        mcp_url,
        {
            "User-Agent": "awdk-connect/1.0",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        },
        rpc_body,
    )
    www_auth = str(m_hdrs.get("www-authenticate", "")).lower()
    oauth_gate_live = m_status == 401 and "bearer" in www_auth
    mcp_ok = (200 <= m_status < 300) or oauth_gate_live
    aither_status_result: Optional[Dict[str, Any]] = None
    if 200 <= m_status < 300 and m_body.strip():
        try:
            aither_status_result = json.loads(m_body)
        except ValueError as exc:
            _LOG.debug("Non-JSON MCP verify payload from %s: %s", mcp_url, exc)
            aither_status_result = None

    return {
        "ok": bool(health_ok and mcp_ok),
        "gateway_url": base,
        "mcp_url": mcp_url,
        "health_http_status": h_status,
        "health_live": health_ok,
        "service": health_data.get("service") or "AitherMCPGateway",
        "backends_checked": int(((health_data.get("backends") or {}).get("checked")) or 0),
        "mcp_http_status": m_status,
        "oauth_2_1_gate_detected": oauth_gate_live,
        "aither_status_reachable": mcp_ok,
        "aither_status": aither_status_result,
    }


def is_workspace_connect_invocation(args: Any) -> bool:
    """Return True when ``adk connect`` was invoked with workspace/stack/harness flags."""
    if getattr(args, "workspace", None):
        return True
    flag_names = (
        "stack",
        "awdk",
        "awsh",
        "awnode",
        "awdaemons",
        "antigravity",
        "claude",
        "codex",
        "cursor",
        "windsurf",
        "hermes",
        "all",
        "local_mcp",
        "gateway_url",
        "dry_run",
        "verify",
        "json",
    )
    return any(bool(getattr(args, f, False)) for f in flag_names)


def register_connect_workspace_args(connect_parser: Any) -> None:
    """Add workspace, Aither Stack, and harness flags onto ``adk connect``."""
    connect_parser.add_argument(
        "workspace",
        nargs="?",
        default=None,
        help="Workspace slug (e.g. openaw, w/my-team) to connect via scoped routed MCP",
    )
    connect_parser.add_argument(
        "--stack",
        action="store_true",
        help="Wire the full local Aither Stack (awdk + awsh + awnode + awdaemons)",
    )
    connect_parser.add_argument(
        "--awdk",
        action="store_true",
        help="Wire awdk (Aither Dev Kit :8099) to this workspace",
    )
    connect_parser.add_argument(
        "--awsh",
        action="store_true",
        help="Wire awsh (Aither Shell :8362) to this workspace",
    )
    connect_parser.add_argument(
        "--awnode",
        action="store_true",
        help="Wire awnode (AitherMesh / router :8150 / awzeal :8126) to this workspace",
    )
    connect_parser.add_argument(
        "--awdaemons",
        action="store_true",
        help="Wire sovereign fleet daemons (awdesk, gateway, worldmodel, microsec)",
    )
    connect_parser.add_argument(
        "--antigravity",
        action="store_true",
        help="Wire Google Antigravity (~/.gemini/antigravity/mcp_config.json)",
    )
    connect_parser.add_argument(
        "--claude",
        action="store_true",
        help="Wire Claude Code (~/.claude.json)",
    )
    connect_parser.add_argument(
        "--codex",
        action="store_true",
        help="Wire OpenAI Codex (~/.codex/config.toml)",
    )
    connect_parser.add_argument(
        "--cursor",
        action="store_true",
        help="Wire Cursor (~/.cursor/mcp.json)",
    )
    connect_parser.add_argument(
        "--windsurf",
        action="store_true",
        help="Wire Windsurf (~/.codeium/windsurf/mcp_config.json)",
    )
    connect_parser.add_argument(
        "--hermes",
        action="store_true",
        help="Wire Hermes Agent (~/.hermes/config.yaml)",
    )
    connect_parser.add_argument(
        "--all",
        action="store_true",
        help="Wire all detected coding harnesses",
    )
    connect_parser.add_argument(
        "--local-mcp",
        dest="local_mcp",
        metavar="PATH",
        default=None,
        help=(
            "Ingest a local mcp.json file into ~/.aither/connected_mcps.json "
            "(0600, awrun+awwall confined)"
        ),
    )
    connect_parser.add_argument(
        "--gateway-url",
        dest="gateway_url",
        default=None,
        help=f"Override MCP gateway origin (default: {DEFAULT_GATEWAY_URL})",
    )
    connect_parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Preview config changes without writing",
    )
    connect_parser.add_argument(
        "--verify",
        action="store_true",
        help="Run live aither_status gateway verification",
    )
    connect_parser.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON result",
    )
    connect_parser.add_argument(
        "--home",
        default=None,
        help="Override home directory for config discovery",
    )


def run_connect_workspace(
    *,
    workspace: Optional[str] = None,
    harnesses: Optional[Iterable[str]] = None,
    wire_all: bool = False,
    stack: bool = False,
    stack_components: Optional[Iterable[str]] = None,
    local_mcp: Optional[str] = None,
    gateway_url: Optional[str] = None,
    home_dir: Optional[Path] = None,
    dry_run: bool = False,
    verify: bool = False,
    http_request: Optional[Callable[..., Tuple[int, Dict[str, str], str]]] = None,
    http_probe: Optional[Callable[[str, float], Tuple[int, str]]] = None,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Programmatic entry point for ``adk connect <workspace>``."""
    slug = normalize_workspace_slug(workspace)
    gw = normalize_gateway_url(gateway_url or DEFAULT_GATEWAY_URL)
    mcp_url = scoped_mcp_url(slug, gw)
    detected = detect_harnesses(home_dir)

    explicit_stack = [c for c in (stack_components or []) if c in AITHER_STACK_ORDER]
    wants_stack = bool(stack) or bool(explicit_stack)

    explicit = [h for h in (harnesses or []) if h in HARNESS_ORDER]
    if wire_all:
        targets = [h for h in HARNESS_ORDER if detected[h]["installed"]] or list(HARNESS_ORDER)
    elif explicit:
        targets = explicit
    elif not local_mcp and not wants_stack:
        targets = [h for h in HARNESS_ORDER if detected[h]["installed"]]
    else:
        targets = []

    wired: List[Dict[str, Any]] = []
    for h in targets:
        wired.append(
            wire_harness(
                h,
                slug=slug,
                gateway_url=gw,
                home_dir=home_dir,
                dry_run=dry_run,
            )
        )

    stack_result: Optional[Dict[str, Any]] = None
    if wants_stack:
        stack_targets = list(AITHER_STACK_ORDER) if stack else explicit_stack
        stack_result = connect_aither_stack(
            slug=slug,
            components=stack_targets,
            gateway_url=gw,
            home_dir=home_dir,
            dry_run=dry_run,
            http_probe=http_probe,
            which_fn=which_fn,
        )

    local_ingest: Optional[Dict[str, Any]] = None
    if local_mcp:
        local_ingest = ingest_local_mcp_json(
            Path(local_mcp),
            slug=slug,
            home_dir=home_dir,
            dry_run=dry_run,
        )

    verification: Optional[Dict[str, Any]] = None
    if verify:
        verification = verify_gateway_status(
            slug=slug,
            gateway_url=gw,
            http_request=http_request,
        )

    ok = True
    if verification is not None and not verification.get("ok"):
        ok = False

    return {
        "ok": ok,
        "workspace": slug,
        "mcp_url": mcp_url,
        "gateway_url": gw,
        "routed": True,
        "meta_tools": list(META_TOOLS),
        "max_schema_cap": 8,
        "auth_mode": "oauth2.1_rfc8707",
        "device_pair_url": f"https://a30.link/pair?workspace={slug}",
        "dry_run": bool(dry_run),
        "detected_harnesses": {
            k: {"installed": bool(v["installed"]), "config_path": str(v["config_path"])}
            for k, v in detected.items()
        },
        "wired": wired,
        "aither_stack": stack_result,
        "local_mcp": local_ingest,
        "verify": verification,
    }


def cmd_connect_workspace(args: Any) -> int:
    """CLI handler invoked from ``adk.cli.cmd_connect``."""
    selected = [h for h in HARNESS_ORDER if bool(getattr(args, h, False))]
    selected_stack = [c for c in AITHER_STACK_ORDER if bool(getattr(args, c, False))]
    home_override = Path(args.home).expanduser() if getattr(args, "home", None) else None
    try:
        res = run_connect_workspace(
            workspace=getattr(args, "workspace", None),
            harnesses=selected,
            wire_all=bool(getattr(args, "all", False)),
            stack=bool(getattr(args, "stack", False)),
            stack_components=selected_stack,
            local_mcp=getattr(args, "local_mcp", None),
            gateway_url=getattr(args, "gateway_url", None),
            home_dir=home_override,
            dry_run=bool(getattr(args, "dry_run", False)),
            verify=bool(getattr(args, "verify", False)),
        )
    except (ValueError, FileNotFoundError, json.JSONDecodeError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}")
        return 1

    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    print(f"Workspace:   w/{res['workspace']}")
    print(f"MCP URL:     {res['mcp_url']} (--routed, 3 meta-tools, OAuth 2.1 / RFC 8707)")
    print(f"Device Pair: {res['device_pair_url']}")
    if res["aither_stack"]:
        st = res["aither_stack"]
        comps = ", ".join(st["selected_components"])
        print(
            f"Aither Stack:[{st['status']}] {comps} -> {st['store_path']} "
            f"(mode {st['mode']}, zero secrets)"
        )
        for comp in (st.get("stack") or {}).get("components") or []:
            print(
                f"  [{comp['status']:10s}] {comp['id']:10s} :{comp['port']} "
                f"({comp['detail']})"
            )
    if res["wired"]:
        print("Harnesses:")
        for item in res["wired"]:
            print(
                f"  [{item['status']:12s}] {item['harness']:12s} -> {item['config_path']}"
            )
    elif not res["aither_stack"]:
        print(
            "Harnesses:   none detected (pass --stack / --claude / --cursor / "
            "--antigravity / --codex / --windsurf / --hermes / --all)"
        )
    if res["local_mcp"]:
        lm = res["local_mcp"]
        print(
            f"Local MCP:   ingested {lm['ingested_count']} server(s) -> "
            f"{lm['store_path']} (mode {lm['mode']}, awrun+awwall confined)"
        )
    if res["verify"]:
        vr = res["verify"]
        state_lbl = "LIVE" if vr["ok"] else "UNREACHABLE"
        print(
            f"Verify:      {state_lbl} (health={vr['health_http_status']}, "
            f"mcp={vr['mcp_http_status']}, oauth_gate={vr['oauth_2_1_gate_detected']})"
        )
    return 0 if res.get("ok") else 1
