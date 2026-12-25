"""Tools for the OpenCopilot Dev Env Pack (AitherZeal-35B + awdk + awsh TUI + awrouter)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
import urllib.error
import urllib.parse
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
DEFAULT_CLOUD_GATEWAY_URL = "https://mcp.aitherium.com"
OPENCOPILOT_MANIFEST_URL = "https://opencopilot.dev/api/copilot/manifest"
LOCAL_CPU_INFERENCE_PORTS: tuple[int, ...] = (8080, 8090, 8200, 8209, 11434)
LOCAL_CPU_PROBE_PORTS: tuple[int, ...] = (8080, 8090, 8200, 8209, 11434, 8150, 8362)
_VALID_FUSION_PRESETS: tuple[str, ...] = (
    "byok-starter",
    "sovereign",
    "balanced",
    "max",
    "fast",
    "local-cpu",
    "hybrid-deepseek",
    "hybrid-neon",
    "hybrid-deepseek-neon",
    "cloud-byok",
)


def _aither_dir() -> Path:
    raw = os.environ.get("AITHER_HOME", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".aither"


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _is_token_expired(expires_at: Any) -> bool:
    if expires_at is None or expires_at == "":
        return False
    try:
        if isinstance(expires_at, (int, float)):
            return float(expires_at) <= time.time()
        raw = str(expires_at).strip()
        if not raw:
            return False
        if raw.replace(".", "", 1).isdigit():
            return float(raw) <= time.time()
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() <= time.time()
    except (ValueError, TypeError, OSError, OverflowError):
        return False


def _load_config() -> dict[str, Any]:
    return _read_json_dict(_aither_dir() / "config.json")


def _profile_token(prof: dict[str, Any]) -> str | None:
    if _is_token_expired(prof.get("expires_at")):
        return None
    for key in ("access_token", "token", "api_key"):
        val = prof.get(key)
        if isinstance(val, str) and val.strip() and val.strip() != "aither_root_local":
            return val.strip()
    return None


def _load_auth_profile() -> dict[str, Any]:
    data = _read_json_dict(_aither_dir() / "auth.json")
    if not data:
        return {}
    profiles = data.get("profiles")
    if isinstance(profiles, dict):
        active = str(data.get("active_profile") or "").strip()
        ordered: list[str] = []
        if active and active != "local" and active in profiles:
            ordered.append(active)
        for key in profiles:
            if key != "local" and key not in ordered:
                ordered.append(key)
        if "local" in profiles and "local" not in ordered:
            ordered.append("local")

        chosen_key = ""
        chosen: dict[str, Any] | None = None
        for key in ordered:
            prof = profiles.get(key)
            if not isinstance(prof, dict):
                continue
            if chosen is None and key != "local":
                chosen_key, chosen = key, prof
            if _profile_token(prof):
                chosen_key, chosen = key, prof
                break
        if chosen is None and active and isinstance(profiles.get(active), dict):
            chosen_key, chosen = active, profiles[active]
        if chosen is None:
            return {}
        merged = dict(chosen)
        merged.setdefault("active_profile", chosen_key or active)
        if not merged.get("tenant_id") and data.get("active_tenant_id"):
            merged["tenant_id"] = data["active_tenant_id"]
        if _is_token_expired(merged.get("expires_at")):
            for k in ("access_token", "token", "api_key"):
                merged.pop(k, None)
        return merged

    out = dict(data)
    if _is_token_expired(out.get("expires_at")):
        for k in ("access_token", "token", "api_key"):
            out.pop(k, None)
    return out


def _is_explicit_offline() -> bool:
    raw = os.environ.get("AITHER_OFFLINE", "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    shell_yaml = _aither_dir() / "shell.yaml"
    if not os.environ.get("AITHER_MCP_URL", "").strip() and shell_yaml.is_file():
        try:
            for line in shell_yaml.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip().lower()
                if stripped in ("offline: true", "offline: 'true'", 'offline: "true"'):
                    return True
        except OSError:
            pass
    return False


def _resolve_auth_token() -> str | None:
    for var in ("AITHER_ROUTER_KEY", "AITHER_API_KEY", "AITHERIUM_API_KEY", "AITHER_GATEWAY_KEY"):
        val = os.environ.get(var, "").strip()
        if val and val != "aither_root_local":
            return val
    auth = _load_auth_profile()
    tok = _profile_token(auth)
    if tok:
        return tok
    sb_path = _aither_dir() / "session-bearer"
    try:
        if sb_path.is_file():
            val = sb_path.read_text(encoding="utf-8", errors="replace").strip()
            if val and val != "aither_root_local":
                return val
    except OSError:
        pass
    cfg = _load_config()
    for key in ("api_key", "token"):
        val = cfg.get(key)
        if isinstance(val, str) and val.strip() and val.strip() != "aither_root_local":
            return val.strip()
    return None


def _resolve_tenant_and_workspace(
    tenant_id: str | None = None,
    workspace_id: str | None = None,
) -> tuple[str | None, str]:
    auth = _load_auth_profile()
    cfg = _load_config()
    tid = (tenant_id or "").strip()
    if not tid or tid == "tnt_default":
        tid = str(
            os.environ.get("AITHER_TENANT_ID")
            or auth.get("tenant_id")
            or cfg.get("tenant_id")
            or ""
        ).strip()
    wid = (workspace_id or "").strip()
    if not wid or wid == "ws_default":
        wid = str(
            os.environ.get("AITHER_WORKSPACE_ID")
            or auth.get("workspace_id")
            or cfg.get("workspace_id")
            or "ws_default"
        ).strip()
    return (tid or None), (wid or "ws_default")


def _resolve_auth_headers(
    tenant_id: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    tok = _resolve_auth_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    tid, wid = _resolve_tenant_and_workspace(tenant_id, workspace_id)
    if tid:
        headers["X-Aither-Tenant"] = tid
    if wid:
        headers["X-Aither-Workspace"] = wid
    return headers


def _normalize_gateway_root(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    for suffix in ("/v1", "/mcp"):
        if u.endswith(suffix):
            u = u[: -len(suffix)].rstrip("/")
    return u


def _normalize_v1_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if u.endswith("/v1"):
        return u
    if u.endswith("/mcp"):
        u = u[:-4].rstrip("/")
    return f"{u}/v1"


def _is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _cloud_gateway_url() -> str:
    for var in ("AITHER_MCP_URL", "AITHER_CLOUD_ROUTER_URL"):
        val = os.environ.get(var, "").strip()
        if val:
            return _normalize_gateway_root(val)
    auth = _load_auth_profile()
    cfg = _load_config()
    for src in (auth, cfg):
        for key in ("gateway_inference_url", "mcp_url", "api_url"):
            val = str(src.get(key) or "").strip()
            if val and "api.aitherium.com" not in val.lower():
                return _normalize_gateway_root(val)
    return DEFAULT_CLOUD_GATEWAY_URL


def _probe(
    url: str,
    timeout: float = 4.0,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    from adk._router_probe import urlopen_with_scheme_fallback

    req_headers = {"Accept": "application/json", "User-Agent": "opencopilot-awpack/0.1.0"}
    if headers:
        req_headers.update(headers)
    try:
        used_url, status, _raw = urlopen_with_scheme_fallback(
            url,
            headers=req_headers,
            method="GET",
            timeout=timeout,
        )
        return {"url": used_url, "ok": 200 <= status < 300, "status": status}
    except Exception as exc:
        return {"url": url, "ok": False, "status": 0, "error": str(exc)[:140]}


def _probe_local_cpu_port(port: int, timeout: float = 0.5) -> dict[str, Any]:
    res = _probe(f"http://127.0.0.1:{port}/v1/models", timeout=timeout)
    if not res.get("ok") and res.get("status") == 404:
        res = _probe(f"http://127.0.0.1:{port}/health", timeout=timeout)
    return {"port": port, **res}


def opencopilot_dev_status() -> str:
    """Check live health of the OpenCopilot Dev Env Pack: local inference (:8126),
    awrouter Fusion API & live LoRA discovery (:8150), optional remote apex peer
    (AITHER_APEX_URL), awsh TUI daemon (:8362), local CPU inference ports, and
    mcp.aitherium.com. Returns a compact JSON health summary."""
    apex_url = os.environ.get("AITHER_APEX_URL", "").strip().rstrip("/")
    if apex_url:
        apex_timeout = 1.0 if not _is_loopback_url(apex_url) else 2.0
        apex_probe: dict[str, Any] = _probe(f"{apex_url}/health", timeout=apex_timeout)
    else:
        apex_probe = {"configured": False, "ok": False, "status": 0, "url": ""}
    auth_headers = _resolve_auth_headers()
    cfg = _load_config()
    auth = _load_auth_profile()
    cloud_url = _cloud_gateway_url()
    report = {
        "aitherzeal_35b": _probe(f"{DEFAULT_ZEAL_URL}/v1/models"),
        "aitherzeal_loras": _probe(f"{DEFAULT_ZEAL_URL}/lora-adapters"),
        "aitherapex_284b": apex_probe,
        "aither_router_models": _probe(f"{DEFAULT_ROUTER_URL}/v1/models", headers=auth_headers),
        "aither_router_fusion": _probe(f"{DEFAULT_ROUTER_URL}/v1/fusion/presets", headers=auth_headers),
        "awsh_tui_daemon": _probe(f"{DEFAULT_AWSH_URL}/health"),
        "opencopilot_edge": _probe(OPENCOPILOT_MANIFEST_URL),
        "local_cpu_ports": [_probe_local_cpu_port(p, timeout=0.5) for p in LOCAL_CPU_PROBE_PORTS],
        "aitherium_gateway": _probe(f"{cloud_url}/v1/models", timeout=3.0, headers=auth_headers),
        "aither_config": {
            "inference_url": cfg.get("inference_url") or "",
            "inference_model": cfg.get("inference_model") or "",
            "default_backend": cfg.get("default_backend") or "",
            "tenant_id": cfg.get("tenant_id") or "",
            "workspace_id": cfg.get("workspace_id") or "",
        },
        "aither_auth": {
            "has_token": bool(_resolve_auth_token()),
            "active_profile": auth.get("active_profile") or "",
            "tenant_id": auth.get("tenant_id") or "",
            "workspace_id": auth.get("workspace_id") or "",
            "mcp_url": auth.get("mcp_url") or "",
        },
    }
    return json.dumps(report, indent=2)


def _resolve_auto_base_url() -> str:
    for var in ("AWROUTER_URL", "AITHER_ROUTER_URL", "AITHER_MICROSCHEDULER_URL"):
        val = os.environ.get(var, "").strip()
        if val:
            return _normalize_v1_url(val)

    router_probe = _probe(f"{DEFAULT_ROUTER_URL}/health", timeout=0.5)
    if router_probe.get("ok"):
        return _normalize_v1_url(str(router_probe.get("url") or DEFAULT_ROUTER_URL).rsplit("/health", 1)[0])

    cfg = _load_config()
    inf_url = str(cfg.get("inference_url") or "").strip()
    offline = _is_explicit_offline()
    if inf_url and (not offline or _is_loopback_url(inf_url)):
        inf_v1 = _normalize_v1_url(inf_url)
        if _probe(f"{inf_v1}/models", timeout=0.5).get("ok"):
            return inf_v1

    for port in LOCAL_CPU_INFERENCE_PORTS:
        if _probe_local_cpu_port(port, timeout=0.4).get("ok"):
            return f"http://127.0.0.1:{port}/v1"

    if not offline:
        if inf_url and "api.aitherium.com" not in inf_url.lower():
            return _normalize_v1_url(inf_url)
        return f"{_cloud_gateway_url()}/v1"

    return _normalize_v1_url(DEFAULT_ROUTER_URL)


def opencopilot_dev_configure(client: str = "awsh", preset: str = "balanced", router: str = "local") -> str:
    """Return copy-paste configuration wiring a coding harness (`awsh`, `awdk`,
    `claude_code`, `codex`, `cursor`, `openaw_mcp`) into AitherZeal-35B + awrouter
    with the chosen Fusion preset (`byok-starter`, `sovereign`, `balanced`, `max`)."""
    cfg = _load_config()
    auth = _load_auth_profile()
    if router == "aitherium":
        base = f"{_cloud_gateway_url()}/v1"
    elif router in ("auto", "env"):
        base = _resolve_auto_base_url()
    else:
        base = "http://127.0.0.1:8150/v1"

    if preset in ("sovereign", "local-cpu", "local_cpu", "fast"):
        model = str(cfg.get("inference_model") or "").strip() or "aitherzeal-35b"
    elif preset == "byok-starter":
        model = "aither-fusion-byok-starter"
    else:
        model = f"aither-fusion-{preset}"

    if client == "awsh":
        if preset == "byok-starter":
            return "\n".join(
                [
                    "# Launch OpenCopilot zero-GPU BYOK Starter (frontier key + awsh harness)",
                    f'export AWROUTER_URL="{base}"',
                    f'export AITHER_ROUTER_URL="{base}"',
                    'export AITHER_FUSION_PRESET="byok-starter"',
                    'export AITHER_REQUIRE_LOCAL_GPU="0"',
                    f'export AITHER_DEFAULT_MODEL="{model}"',
                    "adk byok status",
                    "adk byok sync --preset byok-starter",
                    "awsh",
                ]
            )
        return "\n".join(
            [
                "# Launch AitherZeal-35B + awsh TUI + OpenCopilot",
                f'export AWROUTER_URL="{base}"',
                f'export AITHER_ROUTER_URL="{base}"',
                f'export AITHER_FUSION_PRESET="{preset}"',
                f'export AITHER_DEFAULT_MODEL="{model}"',
                "adk harness ensure",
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
        raw_mcp = str(auth.get("mcp_url") or cfg.get("mcp_url") or "").strip()
        if raw_mcp and "api.aitherium.com" not in raw_mcp.lower():
            mcp_url = raw_mcp
        elif router == "aitherium" or _resolve_auth_token():
            mcp_url = f"{DEFAULT_CLOUD_GATEWAY_URL}/mcp"
        else:
            mcp_url = "https://opencopilot.dev/mcp"
        return json.dumps({"mcpServers": {"openaw": {"url": mcp_url, "transport": "streamable-http"}}}, indent=2)
    return "\n".join(
        [
            f'export AWROUTER_URL="{base}"',
            f'export AITHER_ROUTER_URL="{base}"',
            f'export AITHER_FUSION_PRESET="{preset}"',
            f'adk fusion run --preset {preset} "Fix the failing tests and verify with pytest"',
        ]
    )


def _candidate_router_roots() -> list[str]:
    roots = [DEFAULT_ROUTER_URL, DEFAULT_AWSH_URL]
    if not _is_explicit_offline():
        roots.append(_cloud_gateway_url())
    out: list[str] = []
    for r in roots:
        clean = (r or "").strip().rstrip("/")
        if clean and clean not in out:
            out.append(clean)
    return out


def opencopilot_dev_preset(preset: str = "balanced", per_task_cap_usd: float = 1.0, workspace_id: str = "ws_default") -> str:
    """Switch the active awrouter Fusion preset on the live local router (:8150)
    or fallback gateway for `workspace_id`. Returns the updated policy JSON."""
    if preset not in _VALID_FUSION_PRESETS:
        return json.dumps(
            {"ok": False, "error": f"Invalid preset '{preset}'; use {'|'.join(_VALID_FUSION_PRESETS)}"}
        )
    from adk._router_probe import urlopen_with_scheme_fallback

    tid, wid = _resolve_tenant_and_workspace(None, workspace_id)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "opencopilot-awpack/0.1.0",
        **_resolve_auth_headers(tid, wid),
    }
    payload_dict: dict[str, Any] = {
        "workspace_id": wid,
        "preset": preset,
        "apply_preset_defaults": True,
        "per_task_cap_usd": float(per_task_cap_usd),
        "max_task_usd": float(per_task_cap_usd),
    }
    if tid:
        payload_dict["tenant_id"] = tid
    body = json.dumps(payload_dict).encode("utf-8")

    last_err = "unreachable"
    for root in _candidate_router_roots():
        try:
            _used, _status, raw = urlopen_with_scheme_fallback(
                f"{root}/v1/fusion/policy",
                data=body,
                headers=headers,
                method="PUT",
                timeout=6.0,
            )
            text = raw.decode("utf-8", errors="replace")
            if 200 <= _status < 300:
                return text
            last_err = f"HTTP {_status}: {text[:200]}"
            if _status in (502, 503):
                continue
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    parsed.setdefault("ok", False)
                    parsed.setdefault("status", _status)
                    return json.dumps(parsed)
            except ValueError:
                pass
            return json.dumps({"ok": False, "error": last_err, "status": _status})
        except urllib.error.HTTPError as exc:
            last_err = str(exc)
            if exc.code in (502, 503):
                continue
            return json.dumps({"ok": False, "error": last_err, "status": exc.code})
        except Exception as exc:
            last_err = str(exc)
            continue
    return json.dumps({"ok": False, "error": last_err})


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

    tid, wid = _resolve_tenant_and_workspace(None, workspace_id)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "opencopilot-awpack/0.1.0",
        **_resolve_auth_headers(tid, wid),
    }
    payload_dict: dict[str, Any] = {
        "task": task.strip(),
        "target": (target or "antigravity").strip(),
        "reason": (reason or "OpenCopilot local agent requested Fairy approval before non-local escalation.").strip(),
        "local_summary": (local_summary or "").strip(),
        "workspace_dir": (workspace_dir or os.getcwd()).strip(),
        "workspace_id": wid,
        "wait": bool(wait),
    }
    if tid:
        payload_dict["tenant_id"] = tid
    body = json.dumps(payload_dict).encode("utf-8")

    last_err = "unreachable"
    for root in _candidate_router_roots():
        try:
            _used, _status, raw = urlopen_with_scheme_fallback(
                f"{root}/v1/fusion/escalate",
                data=body,
                headers=headers,
                method="POST",
                timeout=15.0,
            )
            text = raw.decode("utf-8", errors="replace")
            if 200 <= _status < 300:
                return text
            last_err = f"HTTP {_status}: {text[:200]}"
            if _status in (502, 503):
                continue
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    parsed.setdefault("ok", False)
                    parsed.setdefault("status", _status)
                    return json.dumps(parsed)
            except ValueError:
                pass
            return json.dumps({"ok": False, "error": last_err, "status": _status})
        except urllib.error.HTTPError as exc:
            last_err = str(exc)
            if exc.code in (502, 503):
                continue
            return json.dumps({"ok": False, "error": last_err, "status": exc.code})
        except Exception as exc:
            last_err = str(exc)
            continue
    return json.dumps({"ok": False, "error": last_err})


def opencopilot_dev_bootstrap_plan(os_target: str = "linux", preset: str = "balanced") -> str:
    """Return the exact step-by-step bootstrap commands for the OpenCopilot Dev Env Pack
    (zero-GPU `byok-starter` or local AitherZeal-35B + awdk + awsh TUI) on `os_target`."""
    if preset == "byok-starter":
        steps = [
            "pip install awdk openaw-copilot",
            "adk quickstart --cloud",
            "adk byok status",
            "adk byok sync --preset byok-starter",
            "adk pack install opencopilot-dev && adk pack enable opencopilot-dev",
            "awsh",
        ]
    else:
        steps = [
            "pip install awdk openaw-copilot",
            "adk login",
            "adk pack install opencopilot-dev && adk pack enable opencopilot-dev",
            f"awsettings set opencopilot.preset {preset}",
            "adk harness ensure",
            "awsh",
        ]
    return json.dumps(
        {
            "pack": "opencopilot-dev",
            "preset": preset,
            "require_local_gpu": preset != "byok-starter",
            "os_target": os_target,
            "steps": steps,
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

