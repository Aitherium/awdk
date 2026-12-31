"""``adk integrate grokbot`` — seamless AitherOS Power Pack setup for GrokBot VMs.

Turns a fresh GrokBot Linux desktop sandbox into a full AitherOS workstation in
one command, closing every friction point hit on bare GrokBot VMs:

1. Keeps local ``terminal``, ``file``, ``skills``, ``cron``, and ``aitheros``
   toolsets ENABLED (clears ``agent.disabled_toolsets`` so Aither can act locally
   even when cloud MCP is unreachable).
2. Auto-selects a working model provider (explicit ``--provider`` -> env keys for
   xAI/DeepSeek/OpenRouter/Anthropic/OpenAI/Gemini -> signed-in Aitherium router)
   so fresh profiles never crash on an unconfigured ``google-ai-ultra`` default.
3. Wires ``mcp_servers.aitheros`` to ``https://mcp.aitherium.com/mcp`` (carrying
   the signed-in Aitherium bearer token from ``~/.aither/auth.json`` when present).
4. Ensures the local ``awsh`` harness daemon (``127.0.0.1:8362``) is running and
   installs XDG autostart entries (``~/.config/autostart/*.desktop``) on
   non-systemd Xfce desktops like GrokBot so daemons survive VM restarts.
5. Scaffolds the GrokBot <-> AitherOS bridge workspace (``x-research/``,
   ``drafts/``, ``weekly/``, ``GOAL.md``, and handoff ``SKILL.md``) so GrokBot's
   native live-X feed hands off cleanly to scheduled ``awsh`` batches.
6. Reads Aitherium entitlement state (``grokbot-power-pack`` / ``aither-pass``)
   and reports exact unlocked packs + live health checks as structured JSON.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_MCP_URL = "https://mcp.aitherium.com/mcp"
DEFAULT_AITHER_ROUTER_URL = "https://api.aitherium.com/v1"
DEFAULT_DAEMON_URL = "http://127.0.0.1:8362"
MIN_AWSH_VERSION = "4.5.1"

GROKBOT_PRO_PACKS: Tuple[str, ...] = (
    "deep-research",
    "openaw",
    "fusion-coding",
)

# Ordered env-var auto-detection for standalone VMs (GrokBot / cloud sandboxes).
PROVIDER_ENV_ORDER: Tuple[Tuple[str, str, str, str], ...] = (
    ("XAI_API_KEY", "xai", "grok-4", "https://api.x.ai/v1"),
    ("DEEPSEEK_API_KEY", "deepseek", "deepseek-chat", "https://api.deepseek.com/v1"),
    ("OPENROUTER_API_KEY", "openrouter", "google/gemini-2.5-pro", "https://openrouter.ai/api/v1"),
    ("ANTHROPIC_API_KEY", "anthropic", "claude-sonnet-4-6", ""),
    ("OPENAI_API_KEY", "openai", "gpt-5.2", ""),
    ("GEMINI_API_KEY", "google", "gemini-2.5-pro", ""),
    ("GOOGLE_API_KEY", "google", "gemini-2.5-pro", ""),
)

GROKBOT_HANDOFF_SKILL = """---
name: grokbot-aitheros-handoff
description: >-
  Two-agent workflow between GrokBot (native live X & desktop control) and
  AitherOS (awsh, awdk, 2,775 routed MCP tools, kanban, scheduled crons).
---

# GrokBot <-> AitherOS Handoff Protocol

Use GrokBot for native live-X search, desktop browser interaction, and user chat;
use `awsh` / `adk` for deep research, repo builds, kanban tracking, and scheduled
batch drafting.

## Shared Drop Folders

- `x-research/YYYY-MM-DD.md` — GrokBot drops fresh live X threads / leads here
  (recommended: 15 minutes before the morning `awsh` cron batch).
- `drafts/YYYY-MM-DD.md` — `awsh` writes proof-of-work drafts & reply candidates here.
- `weekly/YYYY-MM-DD.md` — Weekly rollup summaries saved by `awsh` cron.
- `GOAL.md` — Current campaign / build objective shared across both agents.

## Health Self-Check

```bash
adk harness health
awsh cron doctor
adk whoami
```
"""

STARTER_GOAL_MD = """# AitherOS × GrokBot Workspace

