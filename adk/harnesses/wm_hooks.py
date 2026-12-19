"""World Models v2 hooks for ``awsh`` / ``hookd`` (PreToolUse risk gate + PostToolUse tap).

Stdlib-only at import time (no ``torch``, ``numpy``, or ``httpx``) so ``hookd.py``
workers stay small and fast.

Features
--------
1. **PreToolUse risk gate** (:func:`pre_tool_use_wm_check`):
   - Runs ONLY for mutating / high-impact tool calls (shell writes, deploys,
     fleet SSH, DB/file deletions, direct file mutations) and ONLY when enabled
     via ``awsettings`` / env / explicit config (``wm_pretool_mode`` in
     ``{"off", "warn", "card"}``; defaults to ``"warn"`` when enabled).
   - Queries the fast ``"AWWM"`` v2 rollout plane (``AITHER_WM_FAST_URL``,
     default ``http://127.0.0.1:8126/v1/worldmodel/rollout``) with
     ``risk_mode="cvar"`` and ``cvar_alpha=0.25`` under a strict ``< 5 ms``
     client timeout.
   - Fails open with structured telemetry if the fast plane is unreachable or
     times out so hooks never brick a harness.
   - When ``cvar_score < risk_threshold`` or ``ood_surprise > surprise_threshold``:
     - ``"warn"`` mode returns a structured soft-warning note naming the
       predicted failure risk.
     - ``"card"`` mode emits a Decision Card payload compatible with
       ``daemon.py``'s ``surprise_source`` (and optionally writes to the
       surprise ledger + in-memory attention cache).

2. **PostToolUse async transition tap** (:func:`post_tool_use_wm_tap`):
   - Non-blocking (bounded ``queue.Queue`` + single daemon worker thread; never
     adds network or disk latency to hook return).
   - Emits hashed ``(pre_state_digest, tool_sig, post_state_digest, reward,
     latency_ms)`` transitions to ``AITHER_WORLD_MODEL_URL`` (``/domain/observe``)
     or appends to the local JSONL spool ``~/.aither/wm_transitions.jsonl``
     when offline / unreachable.
"""

from __future__ import annotations

import dataclasses
import hashlib
import http.client
import json
import math
import os
import queue
import re
import socket
import ssl
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

DEFAULT_WM_FAST_URL = "http://127.0.0.1:8126/v1/worldmodel/rollout"
DEFAULT_WM_SPOOL_PATH = Path.home() / ".aither" / "wm_transitions.jsonl"
AWSETTINGS_WORLD_MODEL_PATH = Path.home() / ".aither" / "world-model.json"
AWSETTINGS_WM_HOOKS_PATH = Path.home() / ".aither" / "awsettings" / "wm-hooks.json"
HOOKD_CONFIG_PATH = Path.home() / ".aither" / "hookd" / "config.json"

VALID_PRETOOL_MODES = ("off", "warn", "card")
MAX_PRETOOL_TIMEOUT_MS = 4.9
DEFAULT_PRETOOL_TIMEOUT_MS = 4.5
DEFAULT_CVAR_ALPHA = 0.25
DEFAULT_RISK_THRESHOLD = -0.25
DEFAULT_SURPRISE_THRESHOLD = 1.5
DEFAULT_LATENT_DIM = 32
DEFAULT_ACTION_DIM = 8
DEFAULT_BATCH = 4
DEFAULT_HORIZON = 4
DEFAULT_NUM_MODES = 4

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})

# ----------------------------------------------------------------- tool impact

_READ_ONLY_TOOLS = frozenset(
    {
        "read",
        "read_file",
        "view_file",
        "view_file_outline",
        "view_code_item",
        "glob",
        "grep",
        "grep_search",
        "find_by_name",
        "ls",
        "list_dir",
        "websearch",
        "webfetch",
        "search_web",
        "read_board",
        "list_resources",
        "read_resource",
        "list_plugin_accounts",
        "search_marketplace",
    }
)

_SHELL_TOOLS = frozenset(
    {
        "bash",
        "run_command",
        "shell",
        "exec",
        "terminal",
        "powershell",
        "pwsh",
        "command",
        "sh",
        "zsh",
    }
)

_DIRECT_WRITE_TOOLS = frozenset(
    {
        "write",
        "write_file",
        "write_to_file",
        "edit",
        "edit_file",
        "multiedit",
        "replace_file_content",
        "multi_replace_file_content",
        "notebookedit",
        "patch",
        "apply_patch",
    }
)

_RE_DB_DELETE = re.compile(
    r"\b(?:drop\s+(?:table|database|schema|index|view)|truncate\s+table|delete\s+from)\b",
    re.IGNORECASE,
)
_RE_DB_MUTATE = re.compile(
    r"\b(?:insert\s+into|update\s+\S+\s+set|alter\s+table|create\s+table)\b",
    re.IGNORECASE,
)
_RE_FILE_DELETE = re.compile(
    r"(?:^|[;&|(\s])(?:rm\s+|rmdir\s+|unlink\s+|shred\s+|mkfs\b|dd\s+if=|del\s+/|remove-item\b)",
    re.IGNORECASE,
)
_RE_FLEET_SSH = re.compile(
    r"(?:^|[;&|(\s])(?:ssh\s+|scp\s+|rsync\s+|sftp\s+|aither_node_ssh\b|pdsh\b|awrun\s+.*--(?:node|remote)\b)",
    re.IGNORECASE,
)
_RE_DEPLOY = re.compile(
    r"(?:^|[;&|(\s])(?:"
    r"kubectl\s+(?:apply|delete|rollout|patch|scale)\b|"
    r"helm\s+(?:upgrade|install|uninstall|rollback)\b|"
    r"terraform\s+(?:apply|destroy)\b|"
    r"(?:docker|podman)\s+(?:rm|rmi|push|deploy|compose\s+up|system\s+prune|play)\b|"
    r"systemctl\s+(?:restart|stop|disable|mask|start|reload)\b|"
    r"git\s+(?:push|reset\s+--hard|clean\s+-[a-zA-Z]*f|rebase|branch\s+-D)\b|"
    r"(?:awdeploy|deploy)\b"
    r")",
    re.IGNORECASE,
)
_RE_SHELL_WRITE = re.compile(
    r"(?:>>|(?<!2)>\s*[^&\s]|"
    r"(?:^|[;&|(\s])(?:tee\s+|sed\s+-i\b|chmod\s+|chown\s+|mv\s+|cp\s+|touch\s+|mkdir\s+|"
    r"curl\b.*(?:-X\s*(?:POST|PUT|PATCH|DELETE)\b|--data\b|-d\s)))",
    re.IGNORECASE,
)

