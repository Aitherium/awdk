"""Turnkey Self-Deployable Secure MCP (``adk mcp deploy``).

Composes the shipped Aitherium primitives into a single reproducible deployment
plan (or live local bundle):

- Local MCP server: ``awnode hub`` (preferred) or ``adk mcp node`` / ``adk mcp serve``
- Integrity sealing: ``awseal sign`` / ``awseal verify`` (Ed25519, fail-closed 0/1/2)
- Egress firewall: fail-closed ``awwall`` allowlist scoped to OIDC + exposure + BYOK hosts
- Exposure / tunnel: ``local`` (loopback), ``a30.services``, or ``a30.link`` via ``awtunnel``
- Identity check: RFC 8628 AitherIdentity OIDC readiness (NEVER prints raw secrets)
- Local data mount: read-only data root wired for ``aither-brain-mcp`` / ``graphrag``
- Ready-to-paste client configs: Claude Code (``.mcp.json``), Cursor, ChatGPT, Antigravity
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from adk.byok import byok_status, provider_egress_hosts
from adk.pack_index import resolve_pack

VALID_EXPOSURE_MODES: tuple[str, ...] = ("local", "a30.services", "a30.link")
DEFAULT_DEPLOY_PORT = 8185
DEFAULT_OIDC_ISSUER = "https://idp.aitherium.com"
DEFAULT_DEVICE_AUTH_URL = "https://idp.aitherium.com/identity/auth/device/code"
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9-]+")


def _slugify(raw: str) -> str:
    clean = _SAFE_SLUG_RE.sub("-", (raw or "").strip().lower()).strip("-")
    return clean[:40] or "aither-mcp"


def _detect_primitives() -> dict[str, dict[str, Any]]:
    primitives: dict[str, dict[str, Any]] = {}
    for name in ("awnode", "awseal", "awwall", "awtunnel", "adk"):
        exe = shutil.which(name)
        primitives[name] = {
            "available": bool(exe),
            "path": exe or "",
        }
    return primitives


def _check_oidc_auth(*, home: Path | None = None) -> dict[str, Any]:
    """Check whether a local RFC 8628 OIDC session exists (never emits tokens)."""
    user_home = home or Path.home()
    aither_dir = user_home / ".aither"

    auth_source = ""
    if os.environ.get("AITHER_MCP_KEY", "").strip():
        auth_source = "env:AITHER_MCP_KEY"
    elif os.environ.get("AITHER_API_KEY", "").strip():
        auth_source = "env:AITHER_API_KEY"
    else:
        for fname in ("session-bearer", "auth.json", "portal.token"):
            cand = aither_dir / fname
            if cand.is_file() and cand.stat().st_size > 0:
                auth_source = f"file:~/.aither/{fname}"
                break

    return {
        "protocol": "RFC 8628 Device Authorization Grant + RFC 9728 OAuth Protected Resource",
        "oidc_issuer": DEFAULT_OIDC_ISSUER,
        "device_auth_endpoint": DEFAULT_DEVICE_AUTH_URL,
        "authenticated": bool(auth_source),
        "auth_source": auth_source or "none",
        "fail_closed_unauthenticated_status": 401,
        "login_command": "adk login",
    }


def _resolve_endpoint_and_tunnel(
    *,
    expose: str,
    port: int,
    name: str,
    awtunnel_available: bool,
) -> tuple[str, dict[str, Any]]:
    slug = _slugify(name)
    if expose == "local":
        return (
            f"http://127.0.0.1:{port}/mcp",
            {
                "mode": "local",
                "public": False,
                "bind": f"127.0.0.1:{port}",
                "command": None,
                "binary_available": awtunnel_available,
            },
        )
    if expose == "a30.services":
        hostname = f"{slug}.a30.services"
        return (
            f"https://{hostname}/mcp",
            {
                "mode": "a30.services",
                "public": True,
                "hostname": hostname,
                "command": [
                    "awtunnel",
                    "up",
                    "--port",
                    str(port),
                    "--host",
                    "127.0.0.1",
                    "--protocol",
                    "http",
                    "--name",
                    slug,
                    "--hostname",
                    hostname,
                ],
                "binary_available": awtunnel_available,
            },
        )
    hostname = f"{slug}.a30.link"
    return (
        f"https://{hostname}/mcp",
        {
            "mode": "a30.link",
            "public": True,
            "hostname": hostname,
            "command": [
                "awtunnel",
                "expose",
                "--port",
                str(port),
                "--host",
                "127.0.0.1",
                "--protocol",
                "http",
                "--name",
                slug,
                "--hostname",
                hostname,
            ],
            "binary_available": awtunnel_available,
        },
    )


def _build_awwall_policy(
    *,
    expose: str,
    configured_providers: list[str],
    awwall_available: bool,
) -> dict[str, Any]:
    hosts: list[str] = ["127.0.0.1", "localhost", "idp.aitherium.com"]
    if expose == "a30.services":
        hosts.extend(["bridge.a30.services", "*.a30.services"])
    elif expose == "a30.link":
        hosts.extend(["a30.link", "*.a30.link"])

    for host in provider_egress_hosts(configured_providers):
        if host not in hosts:
            hosts.append(host)

    return {
        "schema": "awwall.policy/v1",
        "default_action": "deny",
        "fail_closed": True,
        "allow_hosts": hosts,
        "commands": [f"awwall allow {h}" for h in hosts],
        "verify_command": "awwall check example.com",
        "binary_available": awwall_available,
    }


def _build_client_configs(*, server_name: str, endpoint_url: str, expose: str) -> dict[str, Any]:
    """Generate ready-to-paste MCP client configs with ZERO raw secrets."""
    oauth_note = (
        "OAuth/RFC 9728 discovery handles bearer auth automatically; "
        "for non-OAuth clients, set AITHER_MCP_TOKEN in your environment."
    )
    streamable_server: dict[str, Any] = {
        "type": "http",
        "url": endpoint_url,
    }
    if expose != "local":
        streamable_server["auth"] = {
            "type": "oauth",
            "oidc_issuer": DEFAULT_OIDC_ISSUER,
        }

    claude_code = {
        "mcpServers": {
            server_name: dict(streamable_server),
        }
    }
    cursor = {
        "mcpServers": {
            server_name: {
                "url": endpoint_url,
                "transport": "streamable-http",
            }
        }
    }
    chatgpt = {
        "name": server_name,
        "mcp_server_url": endpoint_url,
        "transport": "streamable-http",
        "authentication": "oauth" if expose != "local" else "none",
        "oauth_issuer": DEFAULT_OIDC_ISSUER,
    }
    antigravity = {
        "mcpServers": {
            server_name: {
                "serverUrl": endpoint_url,
            }
        }
    }
    return {
        "note": oauth_note,
        "mcp_json": claude_code,
        "claude_code": claude_code,
        "cursor": cursor,
        "chatgpt": chatgpt,
        "antigravity": antigravity,
    }


def build_mcp_deploy_plan(
    *,
    data_dir: str | Path | None = None,
    packs: list[str] | None = None,
    expose: str = "local",
    port: int = DEFAULT_DEPLOY_PORT,
    name: str = "aither-secure-mcp",
    state_dir: str | Path | None = None,
    dry_run: bool = True,
    home: Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Build (and optionally materialize) a turnkey self-deployable Secure MCP plan."""
    expose_mode = (expose or "local").strip().lower()
    if expose_mode not in VALID_EXPOSURE_MODES:
        raise ValueError(
            f"Invalid --expose '{expose}'; choose one of {', '.join(VALID_EXPOSURE_MODES)}"
        )
    if not (1 <= int(port) <= 65535):
        raise ValueError(f"Invalid --port {port}; must be between 1 and 65535")

    user_home = home or Path.home()
    slug = _slugify(name)
    deploy_root = (
        Path(state_dir).expanduser()
        if state_dir
        else (user_home / ".aither" / "mcp-deploy" / slug)
    )

    primitives = _detect_primitives()
    oidc = _check_oidc_auth(home=user_home)
    byok = byok_status(home=user_home)
    configured_providers = [
        p["provider"] for p in byok["providers"] if p["configured"]
    ]

    # Resolve requested packs through the unified aither.pack/v2 index.
    requested_packs = [p.strip() for p in (packs or []) if p and p.strip()]
    resolved_packs: list[dict[str, Any]] = []
    missing_packs: list[str] = []
    for pack_id in requested_packs:
        entry = resolve_pack(pack_id, home=user_home, repo_root=repo_root)
        if entry is None:
            missing_packs.append(pack_id)
        else:
            resolved_packs.append({
                "requested": pack_id,
                "id": entry.id,
                "version": entry.version,
                "namespace": entry.namespace,
                "kind": entry.kind,
                "tool_count": len(entry.tools),
                "source_path": entry.source_path,
            })

    # Local data mount metadata
    data_mount: dict[str, Any]
    if data_dir:
        dpath = Path(data_dir).expanduser()
        resolved_data = str(dpath.resolve()) if dpath.exists() else str(dpath)
        data_mount = {
            "enabled": True,
            "path": resolved_data,
            "exists": dpath.is_dir(),
            "read_only": True,
            "retrieval_pack": "aither-brain-mcp",
        }
    else:
        data_mount = {
            "enabled": False,
            "path": "",
            "exists": False,
            "read_only": True,
            "retrieval_pack": "aither-brain-mcp",
        }

    # Server primitive choice: prefer awnode hub, fall back to adk mcp node / serve
    if primitives["awnode"]["available"]:
        server_cmd = ["awnode", "hub", "serve", "--port", str(port)]
        server_primitive = "awnode hub"
    else:
        server_cmd = ["adk", "mcp", "node", "--mode", "standalone", "--port", str(port)]
        server_primitive = "adk mcp node"

    endpoint_url, tunnel_plan = _resolve_endpoint_and_tunnel(
        expose=expose_mode,
        port=int(port),
        name=slug,
        awtunnel_available=primitives["awtunnel"]["available"],
    )
    awwall_policy = _build_awwall_policy(
        expose=expose_mode,
        configured_providers=configured_providers,
        awwall_available=primitives["awwall"]["available"],
    )
    seal_plan = {
        "subject": slug,
        "target_dir": str(deploy_root),
        "sign_command": ["awseal", "sign", str(deploy_root), "--subject", slug],
        "verify_command": ["awseal", "verify", str(deploy_root)],
        "sealed": False,
        "binary_available": primitives["awseal"]["available"],
    }
    client_configs = _build_client_configs(
        server_name=slug,
        endpoint_url=endpoint_url,
        expose=expose_mode,
    )

    plan: dict[str, Any] = {
        "ok": True,
        "schema": "aither.mcp.deploy/v1",
        "dry_run": bool(dry_run),
        "name": slug,
        "expose": expose_mode,
        "port": int(port),
        "endpoint_url": endpoint_url,
        "deploy_dir": str(deploy_root),
        "primitives": primitives,
        "server": {
            "primitive": server_primitive,
            "command": server_cmd,
            "stdio_fallback": ["adk", "mcp", "serve"],
        },
        "auth": oidc,
        "byok": {
            "configured_providers": configured_providers,
            "byok_starter_ready": byok["byok_starter"]["ready"],
        },
        "data_mount": data_mount,
        "packs": {
            "requested": requested_packs,
            "resolved": resolved_packs,
            "missing": missing_packs,
        },
        "awwall": awwall_policy,
        "awseal": seal_plan,
        "awtunnel": tunnel_plan,
        "mcp_json": client_configs["mcp_json"],
        "client_configs": client_configs,
        "written_files": [],
    }

    if not dry_run:
        written = _materialize_deploy_bundle(deploy_root, plan)
        plan["written_files"] = written
        if primitives["awseal"]["available"]:
            sealed_ok, seal_detail = _run_awseal_sign(deploy_root, slug)
            plan["awseal"]["sealed"] = sealed_ok
            plan["awseal"]["detail"] = seal_detail

    return plan


