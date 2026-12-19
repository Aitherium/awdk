"""``adk router`` — zero-Docker local multi-model router for coding agents.

Serves both OpenAI ``/v1/chat/completions`` and Anthropic ``/v1/messages``
(streaming SSE + non-streaming + full ``tool_calls`` / ``tool_use`` translation)
over loopback so Claude Code, Codex, Cursor, Aider, Cline, and OpenCode work
out of the box against local OpenAI-compatible servers (Ollama, LM Studio,
vLLM, llama-server) with per-model-family sampling and 2D capability routing.

Subcommands:
    adk router up [--host 127.0.0.1] [--port 4000] [--config PATH]
    adk router connect <claude|codex|cursor|aider|cline|opencode|all> [--port 4000] [--dry-run] [--revert]
    adk router status [--port 4000]
    adk router calibrate [--port 4000] [--fast]
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from adk.intent import classify_capability_intent
from adk.llm.openai_compat import (
    _effort_to_reasoning_budget,
    _is_local_endpoint,
    resolve_model_family_profile,
)
from adk.reasoning.tiers import RouteDecision, route_capability_lane

log = logging.getLogger("adk.commands.router")

#: Standard loopback local OpenAI-compatible servers (zero hardcoded LAN IPs).
DEFAULT_LOCAL_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("ollama", "http://127.0.0.1:11434/v1"),
    ("lmstudio", "http://127.0.0.1:1234/v1"),
    ("vllm", "http://127.0.0.1:8000/v1"),
    ("llamacpp", "http://127.0.0.1:8080/v1"),
)

SUPPORTED_CLIENTS: tuple[str, ...] = (
    "claude",
    "codex",
    "cursor",
    "aider",
    "cline",
    "opencode",
)

_ALIAS_MODEL_PREFIXES = (
    "auto",
    "router",
    "default",
    "claude-",
    "gpt-",
    "o1",
    "o3",
    "o4",
)


def _aither_home() -> Path:
    return Path(os.environ.get("AITHER_HOME", str(Path.home()))).expanduser()


def _user_home() -> Path:
    return Path(os.environ.get("HOME", str(Path.home()))).expanduser()


def default_router_config_path() -> Path:
    return _aither_home() / ".aither" / "router.json"


def _load_capability_store() -> Any | None:
    """Soft-import CapabilityProfileStore so ``adk router`` runs standalone even
    in a minimal open-core wheel."""
    try:
        from adk.reasoning.capability_profiles import CapabilityProfileStore

        store = CapabilityProfileStore()
        return store if store.list_profiles() else None
    except Exception:  # noqa: BLE001
        return None


# ── Backend Discovery & Registry ─────────────────────────────────────────────


@dataclass
class BackendEntry:
    """One discovered or configured OpenAI-compatible backend."""

    name: str
    base_url: str
    model: str = ""
    lane: str = ""
    api_key: str = ""
    healthy: bool = False
    latency_ms: float = 0.0
    models: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "base_url": self.base_url,
            "model": self.model,
            "lane": self.lane,
            "healthy": self.healthy,
            "latency_ms": round(self.latency_ms, 1),
            "models": list(self.models),
        }


def _normalize_base_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if not u.endswith("/v1"):
        u = u + "/v1"
    return u


def _infer_lane_for_model(model_id: str) -> str:
    ml = (model_id or "").lower()
    if any(k in ml for k in ("inkling", "long", "128k", "131k")):
        return "long_ctx_local"
    if any(k in ml for k in ("deepseek", "coder", "codestral", "qwen2.5-coder", "devstral")):
        return "deep_coding"
    return "fast_local"


def _parse_env_backends() -> list[BackendEntry]:
    raw = (
        os.environ.get("AWROUTER_BACKENDS", "").strip()
        or os.environ.get("ADK_ROUTER_BACKENDS", "").strip()
    )
    if not raw:
        return []
    out: list[BackendEntry] = []
    if raw.startswith("["):
        try:
            items = json.loads(raw)
        except json.JSONDecodeError:
            log.warning("AWROUTER_BACKENDS/ADK_ROUTER_BACKENDS is invalid JSON; ignoring")
            return []
        for idx, item in enumerate(items):
            if not isinstance(item, dict) or not item.get("base_url"):
                continue
            out.append(
                BackendEntry(
                    name=str(item.get("name") or f"env-{idx + 1}"),
                    base_url=_normalize_base_url(str(item["base_url"])),
                    model=str(item.get("model") or ""),
                    lane=str(item.get("lane") or ""),
                    api_key=str(item.get("api_key") or ""),
                )
            )
        return out

    for idx, token in enumerate(raw.split(",")):
        tok = token.strip()
        if not tok:
            continue
        name = f"env-{idx + 1}"
        if "=" in tok and not tok.startswith("http"):
            name, tok = tok.split("=", 1)
            name = name.strip() or f"env-{idx + 1}"
            tok = tok.strip()
        model = ""
        if "@" in tok and "://" in tok:
            url_part, model_part = tok.rsplit("@", 1)
            if "/" not in model_part:
                tok, model = url_part.strip(), model_part.strip()
        url = _normalize_base_url(tok)
        if url:
            out.append(BackendEntry(name=name, base_url=url, model=model))
    return out


def _load_config_backends(config_path: Path | None) -> tuple[list[BackendEntry], dict[str, str]]:
    p = config_path or default_router_config_path()
    if not p.is_file():
        return [], {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not read router config %s: %s", p, exc)
        return [], {}
    entries: list[BackendEntry] = []
    for idx, item in enumerate(data.get("backends") or []):
        if not isinstance(item, dict) or not item.get("base_url"):
            continue
        entries.append(
            BackendEntry(
                name=str(item.get("name") or f"cfg-{idx + 1}"),
                base_url=_normalize_base_url(str(item["base_url"])),
                model=str(item.get("model") or ""),
                lane=str(item.get("lane") or ""),
                api_key=str(item.get("api_key") or ""),
            )
        )
    lane_models = {
        str(k): str(v)
        for k, v in (data.get("lane_models") or {}).items()
        if k and v
    }
    return entries, lane_models


def probe_backend(entry: BackendEntry, timeout_s: float = 0.6) -> BackendEntry:
    """Probe ``GET <base_url>/models`` and populate health, latency, and models."""
    headers: dict[str, str] = {}
    if entry.api_key:
        headers["Authorization"] = f"Bearer {entry.api_key}"
    t0 = time.perf_counter()
    try:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.get(f"{entry.base_url}/models", headers=headers)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code == 200:
            payload = resp.json()
            ids = [
                str(m["id"])
                for m in (payload.get("data") or [])
                if isinstance(m, dict) and m.get("id")
            ]
            entry.healthy = True
            entry.latency_ms = dt_ms
            entry.models = ids
            if not entry.model and ids:
                entry.model = ids[0]
            if not entry.lane and entry.model:
                entry.lane = _infer_lane_for_model(entry.model)
            return entry
    except Exception:  # noqa: BLE001
        pass
    entry.healthy = False
    entry.latency_ms = (time.perf_counter() - t0) * 1000.0
    return entry


def discover_backends(
    config_path: Path | None = None,
    *,
    probe_defaults: bool = True,
    timeout_s: float = 0.5,
) -> tuple[list[BackendEntry], dict[str, str]]:
    """Discover configured + running loopback OpenAI-compatible servers."""
    cfg_entries, cfg_lanes = _load_config_backends(config_path)
    env_entries = _parse_env_backends()

    seen_urls: set[str] = set()
    ordered: list[BackendEntry] = []
    for entry in [*env_entries, *cfg_entries]:
        if entry.base_url and entry.base_url not in seen_urls:
            seen_urls.add(entry.base_url)
            ordered.append(entry)

    # Probe explicit backends first
    for entry in ordered:
        probe_backend(entry, timeout_s=timeout_s)

    if probe_defaults:
        for name, url in DEFAULT_LOCAL_CANDIDATES:
            if url in seen_urls:
                continue
            cand = probe_backend(BackendEntry(name=name, base_url=url), timeout_s=timeout_s)
            if cand.healthy:
                seen_urls.add(url)
                ordered.append(cand)

    lane_models: dict[str, str] = dict(cfg_lanes)
    for entry in ordered:
        if entry.healthy and entry.model:
            lane = entry.lane or _infer_lane_for_model(entry.model)
            lane_models.setdefault(lane, entry.model)

    return ordered, lane_models


# ── ModelFamilyProfile Sampling & Routing Helpers ────────────────────────────


def apply_profile_sampling(
    payload: dict[str, Any],
    *,
    model: str,
    base_url: str,
    effort: int,
) -> dict[str, Any]:
    """Apply empirical ``ModelFamilyProfile`` defaults ONLY for unset fields on
    local/LAN backends; explicit caller fields always win."""
    out = dict(payload)
    out["model"] = model
    if not _is_local_endpoint(base_url):
        return out

    profile = resolve_model_family_profile(model)
    max_tokens = int(out.get("max_tokens") or (8192 if out.get("tools") else 4096))
    eff = max(1, min(10, int(effort)))

    if profile is not None:
        if "temperature" not in out and profile.temperature is not None:
            out["temperature"] = profile.temperature
        if "presence_penalty" not in out and profile.presence_penalty is not None:
            out["presence_penalty"] = profile.presence_penalty
        if "top_p" not in out and profile.top_p is not None:
            out["top_p"] = profile.top_p
        if "top_k" not in out and profile.top_k is not None:
            out["top_k"] = profile.top_k
        if "min_p" not in out and profile.min_p is not None:
            out["min_p"] = profile.min_p

    if "reasoning_budget" not in out:
        if profile is None or profile.supports_reasoning_budget:
            rb = _effort_to_reasoning_budget(eff, max_tokens)
            if rb is not None:
                out["reasoning_budget"] = rb

    if eff <= 2 and (profile is None or profile.disable_thinking_on_low_effort):
        ctk = dict(out.get("chat_template_kwargs") or {})
        ctk.setdefault("enable_thinking", False)
        out["chat_template_kwargs"] = ctk
    elif (
        profile is not None
        and profile.reasoning_effort_high_tiers
        and eff >= 7
        and "reasoning_effort" not in out
    ):
        out["reasoning_effort"] = "high" if eff >= 9 else "medium"

    return out


def _extract_last_user_text(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = [
                    str(b.get("text") or "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                ]
                return "\n".join(p for p in parts if p)
    return ""


def _estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    try:
        return max(1, len(json.dumps(messages, ensure_ascii=False)) // 4)
    except Exception:  # noqa: BLE001
        return 256


def _is_alias_model(requested: str) -> bool:
    low = (requested or "").strip().lower()
    if not low:
        return True
    return any(low == p or low.startswith(p) for p in _ALIAS_MODEL_PREFIXES)


def select_backend_and_route(
    messages: list[dict[str, Any]],
    *,
    requested_model: str,
    tools: list[dict[str, Any]] | None,
    backends: list[BackendEntry],
    lane_models: dict[str, str],
    explicit_effort: int | None = None,
    explicit_intent: str | None = None,
    profile_store: Any | None = None,
) -> tuple[BackendEntry, str, RouteDecision]:
    """Select the target backend, resolved model ID, and ``RouteDecision``."""
    if not backends:
        raise RuntimeError(
            "No healthy local LLM backends available. Start Ollama/vLLM/llama-server "
            "or set ADK_ROUTER_BACKENDS / ~/.aither/router.json."
        )

    user_text = _extract_last_user_text(messages)
    cap_intent, multi_file = classify_capability_intent(user_text, intent_hint=explicit_intent)
    tool_count = len(tools or ())
    ctx_tokens = _estimate_messages_tokens(messages)

    if explicit_effort is not None:
        eff = max(1, min(10, int(explicit_effort)))
    elif cap_intent in ("chat", "voice", "lookup") and not tool_count:
        eff = 2
    elif multi_file or cap_intent in ("refactor", "greenfield", "repl", "aitherzero") or tool_count > 4:
        eff = 7
    else:
        eff = 5

    decision = route_capability_lane(
        cap_intent,
        eff,
        tool_count=tool_count,
        multi_file=multi_file,
        context_tokens=ctx_tokens,
        profile_store=profile_store,
        lane_models=lane_models or None,
    )

    healthy = [b for b in backends if b.healthy] or list(backends)

    # 1. Explicit non-alias model match wins
    req = (requested_model or "").strip()
    if req and not _is_alias_model(req):
        for b in healthy:
            if req == b.model or req in b.models or req.lower() == b.name.lower():
                return b, (req if req in b.models or req == b.model else (b.model or req)), decision

    # 2. Match routed lane -> lane_models -> backend
    for lane_try in (decision.lane, decision.escalate_lane):
        if not lane_try:
            continue
        target_model = lane_models.get(lane_try, "")
        if target_model:
            for b in healthy:
                if b.model == target_model or target_model in b.models:
                    return b, target_model, decision
        for b in healthy:
            if b.lane == lane_try:
                return b, (b.model or (b.models[0] if b.models else req or "default")), decision

    # 3. Fallback to first healthy backend
    first = healthy[0]
    return first, (first.model or (first.models[0] if first.models else req or "default")), decision


# ── Anthropic Messages API <-> OpenAI Chat Completions Translation ───────────


def _flatten_anthropic_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(str(item.get("text") or ""))
                elif "content" in item:
                    parts.append(_flatten_anthropic_text(item["content"]))
        return "\n".join(p for p in parts if p)
    return str(content or "")


def anthropic_to_openai_request(body: dict[str, Any]) -> dict[str, Any]:
    """Translate an Anthropic ``POST /v1/messages`` payload to OpenAI format."""
    messages: list[dict[str, Any]] = []

    sys_field = body.get("system")
    if sys_field:
        sys_text = _flatten_anthropic_text(sys_field)
        if sys_text:
            messages.append({"role": "system", "content": sys_text})

    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            messages.append({"role": role, "content": str(content or "")})
            continue

        if role == "assistant":
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "text":
                    text_parts.append(str(blk.get("text") or ""))
                elif btype == "thinking":
                    reasoning_parts.append(str(blk.get("thinking") or ""))
                elif btype == "tool_use":
                    arg_obj = blk.get("input")
                    args_str = (
                        arg_obj
                        if isinstance(arg_obj, str)
                        else json.dumps(arg_obj if arg_obj is not None else {}, ensure_ascii=False)
                    )
                    tool_calls.append({
                        "id": str(blk.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                        "type": "function",
                        "function": {
                            "name": str(blk.get("name") or ""),
                            "arguments": args_str,
                        },
                    })
            out_msg: dict[str, Any] = {
                "role": "assistant",
                "content": "\n".join(p for p in text_parts if p),
            }
            if reasoning_parts:
                out_msg["reasoning_content"] = "\n".join(reasoning_parts)
            if tool_calls:
                out_msg["tool_calls"] = tool_calls
            messages.append(out_msg)
        else:
            # User message may interleave tool_result blocks and text blocks.
            user_text_parts: list[str] = []
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "tool_result":
                    messages.append({
                        "role": "tool",
                        "tool_call_id": str(blk.get("tool_use_id") or ""),
                        "content": _flatten_anthropic_text(blk.get("content")),
                    })
                elif btype == "text":
                    user_text_parts.append(str(blk.get("text") or ""))
            if user_text_parts:
                messages.append({"role": "user", "content": "\n".join(user_text_parts)})

    oai: dict[str, Any] = {
        "model": str(body.get("model") or "auto"),
        "messages": messages,
        "max_tokens": int(body.get("max_tokens") or 4096),
    }
    if "temperature" in body and body["temperature"] is not None:
        oai["temperature"] = float(body["temperature"])
    if "top_p" in body and body["top_p"] is not None:
        oai["top_p"] = float(body["top_p"])
    if body.get("stop_sequences"):
        oai["stop"] = list(body["stop_sequences"])
    if body.get("stream"):
        oai["stream"] = True

    tools = body.get("tools") or []
    if tools:
        oai_tools: list[dict[str, Any]] = []
        for t in tools:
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

    tc = body.get("tool_choice")
    if isinstance(tc, dict):
        tc_type = tc.get("type")
        if tc_type == "auto":
            oai["tool_choice"] = "auto"
        elif tc_type == "any":
            oai["tool_choice"] = "required"
        elif tc_type == "tool" and tc.get("name"):
            oai["tool_choice"] = {"type": "function", "function": {"name": str(tc["name"])}}

    return oai


def _map_finish_reason_to_anthropic(finish_reason: str | None, has_tools: bool) -> str:
    if has_tools or finish_reason == "tool_calls":
        return "tool_use"
    if finish_reason == "length":
        return "max_tokens"
    return "end_turn"


def openai_to_anthropic_response(oai_data: dict[str, Any], *, model_label: str) -> dict[str, Any]:
    """Translate a non-streaming OpenAI chat completion dict to Anthropic format."""
    choices = oai_data.get("choices") or [{}]
    choice = choices[0] if isinstance(choices[0], dict) else {}
    msg = choice.get("message") or {}
    usage = oai_data.get("usage") or {}

    content_blocks: list[dict[str, Any]] = []
    text = msg.get("content") or ""
    if text:
        content_blocks.append({"type": "text", "text": str(text)})

    tool_calls = msg.get("tool_calls") or []
    for idx, tc in enumerate(tool_calls):
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments", "{}")
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args.strip() or "{}")
            except json.JSONDecodeError:
                parsed = {"raw": raw_args}
        elif isinstance(raw_args, dict):
            parsed = raw_args
        else:
            parsed = {}
        content_blocks.append({
            "type": "tool_use",
            "id": str(tc.get("id") or f"toolu_{idx}_{uuid.uuid4().hex[:8]}"),
            "name": str(fn.get("name") or ""),
            "input": parsed if isinstance(parsed, dict) else {"value": parsed},
        })

    if not content_blocks:
        content_blocks.append({"type": "text", "text": ""})

    stop_reason = _map_finish_reason_to_anthropic(
        choice.get("finish_reason"), bool(tool_calls)
    )
    return {
        "id": str(oai_data.get("id") or f"msg_{uuid.uuid4().hex[:16]}"),
        "type": "message",
        "role": "assistant",
        "model": str(oai_data.get("model") or model_label),
        "content": content_blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        },
    }


def _sse_event(event_name: str, payload: dict[str, Any]) -> bytes:
    return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


# ── Local Router HTTP Server ─────────────────────────────────────────────────


class RouterState:
    """Thread-safe shared state for ``LocalRouterServer``."""

    def __init__(
        self,
        backends: list[BackendEntry],
        lane_models: dict[str, str],
        *,
        profile_store: Any | None = None,
        timeout_s: float = 300.0,
    ) -> None:
        self.backends = list(backends)
        self.lane_models = dict(lane_models)
        self.profile_store = profile_store
        self.timeout_s = timeout_s
        self.started_at = time.time()
        self._lock = threading.Lock()
        self.requests_total = 0
        self.requests_by_lane: dict[str, int] = {}
        self.requests_by_protocol: dict[str, int] = {"openai": 0, "anthropic": 0}

    def record_request(self, protocol: str, lane: str) -> None:
        with self._lock:
            self.requests_total += 1
            self.requests_by_protocol[protocol] = self.requests_by_protocol.get(protocol, 0) + 1
            self.requests_by_lane[lane] = self.requests_by_lane.get(lane, 0) + 1

    def status_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": "ok",
                "uptime_s": round(time.time() - self.started_at, 1),
                "backends": [b.to_dict() for b in self.backends],
                "lane_models": dict(self.lane_models),
                "requests_total": self.requests_total,
                "requests_by_lane": dict(self.requests_by_lane),
                "requests_by_protocol": dict(self.requests_by_protocol),
                "calibrated_profiles": (
                    len(self.profile_store.list_profiles())
                    if self.profile_store is not None
                    else 0
                ),
            }


def _make_handler(state: RouterState) -> type[BaseHTTPRequestHandler]:
    class _RouterHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("router HTTP: " + fmt, *args)

        def _send_json(
            self,
            status: int,
            obj: dict[str, Any],
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

        def _read_json(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else None
            except Exception as exc:  # noqa: BLE001
                self._send_json(400, {"error": {"message": f"Invalid JSON body: {exc}"}})
                return None

        def _upstream_headers(self, backend: BackendEntry) -> dict[str, str]:
            hdrs: dict[str, str] = {"Content-Type": "application/json"}
            if backend.api_key:
                hdrs["Authorization"] = f"Bearer {backend.api_key}"
            if _is_local_endpoint(backend.base_url):
                hdrs["X-Priority"] = "interactive"
                hdrs["X-Caller-Priority"] = "0"
            return hdrs

        def _route_headers(self, decision: RouteDecision, model: str) -> dict[str, str]:
            return {
                "X-Aither-Route-Lane": decision.lane,
                "X-Aither-Route-Model": model,
                "X-Aither-Route-Mode": decision.execution_mode,
                "X-Aither-Route-Reason": decision.reason[:200],
            }

        def _parse_effort_hint(self, body: dict[str, Any]) -> int | None:
            raw = body.get("effort") or self.headers.get("X-Aither-Effort")
            if raw is None:
                return None
            try:
                return max(1, min(10, int(raw)))
            except (TypeError, ValueError):
                return None

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path in ("/health", "/v1/health"):
                healthy_n = sum(1 for b in state.backends if b.healthy)
                self._send_json(200, {
                    "status": "ok",
                    "backends": len(state.backends),
                    "healthy": healthy_n,
                })
                return
            if path == "/v1/router/status":
                self._send_json(200, state.status_dict())
                return
            if path == "/v1/models":
                seen: set[str] = set()
                items: list[dict[str, Any]] = []
                now = int(time.time())
                for mid in ("auto",):
                    seen.add(mid)
                    items.append({"id": mid, "object": "model", "created": now, "owned_by": "awrouter"})
                for b in state.backends:
                    for mid in ([b.model] if b.model else []) + list(b.models):
                        if mid and mid not in seen:
                            seen.add(mid)
                            items.append({
                                "id": mid,
                                "object": "model",
                                "created": now,
                                "owned_by": b.name,
                            })
                self._send_json(200, {"object": "list", "data": items})
                return
            self._send_json(404, {"error": {"message": f"Unknown path: {path}"}})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/")
            if path == "/v1/chat/completions":
                self._handle_openai_chat()
                return
            if path == "/v1/messages":
                self._handle_anthropic_messages()
                return
            self._send_json(404, {"error": {"message": f"Unknown path: {path}"}})

        def _handle_openai_chat(self) -> None:
            body = self._read_json()
            if body is None:
                return
            try:
                backend, model, decision = select_backend_and_route(
                    body.get("messages") or [],
                    requested_model=str(body.get("model") or "auto"),
                    tools=body.get("tools"),
                    backends=state.backends,
                    lane_models=state.lane_models,
                    explicit_effort=self._parse_effort_hint(body),
                    explicit_intent=self.headers.get("X-Aither-Intent"),
                    profile_store=state.profile_store,
                )
            except Exception as exc:  # noqa: BLE001
                self._send_json(503, {"error": {"message": str(exc)}})
                return

            state.record_request("openai", decision.lane)
            out_payload = apply_profile_sampling(
                body, model=model, base_url=backend.base_url, effort=decision.effort
            )
            url = f"{backend.base_url}/chat/completions"
            hdrs = self._upstream_headers(backend)
            rhdrs = self._route_headers(decision, model)
            is_stream = bool(out_payload.get("stream"))

            try:
                if is_stream:
                    with httpx.Client(timeout=state.timeout_s) as client:
                        with client.stream("POST", url, json=out_payload, headers=hdrs) as resp:
                            if resp.status_code >= 400:
                                err_text = resp.read().decode("utf-8", errors="replace")
                                self._send_json(
                                    resp.status_code,
                                    {"error": {"message": err_text}},
                                    rhdrs,
                                )
                                return
                            self.send_response(200)
                            self.send_header("Content-Type", "text/event-stream")
                            self.send_header("Cache-Control", "no-cache")
                            self.send_header("Connection", "close")
                            for k, v in rhdrs.items():
                                self.send_header(k, v)
                            self.end_headers()
                            for line in resp.iter_lines():
                                self.wfile.write((line + "\n").encode("utf-8"))
                                self.wfile.flush()
                            self.close_connection = True
                    return

                with httpx.Client(timeout=state.timeout_s) as client:
                    resp = client.post(url, json=out_payload, headers=hdrs)
                if resp.status_code >= 400:
                    self._send_json(
                        resp.status_code,
                        {"error": {"message": resp.text}},
                        rhdrs,
                    )
                    return
                self._send_json(200, resp.json(), rhdrs)
            except Exception as exc:  # noqa: BLE001
                self._send_json(502, {"error": {"message": f"Upstream error: {exc}"}}, rhdrs)

        def _handle_anthropic_messages(self) -> None:
            body = self._read_json()
            if body is None:
                return
            oai_req = anthropic_to_openai_request(body)
            requested_model = str(body.get("model") or "auto")
            try:
                backend, model, decision = select_backend_and_route(
                    oai_req.get("messages") or [],
                    requested_model=requested_model,
                    tools=oai_req.get("tools"),
                    backends=state.backends,
                    lane_models=state.lane_models,
                    explicit_effort=self._parse_effort_hint(body),
                    explicit_intent=self.headers.get("X-Aither-Intent"),
                    profile_store=state.profile_store,
                )
            except Exception as exc:  # noqa: BLE001
                self._send_json(503, {"type": "error", "error": {"type": "overloaded_error", "message": str(exc)}})
                return

            state.record_request("anthropic", decision.lane)
            out_payload = apply_profile_sampling(
                oai_req, model=model, base_url=backend.base_url, effort=decision.effort
            )
            url = f"{backend.base_url}/chat/completions"
            hdrs = self._upstream_headers(backend)
            rhdrs = self._route_headers(decision, model)
            is_stream = bool(body.get("stream"))

            try:
                if not is_stream:
                    out_payload.pop("stream", None)
                    with httpx.Client(timeout=state.timeout_s) as client:
                        resp = client.post(url, json=out_payload, headers=hdrs)
                    if resp.status_code >= 400:
                        self._send_json(
                            resp.status_code,
                            {"type": "error", "error": {"type": "api_error", "message": resp.text}},
                            rhdrs,
                        )
                        return
                    anth_resp = openai_to_anthropic_response(resp.json(), model_label=model)
                    self._send_json(200, anth_resp, rhdrs)
                    return

                # Streaming Anthropic SSE translation
                out_payload["stream"] = True
                out_payload.setdefault("stream_options", {"include_usage": True})
                with httpx.Client(timeout=state.timeout_s) as client:
                    with client.stream("POST", url, json=out_payload, headers=hdrs) as resp:
                        if resp.status_code >= 400:
                            err_text = resp.read().decode("utf-8", errors="replace")
                            self._send_json(
                                resp.status_code,
                                {"type": "error", "error": {"type": "api_error", "message": err_text}},
                                rhdrs,
                            )
                            return

                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        for k, v in rhdrs.items():
                            self.send_header(k, v)
                        self.end_headers()

                        msg_id = f"msg_{uuid.uuid4().hex[:16]}"
                        self.wfile.write(
                            _sse_event(
                                "message_start",
                                {
                                    "type": "message_start",
                                    "message": {
                                        "id": msg_id,
                                        "type": "message",
                                        "role": "assistant",
                                        "model": model,
                                        "content": [],
                                        "stop_reason": None,
                                        "stop_sequence": None,
                                        "usage": {"input_tokens": 0, "output_tokens": 0},
                                    },
                                },
                            )
                        )
                        self.wfile.flush()

                        next_block_idx = 0
                        text_block_idx: int | None = None
                        # oai tool_call index -> (anthropic_block_idx, started)
                        tool_blocks: dict[int, int] = {}
                        open_blocks: list[int] = []
                        finish_reason: str | None = None
                        output_tokens = 0
                        saw_tools = False

                        for raw_line in resp.iter_lines():
                            line = raw_line.strip()
                            if not line.startswith("data:"):
                                continue
                            data_str = line[5:].strip()
                            if not data_str or data_str == "[DONE]":
                                if data_str == "[DONE]":
                                    break
                                continue
                            try:
                                chunk = json.loads(data_str)
                            except json.JSONDecodeError:
                                continue
                            if not isinstance(chunk, dict):
                                continue
                            usage = chunk.get("usage")
                            if isinstance(usage, dict) and usage.get("completion_tokens"):
                                output_tokens = int(usage["completion_tokens"])
                            choices = chunk.get("choices") or []
                            if not choices or not isinstance(choices[0], dict):
                                continue
                            ch = choices[0]
                            if ch.get("finish_reason"):
                                finish_reason = str(ch["finish_reason"])
                            delta = ch.get("delta") or {}
                            if not isinstance(delta, dict):
                                continue

                            # Text delta
                            c_part = delta.get("content")
                            if isinstance(c_part, str) and c_part:
                                if text_block_idx is None:
                                    text_block_idx = next_block_idx
                                    next_block_idx += 1
                                    open_blocks.append(text_block_idx)
                                    self.wfile.write(
                                        _sse_event(
                                            "content_block_start",
                                            {
                                                "type": "content_block_start",
                                                "index": text_block_idx,
                                                "content_block": {"type": "text", "text": ""},
                                            },
                                        )
                                    )
                                self.wfile.write(
                                    _sse_event(
                                        "content_block_delta",
                                        {
                                            "type": "content_block_delta",
                                            "index": text_block_idx,
                                            "delta": {"type": "text_delta", "text": c_part},
                                        },
                                    )
                                )
                                self.wfile.flush()

                            # Tool-call delta(s)
                            tc_deltas = delta.get("tool_calls") or []
                            if isinstance(tc_deltas, list) and tc_deltas:
                                saw_tools = True
                                if text_block_idx is not None and text_block_idx in open_blocks:
                                    self.wfile.write(
                                        _sse_event(
                                            "content_block_stop",
                                            {"type": "content_block_stop", "index": text_block_idx},
                                        )
                                    )
                                    open_blocks.remove(text_block_idx)
                                for tc in tc_deltas:
                                    if not isinstance(tc, dict):
                                        continue
                                    oai_idx = int(tc.get("index", 0))
                                    fn = tc.get("function") or {}
                                    if oai_idx not in tool_blocks:
                                        blk_idx = next_block_idx
                                        next_block_idx += 1
                                        tool_blocks[oai_idx] = blk_idx
                                        open_blocks.append(blk_idx)
                                        self.wfile.write(
                                            _sse_event(
                                                "content_block_start",
                                                {
                                                    "type": "content_block_start",
                                                    "index": blk_idx,
                                                    "content_block": {
                                                        "type": "tool_use",
                                                        "id": str(tc.get("id") or f"toolu_{oai_idx}"),
                                                        "name": str(fn.get("name") or ""),
                                                        "input": {},
                                                    },
                                                },
                                            )
                                        )
                                    blk_idx = tool_blocks[oai_idx]
                                    args_part = fn.get("arguments")
                                    if isinstance(args_part, str) and args_part:
                                        self.wfile.write(
                                            _sse_event(
                                                "content_block_delta",
                                                {
                                                    "type": "content_block_delta",
                                                    "index": blk_idx,
                                                    "delta": {
                                                        "type": "input_json_delta",
                                                        "partial_json": args_part,
                                                    },
                                                },
                                            )
                                        )
                                self.wfile.flush()

                        for blk_idx in list(open_blocks):
                            self.wfile.write(
                                _sse_event(
                                    "content_block_stop",
                                    {"type": "content_block_stop", "index": blk_idx},
                                )
                            )
                        stop_reason = _map_finish_reason_to_anthropic(finish_reason, saw_tools)
                        self.wfile.write(
                            _sse_event(
                                "message_delta",
                                {
                                    "type": "message_delta",
                                    "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                                    "usage": {"output_tokens": output_tokens},
                                },
                            )
                        )
                        self.wfile.write(_sse_event("message_stop", {"type": "message_stop"}))
                        self.wfile.flush()
                        self.close_connection = True
            except Exception as exc:  # noqa: BLE001
                self._send_json(
                    502,
                    {"type": "error", "error": {"type": "api_error", "message": f"Upstream error: {exc}"}},
                    rhdrs,
                )

    return _RouterHandler


class LocalRouterServer:
    """Embeddable local HTTP router server (usable from CLI and unit tests)."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 4000,
        *,
        backends: list[BackendEntry] | None = None,
        lane_models: dict[str, str] | None = None,
        profile_store: Any | None = None,
        timeout_s: float = 300.0,
    ) -> None:
        self.state = RouterState(
            backends=backends or [],
            lane_models=lane_models or {},
            profile_store=profile_store,
            timeout_s=timeout_s,
        )
        self._httpd = ThreadingHTTPServer((host, port), _make_handler(self.state))
        self.host = self._httpd.server_address[0]
        self.port = int(self._httpd.server_address[1])
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start_background(self) -> None:
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def serve_forever(self) -> None:
        self._httpd.serve_forever()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


