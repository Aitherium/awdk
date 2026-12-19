"""World Model tools — World Models v2 dual-plane routing.

Fast rollout plane:
  - ``AITHER_WM_FAST_URL`` (default ``http://127.0.0.1:8126``, fallback
    ``http://127.0.0.1:8098``) speaking the ``"AWWM"`` v2
    ``POST /v1/worldmodel/rollout`` contract (``macro_stride``, ``risk`` in
    ``{"expected", "cvar", "minimax"}``, ``cvar_alpha``, ``num_slots``,
    ``k_modes``).
  - Clean local ``awpredict>=0.3.0`` offline fallback ONLY when offline mode
    is explicitly enabled (``AITHER_OFFLINE=1``).

Training / journal plane:
  - ``AITHER_WORLD_MODEL_URL`` (default ``https://aitheros-world-model:8197``)
    for ``wm_observe``, ``wm_surprise``, ``wm_status`` with full backward
    compatibility.

Tools exposed:
  - ``wm_observe``
  - ``wm_surprise``
  - ``wm_status``
  - ``wm_imagine``
  - ``wm_hypothesize``
  - ``wm_enroll_check``

Design rules:
  * Every tool is a fail-soft dict-returner (never raises into a caller).
  * Zero heavy imports (``torch``, ``numpy``, ``awpredict``, ``httpx``) at
    module import time.
  * Never silent no-op stubs — unavailable planes return explicit
    ``{"ok": False, "reason": ...}`` diagnostics.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import struct
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Hashable, List, Optional, Sequence, Tuple

logger = logging.getLogger("world_model_pack")

DEFAULT_TRAINING_WM_URL = "https://aitheros-world-model:8197"
DEFAULT_FAST_WM_URL = "http://127.0.0.1:8126"
DEFAULT_FAST_WM_FALLBACK_URL = "http://127.0.0.1:8098"

_VALID_RISK_MODES = frozenset({"expected", "mean", "cvar", "minimax"})

# Singleton state: _warn_once logs network errors once per process
_warn_once: bool = False
_offline_mode: Optional[bool] = None  # Explicit test override if not None
_offline_engine: Optional[Any] = None
_offline_engine_tried: bool = False
_fast_plane_dims_cache: Dict[str, Dict[str, Any]] = {}
_offline_v2_models: Dict[Tuple[Any, ...], Any] = {}


def _reset_fast_plane_cache() -> None:
    """Clear cached fast-plane geometry probes (for tests or reloads)."""
    _fast_plane_dims_cache.clear()


def _reset_offline_v2_cache() -> None:
    """Clear cached in-process awpredict v2 models (for tests or reloads)."""
    _offline_v2_models.clear()


def _get_wm_config() -> Tuple[str, str]:
    """Get training/journal WM service URL and auth token from environment."""
    url = os.environ.get("AITHER_WORLD_MODEL_URL", DEFAULT_TRAINING_WM_URL).rstrip("/")
    token = os.environ.get("AITHER_WM_INTERNAL_TOKEN", "")
    return url, token


def _get_fast_wm_urls() -> List[str]:
    """Resolve ordered fast-plane ``"AWWM"`` v2 URLs (primary + optional fallback).

    Default order when unset: ``["http://127.0.0.1:8126", "http://127.0.0.1:8098"]``.
    If ``AITHER_WM_FAST_URL`` is explicitly overridden to a custom URL without
    setting ``AITHER_WM_FAST_FALLBACK_URL``, only that explicit URL is tried so
    tests and custom deployments never silently spill onto another port.
    """
    raw_primary = os.environ.get("AITHER_WM_FAST_URL")
    has_fallback_env = "AITHER_WM_FAST_FALLBACK_URL" in os.environ
    raw_fallback = os.environ.get("AITHER_WM_FAST_FALLBACK_URL", "").strip()

    urls: List[str] = []
    if raw_primary is None or not raw_primary.strip():
        urls.append(DEFAULT_FAST_WM_URL)
        if has_fallback_env:
            if raw_fallback:
                urls.append(raw_fallback)
        else:
            urls.append(DEFAULT_FAST_WM_FALLBACK_URL)
    else:
        parts = [p.strip().rstrip("/") for p in raw_primary.split(",") if p.strip()]
        urls.extend(parts)
        if len(parts) == 1:
            if has_fallback_env:
                if raw_fallback:
                    urls.append(raw_fallback)
            elif parts[0] == DEFAULT_FAST_WM_URL:
                urls.append(DEFAULT_FAST_WM_FALLBACK_URL)

    deduped: List[str] = []
    for u in urls:
        clean = u.rstrip("/")
        if clean and clean not in deduped:
            deduped.append(clean)
    return deduped


def _is_offline_mode() -> bool:
    """Return True only when offline mode is explicitly enabled.

    Respects explicit module override ``_offline_mode`` if set by tests,
    otherwise reads ``AITHER_OFFLINE`` dynamically at call time.
    """
    if _offline_mode is not None:
        return bool(_offline_mode)
    return os.environ.get("AITHER_OFFLINE", "").strip().lower() in ("1", "true", "yes")


def _import_mlp_world_model() -> type:
    """Import MLPWorldModel from packages/world-model or awpredict.core.mlp.

    The package is optional; if missing, callers can still use the remote
    service. Raises ImportError if neither package is found.
    """
    import sys
    from pathlib import Path

    try:
        from world_model.core.mlp import MLPWorldModel
        return MLPWorldModel
    except (ImportError, ModuleNotFoundError) as exc:
        logger.debug("world_model not importable directly (%s); trying path discovery", exc)

    try:
        pkg_path = Path.cwd() / "packages" / "world-model"
        if pkg_path.exists():
            sys_path_str = str(pkg_path)
            if sys_path_str not in sys.path:
                sys.path.insert(0, sys_path_str)
            from world_model.core.mlp import MLPWorldModel
            return MLPWorldModel
    except (ImportError, ModuleNotFoundError) as exc:
        logger.debug("world_model not importable via cwd path (%s)", exc)

    try:
        repo_root = Path(__file__).resolve().parents[4]
        pkg_path = repo_root / "packages" / "world-model"
        if pkg_path.exists():
            sys_path_str = str(pkg_path)
            if sys_path_str not in sys.path:
                sys.path.insert(0, sys_path_str)
            from world_model.core.mlp import MLPWorldModel
            return MLPWorldModel
    except (ImportError, ModuleNotFoundError) as exc:
        logger.debug("world_model not importable via repo-root path (%s)", exc)

    try:
        from awpredict.core.mlp import MLPWorldModel as AwpredictMLPWorldModel
        return AwpredictMLPWorldModel
    except (ImportError, ModuleNotFoundError) as exc:
        logger.debug("awpredict.core.mlp unavailable (%s)", exc)

    raise ImportError(
        "packages/world-model and awpredict.core.mlp not available: could not "
        "import MLPWorldModel."
    )


def _get_offline_engine() -> Optional[Any]:
    """Get or create the in-process MLPWorldModel singleton."""
    global _offline_engine, _offline_engine_tried
    if _offline_engine is None and _offline_engine_tried:
        return None
    if _offline_engine is not None:
        return _offline_engine
    try:
        mlp_model = _import_mlp_world_model()
        _offline_engine = mlp_model()
        logger.info("Initialized in-process MLPWorldModel")
        return _offline_engine
    except ImportError as exc:
        _offline_engine_tried = True
        logger.debug("In-process MLPWorldModel unavailable: %s", exc)
        return None


def _parse_version_tuple(version_str: str) -> Tuple[int, int, int]:
    """Parse a semantic version string such as '0.3.0' into a 3-tuple."""
    parts: List[int] = []
    for raw in str(version_str).split("."):
        digits = ""
        for ch in raw:
            if ch.isdigit():
                digits += ch
            else:
                break
        if digits:
            parts.append(int(digits))
        if len(parts) == 3:
            break
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def _urllib_json_request(
    method: str,
    url: str,
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 2.0,
) -> Tuple[int, Any, str]:
    """Minimal dependency-free JSON HTTP client via stdlib urllib.request.

    Returns ``(status_code, parsed_json_or_none, raw_text)``.
    Raises ``TimeoutError`` or ``urllib.error.URLError`` on transport failure.
    """
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)

    data_bytes: Optional[bytes] = None
    if payload is not None:
        data_bytes = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(
        url=url,
        data=data_bytes,
        headers=req_headers,
        method=method.upper(),
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            code = int(getattr(resp, "status", 200))
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError as exc:
                logger.debug("Non-JSON response from %s: %s", url, exc)
                parsed = None
            return code, parsed, raw
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except OSError as read_exc:
            logger.debug("Failed reading error body from %s: %s", url, read_exc)
        try:
            parsed = json.loads(raw) if raw.strip() else None
        except json.JSONDecodeError:
            parsed = None
        return int(exc.code), parsed, raw


def _training_http_request(
    method: str,
    url: str,
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 2.0,
) -> Tuple[int, Any, str]:
    """Perform a training-plane HTTP call using httpx if available, else urllib."""
    try:
        import httpx
    except ImportError:
        return _urllib_json_request(
            method, url, payload=payload, headers=headers, timeout=timeout
        )

    with httpx.Client() as client:
        if method.upper() == "POST":
            resp = client.post(url, json=payload, headers=headers, timeout=timeout)
        else:
            resp = client.get(url, headers=headers, timeout=timeout)
        raw = resp.text
        try:
            parsed = resp.json() if raw.strip() else {}
        except ValueError:
            parsed = None
        return int(resp.status_code), parsed, raw


def _is_timeout_error(exc: BaseException) -> bool:
    """Return True if ``exc`` represents an HTTP/socket timeout."""
    if isinstance(exc, TimeoutError):
        return True
    name = type(exc).__name__.lower()
    if "timeout" in name:
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError):
        return True
    return False


# ── Training / journal plane tools (backward-compatible) ────────────────────


def wm_observe(
    obs: Any,
    action: Any,
    next_obs: Any,
    reward: float = 0.0,
    done: bool = False,
    domain: str = "sandbox",
) -> Dict[str, Any]:
    """Observe one (obs, action, next_obs) transition on the training/journal plane.

    Args:
        obs: Current observation (any format the engine accepts).
        action: Action taken (string or int; will be encoded).
        next_obs: Resulting observation.
        reward: Reward for the transition (default 0.0).
        done: Whether the episode is terminal (default False).
        domain: Domain tag, e.g. "sandbox" (default "sandbox").

    Returns:
        {"ok": True/False, "reason": "...", "transitions_buffered": int}
    """
    global _warn_once

    if _is_offline_mode():
        engine = _get_offline_engine()
        if engine is None:
            return {
                "ok": False,
                "reason": (
                    "AITHER_OFFLINE=1 but in-process MLPWorldModel unavailable "
                    "(packages/world-model and awpredict.core.mlp not installed)"
                ),
                "transitions_buffered": 0,
            }
        try:
            engine.observe(
                state_hash=(
                    hash(str(obs)) if not isinstance(obs, (int, float)) else int(obs)
                ),
                action=action,
                next_state_hash=(
                    hash(str(next_obs))
                    if not isinstance(next_obs, (int, float))
                    else int(next_obs)
                ),
                reward=float(reward),
                done=bool(done),
                state_desc=str(obs),
                next_state_desc=str(next_obs),
            )
            count = engine.get_transition_count()
            return {
                "ok": True,
                "reason": "transition buffered in-process",
                "transitions_buffered": count,
            }
        except Exception as exc:
            logger.exception("In-process wm_observe failed")
            return {
                "ok": False,
                "reason": f"in-process observe failed: {exc}",
                "transitions_buffered": 0,
            }

    url, token = _get_wm_config()
    if not token:
        return {
            "ok": False,
            "reason": (
                "AITHER_WM_INTERNAL_TOKEN not set; cannot contact world model service"
            ),
            "transitions_buffered": 0,
        }

    try:
        payload = {
            "domain": domain,
            "obs": obs,
            "action": action,
            "next_obs": next_obs,
            "reward": float(reward),
            "done": bool(done),
        }
        status_code, data, raw = _training_http_request(
            "POST",
            f"{url}/domain/observe",
            payload=payload,
            headers={"X-WM-Token": token},
            timeout=2.0,
        )
        if status_code != 200 or not isinstance(data, dict):
            logger.warning("wm_observe POST failed: %d %s", status_code, raw[:100])
            return {
                "ok": False,
                "reason": f"service returned {status_code}",
                "transitions_buffered": 0,
            }
        return {
            "ok": data.get("ok", False),
            "reason": data.get("reason", ""),
            "transitions_buffered": data.get("transitions_buffered", 0),
        }
    except Exception as exc:
        if _is_timeout_error(exc):
            if not _warn_once:
                _warn_once = True
                logger.warning(
                    "wm_observe: service %s timed out; will retry on next call", url
                )
            return {
                "ok": False,
                "reason": f"service timed out (2s) at {url}",
                "transitions_buffered": 0,
            }
        if not _warn_once:
            _warn_once = True
            logger.warning("wm_observe network error: %s (will retry next call)", exc)
        return {
            "ok": False,
            "reason": f"network error: {exc}",
            "transitions_buffered": 0,
        }


def wm_surprise(
    items: List[Dict[str, Any]],
    domain: str = "sandbox",
) -> Dict[str, Any]:
    """Compute prediction error (surprise) for a batch of transitions.

    Each item must have {id, obs, action, next_obs}. Surprise is the prediction
    error in latent space: 0.0 = predicted exactly, 1.0 = predicted wrong,
    None = unseen (no prediction available).
    """
    global _warn_once

    if _is_offline_mode():
        engine = _get_offline_engine()
        if engine is None:
            return {
                "ok": False,
                "reason": "AITHER_OFFLINE=1 but in-process MLPWorldModel unavailable",
                "surprises": {},
            }
        try:
            surprises: Dict[str, Optional[float]] = {}
            for item in items:
                item_id = item.get("id", "")
                obs = item.get("obs")
                action = item.get("action")
                next_obs = item.get("next_obs")
                obs_hash = (
                    hash(str(obs)) if not isinstance(obs, (int, float)) else int(obs)
                )
                next_obs_hash = (
                    hash(str(next_obs))
                    if not isinstance(next_obs, (int, float))
                    else int(next_obs)
                )
                surprises[item_id] = engine.surprise(obs_hash, action, next_obs_hash)
            return {
                "ok": True,
                "reason": "scored in-process",
                "surprises": surprises,
            }
        except Exception as exc:
            logger.exception("In-process wm_surprise failed")
            return {
                "ok": False,
                "reason": f"in-process surprise failed: {exc}",
                "surprises": {},
            }

    url, token = _get_wm_config()
    if not token:
        return {
            "ok": False,
            "reason": "AITHER_WM_INTERNAL_TOKEN not set",
            "surprises": {},
        }

    try:
        payload = {"domain": domain, "items": items}
        status_code, data, raw = _training_http_request(
            "POST",
            f"{url}/domain/surprise",
            payload=payload,
            headers={"X-WM-Token": token},
            timeout=2.0,
        )
        if status_code != 200 or not isinstance(data, dict):
            logger.warning("wm_surprise POST failed: %d %s", status_code, raw[:100])
            return {
                "ok": False,
                "reason": f"service returned {status_code}",
                "surprises": {},
            }
        return {
            "ok": data.get("ok", False),
            "reason": data.get("reason", ""),
            "surprises": data.get("surprises", {}),
        }
    except Exception as exc:
        if _is_timeout_error(exc):
            if not _warn_once:
                _warn_once = True
                logger.warning(
                    "wm_surprise: service %s timed out; will retry on next call", url
                )
            return {
                "ok": False,
                "reason": f"service timed out (2s) at {url}",
                "surprises": {},
            }
        if not _warn_once:
            _warn_once = True
            logger.warning("wm_surprise network error: %s", exc)
        return {
            "ok": False,
            "reason": f"network error: {exc}",
            "surprises": {},
        }


def wm_status() -> Dict[str, Any]:
    """Get world model status across training/journal and fast planes.

    Returns:
        {"ok": True, "mode": <str>, "transition_count": <int>, ...}
        or {"ok": False, "reason": "..."} if degraded.
    """
    global _warn_once
    fast_urls = _get_fast_wm_urls()

    if _is_offline_mode():
        engine = _get_offline_engine()
        if engine is None:
            return {
                "ok": False,
                "reason": "AITHER_OFFLINE=1 but in-process MLPWorldModel unavailable",
                "plane": "offline",
                "fast_plane_urls": fast_urls,
            }
        try:
            status = dict(engine.get_status())
            status["ok"] = True
            status["plane"] = "offline"
            status["fast_plane_urls"] = fast_urls
            return status
        except Exception as exc:
            logger.exception("In-process wm_status failed")
            return {
                "ok": False,
                "reason": f"in-process status failed: {exc}",
                "plane": "offline",
                "fast_plane_urls": fast_urls,
            }

    url, token = _get_wm_config()
    if not token:
        return {
            "ok": False,
            "reason": "AITHER_WM_INTERNAL_TOKEN not set",
            "plane": "training",
            "fast_plane_urls": fast_urls,
        }

    try:
        status_code, data, raw = _training_http_request(
            "GET",
            f"{url}/domain/status",
            headers={"X-WM-Token": token},
            timeout=2.0,
        )
        if status_code != 200 or not isinstance(data, dict):
            logger.warning("wm_status GET failed: %d %s", status_code, raw[:100])
            return {
                "ok": False,
                "reason": f"service returned {status_code}",
                "plane": "training",
                "fast_plane_urls": fast_urls,
            }
        return {
            **data,
            "ok": True,
            "plane": "training",
            "fast_plane_urls": fast_urls,
        }
    except Exception as exc:
        if _is_timeout_error(exc):
            if not _warn_once:
                _warn_once = True
                logger.warning(
                    "wm_status: service %s timed out; will retry on next call", url
                )
            return {
                "ok": False,
                "reason": f"service timed out (2s) at {url}",
                "plane": "training",
                "fast_plane_urls": fast_urls,
            }
        if not _warn_once:
            _warn_once = True
            logger.warning("wm_status network error: %s", exc)
        return {
            "ok": False,
            "reason": f"network error: {exc}",
            "plane": "training",
            "fast_plane_urls": fast_urls,
        }


# ── Fast "AWWM" v2 plane helpers & wm_imagine ───────────────────────────────


def _flatten_numbers(value: Any) -> Optional[List[float]]:
    """Flatten a scalar or nested numeric sequence to finite floats, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return [fval] if math.isfinite(fval) else None
    if hasattr(value, "tolist") and callable(value.tolist):
        value = value.tolist()
    if isinstance(value, (list, tuple)):
        if not value:
            return []
        out: List[float] = []
        for elem in value:
            sub = _flatten_numbers(elem)
            if sub is None:
                return None
            out.extend(sub)
        return out
    return None


