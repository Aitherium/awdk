"""``adk integrate hermes`` — wire Nous Research's Hermes Agent (v1.0+) into AitherOS.

Configures ``~/.hermes/config.yaml`` using Hermes's verified config schema:
- ``model:`` mapping (NEVER a ``models:`` list, which Hermes silently ignores)
  pointed at local $0 awrouter / ``aitherzeal-35b`` (or explicit ``--base-url``).
- ``mcp_servers.aitheros`` using EITHER HTTP ``url`` + ``headers`` OR stdio
  ``command`` + ``args`` (never both in the same entry).
- Optional sync of portable ``awskills`` into ``~/.hermes/skills/<name>/SKILL.md``
  (agentskills.io folder layout), preserving any Hermes-generated skills unless ``--force``.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_LOCAL_ROUTER_URL = "http://127.0.0.1:8150/v1"
DEFAULT_LOCAL_MODEL = "aitherzeal-35b"
DEFAULT_CLOUD_MCP_URL = "https://mcp.aitherium.com/mcp"
DEFAULT_LOCAL_MCP_URL = "http://127.0.0.1:8182/mcp"

# Ordered probes for local OpenAI-compatible inference endpoints.
LOCAL_INFERENCE_PROBES: Tuple[Tuple[str, str, str], ...] = (
    ("awrouter (MicroScheduler)", "http://127.0.0.1:8150/v1", "aitherzeal-35b"),
    ("AitherZeal-35B (awzeal)", "http://127.0.0.1:8126/v1", "aitherzeal-35b"),
    ("Ollama", "http://127.0.0.1:11434/v1", "qwen3:8b"),
)


@dataclass
class HermesIntegrateResult:
    ok: bool
    hermes_dir: str
    config_path: str
    mode: str
    model_configured: bool
    model_base_url: str = ""
    model_default: str = ""
    mcp_transport: str = ""
    mcp_target: str = ""
    skills_installed: int = 0
    skills_skipped: int = 0
    backup_path: str = ""
    dry_run: bool = False
    warnings: List[str] = field(default_factory=list)
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "hermes_dir": self.hermes_dir,
            "config_path": self.config_path,
            "mode": self.mode,
            "model_configured": self.model_configured,
            "model_base_url": self.model_base_url,
            "model_default": self.model_default,
            "mcp_transport": self.mcp_transport,
            "mcp_target": self.mcp_target,
            "skills_installed": self.skills_installed,
            "skills_skipped": self.skills_skipped,
            "backup_path": self.backup_path,
            "dry_run": self.dry_run,
            "warnings": list(self.warnings),
            "error": self.error,
        }


def _mask_secret(val: str) -> str:
    if not val:
        return ""
    if len(val) <= 8:
        return "***"
    return f"{val[:4]}...{val[-4:]}"


def _load_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    import yaml

    parsed = yaml.safe_load(raw)
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise ValueError(f"{path} must contain a YAML mapping at top level")
    return parsed


def _dump_yaml(data: Dict[str, Any]) -> str:
    import yaml

    return yaml.safe_dump(data, sort_keys=False, default_flow_style=False, allow_unicode=True)


PREFERRED_LOCAL_MODELS: Tuple[str, ...] = (
    "aitherzeal-35b",
    "aitherzeal-35b-v2",
    "aitherzeal-35b-v2-ptq1_0-mote",
    "aitherbits-4b-v2",
    "aitherbits-4b",
)


def _probe_http_ok(url: str, timeout: float = 1.2) -> bool:
    try:
        import httpx
        from adk._tls import tls_verify

        resp = httpx.get(url, timeout=timeout, verify=tls_verify())
        return resp.status_code < 500
    except Exception:
        return False


def _probe_models_ids(url: str, timeout: float = 1.2) -> Optional[List[str]]:
    """Return served model IDs from an OpenAI-compatible ``/models`` URL, or None if unreachable."""
    try:
        import httpx
        from adk._tls import tls_verify

        resp = httpx.get(url, timeout=timeout, verify=tls_verify())
        if resp.status_code >= 500:
            return None
        try:
            body = resp.json()
        except Exception:
            return []
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, list):
            return [str(m.get("id")).strip() for m in data if isinstance(m, dict) and m.get("id")]
        return []
    except Exception:
        return None


def _pick_served_model(served_ids: List[str], fallback: str) -> str:
    if not served_ids:
        return fallback
    by_lower = {mid.lower(): mid for mid in served_ids}
    for pref in PREFERRED_LOCAL_MODELS:
        if pref in by_lower:
            return by_lower[pref]
    return served_ids[0]


def detect_local_inference(
    probe_fn=None,
) -> Tuple[str, str, str]:
    """Return ``(label, base_url, default_model)`` for the best reachable local backend."""
    if probe_fn is not None:
        for label, base_url, default_model in LOCAL_INFERENCE_PROBES:
            if probe_fn(f"{base_url.rstrip('/')}/models"):
                return (label, base_url, default_model)
        return ("awrouter (default)", DEFAULT_LOCAL_ROUTER_URL, DEFAULT_LOCAL_MODEL)

    for label, base_url, default_model in LOCAL_INFERENCE_PROBES:
        ids = _probe_models_ids(f"{base_url.rstrip('/')}/models")
        if ids is not None:
            return (label, base_url, _pick_served_model(ids, default_model))
    return ("awrouter (default)", DEFAULT_LOCAL_ROUTER_URL, DEFAULT_LOCAL_MODEL)


def _load_aither_api_key(explicit_key: str = "", aither_dir: Optional[Path] = None) -> str:
    if explicit_key:
        return explicit_key.strip()
    env_key = os.environ.get("AITHER_API_KEY", "").strip()
    if env_key:
        return env_key
    base = aither_dir or (Path.home() / ".aither")
    for fname, field_name in (("config.json", "api_key"), ("auth.json", "access_token")):
        fpath = base / fname
        if fpath.exists():
            try:
                data = json.loads(fpath.read_text(encoding="utf-8"))
                tok = str(data.get(field_name) or "").strip()
                if tok:
                    return tok
            except Exception:
                pass
    return ""


def _has_skill_folders(path: Path) -> bool:
    if not path.is_dir():
        return False
    try:
        return any((p / "SKILL.md").is_file() for p in path.iterdir() if p.is_dir())
    except OSError:
        return False


def _discover_awskills_dir(explicit: str = "") -> Optional[Path]:
    if explicit:
        p = Path(explicit).expanduser()
        return p if _has_skill_folders(p) else None
    candidates = [
        Path.home() / ".gemini" / "config" / "plugins" / "aitheros" / "skills",
        Path(__file__).resolve().parents[3] / "awskills" / "skills",
        Path.home() / ".aither" / "skills",
    ]
    for c in candidates:
        if _has_skill_folders(c):
            return c
    return None


def sync_awskills_to_hermes(
    skills_src: Path,
    hermes_skills_dir: Path,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> Tuple[int, int]:
    """Copy ``<name>/SKILL.md`` folders into ``~/.hermes/skills/``.

    Preserves existing Hermes-generated skills unless ``force=True``.
    Returns ``(installed_count, skipped_count)``.
    """
    installed = 0
    skipped = 0
    if not skills_src.is_dir():
        return (0, 0)

    for entry in sorted(skills_src.iterdir()):
        if not entry.is_dir():
            continue
        skill_md = entry / "SKILL.md"
        if not skill_md.is_file():
            continue
        dest_dir = hermes_skills_dir / entry.name
        dest_md = dest_dir / "SKILL.md"
        if dest_md.exists() and not force:
            skipped += 1
            continue
        if not dry_run:
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(skill_md, dest_md)
        installed += 1

    return (installed, skipped)


def routed_bridge_args(gateway_url: str = DEFAULT_LOCAL_MCP_URL) -> List[str]:
    """Return standalone ``python -m adk.mcp_routed_bridge`` argv tail (without interpreter)."""
    return ["-m", "adk.mcp_routed_bridge", "--gateway", gateway_url, "--routed"]


def build_hermes_config(
    existing: Dict[str, Any],
    *,
    mode: str,
    configure_model: bool,
    base_url: str,
    model_name: str,
    mcp_transport: str,
    mcp_url: str,
    api_key: str,
    python_bin: str = "",
    bridge_script: Optional[str] = None,
) -> Dict[str, Any]:
    """Pure transform: merge AitherOS model + MCP server into Hermes config dict.

    Enforces Hermes 1.0 schema invariants:
    - Top-level ``model`` is a mapping (never ``models`` list).
    - ``mcp_servers.aitheros`` has EITHER ``url`` (+ optional ``headers``) OR
      ``command`` + ``args``, never both.
    """
    cfg = dict(existing)

    if configure_model:
        model_cfg = dict(cfg.get("model") or {}) if isinstance(cfg.get("model"), dict) else {}
        model_cfg["provider"] = "custom"
        model_cfg["base_url"] = base_url
        model_cfg["api_key"] = api_key if (mode == "cloud" and api_key) else "local"
        model_cfg["default"] = model_name
        cfg["model"] = model_cfg

    mcp_servers = dict(cfg.get("mcp_servers") or {}) if isinstance(cfg.get("mcp_servers"), dict) else {}
    if mcp_transport == "http":
        entry: Dict[str, Any] = {"url": mcp_url}
        if api_key:
            entry["headers"] = {"Authorization": f"Bearer {api_key}"}
        mcp_servers["aitheros"] = entry
    else:
        py = python_bin or sys.executable or "python3"
        target_gateway = mcp_url or (DEFAULT_CLOUD_MCP_URL if mode == "cloud" else DEFAULT_LOCAL_MCP_URL)
        if bridge_script:
            from adk.mcp_setup import routed_bridge_args as _legacy_routed_bridge_args

            args = _legacy_routed_bridge_args(bridge_script, gateway_url=target_gateway, routed=True)
        else:
            args = routed_bridge_args(target_gateway)
        mcp_servers["aitheros"] = {
            "command": py,
            "args": args,
        }
    cfg["mcp_servers"] = mcp_servers
    return cfg


def integrate_hermes(
    *,
    hermes_dir: Optional[Path] = None,
    mode: str = "auto",
    api_key: str = "",
    base_url: str = "",
    model_name: str = "",
    mcp_url: str = "",
    configure_model: bool = True,
    sync_skills: bool = True,
    skills_src: str = "",
    force: bool = False,
    dry_run: bool = False,
    probe_fn=None,
) -> HermesIntegrateResult:
    """Wire Hermes Agent 1.0 into AitherOS local inference, routed MCP, and awskills."""
    target_dir = (hermes_dir or (Path.home() / ".hermes")).expanduser()
    config_path = target_dir / "config.yaml"
    warnings: List[str] = []

    if not target_dir.exists() and not force and not dry_run:
        # Allow creating ~/.hermes cleanly if user passed --force, else guide install.
        # Wait: creating ~/.hermes on fresh install is helpful, but warn if Hermes isn't installed yet.
        warnings.append(
            f"{target_dir} did not exist yet — creating config so Hermes picks it up on first launch."
        )

    existing: Dict[str, Any] = {}
    if config_path.exists():
        try:
            existing = _load_yaml(config_path)
        except Exception as exc:
            return HermesIntegrateResult(
                ok=False,
                hermes_dir=str(target_dir),
                config_path=str(config_path),
                mode=mode,
                model_configured=False,
                dry_run=dry_run,
                error=f"Failed to parse {config_path}: {exc}",
            )

    if "models" in existing and isinstance(existing["models"], list):
        warnings.append(
            "Found top-level `models:` list in config.yaml (Hermes silently ignores lists); "
            "writing canonical `model:` mapping instead."
        )

    existing_mcp = existing.get("mcp_servers") if isinstance(existing.get("mcp_servers"), dict) else {}
    if "aitheros" in existing_mcp and not force:
        warnings.append("mcp_servers.aitheros already exists; pass --force to overwrite it.")

    resolved_key = _load_aither_api_key(api_key)
    check = probe_fn or _probe_http_ok

    # Resolve model backend
    if base_url:
        resolved_base_url = base_url.rstrip("/")
        resolved_model = model_name or DEFAULT_LOCAL_MODEL
    else:
        _, resolved_base_url, detected_model = detect_local_inference(probe_fn=check)
        resolved_model = model_name or detected_model

    # Resolve mode + MCP transport
    local_mcp_up = check(DEFAULT_LOCAL_MCP_URL.replace("/mcp", "/health"))
    resolved_mode = mode or "auto"
    if resolved_mode == "auto":
        if local_mcp_up:
            resolved_mode = "local"
        elif resolved_key:
            resolved_mode = "hybrid"
        else:
            resolved_mode = "local"

    if mcp_url:
        mcp_transport = "http"
        resolved_mcp_url = mcp_url
    elif resolved_mode == "cloud":
        mcp_transport = "http"
        resolved_mcp_url = DEFAULT_CLOUD_MCP_URL
    elif resolved_mode == "hybrid" and not local_mcp_up and resolved_key:
        mcp_transport = "http"
        resolved_mcp_url = DEFAULT_CLOUD_MCP_URL
    else:
        # Primary standalone routed stdio bridge shipped inside awdk:
        # `[python, "-m", "adk.mcp_routed_bridge", "--gateway", resolved_mcp_url, "--routed"]`
        # Always available in pip-installed awdk with zero monorepo path assumptions.
        mcp_transport = "stdio"
        resolved_mcp_url = DEFAULT_LOCAL_MCP_URL

    updated = build_hermes_config(
        existing,
        mode=resolved_mode,
        configure_model=configure_model,
        base_url=resolved_base_url,
        model_name=resolved_model,
        mcp_transport=mcp_transport,
        mcp_url=resolved_mcp_url,
        api_key=resolved_key,
    )

    # Preserve existing aitheros MCP block if already configured and not --force
    if "aitheros" in existing_mcp and not force:
        updated["mcp_servers"]["aitheros"] = existing_mcp["aitheros"]

    backup_path = ""
    if not dry_run:
        target_dir.mkdir(parents=True, exist_ok=True)
        if config_path.exists():
            ts = int(time.time())
            bak = target_dir / f"config.yaml.bak.{ts}"
            shutil.copy2(config_path, bak)
            backup_path = str(bak)
        config_path.write_text(_dump_yaml(updated), encoding="utf-8")

    skills_installed = 0
    skills_skipped = 0
    if sync_skills:
        src_dir = _discover_awskills_dir(skills_src)
        if src_dir:
            skills_installed, skills_skipped = sync_awskills_to_hermes(
                src_dir,
                target_dir / "skills",
                force=force,
                dry_run=dry_run,
            )
        else:
            warnings.append("No local awskills directory found; skipped skill sync.")

    return HermesIntegrateResult(
        ok=True,
        hermes_dir=str(target_dir),
        config_path=str(config_path),
        mode=resolved_mode,
        model_configured=configure_model,
        model_base_url=resolved_base_url if configure_model else "",
        model_default=resolved_model if configure_model else "",
        mcp_transport=mcp_transport,
        mcp_target=resolved_mcp_url,
        skills_installed=skills_installed,
        skills_skipped=skills_skipped,
        backup_path=backup_path,
        dry_run=dry_run,
        warnings=warnings,
    )


def cmd_integrate_hermes(args: Any) -> int:
    """CLI handler invoked by ``adk integrate hermes``."""
    hermes_dir = Path(args.hermes_dir).expanduser() if getattr(args, "hermes_dir", None) else None
    res = integrate_hermes(
        hermes_dir=hermes_dir,
        mode=getattr(args, "mode", None) or "auto",
        api_key=getattr(args, "api_key", None) or "",
        base_url=getattr(args, "base_url", None) or "",
        model_name=getattr(args, "model", None) or "",
        mcp_url=getattr(args, "mcp_url", None) or "",
        configure_model=not getattr(args, "no_model", False),
        sync_skills=not getattr(args, "no_skills", False),
        skills_src=getattr(args, "skills_src", None) or "",
        force=bool(getattr(args, "force", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
    )

    if getattr(args, "json_output", False):
        print(json.dumps(res.to_dict(), indent=2))
        return 0 if res.ok else 1

    print()
    print("  Hermes Agent 1.0 <-> AitherOS Integration")
    print("  =========================================")
    if not res.ok:
        print(f"  [ERR] {res.error}", file=sys.stderr)
        return 1

    prefix = "[DRY-RUN] " if res.dry_run else ""
    print(f"  [OK] {prefix}Config: {res.config_path}")
    print(f"  [OK] Mode: {res.mode}")
    if res.model_configured:
        print(f"  [OK] Local $0 model: {res.model_default} @ {res.model_base_url}")
    print(f"  [OK] MCP gateway ({res.mcp_transport}): {res.mcp_target}")
    if res.skills_installed or res.skills_skipped:
        print(f"  [OK] awskills synced: {res.skills_installed} installed, {res.skills_skipped} preserved")
    if res.backup_path:
        print(f"  [OK] Backup saved: {res.backup_path}")
    for w in res.warnings:
        print(f"  [!!] {w}")
    print()
    print("  Verify inside Hermes:")
    print('    hermes   -> ask "list your MCP tools" (AitherOS routed gateway appears alongside Hermes tools)')
    print()
    return 0