# ── Client Auto-Connect & Atomic Revert ──────────────────────────────────────


def _backup_path(target: Path) -> Path:
    return target.with_name(target.name + ".aither-router.bak")


def _created_marker(target: Path) -> Path:
    return target.with_name(target.name + ".aither-router.created")


def _atomic_write_with_backup(target: Path, content: str, *, dry_run: bool) -> str:
    bak = _backup_path(target)
    marker = _created_marker(target)
    action = "update" if target.exists() else "create"
    if dry_run:
        return f"[dry-run] would {action} {target}"
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if not bak.exists() and not marker.exists():
            shutil.copy2(target, bak)
    elif not marker.exists():
        marker.write_text("created-by-aither-router\n", encoding="utf-8")
    tmp = target.with_name(target.name + ".aither-router.tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(target)
    return f"{action}d {target}"


def _revert_file(target: Path, *, dry_run: bool) -> str:
    bak = _backup_path(target)
    marker = _created_marker(target)
    if bak.exists():
        if dry_run:
            return f"[dry-run] would restore {target} from {bak.name}"
        shutil.move(str(bak), str(target))
        return f"restored {target} from backup"
    if marker.exists():
        if dry_run:
            return f"[dry-run] would remove router-created {target}"
        if target.exists():
            target.unlink()
        marker.unlink()
        return f"removed router-created {target}"
    return f"no backup found for {target} (unchanged)"


def _client_config_path(client: str) -> Path:
    home = _user_home()
    if client == "claude":
        return home / ".claude" / "settings.json"
    if client == "codex":
        return home / ".codex" / "config.toml"
    if client == "cursor":
        return home / ".cursor" / "aither-router.json"
    if client == "aider":
        return home / ".aider.conf.yml"
    if client == "cline":
        return home / ".cline" / "aither-router.json"
    if client == "opencode":
        return home / ".config" / "opencode" / "opencode.json"
    raise ValueError(f"Unsupported client: {client!r}")


def _build_client_content(client: str, target: Path, port: int) -> str:
    base = f"http://127.0.0.1:{port}"
    base_v1 = f"{base}/v1"

    if client == "claude":
        existing: dict[str, Any] = {}
        if target.is_file():
            try:
                existing = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = {}
        env_map = dict(existing.get("env") or {})
        env_map["ANTHROPIC_BASE_URL"] = base
        env_map["ANTHROPIC_AUTH_TOKEN"] = "aither-router-local"
        existing["env"] = env_map
        return json.dumps(existing, indent=2) + "\n"

    if client == "codex":
        block = (
            "# BEGIN AITHER ROUTER\n"
            'model_provider = "aither_router"\n\n'
            "[model_providers.aither_router]\n"
            'name = "Aither Local Router"\n'
            f'base_url = "{base_v1}"\n'
            'wire_api = "chat"\n'
            "# END AITHER ROUTER\n"
        )
        if target.is_file():
            old = target.read_text(encoding="utf-8")
            if "# BEGIN AITHER ROUTER" in old and "# END AITHER ROUTER" in old:
                pre = old.split("# BEGIN AITHER ROUTER", 1)[0]
                post = old.split("# END AITHER ROUTER", 1)[1].lstrip("\n")
                return pre + block + post
            return old.rstrip() + "\n\n" + block
        return block

    if client == "cursor":
        return json.dumps({
            "provider": "aither-router",
            "openai.baseUrl": base_v1,
            "openai.apiKey": "aither-router-local",
            "model": "auto",
        }, indent=2) + "\n"

    if client == "aider":
        return (
            "# Managed by adk router connect aider\n"
            f"openai-api-base: {base_v1}\n"
            "openai-api-key: aither-router-local\n"
            "model: openai/auto\n"
        )

    if client == "cline":
        return json.dumps({
            "apiProvider": "openai",
            "openAiBaseUrl": base_v1,
            "openAiApiKey": "aither-router-local",
            "openAiModelId": "auto",
        }, indent=2) + "\n"

    if client == "opencode":
        existing_oc: dict[str, Any] = {}
        if target.is_file():
            try:
                existing_oc = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing_oc = {}
        providers = dict(existing_oc.get("provider") or {})
        providers["aither_router"] = {
            "npm": "@ai-sdk/openai-compatible",
            "name": "Aither Local Router",
            "options": {"baseURL": base_v1, "apiKey": "aither-router-local"},
            "models": {"auto": {"name": "Aither Auto-Routed"}},
        }
        existing_oc["provider"] = providers
        return json.dumps(existing_oc, indent=2) + "\n"

    raise ValueError(f"Unsupported client: {client!r}")


def connect_clients(
    target_client: str,
    *,
    port: int = 4000,
    dry_run: bool = False,
    revert: bool = False,
) -> list[dict[str, str]]:
    """Configure (or atomically revert) one or all coding-agent clients."""
    clients = list(SUPPORTED_CLIENTS) if target_client == "all" else [target_client]
    results: list[dict[str, str]] = []
    for name in clients:
        path = _client_config_path(name)
        if revert:
            msg = _revert_file(path, dry_run=dry_run)
        else:
            content = _build_client_content(name, path, port)
            msg = _atomic_write_with_backup(path, content, dry_run=dry_run)
        results.append({"client": name, "path": str(path), "result": msg})
    return results


def _connected_clients_snapshot() -> dict[str, bool]:
    snap: dict[str, bool] = {}
    for name in SUPPORTED_CLIENTS:
        p = _client_config_path(name)
        if not p.is_file():
            snap[name] = False
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="ignore")
            snap[name] = ("aither-router" in txt) or ("aither_router" in txt)
        except OSError:
            snap[name] = False
    return snap


