"""Automatic agent/persona-to-device placement engine across AitherMesh.

Distributes personas (Aither, Demiurge, Lyra, Atlas, Iris, Vera, ...) across
heterogeneous AitherMesh devices — discrete GPUs (RTX 5090), unified-memory
accelerators (NVIDIA DGX Spark GB10 121 GB ARM64), fast CPUs (AMD Ryzen 9),
and peer ``awnode`` instances — to maximize inference + voice parallelism and
fail over cleanly when nodes enter ``gpu-sleep`` / gaming posture or go offline.

Design invariants:
- Python 3.10-compatible, stdlib-only, thread-safe (``threading.RLock``).
- Atomic disk persistence at ``~/.aither/persona-homes.json`` (overridable via
  ``AITHER_PERSONA_HOMES_FILE``).
- Deterministic multi-factor scoring with reproducible tie-breaking.
- Strict skip of unhealthy nodes and ``gpu_asleep`` nodes for GPU-requiring
  workloads (never wakes or contends with a sleeping gaming GPU).
- Graceful failover in ``rebalance()``: never strands a persona if any viable
  healthy fallback peer exists (e.g. falling back to Ryzen 9 CPU fast voice
  when RTX 5090 enters gaming/gpu-sleep and no other GPU is up).
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence
from urllib.parse import urlparse

_log = logging.getLogger(__name__)

#: Environment variable overriding the persisted assignment table path.
ENV_HOMES_FILE = "AITHER_PERSONA_HOMES_FILE"

#: Schema version written to ``persona-homes.json``.
SCHEMA_VERSION = 1

#: Supported voice quality/latency tiers.
VOICE_TIERS: tuple[str, ...] = ("clone", "neural", "fast-cpu")
VOICE_TIER_RANK: dict[str, int] = {"fast-cpu": 1, "neural": 2, "clone": 3}

#: Known self-hosted voice engines grouped by capability tier.
CLONE_VOICE_ENGINES: frozenset[str] = frozenset(
    {
        "chatterbox",
        "chatterbox-turbo",
        "qwen3-tts",
        "qwen3-tts-0.6b",
        "qwen3-tts-1.7b",
        "f5-tts",
        "cosyvoice",
        "cosyvoice2",
        "cosyvoice3",
        "cosyvoice3-0.5b",
        "fish-speech",
        "openaudio-s1",
        "xtts",
        "xtts-v2",
        "spark-tts",
        "zonos",
        "zyphra-zonos",
        "csm",
        "sesame-csm",
        "indextts",
        "indextts2",
        "voxcpm",
        "orpheus",
        "clone",
    }
)

#: Lightweight CPU-capable voice-cloning fallback engines (e.g. Pocket TTS 100M).
CPU_CLONE_VOICE_ENGINES: frozenset[str] = frozenset(
    {
        "pocket-tts",
    }
)

NEURAL_VOICE_ENGINES: frozenset[str] = (
    frozenset(
        {
            "kokoro",
            "kokoro-82m",
            "kokoro-onnx",
            "kitten-tts",
            "parler-tts",
            "styletts2",
            "vits",
            "melo",
            "melotts",
            "bark",
            "neural",
        }
    )
    | CLONE_VOICE_ENGINES
)

FAST_CPU_VOICE_ENGINES: frozenset[str] = frozenset(
    {
        "piper",
        "piper-vits",
        "piper-onnx",
        "kokoro",
        "kokoro-82m",
        "kokoro-onnx",
        "supertonic",
        "supertonic-3",
        "pocket-tts",
        "kitten-tts",
        "sherpa-onnx",
        "espeak",
        "fast-cpu",
    }
)

#: Per-engine minimum VRAM estimates (GB) for GPU-bound voice engines.
VOICE_ENGINE_VRAM_GB: dict[str, float] = {
    "chatterbox-turbo": 2.0,
    "chatterbox": 4.0,
    "qwen3-tts": 4.0,
    "qwen3-tts-0.6b": 4.0,
    "qwen3-tts-1.7b": 6.0,
    "cosyvoice3": 6.0,
    "cosyvoice3-0.5b": 6.0,
    "kokoro": 1.5,
    "kokoro-82m": 1.5,
    "pocket-tts": 0.0,
    "piper": 0.0,
    "piper-vits": 0.0,
    "supertonic-3": 0.0,
}

#: Minimum free effective VRAM (GB) required for GPU-bound voice tiers.
VOICE_TIER_MIN_VRAM_GB: dict[str, float] = {
    "clone": 4.0,
    "neural": 0.0,
    "fast-cpu": 0.0,
}

#: Default unified-memory OS/pool headroom reserve (GB) applied when adapting
#: ``awnode /status`` on large unified-memory nodes (e.g. DGX Spark GB10 121.7 GiB).
DEFAULT_UNIFIED_RESERVE_GB = 8.0

#: Host postures indicating the discrete GPU is yielded (gaming / gpu-sleep / training / studio).
#: Mirrors the platform's ``config/model-postures.yaml`` and ``posture_routes.py``.
GPU_SLEEP_POSTURES: frozenset[str] = frozenset(
    {
        "game",
        "gaming",
        "spark-only",
        "train-5090",
        "studio",
        "gpu-sleep",
        "gpu_sleep",
        "sleep",
        "dark",
    }
)

#: Host postures indicating the entire node is offline / drained for placement.
UNAVAILABLE_POSTURES: frozenset[str] = frozenset(
    {
        "dark",
        "offline",
        "drained",
        "maintenance",
    }
)

#: Known LLM backend keys exposed on ``awnode /status``.
_AWNODE_LLM_KEYS: tuple[str, ...] = (
    "genesis",
    "vllm",
    "llamacpp",
    "bonsai",
    "lmstudio",
    "custom",
    "cloud",
)

#: Hints in GPU model names that identify ARM64 unified-memory systems.
_ARM64_GPU_HINTS: tuple[str, ...] = ("gb10", "grace", "apple", "tegra", "orin")

#: Scoring weights (kept as named constants for auditability and tuning).
_W_PINNED = 200.0
_W_STICKY = 22.0
_W_IDLE_NODE = 20.0
_W_HEADROOM_MAX = 25.0
_W_CPU_CONSERVE_GPU = 16.0
_W_VOICE_TIER_MATCH = 12.0
_W_VOICE_ENGINE_PREF = 6.0
_W_VOICE_SPECIALIZE = 4.0
_W_STT_READY = 3.0
_W_LLM_READY = 4.0
_W_LLM_FAST_BACKEND = 2.0
_W_GPU_SLEEP_CPU_PENALTY = 30.0
_W_LATENCY_CAP = 15.0
_W_LATENCY_PER_MS = 0.05


def persona_homes_path() -> Path:
    """Return the path to the persisted persona home assignment table.

    Honors ``AITHER_PERSONA_HOMES_FILE`` when set and non-empty; otherwise
    defaults to ``~/.aither/persona-homes.json``.
    """
    env = os.environ.get(ENV_HOMES_FILE, "").strip()
    if env:
        return Path(env)
    return Path.home() / ".aither" / "persona-homes.json"


def _norm_str_tuple(values: Optional[Iterable[Any]]) -> tuple[str, ...]:
    if not values:
        return ()
    if isinstance(values, str):
        values = [v for v in values.split(",") if v.strip()]
    seen: list[str] = []
    for item in values:
        s = str(item or "").strip().lower()
        if s and s not in seen:
            seen.append(s)
    return tuple(seen)


def _normalize_voice_tier(tier: str) -> str:
    norm = str(tier or "neural").strip().lower().replace("_", "-")
    if norm not in VOICE_TIERS:
        raise ValueError(f"unknown voice_tier {tier!r}; expected one of {', '.join(VOICE_TIERS)}")
    return norm


def _nonneg_float(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if num > 0.0 else 0.0


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass
class DeviceNode:
    """One compute/voice device in AitherMesh (GPU host, GB10 Spark, CPU box, or peer awnode)."""

    node_id: str
    hostname: str = ""
    mesh_ip: str = ""
    arch: str = "x86_64"
    gpu_name: str = ""
    vram_gb: float = 0.0
    ram_gb: float = 0.0
    unified_memory: bool = False
    gpu_asleep: bool = False
    posture: str = "shop"
    voice_engines: tuple[str, ...] = ()
    stt_ready: bool = False
    tts_ready: bool = False
    llm_backends: tuple[str, ...] = ()
    latency_ms: float = 0.0
    max_personas: int = 4
    active_personas: int = 0
    healthy: bool = True
    url: str = ""
    vram_used_gb: float = 0.0
    ram_used_gb: float = 0.0
    unified_reserve_gb: float = 0.0
    gpu_utilization_pct: Optional[float] = None
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self.node_id = str(self.node_id or "").strip()
        if not self.node_id:
            raise ValueError("DeviceNode.node_id must be non-empty")
        self.hostname = str(self.hostname or self.node_id).strip()
        self.mesh_ip = str(self.mesh_ip or "").strip()
        self.arch = str(self.arch or "x86_64").strip().lower()
        self.gpu_name = str(self.gpu_name or "").strip()
        self.vram_gb = _nonneg_float(self.vram_gb)
        self.ram_gb = _nonneg_float(self.ram_gb)
        self.vram_used_gb = _nonneg_float(self.vram_used_gb)
        self.ram_used_gb = _nonneg_float(self.ram_used_gb)
        self.unified_reserve_gb = _nonneg_float(self.unified_reserve_gb)
        self.unified_memory = bool(self.unified_memory)
        self.posture = str(self.posture or "shop").strip().lower()
        self.gpu_asleep = bool(self.gpu_asleep) or self.posture in GPU_SLEEP_POSTURES
        self.voice_engines = _norm_str_tuple(self.voice_engines)
        self.stt_ready = bool(self.stt_ready)
        self.tts_ready = bool(self.tts_ready)
        self.llm_backends = _norm_str_tuple(self.llm_backends)
        self.latency_ms = _nonneg_float(self.latency_ms)
        self.max_personas = max(1, int(self.max_personas or 1))
        self.active_personas = max(0, int(self.active_personas or 0))
        self.healthy = bool(self.healthy)
        self.url = str(self.url or "").strip()
        if self.gpu_utilization_pct is not None:
            self.gpu_utilization_pct = min(100.0, _nonneg_float(self.gpu_utilization_pct))
        self.tags = _norm_str_tuple(self.tags)

    @property
    def is_gpu_sleeping(self) -> bool:
        """True when the node's GPU is yielded (gaming / gpu-sleep / dark posture)."""
        return bool(self.gpu_asleep) or self.posture in GPU_SLEEP_POSTURES

    @property
    def is_available(self) -> bool:
        """True when the node is reachable and not drained/dark."""
        return bool(self.healthy) and self.posture not in UNAVAILABLE_POSTURES

    @property
    def has_gpu(self) -> bool:
        """True when the node has a discrete or unified-memory GPU."""
        return bool(self.gpu_name) or self.vram_gb > 0.0 or self.unified_memory

    @property
    def gpu_available(self) -> bool:
        """True when the node's GPU can actively run inference or GPU voice right now."""
        return self.is_available and self.has_gpu and not self.is_gpu_sleeping

    @property
    def effective_vram_total_gb(self) -> float:
        """Total GPU-accessible memory (system RAM pool on unified-memory parts like GB10)."""
        if not self.has_gpu:
            return 0.0
        if self.unified_memory:
            return self.vram_gb if self.vram_gb > 0.0 else self.ram_gb
        return self.vram_gb

    @property
    def effective_vram_free_gb(self) -> float:
        """Currently available GPU-accessible memory in GB (0.0 if GPU asleep/unhealthy)."""
        if not self.gpu_available:
            return 0.0
        total = self.effective_vram_total_gb
        if self.unified_memory:
            used = self.ram_used_gb if self.ram_used_gb > 0.0 else self.vram_used_gb
            return max(0.0, total - used - self.unified_reserve_gb)
        return max(0.0, total - self.vram_used_gb)

    @property
    def effective_ram_free_gb(self) -> float:
        """Currently available system RAM in GB."""
        return max(0.0, self.ram_gb - self.ram_used_gb)

    def supports_voice_tier(self, tier: str) -> bool:
        """Return True if this node can serve ``tier`` now.

        ``tier`` is ``clone`` | ``neural`` | ``fast-cpu``.
        """
        t = _normalize_voice_tier(tier)
        if not self.is_available:
            return False
        if not self.tts_ready and not self.voice_engines:
            return False
        engines = set(self.voice_engines)

        if t == "clone":
            if not self.gpu_available:
                return False
            clone_hits = engines & CLONE_VOICE_ENGINES
            if engines and not clone_hits:
                return False
            if clone_hits:
                min_vram = min(
                    VOICE_ENGINE_VRAM_GB.get(e, VOICE_TIER_MIN_VRAM_GB["clone"]) for e in clone_hits
                )
                return self.effective_vram_free_gb >= min_vram
            return self.tts_ready and self.effective_vram_free_gb >= 6.0

        if t == "neural":
            if engines:
                if engines & (NEURAL_VOICE_ENGINES - CLONE_VOICE_ENGINES):
                    return True
                if (engines & CLONE_VOICE_ENGINES) and self.gpu_available:
                    return True
                return False
            return self.tts_ready

        # fast-cpu
        if engines:
            if engines & FAST_CPU_VOICE_ENGINES:
                return True
            if self.gpu_available and (engines & NEURAL_VOICE_ENGINES):
                return True
            return False
        return self.tts_ready

    def best_voice_tier(self, max_tier: Optional[str] = None) -> Optional[str]:
        """Return the highest voice tier this node supports right now (optionally capped)."""
        cap = VOICE_TIER_RANK[_normalize_voice_tier(max_tier)] if max_tier else 3
        for tier in ("clone", "neural", "fast-cpu"):
            if VOICE_TIER_RANK[tier] <= cap and self.supports_voice_tier(tier):
                return tier
        return None

    def pick_voice_engine(
        self,
        tier: str,
        preferred: Sequence[str] = (),
    ) -> str:
        """Select a concrete voice engine name on this node for ``tier``."""
        t = _normalize_voice_tier(tier)
        engines = list(self.voice_engines)
        for pref in preferred:
            p = str(pref or "").strip().lower()
            if p and p in engines:
                return p

        if t == "clone":
            pool = CLONE_VOICE_ENGINES
        elif t == "neural":
            pool = NEURAL_VOICE_ENGINES
        else:
            pool = FAST_CPU_VOICE_ENGINES

        for eng in engines:
            if eng in pool:
                return eng
        if engines:
            return engines[0]
        if self.tts_ready:
            return "piper" if t == "fast-cpu" else ("kokoro" if t == "neural" else "clone")
        return ""

    def pick_llm_backend(self) -> str:
        """Select the highest-priority local LLM backend advertised by this node."""
        for pref in ("genesis", "vllm", "llamacpp", "bonsai", "lmstudio", "custom", "cloud"):
            if pref in self.llm_backends:
                return pref
        return self.llm_backends[0] if self.llm_backends else ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "hostname": self.hostname,
            "mesh_ip": self.mesh_ip,
            "arch": self.arch,
            "gpu_name": self.gpu_name,
            "vram_gb": round(self.vram_gb, 2),
            "vram_used_gb": round(self.vram_used_gb, 2),
            "effective_vram_total_gb": round(self.effective_vram_total_gb, 2),
            "effective_vram_free_gb": round(self.effective_vram_free_gb, 2),
            "ram_gb": round(self.ram_gb, 2),
            "ram_used_gb": round(self.ram_used_gb, 2),
            "unified_memory": self.unified_memory,
            "unified_reserve_gb": round(self.unified_reserve_gb, 2),
            "gpu_asleep": self.is_gpu_sleeping,
            "posture": self.posture,
            "voice_engines": list(self.voice_engines),
            "stt_ready": self.stt_ready,
            "tts_ready": self.tts_ready,
            "llm_backends": list(self.llm_backends),
            "latency_ms": round(self.latency_ms, 2),
            "max_personas": self.max_personas,
            "active_personas": self.active_personas,
            "healthy": self.healthy,
            "url": self.url,
            "gpu_utilization_pct": self.gpu_utilization_pct,
            "tags": list(self.tags),
        }