def _materialize_deploy_bundle(deploy_root: Path, plan: dict[str, Any]) -> list[str]:
    deploy_root.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(deploy_root, 0o700)

    written: list[str] = []
    files = {
        deploy_root / "awwall-policy.json": plan["awwall"],
        deploy_root / ".mcp.json": plan["mcp_json"],
        deploy_root / "deploy-manifest.json": {
            "schema": plan["schema"],
            "name": plan["name"],
            "expose": plan["expose"],
            "port": plan["port"],
            "endpoint_url": plan["endpoint_url"],
            "data_mount": plan["data_mount"],
            "packs": plan["packs"],
            "auth": plan["auth"],
            "server": plan["server"],
            "awtunnel": plan["awtunnel"],
        },
    }
    for path, payload in files.items():
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        if os.name == "posix":
            os.chmod(path, 0o600)
        written.append(str(path))
    return written


def _run_awseal_sign(deploy_root: Path, subject: str) -> tuple[bool, str]:
    exe = shutil.which("awseal")
    if not exe:
        return False, "awseal not installed"
    try:
        proc = subprocess.run(  # noqa: S603
            [exe, "sign", str(deploy_root), "--subject", subject],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if proc.returncode == 0:
        return True, (proc.stdout or "sealed").strip()
    return False, (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()


def format_deploy_plan(plan: dict[str, Any], *, as_json: bool = False) -> str:
    """Format the deploy plan as JSON or concise operator output (never leaks secrets)."""
    if as_json:
        return json.dumps(plan, indent=2)

    mode_tag = "DRY-RUN" if plan["dry_run"] else "DEPLOYED"
    auth_label = (
        f"authenticated ({plan['auth']['auth_source']})"
        if plan["auth"]["authenticated"]
        else "not signed in — run `adk login` (RFC 8628)"
    )
    lines = [
        f"Secure MCP Deploy [{mode_tag}] — {plan['name']}",
        "=" * 64,
        f"  Endpoint:   {plan['endpoint_url']} (expose={plan['expose']}, port={plan['port']})",
        f"  Server:     {' '.join(plan['server']['command'])}",
        f"  Auth:       {auth_label}",
        f"  Egress:     awwall fail-closed ({len(plan['awwall']['allow_hosts'])} allowed host(s))",
        f"  Seal:       {' '.join(plan['awseal']['sign_command'])}",
    ]
    if plan["awtunnel"].get("command"):
        lines.append(f"  Tunnel:     {' '.join(plan['awtunnel']['command'])}")
    if plan["data_mount"]["enabled"]:
        state = "ok" if plan["data_mount"]["exists"] else "missing"
        lines.append(f"  Data Mount: {plan['data_mount']['path']} (read-only, {state})")
    if plan["packs"]["requested"]:
        resolved_ids = [p["id"] for p in plan["packs"]["resolved"]]
        lines.append(f"  Packs:      {', '.join(resolved_ids) or '(none resolved)'}")
        if plan["packs"]["missing"]:
            lines.append(f"  Missing:    {', '.join(plan['packs']['missing'])}")
    if plan["written_files"]:
        lines.append(f"  Written:    {len(plan['written_files'])} file(s) in {plan['deploy_dir']}")
    lines.append("")
    lines.append("Ready-to-paste .mcp.json (Claude Code / Cursor / Antigravity):")
    lines.append(json.dumps(plan["mcp_json"], indent=2))
    return "\n".join(lines)


def cmd_mcp_deploy(args: Any) -> int:
    """CLI handler for ``adk mcp deploy``."""
    raw_packs = getattr(args, "packs", "") or ""
    pack_list = [p.strip() for p in str(raw_packs).split(",") if p.strip()]
    try:
        plan = build_mcp_deploy_plan(
            data_dir=getattr(args, "data", None),
            packs=pack_list,
            expose=getattr(args, "expose", "local") or "local",
            port=int(getattr(args, "port", DEFAULT_DEPLOY_PORT) or DEFAULT_DEPLOY_PORT),
            name=getattr(args, "name", None) or "aither-secure-mcp",
            state_dir=getattr(args, "state_dir", None),
            dry_run=bool(getattr(args, "dry_run", False)),
        )
    except ValueError as exc:
        print(f"adk mcp deploy error: {exc}")
        return 1

    print(format_deploy_plan(plan, as_json=bool(getattr(args, "json_output", False))))
    return 0