# ── Lightweight Calibration Probe ────────────────────────────────────────────


def run_fast_probe(backends: list[BackendEntry], timeout_s: float = 15.0) -> list[dict[str, Any]]:
    """Lightweight latency + tool-call readiness probe across healthy backends."""
    rows: list[dict[str, Any]] = []
    probe_tools = [{
        "type": "function",
        "function": {
            "name": "ping",
            "description": "Echo a string",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        },
    }]
    for b in backends:
        if not b.healthy:
            rows.append({"backend": b.name, "model": b.model, "ok": False, "error": "unhealthy"})
            continue
        payload = apply_profile_sampling(
            {
                "model": b.model or "default",
                "messages": [{"role": "user", "content": "Call ping with text='ok'."}],
                "tools": probe_tools,
                "max_tokens": 128,
            },
            model=b.model or "default",
            base_url=b.base_url,
            effort=2,
        )
        hdrs: dict[str, str] = {"Content-Type": "application/json"}
        if b.api_key:
            hdrs["Authorization"] = f"Bearer {b.api_key}"
        t0 = time.perf_counter()
        try:
            with httpx.Client(timeout=timeout_s) as client:
                resp = client.post(f"{b.base_url}/chat/completions", json=payload, headers=hdrs)
            dt_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if resp.status_code != 200:
                rows.append({"backend": b.name, "model": b.model, "ok": False, "latency_ms": dt_ms, "error": f"HTTP {resp.status_code}"})
                continue
            data = resp.json()
            msg = ((data.get("choices") or [{}])[0]).get("message") or {}
            tool_ready = bool(msg.get("tool_calls"))
            rows.append({
                "backend": b.name,
                "model": b.model,
                "ok": True,
                "latency_ms": dt_ms,
                "tool_call_ready": tool_ready,
            })
        except Exception as exc:  # noqa: BLE001
            rows.append({"backend": b.name, "model": b.model, "ok": False, "error": str(exc)})
    return rows