- **Daily input:** Drop fresh live X threads, competitor notes, or leads into `x-research/`.
- **Daily output:** `awsh` drafts proof-of-work posts and reply candidates into `drafts/`.
- **Weekly rollup:** Automated summary into `weekly/`.
- **Local daemon:** `http://127.0.0.1:8362` (`adk harness health`).
"""


@dataclass
class GrokBotIntegrateResult:
    ok: bool
    config_path: str
    workspace_dir: str
    provider: str = ""
    model: str = ""
    base_url: str = ""
    mcp_url: str = DEFAULT_MCP_URL
    signed_in: bool = False
    account_email: str = ""
    license_tier: str = "free"
    entitled_packs: List[str] = field(default_factory=list)
    toolsets_enabled: bool = False
    daemon_up: bool = False
    daemon_url: str = DEFAULT_DAEMON_URL
    autostart_files: List[str] = field(default_factory=list)
    workspace_files: List[str] = field(default_factory=list)
    is_systemd: bool = True
    is_grokbot_vm: bool = False
    backup_path: str = ""
    dry_run: bool = False
    warnings: List[str] = field(default_factory=list)
    next_steps: List[str] = field(default_factory=list)
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "config_path": self.config_path,
            "workspace_dir": self.workspace_dir,
            "provider": self.provider,
            "model": self.model,
            "base_url": self.base_url,
            "mcp_url": self.mcp_url,
            "signed_in": self.signed_in,
            "account_email": self.account_email,
            "license_tier": self.license_tier,
            "entitled_packs": list(self.entitled_packs),
            "toolsets_enabled": self.toolsets_enabled,
            "daemon_up": self.daemon_up,
            "daemon_url": self.daemon_url,
            "autostart_files": list(self.autostart_files),
            "workspace_files": list(self.workspace_files),
            "is_systemd": self.is_systemd,
            "is_grokbot_vm": self.is_grokbot_vm,
            "backup_path": self.backup_path,
            "dry_run": self.dry_run,
            "warnings": list(self.warnings),
            "next_steps": list(self.next_steps),
            "error": self.error,
        }


def detect_grokbot_environment(
    home: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Inspect host signals (hostname, /workspace, systemd, Xfce, awsh config path)."""
    h = home or Path.home()
    e = env if env is not None else dict(os.environ)
    hostname = ""
    try:
        hostname = os.uname().nodename
    except AttributeError:
        hostname = e.get("COMPUTERNAME", "")

    is_systemd = Path("/run/systemd/system").is_dir()
    has_workspace = Path("/workspace").is_dir()
    is_grokbot_vm = (
        "grok-bot" in hostname.lower()
        or "grokbot" in hostname.lower()
        or (h.name == "box" and has_workspace)
    )
    has_xfce = bool(
        shutil.which("xfce4-session")
        or shutil.which("xfce4-terminal")
        or (h / ".config" / "xfce4").is_dir()
        or "xfce" in e.get("XDG_CURRENT_DESKTOP", "").lower()
    )

    # Resolve active awsh config.yaml path (prefer AITHER_TUI_HOME / ~/.aither/tui, silent legacy fallback)
    config_candidates = []
    if e.get("AITHER_TUI_HOME"):
        config_candidates.append(Path(e["AITHER_TUI_HOME"]).expanduser() / "config.yaml")
    config_candidates.append(h / ".aither" / "tui" / "config.yaml")
    if e.get("HERMES_HOME"):
        config_candidates.append(Path(e["HERMES_HOME"]).expanduser() / "config.yaml")
    config_candidates.append(h / ".hermes" / "config.yaml")
    config_path = next((p for p in config_candidates if p.exists()), config_candidates[0])

    default_workspace = (
        Path("/workspace/aither-grokbot")
        if has_workspace and os.access("/workspace", os.W_OK)
        else h / "aither-grokbot"
    )

    return {
        "hostname": hostname,
        "is_systemd": is_systemd,
        "is_grokbot_vm": is_grokbot_vm,
        "has_xfce": has_xfce,
        "config_path": config_path,
        "default_workspace": default_workspace,
    }


