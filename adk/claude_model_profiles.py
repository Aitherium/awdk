"""Standalone pure-Python Claude Code model profile switcher for ``adk claude-model``.

Self-contained replacement/fallback for the optional monorepo profile CLI
so ``adk claude-model list | status | use | restore | check | failover`` works for
every ``pip install awdk`` user outside a source checkout (with ``AITHEROS_ROOT``
unset and no monorepo checkout anywhere on disk).

When a workspace ``claude_profiles.yaml`` (or ``AITHER_CLAUDE_PROFILES_PATH`` or
``~/.aither/claude_profiles.yaml``) is present, profiles are loaded from it; otherwise
the bundled :data:`DEFAULT_PROFILES` catalog is used directly with zero subprocess
or external repo dependencies.
"""

from __future__ import annotations

import copy
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

# Every variable managed by the profile switcher. `use` clears ALL of them first
# so a leftover from a previous profile (or a conflicting ANTHROPIC_API_KEY) can
# never survive a switch.
MANAGED_VARS: Tuple[str, ...] = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "CLAUDE_CODE_EFFORT_LEVEL",
    "CLAUDE_CODE_MAX_CONTEXT_TOKENS",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
    "MAX_THINKING_TOKENS",
    "MAX_MCP_OUTPUT_TOKENS",
    "ENABLE_TOOL_SEARCH",
    "CLAUDE_CODE_DISABLE_ARTIFACT",
)

# All six model scenario vars that must be set together for a complete switch.
MODEL_VARS: Tuple[str, ...] = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)

# Bundled profile catalog (mirrors the default claude_profiles.yaml so
# standalone `pip install awdk` users have full profile switching out of the box).
DEFAULT_PROFILES: Dict[str, Dict[str, Any]] = {
    "anthropic": {
        "transport": "native",
        "description": "Stock Claude Code on Anthropic's own API (clears all overrides)",
        "clears_all": True,
    },
    "fable": {
        "transport": "native",
        "uses_login": True,
        "description": "Real Claude Fable 5.2 on the Anthropic Max login (bypasses the local router)",
        "model": "claude-fable-5-2",
        "fable_model": "claude-fable-5-2",
        "opus_model": "claude-opus-5-5",
        "subagent_model": "claude-fable-5-2",
        "context_window": 1000000,
    },
    "kimi-k3": {
        "transport": "native",
        "description": "Kimi K3 (2.8T MoE, 1M context, thinking always on)",
        "base_url": "https://api.moonshot.ai/anthropic",
        "auth_secret": "MOONSHOT_API_KEY",
        "model": "kimi-k3",
        "context_window": 1048576,
        "effort": "max",
    },
    "kimi-k2.7-code": {
        "transport": "native",
        "description": "Kimi K2.7 Code (256K) — REQUIRES thinking on (Tab), else 400s",
        "base_url": "https://api.moonshot.ai/anthropic",
        "auth_secret": "MOONSHOT_API_KEY",
        "model": "kimi-k2.7-code",
        "context_window": 262144,
        "effort": "max",
        "requires_thinking": True,
    },
    "kimi-k2.7-code-highspeed": {
        "transport": "native",
        "description": "Kimi K2.7 Code high-speed (~5-6x output) — REQUIRES thinking on",
        "base_url": "https://api.moonshot.ai/anthropic",
        "auth_secret": "MOONSHOT_API_KEY",
        "model": "kimi-k2.7-code-highspeed",
        "context_window": 262144,
        "effort": "max",
        "requires_thinking": True,
    },
    "kimi-k2.6": {
        "transport": "native",
        "description": "Kimi K2.6 (thinking optional; lowest latency of the Kimi line)",
        "base_url": "https://api.moonshot.ai/anthropic",
        "auth_secret": "MOONSHOT_API_KEY",
        "model": "kimi-k2.6",
        "context_window": 262144,
        "effort": "high",
    },
    "aither-best": {
        "transport": "bridge",
        "description": "Synonym for aither-orchestrator (via AitherClaudeBridge :8151)",
        "model": "aither-orchestrator",
        "context_window": 32768,
        "effort": "high",
    },
    "aither-fast": {
        "transport": "bridge",
        "description": "gemma4-12b (16k window; usable for agent/API calls via :8151 bridge)",
        "model": "aither-fast",
        "context_window": 16384,
        "effort": "medium",
    },
    "aither-orchestrator": {
        "transport": "bridge",
        "description": "Local Nemotron orchestrator (32k context via AitherClaudeBridge :8151)",
        "model": "aither-orchestrator",
        "context_window": 32768,
        "effort": "high",
    },
    "aither-tiny": {
        "transport": "bridge",
        "description": "Bonsai 2 (bonsai2-27b ternary, 16k/slot via :8151 bridge)",
        "model": "aither-tiny",
        "context_window": 16384,
        "effort": "medium",
    },
    "bonsai2": {
        "transport": "bridge",
        "description": "Bonsai 2 27B ternary (PQ2_0, 16k/slot; selectable agent brain)",
        "model": "bonsai2",
        "context_window": 16384,
        "effort": "medium",
    },
    "deepseek-pro": {
        "transport": "native",
        "description": "DeepSeek V4 Pro (reasoning), direct Anthropic-compatible API",
        "base_url": "https://api.deepseek.com/anthropic",
        "auth_secret": "DEEPSEEK_API_KEY",
        "model": "deepseek-v4-pro",
        "haiku_model": "deepseek-flash",
        "context_window": 262144,
        "effort": "max",
    },
    "openrouter": {
        "transport": "native",
        "description": "DeepSeek V4.1 Flash via OpenRouter (1M context)",
        "base_url": "https://openrouter.ai/api",
        "auth_secret": "OPENROUTER_API_KEY",
        "model": "deepseek/deepseek-v4.1-flash[1m]",
        "haiku_model": "deepseek/deepseek-v4.1-flash",
        "context_window": 786432,
        "effort": "max",
    },
    "deepseek-flash": {
        "transport": "native",
        "description": "DeepSeek V4 Flash (fast), direct Anthropic-compatible API",
        "base_url": "https://api.deepseek.com/anthropic",
        "auth_secret": "DEEPSEEK_API_KEY",
        "model": "deepseek-flash",
        "context_window": 262144,
        "effort": "high",
    },
}