# ── CLI Registration & Dispatch ──────────────────────────────────────────────


def register_parser(sub: Any) -> None:
    """Register ``awdk awrouter <up|connect|status|calibrate>`` (aliases: ``router``, ``aither-router``)."""
    router_p = sub.add_parser(
        "awrouter",
        aliases=["router", "aither-router"],
        help="Zero-Docker local multi-model router (awrouter; aliases: router, aither-router)",
    )
    router_sub = router_p.add_subparsers(dest="router_command")

    up_p = router_sub.add_parser("up", help="Start the local multi-model HTTP router")
    up_p.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    up_p.add_argument("--port", type=int, default=4000, help="Bind port (default: 4000)")
    up_p.add_argument("--config", default="", help="Optional path to router.json config")
    up_p.add_argument("--no-discover", action="store_true", help="Skip probing default loopback servers")

    conn_p = router_sub.add_parser(
        "connect",
        help="Point a coding agent (claude/codex/cursor/aider/cline/opencode/all) at adk router",
    )
    conn_p.add_argument("client", choices=[*SUPPORTED_CLIENTS, "all"], help="Target coding agent")
    conn_p.add_argument("--port", type=int, default=4000, help="Router port (default: 4000)")
    conn_p.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files")
    conn_p.add_argument("--revert", action="store_true", help="Atomically restore pre-router backups")

    st_p = router_sub.add_parser("status", help="Show discovered backends, lane winners, and connected clients")
    st_p.add_argument("--port", type=int, default=4000, help="Router port to query (default: 4000)")
    st_p.add_argument("--config", default="", help="Optional path to router.json config")
    st_p.add_argument("--json", action="store_true", help="Emit JSON output")

    cal_p = router_sub.add_parser("calibrate", help="Calibrate discovered backends for MCTS capability routing")
    cal_p.add_argument("--port", type=int, default=4000, help="Router port (default: 4000)")
    cal_p.add_argument("--config", default="", help="Optional path to router.json config")
    cal_p.add_argument("--fast", action="store_true", help="Run fast latency + tool-call readiness probe")
    cal_p.add_argument("--json", action="store_true", help="Emit JSON output")


