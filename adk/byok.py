"""Unified BYOK Vault & Sync (``adk byok status|set|sync``).

Bridges ``~/.aither/provider_keys.json`` (strictly ``0600`` POSIX permissions,
masked hints ONLY — raw secrets are NEVER printed or copied into plain config
files) with ``awsh`` configuration and ``byok-starter`` zero-GPU preset
validation.
"""

from __future__ import annotations

import getpass
import json
import os
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

#: Canonical frontier + local BYOK providers, env var names, and egress hosts.
BYOK_PROVIDERS: dict[str, dict[str, Any]] = {
    "anthropic": {
        "label": "Anthropic",
        "envs": ("ANTHROPIC_API_KEY",),
        "aliases": ("claude",),
        "egress_hosts": ("api.anthropic.com",),
        "frontier": True,
    },
    "openai": {
        "label": "OpenAI",
        "envs": ("OPENAI_API_KEY",),
        "aliases": ("gpt", "chatgpt"),
        "egress_hosts": ("api.openai.com",),
        "frontier": True,
    },
    "gemini": {
        "label": "Google Gemini",
        "envs": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        "aliases": ("google", "google-ai"),
        "egress_hosts": ("generativelanguage.googleapis.com",),
        "frontier": True,
    },
    "deepseek": {
        "label": "DeepSeek",
        "envs": ("DEEPSEEK_API_KEY",),
        "aliases": (),
        "egress_hosts": ("api.deepseek.com",),
        "frontier": True,
    },
    "openrouter": {
        "label": "OpenRouter",
        "envs": ("OPENROUTER_API_KEY",),
        "aliases": (),
        "egress_hosts": ("openrouter.ai",),
        "frontier": True,
    },
    "moonshot": {
        "label": "Moonshot Kimi",
        "envs": ("MOONSHOT_API_KEY",),
        "aliases": ("kimi",),
        "egress_hosts": ("api.moonshot.ai",),
        "frontier": True,
    },
    "groq": {
        "label": "Groq",
        "envs": ("GROQ_API_KEY",),
        "aliases": (),
        "egress_hosts": ("api.groq.com",),
        "frontier": True,
    },
    "together": {
        "label": "Together AI",
        "envs": ("TOGETHER_API_KEY",),
        "aliases": (),
        "egress_hosts": ("api.together.xyz",),
        "frontier": True,
    },
    "freellmapi": {
        "label": "FreeLLMAPI (local pool)",
        "envs": ("FREELLMAPI_API_KEY",),
        "aliases": ("free-cloud",),
        "egress_hosts": ("127.0.0.1",),
        "frontier": False,
    },
    "exa": {
        "label": "Exa (Web Search & Deep Research)",
        "envs": ("EXA_API_KEY",),
        "aliases": ("exa-ai", "exa.ai"),
        "egress_hosts": ("api.exa.ai",),
        "frontier": False,
    },
}

_ALIAS_MAP: dict[str, str] = {}
for _canonical, _meta in BYOK_PROVIDERS.items():
    _ALIAS_MAP[_canonical] = _canonical
    for _alias in _meta["aliases"]:
        _ALIAS_MAP[_alias] = _canonical


def normalize_provider(name: str) -> str:
    """Resolve a provider name or alias to its canonical BYOK provider ID."""
    clean = (name or "").strip().lower()
    return _ALIAS_MAP.get(clean, clean)


def provider_egress_hosts(providers: list[str]) -> list[str]:
    """Return deduplicated egress API hostnames for configured BYOK providers."""
    hosts: list[str] = []
    for provider in providers:
        canon = normalize_provider(provider)
        meta = BYOK_PROVIDERS.get(canon)
        if not meta:
            continue
        for host in meta["egress_hosts"]:
            if host not in hosts:
                hosts.append(host)
    return hosts


def mask_secret_hint(secret: str) -> str:
    """Return a non-reversible operator hint (last 4 chars only, never prefix/raw)."""
    val = str(secret or "").strip()
    if not val:
        return ""
    if len(val) < 12:
        return "(set)"
    return "****" + val[-4:]


