"""Live AitherMesh / ``awnode`` device auto-discovery and default persona roster.

Discovers candidate ``awnode`` endpoints across local loopback, environment
configuration, local AitherMesh state files, and optional fleet metadata,
probes ``GET /status`` concurrently with short bounded timeouts, and adapts
each result into :class:`~adk.harnesses.persona_placement.DeviceNode` via
:meth:`~adk.harnesses.persona_placement.PersonaDevicePlacer.from_awnode_status`.

Design invariants:
- Python 3.10-compatible, stdlib-only (no ``httpx``, ``requests``, or ``PyYAML``).
- Fail-open on every I/O, parse, DNS, TLS, and HTTP error (never crashes caller).
- Strictly bounded per-probe timeouts (clamped to ``<= 2.0 s``) with concurrent
  probing via :class:`concurrent.futures.ThreadPoolExecutor`.
- Always verifies TLS certificates for ``https://`` endpoints using system roots
  plus the AitherNet internal CA bundle when installed (never ``verify=False`` /
  ``ssl.CERT_NONE``).
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import re
import ssl
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from adk.harnesses.persona_placement import (
    CLONE_VOICE_ENGINES,
    FAST_CPU_VOICE_ENGINES,
    GPU_SLEEP_POSTURES,
    NEURAL_VOICE_ENGINES,
    VOICE_TIERS,
    DeviceNode,
    PersonaDevicePlacer,
    PersonaWorkload,
)

_log = logging.getLogger(__name__)

#: Environment variables honored by mesh discovery.
ENV_AWNODE_PORT = "AITHERNODE_PORT"
ENV_MESH_NODES = "AITHER_MESH_NODES"
ENV_AGENT_VOICES_FILE = "AITHER_AGENT_VOICES_FILE"
ENV_NODE_CAPABILITIES_FILE = "AITHER_NODE_CAPABILITIES_FILE"
ENV_FLEET_HOST_STATUS_FILE = "AITHER_FLEET_HOST_STATUS_FILE"
ENV_CA_BUNDLE = "AITHER_CA_BUNDLE"

#: Default local ``awnode`` port and bounded probe timing limits.
DEFAULT_AWNODE_PORT = 8090
DEFAULT_PROBE_TIMEOUT_S = 1.5
MAX_PROBE_TIMEOUT_S = 2.0
MIN_PROBE_TIMEOUT_S = 0.1
DEFAULT_MAX_WORKERS = 8

#: Cap response body size from ``GET /status`` so a misbehaving peer cannot OOM us.
_MAX_STATUS_BYTES = 1_048_576

#: Allowed URL schemes for ``awnode`` probing (prevents file:// / non-HTTP SSRF).
_ALLOWED_SCHEMES = frozenset({"http", "https"})

#: Loopback hostnames treated as the local machine for fleet-host metadata.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

#: Built-in fallback capability kinds matching the platform's ``config/node_capabilities.yaml``
#: plus the voice lend kinds documented in ``.claude/reference/voice-mesh-placement.md``.
DEFAULT_NODE_CAPABILITY_KINDS: dict[str, dict[str, str]] = {
    "mcp_host": {"meaning": "Hosts MCP tools other agents on the mesh may call."},
    "relay": {"meaning": "Runs a relay that other devices dial into."},
    "agent_loop": {"meaning": "Runs agent loops on behalf of the owner's workspace."},
    "tool_exec": {"meaning": "Executes tool calls in its own sandbox."},
    "storage": {"meaning": "Holds files/blobs for the workspace."},
    "jobs": {"meaning": "Runs distributed batch jobs."},
    "embed_cpu": {"meaning": "Computes embeddings on CPU."},
    "embed_gpu": {"meaning": "Computes embeddings on a GPU."},
    "llm_small": {"meaning": "Serves a small LLM on device."},
    "llm_large": {"meaning": "Serves a large LLM on device."},
    "kv_holder": {"meaning": "Holds part of a model's KV cache."},
    "inference_gpu": {"meaning": "Runs GPU inference for the pool."},
    "voice_tts_cpu": {
        "meaning": "Serves fast CPU TTS (Piper / Kokoro CPU / Supertonic / Pocket TTS)."
    },
    "voice_tts_gpu": {
        "meaning": "Serves GPU-accelerated neural TTS (Kokoro CUDA / Qwen3-TTS 0.6B)."
    },
    "voice_clone_gpu": {
        "meaning": "Serves real-time zero-shot voice cloning (Qwen3-TTS / CosyVoice 3)."
    },
    "voice_stt_cpu": {"meaning": "Serves CPU streaming/block STT (Moonshine v2 / Parakeet INT8)."},
    "voice_stt_gpu": {
        "meaning": "Serves GPU-accelerated STT (Nemotron Speech Streaming / Parakeet)."
    },
    "voice_duplex": {"meaning": "Serves full-duplex speech-to-speech (PersonaPlex-7B / Moshi)."},
}

#: Canonical 8-persona roster aligned with ``.claude/reference/voice-mesh-placement.md``
#: Section 4.1 and the platform's ``config/agent_voices.json``.
CANONICAL_PERSONA_DEFAULTS: dict[str, dict[str, Any]] = {
    "aither": {
        "priority": 100,
        "needs_gpu": True,
        "min_vram_gb": 8.0,
        "voice_tier": "fast-cpu",
        "needs_stt": True,
        "needs_tts": True,
        "needs_llm": True,
        "preferred_voice_engines": ("piper", "qwen3-tts", "kokoro"),
    },
    "demiurge": {
        "priority": 90,
        "needs_gpu": True,
        "min_vram_gb": 12.0,
        "voice_tier": "neural",
        "needs_stt": False,
        "needs_tts": True,
        "needs_llm": True,
        "preferred_voice_engines": ("kokoro", "qwen3-tts"),
    },
    "lyra": {
        "priority": 85,
        "needs_gpu": True,
        "min_vram_gb": 8.0,
        "voice_tier": "clone",
        "needs_stt": False,
        "needs_tts": True,
        "needs_llm": True,
        "preferred_voice_engines": ("qwen3-tts", "kokoro"),
    },
    "atlas": {
        "priority": 85,
        "needs_gpu": False,
        "min_vram_gb": 0.0,
        "voice_tier": "fast-cpu",
        "needs_stt": True,
        "needs_tts": True,
        "needs_llm": True,
        "preferred_voice_engines": ("kokoro", "supertonic-3", "piper"),
    },
    "iris": {
        "priority": 75,
        "needs_gpu": True,
        "min_vram_gb": 8.0,
        "voice_tier": "neural",
        "needs_stt": False,
        "needs_tts": True,
        "needs_llm": True,
        "preferred_voice_engines": ("kokoro", "qwen3-tts"),
    },
    "saga": {
        "priority": 75,
        "needs_gpu": True,
        "min_vram_gb": 8.0,
        "voice_tier": "clone",
        "needs_stt": False,
        "needs_tts": True,
        "needs_llm": True,
        "preferred_voice_engines": ("qwen3-tts", "cosyvoice3", "kokoro"),
    },
    "vera": {
        "priority": 60,
        "needs_gpu": False,
        "min_vram_gb": 0.0,
        "voice_tier": "fast-cpu",
        "needs_stt": False,
        "needs_tts": True,
        "needs_llm": True,
        "preferred_voice_engines": ("supertonic-3", "kokoro", "piper"),
    },
    "hera": {
        "priority": 60,
        "needs_gpu": False,
        "min_vram_gb": 0.0,
        "voice_tier": "fast-cpu",
        "needs_stt": False,
        "needs_tts": True,
        "needs_llm": True,
        "preferred_voice_engines": ("kokoro", "pocket-tts", "piper"),
    },
}

_NODE_ID_CLEAN_RE = re.compile(r"[^a-zA-Z0-9._-]+")


@dataclass
class MeshNodeCandidate:
    """A discovered candidate ``awnode`` endpoint ready for ``GET /status`` probing."""

    node_id: str
    url: str
    source: str = "local"
    hostname: str = ""
    mesh_ip: str = ""
    arch: str = ""
    posture: Optional[str] = None
    gpu_asleep: Optional[bool] = None
    voice_engines: tuple[str, ...] = ()
    max_personas: Optional[int] = None
    unified_reserve_gb: Optional[float] = None
    tags: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "url": self.url,
            "source": self.source,
            "hostname": self.hostname,
            "mesh_ip": self.mesh_ip,
            "arch": self.arch,
            "posture": self.posture,
            "gpu_asleep": self.gpu_asleep,
            "voice_engines": list(self.voice_engines),
            "max_personas": self.max_personas,
            "unified_reserve_gb": self.unified_reserve_gb,
            "tags": list(self.tags),
            "capabilities": list(self.capabilities),
        }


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


def _safe_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def aither_home_dir(
    aither_home: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Resolve the Aither state directory (``~/.aither`` or ``$AITHER_HOME``)."""
    if aither_home is not None:
        return Path(aither_home)
    e = os.environ if env is None else env
    explicit = str(e.get("AITHER_HOME") or "").strip()
    if explicit:
        return Path(explicit)
    home = str(e.get("HOME") or e.get("USERPROFILE") or "").strip()
    if home:
        return Path(home) / ".aither"
    try:
        return Path.home() / ".aither"
    except RuntimeError:
        return Path(".") / ".aither"