def cmd_router(args: Any) -> int:
    sub_cmd = getattr(args, "router_command", None)
    if sub_cmd == "up":
        return _cmd_up(args)
    if sub_cmd == "connect":
        return _cmd_connect(args)
    if sub_cmd == "status":
        return _cmd_status(args)
    if sub_cmd == "calibrate":
        return _cmd_calibrate(args)
    print("Usage: awdk awrouter <up|connect|status|calibrate> [options]  (aliases: router, aither-router)", file=sys.stderr)
    return 1


def _cmd_up(args: Any) -> int:
    cfg = Path(args.config).expanduser() if getattr(args, "config", "") else None
    backends, lane_models = discover_backends(cfg, probe_defaults=not getattr(args, "no_discover", False))
    store = _load_capability_store()
    server = LocalRouterServer(
        host=args.host,
        port=int(args.port),
        backends=backends,
        lane_models=lane_models,
        profile_store=store,
    )
    print(f"awrouter listening on {server.base_url}")
    print(f"  OpenAI endpoint:    {server.base_url}/v1/chat/completions")
    print(f"  Anthropic endpoint: {server.base_url}/v1/messages")
    print(f"  Backends:           {len(backends)} ({sum(1 for b in backends if b.healthy)} healthy)")
    for b in backends:
        status = f"OK {b.latency_ms:.0f}ms" if b.healthy else "DOWN"
        print(f"    - {b.name:12s} {b.base_url:28s} [{status}] model={b.model or '-'} lane={b.lane or '-'}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Aither Local Router.")
    finally:
        server.close()
    return 0