_FAILOVER_CHAIN = [
    "deepseek-flash",
    "deepseek-pro",
    "kimi-k2.6",
    "kimi-k3",
    "aither-best",
    "anthropic",
]

_WORKFLOW_ALIASES = {
    "plan": "anthropic",
    "code": "deepseek-flash",
    "reason": "deepseek-pro",
    "kimi": "kimi-k3",
    "local": "aither-best",
    "fast": "aither-fast",
}


# ─────────────────────────────────────────────────────────────────────────────
# Paths & discovery (works both inside monorepo and in standalone pip install)
# ─────────────────────────────────────────────────────────────────────────────


def _default_bridge_url() -> str:
    return os.environ.get("AITHER_BRIDGE_URL", "http://127.0.0.1:8151").rstrip("/")


def _token_path() -> Path:
    override = os.environ.get("AITHER_BRIDGE_TOKEN_PATH", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".aither" / "claude_bridge_token"


def _snapshot_path() -> Path:
    override = os.environ.get("CLAUDE_BRAIN_SNAPSHOT_PATH", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".claude" / "brain-snapshot.json"


def _find_monorepo_root() -> Optional[Path]:
    """Return the AitherOS monorepo root if present on disk, else None."""
    candidates = []
    env_root = os.environ.get("AITHEROS_ROOT", "").strip()
    if env_root:
        candidates.append(Path(env_root))
    here = Path(__file__).resolve()
    if len(here.parents) > 2:
        candidates.append(here.parents[2])
    if len(here.parents) > 1:
        candidates.append(here.parents[1])
    candidates.append(Path.cwd())
    for root in candidates:
        if (root / "AitherOS" / "config" / "claude_profiles.yaml").is_file():
            return root
    return None


def find_profiles_yaml() -> Optional[Path]:
    """Locate a ``claude_profiles.yaml`` file if available, else None."""
    explicit = os.environ.get("AITHER_CLAUDE_PROFILES_PATH", "").strip()
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
    root = _find_monorepo_root()
    if root is not None:
        candidate = root / "AitherOS" / "config" / "claude_profiles.yaml"
        if candidate.is_file():
            return candidate
    user_yaml = Path.home() / ".aither" / "claude_profiles.yaml"
    if user_yaml.is_file():
        return user_yaml
    return None


def load_profiles() -> Dict[str, Dict[str, Any]]:
    """Load profile definitions from YAML when present, else bundled defaults."""
    yaml_path = find_profiles_yaml()
    if yaml_path is not None:
        try:
            import yaml

            with open(yaml_path, "r", encoding="utf-8") as handle:
                data = yaml.safe_load(handle) or {}
            profiles = data.get("profiles")
            if isinstance(profiles, dict) and profiles:
                return profiles
        except Exception:  # noqa: BLE001 — fall back to bundled defaults cleanly
            pass
    return copy.deepcopy(DEFAULT_PROFILES)


def settings_path(project: bool = False) -> Path:
    """Resolve Claude Code settings path (global or project-local)."""
    if project:
        return Path.cwd() / ".claude" / "settings.local.json"
    override = os.environ.get("CLAUDE_SETTINGS_PATH", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".claude" / "settings.json"


def read_settings(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError) as exc:
        print(f"Cannot parse {path}: {exc}", file=sys.stderr)
        raise SystemExit(2)


def write_settings(path: Path, data: Dict[str, Any]) -> None:
    """Write settings atomically so a crash never leaves a half-written JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent), delete=False, suffix=".tmp"
    )
    try:
        with handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.replace(handle.name, path)
    except BaseException:
        try:
            os.unlink(handle.name)
        except OSError as exc:
            print(f"warning: could not remove temp file {handle.name}: {exc}", file=sys.stderr)
        raise


# ─────────────────────────────────────────────────────────────────────────────
# Credentials & bridge helpers
# ─────────────────────────────────────────────────────────────────────────────


def read_bridge_token() -> Optional[str]:
    if os.environ.get("AITHER_BRIDGE_TOKEN"):
        return os.environ["AITHER_BRIDGE_TOKEN"].strip()
    tp = _token_path()
    if tp.exists():
        try:
            token = tp.read_text(encoding="utf-8").strip()
            if token:
                return token
        except OSError as exc:
            print(f"warning: cannot read {tp}: {exc}", file=sys.stderr)
    return None


def provision_token(force: bool = False) -> str:
    """Create a local bridge token if one does not already exist."""
    existing = read_bridge_token()
    tp = _token_path()
    if existing and not force:
        return existing
    token = "aither_bridge_" + secrets.token_urlsafe(32)
    tp.parent.mkdir(parents=True, exist_ok=True)
    tp.write_text(token + "\n", encoding="utf-8")
    try:
        os.chmod(tp, 0o600)
    except OSError:
        pass
    print(f"Wrote bridge token -> {tp}")
    return token


def _read_optional_vault(name: str) -> Optional[str]:
    """Best-effort vault lookup ONLY when running inside a monorepo checkout."""
    root = _find_monorepo_root()
    if root is None:
        return None
    aitheros_dir = root / "AitherOS"
    if not (aitheros_dir / "lib" / "agents" / "AitherSecretsClient.py").is_file():
        return None
    try:
        if str(aitheros_dir) not in sys.path:
            sys.path.insert(0, str(aitheros_dir))
        from lib.agents.AitherSecretsClient import get_secret  # type: ignore

        val = get_secret(name, None)
        return val.strip() if val else None
    except Exception:  # noqa: BLE001
        return None


def resolve_auth(profile: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """Resolve the credential for ``profile``. Returns ``(token, source)``."""
    if profile.get("transport") == "bridge":
        token = read_bridge_token()
        return (token, "bridge token" if token else "MISSING")

    secret_name = profile.get("auth_secret")
    if not secret_name:
        return (None, "none required")

    env_value = os.environ.get(secret_name, "").strip()
    if env_value:
        return (env_value, f"env {secret_name}")

    vault_value = _read_optional_vault(secret_name)
    if vault_value:
        return (vault_value, f"vault {secret_name}")

    return (None, f"MISSING ({secret_name})")


def _bridge_healthy(bridge_url: Optional[str] = None) -> bool:
    url = (bridge_url or _default_bridge_url()).rstrip("/")
    try:
        with urllib.request.urlopen(f"{url}/health", timeout=5) as resp:
            data = json.load(resp)
            return data.get("status") == "healthy"
    except Exception:  # noqa: BLE001
        return False


def _start_bridge_if_available() -> int:
    """Start the local translation bridge when running inside a monorepo checkout."""
    root = _find_monorepo_root()
    if root is None or not (root / "AitherOS" / "services" / "inference" / "AitherClaudeBridge.py").is_file():
        print(
            "AitherClaudeBridge is not bundled in standalone awdk.\n"
            "Run from the AitherOS monorepo (or point AITHER_BRIDGE_URL at a running bridge),\n"
            "or choose a direct native profile (e.g. deepseek-flash, deepseek-pro, kimi-k3, anthropic).",
            file=sys.stderr,
        )
        return 1

    compose_env = root / ".DEPLOYMENT" / "compose" / ".env"
    env = dict(os.environ)
    if compose_env.exists():
        for line in compose_env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, val = line.partition("=")
                env[key.strip()] = val.strip().strip("\"'")

    token = read_bridge_token() or provision_token()
    env["AITHER_BRIDGE_TOKEN"] = token
    env["AITHER_MICROSCHEDULER_URL"] = env.get(
        "AITHER_MICROSCHEDULER_URL", "https://127.0.0.1:8150"
    )
    env["AITHER_BRIDGE_HOST"] = "127.0.0.1"
    env["AITHER_BRIDGE_PORT"] = "8151"
    env.pop("AITHER_DOCKER_MODE", None)

    log = Path(tempfile.gettempdir()) / "aither-claude-bridge.log"
    with open(log, "ab") as handle:
        subprocess.Popen(
            [sys.executable, "-m", "services.inference.AitherClaudeBridge"],
            cwd=str(root / "AitherOS"),
            env=env,
            stdout=handle,
            stderr=handle,
        )
    bridge_url = _default_bridge_url()
    print(f"Bridge starting on {bridge_url}  (log: {log})")
    print("Waiting for health...")
    for _ in range(40):
        time.sleep(1)
        if _bridge_healthy(bridge_url):
            print("Bridge is HEALTHY.")
            return 0
    print("Bridge did not become healthy in 40s. Check the log.", file=sys.stderr)
    return 1


# ─────────────────────────────────────────────────────────────────────────────
# Snapshots & probing
# ─────────────────────────────────────────────────────────────────────────────


def _active_profile_name(profiles: Dict[str, Dict[str, Any]], project: bool = False) -> Optional[str]:
    env = read_settings(settings_path(project)).get("env") or {}
    model = env.get("ANTHROPIC_MODEL")
    base = env.get("ANTHROPIC_BASE_URL")
    if not model and not base:
        return "anthropic"
    for name, profile in profiles.items():
        if profile.get("clears_all"):
            continue
        if profile.get("model") == model:
            return name
    return None


def _snapshot_save(path: Path, env: Dict[str, Any]) -> None:
    saved = {v: env[v] for v in MANAGED_VARS if env.get(v) is not None}
    snap = _snapshot_path()
    try:
        snap.parent.mkdir(parents=True, exist_ok=True)
        snap.write_text(
            json.dumps({"settings_path": str(path), "env": saved}, indent=2),
            encoding="utf-8",
        )
    except OSError:
        print("  note  could not save a brain snapshot (restore unavailable)")


def _probe_brain(
    base_url: str, token: str, model: str, timeout: float
) -> Tuple[bool, str]:
    """One real Anthropic-protocol turn against a target brain."""
    body = json.dumps({
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "Reply with the single word: ready"}],
        "tools": [{
            "name": "ping",
            "description": "Answer a ping",
            "input_schema": {
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
                "required": ["ok"],
            },
        }],
    }).encode()

    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/messages",
        data=body,
        headers={
            "content-type": "application/json",
            "x-api-key": token,
            "authorization": f"Bearer {token}",
            "anthropic-version": "2023-06-01",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        return False, f"  FAIL  HTTP {exc.code}: {detail}"
    except Exception as exc:  # noqa: BLE001
        return False, f"  FAIL  cannot reach {base_url}: {exc}"

    served = payload.get("model")
    blocks = payload.get("content") or []
    kinds = [b.get("type") for b in blocks]
    line = f"  ok    live turn answered by '{served}' (blocks: {kinds})"
    if served and model and served not in (model, model.split("[")[0]):
        line += f"\n  note  requested '{model}' but '{served}' served it (upstream reroute)"
    return True, line


def _warn_shell_overrides() -> None:
    stale = [v for v in MANAGED_VARS if os.environ.get(v)]
    if stale:
        print(
            "\n  ! These are also set in your SHELL and may conflict:\n"
            f"    {', '.join(stale)}\n"
            "    Unset them in your profile/user environment."
        )


# ─────────────────────────────────────────────────────────────────────────────
# Subcommands
# ─────────────────────────────────────────────────────────────────────────────


def cmd_list(args: Any = None) -> int:
    profiles = load_profiles()
    project = bool(getattr(args, "project", False))
    active = _active_profile_name(profiles, project=project)
    print(f"{'':2}{'PROFILE':28} {'TRANSPORT':10} {'CONTEXT':>9}  DESCRIPTION")
    for name, profile in profiles.items():
        marker = "*" if name == active else " "
        window = profile.get("context_window")
        window_text = f"{window:,}" if window else "-"
        print(
            f"{marker} {name:28} {profile.get('transport', '?'):10} "
            f"{window_text:>9}  {profile.get('description', '')}"
        )
    print("\n* = currently active.  Switch with: adk claude-model use <profile>")
    return 0


def cmd_status(args: Any = None) -> int:
    profiles = load_profiles()
    project = bool(getattr(args, "project", False))
    path = settings_path(project)
    env = read_settings(path).get("env") or {}
    active = _active_profile_name(profiles, project=project)

    print(f"settings: {path}")
    print(f"profile:  {active or 'custom / unrecognised'}")
    if not env:
        print("No overrides set — stock Claude Code on Anthropic's API.")
        return 0

    missing = [v for v in MODEL_VARS if not env.get(v)]
    for var in MANAGED_VARS:
        value = env.get(var)
        if not value:
            continue
        if "TOKEN" in var or "KEY" in var:
            value = value[:12] + "…" if len(value) > 12 else "set"
        print(f"  {var:34} {value}")

    if missing:
        print(
            f"\n  ! INCOMPLETE — {len(missing)} model var(s) unset: {', '.join(missing)}\n"
            "    Those scenarios (subagents / background tasks) will fail while\n"
            "    the main chat appears to work. Re-run `adk claude-model use <profile>` to fix."
        )
        return 1
    return 0


def cmd_restore(_args: Any = None) -> int:
    snap_file = _snapshot_path()
    if not snap_file.exists():
        print("No brain snapshot found — nothing to restore.")
        return 1
    try:
        snap = json.loads(snap_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"Cannot read snapshot {snap_file}: {exc}", file=sys.stderr)
        return 1
    path = Path(snap.get("settings_path") or settings_path(False))
    settings = read_settings(path)
    env = dict(settings.get("env") or {})
    for var in MANAGED_VARS:
        env.pop(var, None)
    for var, value in (snap.get("env") or {}).items():
        env[var] = value
    if env:
        settings["env"] = env
    else:
        settings.pop("env", None)
    write_settings(path, settings)
    print(f"Restored the previous brain ({len(snap.get('env') or {})} vars) in {path}")
    print("Restart Claude Code, or /resume the session, for this to take effect.")
    return 0


def cmd_use(args: Any) -> int:
    name = (getattr(args, "profile", "") or "").strip()
    if not name:
        print("Usage: adk claude-model use <profile>", file=sys.stderr)
        return 2

    profiles = load_profiles()
    if name not in profiles:
        print(f"Unknown profile '{name}'. Known: {', '.join(profiles)}", file=sys.stderr)
        return 2
    profile = profiles[name]

    if profile.get("uses_login"):
        print(
            f"REFUSING: '{name}' is a session-only login profile. Launch it with a\n"
            f"session-scoped launcher or `--model-profile {name}`.",
            file=sys.stderr,
        )
        return 3

    project = bool(getattr(args, "project", False))
    force = bool(getattr(args, "force", False))
    timeout = float(getattr(args, "timeout", 60.0) or 60.0)
    bridge_override = getattr(args, "bridge_url", None)

    path = settings_path(project)
    settings = read_settings(path)
    env = dict(settings.get("env") or {})
    env_before = dict(env)

    # Always clear every managed var first so stale values cannot leak across switches.
    for var in MANAGED_VARS:
        env.pop(var, None)

    if profile.get("clears_all"):
        _snapshot_save(path, env_before)
        if env:
            settings["env"] = env
        else:
            settings.pop("env", None)
        write_settings(path, settings)
        print(f"Restored stock Claude Code (cleared {len(MANAGED_VARS)} vars) in {path}")
        print("Restart Claude Code for this to take effect.")
        return 0

    is_bridge = profile.get("transport") == "bridge"
    base_url = (bridge_override or _default_bridge_url()) if is_bridge else str(profile["base_url"])

    if is_bridge and not force and not _bridge_healthy(base_url):
        print("Bridge not running. Attempting to start it...")
        rc = _start_bridge_if_available()
        if rc != 0:
            return rc

    token, source = resolve_auth(profile)
    if not token:
        if is_bridge:
            token = provision_token()
            source = "bridge token"
        else:
            print(
                f"Cannot resolve credential for '{name}': {source}.\n"
                f"Export {profile.get('auth_secret')} in your environment and retry.",
                file=sys.stderr,
            )
            return 1

    model = str(profile["model"])
    if not force:
        ok, detail = _probe_brain(base_url, token, model, min(timeout, 60.0))
        if not ok:
            print(f"REFUSED — '{name}' did not answer a live turn; nothing written.")
            print(detail)
            print("The current brain is untouched, so this session is safe.")
            print("(--force to switch anyway; `adk claude-model restore` flips back.)")
            return 1
        print(f"  ok    pre-flight: '{name}' answered a live turn")

    env["ANTHROPIC_BASE_URL"] = base_url
    env["ANTHROPIC_AUTH_TOKEN"] = token
    env["CLAUDE_CODE_DISABLE_ARTIFACT"] = "1"

    env["ANTHROPIC_MODEL"] = model
    env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = str(profile.get("opus_model") or model)
    env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = str(profile.get("sonnet_model") or model)
    env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = str(
        profile.get("haiku_model") or profile.get("subagent_model") or model
    )
    env["ANTHROPIC_DEFAULT_FABLE_MODEL"] = str(profile.get("fable_model") or model)
    env["CLAUDE_CODE_SUBAGENT_MODEL"] = str(
        profile.get("subagent_model") or profile.get("haiku_model") or model
    )

    win = int(profile.get("context_window") or 200000)
    env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(win)
    env["CLAUDE_CODE_EFFORT_LEVEL"] = str(profile.get("effort") or "high")

    small_window = 131072
    if win <= small_window:
        env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(win)
        env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(max(1024, min(8192, win // 4)))
        env["MAX_MCP_OUTPUT_TOKENS"] = str(max(1024, min(8192, win // 8)))
        if profile.get("requires_thinking") or win >= 32768:
            env["MAX_THINKING_TOKENS"] = str(max(1024, min(8192, win // 8)))

    if is_bridge or win <= small_window:
        env["ENABLE_TOOL_SEARCH"] = "true"

    _snapshot_save(path, env_before)
    settings["env"] = env
    write_settings(path, settings)

    print(f"Switched to '{name}'  ({profile.get('description', '')})")
    print(f"  settings   {path}")
    print(f"  base_url   {base_url}")
    print(f"  model      {model}   (all {len(MODEL_VARS)} model vars set)")
    print(f"  context    {win:,}")
    if "CLAUDE_CODE_MAX_CONTEXT_TOKENS" in env:
        print(f"  max input  {int(env['CLAUDE_CODE_MAX_CONTEXT_TOKENS']):,}")
        print(f"  max output {int(env['CLAUDE_CODE_MAX_OUTPUT_TOKENS']):,}")
    else:
        print("  budget     provider default (window is large enough)")
    print(f"  tool search {env.get('ENABLE_TOOL_SEARCH', '(unset)')}")
    print(f"  effort     {env['CLAUDE_CODE_EFFORT_LEVEL']}")
    print(f"  credential {source}")
    print("  snapshot   saved — restore with: adk claude-model restore")

    if profile.get("requires_thinking"):
        print(
            "\n  ! This model REQUIRES thinking enabled. Press Tab in Claude Code\n"
            "    until 'Thinking on' shows, or every request 400s."
        )
    if is_bridge:
        print("\n  Bridge must be running:  adk claude-model bridge status")

    _warn_shell_overrides()
    print("\n  Next: restart Claude Code for the switch to take effect.")
    return 0


def cmd_check(args: Any) -> int:
    profiles = load_profiles()
    project = bool(getattr(args, "project", False))
    timeout = float(getattr(args, "timeout", 120.0) or 120.0)
    path = settings_path(project)
    env = read_settings(path).get("env") or {}
    active = _active_profile_name(profiles, project=project)

    if not env.get("ANTHROPIC_BASE_URL"):
        print("No profile active — stock Claude Code. Nothing to check.")
        return 0

    base_url = env["ANTHROPIC_BASE_URL"].rstrip("/")
    token = env.get("ANTHROPIC_AUTH_TOKEN") or ""
    model = env.get("ANTHROPIC_MODEL") or ""
    print(f"Checking profile '{active}' -> {base_url} ({model})")

    missing = [v for v in MODEL_VARS if not env.get(v)]
    if missing:
        print(f"  FAIL  incomplete config, unset: {', '.join(missing)}")
        return 1
    print(f"  ok    all {len(MODEL_VARS)} model vars set")

    ok, detail = _probe_brain(base_url, token, model, timeout)
    print(detail)
    if not ok:
        if active and (profiles.get(active) or {}).get("transport") == "bridge":
            print("        Is the bridge running?  adk claude-model bridge status")
        return 1
    print("PASS")
    return 0


def cmd_bridge(args: Any) -> int:
    action = getattr(args, "bridge_action", "status")
    bridge_url = _default_bridge_url()
    if action == "start":
        if _bridge_healthy(bridge_url):
            print(f"Bridge already healthy at {bridge_url}")
            return 0
        return _start_bridge_if_available()
    if action == "status":
        try:
            with urllib.request.urlopen(f"{bridge_url}/bridge/status", timeout=10) as r:
                status = json.load(r)
            print(json.dumps(status, indent=2))
            return 0
        except Exception as exc:  # noqa: BLE001
            print(f"Bridge not reachable at {bridge_url}: {exc}")
            return 1
    if action == "stop":
        if sys.platform == "win32":
            subprocess.run(
                [
                    "powershell", "-NoProfile", "-Command",
                    "Get-Process python -ErrorAction SilentlyContinue | "
                    "Where-Object { $_.CommandLine -like '*AitherClaudeBridge*' } | "
                    "Stop-Process -Force",
                ],
                capture_output=True,
                check=False,
            )
        else:
            subprocess.run(["pkill", "-f", "AitherClaudeBridge"], capture_output=True, check=False)
        print("Bridge stopped (if it was running).")
        return 0
    print(f"Unknown bridge action: {action}", file=sys.stderr)
    return 2


def cmd_auto(args: Any) -> int:
    profile = (getattr(args, "profile", "") or "").strip()
    if not profile:
        print("Usage: adk claude-model auto <profile>", file=sys.stderr)
        return 2

    profiles = load_profiles()
    if profile not in profiles:
        print(f"Unknown profile '{profile}'. Known: {', '.join(profiles)}", file=sys.stderr)
        return 2

    is_bridge = profiles[profile].get("transport") == "bridge"
    if is_bridge:
        print("[1/3] Ensuring bridge is running...")
        if not _bridge_healthy():
            rc = _start_bridge_if_available()
            if rc != 0:
                return rc
        else:
            print(f"      Bridge already healthy at {_default_bridge_url()}")

    step = 2 if is_bridge else 1
    total = 3 if is_bridge else 2
    print(f"[{step}/{total}] Switching to '{profile}'...")
    rc = cmd_use(args)
    if rc != 0:
        return rc

    if is_bridge:
        print("[3/3] Verifying round-trip...")
        rc = cmd_check(type("A", (), {"timeout": 120.0, "project": getattr(args, "project", False)})())
        if rc != 0:
            print("  Verification failed — profile is set but may not work.")
            return rc
    else:
        print(f"[{step + 1}/{total}] Native provider — no bridge check needed.")

    print(f"\n  DONE. '{profile}' is live and verified.")
    print("  Restart Claude Code to use it.")
    return 0


def cmd_failover(args: Any) -> int:
    if not (getattr(args, "yes", False) or os.environ.get("AITHER_ALLOW_AUTO_FAILOVER")):
        print(
            "REFUSING: automatic backend failover is disabled.\n"
            "\n"
            "It switches by writing a PERSISTENT override into settings.json, which\n"
            "outranks session-scoped launchers and survives closing the terminal.\n"
            "\n"
            "Override for a one-off, deliberate run:\n"
            "    adk claude-model failover --yes\n"
            "    (or AITHER_ALLOW_AUTO_FAILOVER=1)",
            file=sys.stderr,
        )
        return 3

    print("Failover: testing current profile...")
    if cmd_check(type("A", (), {"timeout": 30.0, "project": False})()) == 0:
        print("Current profile works. No failover needed.")
        return 0

    print("Current profile FAILED. Walking failover chain...")
    for profile in _FAILOVER_CHAIN:
        print(f"  Trying '{profile}'...", end=" ", flush=True)
        use_args = type("A", (), {"profile": profile, "project": False, "force": False, "timeout": 30.0})()
        if cmd_use(use_args) != 0:
            print("skip (can't switch)")
            continue
        if cmd_check(type("A", (), {"timeout": 30.0, "project": False})()) == 0:
            print("OK!")
            print(f"\n  Failover complete → '{profile}'")
            print("  Restart Claude Code to use it.")
            return 0
        print("FAIL")
    print("\n  All profiles failed. Check your API keys and network.")
    return 1


def cmd_workflow(alias: str, args: Any) -> int:
    profile = _WORKFLOW_ALIASES.get(alias)
    if not profile:
        print(f"Unknown workflow alias: {alias}", file=sys.stderr)
        print(f"Available: {', '.join(_WORKFLOW_ALIASES.keys())}", file=sys.stderr)
        return 2
    print(f"  [{alias}] → switching to '{profile}'")
    use_args = type(
        "A",
        (),
        {
            "profile": profile,
            "project": getattr(args, "project", False),
            "force": getattr(args, "force", False),
            "timeout": getattr(args, "timeout", 60.0),
            "bridge_url": getattr(args, "bridge_url", None),
        },
    )()
    rc = cmd_use(use_args)
    if rc == 0:
        print(f"\n  SWITCHED: {alias} → {profile}")
    return rc


def _print_help() -> None:
    print("Usage: adk claude-model <command>")
    print()
    print("Workflow shortcuts:")
    print("  plan                  → Anthropic (architecture, design, review)")
    print("  code                  → DeepSeek Flash (fast ultracode)")
    print("  reason                → DeepSeek Pro (deep reasoning)")
    print("  kimi                  → Kimi K3 (1M context, thinking always on)")
    print("  local                 → Local AitherOS orchestrator")
    print("  fast                  → Local fast model")
    print()
    print("Commands:")
    print("  list                  Show available model profiles")
    print("  use <profile>         Switch Claude Code to a profile")
    print("  status                Show the active profile")
    print("  restore               Flip back to the previously saved profile")
    print("  check                 Prove the active profile answers a real turn")
    print("  bridge start|status|stop   Manage the translation bridge")
    print("  auto <profile>        One-shot: start bridge + switch + verify")
    print("  failover              Try current profile; if broken, switch to next working one")


def cmd_claude_model(args: Any) -> int:
    sub = getattr(args, "claude_model_command", None)
    try:
        if sub == "list":
            return cmd_list(args)
        if sub == "use":
            return cmd_use(args)
        if sub == "status":
            return cmd_status(args)
        if sub == "restore":
            return cmd_restore(args)
        if sub == "check":
            return cmd_check(args)
        if sub == "bridge":
            return cmd_bridge(args)
        if sub == "auto":
            return cmd_auto(args)
        if sub == "failover":
            return cmd_failover(args)
        if sub == "watch":
            print("`adk claude-model watch` is not implemented.", file=sys.stderr)
            print(
                "Use `adk claude-model failover` — it tests the active profile and "
                "switches to the next working provider.",
                file=sys.stderr,
            )
            return 2
        if sub in _WORKFLOW_ALIASES:
            return cmd_workflow(sub, args)
        _print_help()
        return 1
    except KeyboardInterrupt:
        print()
        return 130