_CATEGORY_SEVERITY = {
    "db_delete": 0.95,
    "file_delete": 0.90,
    "deploy": 0.85,
    "fleet_ssh": 0.80,
    "db_write": 0.70,
    "shell_write": 0.65,
    "file_write": 0.55,
    "read_only": 0.0,
    "shell_read_only": 0.0,
    "low_impact": 0.0,
}


# ---------------------------------------------------------------------- config


@dataclasses.dataclass
class WmHooksConfig:
    """Resolved feature flags and client parameters for World Models v2 hooks."""

    enabled: bool = False
    wm_pretool_mode: str = "off"
    wm_tap_enabled: bool = False
    fast_url: str = DEFAULT_WM_FAST_URL
    world_model_url: str = ""
    wm_token: str = ""
    spool_path: Path = DEFAULT_WM_SPOOL_PATH
    timeout_ms: float = DEFAULT_PRETOOL_TIMEOUT_MS
    cvar_alpha: float = DEFAULT_CVAR_ALPHA
    risk_threshold: float = DEFAULT_RISK_THRESHOLD
    surprise_threshold: float = DEFAULT_SURPRISE_THRESHOLD
    horizon: int = DEFAULT_HORIZON
    num_modes: int = DEFAULT_NUM_MODES
    batch: int = DEFAULT_BATCH
    latent_dim: int = DEFAULT_LATENT_DIM
    action_dim: int = DEFAULT_ACTION_DIM
    emit_to_surprise_ledger: bool = True
    surprise_ledger_path: Optional[Path] = None

    def __post_init__(self) -> None:
        mode = str(self.wm_pretool_mode or "").strip().lower()
        if mode not in VALID_PRETOOL_MODES:
            mode = "warn" if self.enabled else "off"
        self.wm_pretool_mode = mode
        if mode in ("warn", "card"):
            self.enabled = True
        self.fast_url = normalize_fast_rollout_url(self.fast_url)
        self.timeout_ms = clamp_pretool_timeout_ms(self.timeout_ms)
        self.cvar_alpha = max(0.01, min(1.0, float(self.cvar_alpha)))
        self.risk_threshold = float(self.risk_threshold)
        self.surprise_threshold = float(self.surprise_threshold)
        self.horizon = max(1, min(20, int(self.horizon)))
        self.num_modes = max(1, int(self.num_modes))
        self.batch = max(self.num_modes, int(self.batch))
        if self.batch % self.num_modes != 0:
            self.batch = ((self.batch + self.num_modes - 1) // self.num_modes) * self.num_modes
        self.latent_dim = max(4, int(self.latent_dim))
        self.action_dim = max(1, int(self.action_dim))
        self.spool_path = Path(self.spool_path)
        if self.surprise_ledger_path is not None:
            self.surprise_ledger_path = Path(self.surprise_ledger_path)


def normalize_fast_rollout_url(url: str) -> str:
    """Ensure ``fast_url`` targets ``/v1/worldmodel/rollout`` when given a base URL."""
    raw = str(url or "").strip() or DEFAULT_WM_FAST_URL
    parsed = urllib.parse.urlsplit(raw)
    if not parsed.scheme:
        raw = "http://" + raw
        parsed = urllib.parse.urlsplit(raw)
    if parsed.path in ("", "/"):
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, "/v1/worldmodel/rollout", parsed.query, "")
        )
    return raw


