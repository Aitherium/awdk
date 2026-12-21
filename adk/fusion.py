"""Native AitherOS 5-Agent Cross-Family Fusion Center (``adk.fusion``).

Orchestrates the full AitherOS specialist team over a pluggable ``ExecutionTarget``
(local host workspace OR isolated container sandbox via Harbor / ``awrun`` / MCP):

  1. **Lyra**     (``fast_model``, e.g. ``aitherzeal-35b`` @ $0)   — bounded recon & ``NOTES.md``
  2. **Atlas**    (``architect_model``, e.g. ``bonsai2.5-27b-5090`` @ $0) — cross-family spec & edge cases
  3. **Demiurge** (``builder_model``, e.g. ``deepseek-flash``)     — high-velocity build + test loops
  4. **Ignis**    (``verifier_model``, e.g. ``deepseek-flash``)    — LIVE target-executing adversarial red-team
  5. **Aither**   (``closer_model``, e.g. ``deepseek-flash`` / Tier-2) — closes every failure Ignis reproduces

Every specialist runs on ``AitherAgent(..., sandbox_only=True)`` bound strictly to
``target`` — zero host workstation tool leakage, concurrency-safe local ``no_think``,
non-streaming local token metering, and automatic ``podman-compose`` banner stripping.
"""

from __future__ import annotations

import asyncio
import base64
import inspect as _inspect
import ipaddress
import json
import logging
import os
import re
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional, Protocol, Tuple

import httpx

from adk.fusion_gates import (
    QA_ANSWER_PATH,
    QA_TAG,
    build_frontier_diff_audit_prompts,
    build_ignis_prompt,
    compute_ignis_round_budget,
    detect_partial_verifier_signals,
    detect_task_mode,
    exec_on_target,
    extract_adversarial_edge_signals,
    extract_spec_contract_symbols,
    find_prior_session_failures,
    format_adversarial_edge_checklist,
    format_failing_test_handoff,
    model_sampling_params,
    parse_frontier_diff_audit,
    probe_contract_symbols_in_workspace,
    probe_repo_profile,
    strip_compose_banners,
    validate_go_race_tests,
    validate_ignis_traceability,
    validate_native_tests_first,
    validate_schema_contract_tests,
    wrap_final_answer,
)

logger = logging.getLogger(__name__)

_COMPOSE_BANNER_RE = re.compile(
    r"^(?:>>>>\s+Executing external compose provider.*|podman-compose version.*|\['podman'.*\]|Executing external compose provider.*)\s*$",
    re.MULTILINE,
)
_THINK_RE = re.compile(r"<think>.*?(?:</think>|$)", re.DOTALL | re.IGNORECASE)
_INTAKE_ROLE_TOKEN_RE = re.compile(r"(?i)\[(/?(?:SYSTEM|INST|CONTEXT|USER|ASSISTANT))\]")
_TOOL_CALL_MARKUP_RE = re.compile(
    r"<tool_call>.*?(?:</tool_call>|$)|<function=[^>]+>.*?(?:</function>|$)",
    re.DOTALL | re.IGNORECASE,
)

# Lightweight per-1M token USD rates (mirroring coding_agent_index/pricing.py) so
# standalone awdk FusionCenter enforces max_trial_cost_usd with zero bench imports.
_STANDALONE_RATES: Tuple[Tuple[str, Tuple[float, float, float, bool]], ...] = (
    ("bonsai", (0.0, 0.0, 0.0, True)),
    ("aitherzeal", (0.0, 0.0, 0.0, True)),
    ("aither-zeal", (0.0, 0.0, 0.0, True)),
    ("aither-orchestrator", (0.0, 0.0, 0.0, True)),
    ("aither-bonsai", (0.0, 0.0, 0.0, True)),
    ("aither-tiny", (0.0, 0.0, 0.0, True)),
    ("aither-fast", (0.0, 0.0, 0.0, True)),
    ("qwen4-35b", (0.0, 0.0, 0.0, True)),
    ("gemma4", (0.0, 0.0, 0.0, True)),
    ("inkling", (0.0, 0.0, 0.0, True)),
    ("-pool", (0.0, 0.0, 0.0, True)),
    ("-5090", (0.0, 0.0, 0.0, True)),
    ("-dgx", (0.0, 0.0, 0.0, True)),
    ("-local", (0.0, 0.0, 0.0, True)),
    ("deepseek-v4.1-flash", (0.05, 0.005, 0.48, False)),
    ("deepseek-v4-flash", (0.09, 0.009, 0.18, False)),
    ("deepseek-flash", (0.09, 0.009, 0.18, False)),
    ("deepseek-v4-pro", (0.68, 0.14, 1.56, False)),
    ("deepseek-reasoner", (0.28, 0.028, 0.42, False)),
    ("deepseek-chat", (0.28, 0.028, 0.42, False)),
    ("gemini-4-neon", (3.00, 0.15, 15.0, False)),
    ("gemini-neon", (3.00, 0.15, 15.0, False)),
    ("gemini-4-hydrogen", (1.50, 0.15, 7.50, False)),
    ("gemini-4-flash", (0.30, 0.03, 2.50, False)),
    ("claude-opus-5.5", (4.0, 0.40, 20.0, False)),
    ("claude-opus-5-5", (4.0, 0.40, 20.0, False)),
    ("claude-sonnet", (3.0, 0.30, 15.0, False)),
    ("gpt-6", (2.00, 0.20, 10.0, False)),
)

_TOOL_FAILURE_SIGNALS = (
    '{"error"',
    '"exit_code": 1',
    '"exit_code": 2',
    '"exit_code": -1',
    "traceback (most recent call last)",
    "assertionerror",
    "syntaxerror",
    "importerror",
    "modulenotfounderror",
    "typeerror:",
    "valueerror:",
    "indentationerror",
    "nameerror:",
    "attributeerror:",
    "panic:",
    "--- fail:",
    "failed (",
    " failed,",
    "build failed",
    "compilation failed",
)


def _estimate_usd(model: str, in_t: int, cache_t: int, out_t: int) -> float:
    norm = (model or "").strip().lower()
    short = norm.split("/", 1)[-1]
    for needle, (inp, cinp, outp, is_loc) in _STANDALONE_RATES:
        if needle in short or needle in norm:
            if is_loc:
                return 0.0
            uncached = max(0, int(in_t) - int(cache_t))
            cached = max(0, int(cache_t))
            return round(((uncached * inp) + (cached * cinp) + (max(0, int(out_t)) * outp)) / 1_000_000.0, 6)
    return 0.0


def _strip_thinking(text: str) -> str:
    return _THINK_RE.sub("", text or "").strip()


def _extract_agent_reply(resp: Any) -> str:
    """Extract visible text from an ``AitherAgent.chat()`` response cleanly.

    Never falls back to ``str(resp)`` on dataclass/object responses with empty
    ``content=''``, which previously leaked ``"AgentResponse(content='', ...)"``
    into Ignis/Demiurge replies and broke verdict parsing.
    """
    if resp is None:
        return ""
    if isinstance(resp, str):
        return _strip_thinking(resp)
    if hasattr(resp, "content"):
        raw = getattr(resp, "content", "")
        if isinstance(raw, str):
            return _strip_thinking(raw)
        if raw is None:
            return ""
        return _strip_thinking(str(raw))
    return _strip_thinking(str(resp))


def _sanitize_role_tokens(text: str) -> str:
    if not text:
        return ""
    return _INTAKE_ROLE_TOKEN_RE.sub(r"(\1)", str(text))


def _strip_tool_markup(text: str) -> str:
    return _TOOL_CALL_MARKUP_RE.sub("", _strip_thinking(text)).strip()


def _normalize_v1_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if u.endswith("/v1") or u.endswith("/openai"):
        return u
    return u + "/v1"


def _default_architect_base_url() -> str:
    for env_name in ("AITHER_DGX_LLAMACPP_URL", "FUSION_ARCHITECT_URL", "AITHER_FUSION_ARCHITECT_URL"):
        val = (os.environ.get(env_name) or "").strip()
        if val:
            return _normalize_v1_url(val)
    return "http://100.64.0.1:8124/v1"


_LOCAL_CPU_CANDIDATE_PORTS: Tuple[str, ...] = (
    "http://127.0.0.1:8080",
    "http://127.0.0.1:8090",
    "http://127.0.0.1:8200",
    "http://127.0.0.1:8209",
    "http://127.0.0.1:11434",
    "https://127.0.0.1:8150",
    "http://127.0.0.1:8150",
    "http://127.0.0.1:8126",
)


