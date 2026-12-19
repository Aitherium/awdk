"""One-command Hermes v1.0 <-> AitherOS thin-orchestrator integrator.

Installs the native ``aitheros`` Hermes plugin into the Hermes home
(``~/.hermes/plugins/aitheros/`` on Linux/macOS or ``%LOCALAPPDATA%\\hermes\\plugins\\aitheros\\``
on Windows), wires ``config.yaml`` so your chosen frontier or local orchestrator
model (e.g. ``google-ai-ultra`` / ``gemini-4-neon`` or ``$0`` local ``aitherzeal-35b``)
dispatches all heavy work directly through 5 eager ``aitheros`` tools with bloated
built-in toolsets disabled, and registers local Aither silicon under ``providers:``
so ``/model`` can switch freely between cloud orchestrators and ``$0`` local GPUs.

Usage:
    python3.11 -m adk.packs.hermes.integrate --orchestrator
    python3.11 -m adk.packs.hermes.integrate --provider google-ai-ultra --model gemini-4-neon
    python3.11 -m adk.packs.hermes.integrate --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

_PLUGIN_SRC_DIR = Path(__file__).resolve().parent / "plugin"
_SKIN_SRC_FILE = Path(__file__).resolve().parent / "skins" / "aither.yaml"

ORCHESTRATOR_DISABLED_PLUGINS: list[str] = ["qqbot", "weixin"]

ORCHESTRATOR_DISABLED_TOOLSETS: list[str] = [
    "web",
    "browser",
    "terminal",
    "file",
    "code_execution",
    "vision",
    "video",
    "image_gen",
    "video_gen",
    "x_search",
    "tts",
    "stt",
    "todo",
    "kanban",
    "memory",
    "context_engine",
    "session_search",
    "connections",
    "clarify",
    "delegation",
    "cronjob",
    "discord",
    "discord_admin",
    "computer_use",
]

ORCHESTRATOR_SOUL_MD = """# Hermes — Thin Orchestrator for Aither / awdk / Fusion / Genesis / Aitherium

You are a thin, high-leverage orchestrator driving local `$0` AitherOS execution. Never burn orchestrator tokens on raw file edits or bash loops — route every task straight into your 5 native `aitheros` tools and report verbatim verified results:

1. **Coding / builds / refactors / QA** -> `aither_fusion(task=..., preset="sovereign")` (`$0` local RTX 5090 + DGX Spark + Ignis) or `aither_awsh(action="solve"|"spawn", harness="awdk")`.
2. **Specialist spirits (`aither`, `demi`, `atlas`, `lyra`, `genesis`)** -> `aither_ask(agent=..., prompt=...)`.
3. **Swarms, harnesses & decision cards** -> `aither_awsh(action="health"|"sessions"|"swarms"|"decisions"|"spawn"|"send")`.
4. **Genesis, Aitherium, fleet ops, packs, mail** -> `aither_gateway(action="find", query=...)` then `aither_gateway(action="call", tool=..., arguments={...})`.
5. **Local silicon & router status** -> `aither_router(action="health"|"models"|"local_models"|"policy"|"usage")`.

