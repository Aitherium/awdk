#!/usr/bin/env python3
"""Stdio MCP server for the Aither Fusion Copilot Antigravity plugin.

Exposes:
  - fusion_run
  - fusion_policy
  - fusion_usage
  - fusion_deliver_deal
  - fusion_deep_research
  - fusion_clean_room
  - fusion_rea_toolchain
  - fusion_workforce_catalog
  - fusion_business_pilot
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import errno
import http.client
import ipaddress
import json
import os
from pathlib import Path
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

SERVER_NAME = "aither-fusion-copilot"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"

DEFAULT_ROUTER_URL = "https://127.0.0.1:8150"
DEFAULT_HARNESS_URL = "http://127.0.0.1:8362"
DEFAULT_CLOUD_GATEWAY_URL = "https://mcp.aitherium.com"
LOCAL_CPU_PORTS: tuple[int, ...] = (8080, 8090, 8200, 8209, 11434)
_TAILNET_NET = ipaddress.ip_network("100.64.0.0/10")

_REPO_ROOT_CANDIDATES = [
    p
    for p in (
        Path(os.environ["AITHEROS_ROOT"]).expanduser() if os.environ.get("AITHEROS_ROOT") else None,
        Path(os.environ["AITHEROS_REPO"]).expanduser() if os.environ.get("AITHEROS_REPO") else None,
        Path(__file__).resolve().parents[4] if len(Path(__file__).resolve().parents) > 4 else None,
        Path.cwd(),
    )
    if p is not None
]


def _looks_like_repo_root(p: Path) -> bool:
    return (
        (p / "AitherOS" / "lib").is_dir()
        or (p / "awdk" / "adk").is_dir()
        or (p / "adk").is_dir()
    )


def _discover_repo_roots() -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path | None) -> None:
        if p is None:
            return
        try:
            resolved = p.expanduser().resolve()
        except OSError:
            resolved = p
        key = str(resolved)
        if key not in seen and resolved.is_dir():
            seen.add(key)
            roots.append(resolved)

    for var in ("AITHEROS_ROOT", "AITHER_ROOT"):
        val = os.environ.get(var, "").strip()
        if val:
            _add(Path(val))

    for ancestor in Path(__file__).resolve().parents:
        if _looks_like_repo_root(ancestor):
            _add(ancestor)

    try:
        cwd = Path.cwd().resolve()
    except OSError:
        cwd = Path.cwd()
    for ancestor in (cwd, *cwd.parents):
        if _looks_like_repo_root(ancestor):
            _add(ancestor)

    for cand in _REPO_ROOT_CANDIDATES:
        if cand.is_dir() and _looks_like_repo_root(cand):
            _add(cand)

    return roots


def _ensure_aither_paths() -> None:
    ordered: list[str] = []
    seen: set[str] = set()
    for root in _discover_repo_roots():
        for candidate in (root / "AitherOS", root / "awdk", root):
            if candidate == root and not (candidate / "adk").is_dir():
                continue
            if candidate == root / "AitherOS" and not (candidate / "lib").is_dir():
                continue
            if candidate == root / "awdk" and not (candidate / "adk").is_dir():
                continue
            if candidate.is_dir():
                s = str(candidate)
                if s not in seen:
                    seen.add(s)
                    ordered.append(s)
    for s in reversed(ordered):
        if s not in sys.path:
            sys.path.insert(0, s)


def _router_base_url() -> str:
    raw = (
        os.environ.get("AWROUTER_URL")
        or os.environ.get("AITHER_ROUTER_URL")
        or os.environ.get("AITHER_MICROSCHEDULER_URL")
        or DEFAULT_ROUTER_URL
    ).strip()
    return raw.rstrip("/") if raw else DEFAULT_ROUTER_URL


def _is_self_hosted(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    if host.endswith((".local", ".lan", ".internal", ".ts.net")):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local or (ip in _TAILNET_NET)
    except ValueError:
        return False


def _ssl_context_for(url: str) -> ssl.SSLContext | None:
    if not url.startswith("https://"):
        return None
    if _is_self_hosted(url):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


_TLS_MISMATCH_MARKERS = (
    "wrong_version_number",
    "wrong version number",
    "packet length too long",
    "http_request",
    "http request",
    "eof occurred in violation of protocol",
    "unexpected_eof_while_reading",
    "record layer failure",
    "sslv3_alert",
    "tlsv1_alert",
    "bad status line",
    "remote end closed connection",
)

_CERT_VERIFY_MARKERS = (
    "certificate verify failed",
    "certificate_verify_failed",
    "hostname mismatch",
    "self-signed certificate",
    "self signed certificate",
)


def _iter_exc_chain(exc: BaseException):
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        yield cur
        reason = getattr(cur, "reason", None)
        if isinstance(reason, BaseException):
            stack.append(reason)
        for attr in ("__cause__", "__context__"):
            nxt = getattr(cur, attr, None)
            if isinstance(nxt, BaseException):
                stack.append(nxt)


def _is_cert_verification_error(exc: BaseException) -> bool:
    for cur in _iter_exc_chain(exc):
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        if any(m in str(cur).lower() for m in _CERT_VERIFY_MARKERS):
            return True
        reason = getattr(cur, "reason", None)
        if isinstance(reason, str) and any(m in reason.lower() for m in _CERT_VERIFY_MARKERS):
            return True
    return False


def _is_connection_reset_error(exc: BaseException) -> bool:
    for cur in _iter_exc_chain(exc):
        if isinstance(cur, (ConnectionResetError, BrokenPipeError, EOFError)):
            return True
        if isinstance(cur, OSError) and getattr(cur, "errno", None) in (
            errno.ECONNRESET,
            errno.EPIPE,
        ):
            return True
        msg = str(cur).lower()
        if "connection reset by peer" in msg or "errno 104" in msg:
            return True
    return False


def _is_timeout_error(exc: BaseException) -> bool:
    for cur in _iter_exc_chain(exc):
        if isinstance(cur, TimeoutError):
            return True
        if type(cur).__name__ in (
            "TimeoutException",
            "ReadTimeout",
            "ConnectTimeout",
            "WriteTimeout",
            "PoolTimeout",
        ):
            return True
        if "timed out" in str(cur).lower():
            return True
    return False


def _is_tls_scheme_mismatch(exc: BaseException) -> bool:
    if _is_cert_verification_error(exc):
        return False
    for cur in _iter_exc_chain(exc):
        if isinstance(cur, (ssl.SSLError, http.client.BadStatusLine, http.client.RemoteDisconnected)):
            return True
        msg = str(cur).lower()
        if any(m in msg for m in _TLS_MISMATCH_MARKERS):
            return True
        reason = getattr(cur, "reason", None)
        if isinstance(reason, str) and any(m in reason.lower() for m in _TLS_MISMATCH_MARKERS):
            return True
    return False


def _should_retry_alternate_scheme(url: str, exc: BaseException) -> bool:
    if _is_cert_verification_error(exc):
        return False
    if _is_tls_scheme_mismatch(exc):
        return True
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme.lower() == "http":
        if _is_connection_reset_error(exc):
            return True
        if (parsed.port == 8150 or ":8150" in url) and _is_timeout_error(exc):
            return True
    return False


def _alternate_scheme_url(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https":
        return urllib.parse.urlunparse(parsed._replace(scheme="http"))
    if parsed.scheme == "http":
        return urllib.parse.urlunparse(parsed._replace(scheme="https"))
    return None


def _aither_dir() -> Path:
    raw = os.environ.get("AITHER_HOME", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".aither"


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _is_token_expired(expires_at: Any) -> bool:
    if expires_at is None or expires_at == "":
        return False
    try:
        if isinstance(expires_at, (int, float)):
            return float(expires_at) <= time.time()
        raw = str(expires_at).strip()
        if not raw:
            return False
        if raw.replace(".", "", 1).isdigit():
            return float(raw) <= time.time()
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() <= time.time()
    except (ValueError, TypeError, OSError, OverflowError):
        return False


def _load_aither_config() -> dict[str, Any]:
    return _read_json_dict(_aither_dir() / "config.json")


def _profile_token(prof: dict[str, Any]) -> str | None:
    if _is_token_expired(prof.get("expires_at")):
        return None
    for key in ("access_token", "token", "api_key"):
        val = prof.get(key)
        if isinstance(val, str) and val.strip() and val.strip() != "aither_root_local":
            return val.strip()
    return None


def _load_aither_auth_profile() -> dict[str, Any]:
    data = _read_json_dict(_aither_dir() / "auth.json")
    if not data:
        return {}
    profiles = data.get("profiles")
    if isinstance(profiles, dict):
        active = str(data.get("active_profile") or "").strip()
        ordered: list[str] = []
        if active and active != "local" and active in profiles:
            ordered.append(active)
        for key in profiles:
            if key != "local" and key not in ordered:
                ordered.append(key)
        if "local" in profiles and "local" not in ordered:
            ordered.append("local")

        chosen_key = ""
        chosen: dict[str, Any] | None = None
        for key in ordered:
            prof = profiles.get(key)
            if not isinstance(prof, dict):
                continue
            if chosen is None and key != "local":
                chosen_key, chosen = key, prof
            if _profile_token(prof):
                chosen_key, chosen = key, prof
                break
        if chosen is None and active and isinstance(profiles.get(active), dict):
            chosen_key, chosen = active, profiles[active]
        if chosen is None:
            return {}
        merged = dict(chosen)
        merged.setdefault("active_profile", chosen_key or active)
        if not merged.get("tenant_id") and data.get("active_tenant_id"):
            merged["tenant_id"] = data["active_tenant_id"]
        if _is_token_expired(merged.get("expires_at")):
            for k in ("access_token", "token", "api_key"):
                merged.pop(k, None)
        return merged

    out = dict(data)
    if _is_token_expired(out.get("expires_at")):
        for k in ("access_token", "token", "api_key"):
            out.pop(k, None)
    return out


def _resolve_bearer_token() -> str | None:
    for var in ("AITHER_API_KEY", "AITHER_ROUTER_KEY", "AITHERIUM_API_KEY", "AITHER_GATEWAY_KEY"):
        val = os.environ.get(var, "").strip()
        if val and val != "aither_root_local":
            return val
    auth = _load_aither_auth_profile()
    tok = _profile_token(auth)
    if tok:
        return tok
    sb_path = _aither_dir() / "session-bearer"
    try:
        if sb_path.is_file():
            val = sb_path.read_text(encoding="utf-8", errors="replace").strip()
            if val and val != "aither_root_local":
                return val
    except OSError:
        pass
    cfg = _load_aither_config()
    for key in ("api_key", "token"):
        val = cfg.get(key)
        if isinstance(val, str) and val.strip() and val.strip() != "aither_root_local":
            return val.strip()
    return None


def _http_json(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    tenant_id: str | None = None,
    workspace_id: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    headers = {
        "Accept": "application/json",
        "User-Agent": f"{SERVER_NAME}/{SERVER_VERSION}",
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if tenant_id:
        headers["X-Aither-Tenant"] = tenant_id
    if workspace_id:
        headers["X-Aither-Workspace"] = workspace_id
    api_key = _resolve_bearer_token()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    candidates = [url]
    alt = _alternate_scheme_url(url)
    if alt:
        candidates.append(alt)

    for idx, target in enumerate(candidates):
        req = urllib.request.Request(target, data=data, headers=headers, method=method.upper())
        ctx = _ssl_context_for(target)
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
                try:
                    body = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError:
                    body = {"raw": raw[:4000]}
                return {
                    "ok": 200 <= resp.status < 300,
                    "http_status": resp.status,
                    "latency_ms": elapsed_ms,
                    "url": target,
                    "data": body,
                }
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            try:
                err_body = json.loads(raw) if raw.strip() else raw
            except json.JSONDecodeError:
                err_body = raw[:1000]
            return {
                "ok": False,
                "http_status": exc.code,
                "latency_ms": elapsed_ms,
                "url": target,
                "error": err_body or str(exc),
            }
        except Exception as exc:
            if idx == 0 and len(candidates) > 1 and _should_retry_alternate_scheme(target, exc):
                continue
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            return {
                "ok": False,
                "http_status": 0,
                "latency_ms": elapsed_ms,
                "url": target,
                "error": f"{type(exc).__name__}: {exc}",
            }
    return {"ok": False, "http_status": 0, "latency_ms": 0.0, "url": url, "error": "unreachable"}


def _default_tenant(args: dict[str, Any]) -> str:
    raw = str(args.get("tenant_id") or "").strip()
    if raw and raw != "tnt_default":
        return raw
    env_tid = os.environ.get("AITHER_TENANT_ID", "").strip()
    if env_tid:
        return env_tid
    auth = _load_aither_auth_profile()
    cfg = _load_aither_config()
    return str(auth.get("tenant_id") or cfg.get("tenant_id") or raw or "tnt_default").strip()


def _default_workspace(args: dict[str, Any]) -> str:
    raw = str(args.get("workspace_id") or "").strip()
    if raw and raw != "ws_default":
        return raw
    env_wid = os.environ.get("AITHER_WORKSPACE_ID", "").strip()
    if env_wid:
        return env_wid
    auth = _load_aither_auth_profile()
    cfg = _load_aither_config()
    return str(auth.get("workspace_id") or cfg.get("workspace_id") or raw or "ws_default").strip()


def _normalize_router_root(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    for suffix in ("/v1", "/mcp"):
        if u.endswith(suffix):
            u = u[: -len(suffix)].rstrip("/")
    return u


def _is_offline() -> bool:
    raw = os.environ.get("AITHER_OFFLINE", "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    shell_yaml = _aither_dir() / "shell.yaml"
    if not os.environ.get("AITHER_MCP_URL", "").strip() and shell_yaml.is_file():
        try:
            for line in shell_yaml.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip().lower() in ("offline: true", "offline: 'true'", 'offline: "true"'):
                    return True
        except OSError:
            pass
    return False


def _load_tui_env_keys() -> dict[str, str]:
    path = _aither_dir() / "tui" / ".env"
    out: dict[str, str] = {}
    try:
        if not path.is_file():
            return out
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
                val = val[1:-1]
            if key and val:
                out[key] = val
    except OSError:
        return {}
    return out


_BYOK_ENV_KEYS: tuple[str, ...] = (
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
)


def _has_byok_or_oauth_creds() -> bool:
    for var in _BYOK_ENV_KEYS:
        if os.environ.get(var, "").strip():
            return True

    cfg = _load_aither_config()
    for key in (
        "deepseek_api_key",
        "openrouter_api_key",
        "gemini_api_key",
        "google_api_key",
        "anthropic_api_key",
        "openai_api_key",
        *_BYOK_ENV_KEYS,
    ):
        val = cfg.get(key)
        if isinstance(val, str) and val.strip():
            return True

    pkeys = _read_json_dict(_aither_dir() / "provider_keys.json")
    for key in (
        "deepseek",
        "openrouter",
        "gemini",
        "google",
        "anthropic",
        "openai",
        *_BYOK_ENV_KEYS,
    ):
        val = pkeys.get(key)
        if isinstance(val, str) and val.strip():
            return True

    tui_env = _load_tui_env_keys()
    for var in _BYOK_ENV_KEYS:
        if tui_env.get(var, "").strip():
            return True

    _ensure_aither_paths()
    try:
        from adk.builtin_tools import _load_secrets

        secrets = _load_secrets()
        if isinstance(secrets, dict):
            for var in _BYOK_ENV_KEYS:
                val = secrets.get(var)
                if isinstance(val, str) and val.strip():
                    return True
    except Exception:
        pass

    try:
        from adk.llm.google_ai_plan_auth import GoogleAIPlanCredentialStore

        cred = GoogleAIPlanCredentialStore().load(verify_binding=True)
        if cred is not None and bool(getattr(cred, "access_token", "") or getattr(cred, "refresh_token", "")):
            return True
    except Exception:
        pass

    return False


def _cloud_gateway_base_url() -> str:
    for var in ("AITHER_MCP_URL", "AITHER_CLOUD_ROUTER_URL"):
        val = os.environ.get(var, "").strip()
        if val:
            return _normalize_router_root(val)
    auth = _load_aither_auth_profile()
    cfg = _load_aither_config()
    for src in (auth, cfg):
        for key in ("gateway_inference_url", "mcp_url", "api_url"):
            val = str(src.get(key) or "").strip()
            if val and "api.aitherium.com" not in val.lower():
                return _normalize_router_root(val)
    return DEFAULT_CLOUD_GATEWAY_URL


def _fusion_candidate_urls() -> list[str]:
    candidates: list[str] = [
        _router_base_url(),
        os.environ.get("AITHER_HARNESS_URL", DEFAULT_HARNESS_URL).strip().rstrip("/"),
    ]
    if not _is_offline():
        auth = _load_aither_auth_profile()
        cfg = _load_aither_config()
        for src in (auth, cfg):
            for key in ("gateway_inference_url", "api_url"):
                val = str(src.get(key) or "").strip()
                if val and "api.aitherium.com" not in val.lower():
                    candidates.append(_normalize_router_root(val))
        candidates.append(_cloud_gateway_base_url())

    out: list[str] = []
    for url in candidates:
        clean = (url or "").strip().rstrip("/")
        if clean and clean not in out:
            out.append(clean)
    return out


def _discover_local_cpu_endpoint(timeout: float = 0.4) -> tuple[str, str] | None:
    cfg = _load_aither_config()
    inf_url = str(cfg.get("inference_url") or "").strip()
    inf_model = str(cfg.get("inference_model") or "").strip()
    bases: list[str] = []
    if inf_url and _is_self_hosted(inf_url):
        norm = _normalize_router_root(inf_url) + "/v1"
        bases.append(norm)
    for port in LOCAL_CPU_PORTS:
        cand = f"http://127.0.0.1:{port}/v1"
        if cand not in bases:
            bases.append(cand)

    for base in bases:
        res = _http_json("GET", f"{base}/models", timeout=timeout)
        if not res.get("ok"):
            continue
        data = res.get("data")
        model_id = inf_model
        if isinstance(data, dict):
            models = data.get("data")
            if isinstance(models, list) and models:
                first = models[0]
                if isinstance(first, dict) and first.get("id"):
                    model_id = str(first["id"]).strip()
                elif isinstance(first, str) and first.strip():
                    model_id = first.strip()
        if model_id:
            return base, model_id
    return None


def _http_json_candidates(
    method: str,
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    tenant_id: str | None = None,
    workspace_id: str | None = None,
    timeout: float = 15.0,
) -> tuple[str, dict[str, Any]]:
    last_base = _router_base_url()
    last_res: dict[str, Any] = {"ok": False, "http_status": 0, "latency_ms": 0.0, "url": last_base, "error": "unreachable"}
    for base in _fusion_candidate_urls():
        res = _http_json(
            method,
            f"{base}{path}",
            payload=payload,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            timeout=timeout,
        )
        last_base, last_res = base, res
        if res.get("ok"):
            return base, res
        if res.get("http_status") not in (0, 404, 502, 503):
            return base, res
    return last_base, last_res


def _inprocess_fusion_policy(
    tid: str,
    wid: str,
    preset: str,
    allow_cloud_egress: bool | None,
) -> dict[str, Any] | None:
    _ensure_aither_paths()
    try:
        from lib.fusion_service import FUSION_PRESETS, FusionPolicyStore, TenantFusionPolicy
    except Exception:
        return None

    store = FusionPolicyStore()
    if preset or allow_cloud_egress is not None:
        if preset:
            pol = TenantFusionPolicy.from_preset(preset, tenant_id=tid, workspace_id=wid)
            if preset not in FUSION_PRESETS:
                pol.preset = preset
        else:
            pol = store.get_policy(tid, wid)
        if allow_cloud_egress is not None:
            pol.allow_cloud_egress = bool(allow_cloud_egress)
        saved = store.save_policy(pol)
        return {"ok": True, "action": "updated", "via": "in-process", "policy": saved.to_dict()}

    pol = store.get_policy(tid, wid)
    return {"ok": True, "action": "read", "via": "in-process", "policy": pol.to_dict()}


def _inprocess_fusion_usage(tid: str, wid: str) -> dict[str, Any] | None:
    _ensure_aither_paths()
    try:
        from lib.fusion_service import FusionPolicyStore
    except Exception:
        return None

    store = FusionPolicyStore()
    summary = store.usage_summary(tid, wid)
    return {"ok": True, "via": "in-process", **summary}


def _inprocess_fusion_run(
    *,
    task: str,
    workspace_dir: str,
    preset: str,
    mode: str,
    budget_seconds: float,
    enable_neurons: bool,
    enable_mcts_checkpoints: bool,
    tid: str,
    wid: str,
) -> dict[str, Any] | None:
    local_cpu = _discover_local_cpu_endpoint(timeout=0.4)
    eff_preset = (preset or "balanced").strip().lower()
    if local_cpu is None:
        if eff_preset in ("sovereign", "local-cpu", "local_cpu") or _is_offline():
            return None
        if not (_resolve_bearer_token() or _has_byok_or_oauth_creds()):
            return None

    _ensure_aither_paths()
    try:
        from adk.fusion import FusionCenter, FusionTeamConfig, HostWorkspaceTarget
    except Exception:
        return None

    try:
        cfg = FusionTeamConfig.from_preset(
            eff_preset,
            mode=mode,
            budget_seconds=budget_seconds,
            enable_neurons=enable_neurons,
            enable_mcts_checkpoints=enable_mcts_checkpoints,
        )
    except ValueError:
        fallback_preset = "sovereign" if eff_preset in ("local-cpu", "local_cpu", "fast") else "balanced"
        cfg = FusionTeamConfig.from_preset(
            fallback_preset,
            mode=mode,
            budget_seconds=budget_seconds,
            enable_neurons=enable_neurons,
            enable_mcts_checkpoints=enable_mcts_checkpoints,
        )

    if local_cpu is not None:
        cpu_base, cpu_model = local_cpu
        cfg.fast_base_url = cpu_base
        cfg.fast_model = cpu_model
        cfg.local_base_url = cpu_base
        if eff_preset in ("sovereign", "local-cpu", "local_cpu"):
            cfg.scout_model = cpu_model
            cfg.builder_model = cpu_model
            cfg.verifier_model = cpu_model
            cfg.architect_model = cpu_model
            cfg.closer_model = cpu_model
            cfg.architect_base_url = cpu_base

    result = asyncio.run(FusionCenter(cfg).run(task, target=HostWorkspaceTarget(workspace_dir)))
    return {
        "ok": True,
        "via": "in-process",
        "tenant_id": tid,
        "workspace_id": wid,
        "preset": eff_preset,
        "final_reply": result.final_reply,
        "spec": result.spec,
        "ignis_passed": result.ignis_passed,
        "rounds": result.rounds,
        "tool_calls": result.tool_calls,
        "writes": result.writes,
        "wall_seconds": result.wall_seconds,
    }


_CF_BLOCK_MARKERS: tuple[str, ...] = (
    "browser_signature_banned",
    "error code: 1010",
    "error 1010",
)


def _require_remote_fusion() -> bool:
    return os.environ.get("AITHER_FUSION_REQUIRE_REMOTE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _is_cf_block_error(res: dict[str, Any]) -> bool:
    if int(res.get("http_status") or 0) != 403:
        return False
    err = res.get("error")
    err_text = (json.dumps(err) if isinstance(err, dict) else str(err or "")).lower()
    return any(marker in err_text for marker in _CF_BLOCK_MARKERS)


def _should_fallback_inprocess(res: dict[str, Any]) -> bool:
    if _require_remote_fusion():
        return False
    status = int(res.get("http_status") or 0)
    if status in (0, 404, 502, 503):
        return True
    if status in (401, 403):
        if not _resolve_bearer_token():
            return True
        if _is_cf_block_error(res):
            return True
    return False


def tool_fusion_run(args: dict[str, Any]) -> dict[str, Any]:
    task = str(args.get("task") or "").strip()
    if not task:
        return {"ok": False, "error": "task is required"}
    tid = _default_tenant(args)
    wid = _default_workspace(args)
    workspace_dir = str(args.get("workspace_dir") or os.getcwd()).strip()
    preset = str(args.get("preset") or "").strip().lower()
    mode = str(args.get("mode") or "code_edit").strip()
    budget_seconds = float(args.get("budget_seconds", 900.0) or 900.0)
    enable_neurons = bool(args.get("enable_neurons", True))
    enable_mcts_checkpoints = bool(args.get("enable_mcts_checkpoints", True))

    payload: dict[str, Any] = {
        "task": task,
        "workspace_dir": workspace_dir,
        "tenant_id": tid,
        "workspace_id": wid,
        "surface": "antigravity-fusion-copilot",
        "mode": mode,
        "budget_seconds": budget_seconds,
        "enable_neurons": enable_neurons,
        "enable_mcts_checkpoints": enable_mcts_checkpoints,
    }
    if preset:
        payload["preset"] = preset
    for rea_key in (
        "rea_target_path",
        "rea_target_class",
        "rea_max_rounds",
        "rea_spec_filename",
        "enable_rea_tools",
    ):
        if rea_key in args and args[rea_key] is not None:
            payload[rea_key] = args[rea_key]

    base_url, res = _http_json_candidates(
        "POST",
        "/v1/fusion/run",
        payload=payload,
        tenant_id=tid,
        workspace_id=wid,
        timeout=max(budget_seconds + 30.0, 120.0),
    )
    if not res.get("ok"):
        if _should_fallback_inprocess(res):
            inproc = _inprocess_fusion_run(
                task=task,
                workspace_dir=workspace_dir,
                preset=preset,
                mode=mode,
                budget_seconds=budget_seconds,
                enable_neurons=enable_neurons,
                enable_mcts_checkpoints=enable_mcts_checkpoints,
                tid=tid,
                wid=wid,
            )
            if inproc is not None:
                return inproc
        return res
    data = res.get("data") or {}
    return {
        "ok": True,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "base_url": base_url,
        **(data if isinstance(data, dict) else {"data": data}),
    }


def tool_fusion_policy(args: dict[str, Any]) -> dict[str, Any]:
    tid = _default_tenant(args)
    wid = _default_workspace(args)
    preset = str(args.get("preset") or "").strip().lower()
    has_egress = "allow_cloud_egress" in args and args["allow_cloud_egress"] is not None
    egress_val = bool(args["allow_cloud_egress"]) if has_egress else None

    if preset or has_egress:
        body: dict[str, Any] = {"tenant_id": tid, "workspace_id": wid}
        if preset:
            body["preset"] = preset
            body["apply_preset_defaults"] = True
        if has_egress:
            body["allow_cloud_egress"] = bool(args["allow_cloud_egress"])
        base_url, res = _http_json_candidates(
            "PUT",
            "/v1/fusion/policy",
            payload=body,
            tenant_id=tid,
            workspace_id=wid,
            timeout=10.0,
        )
        action = "updated"
    else:
        qs = urllib.parse.urlencode({"tenant_id": tid, "workspace_id": wid})
        base_url, res = _http_json_candidates(
            "GET",
            f"/v1/fusion/policy?{qs}",
            tenant_id=tid,
            workspace_id=wid,
            timeout=10.0,
        )
        action = "read"

    if not res.get("ok"):
        if _should_fallback_inprocess(res):
            inproc = _inprocess_fusion_policy(tid, wid, preset, egress_val)
            if inproc is not None:
                return inproc
        return res
    data = res.get("data") or {}
    return {
        "ok": True,
        "action": action,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "base_url": base_url,
        **(data if isinstance(data, dict) else {"data": data}),
    }


def tool_fusion_usage(args: dict[str, Any]) -> dict[str, Any]:
    tid = _default_tenant(args)
    wid = _default_workspace(args)
    qs = urllib.parse.urlencode({"tenant_id": tid, "workspace_id": wid})
    base_url, res = _http_json_candidates(
        "GET",
        f"/v1/fusion/usage?{qs}",
        tenant_id=tid,
        workspace_id=wid,
        timeout=10.0,
    )
    if not res.get("ok"):
        if _should_fallback_inprocess(res):
            inproc = _inprocess_fusion_usage(tid, wid)
            if inproc is not None:
                return inproc
        return res
    data = res.get("data") or {}
    return {
        "ok": True,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "base_url": base_url,
        **(data if isinstance(data, dict) else {"data": data}),
    }


def tool_fusion_deliver_deal(args: dict[str, Any]) -> dict[str, Any]:
    deal_id = str(args.get("deal_id") or "").strip()
    if not deal_id:
        return {"ok": False, "error": "deal_id is required"}

    _ensure_aither_paths()
    try:
        from lib.orchestration.openaw_business_pipeline import run_openaw_business_pipeline
    except Exception as exc:
        return {"ok": False, "error": f"openaw_business_pipeline unavailable: {exc}"}

    project_slug = str(args.get("project_slug") or "").strip()
    task = str(args.get("task") or "").strip()
    workspace_dir = str(args.get("workspace_dir") or os.getcwd()).strip()
    preset = str(args.get("preset") or "").strip().lower()
    tenant_id = _default_tenant(args)
    workspace_id = _default_workspace(args)
    expedition_id = str(args.get("expedition_id") or "").strip()
    zeroauthy_token = str(args.get("zeroauthy_token") or "").strip()

    try:
        result = asyncio.run(
            run_openaw_business_pipeline(
                deal_id=deal_id,
                project_slug=project_slug,
                task=task,
                workspace_dir=workspace_dir,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                preset=preset,
                expedition_id=expedition_id,
                zeroauthy_token=zeroauthy_token,
            )
        )
        if isinstance(result, dict):
            return result
        return {"ok": True, "result": result}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def tool_fusion_deep_research(args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "query is required"}

    fusion_preset = str(args.get("fusion_preset") or "balanced").strip().lower()
    angles = int(args.get("angles", 3) or 3)
    tid = _default_tenant(args)
    wid = _default_workspace(args)

    _ensure_aither_paths()
    try:
        from adk.toolpacks import deep_research as dr_pack

        tools_mod = dr_pack._load_engine()
        session = dr_pack._build_session(tools_mod)
        fns = tools_mod.build_research_tools(session)
        dr_fn = None
        for fn in fns:
            name = getattr(fn, "__name__", "")
            if name in ("deep_research", "dr_deep_research"):
                dr_fn = fn
                break
        if dr_fn is None:
            return {"ok": False, "error": "deep_research function not found in deep_research v1.1.0 engine"}

        raw = asyncio.run(
            dr_fn(
                topic=query,
                angles=angles,
                use_fusion=True,
                fusion_preset=fusion_preset,
                tenant_id=tid,
                workspace_id=wid,
            )
        )
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return {"ok": True, "pack_version": "1.1.0", "use_fusion": True, "fusion_preset": fusion_preset, **parsed}
            except json.JSONDecodeError:
                pass
            return {"ok": True, "pack_version": "1.1.0", "use_fusion": True, "fusion_preset": fusion_preset, "report": raw}
        return {"ok": True, "pack_version": "1.1.0", "use_fusion": True, "fusion_preset": fusion_preset, "result": raw}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def tool_fusion_clean_room(args: dict[str, Any]) -> dict[str, Any]:
    tid = _default_tenant(args)
    wid = _default_workspace(args)
    action = str(args.get("action") or "init").strip().lower()
    workspace_dir = str(args.get("workspace_dir") or os.getcwd()).strip()
    payload: dict[str, Any] = {
        "action": action,
        "workspace_dir": workspace_dir,
        "tenant_id": tid,
        "workspace_id": wid,
        "surface": "antigravity-fusion-copilot",
    }
    for k in (
        "target_path",
        "target_class",
        "goal",
        "task",
        "max_rounds",
        "spec_filename",
        "obligations",
        "notes",
        "preset",
        "budget_seconds",
        "overwrite_spec",
    ):
        if k in args and args[k] is not None:
            payload[k] = args[k]
    budget_s = float(args.get("budget_seconds") or 900.0)
    timeout = max(budget_s + 30.0, 120.0) if action == "run" else 20.0
    base_url, res = _http_json_candidates(
        "POST",
        "/v1/fusion/rea/clean-room",
        payload=payload,
        tenant_id=tid,
        workspace_id=wid,
        timeout=timeout,
    )
    if not res.get("ok"):
        return res
    data = res.get("data") or {}
    return {
        "ok": True,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "base_url": base_url,
        **(data if isinstance(data, dict) else {"data": data}),
    }


def tool_fusion_rea_toolchain(args: dict[str, Any]) -> dict[str, Any]:
    _ = args
    base_url, res = _http_json_candidates("GET", "/v1/fusion/rea/toolchain", timeout=15.0)
    if not res.get("ok"):
        return res
    data = res.get("data") or {}
    return {
        "ok": True,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "base_url": base_url,
        **(data if isinstance(data, dict) else {"data": data}),
    }


def _inprocess_workforce_catalog(workflow: str = "", tier: str = "") -> dict[str, Any] | None:
    _ensure_aither_paths()
    try:
        from lib.fusion.copilot_workflow_registry import (
            WorkflowNotFoundError,
            get_workforce_workflow,
            list_workforce_workflows,
        )
    except Exception:
        return None
    if workflow:
        try:
            wf = get_workforce_workflow(workflow)
        except WorkflowNotFoundError as exc:
            return {"ok": False, "via": "in-process", "error": str(exc)}
        return {"ok": True, "via": "in-process", "workflow": wf}
    try:
        catalog = list_workforce_workflows(tier=tier or None)
    except ValueError as exc:
        return {"ok": False, "via": "in-process", "error": str(exc)}
    return {"via": "in-process", **catalog}


def tool_fusion_workforce_catalog(args: dict[str, Any]) -> dict[str, Any]:
    workflow = str(args.get("workflow") or "").strip().lower().replace("-", "_")
    tier = str(args.get("tier") or "").strip().lower()
    tid = _default_tenant(args)
    wid = _default_workspace(args)

    qs_params: dict[str, str] = {}
    if workflow:
        qs_params["workflow"] = workflow
    if tier:
        qs_params["tier"] = tier
    qs = f"?{urllib.parse.urlencode(qs_params)}" if qs_params else ""

    base_url, res = _http_json_candidates(
        "GET",
        f"/v1/fusion/workforce{qs}",
        tenant_id=tid,
        workspace_id=wid,
        timeout=10.0,
    )
    if not res.get("ok"):
        if _should_fallback_inprocess(res):
            inproc = _inprocess_workforce_catalog(workflow=workflow, tier=tier)
            if inproc is not None:
                return inproc
        return res
    data = res.get("data") or {}
    return {
        "ok": True,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "base_url": base_url,
        **(data if isinstance(data, dict) else {"data": data}),
    }


def _inprocess_business_pilot(
    *,
    action: str,
    workflow: str,
    task: str,
    preset: str,
    external_write: bool,
    decision_card_id: str,
    tid: str,
    wid: str,
) -> dict[str, Any] | None:
    _ensure_aither_paths()
    try:
        from lib.fusion.copilot_workflow_registry import (
            WorkflowNotFoundError,
            build_workforce_dispatch_plan,
            list_workforce_workflows,
        )
    except Exception:
        return None

    if action == "status":
        catalog = list_workforce_workflows()
        lyra_res = _http_json("GET", "http://127.0.0.1:8270/health", timeout=2.0)
        plutus_res = _http_json("GET", "http://127.0.0.1:8787/health", timeout=2.0)
        return {
            "ok": True,
            "via": "in-process",
            "tenant_id": tid,
            "workspace_id": wid,
            "default_preset": "sovereign",
            "sovereign_zero_cost": True,
            "decision_card_gate_enforced": True,
            "agent_pack_count": catalog["agent_pack_count"],
            "workflow_count": catalog["workflow_count"],
            "services": {
                "lyra": {
                    "ok": bool(lyra_res.get("ok")),
                    "endpoint": "http://127.0.0.1:8270/health",
                    "http_status": lyra_res.get("http_status", 0),
                },
                "plutus": {
                    "ok": bool(plutus_res.get("ok")),
                    "endpoint": "http://127.0.0.1:8787/health",
                    "http_status": plutus_res.get("http_status", 0),
                },
            },
        }

    try:
        plan = build_workforce_dispatch_plan(
            workflow,
            task=task,
            preset=preset or "sovereign",
            tenant_id=tid,
            workspace_id=wid,
            external_write=external_write,
            decision_card_id=decision_card_id,
        )
    except (WorkflowNotFoundError, ValueError) as exc:
        return {"ok": False, "via": "in-process", "error": str(exc)}
    return {"via": "in-process", **plan}


def tool_fusion_business_pilot(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "status").strip().lower()
    if action not in ("status", "plan", "dispatch"):
        return {"ok": False, "error": f"Unknown action {action!r}; use status | plan | dispatch"}

    workflow = str(args.get("workflow") or "business_pilot").strip().lower().replace("-", "_")
    task = str(args.get("task") or "").strip()
    preset = str(args.get("preset") or "sovereign").strip().lower()
    execute = bool(args.get("execute", action == "dispatch"))
    external_write = bool(args.get("external_write", False))
    decision_card_id = str(args.get("decision_card_id") or "").strip()
    workspace_dir = str(args.get("workspace_dir") or os.getcwd()).strip()
    tid = _default_tenant(args)
    wid = _default_workspace(args)

    if action == "status":
        qs = urllib.parse.urlencode({"tenant_id": tid, "workspace_id": wid})
        base_url, res = _http_json_candidates(
            "GET",
            f"/v1/fusion/workforce/status?{qs}",
            tenant_id=tid,
            workspace_id=wid,
            timeout=10.0,
        )
    else:
        payload: dict[str, Any] = {
            "workflow": workflow,
            "task": task,
            "preset": preset,
            "execute": execute,
            "external_write": external_write,
            "decision_card_id": decision_card_id,
            "workspace_dir": workspace_dir,
            "tenant_id": tid,
            "workspace_id": wid,
            "surface": "antigravity-fusion-copilot",
        }
        base_url, res = _http_json_candidates(
            "POST",
            "/v1/fusion/workforce/dispatch",
            payload=payload,
            tenant_id=tid,
            workspace_id=wid,
            timeout=180.0 if execute else 15.0,
        )

    if not res.get("ok"):
        if _should_fallback_inprocess(res):
            inproc = _inprocess_business_pilot(
                action=action,
                workflow=workflow,
                task=task,
                preset=preset,
                external_write=external_write,
                decision_card_id=decision_card_id,
                tid=tid,
                wid=wid,
            )
            if inproc is not None:
                return inproc
        return res
    data = res.get("data") or {}
    return {
        "ok": True,
        "action": action,
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "base_url": base_url,
        **(data if isinstance(data, dict) else {"data": data}),
    }


_FUSION_PRESET_ENUM = [
    "sovereign",
    "balanced",
    "max",
    "fast",
    "local-cpu",
    "hybrid-deepseek",
    "hybrid-neon",
    "hybrid-deepseek-neon",
    "cloud-byok",
    "byok-starter",
]

_WORKFORCE_WORKFLOW_ENUM = [
    "workforce_research",
    "workforce_campaign",
    "workforce_pipeline",
    "workforce_finance",
    "business_pilot",
]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "fusion_run",
        "description": (
            "Dispatch a coding, QA, REA clean-room, or Workforce/BusinessPilot task to "
            "AitherOS Fusion (POST /v1/fusion/run) with Platform Neurons and MCTS checkpoints."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "Engineering, build, QA, or Workforce/BusinessPilot task.",
                },
                "workspace_dir": {
                    "type": "string",
                    "description": "Local workspace directory path (defaults to cwd).",
                },
                "preset": {
                    "type": "string",
                    "enum": _FUSION_PRESET_ENUM,
                    "description": (
                        "Optional Fusion preset override "
                        "(use 'sovereign' for $0 local-only execution)."
                    ),
                },
                "tenant_id": {
                    "type": "string",
                    "description": "Tenant ID (default: tnt_default).",
                    "default": "tnt_default",
                },
                "workspace_id": {
                    "type": "string",
                    "description": "Workspace ID (default: ws_default).",
                    "default": "ws_default",
                },
                "enable_neurons": {
                    "type": "boolean",
                    "description": "Fire Platform Neurons pre-flight (default: true).",
                    "default": True,
                },
                "enable_mcts_checkpoints": {
                    "type": "boolean",
                    "description": "Preserve MCTS checkpoints (default: true).",
                    "default": True,
                },
                "mode": {
                    "type": "string",
                    "description": (
                        "Execution mode: code_edit, qa, triage, clean_room, workforce_research, "
                        "workforce_campaign, workforce_pipeline, workforce_finance, or "
                        "business_pilot (default: code_edit)."
                    ),
                    "default": "code_edit",
                },
                "budget_seconds": {
                    "type": "number",
                    "description": "Time budget in seconds (default: 900).",
                    "default": 900.0,
                },
                "enable_rea_tools": {
                    "type": "boolean",
                    "description": "Bind REA reverse-engineering tools inside Fusion specialists.",
                },
                "rea_target_path": {
                    "type": "string",
                    "description": "Authorized target artifact path for clean_room mode.",
                },
                "rea_target_class": {
                    "type": "string",
                    "enum": ["owned", "licensed", "interop"],
                    "description": "Authorization class for REA clean_room mode.",
                },
                "rea_max_rounds": {
                    "type": "integer",
                    "description": "Max clean-room SPEC/reconstruction/eval rounds (default: 3).",
                },
            },
            "required": ["task"],
            "additionalProperties": False,
        },
        "fn": tool_fusion_run,
    },
    {
        "name": "fusion_policy",
        "description": "Read (GET /v1/fusion/policy) or update (PUT /v1/fusion/policy) the active Fusion routing preset for a tenant/workspace.",
        "schema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": _FUSION_PRESET_ENUM,
                    "description": "When provided, updates the policy to this preset via PUT /v1/fusion/policy; omit to read via GET.",
                },
                "tenant_id": {"type": "string", "description": "Tenant ID (default: tnt_default).", "default": "tnt_default"},
                "workspace_id": {"type": "string", "description": "Workspace ID (default: ws_default).", "default": "ws_default"},
                "allow_cloud_egress": {
                    "type": "boolean",
                    "description": "Optional explicit cloud egress override when updating policy.",
                },
            },
            "additionalProperties": False,
        },
        "fn": tool_fusion_policy,
    },
    {
        "name": "fusion_usage",
        "description": "Fetch Fusion 24h and cumulative run counts, spend, local token share, and savings telemetry via GET /v1/fusion/usage.",
        "schema": {
            "type": "object",
            "properties": {
                "tenant_id": {"type": "string", "description": "Tenant ID (default: tnt_default).", "default": "tnt_default"},
                "workspace_id": {"type": "string", "description": "Workspace ID (default: ws_default).", "default": "ws_default"},
            },
            "additionalProperties": False,
        },
        "fn": tool_fusion_usage,
    },
    {
        "name": "fusion_deliver_deal",
        "description": "Execute the unified openaw_business_pipeline (zeroauthy -> SalesCompel CRM -> openaw.org -> AitherOS Fusion) for a customer deal.",
        "schema": {
            "type": "object",
            "properties": {
                "deal_id": {"type": "string", "description": "SalesCompel Opportunity/Deal ID to ingest and deliver."},
                "project_slug": {"type": "string", "description": "Optional openaw.org project slug."},
                "task": {"type": "string", "description": "Optional explicit engineering/ops task prompt."},
                "workspace_dir": {"type": "string", "description": "Local workspace directory for Fusion execution."},
                "preset": {
                    "type": "string",
                    "enum": _FUSION_PRESET_ENUM,
                    "description": "Optional Fusion preset.",
                },
                "tenant_id": {"type": "string", "description": "Fallback tenant ID if no zeroauthy OIDC token is configured."},
                "workspace_id": {"type": "string", "description": "Fallback workspace ID if no zeroauthy OIDC token is configured."},
                "expedition_id": {"type": "string", "description": "Optional Expedition ID."},
                "zeroauthy_token": {"type": "string", "description": "Optional zeroauthy OIDC Bearer access token."},
            },
            "required": ["deal_id"],
            "additionalProperties": False,
        },
        "fn": tool_fusion_deliver_deal,
    },
    {
        "name": "fusion_deep_research",
        "description": "Run deep_research v1.1.0 multi-angle web sweep with AitherOS Fusion QA synthesis enabled (use_fusion=True).",
        "schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Research topic or question to investigate."},
                "fusion_preset": {
                    "type": "string",
                    "enum": _FUSION_PRESET_ENUM,
                    "description": "Fusion preset for QA synthesis (default: balanced).",
                    "default": "balanced",
                },
                "angles": {"type": "integer", "description": "Number of query angles (1-5, default: 3).", "default": 3},
                "tenant_id": {"type": "string", "description": "Tenant ID (default: tnt_default).", "default": "tnt_default"},
                "workspace_id": {"type": "string", "description": "Workspace ID (default: ws_default).", "default": "ws_default"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "fn": tool_fusion_deep_research,
    },
    {
        "name": "fusion_clean_room",
        "description": (
            "Drive the fail-closed REA clean-room reconstruction loop via "
            "POST /v1/fusion/rea/clean-room (binary -> REA -> SPEC.md -> reconstruction -> "
            "rea_ledger_close). Actions: init | status | evaluate | run."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["init", "status", "evaluate", "run"],
                    "default": "init",
                },
                "workspace_dir": {
                    "type": "string",
                    "description": "Workspace directory for SPEC.md and reconstruction.",
                },
                "target_path": {
                    "type": "string",
                    "description": "Authorized binary/APK/JS/artifact path.",
                },
                "target_class": {
                    "type": "string",
                    "enum": ["owned", "licensed", "interop"],
                    "default": "owned",
                },
                "goal": {
                    "type": "string",
                    "description": "Reconstruction goal / behavioral scope.",
                },
                "task": {
                    "type": "string",
                    "description": "Explicit task prompt when action='run'.",
                },
                "max_rounds": {"type": "integer", "default": 3},
                "obligations": {
                    "type": "array",
                    "description": "Optional obligation list for init/evaluate.",
                },
                "notes": {"type": "string"},
                "preset": {"type": "string", "enum": _FUSION_PRESET_ENUM},
                "budget_seconds": {"type": "number", "default": 900.0},
                "tenant_id": {"type": "string", "default": "tnt_default"},
                "workspace_id": {"type": "string", "default": "ws_default"},
            },
            "additionalProperties": False,
        },
        "fn": tool_fusion_clean_room,
    },
    {
        "name": "fusion_rea_toolchain",
        "description": (
            "Probe the 5-category / 20-repo REA environment status via "
            "GET /v1/fusion/rea/toolchain."
        ),
        "schema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "fn": tool_fusion_rea_toolchain,
    },
    {
        "name": "fusion_workforce_catalog",
        "description": (
            "List the 12 workforce/v1 AgentPacks (plutus, prospero, lyra, atlas, hera, "
            "demiurge, hydra, prometheus, athena, iris, saga, vera), 5 BusinessPilot/Workforce "
            "Fusion workflows, $0 sovereign routing, and Free (openaw.org) vs Premium (a30.sh) "
            "tier metadata via GET /v1/fusion/workforce."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "workflow": {
                    "type": "string",
                    "enum": _WORKFORCE_WORKFLOW_ENUM,
                    "description": "Optional specific Workforce/BusinessPilot workflow ID.",
                },
                "tier": {
                    "type": "string",
                    "enum": ["free", "premium", "all"],
                    "description": "Optional tier filter (free=openaw.org, premium=a30.sh).",
                },
                "tenant_id": {"type": "string", "default": "tnt_default"},
                "workspace_id": {"type": "string", "default": "ws_default"},
            },
            "additionalProperties": False,
        },
        "fn": tool_fusion_workforce_catalog,
    },
    {
        "name": "fusion_business_pilot",
        "description": (
            "Inspect zero-noise BusinessPilot/Workforce live status "
            "(GET /v1/fusion/workforce/status) or plan/dispatch sovereign-first ($0) "
            "Workforce workflows (POST /v1/fusion/workforce/dispatch) with fail-closed "
            "Decision Card approval gates for external writes."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "plan", "dispatch"],
                    "description": (
                        "status = live subsystem probe; plan = dry-run AitherFlow plan ($0); "
                        "dispatch = execute workflow."
                    ),
                    "default": "status",
                },
                "workflow": {
                    "type": "string",
                    "enum": _WORKFORCE_WORKFLOW_ENUM,
                    "description": (
                        "Workforce or BusinessPilot workflow to plan or dispatch "
                        "(default: business_pilot)."
                    ),
                    "default": "business_pilot",
                },
                "task": {
                    "type": "string",
                    "description": "Optional explicit task prompt for plan/dispatch.",
                },
                "preset": {
                    "type": "string",
                    "enum": _FUSION_PRESET_ENUM,
                    "description": (
                        "Fusion preset (defaults to 'sovereign' $0 local-only execution)."
                    ),
                    "default": "sovereign",
                },
                "execute": {
                    "type": "boolean",
                    "description": (
                        "Set true to execute via FusionCenter when action='dispatch' "
                        "(default: false for plan, true for dispatch)."
                    ),
                },
                "external_write": {
                    "type": "boolean",
                    "description": (
                        "Mark true if action sends external email/posts/writes; fails closed "
                        "unless decision_card_id is supplied."
                    ),
                    "default": False,
                },
                "decision_card_id": {
                    "type": "string",
                    "description": "Approved Decision Card ID required when external_write=true.",
                },
                "workspace_dir": {
                    "type": "string",
                    "description": "Local workspace directory path.",
                },
                "tenant_id": {"type": "string", "default": "tnt_default"},
                "workspace_id": {"type": "string", "default": "ws_default"},
            },
            "additionalProperties": False,
        },
        "fn": tool_fusion_business_pilot,
    },
]

BY_NAME = {t["name"]: t for t in TOOLS}


def _handle(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    mid = msg.get("id")

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}

    if isinstance(method, str) and method.startswith("notifications/"):
        return None

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "tools": [
                    {
                        "name": t["name"],
                        "description": t["description"],
                        "inputSchema": t["schema"],
                    }
                    for t in TOOLS
                ]
            },
        }

    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name", "")
        tool = BY_NAME.get(name)
        if tool is None:
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32601, "message": f"Unknown tool: {name!r}"},
            }
        try:
            out = tool["fn"](params.get("arguments") or {})
        except Exception as exc:
            out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "content": [
                    {"type": "text", "text": json.dumps(out, indent=2, default=str)}
                ]
            },
        }

    if mid is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": mid,
        "error": {"code": -32601, "message": f"Unknown method: {method!r}"},
    }


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = _handle(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
