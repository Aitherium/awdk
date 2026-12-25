"""Local multi-protocol inference bridge for Antigravity, Aither (`awdk`), and `awsh`.

Translates **Gemini `v1beta`**, **Anthropic `/v1/messages`**, and **OpenAI `/v1/chat/completions`**
onto the local AitherOS inference stack (RTX 5090 `bonsai2-27b` on `:8092`, `bonsai-4b` on `:8267`,
`AitherMicroScheduler` on `:8150`, or `awzeal` / custom OpenAI-compatible upstreams) over plain
loopback HTTP — no cloud credentials, no self-signed TLS friction, zero Gemini/Anthropic credit burn.

Why one unified local bridge:
  - ``agy`` (Antigravity CLI) supports ``modelProvider: "gemini"`` + ``GOOGLE_GEMINI_BASE_URL``
    (Gemini ``v1beta`` wire protocol).
  - ``google-antigravity`` Python SDK supports ``LocalOpenAIAgentConfig(base_url=...)``
    (OpenAI ``/v1`` wire protocol).
  - ``claude`` / ``awsh`` local profiles speak Anthropic ``/v1/messages`` (replacing the retired
    ``:8151`` AitherClaudeBridge shim with a live local translator straight to ``:8092`` / ``:8267``
    / ``:8150``).
  - ``awdk`` / ``adk serve`` / ``awharness`` speak OpenAI ``/v1/chat/completions``.

Run:
    python -m adk.harnesses.local_bridge serve --host 127.0.0.1 --port 8287
    python -m adk.harnesses.local_bridge status
"""

from __future__ import annotations

import argparse
import http.client
import json
import logging
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger("adk.harnesses.local_bridge")

DEFAULT_HOST = os.environ.get("AITHER_LOCAL_BRIDGE_HOST", "127.0.0.1").strip() or "127.0.0.1"
DEFAULT_PORT = int(os.environ.get("AITHER_LOCAL_BRIDGE_PORT", "8287"))
DEFAULT_FUSION_MODE = (os.environ.get("AITHER_LOCAL_BRIDGE_MODE", "fusion").strip().lower() or "fusion")
VALID_FUSION_MODES = ("fusion", "local", "cloud-first")
HEALTH_MARKER = "aither-local-bridge"


@dataclass
class UpstreamSpec:
    """One OpenAI-compatible inference lane (local GPU or configured cloud API)."""

    name: str
    base_url: str
    default_model: str
    aliases: Tuple[str, ...] = ()
    context_window: int = 131072
    verify_tls: bool = False
    priority: int = 10
    api_key: str = ""
    is_cloud: bool = False
    multimodal: bool = False
    extra_headers: Dict[str, str] = field(default_factory=dict)


from pathlib import Path