@dataclass
class PersonaWorkload:
    """Resource and voice profile for one agent/persona seeking a mesh home."""

    persona_id: str
    needs_gpu: bool = False
    min_vram_gb: float = 0.0
    voice_tier: str = "neural"
    priority: int = 50
    pinned_node_id: Optional[str] = None
    needs_stt: bool = False
    needs_tts: bool = True
    needs_llm: bool = False
    preferred_voice_engines: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self.persona_id = str(self.persona_id or "").strip()
        if not self.persona_id:
            raise ValueError("PersonaWorkload.persona_id must be non-empty")
        self.needs_gpu = bool(self.needs_gpu)
        self.min_vram_gb = _nonneg_float(self.min_vram_gb)
        self.voice_tier = _normalize_voice_tier(self.voice_tier)
        self.priority = int(self.priority)
        pin = str(self.pinned_node_id or "").strip()
        self.pinned_node_id = pin if pin else None
        self.needs_stt = bool(self.needs_stt)
        self.needs_tts = bool(self.needs_tts)
        self.needs_llm = bool(self.needs_llm)
        self.preferred_voice_engines = _norm_str_tuple(self.preferred_voice_engines)

    @property
    def effective_needs_gpu(self) -> bool:
        """True if inference VRAM or GPU-bound voice cloning requires an active GPU."""
        return (
            self.needs_gpu
            or self.min_vram_gb > 0.0
            or (self.needs_tts and self.voice_tier == "clone")
        )

    @property
    def effective_min_vram_gb(self) -> float:
        """Minimum free GPU memory required for full-fidelity placement."""
        voice_floor = VOICE_TIER_MIN_VRAM_GB[self.voice_tier] if self.needs_tts else 0.0
        return max(self.min_vram_gb, voice_floor)

    def to_dict(self) -> dict[str, Any]:
        return {
            "persona_id": self.persona_id,
            "needs_gpu": self.needs_gpu,
            "min_vram_gb": round(self.min_vram_gb, 2),
            "voice_tier": self.voice_tier,
            "priority": self.priority,
            "pinned_node_id": self.pinned_node_id,
            "needs_stt": self.needs_stt,
            "needs_tts": self.needs_tts,
            "needs_llm": self.needs_llm,
            "preferred_voice_engines": list(self.preferred_voice_engines),
        }