def find_repo_file(
    rel: Path,
    *,
    repo_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Path]:
    """Locate a relative file inside the AitherOS checkout without importing AitherOS."""
    e = os.environ if env is None else env
    roots: list[Path] = []
    if repo_root is not None:
        roots.append(Path(repo_root))
    env_root = str(e.get("AITHEROS_ROOT") or "").strip()
    if env_root:
        roots.append(Path(env_root))
    try:
        here = Path(__file__).resolve()
        for idx in range(2, min(6, len(here.parents))):
            roots.append(here.parents[idx])
    except OSError:
        _log.debug("mesh_discovery: cannot resolve module path", exc_info=True)
    try:
        roots.append(Path.cwd())
    except OSError:
        _log.debug("mesh_discovery: cwd unavailable", exc_info=True)

    seen: set[str] = set()
    for root in roots:
        key = str(root)
        if key in seen:
            continue
        seen.add(key)
        candidate = root / rel
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def internal_ca_bundle_path(
    *,
    ca_bundle: Optional[str] = None,
    aither_home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Locate the AitherNet internal CA bundle file when installed on this host."""
    e = os.environ if env is None else env
    candidates: list[Path] = []
    if ca_bundle:
        candidates.append(Path(ca_bundle))
    for var in (ENV_CA_BUNDLE, "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        val = str(e.get(var) or "").strip()
        if val:
            candidates.append(Path(val))

    home_dir = aither_home_dir(aither_home, env=e)
    candidates.extend(
        [
            home_dir / "aithernet-ca-bundle.pem",
            home_dir.parent / "aithernet-ca-bundle.pem",
            Path("/app/AitherOS/Library/Data/tls/combined-ca-bundle.pem"),
            Path("/certs/ca-chain.pem"),
        ]
    )

    for path in candidates:
        try:
            if path.is_file():
                return str(path)
        except OSError:
            continue
    return None


def build_tls_context(
    *,
    ca_bundle: Optional[str] = None,
    aither_home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> ssl.SSLContext:
    """Build a strictly verifying ``ssl.SSLContext`` trusting system roots + AitherNet CA.

    Certificate verification and hostname checking are NEVER disabled.
    """
    ctx = ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    bundle = internal_ca_bundle_path(ca_bundle=ca_bundle, aither_home=aither_home, env=env)
    if bundle:
        try:
            ctx.load_verify_locations(cafile=bundle)
        except (OSError, ssl.SSLError):
            # Keep system trust store intact if custom bundle is unreadable/malformed.
            _log.warning("mesh_discovery: CA bundle %s unreadable; using system trust", bundle)
    return ctx


def _normalize_endpoint_url(
    raw_url: str, *, default_port: int = DEFAULT_AWNODE_PORT
) -> Optional[str]:
    """Normalize a candidate ``awnode`` URL; return ``None`` if invalid or disallowed."""
    text = str(raw_url or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = f"http://{text}"
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        return None
    host = (parsed.hostname or "").strip()
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    if port is not None:
        netloc = f"{host_fmt}:{port}"
    elif parsed.netloc and ":" not in parsed.netloc and scheme == "http" and default_port:
        netloc = f"{host_fmt}:{default_port}"
    else:
        netloc = host_fmt
    base_path = parsed.path.rstrip("/")
    if base_path.endswith("/status"):
        base_path = base_path[: -len("/status")]
    return f"{scheme}://{netloc}{base_path}"


def _derive_node_id(url: str, fallback: str = "") -> str:
    if fallback:
        cleaned = _NODE_ID_CLEAN_RE.sub("-", fallback.strip()).strip("-")
        if cleaned:
            return cleaned
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip().lower()
        port = parsed.port
    except ValueError:
        host, port = "", None
    if host in _LOOPBACK_HOSTS and (port is None or port == DEFAULT_AWNODE_PORT):
        return "local"
    base = host.replace(":", "-").replace(".", "-") if host else "node"
    if port is not None and port != DEFAULT_AWNODE_PORT:
        base = f"{base}-{port}"
    cleaned = _NODE_ID_CLEAN_RE.sub("-", base).strip("-")
    return cleaned or "node"


def _candidate_from_mapping(
    raw: Mapping[str, Any],
    *,
    source: str,
    default_id: str = "",
) -> Optional[MeshNodeCandidate]:
    url_raw = (
        raw.get("url") or raw.get("endpoint") or raw.get("base_url") or raw.get("awnode_url") or ""
    )
    if not url_raw:
        host = str(raw.get("host") or raw.get("mesh_ip") or raw.get("ip") or "").strip()
        if not host:
            return None
        port = _safe_int(raw.get("awnode_port") or raw.get("port"), DEFAULT_AWNODE_PORT)
        scheme = str(raw.get("scheme") or "http").strip().lower()
        if scheme not in _ALLOWED_SCHEMES:
            scheme = "http"
        host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
        url_raw = f"{scheme}://{host_fmt}:{port}"

    url = _normalize_endpoint_url(str(url_raw))
    if not url:
        return None

    explicit_id = str(
        raw.get("node_id") or raw.get("id") or raw.get("name") or default_id or ""
    ).strip()
    node_id = _derive_node_id(url, explicit_id)
    parsed = urlparse(url)
    host = parsed.hostname or ""

    posture_val = raw.get("posture")
    posture = str(posture_val).strip().lower() if posture_val else None
    gpu_asleep: Optional[bool] = (
        bool(raw["gpu_asleep"]) if "gpu_asleep" in raw and raw["gpu_asleep"] is not None else None
    )
    if gpu_asleep is None and posture in GPU_SLEEP_POSTURES:
        gpu_asleep = True

    capabilities = _norm_str_tuple(raw.get("capabilities") or raw.get("lend"))
    tags = _norm_str_tuple(raw.get("tags"))
    voice_engines = _norm_str_tuple(raw.get("voice_engines"))

    return MeshNodeCandidate(
        node_id=node_id,
        url=url,
        source=source,
        hostname=str(raw.get("hostname") or "").strip(),
        mesh_ip=str(raw.get("mesh_ip") or raw.get("overlay_ip") or host).strip(),
        arch=str(raw.get("arch") or "").strip().lower(),
        posture=posture,
        gpu_asleep=gpu_asleep,
        voice_engines=voice_engines,
        max_personas=_safe_int(raw.get("max_personas")),
        unified_reserve_gb=_safe_float(raw.get("unified_reserve_gb")),
        tags=tags,
        capabilities=capabilities,
    )


def _candidate_from_token(token: str, *, source: str) -> Optional[MeshNodeCandidate]:
    text = str(token or "").strip()
    if not text:
        return None
    explicit_id = ""
    raw_url = text
    # Accept ``node_id=http://host:port`` while not splitting query strings.
    if "=" in text:
        left, right = text.split("=", 1)
        if "://" not in left and "/" not in left and left.strip():
            explicit_id = left.strip()
            raw_url = right.strip()
    url = _normalize_endpoint_url(raw_url)
    if not url:
        return None
    parsed = urlparse(url)
    return MeshNodeCandidate(
        node_id=_derive_node_id(url, explicit_id),
        url=url,
        source=source,
        mesh_ip=parsed.hostname or "",
    )


def _extract_candidates_from_json(data: Any, *, source: str) -> list[MeshNodeCandidate]:
    """Parse flexible JSON schemas from env, ``grid.json``, or ``mesh-nodes.json``."""
    out: list[MeshNodeCandidate] = []
    if isinstance(data, list):
        for item in data:
            cand: Optional[MeshNodeCandidate] = None
            if isinstance(item, str):
                cand = _candidate_from_token(item, source=source)
            elif isinstance(item, Mapping):
                cand = _candidate_from_mapping(item, source=source)
            if cand is not None:
                out.append(cand)
        return out

    if not isinstance(data, Mapping):
        return out

    # Explicit container keys: nodes / peers / awnodes / devices
    handled_container = False
    for key in ("nodes", "peers", "awnodes", "devices"):
        val = data.get(key)
        if isinstance(val, list):
            handled_container = True
            out.extend(_extract_candidates_from_json(val, source=source))
        elif isinstance(val, Mapping):
            handled_container = True
            for nid, entry in val.items():
                if isinstance(entry, str):
                    cand = _candidate_from_token(f"{nid}={entry}", source=source)
                elif isinstance(entry, Mapping):
                    cand = _candidate_from_mapping(entry, source=source, default_id=str(nid))
                else:
                    cand = None
                if cand is not None:
                    out.append(cand)

    # AitherGrid schema:
    #   {"reasoning": {...}, "cluster": [...], "reasoning_url": ..., "cluster_url": ...}
    if "reasoning" in data or "cluster" in data or "reasoning_url" in data or "cluster_url" in data:
        handled_container = True
        reasoning = data.get("reasoning")
        if isinstance(reasoning, Mapping):
            cand = _candidate_from_mapping(reasoning, source=source, default_id="reasoning")
            if cand is not None:
                out.append(cand)
        cluster = data.get("cluster")
        if isinstance(cluster, list):
            for idx, entry in enumerate(cluster):
                if isinstance(entry, Mapping):
                    cand = _candidate_from_mapping(
                        entry, source=source, default_id=f"cluster-{idx + 1}"
                    )
                    if cand is not None:
                        out.append(cand)
                elif isinstance(entry, str):
                    cand = _candidate_from_token(entry, source=source)
                    if cand is not None:
                        out.append(cand)
        for role, key in (("reasoning", "reasoning_url"), ("cluster", "cluster_url")):
            u = data.get(key)
            if isinstance(u, str) and u.strip():
                cand = _candidate_from_token(f"{role}={u.strip()}", source=source)
                if cand is not None:
                    out.append(cand)

    if handled_container:
        return out

    # Single node object or map of node_id -> url / config dict
    if any(k in data for k in ("url", "endpoint", "base_url", "awnode_url", "host")):
        cand = _candidate_from_mapping(data, source=source)
        if cand is not None:
            out.append(cand)
        return out

    for nid, entry in data.items():
        if str(nid).startswith("_") or str(nid) in ("version", "updated_at", "schema_version"):
            continue
        if isinstance(entry, str):
            cand = _candidate_from_token(f"{nid}={entry}", source=source)
        elif isinstance(entry, Mapping):
            cand = _candidate_from_mapping(entry, source=source, default_id=str(nid))
        else:
            cand = None
        if cand is not None:
            out.append(cand)
    return out


def parse_mesh_nodes_env(raw: str) -> list[MeshNodeCandidate]:
    """Parse ``AITHER_MESH_NODES`` from JSON or comma-separated ``id=url`` / URLs."""
    text = str(raw or "").strip()
    if not text:
        return []
    if text[0] in "[{":
        try:
            parsed = json.loads(text)
            return _extract_candidates_from_json(parsed, source="env")
        except ValueError:
            return []

    out: list[MeshNodeCandidate] = []
    for part in re.split(r"[,;\n]+", text):
        cand = _candidate_from_token(part, source="env")
        if cand is not None:
            out.append(cand)
    return out


def load_node_capabilities_vocab(
    path: Optional[Path] = None,
    *,
    repo_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, dict[str, str]]:
    """Parse the platform's ``config/node_capabilities.yaml`` with stdlib only (fail-open).

    Returns ``{kind_name: {"meaning": ..., "probe": ...}}`` merged over the
    built-in fallback vocabulary so standalone ``awdk`` installs still work.
    """
    vocab: dict[str, dict[str, str]] = {
        k: dict(v) for k, v in DEFAULT_NODE_CAPABILITY_KINDS.items()
    }
    e = os.environ if env is None else env
    target = Path(path) if path is not None else None
    if target is None:
        env_path = str(e.get(ENV_NODE_CAPABILITIES_FILE) or "").strip()
        if env_path:
            target = Path(env_path)
    if target is None:
        target = find_repo_file(
            Path("AitherOS") / "config" / "node_capabilities.yaml",
            repo_root=repo_root,
            env=e,
        )
    if target is None:
        return vocab

    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return vocab

    in_kinds = False
    current_kind: Optional[str] = None
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0:
            in_kinds = stripped == "kinds:"
            current_kind = None
            continue
        if not in_kinds:
            continue
        if indent == 2 and stripped.endswith(":"):
            kind_name = stripped[:-1].strip().lower()
            if kind_name:
                current_kind = kind_name
                vocab.setdefault(kind_name, {})
        elif indent >= 4 and current_kind and ":" in stripped:
            field_name, field_val = stripped.split(":", 1)
            key = field_name.strip().lower()
            if key in ("meaning", "probe"):
                vocab[current_kind][key] = field_val.strip().strip("\"'")
    return vocab


def load_fleet_host_status(
    path: Optional[Path] = None,
    *,
    aither_home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Read optional ``fleet-host-status.json`` metadata (fail-open)."""
    e = os.environ if env is None else env
    candidates: list[Path] = []
    if path is not None:
        candidates.append(Path(path))
    env_path = str(e.get(ENV_FLEET_HOST_STATUS_FILE) or "").strip()
    if env_path:
        candidates.append(Path(env_path))
    candidates.append(aither_home_dir(aither_home, env=e) / "fleet-host-status.json")

    for target in candidates:
        try:
            if not target.is_file():
                continue
            parsed = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                return parsed
        except (OSError, ValueError):
            continue
    return {}


def _merge_candidate(base: MeshNodeCandidate, incoming: MeshNodeCandidate) -> MeshNodeCandidate:
    """Merge ``incoming`` (higher-precedence) metadata into ``base``."""
    prefer_incoming_id = incoming.node_id and (
        base.node_id == "local" or incoming.source != "local"
    )
    merged_tags = _norm_str_tuple(list(base.tags) + list(incoming.tags))
    merged_caps = _norm_str_tuple(list(base.capabilities) + list(incoming.capabilities))
    return MeshNodeCandidate(
        node_id=incoming.node_id if prefer_incoming_id else base.node_id,
        url=incoming.url or base.url,
        source=incoming.source or base.source,
        hostname=incoming.hostname or base.hostname,
        mesh_ip=incoming.mesh_ip or base.mesh_ip,
        arch=incoming.arch or base.arch,
        posture=incoming.posture if incoming.posture is not None else base.posture,
        gpu_asleep=incoming.gpu_asleep if incoming.gpu_asleep is not None else base.gpu_asleep,
        voice_engines=incoming.voice_engines or base.voice_engines,
        max_personas=incoming.max_personas
        if incoming.max_personas is not None
        else base.max_personas,
        unified_reserve_gb=(
            incoming.unified_reserve_gb
            if incoming.unified_reserve_gb is not None
            else base.unified_reserve_gb
        ),
        tags=merged_tags,
        capabilities=merged_caps,
    )


def discover_candidate_endpoints(
    *,
    env: Optional[Mapping[str, str]] = None,
    aither_home: Optional[Path] = None,
    include_local: bool = True,
    repo_root: Optional[Path] = None,
    fleet_status_path: Optional[Path] = None,
    capabilities_path: Optional[Path] = None,
) -> list[MeshNodeCandidate]:
    """Discover candidate ``awnode`` endpoints from local, env, state files, and fleet metadata.

    Sources (merged in increasing precedence):
    1. Local ``http://127.0.0.1:{AITHERNODE_PORT or 8090}`` (when ``include_local=True``)
    2. ``~/.aither/grid.json`` (if present)
    3. ``~/.aither/mesh-nodes.json`` (if present)
    4. ``AITHER_MESH_NODES`` environment variable (JSON or comma-separated ``id=url`` / URLs)
    5. Optional ``fleet-host-status.json`` and ``node_capabilities.yaml`` metadata enrichment.
    """
    e = os.environ if env is None else env
    home_dir = aither_home_dir(aither_home, env=e)
    raw_candidates: list[MeshNodeCandidate] = []

    # (a) Local awnode endpoint
    if include_local:
        raw_port = _safe_int(e.get(ENV_AWNODE_PORT), DEFAULT_AWNODE_PORT)
        port = (
            raw_port if (raw_port is not None and 1 <= raw_port <= 65535) else DEFAULT_AWNODE_PORT
        )
        raw_candidates.append(
            MeshNodeCandidate(
                node_id="local",
                url=f"http://127.0.0.1:{port}",
                source="local",
                hostname="localhost",
                mesh_ip="127.0.0.1",
            )
        )

    # (c) ~/.aither/grid.json and ~/.aither/mesh-nodes.json
    for filename, src in (("grid.json", "grid.json"), ("mesh-nodes.json", "mesh-nodes.json")):
        state_file = home_dir / filename
        try:
            if state_file.is_file():
                parsed = json.loads(state_file.read_text(encoding="utf-8"))
                raw_candidates.extend(_extract_candidates_from_json(parsed, source=src))
        except (OSError, ValueError):
            continue

    # (b) AITHER_MESH_NODES env
    env_nodes = str(e.get(ENV_MESH_NODES) or "").strip()
    if env_nodes:
        raw_candidates.extend(parse_mesh_nodes_env(env_nodes))

    # (d) Optional fleet-host-status.json & node_capabilities.yaml metadata
    fleet_meta = load_fleet_host_status(fleet_status_path, aither_home=home_dir, env=e)
    if fleet_meta:
        # Extract any explicitly listed peer nodes if present in fleet-host-status.json
        for peer_key in ("nodes", "peers"):
            if peer_key in fleet_meta:
                raw_candidates.extend(
                    _extract_candidates_from_json(fleet_meta[peer_key], source="fleet-host-status")
                )

    known_caps = load_node_capabilities_vocab(capabilities_path, repo_root=repo_root, env=e)

    # Deduplicate by normalized URL (and by node_id), preserving deterministic order.
    deduped: list[MeshNodeCandidate] = []
    by_url_idx: dict[str, int] = {}
    by_id_idx: dict[str, int] = {}

    for cand in raw_candidates:
        url_key = cand.url.rstrip("/").lower()
        id_key = cand.node_id.lower()
        if url_key in by_url_idx:
            idx = by_url_idx[url_key]
            merged = _merge_candidate(deduped[idx], cand)
            deduped[idx] = merged
            by_id_idx[merged.node_id.lower()] = idx
        elif id_key in by_id_idx:
            idx = by_id_idx[id_key]
            old_url_key = deduped[idx].url.rstrip("/").lower()
            merged = _merge_candidate(deduped[idx], cand)
            deduped[idx] = merged
            by_url_idx.pop(old_url_key, None)
            by_url_idx[merged.url.rstrip("/").lower()] = idx
        else:
            idx = len(deduped)
            deduped.append(cand)
            by_url_idx[url_key] = idx
            by_id_idx[id_key] = idx

    # Enrich local host candidate with fleet-host-status.json posture / gaming.lock hints
    local_posture = str(fleet_meta.get("posture") or "").strip().lower() or None
    local_gpu_asleep: Optional[bool] = (
        bool(fleet_meta["gpu_asleep"])
        if "gpu_asleep" in fleet_meta and fleet_meta["gpu_asleep"] is not None
        else None
    )
    if local_gpu_asleep is None and local_posture in GPU_SLEEP_POSTURES:
        local_gpu_asleep = True
    try:
        if (home_dir / "gaming.lock").is_file():
            local_posture = local_posture or "gaming"
            local_gpu_asleep = True
    except OSError:
        _log.debug("mesh_discovery: gaming.lock probe failed", exc_info=True)

    enriched: list[MeshNodeCandidate] = []
    for cand in deduped:
        parsed_host = (urlparse(cand.url).hostname or "").lower()
        is_local = cand.node_id == "local" or parsed_host in _LOOPBACK_HOSTS
        posture = cand.posture
        gpu_asleep = cand.gpu_asleep
        if is_local:
            if posture is None and local_posture is not None:
                posture = local_posture
            if gpu_asleep is None and local_gpu_asleep is not None:
                gpu_asleep = local_gpu_asleep

        # Keep only recognized capability kinds as normalized tags for observability.
        cap_tags = [c for c in cand.capabilities if c in known_caps]
        tags = _norm_str_tuple(list(cand.tags) + cap_tags)
        enriched.append(
            MeshNodeCandidate(
                node_id=cand.node_id,
                url=cand.url,
                source=cand.source,
                hostname=cand.hostname,
                mesh_ip=cand.mesh_ip,
                arch=cand.arch,
                posture=posture,
                gpu_asleep=gpu_asleep,
                voice_engines=cand.voice_engines,
                max_personas=cand.max_personas,
                unified_reserve_gb=cand.unified_reserve_gb,
                tags=tags,
                capabilities=cand.capabilities,
            )
        )
    return enriched


def _capabilities_to_voice_hints(
    capabilities: Sequence[str],
) -> tuple[bool, bool, tuple[str, ...]]:
    """Derive ``(tts_ready, stt_ready, voice_engines)`` hints from lend capability kinds."""
    caps = set(capabilities)
    tts_ready = False
    stt_ready = False
    engines: list[str] = []
    if "voice_clone_gpu" in caps:
        tts_ready = True
        engines.extend(["qwen3-tts", "kokoro"])
    if "voice_tts_gpu" in caps:
        tts_ready = True
        engines.append("kokoro")
    if "voice_tts_cpu" in caps:
        tts_ready = True
        engines.extend(["piper", "kokoro"])
    if "voice_stt_gpu" in caps or "voice_stt_cpu" in caps:
        stt_ready = True
    return tts_ready, stt_ready, _norm_str_tuple(engines)


def _unreachable_device(candidate: MeshNodeCandidate, latency_ms: float) -> DeviceNode:
    parsed_host = ""
    try:
        parsed_host = urlparse(candidate.url).hostname or ""
    except ValueError:
        parsed_host = ""
    return DeviceNode(
        node_id=candidate.node_id,
        hostname=candidate.hostname or parsed_host or candidate.node_id,
        mesh_ip=candidate.mesh_ip or parsed_host,
        arch=candidate.arch or "x86_64",
        posture=candidate.posture or "offline",
        gpu_asleep=bool(candidate.gpu_asleep),
        voice_engines=candidate.voice_engines,
        latency_ms=latency_ms,
        max_personas=candidate.max_personas or 2,
        healthy=False,
        url=candidate.url,
        tags=candidate.tags,
    )


def probe_awnode_status(
    candidate: MeshNodeCandidate,
    *,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    ca_bundle: Optional[str] = None,
    aither_home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    known_capabilities: Optional[Mapping[str, Any]] = None,
) -> DeviceNode:
    """Probe one candidate ``awnode`` via ``GET /status`` and return a :class:`DeviceNode`.

    Clamps ``timeout_s`` to ``[0.1, 2.0]`` seconds. Always fails open: any
    network, timeout, TLS, HTTP, or JSON error yields ``DeviceNode(..., healthy=False)``.
    """
    bounded_timeout = max(
        MIN_PROBE_TIMEOUT_S,
        min(
            _safe_float(timeout_s, DEFAULT_PROBE_TIMEOUT_S) or DEFAULT_PROBE_TIMEOUT_S,
            MAX_PROBE_TIMEOUT_S,
        ),
    )
    normalized = _normalize_endpoint_url(candidate.url)
    if not normalized:
        return _unreachable_device(candidate, 0.0)

    status_url = f"{normalized.rstrip('/')}/status"
    scheme = urlparse(status_url).scheme.lower()
    req = Request(
        status_url,
        headers={
            "Accept": "application/json",
            "User-Agent": "AitherADK-MeshDiscovery/1.0",
        },
        method="GET",
    )

    t0 = time.perf_counter()
    try:
        if scheme == "https":
            ctx = build_tls_context(ca_bundle=ca_bundle, aither_home=aither_home, env=env)
            resp_cm = urlopen(req, timeout=bounded_timeout, context=ctx)
        else:
            resp_cm = urlopen(req, timeout=bounded_timeout)
        with resp_cm as resp:
            status_code = int(getattr(resp, "status", 200) or 200)
            raw_body = resp.read(_MAX_STATUS_BYTES)
    except (HTTPError, URLError, TimeoutError, ssl.SSLError, OSError, ValueError):
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return _unreachable_device(candidate, latency_ms)

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if status_code != 200:
        return _unreachable_device(candidate, latency_ms)

    try:
        payload = json.loads(raw_body.decode("utf-8", errors="replace"))
    except ValueError:
        return _unreachable_device(candidate, latency_ms)

    if not isinstance(payload, Mapping):
        return _unreachable_device(candidate, latency_ms)

    # Merge payload with optional capability/candidate metadata without mutating caller dict.
    merged_payload: dict[str, Any] = dict(payload)

    payload_caps = _norm_str_tuple(merged_payload.get("capabilities") or merged_payload.get("lend"))
    all_caps = _norm_str_tuple(list(candidate.capabilities) + list(payload_caps))
    cap_tts, cap_stt, cap_engines = _capabilities_to_voice_hints(all_caps)
    if cap_tts and not merged_payload.get("tts_ready") and not merged_payload.get("voice"):
        merged_payload["tts_ready"] = True
    if cap_stt and not merged_payload.get("stt_ready") and not merged_payload.get("stt"):
        merged_payload["stt_ready"] = True

    vocab = known_capabilities if known_capabilities is not None else DEFAULT_NODE_CAPABILITY_KINDS
    cap_tags = [c for c in all_caps if c in vocab]
    merged_tags = _norm_str_tuple(
        list(_norm_str_tuple(merged_payload.get("tags"))) + list(candidate.tags) + cap_tags
    )
    if merged_tags:
        merged_payload["tags"] = list(merged_tags)

    # Live status fields take precedence over static candidate metadata.
    fleet_dict = (
        merged_payload.get("fleet_host")
        if isinstance(merged_payload.get("fleet_host"), Mapping)
        else {}
    )
    live_posture = merged_payload.get("posture") or fleet_dict.get("posture")
    effective_posture = None if live_posture else candidate.posture

    live_asleep_present = ("gpu_asleep" in merged_payload) or ("gpu_asleep" in fleet_dict)
    if live_asleep_present or live_posture:
        effective_gpu_asleep = None
    else:
        effective_gpu_asleep = candidate.gpu_asleep

    effective_voice_engines: Optional[tuple[str, ...]]
    if merged_payload.get("voice_engines"):
        effective_voice_engines = None
    elif candidate.voice_engines:
        effective_voice_engines = candidate.voice_engines
    elif cap_engines:
        effective_voice_engines = cap_engines
    else:
        effective_voice_engines = None

    effective_arch = None if merged_payload.get("arch") else (candidate.arch or None)
    effective_hostname = None if merged_payload.get("hostname") else (candidate.hostname or None)
    effective_mesh_ip = (
        None
        if (merged_payload.get("mesh_ip") or merged_payload.get("overlay_ip"))
        else (candidate.mesh_ip or None)
    )
    effective_max_personas = (
        None if merged_payload.get("max_personas") is not None else candidate.max_personas
    )

    try:
        return PersonaDevicePlacer.from_awnode_status(
            candidate.node_id,
            normalized,
            merged_payload,
            latency_ms=latency_ms,
            posture=effective_posture,
            gpu_asleep=effective_gpu_asleep,
            voice_engines=effective_voice_engines,
            max_personas=effective_max_personas,
            arch=effective_arch,
            hostname=effective_hostname,
            mesh_ip=effective_mesh_ip,
            unified_reserve_gb=candidate.unified_reserve_gb,
        )
    except Exception:  # noqa: BLE001 -- fail-open on unexpected malformed payload
        return _unreachable_device(candidate, latency_ms)


def discover_mesh_devices(
    *,
    candidates: Optional[Sequence[MeshNodeCandidate]] = None,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    max_workers: int = DEFAULT_MAX_WORKERS,
    env: Optional[Mapping[str, str]] = None,
    aither_home: Optional[Path] = None,
    include_local: bool = True,
    ca_bundle: Optional[str] = None,
    repo_root: Optional[Path] = None,
    fleet_status_path: Optional[Path] = None,
    capabilities_path: Optional[Path] = None,
) -> list[DeviceNode]:
    """Discover and concurrently probe all candidate AitherMesh ``awnode`` devices.

    Returns a deterministic list of :class:`DeviceNode` objects (one per unique
    candidate), with unreachable peers marked ``healthy=False``. Never raises.
    """
    try:
        resolved_candidates = (
            list(candidates)
            if candidates is not None
            else discover_candidate_endpoints(
                env=env,
                aither_home=aither_home,
                include_local=include_local,
                repo_root=repo_root,
                fleet_status_path=fleet_status_path,
                capabilities_path=capabilities_path,
            )
        )
    except Exception:  # noqa: BLE001 -- fail-open discovery
        return []

    if not resolved_candidates:
        return []

    known_caps = load_node_capabilities_vocab(capabilities_path, repo_root=repo_root, env=env)
    bounded_timeout = max(
        MIN_PROBE_TIMEOUT_S,
        min(
            _safe_float(timeout_s, DEFAULT_PROBE_TIMEOUT_S) or DEFAULT_PROBE_TIMEOUT_S,
            MAX_PROBE_TIMEOUT_S,
        ),
    )
    workers = max(1, min(int(max_workers or DEFAULT_MAX_WORKERS), len(resolved_candidates)))

    results: list[Optional[DeviceNode]] = [None] * len(resolved_candidates)
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="mesh-probe"
    ) as pool:
        future_map = {
            pool.submit(
                probe_awnode_status,
                cand,
                timeout_s=bounded_timeout,
                ca_bundle=ca_bundle,
                aither_home=aither_home,
                env=env,
                known_capabilities=known_caps,
            ): idx
            for idx, cand in enumerate(resolved_candidates)
        }
        for fut in concurrent.futures.as_completed(future_map):
            idx = future_map[fut]
            try:
                results[idx] = fut.result()
            except Exception:  # noqa: BLE001 -- fail-open per node
                results[idx] = _unreachable_device(resolved_candidates[idx], 0.0)

    return [
        node if node is not None else _unreachable_device(resolved_candidates[idx], 0.0)
        for idx, node in enumerate(results)
    ]