def normalize_observe_url(url: str) -> str:
    """Ensure ``world_model_url`` targets ``/domain/observe`` when given a base URL."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    if not parsed.scheme:
        raw = "http://" + raw
        parsed = urllib.parse.urlsplit(raw)
    if parsed.path in ("", "/"):
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, "/domain/observe", parsed.query, "")
        )
    return raw


def clamp_pretool_timeout_ms(timeout_ms: float) -> float:
    """Enforce the strict ``< 5 ms`` PreToolUse client timeout ceiling."""
    try:
        val = float(timeout_ms)
    except (TypeError, ValueError):
        return DEFAULT_PRETOOL_TIMEOUT_MS
    if not math.isfinite(val) or val <= 0.0:
        return DEFAULT_PRETOOL_TIMEOUT_MS
    return min(max(val, 0.2), MAX_PRETOOL_TIMEOUT_MS)


def _parse_bool(value: Any, default: Optional[bool] = None) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in _TRUTHY:
        return True
    if text in _FALSY:
        return False
    return default


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError):
        return {}


def _world_model_domain_path(env_map: Mapping[str, str]) -> Path:
    override = (env_map.get("AWSETTINGS_WORLD_MODEL_FILE") or "").strip()
    if override:
        return Path(override).expanduser()
    return AWSETTINGS_WORLD_MODEL_PATH


def _awsettings_config_path() -> Path:
    override = (os.environ.get("AITHER_WM_HOOKS_CONFIG") or "").strip()
    if override:
        return Path(override)
    return AWSETTINGS_WM_HOOKS_PATH


def save_wm_hooks_config(updates: Mapping[str, Any], path: Optional[Path] = None) -> dict[str, Any]:
    """Persist ``awsettings`` World Model hook feature flags atomically."""
    target = Path(path) if path is not None else _awsettings_config_path()
    data = _read_json_dict(target)
    data.update(dict(updates))
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, target)
    return data


def load_wm_hooks_config(
    config: Optional[WmHooksConfig | Mapping[str, Any]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> WmHooksConfig:
    """Resolve World Models v2 hook settings from override -> env -> awsettings -> hookd."""
    if isinstance(config, WmHooksConfig):
        return config

    env_map = os.environ if env is None else env
    override = dict(config) if isinstance(config, Mapping) else {}

    file_cfg: dict[str, Any] = {}
    hookd_cfg_override = (env_map.get("AITHER_HOOKD_CONFIG") or "").strip()
    hookd_path = Path(hookd_cfg_override) if hookd_cfg_override else HOOKD_CONFIG_PATH
    file_cfg.update(_read_json_dict(hookd_path))
    hooks_cfg_override = (env_map.get("AITHER_WM_HOOKS_CONFIG") or "").strip()
    wm_domain_override = (env_map.get("AWSETTINGS_WORLD_MODEL_FILE") or "").strip()
    if wm_domain_override or not hooks_cfg_override:
        file_cfg.update(_read_json_dict(_world_model_domain_path(env_map)))
    file_cfg.update(_read_json_dict(_awsettings_config_path()))

    def _pick(key: str, env_key: str, default: Any) -> Any:
        if key in override and override[key] is not None:
            return override[key]
        if env_key and (env_map.get(env_key) or "").strip() != "":
            return env_map[env_key].strip()
        if key in file_cfg and file_cfg[key] is not None:
            return file_cfg[key]
        return default

    enabled_override = _parse_bool(override.get("enabled"))
    if enabled_override is None:
        enabled_override = _parse_bool(override.get("wm_hooks_enabled"))
    enabled_env = _parse_bool(env_map.get("AITHER_WM_HOOKS_ENABLED"))
    enabled_file = _parse_bool(file_cfg.get("wm_hooks_enabled"))
    if enabled_file is None:
        enabled_file = _parse_bool(file_cfg.get("enabled"))

    explicit_mode = override.get("wm_pretool_mode")
    if explicit_mode is None:
        explicit_mode = (env_map.get("AITHER_WM_PRETOOL_MODE") or "").strip() or None
    if explicit_mode is None:
        explicit_mode = file_cfg.get("wm_pretool_mode")

    enabled_flag = (
        enabled_override
        if enabled_override is not None
        else (enabled_env if enabled_env is not None else bool(enabled_file))
    )

    if explicit_mode is not None:
        mode = str(explicit_mode).strip().lower()
        if mode not in VALID_PRETOOL_MODES:
            mode = "warn" if enabled_flag else "off"
    else:
        mode = "warn" if enabled_flag else "off"

    tap_raw = override.get("wm_tap_enabled")
    if tap_raw is None:
        tap_raw = env_map.get("AITHER_WM_TAP_ENABLED")
    if tap_raw is None:
        tap_raw = file_cfg.get("wm_tap_enabled")
    tap_parsed = _parse_bool(tap_raw)
    wm_tap_enabled = tap_parsed if tap_parsed is not None else bool(enabled_flag or mode != "off")

    fast_url = str(_pick("fast_url", "AITHER_WM_FAST_URL", DEFAULT_WM_FAST_URL))
    world_model_url = str(_pick("world_model_url", "AITHER_WORLD_MODEL_URL", ""))
    wm_token = str(_pick("wm_token", "AITHER_WM_TOKEN", ""))
    spool_raw = _pick("spool_path", "AITHER_WM_TRANSITIONS_PATH", str(DEFAULT_WM_SPOOL_PATH))
    timeout_ms = float(_pick("timeout_ms", "AITHER_WM_TIMEOUT_MS", DEFAULT_PRETOOL_TIMEOUT_MS))
    cvar_alpha = float(_pick("cvar_alpha", "AITHER_WM_CVAR_ALPHA", DEFAULT_CVAR_ALPHA))
    risk_threshold = float(
        _pick("risk_threshold", "AITHER_WM_RISK_THRESHOLD", DEFAULT_RISK_THRESHOLD)
    )
    surprise_threshold = float(
        _pick("surprise_threshold", "AITHER_WM_SURPRISE_THRESHOLD", DEFAULT_SURPRISE_THRESHOLD)
    )
    emit_ledger = _parse_bool(override.get("emit_to_surprise_ledger"), default=True)
    ledger_override = override.get("surprise_ledger_path")

    return WmHooksConfig(
        enabled=bool(enabled_flag or mode != "off"),
        wm_pretool_mode=mode,
        wm_tap_enabled=wm_tap_enabled,
        fast_url=fast_url,
        world_model_url=world_model_url,
        wm_token=wm_token,
        spool_path=Path(spool_raw),
        timeout_ms=timeout_ms,
        cvar_alpha=cvar_alpha,
        risk_threshold=risk_threshold,
        surprise_threshold=surprise_threshold,
        horizon=int(override.get("horizon", DEFAULT_HORIZON)),
        num_modes=int(override.get("num_modes", DEFAULT_NUM_MODES)),
        batch=int(override.get("batch", DEFAULT_BATCH)),
        latent_dim=int(override.get("latent_dim", DEFAULT_LATENT_DIM)),
        action_dim=int(override.get("action_dim", DEFAULT_ACTION_DIM)),
        emit_to_surprise_ledger=True if emit_ledger is None else emit_ledger,
        surprise_ledger_path=Path(ledger_override) if ledger_override else None,
    )


# ----------------------------------------------------------- impact classifier


def _extract_tool_fields(event_payload: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    tool_name = str(
        event_payload.get("tool_name")
        or event_payload.get("tool")
        or event_payload.get("name")
        or ""
    ).strip()
    raw_input = event_payload.get("tool_input")
    if raw_input is None:
        raw_input = event_payload.get("input")
    if isinstance(raw_input, Mapping):
        tool_input = dict(raw_input)
    elif isinstance(raw_input, str) and raw_input.strip():
        tool_input = {"raw": raw_input}
    else:
        tool_input = {}
    return tool_name, tool_input


def _extract_command_text(tool_input: Mapping[str, Any]) -> str:
    for key in ("command", "CommandLine", "cmd", "script", "raw"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def classify_tool_impact(event_payload: Mapping[str, Any]) -> tuple[bool, str]:
    """Return ``(is_high_impact, category)`` for a PreToolUse event payload.

    Read-only tools and read-only shell commands return ``(False, ...)`` so the
    fast world-model rollout is never invoked on safe inspection calls.
    """
    tool_name, tool_input = _extract_tool_fields(event_payload)
    low = tool_name.lower()

    if low in _READ_ONLY_TOOLS:
        return False, "read_only"

    if low in _SHELL_TOOLS or low.endswith("_shell") or low.endswith("_command"):
        cmd = _extract_command_text(tool_input)
        if not cmd:
            return False, "shell_read_only"
        if _RE_DB_DELETE.search(cmd):
            return True, "db_delete"
        if _RE_FILE_DELETE.search(cmd):
            return True, "file_delete"
        if _RE_FLEET_SSH.search(cmd):
            return True, "fleet_ssh"
        if _RE_DEPLOY.search(cmd):
            return True, "deploy"
        if _RE_DB_MUTATE.search(cmd):
            return True, "db_write"
        if _RE_SHELL_WRITE.search(cmd):
            return True, "shell_write"
        return False, "shell_read_only"

    if any(
        tok in low for tok in ("delete", "remove", "unlink", "purge", "wipe", "drop", "truncate")
    ):
        if any(tok in low for tok in ("db", "sql", "table", "database")):
            return True, "db_delete"
        return True, "file_delete"

    if any(tok in low for tok in ("ssh", "fleet_exec", "fleet_ssh", "remote_exec")):
        return True, "fleet_ssh"

    if any(tok in low for tok in ("deploy", "publish", "migrate", "rollout", "release")):
        return True, "deploy"

    if low in _DIRECT_WRITE_TOOLS or any(tok in low for tok in ("write", "edit", "patch")):
        return True, "file_write"

    if any(tok in low for tok in ("db", "sql", "query")):
        sql_text = " ".join(str(v) for v in tool_input.values() if isinstance(v, str))
        if _RE_DB_DELETE.search(sql_text):
            return True, "db_delete"
        if _RE_DB_MUTATE.search(sql_text):
            return True, "db_write"
        return False, "read_only"

    return False, "low_impact"


def is_high_impact_tool(event_payload: Mapping[str, Any]) -> bool:
    """Boolean convenience wrapper over :func:`classify_tool_impact`."""
    high, _ = classify_tool_impact(event_payload)
    return high


# -------------------------------------------------------------- state encoding


def _hash_to_floats(seed_text: str, count: int) -> list[float]:
    """Deterministically hash ``seed_text`` into ``count`` finite floats in ``[-1, 1]``."""
    out: list[float] = []
    block = 0
    while len(out) < count:
        digest = hashlib.sha256(f"{seed_text}|{block}".encode("utf-8")).digest()
        for i in range(0, len(digest), 2):
            if len(out) >= count:
                break
            raw = int.from_bytes(digest[i : i + 2], "little")
            out.append(round((raw / 32767.5) - 1.0, 6))
        block += 1
    return out


def compute_tool_signature(event_payload: Mapping[str, Any], category: str = "") -> str:
    """Stable short digest identifying ``(tool_name, category, input_shape)``."""
    tool_name, tool_input = _extract_tool_fields(event_payload)
    cmd = _extract_command_text(tool_input)
    cmd_head = cmd.split()[0] if cmd else ""
    keys = sorted(str(k) for k in tool_input.keys())
    raw = json.dumps(
        {"tool": tool_name, "cat": category, "cmd_head": cmd_head, "keys": keys},
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def encode_tool_event(
    event_payload: Mapping[str, Any],
    category: str,
    *,
    latent_dim: int = DEFAULT_LATENT_DIM,
    action_dim: int = DEFAULT_ACTION_DIM,
    batch: int = DEFAULT_BATCH,
    horizon: int = DEFAULT_HORIZON,
) -> tuple[list[list[float]], list[list[list[float]]]]:
    """Encode a PreToolUse event into ``(z_init[B, D], actions[B, H, A])`` for AWWM v2."""
    tool_name, tool_input = _extract_tool_fields(event_payload)
    cwd = str(event_payload.get("cwd") or "")
    session_id = str(event_payload.get("session_id") or "")
    severity = float(_CATEGORY_SEVERITY.get(category, 0.5))
    cmd_text = _extract_command_text(tool_input)
    input_digest = hashlib.sha256(
        json.dumps(tool_input, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]

    base_z = _hash_to_floats(f"state|{cwd}|{session_id}|{tool_name}", latent_dim)
    base_z[0] = round(severity, 6)
    base_z[1] = round(min(1.0, len(cmd_text) / 512.0), 6)

    base_a = _hash_to_floats(f"action|{tool_name}|{category}|{input_digest}", action_dim)
    base_a[0] = round(severity, 6)

    z_init: list[list[float]] = []
    actions: list[list[list[float]]] = []
    for b in range(batch):
        mode_delta = ((b - (batch - 1) / 2.0) / max(1.0, float(batch))) * 0.15
        z_row = [
            max(-1.0, min(1.0, round(v + mode_delta * (1.0 if j % 2 == 0 else -1.0), 6)))
            for j, v in enumerate(base_z)
        ]
        z_init.append(z_row)

        seq: list[list[float]] = []
        for h in range(horizon):
            step_scale = 1.0 - (0.08 * h)
            a_row = [
                max(-1.0, min(1.0, round(v * step_scale + mode_delta * 0.5, 6))) for v in base_a
            ]
            seq.append(a_row)
        actions.append(seq)

    return z_init, actions


# --------------------------------------------------------------- fast HTTP I/O


def _post_json_fast(
    url: str,
    payload: Mapping[str, Any],
    *,
    timeout_s: float,
    headers: Optional[Mapping[str, str]] = None,
) -> tuple[bool, dict[str, Any], float, Optional[dict[str, Any]]]:
    """Low-overhead stdlib HTTP POST with strict socket timeout."""
    t0 = time.perf_counter()
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or "127.0.0.1"
    scheme = (parsed.scheme or "http").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Content-Length": str(len(body)),
        "Connection": "close",
    }
    if headers:
        for k, v in headers.items():
            if v:
                req_headers[k] = v

    conn: Optional[http.client.HTTPConnection] = None
    try:
        if scheme == "https":
            ctx = ssl.create_default_context()
            conn = http.client.HTTPSConnection(host, port, timeout=timeout_s, context=ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
        conn.connect()
        if conn.sock is not None:
            try:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                # TCP_NODELAY is an optimization; proceed if unsupported on platform.
                nodelay_applied = False
            else:
                nodelay_applied = True
            _ = nodelay_applied
            # Re-arm remaining budget for send/recv so connect + read share the ceiling.
            remaining = max(0.0002, timeout_s - (time.perf_counter() - t0))
            conn.sock.settimeout(remaining)
        conn.request("POST", path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        latency_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status != 200:
            return (
                False,
                {},
                latency_ms,
                {
                    "error_type": "HTTPStatusError",
                    "status_code": resp.status,
                    "error": f"HTTP {resp.status}: {raw.decode('utf-8', 'replace')[:200]}",
                },
            )
        parsed_body = json.loads(raw.decode("utf-8", "replace") or "{}")
        if not isinstance(parsed_body, dict):
            return (
                False,
                {},
                latency_ms,
                {
                    "error_type": "ValueError",
                    "error": "rollout response JSON was not an object",
                },
            )
        return True, parsed_body, latency_ms, None
    except (OSError, TimeoutError, http.client.HTTPException, ValueError) as exc:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return (
            False,
            {},
            latency_ms,
            {
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError as close_exc:
                _ = close_exc


def _flatten_floats(obj: Any) -> list[float]:
    out: list[float] = []
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        f = float(obj)
        if math.isfinite(f):
            out.append(f)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            out.extend(_flatten_floats(item))
    return out


def compute_cvar(values: Sequence[float], alpha: float = DEFAULT_CVAR_ALPHA) -> float:
    """Compute bottom-``alpha`` Conditional Value at Risk (lower tail mean)."""
    finite = sorted(
        float(v) for v in values if isinstance(v, (int, float)) and math.isfinite(float(v))
    )
    if not finite:
        return 0.0
    a = max(0.01, min(1.0, float(alpha)))
    tail_n = max(1, min(len(finite), int(math.ceil(len(finite) * a))))
    return sum(finite[:tail_n]) / float(tail_n)


def extract_rollout_metrics(
    resp_data: Mapping[str, Any],
    *,
    cvar_alpha: float = DEFAULT_CVAR_ALPHA,
) -> dict[str, float]:
    """Parse ``cvar_score``, ``ood_surprise``, and ``done_prob_max`` from AWWM v2 response."""
    cvar_raw = resp_data.get("cvar_score")
    if (
        isinstance(cvar_raw, (int, float))
        and not isinstance(cvar_raw, bool)
        and math.isfinite(float(cvar_raw))
    ):
        cvar_score = float(cvar_raw)
    else:
        risk_adj = _flatten_floats(resp_data.get("risk_adjusted_return"))
        if risk_adj:
            cvar_score = min(risk_adj)
        else:
            cum = _flatten_floats(resp_data.get("cumulative_reward"))
            cvar_score = compute_cvar(cum, cvar_alpha) if cum else 0.0

    ood_raw = resp_data.get("ood_surprise")
    if ood_raw is None:
        ood_raw = resp_data.get("surprise")
    if (
        isinstance(ood_raw, (int, float))
        and not isinstance(ood_raw, bool)
        and math.isfinite(float(ood_raw))
    ):
        ood_surprise = float(ood_raw)
    else:
        sigmas = _flatten_floats(resp_data.get("uncertainty_sigma"))
        ood_surprise = (sum(sigmas) / len(sigmas)) if sigmas else 0.0

    dones = _flatten_floats(resp_data.get("done_prob"))
    done_prob_max = max(dones) if dones else 0.0

    return {
        "cvar_score": round(cvar_score, 6),
        "ood_surprise": round(ood_surprise, 6),
        "done_prob_max": round(done_prob_max, 6),
    }


# ---------------------------------------------- surprise_source card interface

_RECENT_CARDS_LOCK = threading.Lock()
_RECENT_CARDS: dict[str, dict[str, Any]] = {}
_RECENT_CARDS_TTL_S = 60 * 60


def _append_surprise_ledger(
    surprise_event: Mapping[str, Any],
    ledger_override: Optional[Path] = None,
) -> tuple[bool, Optional[str]]:
    """Append a ``surprise_source``-compatible interrupt row to ``surprise.jsonl``."""
    target: Optional[Path] = ledger_override
    if target is None:
        explicit = (os.environ.get("AITHER_SURPRISE_BUS_DIR") or "").strip()
        if explicit:
            target = Path(explicit) / "surprise.jsonl"
        else:
            try:
                from adk.decisions import surprise_source  # type: ignore[import-not-found]

                target = surprise_source.ledger_path()
            except ImportError:
                root = (os.environ.get("AITHER_DATA_DIR") or "").strip() or os.path.expanduser(
                    "~/.aither"
                )
                target = Path(root) / "surprise_bus" / "surprise.jsonl"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(dict(surprise_event), separators=(",", ":")) + "\n"
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(line)
        return True, None
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def build_wm_decision_card(
    *,
    tool_name: str,
    category: str,
    cvar_score: float,
    ood_surprise: float,
    risk_threshold: float,
    surprise_threshold: float,
    latency_ms: float,
    session_id: str = "",
    tool_sig: str = "",
    producer: str = "lewm",
    domain: str = "awsh_pretool",
    subject: Optional[str] = None,
    now: Optional[float] = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build a Decision Card payload and matching ``surprise_source`` interrupt row."""
    ts = time.time() if now is None else float(now)
    subj = subject or f"tool:{tool_name or 'unknown'}:{category or 'mutating'}"
    dedupe_key = f"surprise:{producer}:{subj}"
    digest = hashlib.sha1(f"{producer}|{subj}|{ts:.3f}".encode("utf-8")).hexdigest()[:8]
    card_id = f"s-{digest}"

    reasons: list[str] = []
    if cvar_score < risk_threshold:
        reasons.append(f"CVaR tail return {cvar_score:.3f} < {risk_threshold:.3f}")
    if ood_surprise > surprise_threshold:
        reasons.append(f"OOD surprise {ood_surprise:.3f} > {surprise_threshold:.3f}")
    risk_summary = f"World Model v2 flagged high-impact {category} call ({tool_name}): " + (
        "; ".join(reasons) if reasons else "elevated predicted failure tail"
    )

    surprise_event = {
        "ts": ts,
        "source": producer,
        "entity": subj,
        "domain": domain,
        "raw": round(float(cvar_score), 4),
        "unit": "cvar",
        "z": round(float(ood_surprise), 4),
        "interrupt": True,
        "detail": {
            "tool_name": tool_name,
            "category": category,
            "session_id": session_id,
            "tool_sig": tool_sig,
            "cvar_score": round(float(cvar_score), 4),
            "ood_surprise": round(float(ood_surprise), 4),
            "risk_threshold": round(float(risk_threshold), 4),
            "surprise_threshold": round(float(surprise_threshold), 4),
            "risk_summary": risk_summary,
        },
    }

    card = {
        "id": card_id,
        "dedupe_key": dedupe_key,
        "title": f"Surprise: {subj} [{producer}] {cvar_score:.2f} cvar, z {ood_surprise:.2f}",
        "summary": risk_summary,
        "kind": "surprise",
        "urgency": "high",
        "created_at": ts,
        "last_at": ts,
        "count": 1,
        "options": [
            {"key": "proceed", "label": "Proceed"},
            {"key": "abort", "label": "Abort"},
            {"key": "look", "label": "Inspect"},
        ],
        "source": {
            "producer": producer,
            "subject": subj,
            "session_id": session_id,
        },
        "answered_at": None,
        "metrics": {
            "cvar_score": round(float(cvar_score), 6),
            "ood_surprise": round(float(ood_surprise), 6),
            "risk_threshold": round(float(risk_threshold), 6),
            "surprise_threshold": round(float(surprise_threshold), 6),
            "latency_ms": round(float(latency_ms), 3),
        },
    }
    return card, surprise_event