@dataclass
class PlacementDecision:
    """Outcome of placing one persona onto a mesh device."""

    persona_id: str
    node_id: Optional[str]
    assigned: bool
    score: float = 0.0
    degraded: bool = False
    degraded_reason: str = ""
    effective_voice_tier: str = ""
    voice_engine: str = ""
    llm_backend: str = ""
    previous_node_id: Optional[str] = None
    sticky_kept: bool = False
    reasons: tuple[str, ...] = ()
    rejected_nodes: dict[str, str] = field(default_factory=dict)
    assigned_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "persona_id": self.persona_id,
            "node_id": self.node_id,
            "assigned": self.assigned,
            "score": round(self.score, 3),
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
            "effective_voice_tier": self.effective_voice_tier,
            "voice_engine": self.voice_engine,
            "llm_backend": self.llm_backend,
            "previous_node_id": self.previous_node_id,
            "sticky_kept": self.sticky_kept,
            "reasons": list(self.reasons),
            "rejected_nodes": dict(self.rejected_nodes),
            "assigned_at": self.assigned_at,
        }


@dataclass
class MigrationAction:
    """One concrete persona movement produced by ``rebalance()``."""

    persona_id: str
    from_node_id: Optional[str]
    to_node_id: Optional[str]
    reason: str
    degraded: bool = False
    degraded_reason: str = ""
    effective_voice_tier: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "persona_id": self.persona_id,
            "from_node_id": self.from_node_id,
            "to_node_id": self.to_node_id,
            "reason": self.reason,
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
            "effective_voice_tier": self.effective_voice_tier,
        }


@dataclass
class RebalancePlan:
    """Structured output of ``PersonaDevicePlacer.rebalance()``."""

    assignments: dict[str, PlacementDecision]
    migrations: list[MigrationAction]
    kept: list[str]
    unassigned: dict[str, str]
    timestamp: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "assignments": {pid: dec.to_dict() for pid, dec in self.assignments.items()},
            "migrations": [m.to_dict() for m in self.migrations],
            "kept": list(self.kept),
            "unassigned": dict(self.unassigned),
        }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically replace ``path`` with pretty-printed JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f"{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
    )
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                _log.debug("persona_placement: fsync of %s failed", tmp, exc_info=True)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                _log.debug("persona_placement: cannot remove %s", tmp, exc_info=True)


def _infer_max_personas(
    *,
    has_gpu: bool,
    unified_memory: bool,
    vram_gb: float,
    ram_gb: float,
) -> int:
    if unified_memory and max(vram_gb, ram_gb) >= 64.0:
        return 6
    if has_gpu and vram_gb >= 24.0:
        return 4
    if has_gpu and vram_gb >= 8.0:
        return 2
    if ram_gb >= 32.0:
        return 4
    return 2


