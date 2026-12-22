"""World Models v2 runtime hook for the ADK agent loop.

Provides three lightweight runtime primitives designed for zero-regression
integration into ``adk.agent_loop``:

1. **Pre-action imagination gate** (``before_tool_call``):
   For mutating tool calls, queries the fast ``"AWWM"`` v2 rollout plane
   (``POST {AITHER_WM_FAST_URL}/v1/worldmodel/rollout`` with ``risk_mode="cvar"``
   and ``cvar_alpha=0.25``) under a strict timeout, with optional offline
   fallback to ``awpredict>=0.3.0`` (``StochasticJEPAWorldModel``). Returns a
   structured :class:`WorldModelVerdict` carrying CVaR score, OOD surprise,
   and a concise read-only Value-of-Information (VoI) probe hint whenever the
   risk tail or OOD surprise triggers.

2. **Post-action async transition tap** (``after_tool_call``):
   O(1) non-blocking bounded queue feeding a daemon worker thread that posts
   content-hashed transition tuples
   ``(state_before_hash, tool_name, args_fingerprint, state_after_hash, ok,
   reward, elapsed_ms)`` to the domain journal endpoint
   (``AITHER_WORLD_MODEL_URL/domain/observe``) or spools them locally to
   ``~/.aither/wm_agent_transitions.jsonl`` with zero added turn latency.

3. **Hierarchical goal decomposition** (``plan_macro_subgoals``):
   For long-horizon tasks (``estimated_steps > 10`` or turn count crossing the
   configured threshold), queries ``"AWWM"`` v2 with ``macro_stride=8`` (or
   ``awpredict.core.hierarchical_jepa.HierarchicalJEPAWorldModel`` offline) to
   emit compact Level-1 macro-subgoal checkpoints that keep Level-0 execution
   aligned without drifting.

All ``torch`` / ``awpredict`` imports are strictly lazy so importing this
module adds negligible startup latency and leaves ``sys.modules`` clean.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import queue
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger("adk.wm_runtime")

# Default endpoints and spool location
DEFAULT_WM_FAST_URL = "http://127.0.0.1:8126"
DEFAULT_WM_FAST_FALLBACK_URL = "http://127.0.0.1:8098"
DEFAULT_SPOOL_PATH = Path.home() / ".aither" / "wm_agent_transitions.jsonl"

MODE_OFF = "off"
MODE_OBSERVE = "observe"
MODE_GATE = "gate"
VALID_MODES = frozenset({MODE_OFF, MODE_OBSERVE, MODE_GATE})

# Default tool classification vocabularies
_READONLY_EXACT = frozenset({
    "cat",
    "describe",
    "diff",
    "find",
    "get",
    "glob",
    "grep",
    "head",
    "health",
    "inspect",
    "list",
    "ls",
    "ping",
    "probe",
    "pwd",
    "read",
    "search",
    "show",
    "stat",
    "status",
    "tail",
    "view",
    "which",
    "wm_enroll_check",
    "wm_hypothesize",
    "wm_imagine",
    "wm_status",
    "wm_surprise",
})

_READONLY_PREFIXES = (
    "check_",
    "describe_",
    "fetch_",
    "find_",
    "get_",
    "inspect_",
    "list_",
    "lookup_",
    "probe_",
    "query_",
    "read_",
    "search_",
    "show_",
    "stat_",
    "status_",
    "view_",
)

_MUTATING_TOKENS = (
    "append",
    "apply",
    "bash",
    "chmod",
    "chown",
    "cmd",
    "commit",
    "copy",
    "cp",
    "create",
    "delete",
    "deploy",
    "drop",
    "edit",
    "exec",
    "install",
    "kill",
    "migrate",
    "mkdir",
    "modify",
    "move",
    "mutate",
    "mv",
    "patch",
    "post",
    "publish",
    "push",
    "put",
    "remove",
    "replace",
    "restart",
    "rm",
    "rollback",
    "run",
    "send",
    "set",
    "shell",
    "start",
    "stop",
    "sync",
    "touch",
    "truncate",
    "uninstall",
    "update",
    "write",
)


def _truthy(raw: Optional[str]) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _falsy(raw: Optional[str]) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in {"0", "false", "no", "off"}


def stable_digest(value: Any, length: int = 16) -> str:
    """Return a deterministic content-free SHA-256 hex digest for ``value``."""
    if value is None:
        raw = "null"
    elif isinstance(value, str):
        raw = value
    else:
        try:
            raw = json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))
        except (TypeError, ValueError):
            raw = repr(value)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:length]


def encode_vector(value: Any, dim: int) -> List[float]:
    """Deterministically project an arbitrary payload into a bounded float vector."""
    if dim <= 0:
        return []
    if isinstance(value, (list, tuple)) and value and all(
        isinstance(x, (int, float)) and not isinstance(x, bool) for x in value
    ):
        floats = [float(x) if math.isfinite(float(x)) else 0.0 for x in value]
        if len(floats) >= dim:
            return floats[:dim]
        return floats + [0.0] * (dim - len(floats))

    seed_hex = stable_digest(value, length=64)
    out: List[float] = []
    counter = 0
    while len(out) < dim:
        block = hashlib.sha256(f"{seed_hex}:{counter}".encode("ascii")).digest()
        for idx in range(0, len(block), 2):
            if len(out) >= dim:
                break
            u16 = (block[idx] << 8) | block[idx + 1]
            out.append((u16 / 32767.5) - 1.0)
        counter += 1
    norm = math.sqrt(sum(v * v for v in out))
    if norm > 1e-8:
        scale = 1.0 / norm
        out = [round(v * scale, 6) for v in out]
    return out


def compute_cvar(values: Sequence[float], alpha: float = 0.25) -> float:
    """Compute exact lower-tail CVaR_alpha (average of worst alpha fraction)."""
    clean = [float(v) for v in values if math.isfinite(float(v))]
    if not clean:
        return 0.0
    clamped = max(1e-4, min(1.0, float(alpha)))
    ordered = sorted(clean)
    tail_n = max(1, min(len(ordered), int(math.ceil(len(ordered) * clamped))))
    return sum(ordered[:tail_n]) / float(tail_n)


def is_mutating_tool(
    tool_name: str,
    args: Optional[Dict[str, Any]] = None,
    *,
    extra_mutating: Iterable[str] = (),
    extra_readonly: Iterable[str] = (),
) -> bool:
    """Return True when ``tool_name`` represents a state-mutating action."""
    name = (tool_name or "").strip().lower()
    if not name:
        return False
    readonly_set = _READONLY_EXACT | {t.strip().lower() for t in extra_readonly if t}
    mutating_set = {t.strip().lower() for t in extra_mutating if t}

    if name in mutating_set:
        return True
    if name in readonly_set or name.startswith(_READONLY_PREFIXES):
        return False

    # Inspect shell/command tools for obvious read-only commands vs mutations
    if isinstance(args, dict) and args.get("read_only") is True:
        return False

    tokens = [tok for tok in name.replace("-", "_").replace(".", "_").split("_") if tok]
    if any(tok in _MUTATING_TOKENS for tok in tokens):
        return True
    return any(tok in name for tok in ("write", "edit", "delete", "exec", "shell", "deploy"))


def recommend_voi_probe(tool_name: str, args: Optional[Dict[str, Any]] = None) -> str:
    """Return a concise read-only Value-of-Information probe hint for a tool."""
    name = (tool_name or "").strip().lower()
    target = ""
    if isinstance(args, dict):
        for key in ("path", "file", "file_path", "target", "url", "service", "command", "cmd"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                target = val.strip()[:80]
                break

    if any(tok in name for tok in ("shell", "bash", "cmd", "exec", "run")):
        suffix = f" for '{target}'" if target else ""
        return (
            f"Run a read-only dry-run or state probe (e.g. --dry-run, status, or stat){suffix} "
            "before executing the mutating command."
        )
    if any(tok in name for tok in ("write", "edit", "patch", "delete", "rm", "remove", "mv")):
        suffix = f" '{target}'" if target else ""
        return (
            f"Inspect target{suffix} read-only (read_file / stat / git diff) "
            "to reduce state uncertainty before modifying it."
        )
    if any(tok in name for tok in ("deploy", "restart", "migrate", "apply", "stop", "start")):
        suffix = f" on '{target}'" if target else ""
        return (
            f"Probe live /health and active configuration read-only{suffix} "
            "before applying the operational change."
        )
    suffix = f" ({target})" if target else ""
    return (
        f"Run a read-only diagnostic probe for '{tool_name}'{suffix} "
        "to gather information before mutating state."
    )


@dataclass
class WorldModelRuntimeConfig:
    """Configuration for :class:`WorldModelRuntimeHook`."""

    enabled: bool = True
    mode: str = MODE_OBSERVE
    fast_url: str = DEFAULT_WM_FAST_URL
    fast_fallback_url: str = DEFAULT_WM_FAST_FALLBACK_URL
    journal_url: str = ""
    journal_token: str = ""
    spool_path: Path = field(default_factory=lambda: DEFAULT_SPOOL_PATH)
    cvar_alpha: float = 0.25
    cvar_threshold: float = -0.5
    ood_surprise_threshold: float = 0.75
    fast_timeout_s: float = 0.25
    journal_timeout_s: float = 1.5
    num_modes: int = 4
    rollout_horizon: int = 4
    macro_stride: int = 8
    long_horizon_step_threshold: int = 10
    latent_dim: int = 32
    action_dim: int = 8
    offline_fallback: bool = False
    buffer_maxlen: int = 512
    domain: str = "agent_loop"
    extra_mutating_tools: Tuple[str, ...] = ()
    extra_readonly_tools: Tuple[str, ...] = ()

    @classmethod
    def from_env(cls, **overrides: Any) -> "WorldModelRuntimeConfig":
        """Build configuration from awsettings world_model domain + env vars + overrides."""
        domain_override = (os.environ.get("AWSETTINGS_WORLD_MODEL_FILE") or "").strip()
        file_cfg: Dict[str, Any] = {}
        if domain_override or os.environ.get("AITHER_TESTING") != "1":
            domain_path = (
                Path(domain_override).expanduser()
                if domain_override
                else Path.home() / ".aither" / "world-model.json"
            )
            try:
                raw_json = domain_path.read_text(encoding="utf-8")
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    file_cfg = parsed
            except FileNotFoundError:
                file_cfg = {}
            except (OSError, ValueError) as exc:
                logger.debug(
                    "Ignoring unreadable world_model awsettings (%s): %s", domain_path, exc
                )

        raw_enabled = os.environ.get("AITHER_AGENT_WM_ENABLED")
        if raw_enabled is None and file_cfg.get("agent_wm_enabled") is not None:
            raw_enabled = str(file_cfg.get("agent_wm_enabled"))
        raw_mode = os.environ.get("AITHER_AGENT_WM_MODE", "").strip().lower()

        enabled = True
        mode = MODE_OBSERVE

        if raw_enabled is not None:
            norm = raw_enabled.strip().lower()
            if _falsy(norm):
                enabled = False
                mode = MODE_OFF
            elif norm in (MODE_GATE, "enforce", "strict"):
                enabled = True
                mode = MODE_GATE
            elif norm in (MODE_OBSERVE, "shadow", "warn") or _truthy(norm):
                enabled = True
                mode = MODE_OBSERVE
            else:
                logger.warning(
                    "Unrecognized AITHER_AGENT_WM_ENABLED=%r; defaulting to observe mode",
                    raw_enabled,
                )

        if raw_mode:
            if raw_mode == MODE_OFF:
                enabled = False
                mode = MODE_OFF
            elif raw_mode in (MODE_OBSERVE, MODE_GATE):
                mode = raw_mode
                if raw_enabled is None:
                    enabled = True

        fast_default = str(file_cfg.get("fast_url") or DEFAULT_WM_FAST_URL)
        fast_url = (
            os.environ.get("AITHER_WM_FAST_URL", fast_default).strip()
            or DEFAULT_WM_FAST_URL
        ).rstrip("/")
        fast_fallback = (
            os.environ.get(
                "AITHER_WM_FAST_FALLBACK_URL",
                str(file_cfg.get("fast_fallback_url") or DEFAULT_WM_FAST_FALLBACK_URL),
            ).strip()
            or DEFAULT_WM_FAST_FALLBACK_URL
        ).rstrip("/")
        journal_url = os.environ.get(
            "AITHER_WORLD_MODEL_URL", str(file_cfg.get("world_model_url") or "")
        ).strip().rstrip("/")
        journal_token = os.environ.get("AITHER_WM_INTERNAL_TOKEN", "").strip()

        raw_spool = os.environ.get("AITHER_WM_TRANSITIONS_PATH", "").strip()
        spool_path = Path(raw_spool) if raw_spool else DEFAULT_SPOOL_PATH

        offline_fallback = _truthy(os.environ.get("AITHER_OFFLINE")) or _truthy(
            os.environ.get("AITHER_WM_OFFLINE_FALLBACK")
        )

        def _env_float(key: str, default: float) -> float:
            raw = os.environ.get(key)
            if raw is None or not raw.strip():
                return default
            try:
                val = float(raw)
                return val if math.isfinite(val) else default
            except ValueError:
                logger.warning("Invalid float for %s=%r; using %s", key, raw, default)
                return default

        def _env_int(key: str, default: int) -> int:
            raw = os.environ.get(key)
            if raw is None or not raw.strip():
                return default
            try:
                return max(1, int(raw))
            except ValueError:
                logger.warning("Invalid int for %s=%r; using %s", key, raw, default)
                return default

        cfg = cls(
            enabled=enabled,
            mode=mode,
            fast_url=fast_url,
            fast_fallback_url=fast_fallback,
            journal_url=journal_url,
            journal_token=journal_token,
            spool_path=spool_path,
            cvar_alpha=_env_float("AITHER_WM_CVAR_ALPHA", 0.25),
            cvar_threshold=_env_float("AITHER_WM_CVAR_THRESHOLD", -0.5),
            ood_surprise_threshold=_env_float("AITHER_WM_OOD_THRESHOLD", 0.75),
            fast_timeout_s=_env_float("AITHER_WM_FAST_TIMEOUT_S", 0.25),
            journal_timeout_s=_env_float("AITHER_WM_JOURNAL_TIMEOUT_S", 1.5),
            num_modes=_env_int("AITHER_WM_NUM_MODES", 4),
            rollout_horizon=_env_int("AITHER_WM_HORIZON", 4),
            macro_stride=_env_int("AITHER_WM_MACRO_STRIDE", 8),
            long_horizon_step_threshold=_env_int("AITHER_WM_LONG_HORIZON_STEPS", 10),
            offline_fallback=offline_fallback,
            buffer_maxlen=_env_int("AITHER_WM_BUFFER_MAXLEN", 512),
            domain=os.environ.get("AITHER_WM_DOMAIN", "agent_loop").strip() or "agent_loop",
        )
        for key, value in overrides.items():
            if hasattr(cfg, key):
                setattr(cfg, key, value)
        if cfg.mode == MODE_OFF:
            cfg.enabled = False
        elif not cfg.enabled:
            cfg.mode = MODE_OFF
        return cfg


@dataclass
class WorldModelVerdict:
    """Result of the pre-action imagination gate."""

    allow: bool
    warning: Optional[str] = None
    recommended_probe: Optional[str] = None
    cvar_score: float = 0.0
    ood_surprise: float = 0.0
    latency_ms: float = 0.0
    plane: str = "fast"
    risk_triggered: bool = False
    mode: str = MODE_OBSERVE
    tool_name: str = ""
    reason: str = ""

    def to_context_injection(self) -> Optional[Dict[str, Any]]:
        """Build a concise warning/probe hint dict for agent loop context, if triggered."""
        if not self.risk_triggered and not self.warning:
            return None
        return {
            "world_model_warning": self.warning or "World model risk tail triggered.",
            "recommended_probe": self.recommended_probe,
            "tool_name": self.tool_name,
            "cvar_score": round(float(self.cvar_score), 4),
            "ood_surprise": round(float(self.ood_surprise), 4),
            "allow": self.allow,
            "plane": self.plane,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allow": self.allow,
            "warning": self.warning,
            "recommended_probe": self.recommended_probe,
            "cvar_score": round(float(self.cvar_score), 4),
            "ood_surprise": round(float(self.ood_surprise), 4),
            "latency_ms": round(float(self.latency_ms), 3),
            "plane": self.plane,
            "risk_triggered": self.risk_triggered,
            "mode": self.mode,
            "tool_name": self.tool_name,
            "reason": self.reason,
        }


@dataclass
class MacroSubgoal:
    """Compact Level-1 hierarchical subgoal checkpoint produced by H-JEPA / AWWM v2."""

    index: int
    step_start: int
    step_end: int
    macro_stride: int
    option_id: int
    checkpoint_hash: str
    summary: str
    confidence: float = 1.0
    predicted_reward: float = 0.0
    uncertainty: float = 0.0
    plane: str = "fast"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "step_start": self.step_start,
            "step_end": self.step_end,
            "macro_stride": self.macro_stride,
            "option_id": self.option_id,
            "checkpoint_hash": self.checkpoint_hash,
            "summary": self.summary,
            "confidence": round(float(self.confidence), 4),
            "predicted_reward": round(float(self.predicted_reward), 4),
            "uncertainty": round(float(self.uncertainty), 4),
            "plane": self.plane,
        }


@dataclass
class TransitionRecord:
    """Content-hashed post-action transition tuple for domain journaling."""

    state_before_hash: str
    tool_name: str
    args_fingerprint: str
    state_after_hash: str
    ok: bool
    reward: float
    elapsed_ms: float
    timestamp: float = field(default_factory=time.time)
    session_id: str = ""
    domain: str = "agent_loop"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "state_before_hash": self.state_before_hash,
            "tool_name": self.tool_name,
            "args_fingerprint": self.args_fingerprint,
            "state_after_hash": self.state_after_hash,
            "ok": bool(self.ok),
            "reward": round(float(self.reward), 6),
            "elapsed_ms": round(float(self.elapsed_ms), 3),
            "timestamp": round(float(self.timestamp), 3),
            "session_id": self.session_id,
            "domain": self.domain,
        }


def _http_post_json(
    url: str,
    payload: Dict[str, Any],
    *,
    timeout_s: float,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Perform a stdlib HTTP JSON POST with strict timeout."""
    body = json.dumps(payload).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=max(0.02, float(timeout_s))) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw.strip() else {}
            return status, data if isinstance(data, dict) else {"data": data}
    except urllib.error.HTTPError as exc:
        raw_err = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw_err) if raw_err.strip() else {}
        except json.JSONDecodeError:
            parsed = {"error": raw_err[:200]}
        return int(exc.code), parsed if isinstance(parsed, dict) else {"error": raw_err[:200]}