def _bridge_aither_home() -> Path:
    raw = (os.environ.get("AITHER_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".aither"


def _bridge_parse_flat_yaml(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or ":" not in line:
                continue
            k, v = line.split(":", 1)
            k = k.strip()
            v = v.strip()
            if " #" in v:
                v = v.split(" #", 1)[0].strip()
            if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
                v = v[1:-1]
            if k:
                out[k] = v
    except OSError:
        pass
    return out


def _bridge_offline_flag() -> bool:
    env_raw = (os.environ.get("AITHER_OFFLINE") or "").strip().lower()
    if env_raw in ("1", "true", "yes", "on"):
        return True
    if env_raw in ("0", "false", "no", "off"):
        return False
    root = Path(os.environ.get("AWNIX_AWSH_ROOT", "") or "/")
    layers: List[Path] = [root / "usr" / "lib" / "awsh" / "shell.yaml"]
    drop = root / "usr" / "lib" / "awsh" / "shell.d"
    try:
        if drop.is_dir():
            layers.extend(sorted(p for p in drop.glob("*.yaml") if p.is_file()))
    except OSError:
        pass
    layers.append(root / "etc" / "awsh" / "shell.yaml")
    layers.append(_bridge_aither_home() / "shell.yaml")
    merged: Dict[str, str] = {}
    for layer in layers:
        merged.update(_bridge_parse_flat_yaml(layer))
    return (merged.get("offline") or "").strip().lower() in ("1", "true", "yes", "on")


def _bridge_saved_context() -> Tuple[Dict[str, Any], str, Dict[str, str], bool]:
    ah = _bridge_aither_home()
    custom_home = bool((os.environ.get("AITHER_HOME") or "").strip())
    saved_cfg: Dict[str, Any] = {}
    bearer = ""
    secrets: Dict[str, str] = {}
    if not custom_home:
        try:
            from adk.config import _active_profile_creds, load_saved_config

            cfg = load_saved_config()
            if isinstance(cfg, dict):
                saved_cfg.update(cfg)
            creds = _active_profile_creds()
            if isinstance(creds, dict):
                for k, v in creds.items():
                    saved_cfg.setdefault(k, v)
        except Exception:  # noqa: BLE001
            pass
    if not saved_cfg:
        cfg_yaml = ah / "config.yaml"
        if cfg_yaml.is_file():
            try:
                import yaml  # type: ignore

                loaded = yaml.safe_load(cfg_yaml.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    saved_cfg.update(loaded)
            except Exception:  # noqa: BLE001
                saved_cfg.update(_bridge_parse_flat_yaml(cfg_yaml))
        cfg_json = ah / "config.json"
        if cfg_json.is_file():
            try:
                raw = json.loads(cfg_json.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    saved_cfg.update(raw)
            except Exception:  # noqa: BLE001
                pass
    try:
        import inspect as _inspect
        from adk.credentials import user_bearer

        auth_file = ah / "auth.json"
        bearer_file = ah / "session-bearer"
        sig = _inspect.signature(user_bearer).parameters
        if "auth_path" in sig and "bearer_path" in sig:
            bearer = str(user_bearer(auth_path=auth_file, bearer_path=bearer_file) or "").strip()
        elif not custom_home:
            bearer = str(user_bearer() or "").strip()
    except Exception:  # noqa: BLE001
        bearer = ""
    try:
        auth_path = ah / "auth.json"
        if auth_path.is_file():
            doc = json.loads(auth_path.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                prof = (doc.get("profiles") or {}).get(doc.get("active_profile") or "")
                for src in ([prof] if isinstance(prof, dict) else []) + [doc]:
                    for k in ("mcp_url", "api_url", "gateway_inference_url", "access_token"):
                        if src.get(k) and not saved_cfg.get(k):
                            saved_cfg[k] = src[k]
                if not bearer:
                    tok = str(
                        saved_cfg.get("access_token")
                        or doc.get("access_token")
                        or doc.get("token")
                        or doc.get("api_key")
                        or ""
                    ).strip()
                    if tok and not tok.startswith("aither_root_local"):
                        bearer = tok
    except Exception:  # noqa: BLE001
        pass
    try:
        from adk.builtin_tools import _load_secrets

        raw_sec = _load_secrets()
        if isinstance(raw_sec, dict):
            secrets.update(raw_sec)
    except Exception:  # noqa: BLE001
        pass
    # Also surface keys from provider_keys.json and tui/.env under $AITHER_HOME
    pk_path = ah / "provider_keys.json"
    if pk_path.is_file():
        try:
            pk_doc = json.loads(pk_path.read_text(encoding="utf-8"))
            if isinstance(pk_doc, dict):
                pk_env = {
                    "deepseek": "DEEPSEEK_API_KEY",
                    "openrouter": "OPENROUTER_API_KEY",
                    "gemini": "GEMINI_API_KEY",
                    "google": "GOOGLE_API_KEY",
                    "anthropic": "ANTHROPIC_API_KEY",
                    "openai": "OPENAI_API_KEY",
                }
                for pk_name, env_k in pk_env.items():
                    v = str(pk_doc.get(pk_name) or "").strip()
                    if v and not secrets.get(env_k):
                        secrets[env_k] = v
        except Exception:  # noqa: BLE001
            pass
    dotenv_path = ah / "tui" / ".env"
    if dotenv_path.is_file():
        try:
            for raw in dotenv_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and v and not secrets.get(k):
                    secrets[k] = v
        except OSError:
            pass
    return saved_cfg, bearer, secrets, _bridge_offline_flag()


def _resolve_secret_or_key(
    env_names: Tuple[str, ...],
    secret_files: Tuple[str, ...],
    config_keys: Tuple[str, ...],
    secrets: Dict[str, str],
    saved_cfg: Dict[str, Any],
) -> str:
    for env_name in env_names:
        val = (os.environ.get(env_name) or "").strip()
        if val:
            return val
    for env_name in env_names:
        val = str(secrets.get(env_name) or "").strip()
        if val:
            return val
    for cfg_key in config_keys:
        val = str(saved_cfg.get(cfg_key) or "").strip()
        if val:
            return val
    for cand in secret_files:
        if not cand:
            continue
        try:
            if os.path.isfile(cand):
                with open(cand, "r", encoding="utf-8") as fh:
                    val = fh.read().strip()
                if val:
                    return val
        except OSError:
            continue
    return ""


def _resolve_deepseek_api_key() -> str:
    """Resolve DEEPSEEK_API_KEY from env, adk secret, config, or a 0600 secret file (never logged)."""
    saved_cfg, _bearer, secrets, _offline = _bridge_saved_context()
    key_file = (os.environ.get("DEEPSEEK_API_KEY_FILE") or "").strip()
    files = ([key_file] if key_file else []) + [
        str(_bridge_aither_home() / "secrets" / "deepseek_api_key"),
        "/etc/aither/deepseek_api_key",
        "/root/.aither/secrets/deepseek_api_key",
    ]
    return _resolve_secret_or_key(
        ("DEEPSEEK_API_KEY",),
        tuple(files),
        ("deepseek_api_key",),
        secrets,
        saved_cfg,
    )


def default_upstreams() -> List[UpstreamSpec]:
    """Build the ordered list of local + configured cloud API inference lanes."""
    custom = (os.environ.get("AITHER_LOCAL_BRIDGE_UPSTREAM") or "").strip()
    if custom:
        model = (os.environ.get("AITHER_LOCAL_BRIDGE_MODEL") or "aitherzeal-35b").strip()
        return [
            UpstreamSpec(
                name="custom",
                base_url=custom.rstrip("/"),
                default_model=model,
                aliases=(model, "default", "local"),
                priority=1,
            )
        ]

    saved_cfg, bearer, secrets, offline = _bridge_saved_context()

    awzeal35_url = (os.environ.get("AITHER_AWZEAL35_URL") or "http://127.0.0.1:8126").strip().rstrip("/")
    awzeal35_dgx_url = (os.environ.get("AITHER_AWZEAL35_DGX_URL") or "").strip().rstrip("/")
    bonsai2_url = (os.environ.get("AITHER_BONSAI2_URL") or "http://127.0.0.1:8098").strip().rstrip("/")
    bonsai4b_url = (os.environ.get("AITHER_BONSAI4B_URL") or "http://127.0.0.1:8267").strip().rstrip("/")
    micro_url = (
        os.environ.get("AWROUTER_URL")
        or os.environ.get("AITHER_ROUTER_URL")
        or os.environ.get("AITHER_MICROSCHEDULER_URL")
        or os.environ.get("AITHER_MICROSCSHEDULER_URL")
        or os.environ.get("AITHER_MICROS_URL")
        or "https://127.0.0.1:8150"
    ).strip().rstrip("/")
    awzeal_url = (os.environ.get("AITHER_AWZEAL_URL") or "http://127.0.0.1:8126").strip().rstrip("/")

    lanes: List[UpstreamSpec] = []

    cfg_inf = str(saved_cfg.get("inference_url") or "").strip().rstrip("/")
    if cfg_inf.endswith("/v1"):
        cfg_inf = cfg_inf[:-3]
    cfg_inf_host = (urllib.parse.urlparse(cfg_inf).hostname or "").lower() if cfg_inf else ""
    if cfg_inf and cfg_inf_host in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
        cfg_model = str(saved_cfg.get("inference_model") or saved_cfg.get("default_model") or "default").strip() or "default"
        lanes.append(
            UpstreamSpec(
                name="configured-local",
                base_url=cfg_inf,
                default_model=cfg_model,
                aliases=("configured-local", cfg_model, "local", "default"),
                context_window=32768,
                verify_tls=False,
                priority=0,
            )
        )

    lanes.extend([
        UpstreamSpec(
            name="aitherzeal-35b-5090",
            base_url=awzeal35_url,
            default_model="aitherzeal-35b",
            aliases=(
                "aitherzeal-35b",
                "aitherzeal-35b-v2",
                "aitherzeal-35b-v2-256e",
                "aitherzeal-35b-v2-128e",
                "aitherzeal-35b-v2-128e-5070",
                "aitherzeal-35b-5090",
                "qwen4-35b-a3b-ptq1-mote",
                "aither-fusion",
                "aither-fusion-balanced",
                "aither-fusion-standard",
                "aither-fusion-sovereign",
                "fusion",
                "aither-orchestrator",
                "aither-best",
                "aither-vision",
                "local",
                "default",
            ),
            context_window=131072,
            verify_tls=False,
            priority=1,
            multimodal=True,
        ),
    ])
    if awzeal35_dgx_url:
        lanes.append(
            UpstreamSpec(
                name="aitherzeal-35b-dgx",
                base_url=awzeal35_dgx_url,
                default_model="aitherzeal-35b-dgx",
                aliases=(
                    "aitherzeal-35b-dgx",
                    "aitherzeal-dgx",
                    "aither-long-context",
                    "long-context",
                ),
                context_window=1048576,
                verify_tls=False,
                priority=2,
                multimodal=True,
            )
        )
    lanes.extend([
        UpstreamSpec(
            name="bonsai2.5",
            base_url=bonsai2_url,
            default_model="bonsai2.5-27b",
            aliases=(
                "bonsai2.5",
                "bonsai2.5-27b",
                "bonsai-2.5-27b",
                "bonsai2.5-27b-5090",
                "bonsai2.5-5090",
                "ternary-bonsai-2.5-27b",
                "bonsai2",
                "bonsai2-27b",
                "bonsai2-27b-5090",
                "bonsai2-5090",
                "local-bonsai2",
            ),
            context_window=32768,
            verify_tls=False,
            priority=3,
            multimodal=True,
        ),
        UpstreamSpec(
            name="microscheduler",
            base_url=micro_url,
            default_model="aitherzeal-35b",
            aliases=("microscheduler", "deepseek-v4-flash-pool", "gemma4-12b"),
            context_window=131072,
            verify_tls=False,
            priority=4,
            extra_headers={"X-Priority": "critical", "X-Caller-Priority": "0"},
        ),
        UpstreamSpec(
            name="aitherbits4b",
            base_url=bonsai4b_url,
            default_model="aitherbits-4b-v2",
            aliases=(
                "aitherbits-4b-v2",
                "aitherbits-4b",
                "aither-mini",
                "aither-tiny",
                "aither-fast",
                "aither-fusion-fast",
                "local-fast",
                "bonsai-4b",
                "bonsai-4b-5090",
                "bonsai4b",
            ),
            context_window=32768,
            verify_tls=False,
            priority=5,
        ),
        UpstreamSpec(
            name="awzeal",
            base_url=awzeal_url,
            default_model="aitherzeal-35b",
            aliases=("awzeal", "awzeal-local", "aither-zeal-27b-5090", "zero-libc"),
            context_window=32768,
            verify_tls=False,
            priority=6,
            multimodal=True,
        ),
    ])

    seen_urls = {spec.base_url.rstrip("/") for spec in lanes}
    for idx, (cpu_name, cpu_url) in enumerate((
        ("cpu-llama-8080", "http://127.0.0.1:8080"),
        ("cpu-llama-8090", "http://127.0.0.1:8090"),
        ("cpu-awzeal-8200", "http://127.0.0.1:8200"),
        ("cpu-8209", "http://127.0.0.1:8209"),
        ("ollama-11434", "http://127.0.0.1:11434"),
    )):
        if cpu_url in seen_urls:
            continue
        lanes.append(
            UpstreamSpec(
                name=cpu_name,
                base_url=cpu_url,
                default_model="default",
                aliases=(cpu_name, "local", "default"),
                context_window=32768,
                verify_tls=False,
                priority=20 + idx,
            )
        )

    deepseek_key = _resolve_deepseek_api_key()
    deepseek_disabled = (os.environ.get("AITHER_LOCAL_BRIDGE_NO_DEEPSEEK") or "").strip() == "1"
    if not offline and deepseek_key and not deepseek_disabled:
        ds_url = (os.environ.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").strip().rstrip("/")
        if ds_url.endswith("/v1"):
            ds_url = ds_url[:-3]
        ds_model = (os.environ.get("DEEPSEEK_MODEL") or "deepseek-flash").strip() or "deepseek-flash"
        lanes.append(
            UpstreamSpec(
                name="deepseek-api",
                base_url=ds_url,
                default_model=ds_model,
                aliases=(
                    "deepseek-flash",
                    "deepseek-v4.1-flash",
                    "deepseek-v4-flash",
                    "deepseek-v4-pro",
                    "deepseek-chat",
                    "deepseek-reasoner",
                    "ds-deepseek-flash",
                    "deepseek-api",
                    "deepseek-cloud",
                    "cloud-deepseek",
                    "aither-fusion-max",
                    "cloud",
                ),
                context_window=1048576,
                verify_tls=True,
                priority=50,
                api_key=deepseek_key,
                is_cloud=True,
            )
        )

    openrouter_key = _resolve_secret_or_key(
        ("OPENROUTER_API_KEY",),
        (str(_bridge_aither_home() / "secrets" / "openrouter_api_key"),),
        ("openrouter_api_key",),
        secrets,
        saved_cfg,
    )
    if not offline and openrouter_key:
        or_url = (os.environ.get("OPENROUTER_BASE_URL") or "https://openrouter.ai/api").strip().rstrip("/")
        if or_url.endswith("/v1"):
            or_url = or_url[:-3]
        lanes.append(
            UpstreamSpec(
                name="openrouter-api",
                base_url=or_url,
                default_model="deepseek/deepseek-chat",
                aliases=("openrouter", "or-deepseek-v4.1-flash", "or-deepseek-v4-pro", "or-claude-sonnet"),
                context_window=1048576,
                verify_tls=True,
                priority=52,
                api_key=openrouter_key,
                is_cloud=True,
            )
        )

    hosted_disabled = (os.environ.get("AITHER_LOCAL_BRIDGE_NO_HOSTED") or "").strip() == "1"
    if not offline and not hosted_disabled:
        hosted_base = (
            str(saved_cfg.get("gateway_inference_url") or "").strip()
            or str(saved_cfg.get("mcp_url") or "").strip()
            or str(os.environ.get("AITHER_MCP_URL") or "").strip()
            or "https://mcp.aitherium.com"
        ).rstrip("/")
        if hosted_base.endswith("/v1"):
            hosted_base = hosted_base[:-3]
        hosted_key = _resolve_secret_or_key(
            ("AITHER_API_KEY", "AITHERIUM_API_KEY"),
            (),
            ("api_key", "access_token"),
            secrets,
            saved_cfg,
        ) or bearer
        lanes.append(
            UpstreamSpec(
                name="aitherium-hosted",
                base_url=hosted_base,
                default_model="aither-fusion",
                aliases=(
                    "aither-fusion",
                    "aither-fusion-balanced",
                    "aither-fusion-standard",
                    "aither-fusion-fast",
                    "aither-fusion-max",
                    "aitherzeal-35b",
                    "aitherbits-4b-v2",
                    "hosted",
                ),
                context_window=65536,
                verify_tls=True,
                priority=60,
                api_key=hosted_key,
                is_cloud=True,
            )
        )
    return lanes


def _ssl_context(url: str, verify_tls: bool) -> Optional[ssl.SSLContext]:
    if not url.lower().startswith("https://"):
        return None
    if verify_tls:
        return ssl.create_default_context()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def probe_upstream(spec: UpstreamSpec, timeout_s: float = 2.0) -> Dict[str, Any]:
    """Probe an upstream's ``/v1/models`` endpoint and return status + served model ids."""
    url = f"{spec.base_url}/v1/models"
    hdrs: Dict[str, str] = {"Accept": "application/json"}
    if spec.api_key:
        hdrs["Authorization"] = f"Bearer {spec.api_key}"
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout_s, context=_ssl_context(url, spec.verify_tls)) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            doc = json.loads(raw) if raw.strip() else {}
            models = [
                str(m.get("id") or m.get("name") or "")
                for m in (doc.get("data") or doc.get("models") or [])
                if isinstance(m, dict) and (m.get("id") or m.get("name"))
            ]
            return {
                "name": spec.name,
                "base_url": spec.base_url,
                "healthy": True,
                "status": resp.status,
                "latency_ms": round((time.monotonic() - t0) * 1000, 1),
                "default_model": spec.default_model,
                "is_cloud": spec.is_cloud,
                "models": models,
            }
    except Exception as exc:  # noqa: BLE001
        return {
            "name": spec.name,
            "base_url": spec.base_url,
            "healthy": False,
            "status": 0,
            "latency_ms": round((time.monotonic() - t0) * 1000, 1),
            "default_model": spec.default_model,
            "is_cloud": spec.is_cloud,
            "models": [],
            "error": str(exc)[:200],
        }


# ---------------------------------------------------------------------------
# Protocol translators (pure functions — easy to unit-test)
# ---------------------------------------------------------------------------

_GEMINI_FINISH_MAP = {
    "stop": "STOP",
    "length": "MAX_TOKENS",
    "tool_calls": "STOP",
    "function_call": "STOP",
    "content_filter": "SAFETY",
}

_ANTHROPIC_STOP_MAP = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "end_turn",
}


def _virtual_fusion_preset(requested_model: str) -> str:
    low = (requested_model or "").strip().lower()
    if low.startswith("models/"):
        low = low[len("models/"):]
    if low == "aither-fusion-byok-starter":
        return "byok-starter"
    if low == "aither-fusion-sovereign":
        return "sovereign"
    if low == "aither-fusion-max":
        return "max"
    if low == "aither-fusion-fast":
        return "fast"
    if low in ("aither-fusion", "aither-fusion-balanced", "aither-fusion-standard"):
        return "balanced"
    if "aither-fusion" in low:
        return "balanced"
    return ""


def _is_heavy_or_fusion_no_4b(requested_model: str, want_fast: bool) -> bool:
    if want_fast:
        return False
    low = (requested_model or "").strip().lower()
    return ("27b" in low or "35b" in low or "aither-fusion" in low or "zeal" in low)


def resolve_target(
    requested_model: str,
    upstreams: List[UpstreamSpec],
    health_cache: Optional[Dict[str, bool]] = None,
) -> Tuple[UpstreamSpec, str]:
    """Map a Gemini, Claude, or local model id onto an upstream lane and model name."""
    raw = (requested_model or "").strip()
    if raw.startswith("models/"):
        raw = raw[len("models/"):]
    low = raw.lower()

    # Fast-tier cloud names (flash-lite / haiku) prefer bonsai4b if healthy, else primary
    want_fast = any(tok in low for tok in ("lite", "haiku", "4b", "tiny", "fast"))
    force_local = low == "aither-fusion-sovereign"
    no_compact_4b = _is_heavy_or_fusion_no_4b(low, want_fast)

    pool = [s for s in upstreams if not s.is_cloud] if force_local else list(upstreams)
    if no_compact_4b:
        non_4b = [s for s in pool if s.name not in ("aitherbits4b", "bonsai4b")]
        if non_4b:
            pool = non_4b

    # 1. Exact alias match first
    for spec in pool:
        if low == spec.default_model.lower() or low in {a.lower() for a in spec.aliases}:
            if health_cache is None or health_cache.get(spec.name, True):
                return spec, spec.default_model

    # 2. Fast-tier preference for small/haiku/flash-lite cloud model ids
    if want_fast:
        for spec in pool:
            if spec.name in ("aitherbits4b", "bonsai4b") and (health_cache is None or health_cache.get(spec.name, True)):
                return spec, spec.default_model

    # 3. First healthy primary upstream (e.g. aitherzeal-35b-5090 / bonsai2)
    for spec in pool:
        if health_cache is None or health_cache.get(spec.name, True):
            return spec, spec.default_model

    # 4. Fallback to first configured upstream in pool
    first = pool[0] if pool else upstreams[0]
    return first, first.default_model


_QUOTA_ERR_RE = re.compile(
    r"(quota|resource_exhausted|out of credits|insufficient[_\s-]*(balance|quota|funds)|billing|payment required|credit limit)",
    re.IGNORECASE,
)
_CTX_OVERFLOW_RE = re.compile(
    r"(context[_\s-]*(length|window|limit)|n_ctx|maximum context|too many tokens|prompt is too long)",
    re.IGNORECASE,
)


def classify_failover(status: int, err_text: str = "", *, is_cloud: bool = False) -> Tuple[bool, float, str]:
    """Decide whether an upstream status/error should fail over to the next lane.

    Returns ``(should_failover, cooldown_seconds, reason_tag)``.
    """
    low = (err_text or "").lower()
    if status == 0:
        return True, 30.0, "upstream_unreachable"
    if status == 402 or _QUOTA_ERR_RE.search(low):
        return True, 300.0, "quota_exhausted"
    if status == 429:
        return True, 60.0, "rate_limited"
    if status in (401, 403) and is_cloud:
        return True, 300.0, "cloud_auth_error"
    if status in (408, 500, 502, 503, 504, 529) or status >= 500:
        return True, 30.0, f"upstream_{status}"
    if status == 404:
        return True, 15.0, "model_not_found"
    if status in (400, 413) and _CTX_OVERFLOW_RE.search(low):
        return True, 0.0, "context_overflow"
    if status == 400 and "vision_unavailable" in low:
        return True, 0.0, "vision_unavailable"
    return False, 0.0, f"client_{status}"


def _payload_has_media(body: Dict[str, Any]) -> bool:
    """True when an OpenAI, Anthropic, or Gemini request includes images/audio."""
    for m in body.get("messages") or []:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, list):
            for blk in c:
                if isinstance(blk, dict) and blk.get("type") in (
                    "image_url", "image", "input_audio", "audio", "video", "video_url"
                ):
                    return True
    for turn in body.get("contents") or []:
        if not isinstance(turn, dict):
            continue
        for part in turn.get("parts") or []:
            if isinstance(part, dict) and (
                "inlineData" in part or "inline_data" in part or "fileData" in part or "file_data" in part
            ):
                return True
    return False


def resolve_candidates(
    requested_model: str,
    upstreams: List[UpstreamSpec],
    health_cache: Optional[Dict[str, bool]] = None,
    *,
    mode: str = "fusion",
    cooldowns: Optional[Dict[str, float]] = None,
    now: Optional[float] = None,
    has_media: bool = False,
    est_tokens: int = 0,
) -> List[Tuple[UpstreamSpec, str, str]]:
    """Build a Copilot-Fusion-style ordered failover chain ``[(spec, model, reason), ...]``.

    Modes:
      - ``fusion``: zero-credit local first for standard turns (``aitherzeal-35b-5090`` ->
        ``aitherzeal-35b-dgx`` -> ``bonsai2.5`` -> ``microscheduler`` -> ``bonsai4b`` -> cloud);
        multimodal turns prefer ``bonsai2.5``; long-context (>28k tokens) prefers 1M-ctx
        ``aitherzeal-35b-dgx`` / cloud; explicit ``*-max`` / ``cloud`` / ``deepseek-*`` models
        try cloud first and fail over seamlessly down the local GPU chain on 429/402/5xx/timeout.
      - ``local``: strictly local lanes only (never touches cloud upstreams).
      - ``cloud-first``: tries cloud lanes first (unless in cooldown), then fails over to local.
    """
    if not upstreams:
        return []
    ts = time.monotonic() if now is None else now
    cd = cooldowns or {}
    eff_mode = mode if mode in VALID_FUSION_MODES else "fusion"

    raw = (requested_model or "").strip()
    if raw.startswith("models/"):
        raw = raw[len("models/"):]
    low = raw.lower()

    want_fast = any(tok in low for tok in ("lite", "haiku", "4b", "tiny", "fast"))
    want_max = any(tok in low for tok in ("fusion-max", "cloud", "deepseek", "opus-5", "pro-max"))
    want_long_ctx = est_tokens >= 28000 or "long-context" in low or "dgx" in low
    force_local = low == "aither-fusion-sovereign"
    no_compact_4b = _is_heavy_or_fusion_no_4b(low, want_fast)
    if force_local:
        eff_mode = "local"

    def _is_available(spec: UpstreamSpec) -> bool:
        if eff_mode == "local" and spec.is_cloud:
            return False
        if no_compact_4b and spec.name in ("aitherbits4b", "bonsai4b"):
            return False
        if health_cache is not None and not health_cache.get(spec.name, True):
            return False
        if cd.get(spec.name, 0.0) > ts:
            return False
        return True

    eligible = [s for s in upstreams if not (eff_mode == "local" and s.is_cloud)]
    if no_compact_4b:
        eligible = [s for s in eligible if s.name not in ("aitherbits4b", "bonsai4b")]
    if not eligible and not force_local:
        eligible = list(upstreams)

    ordered: List[Tuple[UpstreamSpec, str, str]] = []
    seen: set[str] = set()

    def _push(spec: UpstreamSpec, reason: str, model_override: str = "") -> None:
        if spec.name in seen:
            return
        seen.add(spec.name)
        ordered.append((spec, model_override or spec.default_model, reason))

    # Pass 1: healthy & not-in-cooldown preferred matches
    avail = [s for s in eligible if _is_available(s)]
    cloud_avail = [s for s in avail if s.is_cloud]
    local_avail = [s for s in avail if not s.is_cloud]

    # 1a. Multimodal requests prefer AitherZeal-35B by default (native vision on :8126),
    #     or legacy bonsai only if explicitly requested.
    if has_media:
        want_legacy_bonsai = "bonsai" in low
        mm_lanes = [s for s in local_avail if s.multimodal]
        if want_legacy_bonsai:
            mm_lanes.sort(key=lambda x: (0 if x.name == "bonsai2.5" else 1, x.priority))
        else:
            mm_lanes.sort(key=lambda x: (0 if "aitherzeal" in x.name else 1, x.priority))
        for s in mm_lanes:
            _push(s, "fusion_multimodal")

    # 1b. Cloud-first mode or explicit fusion-max / deepseek cloud escalation
    if (eff_mode == "cloud-first" or (eff_mode == "fusion" and want_max)) and not want_fast:
        for s in cloud_avail:
            # Preserve requested cloud model if it matches an alias (e.g. deepseek-v4-pro)
            mdl = raw if low in {a.lower() for a in s.aliases} and raw.startswith("deepseek") else s.default_model
            _push(s, "fusion_cloud_primary", mdl)

    # 1c. Fast-tier / compact requests prefer aitherbits4b (aitherbits-4b-v2 / aither-mini) when available
    if want_fast:
        for s in local_avail:
            if s.name in ("aitherbits4b", "bonsai4b"):
                _push(s, "fusion_fast_tier")

    # 1d. Long-context requests prefer >=128k / 1M context lanes first (aitherzeal-35b-dgx, microscheduler, cloud)
    if want_long_ctx:
        for s in sorted(local_avail, key=lambda x: (-x.context_window, x.priority)):
            if s.context_window >= 131072:
                _push(s, "fusion_long_context")

    # 1e. Exact alias match on an available lane
    for s in avail:
        if low == s.default_model.lower() or low in {a.lower() for a in s.aliases}:
            _push(s, "alias_match")

    # 1f. Remaining healthy local lanes ordered by priority (skipping compact 4B lane until after full-size lanes)
    for s in sorted(local_avail, key=lambda x: (1 if x.name in ("aitherbits4b", "bonsai4b") else 0, x.priority)):
        _push(s, "local_failover")

    # 1g. Healthy cloud lanes as last-resort overflow in fusion mode (never in local-only mode)
    if eff_mode != "local":
        for s in sorted(cloud_avail, key=lambda x: x.priority):
            _push(s, "cloud_overflow")

    # Pass 2: if everything was unhealthy/in-cooldown, still include non-cloud fallback so we try once
    if not ordered:
        for s in sorted(eligible, key=lambda x: (1 if x.is_cloud else 0, x.priority)):
            _push(s, "last_resort")

    return ordered


def _estimate_tokens(obj: Any) -> int:
    raw = json.dumps(obj, ensure_ascii=False, default=str) if not isinstance(obj, str) else obj
    return max(1, len(raw) // 4)


def _extract_gemini_parts_text(parts: List[Dict[str, Any]]) -> str:
    chunks: List[str] = []
    for p in parts or []:
        if isinstance(p, dict) and isinstance(p.get("text"), str):
            chunks.append(p["text"])
    return "".join(chunks)


def gemini_to_openai_request(
    body: Dict[str, Any],
    *,
    target_model: str,
    stream: bool = False,
) -> Dict[str, Any]:
    """Translate a Gemini ``generateContent`` JSON body to OpenAI ``/v1/chat/completions``."""
    messages: List[Dict[str, Any]] = []

    sys_inst = body.get("systemInstruction") or body.get("system_instruction")
    if isinstance(sys_inst, dict):
        sys_txt = _extract_gemini_parts_text(sys_inst.get("parts") or [])
        if sys_txt.strip():
            messages.append({"role": "system", "content": sys_txt})
    elif isinstance(sys_inst, str) and sys_inst.strip():
        messages.append({"role": "system", "content": sys_inst})

    call_seq = 0
    call_id_by_name: Dict[str, List[str]] = {}

    for turn in body.get("contents") or []:
        if not isinstance(turn, dict):
            continue
        role_raw = str(turn.get("role") or "user").lower()
        parts = turn.get("parts") or []
        if role_raw in ("model", "assistant"):
            text_chunks: List[str] = []
            tool_calls: List[Dict[str, Any]] = []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if "text" in part and not part.get("thought"):
                    text_chunks.append(str(part.get("text") or ""))
                elif "functionCall" in part and isinstance(part["functionCall"], dict):
                    fc = part["functionCall"]
                    call_seq += 1
                    fname = str(fc.get("name") or "tool")
                    cid = str(fc.get("id") or f"call_{call_seq}")
                    call_id_by_name.setdefault(fname, []).append(cid)
                    tool_calls.append({
                        "id": cid,
                        "type": "function",
                        "function": {
                            "name": fname,
                            "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False),
                        },
                    })
            msg: Dict[str, Any] = {"role": "assistant", "content": "".join(text_chunks) or None}
            if tool_calls:
                msg["tool_calls"] = tool_calls
            elif msg["content"] is None:
                msg["content"] = ""
            messages.append(msg)
        else:
            # user / function turn
            text_chunks = []
            tool_msgs: List[Dict[str, Any]] = []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if "functionResponse" in part and isinstance(part["functionResponse"], dict):
                    fr = part["functionResponse"]
                    fname = str(fr.get("name") or "tool")
                    cid = str(fr.get("id") or "")
                    if not cid and call_id_by_name.get(fname):
                        cid = call_id_by_name[fname].pop(0)
                    if not cid:
                        call_seq += 1
                        cid = f"call_{call_seq}"
                    resp_val = fr.get("response")
                    content_str = (
                        resp_val if isinstance(resp_val, str) else json.dumps(resp_val, ensure_ascii=False)
                    )
                    tool_msgs.append({
                        "role": "tool",
                        "tool_call_id": cid,
                        "name": fname,
                        "content": content_str,
                    })
                elif "text" in part:
                    text_chunks.append(str(part.get("text") or ""))
            for tm in tool_msgs:
                messages.append(tm)
            if text_chunks or not tool_msgs:
                messages.append({"role": "user", "content": "".join(text_chunks)})

    if not messages:
        messages.append({"role": "user", "content": ""})
    else:
        try:
            from adk.llm.base import normalize_system_messages
        except ImportError:
            def normalize_system_messages(msgs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
                out: List[Dict[str, Any]] = []
                started = False
                for m in msgs:
                    if m.get("role") == "system":
                        if started:
                            m = {**m, "role": "user"}
                        elif out:
                            prev = out[-1].get("content", "")
                            cur = m.get("content", "")
                            if isinstance(prev, str) and isinstance(cur, str):
                                sep = "\n\n" if (prev and cur) else ""
                                out[-1] = {**out[-1], "content": f"{prev}{sep}{cur}"}
                                continue
                    else:
                        started = True
                    out.append(m)
                return out
        messages = normalize_system_messages(messages)

    oai: Dict[str, Any] = {
        "model": target_model,
        "messages": messages,
        "stream": bool(stream),
    }

    gen_cfg = body.get("generationConfig") or body.get("generation_config") or {}
    if isinstance(gen_cfg, dict):
        if "temperature" in gen_cfg and gen_cfg["temperature"] is not None:
            oai["temperature"] = float(gen_cfg["temperature"])
        if "topP" in gen_cfg and gen_cfg["topP"] is not None:
            oai["top_p"] = float(gen_cfg["topP"])
        if "maxOutputTokens" in gen_cfg and gen_cfg["maxOutputTokens"] is not None:
            oai["max_tokens"] = max(1, int(gen_cfg["maxOutputTokens"]))
        if gen_cfg.get("stopSequences"):
            oai["stop"] = list(gen_cfg["stopSequences"])

    # Convert Gemini tools -> OpenAI tools
    oai_tools: List[Dict[str, Any]] = []
    for tool_grp in body.get("tools") or []:
        if not isinstance(tool_grp, dict):
            continue
        decls = tool_grp.get("functionDeclarations") or tool_grp.get("function_declarations") or []
        for fn in decls:
            if not isinstance(fn, dict) or not fn.get("name"):
                continue
            params = fn.get("parameters") or fn.get("parametersJsonSchema") or {"type": "object", "properties": {}}
            oai_tools.append({
                "type": "function",
                "function": {
                    "name": str(fn["name"]),
                    "description": str(fn.get("description") or ""),
                    "parameters": _normalize_gemini_schema(params),
                },
            })
    if oai_tools:
        oai["tools"] = oai_tools

    return oai


def _normalize_gemini_schema(schema: Any) -> Any:
    """Lowercase Gemini uppercase JSON-schema types (OBJECT -> object, STRING -> string)."""
    if isinstance(schema, list):
        return [_normalize_gemini_schema(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    out: Dict[str, Any] = {}
    for k, v in schema.items():
        if k == "type" and isinstance(v, str):
            out[k] = v.lower()
        else:
            out[k] = _normalize_gemini_schema(v)
    return out


def openai_to_gemini_response(oai_resp: Dict[str, Any], *, requested_model: str = "") -> Dict[str, Any]:
    """Translate a non-streaming OpenAI chat completion into a Gemini ``GenerateContentResponse``."""
    choices = oai_resp.get("choices") or []
    choice = choices[0] if choices else {}
    msg = choice.get("message") or {}
    text = msg.get("content") or ""
    reasoning = msg.get("reasoning_content") or ""
    tool_calls = msg.get("tool_calls") or []

    parts: List[Dict[str, Any]] = []
    if reasoning and text:
        parts.append({"text": str(reasoning), "thought": True})
    if text:
        parts.append({"text": str(text)})
    elif reasoning and not tool_calls:
        # Thinking model ran out of max_tokens before emitting final content; surface cleanly
        parts.append({"text": str(reasoning)})

    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments")
        if isinstance(raw_args, str):
            try:
                parsed_args = json.loads(raw_args) if raw_args.strip() else {}
            except ValueError:
                parsed_args = {"raw": raw_args}
        elif isinstance(raw_args, dict):
            parsed_args = raw_args
        else:
            parsed_args = {}
        fc_part: Dict[str, Any] = {
            "functionCall": {
                "name": str(fn.get("name") or ""),
                "args": parsed_args,
            }
        }
        if tc.get("id"):
            fc_part["functionCall"]["id"] = str(tc["id"])
        parts.append(fc_part)

    if not parts:
        parts.append({"text": ""})

    finish_raw = str(choice.get("finish_reason") or "stop")
    finish_reason = _GEMINI_FINISH_MAP.get(finish_raw, "STOP")

    usage = oai_resp.get("usage") or {}
    pt = int(usage.get("prompt_tokens") or 0)
    ct = int(usage.get("completion_tokens") or 0)
    tt = int(usage.get("total_tokens") or (pt + ct))

    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": parts},
                "finishReason": finish_reason,
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": pt,
            "candidatesTokenCount": ct,
            "totalTokenCount": tt,
        },
        "modelVersion": str(oai_resp.get("model") or requested_model or "aitherzeal-35b"),
        "responseId": str(oai_resp.get("id") or f"resp_{uuid.uuid4().hex[:12]}"),
    }


def _anthropic_text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(b.get("text") or "") if isinstance(b, dict) and b.get("type") == "text"
            else (b if isinstance(b, str) else "")
            for b in content
        )
    return ""


def anthropic_to_openai_request(
    body: Dict[str, Any],
    *,
    target_model: str,
) -> Dict[str, Any]:
    """Translate an Anthropic ``/v1/messages`` JSON body into OpenAI ``/v1/chat/completions``."""
    messages: List[Dict[str, Any]] = []
    sys_raw = body.get("system")
    sys_txt = _anthropic_text_of(sys_raw)
    if sys_txt.strip():
        messages.append({"role": "system", "content": sys_txt})

    for m in body.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user")
        content = m.get("content")
        if role == "assistant" and isinstance(content, list):
            text_parts: List[str] = []
            tool_calls: List[Dict[str, Any]] = []
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "text":
                    text_parts.append(str(blk.get("text") or ""))
                elif btype == "tool_use":
                    tool_calls.append({
                        "id": str(blk.get("id") or f"toolu_{uuid.uuid4().hex[:10]}"),
                        "type": "function",
                        "function": {
                            "name": str(blk.get("name") or ""),
                            "arguments": json.dumps(blk.get("input") or {}, ensure_ascii=False),
                        },
                    })
            msg: Dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
            if tool_calls:
                msg["tool_calls"] = tool_calls
            elif msg["content"] is None:
                msg["content"] = ""
            messages.append(msg)
        elif role == "user" and isinstance(content, list):
            text_parts = []
            mm_parts: List[Dict[str, Any]] = []
            has_image = False
            tool_results: List[Dict[str, Any]] = []
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "tool_result":
                    raw_c = blk.get("content")
                    c_str = _anthropic_text_of(raw_c) if isinstance(raw_c, list) else (
                        raw_c if isinstance(raw_c, str) else json.dumps(raw_c, ensure_ascii=False)
                    )
                    tool_results.append({
                        "role": "tool",
                        "tool_call_id": str(blk.get("tool_use_id") or ""),
                        "content": c_str,
                    })
                elif btype == "text":
                    txt_val = str(blk.get("text") or "")
                    text_parts.append(txt_val)
                    if txt_val:
                        mm_parts.append({"type": "text", "text": txt_val})
                elif btype == "image":
                    src = blk.get("source") if isinstance(blk.get("source"), dict) else {}
                    stype = str(src.get("type") or "").lower()
                    img_url = ""
                    if stype == "base64" and src.get("data"):
                        media = str(src.get("media_type") or "image/png")
                        img_url = f"data:{media};base64,{src['data']}"
                    elif stype == "url" and src.get("url"):
                        img_url = str(src["url"])
                    if img_url:
                        has_image = True
                        mm_parts.append({"type": "image_url", "image_url": {"url": img_url}})
            for tr in tool_results:
                messages.append(tr)
            if has_image:
                messages.append({"role": "user", "content": mm_parts})
            elif text_parts or not tool_results:
                messages.append({"role": "user", "content": "".join(text_parts)})
        else:
            messages.append({"role": role, "content": _anthropic_text_of(content)})

    oai: Dict[str, Any] = {
        "model": target_model,
        "messages": messages or [{"role": "user", "content": ""}],
        "stream": bool(body.get("stream", False)),
    }
    if body.get("max_tokens") is not None:
        oai["max_tokens"] = max(1, int(body["max_tokens"]))
    if body.get("temperature") is not None:
        oai["temperature"] = float(body["temperature"])
    if body.get("top_p") is not None:
        oai["top_p"] = float(body["top_p"])
    if body.get("stop_sequences"):
        oai["stop"] = list(body["stop_sequences"])

    oai_tools: List[Dict[str, Any]] = []
    for t in body.get("tools") or []:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        oai_tools.append({
            "type": "function",
            "function": {
                "name": str(t["name"]),
                "description": str(t.get("description") or ""),
                "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
            },
        })
    if oai_tools:
        oai["tools"] = oai_tools
    return oai


def openai_to_anthropic_response(oai_resp: Dict[str, Any], *, requested_model: str = "") -> Dict[str, Any]:
    """Translate a non-streaming OpenAI chat completion into an Anthropic ``message`` object."""
    choices = oai_resp.get("choices") or []
    choice = choices[0] if choices else {}
    msg = choice.get("message") or {}
    text = msg.get("content") or ""
    reasoning = msg.get("reasoning_content") or ""
    tool_calls = msg.get("tool_calls") or []

    blocks: List[Dict[str, Any]] = []
    if text:
        blocks.append({"type": "text", "text": str(text)})
    elif reasoning and not tool_calls:
        blocks.append({"type": "text", "text": str(reasoning)})

    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments")
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args) if raw_args.strip() else {}
            except ValueError:
                parsed = {"raw": raw_args}
        elif isinstance(raw_args, dict):
            parsed = raw_args
        else:
            parsed = {}
        blocks.append({
            "type": "tool_use",
            "id": str(tc.get("id") or f"toolu_{uuid.uuid4().hex[:10]}"),
            "name": str(fn.get("name") or ""),
            "input": parsed,
        })

    if not blocks:
        blocks.append({"type": "text", "text": ""})

    finish_raw = str(choice.get("finish_reason") or "stop")
    if tool_calls:
        stop_reason = "tool_use"
    else:
        stop_reason = _ANTHROPIC_STOP_MAP.get(finish_raw, "end_turn")

    usage = oai_resp.get("usage") or {}
    return {
        "id": str(oai_resp.get("id") or f"msg_{uuid.uuid4().hex[:14]}"),
        "type": "message",
        "role": "assistant",
        "model": str(requested_model or oai_resp.get("model") or "aitherzeal-35b"),
        "content": blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        },
    }


def iter_openai_sse_to_gemini_sse(
    lines: Iterator[bytes],
    *,
    requested_model: str,
) -> Iterator[bytes]:
    """Convert upstream OpenAI SSE bytes into Gemini ``?alt=sse`` chunks."""
    pending_calls: Dict[int, Dict[str, str]] = {}
    last_usage: Dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    finish_reason = "STOP"
    emitted_any_text = False

    for raw_line in lines:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if data_str == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
        except ValueError:
            continue

        if isinstance(chunk.get("usage"), dict):
            u = chunk["usage"]
            last_usage = {
                "prompt_tokens": int(u.get("prompt_tokens") or 0),
                "completion_tokens": int(u.get("completion_tokens") or 0),
                "total_tokens": int(u.get("total_tokens") or 0),
            }

        choices = chunk.get("choices") or []
        if not choices:
            continue
        c0 = choices[0]
        delta = c0.get("delta") or {}
        if c0.get("finish_reason"):
            finish_reason = _GEMINI_FINISH_MAP.get(str(c0["finish_reason"]), "STOP")

        parts: List[Dict[str, Any]] = []
        if delta.get("reasoning_content"):
            parts.append({"text": str(delta["reasoning_content"]), "thought": True})
        if delta.get("content"):
            emitted_any_text = True
            parts.append({"text": str(delta["content"])})

        for tc in delta.get("tool_calls") or []:
            idx = int(tc.get("index", 0))
            slot = pending_calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
            if tc.get("id"):
                slot["id"] = str(tc["id"])
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["name"] += str(fn["name"])
            if fn.get("arguments"):
                slot["arguments"] += str(fn["arguments"])

        if parts:
            payload = {
                "candidates": [{"content": {"role": "model", "parts": parts}, "index": 0}],
                "modelVersion": str(chunk.get("model") or requested_model),
            }
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")

    # Emit accumulated tool calls + final finishReason
    final_parts: List[Dict[str, Any]] = []
    for idx in sorted(pending_calls):
        slot = pending_calls[idx]
        try:
            parsed_args = json.loads(slot["arguments"]) if slot["arguments"].strip() else {}
        except ValueError:
            parsed_args = {"raw": slot["arguments"]}
        fc: Dict[str, Any] = {"name": slot["name"], "args": parsed_args}
        if slot["id"]:
            fc["id"] = slot["id"]
        final_parts.append({"functionCall": fc})
    if not final_parts and not emitted_any_text:
        final_parts.append({"text": ""})

    final_payload = {
        "candidates": [
            {
                "content": {"role": "model", "parts": final_parts},
                "finishReason": finish_reason,
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": last_usage["prompt_tokens"],
            "candidatesTokenCount": last_usage["completion_tokens"],
            "totalTokenCount": last_usage["total_tokens"] or (last_usage["prompt_tokens"] + last_usage["completion_tokens"]),
        },
        "modelVersion": requested_model,
    }
    yield f"data: {json.dumps(final_payload, ensure_ascii=False)}\n\n".encode("utf-8")


def iter_openai_sse_to_anthropic_sse(
    lines: Iterator[bytes],
    *,
    requested_model: str,
) -> Iterator[bytes]:
    """Convert upstream OpenAI SSE bytes into Anthropic ``/v1/messages`` SSE events."""
    msg_id = f"msg_{uuid.uuid4().hex[:14]}"

    def _ev(name: str, data: Dict[str, Any]) -> bytes:
        return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")

    yield _ev(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "model": requested_model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        },
    )

    block_idx = 0
    text_open = False
    text_block_idx = -1
    tool_blocks: Dict[int, Dict[str, Any]] = {}
    stop_reason = "end_turn"
    out_tokens = 0

    for raw_line in lines:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if data_str == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
        except ValueError:
            continue
        usage = chunk.get("usage")
        if isinstance(usage, dict) and usage.get("completion_tokens"):
            out_tokens = int(usage["completion_tokens"])
        choices = chunk.get("choices") or []
        if not choices:
            continue
        c0 = choices[0]
        delta = c0.get("delta") or {}
        if c0.get("finish_reason"):
            stop_reason = _ANTHROPIC_STOP_MAP.get(str(c0["finish_reason"]), "end_turn")

        txt = delta.get("content") or ""
        if txt:
            if not text_open:
                text_block_idx = block_idx
                block_idx += 1
                text_open = True
                yield _ev(
                    "content_block_start",
                    {"type": "content_block_start", "index": text_block_idx, "content_block": {"type": "text", "text": ""}},
                )
            yield _ev(
                "content_block_delta",
                {"type": "content_block_delta", "index": text_block_idx, "delta": {"type": "text_delta", "text": str(txt)}},
            )

        for tc in delta.get("tool_calls") or []:
            t_idx = int(tc.get("index", 0))
            if t_idx not in tool_blocks:
                if text_open:
                    yield _ev("content_block_stop", {"type": "content_block_stop", "index": text_block_idx})
                    text_open = False
                b_idx = block_idx
                block_idx += 1
                fn = tc.get("function") or {}
                tid = str(tc.get("id") or f"toolu_{uuid.uuid4().hex[:10]}")
                tname = str(fn.get("name") or "")
                tool_blocks[t_idx] = {"block_index": b_idx, "id": tid, "name": tname}
                yield _ev(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": b_idx,
                        "content_block": {"type": "tool_use", "id": tid, "name": tname, "input": {}},
                    },
                )
            fn = tc.get("function") or {}
            arg_delta = fn.get("arguments") or ""
            if arg_delta:
                yield _ev(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": tool_blocks[t_idx]["block_index"],
                        "delta": {"type": "input_json_delta", "partial_json": str(arg_delta)},
                    },
                )

    if text_open:
        yield _ev("content_block_stop", {"type": "content_block_stop", "index": text_block_idx})
    for tb in tool_blocks.values():
        yield _ev("content_block_stop", {"type": "content_block_stop", "index": tb["block_index"]})
    if tool_blocks:
        stop_reason = "tool_use"

    yield _ev(
        "message_delta",
        {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None}, "usage": {"output_tokens": out_tokens}},
    )
    yield _ev("message_stop", {"type": "message_stop"})


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

