"""Canonical, self-deploying embeddings provider for awdk.

ONE embedding provider for the whole SDK — every agent, fleet, and company brain
that needs vectors resolves through here, so vectors are PORTABLE across scopes
(platform / tenant / sovereign): same model + same dimension everywhere.

THE SPACE follows env ``AITHER_EMBED_SPACE`` (same switch and aliases as the platform's
``lib/core/EmbeddingSpace.py``, restated here because awdk ships without ``lib``):
``nomic`` (default) = ``nomic-embed-text`` 768-d, everything below as written;
``aither-code-embed`` (``code-embed`` | ``ce1024`` | ``aither-code-embed-1024``) =
``aither-code-embed`` 1024-d on ``aither-vllm-code-embed:8229``, inputs cut to 1013
chars (the llama.cpp lane 400s a whole batch on one over-long input), and a 768-d
nomic answer is then REFUSED (never pinned, never returned): the 384-d CPU/hash
rungs are skipped, a retired-lane ``AITHER_EMBEDDINGS_URL`` is
replaced by the code-embed lane, and with no 1024-d backend the result is the "no
backend" one (empty vectors). ``AITHER_EMBED_MODEL`` still overrides the id.

Canonical model id: ``nomic-embed-text`` — the vLLM ``--served-model-name`` for
nomic-ai/nomic-embed-text-v1.5 (768-dim). The fleet serves it on vLLM over the
internal-TLS mesh (fleet vLLM embeddings service on :8209, https). NB: requesting the HF root
``nomic-embed-text-v1.5`` returns 404 — always use the served id. The ONLY
dimension-incompatible rung is the
degraded CPU fallback (all-MiniLM-L6-v2, 384-dim) — every returned batch is tagged
with its dimension so callers NEVER silently mix 768-d and 384-d vectors in one
index (which poisons cosine similarity).

Resolution chain (first that works wins; resolved once per process, then cached):
  1. Explicit endpoint      — ``AITHER_EMBEDDINGS_URL`` (operator override; the
                              fleet/gateway/BYO OpenAI-compatible ``/v1/embeddings``).
  2. MicroScheduler         — ``AITHER_MICROSCHEDULER_URL`` | fleet name in-container
                              | ``https://127.0.0.1:8150`` on the host. The route every
                              fleet LLM call takes (``AITHER_EMBED_MICROSCHEDULER=0``
                              skips it).
  3. Local vLLM / llama.cpp — ``localhost:8209`` then ``:8120``, HTTPS then HTTP
                              (internal-TLS mesh serves :8209 over https; a
                              ``llama-server --embedding`` on those ports answers too).
  4. Gateway (metered)      — ``AITHER_GATEWAY_EMBEDDINGS_URL``, or — whenever
                              ``AITHER_API_KEY`` is set — the managed v1 plane
                              (``AITHER_MCP_URL`` | ``https://mcp.aitherium.com``).
                              Sent with ``Authorization: Bearer <AITHER_API_KEY>``
                              (the gateway 401s an unauthenticated embed).
  5. Auto-deploy local vLLM — if a GPU + Docker are present and nothing above is
                              reachable, spin up the embeddings container on :8209
                              (opt in with ``AITHER_EMBED_AUTODEPLOY=1``; disabled by default
                              so resolution happens instantly offline).
  6. CPU sentence-transformers (384-d, DEGRADED, dim-tagged) — offline last resort.
  7. Feature-hash (384-d, DEGRADED) — always works, zero deps; keeps offline
                              semantic search alive when even ST is unavailable.

Usage:
    from adk.embeddings import get_default_embedder, embed_texts

    # As an injected embedder for GraphMemory (async (text) -> vector):
    gm = GraphMemory(agent_name="atlas", embedder=get_default_embedder())

    vectors, dim = await embed_texts(["hello", "world"])

Everything is best-effort and MUST NOT raise into the caller — a failed rung falls
through to the next; the final rung (feature-hash) cannot fail.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import threading
import time
from typing import Awaitable, Callable, List, Optional, Tuple

from adk._tls import ssl_context

logger = logging.getLogger("adk.embeddings")

__all__ = [
    "CANONICAL_MODEL",
    "CANONICAL_DIM",
    "CANONICAL_MAX_CHARS",
    "EMBED_SPACE",
    "embed_lane_port",
    "installer_embed_model",
    "embeddings_disabled",
    "AdkEmbeddings",
    "get_provider",
    "get_default_embedder",
    "embed_texts",
    "embed_one",
    "reset_provider",
]

# ─────────────────────────────────────────────────────────────────────────────
# Canonical pins
# ─────────────────────────────────────────────────────────────────────────────

# The SERVED model id (vLLM --served-model-name), NOT the HF root. The fleet's
# vLLM embeddings worker serves nomic-ai/nomic-embed-text-v1.5 UNDER the id
# "nomic-embed-text" — requesting "nomic-embed-text-v1.5" returns 404. Verified
# live against the fleet's vLLM embeddings worker.
SPACE_NOMIC = "nomic"
SPACE_CODE_EMBED = "aither-code-embed"


def _saved(key: str) -> str:
    """A key of the saved adk config (``adk models use`` writes the embedding ones)."""
    try:
        from adk.config import load_saved_config  # noqa: PLC0415 -- optional at import

        return str(load_saved_config().get(key) or "").strip()
    except Exception:  # noqa: BLE001 -- no config is the default, never an error
        return ""


def _embed_space() -> str:
    """The active embedding space: ``AITHER_EMBED_SPACE``, else the ``embed_space`` that
    ``adk models use <embedder>`` saved, else nomic.

    Until 2026-10-02 the saved key was written and never read: `adk models use
    aither-code-embed` served the model and told the user to set the env by hand.
    An unknown value raises, exactly as the platform's EmbeddingSpace does: staying
    on nomic while ``lib`` refuses would put one process's SDK and services in two
    spaces on a typo, and every write would still succeed."""
    raw = os.getenv("AITHER_EMBED_SPACE", "").strip().lower()
    if not raw:
        saved = _saved("embed_space").lower()
        if saved in ("code-embed", "ce1024", "aither-code-embed-1024"):
            saved = SPACE_CODE_EMBED
        if saved and saved not in (SPACE_NOMIC, SPACE_CODE_EMBED):
            # a catalogue id from a newer `adk models use` is not a space this SDK knows:
            # stay on the default and say so, never crash every memory write at import
            logging.getLogger("adk.embeddings").warning(
                "saved embed_space=%r is not a known space; using %s", saved, SPACE_NOMIC)
            saved = ""
        raw = saved or SPACE_CODE_EMBED
    if raw in ("code-embed", "ce1024", "aither-code-embed-1024"):
        raw = SPACE_CODE_EMBED
    if raw not in (SPACE_NOMIC, SPACE_CODE_EMBED):
        raise ValueError(
            f"AITHER_EMBED_SPACE={raw!r} is not one of {(SPACE_NOMIC, SPACE_CODE_EMBED)} -- "
            "refusing to guess an embedding space (a wrong guess corrupts the index silently)"
        )
    return raw


#: Read once at import, like the platform's EmbeddingSpace.
EMBED_SPACE = _embed_space()
_CE = EMBED_SPACE == SPACE_CODE_EMBED

def _is_nomic_model(name: str) -> bool:
    """A model id of the nomic space (same rule as EmbeddingSpace.resolve_model)."""
    return (name or "").strip().lower().startswith("nomic")


CANONICAL_MODEL = os.getenv("AITHER_EMBED_MODEL") or (
    "aither-code-embed" if _CE else "nomic-embed-text"
)
if _CE and _is_nomic_model(CANONICAL_MODEL):
    # A leftover AITHER_EMBED_MODEL=nomic-embed-text is stale config, not a choice.
    CANONICAL_MODEL = "aither-code-embed"
# 768 = nomic-ai/nomic-embed-text-v1.5; 1024 = aither-code-embed
CANONICAL_DIM = 1024 if _CE else 768
# Per-request char cut. The code-embed llama.cpp lane gives each request a 512-token
# slot and answers 400 for the WHOLE batch past it: 512 * 2.2 chars/token * 0.9 = 1013.
# The nomic vLLM lane truncates server-side (0 = no cut).
CANONICAL_MAX_CHARS = 1013 if _CE else 0


def _truncate(text: str) -> str:
    return text[:CANONICAL_MAX_CHARS] if CANONICAL_MAX_CHARS > 0 else text


_DEGRADED_DIM = 384  # all-MiniLM-L6-v2 / feature-hash — DIM-INCOMPATIBLE, tagged

# Ports the fleet/setup_cli use for a local vLLM embeddings worker.
# (8229 = the code-embed llama.cpp lane when that space is active)
_VLLM_EMBED_PORT = 8229 if _CE else 8209  # dedicated embeddings worker
_EMBED_FLEET_HOST = "aither-vllm-code-embed" if _CE else "aither-vllm-embeddings"
# Hosts/ports of the retired nomic lanes -- the same markers as the platform's
# EmbeddingSpace.RETIRED_EMBED_URL_MARKERS, retired only in the code-embed space.
_RETIRED_URL_MARKERS = (
    ("aither-vllm-embeddings:", ":8209", "aither-vllm-dgx-embed", ":8121") if _CE else ()
)
_CODE_EMBED_DEFAULT_URL = (
    "http://aither-vllm-code-embed:8229"  # embedder-direct-ok: SDK runs outside the fleet
)


def _is_retired_url(url: str) -> bool:
    """True when ``url`` points at a lane the active space has retired."""
    u = (url or "").strip().lower()
    return bool(u) and any(m in u for m in _RETIRED_URL_MARKERS)


def _explicit_url() -> str:
    """``AITHER_EMBEDDINGS_URL`` (or unified ``AITHER_OMNI_URL``); a retired-lane value becomes the code-embed lane.

    The fleet default of that env is the retired nomic lane, so it survives the switch
    in every compose file that was not edited."""
    url = os.getenv(  # embedder-direct-ok: SDK runs outside the fleet; operator-set lane
        "AITHER_EMBEDDINGS_URL", ""
    ).strip()
    if not url:
        # Unified single-process Omni server (`adk serve --omni` / `awzeal start --omni`)
        # serves /v1/embeddings on the same loopback base URL as chat/vision/STT.
        omni = os.getenv("AITHER_OMNI_URL", "").strip().rstrip("/")
        if omni:
            url = omni[:-3] if omni.endswith("/v1") else omni
    if not url:
        # `adk models use <embedder>` saves the OpenAI base WITH /v1; the probe appends it
        url = _saved("embeddings_url").rstrip("/")
        url = url[:-3] if url.endswith("/v1") else url
    return _CODE_EMBED_DEFAULT_URL if _is_retired_url(url) else url


def _width_ok(vec) -> bool:
    """False for a vector the code-embed space must not pin, return or store."""
    return not _CE or len(vec) == CANONICAL_DIM


_VLLM_GENERIC_PORT = 8120
_NOMIC_EMBED_MODEL = "nomic-embed-text"  # the served id of the 768-d nomic model


def embed_lane_port() -> int:
    """The local port of the active space's embedder: 8229 (``adk models use
    aither-code-embed``) in the code-embed space, 8209 in nomic. adk status / doctor
    probe it so they see the lane this install actually embeds through."""
    return _VLLM_EMBED_PORT


def installer_embed_model() -> str:
    """The embedder an installer pulls for the active space.

    nomic: the served id ``nomic-embed-text``. code-embed: the catalogue id
    ``aither-code-embed`` -- a GGUF that ``adk models pull/use`` serves on :8229."""
    return SPACE_CODE_EMBED if _CE else _NOMIC_EMBED_MODEL

# The managed OpenAI-compatible v1 plane. gateway.aitherium.com answers 404 for
# /v1/* (measured 2026-08-31, see adk.cli) — the v1 API lives on mcp.aitherium.com.
_DEFAULT_MANAGED_V1 = "https://mcp.aitherium.com"

_HTTP_TIMEOUT = 30.0

#: Circuit breaker for the embedding backend, shared by every caller in the process.
#: Measured 2026-10-14: the embedder answered /health while every embedding hung 30 s;
#: each adk memory stage embeds the question, so every turn waited on it and lost its
#: recall. After one failure the backend is skipped for EMBED_BREAKER_S and callers
#: take their no-vector fallback at once.
EMBED_BREAKER_S = 60.0
#: A QUERY embedding (a few short texts, on a turn's critical path) that takes longer than
#: this counts as a failure: measured 2026-10-14 the embedder answered in 8-14 s while
#: sharing a busy GPU -- slow successes never tripped the breaker, so every memory stage
#: still waited out its budget. Bulk ingestion (more texts) keeps the full HTTP timeout.
EMBED_QUERY_DEADLINE_S = 3.0
EMBED_QUERY_MAX_TEXTS = 4
_BREAKER = {"until": 0.0, "reason": ""}


def embed_breaker_open() -> bool:
    """True while the embedding backend is being skipped after a failure."""
    return time.monotonic() < _BREAKER["until"]


def trip_embed_breaker(reason: str) -> None:
    """Skip the embedding backend for EMBED_BREAKER_S (one failure is enough)."""
    if not embed_breaker_open():
        _explicit_cfg = bool(_explicit_url() or os.getenv("AITHER_MICROSCHEDULER_URL", "").strip())
        if _explicit_cfg or reason != "probe timeout":
            logger.warning("adk.embeddings: backend failing (%s) -- skipping it for %.0fs",
                           reason, EMBED_BREAKER_S)
        else:
            logger.debug("adk.embeddings: backend failing (%s) -- skipping it for %.0fs",
                         reason, EMBED_BREAKER_S)
    _BREAKER["until"] = time.monotonic() + EMBED_BREAKER_S
    _BREAKER["reason"] = reason


# Fast-fail probe timeout (1.5s default, 0.5s connect, 2.0s total resolution budget):
# interactive agent turns must never stall 6-8s on Turn 1 probing closed local ports
# (especially on Windows where TCP RST backoff adds 1-2s per closed loopback port).
# Operators can raise AITHER_EMBED_PROBE_TIMEOUT / AITHER_EMBED_PROBE_BUDGET if needed.
_PROBE_TIMEOUT = float(os.getenv("AITHER_EMBED_PROBE_TIMEOUT", "1.5"))
_PROBE_CONNECT_TIMEOUT = float(os.getenv("AITHER_EMBED_PROBE_CONNECT_TIMEOUT", "0.5"))
_PROBE_BUDGET_S = float(os.getenv("AITHER_EMBED_PROBE_BUDGET", "2.0"))
_LOOPBACK_TCP_PROBE_S = float(os.getenv("AITHER_EMBED_TCP_PROBE_TIMEOUT", "0.15"))
_NEGATIVE_PROBE_UNTIL: float = 0.0
_BATCH = 64
# How long a "none" resolution stands before the chain is probed again (each probe
# can cost connect/read timeouts, so not on every call).
_NONE_RETRY_S = float(os.getenv("AITHER_EMBED_NONE_RETRY_S", "60"))

# The CPU rung's child process (torch + sentence-transformers) is shut down after
# this many seconds with no embed in flight; the next embed respawns it. Measured
# 2026-09-29 on aitheros-mcpgateway: the child was spawned for a handful of embeds
# (5.7 s CPU in total) and then sat idle for 3.5 h at 1.07 GB RSS -- 80% of the
# gateway's growth from 278 MB to 1.29 GB. 0 disables the reaper.
_ST_IDLE_S = float(os.getenv("AITHER_EMBED_ST_IDLE_S", "300"))

# Auto-deploy tuning
_AUTODEPLOY_IMAGE = os.getenv("AITHER_EMBED_VLLM_IMAGE", "vllm/vllm-openai:latest")
_AUTODEPLOY_CONTAINER = "aither-adk-embeddings"
_AUTODEPLOY_HEALTH_BUDGET = float(os.getenv("AITHER_EMBED_AUTODEPLOY_TIMEOUT", "180"))


def _flag(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "on", "yes", "auto")


def embeddings_disabled() -> bool:
    """True when embeddings are explicitly disabled via environment.

    Honors ``AITHER_EMBEDDINGS_DISABLED=1`` (and ``AITHER_EMBED_DISABLED=1``
    or ``AITHER_EMBEDDINGS=0|false|off|no|disabled|none``). Checked dynamically
    so callers and tests can opt out without reloading the module or triggering
    any network probes.
    """
    if _flag("AITHER_EMBEDDINGS_DISABLED", False) or _flag("AITHER_EMBED_DISABLED", False):
        return True
    raw = os.getenv("AITHER_EMBEDDINGS")
    if raw is not None and raw.strip().lower() in ("0", "false", "off", "no", "disabled", "none"):
        return True
    return False


def _local_vllm_host(port: int) -> str:
    """The host to dial for a local vLLM embeddings worker.

    Inside a container, ``localhost`` is the container itself — the fleet
    name is the only reachable spelling. Outside, the port is published on
    the host loopback. Same marker as lib.core.AitherPorts._container_marker.
    """
    if os.path.exists("/run/.containerenv"):
        return f"{_EMBED_FLEET_HOST}:{port}"
    return f"localhost:{port}"


# ─────────────────────────────────────────────────────────────────────────────
# Feature-hash fallback (offline, zero-dep, DEGRADED 384-d)
# ─────────────────────────────────────────────────────────────────────────────

def _feature_hash(text: str, dim: int = _DEGRADED_DIM) -> List[float]:
    """Deterministic-ish feature-hash embedding. Offline, no model.

    Mirrors GraphMemory's historical fallback so switching to this provider does
    not change offline behaviour. Note: uses the builtin ``hash`` (salted per
    process) — vectors are only comparable WITHIN a process, which is exactly the
    scope of a single search, so this is acceptable for the degraded rung.
    """
    vector = [0.0] * dim
    for word in text.lower().split():
        vector[hash(word) % dim] += 1.0
        if len(word) > 3:
            vector[hash(word[:3]) % dim] += 0.5
    mag = sum(x * x for x in vector) ** 0.5
    if mag > 0:
        vector = [x / mag for x in vector]
    return vector


# ─────────────────────────────────────────────────────────────────────────────
# Provider
# ─────────────────────────────────────────────────────────────────────────────

class AdkEmbeddings:
    """Lazily-resolved, dimension-tagged embeddings provider (async).

    Resolution is single-flight and cached for the life of the process (so the
    active dimension is stable). Call :func:`reset_provider` to force a re-probe
    (e.g. after a backend comes online).
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._resolved = False
        self._backend: str = "unresolved"   # vllm | microscheduler | gateway | cpu | hash
        self._url: str = ""
        self._model: str = CANONICAL_MODEL
        self._dim: int = 0
        self._degraded: bool = False
        # CPU rung: the model lives in ONE child process (see _embed_st), never here.
        self._st_pool = None
        self._st_pool_lock = threading.Lock()
        self._st_inflight = 0               # embeds running in the child right now
        self._st_last_used = 0.0            # monotonic time the last embed finished
        self._st_idle_timer: Optional[threading.Timer] = None
        self._autodeploy_attempted = False
        self._headers: dict = {}            # auth headers for the pinned endpoint
        self._none_until = 0.0              # next re-probe of "none"
        self._probe_deadline = 0.0          # monotonic cap during a resolution pass
        self._probe_timed_out = False       # True if any network rung timed out during probe
        self._microscheduler_failed = False  # True if :8150 failed (5xx or network error)
        self._skip_cpu_fallback = False     # True if an upstream 5xx should skip torch spawn

    def _set_disabled_state(self) -> None:
        self._backend = "disabled"
        self._url = ""
        self._headers = {}
        self._dim = 0
        self._degraded = True
        self._model = "disabled"
        self._resolved = True

    # ── public state ────────────────────────────────────────────────────
    @property
    def dim(self) -> int:
        return self._dim

    @property
    def degraded(self) -> bool:
        return self._degraded

    @property
    def backend(self) -> str:
        return self._backend

    def describe(self) -> dict:
        return {
            "backend": self._backend,
            "url": self._url,
            "model": self._model,
            "dim": self._dim,
            "degraded": self._degraded,
            "canonical_dim": CANONICAL_DIM,
            "space": EMBED_SPACE,
        }

    # ── resolution ──────────────────────────────────────────────────────
    async def _resolve(self) -> None:
        if embeddings_disabled():
            self._set_disabled_state()
            return
        if self._resolved and not self._none_expired():
            return
        async with self._lock:
            if embeddings_disabled():
                self._set_disabled_state()
                return
            if self._resolved and not self._none_expired():
                return
            backend = await self._pick_backend()
            self._backend = backend
            self._resolved = True
            if backend == "disabled":
                logger.debug("adk.embeddings: disabled via environment")
            elif backend == "none":
                global _NEGATIVE_PROBE_UNTIL
                self._none_until = time.monotonic() + _NONE_RETRY_S
                if not _explicit_url() and not os.getenv("AITHER_MICROSCHEDULER_URL", "").strip():
                    _NEGATIVE_PROBE_UNTIL = max(_NEGATIVE_PROBE_UNTIL, self._none_until)
                if _CE:
                    _log_fn = (
                        logger.warning
                        if (_explicit_url() or os.getenv("AITHER_MICROSCHEDULER_URL", "").strip())
                        else logger.debug
                    )
                    _log_fn(
                        "adk.embeddings: NO %d-d %s backend reachable in the %s space -- "
                        "returning no vectors (never a narrower fallback); re-probing in %.0fs",
                        CANONICAL_DIM, CANONICAL_MODEL, EMBED_SPACE, _NONE_RETRY_S,
                    )
                else:
                    logger.debug(
                        "adk.embeddings: network embedding probe timed out -- "
                        "returning no vectors for %.0fs (avoiding mismatched 384-d fallback)",
                        _NONE_RETRY_S,
                    )
            elif self._degraded:
                logger.warning(
                    "adk.embeddings: DEGRADED backend=%s dim=%d (NOT the canonical "
                    "%d-d %s — vectors are not portable to a real embeddings backend)",
                    backend, self._dim, CANONICAL_DIM, CANONICAL_MODEL,
                )
            else:
                logger.info(
                    "adk.embeddings: backend=%s url=%s dim=%d model=%s",
                    backend, self._url, self._dim, self._model,
                )

    def _none_expired(self) -> bool:
        """A "none" resolution is retried: the lane may simply not have been up yet."""
        return self._backend == "none" and time.monotonic() >= self._none_until

    async def _pick_backend(self) -> str:
        if embeddings_disabled():
            self._set_disabled_state()
            return "disabled"

        explicit = _explicit_url()
        _has_explicit_env = bool(
            explicit or os.getenv("AITHER_MICROSCHEDULER_URL", "").strip()
        )
        # Process-wide negative probe cache: if no explicit embedder is configured
        # and an earlier probe in this process already saw no local embedder listening,
        # return "none" in <1ms without re-probing closed loopback ports.
        try:
            import httpx as _httpx
            _real_httpx_client = str(
                getattr(_httpx.AsyncClient, "__module__", "")
            ).startswith("httpx")
        except ImportError:
            _real_httpx_client = True
        if (
            _CE
            and _real_httpx_client
            and not _has_explicit_env
            and not _gateway_rung()[0]
            and time.monotonic() < _NEGATIVE_PROBE_UNTIL
        ):
            self._url = ""
            self._headers = {}
            self._dim = CANONICAL_DIM
            self._degraded = True
            self._model = CANONICAL_MODEL
            return "none"

        self._probe_timed_out = False
        self._microscheduler_failed = False
        self._skip_cpu_fallback = False
        self._probe_deadline = time.monotonic() + max(_PROBE_BUDGET_S, _PROBE_TIMEOUT)
        try:
            def _budget_left() -> bool:
                return self._probe_deadline <= 0.0 or (self._probe_deadline - time.monotonic()) > 0.1

            # 1. explicit endpoint
            if explicit and _budget_left() and await self._try_openai_endpoint(explicit):
                return "vllm"

            # 2. MicroScheduler :8150 — the one route every fleet LLM call (embeddings
            # included) is meant to take. Its /v1/embeddings accepts the OpenAI list
            # form; the probe sends a list, so an older scheduler that 422s lists
            # simply falls through to the direct vLLM rung below.
            if (
                _flag("AITHER_EMBED_MICROSCHEDULER", True)
                and _budget_left()
                and await self._try_microscheduler()
            ):
                return "microscheduler"

            # 3. local vLLM — dedicated embeddings port, then generic. Try HTTPS first
            # (the internal TLS mesh serves :8209 over https w/ the internal CA), then
            # plain HTTP (a bare dev vLLM / our own auto-deployed container).
            for port in (_VLLM_EMBED_PORT, _VLLM_GENERIC_PORT):
                if not _budget_left():
                    break
                if await self._try_local_vllm(port):
                    return "vllm"

            # 4. gateway (metered managed fallback)
            gw, gw_headers = _gateway_rung()
            if gw and _budget_left() and await self._try_openai_endpoint(gw, headers=gw_headers):
                return "gateway"

            # 5. auto-deploy a local vLLM embeddings container (GPU + Docker)
            # NOTE: opt-IN (disabled by default) so resolution is instant offline
            if _flag("AITHER_EMBED_AUTODEPLOY", False) and await self._maybe_autodeploy():
                if await self._try_openai_endpoint(f"http://localhost:{_VLLM_EMBED_PORT}"):
                    return "vllm"

            if _CE or self._probe_timed_out:
                # In code-embed space, 384-d vectors can never enter a 1024-d index.
                # When a network probe TIMED OUT (as opposed to ECONNREFUSED offline),
                # a real backend exists but is saturated: trip the breaker and return
                # "none" transiently (empty vectors) instead of pinning a 384-d
                # CPU/hash fallback that spawns torch and triggers REFUSING 384-d
                # errors against existing 768-d / 1024-d indexes.
                if self._probe_timed_out:
                    trip_embed_breaker("probe timeout")
                self._url = ""
                self._headers = {}
                self._dim = CANONICAL_DIM if _CE else 0
                self._degraded = True
                self._model = CANONICAL_MODEL if _CE else "none"
                return "none"

            _fast_failover = os.environ.get("ADK_DAEMON_FAST_FAILOVER", "").strip().lower() in (
                "1", "true", "yes", "on"
            )
            # 6. CPU sentence-transformers (DEGRADED 384-d)
            if (
                _flag("AITHER_EMBED_ALLOW_CPU", True)
                and not self._skip_cpu_fallback
                and not (_fast_failover and self._microscheduler_failed)
                and self._probe_sentence_transformers()
            ):
                self._dim = _DEGRADED_DIM
                self._degraded = True
                self._model = os.getenv("AITHER_EMBED_ST_MODEL", "all-MiniLM-L6-v2")
                return "cpu"

            # 7. feature-hash (DEGRADED 384-d) — never fails
            self._dim = _DEGRADED_DIM
            self._degraded = True
            self._model = "feature-hash"
            return "hash"
        finally:
            self._probe_deadline = 0.0

    # ── backend probes ──────────────────────────────────────────────────
    def _norm_base(self, base: str) -> str:
        base = base.rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        return base

    async def _try_microscheduler(self) -> bool:
        """Probe MicroScheduler's ``/v1/embeddings`` (HTTPS only — every fleet
        service speaks TLS, and plain http into one hangs)."""
        return await self._try_openai_endpoint(_microscheduler_url(), is_microscheduler=True)

    async def _try_local_vllm(self, port: int) -> bool:
        """Probe a local vLLM embeddings worker on ``port``, HTTPS then HTTP.

        In-container the host is the FLEET NAME, never localhost — measured
        2026-08-27/28: localhost inside a container is the container itself, so
        adk's baked probe made genesis/worker/nexus/strata fall to the 384-d
        degraded tail while the embeddings lane answered 200. Re-landed
        2026-08-28 (the first landing was lost in the 08-27 worktree revert).
        """
        for scheme in ("https", "http"):
            if self._probe_deadline > 0.0 and time.monotonic() >= self._probe_deadline:
                return False
            if await self._try_openai_endpoint(f"{scheme}://{_local_vllm_host(port)}"):
                return True
        return False

    async def _try_openai_endpoint(
        self,
        base: str,
        headers: Optional[dict] = None,
        *,
        is_microscheduler: bool = False,
    ) -> bool:
        """Probe an OpenAI-compatible ``/v1/embeddings`` endpoint with a real call
        so we learn the actual dimension. Returns True and pins state on success.

        ``headers`` (auth) are pinned alongside the URL so every later embed call
        to that endpoint carries them — they are never sent to any other rung."""
        try:
            import httpx
        except ImportError:
            return False
        base = self._norm_base(base)
        # G8 fast-fail: when probing an unconfigured loopback port using the real
        # httpx client, verify a listener exists with a 150ms TCP connect first so
        # closed Windows/Linux loopback ports never stall 6-8s in TLS/HTTP retries.
        _is_real_httpx = str(getattr(httpx.AsyncClient, "__module__", "")).startswith("httpx")
        if _is_real_httpx and not (
            os.getenv(  # embedder-direct-ok: checks if operator pinned explicit embed lane
                "AITHER_EMBEDDINGS_URL", ""
            ).strip()
            or os.getenv("AITHER_OMNI_URL", "").strip()
            or (is_microscheduler and os.getenv("AITHER_MICROSCHEDULER_URL", "").strip())
        ):
            from urllib.parse import urlsplit
            _parts = urlsplit(base)
            _host = (_parts.hostname or "").strip().lower()
            if _host in ("127.0.0.1", "localhost", "::1"):
                _port = _parts.port or (443 if _parts.scheme == "https" else 80)
                if not await asyncio.to_thread(_loopback_port_open, _port, _LOOPBACK_TCP_PROBE_S):
                    logger.debug("openai embed probe %s skipped (port %d closed)", base, _port)
                    return False
        verify = _tls_verify()
        probe_timeout = _PROBE_TIMEOUT
        if self._probe_deadline > 0.0:
            remaining = self._probe_deadline - time.monotonic()
            if remaining <= 0.05:
                self._probe_timed_out = True
                return False
            probe_timeout = min(probe_timeout, remaining)
        client_timeout = (
            httpx.Timeout(probe_timeout, connect=min(_PROBE_CONNECT_TIMEOUT, probe_timeout))
            if hasattr(httpx, "Timeout")
            else probe_timeout
        )
        timeout_types: tuple = (TimeoutError, asyncio.TimeoutError)
        httpx_timeout_exc = getattr(httpx, "TimeoutException", None)
        if isinstance(httpx_timeout_exc, type) and issubclass(httpx_timeout_exc, BaseException):
            timeout_types = timeout_types + (httpx_timeout_exc,)
        try:
            async with httpx.AsyncClient(timeout=client_timeout, verify=ssl_context(verify)) as c:
                r = await asyncio.wait_for(
                    c.post(
                        f"{base}/v1/embeddings",
                        json={"input": ["ping"], "model": CANONICAL_MODEL},
                        headers=dict(headers or {}),
                    ),
                    timeout=probe_timeout,
                )
                if r.status_code != 200:
                    if is_microscheduler and r.status_code >= 500:
                        self._microscheduler_failed = True
                        self._skip_cpu_fallback = True
                    return False
                data = r.json().get("data", [])
                if not data:
                    return False
                vec = data[0].get("embedding") or []
                if not vec:
                    return False
                if not _width_ok(vec):
                    logger.warning(
                        "adk.embeddings: %s answers %d-d, the %s space is %d-d -- not used",
                        base, len(vec), EMBED_SPACE, CANONICAL_DIM,
                    )
                    return False
                self._url = base
                self._headers = dict(headers or {})
                self._model = CANONICAL_MODEL
                self._dim = len(vec)
                self._degraded = self._dim != CANONICAL_DIM
                return True
        except timeout_types as exc:
            self._probe_timed_out = True
            if is_microscheduler:
                self._microscheduler_failed = True
            logger.debug("openai embed probe %s timed out after %.1fs: %s", base, probe_timeout, exc)
            return False
        except Exception as exc:  # noqa: BLE001 — probe: any failure = not this rung
            if is_microscheduler:
                self._microscheduler_failed = True
            logger.debug("openai embed probe %s failed: %s", base, exc)
            return False

    def _probe_sentence_transformers(self) -> bool:
        """Is the package INSTALLED? Answered without importing it.

        Until 2026-09-27 this ran ``import sentence_transformers`` on the event loop
        -- torch + transformers, measured 66 s cold on the owner's Windows host. The
        :9001 daemon's first /chat stalled its loop 54-82 s, /health missed the
        watchdog's ``curl -m 8`` and the daemon was killed mid-turn. ``find_spec``
        only walks the import path.
        """
        import importlib.util
        import sys
        if "sentence_transformers" in sys.modules:
            return True
        try:
            return importlib.util.find_spec("sentence_transformers") is not None
        except (ImportError, ValueError):
            return False

    # ── auto-deploy ─────────────────────────────────────────────────────
    async def _maybe_autodeploy(self) -> bool:
        """Best-effort: if a GPU + Docker are present and :8209 is free, start the
        canonical vLLM embeddings container and wait (bounded) for it to come up.

        Never raises. Single attempt per process. The container pull can be large,
        so we bound the wait — if it isn't healthy in budget, this call returns
        False and the caller uses a fallback for now; a later call re-probes :8209.
        """
        if self._autodeploy_attempted:
            return False
        self._autodeploy_attempted = True
        if _CE:
            # The container below serves nomic (768-d) -- the wrong space here.
            logger.debug("autodeploy skipped: no auto-deployable lane for %s", EMBED_SPACE)
            return False

        # _has_gpu() shells out (nvidia-smi) — run off the event loop.
        if not await asyncio.to_thread(_has_gpu):
            logger.debug("autodeploy skipped: no GPU detected")
            return False
        docker = shutil.which("docker")
        if not docker:
            logger.debug("autodeploy skipped: docker not found")
            return False
        # If something already owns the port, don't fight it — probe handles it.
        if _port_in_use(_VLLM_EMBED_PORT):
            return False

        logger.warning(
            "adk.embeddings: no embeddings backend reachable — auto-deploying vLLM "
            "embeddings (%s) on :%d (autodeploy is opt-IN via AITHER_EMBED_AUTODEPLOY=1)",
            _AUTODEPLOY_IMAGE, _VLLM_EMBED_PORT,
        )
        try:
            # Remove any stale container of the same name first (ignore errors).
            # Both docker calls are blocking — run them off the event loop so the
            # resolution lock (held here) doesn't stall concurrent embed callers.
            await asyncio.to_thread(
                subprocess.run,
                [docker, "rm", "-f", _AUTODEPLOY_CONTAINER],
                capture_output=True, timeout=20, check=False,
            )
            proc = await asyncio.to_thread(
                subprocess.run,
                [
                    docker, "run", "-d", "--name", _AUTODEPLOY_CONTAINER,
                    "--gpus", "all", "--restart", "unless-stopped",
                    "-p", f"{_VLLM_EMBED_PORT}:{_VLLM_EMBED_PORT}",
                    _AUTODEPLOY_IMAGE,
                    "--model", "nomic-ai/nomic-embed-text-v1.5",
                    "--served-model-name", CANONICAL_MODEL,
                    "--port", str(_VLLM_EMBED_PORT),
                    "--dtype", "float16", "--max-num-seqs", "64",
                ],
                capture_output=True, text=True, timeout=60, check=False,
            )
            if proc.returncode != 0:
                logger.warning("autodeploy docker run failed: %s", proc.stderr[:300])
                return False
        except Exception as exc:  # noqa: BLE001
            logger.warning("autodeploy failed: %s", exc)
            return False

        # Bounded wait for readiness (async sleep so we don't block the loop).
        deadline = time.monotonic() + _AUTODEPLOY_HEALTH_BUDGET
        while time.monotonic() < deadline:
            if _port_in_use(_VLLM_EMBED_PORT) and await self._openai_ready(
                f"http://localhost:{_VLLM_EMBED_PORT}"
            ):
                logger.info("adk.embeddings: auto-deployed vLLM embeddings is ready")
                return True
            await asyncio.sleep(5)
        logger.warning(
            "adk.embeddings: auto-deployed container not ready within %.0fs — "
            "falling back for now (will use it on a later call)",
            _AUTODEPLOY_HEALTH_BUDGET,
        )
        return False

    async def _openai_ready(self, base: str) -> bool:
        try:
            import httpx
        except ImportError:
            return False
        base = self._norm_base(base)
        try:
            async with httpx.AsyncClient(verify=ssl_context(True), timeout=_PROBE_TIMEOUT) as c:
                r = await c.get(f"{base}/v1/models")
                return r.status_code == 200
        except Exception:  # noqa: BLE001
            return False

    # ── embedding ───────────────────────────────────────────────────────
    async def embed_texts(self, texts: List[str]) -> Tuple[List[List[float]], int]:
        """Embed ``texts``. Returns ``(vectors, dim)``. Never raises.

        The returned ``dim`` is authoritative — callers MUST key their index on it
        and must not compare vectors of different dims.
        """
        if embeddings_disabled():
            if hasattr(self, "_set_disabled_state"):
                self._set_disabled_state()
            return ([[] for _ in texts], 0) if texts else ([], 0)
        if not texts:
            if embed_breaker_open() and self._backend in (
                "unresolved", "vllm", "microscheduler", "gateway", "none"
            ):
                return [], self._dim
            await self._resolve()
            return [], self._dim
        if embed_breaker_open() and self._backend in (
            "unresolved", "vllm", "microscheduler", "gateway", "none"
        ):
            return self._no_vectors(texts)
        await self._resolve()
        if self._backend == "disabled":
            return [[] for _ in texts], 0
        try:
            if self._backend in ("vllm", "microscheduler", "gateway"):
                if len(texts) <= EMBED_QUERY_MAX_TEXTS:
                    vecs = await asyncio.wait_for(self._embed_openai(texts),
                                                  EMBED_QUERY_DEADLINE_S)
                else:
                    vecs = await self._embed_openai(texts)
            elif self._backend == "cpu":
                vecs = await self._embed_st(texts)
            elif self._backend == "none":
                return [[] for _ in texts], self._dim
            else:
                vecs = [_feature_hash(t) for t in texts]
            if vecs is not None and not all(_width_ok(v) for v in vecs if v):
                # The pinned endpoint changed model under us (the probe was canonical).
                raise RuntimeError(f"backend answered a non-{CANONICAL_DIM}-d vector")
            if vecs is not None:
                return vecs, self._dim
        except Exception as exc:  # noqa: BLE001 — degrade, don't crash the caller
            logger.warning("adk.embeddings backend=%s failed: %s", self._backend, exc)
            if self._backend in ("vllm", "microscheduler", "gateway"):
                trip_embed_breaker(f"{type(exc).__name__}: {exc}"[:160])

        # Backend failed at call time (was reachable at probe). Re-resolve next
        # call (once the breaker closes); for THIS call degrade to the
        # dim-consistent fallback we can honour.
        self._resolved = False
        return self._no_vectors(texts)

    def _no_vectors(self, texts: List[str]) -> Tuple[List[List[float]], int]:
        """The dim-consistent fallback when the backend cannot answer.

        Feature-hash only produces ``_DEGRADED_DIM`` (384-d) vectors; only emit
        it when the provider is already in a 384-d degraded mode in the nomic
        space. Any other width (768-d, 1024-d, or unresolved 0) returns empty
        vectors so dimension-aware consumers (GraphMemory) drop the embedding
        cleanly without triggering dimension-mismatch refusals.
        """
        if not _CE and self._dim == _DEGRADED_DIM:
            return [_feature_hash(t) for t in texts], self._dim
        return [[] for _ in texts], self._dim

    async def embed_one(self, text: str) -> List[float]:
        """Embed a single string → vector (the injected-embedder shape GraphMemory
        expects). Returns ``[]`` if the backend can only produce a different dim
        (so GraphMemory skips the embedding instead of mixing dims)."""
        vecs, _dim = await self.embed_texts([text])
        return vecs[0] if vecs else []

    async def _embed_openai(self, texts: List[str]) -> Optional[List[List[float]]]:
        import httpx
        verify = _tls_verify()
        client_timeout = (
            httpx.Timeout(_HTTP_TIMEOUT, connect=min(_PROBE_CONNECT_TIMEOUT, _HTTP_TIMEOUT))
            if hasattr(httpx, "Timeout")
            else _HTTP_TIMEOUT
        )
        out: List[List[float]] = []
        for i in range(0, len(texts), _BATCH):
            batch = [_truncate(t) for t in texts[i:i + _BATCH]]
            async with httpx.AsyncClient(timeout=client_timeout, verify=ssl_context(verify)) as c:
                r = await c.post(
                    f"{self._url}/v1/embeddings",
                    json={"input": batch, "model": self._model},
                    headers=dict(self._headers),
                )
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}: {r.text[:120]}")
                out.extend(d["embedding"] for d in r.json().get("data", []))
        return out

    def _st_executor(self):
        """The one-worker process pool that owns the CPU model (created lazily)."""
        with self._st_pool_lock:
            if self._st_pool is None:
                import sys
                if getattr(sys, "frozen", False):
                    # A frozen (PyInstaller) build re-runs its OWN entry point in a
                    # spawned child unless main calls freeze_support() -- that would
                    # start a second server. Off-loop in a thread there instead.
                    from concurrent.futures import ThreadPoolExecutor
                    self._st_pool = ThreadPoolExecutor(max_workers=1)
                else:
                    import multiprocessing
                    from concurrent.futures import ProcessPoolExecutor
                    self._st_pool = ProcessPoolExecutor(
                        max_workers=1, mp_context=multiprocessing.get_context("spawn"))
            return self._st_pool

    async def _embed_st(self, texts: List[str]) -> List[List[float]]:
        """CPU sentence-transformers embed, in a CHILD PROCESS.

        Not a thread: importing torch in a worker thread still starves the loop of
        the GIL -- measured 2026-09-27, a thread-offloaded first embed left 13.5 s
        loop stalls, over half the watchdog's 8 s probe budget. A process owns its
        own GIL, so the import, the model load and every encode cost the daemon's
        loop nothing. A broken pool raises; embed_texts degrades that call to the
        feature hash and re-resolves on the next one.
        """
        loop = asyncio.get_running_loop()
        with self._st_pool_lock:
            self._st_inflight += 1
            if self._st_idle_timer is not None:
                self._st_idle_timer.cancel()
                self._st_idle_timer = None
        try:
            return await loop.run_in_executor(
                self._st_executor(), _st_encode_in_child, self._model, list(texts))
        except Exception:
            # A dead worker (BrokenProcessPool) poisons the pool for good: drop it
            # so the next call spawns a fresh one, then let embed_texts degrade.
            with self._st_pool_lock:
                pool, self._st_pool = self._st_pool, None
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)
            raise
        finally:
            self._arm_st_idle_reaper()

    def _arm_st_idle_reaper(self) -> None:
        """One embed finished: if none is left in flight, (re)start the idle clock."""
        with self._st_pool_lock:
            self._st_inflight = max(0, self._st_inflight - 1)
            self._st_last_used = time.monotonic()
            if self._st_inflight or _ST_IDLE_S <= 0 or self._st_pool is None:
                return
            if self._st_idle_timer is not None:
                self._st_idle_timer.cancel()
            timer = threading.Timer(_ST_IDLE_S, self._reap_idle_st_pool)
            timer.daemon = True
            timer.name = "adk-embed-st-reaper"
            self._st_idle_timer = timer
        timer.start()

    def _reap_idle_st_pool(self) -> None:
        """Shut the CPU-model pool down if it has been idle for ``_ST_IDLE_S``.

        The child process exits and its model memory goes back to the host; the
        next embed spawns a fresh child (a few seconds of model load, off-loop).
        """
        with self._st_pool_lock:
            self._st_idle_timer = None
            idle_for = time.monotonic() - self._st_last_used
            if self._st_inflight or self._st_pool is None or idle_for < _ST_IDLE_S * 0.99:
                return
            pool, self._st_pool = self._st_pool, None
        from concurrent.futures import ThreadPoolExecutor
        if isinstance(pool, ThreadPoolExecutor):
            # Frozen build: the model lives in THIS process; drop it with the pool.
            _CHILD_ST_MODELS.clear()
        pool.shutdown(wait=False, cancel_futures=True)
        logger.info("adk.embeddings: CPU embedding worker idle %.0fs -- shut down", idle_for)


