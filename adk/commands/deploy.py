"""``adk deploy --workspace <slug>`` & ``adk deploy status --workspace <slug>`` CLI.

Provisions and reconciles openAW workspace workforce agents (14-agent roster)
across local twins (``awdk`` :8099 + ``awsh`` :8362), managed cloud twins, and
hybrid burst execution modes, persisting zero-secret subscriptions into
``~/.aither/mesh_bridges.json`` (mode ``0o600``) so ``OpenAWFleetBridge``
automatically tracks and heartbeats deployed workspace agents.

Security invariants (fail closed):
- Strict HTTPS-only + anti-SSRF origin validation (loopback HTTP allowed only
  for local development/tests) via ``validate_openaw_origin``.
- No-redirect transport (``adk.mesh_trusts._NoRedirectHandler``) via
  ``openaw_request_json`` so Bearer credentials can never leak across origins.
- Bearer token resolved exclusively from ``OPENAW_TOKEN`` /
  ``~/.aither/auth.json`` / ``~/.aither/session-bearer`` — never passed on CLI
  argv, never printed, and never persisted to ``mesh_bridges.json``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from adk.mesh_trusts import (
    DEFAULT_OPENAW_BASE_URL,
    HttpTransport,
    MeshAPIError,
    MeshAuthError,
    MeshValidationError,
    RedirectBlockedError,
)
from adk.openaw_a2a_bridge import (
    DEFAULT_TIMEOUT_S,
    _scrub_secret,
    bridge_store_path,
    load_mesh_bridges,
    openaw_request_json,
    resolve_openaw_bearer,
    validate_openaw_origin,
)
from adk.openaw_fleet_bridge import (
    GpuProbeFn,
    LocalHttpTransport,
    enroll_workspace_fleet_bridge,
    probe_local_readiness,
    validate_workspace_slug,
)

VALID_EXECUTION_MODES: Tuple[str, ...] = (
    "local_twin",
    "managed_cloud_twin",
    "hybrid_burst",
)
DEFAULT_EXECUTION_MODE = "local_twin"
DEFAULT_PRESET = "starter_3"

WORKFORCE_CORE_12: Tuple[str, ...] = (
    "atlas",
    "lyra",
    "hera",
    "saga",
    "iris",
    "prospero",
    "plutus",
    "demiurge",
    "hydra",
    "vera",
    "athena",
    "prometheus",
)
WORKFORCE_ALL_14: Tuple[str, ...] = WORKFORCE_CORE_12 + ("aither", "themis")

WORKFORCE_PRESETS: Mapping[str, Tuple[str, ...]] = {
    "starter_3": ("atlas", "lyra", "demiurge"),
    "engineering_team": ("demiurge", "hydra", "prometheus", "athena"),
    "growth_studio": ("hera", "saga", "iris", "lyra"),
    "revenue_desk": ("prospero", "plutus", "atlas"),
    "security_infra": ("athena", "prometheus", "hydra"),
    "all_12": WORKFORCE_CORE_12,
    "all_14": WORKFORCE_ALL_14,
}
VALID_PRESETS: Tuple[str, ...] = tuple(WORKFORCE_PRESETS.keys())

_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_SAFE_CONN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,80}$")

_AGENT_DISPLAY_NAMES: Mapping[str, str] = {
    "atlas": "Atlas",
    "lyra": "Lyra",
    "hera": "Hera",
    "saga": "Saga",
    "iris": "Iris",
    "prospero": "Prospero",
    "plutus": "Plutus",
    "demiurge": "Demiurge",
    "hydra": "Hydra",
    "vera": "Vera",
    "athena": "Athena",
    "prometheus": "Prometheus",
    "aither": "Aither",
    "themis": "Themis",
}


# ---------------------------------------------------------------------------
# Strict validators & URL helpers
# ---------------------------------------------------------------------------


def validate_execution_mode(raw_mode: str) -> str:
    """Validate workforce execution mode."""
    mode = str(raw_mode or DEFAULT_EXECUTION_MODE).strip().lower()
    if mode not in VALID_EXECUTION_MODES:
        valid = ", ".join(VALID_EXECUTION_MODES)
        raise MeshValidationError(f"Invalid --mode {raw_mode!r}: expected one of {valid}")
    return mode


def validate_preset(raw_preset: str) -> str:
    """Validate workforce preset name."""
    preset = str(raw_preset or "").strip().lower()
    if preset not in WORKFORCE_PRESETS:
        valid = ", ".join(VALID_PRESETS)
        raise MeshValidationError(f"Invalid --preset {raw_preset!r}: expected one of {valid}")
    return preset


def parse_agent_list(raw_agents: Sequence[str] | str) -> List[str]:
    """Parse and validate a comma-separated string or list of workforce agent IDs."""
    tokens: List[str] = []
    if isinstance(raw_agents, str):
        tokens = [p.strip().lower() for p in raw_agents.split(",") if p.strip()]
    else:
        for item in raw_agents:
            for part in str(item or "").split(","):
                cleaned = part.strip().lower()
                if cleaned:
                    tokens.append(cleaned)

    if not tokens:
        raise MeshValidationError("Provide at least one agent ID in --agents")

    out: List[str] = []
    seen: set[str] = set()
    for tok in tokens:
        if not _AGENT_ID_RE.match(tok):
            raise MeshValidationError(
                f"Invalid agent ID {tok!r}: expected lowercase [a-z0-9_-] (1..32 chars)"
            )
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def agy_url_for_agent(agent_id: str, workspace_slug: str) -> str:
    """Build the workspace-bound AGY workbench URL for ``agent_id``."""
    slug = validate_workspace_slug(workspace_slug)
    aid = str(agent_id or "").strip().lower()
    if not _AGENT_ID_RE.match(aid):
        raise MeshValidationError(f"Invalid agent ID {agent_id!r}")
    if aid == "iris":
        return f"https://eusyra.com/?ws={slug}"
    if aid == "athena":
        return f"https://aitherium.com/microsec?ws={slug}"
    if aid == "aither":
        return f"https://aitherium.com/agy?ws={slug}"
    return f"https://aitherium.com/{aid}?ws={slug}"


def _with_ws_param(url: str, workspace_slug: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if "ws=" in raw:
        return raw
    sep = "&" if "?" in raw else "?"
    return f"{raw}{sep}ws={workspace_slug}"


def _find_local_workspace_bridge(
    origin: str,
    workspace_slug: str,
    *,
    bridges_path: Optional[Path] = None,
    aither_home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    norm = origin.rstrip("/")
    for entry in load_mesh_bridges(path=bridges_path, aither_home=aither_home, env=env):
        if (
            entry.get("origin", "").rstrip("/") == norm
            and entry.get("workspace_slug") == workspace_slug
            and not entry.get("trust_id")
        ):
            return entry
    return None


def _resolve_target_selection(
    *,
    agents: Optional[Sequence[str] | str],
    preset: Optional[str],
) -> Tuple[Optional[str], List[str], bool]:
    """Return ``(preset_name, planned_agent_ids, explicit_agents)``."""
    has_agents = bool(agents and (not isinstance(agents, str) or agents.strip()))
    has_preset = bool(preset and str(preset).strip())
    if has_agents and has_preset:
        raise MeshValidationError("Specify either --agents or --preset, not both")
    if has_agents:
        parsed = parse_agent_list(agents or "")
        return None, parsed, True
    chosen = validate_preset(preset or DEFAULT_PRESET)
    return chosen, list(WORKFORCE_PRESETS[chosen]), False


def _extract_provisioned_agents(
    resp: Mapping[str, Any],
    *,
    workspace_slug: str,
    fallback_ids: Sequence[str],
    fallback_mode: str,
    fallback_host: str,
) -> List[Dict[str, Any]]:
    raw_list = resp.get("provisioned")
    if not isinstance(raw_list, list) or not raw_list:
        raw_list = resp.get("agents")
    rows: List[Dict[str, Any]] = []
    if isinstance(raw_list, list):
        for item in raw_list:
            if isinstance(item, str) and _AGENT_ID_RE.match(item.strip().lower()):
                aid = item.strip().lower()
                rows.append(
                    {
                        "id": aid,
                        "name": _AGENT_DISPLAY_NAMES.get(aid, aid.title()),
                        "enabled": True,
                        "execution_mode": fallback_mode,
                        "target_host": fallback_host,
                        "agy_url": agy_url_for_agent(aid, workspace_slug),
                    }
                )
            elif isinstance(item, dict):
                aid = str(item.get("id") or "").strip().lower()
                if not aid or not _AGENT_ID_RE.match(aid):
                    continue
                if item.get("enabled") is False:
                    continue
                raw_agy = str(item.get("agy_url") or "").strip()
                agy_url = (
                    _with_ws_param(raw_agy, workspace_slug)
                    if raw_agy
                    else agy_url_for_agent(aid, workspace_slug)
                )
                rows.append(
                    {
                        "id": aid,
                        "name": str(
                            item.get("name") or _AGENT_DISPLAY_NAMES.get(aid, aid.title())
                        ),
                        "enabled": True,
                        "execution_mode": str(item.get("execution_mode") or fallback_mode),
                        "target_host": str(item.get("target_host") or fallback_host),
                        "agy_url": agy_url,
                    }
                )
    if rows:
        return rows
    return [
        {
            "id": aid,
            "name": _AGENT_DISPLAY_NAMES.get(aid, aid.title()),
            "enabled": True,
            "execution_mode": fallback_mode,
            "target_host": fallback_host,
            "agy_url": agy_url_for_agent(aid, workspace_slug),
        }
        for aid in fallback_ids
    ]


# ---------------------------------------------------------------------------
# Core operations: deploy_workspace & workspace_deploy_status
# ---------------------------------------------------------------------------


def deploy_workspace(
    workspace: str,
    *,
    agents: Optional[Sequence[str] | str] = None,
    preset: Optional[str] = None,
    mode: str = DEFAULT_EXECUTION_MODE,
    openaw_url: str = DEFAULT_OPENAW_BASE_URL,
    connection_id: str = "",
    dry_run: bool = False,
    daemon_url: Optional[str] = None,
    harness_url: Optional[str] = None,
    auth_path: Optional[Path] = None,
    aither_home: Optional[Path] = None,
    bridges_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    transport: Optional[HttpTransport] = None,
    local_transport: Optional[LocalHttpTransport] = None,
    gpu_probe: Optional[GpuProbeFn] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> Dict[str, Any]:
    """Provision openAW workspace agents and register local Fleet Bridge tracking."""
    slug = validate_workspace_slug(workspace)
    norm_origin, _ = validate_openaw_origin(openaw_url, field_name="--openaw-url")
    exec_mode = validate_execution_mode(mode)
    preset_name, planned_ids, explicit_agents = _resolve_target_selection(
        agents=agents,
        preset=preset,
    )

    readiness = probe_local_readiness(
        daemon_url=daemon_url,
        harness_url=harness_url,
        env=env,
        local_transport=local_transport,
        gpu_probe=gpu_probe,
    )
    host_name = str(readiness.get("host_name") or "local-node")

    store_file = bridges_path or bridge_store_path(aither_home=aither_home, env=env)
    existing = _find_local_workspace_bridge(
        norm_origin,
        slug,
        bridges_path=store_file,
        aither_home=aither_home,
        env=env,
    )
    existing_agents = list((existing or {}).get("deployed_agents") or [])
    existing_mode = str((existing or {}).get("execution_mode") or "")
    eff_conn_id = str(connection_id or (existing or {}).get("connection_id") or "").strip()
    if eff_conn_id and not _SAFE_CONN_ID_RE.match(eff_conn_id):
        raise MeshValidationError(f"Invalid connection_id: {eff_conn_id!r}")

    provision_payload: Dict[str, Any] = {
        "execution_mode": exec_mode,
        "target_host": host_name,
        "host_name": host_name,
    }
    if explicit_agents:
        provision_payload["agents"] = list(planned_ids)
    else:
        provision_payload["preset"] = preset_name
    if eff_conn_id:
        provision_payload["connection_id"] = eff_conn_id

    added_agents = [a for a in planned_ids if a not in existing_agents]
    unchanged_agents = [a for a in planned_ids if a in existing_agents]
    planned_rows = [
        {
            "id": aid,
            "name": _AGENT_DISPLAY_NAMES.get(aid, aid.title()),
            "execution_mode": exec_mode,
            "target_host": host_name,
            "agy_url": agy_url_for_agent(aid, slug),
            "action": "add" if aid in added_agents else "keep",
        }
        for aid in planned_ids
    ]

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "origin": norm_origin,
            "workspace_slug": slug,
            "preset": preset_name,
            "execution_mode": exec_mode,
            "previous_mode": existing_mode,
            "host_name": host_name,
            "connection_id": eff_conn_id,
            "planned_agents": planned_ids,
            "added_agents": added_agents,
            "unchanged_agents": unchanged_agents,
            "agents": planned_rows,
            "provision_payload": provision_payload,
            "readiness": readiness,
            "bridges_file": str(store_file),
            "openaw_url": f"{norm_origin}/w/{slug}",
        }

    token = resolve_openaw_bearer(auth_path=auth_path, env=env)
    if not token:
        raise MeshAuthError(
            "Not authenticated for openAW. Run `adk login` or set OPENAW_TOKEN, then retry."
        )

    resp = openaw_request_json(
        "POST",
        norm_origin,
        f"/api/workspaces/{slug}/workforce/provision",
        token=token,
        payload=provision_payload,
        transport=transport,
        timeout=timeout,
    )

    deployed_rows = _extract_provisioned_agents(
        resp,
        workspace_slug=slug,
        fallback_ids=planned_ids,
        fallback_mode=exec_mode,
        fallback_host=host_name,
    )
    merged_ids: List[str] = list(existing_agents)
    for row in deployed_rows:
        aid = str(row.get("id") or "").strip().lower()
        if aid and aid not in merged_ids:
            merged_ids.append(aid)

    resp_conn = str(resp.get("connection_id") or eff_conn_id).strip()
    if resp_conn and not _SAFE_CONN_ID_RE.match(resp_conn):
        resp_conn = eff_conn_id

    saved_bridge = enroll_workspace_fleet_bridge(
        norm_origin,
        slug,
        host_name=host_name,
        harness="awdk",
        deployed_agents=merged_ids,
        execution_mode=exec_mode,
        connection_id=resp_conn,
        bridges_path=store_file,
        aither_home=aither_home,
        env=env,
    )

    return {
        "ok": True,
        "dry_run": False,
        "origin": norm_origin,
        "workspace_slug": slug,
        "preset": preset_name,
        "execution_mode": exec_mode,
        "host_name": host_name,
        "connection_id": resp_conn,
        "agents": deployed_rows,
        "deployed_agents": merged_ids,
        "readiness": readiness,
        "bridge": saved_bridge,
        "bridges_file": str(store_file),
        "openaw_url": f"{norm_origin}/w/{slug}",
    }


def workspace_deploy_status(
    workspace: str,
    *,
    openaw_url: str = DEFAULT_OPENAW_BASE_URL,
    daemon_url: Optional[str] = None,
    harness_url: Optional[str] = None,
    auth_path: Optional[Path] = None,
    aither_home: Optional[Path] = None,
    bridges_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    transport: Optional[HttpTransport] = None,
    local_transport: Optional[LocalHttpTransport] = None,
    gpu_probe: Optional[GpuProbeFn] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> Dict[str, Any]:
    """Fetch openAW workspace workforce state and merge with local ``mesh_bridges.json``."""
    slug = validate_workspace_slug(workspace)
    norm_origin, _ = validate_openaw_origin(openaw_url, field_name="--openaw-url")
    token = resolve_openaw_bearer(auth_path=auth_path, env=env)
    if not token:
        raise MeshAuthError(
            "Not authenticated for openAW. Run `adk login` or set OPENAW_TOKEN, then retry."
        )

    remote = openaw_request_json(
        "GET",
        norm_origin,
        f"/api/workspaces/{slug}/workforce",
        token=token,
        transport=transport,
        timeout=timeout,
    )
    readiness = probe_local_readiness(
        daemon_url=daemon_url,
        harness_url=harness_url,
        env=env,
        local_transport=local_transport,
        gpu_probe=gpu_probe,
    )
    store_file = bridges_path or bridge_store_path(aither_home=aither_home, env=env)
    local_bridge = _find_local_workspace_bridge(
        norm_origin,
        slug,
        bridges_path=store_file,
        aither_home=aither_home,
        env=env,
    )
    local_agents = set((local_bridge or {}).get("deployed_agents") or [])
    local_mode = str((local_bridge or {}).get("execution_mode") or "")
    local_host = str((local_bridge or {}).get("host_name") or readiness.get("host_name") or "")

    remote_agents = remote.get("agents") if isinstance(remote.get("agents"), list) else []
    merged_rows: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()

    for item in remote_agents:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("id") or "").strip().lower()
        if not aid or not _AGENT_ID_RE.match(aid):
            continue
        seen_ids.add(aid)
        enabled = bool(item.get("enabled"))
        r_mode = str(item.get("execution_mode") or DEFAULT_EXECUTION_MODE).strip().lower()
        r_host = str(item.get("target_host") or "").strip()
        in_local = aid in local_agents
        if enabled and in_local:
            parity = "mode_drift" if (local_mode and local_mode != r_mode) else "in_sync"
        elif enabled and not in_local:
            parity = "cloud_only"
        elif not enabled and in_local:
            parity = "local_only"
        else:
            parity = "disabled"

        raw_agy = str(item.get("agy_url") or "").strip()
        agy_url = _with_ws_param(raw_agy, slug) if raw_agy else agy_url_for_agent(aid, slug)
        merged_rows.append(
            {
                "id": aid,
                "name": str(item.get("name") or _AGENT_DISPLAY_NAMES.get(aid, aid.title())),
                "role": str(item.get("role") or ""),
                "department": str(item.get("department") or ""),
                "enabled": enabled,
                "execution_mode": r_mode,
                "local_tracked": in_local,
                "local_mode": local_mode if in_local else "",
                "target_host": r_host,
                "parity": parity,
                "agy_url": agy_url,
            }
        )

    for aid in sorted(local_agents - seen_ids):
        merged_rows.append(
            {
                "id": aid,
                "name": _AGENT_DISPLAY_NAMES.get(aid, aid.title()),
                "role": "",
                "department": "",
                "enabled": False,
                "execution_mode": local_mode or DEFAULT_EXECUTION_MODE,
                "local_tracked": True,
                "local_mode": local_mode,
                "target_host": local_host,
                "parity": "local_only",
                "agy_url": agy_url_for_agent(aid, slug),
            }
        )

    counts = {
        "total_roster": int(remote.get("total_roster") or len(merged_rows)),
        "remote_enabled": sum(1 for r in merged_rows if r["enabled"]),
        "local_tracked": len(local_agents),
        "in_sync": sum(1 for r in merged_rows if r["parity"] == "in_sync"),
        "cloud_only": sum(1 for r in merged_rows if r["parity"] == "cloud_only"),
        "local_only": sum(1 for r in merged_rows if r["parity"] == "local_only"),
        "mode_drift": sum(1 for r in merged_rows if r["parity"] == "mode_drift"),
    }

    return {
        "ok": True,
        "origin": norm_origin,
        "workspace": remote.get("workspace") if isinstance(remote.get("workspace"), dict) else {
            "slug": slug
        },
        "workspace_slug": slug,
        "counts": counts,
        "agents": merged_rows,
        "connections": (
            remote.get("connections") if isinstance(remote.get("connections"), list) else []
        ),
        "local_bridge": local_bridge,
        "readiness": readiness,
        "bridges_file": str(store_file),
        "openaw_url": f"{norm_origin}/w/{slug}",
    }


# ---------------------------------------------------------------------------
# Crisp human-readable output formatters
# ---------------------------------------------------------------------------


def _format_runtime_line(readiness: Mapping[str, Any]) -> str:
    host = str(readiness.get("host_name") or "local-node")
    awdk_s = "ready" if readiness.get("awdk_ready") else "offline"
    awsh_s = "ready" if readiness.get("awsh_ready") else "offline"
    awdk_url = str(readiness.get("awdk_url") or "")
    awsh_url = str(readiness.get("awsh_url") or "")
    gpus = readiness.get("gpus") or []
    gpu_str = str(gpus[0].get("name") or "") if gpus and isinstance(gpus[0], dict) else "CPU"
    return f"{host} | GPU: {gpu_str} | awdk({awdk_url}): {awdk_s} | awsh({awsh_url}): {awsh_s}"


def _print_deploy_result(result: Mapping[str, Any], out: Callable[[str], None]) -> None:
    slug = result["workspace_slug"]
    tag = "[DRY RUN] " if result.get("dry_run") else ""
    out("")
    out(f"  {tag}openAW Workspace Deploy: w/{slug} ({result['origin']}/w/{slug})")
    out(f"  Runtime:  {_format_runtime_line(result.get('readiness') or {})}")
    mode_line = str(result.get("execution_mode") or DEFAULT_EXECUTION_MODE)
    if result.get("preset"):
        mode_line += f" (preset: {result['preset']})"
    out(f"  Mode:     {mode_line}")
    if result.get("dry_run"):
        added = ", ".join(result.get("added_agents") or []) or "(none)"
        kept = ", ".join(result.get("unchanged_agents") or []) or "(none)"
        out(f"  Diff:     +add [{added}] | keep [{kept}] (no writes performed)")
    out("")
    out(f"  {'AGENT':<12} {'NAME':<12} {'MODE':<20} {'AGY WORKBENCH URL'}")
    out(f"  {'-' * 12} {'-' * 12} {'-' * 20} {'-' * 42}")
    for row in result.get("agents") or []:
        out(
            f"  {str(row.get('id') or ''):<12} "
            f"{str(row.get('name') or ''):<12} "
            f"{str(row.get('execution_mode') or ''):<20} "
            f"{str(row.get('agy_url') or '')}"
        )
    out("")
    if not result.get("dry_run"):
        out(f"  Bridge:   {result.get('bridges_file')} (0600, zero secrets)")
        out("")


def _print_status_result(result: Mapping[str, Any], out: Callable[[str], None]) -> None:
    slug = result["workspace_slug"]
    counts = result.get("counts") or {}
    bridge = result.get("local_bridge")
    bridge_state = (
        "enrolled"
        if bridge and bridge.get("enabled") and not bridge.get("killswitched")
        else ("killswitched" if bridge and bridge.get("killswitched") else "not enrolled")
    )
    out("")
    out(f"  openAW Workspace Workforce Status: w/{slug} ({result['origin']}/w/{slug})")
    out(f"  Runtime:  {_format_runtime_line(result.get('readiness') or {})}")
    out(
        f"  Bridge:   {bridge_state} | remote_enabled={counts.get('remote_enabled', 0)}/"
        f"{counts.get('total_roster', 14)} local_tracked={counts.get('local_tracked', 0)} "
        f"in_sync={counts.get('in_sync', 0)} cloud_only={counts.get('cloud_only', 0)} "
        f"local_only={counts.get('local_only', 0)} drift={counts.get('mode_drift', 0)}"
    )
    out("")
    rows = [r for r in (result.get("agents") or []) if r.get("enabled") or r.get("local_tracked")]
    if not rows:
        out("  No agents currently enabled or tracked locally for this workspace.")
        out(f"  Next: run `adk deploy --workspace {slug}` to provision starter_3.")
        out("")
        return
    out(f"  {'AGENT':<12} {'MODE':<20} {'PARITY':<12} {'HOST':<18} {'AGY WORKBENCH URL'}")
    out(f"  {'-' * 12} {'-' * 20} {'-' * 12} {'-' * 18} {'-' * 36}")
    for row in rows:
        out(
            f"  {str(row.get('id') or ''):<12} "
            f"{str(row.get('execution_mode') or ''):<20} "
            f"{str(row.get('parity') or ''):<12} "
            f"{str(row.get('target_host') or '-'):<18} "
            f"{str(row.get('agy_url') or '')}"
        )
    out("")


# ---------------------------------------------------------------------------
# CLI Argument Wiring & Entrypoint
# ---------------------------------------------------------------------------


def add_deploy_workspace_arguments(
    deploy_p: argparse.ArgumentParser,
    deploy_sub: Any,
) -> None:
    """Attach ``adk deploy --workspace`` flags and ``adk deploy status`` subcommand."""
    deploy_p.add_argument(
        "--workspace",
        default=None,
        help="openAW workspace slug (e.g. aitherium-wesyn) to deploy agents into",
    )
    deploy_p.add_argument(
        "--agents",
        default=None,
        help="Comma-separated agent IDs to provision (e.g. atlas,lyra,demiurge)",
    )
    deploy_p.add_argument(
        "--preset",
        choices=list(VALID_PRESETS),
        default=None,
        help=f"Workforce preset (default: {DEFAULT_PRESET} when --agents is omitted)",
    )
    deploy_p.add_argument(
        "--mode",
        choices=list(VALID_EXECUTION_MODES),
        default=DEFAULT_EXECUTION_MODE,
        help=f"Agent execution mode (default: {DEFAULT_EXECUTION_MODE})",
    )
    deploy_p.add_argument(
        "--openaw-url",
        default=DEFAULT_OPENAW_BASE_URL,
        help=f"openAW origin URL (HTTPS-only; default: {DEFAULT_OPENAW_BASE_URL})",
    )
    deploy_p.add_argument(
        "--connection-id",
        default="",
        help="Optional openAW workspace connection ID (wca_...)",
    )
    deploy_p.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview planned workspace deploy diff without writing remotely or locally",
    )
    deploy_p.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output",
    )

    d_status = deploy_sub.add_parser(
        "status",
        help="Show openAW workspace workforce parity vs local ~/.aither/mesh_bridges.json",
    )
    d_status.add_argument(
        "--workspace",
        default=argparse.SUPPRESS,
        help="openAW workspace slug (required)",
    )
    d_status.add_argument(
        "--openaw-url",
        default=argparse.SUPPRESS,
        help=f"openAW origin URL (HTTPS-only; default: {DEFAULT_OPENAW_BASE_URL})",
    )
    d_status.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON output",
    )


def is_workspace_deploy_invocation(args: argparse.Namespace) -> bool:
    """Return True when ``adk deploy`` targets openAW workspace deployment or status."""
    component = getattr(args, "component", None)
    if component == "status":
        return True
    if component is not None:
        return False
    return bool(
        getattr(args, "workspace", None)
        or getattr(args, "agents", None)
        or getattr(args, "preset", None)
    )


def cmd_deploy_workspace(
    args: argparse.Namespace,
    *,
    auth_path: Optional[Path] = None,
    aither_home: Optional[Path] = None,
    bridges_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    transport: Optional[HttpTransport] = None,
    local_transport: Optional[LocalHttpTransport] = None,
    gpu_probe: Optional[GpuProbeFn] = None,
    out: Callable[[str], None] = print,
    err: Optional[Callable[[str], None]] = None,
) -> int:
    """Execute ``adk deploy --workspace <slug>`` or ``adk deploy status --workspace <slug>``."""
    err_out = err or (lambda msg: print(msg, file=sys.stderr))
    as_json = bool(getattr(args, "as_json", False))
    workspace = str(getattr(args, "workspace", None) or "").strip()
    openaw_url = str(getattr(args, "openaw_url", None) or DEFAULT_OPENAW_BASE_URL).strip()
    component = getattr(args, "component", None)

    def _emit_error(code: str, message: str, exit_code: int, *, status: int = 0) -> int:
        safe_msg = _scrub_secret(message)
        if as_json:
            payload: Dict[str, Any] = {"ok": False, "error": code, "message": safe_msg}
            if status:
                payload["status"] = status
            out(json.dumps(payload, indent=2))
        else:
            err_out(f"ERROR ({code}): {safe_msg}")
        return exit_code

    if not workspace:
        return _emit_error(
            "validation_error",
            "--workspace <slug> is required (e.g. `adk deploy --workspace aitherium-wesyn`).",
            2,
        )

    try:
        if component == "status":
            result = workspace_deploy_status(
                workspace,
                openaw_url=openaw_url,
                auth_path=auth_path,
                aither_home=aither_home,
                bridges_path=bridges_path,
                env=env,
                transport=transport,
                local_transport=local_transport,
                gpu_probe=gpu_probe,
            )
            if as_json:
                out(json.dumps(result, indent=2))
            else:
                _print_status_result(result, out)
            return 0

        result = deploy_workspace(
            workspace,
            agents=getattr(args, "agents", None),
            preset=getattr(args, "preset", None),
            mode=str(getattr(args, "mode", DEFAULT_EXECUTION_MODE) or DEFAULT_EXECUTION_MODE),
            openaw_url=openaw_url,
            connection_id=str(getattr(args, "connection_id", "") or ""),
            dry_run=bool(getattr(args, "dry_run", False)),
            auth_path=auth_path,
            aither_home=aither_home,
            bridges_path=bridges_path,
            env=env,
            transport=transport,
            local_transport=local_transport,
            gpu_probe=gpu_probe,
        )
        if as_json:
            out(json.dumps(result, indent=2))
        else:
            _print_deploy_result(result, out)
        return 0
    except MeshValidationError as exc:
        return _emit_error("validation_error", str(exc), 2)
    except RedirectBlockedError as exc:
        return _emit_error("redirect_blocked", str(exc), 2)
    except MeshAuthError as exc:
        return _emit_error("auth_required", str(exc), 1)
    except MeshAPIError as exc:
        hint = exc.message
        if exc.status == 403 and ("plutus" in hint.lower() or "plutus" in exc.code.lower()):
            hint = f"{hint} (Plutus is strictly workspace-owner gated)"
        return _emit_error(exc.code, hint, 1, status=exc.status)


__all__ = [
    "DEFAULT_EXECUTION_MODE",
    "DEFAULT_PRESET",
    "VALID_EXECUTION_MODES",
    "VALID_PRESETS",
    "WORKFORCE_ALL_14",
    "WORKFORCE_CORE_12",
    "WORKFORCE_PRESETS",
    "add_deploy_workspace_arguments",
    "agy_url_for_agent",
    "cmd_deploy_workspace",
    "deploy_workspace",
    "is_workspace_deploy_invocation",
    "parse_agent_list",
    "validate_execution_mode",
    "validate_preset",
    "workspace_deploy_status",
]