_GEMINI_ACTION_RE = re.compile(
    r"^/v1(?:beta)?/models/([^/:]+):(generateContent|streamGenerateContent|countTokens)$"
)
_GEMINI_MODEL_GET_RE = re.compile(r"^/v1(?:beta)?/models/([^/:]+)$")


@dataclass
class BridgeRuntime:
    upstreams: List[UpstreamSpec] = field(default_factory=default_upstreams)
    upstream_timeout_s: float = 180.0
    fusion_mode: str = field(default_factory=lambda: DEFAULT_FUSION_MODE if DEFAULT_FUSION_MODE in VALID_FUSION_MODES else "fusion")
    #: Fairy approval gate before any ``spec.is_cloud`` lane is invoked.
    #: ``None`` (default) enables the gate in live serving (``transport is None``)
    #: whenever ``AITHER_LOCAL_BRIDGE_FAIRY_GATE`` / ``AITHER_FUSION_FAIRY_GATE`` is not ``0``.
    fairy_gate_enabled: Optional[bool] = None
    fairy_gate_timeout_s: float = field(
        default_factory=lambda: float(os.environ.get("AITHER_LOCAL_BRIDGE_FAIRY_TIMEOUT_S", "45") or "45")
    )
    #: Injectable gate callback for unit tests: ``(spec, requested_model, target_model, route_reason) -> (approved, card_id, decision)``.
    fairy_gate_fn: Optional[Callable[[UpstreamSpec, str, str, str], Tuple[bool, str, str]]] = None
    _health_cache: Dict[str, bool] = field(default_factory=dict)
    _health_ts: float = 0.0
    _cooldown_until: Dict[str, float] = field(default_factory=dict)
    _cooldown_reason: Dict[str, str] = field(default_factory=dict)
    _stats: Dict[str, Any] = field(
        default_factory=lambda: {
            "requests_total": 0,
            "local_requests": 0,
            "cloud_requests": 0,
            "failover_count": 0,
            "cloud_blocked_local_first": 0,
            "fairy_approved": 0,
            "fairy_denied": 0,
            "last_route": None,
            "recent_failovers": [],
        }
    )
    _lock: threading.Lock = field(default_factory=threading.Lock)
    # Injectable HTTP caller for unit tests: (spec, path, payload, stream) -> (status, headers, body_or_iter)
    transport: Optional[Callable[[UpstreamSpec, str, Optional[Dict[str, Any]], bool], Tuple[int, Dict[str, str], Any]]] = None

    def _fairy_gate_active(self) -> bool:
        if self.fairy_gate_enabled is not None:
            return bool(self.fairy_gate_enabled)
        if self.fairy_gate_fn is not None:
            return True
        if self.transport is not None:
            return False
        env_specific = (os.environ.get("AITHER_LOCAL_BRIDGE_FAIRY_GATE") or "").strip().lower()
        if env_specific in ("0", "false", "no", "off"):
            return False
        env_global = (os.environ.get("AITHER_FUSION_FAIRY_GATE") or "").strip().lower()
        if env_global in ("0", "false", "no", "off"):
            return False
        return True

    def _check_cloud_fairy_gate(
        self,
        *,
        spec: UpstreamSpec,
        requested_model: str,
        target_model: str,
        route_reason: str,
        escalation_approved: bool = False,
        escalation_card_id: str = "",
        caller_id: str = "",
    ) -> Tuple[bool, str, str]:
        if escalation_approved:
            return True, escalation_card_id, "header_approved"
        if escalation_card_id:
            try:
                from adk.fusion_gate import APPROVAL_KEYS, check_fairy_card

                st, key, _ = check_fairy_card(escalation_card_id)
                if st == "answered" and key in APPROVAL_KEYS:
                    return True, escalation_card_id, key
            except Exception:  # noqa: BLE001
                pass
        if self.fairy_gate_fn is not None:
            approved, cid, dec = self.fairy_gate_fn(spec, requested_model, target_model, route_reason)
            with self._lock:
                if approved:
                    self._stats["fairy_approved"] += 1
                else:
                    self._stats["fairy_denied"] += 1
                    self._stats["cloud_blocked_local_first"] += 1
            return bool(approved), str(cid or ""), str(dec or ("approve_once" if approved else "stay_local"))
        try:
            from adk.fusion_gate import request_fairy_escalation

            verdict = request_fairy_escalation(
                target=f"{spec.name}:{target_model}",
                lane="local_bridge",
                reason=f"Bridge route '{route_reason}' requested non-local cloud lane '{spec.name}' for model '{requested_model}'.",
                task_summary=f"requested_model={requested_model} caller={caller_id or 'local-bridge'}",
                local_model="aitherzeal-35b",
                scope_key=f"bridge:{caller_id or 'default'}",
                wait=True,
                timeout_s=self.fairy_gate_timeout_s,
                allow_antigravity=False,
                allow_task_grant=True,
                agent="aither-local-bridge",
            )
            with self._lock:
                if verdict.approved:
                    self._stats["fairy_approved"] += 1
                else:
                    self._stats["fairy_denied"] += 1
                    self._stats["cloud_blocked_local_first"] += 1
            return verdict.approved, verdict.card_id, verdict.decision
        except Exception as exc:  # noqa: BLE001
            logger.warning("[fusion] fairy gate unavailable (%s); failing closed to local ($0)", exc)
            with self._lock:
                self._stats["fairy_denied"] += 1
                self._stats["cloud_blocked_local_first"] += 1
            return False, "", "stay_local"

    def set_fusion_mode(self, mode: str) -> str:
        clean = (mode or "").strip().lower()
        if clean not in VALID_FUSION_MODES:
            raise ValueError(f"mode must be one of {VALID_FUSION_MODES}, got {mode!r}")
        with self._lock:
            self.fusion_mode = clean
        return clean

    def clear_cooldowns(self) -> None:
        with self._lock:
            self._cooldown_until.clear()
            self._cooldown_reason.clear()

    def mark_cooldown(self, lane_name: str, cooldown_s: float, reason: str) -> None:
        if cooldown_s <= 0:
            return
        until = time.monotonic() + float(cooldown_s)
        with self._lock:
            self._cooldown_until[lane_name] = max(self._cooldown_until.get(lane_name, 0.0), until)
            self._cooldown_reason[lane_name] = reason

    def active_cooldowns(self) -> Dict[str, Dict[str, Any]]:
        now = time.monotonic()
        out: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            expired = [k for k, v in self._cooldown_until.items() if v <= now]
            for k in expired:
                self._cooldown_until.pop(k, None)
                self._cooldown_reason.pop(k, None)
            for k, until in self._cooldown_until.items():
                out[k] = {
                    "remaining_s": round(max(0.0, until - now), 1),
                    "reason": self._cooldown_reason.get(k, "cooldown"),
                }
        return out

    def fusion_status(self) -> Dict[str, Any]:
        cds = self.active_cooldowns()
        with self._lock:
            total = int(self._stats["requests_total"])
            local_n = int(self._stats["local_requests"])
            cloud_n = int(self._stats["cloud_requests"])
            return {
                "mode": self.fusion_mode,
                "fairy_gate_enabled": self._fairy_gate_active(),
                "requests_total": total,
                "local_requests": local_n,
                "cloud_requests": cloud_n,
                "local_pct": round((local_n / total) * 100.0, 1) if total else 100.0,
                "failover_count": int(self._stats["failover_count"]),
                "cloud_blocked_local_first": int(self._stats.get("cloud_blocked_local_first", 0)),
                "fairy_approved": int(self._stats.get("fairy_approved", 0)),
                "fairy_denied": int(self._stats.get("fairy_denied", 0)),
                "active_cooldowns": cds,
                "last_route": self._stats["last_route"],
                "recent_failovers": list(self._stats["recent_failovers"][-10:]),
            }

    def record_route(
        self,
        *,
        requested_model: str,
        served_spec: UpstreamSpec,
        served_model: str,
        route_reason: str,
        failover_from: str = "",
        failover_reason: str = "",
    ) -> None:
        with self._lock:
            self._stats["requests_total"] += 1
            if served_spec.is_cloud:
                self._stats["cloud_requests"] += 1
            else:
                self._stats["local_requests"] += 1
            entry = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "requested_model": requested_model,
                "lane": served_spec.name,
                "model": served_model,
                "is_cloud": served_spec.is_cloud,
                "reason": route_reason,
            }
            if failover_from:
                self._stats["failover_count"] += 1
                entry["failover_from"] = failover_from
                entry["failover_reason"] = failover_reason
                self._stats["recent_failovers"].append(entry)
                if len(self._stats["recent_failovers"]) > 25:
                    self._stats["recent_failovers"] = self._stats["recent_failovers"][-25:]
            self._stats["last_route"] = entry

    def call_with_failover(
        self,
        requested_model: str,
        build_payload: Callable[[UpstreamSpec, str], Dict[str, Any]],
        *,
        stream: bool = False,
        has_media: bool = False,
        est_tokens: int = 0,
        escalation_approved: bool = False,
        escalation_card_id: str = "",
        caller_id: str = "",
    ) -> Tuple[int, Dict[str, str], Any, Dict[str, str]]:
        """Execute a request down the Fusion failover chain with zero client error on transient/quota faults."""
        if not self._health_cache and self.transport is None:
            self.refresh_health(force=True)
        with self._lock:
            mode = self.fusion_mode
            health = dict(self._health_cache) if self._health_cache else None
            cds = dict(self._cooldown_until)
        candidates = resolve_candidates(
            requested_model,
            self.upstreams,
            health,
            mode=mode,
            cooldowns=cds,
            has_media=has_media,
            est_tokens=est_tokens,
        )
        if not candidates:
            return 503, {}, b"No configured inference upstreams", {"X-Aither-Fusion-Mode": mode}

        first_lane = candidates[0][0].name
        last_status = 503
        last_err: Any = b"All inference lanes unavailable"
        failover_reason = ""
        tried_failed: List[str] = []
        fairy_gate_on = self._fairy_gate_active()

        for idx, (spec, target_model, route_reason) in enumerate(candidates):
            if spec.is_cloud and fairy_gate_on:
                approved, cid, dec = self._check_cloud_fairy_gate(
                    spec=spec,
                    requested_model=requested_model,
                    target_model=target_model,
                    route_reason=route_reason,
                    escalation_approved=escalation_approved,
                    escalation_card_id=escalation_card_id,
                    caller_id=caller_id,
                )
                if not approved:
                    tried_failed.append(f"{spec.name}:fairy_{dec}")
                    failover_reason = f"fairy_{dec}"
                    last_status = 402
                    last_err = json.dumps({
                        "error": "fairy_approval_required",
                        "lane": spec.name,
                        "model": target_model,
                        "decision": dec,
                        "card_id": cid,
                        "hint": "Non-local cloud lane paused pending Fairy approval; staying local ($0).",
                    }).encode("utf-8")
                    if idx + 1 < len(candidates):
                        logger.info("[fusion] cloud lane %s held by Fairy gate (%s); continuing down local chain", spec.name, dec)
                        continue
                    break

            payload = build_payload(spec, target_model)
            try:
                status, resp_hdrs, resp_data = self.call_upstream(
                    spec, "/v1/chat/completions", payload, stream=stream
                )
            except Exception as exc:  # noqa: BLE001
                err_s = f"Upstream '{spec.name}' unreachable: {exc}"
                should_fo, cd_s, tag = classify_failover(0, err_s, is_cloud=spec.is_cloud)
                self.mark_cooldown(spec.name, cd_s, tag)
                tried_failed.append(f"{spec.name}:{tag}")
                failover_reason = tag
                last_status = 503
                last_err = err_s.encode("utf-8")
                if should_fo and idx + 1 < len(candidates):
                    logger.warning("[fusion] %s failed (%s); failing over -> %s", spec.name, tag, candidates[idx + 1][0].name)
                    continue
                break

            if status == 200:
                _preset = _virtual_fusion_preset(requested_model) or mode
                meta_headers: Dict[str, str] = {
                    "X-Aither-Lane": spec.name,
                    "X-Aither-Model": target_model,
                    "X-Aither-Fusion-Mode": mode,
                    "X-Aither-Preset": _preset,
                    "X-Aither-Is-Local": "1" if not spec.is_cloud else "0",
                }
                fo_from = first_lane if tried_failed else ""
                if fo_from:
                    meta_headers["X-Aither-Failover"] = f"{fo_from}->{spec.name} ({failover_reason})"
                self.record_route(
                    requested_model=requested_model,
                    served_spec=spec,
                    served_model=target_model,
                    route_reason=route_reason,
                    failover_from=fo_from,
                    failover_reason=failover_reason,
                )
                return 200, resp_hdrs, resp_data, meta_headers

            err_txt = (
                resp_data.decode("utf-8", errors="replace")
                if isinstance(resp_data, (bytes, bytearray))
                else str(resp_data)
            )
            should_fo, cd_s, tag = classify_failover(status, err_txt, is_cloud=spec.is_cloud)
            last_status = status
            last_err = err_txt.encode("utf-8")
            if should_fo and idx + 1 < len(candidates):
                self.mark_cooldown(spec.name, cd_s, tag)
                tried_failed.append(f"{spec.name}:{tag}")
                failover_reason = tag
                logger.warning("[fusion] %s HTTP %s (%s); failing over -> %s", spec.name, status, tag, candidates[idx + 1][0].name)
                continue
            break

        return last_status, {}, last_err, {
            "X-Aither-Fusion-Mode": mode,
            "X-Aither-Failover-Tried": ",".join(tried_failed),
        }

    def refresh_health(self, *, force: bool = False) -> List[Dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            if not force and self._health_cache and (now - self._health_ts) < 10.0:
                return [
                    {"name": s.name, "base_url": s.base_url, "healthy": self._health_cache.get(s.name, False), "default_model": s.default_model, "is_cloud": s.is_cloud}
                    for s in self.upstreams
                ]
        results = [probe_upstream(s) for s in self.upstreams]
        with self._lock:
            self._health_cache = {r["name"]: bool(r["healthy"]) for r in results}
            self._health_ts = time.monotonic()
        return results

    def call_upstream(
        self,
        spec: UpstreamSpec,
        path: str,
        payload: Optional[Dict[str, Any]],
        *,
        stream: bool = False,
    ) -> Tuple[int, Dict[str, str], Any]:
        if self.transport is not None:
            return self.transport(spec, path, payload, stream)

        parsed = urllib.parse.urlparse(spec.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        full_path = (parsed.path.rstrip("/") + path) if parsed.path else path

        if parsed.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host, port, timeout=self.upstream_timeout_s, context=_ssl_context(spec.base_url, spec.verify_tls)
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=self.upstream_timeout_s)

        headers = {"Accept": "text/event-stream" if stream else "application/json"}
        if spec.extra_headers:
            headers.update(spec.extra_headers)
        if spec.api_key:
            headers["Authorization"] = f"Bearer {spec.api_key}"
        body_bytes: Optional[bytes] = None
        method = "GET" if payload is None else "POST"
        if payload is not None:
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(body_bytes))

        conn.request(method, full_path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        if stream and resp.status == 200:
            def _line_iter() -> Iterator[bytes]:
                try:
                    while True:
                        line = resp.readline()
                        if not line:
                            break
                        yield line
                finally:
                    conn.close()

            return resp.status, resp_headers, _line_iter()
        raw = resp.read()
        conn.close()
        return resp.status, resp_headers, raw


def make_handler(runtime: BridgeRuntime) -> type[BaseHTTPRequestHandler]:
    class LocalBridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug(fmt, *args)

        def _send_json(self, status: int, obj: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra_headers or {}).items():
                if v:
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                doc = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                return {}
            return doc if isinstance(doc, dict) else {}

        def _stream_bytes(
            self,
            chunks: Iterator[bytes],
            content_type: str = "text/event-stream; charset=utf-8",
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            for k, v in (extra_headers or {}).items():
                if v:
                    self.send_header(k, v)
            self.end_headers()
            for chunk in chunks:
                if not chunk:
                    continue
                self.wfile.write(chunk)
                self.wfile.flush()
            self.close_connection = True

        @staticmethod
        def _norm_path(raw_path: str) -> str:
            if raw_path.startswith("/v1/v1/"):
                return raw_path[3:]
            return raw_path

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = self._norm_path(parsed.path)

            if path == "/__local_bridge_health":
                body = HEALTH_MARKER.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/fusion/status":
                self._send_json(200, runtime.fusion_status())
                return

            if path in ("/health", "/"):
                probed = runtime.refresh_health(force=(path == "/health"))
                spec, model = resolve_target("default", runtime.upstreams, runtime._health_cache)
                self._send_json(
                    200,
                    {
                        "ok": any(p["healthy"] for p in probed) or runtime.transport is not None,
                        "service": HEALTH_MARKER,
                        "default_lane": spec.name,
                        "default_model": model,
                        "protocols": ["gemini-v1beta", "anthropic-v1", "openai-v1"],
                        "fusion": runtime.fusion_status(),
                        "upstreams": probed,
                    },
                )
                return

            if path in ("/v1/models", "/models"):
                probed = runtime.refresh_health(force=False)
                seen: set[str] = set()
                rows: List[Dict[str, Any]] = []
                for virtual_id in (
                    "aither-fusion",
                    "aither-fusion-balanced",
                    "aither-fusion-standard",
                    "aither-fusion-sovereign",
                    "aither-fusion-max",
                    "aither-fusion-fast",
                ):
                    seen.add(virtual_id)
                    rows.append({"id": virtual_id, "object": "model", "owned_by": "aither-fusion"})
                for p in probed:
                    if not p["healthy"] and runtime.transport is None:
                        continue
                    for mid in (p.get("models") or [p["default_model"]]):
                        if mid and mid not in seen:
                            seen.add(mid)
                            rows.append({"id": mid, "object": "model", "owned_by": f"aither-local:{p['name']}"})
                if len(rows) <= 6:
                    for s in runtime.upstreams:
                        if s.default_model not in seen:
                            seen.add(s.default_model)
                            rows.append({"id": s.default_model, "object": "model", "owned_by": f"aither-local:{s.name}"})
                self._send_json(200, {"object": "list", "data": rows})
                return

            if path in ("/v1beta/models", "/v1/models/gemini"):
                models = []
                for mname in (
                    "aither-fusion",
                    "aither-fusion-balanced",
                    "aither-fusion-standard",
                    "aither-fusion-sovereign",
                    "aither-fusion-max",
                    "aither-fusion-fast",
                    "aitherzeal-35b",
                    "aitherbits-4b-v2",
                    "aither-mini",
                    "gemini-2.5-pro",
                    "gemini-2.5-flash",
                    "gemini-4-neon",
                ):
                    models.append({
                        "name": f"models/{mname}",
                        "displayName": f"{mname} (Aither Fusion Bridge)",
                        "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
                        "inputTokenLimit": 131072,
                        "outputTokenLimit": 8192,
                    })
                self._send_json(200, {"models": models})
                return

            gm = _GEMINI_MODEL_GET_RE.match(path)
            if gm:
                mname = gm.group(1)
                self._send_json(
                    200,
                    {
                        "name": f"models/{mname}",
                        "displayName": f"{mname} (Aither Fusion Bridge)",
                        "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
                        "inputTokenLimit": 131072,
                        "outputTokenLimit": 8192,
                    },
                )
                return

            self._send_json(404, {"error": f"Unknown route: {path}"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = self._norm_path(parsed.path)
            qs = urllib.parse.parse_qs(parsed.query)
            body = self._read_json()

            if path == "/fusion/mode":
                if body.get("clear_cooldowns"):
                    runtime.clear_cooldowns()
                if "fairy_gate_enabled" in body:
                    runtime.fairy_gate_enabled = bool(body["fairy_gate_enabled"])
                if body.get("mode"):
                    try:
                        runtime.set_fusion_mode(str(body["mode"]))
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                self._send_json(200, {"ok": True, **runtime.fusion_status()})
                return

            esc_approved_hdr = (self.headers.get("X-Aither-Escalation-Approved") or "").strip().lower() in (
                "1", "true", "yes", "approved"
            )
            esc_card_hdr = (self.headers.get("X-Aither-Escalation-Card") or "").strip()
            caller_hdr = (self.headers.get("X-Aither-Caller") or self.headers.get("User-Agent") or "").strip()[:64]

            # 1. Gemini v1beta protocol (agy CLI / Gemini CLI / Antigravity genai gateway)
            gm = _GEMINI_ACTION_RE.match(path)
            if gm:
                req_model, action = gm.group(1), gm.group(2)
                if action == "countTokens":
                    self._send_json(200, {"totalTokens": _estimate_tokens(body)})
                    return
                want_stream = action == "streamGenerateContent"
                alt_sse = (qs.get("alt") or [""])[0].lower() == "sse"
                use_stream = want_stream and alt_sse
                status, _hdrs, resp_data, meta_hdrs = runtime.call_with_failover(
                    req_model,
                    lambda _spec, mdl: gemini_to_openai_request(body, target_model=mdl, stream=use_stream),
                    stream=use_stream,
                    has_media=_payload_has_media(body),
                    est_tokens=_estimate_tokens(body),
                    escalation_approved=esc_approved_hdr,
                    escalation_card_id=esc_card_hdr,
                    caller_id=caller_hdr,
                )

                if status != 200:
                    err_txt = resp_data.decode("utf-8", errors="replace") if isinstance(resp_data, (bytes, bytearray)) else str(resp_data)
                    self._send_json(status, {"error": {"code": status, "message": err_txt[:600], "status": "UNAVAILABLE" if status == 503 else "INTERNAL"}}, extra_headers=meta_hdrs)
                    return

                if use_stream:
                    self._stream_bytes(iter_openai_sse_to_gemini_sse(resp_data, requested_model=req_model), extra_headers=meta_hdrs)
                    return

                oai_doc = json.loads(resp_data.decode("utf-8", errors="replace")) if isinstance(resp_data, (bytes, bytearray)) else resp_data
                gem_doc = openai_to_gemini_response(oai_doc, requested_model=req_model)
                self._send_json(200, [gem_doc] if want_stream else gem_doc, extra_headers=meta_hdrs)
                return

            # 2. Anthropic /v1/messages protocol (awsh claude harness / bonsai2 expeditions)
            if path in ("/v1/messages/count_tokens", "/anthropic/v1/messages/count_tokens"):
                self._send_json(200, {"input_tokens": _estimate_tokens(body)})
                return

            if path in ("/v1/messages", "/anthropic/v1/messages"):
                req_model = str(body.get("model") or "aither-fusion")
                want_stream = bool(body.get("stream", False))
                status, _hdrs, resp_data, meta_hdrs = runtime.call_with_failover(
                    req_model,
                    lambda _spec, mdl: anthropic_to_openai_request(body, target_model=mdl),
                    stream=want_stream,
                    has_media=_payload_has_media(body),
                    est_tokens=_estimate_tokens(body),
                    escalation_approved=esc_approved_hdr,
                    escalation_card_id=esc_card_hdr,
                    caller_id=caller_hdr,
                )

                if status != 200:
                    err_txt = resp_data.decode("utf-8", errors="replace") if isinstance(resp_data, (bytes, bytearray)) else str(resp_data)
                    self._send_json(status, {"type": "error", "error": {"type": "api_error", "message": err_txt[:600]}}, extra_headers=meta_hdrs)
                    return

                if want_stream:
                    self._stream_bytes(iter_openai_sse_to_anthropic_sse(resp_data, requested_model=req_model), extra_headers=meta_hdrs)
                    return

                oai_doc = json.loads(resp_data.decode("utf-8", errors="replace")) if isinstance(resp_data, (bytes, bytearray)) else resp_data
                self._send_json(200, openai_to_anthropic_response(oai_doc, requested_model=req_model), extra_headers=meta_hdrs)
                return

            # 3. OpenAI /v1/chat/completions passthrough (Antigravity AGY_LLM_GATEWAY / SDK / awdk)
            if path in ("/v1/chat/completions", "/chat/completions"):
                req_model = str(body.get("model") or "aither-fusion")
                want_stream = bool(body.get("stream", False))

                def _build_oai(spec: UpstreamSpec, mdl: str) -> Dict[str, Any]:
                    fwd = dict(body)
                    fwd["model"] = mdl
                    preset_id = _virtual_fusion_preset(req_model)
                    raw_meta = fwd.get("metadata") if isinstance(fwd.get("metadata"), dict) else {}
                    is_local_req = (
                        preset_id == "sovereign"
                        or runtime.fusion_mode == "local"
                        or bool(raw_meta.get("local_only"))
                        or raw_meta.get("allow_cloud") is False
                    )
                    no_4b = _is_heavy_or_fusion_no_4b(req_model, preset_id == "fast")
                    if spec.name == "microscheduler" or is_local_req or preset_id or no_4b:
                        meta = dict(raw_meta)
                        if preset_id:
                            meta.setdefault("fusion_preset", preset_id)
                        if is_local_req:
                            meta["local_only"] = True
                            meta["allow_cloud"] = False
                        if no_4b:
                            meta["no_4b_downgrade"] = True
                        if meta:
                            fwd["metadata"] = meta
                    return fwd

                status, _hdrs, resp_data, meta_hdrs = runtime.call_with_failover(
                    req_model,
                    _build_oai,
                    stream=want_stream,
                    has_media=_payload_has_media(body),
                    est_tokens=_estimate_tokens(body),
                    escalation_approved=esc_approved_hdr,
                    escalation_card_id=esc_card_hdr,
                    caller_id=caller_hdr,
                )

                if status != 200:
                    err_txt = resp_data.decode("utf-8", errors="replace") if isinstance(resp_data, (bytes, bytearray)) else str(resp_data)
                    self._send_json(status, {"error": {"message": err_txt[:600], "type": "upstream_error"}}, extra_headers=meta_hdrs)
                    return

                if want_stream:
                    self._stream_bytes(resp_data, extra_headers=meta_hdrs)
                    return

                raw = resp_data if isinstance(resp_data, (bytes, bytearray)) else json.dumps(resp_data).encode("utf-8")
                try:
                    doc = json.loads(raw.decode("utf-8"))
                    if isinstance(doc, dict):
                        doc["aither_route"] = {
                            "requested": req_model,
                            "served_by": meta_hdrs.get("X-Aither-Model", ""),
                            "preset": meta_hdrs.get("X-Aither-Preset", "") or _virtual_fusion_preset(req_model) or runtime.fusion_mode,
                            "is_local": meta_hdrs.get("X-Aither-Is-Local", "1") == "1",
                        }
                        raw = json.dumps(doc).encode("utf-8")
                except Exception:
                    pass
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in meta_hdrs.items():
                    if v:
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)
                return

            self._send_json(404, {"error": f"Unknown route: {path}"})

    return LocalBridgeHandler


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    runtime: Optional[BridgeRuntime] = None,
) -> ThreadingHTTPServer:
    rt = runtime or BridgeRuntime()
    server = ThreadingHTTPServer((host, port), make_handler(rt))
    server.daemon_threads = True
    return server


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="adk-local-bridge", description="AitherOS local multi-protocol LLM bridge")
    sub = parser.add_subparsers(dest="cmd")

    sv = sub.add_parser("serve", help="Run the local Gemini/Anthropic/OpenAI bridge")
    sv.add_argument("--host", default=DEFAULT_HOST)
    sv.add_argument("--port", type=int, default=DEFAULT_PORT)
    sv.add_argument("--mode", default="", choices=("", *VALID_FUSION_MODES), help="Routing mode: fusion (default), local, or cloud-first")
    sv.add_argument("--upstream", default="", help="Override single OpenAI-compatible upstream URL")
    sv.add_argument("--model", default="", help="Override default upstream model id")

    st = sub.add_parser("status", help="Probe the running local bridge and its upstreams")
    st.add_argument("--url", default=f"http://{DEFAULT_HOST}:{DEFAULT_PORT}")

    args = parser.parse_args(argv)
    if args.cmd == "status":
        url = args.url.rstrip("/") + "/health"
        try:
            with urllib.request.urlopen(url, timeout=3.0) as r:
                print(r.read().decode("utf-8", errors="replace"))
            return 0
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "url": url, "error": str(exc)}))
            return 1

    if args.cmd == "serve" or not args.cmd:
        host = getattr(args, "host", DEFAULT_HOST)
        port = getattr(args, "port", DEFAULT_PORT)
        if getattr(args, "upstream", ""):
            os.environ["AITHER_LOCAL_BRIDGE_UPSTREAM"] = args.upstream
        if getattr(args, "model", ""):
            os.environ["AITHER_LOCAL_BRIDGE_MODEL"] = args.model
        if getattr(args, "mode", ""):
            os.environ["AITHER_LOCAL_BRIDGE_MODE"] = args.mode
        rt = BridgeRuntime()
        if getattr(args, "mode", ""):
            rt.set_fusion_mode(args.mode)
        srv = create_server(host, port, runtime=rt)
        threading.Thread(target=lambda: rt.refresh_health(force=True), daemon=True).start()
        print(
            f"[aither-local-bridge] listening on http://{host}:{port} "
            f"(mode={rt.fusion_mode}, protocols: gemini-v1beta, anthropic-v1, openai-v1)",
            flush=True,
        )
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