# ─────────────────────────────────────────────────────────────────────────────
# Environment helpers
# ─────────────────────────────────────────────────────────────────────────────

def _gateway_rung() -> Tuple[str, dict]:
    """The managed gateway rung: ``(base_url, auth_headers)`` or ``("", {})``.

    An explicit ``AITHER_GATEWAY_EMBEDDINGS_URL`` wins. Otherwise the rung is ON
    whenever the SDK holds an ``AITHER_API_KEY`` (the customer is enrolled), and
    points at the managed v1 plane. The key rides as a Bearer — the gateway's
    ``/v1/embeddings`` returns 401 without a tenant context.
    """
    key = os.getenv("AITHER_API_KEY", "").strip()
    url = os.getenv("AITHER_GATEWAY_EMBEDDINGS_URL", "").strip()
    if not url and key:
        url = (os.getenv("AITHER_MCP_URL", "").strip() or _DEFAULT_MANAGED_V1)
    url = url.rstrip("/")
    if not url:
        return "", {}
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return url, headers


def _microscheduler_url() -> str:
    """MicroScheduler base URL: ``AITHER_MICROSCHEDULER_URL``, else the fleet name
    in-container, else the host loopback (``127.0.0.1``, never ``localhost``)."""
    explicit = os.getenv("AITHER_MICROSCHEDULER_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    if os.path.exists("/run/.containerenv"):
        return "https://aitheros-microscheduler:8150"
    return "https://127.0.0.1:8150"


def _tls_verify():
    """Trust the internal CA for mesh TLS (never disable verification).

    adk's own helper (``adk._tls``) ships with the SDK, so a pip-installed adk
    finds the AitherNet CA bundle too; the awkit backend helper is NOT in the
    awdk tree and was the only lookup before, leaving every internal-CA
    endpoint to fail verification and silently drop to the next rung."""
    try:
        from adk._tls import tls_verify
        return tls_verify()
    except Exception as exc:  # noqa: BLE001 — fall through to the awkit helper
        logger.debug("adk._tls unavailable: %s", exc)
    try:
        from portal_kit_backend.tls import internal_verify
        return internal_verify()
    except Exception:  # noqa: BLE001
        return True


def _port_in_use(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _loopback_port_open(port: int, timeout: float = 0.15) -> bool:
    """Fast TCP probe on 127.0.0.1:port so closed loopback ports fail in <=150ms."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=max(0.05, float(timeout))):
            return True
    except OSError:
        return False


def _has_gpu() -> bool:
    """Detect an NVIDIA/AMD/Apple GPU. Reuses adk.setup_cli.detect_gpu when
    available; falls back to an ``nvidia-smi`` probe."""
    try:
        from adk.setup_cli import detect_gpu
        gpu = detect_gpu()
        return getattr(gpu, "vendor", "none") not in ("none", "", None)
    except Exception:  # noqa: BLE001
        if shutil.which("nvidia-smi"):
            try:
                r = subprocess.run(
                    ["nvidia-smi", "-L"], capture_output=True, timeout=5, check=False
                )
                return r.returncode == 0 and bool(r.stdout.strip())
            except Exception:  # noqa: BLE001
                return False
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Module singleton + convenience API
# ─────────────────────────────────────────────────────────────────────────────

_provider: Optional[AdkEmbeddings] = None


def get_provider() -> AdkEmbeddings:
    """Get (or create) the process-wide embeddings provider singleton."""
    global _provider
    if _provider is None:
        _provider = AdkEmbeddings()
    return _provider


def get_default_embedder() -> Callable[[str], Awaitable[List[float]]]:
    """Return the canonical async ``(text) -> vector`` embedder — the shape
    :class:`adk.graph_memory.GraphMemory` accepts as its ``embedder=`` argument."""
    return get_provider().embed_one


async def embed_texts(texts: List[str]) -> Tuple[List[List[float]], int]:
    """Embed a batch via the canonical provider. Returns ``(vectors, dim)``."""
    return await get_provider().embed_texts(texts)


async def embed_one(text: str) -> List[float]:
    """Embed a single string via the canonical provider."""
    return await get_provider().embed_one(text)


_CHILD_ST_MODELS: dict = {}


def _st_encode_in_child(model_name: str, texts: List[str]) -> List[List[float]]:
    """Runs INSIDE the CPU-embedding worker process; the model is cached per process."""
    model = _CHILD_ST_MODELS.get(model_name)
    if model is None:
        from sentence_transformers import SentenceTransformer
        prev_hf_offline = os.environ.get("HF_HUB_OFFLINE")
        prev_tf_offline = os.environ.get("TRANSFORMERS_OFFLINE")
        try:
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
            os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
            model = _CHILD_ST_MODELS[model_name] = SentenceTransformer(
                model_name, local_files_only=True,
            )
        except Exception:
            if prev_hf_offline is None:
                os.environ.pop("HF_HUB_OFFLINE", None)
            if prev_tf_offline is None:
                os.environ.pop("TRANSFORMERS_OFFLINE", None)
            if prev_hf_offline == "1" or prev_tf_offline == "1":
                raise
            model = _CHILD_ST_MODELS[model_name] = SentenceTransformer(model_name)
    return model.encode(texts, show_progress_bar=False).tolist()


def reset_provider() -> None:
    """Drop the cached provider so the next call re-probes the resolution chain."""
    global _provider, _NEGATIVE_PROBE_UNTIL
    _NEGATIVE_PROBE_UNTIL = 0.0
    old, _provider = _provider, None
    timer = getattr(old, "_st_idle_timer", None)
    if timer is not None:
        timer.cancel()
    pool = getattr(old, "_st_pool", None)
    if pool is not None:  # do not orphan the CPU-embedding child process
        pool.shutdown(wait=False, cancel_futures=True)