def _read_auth_and_license(aither_dir: Path) -> Tuple[bool, str, str, str, List[str]]:
    """Read signed-in identity, bearer token, license tier, and unlocked packs without printing secrets."""
    signed_in = False
    email = ""
    bearer = ""
    tier = "free"
    packs: List[str] = []

    auth_file = aither_dir / "auth.json"
    if auth_file.is_file():
        try:
            data = json.loads(auth_file.read_text(encoding="utf-8"))
            profiles = data.get("profiles") if isinstance(data.get("profiles"), dict) else {}
            active_name = data.get("active_profile") or ""
            prof = profiles.get(active_name) if active_name in profiles else None
            if not isinstance(prof, dict):
                prof = next((v for v in profiles.values() if isinstance(v, dict) and v.get("access_token")), data)
            if isinstance(prof, dict):
                tok = str(prof.get("access_token") or prof.get("token") or "").strip()
                if tok:
                    signed_in = True
                    bearer = tok
                user = prof.get("user") if isinstance(prof.get("user"), dict) else {}
                email = str(user.get("email") or prof.get("email") or "").strip()
        except Exception:
            pass

    cfg_file = aither_dir / "config.json"
    if not bearer and cfg_file.is_file():
        try:
            cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            tok = str(cfg.get("api_key") or "").strip()
            if tok:
                signed_in = True
                bearer = tok
            if not email:
                email = str(cfg.get("email") or "").strip()
        except Exception:
            pass

    lic_file = aither_dir / "license.json"
    if lic_file.is_file():
        try:
            lic = json.loads(lic_file.read_text(encoding="utf-8"))
            raw_packs = lic.get("packs") or lic.get("license_packs") or lic.get("entitlements") or []
            if isinstance(raw_packs, list):
                packs = [str(p) for p in raw_packs if p]
            if any(p in packs for p in ("grokbot-power-pack", "aither-pass", "grokbot_power_pack")):
                tier = "pro"
            elif lic.get("tier"):
                tier = str(lic["tier"])
        except Exception:
            pass

    return signed_in, email, bearer, tier, packs


def resolve_provider(
    *,
    explicit_provider: Optional[str] = None,
    explicit_model: Optional[str] = None,
    explicit_base_url: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    signed_in: bool = False,
    existing_model_cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str, str]:
    """Choose a working provider/model/base_url so GrokBot never boots onto an unconfigured provider."""
    e = env if env is not None else dict(os.environ)

    if explicit_provider:
        prov = explicit_provider.strip()
        default_models = {
            "xai": ("grok-4", "https://api.x.ai/v1"),
            "deepseek": ("deepseek-chat", "https://api.deepseek.com/v1"),
            "openrouter": ("google/gemini-2.5-pro", "https://openrouter.ai/api/v1"),
            "anthropic": ("claude-sonnet-4-6", ""),
            "openai": ("gpt-5.2", ""),
            "google": ("gemini-2.5-pro", ""),
            "google-ai-ultra": ("gemini-4-neon", ""),
            "aitherium": ("aither-router", DEFAULT_AITHER_ROUTER_URL),
        }
        dm, du = default_models.get(prov, ("aither-router", ""))
        return prov, (explicit_model or dm), (explicit_base_url if explicit_base_url is not None else du)

    # Preserve an already-configured non-broken provider if present
    if isinstance(existing_model_cfg, dict):
        cur_prov = str(existing_model_cfg.get("provider") or "").strip()
        cur_mod = str(existing_model_cfg.get("default") or "").strip()
        cur_url = str(existing_model_cfg.get("base_url") or "").strip()
        if cur_prov and cur_prov != "google-ai-ultra":
            return (
                cur_prov,
                explicit_model or cur_mod or "aither-router",
                explicit_base_url if explicit_base_url is not None else cur_url,
            )

    # Auto-detect from environment API keys
    for env_key, prov, mod, url in PROVIDER_ENV_ORDER:
        if e.get(env_key, "").strip():
            return (
                prov,
                explicit_model or mod,
                explicit_base_url if explicit_base_url is not None else url,
            )

    # Fall back to Aitherium hosted router when signed in (or default safe router)
    return (
        "aitherium",
        explicit_model or ("aither-edge-free" if not signed_in else "aither-router"),
        explicit_base_url if explicit_base_url is not None else DEFAULT_AITHER_ROUTER_URL,
    )