def _cmd_connect(args: Any) -> int:
    rows = connect_clients(
        args.client,
        port=int(args.port),
        dry_run=bool(args.dry_run),
        revert=bool(args.revert),
    )
    for row in rows:
        print(f"{row['client']:10s} {row['result']}")
    return 0


def _cmd_status(args: Any) -> int:
    port = int(getattr(args, "port", 4000))
    as_json = bool(getattr(args, "json", False))
    cfg = Path(args.config).expanduser() if getattr(args, "config", "") else None

    live: dict[str, Any] | None = None
    try:
        with httpx.Client(timeout=0.6) as client:
            resp = client.get(f"http://127.0.0.1:{port}/v1/router/status")
            if resp.status_code == 200:
                live = resp.json()
    except Exception:  # noqa: BLE001
        live = None

    if live is None:
        backends, lane_models = discover_backends(cfg, probe_defaults=True)
        payload: dict[str, Any] = {
            "router_running": False,
            "port": port,
            "backends": [b.to_dict() for b in backends],
            "lane_models": lane_models,
        }
    else:
        payload = {"router_running": True, "port": port, **live}

    store = _load_capability_store()
    calibrated_winners: dict[str, str] = {}
    if store is not None:
        try:
            from adk.reasoning.capability_profiles import plan_route

            for intent in ("chat", "planning", "logic", "coding_single", "coding_multi", "tool_heavy", "long_context"):
                p = plan_route(intent, store=store)
                if p.primary_model:
                    calibrated_winners[intent] = p.primary_model
        except Exception:  # noqa: BLE001
            pass

    payload["calibrated_lane_winners"] = calibrated_winners
    payload["connected_clients"] = _connected_clients_snapshot()

    if as_json:
        print(json.dumps(payload, indent=2))
        return 0

    state_str = f"RUNNING on 127.0.0.1:{port}" if payload["router_running"] else f"STOPPED (port {port})"
    print(f"awrouter: {state_str}")
    print("\nBackends:")
    if not payload["backends"]:
        print("  (none discovered — start Ollama/vLLM/LM Studio/llama-server or set AWROUTER_BACKENDS)")
    for b in payload["backends"]:
        st = f"OK ({b['latency_ms']}ms)" if b["healthy"] else "DOWN"
        print(f"  - {b['name']:12s} {b['base_url']:28s} {st:14s} model={b['model'] or '-'} lane={b['lane'] or '-'}")
    if calibrated_winners:
        print("\nCalibrated Intent Winners (~/.aither/capability_profiles.json):")
        for intent, winner in calibrated_winners.items():
            print(f"  - {intent:14s} -> {winner}")
    print("\nConnected Clients:")
    for client_name, connected in payload["connected_clients"].items():
        print(f"  - {client_name:10s} {'connected' if connected else 'stock'}")
    return 0