def _infer_voice_tier_from_engine(engine: str) -> str:
    eng = str(engine or "").strip().lower()
    if eng in CLONE_VOICE_ENGINES:
        return "clone"
    if eng in (
        "piper",
        "piper-vits",
        "piper-onnx",
        "supertonic",
        "supertonic-3",
        "pocket-tts",
        "espeak",
    ):
        return "fast-cpu"
    if eng in NEURAL_VOICE_ENGINES:
        return "neural"
    if eng in FAST_CPU_VOICE_ENGINES:
        return "fast-cpu"
    return "neural"


def _workload_from_voice_row(persona_id: str, row: Mapping[str, Any]) -> PersonaWorkload:
    pid = str(persona_id or "").strip().lower()
    defaults = CANONICAL_PERSONA_DEFAULTS.get(pid, {})

    engine = str(row.get("engine") or "").strip().lower()
    raw_tier = str(row.get("voice_tier") or "").strip().lower().replace("_", "-")
    if raw_tier in VOICE_TIERS:
        voice_tier = raw_tier
    elif defaults.get("voice_tier"):
        voice_tier = str(defaults["voice_tier"])
    else:
        voice_tier = _infer_voice_tier_from_engine(engine)

    if "needs_gpu" in row and row["needs_gpu"] is not None:
        needs_gpu = bool(row["needs_gpu"])
    elif "needs_gpu" in defaults:
        needs_gpu = bool(defaults["needs_gpu"])
    else:
        needs_gpu = voice_tier == "clone"

    if "min_vram_gb" in row and row["min_vram_gb"] is not None:
        min_vram_gb = max(0.0, _safe_float(row["min_vram_gb"], 0.0) or 0.0)
    elif "min_vram_gb" in defaults:
        min_vram_gb = float(defaults["min_vram_gb"])
    else:
        min_vram_gb = 4.0 if needs_gpu else 0.0

    priority = _safe_int(row.get("priority"), defaults.get("priority", 50))
    if priority is None:
        priority = 50

    pinned_raw = row.get("pinned_node_id") or row.get("device_affinity")
    pinned_node_id = str(pinned_raw).strip() if pinned_raw else None

    needs_stt = (
        bool(row["needs_stt"])
        if "needs_stt" in row and row["needs_stt"] is not None
        else bool(defaults.get("needs_stt", False))
    )
    needs_tts = (
        bool(row["needs_tts"])
        if "needs_tts" in row and row["needs_tts"] is not None
        else bool(defaults.get("needs_tts", True))
    )
    needs_llm = (
        bool(row["needs_llm"])
        if "needs_llm" in row and row["needs_llm"] is not None
        else bool(defaults.get("needs_llm", True))
    )

    pref_list: list[str] = []
    if row.get("preferred_voice_engines"):
        pref_list.extend(_norm_str_tuple(row.get("preferred_voice_engines")))
    if row.get("fallback_engines"):
        pref_list.extend(_norm_str_tuple(row.get("fallback_engines")))
    if not pref_list:
        pref_list.extend(defaults.get("preferred_voice_engines", ()))
        if engine and engine not in pref_list:
            pref_list.insert(0, engine)

    return PersonaWorkload(
        persona_id=pid,
        needs_gpu=needs_gpu,
        min_vram_gb=min_vram_gb,
        voice_tier=voice_tier,
        priority=priority,
        pinned_node_id=pinned_node_id,
        needs_stt=needs_stt,
        needs_tts=needs_tts,
        needs_llm=needs_llm,
        preferred_voice_engines=_norm_str_tuple(pref_list),
    )