def _aither_home_dir() -> Path:
    raw = (os.environ.get("AITHER_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".aither"


def _parse_flat_yaml_scalars(path: Path) -> Dict[str, str]:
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


def _system_offline_flag() -> bool:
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
    layers.append(_aither_home_dir() / "shell.yaml")
    merged: Dict[str, str] = {}
    for layer in layers:
        merged.update(_parse_flat_yaml_scalars(layer))
    return (merged.get("offline") or "").strip().lower() in ("1", "true", "yes", "on")


def _read_secrets_safe() -> Dict[str, str]:
    try:
        from adk.builtin_tools import _load_secrets

        raw = _load_secrets()
        return dict(raw) if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _read_tui_dotenv_safe() -> Dict[str, str]:
    dotenv_path = _aither_home_dir() / "tui" / ".env"
    out: Dict[str, str] = {}
    if not dotenv_path.is_file():
        return out
    try:
        for raw in dotenv_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
                v = v[1:-1]
            if k and v:
                out[k] = v
    except OSError:
        pass
    return out


def _read_provider_keys_safe() -> Dict[str, str]:
    pk_path = _aither_home_dir() / "provider_keys.json"
    if not pk_path.is_file():
        return {}
    try:
        raw = json.loads(pk_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k).strip().lower(): str(v).strip() for k, v in raw.items() if isinstance(v, str) and v.strip()}
    except Exception:  # noqa: BLE001
        pass
    return {}


def _read_saved_config_safe() -> Dict[str, Any]:
    ah = _aither_home_dir()
    custom_home = bool((os.environ.get("AITHER_HOME") or "").strip())
    out: Dict[str, Any] = {}
    if not custom_home:
        try:
            from adk.config import load_saved_config

            cfg = load_saved_config()
            if isinstance(cfg, dict) and cfg:
                out.update(cfg)
        except ImportError:
            pass
        except Exception:  # noqa: BLE001
            pass
    if not out:
        cfg_yaml = ah / "config.yaml"
        if cfg_yaml.is_file():
            try:
                import yaml  # type: ignore

                loaded = yaml.safe_load(cfg_yaml.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    out.update(loaded)
            except Exception:  # noqa: BLE001
                out.update(_parse_flat_yaml_scalars(cfg_yaml))
        cfg_json = ah / "config.json"
        if cfg_json.is_file():
            try:
                raw = json.loads(cfg_json.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    out.update(raw)
            except Exception:  # noqa: BLE001
                pass
    return out


def _read_auth_profile_safe() -> Tuple[str, Dict[str, Any]]:
    ah = _aither_home_dir()
    auth_file = ah / "auth.json"
    bearer_file = ah / "session-bearer"
    custom_home = bool((os.environ.get("AITHER_HOME") or "").strip())
    bearer = ""
    prof_data: Dict[str, Any] = {}
    try:
        from adk.credentials import user_bearer

        sig = _inspect.signature(user_bearer).parameters
        if "auth_path" in sig and "bearer_path" in sig:
            bearer = str(user_bearer(auth_path=auth_file, bearer_path=bearer_file) or "").strip()
        elif not custom_home:
            bearer = str(user_bearer() or "").strip()
    except Exception:  # noqa: BLE001
        bearer = ""
    if not custom_home:
        try:
            from adk.config import _active_profile_creds

            creds = _active_profile_creds()
            if isinstance(creds, dict):
                prof_data.update(creds)
        except Exception:  # noqa: BLE001
            pass
    try:
        if auth_file.is_file():
            doc = json.loads(auth_file.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                active = str(doc.get("active_profile") or "")
                profiles = doc.get("profiles") or {}
                prof = profiles.get(active) if isinstance(profiles, dict) else None
                sources = [prof] if isinstance(prof, dict) else []
                if isinstance(prof, dict) and isinstance(prof.get("user"), dict):
                    sources.append(prof["user"])
                sources.append(doc)
                for src in sources:
                    for k in (
                        "gateway_inference_url",
                        "api_url",
                        "mcp_url",
                        "identity_url",
                        "access_token",
                        "tenant_id",
                        "tenant_slug",
                        "workspace_id",
                        "workspace_slug",
                    ):
                        if src.get(k) and not prof_data.get(k):
                            prof_data[k] = src[k]
                if not bearer:
                    tok = str(
                        prof_data.get("access_token")
                        or doc.get("access_token")
                        or doc.get("token")
                        or doc.get("api_key")
                        or ""
                    ).strip()
                    if tok and not tok.startswith("aither_root_local"):
                        bearer = tok
    except Exception:  # noqa: BLE001
        pass
    return bearer, prof_data


def _google_ai_plan_token_safe() -> str:
    ah = _aither_home_dir()
    custom_home = bool((os.environ.get("AITHER_HOME") or "").strip())
    if custom_home:
        for cand in (ah / "google_ai_plan_auth.json", ah / "tui" / "auth.json"):
            if cand.is_file():
                try:
                    doc = json.loads(cand.read_text(encoding="utf-8"))
                    if isinstance(doc, dict):
                        tok = str(doc.get("access_token") or doc.get("refresh_token") or "").strip()
                        if tok:
                            return tok
                except Exception:  # noqa: BLE001
                    pass
        return ""
    try:
        from adk.llm.google_ai_plan_auth import GoogleAIPlanCredentialStore

        cred = GoogleAIPlanCredentialStore().load(verify_binding=True)
        if cred is not None and (cred.access_token or cred.refresh_token):
            return str(cred.access_token or "google-ai-plan-oauth")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _probe_local_health(base_url: str, timeout: float = 0.35) -> Dict[str, Any]:
    v1_url = _normalize_v1_url(base_url)
    root = v1_url[:-3] if v1_url.endswith("/v1") else v1_url
    if not root:
        return {}
    try:
        with httpx.Client(
            timeout=httpx.Timeout(timeout, connect=timeout),
            verify=_tls_verify_for(root),
            trust_env=False,
        ) as client:
            resp = client.get(f"{root}/health")
        if resp.status_code == 200:
            doc = resp.json()
            return doc if isinstance(doc, dict) else {}
    except Exception:  # noqa: BLE001
        pass
    return {}


def _read_fusion_runtime_context() -> Dict[str, Any]:
    saved_cfg = _read_saved_config_safe()
    bearer, auth_profile = _read_auth_profile_safe()
    secrets = _read_secrets_safe()
    offline = _system_offline_flag()
    gap_token = _google_ai_plan_token_safe()
    return {
        "saved_cfg": saved_cfg,
        "bearer": bearer,
        "auth_profile": auth_profile,
        "secrets": secrets,
        "offline": offline,
        "google_ai_plan_ready": bool(gap_token),
        "google_ai_plan_token": gap_token,
    }


def _probe_openai_v1_models(base_url: str, api_key: str = "", timeout: float = 0.35) -> Tuple[bool, List[str]]:
    v1_url = _normalize_v1_url(base_url)
    if not v1_url:
        return False, []
    headers: Dict[str, str] = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        with httpx.Client(
            timeout=httpx.Timeout(timeout, connect=timeout),
            verify=_tls_verify_for(v1_url),
            trust_env=False,
        ) as client:
            resp = client.get(f"{v1_url}/models", headers=headers)
        if resp.status_code != 200:
            return False, []
        data = resp.json()
        rows = data.get("data") if isinstance(data, dict) else []
        models = [
            str(item.get("id") or "").strip()
            for item in (rows if isinstance(rows, list) else [])
            if isinstance(item, dict)
            and item.get("id")
            and not ((item.get("aither") or {}).get("fusion_virtual") is True if isinstance(item.get("aither"), dict) else False)
        ]
        return True, models
    except Exception:  # noqa: BLE001
        return False, []


def _discover_local_cpu_endpoint(saved_cfg: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    cfg = saved_cfg or {}
    cfg_url = str(cfg.get("inference_url") or "").strip()
    cfg_model = str(cfg.get("inference_model") or cfg.get("default_model") or "").strip()
    if cfg_url and _is_local_url(cfg_url):
        ok, models = _probe_openai_v1_models(cfg_url)
        if ok:
            return _normalize_v1_url(cfg_url), cfg_model or (models[0] if models else "")
    if (os.environ.get("AITHER_DISABLE_LOCAL_DISCOVERY") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return "", ""
    for cand in _LOCAL_CPU_CANDIDATE_PORTS:
        ok, models = _probe_openai_v1_models(cand)
        if ok:
            v1_url = _normalize_v1_url(cand)
            first_model = models[0] if models else ("aitherzeal-35b" if ":8126" in cand else "")
            return v1_url, first_model
    return "", ""


def _resolve_hosted_fallback(
    saved_cfg: Dict[str, Any],
    auth_profile: Dict[str, Any],
    bearer: str,
    secrets: Dict[str, str],
    offline: bool,
) -> Tuple[str, str]:
    if offline:
        return "", ""
    raw_url = (
        str(saved_cfg.get("gateway_inference_url") or "").strip()
        or str(auth_profile.get("gateway_inference_url") or "").strip()
        or str(saved_cfg.get("mcp_url") or "").strip()
        or str(auth_profile.get("mcp_url") or "").strip()
        or str(os.environ.get("AITHER_MCP_URL") or "").strip()
        or "https://mcp.aitherium.com"
    )
    hosted_url = _normalize_v1_url(raw_url)
    hosted_key = (
        str(os.environ.get("AITHER_API_KEY") or "").strip()
        or str(os.environ.get("AITHERIUM_API_KEY") or "").strip()
        or str(secrets.get("AITHER_API_KEY") or "").strip()
        or str(secrets.get("AITHERIUM_API_KEY") or "").strip()
        or str(saved_cfg.get("api_key") or "").strip()
        or str(saved_cfg.get("access_token") or "").strip()
        or str(auth_profile.get("access_token") or "").strip()
        or bearer
    )
    return hosted_url, hosted_key


def _fusion_tool_turn_think_decision(messages: Any) -> Tuple[bool, str]:
    """Six Pillars ThinkGate rule for local tool loops:
    - Initial user/planning turns -> think ON (``no_think=False``).
    - Routine successful tool follow-ups -> think OFF (``no_think=True``) so local
      models don't burn 300-800 ``<think>`` tokens after every clean read/edit.
    - Tool failures / tracebacks / non-zero exit codes / JSON error envelopes ->
      think ON + escalate effort (``reason="tool_failure_think"``).
    """
    if not messages or not isinstance(messages, (list, tuple)):
        return False, "planning_or_synthesis_think"
    tail_tools: List[Dict[str, Any]] = []
    idx = len(messages) - 1
    while idx >= 0 and isinstance(messages[idx], dict) and messages[idx].get("role") == "tool":
        tail_tools.append(messages[idx])
        idx -= 1
    if not tail_tools:
        return False, "planning_or_synthesis_think"
    for tm in tail_tools:
        raw_c = tm.get("content")
        txt = (raw_c if isinstance(raw_c, str) else json.dumps(raw_c, default=str)).lower()
        if any(sig in txt for sig in _TOOL_FAILURE_SIGNALS):
            return False, "tool_failure_think"
        if '"exit_code":' in txt and '"exit_code": 0' not in txt:
            return False, "tool_failure_think"
    return True, "tool_turn_no_think"


def _short(text: str, limit: int) -> str:
    s = text or ""
    if len(s) <= limit:
        return s
    half = max(32, limit // 2)
    return s[:half] + "\n... [truncated] ...\n" + s[-half:]


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_local_url(url: str) -> bool:
    low = (url or "").strip().lower()
    if not low:
        return False
    try:
        from urllib.parse import urlparse

        host = (urlparse(low).hostname or "").strip().lower()
    except Exception:  # noqa: BLE001
        host = ""
    if host:
        if host in ("127.0.0.1", "localhost", "0.0.0.0", "::1", "host.docker.internal"):
            return True
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_loopback or ip.is_private or ip.is_link_local:
                return True
            if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
                return True
        except ValueError:
            pass
        # Podman / Docker internal container hostnames (no dots: aither-awzeal-35b, aitheros-microscheduler, etc.)
        if "." not in host and host.startswith(("aither-", "aitheros-", "awzeal-", "ollama", "vllm")):
            return True
    return any(
        h in low
        for h in ("127.0.0.1", "localhost", "0.0.0.0", "10.89.", "100.64.", "aitheros-", "://aither-", "host.docker.internal")
    )


def _tls_verify_for(url: str) -> Any:
    if not _is_local_url(url):
        return True
    try:
        from adk._tls import tls_verify

        return tls_verify()
    except Exception:  # noqa: BLE001
        return True


_URL_IN_CMD_RE = re.compile(r"https?://[^\s'\"<>|;)`]+", re.IGNORECASE)


def _load_capability_sandbox() -> Any:
    try:
        from lib.security import capability_sandbox as cs  # type: ignore

        return cs
    except ImportError:
        try:
            from AitherOS.lib.security import capability_sandbox as cs  # type: ignore

            return cs
        except ImportError as exc:
            raise RuntimeError(
                f"AitherOS capability_sandbox module unavailable: {exc}"
            ) from exc


def _enforce_command_egress(
    token: Any,
    command: str,
    *,
    authority: Optional[Any] = None,
) -> None:
    if token is None:
        return
    cs = _load_capability_sandbox()
    cs._require_valid_token(token, authority=authority)
    for url in _URL_IN_CMD_RE.findall(command or ""):
        cs.assert_egress_allowed(token, url, authority=authority)


class ExecutionTarget(Protocol):
    """Pluggable execution surface shared by every specialist in ``FusionCenter``."""

    work_dir: str

    async def exec(self, command: str, *, timeout: int = 180) -> Tuple[int, str]: ...

    async def write_file(self, path: str, content: str) -> Tuple[int, str]: ...


class HostWorkspaceTarget:
    """Execute directly inside a host workspace directory (used by ``awdk`` / ``awsh`` / ``adk solve``)."""

    def __init__(
        self,
        root_dir: str | Path,
        *,
        capability_token: Optional[Any] = None,
        capability_authority: Optional[Any] = None,
    ) -> None:
        self.work_dir = str(Path(root_dir).resolve())
        self.capability_token = capability_token
        self.capability_authority = capability_authority
        if self.capability_token is not None:
            cs = _load_capability_sandbox()
            cs.assert_path_allowed(
                self.capability_token,
                self.work_dir,
                authority=self.capability_authority,
            )

    def check_egress(self, host_or_url: str) -> str:
        if self.capability_token is None:
            return host_or_url
        cs = _load_capability_sandbox()
        return cs.assert_egress_allowed(
            self.capability_token,
            host_or_url,
            authority=self.capability_authority,
        )

    async def exec(self, command: str, *, timeout: int = 180) -> Tuple[int, str]:
        if self.capability_token is not None:
            cs = _load_capability_sandbox()
            cs.assert_path_allowed(
                self.capability_token,
                self.work_dir,
                authority=self.capability_authority,
            )
            _enforce_command_egress(
                self.capability_token,
                command,
                authority=self.capability_authority,
            )
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=self.work_dir,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=max(10, timeout))
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, "command timed out"
        out = (out_b or b"").decode("utf-8", errors="replace")
        err = (err_b or b"").decode("utf-8", errors="replace").strip()
        return int(proc.returncode or 0), out + (("\n" + err) if err else "")

    async def write_file(self, path: str, content: str) -> Tuple[int, str]:
        target = Path(path)
        if not target.is_absolute():
            target = Path(self.work_dir) / target
        if self.capability_token is not None:
            cs = _load_capability_sandbox()
            target = cs.assert_path_allowed(
                self.capability_token,
                target,
                write=True,
                authority=self.capability_authority,
            )
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content or "", encoding="utf-8")
            return 0, f"wrote {len(content or '')} chars to {target}"
        except OSError as exc:
            return 1, str(exc)


_SAFE_CONTAINER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_VERDICT_LINE_RE = re.compile(
    r"^\s*(?:[-*>#]+\s*)?\*{0,2}VERDICT\*{0,2}\s*[:\-]\s*[\*`_\s]*(PASS|FAIL)\b",
    re.IGNORECASE,
)
_VERDICT_RE = re.compile(
    r"\*{0,2}VERDICT\*{0,2}\s*[:\-]\s*[\*`_\s]*(PASS|FAIL)\b",
    re.IGNORECASE,
)

_TRIAGE_TASK_RE = re.compile(
    r"(?:\b3-outcome contract\b|\bawrise\s+scheduled\s+job\b|\btriage\s+and\s+resolve\b"
    r"|\bconsecutive\s+failures\s*:|\bcause\s+bucket\s*:)",
    re.IGNORECASE,
)
_READONLY_QA_TASK_RE = re.compile(
    r"(?:^\s*(?:in\s+one\s+(?:concise\s+)?sentence\b|return\s+only\s+valid\s+json\b|"
    r"answer\s+concisely\b|summarize\b|provide\s+a\s+concise\b)|"
    r"\bdo\s+not\s+modify\s+(?:any\s+)?files\b|\bread[- ]only\s+(?:qa|qna|audit|check|mode)\b)",
    re.IGNORECASE,
)


def detect_operational_mode(task: str, *, surface: str = "", explicit_mode: str = "") -> str:
    """Resolve effective Fusion mode (``qa`` | ``triage`` | ``code_edit`` | ``clean_room``).

    Explicit ``qa``, ``triage``, or ``clean_room`` always win. Operational triage surfaces
    (e.g. ``awrise-auto-triage``) or 3-outcome triage prompts route to ``triage`` instead of
    heavy HARD-51 benchmark ``code_edit``; pure single-shot confirmation/JSON/QA prompts
    without an explicit ``code_edit`` request route to ``qa``.
    """
    raw_mode = (explicit_mode or "").strip().lower()
    if raw_mode in ("qa", "triage", "clean_room", "rea_reconstruct", "rea"):
        return raw_mode
    surf = (surface or "").strip().lower()
    text = task or ""
    if detect_task_mode(text) == "qa":
        return "qa"
    if surf.startswith(("awrise-", "triage", "ops-triage", "alert-triage")) or _TRIAGE_TASK_RE.search(text):
        return "triage"
    if not raw_mode and _READONLY_QA_TASK_RE.search(text):
        return "qa"
    return raw_mode or "code_edit"


def _parse_ignis_verdict(reply: str) -> Optional[bool]:
    """Parse the final explicit ``VERDICT: PASS|FAIL`` from Ignis's reply.

    Handles markdown bolding/formatting (``**VERDICT:** PASS``, ``VERDICT: **PASS**``,
    ``VERDICT - PASS``) and prefers lines starting with an explicit verdict header so
    quoting instructions or referencing ``VERDICT: FAIL`` inside a ``PASS`` rationale
    cannot poison a genuine ``VERDICT: PASS``.
    """
    text = _strip_thinking(reply or "")
    if not text:
        return None
    line_matches: List[str] = []
    for raw_line in text.splitlines():
        m = _VERDICT_LINE_RE.match(raw_line)
        if m:
            line_matches.append(m.group(1).upper())
    if line_matches:
        return line_matches[-1] == "PASS"
    matches = _VERDICT_RE.findall(text)
    if not matches:
        return None
    return matches[-1].upper() == "PASS"


def _build_triage_ignis_prompt(
    *,
    instruction: str,
    atlas_spec: str,
    builder_summary: str,
    round_idx: int,
) -> str:
    """Build a crisp operational triage verifier prompt for Ignis (no benchmark clause matrix)."""
    return (
        f"You are Ignis, Adversarial Operational Verifier of AitherOS (Round {round_idx}, TRIAGE mode).\n"
        "Audit the builder's triage work against the task's outcome contract:\n"
        "1. Verify with at least 1 read-only inspection or diagnostic command (`shell_exec` / `file_read`) "
        "that the stated root cause or local fix matches live workspace/host evidence.\n"
        "2. Do NOT fabricate command outputs or silently edit tracked repo files.\n"
        "3. If the builder ran real diagnostics, identified the true root cause or verified the local fix, "
        "and satisfied the outcome contract without fabricated evidence, pass it.\n"
        "4. End your reply with ONE clear final line:\n"
        "   - 'VERDICT: PASS - <concise verification evidence>' if verified and sound\n"
        "   - 'VERDICT: FAIL - <exact unresolved gap or false claim>' if unverified or broken.\n\n"
        f"TASK:\n{_short(instruction, 8000)}\n\n"
        f"ATLAS SPEC:\n{_short(atlas_spec, 4000)}\n\n"
        f"BUILDER SUMMARY:\n{_short(builder_summary, 6000)}"
    )


class ContainerExecTarget:
    """Execute inside an isolated container environment (Harbor / ``awrun`` / Podman).

    Supports both:
    - a Harbor-style ``env`` object exposing ``await env.exec(cmd, timeout_sec=...)``
    - a named customer sandbox container via ``podman exec`` / ``docker exec``
      (pass ``container_name="my-sandbox"`` or a ``str`` as the first argument).
    """

    def __init__(
        self,
        env: Any = None,
        *,
        work_dir: str = "/app",
        container_name: Optional[str] = None,
        runtime: str = "podman",
        capability_token: Optional[Any] = None,
        capability_authority: Optional[Any] = None,
    ) -> None:
        if isinstance(env, str) and not container_name:
            container_name = env
            env = None
        if env is None and not container_name:
            raise ValueError("ContainerExecTarget requires either an env object or container_name")
        if container_name is not None:
            cname = container_name.strip()
            if not _SAFE_CONTAINER_RE.match(cname):
                raise ValueError(f"Invalid sandbox container name: {container_name!r}")
            self.container_name: Optional[str] = cname
        else:
            self.container_name = None
        self.env = env
        self.work_dir = work_dir or "/app"
        self.runtime = (runtime or "podman").strip() or "podman"
        self.capability_token = capability_token
        self.capability_authority = capability_authority

    def check_egress(self, host_or_url: str) -> str:
        if self.capability_token is None:
            return host_or_url
        cs = _load_capability_sandbox()
        return cs.assert_egress_allowed(
            self.capability_token,
            host_or_url,
            authority=self.capability_authority,
        )

    @classmethod
    def from_container(
        cls,
        container_name: str,
        *,
        work_dir: str = "/app",
        runtime: str = "podman",
        capability_token: Optional[Any] = None,
        capability_authority: Optional[Any] = None,
    ) -> "ContainerExecTarget":
        """Create a target backed by ``<runtime> exec`` on a named sandbox container."""
        return cls(
            env=None,
            work_dir=work_dir,
            container_name=container_name,
            runtime=runtime,
            capability_token=capability_token,
            capability_authority=capability_authority,
        )

    async def _exec_named_container(self, command: str, *, timeout: int = 180) -> Tuple[int, str]:
        assert self.container_name is not None
        wrapped = f"cd {shlex.quote(self.work_dir)} 2>/dev/null || true; {command}"
        proc = await asyncio.create_subprocess_exec(
            self.runtime,
            "exec",
            "-i",
            self.container_name,
            "bash",
            "-lc",
            wrapped,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=max(10, timeout))
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, "container exec timed out"
        out = (out_b or b"").decode("utf-8", errors="replace")
        err = _COMPOSE_BANNER_RE.sub("", (err_b or b"").decode("utf-8", errors="replace")).strip()
        return int(proc.returncode or 0), out + (("\n" + err) if err else "")

    async def exec(self, command: str, *, timeout: int = 180) -> Tuple[int, str]:
        if self.capability_token is not None:
            _enforce_command_egress(
                self.capability_token,
                command,
                authority=self.capability_authority,
            )
        if self.container_name is not None:
            for attempt in range(3):
                try:
                    return await self._exec_named_container(command, timeout=timeout)
                except (RuntimeError, OSError) as exc:
                    if attempt < 2:
                        await asyncio.sleep(2 * (attempt + 1))
                    else:
                        return 126, f"{self.runtime} exec error: {exc}"
            return 124, "container exec failed after retries"

        wrapped = f"cd {shlex.quote(self.work_dir)} 2>/dev/null || true; {command}"
        for attempt in range(3):
            try:
                res = await self.env.exec(wrapped, timeout_sec=max(timeout, 30))
                err = _COMPOSE_BANNER_RE.sub("", res.stderr or "").strip()
                out = (res.stdout or "") + (("\n" + err) if err else "")
                return int(res.return_code), out
            except (RuntimeError, OSError, asyncio.TimeoutError):
                if attempt < 2:
                    await asyncio.sleep(5 * (attempt + 1))
        return 124, "container exec failed after retries"

    async def write_file(self, path: str, content: str) -> Tuple[int, str]:
        if self.capability_token is not None:
            cs = _load_capability_sandbox()
            candidate = Path(path)
            if not candidate.is_absolute():
                candidate = Path(self.work_dir) / candidate
            cs.assert_path_allowed(
                self.capability_token,
                candidate,
                write=True,
                authority=self.capability_authority,
            )
        b64 = base64.b64encode((content or "").encode("utf-8")).decode("ascii")
        q = shlex.quote(path)
        return await self.exec(
            f"mkdir -p $(dirname {q}) && printf '%s' {shlex.quote(b64)} | base64 -d > {q}",
            timeout=120,
        )


def resolve_execution_target(
    workspace_dir: str | Path = ".",
    *,
    sandbox_container: str = "",
    container_work_dir: str = "/app",
    container_runtime: str = "podman",
    capability_token: Optional[Any] = None,
    capability_authority: Optional[Any] = None,
) -> ExecutionTarget:
    """Resolve a ``ContainerExecTarget`` (named sandbox container) or ``HostWorkspaceTarget``."""
    cname = (sandbox_container or "").strip()
    if cname:
        return ContainerExecTarget.from_container(
            cname,
            work_dir=container_work_dir or "/app",
            runtime=container_runtime or "podman",
            capability_token=capability_token,
            capability_authority=capability_authority,
        )
    return HostWorkspaceTarget(
        workspace_dir,
        capability_token=capability_token,
        capability_authority=capability_authority,
    )


@dataclass
class FusionTeamConfig:
    """Model, swarm, and cognitive-spine configuration for the AitherOS Platform Fusion Center."""

    preset: str = "balanced"  # sovereign | balanced | max | pinned
    max_trial_cost_usd: float = 0.0
    allow_cloud_egress: Optional[bool] = None
    pinned_base_url: str = ""
    pinned_api_key: str = ""
    reasoning_effort: str = ""

    scout_model: str = "aitherzeal-35b"
    fast_model: str = "aitherzeal-35b"
    architect_model: str = "aitherzeal-35b-dgx"
    vision_model: str = "bonsai2.5-27b-5090"
    builder_model: str = "deepseek-flash"
    verifier_model: str = "deepseek-flash"
    closer_model: str = "google/gemini-4-neon"
    local_base_url: str = "https://127.0.0.1:8150/v1"
    fast_base_url: str = ""
    architect_base_url: str = field(default_factory=_default_architect_base_url)
    vision_base_url: str = "http://127.0.0.1:8098/v1"
    local_api_key: str = "local-microscheduler"
    fast_api_key: str = ""
    cloud_base_url: str = "https://api.deepseek.com/v1"
    cloud_api_key: str = ""
    cloud_api_key_env: str = "DEEPSEEK_API_KEY"
    tier2_base_url: str = "https://openrouter.ai/api/v1"
    tier2_api_key: str = ""
    tier2_api_key_env: str = "OPENROUTER_API_KEY"
    state_dir: str = "/tmp/.aither-fusion"
    budget_seconds: float = 1500.0
    lyra_loops: int = 5
    tier1_containment: bool = True
    fast_loops: int = 18
    fast_max_seconds: float = 360.0
    fast_budget_share: float = 0.25
    fast_no_think: bool = False
    scout_zero_diff_guard: bool = True
    demiurge_loops: int = 60
    ignis_loops: int = 22
    closer_loops: int = 40
    max_redteam_rounds: int = 2
    critique_stage2_only: bool = True
    max_critique_rounds: int = 2
    require_failing_first_proof: bool = False
    require_go_race: bool = True
    require_contract_schema_gate: bool = True
    enable_adversarial_edge_gate: bool = True
    enable_future_verifier_gate: bool = True
    always_frontier_audit: bool = False
    verify_script_path: str = "/tmp/verify_task.py"
    ignis_audit_script_path: str = "/tmp/ignis_audit.py"
    polish_script_path: str = "/tmp/adv_check.py"
    mode: str = "code_edit"  # code_edit | qa | triage | clean_room
    strict_verification_gates: bool = True  # HARD-51 clause-matrix + native-first gates for code_edit benchmarks
    # REA Clean-Room Reconstruction Loop (binary -> REA -> SPEC.md -> reconstruction -> evaluation)
    enable_rea_tools: bool = False
    rea_target_path: str = ""
    rea_target_class: str = "owned"
    rea_max_rounds: int = 3
    rea_spec_filename: str = "SPEC.md"
    # Platform-level cognitive spine hooks (Neurons, Swarm, MCTS, Deep Reasoning, Expeditions)
    enable_neurons: bool = True
    enable_swarm_blackboard: bool = True
    enable_mcts_checkpoints: bool = True
    enable_mcts_planning: bool = True
    mcts_prospect_k: int = 3
    mcts_use_llm_critic: bool = True
    mcts_zero_pass_rollback: bool = True
    mcts_exploration_c: float = 1.4142135623730951
    mcts_enable_awpredict: bool = True
    mcts_enable_awm: bool = True
    mcts_enable_awrecurse: bool = True
    mcts_enable_awgraph: bool = True
    mcts_enable_awgit: bool = True
    mcts_enable_awrise: bool = True
    mcts_enable_microsec: bool = True
    enable_awneuron_swarm: bool = True
    mcts_world_model: Optional[Any] = None
    mcts_awm_store: Optional[Any] = None
    mcts_repl_session: Optional[Any] = None
    enable_expedition_bridge: bool = True
    deep_reason_url: str = ""
    expedition_id: str = ""
    awsh_url: str = "http://127.0.0.1:8362"
    # Optional named customer sandbox container (podman/docker exec)
    sandbox_container: str = ""
    container_runtime: str = "podman"
    container_work_dir: str = "/app"
    # Local-first Copilot Fusion + Fairy Escalation Gate (zero surprise cloud/Antigravity burn)
    local_first_builder: bool = True
    require_fairy_approval_for_cloud: bool = True
    allow_antigravity_escalation: bool = True
    fairy_approval_timeout_s: float = 120.0
    fairy_default_action: str = "stay_local"
    escalation_approved: bool = False
    escalation_card_id: str = ""
    escalation_approval_fn: Optional[Callable[..., Any]] = None
    # Tier-4 Human-in-the-Loop Guidance Escalation
    allow_human_guidance_escalation: bool = field(
        default_factory=lambda: (os.environ.get("AITHER_FUSION_HUMAN_GUIDANCE") or "").strip().lower()
        in ("1", "true", "yes", "on")
    )
    max_human_guidance_rounds: int = 1
    human_guidance_timeout_s: float = 600.0
    human_guidance_fn: Optional[Callable[..., Any]] = None
    # Per-slot awzeal-d --lora specialist adapter map (fail-soft when backend lacks the adapter)
    enable_specialist_lora: bool = field(
        default_factory=lambda: (os.environ.get("AITHER_FUSION_AWZEAL_LORA") or "1").strip().lower()
        not in ("0", "false", "no", "off")
    )
    lora_scale: float = 1.0
    lora_adapter_by_lane: Dict[str, str] = field(
        default_factory=lambda: {
            "ignis_verifier": "aitherzeal-ignis-verifier-v1-lora",
            "fast_worker": "aitherzeal-metaskills-v1-lora",
            "demiurge": "aitherzeal-metaskills-v1-lora",
            "architect": "aitherzeal-metaskills-v1-lora",
            "voice": "aitherzeal-voice-spoken-v1-lora",
        }
    )

    # Per-specialist LoRA adapters for local awzeal-d --lora routing (fail-soft)
    role_loras: Dict[str, str] = field(
        default_factory=lambda: {
            "lyra": "aitherzeal-metaskills-v1",
            "demiurge": "aitherzeal-metaskills-v1",
            "ignis": "aitherzeal-ignis-verifier-v1",
            "atlas": "",
            "closer": "",
        }
    )
    # Out-of-the-box runtime discovery metadata (populated by from_preset)
    discovered_local_url: str = ""
    discovered_local_model: str = ""
    hosted_fallback_url: str = ""
    hosted_api_key: str = ""
    offline_mode: bool = False
    fast_provider: str = ""
    architect_provider: str = ""
    builder_provider: str = ""
    closer_provider: str = ""
    local_slots: int = 0
    local_max_ctx: int = 0
    local_kv_quant: str = ""

    def effective_fast_loops(self) -> int:
        loops = max(1, int(self.fast_loops or self.lyra_loops or 5))
        if self.tier1_containment:
            return max(12, loops)
        return loops

    def effective_allow_cloud_egress(self) -> bool:
        if getattr(self, "offline_mode", False):
            return False
        if self.allow_cloud_egress is not None:
            return bool(self.allow_cloud_egress)
        if (self.preset or "").strip().lower() in ("sovereign", "fast", "local-cpu"):
            return False
        return bool((not self.local_first_builder) or (self.preset or "balanced").strip().lower() not in ("sovereign", "fast", "local-cpu"))

    def _resolve_provider_api_key(self, env_name: str) -> str:
        en = (env_name or "").strip()
        if not en:
            return ""
        env_aliases = ("GEMINI_API_KEY", "GOOGLE_API_KEY") if en in ("GEMINI_API_KEY", "GOOGLE_API_KEY") else (en,)
        for name in env_aliases:
            val = (os.environ.get(name) or "").strip()
            if val:
                return val
        dotenv = _read_tui_dotenv_safe()
        for name in env_aliases:
            val = str(dotenv.get(name) or "").strip()
            if val:
                return val
        pk_map = {
            "DEEPSEEK_API_KEY": ("deepseek",),
            "OPENROUTER_API_KEY": ("openrouter",),
            "GEMINI_API_KEY": ("gemini", "google"),
            "GOOGLE_API_KEY": ("google", "gemini"),
            "ANTHROPIC_API_KEY": ("anthropic",),
            "OPENAI_API_KEY": ("openai",),
        }
        pkeys = _read_provider_keys_safe()
        for pk in pk_map.get(en, ()):
            val = str(pkeys.get(pk) or "").strip()
            if val:
                return val
        secrets = _read_secrets_safe()
        for name in env_aliases:
            if secrets.get(name):
                return str(secrets[name]).strip()
        saved_cfg = _read_saved_config_safe()
        env_to_cfg = {
            "DEEPSEEK_API_KEY": ("deepseek_api_key",),
            "OPENROUTER_API_KEY": ("openrouter_api_key",),
            "GEMINI_API_KEY": ("gemini_api_key", "google_api_key"),
            "GOOGLE_API_KEY": ("google_api_key", "gemini_api_key"),
            "ANTHROPIC_API_KEY": ("anthropic_api_key",),
            "OPENAI_API_KEY": ("openai_api_key",),
            "AITHER_API_KEY": ("api_key", "access_token"),
            "AITHERIUM_API_KEY": ("api_key", "access_token"),
        }
        for cfg_key in env_to_cfg.get(en, ()):
            cval = str(saved_cfg.get(cfg_key) or "").strip()
            if cval:
                return cval
        return ""

    def resolved_cloud_key(self) -> str:
        if self.cloud_api_key:
            return self.cloud_api_key
        if self.cloud_api_key_env:
            val = self._resolve_provider_api_key(self.cloud_api_key_env)
            if val:
                return val
        if "mcp.aitherium.com" in (self.cloud_base_url or "") or self.cloud_api_key_env in ("AITHER_API_KEY", "AITHERIUM_API_KEY"):
            for kname in ("AITHER_API_KEY", "AITHERIUM_API_KEY"):
                val = self._resolve_provider_api_key(kname)
                if val:
                    return val
            if self.hosted_api_key:
                return self.hosted_api_key
            bearer, _ = _read_auth_profile_safe()
            if bearer:
                return bearer
        return self.local_api_key

    def resolved_tier2_key(self) -> str:
        if self.tier2_api_key:
            return self.tier2_api_key
        if self.tier2_api_key_env:
            val = self._resolve_provider_api_key(self.tier2_api_key_env)
            if val:
                return val
        if self.tier2_api_key_env == "GEMINI_API_KEY" or "gemini" in (self.closer_model or "").lower():
            gap_tok = _google_ai_plan_token_safe()
            if gap_tok:
                return gap_tok
        return self.resolved_cloud_key()

    @classmethod
    def from_preset(cls, preset: str, **overrides: Any) -> "FusionTeamConfig":
        """Materialize a ``FusionTeamConfig`` from ``sovereign``, ``balanced``, ``max``, ``fast``, ``local-cpu``, ``hybrid-deepseek``, ``hybrid-neon``, ``hybrid-deepseek-neon``, ``cloud-byok``, or ``pinned``."""
        norm = (preset or "balanced").strip().lower()
        if norm in ("standard", "default"):
            norm = "balanced"
        supported = (
            "sovereign",
            "balanced",
            "max",
            "fast",
            "local-cpu",
            "hybrid-deepseek",
            "hybrid-neon",
            "hybrid-deepseek-neon",
            "cloud-byok",
            "pinned",
        )
        if norm not in supported:
            raise ValueError(f"Unsupported Fusion preset {preset!r}; expected {'|'.join(supported)}")

        if norm == "pinned":
            pinned_model = str(
                overrides.pop("model", None)
                or os.environ.get("AITHER_FUSION_MODEL")
                or os.environ.get("OPENAI_MODEL")
                or "default"
            ).strip()
            pinned_url = _normalize_v1_url(
                str(
                    overrides.pop("base_url", None)
                    or os.environ.get("OPENAI_BASE_URL")
                    or os.environ.get("AITHER_FUSION_BASE_URL")
                    or "http://127.0.0.1:8000/v1"
                )
            )
            pinned_key = str(
                overrides.pop("api_key", None)
                or os.environ.get("OPENAI_API_KEY")
                or "dummy-pinned-key"
            ).strip()
            effort_str = str(
                overrides.pop("reasoning_effort", None)
                or os.environ.get("ADK_REASONING_EFFORT")
                or ""
            ).strip().lower()
            base_kw: Dict[str, Any] = dict(
                preset="pinned",
                pinned_base_url=pinned_url,
                pinned_api_key=pinned_key,
                reasoning_effort=effort_str,
                local_first_builder=False,
                allow_cloud_egress=True,
                require_fairy_approval_for_cloud=False,
                allow_antigravity_escalation=False,
                max_trial_cost_usd=0.0,
                scout_model=pinned_model,
                fast_model=pinned_model,
                architect_model=pinned_model,
                vision_model=pinned_model,
                builder_model=pinned_model,
                verifier_model=pinned_model,
                closer_model=pinned_model,
                local_base_url=pinned_url,
                fast_base_url=pinned_url,
                architect_base_url=pinned_url,
                vision_base_url=pinned_url,
                cloud_base_url=pinned_url,
                tier2_base_url=pinned_url,
                local_api_key=pinned_key,
                fast_api_key=pinned_key,
                cloud_api_key=pinned_key,
                tier2_api_key=pinned_key,
                cloud_api_key_env="OPENAI_API_KEY",
                tier2_api_key_env="OPENAI_API_KEY",
                enable_neurons=False,
                enable_swarm_blackboard=False,
                enable_expedition_bridge=False,
                mcts_prospect_k=3,
                enable_mcts_checkpoints=True,
                enable_mcts_planning=True,
                mcts_zero_pass_rollback=True,
                critique_stage2_only=True,
                require_go_race=True,
                require_contract_schema_gate=True,
                enable_adversarial_edge_gate=True,
                always_frontier_audit=False,
            )
            base_kw.update(overrides)
            return cls(**base_kw)

        rt_ctx = _read_fusion_runtime_context()
        saved_cfg = rt_ctx["saved_cfg"]
        disc_url, disc_model = _discover_local_cpu_endpoint(saved_cfg)
        health_meta = _probe_local_health(disc_url) if disc_url else {}
        disc_slots = int(health_meta.get("slots_total") or health_meta.get("n_slots") or 0) if health_meta else 0
        disc_ctx = int(health_meta.get("max_ctx") or health_meta.get("n_ctx") or 0) if health_meta else 0
        disc_kv = str(health_meta.get("kv_quant") or "").strip() if health_meta else ""
        hosted_url, hosted_key = _resolve_hosted_fallback(
            saved_cfg,
            rt_ctx["auth_profile"],
            rt_ctx["bearer"],
            rt_ctx["secrets"],
            rt_ctx["offline"],
        )
        env_coder_set = bool(os.environ.get("AITHER_CODER_URL") or os.environ.get("AITHER_AWZEAL35B_URL"))
        env_arch_set = bool(
            os.environ.get("AITHER_DGX_LLAMACPP_URL")
            or os.environ.get("FUSION_ARCHITECT_URL")
            or os.environ.get("AITHER_FUSION_ARCHITECT_URL")
        )
        local_5090 = _normalize_v1_url(
            os.environ.get("AITHER_CODER_URL")
            or os.environ.get("AITHER_AWZEAL35B_URL")
            or disc_url
            or "http://127.0.0.1:8126/v1"
        )
        arch_dgx = disc_url if (disc_url and not env_arch_set) else _default_architect_base_url()
        common_disc = dict(
            discovered_local_url=disc_url if not env_coder_set else "",
            discovered_local_model=disc_model if not env_coder_set else "",
            local_slots=disc_slots,
            local_max_ctx=disc_ctx,
            local_kv_quant=disc_kv,
        )

        if norm == "sovereign":
            base_kw: Dict[str, Any] = dict(
                preset="sovereign",
                local_first_builder=True,
                allow_cloud_egress=False,
                require_fairy_approval_for_cloud=True,
                max_trial_cost_usd=0.0,
                scout_model="aitherzeal-35b",
                fast_model="aitherzeal-35b",
                architect_model="aitherzeal-35b-dgx",
                builder_model="aitherzeal-35b",
                verifier_model="aitherzeal-35b-dgx",
                closer_model="aitherzeal-35b-dgx",
                fast_base_url=local_5090,
                local_base_url=local_5090,
                architect_base_url=arch_dgx,
                tier2_base_url="",
                tier2_api_key_env="",
                mcts_prospect_k=3,
                critique_stage2_only=True,
                always_frontier_audit=False,
                hosted_fallback_url="",
                hosted_api_key="",
                offline_mode=rt_ctx["offline"],
                **common_disc,
            )
        elif norm in ("fast", "local-cpu"):
            loc_m = disc_model or ("aitherbits-4b-v2" if norm == "fast" else "aitherbits-4b-v3-omni")
            base_kw = dict(
                preset=norm,
                local_first_builder=True,
                allow_cloud_egress=False,
                require_fairy_approval_for_cloud=True,
                max_trial_cost_usd=0.0,
                scout_model=loc_m,
                fast_model=loc_m,
                architect_model=loc_m,
                builder_model=loc_m,
                verifier_model=loc_m,
                closer_model=loc_m,
                fast_base_url=local_5090,
                local_base_url=local_5090,
                architect_base_url=disc_url or local_5090,
                tier2_base_url="",
                tier2_api_key_env="",
                mcts_prospect_k=1,
                critique_stage2_only=True,
                always_frontier_audit=False,
                hosted_fallback_url="",
                hosted_api_key="",
                offline_mode=rt_ctx["offline"],
                fast_provider="local",
                architect_provider="local",
                builder_provider="local",
                closer_provider="none",
                **common_disc,
            )
        elif norm == "hybrid-deepseek":
            fast_m = disc_model or "aitherbits-4b-v3-omni"
            base_kw = dict(
                preset="hybrid-deepseek",
                local_first_builder=False,
                allow_cloud_egress=True,
                require_fairy_approval_for_cloud=False,
                max_trial_cost_usd=1.00,
                scout_model=fast_m,
                fast_model=fast_m,
                architect_model="deepseek-chat",
                builder_model="deepseek-chat",
                verifier_model="deepseek-chat",
                closer_model="deepseek-reasoner",
                fast_base_url=local_5090 if disc_url else "https://api.deepseek.com/v1",
                local_base_url=local_5090 if disc_url else "https://127.0.0.1:8150/v1",
                architect_base_url="https://api.deepseek.com/v1",
                cloud_base_url="https://api.deepseek.com/v1",
                cloud_api_key_env="DEEPSEEK_API_KEY",
                tier2_base_url="https://api.deepseek.com/v1",
                tier2_api_key_env="DEEPSEEK_API_KEY",
                mcts_prospect_k=3,
                critique_stage2_only=True,
                always_frontier_audit=False,
                hosted_fallback_url=hosted_url,
                hosted_api_key=hosted_key,
                offline_mode=rt_ctx["offline"],
                fast_provider="local" if disc_url else "deepseek_direct",
                architect_provider="deepseek_direct",
                builder_provider="deepseek_direct",
                closer_provider="deepseek_direct",
                **common_disc,
            )
        elif norm == "hybrid-neon":
            fast_m = disc_model or "aitherbits-4b-v3-omni"
            base_kw = dict(
                preset="hybrid-neon",
                local_first_builder=False,
                allow_cloud_egress=True,
                require_fairy_approval_for_cloud=False,
                max_trial_cost_usd=1.00,
                scout_model=fast_m,
                fast_model=fast_m,
                architect_model="gemini-4-neon",
                builder_model="gemini-4-neon",
                verifier_model="gemini-4-neon",
                closer_model="gemini-4-neon",
                fast_base_url=local_5090 if disc_url else "https://generativelanguage.googleapis.com/v1beta/openai",
                local_base_url=local_5090 if disc_url else "https://127.0.0.1:8150/v1",
                architect_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                cloud_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                cloud_api_key_env="GEMINI_API_KEY",
                tier2_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                tier2_api_key_env="GEMINI_API_KEY",
                mcts_prospect_k=3,
                critique_stage2_only=True,
                always_frontier_audit=False,
                hosted_fallback_url=hosted_url,
                hosted_api_key=hosted_key,
                offline_mode=rt_ctx["offline"],
                fast_provider="local" if disc_url else "google_direct",
                architect_provider="google_direct",
                builder_provider="google_direct",
                closer_provider="google_direct",
                **common_disc,
            )
        elif norm == "hybrid-deepseek-neon":
            fast_m = disc_model or "deepseek-v4-flash"
            base_kw = dict(
                preset="hybrid-deepseek-neon",
                local_first_builder=False,
                allow_cloud_egress=True,
                require_fairy_approval_for_cloud=False,
                max_trial_cost_usd=1.00,
                scout_model=fast_m,
                fast_model=fast_m,
                architect_model="gemini-4-neon",
                builder_model="deepseek-v4-flash",
                verifier_model="deepseek-v4-flash",
                closer_model="gemini-4-neon",
                fast_base_url=local_5090 if disc_url else "https://api.deepseek.com/v1",
                local_base_url=local_5090 if disc_url else "https://127.0.0.1:8150/v1",
                architect_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                cloud_base_url="https://api.deepseek.com/v1",
                cloud_api_key_env="DEEPSEEK_API_KEY",
                tier2_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                tier2_api_key_env="GEMINI_API_KEY",
                mcts_prospect_k=3,
                critique_stage2_only=True,
                always_frontier_audit=False,
                hosted_fallback_url=hosted_url,
                hosted_api_key=hosted_key,
                offline_mode=rt_ctx["offline"],
                fast_provider="local" if disc_url else "deepseek_direct",
                architect_provider="google_direct",
                builder_provider="deepseek_direct",
                closer_provider="google_direct",
                **common_disc,
            )
        elif norm == "cloud-byok":
            base_kw = dict(
                preset="cloud-byok",
                local_first_builder=False,
                allow_cloud_egress=True,
                require_fairy_approval_for_cloud=False,
                max_trial_cost_usd=2.00,
                scout_model="deepseek-v4-flash",
                fast_model="deepseek-v4-flash",
                architect_model="gemini-4-neon",
                builder_model="deepseek-reasoner",
                verifier_model="deepseek-v4-flash",
                closer_model="gemini-4-neon",
                fast_base_url="https://api.deepseek.com/v1",
                local_base_url=local_5090 if disc_url else "https://127.0.0.1:8150/v1",
                architect_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                cloud_base_url="https://api.deepseek.com/v1",
                cloud_api_key_env="DEEPSEEK_API_KEY",
                tier2_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                tier2_api_key_env="GEMINI_API_KEY",
                mcts_prospect_k=3,
                critique_stage2_only=True,
                always_frontier_audit=False,
                hosted_fallback_url=hosted_url,
                hosted_api_key=hosted_key,
                offline_mode=rt_ctx["offline"],
                fast_provider="deepseek_direct",
                architect_provider="google_direct",
                builder_provider="deepseek_direct",
                closer_provider="google_direct",
                **common_disc,
            )
        elif norm == "balanced":
            base_kw = dict(
                preset="balanced",
                local_first_builder=True,
                allow_cloud_egress=True,
                require_fairy_approval_for_cloud=False,
                max_trial_cost_usd=0.60,
                scout_model="aitherzeal-35b",
                fast_model="aitherzeal-35b",
                architect_model="aitherzeal-35b-dgx",
                builder_model="deepseek-reasoner",
                verifier_model="aitherzeal-35b-dgx",
                closer_model="deepseek-reasoner",
                fast_base_url=local_5090,
                local_base_url=local_5090 if disc_url else "https://127.0.0.1:8150/v1",
                architect_base_url=arch_dgx,
                cloud_base_url="https://api.deepseek.com/v1",
                cloud_api_key_env="DEEPSEEK_API_KEY",
                tier2_base_url="https://api.deepseek.com/v1",
                tier2_api_key_env="DEEPSEEK_API_KEY",
                mcts_prospect_k=3,
                critique_stage2_only=True,
                always_frontier_audit=False,
                hosted_fallback_url=hosted_url,
                hosted_api_key=hosted_key,
                offline_mode=rt_ctx["offline"],
                **common_disc,
            )
        else:
            base_kw = dict(
                preset="max",
                local_first_builder=False,
                allow_cloud_egress=True,
                require_fairy_approval_for_cloud=True,
                max_trial_cost_usd=2.50,
                scout_model="aitherzeal-35b",
                fast_model="aitherzeal-35b",
                architect_model="aitherzeal-35b-dgx",
                builder_model="deepseek-reasoner",
                verifier_model="aitherzeal-35b-dgx",
                closer_model="gemini-4-neon",
                fast_base_url=local_5090,
                local_base_url=local_5090 if disc_url else "https://127.0.0.1:8150/v1",
                architect_base_url=arch_dgx,
                cloud_base_url="https://api.deepseek.com/v1",
                cloud_api_key_env="DEEPSEEK_API_KEY",
                tier2_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                tier2_api_key_env="GEMINI_API_KEY",
                mcts_prospect_k=3,
                critique_stage2_only=True,
                always_frontier_audit=True,
                hosted_fallback_url=hosted_url,
                hosted_api_key=hosted_key,
                offline_mode=rt_ctx["offline"],
                **common_disc,
            )

        base_kw.update(overrides)
        return cls(**base_kw)


@dataclass
class FusionResult:
    final_reply: str
    spec: str
    ignis_passed: bool
    rounds: int
    tool_calls: int
    writes: int
    wall_seconds: float
    events: List[Dict[str, Any]] = field(default_factory=list)
    checkpoint_path: str = ""
    escalated_to: str = ""
    escalation_card_id: str = ""
    handoff_session_id: str = ""
    fairy_decisions: List[Dict[str, Any]] = field(default_factory=list)
    human_guidance_rounds: int = 0
    human_guidance_card_ids: List[str] = field(default_factory=list)
    human_guidance_notes: List[str] = field(default_factory=list)
    mcts_summary: Dict[str, Any] = field(default_factory=dict)
    gate_results: Dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    tokens_by_lane: Dict[str, Dict[str, int]] = field(default_factory=dict)
    artifacts: Dict[str, str] = field(default_factory=dict)


_WORKSPACE_QA_HINT_RE = re.compile(
    r"(?:\brepo(?:sitory)?\b|\bcodebase\b|\bworkspace\b|\bdirectory\b|\bfolder\b"
    r"|\bfile(?:s)?\b|\bthis\s+project\b|\bgit\s+(?:diff|log|status)\b"
    r"|/[\w.-]+/[\w.-]+|\b[\w.-]+\.(?:py|js|ts|tsx|go|rs|java|c|cpp|h|yaml|yml|json|toml|md|sh)\b)",
    re.IGNORECASE,
)


def _is_trivial_qa_prompt(task: str) -> bool:
    txt = (task or "").strip()
    if not txt or len(txt) > 320:
        return False
    return not bool(_WORKSPACE_QA_HINT_RE.search(txt))


class FusionCenter:
    """Native 5-agent cross-family AitherOS Fusion orchestrator (Lyra->Atlas->MCTS->Demiurge->Ignis<->Aither)."""

    def __init__(
        self,
        config: Optional[FusionTeamConfig] = None,
        *,
        on_usage: Optional[Callable[[str, str, int, int, int], None]] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        session_runner: Optional[Callable[..., Awaitable[Tuple[str, Dict[str, Any]]]]] = None,
        chat_runner: Optional[Callable[..., Awaitable[str]]] = None,
    ) -> None:
        self.cfg = config or FusionTeamConfig()
        self._on_usage = on_usage
        self._on_event = on_event
        self._session_runner = session_runner
        self._chat_runner = chat_runner
        self.events: List[Dict[str, Any]] = []
        self._task_cloud_approved: bool = bool(self.cfg.escalation_approved)
        self._fairy_decisions: List[Dict[str, Any]] = []
        self._last_audit_rc: Optional[int] = None
        self._last_audit_output: str = ""
        self._cost_usd: float = 0.0
        self._tokens_by_lane: Dict[str, Dict[str, int]] = {}
        self._artifacts: Dict[str, str] = {}
        self._gate_results: Dict[str, Any] = {}

    def _emit_raw(self, ev: Dict[str, Any]) -> None:
        self.events.append(ev)
        if self._on_event is not None:
            self._on_event(ev)

    def _emit(self, kind: str, **data: Any) -> None:
        ev = {"t": round(time.time(), 2), "kind": kind, **data}
        self._emit_raw(ev)

    def _record_usage(self, lane: str, model: str, in_t: int, cache_t: int, out_t: int) -> None:
        in_i = max(0, int(in_t or 0))
        cache_i = max(0, int(cache_t or 0))
        out_i = max(0, int(out_t or 0))
        usd = _estimate_usd(model, in_i, cache_i, out_i)
        self._cost_usd = round(self._cost_usd + usd, 6)
        row = self._tokens_by_lane.setdefault(
            lane,
            {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0},
        )
        row["input_tokens"] += in_i
        row["cached_tokens"] += cache_i
        row["output_tokens"] += out_i
        if self._on_usage is not None:
            self._on_usage(lane, model, in_i, cache_i, out_i)
        self._emit(
            "turn_usage",
            lane=lane,
            model=model,
            in_tok=in_i,
            cache_tok=cache_i,
            out_tok=out_i,
            usd=round(usd, 5),
        )

    def _is_cost_capped(self) -> bool:
        cap = float(self.cfg.max_trial_cost_usd or 0.0)
        if cap > 0 and self._cost_usd >= cap:
            self._emit("cost_cap_hit", cost_usd=round(self._cost_usd, 4), cap_usd=cap)
            return True
        return False

    def _resolve_task_mode(self, task: str) -> Literal["qa", "triage", "code_edit"]:
        raw = (self.cfg.mode or "").strip().lower()
        if raw == "qa":
            return "qa"
        if raw == "triage":
            return "triage"
        if detect_task_mode(task) == "qa":
            return "qa"
        if _TRIAGE_TASK_RE.search(task or ""):
            return "triage"
        return "code_edit"

    async def _is_git_workspace(self, target: ExecutionTarget) -> bool:
        if isinstance(target, HostWorkspaceTarget):
            return (Path(target.work_dir) / ".git").exists()
        if not self.cfg.enable_mcts_checkpoints and not self.cfg.enable_mcts_planning:
            return False
        rc, out = await target.exec(
            "if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then echo __GIT__; fi",
            timeout=15,
        )
        return rc == 0 and "__GIT__" in (out or "")

    def _should_use_google_ai_plan(self, model: str) -> bool:
        if getattr(self.cfg, "offline_mode", False) or not self.cfg.effective_allow_cloud_egress():
            return False
        low = (model or "").lower()
        if "gemini" not in low:
            return False
        if self.cfg.pinned_base_url or self.cfg.tier2_api_key:
            return False
        if self.cfg._resolve_provider_api_key("GEMINI_API_KEY"):
            return False
        return bool(_google_ai_plan_token_safe())

    def _has_real_cloud_key(self, model: str) -> bool:
        if self.cfg.pinned_base_url:
            return True
        if self._should_use_google_ai_plan(model):
            return True
        base_url, api_key = self._endpoint_for(model)
        if _is_local_url(base_url):
            return True
        if self.cfg.hosted_fallback_url and base_url.rstrip("/") == self.cfg.hosted_fallback_url.rstrip("/"):
            return True
        return bool(api_key and api_key != self.cfg.local_api_key)

    async def _gate_non_local(
        self,
        *,
        lane: str,
        model: str,
        reason: str,
        task_summary: str,
        workspace_dir: str,
        estimated_cost_usd: float = 0.0,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Ping the owner via a Fairy Decision Card before invoking any non-local model.

        Returns ``(action, decision_dict)`` where ``action`` is one of:
        ``"local"`` | ``"approved"`` | ``"stay_local"`` | ``"escalate_antigravity"``.
        """
        if not model:
            return "stay_local", None
        base_url, _ = self._endpoint_for(model)
        if _is_local_url(base_url) and model.lower() != "antigravity":
            return "local", None
        if not self.cfg.effective_allow_cloud_egress():
            self._emit("cloud_blocked_sovereign", lane=lane, target=model)
            return "stay_local", None
        if self._is_cost_capped():
            return "stay_local", None
        if (
            model.lower() != "antigravity"
            and not self._has_real_cloud_key(model)
            and self._session_runner is None
            and self._chat_runner is None
            and self.cfg.escalation_approval_fn is None
        ):
            self._emit("cloud_missing_key_stay_local", lane=lane, target=model)
            return "stay_local", None
        if not self.cfg.require_fairy_approval_for_cloud or self._task_cloud_approved:
            return "approved", None

        from adk.fusion_gate import (
            EscalationDecision,
            async_request_fairy_escalation,
            fairy_gate_env_enabled,
        )

        if not fairy_gate_env_enabled(default=True):
            return "approved", None

        self._emit(
            "fairy_escalation_requested",
            lane=lane,
            target=model,
            estimated_cost_usd=estimated_cost_usd,
            reason=reason[:200],
        )

        if self.cfg.escalation_approval_fn is not None:
            raw_verdict = self.cfg.escalation_approval_fn(
                lane=lane,
                target=model,
                reason=reason,
                task_summary=task_summary,
                workspace_dir=workspace_dir,
                estimated_cost_usd=estimated_cost_usd,
            )
            if asyncio.iscoroutine(raw_verdict):
                raw_verdict = await raw_verdict
            if isinstance(raw_verdict, EscalationDecision):
                verdict = raw_verdict
            elif isinstance(raw_verdict, dict):
                verdict = EscalationDecision(
                    decision=str(raw_verdict.get("decision") or "stay_local"),
                    approved=bool(raw_verdict.get("approved", False)),
                    target=str(raw_verdict.get("target") or model),
                    lane=lane,
                    card_id=str(raw_verdict.get("card_id") or ""),
                    reason=str(raw_verdict.get("reason") or ""),
                )
            elif isinstance(raw_verdict, str):
                key = raw_verdict.strip().lower()
                verdict = EscalationDecision(
                    decision=key,
                    approved=key in ("approve_once", "approve_model", "approve_task", "escalate_antigravity"),
                    target="antigravity" if key == "escalate_antigravity" else model,
                    lane=lane,
                )
            else:
                verdict = EscalationDecision(decision="stay_local", approved=False, target=model, lane=lane)
        else:
            verdict = await async_request_fairy_escalation(
                target=model,
                lane=lane,
                reason=reason,
                task_summary=task_summary,
                local_model=self.cfg.fast_model,
                estimated_cost_usd=estimated_cost_usd,
                workspace_dir=workspace_dir,
                scope_key=f"fusion:{workspace_dir}:{lane}",
                wait=True,
                timeout_s=self.cfg.fairy_approval_timeout_s,
                allow_antigravity=self.cfg.allow_antigravity_escalation,
                allow_task_grant=True,
                agent="copilot-fusion",
                awsh_url=self.cfg.awsh_url,
            )

        vdict = verdict.to_dict()
        self._fairy_decisions.append(vdict)
        self._emit(
            "fairy_escalation_decision",
            lane=lane,
            target=verdict.target,
            decision=verdict.decision,
            approved=verdict.approved,
            card_id=verdict.card_id,
        )
        if verdict.decision == "escalate_antigravity":
            return "escalate_antigravity", vdict
        if verdict.approved:
            if verdict.decision == "approve_task":
                self._task_cloud_approved = True
            return "approved", vdict
        return "stay_local", vdict

    def _endpoint_for(self, model: str, *, prefer_local: bool = False, prefer_tier2: bool = False) -> Tuple[str, str]:
        offline_or_sovereign = bool(
            getattr(self.cfg, "offline_mode", False) or not self.cfg.effective_allow_cloud_egress()
        )
        if self.cfg.pinned_base_url:
            if offline_or_sovereign and not _is_local_url(self.cfg.pinned_base_url):
                return "", ""
            return self.cfg.pinned_base_url.rstrip("/"), (self.cfg.pinned_api_key or self.cfg.local_api_key)
        low = (model or "").lower()
        disc_url = (getattr(self.cfg, "discovered_local_url", "") or "").strip().rstrip("/")
        disc_model = (getattr(self.cfg, "discovered_local_model", "") or "").strip().lower()
        hosted_url = (getattr(self.cfg, "hosted_fallback_url", "") or "").strip().rstrip("/")
        hosted_key = (getattr(self.cfg, "hosted_api_key", "") or "").strip() or "aither-free"
        if disc_model and low == disc_model and disc_url:
            return disc_url, self.cfg.local_api_key
        if "aitherapex" in low:
            apex_env = os.environ.get("AITHER_APEX_URL", "").strip().rstrip("/")
            if apex_env:
                return (apex_env if apex_env.endswith("/v1") else f"{apex_env}/v1"), self.cfg.local_api_key
            if disc_url:
                return disc_url, self.cfg.local_api_key
            return self.cfg.local_base_url.rstrip("/"), self.cfg.local_api_key
        if any(k in low for k in ("qwen4-35b-q4", "aitherzeal-35b-dgx", "aitherzeal-35b-engineer")) and self.cfg.architect_base_url:
            if disc_url and not (os.environ.get("AITHER_DGX_LLAMACPP_URL") or os.environ.get("FUSION_ARCHITECT_URL") or os.environ.get("AITHER_FUSION_ARCHITECT_URL")):
                return disc_url, self.cfg.local_api_key
            if _is_local_url(self.cfg.architect_base_url):
                return self.cfg.architect_base_url.rstrip("/"), self.cfg.local_api_key
        if (prefer_local or low == (self.cfg.fast_model or "").lower()) and getattr(self.cfg, "fast_base_url", ""):
            if disc_url and not (os.environ.get("AITHER_CODER_URL") or os.environ.get("AITHER_AWZEAL35B_URL")):
                return disc_url, self.cfg.local_api_key
            if _is_local_url(self.cfg.fast_base_url) or not offline_or_sovereign:
                fb_u = self.cfg.fast_base_url.rstrip("/")
                if not _is_local_url(fb_u) and "deepseek" in low:
                    ds_k = self.cfg._resolve_provider_api_key("DEEPSEEK_API_KEY")
                    if ds_k:
                        return fb_u, ds_k
                    if hosted_url:
                        return hosted_url, hosted_key
                return fb_u, (getattr(self.cfg, "fast_api_key", "") or self.cfg.local_api_key)
        if "aitherzeal-35b" in low and os.environ.get("AITHER_AWZEAL35B_URL"):
            return _normalize_v1_url(os.environ["AITHER_AWZEAL35B_URL"]), self.cfg.local_api_key
        if prefer_local or any(k in low for k in ("aitherzeal", "aitherapex", "aitherbits", "aithercore", "aithergale", "bonsai", "-5090", "-dgx", "-pool", "aither-fusion")):
            if disc_url:
                return disc_url, self.cfg.local_api_key
            if _is_local_url(self.cfg.local_base_url) or not offline_or_sovereign:
                return self.cfg.local_base_url.rstrip("/"), self.cfg.local_api_key

        if offline_or_sovereign:
            if disc_url:
                return disc_url, self.cfg.local_api_key
            if any(
                k in low
                for k in (
                    "deepseek",
                    "claude-",
                    "anthropic/",
                    "gpt-",
                    "o1-",
                    "o3-",
                    "o4-",
                    "openai/",
                    "gemini-",
                    "google/",
                    "openrouter/",
                )
            ):
                return "", ""
            if getattr(self.cfg, "fast_base_url", "") and _is_local_url(self.cfg.fast_base_url):
                return self.cfg.fast_base_url.rstrip("/"), (getattr(self.cfg, "fast_api_key", "") or self.cfg.local_api_key)
            if _is_local_url(self.cfg.local_base_url):
                return self.cfg.local_base_url.rstrip("/"), self.cfg.local_api_key
            return "", ""

        if any(k in low for k in ("claude-", "anthropic/")):
            ant_key = self.cfg._resolve_provider_api_key("ANTHROPIC_API_KEY")
            if ant_key:
                return "https://api.anthropic.com/v1", ant_key
            or_key = self.cfg._resolve_provider_api_key("OPENROUTER_API_KEY")
            if or_key:
                return "https://openrouter.ai/api/v1", or_key
            if hosted_url:
                return hosted_url, hosted_key
            return "https://api.anthropic.com/v1", self.cfg.local_api_key

        if low.startswith(("gpt-", "o1-", "o3-", "o4-", "openai/")):
            oai_key = self.cfg._resolve_provider_api_key("OPENAI_API_KEY")
            if oai_key:
                return "https://api.openai.com/v1", oai_key
            or_key = self.cfg._resolve_provider_api_key("OPENROUTER_API_KEY")
            if or_key:
                return "https://openrouter.ai/api/v1", or_key
            if hosted_url:
                return hosted_url, hosted_key
            return "https://api.openai.com/v1", self.cfg.local_api_key

        if "deepseek" in low and not low.startswith(("openrouter/",)):
            ds_key = self.cfg._resolve_provider_api_key("DEEPSEEK_API_KEY")
            ds_url = "https://api.deepseek.com/v1"
            if ds_key:
                return ds_url, ds_key
            or_key = self.cfg._resolve_provider_api_key("OPENROUTER_API_KEY")
            if or_key and "openrouter" in (self.cfg.cloud_base_url or ""):
                return "https://openrouter.ai/api/v1", or_key
            if hosted_url:
                return hosted_url, hosted_key
            return ds_url, self.cfg.local_api_key

        if prefer_tier2 or any(k in low for k in ("google/", "gemini-")):
            t2_key = self.cfg.resolved_tier2_key()
            t2_url = self.cfg.tier2_base_url.rstrip("/")
            if "gemini" in low and (not t2_url or "deepseek" in t2_url):
                t2_url = "https://generativelanguage.googleapis.com/v1beta/openai"
                gkey = self.cfg._resolve_provider_api_key("GEMINI_API_KEY")
                if gkey:
                    t2_key = gkey
            if (not t2_url or t2_key == self.cfg.local_api_key) and hosted_url:
                return hosted_url, hosted_key
            return t2_url, t2_key

        c_key = self.cfg.resolved_cloud_key()
        c_url = self.cfg.cloud_base_url.rstrip("/")
        if (not c_url or c_key == self.cfg.local_api_key) and hosted_url:
            return hosted_url, hosted_key
        return c_url, c_key

    def _remap_wire_model(self, model: str, base_url: str) -> str:
        cur = (base_url or "").rstrip("/")
        disc_url = (getattr(self.cfg, "discovered_local_url", "") or "").rstrip("/")
        disc_model = (getattr(self.cfg, "discovered_local_model", "") or "").strip()
        if disc_url and cur == disc_url and disc_model:
            offline_or_sovereign = bool(
                getattr(self.cfg, "offline_mode", False) or not self.cfg.effective_allow_cloud_egress()
            )
            if offline_or_sovereign or (model or "").lower().startswith(("aitherzeal", "aither-zeal")):
                return disc_model
        hosted_url = (getattr(self.cfg, "hosted_fallback_url", "") or "").rstrip("/")
        if hosted_url and cur == hosted_url:
            low = (model or "").strip().lower()
            if low in {
                "aither-fusion",
                "aither-fusion-sovereign",
                "aither-fusion-balanced",
                "aither-fusion-fast",
                "aither-fusion-max",
                "aitherzeal-35b",
                "aitherbits-4b-v2",
            }:
                return model
            return "aither-fusion-max" if (self.cfg.preset or "").strip().lower() == "max" else "aither-fusion"
        return model

    async def _invoke_chat(
        self,
        lane: str,
        model: str,
        system: str,
        user: str,
        *,
        max_tokens: int = 4096,
        timeout: float = 120.0,
        thinking: bool = False,
        prefer_local: bool = False,
        effort: Optional[int] = None,
    ) -> str:
        if self._chat_runner is not None:
            sig_p = set(_inspect.signature(self._chat_runner).parameters)
            kw: Dict[str, Any] = dict(
                max_tokens=max_tokens,
                timeout=timeout,
                thinking=thinking,
                prefer_local=prefer_local,
            )
            if "effort" in sig_p and effort is not None:
                kw["effort"] = effort
            return await self._chat_runner(lane, model, system, user, **kw)
        return await self._one_shot(
            lane,
            model,
            system,
            user,
            max_tokens=max_tokens,
            timeout=timeout,
            thinking=thinking,
            prefer_local=prefer_local,
            effort=effort,
        )

    async def _invoke_specialist(
        self,
        *,
        lane: str,
        persona: str,
        model: str,
        prompt: str,
        target: ExecutionTarget,
        tool_loops: int,
        budget_s: float,
        fast_no_think: bool = False,
        read_only: bool = False,
        read_only_repo: bool = False,
        mode: str = "code_edit",
        lane_effort: Optional[int] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        if self._session_runner is not None:
            sig_s = set(_inspect.signature(self._session_runner).parameters)
            kw: Dict[str, Any] = dict(
                lane=lane,
                persona=persona,
                model=model,
                prompt=prompt,
                target=target,
                tool_loops=tool_loops,
                budget_s=budget_s,
                fast_no_think=fast_no_think,
                read_only=read_only,
                read_only_repo=read_only_repo,
                mode=mode,
            )
            if "lane_effort" in sig_s and lane_effort is not None:
                kw["lane_effort"] = lane_effort
            return await self._session_runner(**kw)
        sig_params = set(_inspect.signature(self._run_specialist).parameters)
        extra_kw: Dict[str, Any] = {}
        if "read_only_repo" in sig_params:
            extra_kw["read_only_repo"] = read_only_repo
        if "mode" in sig_params:
            extra_kw["mode"] = mode
        if "lane_effort" in sig_params and lane_effort is not None:
            extra_kw["lane_effort"] = lane_effort
        return await self._run_specialist(
            lane=lane,
            persona=persona,
            model=model,
            prompt=prompt,
            target=target,
            tool_loops=tool_loops,
            budget_s=budget_s,
            fast_no_think=fast_no_think,
            read_only=read_only,
            **extra_kw,
        )

    def _local_zeal_fallback_endpoint(self, current_base_url: str) -> Optional[Tuple[str, str, str]]:
        """Return ``(v1_url, api_key, model)`` for live local 5090 ``aitherzeal-35b``, Spark :8124,
        discovered CPU OpenAI server, or hosted ``mcp.aitherium.com`` fallback."""
        cur = (current_base_url or "").rstrip("/")
        if not cur:
            return None
        arch_url = (getattr(self.cfg, "architect_base_url", "") or "").rstrip("/")
        disc_url = (getattr(self.cfg, "discovered_local_url", "") or "").rstrip("/")
        disc_model = (getattr(self.cfg, "discovered_local_model", "") or "").strip() or "aitherzeal-35b"
        hosted_url = (getattr(self.cfg, "hosted_fallback_url", "") or "").rstrip("/")
        hosted_key = (getattr(self.cfg, "hosted_api_key", "") or "").strip() or "aither-free"

        # If Spark :8125 is offline, fail over to live Spark :8124 (aitherzeal-35b-engineer-mixed) first
        if ":8125" in cur:
            spark_8124 = _normalize_v1_url(
                os.environ.get("AITHER_POOL_LLAMACPP_URL") or "http://100.64.0.1:8124"
            )
            if spark_8124 and spark_8124 != cur:
                return spark_8124, self.cfg.local_api_key, "aitherzeal-35b-engineer-mixed"
        is_dgx = (
            any(tok in cur for tok in (":8124", ":8125", ":8131", "100.64.0.1"))
            or (bool(arch_url) and cur == arch_url)
        )
        if is_dgx:
            env_local = os.environ.get("AITHER_AWZEAL35B_URL", "").strip().rstrip("/")
            if env_local:
                fb_url = env_local if env_local.endswith("/v1") else f"{env_local}/v1"
                if fb_url != cur:
                    return fb_url, self.cfg.local_api_key, "aitherzeal-35b"
            if disc_url and disc_url != cur:
                return disc_url, self.cfg.local_api_key, disc_model
            if getattr(self.cfg, "fast_base_url", "") and self.cfg.fast_base_url.rstrip("/") != cur:
                fb_url = self.cfg.fast_base_url.rstrip("/")
                if not any(tok in fb_url for tok in (":8126", ":8150")) or not hosted_url or not self.cfg.effective_allow_cloud_egress():
                    return fb_url, self.cfg.local_api_key, "aitherzeal-35b"
            if self.cfg.local_base_url.rstrip("/") != cur:
                fb_url = self.cfg.local_base_url.rstrip("/")
                if not any(tok in fb_url for tok in (":8126", ":8150")) or not hosted_url or not self.cfg.effective_allow_cloud_egress():
                    return fb_url, self.cfg.local_api_key, "aitherzeal-35b"

        if disc_url and disc_url != cur and _is_local_url(cur):
            return disc_url, self.cfg.local_api_key, disc_model

        if (
            hosted_url
            and cur != hosted_url
            and _is_local_url(cur)
            and self.cfg.effective_allow_cloud_egress()
            and not getattr(self.cfg, "offline_mode", False)
        ):
            virt = "aither-fusion-max" if (self.cfg.preset or "").strip().lower() == "max" else "aither-fusion"
            return hosted_url, hosted_key, virt
        return None

    async def _one_shot(
        self,
        lane: str,
        model: str,
        system: str,
        user: str,
        *,
        max_tokens: int = 4096,
        timeout: float = 120.0,
        thinking: bool = False,
        prefer_local: bool = False,
        effort: Optional[int] = None,
    ) -> str:
        if self._should_use_google_ai_plan(model):
            from adk.llm.base import Message as _GapMessage
            from adk.llm.google_ai_plan import GoogleAIPlanProvider

            gap = GoogleAIPlanProvider(default_model=model)
            resp = await gap.chat(
                [_GapMessage(role="system", content=system), _GapMessage(role="user", content=user)],
                model=model,
                max_tokens=max_tokens,
                effort=effort,
            )
            self._record_usage(
                lane,
                model,
                int(getattr(resp, "prompt_tokens", 0) or 0),
                int(getattr(resp, "cache_read_tokens", 0) or 0),
                int(getattr(resp, "completion_tokens", 0) or 0),
            )
            return _strip_thinking(str(getattr(resp, "content", "") or ""))

        base_url, api_key = self._endpoint_for(model, prefer_local=prefer_local)
        if not base_url or (
            (getattr(self.cfg, "offline_mode", False) or not self.cfg.effective_allow_cloud_egress())
            and not _is_local_url(base_url)
        ):
            self._emit("cloud_blocked_offline", lane=lane, model=model, base_url=base_url)
            raise RuntimeError(
                f"Offline/sovereign mode blocks non-local endpoint {base_url!r} for model {model!r}"
            )
        wire_model = self._remap_wire_model(model, base_url)
        is_local = (not bool(self.cfg.pinned_base_url)) and _is_local_url(base_url)
        sampling = model_sampling_params(model, thinking=thinking)
        body: Dict[str, Any] = {
            "model": wire_model,
            "max_tokens": max_tokens,
            **sampling,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if self.cfg.reasoning_effort:
            body["reasoning_effort"] = self.cfg.reasoning_effort
        if is_local:
            body["priority"] = "interactive"
            eff = int(effort) if effort is not None else (6 if thinking else 2)
            if thinking:
                try:
                    from adk.llm.openai_compat import _effort_to_reasoning_budget

                    rb = _effort_to_reasoning_budget(eff, max_tokens) or 1024
                except Exception:  # noqa: BLE001
                    rb = 1024
                body["reasoning_budget"] = rb
                body["reasoning_budget_tokens"] = rb
                body["chat_template_kwargs"] = {"enable_thinking": True}
            else:
                body["reasoning_budget"] = 0
                body["reasoning_budget_tokens"] = 0
                body["chat_template_kwargs"] = {"enable_thinking": False}
            body["metadata"] = {
                "effort": eff,
                "priority": "user",
                "enable_thinking": bool(thinking),
                "source": f"fusion:{lane}",
            }
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
        if is_local:
            headers["X-Priority"] = "critical"
            headers["X-Caller-Priority"] = "0"

        fb = self._local_zeal_fallback_endpoint(base_url)
        dgx_cap = float(os.environ.get("AITHER_FUSION_DGX_TIMEOUT_S", "35.0") or 35.0)
        attempt_timeout = min(timeout, dgx_cap) if fb is not None else timeout

        async def _post(u: str, b: Dict[str, Any], h: Dict[str, str], t_s: float) -> Dict[str, Any]:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(t_s, connect=5.0),
                verify=_tls_verify_for(u),
            ) as client:
                r = await client.post(f"{u}/chat/completions", json=b, headers=h)
                r.raise_for_status()
                return r.json()

        try:
            payload = await _post(base_url, body, headers, attempt_timeout)
        except (httpx.TransportError, httpx.HTTPStatusError, asyncio.TimeoutError) as exc:
            status = getattr(getattr(exc, "response", None), "status_code", 0)
            if fb is None or (status and status < 500 and status != 404):
                raise
            fb_url, fb_key, fb_model = fb
            self._emit(
                "dgx_failover",
                lane=lane,
                from_url=base_url,
                to_url=fb_url,
                from_model=model,
                to_model=fb_model,
                error=f"{type(exc).__name__}: {exc}"[:180],
            )
            base_url, api_key, model = fb_url, fb_key, fb_model
            body = dict(body, model=model)
            headers = dict(headers, Authorization=f"Bearer {api_key}")
            payload = await _post(base_url, body, headers, timeout)

        usage = payload.get("usage") or {}
        details = usage.get("prompt_tokens_details") or {}
        self._record_usage(
            lane,
            model,
            int(usage.get("prompt_tokens") or 0),
            int(usage.get("cached_tokens") or details.get("cached_tokens") or 0),
            int(usage.get("completion_tokens") or 0),
        )
        msg = (payload.get("choices") or [{}])[0].get("message") or {}
        text = _strip_thinking(str(msg.get("content") or ""))
        if not text.strip():
            reasoning = str(msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
            if reasoning and is_local and thinking:
                retry_body = dict(body)
                retry_body["reasoning_budget"] = 0
                retry_body["reasoning_budget_tokens"] = 0
                retry_body["chat_template_kwargs"] = {"enable_thinking": False}
                if isinstance(retry_body.get("metadata"), dict):
                    retry_body["metadata"] = dict(retry_body["metadata"], enable_thinking=False)
                retry_body["messages"] = list(body["messages"]) + [
                    {
                        "role": "user",
                        "content": (
                            "Output ONLY the final answer directly (no thinking). "
                            f"Prior reasoning notes:\n{reasoning[-1500:]}"
                        ),
                    }
                ]
                try:
                    p2 = await _post(base_url, retry_body, headers, min(timeout, 60.0))
                    m2 = (p2.get("choices") or [{}])[0].get("message") or {}
                    t2 = _strip_thinking(str(m2.get("content") or ""))
                    if t2.strip():
                        text = t2
                except Exception:  # noqa: BLE001
                    pass
        return text

    def _bind_target_tools(
        self,
        agent: Any,
        target: ExecutionTarget,
        *,
        read_only: bool = False,
        read_only_repo: bool = False,
        mode: str = "code_edit",
    ) -> Dict[str, Any]:
        state: Dict[str, Any] = {
            "calls": 0,
            "writes": 0,
            "answer_submitted": False,
            "trace": [],
            "command_log": [],
            "command_outputs": [],
        }

        def _record_cmd(tool_name: str, command: str, rc: int, output: str = "") -> None:
            entry = {
                "seq": state["calls"],
                "tool": tool_name,
                "command": (command or "")[:400],
                "exit_code": int(rc),
            }
            if len(state["command_log"]) < 256:
                state["command_log"].append(entry)
            else:
                state["command_log"] = state["command_log"][:128] + state["command_log"][129:] + [entry]
            out_txt = output or ""
            if len(out_txt) > 2400:
                out_txt = out_txt[:500] + "\n... [truncated] ...\n" + out_txt[-1850:]
            out_entry = {
                "seq": state["calls"],
                "tool": tool_name,
                "command": (command or "")[:400],
                "exit_code": int(rc),
                "output": out_txt,
            }
            if len(state["command_outputs"]) < 16:
                state["command_outputs"].append(out_entry)
            else:
                state["command_outputs"] = state["command_outputs"][:4] + state["command_outputs"][-11:] + [out_entry]

        def _bump(name: str, is_write: bool = False, summary: str = "") -> None:
            state["calls"] += 1
            if is_write:
                state["writes"] += 1
            if summary and len(state["trace"]) < 24:
                state["trace"].append(f"{name}: {summary[:140]}")

        _PATH_PREAMBLE = (
            'export PATH="./node_modules/.bin:/app/node_modules/.bin:/usr/local/go/bin:/go/bin:/root/go/bin:/usr/local/cargo/bin:'
            '/root/.cargo/bin:/opt/conda/bin:/usr/local/sbin:/usr/local/bin:$PATH"; '
        )

        async def shell_exec(command: str, timeout: int = 180) -> str:
            _bump("shell_exec", is_write=(not read_only and not read_only_repo and mode not in ("qa", "triage")), summary=command)
            t = max(5, min(int(timeout or 180), 900))
            rc, out = await target.exec(f"timeout {t} bash -lc {shlex.quote(_PATH_PREAMBLE + command)}", timeout=t + 30)
            _record_cmd("shell_exec", command, rc, out)
            return json.dumps({"exit_code": rc, "output": _short(out, 16000)})

        async def file_read(path: str, start_line: int = 1, max_lines: int = 400, end_line: Optional[int] = None) -> str:
            s = max(1, int(start_line or 1))
            e = min(s + 1199, int(end_line)) if (end_line is not None and int(end_line) >= s) else s + max(1, min(int(max_lines or 400), 1200)) - 1
            _bump("file_read", summary=f"{path}:{s}-{e}")
            rc, out = await target.exec(f"nl -ba {shlex.quote(path)} | sed -n '{s},{e}p'", timeout=60)
            if rc != 0 and not out.strip():
                return json.dumps({"error": f"cannot read {path} (rc={rc})"})
            return _short(out, 48000)

        async def grep_files(pattern: str, path: str = ".", max_hits: int = 60) -> str:
            _bump("grep_files", summary=f"{pattern} in {path}")
            lim = max(1, min(int(max_hits or 60), 150))
            cmd = (
                f"(rg -n --glob '!.git/**' --glob '!node_modules/**' {shlex.quote(pattern)} {shlex.quote(path or '.')} 2>/dev/null "
                f"|| grep -rnE --exclude-dir=.git --exclude-dir=node_modules {shlex.quote(pattern)} {shlex.quote(path or '.')} 2>/dev/null) | head -n {lim}"
            )
            _, out = await target.exec(cmd, timeout=60)
            return _short(out or "(no matches)", 10000)

        async def file_write(path: str, content: str) -> str:
            if read_only_repo:
                norm_p = os.path.normpath(path or "")
                if not (norm_p == "/tmp" or norm_p.startswith("/tmp/")):
                    return json.dumps({"error": f"read_only_repo: verifier cannot write {path!r} inside repository; write audit scripts only under /tmp/."})
                _bump("file_write", is_write=False, summary=path)
            else:
                _bump("file_write", is_write=True, summary=path)
            rc, out = await target.write_file(path, content)
            return f"wrote {len(content)} chars to {path}" if rc == 0 else json.dumps({"error": out[:200]})

        async def file_edit(path: str, old: str, new: str) -> str:
            _bump("file_edit", is_write=True, summary=path)
            rc, cur = await target.exec(f"cat {shlex.quote(path)}", timeout=60)
            if rc != 0:
                return json.dumps({"error": f"cannot read {path}"})
            cnt = cur.count(old)
            if cnt != 1:
                return json.dumps({"error": f"old text must match once; matched {cnt}"})
            rc2, out2 = await target.write_file(path, cur.replace(old, new, 1))
            return f"edited {path}" if rc2 == 0 else json.dumps({"error": out2[:200]})

        async def run_tests(command: str = "pytest -q", timeout: int = 300) -> str:
            _bump("run_tests", summary=command)
            t = max(10, min(int(timeout or 300), 900))
            rc, out = await target.exec(f"timeout {t} bash -lc {shlex.quote(_PATH_PREAMBLE + command)}", timeout=t + 30)
            _record_cmd("run_tests", command, rc, out)
            return json.dumps({"exit_code": rc, "output": _short(out, 16000)})

        async def notes_append(text: str) -> str:
            _bump("notes_append")
            if read_only:
                state.setdefault("notes", []).append(str(text or "")[:1000])
                return "noted (read-only)"
            await target.exec(
                f"mkdir -p {shlex.quote(self.cfg.state_dir)} && printf '%s\\n' {shlex.quote(text or '')} >> {shlex.quote(self.cfg.state_dir)}/NOTES.md",
                timeout=30,
            )
            return "noted"

        async def submit_final_answer(answer: str) -> str:
            _bump("submit_final_answer")
            wrapped = wrap_final_answer(answer)
            if not wrapped:
                return "REJECTED: empty final answer"
            try:
                rc, out = await target.write_file(QA_ANSWER_PATH, wrapped)
            except Exception as exc:  # noqa: BLE001 — read-only HostWorkspaceTarget capability token
                state["answer_submitted"] = True
                self._artifacts["qa_answer_inline"] = wrapped
                self._emit("qa_answer_inline_recorded", reason=str(exc)[:160])
                return f"recorded final answer in memory (read-only target: {type(exc).__name__})"
            if rc == 0:
                state["answer_submitted"] = True
                self._artifacts["qa_answer"] = QA_ANSWER_PATH
                return f"wrote {len(wrapped)} bytes to {QA_ANSWER_PATH}"
            # Fall back to inline capture when Harbor /logs/agent path is unavailable on host target
            state["answer_submitted"] = True
            self._artifacts["qa_answer_inline"] = wrapped
            return f"recorded final answer in memory ({out[:160]})"

        tools: List[Tuple[Any, str]] = [
            (shell_exec, "Run a bash command inside the target workspace."),
            (file_read, "Read numbered lines of a file in the target workspace."),
            (grep_files, "Regex search across files (skips .git and node_modules)."),
            (notes_append, "Append findings to scratch NOTES.md."),
        ]
        if mode == "qa":
            tools.append((submit_final_answer, f"Write final QnA answer to {QA_ANSWER_PATH} wrapped in {QA_TAG} tags."))
        elif read_only_repo:
            tools.extend([
                (file_write, "Create or overwrite a scratch audit script strictly under /tmp/ (repository is read-only)."),
                (run_tests, "Run a test/verification shell command inside the target workspace."),
            ])
        elif not read_only:
            tools.extend([
                (file_write, "Create or overwrite a file in the target workspace."),
                (file_edit, "Replace one exact occurrence of old with new in a file."),
                (run_tests, "Run a test/verification shell command inside the target workspace."),
            ])
        for fn, desc in tools:
            agent.tools.register(fn, name=fn.__name__, description=desc)
        if bool(self.cfg.enable_rea_tools) or str(self.cfg.mode or "").strip().lower() in ("clean_room", "rea_reconstruct", "rea"):
            try:
                from adk.toolpacks.rea.tools import (
                    rea_clean_room_evaluate,
                    rea_invoke,
                    rea_ledger_close,
                    rea_stage_target,
                    rea_toolchain_status,
                )

                for rea_fn, rea_desc in (
                    (rea_toolchain_status, "Probe the 20-repo 5-category REA reverse-engineering toolchain."),
                    (rea_stage_target, "Stage an authorized target artifact into aitheros-rea /work/targets/."),
                    (rea_invoke, "Invoke a policy-gated REA tool (Ghidra/jadx/apktool/rizin/etc.) against an authorized target."),
                    (rea_ledger_close, "Fail-closed REA reconstruction obligation ledger verifier."),
                    (rea_clean_room_evaluate, "Evaluate workspace clean-room obligations and report done|iterate."),
                ):
                    agent.tools.register(rea_fn, name=rea_fn.__name__, description=rea_desc)
            except Exception:  # noqa: BLE001
                pass
        return state

    async def _run_specialist(
        self,
        *,
        lane: str,
        persona: str,
        model: str,
        prompt: str,
        target: ExecutionTarget,
        tool_loops: int,
        budget_s: float,
        fast_no_think: bool = False,
        read_only: bool = False,
        read_only_repo: bool = False,
        mode: str = "code_edit",
        lane_effort: Optional[int] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        from adk.agent import AitherAgent

        use_gap = self._should_use_google_ai_plan(model)
        base_url, api_key = self._endpoint_for(model, prefer_local=fast_no_think)
        if not use_gap and (
            not base_url
            or (
                (getattr(self.cfg, "offline_mode", False) or not self.cfg.effective_allow_cloud_egress())
                and not _is_local_url(base_url)
            )
        ):
            self._emit("cloud_blocked_offline", lane=lane, model=model, base_url=base_url)
            raise RuntimeError(
                f"Offline/sovereign mode blocks non-local endpoint {base_url!r} for model {model!r}"
            )
        wire_model = model if use_gap else self._remap_wire_model(model, base_url)
        is_local = (not use_gap) and (not bool(self.cfg.pinned_base_url)) and _is_local_url(base_url)
        _prev_max_loops = os.environ.get("ADK_MAX_TOOL_LOOPS")
        _prev_max_tokens = os.environ.get("ADK_TOOL_MAX_TOKENS")
        os.environ["ADK_MAX_TOOL_LOOPS"] = str(tool_loops)
        if not is_local:
            os.environ["ADK_TOOL_MAX_TOKENS"] = "24576"

        import inspect as _inspect
        if "sandbox_only" in _inspect.signature(AitherAgent.__init__).parameters:
            agent = AitherAgent(persona, sandbox_only=True)
        else:
            agent = AitherAgent(persona)
            if hasattr(agent, "_tools") and isinstance(agent._tools, dict):
                agent._tools.clear()
        agent.tool_selection = "all"
        if hasattr(agent, "_tool_sel") and agent._tool_sel is not None and hasattr(agent._tool_sel, "mode"):
            agent._tool_sel.mode = "all"
        if hasattr(agent, "prefix_cache_stable"):
            agent.prefix_cache_stable = False
        if use_gap:
            agent.switch_backend("google-ai-plan", model=wire_model)
        else:
            agent.switch_backend("vllm", base_url=base_url, model=wire_model)
        provider = getattr(agent.llm, "_provider", None)
        fb_spec = self._local_zeal_fallback_endpoint(base_url)
        if provider is not None:
            if hasattr(provider, "_timeout"):
                if fb_spec is not None:
                    _turn_cap = float(os.environ.get("AITHER_FUSION_DGX_TURN_TIMEOUT_S", "30.0") or 30.0)
                    provider._timeout = float(min(max(20.0, _turn_cap), max(1.0, budget_s)))
                else:
                    provider._timeout = float(min(1800.0, max(min(budget_s, 120.0), budget_s)))
            if hasattr(provider, "_deadline_monotonic"):
                provider._deadline_monotonic = time.monotonic() + max(0.5, float(budget_s))
            if hasattr(provider, "api_key"):
                provider.api_key = api_key
            if hasattr(provider, "_verify"):
                provider._verify = _tls_verify_for(base_url)
            if is_local and hasattr(provider, "_stream_chat"):
                provider._stream_chat = False
            if is_local and hasattr(provider, "_priority"):
                provider._priority = "interactive"
            if is_local:
                eff = int(lane_effort) if lane_effort is not None else (2 if fast_no_think else 7)
                _lane_lora = (
                    (self.cfg.lora_adapter_by_lane or {}).get(lane, "").strip()
                    if self.cfg.enable_specialist_lora
                    and any(k in str(model or "").lower() for k in ("aitherzeal", "aither-zeal", "qwen4"))
                    else ""
                )
                if fast_no_think:
                    if hasattr(provider, "_ctk_by_model"):
                        provider._ctk_by_model = {model.lower(): {"enable_thinking": False}}
                    orig_pchat = getattr(provider, "chat", None)
                    if orig_pchat is not None:
                        async def _fast_chat(*a: Any, **kw: Any) -> Any:
                            kw["reasoning_budget"] = 0
                            kw["effort"] = min(eff, 2)
                            kw["max_tokens"] = min(int(kw.get("max_tokens") or 4096), 4096)
                            return await orig_pchat(*a, **kw)
                        provider.chat = _fast_chat
                    if _lane_lora:
                        orig_fast_post = getattr(provider, "_post_with_retry", None)
                        if orig_fast_post is not None:
                            async def _fast_lora_post(
                                client: Any,
                                url: str,
                                payload: Dict[str, Any],
                                _orig: Any = orig_fast_post,
                                _ll: str = _lane_lora,
                                _ls: float = float(self.cfg.lora_scale),
                            ) -> Any:
                                prepared = dict(payload)
                                md = dict(prepared.get("metadata") or {}) if isinstance(prepared.get("metadata"), dict) else {}
                                _rl_map = getattr(self.cfg, "role_loras", None) or {}
                                _rl_adapter = _rl_map.get(persona.lower()) or _rl_map.get(lane.lower()) or ""
                                if _rl_adapter and "aitherzeal" in model.lower():
                                    md.setdefault("lora_adapter", _rl_adapter)
                                md.setdefault("lora_adapter", _ll)
                                md.setdefault("lora_scale", _ls)
                                _wd_low = str(getattr(target, "work_dir", "") or "").lower()
                                if not any(k in _wd_low for k in ("aitheros", "aitherzero", "awdk")):
                                    md.setdefault("stack_rules", False)
                                if any(k in str(model or "").lower() for k in ("aitherzeal", "aither-zeal", "qwen4")):
                                    _pin_k = int(os.environ.get("AITHER_FUSION_MOE_TOPK", "8") or 8)
                                    prepared.setdefault("moe_top_k", _pin_k)
                                    prepared.setdefault("moe_eq4_rescale", _pin_k >= 16)
                                    md.setdefault("moe_top_k", _pin_k)
                                    md.setdefault("moe_eq4_rescale", _pin_k >= 16)
                                prepared["metadata"] = md
                                return await _orig(client, url, prepared)
                            provider._post_with_retry = _fast_lora_post
                else:
                    # Six Pillars Intent/Effort + ThinkGate dynamic local thinking:
                    # - Initial planning & failure/traceback turns THINK with L1-L10
                    #   reasoning_budget_tokens (and dynamically escalate effort on
                    #   tool/test failures).
                    # - Routine successful tool follow-ups (clean read/grep/edit/exit 0)
                    #   shed thinking so local 35B models stay fast and crisp.
                    # - Empty content after thinking auto-recovers once with no-think.
                    if hasattr(provider, "_ctk_by_model") and isinstance(provider._ctk_by_model, dict):
                        provider._ctk_by_model = {
                            k: v for k, v in provider._ctk_by_model.items()
                            if not (k in model.lower() and isinstance(v, dict) and v.get("enable_thinking") is False)
                        }
                    tg_state: Dict[str, int] = {"effort": max(4, min(10, eff))}
                    orig_post = getattr(provider, "_post_with_retry", None)
                    if orig_post is not None:
                        async def _thinkgate_post(client: Any, url: str, payload: Dict[str, Any], _orig: Any = orig_post) -> Any:
                            prepared = dict(payload)
                            msgs = prepared.get("messages") or []
                            no_think, reason = _fusion_tool_turn_think_decision(msgs)
                            cur_eff = int(tg_state["effort"])
                            if reason == "tool_failure_think":
                                cur_eff = min(10, max(cur_eff + 1, 7))
                                tg_state["effort"] = cur_eff
                            md = dict(prepared.get("metadata") or {}) if isinstance(prepared.get("metadata"), dict) else {}
                            _rl_map = getattr(self.cfg, "role_loras", None) or {}
                            _is_ignis_lane = persona.lower() == "ignis" or lane.lower().startswith("ignis")
                            _rl_adapter = (
                                _rl_map.get("ignis")
                                if _is_ignis_lane
                                else (_rl_map.get(persona.lower()) or _rl_map.get(lane.lower()))
                            ) or ""
                            if _rl_adapter and "aitherzeal" in model.lower():
                                md.setdefault("lora_adapter", _rl_adapter)
                            if _is_ignis_lane:
                                no_think = False
                                cur_eff = max(cur_eff, 7)
                            if no_think or cur_eff <= 3:
                                prepared["chat_template_kwargs"] = {"enable_thinking": False}
                                prepared["reasoning_budget"] = 0
                                prepared["reasoning_budget_tokens"] = 0
                                md["effort"] = cur_eff
                                md["enable_thinking"] = False
                                md["tool_turn"] = bool(no_think)
                            else:
                                max_t = max(int(prepared.get("max_tokens") or 8192), 8192)
                                try:
                                    from adk.llm.openai_compat import _effort_to_reasoning_budget

                                    rb = _effort_to_reasoning_budget(cur_eff, max_t) or 2048
                                except Exception:  # noqa: BLE001
                                    rb = 2048
                                prepared["chat_template_kwargs"] = {"enable_thinking": True}
                                prepared["reasoning_budget"] = rb
                                prepared["reasoning_budget_tokens"] = rb
                                prepared["max_tokens"] = max(max_t, min(16384, rb + 1024))
                                md["effort"] = cur_eff
                                md["enable_thinking"] = True
                                md["tool_turn"] = False
                            if _lane_lora:
                                md.setdefault("lora_adapter", _lane_lora)
                                md.setdefault("lora_scale", float(self.cfg.lora_scale))
                            _wd_low = str(getattr(target, "work_dir", "") or "").lower()
                            if not any(k in _wd_low for k in ("aitheros", "aitherzero", "awdk")):
                                md.setdefault("stack_rules", False)
                            # Pin MoE top-k constant across all turns of a local awzeal-d
                            # multi-turn agent lane so p1_effort_escalated (L4 -> L7..L10)
                            # never flips k=8 <-> k=16 mid-session (which busts awzeal-d
                            # Prefix-KV from token 0 and doubles Spark GB10 prefill latency).
                            if any(k in str(model or "").lower() for k in ("aitherzeal", "aither-zeal", "qwen4")):
                                _pin_k = int(os.environ.get("AITHER_FUSION_MOE_TOPK", "8") or 8)
                                prepared.setdefault("moe_top_k", _pin_k)
                                prepared.setdefault("moe_eq4_rescale", _pin_k >= 16)
                                md.setdefault("moe_top_k", _pin_k)
                                md.setdefault("moe_eq4_rescale", _pin_k >= 16)
                            prepared["metadata"] = md
                            resp = await _orig(client, url, prepared)
                            try:
                                data = resp.json()
                                choice = (data.get("choices") or [{}])[0] if isinstance(data, dict) else {}
                                msg = choice.get("message") if isinstance(choice, dict) else {}
                                if isinstance(msg, dict):
                                    txt = str(msg.get("content") or "")
                                    txt_visible = _strip_thinking(txt)
                                    tcs = msg.get("tool_calls") or []
                                    reas = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
                                    if not reas.strip() and txt.strip() and not txt_visible:
                                        reas = txt
                                    fr = str(choice.get("finish_reason") or "")
                                    if not txt_visible.strip() and not tcs:
                                        rec_payload = dict(prepared)
                                        rec_payload["chat_template_kwargs"] = {"enable_thinking": False}
                                        rec_payload["reasoning_budget"] = 0
                                        rec_payload["reasoning_budget_tokens"] = 0
                                        rec_payload["max_tokens"] = min(4096, max(512, int(prepared.get("max_tokens") or 1024)))
                                        rec_md = dict(md)
                                        rec_md["enable_thinking"] = False
                                        rec_md["empty_content_recovery"] = True
                                        rec_payload["metadata"] = rec_md
                                        rec_msgs = [dict(m) if isinstance(m, dict) else m for m in msgs]
                                        nudge = (
                                            "Your previous turn exhausted its thinking budget without emitting a tool call or reply. "
                                            "Immediately emit your next tool call or final reply directly (no <think>):\n\n"
                                            + reas.strip()[-1800:]
                                            if reas.strip()
                                            else "Your previous turn returned empty content. Immediately emit your next tool call or final reply directly (no <think>)."
                                        )
                                        rec_msgs.append({"role": "user", "content": nudge})
                                        rec_payload["messages"] = rec_msgs
                                        resp2 = await _orig(client, url, rec_payload)
                                        d2 = resp2.json()
                                        m2 = ((d2.get("choices") or [{}])[0]).get("message") or {}
                                        if _strip_thinking(str(m2.get("content") or "")) or (m2.get("tool_calls") or []):
                                            return resp2
                            except Exception:  # noqa: BLE001
                                pass
                            return resp
                        provider._post_with_retry = _thinkgate_post
                    orig_pchat = getattr(provider, "chat", None)
                    if orig_pchat is not None:
                        async def _effort_chat(*a: Any, _eff: int = eff, **kw: Any) -> Any:
                            kw.setdefault("effort", _eff)
                            kw["max_tokens"] = max(int(kw.get("max_tokens") or 8192), 8192)
                            return await orig_pchat(*a, **kw)
                        provider.chat = _effort_chat

        state = self._bind_target_tools(
            agent,
            target,
            read_only=read_only,
            read_only_repo=read_only_repo,
            mode=mode,
        )

        in_hook = False
        for mname in ("chat", "chat_with_continuation"):
            orig = getattr(agent.llm, mname, None)
            if orig is None:
                continue

            async def _metered(*a: Any, _orig: Any = orig, **kw: Any) -> Any:
                nonlocal in_hook
                if in_hook:
                    return await _orig(*a, **kw)
                in_hook = True
                try:
                    res = await _orig(*a, **kw)
                finally:
                    in_hook = False
                in_t = int(getattr(res, "prompt_tokens", 0) or 0)
                out_t = int(getattr(res, "completion_tokens", 0) or 0)
                cache_t = int(getattr(res, "cache_read_tokens", 0) or 0)
                if in_t or out_t:
                    self._record_usage(lane, model, in_t, cache_t, out_t)
                return res

            setattr(agent.llm, mname, _metered)

        reply = ""
        chat_kw: Dict[str, Any] = {}
        if lane_effort is not None:
            chat_kw["effort"] = int(lane_effort)
        spec_timeout = (
            max(min(budget_s, 45.0), min(budget_s, float(os.environ.get("AITHER_FUSION_DGX_TIMEOUT_S", "75.0") or 75.0)))
            if fb_spec is not None
            else max(1.0, budget_s)
        )
        try:
            resp = await asyncio.wait_for(agent.chat(prompt, **chat_kw), timeout=spec_timeout)
            reply = _extract_agent_reply(resp)
        except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
            state["error"] = f"{type(exc).__name__}: {exc}"[:200]
            if isinstance(exc, asyncio.TimeoutError):
                state["timed_out"] = True
            self._emit("specialist_error", lane=lane, model=model, error=state["error"])
            _can_failover = (
                fb_spec is not None
                and not reply.strip()
                and (state.get("calls", 0) == 0 or read_only or read_only_repo or mode in ("qa", "triage"))
            )
            if _can_failover:
                fb_url, fb_key, fb_model = fb_spec
                self._emit(
                    "dgx_failover",
                    lane=lane,
                    from_url=base_url,
                    to_url=fb_url,
                    from_model=model,
                    to_model=fb_model,
                    error=f"{type(exc).__name__}: {exc}"[:180],
                )
                agent.switch_backend("vllm", base_url=fb_url, model=fb_model)
                fb_prov = getattr(agent.llm, "_provider", None)
                if fb_prov is not None:
                    if hasattr(fb_prov, "api_key"):
                        fb_prov.api_key = fb_key
                    if hasattr(fb_prov, "_verify"):
                        fb_prov._verify = _tls_verify_for(fb_url)
                    if hasattr(fb_prov, "_stream_chat"):
                        fb_prov._stream_chat = False
                    if hasattr(fb_prov, "_priority"):
                        fb_prov._priority = "interactive"
                    if hasattr(fb_prov, "_timeout"):
                        fb_prov._timeout = float(min(600.0, max(1.0, budget_s)))
                    if hasattr(fb_prov, "_deadline_monotonic"):
                        fb_prov._deadline_monotonic = time.monotonic() + max(0.5, float(budget_s))
                try:
                    resp2 = await asyncio.wait_for(agent.chat(prompt, **chat_kw), timeout=max(1.0, budget_s))
                    reply = _extract_agent_reply(resp2)
                    state.pop("timed_out", None)
                    state.pop("error", None)
                except (asyncio.TimeoutError, Exception) as exc2:  # noqa: BLE001
                    self._emit(
                        "specialist_error",
                        lane=lane,
                        model=fb_model,
                        error=f"{type(exc2).__name__}: {exc2}"[:200],
                    )
        finally:
            if _prev_max_loops is None:
                os.environ.pop("ADK_MAX_TOOL_LOOPS", None)
            else:
                os.environ["ADK_MAX_TOOL_LOOPS"] = _prev_max_loops
            if _prev_max_tokens is None:
                os.environ.pop("ADK_TOOL_MAX_TOKENS", None)
            else:
                os.environ["ADK_TOOL_MAX_TOKENS"] = _prev_max_tokens
        return reply, state

    @staticmethod
    def _parse_git_porcelain(raw_out: str) -> Dict[str, str]:
        """Parse ``git status --porcelain`` lines into ``{path: raw_line}``."""
        entries: Dict[str, str] = {}
        for ln in (raw_out or "").splitlines():
            if not ln.strip() or len(ln) < 4:
                continue
            path_part = ln[3:].strip()
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[-1].strip()
            path_part = path_part.strip('"')
            if path_part:
                entries[path_part] = ln
        return entries

    async def _snapshot_git_dirty(self, target: ExecutionTarget) -> Dict[str, str]:
        """Capture pre-existing dirty git paths before Stage-1 scout executes."""
        rc, out = await target.exec("git status --porcelain 2>/dev/null || true", timeout=20)
        if rc != 0:
            return {}
        return self._parse_git_porcelain(out or "")

    async def _guard_zero_diff_stage1(
        self,
        target: ExecutionTarget,
        *,
        read_only_scout: bool = True,
        mode: str = "",
        is_read_only: Optional[bool] = None,
        pre_dirty: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Ensure Stage-1 read-only scout leaves zero unintended tracked mutations in git.

        Never runs destructive ``git checkout -- .`` during read-only QA or on a
        real git repository that already has uncommitted developer edits unless
        explicitly opted in via ``AITHER_FUSION_ALLOW_DESTRUCTIVE_RESET=1``.
        """
        if not self.cfg.scout_zero_diff_guard or not read_only_scout:
            return {"checked": False, "clean": True, "reverted": False}
        if not await self._is_git_workspace(target):
            return {"checked": False, "clean": True, "reverted": False, "reason": "non_git_or_disabled"}

        effective_mode = (mode or self.cfg.mode or "").strip().lower()
        qa_readonly = bool(is_read_only) or effective_mode == "qa"
        allow_destructive = os.environ.get("AITHER_FUSION_ALLOW_DESTRUCTIVE_RESET", "").strip() == "1"
        work_dir = str(getattr(target, "work_dir", "") or "").strip()
        is_real_git_repo = isinstance(target, HostWorkspaceTarget) or (
            bool(work_dir) and os.path.exists(os.path.join(work_dir, ".git"))
        )

        rc, out = await target.exec("git status --porcelain 2>/dev/null || true", timeout=20)
        dirty = [ln for ln in (out or "").splitlines() if ln.strip()]
        if rc != 0 or not dirty:
            res = {"checked": True, "clean": True, "reverted": False}
            self._gate_results["scout_zero_diff_guard"] = res
            return res

        if qa_readonly and not allow_destructive:
            logger.warning(
                "FusionStage1Guard: skipping destructive git reset in read-only QA mode (%d dirty entries in %s)",
                len(dirty),
                work_dir or "<target>",
            )
            res = {
                "checked": True,
                "clean": False,
                "reverted": False,
                "skipped_reason": "readonly_qa_mode",
                "dirty_entries": dirty[:20],
            }
            self._gate_results["scout_zero_diff_guard"] = res
            self._emit("scout_zero_diff_guard", **res)
            return res

        if is_real_git_repo and not allow_destructive:
            if pre_dirty is None:
                logger.warning(
                    "FusionStage1Guard: refusing destructive `git checkout -- .` on real repo %s without pre-run dirty snapshot or AITHER_FUSION_ALLOW_DESTRUCTIVE_RESET=1",
                    work_dir or "<target>",
                )
                res = {
                    "checked": True,
                    "clean": False,
                    "reverted": False,
                    "skipped_reason": "preexisting_dirty_no_opt_in",
                    "dirty_entries": dirty[:20],
                }
                self._gate_results["scout_zero_diff_guard"] = res
                self._emit("scout_zero_diff_guard", **res)
                return res

            post_map = self._parse_git_porcelain(out or "")
            new_tracked_paths: List[str] = []
            for rel_path, line in post_map.items():
                if rel_path not in pre_dirty:
                    st_code = line[:2]
                    if "?" not in st_code:
                        new_tracked_paths.append(rel_path)

            if not new_tracked_paths:
                logger.info(
                    "FusionStage1Guard: preserving %d pre-existing dirty entries in %s",
                    len(pre_dirty),
                    work_dir or "<target>",
                )
                res = {
                    "checked": True,
                    "clean": True,
                    "reverted": False,
                    "skipped_reason": "preexisting_dirty_preserved",
                    "preexisting_dirty_count": len(pre_dirty),
                    "dirty_entries": dirty[:20],
                }
                self._gate_results["scout_zero_diff_guard"] = res
                self._emit("scout_zero_diff_guard", **res)
                return res

            quoted_paths = " ".join(shlex.quote(p) for p in new_tracked_paths[:50])
            await target.exec(f"git checkout -- {quoted_paths} 2>/dev/null || true", timeout=20)
            res = {
                "checked": True,
                "clean": False,
                "reverted": True,
                "reverted_paths": new_tracked_paths[:20],
                "preexisting_dirty_preserved": len(pre_dirty),
                "dirty_entries": dirty[:20],
            }
            self._gate_results["scout_zero_diff_guard"] = res
            self._emit("scout_zero_diff_guard", **res)
            return res

        await target.exec("git checkout -- . 2>/dev/null || true", timeout=20)
        res = {"checked": True, "clean": False, "reverted": True, "dirty_entries": dirty[:20]}
        self._gate_results["scout_zero_diff_guard"] = res
        self._emit("scout_zero_diff_guard", **res)
        return res

    async def _snapshot_pre_ignis_diff(self, target: ExecutionTarget, round_idx: int) -> Tuple[str, int]:
        """Snapshot tracked diff before Ignis runs so stray commands cannot wipe Demiurge's work."""
        if not await self._is_git_workspace(target):
            return "", 0
        patch_path = f"{self.cfg.state_dir.rstrip('/')}/pre_ignis_r{round_idx}.patch"
        q_dir = shlex.quote(self.cfg.state_dir)
        q_patch = shlex.quote(patch_path)
        cmd = (
            f"mkdir -p {q_dir} && "
            f"(git diff HEAD 2>/dev/null || git diff 2>/dev/null) > {q_patch} && "
            f"wc -c < {q_patch}"
        )
        rc, out = await target.exec(cmd, timeout=20)
        size = 0
        if rc == 0:
            for tok in (out or "").strip().split():
                if tok.isdigit():
                    size = int(tok)
        return patch_path, size

    async def _restore_pre_ignis_diff(
        self,
        target: ExecutionTarget,
        *,
        pre_patch: str,
        pre_bytes: int,
        round_idx: int,
    ) -> bool:
        """Restore tracked workspace diff if Ignis wiped or truncated >50% of Demiurge's diff."""
        if pre_bytes <= 0 or not pre_patch:
            return False
        if not await self._is_git_workspace(target):
            return False
        _, post_out = await target.exec("(git diff HEAD 2>/dev/null || git diff 2>/dev/null) | wc -c", timeout=20)
        try:
            post_bytes = int((post_out or "0").strip().splitlines()[-1].strip())
        except (ValueError, IndexError):
            post_bytes = pre_bytes
        if post_bytes == 0 or post_bytes < int(pre_bytes * 0.5):
            rc, _ = await target.exec(
                f"git checkout -- . 2>/dev/null; git apply --whitespace=nowarn {shlex.quote(pre_patch)} 2>/dev/null",
                timeout=20,
            )
            restored = rc == 0
            self._emit(
                "ignis_workspace_restored",
                round=round_idx,
                pre_bytes=pre_bytes,
                post_bytes=post_bytes,
                restored=restored,
            )
            return restored
        return False

    async def _run_prospect_planner(
        self,
        target: ExecutionTarget,
        task: str,
        *,
        spec: str = "",
        notes: str = "",
        repo_profile: Optional[Dict[str, Any]] = None,
        remaining_budget_s: float = 900.0,
    ) -> Tuple[Optional[Any], Optional[Any], Optional[Any]]:
        """Initialize ``Hard51MCTSHook`` (``k=mcts_prospect_k``) and select highest-EV branch."""
        if not self.cfg.enable_mcts_checkpoints or not self.cfg.enable_mcts_planning:
            return None, None, None
        if not await self._is_git_workspace(target):
            return None, None, None

        mcts_awm_store = None
        try:
            from adk.mcts_planner import Hard51MCTSHook

            try:
                import awm  # type: ignore[import-not-found]

                db_dir = Path(self.cfg.state_dir)
                db_dir.mkdir(parents=True, exist_ok=True)
                mcts_awm_store = awm.MemoryStore(db_dir / "mcts_awm.db")
            except Exception:  # noqa: BLE001
                mcts_awm_store = None

            async def _mcts_exec(cmd: str, timeout: int = 30) -> Tuple[int, str]:
                return await target.exec(cmd, timeout=timeout)

            critic_fn = None
            if self.cfg.mcts_use_llm_critic:
                critic_model = (self.cfg.fast_model or self.cfg.architect_model or "").strip()
                if critic_model:
                    async def _critic(sys_p: str, user_p: str) -> str:
                        if self._is_cost_capped():
                            return ""
                        return await self._invoke_chat(
                            "mcts_critic",
                            critic_model,
                            sys_p,
                            user_p,
                            max_tokens=1536,
                            timeout=30.0,
                            thinking=False,
                            prefer_local=True,
                        )

                    critic_fn = _critic

            hook = Hard51MCTSHook(
                exec_fn=_mcts_exec,
                work_dir=target.work_dir,
                chat_fn=critic_fn,
                on_event=self._emit_raw,
                state_dir=self.cfg.state_dir,
                prospect_k=max(1, int(self.cfg.mcts_prospect_k or 3)),
                enable_awm=(mcts_awm_store is not None),
                awm_store=mcts_awm_store,
            )
            prior_failures = find_prior_session_failures(self.events)
            notes_ctx = notes or ""
            if repo_profile:
                runners = repo_profile.get("native_runners", [])
                has_go = repo_profile.get("has_go", False)
                notes_ctx += f"\nRepo profile: native_runners={runners}, has_go={has_go}"
            if prior_failures:
                notes_ctx += f"\nPrior session failures: {json.dumps(prior_failures[:4])}"
            in_test = bool(os.environ.get("PYTEST_CURRENT_TEST")) or (
                os.environ.get("AITHER_TESTING") == "1"
            )
            if not in_test:
                try:
                    from adk.mcts_planner import preflight_cognitive_context

                    cog_ctx = preflight_cognitive_context(
                        task,
                        work_dir=target.work_dir,
                        enable_awgraph=bool(self.cfg.mcts_enable_awgraph),
                        enable_awgit=bool(self.cfg.mcts_enable_awgit),
                        enable_awrise=bool(self.cfg.mcts_enable_awrise),
                        enable_awneuron=bool(self.cfg.enable_awneuron_swarm),
                        enable_microsec=bool(self.cfg.mcts_enable_microsec),
                    )
                    self._emit(
                        "cognitive_stack_preflight",
                        bricks=list((cog_ctx.get("bricks") or {}).keys()),
                        microsec_warning=bool(cog_ctx.get("microsec_warning")),
                    )
                    swarm_block = (
                        (cog_ctx.get("bricks") or {}).get("awneuron") or {}
                    ).get("prompt_block", "")
                    if swarm_block:
                        notes_ctx += f"\n[COGNITIVE SWARM]\n{swarm_block[:1200]}"
                    if cog_ctx.get("microsec_warning"):
                        warn_json = json.dumps(cog_ctx["microsec_warning"])
                        notes_ctx += f"\n[MICROSEC TRIAGE WARNING]\n{warn_json}"
                except Exception as cog_exc:  # noqa: BLE001 - fail-soft preflight
                    logger.debug("Cognitive stack preflight skipped: %s", cog_exc)

            branch = await hook.prospect_and_select(
                task=task,
                spec=spec,
                notes=notes_ctx.strip(),
                tier_hint="tier1",
                remaining_budget_s=max(60.0, remaining_budget_s),
            )
            return hook, branch, mcts_awm_store
        except Exception as exc:  # noqa: BLE001
            self._emit("mcts_init_degraded", error=f"{type(exc).__name__}: {exc}"[:220])
            if mcts_awm_store is not None:
                try:
                    mcts_awm_store.close()
                except Exception:  # noqa: BLE001
                    pass
            return None, None, None

    async def _save_mcts_checkpoint(self, target: ExecutionTarget, stage: str) -> Tuple[str, int]:
        """Persist current git diff to ``<state_dir>/best_demiurge.patch`` for MCTS rollback safety."""
        if not self.cfg.enable_mcts_checkpoints or not await self._is_git_workspace(target):
            return "", 0
        patch_path = f"{self.cfg.state_dir.rstrip('/')}/best_demiurge.patch"
        q_dir = shlex.quote(self.cfg.state_dir)
        q_patch = shlex.quote(patch_path)
        cmd = (
            f"mkdir -p {q_dir} && "
            f"if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then "
            f"(git diff HEAD 2>/dev/null || git diff 2>/dev/null) > {q_patch}; "
            f"wc -c < {q_patch}; "
            f"else echo 0; fi"
        )
        rc, out = await target.exec(cmd, timeout=30)
        size = 0
        if rc == 0:
            for tok in (out or "").strip().split():
                if tok.isdigit():
                    size = int(tok)
                    break
        self._artifacts["best_demiurge_patch"] = patch_path
        self._emit("mcts_checkpoint_saved", path=patch_path, bytes=size, stage=stage)
        return patch_path, size

    async def _restore_mcts_checkpoint(self, target: ExecutionTarget) -> bool:
        """Restore ``<state_dir>/best_demiurge.patch`` if present and non-empty."""
        if not self.cfg.enable_mcts_checkpoints or not await self._is_git_workspace(target):
            return False
        patch_path = f"{self.cfg.state_dir.rstrip('/')}/best_demiurge.patch"
        q_patch = shlex.quote(patch_path)
        cmd = (
            f"if [ -s {q_patch} ] && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then "
            f"git checkout -- . >/dev/null 2>&1 && git apply --whitespace=nowarn {q_patch}; "
            f"else exit 1; fi"
        )
        rc, out = await target.exec(cmd, timeout=30)
        ok = rc == 0
        self._emit(
            "mcts_checkpoint_restore",
            pillar="P3_MCTS",
            path=patch_path,
            git_patch_ref=patch_path,
            ok=ok,
            detail=_short(out, 200) if not ok else "",
        )
        return ok

    async def _run_script_if_present(self, target: ExecutionTarget, script_path: str, event_kind: str) -> Optional[bool]:
        """Execute ``script_path`` on ``target`` if it exists; return ``None`` if absent."""
        q_path = shlex.quote(script_path)
        rc, out = await target.exec(
            f"if [ -f {q_path} ]; then python3 {q_path}; else exit 127; fi",
            timeout=120,
        )
        if rc == 127:
            return None
        passed = rc == 0
        self._artifacts[event_kind] = script_path
        self._emit(event_kind, path=script_path, rc=rc, passed=passed, output=_short(out, 300))
        return passed

    async def _verify_ignis_audit_script(self, target: ExecutionTarget) -> Optional[bool]:
        """Re-execute ``ignis_audit_script_path`` (``/tmp/ignis_audit.py``) if present to objectively verify pass/fail."""
        script = getattr(self.cfg, "ignis_audit_script_path", "/tmp/ignis_audit.py") or "/tmp/ignis_audit.py"
        q_path = shlex.quote(script)
        rc, out = await target.exec(
            f"if [ -f {q_path} ]; then python3 {q_path}; else exit 127; fi",
            timeout=120,
        )
        if rc == 127:
            self._last_audit_rc = None
            self._last_audit_output = ""
            return None
        self._last_audit_rc = rc
        self._last_audit_output = out or ""
        passed = rc == 0
        self._artifacts["ignis_audit_exec"] = script
        self._emit("ignis_audit_exec", path=script, rc=rc, passed=passed, output=_short(out, 300))
        return passed

    async def _verify_builder_and_ignis_gates(
        self,
        *,
        target: ExecutionTarget,
        task: str,
        spec: str,
        ignis_reply: str,
        ignis_state: Dict[str, Any],
        repo_profile: Dict[str, Any],
        round_idx: int,
        mode: str = "code_edit",
    ) -> Tuple[bool, List[str], Dict[str, Any]]:
        """Run Ignis verification gates (full HARD-51 gates in strict code_edit, operational gates in triage/non-strict)."""
        gate_failures: List[str] = []
        eff_mode = (mode or self.cfg.mode or "code_edit").strip().lower()
        strict_gates = bool(getattr(self.cfg, "strict_verification_gates", True)) and eff_mode not in ("triage", "qa")
        details: Dict[str, Any] = {"round": round_idx, "mode": eff_mode, "strict_gates": strict_gates}

        parsed_verdict = _parse_ignis_verdict(ignis_reply)
        details["parsed_verdict"] = parsed_verdict

        if parsed_verdict is False:
            details["bypassed_pass_gates"] = True
            return False, ["verdict_fail"], details

        ia_ok: Optional[bool] = None
        if self.cfg.ignis_audit_script_path:
            ia_ok = await self._verify_ignis_audit_script(target)
            if ia_ok is not None:
                details["ignis_audit_script"] = ia_ok

        if parsed_verdict is None:
            details["ignis_audit_script"] = ia_ok
            if ia_ok is not True:
                gate_failures.append("missing_verdict_or_audit_fail")

        if not strict_gates:
            # Operational triage / non-benchmark local verification:
            # enforce honest verdict + tool execution + zero leak + any present audit/verify scripts,
            # without demanding benchmark-only <<CLAUSE_MATRIX>> JSON or monorepo-wide pytest/go -race.
            state = ignis_state if isinstance(ignis_state, dict) else {}
            op_reasons: List[str] = []
            low_reply = (ignis_reply or "").lower()
            if "dsml" in low_reply or "<tool_call" in low_reply:
                op_reasons.append("tool_call_leak")
            if int(state.get("calls") or 0) <= 0 and ia_ok is not True:
                op_reasons.append("zero_tool_calls")
            if bool(state.get("timed_out")) or bool(state.get("error")):
                op_reasons.append("ignis_session_failed")
            details["operational_checks"] = {"ok": len(op_reasons) == 0, "reasons": op_reasons}
            for r in op_reasons:
                if r not in gate_failures:
                    gate_failures.append(r)

            if self.cfg.verify_script_path:
                v_ok = await self._run_script_if_present(target, self.cfg.verify_script_path, "verify_task_exec")
                if v_ok is not None:
                    details["verify_script"] = v_ok
                    if not v_ok and "verify_task_script_failed" not in gate_failures:
                        gate_failures.append("verify_task_script_failed")

            if ia_ok is False and "ignis_audit_script_failed" not in gate_failures:
                gate_failures.append("ignis_audit_script_failed")

            passed = len(gate_failures) == 0
            details["passed"] = passed
            details["gate_failures"] = list(gate_failures)
            return passed, gate_failures, details

        trace_ok, trace_reasons = validate_ignis_traceability(
            ignis_reply,
            ignis_state,
            instruction=task,
            atlas_spec=spec,
            require_failing_first_proof=self.cfg.require_failing_first_proof,
        )
        details["traceability"] = {"ok": trace_ok, "reasons": trace_reasons}
        if not trace_ok:
            for r in trace_reasons:
                if r not in gate_failures:
                    gate_failures.append(r)

        native_ok, native_reasons = validate_native_tests_first(ignis_state, repo_profile)
        details["native_tests_first"] = {"ok": native_ok, "reasons": native_reasons}
        if not native_ok:
            for r in native_reasons:
                if r not in gate_failures:
                    gate_failures.append(r)

        partial_ok, partial_reasons = detect_partial_verifier_signals(ignis_reply, ignis_state, repo_profile)
        details["partial_signals"] = {"ok": partial_ok, "reasons": partial_reasons}
        if not partial_ok:
            for r in partial_reasons:
                if r not in gate_failures:
                    gate_failures.append(r)

        if self.cfg.require_go_race:
            race_ok, race_reasons = validate_go_race_tests(ignis_state, repo_profile)
            details["go_race"] = {"ok": race_ok, "reasons": race_reasons}
            if not race_ok:
                for r in race_reasons:
                    if r not in gate_failures:
                        gate_failures.append(r)

        if self.cfg.require_contract_schema_gate:
            schema_ok, schema_reasons = validate_schema_contract_tests(ignis_state, repo_profile)
            details["schema_contract"] = {"ok": schema_ok, "reasons": schema_reasons}
            if not schema_ok:
                for r in schema_reasons:
                    if r not in gate_failures:
                        gate_failures.append(r)

        if self.cfg.verify_script_path:
            v_ok = await self._run_script_if_present(target, self.cfg.verify_script_path, "verify_task_exec")
            if v_ok is not None:
                details["verify_script"] = v_ok
                if not v_ok and "verify_task_script_failed" not in gate_failures:
                    gate_failures.append("verify_task_script_failed")

        if ia_ok is False and "ignis_audit_script_failed" not in gate_failures:
            gate_failures.append("ignis_audit_script_failed")

        passed = len(gate_failures) == 0
        details["passed"] = passed
        details["gate_failures"] = list(gate_failures)
        return passed, gate_failures, details

    async def _run_frontier_diff_audit(
        self,
        target: ExecutionTarget,
        task: str,
        *,
        round_idx: int,
        base_sha: str = "",
        remaining_s: float = 120.0,
    ) -> Dict[str, Any]:
        """Run a 1-turn read-only frontier diff-vs-spec audit."""
        clean_sha = (base_sha or "").strip()
        tracked_cmd = (
            f"git diff {shlex.quote(clean_sha)} 2>/dev/null || git diff HEAD 2>/dev/null || git diff 2>/dev/null || true"
            if clean_sha
            else "git diff HEAD 2>/dev/null || git diff 2>/dev/null || true"
        )
        diff_script = (
            "if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then "
            f"  {tracked_cmd}; "
            "  git ls-files -z --others --exclude-standard 2>/dev/null "
            "    | xargs -0 -n 1 sh -c 'for f do case \"$f\" in .*|*/.*) ;; *) "
            "git diff --no-index /dev/null -- \"$f\" 2>/dev/null || true ;; esac; done' _ 2>/dev/null || true; "
            "else "
            "  find . -maxdepth 3 -not -path '*/.*' -not -path './node_modules/*' -mmin -60 -type f 2>/dev/null | head -n 20 | while IFS= read -r f; do "
            "    echo \"=== $f ===\"; head -c 2000 \"$f\" 2>/dev/null; echo; "
            "  done; "
            "fi"
        )
        _, raw_diff = await exec_on_target(target, diff_script, work_dir=target.work_dir, timeout=45)
        sys_p, user_p = build_frontier_diff_audit_prompts(task, _short(strip_compose_banners(raw_diff), 24000))
        audit_model = (self.cfg.closer_model or self.cfg.builder_model or self.cfg.fast_model).strip()
        action, _ = await self._gate_non_local(
            lane="frontier_diff_audit",
            model=audit_model,
            reason="Frontier diff-vs-spec audit requested.",
            task_summary=task,
            workspace_dir=target.work_dir,
            estimated_cost_usd=0.10,
        )
        if action in ("stay_local", "escalate_antigravity"):
            audit_model = self.cfg.architect_model or self.cfg.fast_model
        try:
            raw_reply = await self._invoke_chat(
                "frontier_diff_audit",
                audit_model,
                sys_p,
                user_p,
                max_tokens=8192,
                timeout=min(120.0, max(20.0, remaining_s - 15.0)),
                thinking=False,
                prefer_local=_is_local_url(self._endpoint_for(audit_model)[0]),
            )
            audit = parse_frontier_diff_audit(raw_reply)
        except Exception as exc:  # noqa: BLE001
            audit = {"passed": False, "gaps": ["frontier_audit_error"], "delta": str(exc)[:200], "audit_error": True}
        self._emit("frontier_diff_audit", round=round_idx, model=audit_model, passed=bool(audit.get("passed")), gaps=audit.get("gaps", []))
        return audit

    async def _run_fast_readonly_qa(
        self,
        task: str,
        *,
        t0: float,
        budget: float,
    ) -> FusionResult:
        """Fast, zero-disk-write `$0` local multi-tier QA + Ignis adversarial verification pass.

        Used for bounded read-only QA calls (`mode="qa"` with `budget_seconds <= 120` or
        scratch workspace like `/tmp`), avoiding slow `/tmp` file crawls and tool-loop stalls:
        1. Tier-0 local synthesis (`fast_model` -> fallback `architect_model`) with `thinking=False`.
        2. Cross-node Ignis adversarial QA verification (`architect_model` -> fallback `fast_model`).
        3. Single bounded local revision pass only if Ignis flags concrete flaws and budget remains.
        """
        fast_m = self.cfg.fast_model or self.cfg.architect_model
        arch_m = self.cfg.architect_model or fast_m
        qa_sys = (
            "You are AitherOS Sovereign Fusion Analyst operating in read-only QA mode. "
            "Answer directly, accurately, and concisely using grounded facts and the evidence "
            "provided in the task. Never invent premises not present in the task. "
            "Strictly follow any output format explicitly requested in the task."
        )
        ignis_sys = (
            "You are Ignis, adversarial QA verifier. Audit DRAFT against the FULL TASK below for "
            "factual contradictions, hallucinated numbers not present in TASK, ignored constraints, "
            "or broken/truncated requested format (e.g. invalid JSON when JSON was requested). "
            "If DRAFT is accurate, grounded in TASK, and obeys the requested format, pass it. "
            "Reply with ONE concise line starting with 'VERDICT: PASS - <reason>' if sound, "
            "or 'VERDICT: FAIL - <specific flaws>' if flawed."
        )

        # Use a consistent task context window across synthesis, Ignis verification, and revision
        # so Ignis never flags grounded facts from the middle of a long prompt as hallucinations.
        task_ctx = _short(task, 12000)

        # Single-slot CPU / trivial health-check QA fast-path:
        # Execute 1 bounded _one_shot call (skipping multi-turn Ignis/Closer loops that wedge 1-slot CPUs).
        single_slot_or_trivial = (
            int(getattr(self.cfg, "local_slots", 0) or 0) == 1
            or _is_trivial_qa_prompt(task)
        )
        t_s1 = time.time()
        rem = max(min(budget, 12.0), budget - (t_s1 - t0))
        if single_slot_or_trivial:
            single_model = fast_m or arch_m
            single_reply = ""
            for cand_m in (single_model, arch_m) if (arch_m and arch_m != single_model) else (single_model,):
                if not cand_m:
                    continue
                try:
                    single_reply = await self._one_shot(
                        "qa_single_shot",
                        cand_m,
                        qa_sys,
                        task_ctx,
                        max_tokens=512 if _is_trivial_qa_prompt(task) else 1024,
                        timeout=max(min(rem, 10.0), min(45.0, rem)),
                        thinking=False,
                        prefer_local=True,
                    )
                    single_model = cand_m
                    if single_reply.strip():
                        break
                except Exception as exc:  # noqa: BLE001
                    self._emit("qa_synthesis_error", model=cand_m, error=str(exc)[:160])
            self._emit(
                "qa_synthesis_done",
                model=single_model,
                chars=len(single_reply),
                single_slot_fastpath=True,
                ms=round((time.time() - t_s1) * 1000.0, 1),
            )
            return FusionResult(
                final_reply=single_reply,
                spec="",
                ignis_passed=bool(single_reply.strip()),
                rounds=1 if single_reply.strip() else 0,
                tool_calls=0,
                writes=0,
                wall_seconds=round(time.time() - t0, 2),
                events=list(self.events),
                fairy_decisions=list(self._fairy_decisions),
                cost_usd=round(self._cost_usd, 6),
                tokens_by_lane=dict(self._tokens_by_lane),
            )

        # Stage 1: Direct local synthesis ($0 RTX 5090 primary, DGX Spark fallback)
        t_s1 = time.time()
        rem = max(12.0, budget - (t_s1 - t0))
        reply = ""
        synth_model = fast_m
        for cand_m in (fast_m, arch_m) if arch_m and arch_m != fast_m else (fast_m,):
            if not cand_m:
                continue
            try:
                reply = await self._one_shot(
                    "qa_synthesis",
                    cand_m,
                    qa_sys,
                    task_ctx,
                    max_tokens=2048,
                    timeout=max(12.0, min(45.0, rem * 0.50)),
                    thinking=False,
                    prefer_local=True,
                )
                synth_model = cand_m
                if reply.strip():
                    break
            except Exception as exc:  # noqa: BLE001
                self._emit("qa_synthesis_error", model=cand_m, error=str(exc)[:160])
        self._emit(
            "qa_synthesis_done",
            model=synth_model,
            chars=len(reply),
            ms=round((time.time() - t_s1) * 1000.0, 1),
        )

        if not reply.strip():
            return FusionResult(
                final_reply="",
                spec="",
                ignis_passed=False,
                rounds=0,
                tool_calls=0,
                writes=0,
                wall_seconds=round(time.time() - t0, 2),
                events=list(self.events),
                fairy_decisions=list(self._fairy_decisions),
            )

        # Stage 2: Cross-node Ignis adversarial QA verification ($0 DGX Spark primary, RTX 5090 fallback)
        t_s2 = time.time()
        rem = max(8.0, budget - (t_s2 - t0))
        ignis_user = f"TASK:\n{task_ctx}\n\nDRAFT:\n{_short(reply, 6000)}"
        ignis_reply = ""
        verifier_model = arch_m
        ver_candidates = (arch_m, fast_m) if (arch_m and fast_m and arch_m != fast_m) else (arch_m or fast_m,)
        for cand_v in ver_candidates:
            if not cand_v:
                continue
            try:
                ignis_reply = await self._one_shot(
                    "ignis_qa_verifier",
                    cand_v,
                    ignis_sys,
                    ignis_user,
                    max_tokens=320,
                    timeout=max(10.0, min(30.0, rem * 0.50)),
                    thinking=False,
                    prefer_local=True,
                )
                verifier_model = cand_v
                if ignis_reply.strip():
                    break
            except Exception as exc:  # noqa: BLE001
                self._emit("ignis_qa_error", model=cand_v, error=str(exc)[:160])

        ignis_passed = _parse_ignis_verdict(ignis_reply) is True
        rounds = 1
        self._emit(
            "ignis_qa_done",
            model=verifier_model,
            passed=ignis_passed,
            verdict=_short(ignis_reply, 180),
            ms=round((time.time() - t_s2) * 1000.0, 1),
        )

        # Stage 3: One bounded local revision using the higher-precision architect model if Ignis flagged issues
        rem = budget - (time.time() - t0)
        closer_model = arch_m or fast_m
        if not ignis_passed and ignis_reply.strip() and rem >= 10.0 and closer_model:
            t_s3 = time.time()
            closer_user = (
                f"TASK:\n{task_ctx}\n\n"
                f"PRIOR DRAFT:\n{_short(reply, 4000)}\n\n"
                f"IGNIS CRITIQUE OF PRIOR DRAFT (fix all listed issues and discard any hallucinated premises):\n"
                f"{_short(ignis_reply, 800)}\n\n"
                "Write a clean, accurate, grounded final answer to TASK that resolves every point in IGNIS CRITIQUE "
                "and strictly follows any format requested in TASK."
            )
            try:
                revised = await self._one_shot(
                    "qa_closer",
                    closer_model,
                    qa_sys,
                    closer_user,
                    max_tokens=2048,
                    timeout=max(10.0, min(35.0, rem * 0.60)),
                    thinking=False,
                    prefer_local=True,
                )
                if revised.strip():
                    reply = revised
                    rounds = 2
                    self._emit(
                        "qa_closer_done",
                        model=closer_model,
                        chars=len(reply),
                        ms=round((time.time() - t_s3) * 1000.0, 1),
                    )
                    rem_v = budget - (time.time() - t0)
                    recheck_model = fast_m if (closer_model == arch_m and fast_m) else verifier_model
                    if rem_v >= 6.0 and recheck_model:
                        try:
                            recheck = await self._one_shot(
                                "ignis_qa_recheck",
                                recheck_model,
                                ignis_sys,
                                f"TASK:\n{task_ctx}\n\nDRAFT:\n{_short(reply, 6000)}",
                                max_tokens=256,
                                timeout=max(8.0, min(20.0, rem_v - 1.0)),
                                thinking=False,
                                prefer_local=True,
                            )
                            if recheck.strip():
                                ignis_reply = recheck
                                ignis_passed = _parse_ignis_verdict(recheck) is True
                        except Exception:  # noqa: BLE001
                            pass
            except Exception as exc:  # noqa: BLE001
                self._emit("qa_closer_error", model=closer_model, error=str(exc)[:160])

        return FusionResult(
            final_reply=reply,
            spec=ignis_reply,
            ignis_passed=ignis_passed,
            rounds=rounds,
            tool_calls=0,
            writes=0,
            wall_seconds=round(time.time() - t0, 2),
            events=list(self.events),
            fairy_decisions=list(self._fairy_decisions),
        )

    async def run_clean_room(
        self,
        task: str,
        target: Optional[ExecutionTarget] = None,
        *,
        target_path: str = "",
        target_class: str = "",
        max_rounds: Optional[int] = None,
    ) -> FusionResult:
        """Execute the fail-closed REA Clean-Room Reconstruction Loop:
        ``binary -> REA -> SPEC.md -> reconstruction -> evaluation -> iterate until closed``.
        """
        t0 = time.time()
        try:
            from adk.toolpacks.rea.clean_room import (
                authorize_target_class,
                build_clean_room_fusion_prompt,
                evaluate_clean_room,
                init_clean_room,
            )
        except ImportError as exc:
            err = f"REA clean-room module is not installed ({exc})"
            self._emit("rea_clean_room_refused", reason=err, target_class=target_class)
            return FusionResult(
                final_reply=f"REFUSED: {err}",
                spec="",
                ignis_passed=False,
                rounds=0,
                tool_calls=0,
                writes=0,
                wall_seconds=round(time.time() - t0, 2),
                events=list(self.events),
                gate_results={"rea_clean_room_available": False},
                artifacts={"rea_clean_room": {"ok": False, "refused": True, "error": err}},
            )

        if target is None:
            target = resolve_execution_target(
                ".",
                sandbox_container=self.cfg.sandbox_container,
                container_work_dir=self.cfg.container_work_dir,
                container_runtime=self.cfg.container_runtime,
            )

        eff_target_path = (target_path or self.cfg.rea_target_path or "").strip()
        eff_target_class = (target_class or self.cfg.rea_target_class or "").strip()
        eff_max_rounds = max(1, min(int(max_rounds or self.cfg.rea_max_rounds or 3), 10))

        ok_auth, auth_reason = authorize_target_class(eff_target_class)
        if not ok_auth:
            self._emit("rea_clean_room_refused", reason=auth_reason, target_class=eff_target_class)
            return FusionResult(
                final_reply=f"REFUSED: {auth_reason}",
                spec="",
                ignis_passed=False,
                rounds=0,
                tool_calls=0,
                writes=0,
                wall_seconds=round(time.time() - t0, 2),
                events=list(self.events),
                gate_results={"rea_authorization": False},
                artifacts={"rea_clean_room": {"ok": False, "refused": True, "error": auth_reason}},
            )

        init_res = init_clean_room(
            workspace_dir=target.work_dir,
            target_path=eff_target_path,
            target_class=eff_target_class,
            goal=task,
            max_rounds=eff_max_rounds,
            spec_filename=self.cfg.rea_spec_filename,
        )
        if not init_res.get("ok"):
            return FusionResult(
                final_reply=f"REFUSED: {init_res.get('error', 'clean-room init failed')}",
                spec="",
                ignis_passed=False,
                rounds=0,
                tool_calls=0,
                writes=0,
                wall_seconds=round(time.time() - t0, 2),
                events=list(self.events),
                gate_results={"rea_init": False},
                artifacts={"rea_clean_room": init_res},
            )

        self._emit(
            "rea_clean_room_start",
            target_path=eff_target_path,
            target_class=eff_target_class,
            spec_path=init_res.get("spec_path"),
            max_rounds=eff_max_rounds,
        )

        orig_mode = self.cfg.mode
        orig_rea_tools = self.cfg.enable_rea_tools
        self.cfg.enable_rea_tools = True
        open_obs: List[str] = list((init_res.get("ledger") or {}).get("open") or [])
        last_res: Optional[FusionResult] = None
        eval_res: Dict[str, Any] = {}
        rounds_executed = 0

        try:
            for round_num in range(1, eff_max_rounds + 1):
                rounds_executed = round_num
                round_prompt = build_clean_room_fusion_prompt(
                    task=task,
                    target_path=eff_target_path,
                    target_class=eff_target_class,
                    spec_path=self.cfg.rea_spec_filename,
                    round_num=round_num,
                    max_rounds=eff_max_rounds,
                    open_obligations=open_obs if round_num > 1 else None,
                )
                self.cfg.mode = "code_edit"
                last_res = await self.run(round_prompt, target)
                eval_res = evaluate_clean_room(
                    workspace_dir=target.work_dir,
                    notes=f"fusion_round={round_num} ignis_passed={last_res.ignis_passed}",
                )
                self._emit(
                    "rea_clean_room_round",
                    round=round_num,
                    closed=bool(eval_res.get("closed")),
                    status=eval_res.get("status"),
                    open_count=len(eval_res.get("open") or []),
                )
                if eval_res.get("closed"):
                    break
                open_obs = list(eval_res.get("open") or [])
        finally:
            self.cfg.mode = orig_mode
            self.cfg.enable_rea_tools = orig_rea_tools

        if last_res is None:
            return FusionResult(
                final_reply="Clean-room loop executed 0 rounds.",
                spec="",
                ignis_passed=False,
                rounds=0,
                tool_calls=0,
                writes=0,
                wall_seconds=round(time.time() - t0, 2),
                events=list(self.events),
            )

        ledger_closed = bool(eval_res.get("closed"))
        last_res.ignis_passed = bool(last_res.ignis_passed and ledger_closed)
        last_res.gate_results["rea_ledger_closed"] = ledger_closed
        last_res.artifacts["rea_clean_room"] = {
            "ok": True,
            "target_path": eff_target_path,
            "target_class": eff_target_class,
            "spec_path": init_res.get("spec_path"),
            "rounds_executed": rounds_executed,
            "max_rounds": eff_max_rounds,
            "evaluation": eval_res,
        }
        return last_res

    def verify_candidate_patches(
        self,
        goal: str,
        candidates: List[Dict[str, Any]],
        *,
        cwd: str = ".",
        enable_fuzz: bool = True,
    ) -> Dict[str, Any]:
        """Run automatic empirical future verification over candidate patches.

        Filters strictly to ``VERIFIED_PASS`` winners, attaches cryptographic PR
        attestation + Git trailers, and emits a ``future_verifier_gate`` trace event.
        """
        if not self.cfg.enable_future_verifier_gate:
            self._emit(
                "future_verifier_gate",
                skipped=True,
                reason="disabled",
                candidate_count=len(candidates or []),
            )
            return {
                "ok": True,
                "skipped": True,
                "reason": "disabled",
                "recommended_id": None,
                "winner": None,
                "verified_winners": [],
                "blocked_futures": [],
                "failed_futures": [],
                "blocked_count": 0,
                "winning_patch": "",
                "winning_file_edits": {},
                "pr_attestation": "",
                "git_trailers": "",
                "dossier": None,
            }

        cand_list = [dict(c) for c in (candidates or []) if isinstance(c, dict)]
        if not cand_list:
            self._emit(
                "future_verifier_gate",
                skipped=True,
                reason="no_candidates",
                candidate_count=0,
            )
            return {
                "ok": True,
                "skipped": True,
                "reason": "no_candidates",
                "recommended_id": None,
                "winner": None,
                "verified_winners": [],
                "blocked_futures": [],
                "failed_futures": [],
                "blocked_count": 0,
                "winning_patch": "",
                "winning_file_edits": {},
                "pr_attestation": "",
                "git_trailers": "",
                "dossier": None,
            }

        for item in cand_list:
            if "enable_fuzz" not in item:
                item["enable_fuzz"] = bool(enable_fuzz)

        from adk.cognitive_stack import verify_imagined_futures
        from adk.future_attestation import format_git_trailers, format_pr_attestation

        raw_dossier = verify_imagined_futures(
            goal,
            cand_list,
            cwd=cwd,
            enable_neurons=bool(self.cfg.enable_neurons),
        )
        dossier: Dict[str, Any] = dict(raw_dossier) if isinstance(raw_dossier, dict) else {}
        futures = [f for f in (dossier.get("futures") or []) if isinstance(f, dict)]
        verified_winners = [f for f in futures if f.get("verdict") == "VERIFIED_PASS"]
        blocked_futures = [f for f in futures if f.get("verdict") == "REJECTED_MICROSEC"]
        failed_futures = [
            f
            for f in futures
            if f.get("verdict") not in ("VERIFIED_PASS", "REJECTED_MICROSEC")
        ]

        winner = verified_winners[0] if verified_winners else None
        recommended_id = str(winner["id"]) if winner is not None else None
        dossier["recommended_id"] = recommended_id
        if winner is None:
            dossier["winning_patch"] = ""
            dossier["winning_file_edits"] = {}

        pr_attestation = format_pr_attestation(dossier)
        git_trailers = format_git_trailers(dossier)
        blocked_count = int(dossier.get("blocked_count", len(blocked_futures)))
        gate_ok = bool(dossier.get("ok", False)) and winner is not None

        self._artifacts["pr_attestation"] = pr_attestation
        self._artifacts["git_trailers"] = git_trailers
        self._gate_results["future_verifier_gate"] = {
            "ok": gate_ok,
            "recommended_id": recommended_id,
            "verified_count": len(verified_winners),
            "blocked_count": blocked_count,
            "imagined_count": int(dossier.get("imagined_count", len(futures))),
            "tested_count": int(dossier.get("tested_count", 0)),
        }
        self._emit(
            "future_verifier_gate",
            skipped=False,
            ok=gate_ok,
            goal=(goal or "")[:200],
            imagined_count=int(dossier.get("imagined_count", len(futures))),
            tested_count=int(dossier.get("tested_count", 0)),
            verified_count=len(verified_winners),
            blocked_count=blocked_count,
            recommended_id=recommended_id,
            wm_plane=str(dossier.get("wm_plane") or ""),
            git_trailers=git_trailers,
        )
        return {
            "ok": gate_ok,
            "skipped": False,
            "recommended_id": recommended_id,
            "winner": winner,
            "verified_winners": verified_winners,
            "blocked_futures": blocked_futures,
            "failed_futures": failed_futures,
            "blocked_count": blocked_count,
            "winning_patch": str(dossier.get("winning_patch") or ""),
            "winning_file_edits": dict(dossier.get("winning_file_edits") or {}),
            "pr_attestation": pr_attestation,
            "git_trailers": git_trailers,
            "dossier": dossier,
        }

    async def run(
        self,
        task: str,
        target: Optional[ExecutionTarget] = None,
        *,
        candidate_patches: Optional[List[Dict[str, Any]]] = None,
    ) -> FusionResult:
        if str(self.cfg.mode or "").strip().lower() in ("clean_room", "rea_reconstruct", "rea"):
            return await self.run_clean_room(task, target)
        if target is None:
            target = resolve_execution_target(
                ".",
                sandbox_container=self.cfg.sandbox_container,
                container_work_dir=self.cfg.container_work_dir,
                container_runtime=self.cfg.container_runtime,
            )
        t0 = time.time()
        total_calls = 0
        total_writes = 0
        budget = float(self.cfg.budget_seconds)
        checkpoint_path = ""
        checkpoint_bytes = 0
        escalated_to = ""
        escalation_card_id = self.cfg.escalation_card_id
        handoff_session_id = ""
        self._fairy_decisions = []
        self._task_cloud_approved = bool(self.cfg.escalation_approved)
        self._last_audit_rc = None
        self._last_audit_output = ""
        self._cost_usd = 0.0
        self._tokens_by_lane = {}
        self._artifacts = {}
        self._gate_results = {}
        mcts_summary: Dict[str, Any] = {}
        if self.cfg.enable_future_verifier_gate and candidate_patches:
            self.verify_candidate_patches(
                task,
                candidate_patches,
                cwd=target.work_dir,
            )

        cap_tok = getattr(target, "capability_token", None)
        mode = self._resolve_task_mode(task)
        is_read_only = (mode == "qa") or bool(getattr(cap_tok, "read_only", False))
        is_triage = mode == "triage" and not is_read_only
        self._emit(
            "fusion_center_start",
            preset=self.cfg.preset,
            mode=mode,
            fast=self.cfg.fast_model,
            architect=self.cfg.architect_model,
            builder=self.cfg.builder_model,
            closer=self.cfg.closer_model,
        )
        work_dir_norm = str(getattr(target, "work_dir", "") or "").rstrip("/")
        if (
            is_read_only
            and str(self.cfg.mode or "").strip().lower() == "qa"
            and (
                budget <= 120.0
                or work_dir_norm in ("", "/tmp", "/var/tmp")
                or int(getattr(self.cfg, "local_slots", 0) or 0) == 1
                or _is_trivial_qa_prompt(task)
            )
        ):
            return await self._run_fast_readonly_qa(task, t0=t0, budget=budget)

        async def _do_antigravity_handoff(
            *,
            reason: str,
            card_id: str,
            local_summary: str,
            spec_text: str,
            failures_text: str,
        ) -> FusionResult:
            nonlocal escalated_to, escalation_card_id, handoff_session_id
            from adk.fusion_gate import async_handoff_to_antigravity

            ok_ho, sid_ho, detail_ho = await async_handoff_to_antigravity(
                task=task,
                workspace_dir=target.work_dir,
                local_summary=local_summary,
                spec=spec_text,
                failures=failures_text,
                card_id=card_id,
                reason=reason,
                awsh_url=self.cfg.awsh_url,
            )
            escalated_to = "antigravity"
            escalation_card_id = card_id
            handoff_session_id = sid_ho
            self._emit(
                "antigravity_handoff",
                ok=ok_ho,
                session_id=sid_ho,
                card_id=card_id,
                detail=detail_ho[:200],
            )
            return FusionResult(
                final_reply=f"Escalated to Google Antigravity ({detail_ho}).",
                spec=spec_text,
                ignis_passed=False,
                rounds=rounds,
                tool_calls=total_calls,
                writes=total_writes,
                wall_seconds=round(time.time() - t0, 2),
                events=list(self.events),
                checkpoint_path=checkpoint_path,
                escalated_to=escalated_to,
                escalation_card_id=escalation_card_id,
                handoff_session_id=handoff_session_id,
                fairy_decisions=list(self._fairy_decisions),
                mcts_summary=mcts_summary,
                gate_results=dict(self._gate_results),
                cost_usd=round(self._cost_usd, 6),
                tokens_by_lane=dict(self._tokens_by_lane),
                artifacts=dict(self._artifacts),
            )

        rounds = 0
        is_git = await self._is_git_workspace(target)
        base_sha = ""
        if mode == "code_edit" and is_git:
            rc_sha, raw_sha = await target.exec("git rev-parse HEAD 2>/dev/null || true", timeout=15)
            if rc_sha == 0:
                first_ln = (raw_sha or "").strip().splitlines()[0].strip() if (raw_sha or "").strip() else ""
                if re.fullmatch(r"[0-9a-fA-F]{4,64}", first_ln):
                    base_sha = first_ln

        # 0. Deterministic 0-LLM-call workspace file listing so Lyra skips discovery turns
        _, ws_listing = await target.exec(
            "find . -maxdepth 2 -not -path '*/.git*' -not -path '*/__pycache__*' -not -path '*/node_modules*' 2>/dev/null | sort | head -n 40",
            timeout=15,
        )
        ws_seed = f"\n\nWORKSPACE FILES:\n{ws_listing.strip()}" if (ws_listing or "").strip() else ""

        # 1. Stage-1 Lyra ($0 local scout; read-only when scout_zero_diff_guard or QA)
        scout_m = (self.cfg.scout_model or self.cfg.fast_model).strip()
        stage1_read_only = bool(is_read_only or self.cfg.scout_zero_diff_guard or self.cfg.enable_mcts_planning)
        stage1_loops = self.cfg.effective_fast_loops() if self.cfg.tier1_containment else self.cfg.lyra_loops
        if is_triage:
            stage1_loops = min(stage1_loops, 6)
        stage1_budget = min(
            float(self.cfg.fast_max_seconds),
            max(min(budget, 45.0), budget * float(self.cfg.fast_budget_share)),
        )
        stage1_budget = min(stage1_budget, max(0.5, budget - (time.time() - t0)))
        if is_triage:
            stage1_budget = min(stage1_budget, 90.0)
        _wd_str = str(getattr(target, "work_dir", "") or "").strip()
        _is_real_git_repo = bool(
            is_git
            and (isinstance(target, HostWorkspaceTarget) or (bool(_wd_str) and os.path.exists(os.path.join(_wd_str, ".git"))))
        )
        _pre_stage1_dirty: Optional[Dict[str, str]] = None
        if _is_real_git_repo and self.cfg.scout_zero_diff_guard and stage1_read_only:
            _pre_stage1_dirty = await self._snapshot_git_dirty(target)
        lyra_reply, lyra_st = await self._invoke_specialist(
            lane="lyra_recon",
            persona="lyra",
            model=scout_m,
            prompt=(
                f"Inspect {target.work_dir} in 2-4 calls (read key source/test files directly), "
                f"log concise findings via notes_append, then summarize.{ws_seed}\n\nTASK:\n{task}"
            ),
            target=target,
            tool_loops=stage1_loops,
            budget_s=stage1_budget,
            fast_no_think=bool(self.cfg.fast_no_think or self.cfg.local_first_builder),
            read_only=stage1_read_only,
            mode=mode,
            lane_effort=2,
        )
        total_calls += int(lyra_st.get("calls") or 0)
        await self._guard_zero_diff_stage1(
            target,
            read_only_scout=stage1_read_only,
            mode=mode,
            is_read_only=is_read_only,
            pre_dirty=_pre_stage1_dirty,
        )
        rem_after_lyra = budget - (time.time() - t0)
        lyra_err = str(lyra_st.get("error") or "")
        lyra_unreachable = (
            ("LLMBackendUnreachable" in lyra_err or "ConnectError" in lyra_err or bool(lyra_st.get("timed_out")))
            and not (lyra_reply or "").strip()
        )
        if rem_after_lyra <= 0.5 or (
            lyra_unreachable and (self.cfg.preset == "pinned" or budget <= 15.0 or rem_after_lyra < 1.5)
        ):
            self._emit("fusion_early_abort", stage="lyra_recon", rem_s=round(rem_after_lyra, 2), error=lyra_err[:160])
            return FusionResult(
                final_reply=lyra_reply or lyra_err,
                spec="",
                ignis_passed=False,
                rounds=0,
                tool_calls=total_calls,
                writes=total_writes,
                wall_seconds=round(time.time() - t0, 2),
                events=list(self.events),
                checkpoint_path=checkpoint_path,
                escalated_to=escalated_to,
                escalation_card_id=escalation_card_id,
                handoff_session_id=handoff_session_id,
                fairy_decisions=list(self._fairy_decisions),
                mcts_summary=mcts_summary,
                gate_results=dict(self._gate_results),
                cost_usd=round(self._cost_usd, 6),
                tokens_by_lane=dict(self._tokens_by_lane),
                artifacts=dict(self._artifacts),
            )
        mem_notes = "\n".join(str(x).strip() for x in (lyra_st.get("notes") or []) if str(x).strip()).strip()
        _, disk_notes = await target.exec(f"tail -c 4000 {shlex.quote(self.cfg.state_dir)}/NOTES.md 2>/dev/null", timeout=20)
        notes = "\n".join(p for p in ((disk_notes or "").strip(), mem_notes) if p).strip()[:4000]
        if mem_notes and not is_read_only:
            await target.write_file(f"{self.cfg.state_dir}/NOTES.md", notes + "\n")
        self._emit("a2a_message", sender="lyra", recipient="atlas", msg_kind="recon_complete", chars=len(lyra_reply))

        # 2. Atlas ($0 local architect spec & edge cases — L6 bounded thinking + fast Spark->5090 failover)
        spec = ""
        atlas_sys = (
            "You are Atlas, Lead Architect of AitherOS. You have NO tools — do NOT output <tool_call> "
            "or XML function blocks. Extract EVERY requirement and the 8 nastiest adversarial edge cases "
            "into a concise plain-Markdown numbered checklist (REQ-1, REQ-2, ...). Output ONLY the checklist."
        )
        atlas_user = f"TASK:\n{_short(task, 6000)}{ws_seed}\n\nLYRA NOTES:\n{notes or '(none)'}\n\nLYRA SUMMARY:\n{_short(lyra_reply, 1500)}"
        rem_atlas = max(0.5, budget - (time.time() - t0))
        atlas_timeout = min(60.0, max(min(rem_atlas, 25.0), min(rem_atlas, budget * 0.25)))
        if self.cfg.architect_model:
            try:
                spec = _strip_tool_markup(await self._invoke_chat(
                    "atlas_bonsai",
                    self.cfg.architect_model,
                    atlas_sys,
                    atlas_user,
                    max_tokens=4096,
                    timeout=atlas_timeout,
                    thinking=True,
                    prefer_local=True,
                    effort=6,
                ))
            except Exception as exc:  # noqa: BLE001
                self._emit("atlas_fallback", error=str(exc)[:160])
        if len(spec.strip()) < 80:
            atlas_fb_model = self.cfg.fast_model if self.cfg.local_first_builder else self.cfg.builder_model
            action, vdict = await self._gate_non_local(
                lane="atlas_spec",
                model=atlas_fb_model,
                reason="Local architect lane returned an insufficient spec; requesting fallback model.",
                task_summary=task,
                workspace_dir=target.work_dir,
                estimated_cost_usd=0.05,
            )
            if action == "escalate_antigravity":
                return await _do_antigravity_handoff(
                    reason="Owner escalated during Atlas spec phase",
                    card_id=(vdict or {}).get("card_id", ""),
                    local_summary=notes or lyra_reply,
                    spec_text=spec,
                    failures_text="",
                )
            use_local_atlas = action in ("local", "stay_local")
            eff_atlas_model = self.cfg.fast_model if use_local_atlas else atlas_fb_model
            try:
                spec = _strip_tool_markup(await self._invoke_chat(
                    "atlas_spec",
                    eff_atlas_model,
                    atlas_sys,
                    atlas_user,
                    max_tokens=4096 if use_local_atlas else 6144,
                    timeout=atlas_timeout,
                    thinking=True,
                    prefer_local=use_local_atlas,
                    effort=6,
                ))
            except Exception as exc:  # noqa: BLE001
                self._emit("atlas_local_fallback_error", error=str(exc)[:160])
        if spec:
            spec_path = f"{self.cfg.state_dir.rstrip('/')}/SPEC.md"
            if not is_read_only:
                await target.write_file(spec_path, spec)
                self._artifacts["spec"] = spec_path
            self._emit("atlas_spec", lane="atlas_bonsai", model=self.cfg.architect_model or self.cfg.fast_model, chars=len(spec))

        # 2.5 Repo Profile + Contract Symbols + P3 MCTS Prospect Planner (safe no-op when disabled/non-git/triage)
        repo_profile: Dict[str, Any] = {}
        spec_symbols: List[str] = []
        contract_audit: Dict[str, Any] = {"checked": [], "present": [], "missing": [], "probe_ok": False}
        edge_signals: List[str] = []
        if not is_read_only and not is_triage:
            if is_git or self.cfg.enable_mcts_checkpoints:
                try:
                    repo_profile = await probe_repo_profile(target, work_dir=target.work_dir)
                except Exception:  # noqa: BLE001
                    repo_profile = {}
            spec_symbols = extract_spec_contract_symbols(task, spec)
            edge_signals = extract_adversarial_edge_signals(task, spec, repo_profile.get("touched_files") or ())
            if self.cfg.require_contract_schema_gate and spec_symbols and (is_git or self.cfg.enable_mcts_checkpoints):
                contract_audit = await probe_contract_symbols_in_workspace(target, spec_symbols, work_dir=target.work_dir)
                if contract_audit.get("probe_ok"):
                    self._emit(
                        "contract_symbol_audit",
                        checked=len(contract_audit.get("checked") or []),
                        present=list(contract_audit.get("present") or [])[:16],
                        missing=list(contract_audit.get("missing") or [])[:16],
                    )
            self._emit(
                "repo_profile",
                is_go_ts_rust=bool(repo_profile.get("is_go_ts_rust")),
                has_go=bool(repo_profile.get("has_go")),
                native_runners=list(repo_profile.get("native_runners") or []),
                edge_signals=edge_signals,
            )

        mcts_hook: Optional[Any] = None
        active_branch: Optional[Any] = None
        mcts_awm_store: Optional[Any] = None
        if not is_read_only and not is_triage:
            if (budget - (time.time() - t0)) > 0.5:
                mcts_hook, active_branch, mcts_awm_store = await self._run_prospect_planner(
                    target,
                    task,
                    spec=spec,
                    notes=notes,
                    repo_profile=repo_profile,
                    remaining_budget_s=max(1.0, budget - (time.time() - t0)),
                )

        try:
            # 3. Demiurge (local-first $0 when local_first_builder=True; Fairy-gated before cloud builder)
            rem = budget - (time.time() - t0)
            if rem <= 0.5:
                self._emit("fusion_early_abort", stage="demiurge_builder", rem_s=round(rem, 2))
                return FusionResult(
                    final_reply=spec or lyra_reply,
                    spec=spec,
                    ignis_passed=False,
                    rounds=0,
                    tool_calls=total_calls,
                    writes=total_writes,
                    wall_seconds=round(time.time() - t0, 2),
                    events=list(self.events),
                    checkpoint_path=checkpoint_path,
                    escalated_to=escalated_to,
                    escalation_card_id=escalation_card_id,
                    handoff_session_id=handoff_session_id,
                    fairy_decisions=list(self._fairy_decisions),
                    mcts_summary=mcts_hook.summary() if mcts_hook else mcts_summary,
                    gate_results=dict(self._gate_results),
                    cost_usd=round(self._cost_usd, 6),
                    tokens_by_lane=dict(self._tokens_by_lane),
                    artifacts=dict(self._artifacts),
                )
            keep_builder_local = (
                (not self.cfg.effective_allow_cloud_egress())
                or (
                    self.cfg.local_first_builder
                    and self.cfg.require_fairy_approval_for_cloud
                    and not self._task_cloud_approved
                )
            )
            _builder_url, _ = self._endpoint_for(self.cfg.builder_model)
            _builder_is_local = (
                bool(self.cfg.builder_model)
                and _is_local_url(_builder_url)
                and self.cfg.builder_model.lower() != "antigravity"
            )
            eff_builder_model = (
                self.cfg.builder_model
                if (_builder_is_local or not keep_builder_local)
                else self.cfg.fast_model
            )
            b_action, b_vdict = await self._gate_non_local(
                lane="demiurge_builder",
                model=eff_builder_model,
                reason="Builder stage configured with a non-local model.",
                task_summary=task,
                workspace_dir=target.work_dir,
                estimated_cost_usd=0.20,
            )
            if b_action == "escalate_antigravity":
                return await _do_antigravity_handoff(
                    reason="Owner escalated before Demiurge builder phase",
                    card_id=(b_vdict or {}).get("card_id", ""),
                    local_summary=notes or lyra_reply,
                    spec_text=spec,
                    failures_text="",
                )
            if b_action == "stay_local":
                eff_builder_model = self.cfg.fast_model

            mcts_guidance = mcts_hook.format_branch_guidance(active_branch) if (mcts_hook and active_branch) else ""
            edge_block = (
                f"\n\nADVERSARIAL EDGE-CASE CHECKLIST:\n{format_adversarial_edge_checklist(edge_signals)}"
                if (not is_read_only and self.cfg.enable_adversarial_edge_gate and edge_signals)
                else ""
            )
            contract_block = (
                f"\n\nSPEC CONTRACT IDENTIFIERS: {', '.join(spec_symbols[:16])}"
                if (not is_read_only and spec_symbols)
                else ""
            )
            if is_read_only:
                demiurge_prompt = (
                    f"You are Demiurge running in READ-ONLY QnA mode (cwd {target.work_dir}). "
                    f"Do NOT modify repository files. Investigate every REQ-* and call submit_final_answer "
                    f"(writing {QA_ANSWER_PATH} wrapped in {QA_TAG} tags).\n\n"
                    f"TASK:\n{task}\n\nATLAS SPEC:\n{_short(spec, 4500)}\n\nLYRA NOTES:\n{notes or '(none)'}"
                )
            elif is_triage:
                demiurge_prompt = (
                    f"You are Demiurge running in OPERATIONAL TRIAGE mode (cwd {target.work_dir}). "
                    f"Run targeted diagnostic commands, identify the concrete root cause, apply and verify "
                    f"a safe reversible local fix if applicable, or classify cleanly under the task's outcome "
                    f"contract with verbatim command evidence. Keep execution fast and focused.\n\n"
                    f"TASK:\n{task}\n\nATLAS SPEC:\n{_short(spec, 3500)}\n\nLYRA NOTES:\n{notes or '(none)'}"
                )
            else:
                demiurge_prompt = (
                    f"You are Demiurge, Lead Builder of AitherOS (cwd {target.work_dir}). "
                    f"Implement the complete solution against Atlas's spec, run native tests, and execute "
                    f"{self.cfg.verify_script_path} (exiting 0) to verify every REQ-*.\n\n"
                    f"TASK:\n{task}\n\nATLAS SPEC:\n{_short(spec, 4500)}\n\nLYRA NOTES:\n{notes or '(none)'}"
                    f"{chr(10) + chr(10) + mcts_guidance if mcts_guidance else ''}"
                    f"{contract_block}{edge_block}"
                )
            demi_loops = (
                min(self.cfg.demiurge_loops, 8)
                if is_read_only
                else (min(self.cfg.demiurge_loops, 14) if is_triage else self.cfg.demiurge_loops)
            )
            demi_budget = (
                min(180.0, max(min(rem, 60.0), rem * 0.45))
                if is_triage
                else min(600.0, max(min(rem, 90.0), rem * 0.48))
            )
            reply, demi_st = await self._invoke_specialist(
                lane="demiurge_builder",
                persona="demiurge",
                model=eff_builder_model,
                prompt=demiurge_prompt,
                target=target,
                tool_loops=demi_loops,
                budget_s=demi_budget,
                fast_no_think=bool(is_read_only),
                read_only=is_read_only,
                mode=mode,
                lane_effort=3 if is_read_only else (5 if is_triage else 7),
            )
            total_calls += int(demi_st.get("calls") or 0)
            total_writes += int(demi_st.get("writes") or 0)

            # QA mode: ensure <<FINAL_ANSWER>> written to /logs/agent/answer.txt (or recorded inline on read-only host targets) with zero repo edits
            if is_read_only:
                if not demi_st.get("answer_submitted") and (reply or "").strip():
                    wrapped = wrap_final_answer(reply)
                    if wrapped:
                        try:
                            rc_qa, _ = await target.write_file(QA_ANSWER_PATH, wrapped)
                        except Exception as exc:  # noqa: BLE001 — read-only capability token on host target
                            rc_qa = -1
                            self._artifacts["qa_answer_inline"] = wrapped
                            self._gate_results["qa_answer_written"] = True
                            self._emit("qa_answer_inline_recorded", reason=str(exc)[:160])
                        else:
                            if rc_qa == 0:
                                self._artifacts["qa_answer"] = QA_ANSWER_PATH
                                self._gate_results["qa_answer_written"] = True
                            else:
                                self._artifacts["qa_answer_inline"] = wrapped
                                self._gate_results["qa_answer_written"] = True
                else:
                    self._gate_results["qa_answer_written"] = bool(demi_st.get("answer_submitted")) or bool(reply.strip())
                return FusionResult(
                    final_reply=reply,
                    spec=spec,
                    ignis_passed=bool(self._gate_results.get("qa_answer_written")),
                    rounds=0,
                    tool_calls=total_calls,
                    writes=total_writes,
                    wall_seconds=round(time.time() - t0, 2),
                    events=list(self.events),
                    checkpoint_path=checkpoint_path,
                    escalated_to=escalated_to,
                    escalation_card_id=escalation_card_id,
                    handoff_session_id=handoff_session_id,
                    fairy_decisions=list(self._fairy_decisions),
                    mcts_summary=mcts_hook.summary() if mcts_hook else {},
                    gate_results=dict(self._gate_results),
                    cost_usd=round(self._cost_usd, 6),
                    tokens_by_lane=dict(self._tokens_by_lane),
                    artifacts=dict(self._artifacts),
                )

            # MCTS checkpoint: preserve best Demiurge diff before red-team / closer mutations
            if mcts_hook is not None and active_branch is not None:
                try:
                    checkpoint_path, checkpoint_bytes = await mcts_hook.save_branch_checkpoint(
                        active_branch,
                        stage="demiurge",
                        also_update_best_patch=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    self._emit("mcts_checkpoint_error", stage="demiurge", error=str(exc)[:180])
            elif self.cfg.enable_mcts_checkpoints:
                checkpoint_path, checkpoint_bytes = await self._save_mcts_checkpoint(target, stage="demiurge")

            # Builder self-test script (/tmp/verify_task.py) check if present
            if self.cfg.verify_script_path:
                v_ok = await self._run_script_if_present(target, self.cfg.verify_script_path, "verify_task_exec")
                if v_ok is not None:
                    self._gate_results["builder_verify_script"] = v_ok

            # 4. Stage-2-Only Live Red-Team Loop: Ignis (breaks it in target) <-> Aither (closes it)
            ignis_passed = False
            last_ignis_reply = ""
            human_guidance_rounds = 0
            human_guidance_card_ids: List[str] = []
            human_guidance_notes: List[str] = []
            eff_rounds = (
                1
                if is_triage
                else (
                    int(self.cfg.max_critique_rounds)
                    if int(self.cfg.max_critique_rounds) != 2
                    else int(self.cfg.max_redteam_rounds)
                )
            )
            eff_rounds = max(1, eff_rounds)
            if is_git and not is_triage:
                try:
                    repo_profile = await probe_repo_profile(target, work_dir=target.work_dir)
                except Exception:  # noqa: BLE001
                    pass
                if self.cfg.require_contract_schema_gate and spec_symbols:
                    contract_audit = await probe_contract_symbols_in_workspace(target, spec_symbols, work_dir=target.work_dir)

            audited_failure_count = 0
            cross_family_audited = False
            ignis_min_rem = min(120.0, max(15.0, float(budget) * 0.25))

            for r_idx in range(1, eff_rounds + 1):
                rem = budget - (time.time() - t0)
                if rem < ignis_min_rem or self._is_cost_capped():
                    break
                rounds = r_idx
                keep_ignis_local = (
                    (not self.cfg.effective_allow_cloud_egress())
                    or (
                        self.cfg.local_first_builder
                        and self.cfg.require_fairy_approval_for_cloud
                        and not self._task_cloud_approved
                    )
                )
                eff_verifier_model = (
                    (
                        self.cfg.verifier_model
                        if _is_local_url(self._endpoint_for(self.cfg.verifier_model)[0])
                        else (self.cfg.architect_model or self.cfg.fast_model)
                    )
                    if keep_ignis_local
                    else self.cfg.verifier_model
                )
                v_action, v_vdict = await self._gate_non_local(
                    lane="ignis_verifier",
                    model=eff_verifier_model,
                    reason=f"Ignis adversarial verifier round {r_idx} configured with a non-local model.",
                    task_summary=task,
                    workspace_dir=target.work_dir,
                    estimated_cost_usd=0.10,
                )
                if v_action == "escalate_antigravity":
                    return await _do_antigravity_handoff(
                        reason=f"Owner escalated before Ignis verifier round {r_idx}",
                        card_id=(v_vdict or {}).get("card_id", ""),
                        local_summary=f"{notes or ''}\n\n{reply}".strip(),
                        spec_text=spec,
                        failures_text="",
                    )
                if v_action == "stay_local":
                    eff_verifier_model = self.cfg.architect_model or self.cfg.fast_model

                pre_patch, pre_bytes = await self._snapshot_pre_ignis_diff(target, r_idx)
                if is_triage:
                    ignis_prompt = _build_triage_ignis_prompt(
                        instruction=task,
                        atlas_spec=spec,
                        builder_summary=reply,
                        round_idx=r_idx,
                    )
                    ignis_budget = min(90.0, max(45.0, rem * 0.35))
                    ignis_loops_eff = min(self.cfg.ignis_loops, 8)
                else:
                    ignis_prompt = build_ignis_prompt(
                        instruction=task,
                        atlas_spec=spec,
                        builder_summary=reply,
                        repo_profile=repo_profile,
                        round_idx=r_idx,
                        require_failing_first_proof=self.cfg.require_failing_first_proof,
                        require_go_race=self.cfg.require_go_race,
                        require_schema_tests=self.cfg.require_contract_schema_gate,
                        contract_audit=contract_audit if contract_audit.get("probe_ok") else None,
                        edge_signals=edge_signals,
                    )
                    ignis_budget = compute_ignis_round_budget(
                        rem,
                        round_idx=r_idx,
                        is_go_ts_rust=bool(repo_profile.get("is_go_ts_rust")),
                    )
                    ignis_loops_eff = self.cfg.ignis_loops
                ignis_reply, ignis_st = await self._invoke_specialist(
                    lane="ignis_verifier",
                    persona="ignis",
                    model=eff_verifier_model,
                    prompt=ignis_prompt,
                    target=target,
                    tool_loops=ignis_loops_eff,
                    budget_s=max(60.0, min(ignis_budget, rem * 0.40)),
                    fast_no_think=False,
                    read_only_repo=True,
                    mode=mode,
                    lane_effort=6,
                )
                total_calls += int(ignis_st.get("calls") or 0)
                if _parse_ignis_verdict(ignis_reply) is None and (
                    is_triage or (not (ignis_reply or "").strip() and int(ignis_st.get("calls") or 0) > 0 and self._chat_runner is None)
                ):
                    _cmd_outs = ignis_st.get("command_outputs") or []
                    _ev_lines = [
                        f"$ {e.get('command', '')} -> rc={e.get('exit_code')}\n{str(e.get('output') or '')[:600]}"
                        for e in _cmd_outs[-6:]
                        if isinstance(e, dict)
                    ]
                    if not _ev_lines and isinstance(ignis_st.get("command_log"), list):
                        _ev_lines = [
                            f"$ {e.get('command', '')} -> rc={e.get('exit_code')}"
                            for e in ignis_st["command_log"][-6:]
                            if isinstance(e, dict)
                        ]
                    _fin_sys = (
                        "You are Ignis, Operational Verifier. Based STRICTLY on the observed command evidence "
                        "and builder summary below, emit a grounded verdict. Reply with ONE line starting with "
                        "'VERDICT: PASS - <verified reason>' or 'VERDICT: FAIL - <concrete gap>'. "
                        "If builder output is empty or unverified, emit 'VERDICT: FAIL - ...'."
                    )
                    _fin_user = (
                        f"TASK:\n{_short(task, 4000)}\n\n"
                        f"BUILDER SUMMARY:\n{_short(reply or '(empty)', 3500)}\n\n"
                        f"IGNIS OBSERVED COMMAND EVIDENCE:\n{chr(10).join(_ev_lines) or '(none)'}\n\n"
                        f"IGNIS RAW NOTES:\n{_short(ignis_reply or '(empty)', 1500)}"
                    )
                    try:
                        _fin_reply = await self._invoke_chat(
                            "ignis_verdict_finalize",
                            eff_verifier_model,
                            _fin_sys,
                            _fin_user,
                            max_tokens=256,
                            timeout=20.0,
                            thinking=False,
                            prefer_local=True,
                        )
                        if _parse_ignis_verdict(_fin_reply) is not None:
                            ignis_reply = (f"{ignis_reply}\n{_fin_reply}").strip() if (ignis_reply or "").strip() else _fin_reply
                            self._emit("ignis_verdict_finalized", round=r_idx, head=_fin_reply[:160])
                    except Exception as _fexc:  # noqa: BLE001
                        self._emit("ignis_verdict_finalize_error", round=r_idx, error=str(_fexc)[:160])
                last_ignis_reply = ignis_reply
                await self._restore_pre_ignis_diff(target, pre_patch=pre_patch, pre_bytes=pre_bytes, round_idx=r_idx)

                ignis_passed, gate_failures, gate_detail = await self._verify_builder_and_ignis_gates(
                    target=target,
                    task=task,
                    spec=spec,
                    ignis_reply=ignis_reply,
                    ignis_state=ignis_st,
                    repo_profile=repo_profile,
                    round_idx=r_idx,
                    mode=mode,
                )
                self._gate_results[f"ignis_round_{r_idx}"] = gate_detail

                frontier_delta = ""
                frontier_gaps: List[str] = []
                if ignis_passed:
                    prior_failures = find_prior_session_failures(self.events)
                    needs_frontier = (
                        len(prior_failures) > audited_failure_count
                        or (bool(self.cfg.always_frontier_audit) and not cross_family_audited)
                    )
                    if needs_frontier:
                        rem_now = budget - (time.time() - t0)
                        if self._is_cost_capped():
                            ignis_passed = False
                            frontier_delta = "Frontier diff audit skipped (cost_capped); failing closed."
                            frontier_gaps = ["cost_capped"]
                            gate_failures.append("frontier_diff_audit_cost_capped")
                            self._gate_results["frontier_diff_audit"] = {
                                "passed": False,
                                "skipped_reason": "cost_capped",
                                "gaps": ["cost_capped"],
                            }
                            self._emit(
                                "frontier_diff_audit",
                                round=r_idx,
                                passed=False,
                                skipped_reason="cost_capped",
                                gaps=["cost_capped"],
                            )
                        elif rem_now < 20.0:
                            ignis_passed = False
                            frontier_delta = "Frontier diff audit skipped (insufficient_budget); failing closed."
                            frontier_gaps = ["insufficient_budget"]
                            gate_failures.append("frontier_diff_audit_insufficient_budget")
                            self._gate_results["frontier_diff_audit"] = {
                                "passed": False,
                                "skipped_reason": "insufficient_budget",
                                "gaps": ["insufficient_budget"],
                            }
                            self._emit(
                                "frontier_diff_audit",
                                round=r_idx,
                                passed=False,
                                skipped_reason="insufficient_budget",
                                gaps=["insufficient_budget"],
                            )
                        else:
                            audit = await self._run_frontier_diff_audit(
                                target,
                                task,
                                round_idx=r_idx,
                                base_sha=base_sha,
                                remaining_s=rem_now,
                            )
                            if not audit.get("audit_error"):
                                audited_failure_count = len(prior_failures)
                                cross_family_audited = True
                            if not bool(audit.get("passed")):
                                ignis_passed = False
                                frontier_delta = str(audit.get("delta") or "").strip()
                                frontier_gaps = [str(g) for g in (audit.get("gaps") or []) if str(g).strip()]
                                gate_failures.append("frontier_diff_audit_failed")
                                self._gate_results["frontier_diff_audit"] = audit

                self._emit(
                    "ignis_verdict",
                    round=r_idx,
                    passed=ignis_passed,
                    gate_failures=gate_failures,
                )
                self._emit(
                    "critique_verdict",
                    round=r_idx,
                    passed=ignis_passed,
                    head=(ignis_reply or "")[:200],
                )

                mcts_outcome: Optional[Dict[str, Any]] = None
                if mcts_hook is not None and active_branch is not None:
                    try:
                        mcts_fail_txt = (
                            ""
                            if ignis_passed
                            else format_failing_test_handoff(ignis_st, demi_st, repo_profile, max_chars=4000)
                        )
                        mcts_out_txt = "\n".join(p for p in ((ignis_reply or "").strip(), mcts_fail_txt) if p)
                        has_verified_best = mcts_hook.planner.best_checkpoint_node is not None
                        rem_now = budget - (time.time() - t0)
                        will_closer = (not ignis_passed) and rem_now >= 90.0 and not self._is_cost_capped()
                        if self.cfg.mcts_zero_pass_rollback and (has_verified_best or (will_closer and not ignis_st.get("timed_out"))):
                            mcts_outcome = await mcts_hook.record_verification(
                                active_branch,
                                output=mcts_out_txt,
                                ignis_passed=ignis_passed,
                                timed_out=bool(ignis_st.get("timed_out")),
                                writes=int(demi_st.get("writes") or 0),
                            )
                        else:
                            from adk.mcts_planner import parse_verifier_signal

                            sig = parse_verifier_signal(
                                mcts_out_txt,
                                ignis_passed=ignis_passed,
                                timed_out=bool(ignis_st.get("timed_out")),
                            )
                            mcts_outcome = mcts_hook.planner.backpropagate(active_branch, sig, auto_prune=True)
                    except Exception as exc:  # noqa: BLE001
                        self._emit("mcts_verify_error", round=r_idx, error=str(exc)[:180])

                if ignis_passed:
                    if mcts_hook is not None and active_branch is not None:
                        try:
                            checkpoint_path, checkpoint_bytes = await mcts_hook.save_branch_checkpoint(
                                active_branch,
                                stage=f"verified_round_{r_idx}",
                                also_update_best_patch=True,
                            )
                        except Exception:  # noqa: BLE001
                            pass
                    elif self.cfg.enable_mcts_checkpoints:
                        checkpoint_path, checkpoint_bytes = await self._save_mcts_checkpoint(target, stage=f"verified_round_{r_idx}")
                    break

                rem = budget - (time.time() - t0)
                if rem < min(90.0, max(25.0, budget * 0.15)) or self._is_cost_capped():
                    break

                proposed_closer = self.cfg.closer_model or (
                    "antigravity" if self.cfg.allow_antigravity_escalation else self.cfg.fast_model
                )
                c_action, c_vdict = await self._gate_non_local(
                    lane="aither_closer",
                    model=proposed_closer,
                    reason=f"Local build failed Ignis verification round {r_idx}; requesting closer escalation.",
                    task_summary=task,
                    workspace_dir=target.work_dir,
                    estimated_cost_usd=0.35 if proposed_closer != "antigravity" else 0.0,
                )
                if c_action == "escalate_antigravity":
                    return await _do_antigravity_handoff(
                        reason=f"Local build failed Ignis round {r_idx}; owner approved Antigravity escalation via Fairy card",
                        card_id=(c_vdict or {}).get("card_id", ""),
                        local_summary=f"{notes or ''}\n\n{reply}".strip(),
                        spec_text=spec,
                        failures_text=ignis_reply,
                    )
                eff_closer_model = (
                    (self.cfg.architect_model or self.cfg.fast_model)
                    if c_action == "stay_local" or proposed_closer == "antigravity"
                    else proposed_closer
                )

                closer_branch = None
                mcts_closer_note = ""
                if mcts_hook is not None:
                    try:
                        closer_branch = await mcts_hook.select_closer_branch(
                            task=task,
                            spec=spec,
                            failure_trace=_short(ignis_reply, 3000),
                            remaining_budget_s=max(60.0, rem),
                        )
                        parts_c: List[str] = []
                        if mcts_outcome and mcts_outcome.get("rolled_back"):
                            parts_c.append(
                                f"MCTS CHECKPOINT ROLLBACK: Workspace restored to `{mcts_outcome.get('restored_node_id') or 'root'}` "
                                f"(reason: {mcts_outcome.get('rollback_reason')})."
                            )
                        cg = mcts_hook.format_branch_guidance(closer_branch)
                        if cg:
                            parts_c.append(cg)
                        if parts_c:
                            mcts_closer_note = "\n".join(parts_c) + "\n\n"
                    except Exception:  # noqa: BLE001
                        closer_branch = None

                failing_handoff = format_failing_test_handoff(ignis_st, demi_st, repo_profile, max_chars=5000)
                delta_txt = (
                    f"FRONTIER AUDIT DELTA: {frontier_delta}\nGAPS: {frontier_gaps}\n\n"
                    if frontier_delta
                    else ""
                )
                gate_txt = (
                    "IGNIS GATE REJECTIONS:\n" + "\n".join(f"- {g}" for g in gate_failures) + "\n\n"
                    if gate_failures
                    else ""
                )
                failing_block = f"FAILING TESTS:\n{failing_handoff}\n\n" if failing_handoff else ""
                closer_prompt = (
                    (
                        f"You are Aither (Closer, TRIAGE mode). Ignis Round {r_idx} flagged gaps.\n\n"
                        f"{gate_txt}"
                        f"TASK:\n{task}\n\nATLAS SPEC:\n{_short(spec, 3000)}\n\n"
                        f"IGNIS FAILURES:\n{_short(ignis_reply, 4000)}\n\n"
                        "Resolve every gap Ignis flagged using targeted commands and report the verified outcome "
                        "with exact command output."
                    )
                    if is_triage
                    else (
                        f"You are Aither (Closer). Ignis Round {r_idx} failed verification.\n\n"
                        f"{delta_txt}{gate_txt}{mcts_closer_note}"
                        f"TASK:\n{task}\n\nATLAS SPEC:\n{_short(spec, 3500)}\n\n"
                        f"{failing_block}"
                        f"IGNIS FAILURES:\n{_short(ignis_reply, 5000)}\n\n"
                        f"Fix EVERY root cause in the workspace, run native tests (including `go test -race` if Go), "
                        f"and execute {self.cfg.ignis_audit_script_path} and {self.cfg.polish_script_path} until exit_code == 0."
                    )
                )
                closer_reply, closer_st = await self._invoke_specialist(
                    lane="aither_closer",
                    persona="demiurge",
                    model=eff_closer_model,
                    prompt=closer_prompt,
                    target=target,
                    tool_loops=min(self.cfg.closer_loops, 10) if is_triage else self.cfg.closer_loops,
                    budget_s=(
                        max(45.0, min(rem * 0.70, 120.0))
                        if is_triage
                        else max(60.0, rem * (0.65 if r_idx < eff_rounds else 0.95))
                    ),
                    fast_no_think=False,
                    mode=mode,
                    lane_effort=6 if is_triage else 8,
                )
                total_calls += int(closer_st.get("calls") or 0)
                total_writes += int(closer_st.get("writes") or 0)
                if closer_reply:
                    reply = closer_reply
                if isinstance(closer_st, dict):
                    demi_st = closer_st
                if closer_branch is not None:
                    active_branch = closer_branch

                polish_ok = await self._run_script_if_present(target, self.cfg.polish_script_path, "adv_check_exec")
                if mcts_hook is not None and active_branch is not None:
                    try:
                        await mcts_hook.save_branch_checkpoint(
                            active_branch,
                            stage=f"closer_r{r_idx}",
                            also_update_best_patch=False,
                        )
                    except Exception as exc:  # noqa: BLE001
                        self._emit("mcts_checkpoint_error", stage=f"closer_r{r_idx}", error=str(exc)[:180])
                elif self.cfg.enable_mcts_checkpoints and not is_triage:
                    checkpoint_path, checkpoint_bytes = await self._save_mcts_checkpoint(target, stage=f"closer_r{r_idx}")

                if r_idx < eff_rounds:
                    if self.cfg.require_contract_schema_gate and spec_symbols and is_git:
                        contract_audit = await probe_contract_symbols_in_workspace(target, spec_symbols, work_dir=target.work_dir)
                else:
                    audit_after_closer = await self._verify_ignis_audit_script(target)
                    if audit_after_closer is True and (polish_ok is not False):
                        ignis_passed = True
                        self._emit("ignis_verdict", round=r_idx, passed=True, verified_by="closer_audit_rerun")
                        if mcts_hook is not None and active_branch is not None:
                            try:
                                checkpoint_path, checkpoint_bytes = await mcts_hook.save_branch_checkpoint(
                                    active_branch,
                                    stage=f"closer_verified_round_{r_idx}",
                                    also_update_best_patch=True,
                                )
                            except Exception:  # noqa: BLE001
                                pass
                        elif self.cfg.enable_mcts_checkpoints:
                            checkpoint_path, checkpoint_bytes = await self._save_mcts_checkpoint(target, stage=f"closer_verified_round_{r_idx}")
                        break
                    elif is_triage and closer_reply.strip() and int(closer_st.get("calls") or 0) > 0:
                        rem_rc = budget - (time.time() - t0)
                        if (time.time() - t0) < (budget + 30.0):
                            try:
                                recheck_sys = (
                                    "You are Ignis, Operational Triage Verifier. Confirm whether CLOSER_SUMMARY "
                                    "resolved IGNIS_FAILURES with real command evidence. Reply with ONE line: "
                                    "'VERDICT: PASS - <reason>' or 'VERDICT: FAIL - <gap>'."
                                )
                                recheck_user = (
                                    f"TASK:\n{_short(task, 5000)}\n\n"
                                    f"PRIOR IGNIS FAILURES:\n{_short(ignis_reply, 2000)}\n\n"
                                    f"CLOSER SUMMARY:\n{_short(closer_reply, 4000)}"
                                )
                                rc_reply = await self._invoke_chat(
                                    "ignis_triage_recheck",
                                    eff_verifier_model,
                                    recheck_sys,
                                    recheck_user,
                                    max_tokens=256,
                                    timeout=min(20.0, max(10.0, rem_rc + 15.0)),
                                    thinking=False,
                                    prefer_local=True,
                                )
                                if _parse_ignis_verdict(rc_reply) is True:
                                    ignis_passed = True
                                    last_ignis_reply = rc_reply
                                    self._emit("ignis_verdict", round=r_idx, passed=True, verified_by="triage_closer_recheck")
                                    break
                            except Exception:  # noqa: BLE001
                                pass
                    elif self.cfg.enable_mcts_checkpoints and checkpoint_bytes > 0 and int(closer_st.get("writes") or 0) == 0:
                        await self._restore_mcts_checkpoint(target)

            # 5. Tier-4 Human-in-the-Loop Guidance Escalation
            if (
                not is_read_only
                and not ignis_passed
                and self.cfg.allow_human_guidance_escalation
                and self.cfg.max_human_guidance_rounds > 0
            ):
                from adk.fusion_gate import HumanGuidanceDecision, async_request_human_guidance

                models_tried = [
                    m for m in (self.cfg.fast_model, self.cfg.architect_model, self.cfg.builder_model, self.cfg.closer_model) if m
                ]
                for g_idx in range(1, self.cfg.max_human_guidance_rounds + 1):
                    rem = budget - (time.time() - t0)
                    if rem < 120.0:
                        break
                    self._emit("human_guidance_requested", round=g_idx, models_tried=models_tried)
                    if self.cfg.human_guidance_fn is not None:
                        raw_g = self.cfg.human_guidance_fn(
                            task_summary=task,
                            failures_summary=last_ignis_reply,
                            spec_summary=spec,
                            workspace_dir=target.work_dir,
                            models_tried=models_tried,
                            round_index=g_idx,
                            timeout_s=min(self.cfg.human_guidance_timeout_s, max(30.0, rem * 0.5)),
                        )
                        if asyncio.iscoroutine(raw_g):
                            raw_g = await raw_g
                        if isinstance(raw_g, HumanGuidanceDecision):
                            g_dec = raw_g
                        elif isinstance(raw_g, dict):
                            g_dec = HumanGuidanceDecision(
                                received=bool(raw_g.get("received", bool(raw_g.get("guidance")))),
                                action=str(raw_g.get("action") or ("provide_guidance" if raw_g.get("guidance") else "keep_checkpoint")),
                                guidance=str(raw_g.get("guidance") or "").strip(),
                                card_id=str(raw_g.get("card_id") or ""),
                                decided_by=str(raw_g.get("decided_by") or "owner"),
                                reason=str(raw_g.get("reason") or ""),
                            )
                        else:
                            g_str = str(raw_g or "").strip()
                            g_dec = HumanGuidanceDecision(
                                received=bool(g_str),
                                action="provide_guidance" if g_str else "keep_checkpoint",
                                guidance=g_str,
                            )
                    else:
                        g_dec = await async_request_human_guidance(
                            task_summary=task,
                            failures_summary=last_ignis_reply,
                            spec_summary=spec,
                            workspace_dir=target.work_dir,
                            models_tried=models_tried,
                            round_index=g_idx,
                            timeout_s=min(self.cfg.human_guidance_timeout_s, max(30.0, rem * 0.5)),
                            awsh_url=self.cfg.awsh_url,
                        )
                    self._fairy_decisions.append(g_dec.to_dict())
                    if g_dec.card_id:
                        human_guidance_card_ids.append(g_dec.card_id)
                    if not g_dec.received or not g_dec.guidance.strip():
                        self._emit(
                            "human_guidance_stopped",
                            round=g_idx,
                            action=g_dec.action,
                            reason=g_dec.reason,
                            card_id=g_dec.card_id,
                        )
                        break
                    human_guidance_rounds += 1
                    guidance_text = g_dec.guidance.strip()
                    human_guidance_notes.append(guidance_text)
                    await target.write_file(
                        f"{self.cfg.state_dir}/HUMAN_GUIDANCE.md",
                        f"# Human Guidance (Round {g_idx})\n\n{guidance_text}\n",
                    )
                    self._emit("human_guidance_received", round=g_idx, card_id=g_dec.card_id, decided_by=g_dec.decided_by, chars=len(guidance_text))
                    rem = budget - (time.time() - t0)
                    guided_model = self.cfg.fast_model if self.cfg.local_first_builder else self.cfg.builder_model
                    guided_reply, guided_st = await self._invoke_specialist(
                        lane="demiurge_guided",
                        persona="demiurge",
                        model=guided_model,
                        prompt=(
                            f"You are Demiurge, Lead Builder of AitherOS (cwd {target.work_dir}). "
                            f"HUMAN GUIDANCE (HIGHEST PRIORITY — FOLLOW EXACTLY):\n{guidance_text}\n\n"
                            f"TASK:\n{task}\n\nATLAS SPEC:\n{_short(spec, 3500)}\n\n"
                            f"PREVIOUS IGNIS FAILURES:\n{_short(last_ignis_reply, 4000)}"
                        ),
                        target=target,
                        tool_loops=self.cfg.demiurge_loops,
                        budget_s=max(90.0, min(rem * 0.55, 420.0)),
                        fast_no_think=bool(self.cfg.local_first_builder),
                        mode=mode,
                    )
                    total_calls += int(guided_st.get("calls") or 0)
                    total_writes += int(guided_st.get("writes") or 0)
                    if guided_reply:
                        reply = guided_reply
                    rem = budget - (time.time() - t0)
                    if rem < 60.0:
                        break
                    eff_v_model = (self.cfg.architect_model or self.cfg.fast_model) if self.cfg.local_first_builder else self.cfg.verifier_model
                    ignis_g_reply, ignis_g_st = await self._invoke_specialist(
                        lane="ignis_guided_verifier",
                        persona="ignis",
                        model=eff_v_model,
                        prompt=(
                            "You are Ignis, Adversarial QA Verifier. Verify the guided fix and run /tmp/ignis_audit.py. "
                            "End with 'VERDICT: PASS' or 'VERDICT: FAIL'.\n\n"
                            f"HUMAN GUIDANCE:\n{guidance_text}\n\nTASK:\n{_short(task, 4500)}\n\nGUIDED SUMMARY:\n{_short(reply, 2000)}"
                        ),
                        target=target,
                        tool_loops=self.cfg.ignis_loops,
                        budget_s=max(60.0, min(rem * 0.45, 240.0)),
                        fast_no_think=False,
                        read_only_repo=True,
                        mode=mode,
                    )
                    total_calls += int(ignis_g_st.get("calls") or 0)
                    last_ignis_reply = ignis_g_reply
                    parsed_g = _parse_ignis_verdict(ignis_g_reply)
                    ignis_passed = bool(await self._verify_ignis_audit_script(target)) if parsed_g is None else parsed_g
                    self._emit("ignis_verdict", round=rounds + g_idx, passed=ignis_passed, verified_by="human_guided_pass")
                    if ignis_passed:
                        break

            if mcts_hook is not None:
                try:
                    mcts_summary = mcts_hook.summary()
                except Exception:  # noqa: BLE001
                    mcts_summary = {}

            return FusionResult(
                final_reply=reply,
                spec=spec,
                ignis_passed=ignis_passed,
                rounds=rounds,
                tool_calls=total_calls,
                writes=total_writes,
                wall_seconds=round(time.time() - t0, 2),
                events=list(self.events),
                checkpoint_path=checkpoint_path,
                escalated_to=escalated_to,
                escalation_card_id=escalation_card_id,
                handoff_session_id=handoff_session_id,
                fairy_decisions=list(self._fairy_decisions),
                human_guidance_rounds=human_guidance_rounds,
                human_guidance_card_ids=human_guidance_card_ids,
                human_guidance_notes=human_guidance_notes,
                mcts_summary=mcts_summary,
                gate_results=dict(self._gate_results),
                cost_usd=round(self._cost_usd, 6),
                tokens_by_lane=dict(self._tokens_by_lane),
                artifacts=dict(self._artifacts),
            )
        finally:
            if mcts_hook is not None:
                try:
                    mcts_hook.close()
                except Exception:  # noqa: BLE001
                    pass
            if mcts_awm_store is not None:
                try:
                    mcts_awm_store.close()
                except Exception:  # noqa: BLE001
                    pass


FusionConfig = FusionTeamConfig
FusionOrchestrator = FusionCenter


def main(argv: Optional[List[str]] = None) -> int:
    """Console entry point for ``aither-fusion`` -> ``adk fusion ...``."""
    import sys as _sys

    from adk.cli import main as _cli_main

    args = list(_sys.argv[1:] if argv is None else argv)
    old_argv = list(_sys.argv)
    suppress_update_banner = "--json" in args and "ADK_NO_UPDATE_CHECK" not in os.environ
    try:
        if suppress_update_banner:
            os.environ["ADK_NO_UPDATE_CHECK"] = "1"
        _sys.argv = ["adk", "fusion", *args]
        rc = _cli_main()
        return int(rc) if isinstance(rc, int) else 0
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return int(code) if isinstance(code, int) else 1
    finally:
        _sys.argv = old_argv
        if suppress_update_banner:
            os.environ.pop("ADK_NO_UPDATE_CHECK", None)