def _hash_project(value: Any, dim: int) -> List[float]:
    """Deterministically project an arbitrary JSON/Python value into R^dim in [-1, 1]."""
    try:
        serialized = json.dumps(value, sort_keys=True, default=str).encode("utf-8")
    except (TypeError, ValueError):
        serialized = repr(value).encode("utf-8")
    out: List[float] = []
    block_idx = 0
    while len(out) < dim:
        digest = hashlib.blake2b(
            serialized + struct.pack("<I", block_idx), digest_size=32
        ).digest()
        for off in range(0, len(digest), 4):
            if len(out) >= dim:
                break
            u32 = struct.unpack_from("<I", digest, off)[0]
            out.append((u32 / 2147483647.5) - 1.0)
        block_idx += 1
    return out


def _encode_vector(value: Any, dim: int) -> List[float]:
    """Encode ``value`` into a deterministic finite float vector of length ``dim``."""
    nums = _flatten_numbers(value)
    if nums is not None and len(nums) > 0:
        if len(nums) >= dim:
            return nums[:dim]
        return nums + [0.0] * (dim - len(nums))
    return _hash_project(value, dim)


def _aggregate_risk_scores(
    cum_rewards: Sequence[float],
    num_modes: int,
    risk_mode: str,
    cvar_alpha: float,
) -> Tuple[List[float], int]:
    """Group ``N * K`` branch returns into ``N`` candidates and aggregate risk.

    Matches ``awzeal-d`` (``zeal-server/src/worldmodel.rs``) and
    ``StochasticJEPAWorldModel._aggregate_risk``.
    """
    k = max(1, int(num_modes))
    n_candidates = len(cum_rewards) // k
    scores: List[float] = []
    best_idx = 0
    best_val = -math.inf

    for c in range(n_candidates):
        sl = [float(x) for x in cum_rewards[c * k : (c + 1) * k]]
        if not sl:
            val = 0.0
        elif risk_mode == "minimax":
            val = min(sl)
        elif risk_mode == "cvar":
            ordered = sorted(sl)
            tail_n = max(1, min(k, math.ceil(k * float(cvar_alpha))))
            val = sum(ordered[:tail_n]) / float(tail_n)
        else:
            val = sum(sl) / float(len(sl))

        if val > best_val:
            best_val = val
            best_idx = c
        scores.append(val)

    return scores, best_idx