def aither_home(home: Path | None = None) -> Path:
    """Resolve the user's ``~/.aither`` directory."""
    if home is not None:
        return Path(home) / ".aither"
    env_home = os.environ.get("AITHER_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    env_data = os.environ.get("AITHER_DATA_DIR", "").strip()
    if env_data:
        return Path(env_data).expanduser()
    return Path.home() / ".aither"


def vault_path(home: Path | None = None) -> Path:
    """Path to ``~/.aither/provider_keys.json``."""
    return aither_home(home) / "provider_keys.json"


def _load_vault_raw(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in data.items()
        if isinstance(k, str) and isinstance(v, str) and v.strip()
    }


def _save_vault_raw(path: Path, data: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if os.name == "posix":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    if os.name == "posix":
        os.chmod(path, 0o600)


def _file_perm_info(path: Path) -> tuple[str, bool]:
    if not path.is_file():
        return "missing", True
    if os.name != "posix":
        return "n/a", True
    mode = stat.S_IMODE(path.stat().st_mode)
    return f"{mode:04o}", mode == 0o600


def _awsh_shell_yaml_path(home: Path | None = None) -> Path:
    return aither_home(home) / "shell.yaml"


def _read_yaml_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        import yaml
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def set_byok_key(
    provider: str,
    secret: str,
    *,
    home: Path | None = None,
) -> dict[str, Any]:
    """Store *secret* for *provider* in ``provider_keys.json`` (0600) and return masked metadata."""
    canon = normalize_provider(provider)
    if canon not in BYOK_PROVIDERS:
        known = ", ".join(sorted(BYOK_PROVIDERS))
        raise ValueError(f"Unknown provider '{provider}'. Known providers: {known}")
    cleaned = (secret or "").strip()
    if not cleaned:
        raise ValueError("API key must be non-empty")

    vpath = vault_path(home)
    data = _load_vault_raw(vpath)
    # Keep canonical key and clean up legacy google alias when setting gemini
    data[canon] = cleaned
    if canon == "gemini" and "google" in data:
        data.pop("google", None)
    _save_vault_raw(vpath, data)
    perm_octal, perm_ok = _file_perm_info(vpath)
    return {
        "ok": True,
        "provider": canon,
        "label": BYOK_PROVIDERS[canon]["label"],
        "hint": mask_secret_hint(cleaned),
        "vault_path": str(vpath),
        "permissions": perm_octal,
        "permissions_ok": perm_ok,
    }


def byok_status(*, home: Path | None = None) -> dict[str, Any]:
    """Inspect BYOK key vault, env vars, awsh bridge, and ``byok-starter`` readiness.

    NEVER returns or logs raw API keys — only masked hints.
    """
    vpath = vault_path(home)
    stored = _load_vault_raw(vpath)
    perm_octal, perm_ok = _file_perm_info(vpath)

    rows: list[dict[str, Any]] = []
    configured_frontier: list[str] = []
    configured_all: list[str] = []

    for canon in sorted(BYOK_PROVIDERS):
        meta = BYOK_PROVIDERS[canon]
        raw_vault = stored.get(canon, "")
        if not raw_vault and canon == "gemini":
            raw_vault = stored.get("google", "")

        env_source = ""
        raw_env = ""
        for env_name in meta["envs"]:
            val = os.environ.get(env_name, "").strip()
            if val:
                raw_env = val
                env_source = env_name
                break

        effective = raw_vault or raw_env
        sources: list[str] = []
        if raw_vault:
            sources.append("vault")
        if env_source:
            sources.append(f"env:{env_source}")

        is_configured = bool(effective)
        if is_configured:
            configured_all.append(canon)
            if meta["frontier"]:
                configured_frontier.append(canon)

        rows.append({
            "provider": canon,
            "label": meta["label"],
            "configured": is_configured,
            "sources": sources,
            "hint": mask_secret_hint(effective),
            "frontier": bool(meta["frontier"]),
            "egress_hosts": list(meta["egress_hosts"]),
        })

    shell_yaml = _awsh_shell_yaml_path(home)
    shell_data = _read_yaml_dict(shell_yaml)
    awsh_synced = bool(shell_data.get("byok_vault"))
    active_preset = str(shell_data.get("fusion_preset") or "")

    ready = bool(configured_frontier or configured_all)
    recommended = configured_frontier[0] if configured_frontier else (
        configured_all[0] if configured_all else "anthropic"
    )

    return {
        "ok": True,
        "schema": "aither.byok.status/v1",
        "vault": {
            "path": str(vpath),
            "exists": vpath.is_file(),
            "permissions": perm_octal,
            "permissions_ok": perm_ok,
        },
        "providers": rows,
        "configured_count": len(configured_all),
        "total_providers": len(rows),
        "awsh": {
            "config_path": str(shell_yaml),
            "exists": shell_yaml.is_file(),
            "byok_synced": awsh_synced,
            "fusion_preset": active_preset,
        },
        "byok_starter": {
            "preset": "byok-starter",
            "ready": ready,
            "require_local_gpu": False,
            "allow_cloud_egress": True,
            "configured_providers": configured_all,
            "recommended_provider": recommended,
            "next_step": (
                "adk byok sync --preset byok-starter"
                if ready
                else "adk byok set anthropic --stdin  (or openai / gemini / deepseek)"
            ),
        },
    }


def sync_byok(
    *,
    home: Path | None = None,
    preset: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Sync non-secret BYOK vault metadata to ``awsh`` config and tighten ``0600`` perms.

    Raw API keys NEVER leave ``~/.aither/provider_keys.json``. Only the vault
    reference, configured provider names, masked hints, and preset validation
    are synced to ``~/.aither/shell.yaml`` and ``~/.aither/byok_sync_state.json``.
    """
    vpath = vault_path(home)
    if vpath.is_file() and os.name == "posix" and not dry_run:
        os.chmod(vpath, 0o600)

    status = byok_status(home=home)
    configured = [p["provider"] for p in status["providers"] if p["configured"]]
    hints = {
        p["provider"]: p["hint"]
        for p in status["providers"]
        if p["configured"]
    }

    shell_yaml = _awsh_shell_yaml_path(home)
    shell_data = _read_yaml_dict(shell_yaml)

    # Preserve an existing explicit preset (e.g. sovereign) unless the caller
    # explicitly asks for --preset byok-starter, or no preset is set yet.
    chosen_preset = (preset or "").strip()
    if not chosen_preset:
        existing_preset = str(shell_data.get("fusion_preset") or "").strip()
        chosen_preset = existing_preset or ("byok-starter" if configured else "")

    updated_shell = dict(shell_data)
    updated_shell["byok_vault"] = str(vpath)
    updated_shell["byok_providers"] = configured
    if chosen_preset:
        updated_shell["fusion_preset"] = chosen_preset

    sync_state_path = aither_home(home) / "byok_sync_state.json"
    sync_state = {
        "schema": "aither.byok.sync/v1",
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "vault_path": str(vpath),
        "configured_providers": configured,
        "masked_hints": hints,
        "fusion_preset": chosen_preset,
        "byok_starter_ready": status["byok_starter"]["ready"],
        "awsh_config_path": str(shell_yaml),
    }

    written: list[str] = []
    if not dry_run:
        import yaml

        shell_yaml.parent.mkdir(parents=True, exist_ok=True)
        shell_yaml.write_text(
            yaml.safe_dump(updated_shell, sort_keys=False),
            encoding="utf-8",
        )
        written.append(str(shell_yaml))

        sync_state_path.write_text(
            json.dumps(sync_state, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        if os.name == "posix":
            os.chmod(sync_state_path, 0o600)
        written.append(str(sync_state_path))

    refreshed = byok_status(home=home) if not dry_run else status
    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "vault": refreshed["vault"],
        "awsh": {
            "config_path": str(shell_yaml),
            "fusion_preset": chosen_preset,
            "byok_providers": configured,
        },
        "byok_starter": refreshed["byok_starter"],
        "masked_hints": hints,
        "written_files": written,
    }


def _read_secret_input(from_file: str | None, use_stdin: bool, provider_label: str) -> str:
    if from_file and use_stdin:
        raise ValueError("Specify only one of --from-file or --stdin")
    if from_file:
        src = Path(from_file).expanduser()
        if not src.is_file():
            raise ValueError(f"Secret file not found: {src}")
        raw = src.read_text(encoding="utf-8").strip()
        # Allow KEY=VALUE single-line files cleanly
        if "\n" not in raw and "=" in raw and raw.split("=", 1)[0].isupper():
            raw = raw.split("=", 1)[1].strip().strip('"').strip("'")
        return raw
    if use_stdin:
        return sys.stdin.read().strip()
    if sys.stdin is not None and sys.stdin.isatty():
        return getpass.getpass(
            f"Enter {provider_label} API key (input hidden, stored in provider_keys.json): "
        ).strip()
    raise ValueError(
        "No secret input provided. Pass --from-file PATH or --stdin (never pass raw keys in argv)."
    )


def format_byok_status(report: dict[str, Any], *, as_json: bool = False) -> str:
    """Format BYOK status output (strictly masked hints, zero raw keys)."""
    if as_json:
        return json.dumps(report, indent=2)
    vault = report["vault"]
    starter = report["byok_starter"]
    awsh = report["awsh"]
    preset_note = f", preset={awsh['fusion_preset']}" if awsh["fusion_preset"] else ""
    starter_note = (
        "READY (zero-GPU frontier)"
        if starter["ready"]
        else f"NOT READY — {starter['next_step']}"
    )
    lines = [
        "BYOK Vault Status (masked hints only — raw keys are never printed)",
        "=" * 66,
        f"  Vault:        {vault['path']} (perms={vault['permissions']})",
        f"  awsh Config:  {awsh['config_path']} "
        f"(synced={'yes' if awsh['byok_synced'] else 'no'}{preset_note})",
        f"  byok-starter: {starter_note}",
        "",
    ]
    for p in report["providers"]:
        mark = "[+]" if p["configured"] else "[-]"
        sources_txt = ", ".join(p["sources"])
        detail = f"{p['hint']} ({sources_txt})" if p["configured"] else "not configured"
        lines.append(f"  {mark} {p['provider']:<12s} {p['label']:<24s} {detail}")
    lines.append(
        f"\n  {report['configured_count']}/{report['total_providers']} provider(s) configured"
    )
    return "\n".join(lines)


def register_byok_parser(subparsers: Any) -> None:
    """Register ``adk byok status|set|sync`` on the main CLI subparsers."""
    byok_p = subparsers.add_parser(
        "byok",
        help="Unified BYOK frontier key vault, masked status, and awsh/byok-starter sync",
    )
    byok_sub = byok_p.add_subparsers(dest="byok_command")

    st_p = byok_sub.add_parser(
        "status",
        help="Show BYOK provider status, vault permissions (0600), and byok-starter readiness",
    )
    st_p.add_argument("--json", dest="json_output", action="store_true", help="Emit JSON output")

    set_p = byok_sub.add_parser(
        "set",
        help="Store a provider key in ~/.aither/provider_keys.json (0600) via file or stdin",
    )
    set_p.add_argument(
        "provider",
        help="Provider (anthropic, openai, gemini, deepseek, openrouter, moonshot, groq, together)",
    )
    set_p.add_argument(
        "--from-file",
        dest="from_file",
        default=None,
        help="Read API key from file path (never hits shell history)",
    )
    set_p.add_argument(
        "--stdin",
        dest="use_stdin",
        action="store_true",
        help="Read API key from stdin",
    )
    set_p.add_argument("--json", dest="json_output", action="store_true", help="Emit JSON output")

    sync_p = byok_sub.add_parser(
        "sync",
        help="Sync masked BYOK vault metadata to awsh config and validate byok-starter preset",
    )
    sync_p.add_argument(
        "--preset",
        default="",
        help="Optional Fusion preset to record in awsh config (e.g. byok-starter)",
    )
    sync_p.add_argument("--dry-run", action="store_true", help="Preview sync without writing files")
    sync_p.add_argument("--json", dest="json_output", action="store_true", help="Emit JSON output")


def cmd_byok(args: Any) -> int:
    """CLI entrypoint for ``adk byok``."""
    sub = getattr(args, "byok_command", None)
    as_json = bool(getattr(args, "json_output", False))

    if sub in (None, "status"):
        report = byok_status()
        print(format_byok_status(report, as_json=as_json))
        return 0

    if sub == "set":
        canon = normalize_provider(getattr(args, "provider", ""))
        if canon not in BYOK_PROVIDERS:
            known = ", ".join(sorted(BYOK_PROVIDERS))
            print(f"Unknown provider '{getattr(args, 'provider', '')}'. Known: {known}")
            return 1
        try:
            secret = _read_secret_input(
                getattr(args, "from_file", None),
                bool(getattr(args, "use_stdin", False)),
                BYOK_PROVIDERS[canon]["label"],
            )
            res = set_byok_key(canon, secret)
        except ValueError as exc:
            print(f"adk byok set error: {exc}")
            return 1
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print(
                f"Saved {res['label']} key ({res['hint']}) -> {res['vault_path']} "
                f"(perms={res['permissions']})"
            )
        return 0

    if sub == "sync":
        res = sync_byok(
            preset=getattr(args, "preset", "") or "",
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            tag = "DRY-RUN" if res["dry_run"] else "SYNCED"
            print(f"BYOK Sync [{tag}]")
            print(f"  Vault:        {res['vault']['path']} (perms={res['vault']['permissions']})")
            print(f"  Providers:    {', '.join(res['awsh']['byok_providers']) or '(none)'}")
            print(f"  awsh Config:  {res['awsh']['config_path']}")
            if res["awsh"]["fusion_preset"]:
                print(f"  Preset:       {res['awsh']['fusion_preset']}")
            starter_state = (
                "READY"
                if res["byok_starter"]["ready"]
                else f"NOT READY — {res['byok_starter']['next_step']}"
            )
            print(f"  byok-starter: {starter_state}")
        return 0

    print("Usage: adk byok [status|set|sync]")
    return 1