def _load_yaml_safe(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    import yaml

    data = yaml.safe_load(raw)
    return data if isinstance(data, dict) else {}


def _dump_yaml_safe(data: Dict[str, Any]) -> str:
    import yaml

    return yaml.safe_dump(data, sort_keys=False, default_flow_style=False)


def configure_awsh_profile(
    config_path: Path,
    *,
    provider: str,
    model: str,
    base_url: str,
    mcp_url: str,
    bearer_token: str = "",
    dry_run: bool = False,
) -> Tuple[str, Dict[str, Any]]:
    """Configure awsh config.yaml for GrokBot: local tools ON, safe provider, MCP wired."""
    cfg = _load_yaml_safe(config_path)
    backup_path = ""

    # 1. Always keep local terminal + file + skills + cron toolsets enabled in GrokBot VMs
    agent_cfg = cfg.get("agent") if isinstance(cfg.get("agent"), dict) else {}
    agent_cfg["disabled_toolsets"] = []
    cfg["agent"] = agent_cfg

    # 2. Configure working model provider (dict schema, never list)
    model_cfg = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    model_cfg["provider"] = provider
    model_cfg["default"] = model
    if base_url:
        model_cfg["base_url"] = base_url
    else:
        model_cfg.pop("base_url", None)
    cfg["model"] = model_cfg

    # 3. Wire AitherOS routed MCP server cleanly
    mcp_servers = cfg.get("mcp_servers") if isinstance(cfg.get("mcp_servers"), dict) else {}
    entry: Dict[str, Any] = {"url": mcp_url}
    if bearer_token:
        entry["headers"] = {"Authorization": f"Bearer {bearer_token}"}
    mcp_servers["aitheros"] = entry
    cfg["mcp_servers"] = mcp_servers

    # 4. Ensure aitheros plugin stays enabled
    plugins_cfg = cfg.get("plugins") if isinstance(cfg.get("plugins"), dict) else {}
    enabled = list(plugins_cfg.get("enabled") or [])
    if "aitheros" not in enabled:
        enabled.append("aitheros")
    if provider in ("google", "google-ai-ultra") and "google" not in enabled:
        enabled.append("google")
    plugins_cfg["enabled"] = enabled
    cfg["plugins"] = plugins_cfg

    if not dry_run:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        if config_path.is_file():
            bpath = config_path.with_name(f"{config_path.name}.bak-{int(time.time())}")
            shutil.copy2(config_path, bpath)
            backup_path = str(bpath)
        config_path.write_text(_dump_yaml_safe(cfg), encoding="utf-8")

    return backup_path, cfg


def install_autostart_entries(
    home: Path,
    *,
    adk_bin: Optional[str] = None,
    awsh_bin: Optional[str] = None,
    dry_run: bool = False,
) -> List[str]:
    """Write XDG ~/.config/autostart desktop entries for non-systemd Xfce desktops (GrokBot)."""
    autostart_dir = home / ".config" / "autostart"
    adk_exec = adk_bin or shutil.which("adk") or str(home / ".local" / "bin" / "adk")
    awsh_exec = awsh_bin or shutil.which("awsh") or str(home / ".local" / "bin" / "awsh")

    entries = {
        "aither-awsh-daemon.desktop": (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=AitherOS Harness Daemon (awsh :8362)\n"
            "Comment=Keep the local AitherOS awsh loopback daemon running\n"
            f"Exec={adk_exec} harness ensure\n"
            "Hidden=false\n"
            "NoDisplay=true\n"
            "X-GNOME-Autostart-enabled=true\n"
        ),
        "aither-awsh-gateway.desktop": (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=AitherOS awsh Cron Gateway\n"
            "Comment=Run scheduled awsh cron batches and kanban routines\n"
            f"Exec=/bin/sh -lc '{awsh_exec} gateway start || true'\n"
            "Hidden=false\n"
            "NoDisplay=true\n"
            "X-GNOME-Autostart-enabled=true\n"
        ),
    }

    written: List[str] = []
    if not dry_run:
        autostart_dir.mkdir(parents=True, exist_ok=True)
    for fname, body in entries.items():
        fpath = autostart_dir / fname
        if not dry_run:
            fpath.write_text(body, encoding="utf-8")
        written.append(str(fpath))
    return written


def scaffold_grokbot_workspace(workspace_dir: Path, *, dry_run: bool = False) -> List[str]:
    """Create starter GrokBot <-> AitherOS bridge workspace folders, GOAL.md, and handoff SKILL.md."""
    created: List[str] = []
    subdirs = ("x-research", "drafts", "weekly", "skills/grokbot-aitheros-handoff")
    files = {
        workspace_dir / "GOAL.md": STARTER_GOAL_MD,
        workspace_dir / "skills" / "grokbot-aitheros-handoff" / "SKILL.md": GROKBOT_HANDOFF_SKILL,
    }
    if not dry_run:
        for sub in subdirs:
            (workspace_dir / sub).mkdir(parents=True, exist_ok=True)
        for fpath, content in files.items():
            if not fpath.exists():
                fpath.write_text(content, encoding="utf-8")
                created.append(str(fpath))
    else:
        for fpath in files:
            if not fpath.exists():
                created.append(str(fpath))
    return created


def _probe_daemon_health(daemon_url: str = DEFAULT_DAEMON_URL, timeout: float = 2.0) -> bool:
    try:
        req = urllib.request.Request(f"{daemon_url.rstrip('/')}/health", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def ensure_local_daemons(
    *,
    daemon_url: str = DEFAULT_DAEMON_URL,
    dry_run: bool = False,
) -> Tuple[bool, List[str]]:
    """Idempotently start local awsh harness daemon (:8362) and verify live HTTP 200."""
    warnings: List[str] = []
    if dry_run:
        return _probe_daemon_health(daemon_url), warnings
    if _probe_daemon_health(daemon_url):
        return True, warnings
    adk_bin = shutil.which("adk")
    if adk_bin:
        try:
            subprocess.run(
                [adk_bin, "harness", "ensure"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except Exception as exc:
            warnings.append(f"adk harness ensure failed: {exc}")
    else:
        warnings.append("adk binary not on PATH; run `adk harness ensure` manually to start :8362")
    up = _probe_daemon_health(daemon_url)
    if not up:
        warnings.append(f"Local harness daemon not answering at {daemon_url}/health")
    return up, warnings


def integrate_grokbot(
    *,
    home: Optional[Path] = None,
    config_path: Optional[Path] = None,
    workspace_dir: Optional[Path] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    mcp_url: Optional[str] = None,
    api_key: Optional[str] = None,
    start_daemons: bool = True,
    install_autostart: bool = True,
    scaffold_workspace: bool = True,
    dry_run: bool = False,
    env: Optional[Dict[str, str]] = None,
) -> GrokBotIntegrateResult:
    """Run full GrokBot <-> AitherOS Power Pack integration."""
    h = home or Path.home()
    e = env if env is not None else dict(os.environ)
    info = detect_grokbot_environment(home=h, env=e)

    cfg_path = config_path or info["config_path"]
    ws_dir = workspace_dir or info["default_workspace"]
    aither_dir = h / ".aither"

    signed_in, email, bearer, tier, packs = _read_auth_and_license(aither_dir)
    if api_key:
        bearer = api_key
        signed_in = True
    elif not bearer and e.get("AITHER_API_KEY"):
        bearer = e["AITHER_API_KEY"].strip()
        signed_in = bool(bearer)

    existing_cfg = _load_yaml_safe(cfg_path)
    existing_model = existing_cfg.get("model") if isinstance(existing_cfg.get("model"), dict) else None
    resolved_provider, resolved_model, resolved_url = resolve_provider(
        explicit_provider=provider,
        explicit_model=model,
        explicit_base_url=base_url,
        env=e,
        signed_in=signed_in,
        existing_model_cfg=existing_model,
    )

    target_mcp = (mcp_url or DEFAULT_MCP_URL).strip()
    backup_path, _ = configure_awsh_profile(
        cfg_path,
        provider=resolved_provider,
        model=resolved_model,
        base_url=resolved_url,
        mcp_url=target_mcp,
        bearer_token=bearer,
        dry_run=dry_run,
    )

    warnings: List[str] = []
    autostart_files: List[str] = []
    if install_autostart and (not info["is_systemd"] or info["has_xfce"] or info["is_grokbot_vm"]):
        autostart_files = install_autostart_entries(h, dry_run=dry_run)

    workspace_files: List[str] = []
    if scaffold_workspace:
        workspace_files = scaffold_grokbot_workspace(ws_dir, dry_run=dry_run)

    daemon_up = False
    if start_daemons:
        daemon_up, d_warns = ensure_local_daemons(dry_run=dry_run)
        warnings.extend(d_warns)

    next_steps: List[str] = []
    if not signed_in:
        next_steps.append("Run `adk login` and approve the link in your browser to unlock paid packs and MCP tools.")
    if tier == "free":
        next_steps.append("Upgrade to AitherOS for GrokBot Pro ($29 one-time or Aither Pass $20/mo) at https://aitherium.com/grokbot")
    next_steps.append("Launch `awsh` — local terminal, file, skills, cron, and :8362 harness daemon are ready.")

    return GrokBotIntegrateResult(
        ok=True,
        config_path=str(cfg_path),
        workspace_dir=str(ws_dir),
        provider=resolved_provider,
        model=resolved_model,
        base_url=resolved_url,
        mcp_url=target_mcp,
        signed_in=signed_in,
        account_email=email,
        license_tier=tier,
        entitled_packs=packs,
        toolsets_enabled=True,
        daemon_up=daemon_up,
        autostart_files=autostart_files,
        workspace_files=workspace_files,
        is_systemd=bool(info["is_systemd"]),
        is_grokbot_vm=bool(info["is_grokbot_vm"]),
        backup_path=backup_path,
        dry_run=dry_run,
        warnings=warnings,
        next_steps=next_steps,
    )


def cmd_integrate_grokbot(args: Any) -> int:
    """CLI handler for ``adk integrate grokbot``."""
    tui_dir = getattr(args, "tui_dir", None) or getattr(args, "hermes_dir", None)
    cfg_path = Path(tui_dir) / "config.yaml" if tui_dir else None
    ws_dir = Path(args.workspace) if getattr(args, "workspace", None) else None
    res = integrate_grokbot(
        config_path=cfg_path,
        workspace_dir=ws_dir,
        provider=getattr(args, "provider", None),
        model=getattr(args, "model", None),
        base_url=getattr(args, "base_url", None),
        mcp_url=getattr(args, "mcp_url", None),
        api_key=getattr(args, "api_key", None),
        start_daemons=not getattr(args, "no_daemons", False),
        install_autostart=not getattr(args, "no_autostart", False),
        scaffold_workspace=not getattr(args, "no_skills", False),
        dry_run=bool(getattr(args, "dry_run", False)),
    )

    if getattr(args, "json_output", False):
        print(json.dumps(res.to_dict(), indent=2))
        return 0 if res.ok else 1

    print()
    print("  AitherOS × GrokBot Power Pack Setup")
    print("  ====================================")
    print(f"  Config:        {res.config_path}")
    print(f"  Workspace:     {res.workspace_dir}")
    print(f"  Provider:      {res.provider} ({res.model})")
    if res.base_url:
        print(f"  Endpoint:      {res.base_url}")
    print(f"  Local Tools:   ENABLED (terminal, file, skills, cron, aitheros)")
    print(f"  MCP Gateway:   {res.mcp_url}")
    print(f"  Signed In:     {'yes (' + res.account_email + ')' if res.signed_in and res.account_email else ('yes' if res.signed_in else 'no (run `adk login`)')}")
    print(f"  License Tier:  {res.license_tier}" + (f" ({', '.join(res.entitled_packs)})" if res.entitled_packs else ""))
    print(f"  Daemon :8362:  {'UP' if res.daemon_up else 'not running yet'}")
    if res.autostart_files:
        print(f"  Autostart:     {len(res.autostart_files)} Xfce desktop entry(s) installed")
    if res.workspace_files:
        print(f"  Scaffolded:    {len(res.workspace_files)} starter file(s)")
    if res.warnings:
        print()
        for w in res.warnings:
            print(f"  [!] {w}")
    if res.next_steps:
        print()
        print("  Next:")
        for step in res.next_steps:
            print(f"   - {step}")
    print()
    return 0 if res.ok else 1