def _probe_fast_plane_dims(
    base_url: str, timeout: float
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Probe ``GET /v1/worldmodel/status`` once per URL to learn engine dims.

    Returns ``(dims_dict, error_str)``. A 404/405 response means the server is
    reachable without a status route, so default geometry is returned with no error.
    Transport errors return ``(None, reason)``.
    """
    cached = _fast_plane_dims_cache.get(base_url)
    if cached is not None:
        return cached, None

    probe_timeout = min(max(0.2, float(timeout)), 1.0)
    try:
        code, data, _raw = _urllib_json_request(
            "GET",
            f"{base_url}/v1/worldmodel/status",
            timeout=probe_timeout,
        )
    except Exception as exc:
        return None, f"{base_url} unreachable: {exc}"

    dims: Dict[str, Any] = {
        "latent_dim": 32,
        "action_dim": 8,
        "max_batch": 1024,
        "max_horizon": 20,
        "probed": False,
    }
    if code == 200 and isinstance(data, dict):
        wm_info = data.get("worldmodel") if isinstance(data.get("worldmodel"), dict) else data
        for key in ("latent_dim", "action_dim", "max_batch", "max_horizon"):
            val = wm_info.get(key)
            if isinstance(val, int) and val > 0:
                dims[key] = val
        dims["probed"] = True
        _fast_plane_dims_cache[base_url] = dims
        return dims, None
    if code in (404, 405, 501):
        _fast_plane_dims_cache[base_url] = dims
        return dims, None
    return None, f"{base_url}/v1/worldmodel/status returned HTTP {code}"


def _prepare_rollout_arrays(
    state: Any,
    action_seqs: Sequence[Any],
    horizon: int,
    latent_dim: int,
    action_dim: int,
    k_modes: int,
) -> Tuple[List[List[float]], List[List[List[float]]], List[List[List[float]]]]:
    """Encode ``state`` and ``action_seqs`` into fast-plane batch tensors.

    Returns ``(z_init_tiled, actions_tiled, actions_per_candidate)``.
    """
    z0 = _encode_vector(state, latent_dim)
    z_init_tiled: List[List[float]] = []
    actions_tiled: List[List[List[float]]] = []
    actions_per_cand: List[List[List[float]]] = []

    for seq in action_seqs:
        steps_seq = list(seq) if isinstance(seq, (list, tuple)) else [seq]
        cand_steps: List[List[float]] = []
        for t in range(horizon):
            if t < len(steps_seq):
                cand_steps.append(_encode_vector(steps_seq[t], action_dim))
            else:
                cand_steps.append([0.0] * action_dim)
        actions_per_cand.append(cand_steps)
        for _mode_idx in range(k_modes):
            z_init_tiled.append(list(z0))
            actions_tiled.append([list(step) for step in cand_steps])

    return z_init_tiled, actions_tiled, actions_per_cand


def _extract_candidate_surprise(
    data: Dict[str, Any],
    best_idx: int,
    k_modes: int,
) -> float:
    """Compute scalar rollout surprise/uncertainty for the winning candidate."""
    if isinstance(data.get("surprise"), (int, float)) and math.isfinite(float(data["surprise"])):
        return float(data["surprise"])

    sigmas = data.get("uncertainty_sigma")
    if isinstance(sigmas, list) and sigmas:
        start = best_idx * k_modes
        end = min(len(sigmas), start + k_modes)
        chosen = sigmas[start:end] if start < len(sigmas) else sigmas
        flat = _flatten_numbers(chosen)
        if flat:
            return float(sum(flat) / len(flat))
    return 0.0


def _imagine_offline_awpredict(
    state: Any,
    action_seqs: Sequence[Any],
    horizon: int,
    risk_norm: str,
    wire_risk_mode: str,
    cvar_alpha: float,
    macro_stride: int,
    num_slots: int,
    k_modes: int,
    gamma: float,
    domain: str,
    t0: float,
) -> Dict[str, Any]:
    """Run local ``awpredict>=0.3.0`` offline rollout when AITHER_OFFLINE=1."""
    try:
        import awpredict
        version_str = getattr(awpredict, "__version__", "0.0.0")
        if _parse_version_tuple(version_str) < (0, 3, 0):
            return {
                "ok": False,
                "plane": "offline_awpredict",
                "best_idx": None,
                "scores": [],
                "cvar_score": None,
                "surprise": None,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "reason": f"awpredict>=0.3.0 required for v2 offline fallback, found {version_str}",
            }
        import torch
    except Exception as exc:
        return {
            "ok": False,
            "plane": "offline_awpredict",
            "best_idx": None,
            "scores": [],
            "cvar_score": None,
            "surprise": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "reason": f"awpredict>=0.3.0 offline engine unavailable: {exc}",
        }

    # Determine compact dimensions for fast local CPU inference
    state_nums = _flatten_numbers(state)
    obs_dim = len(state_nums) if (state_nums and 1 <= len(state_nums) <= 128) else 16
    if num_slots >= 2:
        rem = obs_dim % num_slots
        if rem != 0:
            obs_dim += num_slots - rem
    act_dim = 4
    for seq in action_seqs:
        steps_seq = list(seq) if isinstance(seq, (list, tuple)) else [seq]
        for st in steps_seq:
            s_nums = _flatten_numbers(st)
            if s_nums and 1 <= len(s_nums) <= 64:
                act_dim = max(act_dim, len(s_nums))

    z0_vec = _encode_vector(state, obs_dim)
    _, _, actions_per_cand = _prepare_rollout_arrays(
        state, action_seqs, horizon, obs_dim, act_dim, 1
    )

    try:
        if num_slots >= 2:
            from awpredict.core.slot_jepa import SlotJEPAWorldModel

            slot_obs_dim = max(1, obs_dim // num_slots)
            cache_key = ("slot", domain, slot_obs_dim, act_dim, num_slots)
            model = _offline_v2_models.get(cache_key)
            if model is None:
                model = SlotJEPAWorldModel(
                    slot_obs_dim=slot_obs_dim,
                    action_dim=act_dim,
                    slot_dim=16,
                    hidden_dim=32,
                    num_heads=2,
                    max_slots=num_slots,
                    device="cpu",
                    seed=42,
                )
                _offline_v2_models[cache_key] = model
            if not getattr(model, "ok", False):
                raise RuntimeError("SlotJEPAWorldModel initialized with ok=False")

            slot_obs = [
                z0_vec[i * slot_obs_dim : (i + 1) * slot_obs_dim]
                for i in range(num_slots)
            ]
            z_init_t = model.encode(slot_obs)
            cand_scores: List[float] = []
            cand_surprises: List[float] = []
            for cand_steps in actions_per_cand:
                z_cur = z_init_t
                disc = 1.0
                total_r = 0.0
                step_deltas: List[float] = []
                for step_act in cand_steps:
                    z_next = model.predict(z_cur, step_act)
                    delta = float(((z_next - z_cur) ** 2).mean().sqrt().item())
                    step_deltas.append(delta)
                    act_signal = math.tanh(sum(step_act) * 0.25)
                    total_r += disc * (act_signal - 0.1 * delta)
                    disc *= float(gamma)
                    z_cur = z_next
                cand_scores.append(total_r)
                cand_surprises.append(
                    sum(step_deltas) / float(len(step_deltas)) if step_deltas else 0.0
                )
            best_idx = max(range(len(cand_scores)), key=lambda i: cand_scores[i])
            cvar_score = float(cand_scores[best_idx])
            surprise = float(cand_surprises[best_idx])
            engine_name = "SlotJEPAWorldModel"

        elif macro_stride > 1:
            from awpredict.core.hierarchical_jepa import HierarchicalJEPAWorldModel

            cache_key = ("hjepa", domain, obs_dim, act_dim, macro_stride)
            model = _offline_v2_models.get(cache_key)
            if model is None:
                model = HierarchicalJEPAWorldModel(
                    obs_dim=obs_dim,
                    action_dim=act_dim,
                    latent_dim=16,
                    hidden_dim=32,
                    macro_stride=macro_stride,
                    discrete_actions=False,
                    device="cpu",
                    seed=42,
                )
                _offline_v2_models[cache_key] = model
            if not getattr(model, "ok", False):
                raise RuntimeError("HierarchicalJEPAWorldModel initialized with ok=False")

            z_init_t = model.encode(z0_vec)
            cand_scores = []
            cand_surprises = []
            for cand_steps in actions_per_cand:
                z_cur = z_init_t
                disc = 1.0
                total_r = 0.0
                step_deltas = []
                for step_act in cand_steps:
                    z_next = model.predict(z_cur, step_act)
                    delta = float(((z_next - z_cur) ** 2).mean().sqrt().item())
                    step_deltas.append(delta)
                    act_signal = math.tanh(sum(step_act) * 0.25)
                    total_r += disc * (act_signal - 0.1 * delta)
                    disc *= float(gamma) ** macro_stride
                    z_cur = z_next
                cand_scores.append(total_r)
                cand_surprises.append(
                    sum(step_deltas) / float(len(step_deltas)) if step_deltas else 0.0
                )
            best_idx = max(range(len(cand_scores)), key=lambda i: cand_scores[i])
            cvar_score = float(cand_scores[best_idx])
            surprise = float(cand_surprises[best_idx])
            engine_name = "HierarchicalJEPAWorldModel"

        else:
            from awpredict.core.stochastic_jepa import StochasticJEPAWorldModel

            eff_modes = max(2, k_modes) if risk_norm in ("cvar", "minimax") else max(1, k_modes)
            cache_key = ("lvjepa", domain, obs_dim, act_dim, eff_modes)
            model = _offline_v2_models.get(cache_key)
            if model is None:
                model = StochasticJEPAWorldModel(
                    obs_dim=obs_dim,
                    action_dim=act_dim,
                    latent_dim=16,
                    hidden_dim=32,
                    num_modes=eff_modes,
                    deterministic=(eff_modes <= 1),
                    device="cpu",
                    seed=42,
                )
                _offline_v2_models[cache_key] = model
            if not getattr(model, "ok", False):
                raise RuntimeError("StochasticJEPAWorldModel initialized with ok=False")

            z_init_t = model.encode(z0_vec)
            cand_t = torch.tensor(actions_per_cand, dtype=torch.float32, device=model.device)
            with torch.no_grad():
                z_fin, probs, cum_r, cum_h = model._rollout_branches(
                    z_init_t, cand_t, rollout_samples=max(4, eff_modes * 2)
                )
                util = cum_r - 0.5 * cum_h
                risk_scores_t = model._aggregate_risk(
                    util, probs, wire_risk_mode, float(cvar_alpha)
                )
                cvar_scores_t = model._aggregate_risk(
                    util, probs, "cvar", float(cvar_alpha)
                )
                cand_scores = [float(x) for x in risk_scores_t.cpu().tolist()]
                best_idx = int(torch.argmax(risk_scores_t).item())
                cvar_score = float(cvar_scores_t[best_idx].item())
                best_branches = z_fin[best_idx]
                surprise = (
                    float(best_branches.std(dim=0, unbiased=False).mean().item())
                    if best_branches.shape[0] > 1
                    else 0.0
                )
            engine_name = "StochasticJEPAWorldModel"

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "ok": True,
            "best_idx": best_idx,
            "scores": cand_scores,
            "cvar_score": cvar_score,
            "surprise": surprise,
            "latency_ms": latency_ms,
            "plane": "offline_awpredict",
            "engine": engine_name,
            "awpredict_version": str(version_str),
            "risk": risk_norm,
            "cvar_alpha": float(cvar_alpha),
            "macro_stride": int(macro_stride),
            "effective_horizon": int(horizon) * int(macro_stride),
            "num_slots": int(num_slots),
            "k_modes": int(k_modes),
            "domain": domain,
        }
    except Exception as exc:
        logger.exception("Offline awpredict wm_imagine failed")
        return {
            "ok": False,
            "plane": "offline_awpredict",
            "best_idx": None,
            "scores": [],
            "cvar_score": None,
            "surprise": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "reason": f"awpredict offline rollout failed: {exc}",
        }


def wm_imagine(
    state: Any,
    action_seqs: Sequence[Any],
    horizon: int = 8,
    risk: str = "cvar",
    cvar_alpha: float = 0.25,
    macro_stride: int = 1,
    num_slots: int = 0,
    domain: str = "default",
    k_modes: int = 1,
    gamma: float = 0.99,
    timeout_s: float = 2.0,
) -> Dict[str, Any]:
    """Simulate candidate action sequences on the fast ``"AWWM"`` v2 plane.

    Routes to ``AITHER_WM_FAST_URL`` (default ``http://127.0.0.1:8126``,
    fallback ``http://127.0.0.1:8098``) calling ``POST /v1/worldmodel/rollout``.
    When ``AITHER_OFFLINE=1`` is explicitly enabled, executes locally via
    ``awpredict>=0.3.0`` (``StochasticJEPAWorldModel`` / ``HierarchicalJEPAWorldModel`` /
    ``SlotJEPAWorldModel``).

    Returns:
        Structured dict containing at minimum:
        ``{ok, best_idx, scores, cvar_score, surprise, latency_ms, plane}``.
    """
    t0 = time.perf_counter()

    # Validate arguments fail-soft
    if (
        not isinstance(action_seqs, Sequence)
        or isinstance(action_seqs, (str, bytes))
        or len(action_seqs) == 0
    ):
        return {
            "ok": False,
            "best_idx": None,
            "scores": [],
            "cvar_score": None,
            "surprise": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "plane": "offline_awpredict" if _is_offline_mode() else "fast",
            "reason": "action_seqs must be a non-empty sequence of candidate action sequences",
        }

    risk_raw = str(risk or "cvar").strip().lower()
    if risk_raw not in _VALID_RISK_MODES:
        return {
            "ok": False,
            "best_idx": None,
            "scores": [],
            "cvar_score": None,
            "surprise": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "plane": "offline_awpredict" if _is_offline_mode() else "fast",
            "reason": (
                f"invalid risk={risk!r}; expected one of 'expected', 'cvar', or 'minimax'"
            ),
        }
    risk_norm = "expected" if risk_raw == "mean" else risk_raw
    wire_risk_mode = "mean" if risk_norm == "expected" else risk_norm

    try:
        horizon_i = int(horizon)
        macro_stride_i = int(macro_stride)
        num_slots_i = int(num_slots)
        k_modes_i = int(k_modes)
        alpha_f = float(cvar_alpha)
        gamma_f = float(gamma)
    except (TypeError, ValueError) as exc:
        return {
            "ok": False,
            "best_idx": None,
            "scores": [],
            "cvar_score": None,
            "surprise": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "plane": "offline_awpredict" if _is_offline_mode() else "fast",
            "reason": f"invalid numeric parameter: {exc}",
        }

    if horizon_i < 1:
        return {
            "ok": False,
            "best_idx": None,
            "scores": [],
            "cvar_score": None,
            "surprise": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "plane": "offline_awpredict" if _is_offline_mode() else "fast",
            "reason": f"horizon must be >= 1, got {horizon_i}",
        }
    if macro_stride_i < 1:
        return {
            "ok": False,
            "best_idx": None,
            "scores": [],
            "cvar_score": None,
            "surprise": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "plane": "offline_awpredict" if _is_offline_mode() else "fast",
            "reason": f"macro_stride must be >= 1, got {macro_stride_i}",
        }
    if num_slots_i < 0:
        return {
            "ok": False,
            "best_idx": None,
            "scores": [],
            "cvar_score": None,
            "surprise": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "plane": "offline_awpredict" if _is_offline_mode() else "fast",
            "reason": f"num_slots must be >= 0, got {num_slots_i}",
        }
    if k_modes_i < 1:
        return {
            "ok": False,
            "best_idx": None,
            "scores": [],
            "cvar_score": None,
            "surprise": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "plane": "offline_awpredict" if _is_offline_mode() else "fast",
            "reason": f"k_modes must be >= 1, got {k_modes_i}",
        }
    if not math.isfinite(alpha_f) or alpha_f <= 0.0 or alpha_f > 1.0:
        return {
            "ok": False,
            "best_idx": None,
            "scores": [],
            "cvar_score": None,
            "surprise": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "plane": "offline_awpredict" if _is_offline_mode() else "fast",
            "reason": f"cvar_alpha must be in (0, 1], got {cvar_alpha}",
        }
    if not math.isfinite(gamma_f) or gamma_f <= 0.0 or gamma_f > 1.0:
        return {
            "ok": False,
            "best_idx": None,
            "scores": [],
            "cvar_score": None,
            "surprise": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "plane": "offline_awpredict" if _is_offline_mode() else "fast",
            "reason": f"gamma must be in (0, 1], got {gamma}",
        }

    # Explicit offline mode -> local awpredict>=0.3.0
    if _is_offline_mode():
        return _imagine_offline_awpredict(
            state=state,
            action_seqs=action_seqs,
            horizon=horizon_i,
            risk_norm=risk_norm,
            wire_risk_mode=wire_risk_mode,
            cvar_alpha=alpha_f,
            macro_stride=macro_stride_i,
            num_slots=num_slots_i,
            k_modes=k_modes_i,
            gamma=gamma_f,
            domain=domain,
            t0=t0,
        )

    # Fast HTTP rollout plane (primary -> fallback)
    urls = _get_fast_wm_urls()
    errors: List[str] = []
    n_candidates = len(action_seqs)
    batch = n_candidates * k_modes_i

    for idx_url, base_url in enumerate(urls):
        dims, probe_err = _probe_fast_plane_dims(base_url, timeout=float(timeout_s))
        if dims is None:
            errors.append(probe_err or f"{base_url} probe failed")
            continue

        latent_dim = int(dims["latent_dim"])
        action_dim = int(dims["action_dim"])
        max_horizon = int(dims["max_horizon"])
        max_batch = int(dims["max_batch"])

        if num_slots_i > 0 and latent_dim % num_slots_i != 0:
            if not dims.get("probed", False):
                latent_dim = ((max(32, latent_dim) + num_slots_i - 1) // num_slots_i) * num_slots_i
            else:
                return {
                    "ok": False,
                    "best_idx": None,
                    "scores": [],
                    "cvar_score": None,
                    "surprise": None,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                    "plane": "fast",
                    "plane_url": base_url,
                    "reason": (
                        f"num_slots={num_slots_i} does not divide server "
                        f"latent_dim={latent_dim}"
                    ),
                }

        if batch > max_batch:
            return {
                "ok": False,
                "best_idx": None,
                "scores": [],
                "cvar_score": None,
                "surprise": None,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "plane": "fast",
                "plane_url": base_url,
                "reason": (
                    f"batch={batch} (candidates={n_candidates} * k_modes={k_modes_i}) "
                    f"exceeds server max_batch={max_batch}"
                ),
            }

        req_horizon = min(horizon_i, max_horizon)
        z_init_2d, actions_3d, _ = _prepare_rollout_arrays(
            state, action_seqs, req_horizon, latent_dim, action_dim, k_modes_i
        )

        payload: Dict[str, Any] = {
            "batch": batch,
            "horizon": req_horizon,
            "gamma": gamma_f,
            "z_init": z_init_2d,
            "actions": actions_3d,
            "risk_mode": wire_risk_mode,
            "risk": risk_norm,
            "cvar_alpha": alpha_f,
            "macro_stride": macro_stride_i,
            "num_modes": k_modes_i,
            "k_modes": k_modes_i,
            "domain": domain,
        }
        if num_slots_i > 0:
            payload["num_slots"] = num_slots_i

        try:
            code, data, raw = _urllib_json_request(
                "POST",
                f"{base_url}/v1/worldmodel/rollout",
                payload=payload,
                timeout=float(timeout_s),
            )
        except Exception as exc:
            errors.append(f"{base_url}: {exc}")
            continue

        if code != 200 or not isinstance(data, dict):
            detail = ""
            if isinstance(data, dict) and data.get("error"):
                detail = f" ({data['error']})"
            elif raw:
                detail = f" ({raw[:120]})"
            errors.append(f"{base_url} returned HTTP {code}{detail}")
            if 400 <= code < 500:
                # Client-side validation error: do not mask by trying another host
                break
            continue

        # Parse AWWM v2 response into structured return contract
        cum_rewards_raw = data.get("cumulative_reward")
        cum_rewards: List[float] = (
            [float(x) for x in cum_rewards_raw]
            if isinstance(cum_rewards_raw, list)
            else []
        )

        scores_raw = data.get("risk_adjusted_return")
        if not isinstance(scores_raw, list) or len(scores_raw) != n_candidates:
            scores_raw = data.get("scores")
        if isinstance(scores_raw, list) and len(scores_raw) == n_candidates:
            scores = [float(x) for x in scores_raw]
        elif len(cum_rewards) == batch:
            scores, _ = _aggregate_risk_scores(
                cum_rewards, k_modes_i, wire_risk_mode, alpha_f
            )
        else:
            errors.append(f"{base_url} response missing scores / cumulative_reward")
            continue

        best_idx_raw = data.get("risk_best_candidate_idx")
        if best_idx_raw is None:
            best_idx_raw = data.get("best_idx")
        if isinstance(best_idx_raw, int) and 0 <= best_idx_raw < n_candidates:
            best_idx = best_idx_raw
        else:
            best_idx = max(range(len(scores)), key=lambda i: scores[i])

        if wire_risk_mode == "cvar":
            cvar_score = float(scores[best_idx])
        elif len(cum_rewards) == batch:
            cvar_scores, _ = _aggregate_risk_scores(
                cum_rewards, k_modes_i, "cvar", alpha_f
            )
            cvar_score = float(cvar_scores[best_idx])
        else:
            cvar_score = float(scores[best_idx])

        surprise = _extract_candidate_surprise(data, best_idx, k_modes_i)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        return {
            "ok": True,
            "best_idx": best_idx,
            "scores": scores,
            "cvar_score": cvar_score,
            "surprise": surprise,
            "latency_ms": latency_ms,
            "plane": "fast",
            "plane_url": base_url,
            "fallback_used": idx_url > 0,
            "risk": risk_norm,
            "cvar_alpha": alpha_f,
            "macro_stride": macro_stride_i,
            "effective_horizon": req_horizon * macro_stride_i,
            "num_slots": num_slots_i,
            "k_modes": k_modes_i,
            "domain": domain,
            "server_latency_ms": data.get("latency_ms"),
            "awzeal": data.get("awzeal"),
        }

    return {
        "ok": False,
        "best_idx": None,
        "scores": [],
        "cvar_score": None,
        "surprise": None,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "plane": "fast",
        "reason": (
            "fast world-model plane unavailable ("
            + "; ".join(errors or ["no fast plane URLs configured"])
            + ")"
        ),
    }


# ── Causal hypothesis falsification & Bayesian VoI probe selection ──────────


def _hashable_key(value: Any) -> Hashable:
    """Convert nested JSON/Python values into a stable hashable key."""
    if isinstance(value, Hashable):
        try:
            hash(value)
            return value
        except TypeError as exc:
            logger.debug(
                "Nested unhashable container %s; normalizing recursively: %s",
                type(value).__name__,
                exc,
            )
    if isinstance(value, dict):
        return tuple(sorted((str(k), _hashable_key(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_hashable_key(v) for v in value)
    return repr(value)


def _build_predict_fn_from_spec(spec: Dict[str, Any]) -> Callable[[Any, Any], Any]:
    """Compile a JSON-friendly hypothesis dict into a ``predict_fn(state, action)``."""
    direct_fn = spec.get("predict_fn")
    if callable(direct_fn):
        return direct_fn

    predictions = spec.get("predictions")
    rules = spec.get("rules")
    has_default = "default_prediction" in spec
    default_pred = spec.get("default_prediction")

    rule_map: Dict[Tuple[Hashable, Hashable], Any] = {}
    action_only_map: Dict[Hashable, Any] = {}

    if isinstance(rules, Sequence) and not isinstance(rules, (str, bytes)):
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            r_act = rule.get("action", rule.get("probe"))
            r_next = rule.get("next_state", rule.get("next_obs", rule.get("outcome")))
            if "state" in rule or "obs" in rule:
                r_state = rule.get("state", rule.get("obs"))
                rule_map[(_hashable_key(r_state), _hashable_key(r_act))] = r_next
            else:
                action_only_map[_hashable_key(r_act)] = r_next

    if isinstance(predictions, dict):
        for k, v in predictions.items():
            if isinstance(k, tuple) and len(k) == 2:
                rule_map[(_hashable_key(k[0]), _hashable_key(k[1]))] = v
            elif isinstance(v, dict) and not any(
                meta_k in v for meta_k in ("outcome", "next_state", "value")
            ):
                # Nested {state: {action: next_state}} table
                sk = _hashable_key(k)
                for ak, av in v.items():
                    rule_map[(sk, _hashable_key(ak))] = av
                action_only_map[_hashable_key(k)] = v
            else:
                action_only_map[_hashable_key(k)] = v

    def _predict(state: Any, action: Any) -> Any:
        sk = _hashable_key(state)
        ak = _hashable_key(action)
        if (sk, ak) in rule_map:
            return rule_map[(sk, ak)]
        if isinstance(predictions, dict):
            composite = f"{state}|{action}"
            if composite in predictions:
                return predictions[composite]
            if action in predictions:
                return predictions[action]
            if str(action) in predictions:
                return predictions[str(action)]
        if ak in action_only_map:
            return action_only_map[ak]
        str_ak = _hashable_key(str(action))
        if str_ak in action_only_map:
            return action_only_map[str_ak]
        if has_default:
            return default_pred
        return None

    return _predict


def _normalize_observation(obs_item: Any) -> Tuple[Any, Any, Any]:
    """Normalize an observation entry into ``(state, action, next_state)``."""
    if isinstance(obs_item, dict):
        state = obs_item.get("state", obs_item.get("obs"))
        action = obs_item.get("action", obs_item.get("probe"))
        next_state = obs_item.get(
            "next_state", obs_item.get("next_obs", obs_item.get("outcome"))
        )
        return state, action, next_state
    if isinstance(obs_item, (list, tuple)) and len(obs_item) >= 3:
        return obs_item[0], obs_item[1], obs_item[2]
    if (
        hasattr(obs_item, "state")
        and hasattr(obs_item, "action")
        and hasattr(obs_item, "next_state")
    ):
        return obs_item.state, obs_item.action, obs_item.next_state
    raise ValueError(
        "each observation must be a dict with state/action/next_state "
        "(or probe/outcome) or a 3-tuple"
    )


def _normalize_probe(probe_item: Any, default_state: Any) -> Tuple[Any, Any, float]:
    """Normalize a candidate probe into ``(probe_state, probe_action, cost)``."""
    if isinstance(probe_item, dict):
        p_state = probe_item.get("state", probe_item.get("obs", default_state))
        p_action = probe_item.get("action", probe_item.get("probe", probe_item.get("id")))
        cost = float(probe_item.get("cost", 0.0) or 0.0)
        return p_state, p_action, cost
    return default_state, probe_item, 0.0


def _import_hypothesis_planner() -> Tuple[Optional[type], Optional[type], str]:
    """Lazily import CausalHypothesisPlanner / JEPAHypothesisPlanner from awpredict."""
    try:
        from awpredict.hypothesis_planner import CausalHypothesis as DirectCausalHypothesis
        from awpredict.hypothesis_planner import CausalHypothesisPlanner
        return (
            CausalHypothesisPlanner,
            DirectCausalHypothesis,
            "awpredict.hypothesis_planner.CausalHypothesisPlanner",
        )
    except (ImportError, ModuleNotFoundError):
        logger.debug(
            "awpredict.hypothesis_planner alias absent; trying awpredict.core.hypothesis_planner"
        )

    try:
        from awpredict.core.hypothesis_planner import (
            CausalHypothesis,
            JEPAHypothesisPlanner,
        )
        return (
            JEPAHypothesisPlanner,
            CausalHypothesis,
            "awpredict.core.hypothesis_planner.JEPAHypothesisPlanner",
        )
    except (ImportError, ModuleNotFoundError) as exc:
        logger.debug("awpredict.core.hypothesis_planner unavailable: %s", exc)
        return None, None, "builtin_bayesian_voi"


def _posterior_entropy_bits(posteriors: Sequence[float]) -> float:
    """Shannon entropy (bits) of a probability vector."""
    ent = 0.0
    for p in posteriors:
        if p > 1e-12:
            ent -= p * math.log2(p)
    return ent


def wm_hypothesize(
    observations: Sequence[Any],
    hypotheses: Sequence[Any],
    candidate_probes: Sequence[Any],
    noise_epsilon: float = 1e-3,
    strict_falsify_after: int = 1,
) -> Dict[str, Any]:
    """Maintain Bayesian posterior over causal hypotheses and select highest-VoI probe.

    Uses ``awpredict``'s ``JEPAHypothesisPlanner`` / ``CausalHypothesisPlanner``
    when available (zero ``torch`` import) and falls back cleanly to an
    equivalent pure-Python Bayesian VoI scorer if ``awpredict`` is absent.

    Args:
        observations: Observed transitions ``[{state, action, next_state}, ...]``
            or ``[{probe, outcome}, ...]`` or 3-tuples.
        hypotheses: Candidate hypotheses (``CausalHypothesis`` objects or dicts
            with ``id``/``hypothesis_id``, optional ``prior``/``description``,
            and ``predict_fn`` / ``predictions`` / ``rules``).
        candidate_probes: Candidate diagnostic probes (actions or
            ``{probe/action, state?, cost?}`` dicts).
        noise_epsilon: Likelihood of a contradicting observation in ``(0, 0.5)``.
        strict_falsify_after: Contradictions needed to mark a hypothesis falsified.

    Returns:
        Structured dict with ``ok``, ``best_probe``, ``best_probe_idx``,
        ``best_voi``, ``probe_scores``, ``posterior``, ``surviving``,
        ``falsified``, ``map_hypothesis``, ``map_posterior``, ``entropy_bits``,
        ``voe_events``, and ``backend``.
    """
    if (
        not isinstance(hypotheses, Sequence)
        or isinstance(hypotheses, (str, bytes))
        or len(hypotheses) == 0
    ):
        return {
            "ok": False,
            "best_probe": None,
            "best_probe_idx": None,
            "best_voi": 0.0,
            "probe_scores": [],
            "posterior": {},
            "surviving": [],
            "falsified": [],
            "map_hypothesis": None,
            "map_posterior": 0.0,
            "entropy_bits": 0.0,
            "voe_events": 0,
            "backend": "none",
            "reason": "hypotheses must be a non-empty sequence",
        }

    obs_list = list(observations) if observations is not None else []
    probe_list = list(candidate_probes) if candidate_probes is not None else []

    try:
        parsed_obs = [_normalize_observation(item) for item in obs_list]
    except Exception as exc:
        return {
            "ok": False,
            "best_probe": None,
            "best_probe_idx": None,
            "best_voi": 0.0,
            "probe_scores": [],
            "posterior": {},
            "surviving": [],
            "falsified": [],
            "map_hypothesis": None,
            "map_posterior": 0.0,
            "entropy_bits": 0.0,
            "voe_events": 0,
            "backend": "none",
            "reason": f"invalid observations: {exc}",
        }

    planner_cls, hyp_cls, backend_name = _import_hypothesis_planner()
    default_probe_state = parsed_obs[-1][2] if parsed_obs else None
    eps = max(1e-9, min(0.49, float(noise_epsilon)))
    falsify_after = max(1, int(strict_falsify_after))

    # Build normalized hypothesis specs
    try:
        if planner_cls is not None and hyp_cls is not None:
            built_hyps: List[Any] = []
            for idx, item in enumerate(hypotheses):
                if isinstance(item, hyp_cls):
                    built_hyps.append(item)
                elif isinstance(item, dict):
                    hid = str(
                        item.get("hypothesis_id")
                        or item.get("id")
                        or item.get("name")
                        or f"h{idx}"
                    )
                    desc = str(item.get("description") or hid)
                    prior = float(item.get("prior", 1.0))
                    pfn = _build_predict_fn_from_spec(item)
                    built_hyps.append(
                        hyp_cls(
                            hypothesis_id=hid,
                            description=desc,
                            predict_fn=pfn,
                            prior=prior,
                            metadata=dict(item.get("metadata") or {}),
                        )
                    )
                else:
                    raise ValueError(
                        f"hypothesis at index {idx} must be a dict or CausalHypothesis"
                    )

            planner = planner_cls(
                hypotheses=built_hyps,
                noise_epsilon=eps,
                strict_falsify_after=falsify_after,
            )
            for st, act, nxt in parsed_obs:
                planner.observe(st, act, nxt, update_world_model=False)
            if not parsed_obs:
                planner.score_hypotheses()

            all_hyps = planner.hypotheses
            surviving = planner.surviving_hypotheses
            active_hyps = surviving if surviving else all_hyps
            voe_events = int(getattr(planner, "voe_events", 0))
            best_h = planner.best_hypothesis()

            def _eval_probe_ig(p_state: Any, p_action: Any) -> float:
                if len(active_hyps) <= 1:
                    return 0.0
                if surviving:
                    _, ig_bits = planner.select_discriminating_action(
                        p_state, [p_action], wm_surprise_weight=0.0
                    )
                    return float(ig_bits)
                total_p = sum(h.posterior for h in active_hyps) or 1.0
                mass: Dict[Hashable, float] = {}
                for h in active_hyps:
                    p = h.posterior / total_p
                    try:
                        pred = h.predict_fn(p_state, p_action)
                        key = _hashable_key(pred)
                    except Exception:
                        key = ("__err__", h.hypothesis_id)
                    mass[key] = mass.get(key, 0.0) + p
                return _posterior_entropy_bits(list(mass.values()))

            posterior_map = {
                h.hypothesis_id: round(float(h.posterior), 6) for h in all_hyps
            }
            surviving_ids = [h.hypothesis_id for h in surviving]
            falsified_ids = [h.hypothesis_id for h in all_hyps if h.falsified]
            map_id = best_h.hypothesis_id if best_h is not None else None
            map_post = round(float(best_h.posterior), 6) if best_h is not None else 0.0
            ent_bits = round(
                _posterior_entropy_bits([float(h.posterior) for h in all_hyps]), 6
            )
        else:
            # Pure-Python Bayesian VoI fallback (when awpredict is not installed)
            records: List[Dict[str, Any]] = []
            log_match = math.log(1.0 - eps)
            log_miss = math.log(eps)
            log_scores: List[float] = []

            for idx, item in enumerate(hypotheses):
                if not isinstance(item, dict):
                    raise ValueError(
                        f"hypothesis at index {idx} must be a dict when awpredict is absent"
                    )
                hid = str(
                    item.get("hypothesis_id")
                    or item.get("id")
                    or item.get("name")
                    or f"h{idx}"
                )
                prior = max(1e-12, float(item.get("prior", 1.0)))
                pfn = _build_predict_fn_from_spec(item)
                ll = math.log(prior)
                contradictions = 0
                for st, act, nxt in parsed_obs:
                    try:
                        pred = pfn(st, act)
                        matched = pred == nxt
                    except Exception:
                        matched = False
                    if matched:
                        ll += log_match
                    else:
                        contradictions += 1
                        ll += log_miss
                records.append(
                    {
                        "id": hid,
                        "predict_fn": pfn,
                        "ll": ll,
                        "falsified": contradictions >= falsify_after,
                    }
                )
                log_scores.append(ll)

            max_ll = max(log_scores)
            weights = [math.exp(ll - max_ll) for ll in log_scores]
            denom = sum(weights) or 1.0
            for rec, w in zip(records, weights):
                rec["posterior"] = w / denom

            surviving_recs = [r for r in records if not r["falsified"]]
            surviving_recs.sort(key=lambda r: r["posterior"], reverse=True)
            active_recs = surviving_recs if surviving_recs else records

            def _eval_probe_ig(p_state: Any, p_action: Any) -> float:
                if len(active_recs) <= 1:
                    return 0.0
                total_p = sum(r["posterior"] for r in active_recs) or 1.0
                mass: Dict[Hashable, float] = {}
                for r in active_recs:
                    p = r["posterior"] / total_p
                    try:
                        key = _hashable_key(r["predict_fn"](p_state, p_action))
                    except Exception:
                        key = ("__err__", r["id"])
                    mass[key] = mass.get(key, 0.0) + p
                return _posterior_entropy_bits(list(mass.values()))

            posterior_map = {r["id"]: round(float(r["posterior"]), 6) for r in records}
            surviving_ids = [r["id"] for r in surviving_recs]
            falsified_ids = [r["id"] for r in records if r["falsified"]]
            best_rec = (
                surviving_recs[0]
                if surviving_recs
                else max(records, key=lambda r: r["posterior"])
            )
            map_id = best_rec["id"]
            map_post = round(float(best_rec["posterior"]), 6)
            ent_bits = round(
                _posterior_entropy_bits([float(r["posterior"]) for r in records]), 6
            )
            voe_events = 0

        # Score candidate probes by Value of Information (info_gain_bits - cost)
        probe_scores: List[Dict[str, Any]] = []
        best_probe: Any = None
        best_probe_idx: Optional[int] = None
        best_voi = -math.inf

        for idx, probe_item in enumerate(probe_list):
            p_state, p_action, cost = _normalize_probe(probe_item, default_probe_state)
            ig_bits = _eval_probe_ig(p_state, p_action)
            voi = ig_bits - cost
            probe_scores.append(
                {
                    "probe": probe_item,
                    "info_gain_bits": round(float(ig_bits), 6),
                    "cost": round(float(cost), 6),
                    "voi": round(float(voi), 6),
                }
            )
            if voi > best_voi:
                best_voi = voi
                best_probe = probe_item
                best_probe_idx = idx

        return {
            "ok": True,
            "best_probe": best_probe,
            "best_probe_idx": best_probe_idx,
            "best_voi": round(float(best_voi), 6) if best_probe_idx is not None else 0.0,
            "probe_scores": probe_scores,
            "posterior": posterior_map,
            "surviving": surviving_ids,
            "falsified": falsified_ids,
            "map_hypothesis": map_id,
            "map_posterior": map_post,
            "entropy_bits": ent_bits,
            "voe_events": voe_events,
            "backend": backend_name,
        }
    except Exception as exc:
        logger.exception("wm_hypothesize failed")
        return {
            "ok": False,
            "best_probe": None,
            "best_probe_idx": None,
            "best_voi": 0.0,
            "probe_scores": [],
            "posterior": {},
            "surviving": [],
            "falsified": [],
            "map_hypothesis": None,
            "map_posterior": 0.0,
            "entropy_bits": 0.0,
            "voe_events": 0,
            "backend": backend_name,
            "reason": f"hypothesis scoring failed: {exc}",
        }


# ── Sandbox enrollment readiness gate tool ──────────────────────────────────


def wm_enroll_check(
    env_name: str,
    require_proven: bool = True,
) -> Dict[str, Any]:
    """Check whether ``env_name`` is sandbox-proven for gating mutating tools.

    Wraps ``env_enroll.is_sandbox_proven()`` and returns a structured verdict:
    ``{ok, env_name, proven, ready, require_proven, reason, proof}``.
    """
    try:
        from .env_enroll import check_enrollment_readiness

        return check_enrollment_readiness(
            env_name=env_name,
            require_proven=require_proven,
        )
    except Exception as exc:
        logger.exception("wm_enroll_check failed for %r", env_name)
        return {
            "ok": False,
            "env_name": str(env_name or ""),
            "proven": False,
            "ready": False,
            "require_proven": bool(require_proven),
            "reason": f"enrollment check error: {exc}",
            "proof": None,
        }