def _cmd_calibrate(args: Any) -> int:
    cfg = Path(args.config).expanduser() if getattr(args, "config", "") else None
    as_json = bool(getattr(args, "json", False))
    fast = bool(getattr(args, "fast", False))
    backends, _ = discover_backends(cfg, probe_defaults=True)

    if not fast:
        try:
            from adk.commands.bench_calibrate import _find_bench_script, cmd_bench_calibrate

            if _find_bench_script() is not None and backends:
                first = next((b for b in backends if b.healthy), None)
                if first is not None:
                    class _CalArgs:
                        ingest = None
                        url = first.base_url.removesuffix("/v1")
                        model = first.model or "default"
                        label = first.model or first.name
                        dimensions = ""
                        max_tokens = 1024
                        priority = "interactive"
                        profiles = ""
                        model_id = ""
                        show = True
                        intent = ""
                        effort = 5
                        ctx_tokens = 2048
                        tool_count = 0
                        explore = False
                        json = as_json

                    return cmd_bench_calibrate(_CalArgs())
        except Exception:  # noqa: BLE001
            pass

    rows = run_fast_probe(backends)
    if as_json:
        print(json.dumps({"mode": "fast_probe", "results": rows}, indent=2))
        return 0
    print("awrouter Fast Calibration Probe:")
    if not rows:
        print("  No healthy local backends discovered.")
        return 1
    for r in rows:
        if r.get("ok"):
            print(
                f"  - {r['backend']:12s} model={r['model'] or '-':26s} "
                f"latency={r['latency_ms']}ms tool_call_ready={r['tool_call_ready']}"
            )
        else:
            print(f"  - {r['backend']:12s} FAILED: {r.get('error')}")
    return 0


__all__ = [
    "BackendEntry",
    "DEFAULT_LOCAL_CANDIDATES",
    "LocalRouterServer",
    "RouterState",
    "SUPPORTED_CLIENTS",
    "anthropic_to_openai_request",
    "apply_profile_sampling",
    "cmd_router",
    "connect_clients",
    "discover_backends",
    "openai_to_anthropic_response",
    "register_parser",
    "run_fast_probe",
    "select_backend_and_route",
]
