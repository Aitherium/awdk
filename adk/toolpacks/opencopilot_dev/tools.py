"""Tools for the OpenCopilot Dev Env Pack (AitherZeal-35B + awdk + awsh TUI + awrouter)."""

from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.request
from typing import Any

DEFAULT_ROUTER_URL = (
    os.environ.get("AWROUTER_URL")
    or os.environ.get("AITHER_ROUTER_URL")
    or os.environ.get("AITHER_MICROSCHEDULER_URL")
    or "https://127.0.0.1:8150"
).rstrip("/")
DEFAULT_AWSH_URL = os.environ.get("AITHER_HARNESS_URL", "http://127.0.0.1:8362").rstrip("/")
DEFAULT_ZEAL_URL = os.environ.get("AITHER_CODER_URL", "http://127.0.0.1:8126").rstrip("/")
OPENCOPILOT_MANIFEST_URL = "https://opencopilot.dev/api/copilot/manifest"


def _probe(url: str, timeout: float = 4.0) -> dict[str, Any]:
    from adk._router_probe import urlopen_with_scheme_fallback

    try:
        used_url, status, _raw = urlopen_with_scheme_fallback(
            url,
            headers={"Accept": "application/json", "User-Agent": "opencopilot-awpack/0.1.0"},
            method="GET",
            timeout=timeout,
        )
        return {"url": used_url, "ok": 200 <= status < 300, "status": status}
    except Exception as exc:
        return {"url": url, "ok": False, "status": 0, "error": str(exc)[:140]}


def opencopilot_dev_status() -> str:
    """Check live health of the OpenCopilot Dev Env Pack: AitherZeal-35B (:8126),
    awrouter Fusion API & live LoRA discovery (:8150), AitherApex-284B (Spark :8131),
    awsh TUI daemon (:8362), and opencopilot.dev. Returns a compact JSON health summary."""
    apex_url = os.environ.get("AITHER_APEX_URL", "http://100.64.0.1:8131").rstrip("/")
    report = {
        "aitherzeal_35b": _probe(f"{DEFAULT_ZEAL_URL}/v1/models"),
        "aitherzeal_loras": _probe(f"{DEFAULT_ZEAL_URL}/lora-adapters"),
        "aitherapex_284b": _probe(f"{apex_url}/health"),
        "aither_router_models": _probe(f"{DEFAULT_ROUTER_URL}/v1/models"),
        "aither_router_fusion": _probe(f"{DEFAULT_ROUTER_URL}/v1/fusion/presets"),
        "awsh_tui_daemon": _probe(f"{DEFAULT_AWSH_URL}/health"),
        "opencopilot_edge": _probe(OPENCOPILOT_MANIFEST_URL),
    }
    return json.dumps(report, indent=2)


def opencopilot_dev_configure(client: str = "awsh", preset: str = "balanced", router: str = "local") -> str:
    """Return copy-paste configuration wiring a coding harness (`awsh`, `awdk`,
    `claude_code`, `codex`, `cursor`, `openaw_mcp`) into AitherZeal-35B + awrouter
    with the chosen Fusion preset (`sovereign`, `balanced`, `max`)."""
    base = "https://api.aitherium.com/v1" if router == "aitherium" else "http://127.0.0.1:8150/v1"
    model = "aitherzeal-35b" if preset == "sovereign" else f"aither-fusion-{preset}"
    if client == "awsh":
        return "\n".join(
            [
                "# Launch AitherZeal-35B + awsh TUI + OpenCopilot",
                f'export AWROUTER_URL="{base}"',
                f'export AITHER_ROUTER_URL="{base}"',
                f'export AITHER_FUSION_PRESET="{preset}"',
                f'export AITHER_DEFAULT_MODEL="{model}"',
                "adk harness up",
                "awsh",
            ]
        )
    if client == "claude_code":
        return "\n".join(
            [
                f'export ANTHROPIC_BASE_URL="{base[:-3] if base.endswith("/v1") else base}"',
                'export ANTHROPIC_AUTH_TOKEN="${AITHER_ROUTER_KEY:-local-sovereign}"',
                f'export ANTHROPIC_MODEL="{model}"',
                "claude",
            ]
        )
    if client == "codex":
        return "\n".join(
            [
                'model_provider = "opencopilot"',
                f'model = "{model}"',
                "[model_providers.opencopilot]",
                f'base_url = "{base}"',
                'env_key = "AITHER_ROUTER_KEY"',
            ]
        )
    if client == "openaw_mcp":
        return json.dumps({"mcpServers": {"openaw": {"url": "https://opencopilot.dev/mcp", "transport": "streamable-http"}}}, indent=2)
    return "\n".join(
        [
            f'export AWROUTER_URL="{base}"',
            f'export AITHER_ROUTER_URL="{base}"',
            f'export AITHER_FUSION_PRESET="{preset}"',
            f'adk solve --fusion --preset {preset} "Fix the failing tests and verify with pytest"',
        ]
    )