def default_persona_workloads(
    *,
    voices_path: Optional[Path] = None,
    repo_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> list[PersonaWorkload]:
    """Load default persona workloads from the platform's ``config/agent_voices.json``.

    Falls back cleanly to the built-in 8-persona roster (``aither``, ``atlas``,
    ``demiurge``, ``lyra``, ``iris``, ``saga``, ``vera``, ``hera``) aligned with
    ``.claude/reference/voice-mesh-placement.md`` whenever the file is absent or
    unreadable.
    """
    e = os.environ if env is None else env
    target = Path(voices_path) if voices_path is not None else None
    if target is None:
        env_path = str(e.get(ENV_AGENT_VOICES_FILE) or "").strip()
        if env_path:
            target = Path(env_path)
    if target is None:
        target = find_repo_file(
            Path("AitherOS") / "config" / "agent_voices.json",
            repo_root=repo_root,
            env=e,
        )

    agents_map: dict[str, Mapping[str, Any]] = {}
    if target is not None:
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, Mapping) and isinstance(raw.get("agents"), Mapping):
                for pid, row in raw["agents"].items():
                    key = str(pid or "").strip().lower()
                    if key and isinstance(row, Mapping):
                        agents_map[key] = row
        except (OSError, ValueError):
            agents_map = {}

    if not agents_map:
        agents_map = {pid: {} for pid in CANONICAL_PERSONA_DEFAULTS}

    workloads: list[PersonaWorkload] = []
    for pid, row in agents_map.items():
        try:
            workloads.append(_workload_from_voice_row(pid, row))
        except ValueError:
            continue

    if not workloads:
        workloads = [_workload_from_voice_row(pid, {}) for pid in CANONICAL_PERSONA_DEFAULTS]

    workloads.sort(key=lambda w: (-w.priority, w.persona_id))
    return workloads


__all__ = [
    "CANONICAL_PERSONA_DEFAULTS",
    "DEFAULT_AWNODE_PORT",
    "DEFAULT_MAX_WORKERS",
    "DEFAULT_NODE_CAPABILITY_KINDS",
    "DEFAULT_PROBE_TIMEOUT_S",
    "ENV_AGENT_VOICES_FILE",
    "ENV_AWNODE_PORT",
    "ENV_CA_BUNDLE",
    "ENV_FLEET_HOST_STATUS_FILE",
    "ENV_MESH_NODES",
    "ENV_NODE_CAPABILITIES_FILE",
    "MAX_PROBE_TIMEOUT_S",
    "MeshNodeCandidate",
    "aither_home_dir",
    "build_tls_context",
    "default_persona_workloads",
    "discover_candidate_endpoints",
    "discover_mesh_devices",
    "find_repo_file",
    "internal_ca_bundle_path",
    "load_fleet_host_status",
    "load_node_capabilities_vocab",
    "parse_mesh_nodes_env",
    "probe_awnode_status",
]