def record_wm_card(card: Mapping[str, Any]) -> None:
    """Store a WM Decision Card in the bounded in-process attention cache."""
    key = str(card.get("dedupe_key") or card.get("id") or "")
    if not key:
        return
    now = float(card.get("last_at") or card.get("created_at") or time.time())
    with _RECENT_CARDS_LOCK:
        existing = _RECENT_CARDS.get(key)
        if existing is not None:
            merged = dict(card)
            merged["count"] = int(existing.get("count", 1)) + 1
            merged["created_at"] = float(existing.get("created_at", now))
            merged["last_at"] = now
            _RECENT_CARDS[key] = merged
        else:
            _RECENT_CARDS[key] = dict(card)
        # Prune expired entries
        cutoff = now - _RECENT_CARDS_TTL_S
        stale = [k for k, v in _RECENT_CARDS.items() if float(v.get("last_at", 0.0)) < cutoff]
        for k in stale:
            _RECENT_CARDS.pop(k, None)


def clear_recent_wm_cards() -> None:
    """Clear the in-process WM attention card cache (test helper)."""
    with _RECENT_CARDS_LOCK:
        _RECENT_CARDS.clear()


def pending_attention_cards(
    now: Optional[float] = None,
    *,
    existing_dedupe_keys: Optional[set[str]] = None,
) -> list[Any]:
    """Return active in-process WM risk cards as ``SurpriseCard`` objects for ``daemon.py``.

    Degrades gracefully if ``adk.decisions.surprise_source`` is unavailable by
    returning lightweight compatible objects.
    """
    ts = time.time() if now is None else float(now)
    cutoff = ts - _RECENT_CARDS_TTL_S
    skip = existing_dedupe_keys or set()
    with _RECENT_CARDS_LOCK:
        rows = [
            dict(v)
            for k, v in _RECENT_CARDS.items()
            if k not in skip and float(v.get("last_at", 0.0)) >= cutoff
        ]
    if not rows:
        return []

    try:
        from adk.decisions.surprise_source import SurpriseCard, SurpriseOption  # type: ignore[import-not-found]
    except ImportError:

        @dataclasses.dataclass(frozen=True)
        class SurpriseOption:  # type: ignore[no-redef]
            key: str
            label: str

        @dataclasses.dataclass(frozen=True)
        class SurpriseCard:  # type: ignore[no-redef]
            id: str
            title: str
            created_at: float
            dedupe_key: str
            last_at: float
            count: int
            summary: str = ""
            kind: str = "surprise"
            urgency: str = "high"
            options: tuple = ()
            source: dict = dataclasses.field(default_factory=dict)
            answered_at: Optional[float] = None

    out: list[Any] = []
    for row in rows:
        opts = tuple(
            SurpriseOption(str(o.get("key", "look")), str(o.get("label", "Look")))
            for o in (row.get("options") or [])
            if isinstance(o, Mapping)
        ) or (SurpriseOption("look", "Look"),)
        out.append(
            SurpriseCard(
                id=str(row.get("id") or ""),
                title=str(row.get("title") or ""),
                created_at=float(row.get("created_at") or ts),
                dedupe_key=str(row.get("dedupe_key") or ""),
                last_at=float(row.get("last_at") or ts),
                count=int(row.get("count") or 1),
                summary=str(row.get("summary") or ""),
                kind=str(row.get("kind") or "surprise"),
                urgency=str(row.get("urgency") or "high"),
                options=opts,
                source=dict(row.get("source") or {}),
                answered_at=None,
            )
        )
    out.sort(key=lambda c: (-c.created_at, c.id))
    return out