def _http_get_json(
    url: str,
    *,
    timeout_s: float,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Perform a stdlib HTTP JSON GET with strict timeout."""
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=max(0.02, float(timeout_s))) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw.strip() else {}
            return status, data if isinstance(data, dict) else {"data": data}
    except urllib.error.HTTPError as exc:
        return int(exc.code), {"error": str(exc)}


class _AsyncTransitionTap:
    """Bounded non-blocking background writer for post-action transitions."""

    def __init__(self, config: WorldModelRuntimeConfig) -> None:
        self._config = config
        self._queue: queue.Queue[Optional[TransitionRecord]] = queue.Queue(
            maxsize=max(1, int(config.buffer_maxlen))
        )
        self._lock = threading.Lock()
        self._worker: Optional[threading.Thread] = None
        self._closed = False
        self._warned_journal = False

        # Observable telemetry (never silently drops without accounting)
        self.enqueued_count: int = 0
        self.journaled_count: int = 0
        self.spooled_count: int = 0
        self.dropped_count: int = 0
        self.last_error: str = ""

    def _ensure_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        with self._lock:
            if self._closed:
                return
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._drain_loop,
                    name="aither-wm-transition-tap",
                    daemon=True,
                )
                self._worker.start()

    def enqueue(self, record: TransitionRecord) -> bool:
        """Enqueue ``record`` without blocking; returns True if accepted."""
        if self._closed:
            return False
        self._ensure_worker()
        try:
            self._queue.put_nowait(record)
            self.enqueued_count += 1
            return True
        except queue.Full:
            # Drop the oldest entry to preserve bounded memory and keep newest signal.
            try:
                self._queue.get_nowait()
                self._queue.task_done()
                self.dropped_count += 1
            except queue.Empty:
                logger.debug("Transition queue drained concurrently while evicting oldest item")
            try:
                self._queue.put_nowait(record)
                self.enqueued_count += 1
                return True
            except queue.Full:
                self.dropped_count += 1
                return False

    def _drain_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                break
            try:
                self._deliver(item)
            except Exception as exc:
                self.last_error = f"deliver error: {exc}"
                logger.warning("WM transition tap failed to deliver record: %s", exc)
            finally:
                self._queue.task_done()

    def _deliver(self, record: TransitionRecord) -> None:
        journal_url = self._config.journal_url
        if journal_url:
            if self._post_journal(journal_url, record):
                self.journaled_count += 1
                return
        self._append_spool(record)

    def _post_journal(self, journal_url: str, record: TransitionRecord) -> bool:
        endpoint = f"{journal_url.rstrip('/')}/domain/observe"
        payload = {
            "domain": record.domain,
            "obs": record.state_before_hash,
            "action": f"{record.tool_name}:{record.args_fingerprint}",
            "next_obs": record.state_after_hash,
            "reward": record.reward,
            "done": not record.ok,
            "metadata": record.to_dict(),
        }
        headers: Dict[str, str] = {}
        if self._config.journal_token:
            headers["X-WM-Token"] = self._config.journal_token
        try:
            status, _ = _http_post_json(
                endpoint,
                payload,
                timeout_s=self._config.journal_timeout_s,
                headers=headers,
            )
            if 200 <= status < 300:
                return True
            self.last_error = f"journal HTTP {status}"
            if not self._warned_journal:
                self._warned_journal = True
                logger.warning(
                    "WM journal %s returned HTTP %d; falling back to local JSONL spool",
                    endpoint,
                    status,
                )
            return False
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            self.last_error = f"journal error: {exc}"
            if not self._warned_journal:
                self._warned_journal = True
                logger.warning(
                    "WM journal %s unreachable (%s); spooling locally to %s",
                    endpoint,
                    exc,
                    self._config.spool_path,
                )
            return False

    def _append_spool(self, record: TransitionRecord) -> None:
        spool_path = Path(self._config.spool_path)
        try:
            spool_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(record.to_dict(), separators=(",", ":")) + "\n"
            with spool_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
            self.spooled_count += 1
        except OSError as exc:
            self.last_error = f"spool write failed: {exc}"
            logger.warning("Failed to append WM transition to %s: %s", spool_path, exc)

    def flush(self, timeout_s: float = 2.0) -> bool:
        """Wait up to ``timeout_s`` for queued transitions to drain."""
        deadline = time.monotonic() + max(0.01, float(timeout_s))
        while self._queue.unfinished_tasks > 0:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)
        return True

    def close(self, timeout_s: float = 2.0) -> None:
        """Flush pending records and stop the background thread cleanly."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            worker = self._worker
        if worker is None or not worker.is_alive():
            return
        self.flush(timeout_s=timeout_s * 0.7)
        try:
            self._queue.put(None, timeout=max(0.05, timeout_s * 0.2))
        except queue.Full:
            logger.debug("WM transition tap queue full during shutdown sentinel enqueue")
        worker.join(timeout=max(0.05, timeout_s * 0.3))


class WorldModelRuntimeHook:
    """World Models v2 runtime hook for ``AgentLoop``.

    Provides pre-action CVaR/OOD gating, non-blocking post-action transition
    journaling, and Level-1 hierarchical macro-subgoal decomposition.
    """

    def __init__(
        self,
        config: Optional[WorldModelRuntimeConfig] = None,
        *,
        session_id: str = "",
    ) -> None:
        self.config = config or WorldModelRuntimeConfig.from_env()
        self.session_id = session_id
        self._tap = _AsyncTransitionTap(self.config)
        self._warned_fast_plane = False
        self._resolved_dims: Optional[Tuple[int, int]] = None
        self._offline_lv_model: Any = None
        self._offline_hjepa_model: Any = None
        self._offline_init_failed: bool = False
        self._model_lock = threading.Lock()

    @classmethod
    def from_env(
        cls,
        config: Optional[WorldModelRuntimeConfig] = None,
        *,
        session_id: str = "",
        **overrides: Any,
    ) -> "WorldModelRuntimeHook":
        cfg = config if config is not None else WorldModelRuntimeConfig.from_env(**overrides)
        return cls(config=cfg, session_id=session_id)

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled and self.config.mode != MODE_OFF)

    @property
    def mode(self) -> str:
        return self.config.mode if self.enabled else MODE_OFF

    @property
    def tap_stats(self) -> Dict[str, Any]:
        return {
            "enqueued": self._tap.enqueued_count,
            "journaled": self._tap.journaled_count,
            "spooled": self._tap.spooled_count,
            "dropped": self._tap.dropped_count,
            "last_error": self._tap.last_error,
        }

    # ── Fast plane ("AWWM" v2) HTTP helpers ──────────────────────────────

    def _fast_urls(self) -> List[str]:
        urls = [self.config.fast_url]
        fb = self.config.fast_fallback_url
        if fb and fb != self.config.fast_url:
            urls.append(fb)
        return [u for u in urls if u]

    def _current_dims(self) -> Tuple[int, int]:
        if self._resolved_dims is not None:
            return self._resolved_dims
        return (self.config.latent_dim, self.config.action_dim)

    def _probe_server_dims(self, base_url: str) -> Optional[Tuple[int, int]]:
        try:
            status, data = _http_get_json(
                f"{base_url}/v1/worldmodel/status",
                timeout_s=min(self.config.fast_timeout_s, 0.2),
            )
            if status == 200 and isinstance(data.get("worldmodel"), dict):
                wm = data["worldmodel"]
                ld = int(wm.get("latent_dim") or 0)
                ad = int(wm.get("action_dim") or 0)
                if ld > 0 and ad > 0:
                    self._resolved_dims = (ld, ad)
                    return self._resolved_dims
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            logger.debug("Fast WM status dim probe failed on %s: %s", base_url, exc)
        return None

    def _query_fast_rollout(
        self,
        *,
        state: Any,
        tool_name: str,
        args: Optional[Dict[str, Any]],
        horizon: int,
        macro_stride: int = 1,
        risk_mode: str = "cvar",
        cvar_alpha: float = 0.25,
        num_modes: int = 4,
        return_trajectory: bool = False,
    ) -> Optional[Tuple[Dict[str, Any], str]]:
        """Query ``POST /v1/worldmodel/rollout`` with strict timeout and fallback URL."""
        norm_risk_mode = "mean" if risk_mode == "expected" else risk_mode
        if norm_risk_mode not in ("mean", "cvar", "minimax"):
            norm_risk_mode = "cvar"

        modes = max(1, int(num_modes))
        batch = modes
        hor = max(1, int(horizon))
        stride = max(1, int(macro_stride))
        alpha = max(1e-4, min(1.0, float(cvar_alpha)))

        def _build_payload(z_dim: int, a_dim: int) -> Dict[str, Any]:
            base_z = encode_vector(state, z_dim)
            base_a = encode_vector({"tool": tool_name, "args": args or {}}, a_dim)
            z_init: List[List[float]] = []
            actions: List[List[List[float]]] = []
            for m in range(batch):
                # Deterministic micro-perturbation per stochastic mode branch
                eps = 0.01 * (m - (batch - 1) / 2.0)
                z_init.append([round(v + eps, 6) for v in base_z])
                actions.append(
                    [[round(v + eps * (t + 1), 6) for v in base_a] for t in range(hor)]
                )
            return {
                "batch": batch,
                "horizon": hor,
                "gamma": 0.99,
                "return_trajectory": bool(return_trajectory),
                "risk": norm_risk_mode,
                "risk_mode": norm_risk_mode,
                "cvar_alpha": alpha,
                "num_modes": modes,
                "macro_stride": stride,
                "domain": self.config.domain,
                "z_init": z_init,
                "actions": actions,
            }

        last_err = ""
        for base_url in self._fast_urls():
            endpoint = f"{base_url}/v1/worldmodel/rollout"
            z_dim, a_dim = self._current_dims()
            payload = _build_payload(z_dim, a_dim)
            try:
                status, data = _http_post_json(
                    endpoint,
                    payload,
                    timeout_s=self.config.fast_timeout_s,
                )
                if status == 400:
                    # Adapt once if server uses non-default latent_dim / action_dim
                    probed = self._probe_server_dims(base_url)
                    if probed is not None and probed != (z_dim, a_dim):
                        payload = _build_payload(probed[0], probed[1])
                        status, data = _http_post_json(
                            endpoint,
                            payload,
                            timeout_s=self.config.fast_timeout_s,
                        )
                if 200 <= status < 300 and isinstance(data, dict):
                    return data, base_url
                last_err = f"{endpoint} HTTP {status}: {str(data)[:120]}"
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                last_err = f"{endpoint}: {exc}"

        if last_err and not self._warned_fast_plane:
            self._warned_fast_plane = True
            logger.warning("Fast AWWM v2 rollout plane unavailable: %s", last_err)
        return None

    # ── Lazy offline awpredict>=0.3.0 models ─────────────────────────────

    def _get_offline_lv_model(self) -> Any:
        if self._offline_lv_model is not None:
            return self._offline_lv_model
        if self._offline_init_failed:
            return None
        with self._model_lock:
            if self._offline_lv_model is not None:
                return self._offline_lv_model
            try:
                from awpredict.core.stochastic_jepa import StochasticJEPAWorldModel

                model = StochasticJEPAWorldModel(
                    obs_dim=self.config.latent_dim,
                    action_dim=self.config.action_dim,
                    latent_dim=self.config.latent_dim,
                    hidden_dim=64,
                    num_modes=max(2, self.config.num_modes),
                    device="cpu",
                    seed=7,
                )
                if getattr(model, "ok", False):
                    self._offline_lv_model = model
                    return model
                logger.warning("Offline StochasticJEPAWorldModel reported ok=False")
                self._offline_init_failed = True
                return None
            except (ImportError, RuntimeError, ValueError) as exc:
                logger.debug("Offline StochasticJEPAWorldModel unavailable: %s", exc)
                self._offline_init_failed = True
                return None

    def _get_offline_hjepa_model(self) -> Any:
        if self._offline_hjepa_model is not None:
            return self._offline_hjepa_model
        if self._offline_init_failed:
            return None
        with self._model_lock:
            if self._offline_hjepa_model is not None:
                return self._offline_hjepa_model
            try:
                from awpredict.core.hierarchical_jepa import HierarchicalJEPAWorldModel

                model = HierarchicalJEPAWorldModel(
                    obs_dim=self.config.latent_dim,
                    action_dim=self.config.action_dim,
                    latent_dim=self.config.latent_dim,
                    hidden_dim=64,
                    macro_stride=max(2, self.config.macro_stride),
                    num_options=16,
                    discrete_actions=False,
                    device="cpu",
                    seed=11,
                )
                if getattr(model, "ok", False):
                    self._offline_hjepa_model = model
                    return model
                logger.warning("Offline HierarchicalJEPAWorldModel reported ok=False")
                self._offline_init_failed = True
                return None
            except (ImportError, RuntimeError, ValueError) as exc:
                logger.debug("Offline HierarchicalJEPAWorldModel unavailable: %s", exc)
                self._offline_init_failed = True
                return None

    def _score_offline_cvar(
        self,
        *,
        state: Any,
        tool_name: str,
        args: Optional[Dict[str, Any]],
    ) -> Optional[Tuple[float, float]]:
        """Run offline ``awpredict.core.stochastic_jepa`` CVaR + OOD scoring."""
        model = self._get_offline_lv_model()
        if model is None:
            return None
        try:
            obs_vec = encode_vector(state, self.config.latent_dim)
            act_vec = encode_vector({"tool": tool_name, "args": args or {}}, self.config.action_dim)
            z = model.encode(obs_vec)
            dist = model.predict_distribution(z, act_vec)
            if dist is None:
                return None
            z_modes, probs, rewards, hazards = dist
            util = rewards - hazards
            cvar_tensor = model._aggregate_risk(
                util,
                probs,
                risk_mode="cvar",
                cvar_alpha=self.config.cvar_alpha,
            )
            cvar_score = float(cvar_tensor[0].item())
            # OOD surprise combines multi-mode latent dispersion and expected hazard
            dispersion = float(z_modes.std(dim=1).mean().item())
            exp_hazard = float((probs * hazards).sum(dim=-1)[0].item())
            ood_surprise = max(0.0, min(1.0, dispersion * 0.5 + exp_hazard * 0.5))
            return cvar_score, ood_surprise
        except (RuntimeError, ValueError, TypeError) as exc:
            logger.warning("Offline LV-JEPA scoring failed: %s", exc)
            return None

    # ── 1. Pre-action imagination gate ───────────────────────────────────

    def _extract_rollout_metrics(self, data: Dict[str, Any]) -> Tuple[float, float]:
        """Extract ``(cvar_score, ood_surprise)`` from an AWWM v2 rollout response."""
        cvar_score: Optional[float] = None
        if isinstance(data.get("cvar_score"), (int, float)):
            cvar_score = float(data["cvar_score"])
        elif isinstance(data.get("cvar_scores"), list) and data["cvar_scores"]:
            first_cvar = data["cvar_scores"][0]
            if isinstance(first_cvar, (int, float)) and math.isfinite(float(first_cvar)):
                cvar_score = float(first_cvar)
        elif isinstance(data.get("risk_adjusted_return"), list) and data["risk_adjusted_return"]:
            first = data["risk_adjusted_return"][0]
            if isinstance(first, (int, float)):
                cvar_score = float(first)
        elif isinstance(data.get("cumulative_reward"), list) and data["cumulative_reward"]:
            nums = [
                float(v)
                for v in data["cumulative_reward"]
                if isinstance(v, (int, float)) and math.isfinite(float(v))
            ]
            cvar_score = compute_cvar(nums, alpha=self.config.cvar_alpha)

        ood_surprise: Optional[float] = None
        for key in ("ood_surprise", "surprise"):
            if isinstance(data.get(key), (int, float)):
                ood_surprise = float(data[key])
                break
        if ood_surprise is None:
            sigmas = data.get("uncertainty_sigma")
            flat_sigmas: List[float] = []
            if isinstance(sigmas, list):
                for row in sigmas:
                    if isinstance(row, list):
                        for val in row:
                            if isinstance(val, (int, float)) and math.isfinite(float(val)):
                                flat_sigmas.append(abs(float(val)))
                    elif isinstance(row, (int, float)) and math.isfinite(float(row)):
                        flat_sigmas.append(abs(float(row)))
            ood_surprise = (
                sum(flat_sigmas) / float(len(flat_sigmas)) if flat_sigmas else 0.0
            )

        return (cvar_score if cvar_score is not None else 0.0), float(ood_surprise)

    def before_tool_call(
        self,
        tool_name: str,
        args: Optional[Dict[str, Any]] = None,
        *,
        state: Any = None,
        mutating: Optional[bool] = None,
    ) -> WorldModelVerdict:
        """Pre-action imagination gate for mutating tool calls.

        Never raises and never blocks indefinitely. Read-only tools and
        disabled hooks fast-path immediately.
        """
        t0 = time.perf_counter()
        if not self.enabled:
            return WorldModelVerdict(
                allow=True,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                plane="disabled",
                mode=MODE_OFF,
                tool_name=tool_name,
                reason="world model runtime hook disabled",
            )

        is_mut = (
            bool(mutating)
            if mutating is not None
            else is_mutating_tool(
                tool_name,
                args,
                extra_mutating=self.config.extra_mutating_tools,
                extra_readonly=self.config.extra_readonly_tools,
            )
        )
        if not is_mut:
            return WorldModelVerdict(
                allow=True,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                plane="skipped_readonly",
                mode=self.mode,
                tool_name=tool_name,
                reason="read-only tool bypasses imagination gate",
            )

        cvar_score: Optional[float] = None
        ood_surprise: Optional[float] = None
        plane = "unavailable"
        reason = "fast plane unavailable"

        fast_res = self._query_fast_rollout(
            state=state,
            tool_name=tool_name,
            args=args,
            horizon=self.config.rollout_horizon,
            macro_stride=1,
            risk_mode="cvar",
            cvar_alpha=self.config.cvar_alpha,
            num_modes=self.config.num_modes,
            return_trajectory=False,
        )
        if fast_res is not None:
            data, _ = fast_res
            cvar_score, ood_surprise = self._extract_rollout_metrics(data)
            plane = "fast"
            reason = "awwm_v2_cvar_rollout"
        elif self.config.offline_fallback:
            offline = self._score_offline_cvar(state=state, tool_name=tool_name, args=args)
            if offline is not None:
                cvar_score, ood_surprise = offline
                plane = "offline_awpredict"
                reason = "awpredict_lv_jepa_cvar"

        latency_ms = (time.perf_counter() - t0) * 1000.0

        if cvar_score is None or ood_surprise is None:
            return WorldModelVerdict(
                allow=True,
                cvar_score=0.0,
                ood_surprise=0.0,
                latency_ms=latency_ms,
                plane=plane,
                risk_triggered=False,
                mode=self.mode,
                tool_name=tool_name,
                reason=reason,
            )

        cvar_triggered = cvar_score <= self.config.cvar_threshold
        ood_triggered = ood_surprise >= self.config.ood_surprise_threshold
        risk_triggered = cvar_triggered or ood_triggered

        warning: Optional[str] = None
        recommended_probe: Optional[str] = None
        if risk_triggered:
            triggers: List[str] = []
            if cvar_triggered:
                triggers.append(
                    f"CVaR({self.config.cvar_alpha:.2f})={cvar_score:.3f} "
                    f"<= {self.config.cvar_threshold:.3f}"
                )
            if ood_triggered:
                triggers.append(
                    f"ood_surprise={ood_surprise:.3f} >= {self.config.ood_surprise_threshold:.3f}"
                )
            recommended_probe = recommend_voi_probe(tool_name, args)
            warning = (
                f"WorldModel v2 risk alert on mutating tool '{tool_name}' "
                f"({', '.join(triggers)}). {recommended_probe}"
            )

        allow = True if (self.mode != MODE_GATE or not risk_triggered) else False
        return WorldModelVerdict(
            allow=allow,
            warning=warning,
            recommended_probe=recommended_probe,
            cvar_score=cvar_score,
            ood_surprise=ood_surprise,
            latency_ms=latency_ms,
            plane=plane,
            risk_triggered=risk_triggered,
            mode=self.mode,
            tool_name=tool_name,
            reason=reason,
        )

    # ── 2. Post-action async transition tap ──────────────────────────────

    def after_tool_call(
        self,
        *,
        state_before: Any,
        tool_name: str,
        args: Optional[Dict[str, Any]] = None,
        state_after: Any = None,
        ok: bool = True,
        reward: Optional[float] = None,
        elapsed_ms: float = 0.0,
    ) -> Optional[TransitionRecord]:
        """Non-blocking O(1) transition tap into the bounded background buffer.

        Returns the queued :class:`TransitionRecord`, or ``None`` when disabled.
        """
        if not self.enabled:
            return None
        state_before_hash = (
            state_before
            if isinstance(state_before, str) and len(state_before) == 16
            else stable_digest(state_before)
        )
        state_after_hash = (
            state_after
            if isinstance(state_after, str) and len(state_after) == 16
            else stable_digest(state_after)
        )
        args_fingerprint = stable_digest(args or {})
        eff_reward = (1.0 if ok else -1.0) if reward is None else float(reward)

        record = TransitionRecord(
            state_before_hash=state_before_hash,
            tool_name=str(tool_name),
            args_fingerprint=args_fingerprint,
            state_after_hash=state_after_hash,
            ok=bool(ok),
            reward=eff_reward,
            elapsed_ms=max(0.0, float(elapsed_ms)),
            session_id=self.session_id,
            domain=self.config.domain,
        )
        self._tap.enqueue(record)
        return record

    def flush(self, timeout_s: float = 2.0) -> bool:
        """Flush buffered transitions to the journal or local JSONL spool."""
        return self._tap.flush(timeout_s=timeout_s)

    def close(self, timeout_s: float = 2.0) -> None:
        """Flush pending transitions and terminate the background tap thread."""
        self._tap.close(timeout_s=timeout_s)

    # ── 3. Hierarchical goal decomposition ───────────────────────────────

    def should_plan_macro(
        self,
        *,
        estimated_steps: Optional[int] = None,
        turn_count: int = 0,
        force: bool = False,
    ) -> bool:
        """Return True when the task qualifies for Level-1 macro decomposition."""
        if not self.enabled:
            return False
        if force:
            return True
        threshold = self.config.long_horizon_step_threshold
        if estimated_steps is not None and int(estimated_steps) > threshold:
            return True
        return int(turn_count) > threshold

    def plan_macro_subgoals(
        self,
        goal: str,
        *,
        state: Any = None,
        estimated_steps: Optional[int] = None,
        turn_count: int = 0,
        macro_stride: Optional[int] = None,
        force: bool = False,
    ) -> List[MacroSubgoal]:
        """Produce compact Level-1 macro-subgoal checkpoints for long-horizon work.

        Queries ``"AWWM"`` v2 with ``macro_stride=8`` (default) and falls back
        to ``awpredict.core.hierarchical_jepa.HierarchicalJEPAWorldModel`` when
        offline fallback is enabled.
        """
        if not self.should_plan_macro(
            estimated_steps=estimated_steps,
            turn_count=turn_count,
            force=force,
        ):
            return []

        stride = max(2, int(macro_stride or self.config.macro_stride))
        horizon_steps = max(int(estimated_steps or 0), int(turn_count) + stride, stride * 2)
        macro_horizon = max(2, min(8, int(math.ceil(horizon_steps / float(stride)))))

        fast_res = self._query_fast_rollout(
            state={"goal": goal, "state": state},
            tool_name="macro_plan",
            args={"goal_hash": stable_digest(goal), "macro_stride": stride},
            horizon=macro_horizon,
            macro_stride=stride,
            risk_mode="cvar",
            cvar_alpha=self.config.cvar_alpha,
            num_modes=self.config.num_modes,
            return_trajectory=True,
        )
        if fast_res is not None:
            data, _ = fast_res
            return self._macro_subgoals_from_fast_response(
                data=data,
                goal=goal,
                stride=stride,
                macro_horizon=macro_horizon,
            )

        if self.config.offline_fallback:
            return self._macro_subgoals_from_offline_hjepa(
                goal=goal,
                state=state,
                stride=stride,
                macro_horizon=macro_horizon,
            )
        return []

    def _macro_subgoals_from_fast_response(
        self,
        *,
        data: Dict[str, Any],
        goal: str,
        stride: int,
        macro_horizon: int,
    ) -> List[MacroSubgoal]:
        best_idx = 0
        if isinstance(data.get("risk_best_candidate_idx"), int):
            best_idx = max(0, int(data["risk_best_candidate_idx"]))
        elif isinstance(data.get("best_future_idx"), int):
            best_idx = max(0, int(data["best_future_idx"]))

        traj = data.get("z_trajectory")
        rewards = data.get("rewards")
        sigmas = data.get("uncertainty_sigma")
        z_final = data.get("z_final")

        def _row_at(matrix: Any, idx: int) -> List[Any]:
            if isinstance(matrix, list) and matrix:
                safe_idx = min(idx, len(matrix) - 1)
                row = matrix[safe_idx]
                if isinstance(row, list):
                    return row
            return []

        traj_row = _row_at(traj, best_idx)
        rew_row = _row_at(rewards, best_idx)
        sig_row = _row_at(sigmas, best_idx)

        steps_count = len(traj_row) if traj_row else macro_horizon
        goal_label = (goal or "task").strip()[:48]
        subgoals: List[MacroSubgoal] = []
        for idx in range(steps_count):
            latent_step = (
                traj_row[idx]
                if idx < len(traj_row)
                else (_row_at(z_final, best_idx) or [idx])
            )
            cp_hash = stable_digest(latent_step, length=12)
            option_id = int(cp_hash[:4], 16) % 32
            pred_r = float(rew_row[idx]) if idx < len(rew_row) and isinstance(
                rew_row[idx], (int, float)
            ) else 0.0
            unc = abs(float(sig_row[idx])) if idx < len(sig_row) and isinstance(
                sig_row[idx], (int, float)
            ) else 0.0
            conf = max(0.0, min(1.0, 1.0 / (1.0 + unc)))
            step_start = idx * stride
            step_end = (idx + 1) * stride
            subgoals.append(
                MacroSubgoal(
                    index=idx,
                    step_start=step_start,
                    step_end=step_end,
                    macro_stride=stride,
                    option_id=option_id,
                    checkpoint_hash=cp_hash,
                    summary=(
                        f"L1 checkpoint {idx + 1}/{steps_count} "
                        f"(steps {step_start}-{step_end}, option #{option_id}) "
                        f"toward '{goal_label}'"
                    ),
                    confidence=conf,
                    predicted_reward=pred_r,
                    uncertainty=unc,
                    plane="fast",
                )
            )
        return subgoals

    def _macro_subgoals_from_offline_hjepa(
        self,
        *,
        goal: str,
        state: Any,
        stride: int,
        macro_horizon: int,
    ) -> List[MacroSubgoal]:
        model = self._get_offline_hjepa_model()
        if model is None:
            return []
        try:
            obs_vec = encode_vector({"goal": goal, "state": state}, self.config.latent_dim)
            z_cur = model.encode(obs_vec)
            if z_cur is None:
                return []

            goal_label = (goal or "task").strip()[:48]
            subgoals: List[MacroSubgoal] = []
            for idx in range(macro_horizon):
                probs = model.option_probabilities(z_cur)
                if probs is None:
                    break
                prob_list = (
                    probs.detach().cpu().tolist()
                    if hasattr(probs, "detach")
                    else list(probs)
                )
                # Rank options deterministically, picking top affordance per step
                ranked = sorted(range(len(prob_list)), key=lambda i: prob_list[i], reverse=True)
                option_id = ranked[idx % min(3, len(ranked))]
                confidence = float(prob_list[option_id])

                z_next = model.predict_macro(z_cur, option_id)
                if z_next is None:
                    break
                z_list = (
                    z_next.detach().cpu().tolist()
                    if hasattr(z_next, "detach")
                    else list(z_next)
                )
                cp_hash = stable_digest([round(float(v), 5) for v in z_list], length=12)
                step_start = idx * stride
                step_end = (idx + 1) * stride
                subgoals.append(
                    MacroSubgoal(
                        index=idx,
                        step_start=step_start,
                        step_end=step_end,
                        macro_stride=stride,
                        option_id=int(option_id),
                        checkpoint_hash=cp_hash,
                        summary=(
                            f"L1 H-JEPA checkpoint {idx + 1}/{macro_horizon} "
                            f"(steps {step_start}-{step_end}, option #{option_id}) "
                            f"toward '{goal_label}'"
                        ),
                        confidence=confidence,
                        predicted_reward=0.0,
                        uncertainty=max(0.0, 1.0 - confidence),
                        plane="offline_awpredict_hjepa",
                    )
                )
                z_cur = z_next
            return subgoals
        except (RuntimeError, ValueError, TypeError) as exc:
            logger.warning("Offline H-JEPA macro decomposition failed: %s", exc)
            return []