class PersonaDevicePlacer:
    """Thread-safe, disk-persisted persona-to-device placement engine.

    Maintains sticky home assignments in ``~/.aither/persona-homes.json``
    (or ``AITHER_PERSONA_HOMES_FILE``) and automatically distributes personas
    across healthy AitherMesh nodes.
    """

    def __init__(
        self,
        path: Optional[Path] = None,
        *,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._now = now
        self._lock = threading.RLock()
        self._devices_cache: dict[str, DeviceNode] = {}
        self._state: dict[str, Any] = self._load()

    def _file(self) -> Path:
        return self._path if self._path is not None else persona_homes_path()

    def _empty_state(self) -> dict[str, Any]:
        return {
            "version": SCHEMA_VERSION,
            "updated_at": 0.0,
            "assignments": {},
            "unassigned": {},
        }

    def _load(self) -> dict[str, Any]:
        p = self._file()
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self._empty_state()
        if not isinstance(raw, dict):
            return self._empty_state()
        assignments = raw.get("assignments")
        unassigned = raw.get("unassigned")
        return {
            "version": int(raw.get("version") or SCHEMA_VERSION),
            "updated_at": _nonneg_float(raw.get("updated_at")),
            "assignments": dict(assignments) if isinstance(assignments, dict) else {},
            "unassigned": dict(unassigned) if isinstance(unassigned, dict) else {},
        }

    def _save(self) -> None:
        self._state["version"] = SCHEMA_VERSION
        self._state["updated_at"] = float(self._now())
        try:
            _atomic_write_json(self._file(), self._state)
        except OSError:
            # Fail-open: never crash callers if disk is temporarily read-only.
            _log.warning("persona_placement: could not persist assignments", exc_info=True)

    def reload(self) -> None:
        """Reload persisted assignments from disk."""
        with self._lock:
            self._state = self._load()

    @classmethod
    def from_awnode_status(
        cls,
        node_id: str,
        url: str,
        status_dict: Mapping[str, Any],
        *,
        latency_ms: float = 0.0,
        active_personas: int = 0,
        posture: Optional[str] = None,
        gpu_asleep: Optional[bool] = None,
        voice_engines: Optional[Iterable[str]] = None,
        max_personas: Optional[int] = None,
        arch: Optional[str] = None,
        hostname: Optional[str] = None,
        mesh_ip: Optional[str] = None,
        unified_reserve_gb: Optional[float] = None,
    ) -> DeviceNode:
        """Adapt a live ``awnode /status`` JSON payload into a :class:`DeviceNode`.

        Handles both discrete GPUs (``nvidia-smi`` MB readings, e.g. RTX 5090)
        and unified-memory parts (``nvidia-smi`` ``[N/A]`` + ``system`` RAM pool
        from ``awnode/memory_probe.py``, e.g. DGX Spark GB10 121.7 GiB).
        """
        data = status_dict if isinstance(status_dict, Mapping) else {}
        parsed_host = ""
        if url:
            try:
                parsed_host = urlparse(str(url)).hostname or ""
            except ValueError:
                parsed_host = ""

        resolved_hostname = str(hostname or data.get("hostname") or parsed_host or node_id).strip()
        resolved_mesh_ip = str(
            mesh_ip or data.get("mesh_ip") or data.get("overlay_ip") or parsed_host or ""
        ).strip()

        # Parse memory payload (supports both memory_probe's `gpu` and alias `gpus`).
        mem = data.get("memory")
        mem_dict = mem if isinstance(mem, Mapping) else {}
        raw_gpus = mem_dict.get("gpu")
        if raw_gpus is None:
            raw_gpus = mem_dict.get("gpus")
        gpu_list = (
            [g for g in raw_gpus if isinstance(g, Mapping)] if isinstance(raw_gpus, list) else []
        )

        sys_mem = mem_dict.get("system")
        sys_dict = sys_mem if isinstance(sys_mem, Mapping) else {}
        ram_total_mb = _nonneg_float(sys_dict.get("total_mb"))
        ram_used_mb = _nonneg_float(sys_dict.get("used_mb"))
        ram_gb = ram_total_mb / 1024.0
        ram_used_gb = ram_used_mb / 1024.0

        unified = bool(mem_dict.get("unified")) or any(
            bool(g.get("unified")) or g.get("vram_total_mb") is None for g in gpu_list
        )
        gpu_names = [
            str(g.get("name") or "").strip() for g in gpu_list if str(g.get("name") or "").strip()
        ]
        gpu_name = (
            " + ".join(gpu_names) if len(gpu_names) > 1 else (gpu_names[0] if gpu_names else "")
        )

        vram_total_mb = sum(_nonneg_float(g.get("vram_total_mb")) for g in gpu_list)
        vram_used_mb = sum(_nonneg_float(g.get("vram_used_mb")) for g in gpu_list)
        vram_gb = vram_total_mb / 1024.0
        vram_used_gb = vram_used_mb / 1024.0

        # On unified-memory parts (GB10), nvidia-smi reports [N/A] -> derive from system RAM.
        if unified and vram_gb <= 0.0 and ram_gb > 0.0:
            vram_gb = ram_gb
            vram_used_gb = ram_used_gb

        if unified_reserve_gb is not None:
            resolved_reserve = _nonneg_float(unified_reserve_gb)
        elif unified and ram_gb >= 32.0:
            resolved_reserve = DEFAULT_UNIFIED_RESERVE_GB
        else:
            resolved_reserve = 0.0

        utils: list[float] = []
        for g in gpu_list:
            raw_u = g.get("utilization_pct")
            if raw_u is not None:
                try:
                    utils.append(float(raw_u))
                except (TypeError, ValueError):
                    _log.debug("persona_placement: bad utilization_pct %r", raw_u)
        gpu_util_pct = (sum(utils) / len(utils)) if utils else None

        # Architecture detection
        raw_arch = str(arch or data.get("arch") or "").strip().lower()
        if not raw_arch:
            g_low = gpu_name.lower()
            raw_arch = "arm64" if any(h in g_low for h in _ARM64_GPU_HINTS) else "x86_64"

        # LLM backends from boolean flags + optional explicit list
        backends: list[str] = []
        explicit_backends = data.get("llm_backends")
        if isinstance(explicit_backends, (list, tuple, set)):
            backends.extend(str(b).strip().lower() for b in explicit_backends if str(b).strip())
        for key in _AWNODE_LLM_KEYS:
            if data.get(key):
                if key not in backends:
                    backends.append(key)
        mode_val = str(data.get("mode") or "").strip().lower()
        if mode_val in _AWNODE_LLM_KEYS and mode_val not in backends:
            backends.append(mode_val)

        # Posture and GPU-sleep detection
        fleet_host = data.get("fleet_host")
        fleet_dict = fleet_host if isinstance(fleet_host, Mapping) else {}
        resolved_posture = (
            str(posture or data.get("posture") or fleet_dict.get("posture") or "shop")
            .strip()
            .lower()
        )
        if gpu_asleep is not None:
            resolved_gpu_asleep = bool(gpu_asleep)
        else:
            resolved_gpu_asleep = bool(
                data.get("gpu_asleep")
                or fleet_dict.get("gpu_asleep")
                or resolved_posture in GPU_SLEEP_POSTURES
            )

        # Health status
        if "healthy" in data:
            healthy = bool(data.get("healthy"))
        else:
            st = str(data.get("status", "ok")).strip().lower()
            healthy = st in ("ok", "healthy", "ready", "up")
            verdict = str(fleet_dict.get("verdict") or "").strip().lower()
            if verdict in ("down", "dead", "unhealthy", "offline"):
                healthy = False

        # Voice / STT / TTS capabilities
        tts_ready = bool(data.get("tts_ready", data.get("voice", False)))
        stt_ready = bool(data.get("stt_ready", data.get("stt", False)))

        has_gpu = bool(gpu_name) or vram_gb > 0.0 or unified
        eff_vram = (vram_gb if vram_gb > 0.0 else ram_gb) if unified else vram_gb

        if voice_engines is not None:
            resolved_engines = _norm_str_tuple(voice_engines)
        elif data.get("voice_engines"):
            resolved_engines = _norm_str_tuple(data.get("voice_engines"))
        elif tts_ready:
            if has_gpu and not resolved_gpu_asleep and eff_vram >= 8.0:
                resolved_engines = ("qwen3-tts", "kokoro", "piper")
            else:
                resolved_engines = ("kokoro", "piper")
        else:
            resolved_engines = ()

        inferred_max = _infer_max_personas(
            has_gpu=has_gpu,
            unified_memory=unified,
            vram_gb=vram_gb,
            ram_gb=ram_gb,
        )
        resolved_max = (
            max(1, _safe_int(max_personas, inferred_max))
            if max_personas is not None
            else max(1, _safe_int(data.get("max_personas"), inferred_max) or inferred_max)
        )

        resolved_active = max(
            0,
            _safe_int(active_personas, 0)
            if active_personas
            else _safe_int(data.get("active_personas"), 0),
        )
        resolved_latency = _nonneg_float(latency_ms if latency_ms else data.get("latency_ms", 0.0))

        return DeviceNode(
            node_id=node_id,
            hostname=resolved_hostname,
            mesh_ip=resolved_mesh_ip,
            arch=raw_arch,
            gpu_name=gpu_name,
            vram_gb=vram_gb,
            ram_gb=ram_gb,
            vram_used_gb=vram_used_gb,
            ram_used_gb=ram_used_gb,
            unified_memory=unified,
            unified_reserve_gb=resolved_reserve,
            gpu_asleep=resolved_gpu_asleep,
            posture=resolved_posture,
            voice_engines=resolved_engines,
            stt_ready=stt_ready,
            tts_ready=tts_ready,
            llm_backends=tuple(backends),
            latency_ms=resolved_latency,
            max_personas=resolved_max,
            active_personas=resolved_active,
            healthy=healthy,
            url=str(url or ""),
            gpu_utilization_pct=gpu_util_pct,
            tags=_norm_str_tuple(data.get("tags")),
        )

    # ── Eligibility & Scoring ───────────────────────────────────────────

    def _effective_load(
        self,
        device: DeviceNode,
        *,
        exclude_persona: Optional[str] = None,
        planned_counts: Optional[Mapping[str, int]] = None,
        external_loads: Optional[Mapping[str, int]] = None,
    ) -> int:
        """Number of OTHER personas occupying ``device``."""
        if planned_counts is not None:
            ext = external_loads.get(device.node_id, 0) if external_loads else 0
            return ext + int(planned_counts.get(device.node_id, 0))

        assignments = self._state.get("assignments") or {}
        assigned_others = 0
        assigned_self = False
        for pid, rec in assignments.items():
            if not isinstance(rec, Mapping):
                continue
            if rec.get("node_id") != device.node_id:
                continue
            if exclude_persona and pid == exclude_persona:
                assigned_self = True
            else:
                assigned_others += 1

        reported = device.active_personas
        if assigned_self and reported > 0:
            # Don't double-count the persona being re-evaluated against itself.
            reported = max(0, reported - 1)
        return max(reported, assigned_others)

    def _check_primary_eligibility(
        self,
        persona: PersonaWorkload,
        device: DeviceNode,
        load: int,
    ) -> Optional[str]:
        """Return rejection reason if ``device`` is not primary-eligible, else ``None``."""
        if not device.healthy:
            return "unhealthy"
        if device.posture in UNAVAILABLE_POSTURES:
            return f"posture:{device.posture}"
        if persona.effective_needs_gpu:
            if device.is_gpu_sleeping:
                return "gpu-asleep"
            if not device.has_gpu:
                return "no-gpu"
            if persona.min_vram_gb > 0.0 and device.effective_vram_free_gb < persona.min_vram_gb:
                return (
                    f"insufficient-vram:"
                    f"{device.effective_vram_free_gb:.1f}gb<{persona.min_vram_gb:.1f}gb"
                )
        if persona.needs_tts and not device.supports_voice_tier(persona.voice_tier):
            return f"voice-tier-unsupported:{persona.voice_tier}"
        if persona.needs_stt and not device.stt_ready:
            return "stt-unavailable"
        if persona.needs_llm and not device.llm_backends:
            return "llm-unavailable"
        if load >= device.max_personas:
            return f"at-capacity:{load}/{device.max_personas}"
        return None

    def _score_candidate(
        self,
        persona: PersonaWorkload,
        device: DeviceNode,
        *,
        load: int,
        sticky_node_id: Optional[str],
        sticky_was_degraded: bool,
        effective_voice_tier: str,
    ) -> tuple[float, list[str]]:
        """Compute deterministic multi-factor placement score and audit reasons."""
        score = 0.0
        reasons: list[str] = []

        # 1. Explicit pin
        if persona.pinned_node_id and persona.pinned_node_id == device.node_id:
            score += _W_PINNED
            reasons.append("pinned")

        # 2. Hardware fit + unified memory (GB10) awareness
        if persona.effective_needs_gpu and device.gpu_available:
            free_vram = device.effective_vram_free_gb
            min_vram = persona.effective_min_vram_gb
            headroom_ratio = min(1.0, max(0.0, free_vram - min_vram) / max(8.0, min_vram or 8.0))
            vram_pts = 6.0 + 12.0 * headroom_ratio
            score += vram_pts
            reasons.append(f"vram_fit:{vram_pts:.1f}")

            if device.unified_memory:
                if min_vram >= 24.0 or free_vram >= 64.0 and min_vram >= 16.0:
                    score += 8.0
                    reasons.append("unified_large_pool:+8.0")
                else:
                    score += 2.0
                    reasons.append("unified_gpu:+2.0")
            else:
                score += 4.0
                reasons.append("discrete_gpu:+4.0")

            if device.gpu_utilization_pct is not None and device.gpu_utilization_pct > 0.0:
                util_pen = min(10.0, device.gpu_utilization_pct * 0.1)
                score -= util_pen
                reasons.append(f"gpu_util:-{util_pen:.1f}")
        else:
            # Non-GPU workload (or CPU fallback): conserve GPUs for GPU workloads!
            if not device.has_gpu:
                score += _W_CPU_CONSERVE_GPU
                reasons.append(f"cpu_conserve_gpu:+{_W_CPU_CONSERVE_GPU:.1f}")
            ram_pts = min(10.0, device.effective_ram_free_gb / 6.4)
            if ram_pts > 0.0:
                score += ram_pts
                reasons.append(f"ram_fit:{ram_pts:.1f}")

        # 3. Voice engine capability match
        if persona.needs_tts and effective_voice_tier:
            if effective_voice_tier == persona.voice_tier:
                score += _W_VOICE_TIER_MATCH
                reasons.append(f"voice_tier:{effective_voice_tier}")
            else:
                # Downgraded fallback tier gets proportional credit
                partial = _W_VOICE_TIER_MATCH * (VOICE_TIER_RANK.get(effective_voice_tier, 1) / 3.0)
                score += partial
                reasons.append(f"voice_fallback:{effective_voice_tier}")

            engines = set(device.voice_engines)
            if persona.preferred_voice_engines and any(
                e in engines for e in persona.preferred_voice_engines
            ):
                score += _W_VOICE_ENGINE_PREF
                reasons.append("voice_pref_engine")

            if effective_voice_tier == "clone" and (engines & CLONE_VOICE_ENGINES):
                score += _W_VOICE_SPECIALIZE
                reasons.append("clone_engine")
            elif effective_voice_tier == "fast-cpu" and (engines & FAST_CPU_VOICE_ENGINES):
                score += _W_VOICE_SPECIALIZE
                reasons.append("fast_cpu_engine")
            elif effective_voice_tier == "neural" and (engines & NEURAL_VOICE_ENGINES):
                score += _W_VOICE_SPECIALIZE
                reasons.append("neural_engine")

        if device.stt_ready:
            score += _W_STT_READY
            reasons.append("stt_ready")

        # 4. LLM backend readiness
        if device.llm_backends:
            score += _W_LLM_READY
            reasons.append("llm_ready")
            if any(b in device.llm_backends for b in ("vllm", "llamacpp", "genesis")):
                score += _W_LLM_FAST_BACKEND
                reasons.append("fast_llm")

        # 5. Spread / parallelism bonus (underloaded & idle nodes preferred)
        utilization = load / float(max(1, device.max_personas))
        if load == 0:
            score += _W_IDLE_NODE
            reasons.append(f"idle_spread:+{_W_IDLE_NODE:.1f}")
        headroom = _W_HEADROOM_MAX * max(0.0, 1.0 - utilization)
        if headroom > 0.0:
            score += headroom
            reasons.append(f"load_headroom:+{headroom:.1f}")
        elif load >= device.max_personas:
            over_pen = 15.0 * (load - device.max_personas + 1)
            score -= over_pen
            reasons.append(f"overloaded:-{over_pen:.1f}")

        # 6. Sticky home affinity (avoid thrashing on minor jitter)
        if (
            sticky_node_id
            and sticky_node_id == device.node_id
            and not sticky_was_degraded
            and load < device.max_personas
        ):
            score += _W_STICKY
            reasons.append(f"sticky_home:+{_W_STICKY:.1f}")

        # 7. Posture penalty for gaming/gpu-sleep desktop even for CPU workloads
        if device.is_gpu_sleeping:
            score -= _W_GPU_SLEEP_CPU_PENALTY
            reasons.append(f"gpu_sleep_posture:-{_W_GPU_SLEEP_CPU_PENALTY:.1f}")

        # 8. Latency tie-breaker
        if device.latency_ms > 0.0:
            lat_pen = min(_W_LATENCY_CAP, device.latency_ms * _W_LATENCY_PER_MS)
            score -= lat_pen
            reasons.append(f"latency:-{lat_pen:.2f}")

        return score, reasons

    def _select_device(
        self,
        persona: PersonaWorkload,
        devices: Sequence[DeviceNode],
        *,
        allow_fallback: bool = True,
        planned_counts: Optional[Mapping[str, int]] = None,
        external_loads: Optional[Mapping[str, int]] = None,
    ) -> PlacementDecision:
        """Pure selection logic (caller holds ``self._lock``)."""
        prev_rec = (self._state.get("assignments") or {}).get(persona.persona_id)
        prev_node_id = (
            str(prev_rec.get("node_id"))
            if isinstance(prev_rec, Mapping) and prev_rec.get("node_id")
            else None
        )
        prev_was_degraded = bool(isinstance(prev_rec, Mapping) and prev_rec.get("degraded"))
        ts = float(self._now())

        # Deduplicate devices by node_id (latest entry wins), preserving order.
        deduped_map: dict[str, DeviceNode] = {}
        for dev in devices:
            deduped_map[dev.node_id] = dev
        unique_devices = list(deduped_map.values())

        rejected: dict[str, str] = {}
        primary_candidates: list[tuple[tuple[float, float, str], float, DeviceNode, list[str]]] = []

        for dev in unique_devices:
            load = self._effective_load(
                dev,
                exclude_persona=persona.persona_id,
                planned_counts=planned_counts,
                external_loads=external_loads,
            )
            reason = self._check_primary_eligibility(persona, dev, load)
            if reason is not None:
                rejected[dev.node_id] = reason
                continue

            score, reasons = self._score_candidate(
                persona,
                dev,
                load=load,
                sticky_node_id=prev_node_id,
                sticky_was_degraded=prev_was_degraded,
                effective_voice_tier=persona.voice_tier if persona.needs_tts else "",
            )
            sort_key = (-round(score, 6), dev.latency_ms, dev.node_id)
            primary_candidates.append((sort_key, score, dev, reasons))

        if primary_candidates:
            primary_candidates.sort(key=lambda item: item[0])
            _, best_score, best_dev, best_reasons = primary_candidates[0]
            eff_tier = persona.voice_tier if persona.needs_tts else ""
            return PlacementDecision(
                persona_id=persona.persona_id,
                node_id=best_dev.node_id,
                assigned=True,
                score=best_score,
                degraded=False,
                degraded_reason="",
                effective_voice_tier=eff_tier,
                voice_engine=best_dev.pick_voice_engine(eff_tier, persona.preferred_voice_engines)
                if eff_tier
                else "",
                llm_backend=best_dev.pick_llm_backend(),
                previous_node_id=prev_node_id,
                sticky_kept=(best_dev.node_id == prev_node_id),
                reasons=tuple(best_reasons),
                rejected_nodes=rejected,
                assigned_at=ts,
            )

        if not allow_fallback:
            return PlacementDecision(
                persona_id=persona.persona_id,
                node_id=None,
                assigned=False,
                score=0.0,
                degraded=True,
                degraded_reason="no-primary-device",
                previous_node_id=prev_node_id,
                rejected_nodes=rejected,
                assigned_at=ts,
            )

        # Fallback Pass 1: healthy, hardware-capable nodes that are merely at capacity.
        overflow_candidates: list[
            tuple[tuple[float, float, float, str], float, DeviceNode, list[str]]
        ] = []
        for dev in unique_devices:
            rej = rejected.get(dev.node_id, "")
            if not rej.startswith("at-capacity:"):
                continue
            load = self._effective_load(
                dev,
                exclude_persona=persona.persona_id,
                planned_counts=planned_counts,
                external_loads=external_loads,
            )
            score, reasons = self._score_candidate(
                persona,
                dev,
                load=load,
                sticky_node_id=prev_node_id,
                sticky_was_degraded=prev_was_degraded,
                effective_voice_tier=persona.voice_tier if persona.needs_tts else "",
            )
            util = load / float(max(1, dev.max_personas))
            sort_key = (round(util, 6), -round(score, 6), dev.latency_ms, dev.node_id)
            overflow_candidates.append((sort_key, score, dev, reasons + ["fallback:over-capacity"]))

        if overflow_candidates:
            overflow_candidates.sort(key=lambda item: item[0])
            _, best_score, best_dev, best_reasons = overflow_candidates[0]
            eff_tier = persona.voice_tier if persona.needs_tts else ""
            return PlacementDecision(
                persona_id=persona.persona_id,
                node_id=best_dev.node_id,
                assigned=True,
                score=best_score,
                degraded=True,
                degraded_reason="over-capacity",
                effective_voice_tier=eff_tier,
                voice_engine=best_dev.pick_voice_engine(eff_tier, persona.preferred_voice_engines)
                if eff_tier
                else "",
                llm_backend=best_dev.pick_llm_backend(),
                previous_node_id=prev_node_id,
                sticky_kept=(best_dev.node_id == prev_node_id),
                reasons=tuple(best_reasons),
                rejected_nodes=rejected,
                assigned_at=ts,
            )

        # Fallback Pass 2: graceful degraded placement on a healthy peer
        # (e.g. Ryzen 9 CPU fast-cpu/neural voice when 5090 enters gpu-sleep).
        # STRICT RULE: never place a GPU-requiring persona onto a gpu_asleep node!
        degraded_candidates: list[
            tuple[tuple[int, float, float, str], float, DeviceNode, str, str, list[str]]
        ] = []
        for dev in unique_devices:
            if not dev.is_available:
                continue
            if persona.effective_needs_gpu and dev.is_gpu_sleeping:
                continue

            best_tier = (
                dev.best_voice_tier(max_tier=persona.voice_tier) if persona.needs_tts else ""
            )
            # Must be able to provide at least degraded voice or local compute/LLM.
            if persona.needs_tts and not best_tier and not dev.llm_backends:
                continue

            load = self._effective_load(
                dev,
                exclude_persona=persona.persona_id,
                planned_counts=planned_counts,
                external_loads=external_loads,
            )
            score, reasons = self._score_candidate(
                persona,
                dev,
                load=load,
                sticky_node_id=prev_node_id,
                sticky_was_degraded=True,
                effective_voice_tier=best_tier or "",
            )

            deg_parts: list[str] = []
            if persona.effective_needs_gpu and not dev.gpu_available:
                deg_parts.append("gpu-unavailable-cpu-fallback")
            elif (
                persona.effective_needs_gpu
                and dev.effective_vram_free_gb < persona.effective_min_vram_gb
            ):
                deg_parts.append("insufficient-vram-fallback")
            if persona.needs_tts and best_tier != persona.voice_tier:
                deg_parts.append(
                    f"voice-tier-downgraded:{persona.voice_tier}->{best_tier or 'none'}"
                )
            if persona.needs_stt and not dev.stt_ready:
                deg_parts.append("stt-unavailable")
            if load >= dev.max_personas:
                deg_parts.append("over-capacity")
            deg_reason = ";".join(deg_parts) or "degraded-fallback"

            # Prefer fallback nodes that actually have TTS ready when TTS is needed,
            # and prefer nodes with free capacity.
            has_voice_rank = 0 if (not persona.needs_tts or bool(best_tier)) else 1
            sort_key = (has_voice_rank, -round(score, 6), dev.latency_ms, dev.node_id)
            degraded_candidates.append(
                (
                    sort_key,
                    score,
                    dev,
                    best_tier or "",
                    deg_reason,
                    reasons + [f"fallback:{deg_reason}"],
                )
            )

        if degraded_candidates:
            degraded_candidates.sort(key=lambda item: item[0])
            _, best_score, best_dev, eff_tier, deg_reason, best_reasons = degraded_candidates[0]
            fallback_prefs = persona.preferred_voice_engines
            if persona.voice_tier == "clone" and not best_dev.gpu_available:
                # Prefer CPU voice-cloning fallback (e.g. Pocket TTS 100M) if hosted on the peer.
                fallback_prefs = tuple(fallback_prefs) + tuple(sorted(CPU_CLONE_VOICE_ENGINES))
            return PlacementDecision(
                persona_id=persona.persona_id,
                node_id=best_dev.node_id,
                assigned=True,
                score=best_score,
                degraded=True,
                degraded_reason=deg_reason,
                effective_voice_tier=eff_tier,
                voice_engine=best_dev.pick_voice_engine(eff_tier, fallback_prefs)
                if eff_tier
                else "",
                llm_backend=best_dev.pick_llm_backend(),
                previous_node_id=prev_node_id,
                sticky_kept=(best_dev.node_id == prev_node_id),
                reasons=tuple(best_reasons),
                rejected_nodes=rejected,
                assigned_at=ts,
            )

        return PlacementDecision(
            persona_id=persona.persona_id,
            node_id=None,
            assigned=False,
            score=0.0,
            degraded=True,
            degraded_reason="no-eligible-device",
            previous_node_id=prev_node_id,
            rejected_nodes=rejected,
            assigned_at=ts,
        )

    def _record_decision(self, decision: PlacementDecision) -> None:
        """Store one placement decision into in-memory state (caller holds ``self._lock``)."""
        assignments = self._state.setdefault("assignments", {})
        unassigned = self._state.setdefault("unassigned", {})
        if decision.assigned and decision.node_id:
            assignments[decision.persona_id] = decision.to_dict()
            unassigned.pop(decision.persona_id, None)
        else:
            assignments.pop(decision.persona_id, None)
            unassigned[decision.persona_id] = decision.degraded_reason or "no-eligible-device"

    # ── Public API ──────────────────────────────────────────────────────

    def assign(
        self,
        persona: PersonaWorkload,
        devices: Sequence[DeviceNode],
        *,
        allow_fallback: bool = True,
        persist: bool = True,
    ) -> PlacementDecision:
        """Assign ``persona`` to the best available device in ``devices``.

        Persists the updated home assignment atomically to disk when ``persist``
        is True.
        """
        with self._lock:
            for d in devices:
                self._devices_cache[d.node_id] = d
            decision = self._select_device(
                persona,
                devices,
                allow_fallback=allow_fallback,
            )
            self._record_decision(decision)
            if persist:
                self._save()
            return decision

    def rebalance(
        self,
        personas: Sequence[PersonaWorkload],
        devices: Sequence[DeviceNode],
        *,
        allow_fallback: bool = True,
        persist: bool = True,
    ) -> RebalancePlan:
        """Re-evaluate all ``personas`` against live ``devices`` and produce a migration plan.

        Automatically migrates personas off offline, ``gpu-sleep``/gaming, or
        overloaded nodes onto healthy peers, upgrades previously degraded
        personas when primary hardware returns, and falls back gracefully to
        CPU fast voice rather than stranding a persona when no GPU is up.
        """
        with self._lock:
            self._devices_cache = {d.node_id: d for d in devices}
            devices_by_id = self._devices_cache
            prev_assignments = dict(self._state.get("assignments") or {})
            prev_homes: dict[str, Optional[str]] = {
                p.persona_id: (
                    str(prev_assignments[p.persona_id].get("node_id"))
                    if isinstance(prev_assignments.get(p.persona_id), Mapping)
                    and prev_assignments[p.persona_id].get("node_id")
                    else None
                )
                for p in personas
            }
            prev_degraded: dict[str, bool] = {
                p.persona_id: bool(
                    isinstance(prev_assignments.get(p.persona_id), Mapping)
                    and prev_assignments[p.persona_id].get("degraded")
                )
                for p in personas
            }

            # Separate external (untracked) load from load belonging to personas in this pass.
            tracked_per_node: dict[str, int] = {}
            for nid in prev_homes.values():
                if nid:
                    tracked_per_node[nid] = tracked_per_node.get(nid, 0) + 1
            external_loads: dict[str, int] = {
                d.node_id: max(0, d.active_personas - tracked_per_node.get(d.node_id, 0))
                for d in devices
            }

            ordered = sorted(personas, key=lambda p: (-p.priority, p.persona_id))
            planned_counts: dict[str, int] = {d.node_id: 0 for d in devices}

            decisions: dict[str, PlacementDecision] = {}
            migrations: list[MigrationAction] = []
            kept: list[str] = []
            unassigned: dict[str, str] = {}

            for persona in ordered:
                dec = self._select_device(
                    persona,
                    devices,
                    allow_fallback=allow_fallback,
                    planned_counts=planned_counts,
                    external_loads=external_loads,
                )
                decisions[persona.persona_id] = dec
                self._record_decision(dec)
                if dec.assigned and dec.node_id:
                    planned_counts[dec.node_id] = planned_counts.get(dec.node_id, 0) + 1
                else:
                    unassigned[persona.persona_id] = dec.degraded_reason or "no-eligible-device"

                prev_id = prev_homes.get(persona.persona_id)
                if dec.node_id == prev_id and dec.node_id is not None:
                    kept.append(persona.persona_id)
                elif dec.node_id != prev_id:
                    reason = self._migration_reason(
                        persona=persona,
                        prev_id=prev_id,
                        prev_was_degraded=prev_degraded.get(persona.persona_id, False),
                        decision=dec,
                        devices_by_id=devices_by_id,
                        tracked_per_node=tracked_per_node,
                    )
                    migrations.append(
                        MigrationAction(
                            persona_id=persona.persona_id,
                            from_node_id=prev_id,
                            to_node_id=dec.node_id,
                            reason=reason,
                            degraded=dec.degraded,
                            degraded_reason=dec.degraded_reason,
                            effective_voice_tier=dec.effective_voice_tier,
                        )
                    )

            if persist:
                self._save()

            return RebalancePlan(
                assignments=decisions,
                migrations=migrations,
                kept=kept,
                unassigned=unassigned,
                timestamp=float(self._now()),
            )

    @staticmethod
    def _migration_reason(
        *,
        persona: PersonaWorkload,
        prev_id: Optional[str],
        prev_was_degraded: bool,
        decision: PlacementDecision,
        devices_by_id: Mapping[str, DeviceNode],
        tracked_per_node: Mapping[str, int],
    ) -> str:
        if not prev_id:
            return "initial-placement"
        prev_dev = devices_by_id.get(prev_id)
        if prev_dev is None:
            return "source-node-missing"
        if not prev_dev.healthy:
            return "source-node-offline"
        if prev_dev.posture in UNAVAILABLE_POSTURES:
            return f"source-posture:{prev_dev.posture}"
        if prev_dev.is_gpu_sleeping and persona.effective_needs_gpu:
            return "source-gpu-sleep"
        if prev_was_degraded and not decision.degraded and decision.assigned:
            return "recovered-from-degraded"
        if max(prev_dev.active_personas, tracked_per_node.get(prev_id, 0)) > prev_dev.max_personas:
            return "source-node-overloaded"
        if persona.pinned_node_id and persona.pinned_node_id == decision.node_id:
            return "pinned-node"
        if not decision.assigned:
            return decision.degraded_reason or "no-eligible-device"
        return "load-rebalance"

    def get_home(self, persona_id: str) -> Optional[dict[str, Any]]:
        """Return the persisted home assignment record for ``persona_id``, or ``None``."""
        with self._lock:
            rec = (self._state.get("assignments") or {}).get(str(persona_id or "").strip())
            return dict(rec) if isinstance(rec, Mapping) else None

    def release(self, persona_id: str, *, persist: bool = True) -> bool:
        """Remove a persona's persisted home assignment."""
        pid = str(persona_id or "").strip()
        with self._lock:
            assignments = self._state.get("assignments") or {}
            unassigned = self._state.get("unassigned") or {}
            existed = (pid in assignments) or (pid in unassigned)
            assignments.pop(pid, None)
            unassigned.pop(pid, None)
            if existed and persist:
                self._save()
            return existed

    def clear(self, *, persist: bool = True) -> None:
        """Clear all home assignments."""
        with self._lock:
            self._state = self._empty_state()
            if persist:
                self._save()

    def status(self, devices: Optional[Sequence[DeviceNode]] = None) -> dict[str, Any]:
        """Return a complete snapshot of home assignments, per-device utilization, and issues."""
        with self._lock:
            if devices is not None:
                device_map = {d.node_id: d for d in devices}
            else:
                device_map = dict(self._devices_cache)

            assignments = {
                pid: dict(rec)
                for pid, rec in (self._state.get("assignments") or {}).items()
                if isinstance(rec, Mapping)
            }
            unassigned = dict(self._state.get("unassigned") or {})
            degraded = {
                pid: str(rec.get("degraded_reason") or "degraded")
                for pid, rec in assignments.items()
                if rec.get("degraded")
            }

            per_device_personas: dict[str, list[str]] = {}
            for pid, rec in sorted(assignments.items()):
                nid = str(rec.get("node_id") or "")
                if nid:
                    per_device_personas.setdefault(nid, []).append(pid)

            device_rows: dict[str, dict[str, Any]] = {}
            for nid, dev in sorted(device_map.items()):
                hosted = per_device_personas.get(nid, [])
                active = max(dev.active_personas, len(hosted))
                row = dev.to_dict()
                row["assigned_personas"] = hosted
                row["active_personas"] = active
                row["utilization"] = round(active / float(max(1, dev.max_personas)), 3)
                device_rows[nid] = row

            # Include any persisted node_ids not currently in device_map
            for nid, hosted in sorted(per_device_personas.items()):
                if nid not in device_rows:
                    device_rows[nid] = {
                        "node_id": nid,
                        "healthy": False,
                        "assigned_personas": hosted,
                        "active_personas": len(hosted),
                        "utilization": 1.0,
                        "stale": True,
                    }

            healthy_devices = sum(1 for d in device_map.values() if d.is_available)
            return {
                "version": SCHEMA_VERSION,
                "persistence_path": str(self._file()),
                "updated_at": float(self._state.get("updated_at") or 0.0),
                "summary": {
                    "total_assigned": len(assignments),
                    "degraded_count": len(degraded),
                    "unassigned_count": len(unassigned),
                    "healthy_devices": healthy_devices,
                    "total_devices": len(device_map),
                },
                "assignments": assignments,
                "devices": device_rows,
                "degraded": degraded,
                "unassigned": unassigned,
            }


def device_from_dict(raw: Mapping[str, Any]) -> DeviceNode:
    """Build a :class:`DeviceNode` from a JSON dict or an ``awnode /status`` envelope.

    Accepts either direct :class:`DeviceNode` fields or an envelope carrying
    ``awnode_status`` / ``status_dict`` (or a live ``awnode /status`` dict with
    ``memory`` + ``node_id``).
    """
    if not isinstance(raw, Mapping):
        raise ValueError("device entry must be a JSON object")
    node_id = str(raw.get("node_id") or "").strip()
    if not node_id:
        raise ValueError("device entry requires a non-empty 'node_id'")

    status_payload = raw.get("awnode_status")
    if status_payload is None:
        status_payload = raw.get("status_dict")
    if isinstance(status_payload, Mapping):
        return PersonaDevicePlacer.from_awnode_status(
            node_id,
            str(raw.get("url") or ""),
            status_payload,
            latency_ms=_nonneg_float(raw.get("latency_ms", 0.0)),
            active_personas=max(0, _safe_int(raw.get("active_personas"), 0)),
            posture=str(raw["posture"]) if raw.get("posture") else None,
            gpu_asleep=bool(raw["gpu_asleep"]) if "gpu_asleep" in raw else None,
            voice_engines=raw.get("voice_engines"),
            max_personas=raw.get("max_personas"),
            arch=str(raw["arch"]) if raw.get("arch") else None,
            hostname=str(raw["hostname"]) if raw.get("hostname") else None,
            mesh_ip=str(raw["mesh_ip"]) if raw.get("mesh_ip") else None,
            unified_reserve_gb=raw.get("unified_reserve_gb"),
        )
    if isinstance(raw.get("memory"), Mapping):
        return PersonaDevicePlacer.from_awnode_status(
            node_id,
            str(raw.get("url") or ""),
            raw,
        )

    return DeviceNode(
        node_id=node_id,
        hostname=str(raw.get("hostname") or ""),
        mesh_ip=str(raw.get("mesh_ip") or ""),
        arch=str(raw.get("arch") or "x86_64"),
        gpu_name=str(raw.get("gpu_name") or ""),
        vram_gb=_nonneg_float(raw.get("vram_gb", 0.0)),
        ram_gb=_nonneg_float(raw.get("ram_gb", 0.0)),
        unified_memory=bool(raw.get("unified_memory", False)),
        gpu_asleep=bool(raw.get("gpu_asleep", False)),
        posture=str(raw.get("posture") or "shop"),
        voice_engines=_norm_str_tuple(raw.get("voice_engines")),
        stt_ready=bool(raw.get("stt_ready", False)),
        tts_ready=bool(raw.get("tts_ready", False)),
        llm_backends=_norm_str_tuple(raw.get("llm_backends")),
        latency_ms=_nonneg_float(raw.get("latency_ms", 0.0)),
        max_personas=max(1, _safe_int(raw.get("max_personas", 4), 4)),
        active_personas=max(0, _safe_int(raw.get("active_personas", 0), 0)),
        healthy=bool(raw.get("healthy", True)),
        url=str(raw.get("url") or ""),
        vram_used_gb=_nonneg_float(raw.get("vram_used_gb", 0.0)),
        ram_used_gb=_nonneg_float(raw.get("ram_used_gb", 0.0)),
        unified_reserve_gb=_nonneg_float(raw.get("unified_reserve_gb", 0.0)),
        gpu_utilization_pct=(
            _nonneg_float(raw["gpu_utilization_pct"])
            if raw.get("gpu_utilization_pct") is not None
            else None
        ),
        tags=_norm_str_tuple(raw.get("tags")),
    )


def persona_from_dict(raw: Mapping[str, Any]) -> PersonaWorkload:
    """Build a :class:`PersonaWorkload` from a JSON dict."""
    if not isinstance(raw, Mapping):
        raise ValueError("persona entry must be a JSON object")
    persona_id = str(raw.get("persona_id") or "").strip()
    if not persona_id:
        raise ValueError("persona entry requires a non-empty 'persona_id'")
    return PersonaWorkload(
        persona_id=persona_id,
        needs_gpu=bool(raw.get("needs_gpu", False)),
        min_vram_gb=_nonneg_float(raw.get("min_vram_gb", 0.0)),
        voice_tier=str(raw.get("voice_tier") or "neural"),
        priority=_safe_int(raw.get("priority", 50), 50),
        pinned_node_id=str(raw.get("pinned_node_id") or "").strip() or None,
        needs_stt=bool(raw.get("needs_stt", False)),
        needs_tts=bool(raw.get("needs_tts", True)),
        needs_llm=bool(raw.get("needs_llm", False)),
        preferred_voice_engines=_norm_str_tuple(raw.get("preferred_voice_engines")),
    )


def mount(
    app: Any,
    auth: Any,
    require_owner: Any,
    placer: Optional[PersonaDevicePlacer] = None,
    discover_fn: Optional[Callable[[], Sequence[DeviceNode]]] = None,
    workloads_fn: Optional[Callable[[], Sequence[PersonaWorkload]]] = None,
) -> PersonaDevicePlacer:
    """Mount persona-placement routes onto the harness daemon FastAPI ``app``.

    Routes:
    - ``GET /personas/homes``: read-only status snapshot (any authenticated caller
      whose path scope allows it, including paired ``awconnect`` extensions).
    - ``GET /personas/devices``: read-only live AitherMesh device snapshot.
    - ``POST /personas/assign``: owner-only single-persona assignment.
    - ``POST /personas/rebalance``: owner-only fleet-wide rebalance + migration plan.
    - ``POST /personas/auto-rebalance``: owner-only live discovery + default-roster
      rebalance across healthy AitherMesh devices.
    """
    from fastapi import Body, Depends, HTTPException

    engine = placer if placer is not None else PersonaDevicePlacer()

    def _discover_live_devices() -> list[DeviceNode]:
        if discover_fn is not None:
            raw_devs = discover_fn()
        else:
            from adk.harnesses.mesh_discovery import discover_mesh_devices

            raw_devs = discover_mesh_devices()
        out: list[DeviceNode] = []
        for item in raw_devs or ():
            if isinstance(item, DeviceNode):
                out.append(item)
            elif isinstance(item, Mapping):
                out.append(device_from_dict(item))
        return out

    def _default_workloads() -> list[PersonaWorkload]:
        if workloads_fn is not None:
            raw_workloads = workloads_fn()
        else:
            from adk.harnesses.mesh_discovery import default_persona_workloads

            raw_workloads = default_persona_workloads()
        out: list[PersonaWorkload] = []
        for item in raw_workloads or ():
            if isinstance(item, PersonaWorkload):
                out.append(item)
            elif isinstance(item, Mapping):
                out.append(persona_from_dict(item))
        return out

    @app.get("/personas/homes", dependencies=[Depends(auth)])
    def personas_homes() -> dict[str, Any]:
        return engine.status()

    @app.get("/personas/devices", dependencies=[Depends(auth)])
    def personas_devices() -> dict[str, Any]:
        try:
            devices = _discover_live_devices()
        except Exception:  # noqa: BLE001 -- fail-open live device probe
            devices = []
        return {
            "ok": True,
            "devices": [d.to_dict() for d in devices],
            "summary": {
                "total": len(devices),
                "healthy": sum(1 for d in devices if d.is_available),
                "gpu_available": sum(1 for d in devices if d.gpu_available),
                "gpu_asleep": sum(1 for d in devices if d.is_gpu_sleeping),
            },
            "discovered_at": float(engine._now()),
        }

    @app.post("/personas/assign", dependencies=[Depends(require_owner)])
    def personas_assign(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        if not isinstance(body, Mapping):
            raise HTTPException(status_code=400, detail="request body must be a JSON object")
        raw_persona = body.get("persona") if isinstance(body.get("persona"), Mapping) else body
        raw_devices = body.get("devices")
        if not isinstance(raw_devices, list):
            raise HTTPException(status_code=400, detail="'devices' must be a JSON array")
        try:
            persona = persona_from_dict(raw_persona)
            devices = [device_from_dict(d) for d in raw_devices]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        allow_fallback = bool(body.get("allow_fallback", True))
        persist = bool(body.get("persist", True))
        decision = engine.assign(
            persona,
            devices,
            allow_fallback=allow_fallback,
            persist=persist,
        )
        return {"ok": decision.assigned, "decision": decision.to_dict()}

    @app.post("/personas/rebalance", dependencies=[Depends(require_owner)])
    def personas_rebalance(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        if not isinstance(body, Mapping):
            raise HTTPException(status_code=400, detail="request body must be a JSON object")
        raw_personas = body.get("personas")
        raw_devices = body.get("devices")
        if not isinstance(raw_personas, list):
            raise HTTPException(status_code=400, detail="'personas' must be a JSON array")
        if not isinstance(raw_devices, list):
            raise HTTPException(status_code=400, detail="'devices' must be a JSON array")
        try:
            personas = [persona_from_dict(p) for p in raw_personas]
            devices = [device_from_dict(d) for d in raw_devices]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        allow_fallback = bool(body.get("allow_fallback", True))
        persist = bool(body.get("persist", True))
        plan = engine.rebalance(
            personas,
            devices,
            allow_fallback=allow_fallback,
            persist=persist,
        )
        return {
            "ok": True,
            "plan": plan.to_dict(),
            "status": engine.status(devices),
        }

    @app.post("/personas/auto-rebalance", dependencies=[Depends(require_owner)])
    def personas_auto_rebalance(
        body: Optional[dict[str, Any]] = Body(default=None),
    ) -> dict[str, Any]:
        if body is not None and not isinstance(body, Mapping):
            raise HTTPException(status_code=400, detail="request body must be a JSON object")
        payload = body if isinstance(body, Mapping) else {}
        if "personas" in payload and payload["personas"] is not None:
            raw_personas = payload["personas"]
            if not isinstance(raw_personas, list):
                raise HTTPException(status_code=400, detail="'personas' must be a JSON array")
            try:
                personas = [persona_from_dict(p) for p in raw_personas]
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        else:
            personas = _default_workloads()

        try:
            devices = _discover_live_devices()
        except Exception:  # noqa: BLE001 -- fail-open live discovery
            devices = []

        allow_fallback = bool(payload.get("allow_fallback", True))
        persist = bool(payload.get("persist", True))
        plan = engine.rebalance(
            personas,
            devices,
            allow_fallback=allow_fallback,
            persist=persist,
        )
        return {
            "ok": True,
            "plan": plan.to_dict(),
            "devices": [d.to_dict() for d in devices],
            "status": engine.status(devices),
        }

    return engine


__all__ = [
    "CLONE_VOICE_ENGINES",
    "CPU_CLONE_VOICE_ENGINES",
    "DEFAULT_UNIFIED_RESERVE_GB",
    "DeviceNode",
    "ENV_HOMES_FILE",
    "FAST_CPU_VOICE_ENGINES",
    "GPU_SLEEP_POSTURES",
    "MigrationAction",
    "NEURAL_VOICE_ENGINES",
    "PersonaDevicePlacer",
    "PersonaWorkload",
    "PlacementDecision",
    "RebalancePlan",
    "SCHEMA_VERSION",
    "UNAVAILABLE_POSTURES",
    "VOICE_ENGINE_VRAM_GB",
    "VOICE_TIERS",
    "VOICE_TIER_MIN_VRAM_GB",
    "VOICE_TIER_RANK",
    "device_from_dict",
    "mount",
    "persona_from_dict",
    "persona_homes_path",
]