def opencopilot_dev_preset(preset: str = "balanced", per_task_cap_usd: float = 1.0, workspace_id: str = "ws_default") -> str:
    """Switch the active awrouter Fusion preset (`sovereign`, `balanced`, or `max`)
    on the live local router (:8150) for `workspace_id`. Returns the updated policy JSON."""
    if preset not in ("sovereign", "balanced", "max"):
        return json.dumps({"ok": False, "error": f"Invalid preset '{preset}'; use sovereign|balanced|max"})
    from adk._router_probe import urlopen_with_scheme_fallback

    body = json.dumps({"workspace_id": workspace_id, "preset": preset, "per_task_cap_usd": float(per_task_cap_usd)}).encode("utf-8")
    try:
        _used, _status, raw = urlopen_with_scheme_fallback(
            f"{DEFAULT_ROUTER_URL}/v1/fusion/policy",
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json", "X-Aither-Workspace": workspace_id},
            method="PUT",
            timeout=6.0,
        )
        return raw.decode("utf-8", errors="replace")
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)})


def opencopilot_dev_escalate(
    task: str,
    target: str = "antigravity",
    reason: str = "",
    local_summary: str = "",
    workspace_dir: str = "",
    workspace_id: str = "ws_default",
    wait: bool = False,
) -> str:
    """Ping the owner via a Fairy Decision Card before escalating a local task to Antigravity or a cloud model."""
    if not (task or "").strip():
        return json.dumps({"ok": False, "error": "task is required"})
    from adk._router_probe import urlopen_with_scheme_fallback

    body = json.dumps({
        "task": task.strip(),
        "target": (target or "antigravity").strip(),
        "reason": (reason or "OpenCopilot local agent requested Fairy approval before non-local escalation.").strip(),
        "local_summary": (local_summary or "").strip(),
        "workspace_dir": (workspace_dir or os.getcwd()).strip(),
        "workspace_id": workspace_id,
        "wait": bool(wait),
    }).encode("utf-8")
    try:
        _used, _status, raw = urlopen_with_scheme_fallback(
            f"{DEFAULT_ROUTER_URL}/v1/fusion/escalate",
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json", "X-Aither-Workspace": workspace_id},
            method="POST",
            timeout=15.0,
        )
        return raw.decode("utf-8", errors="replace")
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)})


def opencopilot_dev_bootstrap_plan(os_target: str = "linux") -> str:
    """Return the exact step-by-step bootstrap commands for the OpenCopilot Dev Env Pack
    (AitherZeal-35B + awdk + awsh TUI + awsettings + AitherZero playbook) on `os_target`."""
    return json.dumps(
        {
            "pack": "opencopilot.dev",
            "os_target": os_target,
            "steps": [
                "pip install awdk openaw-copilot",
                "adk login",
                "adk pack enable opencopilot.dev",
                "awsettings set opencopilot.preset balanced",
                "adk harness up",
                "awsh",
            ],
            "playbook": "Invoke-AitherPlaybook -Name opencopilot-dev",
            "urls": {
                "opencopilot": "https://opencopilot.dev",
                "openaw_project": "https://www.openaw.org/p/opencopilot",
                "aither_router": "https://aitherium.com/router/",
                "github": "https://github.com/Aitherium/opencopilot",
            },
        },
        indent=2,
    )


if __package__:
    from .forge_tools import (
        FORGE_TOOLS,
        opencopilot_forge_build,
        opencopilot_forge_deploy,
        opencopilot_forge_discover,
        opencopilot_switch_forged_model,
        register_forge_tools,
    )
else:
    import importlib.util as _importlib_util
    from pathlib import Path as _Path

    _forge_spec = _importlib_util.spec_from_file_location(
        "opencopilot_dev_forge_tools",
        _Path(__file__).resolve().with_name("forge_tools.py"),
    )
    if _forge_spec is None or _forge_spec.loader is None:
        raise ImportError("Could not load sibling forge_tools.py")
    _forge_mod = _importlib_util.module_from_spec(_forge_spec)
    _forge_spec.loader.exec_module(_forge_mod)
    FORGE_TOOLS = _forge_mod.FORGE_TOOLS
    register_forge_tools = _forge_mod.register_forge_tools
    opencopilot_forge_discover = _forge_mod.opencopilot_forge_discover
    opencopilot_forge_build = _forge_mod.opencopilot_forge_build
    opencopilot_forge_deploy = _forge_mod.opencopilot_forge_deploy
    opencopilot_switch_forged_model = _forge_mod.opencopilot_switch_forged_model