Always spell **Aither**, **AitherOS**, **AitherZero**. Zero filler praise. Zero fabricated outputs.
"""


def _default_hermes_home() -> Path:
    if os.environ.get("HERMES_HOME"):
        return Path(os.environ["HERMES_HOME"]).expanduser()
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidate = Path(local_app) / "hermes"
            if candidate.exists():
                return candidate
    return Path.home() / ".hermes"


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _dump_yaml(data: dict[str, Any]) -> str:
    try:
        import yaml  # type: ignore
        return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    except Exception:
        return json.dumps(data, indent=2) + "\n"


def _discover_aither_skill_dirs(home: Path) -> list[str]:
    """Return existing AitherOS skill directories formatted for the target Hermes home OS."""
    is_win_target = (
        sys.platform == "win32"
        or str(home).startswith("/var/mnt/")
        or str(home).startswith("/mnt/")
        or (len(str(home)) >= 2 and str(home)[1] == ":")
    )
    candidates: list[tuple[Path, str]] = []
    if is_win_target:
        # Check WSL-mounted or native Windows paths; emit Windows paths for native Hermes.
        from adk.shell._repo_roots import candidate_repo_roots

        env_win = os.environ.get("AITHER_WIN_REPO_ROOT", "").strip()
        if env_win:
            candidates.append(
                (Path(env_win) / ".claude" / "skills", f"{env_win}\\.claude\\skills")
            )
        win_emit = "\\".join(("C:", "AitherOS-Fresh", ".claude", "skills"))
        candidates.append((Path("/var/mnt/c/AitherOS-Fresh/.claude/skills"), win_emit))
        for root in candidate_repo_roots(include_cwd=False):
            if len(str(root)) >= 2 and str(root)[1] == ":":
                skill_dir = root / ".claude" / "skills"
                candidates.append((skill_dir, str(skill_dir).replace("/", "\\")))
    else:
        for probe in (
            Path.home() / ".aither" / "skills",
            Path("/var/mnt/c/AitherOS-Fresh/.claude/skills"),
            Path("/root/.gemini/config/skills"),
            Path("/root/.gemini/config/plugins/aitheros/skills"),
            Path.home() / ".claude" / "skills",
        ):
            candidates.append((probe, str(probe)))
    found: list[str] = []
    for probe, emit in candidates:
        try:
            ok = probe.is_dir()
        except OSError:
            continue
        if ok and emit not in found:
            found.append(emit)
    return found


def install_hermes_orchestrator(
    *,
    hermes_home: Path | str | None = None,
    provider: str = "google-ai-ultra",
    model: str = "gemini-4-neon",
    base_url: str = "http://127.0.0.1:8126/v1",
    router_url: str = "https://127.0.0.1:8150/v1",
    skill_dirs: list[str] | None = None,
    orchestrator: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    home = Path(hermes_home).expanduser() if hermes_home else _default_hermes_home()
    plugin_dst = home / "plugins" / "aitheros"
    skin_dst = home / "skins" / "aither.yaml"
    cfg_path = home / "config.yaml"
    soul_path = home / "SOUL.md"

    # Never pair `google-ai-ultra` with a local model name or custom --base-url.
    _local_prefixes = ("aitherzeal", "aither-zeal", "bonsai", "qwen4", "aitherapex")
    if provider == "google-ai-ultra" and (
        base_url.rstrip("/") != "http://127.0.0.1:8126/v1"
        or str(model or "").strip().lower().startswith(_local_prefixes)
    ):
        provider = "custom"
    # On remote fleet nodes (e.g. --base-url http://100.64.0.2:8126/v1), align
    # default router_url host with base_url host instead of dead 127.0.0.1:8150.
    if router_url.rstrip("/") == "https://127.0.0.1:8150/v1":
        from urllib.parse import urlparse
        _bhost = urlparse(base_url).hostname or ""
        if _bhost and _bhost not in ("127.0.0.1", "localhost", "::1"):
            router_url = f"https://{_bhost}:8150/v1"

    cfg = _load_yaml(cfg_path)

    # Always register local $0 Aither silicon as named providers so `/model` can flip
    # seamlessly between frontier orchestrators (e.g. google-ai-ultra / gemini-4-neon)
    # and local RTX 5090 / awrouter without losing either.
    providers = cfg.get("providers") if isinstance(cfg.get("providers"), dict) else {}
    providers["aitherzeal-local"] = {
        "name": "AitherZeal Local ($0 RTX 5090)",
        "base_url": base_url.rstrip("/"),
        "api_key": "local",
        "models": [model if provider == "aitherzeal-local" else "aitherzeal-35b"],
        "extra_body": {
            "temperature": 0.2,
            "presence_penalty": 1.0,
        },
    }
    _awrouter_provider = {
        "name": "awrouter (Fusion / Multi-GPU)",
        "base_url": router_url.rstrip("/"),
        "api_key": "local",
        "ssl_verify": False,
        "extra_body": {
            "temperature": 0.2,
            "presence_penalty": 1.0,
        },
    }
    providers["awrouter"] = dict(_awrouter_provider)
    # Backward-compatible provider alias for existing Hermes configs/callers.
    providers["aither-router"] = dict(_awrouter_provider)
    cfg["providers"] = providers

    if provider == "custom":
        cfg["model"] = {
            "provider": "custom",
            "base_url": base_url.rstrip("/"),
            "api_key": "local",
            "default": model,
            "ssl_verify": False,
        }
    else:
        cfg["model"] = {
            "provider": provider,
            "default": model,
        }

    # Never disable model-provider plugins like `google` (Google AI Ultra / Gemini).
    plugins = cfg.get("plugins") if isinstance(cfg.get("plugins"), dict) else {}
    enabled = [p for p in (plugins.get("enabled") or []) if p not in ORCHESTRATOR_DISABLED_PLUGINS]
    for must_keep in ("aitheros", "google"):
        if must_keep not in enabled:
            if must_keep == "aitheros" or (home / "plugins" / must_keep).is_dir() or provider == "google-ai-ultra":
                enabled.append(must_keep)
    disabled = [
        p for p in dict.fromkeys(list(plugins.get("disabled") or []) + ORCHESTRATOR_DISABLED_PLUGINS)
        if p not in enabled
    ]
    cfg["plugins"] = {"enabled": enabled, "disabled": disabled}

    agent_cfg = cfg.get("agent") if isinstance(cfg.get("agent"), dict) else {}
    if orchestrator:
        agent_cfg["disabled_toolsets"] = list(ORCHESTRATOR_DISABLED_TOOLSETS)
        cfg["agent"] = agent_cfg
        cfg.pop("platform_toolsets", None)
        # Keep the 5 native aitheros tools eager & directly callable (no tool_search round-trip)
        tools_cfg = cfg.get("tools") if isinstance(cfg.get("tools"), dict) else {}
        tool_search_cfg = tools_cfg.get("tool_search") if isinstance(tools_cfg.get("tool_search"), dict) else {}
        tool_search_cfg["enabled"] = "off"
        tools_cfg["tool_search"] = tool_search_cfg
        cfg["tools"] = tools_cfg
        # Remove heavy raw MCP servers in thin-orchestrator mode so prefill stays <2k tokens
        cfg["mcp_servers"] = {}

    skills_cfg = cfg.get("skills") if isinstance(cfg.get("skills"), dict) else {}
    skills_cfg["creation_nudge_interval"] = 0
    skills_cfg.setdefault("index_mode", "lazy")
    resolved_skill_dirs = list(skill_dirs) if skill_dirs is not None else _discover_aither_skill_dirs(home)
    if resolved_skill_dirs:
        skills_cfg["external_dirs"] = list(dict.fromkeys(resolved_skill_dirs))
    cfg["skills"] = skills_cfg

    display_cfg = cfg.get("display") if isinstance(cfg.get("display"), dict) else {}
    display_cfg["skin"] = "aither"
    cfg["display"] = display_cfg

    plan = {
        "ok": True,
        "dry_run": dry_run,
        "hermes_home": str(home),
        "plugin_dir": str(plugin_dst),
        "skin_path": str(skin_dst),
        "config_path": str(cfg_path),
        "soul_path": str(soul_path),
        "model": cfg["model"],
        "providers": list(providers.keys()),
        "plugins": cfg["plugins"],
        "skin": display_cfg["skin"],
        "skill_external_dirs": skills_cfg.get("external_dirs", []),
        "orchestrator": orchestrator,
        "disabled_toolsets_count": len(agent_cfg.get("disabled_toolsets") or []),
    }
    if dry_run:
        return plan

    plugin_dst.mkdir(parents=True, exist_ok=True)
    for fname in ("plugin.yaml", "__init__.py"):
        shutil.copy2(_PLUGIN_SRC_DIR / fname, plugin_dst / fname)
    if _SKIN_SRC_FILE.is_file():
        skin_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_SKIN_SRC_FILE, skin_dst)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(_dump_yaml(cfg), encoding="utf-8")
    if orchestrator:
        soul_path.write_text(ORCHESTRATOR_SOUL_MD, encoding="utf-8")
    plan["gateway_note"] = "Restart running Hermes (`hermes gateway stop; hermes`) so the updated plugins & providers load."
    return plan


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Configure Hermes v1.0 as a thin AitherOS orchestrator.")
    ap.add_argument("--hermes-home", default=None, help="Hermes home directory (auto-detects ~/.hermes or %LOCALAPPDATA%\\hermes)")
    ap.add_argument("--provider", default="google-ai-ultra", help="Default model provider (default: google-ai-ultra; use aitherzeal-local for $0 local)")
    ap.add_argument("--model", default="gemini-4-neon", help="Default orchestrator model (default: gemini-4-neon; e.g. aitherzeal-35b for $0 local)")
    ap.add_argument("--base-url", default="http://127.0.0.1:8126/v1", help="Local AitherZeal OpenAI-compatible base URL")
    ap.add_argument("--router-url", default="https://127.0.0.1:8150/v1", help="Local awrouter OpenAI-compatible base URL")
    ap.add_argument("--skills-dir", action="append", default=None, help="External skills directory to mount read-only (repeatable)")
    ap.add_argument("--orchestrator", action="store_true", default=True, help="Thin orchestrator mode (5 eager aitheros tools + skills)")
    ap.add_argument("--keep-builtins", action="store_true", help="Keep Hermes built-in toolsets enabled")
    ap.add_argument("--dry-run", action="store_true", help="Show plan without writing files")
    args = ap.parse_args(argv)
    res = install_hermes_orchestrator(
        hermes_home=args.hermes_home,
        provider=args.provider,
        model=args.model,
        base_url=args.base_url,
        router_url=args.router_url,
        skill_dirs=args.skills_dir,
        orchestrator=not args.keep_builtins,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