# ----------------------------------------------------------- PreToolUse gate


def pre_tool_use_wm_check(
    event_payload: Mapping[str, Any],
    config: Optional[WmHooksConfig | Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Run the fast (< 5 ms) World Models v2 CVaR PreToolUse risk gate.

    Always fails open with structured telemetry when the fast plane is
    unreachable or exceeds its client timeout ceiling so hooks never brick a
    harness.
    """
    t0 = time.perf_counter()
    cfg = load_wm_hooks_config(config)
    tool_name, _ = _extract_tool_fields(event_payload)
    session_id = str(event_payload.get("session_id") or "")

    if cfg.wm_pretool_mode == "off":
        return {
            "status": "disabled",
            "allowed": True,
            "mode": "off",
            "risk_triggered": False,
            "tool_name": tool_name,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    high_impact, category = classify_tool_impact(event_payload)
    if not high_impact:
        return {
            "status": "skipped_low_impact",
            "allowed": True,
            "mode": cfg.wm_pretool_mode,
            "category": category,
            "risk_triggered": False,
            "tool_name": tool_name,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    tool_sig = compute_tool_signature(event_payload, category)
    z_init, actions = encode_tool_event(
        event_payload,
        category,
        latent_dim=cfg.latent_dim,
        action_dim=cfg.action_dim,
        batch=cfg.batch,
        horizon=cfg.horizon,
    )
    rollout_req = {
        "batch": cfg.batch,
        "horizon": cfg.horizon,
        "z_init": z_init,
        "actions": actions,
        "risk_mode": "cvar",
        "risk": "cvar",
        "cvar_alpha": cfg.cvar_alpha,
        "num_modes": cfg.num_modes,
        "macro_stride": 1,
        "gamma": 0.99,
    }

    ok, resp_data, http_ms, err_info = _post_json_fast(
        cfg.fast_url,
        rollout_req,
        timeout_s=cfg.timeout_ms / 1000.0,
    )
    total_ms = (time.perf_counter() - t0) * 1000.0

    if not ok:
        return {
            "status": "fail_open",
            "allowed": True,
            "mode": cfg.wm_pretool_mode,
            "category": category,
            "tool_name": tool_name,
            "tool_sig": tool_sig,
            "risk_triggered": False,
            "fast_url": cfg.fast_url,
            "timeout_ms": cfg.timeout_ms,
            "latency_ms": round(total_ms, 3),
            "http_latency_ms": round(http_ms, 3),
            "error_type": (err_info or {}).get("error_type", "NetworkError"),
            "error": (err_info or {}).get("error", "fast plane unreachable"),
            "plane": "awwm_v2",
        }

    metrics = extract_rollout_metrics(resp_data, cvar_alpha=cfg.cvar_alpha)
    cvar_score = metrics["cvar_score"]
    ood_surprise = metrics["ood_surprise"]
    risk_triggered = cvar_score < cfg.risk_threshold or ood_surprise > cfg.surprise_threshold

    base_out: dict[str, Any] = {
        "status": "ok",
        "allowed": True,
        "mode": cfg.wm_pretool_mode,
        "category": category,
        "tool_name": tool_name,
        "tool_sig": tool_sig,
        "risk_triggered": risk_triggered,
        "cvar_score": cvar_score,
        "ood_surprise": ood_surprise,
        "done_prob_max": metrics["done_prob_max"],
        "risk_threshold": cfg.risk_threshold,
        "surprise_threshold": cfg.surprise_threshold,
        "cvar_alpha": cfg.cvar_alpha,
        "fast_url": cfg.fast_url,
        "latency_ms": round(total_ms, 3),
        "http_latency_ms": round(http_ms, 3),
        "plane": "awwm_v2",
    }

    if not risk_triggered:
        return base_out

    risk_parts: list[str] = []
    if cvar_score < cfg.risk_threshold:
        risk_parts.append(f"cvar_score={cvar_score:.3f} < {cfg.risk_threshold:.3f}")
    if ood_surprise > cfg.surprise_threshold:
        risk_parts.append(f"ood_surprise={ood_surprise:.3f} > {cfg.surprise_threshold:.3f}")
    risk_detail = ", ".join(risk_parts)

    if cfg.wm_pretool_mode == "warn":
        warning_text = (
            f"[WM v2 risk warning] High-impact {category} tool '{tool_name}' "
            f"triggered predicted failure risk ({risk_detail}; cvar_alpha={cfg.cvar_alpha}). "
            f"Verify blast radius / rollback path before proceeding."
        )
        base_out["status"] = "warn"
        base_out["warning"] = warning_text
        base_out["hook_response"] = {
            "systemMessage": warning_text,
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": warning_text,
                "wmRisk": {
                    "mode": "warn",
                    "category": category,
                    "cvar_score": cvar_score,
                    "ood_surprise": ood_surprise,
                },
            },
        }
        return base_out

    # cfg.wm_pretool_mode == "card"
    card, surprise_event = build_wm_decision_card(
        tool_name=tool_name,
        category=category,
        cvar_score=cvar_score,
        ood_surprise=ood_surprise,
        risk_threshold=cfg.risk_threshold,
        surprise_threshold=cfg.surprise_threshold,
        latency_ms=total_ms,
        session_id=session_id,
        tool_sig=tool_sig,
    )
    record_wm_card(card)
    ledger_ok = False
    ledger_err: Optional[str] = None
    if cfg.emit_to_surprise_ledger:
        ledger_ok, ledger_err = _append_surprise_ledger(
            surprise_event,
            ledger_override=cfg.surprise_ledger_path,
        )

    card_note = (
        f"[WM v2 decision card {card['id']}] High-impact {category} tool '{tool_name}' "
        f"raised attention card ({risk_detail})."
    )
    base_out["status"] = "card"
    base_out["decision_card"] = card
    base_out["surprise_event"] = surprise_event
    base_out["ledger_written"] = ledger_ok
    if ledger_err:
        base_out["ledger_error"] = ledger_err
    base_out["hook_response"] = {
        "systemMessage": card_note,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": card_note,
            "wmDecisionCard": card,
        },
    }
    return base_out


# -------------------------------------------------------- PostToolUse async tap

_TAP_QUEUE_MAXSIZE = 256
_TAP_QUEUE: "queue.Queue[tuple[dict[str, Any], str, str, Path]]" = queue.Queue(
    maxsize=_TAP_QUEUE_MAXSIZE
)
_TAP_LOCK = threading.Lock()
_TAP_WORKER_THREAD: Optional[threading.Thread] = None
_TAP_SESSION_DIGESTS: dict[str, str] = {}
_TAP_STATS: dict[str, Any] = {
    "enqueued": 0,
    "sent_http": 0,
    "spooled_jsonl": 0,
    "dropped_full": 0,
    "http_errors": 0,
    "spool_errors": 0,
    "last_error": "",
}


def _digest_obj(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _extract_reward_and_latency(event_payload: Mapping[str, Any]) -> tuple[float, float, bool]:
    explicit_reward = event_payload.get("reward")
    if isinstance(explicit_reward, (int, float)) and not isinstance(explicit_reward, bool):
        reward = float(explicit_reward)
        ok = reward >= 0.0
    else:
        exit_code = event_payload.get("exit_code")
        if exit_code is None and isinstance(event_payload.get("tool_response"), Mapping):
            exit_code = event_payload["tool_response"].get("exit_code")
        is_error = bool(
            event_payload.get("is_error")
            or event_payload.get("error")
            or (isinstance(exit_code, int) and exit_code != 0)
        )
        ok = not is_error
        reward = -1.0 if is_error else 1.0

    raw_lat = event_payload.get("latency_ms")
    if raw_lat is None:
        raw_lat = event_payload.get("duration_ms")
    try:
        latency_ms = float(raw_lat) if raw_lat is not None else 0.0
        if not math.isfinite(latency_ms) or latency_ms < 0.0:
            latency_ms = 0.0
    except (TypeError, ValueError):
        latency_ms = 0.0
    return reward, round(latency_ms, 3), ok


def _deliver_tap_item(
    record: dict[str, Any],
    world_model_url: str,
    wm_token: str,
    spool_path: Path,
) -> None:
    delivered_http = False
    if world_model_url:
        obs_url = normalize_observe_url(world_model_url)
        http_payload = {
            "domain": "awsh_hooks",
            "obs": record["pre_state_digest"],
            "action": record["tool_sig"],
            "next_obs": record["post_state_digest"],
            "reward": record["reward"],
            "done": False,
            "transition": record,
        }
        hdrs = {"X-WM-Token": wm_token} if wm_token else None
        ok, _, _, err = _post_json_fast(obs_url, http_payload, timeout_s=1.5, headers=hdrs)
        if ok:
            delivered_http = True
            with _TAP_LOCK:
                _TAP_STATS["sent_http"] += 1
        else:
            with _TAP_LOCK:
                _TAP_STATS["http_errors"] += 1
                _TAP_STATS["last_error"] = str((err or {}).get("error") or "http observe failed")

    if not delivered_http:
        try:
            spool_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(record, separators=(",", ":")) + "\n"
            with open(spool_path, "a", encoding="utf-8") as fh:
                fh.write(line)
            with _TAP_LOCK:
                _TAP_STATS["spooled_jsonl"] += 1
        except OSError as exc:
            with _TAP_LOCK:
                _TAP_STATS["spool_errors"] += 1
                _TAP_STATS["last_error"] = f"{type(exc).__name__}: {exc}"


def _tap_worker_loop() -> None:
    while True:
        item = _TAP_QUEUE.get()
        try:
            record, world_model_url, wm_token, spool_path = item
            _deliver_tap_item(record, world_model_url, wm_token, spool_path)
        except Exception as exc:  # noqa: BLE001 -- daemon worker must never die silently
            with _TAP_LOCK:
                _TAP_STATS["spool_errors"] += 1
                _TAP_STATS["last_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            _TAP_QUEUE.task_done()


def _ensure_tap_worker() -> None:
    global _TAP_WORKER_THREAD
    with _TAP_LOCK:
        if _TAP_WORKER_THREAD is not None and _TAP_WORKER_THREAD.is_alive():
            return
        _TAP_WORKER_THREAD = threading.Thread(
            target=_tap_worker_loop,
            name="awsh-wm-transition-tap",
            daemon=True,
        )
        _TAP_WORKER_THREAD.start()


def post_tool_use_wm_tap(
    event_payload: Mapping[str, Any],
    config: Optional[WmHooksConfig | Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Non-blocking PostToolUse transition tap.

    Hashes ``(pre_state_digest, tool_sig, post_state_digest, reward, latency_ms)``
    and pushes the record onto a bounded background queue. Never performs
    network or disk I/O on the caller thread.
    """
    t0 = time.perf_counter()
    cfg = load_wm_hooks_config(config)
    tool_name, tool_input = _extract_tool_fields(event_payload)
    _, category = classify_tool_impact(event_payload)
    session_id = str(event_payload.get("session_id") or "")
    cwd = str(event_payload.get("cwd") or "")

    with _TAP_LOCK:
        prev_digest = _TAP_SESSION_DIGESTS.get(session_id or "__default__")

    if event_payload.get("pre_state_digest"):
        pre_state_digest = str(event_payload["pre_state_digest"])
    elif prev_digest:
        pre_state_digest = prev_digest
    else:
        pre_state_digest = _digest_obj(
            {
                "cwd": cwd,
                "session_id": session_id,
                "pre_state": event_payload.get("pre_state"),
            }
        )

    tool_sig = compute_tool_signature(event_payload, category)
    reward, tool_latency_ms, ok = _extract_reward_and_latency(event_payload)

    if event_payload.get("post_state_digest"):
        post_state_digest = str(event_payload["post_state_digest"])
    else:
        post_state_digest = _digest_obj(
            {
                "prev": pre_state_digest,
                "tool_sig": tool_sig,
                "cwd": cwd,
                "ok": ok,
                "response_digest": _digest_obj(
                    event_payload.get("tool_response") or event_payload.get("output") or ""
                ),
            }
        )

    with _TAP_LOCK:
        _TAP_SESSION_DIGESTS[session_id or "__default__"] = post_state_digest
        if len(_TAP_SESSION_DIGESTS) > 1024:
            # Keep memory strictly bounded across long-lived hookd lifetimes.
            oldest_key = next(iter(_TAP_SESSION_DIGESTS))
            _TAP_SESSION_DIGESTS.pop(oldest_key, None)

    record = {
        "ts": round(time.time(), 3),
        "session_id": session_id,
        "tool_name": tool_name,
        "category": category,
        "pre_state_digest": pre_state_digest,
        "tool_sig": tool_sig,
        "post_state_digest": post_state_digest,
        "reward": reward,
        "latency_ms": tool_latency_ms,
        "ok": ok,
        "input_keys": sorted(str(k) for k in tool_input.keys()),
    }

    _ensure_tap_worker()
    try:
        _TAP_QUEUE.put_nowait((record, cfg.world_model_url, cfg.wm_token, cfg.spool_path))
        with _TAP_LOCK:
            _TAP_STATS["enqueued"] += 1
        return {
            "queued": True,
            "status": "queued",
            "transition": record,
            "queue_depth": _TAP_QUEUE.qsize(),
            "tap_overhead_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }
    except queue.Full:
        with _TAP_LOCK:
            _TAP_STATS["dropped_full"] += 1
        return {
            "queued": False,
            "status": "dropped_full",
            "transition": record,
            "queue_depth": _TAP_QUEUE.qsize(),
            "tap_overhead_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }


def flush_wm_tap(timeout_s: float = 2.0) -> bool:
    """Wait until all queued PostToolUse transitions finish draining (or timeout)."""
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    while _TAP_QUEUE.unfinished_tasks > 0 and time.monotonic() < deadline:
        time.sleep(0.005)
    return _TAP_QUEUE.unfinished_tasks == 0


def get_wm_tap_stats() -> dict[str, Any]:
    """Snapshot of PostToolUse transition tap queue and delivery counters."""
    with _TAP_LOCK:
        snap = dict(_TAP_STATS)
    snap["queue_depth"] = _TAP_QUEUE.qsize()
    snap["queue_maxsize"] = _TAP_QUEUE_MAXSIZE
    return snap


__all__ = [
    "AWSETTINGS_WM_HOOKS_PATH",
    "DEFAULT_CVAR_ALPHA",
    "DEFAULT_PRETOOL_TIMEOUT_MS",
    "DEFAULT_RISK_THRESHOLD",
    "DEFAULT_SURPRISE_THRESHOLD",
    "DEFAULT_WM_FAST_URL",
    "DEFAULT_WM_SPOOL_PATH",
    "MAX_PRETOOL_TIMEOUT_MS",
    "VALID_PRETOOL_MODES",
    "WmHooksConfig",
    "build_wm_decision_card",
    "clamp_pretool_timeout_ms",
    "classify_tool_impact",
    "clear_recent_wm_cards",
    "compute_cvar",
    "compute_tool_signature",
    "encode_tool_event",
    "extract_rollout_metrics",
    "flush_wm_tap",
    "get_wm_tap_stats",
    "is_high_impact_tool",
    "load_wm_hooks_config",
    "normalize_fast_rollout_url",
    "normalize_observe_url",
    "pending_attention_cards",
    "post_tool_use_wm_tap",
    "pre_tool_use_wm_check",
    "record_wm_card",
    "save_wm_hooks_config",
]
