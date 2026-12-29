"""OpenAI-compatible LLM provider — works with OpenAI, vLLM, LM Studio, llama.cpp, Groq, Together."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import ipaddress
import json
import logging
import os
import re
import time
from typing import Any, AsyncIterator
from urllib.parse import urlparse

import httpx

from adk._tls import ssl_context

logger = logging.getLogger("adk.llm.openai")


def _scheduler_metadata(base_url: str, extra: object = None) -> dict | None:
    """Routing hints for AitherOS MicroScheduler, or None for any other server.

    ``ADK_SCHEDULER_METADATA`` is a JSON object (e.g. ``{"priority": "user", "source":
    "desk:awsh"}``) merged with a caller's ``metadata=`` kwarg. Only sent when the target is
    the scheduler (``:8150`` / ``microscheduler`` in the URL): a cloud OpenAI-compatible API
    may reject an unknown ``metadata`` field. Why: the awsh daemon's calls carried no
    priority, so the scheduler read the owner's own chat as AGENT background work and
    queued it behind agents (2026-10-30: "hey" took 174-241 s; the scheduler answers a
    user-priority "hi" in 0.7 s).
    """
    url = (base_url or "").lower()
    if ":8150" not in url and "microscheduler" not in url:
        return None
    md: dict = {}
    raw = os.environ.get("ADK_SCHEDULER_METADATA", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            logger.warning("ADK_SCHEDULER_METADATA is not JSON; ignored")
        else:
            if isinstance(parsed, dict):
                md.update(parsed)
            else:
                logger.warning("ADK_SCHEDULER_METADATA is not a JSON object; ignored")
    if isinstance(extra, dict):
        md.update(extra)
    return md or None


def _chat_template_kwargs() -> dict | None:
    """Optional server-side chat-template kwargs (vLLM), e.g. disabling Qwen3
    thinking mode: set ADK_CHAT_TEMPLATE_KWARGS='{"enable_thinking": false}'.
    Without this, thinking-tuned models can burn the whole max_tokens budget on
    reasoning and return an EMPTY content string."""
    raw = os.getenv("ADK_CHAT_TEMPLATE_KWARGS", "").strip()
    if not raw:
        return None
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else None
    except Exception:  # noqa: BLE001
        logger.warning("ADK_CHAT_TEMPLATE_KWARGS is not valid JSON; ignoring")
        return None


def _is_deepseek_api(base_url: str) -> bool:
    """True only for DeepSeek's own hosted API (api.deepseek.com).

    Scheduler pool models (``deepseek-*-pool``) reach DeepSeek weights through the
    scheduler, which serves them differently and keeps forced tool use, so the match
    is on the HOST, never on the model id."""
    return "api.deepseek.com" in (base_url or "").lower()


def _forces_tool(tool_choice: object) -> bool:
    """``required`` or a named function: the model may not answer without a call."""
    if isinstance(tool_choice, dict):
        return True
    return tool_choice in ("required", "any")


def _apply_forced_tool_thinking(payload: dict, base_url: str) -> None:
    """Disable DeepSeek thinking for a request that FORCES a tool call.

    DeepSeek's API rejects ``tool_choice=required`` (or a named function) in thinking
    mode with a 400 "Thinking mode does not support this tool_choice"; ADK's turn-1
    steering sends exactly that, so every steered turn on a DeepSeek twin came back a
    500 (26/65 AitherBench items unjudged on deepseek-flash, 2026-11-19). Measured:
    the same request with ``thinking: {"type": "disabled"}`` is a 200, and
    ``chat_template_kwargs`` is ignored by DeepSeek. Every other request keeps thinking.
    """
    if (_is_deepseek_api(base_url) and "tool_choice" in payload
            and _forces_tool(payload["tool_choice"])):
        payload["thinking"] = {"type": "disabled"}

_MAX_RETRIES = 3


def _retry_budget() -> tuple[int, float]:
    """(attempts, floor seconds) read at CALL time so a run can be told to WAIT for a
    busy lane instead of dying. Measured 2026-09-21: a 27B lane with two slots held by
    other callers answers 502 for 20-60 s at a time, and 3 attempts at 2 s / 4 s turned an
    11-instance benchmark into UNJUDGED rows. ``ADK_LLM_MAX_RETRIES`` (default 3) and
    ``ADK_LLM_RETRY_WAIT_S`` (default 0 = exponential 2^n capped at 30 s) size the wait;
    a Retry-After header still wins. Both are clamped so a typo cannot hang a run."""
    try:
        attempts = int(os.environ.get("ADK_LLM_MAX_RETRIES", "") or _MAX_RETRIES)
    except ValueError:
        attempts = _MAX_RETRIES
    try:
        floor = float(os.environ.get("ADK_LLM_RETRY_WAIT_S", "") or 0)
    except ValueError:
        floor = 0.0
    return max(1, min(attempts, 30)), max(0.0, min(floor, 120.0))


# Transient statuses worth retrying: rate limit (429), Anthropic "overloaded"
# (529), and gateway/server blips (500/502/503/504, 408). A single upstream
# hiccup shouldn't kill a whole research run.
_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504, 529})

# A context overflow is DETERMINISTIC: the same request will overflow the same slot
# on every retry. Measured 2026-09-21 (Bonsai 2 on a 16,384 slot behind the fleet
# scheduler): llama.cpp answered 400 "request (17415 tokens) exceeds the available
# context size (16384 tokens)", the scheduler relayed it as a 502, and the client
# retried it twelve times at 20-30 s -- eight minutes per instance spent re-sending
# a prompt that could not fit, then a dead instance. The BODY names the class.
_OVERFLOW_MARKERS = (
    "exceeds the available context size",
    "exceeds context limit",
    "maximum context length",
    "context_length_exceeded",
    "exceed_context",
    "context window",
)
_OVERFLOW_TOKENS = re.compile(
    r"request \((\d+) tokens\)|Prompt \((\d+) tokens\)|(\d+) tokens\b.*?exceeds",
    re.I,
)
_OVERFLOW_LIMIT = re.compile(
    r"context size \((\d+) tokens\)|maximum context length is (\d+)|context limit \((\d+)\)",
    re.I,
)


class ContextOverflowError(httpx.HTTPStatusError):
    """The provider refused the request because the PROMPT does not fit the slot.
    Subclasses ``HTTPStatusError`` so existing handlers keep working; carries what the
    body said so the loop can size its compaction instead of guessing."""

    def __init__(self, message: str, *, request, response,
                 requested_tokens: int = 0, limit_tokens: int = 0):
        super().__init__(message, request=request, response=response)
        self.requested_tokens = requested_tokens
        self.limit_tokens = limit_tokens


#: The local model server the kit's own ``local`` backend preset dials.
LOCAL_MODEL_URL = "https://127.0.0.1:8150/v1"


def backend_unreachable_message(endpoint: str) -> str:
    """One line: the endpoint that did not answer and how to point at the local one."""
    base = str(endpoint or "").split("/chat/completions")[0].rstrip("/")
    if base == LOCAL_MODEL_URL:
        return (f"Model backend unreachable: nothing answered at {base}. Start the local "
                "model server, or choose another backend: adk backend guide")
    return (f"Model backend unreachable: nothing answered at {base}. Start that server, "
            f"or point at the local model server: adk backend set vllm --base-url "
            f"{LOCAL_MODEL_URL} (or set AITHER_LLM_BACKEND=vllm "
            f"AITHER_LLM_BASE_URL={LOCAL_MODEL_URL})")


class LLMBackendUnreachable(httpx.ConnectError):
    """Nothing is listening at the configured model endpoint.

    Subclasses ``httpx.ConnectError`` so every existing handler and the retry
    ladder keep working; ``str(exc)`` is the one-line message a CLI prints
    instead of a transport traceback, and ``endpoint`` is the URL that was tried.
    """

    def __init__(
        self,
        endpoint: str = "",
        *,
        request=None,
        message: str | None = None,
        retryable: bool = True,
    ):
        text = message if message is not None else backend_unreachable_message(endpoint)
        super().__init__(text, request=request)
        self.endpoint = str(endpoint or "")
        self.retryable = bool(retryable)


class NoLLMBackendError(LLMBackendUnreachable, ConnectionError):
    """No LLM backend is configured or reachable during auto-detection.

    Subclasses both ``LLMBackendUnreachable`` and ``ConnectionError`` with
    ``retryable = False`` so callers catch it cleanly and ``llm_retry`` fails
    fast instead of sleeping through backoff retries.
    """

    def __init__(self, message: str, *, endpoint: str = "", request=None):
        super().__init__(endpoint, request=request, message=message, retryable=False)


def _overflow_from_body(body: str) -> tuple[bool, int, int]:
    """(is_overflow, requested_tokens, limit_tokens) from a provider/gateway body."""
    low = (body or "").lower()
    if not any(m in low for m in _OVERFLOW_MARKERS):
        return False, 0, 0
    req = 0
    m = _OVERFLOW_TOKENS.search(body or "")
    if m:
        req = int(next(g for g in m.groups() if g))
    lim = 0
    m = _OVERFLOW_LIMIT.search(body or "")
    if m:
        lim = int(next(g for g in m.groups() if g))
    return True, req, lim


def _body_of(resp: "httpx.Response") -> str:
    try:
        return (resp.text or "").strip()
    except Exception:  # noqa: BLE001 - a body we cannot read is an empty body
        return ""


def request_shape(payload: dict) -> list[dict]:
    """The REDACTED shape of a chat payload: per message its role, content length,
    reasoning_content length, tool-call count and tool_call_id -- never the text.
    This is what a provider's refusal is about (\"reasoning_content must be passed
    back\" names a message, not a word), and it can be written to disk safely."""
    out: list[dict] = []
    for m in payload.get("messages") or []:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        out.append({
            "role": m.get("role"),
            "content_len": len(c) if isinstance(c, str) else (len(c) if isinstance(c, list) else 0),
            "reasoning_len": len(m.get("reasoning_content") or ""),
            "tool_calls": len(m.get("tool_calls") or []),
            "tool_call_id": m.get("tool_call_id") or "",
        })
    return out


def dump_refusal(payload: dict, resp: "httpx.Response") -> "str | None":
    """With ``ADK_LLM_DUMP_DIR`` set, write ``{status, body[:2000], model, shape}`` for a
    4xx/5xx so a refusal twenty minutes into a run can be read instead of guessed at.
    Returns the path written, or None. Never raises; never writes message text."""
    d = os.environ.get("ADK_LLM_DUMP_DIR", "").strip()
    if not d:
        return None
    try:
        import pathlib as _pathlib
        import time as _t
        _pathlib.Path(d).mkdir(parents=True, exist_ok=True)
        path = _pathlib.Path(d) / f"refusal-{_t.strftime('%Y%m%d-%H%M%S')}-{resp.status_code}.json"
        body = ""
        try:
            body = (resp.text or "")[:2000]
        except Exception:  # noqa: BLE001 - a body we cannot read is an empty body
            body = ""
        path.write_text(json.dumps({
            "status": resp.status_code, "body": body,
            "model": payload.get("model"), "tools": len(payload.get("tools") or []),
            "shape": request_shape(payload),
        }, indent=1), encoding="utf-8")
        return str(path)
    except Exception:  # noqa: BLE001 - diagnostics must never mask the real error
        return None


def _ensure_ok(resp: "httpx.Response") -> None:
    """Raise on a 4xx/5xx, but INCLUDE the provider's response body in the message.

    ``resp.raise_for_status()`` discards the body, so an OpenAI-compatible 400
    ("This model's maximum context length is …", "Invalid 'messages': …") becomes
    an opaque ``Client error '400 Bad Request'`` with no cause. We re-raise the
    same ``httpx.HTTPStatusError`` type (so existing ``except`` blocks keep
    working) enriched with what the provider actually said.
    """
    if resp.status_code < 400:
        return
    body = ""
    try:
        body = (resp.text or "").strip()
    except Exception:  # noqa: BLE001 - never let error-reporting mask the real error
        body = ""
    msg = f"{resp.status_code} {resp.reason_phrase} for {resp.request.url}"
    if body:
        msg += f"\nProvider response: {body[:1200]}"
    if resp.status_code == 401:
        msg += (
            "\nNext step: Run `adk quickstart-local` (or `adk bonsai-local --auto`) "
            "for $0 local AI with no account, or `adk login` to sign in to hosted inference."
        )
    overflow, req_tokens, lim_tokens = _overflow_from_body(body)
    if overflow:
        raise ContextOverflowError(msg, request=resp.request, response=resp,
                                   requested_tokens=req_tokens, limit_tokens=lim_tokens)
    raise httpx.HTTPStatusError(msg, request=resp.request, response=resp)


def _merge_system_content(first: object, second: object) -> object:
    """Combine two consecutive leading system message contents without leaving a
    second ``role: "system"`` entry at index > 0."""
    if isinstance(first, str) and isinstance(second, str):
        if not first:
            return second
        if not second:
            return first
        return first + "\n\n" + second
    if first is None:
        return second if second is not None else ""
    if second is None:
        return first
    if isinstance(first, list) and isinstance(second, list):
        return [*first, *second]
    if isinstance(first, list) and isinstance(second, str):
        return [*first, {"type": "text", "text": second}] if second else first
    if isinstance(first, str) and isinstance(second, list):
        return ([{"type": "text", "text": first}] if first else []) + second
    return f"{first}\n\n{second}"


def _demote_nonleading_system(dicts: list[dict]) -> list[dict]:
    """Demote any ``system`` message that appears AFTER the conversation has
    started to ``user``, and merge consecutive leading ``system`` messages into
    index 0.

    OpenAI tolerates system messages anywhere, but DeepSeek and strict local
    Jinja templates (Bonsai/Qwen on llama.cpp / vLLM) reject ANY ``system``
    message at index > 0 with HTTP 400 or 500. Merging consecutive leading
    system messages into index 0 and demoting any mid-conversation ``system``
    message to ``user`` guarantees that no payload ever carries a non-index-0
    ``system`` role while keeping steering intent intact.
    """
    out: list[dict] = []
    started = False
    for m in dicts:
        if m.get("role") == "system":
            if started:
                m = {**m, "role": "user"}
            elif out:
                # Several LEADING system messages (base prompt + a recall block) are
                # merged into one: Qwen-family templates (Bonsai-2 on the 5090) raise
                # "System message must be at the beginning" for ANY system message at
                # index > 0, even a consecutive one (2026-10-30: every awsh turn 500'd).
                out[-1] = {
                    **out[-1],
                    "content": _merge_system_content(out[-1].get("content"), m.get("content")),
                }
                continue
        else:
            started = True
        out.append(m)
    return out

from .base import (
    BatchRequest,
    LLMProvider,
    LLMResponse,
    Message,
    ProviderCapabilities,
    StreamChunk,
    ToolCall,
    _timer,
    has_text_tool_call,
    messages_to_dicts,
)


def _content_or_reasoning(msg: dict) -> str:
    """Message text, falling back to the reasoning channel when ``content`` is empty.

    A thinking-tuned model can spend its entire ``max_tokens`` budget inside the
    reasoning channel and return ``content: null`` with the text in ``reasoning``
    (renamed from ``reasoning_content`` in vLLM >= 0.8 — both are checked).
    Measured live 2026-07-26 against qwen3.6-27B-NVFP4 on a DGX Spark: a
    ``max_tokens=200`` request came back with ``completion_tokens=200``,
    ``finish_reason="length"`` and ``content=None``.

    Returning "" in that case is a SILENT NO-OP — the caller sees a successful
    200 with an empty answer and nothing to trace. Preferring the reasoning text
    over nothing keeps the failure visible and the answer usable. Callers that
    need the two separated should read ``msg`` directly.

    The durable server-side fix is ``chat_template_kwargs={"enable_thinking":
    false}`` (see ``_chat_template_kwargs`` / ``ctk_by_model``); this is the
    fail-safe for every backend that is not configured that way.
    """
    content = (msg.get("content") or "").strip()
    if content:
        return msg.get("content") or ""
    return (msg.get("reasoning_content") or msg.get("reasoning") or "") or ""


def _read_cached_tokens(usage: dict, timings: dict | None = None) -> int:
    """Pull the cached-prompt-token count out of an OpenAI-compatible usage block.

    OpenAI nests it as ``prompt_tokens_details.cached_tokens``; DeepSeek reports
    ``prompt_cache_hit_tokens`` at the top level; llama.cpp reports
    ``timings.cache_n``. All are automatic server-side caches — we surface the
    savings uniformly.
    """
    if not isinstance(usage, dict):
        usage = {}
    details = usage.get("prompt_tokens_details") or {}
    if not isinstance(details, dict):
        details = {}
    val = int(
        details.get("cached_tokens", 0)
        or usage.get("prompt_cache_hit_tokens", 0)
        or usage.get("cached_tokens", 0)
        or usage.get("cache_read_input_tokens", 0)
        or 0
    )
    if not val and isinstance(timings, dict):
        val = int(timings.get("cache_n", 0) or 0)
    return val


_DEFAULT_TIMEOUT_S = 120.0
_LOCAL_DEFAULT_TIMEOUT_S = 300.0
_LOCAL_TIMEOUT_BACKENDS = frozenset({
    "llamacpp",
    "bonsai-local",
    "bonsai",
    "awzeal",
    "ollama",
    "vllm",
    "lmstudio",
    "local",
    "local-bridge",
})
_DEFAULT_TEMPERATURE = 0.7
_DEFAULT_MAX_TOKENS = 4096
_DEFAULT_TOOL_MAX_TOKENS = 8192
_CONNECT_TIMEOUT_CAP_S = 15.0
_WRITE_TIMEOUT_CAP_S = 60.0
_POOL_TIMEOUT_CAP_S = 30.0


@dataclass(frozen=True, slots=True)
class ModelFamilyProfile:
    """Per-model-family local/LAN sampling and thinking defaults.

    Applied ONLY on local/LAN OpenAI-compatible endpoints and ONLY for fields
    left unset by both the caller kwargs and ``ADK_LLM_*`` environment vars
    (zero behavioral change for cloud APIs or explicit overrides).
    """

    family: str
    patterns: tuple[str, ...]
    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    presence_penalty: float | None = None
    supports_reasoning_budget: bool = True
    disable_thinking_on_low_effort: bool = True
    reasoning_effort_high_tiers: bool = False


_BUILTIN_MODEL_FAMILY_PROFILES: tuple[ModelFamilyProfile, ...] = (
    ModelFamilyProfile(
        family="aitherzeal",
        patterns=("aitherzeal-35b", "aither-zeal-35b", "aitherzeal", "qwen4"),
        temperature=0.2,
        top_p=0.95,
        top_k=20,
        min_p=0.05,
        presence_penalty=1.0,
        supports_reasoning_budget=True,
        disable_thinking_on_low_effort=False,
        reasoning_effort_high_tiers=False,
    ),
    ModelFamilyProfile(
        family="bonsai",
        patterns=("bonsai", "aither-zeal", "zeal-27b", "qwen35", "qwen3.5", "qwen3_5"),
        temperature=0.2,
        top_p=0.95,
        top_k=20,
        min_p=0.05,
        presence_penalty=1.0,
        supports_reasoning_budget=True,
        disable_thinking_on_low_effort=True,
        reasoning_effort_high_tiers=False,
    ),
    ModelFamilyProfile(
        family="deepseek",
        patterns=("deepseek",),
        temperature=0.7,
        presence_penalty=0.0,
        supports_reasoning_budget=False,
        disable_thinking_on_low_effort=True,
        reasoning_effort_high_tiers=True,
    ),
    ModelFamilyProfile(
        family="inkling",
        patterns=("inkling", "maya-inkling"),
        temperature=0.2,
        presence_penalty=0.5,
        supports_reasoning_budget=False,
        disable_thinking_on_low_effort=True,
        reasoning_effort_high_tiers=False,
    ),
)
_CUSTOM_MODEL_FAMILY_PROFILES: list[ModelFamilyProfile] = []


def register_model_family_profile(profile: ModelFamilyProfile) -> None:
    """Register or replace a custom local model-family sampling profile."""
    _CUSTOM_MODEL_FAMILY_PROFILES[:] = [
        p for p in _CUSTOM_MODEL_FAMILY_PROFILES if p.family != profile.family
    ]
    _CUSTOM_MODEL_FAMILY_PROFILES.append(profile)


def resolve_model_family_profile(model_name: str | None) -> ModelFamilyProfile | None:
    """Resolve the empirical sampling/thinking profile for *model_name*, or None."""
    ml = (model_name or "").strip().lower()
    if not ml:
        return None
    for profile in reversed(_CUSTOM_MODEL_FAMILY_PROFILES):
        if any(pat in ml for pat in profile.patterns):
            return profile
    for profile in _BUILTIN_MODEL_FAMILY_PROFILES:
        if any(pat in ml for pat in profile.patterns):
            return profile
    return None


def _resolve_temperature(
    temperature: float | None,
    *,
    profile: ModelFamilyProfile | None = None,
) -> float:
    """Explicit *temperature* wins; else ``ADK_LLM_TEMPERATURE``; else profile; else 0.7."""
    if temperature is not None:
        return float(temperature)
    raw = os.environ.get("ADK_LLM_TEMPERATURE", "").strip()
    if raw:
        try:
            val = float(raw)
        except ValueError:
            logger.warning("ADK_LLM_TEMPERATURE=%r is not a number; using default", raw)
        else:
            if 0.0 <= val <= 2.0:
                return val
            logger.warning("ADK_LLM_TEMPERATURE=%r out of [0, 2]; using default", raw)
    if profile is not None and profile.temperature is not None:
        return float(profile.temperature)
    return _DEFAULT_TEMPERATURE


def _resolve_presence_penalty(
    presence_penalty: float | None,
    *,
    profile: ModelFamilyProfile | None = None,
) -> float | None:
    """Explicit *presence_penalty* wins; else ``ADK_LLM_PRESENCE_PENALTY``; else profile; else None."""
    if presence_penalty is not None:
        return float(presence_penalty)
    raw = os.environ.get("ADK_LLM_PRESENCE_PENALTY", "").strip()
    if raw:
        try:
            val = float(raw)
        except ValueError:
            logger.warning("ADK_LLM_PRESENCE_PENALTY=%r is not a number; ignoring", raw)
        else:
            if -2.0 <= val <= 2.0:
                return val
            logger.warning("ADK_LLM_PRESENCE_PENALTY=%r out of [-2, 2]; ignoring", raw)
    if profile is not None and profile.presence_penalty is not None:
        return float(profile.presence_penalty)
    return None


def _resolve_top_p(
    top_p: float | None,
    *,
    profile: ModelFamilyProfile | None = None,
) -> float | None:
    """Explicit *top_p* wins; else ``ADK_LLM_TOP_P``; else profile; else None."""
    if top_p is not None:
        return float(top_p)
    raw = os.environ.get("ADK_LLM_TOP_P", "").strip()
    if raw:
        try:
            val = float(raw)
        except ValueError:
            logger.warning("ADK_LLM_TOP_P=%r is not a number; ignoring", raw)
        else:
            if 0.0 < val <= 1.0:
                return val
            logger.warning("ADK_LLM_TOP_P=%r out of (0, 1]; ignoring", raw)
    if profile is not None and profile.top_p is not None:
        return float(profile.top_p)
    return None


def _resolve_top_k(
    top_k: int | None,
    *,
    profile: ModelFamilyProfile | None = None,
) -> int | None:
    """Explicit *top_k* wins; else ``ADK_LLM_TOP_K``; else profile; else None."""
    if top_k is not None:
        val = int(top_k)
        return val if val >= 0 else None
    raw = os.environ.get("ADK_LLM_TOP_K", "").strip()
    if raw:
        try:
            val = int(raw)
        except ValueError:
            logger.warning("ADK_LLM_TOP_K=%r is not an integer; ignoring", raw)
        else:
            if val >= 0:
                return val
            logger.warning("ADK_LLM_TOP_K=%r must be >= 0; ignoring", raw)
    if profile is not None and profile.top_k is not None:
        return int(profile.top_k)
    return None


def _resolve_min_p(
    min_p: float | None,
    *,
    profile: ModelFamilyProfile | None = None,
) -> float | None:
    """Explicit *min_p* wins; else ``ADK_LLM_MIN_P``; else profile; else None."""
    if min_p is not None:
        return float(min_p)
    raw = os.environ.get("ADK_LLM_MIN_P", "").strip()
    if raw:
        try:
            val = float(raw)
        except ValueError:
            logger.warning("ADK_LLM_MIN_P=%r is not a number; ignoring", raw)
        else:
            if 0.0 <= val <= 1.0:
                return val
            logger.warning("ADK_LLM_MIN_P=%r out of [0, 1]; ignoring", raw)
    if profile is not None and profile.min_p is not None:
        return float(profile.min_p)
    return None


_EFFORT_REASONING_BUDGETS: tuple[tuple[int, int], ...] = (
    (2, 0),      # L1-L2: triage / simple lookups -> skip thinking
    (4, 384),    # L3-L4: light reasoning
    (6, 768),    # L5-L6: standard multi-turn coding
    (8, 1280),   # L7-L8: deep coding / debugging / refactoring
    (10, 2048),  # L9-L10: architecture / hard multi-file synthesis
)
_REASONING_OUTPUT_RESERVE = 2048


def _effort_to_reasoning_budget(effort: int | None, max_tokens: int) -> int | None:
    """Map an AitherOS effort level (1..10) to a bounded thinking-token budget.

    Always reserves at least ``_REASONING_OUTPUT_RESERVE`` (2048) tokens below
    *max_tokens* for tool calls / final output so thinking never starves code
    writes. Returns ``0`` for L1-L2 (disable thinking) and ``None`` when
    *effort* is unset.
    """
    if effort is None:
        return None
    try:
        tier = max(1, min(10, int(effort)))
    except (TypeError, ValueError):
        return None
    raw = _EFFORT_REASONING_BUDGETS[-1][1]
    for upper, budget in _EFFORT_REASONING_BUDGETS:
        if tier <= upper:
            raw = budget
            break
    if raw <= 0:
        return 0
    headroom = max(0, int(max_tokens) - _REASONING_OUTPUT_RESERVE)
    return min(raw, headroom)


def _resolve_reasoning_budget(
    base_url: str,
    reasoning_budget: int | None,
    *,
    effort: int | None = None,
    max_tokens: int = _DEFAULT_MAX_TOKENS,
    profile: ModelFamilyProfile | None = None,
) -> int | None:
    """Optional thinking-token cap for local/LAN OpenAI-compatible servers.

    Forwarded ONLY to local/LAN endpoints (``awzeal``, ``llama-server``) so
    public cloud APIs (OpenAI, DeepSeek API, OpenRouter, Groq) never reject an
    unknown ``reasoning_budget`` field. Precedence:
    1. Explicit *reasoning_budget* kwarg (>= 0)
    2. ``ADK_LLM_REASONING_BUDGET`` env var (>= 0)
    3. Scaled from *effort* (1..10) when ``profile`` supports ``reasoning_budget``
       (always reserving >= 2048 tokens below *max_tokens*)
    """
    if not _is_local_endpoint(base_url):
        return None
    if reasoning_budget is not None:
        val = int(reasoning_budget)
        return val if val >= 0 else None
    raw = os.environ.get("ADK_LLM_REASONING_BUDGET", "").strip()
    if raw:
        try:
            val = int(raw)
        except ValueError:
            logger.warning("ADK_LLM_REASONING_BUDGET=%r is not an integer; ignoring", raw)
        else:
            if val >= 0:
                return val
            logger.warning("ADK_LLM_REASONING_BUDGET=%r must be >= 0; ignoring", raw)
    if effort is not None:
        if profile is not None and not profile.supports_reasoning_budget:
            return None
        return _effort_to_reasoning_budget(effort, max_tokens)
    return None

_PRIORITY_TO_CALLER: dict[str, str] = {
    "critical": "0",
    "interactive": "0",
    "high": "0",
    "user": "0",
    "normal": "1",
    "default": "1",
    "background": "2",
    "batch": "2",
    "agent": "2",
    "low": "2",
}
_PRIORITY_DISABLED = frozenset({"none", "off", "disabled", "false", "0"})


def _resolve_max_tokens(max_tokens: int | None, tools: list[dict] | None) -> int:
    """Resolve completion token budget for an OpenAI-compatible request.

    Explicit *max_tokens* always wins. Otherwise ``ADK_LLM_MAX_TOKENS`` (if
    positive), else ``8192`` when *tools* are offered (so reasoning models like
    DeepSeek V4 Flash / Bonsai 2.5 27B don't exhaust 4096 tokens inside
    ``<think>`` and truncate ``write_file`` JSON arguments), else ``4096``.
    """
    if max_tokens is not None:
        return int(max_tokens)
    raw = os.environ.get("ADK_LLM_MAX_TOKENS", "").strip()
    if raw:
        try:
            val = int(raw)
        except ValueError:
            logger.warning("ADK_LLM_MAX_TOKENS=%r is not an integer; using default", raw)
        else:
            if val > 0:
                return val
            logger.warning("ADK_LLM_MAX_TOKENS=%r must be positive; using default", raw)
    return _DEFAULT_TOOL_MAX_TOKENS if tools else _DEFAULT_MAX_TOKENS


def _resolve_priority(base_url: str, override: str | None = None) -> str | None:
    """Normalized local-lane priority label, or None for public cloud APIs / opt-out.

    Only local/LAN endpoints receive priority headers so cloud providers
    (OpenAI, DeepSeek API, OpenRouter, Groq, Together, Gateway) never see
    unexpected custom headers. On local endpoints (e.g. ``awzeal :8098``,
    MicroScheduler ``:8150``, Spark ``:8124``), defaults to ``"interactive"``
    unless overridden via *override* or ``ADK_LLM_PRIORITY``.
    """
    if not _is_local_endpoint(base_url):
        return None
    if override is not None:
        val = str(override).strip().lower()
        if not val or val in _PRIORITY_DISABLED:
            return None
        return val
    raw = os.environ.get("ADK_LLM_PRIORITY", "").strip().lower()
    if raw:
        if raw in _PRIORITY_DISABLED:
            return None
        return raw
    return "interactive"


def _priority_headers(base_url: str, override: str | None = None) -> dict[str, str]:
    """``X-Priority`` + ``X-Caller-Priority`` headers for local endpoints, else ``{}``."""
    prio = _resolve_priority(base_url, override)
    if not prio:
        return {}
    caller = _PRIORITY_TO_CALLER.get(prio, "1")
    return {
        "X-Priority": prio,
        "X-Caller-Priority": caller,
    }


def _raise_on_sse_error(chunk: dict, resp: "httpx.Response | None" = None) -> None:
    """Raise on HTTP-200 SSE error frames instead of returning an empty completion.

    OpenAI-compatible proxies (MicroScheduler ``:8150``, vLLM, OpenRouter) can
    open an HTTP 200 SSE stream and then emit ``{"error": {...}, "object": "error"}``
    or ``{"type": "error", "error": ...}`` without a ``choices`` key.
    """
    err = chunk.get("error")
    is_err = bool(err) or chunk.get("object") == "error" or chunk.get("type") == "error"
    if not is_err:
        return
    if isinstance(err, dict):
        msg = str(err.get("message") or err.get("error") or json.dumps(err))
    elif err:
        msg = str(err)
    else:
        msg = str(chunk.get("message") or json.dumps(chunk))
    overflow, req_tokens, lim_tokens = _overflow_from_body(msg)
    if overflow and resp is not None:
        raise ContextOverflowError(
            f"provider stream error: {msg}",
            request=resp.request,
            response=resp,
            requested_tokens=req_tokens,
            limit_tokens=lim_tokens,
        )
    raise RuntimeError(f"provider stream error: {msg}")


def _is_local_endpoint(base_url: str) -> bool:
    """True when *base_url* targets a local, loopback, or private-LAN server.

    Local reasoning models (DeepSeek V4 Flash, Bonsai 2.5 27B behind llama.cpp,
    vLLM, or MicroScheduler) routinely generate for >120 s on multi-file coding
    turns. Using SSE streaming accumulation on these endpoints keeps the socket
    alive as long as tokens keep arriving while still failing dead sockets
    promptly on connect or per-chunk idle timeout.
    """
    try:
        host = (urlparse(base_url or "").hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    if host in ("localhost", "0.0.0.0"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return bool(ip.is_loopback or ip.is_private or ip.is_link_local)
    except ValueError:
        pass
    if "." not in host:
        return True
    return host.endswith((".local", ".internal", ".lan", ".home.arpa"))


def _resolve_timeout(
    timeout: float | None,
    *,
    base_url: str = "",
    backend: str = "",
) -> float:
    """An explicit timeout wins; else ``ADK_LLM_TIMEOUT`` / ``AITHER_LLM_TIMEOUT``
    (seconds); else 300 s for local/loopback backends (so CPU models like
    AitherCore-8B / Bonsai-4B don't thrash at 120 s) or 120 s for remote cloud APIs.
    """
    backend_norm = (backend or "").strip().lower()
    is_local = bool(
        (base_url and _is_local_endpoint(base_url))
        or backend_norm in _LOCAL_TIMEOUT_BACKENDS
    )
    default_s = _LOCAL_DEFAULT_TIMEOUT_S if is_local else _DEFAULT_TIMEOUT_S
    if timeout is not None:
        return float(timeout)
    for env_name in ("ADK_LLM_TIMEOUT", "AITHER_LLM_TIMEOUT"):
        raw = os.environ.get(env_name, "").strip()
        if not raw:
            continue
        try:
            value = float(raw)
        except ValueError:
            logger.warning("%s=%r is not a number; using %.0f s",
                           env_name, raw, default_s)
        else:
            if value > 0:
                return value
            logger.warning("%s=%r must be positive; using %.0f s",
                           env_name, raw, default_s)
    return default_s


def _resolve_chunk_idle_timeout(timeout: float, override: float | None = None) -> float:
    """Per-chunk idle timeout (seconds) while consuming an SSE stream.

    Explicit *override* wins; else ``ADK_LLM_CHUNK_IDLE_TIMEOUT`` if positive;
    else *timeout*. Resets on every received SSE line so active generation never
    gets killed mid-thought while a stalled socket times out promptly.
    """
    if override is not None and float(override) > 0:
        return float(override)
    raw = os.environ.get("ADK_LLM_CHUNK_IDLE_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
        except ValueError:
            logger.warning("ADK_LLM_CHUNK_IDLE_TIMEOUT=%r is not a number; using %.0f s",
                           raw, timeout)
        else:
            if val > 0:
                return val
            logger.warning("ADK_LLM_CHUNK_IDLE_TIMEOUT=%r must be positive; using %.0f s",
                           raw, timeout)
    return float(timeout)


def _resolve_stream_chat(base_url: str, override: bool | None = None) -> bool:
    """Whether ``OpenAIProvider.chat()`` should accumulate an SSE stream."""
    if override is not None:
        return bool(override)
    raw = os.environ.get("ADK_OPENAI_STREAM_CHAT", "").strip().lower()
    if raw in ("1", "true", "yes", "on", "always"):
        return True
    if raw in ("0", "false", "no", "off", "never"):
        return False
    return _is_local_endpoint(base_url)


class _ToolCallDeltaAccumulator:
    """Reassemble OpenAI streaming ``delta.tool_calls`` fragments by index."""

    def __init__(self) -> None:
        self._calls: dict[int, dict] = {}
        self._last_index: int | None = None

    def feed(self, deltas: object) -> None:
        if not isinstance(deltas, list):
            return
        for item in deltas:
            if not isinstance(item, dict):
                continue
            raw_idx = item.get("index")
            if isinstance(raw_idx, int) and raw_idx >= 0:
                idx = raw_idx
            elif item.get("id"):
                idx = len(self._calls)
            elif self._last_index is not None:
                idx = self._last_index
            else:
                idx = 0
            self._last_index = idx
            entry = self._calls.get(idx)
            if entry is None:
                entry = {
                    "id": "",
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                }
                self._calls[idx] = entry
            if item.get("id"):
                entry["id"] = str(item["id"])
            if item.get("type"):
                entry["type"] = str(item["type"])
            fn = item.get("function")
            if isinstance(fn, dict):
                name_part = fn.get("name")
                args_part = fn.get("arguments")
                if isinstance(name_part, str) and name_part:
                    if not (entry["function"]["name"] == name_part
                            and (entry["function"]["arguments"] or args_part)):
                        entry["function"]["name"] += name_part
                if isinstance(args_part, str):
                    entry["function"]["arguments"] += args_part
                elif isinstance(args_part, dict) and not entry["function"]["arguments"]:
                    entry["function"]["arguments"] = json.dumps(args_part)

    def as_openai_list(self) -> list[dict]:
        return [self._calls[i] for i in sorted(self._calls)]

    def as_tool_calls(self) -> list[ToolCall]:
        out: list[ToolCall] = []
        for tc in self.as_openai_list():
            fn = tc.get("function", {})
            args = fn.get("arguments", "{}")
            if isinstance(args, str):
                raw = args.strip() or "{}"
                try:
                    args = json.loads(raw)
                except json.JSONDecodeError:
                    logger.warning(
                        "tool %s: arguments are not JSON: %r",
                        fn.get("name", ""), raw[:400],
                    )
                    args = {}
            out.append(ToolCall(
                id=tc.get("id", ""),
                name=fn.get("name", ""),
                arguments=args if isinstance(args, dict) else {},
            ))
        return out

    def clear(self) -> None:
        self._calls.clear()
        self._last_index = None

    def __bool__(self) -> bool:
        return bool(self._calls)


async def _iter_lines_with_idle_timeout(
    resp: "httpx.Response",
    idle_timeout: float,
) -> AsyncIterator[str]:
    """Yield response lines with a per-chunk idle timeout.

    Raises ``httpx.ReadTimeout`` if no line arrives within *idle_timeout*
    seconds; resets on every received line so active generation never times out.
    """
    line_iter = resp.aiter_lines().__aiter__()
    while True:
        try:
            line = await asyncio.wait_for(line_iter.__anext__(), timeout=idle_timeout)
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError as exc:
            raise httpx.ReadTimeout(
                f"Stream chunk idle timeout after {idle_timeout:.1f}s",
                request=getattr(resp, "request", None),
            ) from exc
        yield line


async def _accumulate_sse_response(
    resp: "httpx.Response",
    default_model: str,
    idle_timeout: float,
) -> dict:
    """Consume an OpenAI-compatible (or AitherOS-typed) SSE stream and return a
    standard non-streaming chat-completion dict.

    If the server responded with ``application/json`` (ignoring ``stream: true``)
    or a plain JSON body with no SSE ``data:`` lines, returns the parsed JSON
    object directly.
    """
    ctype = (resp.headers.get("content-type") or "").lower()
    if "application/json" in ctype:
        await resp.aread()
        return resp.json()

    acc_model = default_model
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_acc = _ToolCallDeltaAccumulator()
    finish_reason: str | None = None
    usage: dict = {}
    timings: dict = {}
    saw_sse = False
    raw_lines: list[str] = []

    async for raw_line in _iter_lines_with_idle_timeout(resp, idle_timeout):
        line = raw_line.strip()
        if not line:
            continue
        if not saw_sse:
            raw_lines.append(line)
        if line.startswith(":") or line.startswith("event:") or line.startswith("id:") or line.startswith("retry:"):
            continue
        if not line.startswith("data:"):
            continue
        saw_sse = True
        data_str = line[5:].strip()
        if not data_str:
            continue
        if data_str == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            logger.debug("Skipping malformed SSE JSON chunk: %r", data_str[:200])
            continue
        if not isinstance(chunk, dict):
            continue
        _raise_on_sse_error(chunk, resp)
        if chunk.get("model"):
            acc_model = str(chunk["model"])
        if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
            usage = chunk["usage"]
        if isinstance(chunk.get("timings"), dict) and chunk["timings"]:
            timings = chunk["timings"]

        # AitherOS-typed SSE dialect (MicroScheduler /v1 facade, Genesis)
        if "choices" not in chunk and "type" in chunk:
            ev = chunk.get("type")
            if ev == "token":
                t = chunk.get("t") or chunk.get("text") or ""
                if t:
                    content_parts.append(str(t))
            elif ev in ("thinking", "reasoning"):
                r = chunk.get("t") or chunk.get("text") or chunk.get("content") or ""
                if r:
                    reasoning_parts.append(str(r))
            elif ev == "answer" and not content_parts:
                ans = chunk.get("answer") or ""
                if ans:
                    content_parts.append(str(ans))
            elif ev == "complete":
                break
            continue

        choices = chunk.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            continue
        choice = choices[0]
        if choice.get("finish_reason") is not None:
            finish_reason = str(choice["finish_reason"])
        delta = choice.get("delta") or {}
        if not isinstance(delta, dict):
            continue
        c_part = delta.get("content")
        if isinstance(c_part, str) and c_part:
            content_parts.append(c_part)
        r_part = delta.get("reasoning_content")
        if r_part is None:
            r_part = delta.get("reasoning")
        if isinstance(r_part, str) and r_part:
            reasoning_parts.append(r_part)
        if delta.get("tool_calls"):
            tool_acc.feed(delta["tool_calls"])

    # Plain JSON fallback if the server returned JSON without application/json header
    if not saw_sse and raw_lines:
        joined = "\n".join(raw_lines)
        try:
            parsed = json.loads(joined)
            if isinstance(parsed, dict) and "choices" in parsed:
                return parsed
        except json.JSONDecodeError:
            pass

    msg: dict = {
        "role": "assistant",
        "content": "".join(content_parts),
    }
    if reasoning_parts:
        msg["reasoning_content"] = "".join(reasoning_parts)
    if tool_acc:
        msg["tool_calls"] = tool_acc.as_openai_list()
        if finish_reason is None:
            finish_reason = "tool_calls"

    out = {
        "model": acc_model,
        "choices": [{
            "index": 0,
            "message": msg,
            "finish_reason": finish_reason or "stop",
        }],
        "usage": usage,
    }
    if timings:
        out["timings"] = timings
    return out


class OpenAIProvider(LLMProvider):
    """OpenAI-compatible API client. Works with any endpoint that speaks the OpenAI format."""

    #: LLMRouter forwards ``effort=`` (1..10) to providers that declare this;
    #: on local/LAN endpoints it scales ``reasoning_budget`` (never sent to
    #: public cloud APIs).
    accepts_effort = True

    def __init__(
        self,
        base_url: str = "https://api.openai.com/v1",
        api_key: str = "",
        default_model: str | None = None,
        timeout: float | None = None,
        ctk_by_model: dict[str, dict] | None = None,
        verify: "bool | str | None" = None,
        stream_chat: bool | None = None,
        chunk_idle_timeout: float | None = None,
        priority: str | None = None,
        backend: str = "",
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._backend = (backend or "").strip().lower()
        if default_model is None:
            self.default_model = (
                "gpt-4o-mini" if "api.openai.com" in self.base_url.lower() else "default"
            )
        else:
            self.default_model = default_model
        self._timeout = _resolve_timeout(
            timeout, base_url=self.base_url, backend=self._backend
        )
        self._deadline_monotonic: float | None = None
        self._stream_chat = stream_chat
        self._chunk_idle_timeout_override = chunk_idle_timeout
        self._priority = priority
        # TLS verify= for the httpx client. None -> httpx default (system trust),
        # correct for public providers (openai.com/together/groq). For a self-hosted
        # endpoint served over https with the internal AitherNet CA (e.g. Genesis on
        # :8001), the caller passes tls_verify() so the internal cert is trusted.
        # Harmless on plain-http localhost endpoints (httpx ignores verify for http).
        self._verify = verify
        # Per-model chat_template_kwargs: keys are case-insensitive substrings of
        # a model id (e.g. "qwen" -> {"enable_thinking": False}). Resolved per
        # call so a qwen reasoning model and a gemma vision model on the SAME
        # provider (the gateway serves both) get different template args, instead
        # of one global ADK_CHAT_TEMPLATE_KWARGS env applied to every request.
        self._ctk_by_model = {k.lower(): v for k, v in (ctk_by_model or {}).items()}

    def _should_stream_chat(self) -> bool:
        """True when ``chat()`` should use SSE streaming accumulation.

        Honors direct instance overrides of ``_post_with_retry`` (used by unit
        tests that inject fake non-streaming responses).
        """
        if "_post_with_retry" in self.__dict__:
            return False
        return _resolve_stream_chat(self.base_url, self._stream_chat)

    def _chunk_idle_timeout(self) -> float:
        return _resolve_chunk_idle_timeout(self._timeout, self._chunk_idle_timeout_override)

    def _resolve_ctk(self, model: str | None) -> dict | None:
        """chat_template_kwargs for this model: the per-model map wins, else the
        global ADK_CHAT_TEMPLATE_KWARGS env (back-compat)."""
        if self._ctk_by_model and model:
            ml = model.lower()
            for key, ctk in self._ctk_by_model.items():
                if key in ml:
                    return ctk
        return _chat_template_kwargs()

    def _headers(self) -> dict[str, str]:
        h: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
            # Aitherium identity keys (aither_...) also send X-API-Key, matching
            # the gateway/MCP auth contract (adk/mcp.py MCPAuth.headers). Tenant
            # scoping is enforced server-side from the key (HMAC), not a client
            # header. Non-aither keys (openai/deepseek) are unaffected.
            if self.api_key.startswith("aither_"):
                h["X-API-Key"] = self.api_key
        h.update(_priority_headers(self.base_url, self._priority))
        return h

    def _apply_call_priority(self, client: httpx.AsyncClient, priority_override: str | None) -> None:
        if priority_override is None:
            return
        client.headers.pop("X-Priority", None)
        client.headers.pop("X-Caller-Priority", None)
        client.headers.update(_priority_headers(self.base_url, priority_override))

    def _merge_scheduler_priority(self, md: dict | None, priority_override: str | None) -> dict | None:
        url = (self.base_url or "").lower()
        if ":8150" not in url and "microscheduler" not in url:
            return md
        prio = _resolve_priority(
            self.base_url,
            priority_override if priority_override is not None else self._priority,
        )
        if not prio:
            return md
        if md is not None and "priority" in md:
            return md
        sched_prio = "user" if _PRIORITY_TO_CALLER.get(prio, "1") == "0" else (
            "agent" if _PRIORITY_TO_CALLER.get(prio, "1") == "2" else prio
        )
        out = dict(md) if md else {}
        out["priority"] = sched_prio
        return out

    def _remaining_deadline(self) -> float | None:
        dl = getattr(self, "_deadline_monotonic", None)
        if dl is None:
            return None
        return max(0.0, float(dl) - time.monotonic())

    def _client(self) -> httpx.AsyncClient:
        t = self._timeout
        rem_dl = self._remaining_deadline()
        if rem_dl is not None:
            t = max(0.2, min(t, rem_dl))
        timeout_cfg = httpx.Timeout(
            connect=min(_CONNECT_TIMEOUT_CAP_S, t),
            read=t,
            write=min(_WRITE_TIMEOUT_CAP_S, t),
            pool=min(_POOL_TIMEOUT_CAP_S, t),
        )
        kw: dict = {"timeout": timeout_cfg, "headers": self._headers()}
        kw["verify"] = ssl_context(True if self._verify is None else self._verify)
        return httpx.AsyncClient(**kw)

    def capabilities(self) -> ProviderCapabilities:
        # OpenAI/DeepSeek/Together cache stable prefixes automatically (no request
        # flag); local OpenAI-compatible engines (vLLM/LM Studio) just report 0.
        # Batch API is supported (cloud providers); local engines gracefully fall back.
        return ProviderCapabilities(prompt_cache="automatic", batch=True)

    def _build_chat_payload(
        self,
        messages: list[Message],
        *,
        model: str,
        temperature: float | None,
        max_tokens: int | None,
        tools: list[dict] | None,
        tool_choice: str | dict | None,
        top_p: float | None,
        repetition_penalty: float | None,
        presence_penalty: float | None,
        reasoning_budget: int | None,
        call_priority: str | None,
        call_effort: int | None,
        top_k: int | None,
        min_p: float | None,
        reasoning_effort: str | None,
        metadata: object,
        stream: bool = False,
        chat_template_kwargs: dict | None = None,
    ) -> dict:
        is_local = _is_local_endpoint(self.base_url)
        profile = resolve_model_family_profile(model) if is_local else None
        resolved_max_tokens = _resolve_max_tokens(max_tokens, tools)
        resolved_temp = _resolve_temperature(temperature, profile=profile)
        resolved_presence = _resolve_presence_penalty(presence_penalty, profile=profile)
        resolved_top_p = _resolve_top_p(top_p, profile=profile)
        resolved_top_k = _resolve_top_k(top_k, profile=profile) if is_local else (
            int(top_k) if top_k is not None else None
        )
        resolved_min_p = _resolve_min_p(min_p, profile=profile) if is_local else (
            float(min_p) if min_p is not None else None
        )
        resolved_rb = _resolve_reasoning_budget(
            self.base_url,
            reasoning_budget,
            effort=call_effort,
            max_tokens=resolved_max_tokens,
            profile=profile,
        )
        effort_tier: int | None = None
        if call_effort is not None:
            try:
                effort_tier = max(1, min(10, int(call_effort)))
            except (TypeError, ValueError):
                effort_tier = None

        payload: dict = {
            "model": model,
            "messages": _demote_nonleading_system(messages_to_dicts(messages)),
            "temperature": resolved_temp,
            "max_tokens": resolved_max_tokens,
        }
        if stream:
            payload["stream"] = True
        if tools:
            payload["tools"] = tools
        if tool_choice is not None and tools:
            payload["tool_choice"] = tool_choice
            _apply_forced_tool_thinking(payload, self.base_url)
        if resolved_top_p is not None:
            payload["top_p"] = resolved_top_p
        if resolved_top_k is not None:
            payload["top_k"] = resolved_top_k
        if resolved_min_p is not None:
            payload["min_p"] = resolved_min_p
        if repetition_penalty is not None:
            # OpenAI uses frequency_penalty; vLLM accepts repetition_penalty
            payload["frequency_penalty"] = repetition_penalty - 1.0  # normalize: 1.3 -> 0.3
        if resolved_presence is not None:
            payload["presence_penalty"] = resolved_presence
        if resolved_rb is not None:
            payload["reasoning_budget"] = resolved_rb
            if resolved_rb > 0:
                payload["reasoning_budget_tokens"] = resolved_rb

        if reasoning_effort is not None:
            payload["reasoning_effort"] = str(reasoning_effort)
        elif (
            is_local
            and profile is not None
            and profile.reasoning_effort_high_tiers
            and effort_tier is not None
            and effort_tier >= 7
        ):
            payload["reasoning_effort"] = "high" if effort_tier >= 9 else "medium"

        _ctk = self._resolve_ctk(model)
        _has_env_ctk = bool(os.getenv("ADK_CHAT_TEMPLATE_KWARGS", "").strip())
        # If caller/effort requested bounded thinking (> 0) and no explicit env
        # ADK_CHAT_TEMPLATE_KWARGS override is set, don't let static
        # _DEFAULT_CTK_BY_MODEL={"enable_thinking": False} contradict it.
        # Conversely, L1-L2 (or reasoning_budget=0) disables thinking cleanly on
        # local endpoints even for families (DeepSeek/Inkling) that don't take
        # top-level reasoning_budget.
        low_effort_no_think = (
            is_local
            and effort_tier is not None
            and effort_tier <= 2
            and (profile is None or profile.disable_thinking_on_low_effort)
        )
        # AitherZeal-35B routes tool decisions inside <think>: never disable thinking on
        # tool-equipped turns; keep reasoning bounded (default 160 tokens on L1-L2/unset)
        # so personal-agent turns stay both accurate (~100% vs ~50%) and fast (~1-2s).
        is_zeal_tool_turn = (
            profile is not None
            and profile.family == "aitherzeal"
            and bool(tools)
            and reasoning_budget != 0
        )
        if is_zeal_tool_turn and (resolved_rb is None or resolved_rb == 0):
            resolved_rb = 160
            payload["reasoning_budget"] = resolved_rb
            payload["reasoning_budget_tokens"] = resolved_rb
        if not _has_env_ctk:
            if resolved_rb == 0 or low_effort_no_think:
                _ctk = {**(_ctk or {}), "enable_thinking": False}
            elif is_zeal_tool_turn:
                _ctk = {**(_ctk or {}), "enable_thinking": True}
            elif _ctk and (
                (resolved_rb is not None and resolved_rb > 0)
                or (is_local and effort_tier is not None and effort_tier >= 3)
            ):
                if _ctk.get("enable_thinking") is False:
                    _ctk = {k: v for k, v in _ctk.items() if k != "enable_thinking"}
        if isinstance(chat_template_kwargs, dict) and chat_template_kwargs:
            _ctk = {**(_ctk or {}), **chat_template_kwargs}
        if _ctk:
            payload["chat_template_kwargs"] = _ctk
        _md = self._merge_scheduler_priority(
            _scheduler_metadata(self.base_url, metadata),
            call_priority,
        )
        if _md:
            payload["metadata"] = _md
        return payload

    async def _apply_awzeal_lora(
        self,
        client: Any,
        payload: dict,
        *,
        lora: Any = None,
        metadata: dict | None = None,
    ) -> list[dict] | None:
        """Fail-soft per-slot ``awzeal-d --lora`` routing.

        Resolves explicit ``lora`` / ``self._default_lora`` / ``metadata`` against
        ``GET {root}/lora-adapters`` via ``lib.inference.awzeal_lora_router`` (with
        a lightweight built-in fallback when ``AitherOS/lib`` is not on ``sys.path``).
        Never raises and omits ``payload["lora"]`` whenever the backend does not
        advertise the requested adapter.
        """
        req_lora = lora if lora is not None else getattr(self, "_default_lora", None)
        md = dict(metadata or {}) if isinstance(metadata, dict) else {}
        if req_lora is not None:
            md["lora"] = req_lora
        if not any(k in md for k in ("lora", "lora_adapters", "lora_adapter", "lora_role", "lora_auto")):
            return None
        if not _is_local_endpoint(self.base_url):
            return None

        # Always propagate lora_adapter in metadata for MicroScheduler (:8150) routing too.
        if isinstance(req_lora, str) and req_lora.strip():
            p_md = dict(payload.get("metadata") or {}) if isinstance(payload.get("metadata"), dict) else {}
            p_md.setdefault("lora_adapter", req_lora.strip())
            payload["metadata"] = p_md

        # Root URL for awzeal-d `/lora-adapters` (strip trailing `/v1`).
        root = str(self.base_url or "").rstrip("/")
        if root.endswith("/v1"):
            root = root[:-3]

        try:
            from lib.inference.awzeal_lora_router import apply_awzeal_lora_to_payload

            return await apply_awzeal_lora_to_payload(
                payload,
                md,
                "awzeal_local",
                root,
                http_client=client,
            )
        except ImportError:
            pass
        except Exception as exc:  # noqa: BLE001 - strict fail-soft
            logger.debug("[awzeal-lora] router skipped: %s", type(exc).__name__)
            return None

        # Standalone awdk fallback (when AitherOS/lib is not on sys.path): TTL-cached
        # GET {root}/lora-adapters + stem/alias matching.
        try:
            cache = getattr(self, "_lora_adapters_cache", None)
            now = _timer()
            if cache is None or (now - cache[0]) > 30.0:
                resp = await client.get(f"{root}/lora-adapters", timeout=1.5)
                rows = resp.json() if getattr(resp, "status_code", 0) == 200 else []
                adapters = [r for r in rows if isinstance(r, dict) and "id" in r] if isinstance(rows, list) else []
                self._lora_adapters_cache = (now, adapters)
            else:
                adapters = cache[1]
            if not adapters:
                return None

            specs: list[tuple[Any, float]] = []
            if isinstance(req_lora, list):
                for item in req_lora:
                    if isinstance(item, dict):
                        t = item.get("id") if item.get("id") is not None else (item.get("name") or item.get("adapter") or item.get("path"))
                        if t is not None:
                            specs.append((t, float(item.get("scale", 1.0))))
                    elif isinstance(item, (int, str)) and not isinstance(item, bool):
                        specs.append((item, 1.0))
            elif isinstance(req_lora, str) and req_lora.strip():
                specs.append((req_lora.strip(), 1.0))
            elif isinstance(md.get("lora_adapter"), str) and md["lora_adapter"].strip():
                specs.append((md["lora_adapter"].strip(), 1.0))

            resolved: list[dict] = []
            for target, scale in specs:
                if isinstance(target, int) and not isinstance(target, bool):
                    if any(r.get("id") == target for r in adapters):
                        resolved.append({"id": int(target), "scale": float(scale)})
                    continue
                wanted = str(target).strip().lower().replace("_", "-")
                if wanted.endswith(".gguf"):
                    wanted = wanted[:-5]
                matched_id = None
                for r in adapters:
                    rpath = str(r.get("path") or "").rsplit("/", 1)[-1].lower().replace("_", "-")
                    if rpath.endswith(".gguf"):
                        rpath = rpath[:-5]
                    rname = str(r.get("name") or "").lower().replace("_", "-")
                    if wanted == rpath or wanted == rname or (wanted and (wanted in rpath or wanted in rname)):
                        matched_id = int(r["id"])
                        break
                if matched_id is not None:
                    resolved.append({"id": matched_id, "scale": float(scale)})
            if resolved:
                payload["lora"] = resolved
                return resolved
        except Exception as exc:  # noqa: BLE001 - strict fail-soft
            logger.debug("[awzeal-lora] fallback discovery skipped: %s", type(exc).__name__)
        return None

    async def chat(
        self,
        messages: list[Message],
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | dict | None = None,
        top_p: float | None = None,
        repetition_penalty: float | None = None,
        cache: bool = False,
        presence_penalty: float | None = None,
        reasoning_budget: int | None = None,
        **kwargs,
    ) -> LLMResponse:
        # `cache` is a no-op on the request for this family (prompt caching is
        # automatic server-side); we still surface cache reads in the response.
        model = model or self.default_model
        call_priority = kwargs.pop("priority", None)
        call_effort = kwargs.pop("effort", None)
        call_top_k = kwargs.pop("top_k", None)
        call_min_p = kwargs.pop("min_p", None)
        call_reasoning_effort = kwargs.pop("reasoning_effort", None)
        call_lora = kwargs.pop("lora", None)
        call_ctk = kwargs.pop("chat_template_kwargs", None)
        payload = self._build_chat_payload(
            messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            tool_choice=tool_choice,
            top_p=top_p,
            repetition_penalty=repetition_penalty,
            presence_penalty=presence_penalty,
            reasoning_budget=reasoning_budget,
            call_priority=call_priority,
            call_effort=call_effort,
            top_k=call_top_k,
            min_p=call_min_p,
            reasoning_effort=call_reasoning_effort,
            metadata=kwargs.get("metadata"),
            stream=False,
            chat_template_kwargs=call_ctk if isinstance(call_ctk, dict) else None,
        )

        start = _timer()
        async with self._client() as client:
            self._apply_call_priority(client, call_priority)
            await self._apply_awzeal_lora(
                client,
                payload,
                lora=call_lora,
                metadata=kwargs.get("metadata"),
            )
            if self._should_stream_chat():
                stream_payload = {
                    **payload,
                    "stream": True,
                    "stream_options": {"include_usage": True},
                }
                data = await self._post_stream_with_retry(
                    client, f"{self.base_url}/chat/completions", stream_payload, model
                )
            else:
                resp = await self._post_with_retry(
                    client, f"{self.base_url}/chat/completions", payload
                )
                data = resp.json()

        latency = _timer() - start
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message", {})
        usage = data.get("usage", {})

        tool_calls = []
        for tc in msg.get("tool_calls", []):
            fn = tc.get("function", {})
            args = fn.get("arguments", "{}")
            if isinstance(args, str):
                raw_args = args.strip() or "{}"
                try:
                    args = json.loads(raw_args)
                except json.JSONDecodeError:
                    logger.warning("tool %s: arguments are not JSON: %r",
                                   fn.get("name", ""), raw_args[:400])
                    args = {}
            tool_calls.append(ToolCall(
                id=tc.get("id", ""),
                name=fn.get("name", ""),
                arguments=args,
            ))

        reasoning = (msg.get("reasoning_content") or msg.get("reasoning") or "") or ""
        if tool_calls:
            # A tool round: content is legitimately empty and the reasoning must
            # travel back on the assistant turn as reasoning_content (DeepSeek
            # v4-pro refuses the next round without it, 2026-09-21). Promoting it
            # into content here would send it back in the wrong field.
            content = msg.get("content") or ""
        else:
            content = _content_or_reasoning(msg)

        # Hermes XML fallback: if model emitted <tool_call> tags in content
        # but no structured tool_calls, parse them from text (a closing tag
        # alone counts: small models lose the opener, see base.py)
        if not tool_calls and has_text_tool_call(content):
            from .base import extract_tool_calls_from_text
            fallback_calls, content = extract_tool_calls_from_text(content)
            if fallback_calls:
                tool_calls = fallback_calls
        # A small model that writes the call as the WHOLE reply, bare JSON, no tags
        # (Bonsai-1.7B, base.whole_reply_tool_call): a call, not text for the user.
        if not tool_calls and tools and content:
            from .base import offered_tool_names, whole_reply_tool_call
            whole = whole_reply_tool_call(content, offered_tool_names(tools))
            if whole is not None:
                tool_calls, content = [whole], ""

        cache_read = _read_cached_tokens(usage, data.get("timings") if isinstance(data, dict) else None)
        self.last_cache_read_tokens = cache_read
        return LLMResponse(
            content=content,
            model=data.get("model", model),
            tokens_used=usage.get("total_tokens", 0),
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            latency_ms=latency,
            tool_calls=tool_calls,
            cache_status="hit" if cache_read else "",
            cache_read_tokens=cache_read,
            finish_reason=choice.get("finish_reason", "stop"),
            reasoning=reasoning,
        )

    async def chat_stream(
        self,
        messages: list[Message],
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | dict | None = None,
        top_p: float | None = None,
        repetition_penalty: float | None = None,
        presence_penalty: float | None = None,
        reasoning_budget: int | None = None,
        **kwargs,
    ) -> AsyncIterator[StreamChunk]:
        model = model or self.default_model
        call_priority = kwargs.pop("priority", None)
        call_effort = kwargs.pop("effort", None)
        call_top_k = kwargs.pop("top_k", None)
        call_min_p = kwargs.pop("min_p", None)
        call_reasoning_effort = kwargs.pop("reasoning_effort", None)
        payload = self._build_chat_payload(
            messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            tool_choice=tool_choice,
            top_p=top_p,
            repetition_penalty=repetition_penalty,
            presence_penalty=presence_penalty,
            reasoning_budget=reasoning_budget,
            call_priority=call_priority,
            call_effort=call_effort,
            top_k=call_top_k,
            min_p=call_min_p,
            reasoning_effort=call_reasoning_effort,
            metadata=kwargs.get("metadata"),
            stream=True,
        )

        idle_timeout = self._chunk_idle_timeout()
        async with self._client() as client:
            self._apply_call_priority(client, call_priority)
            async with client.stream(
                "POST", f"{self.base_url}/chat/completions", json=payload
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()  # body isn't loaded in stream mode until read
                    _ensure_ok(resp)
                # Streaming counterpart of _content_or_reasoning: a thinking model
                # can emit only reasoning deltas and never a single content token,
                # which streams as a perfectly successful EMPTY answer. Buffer the
                # reasoning and flush it as content iff the stream ends having
                # produced no content and no tool calls at all.
                saw_content = False
                saw_tool_calls = False
                reasoning_buf: list[str] = []
                tool_acc = _ToolCallDeltaAccumulator()
                last_finish_reason = ""
                emitted_done = False
                stream_usage: dict = {}
                stream_timings: dict = {}
                async for line in _iter_lines_with_idle_timeout(resp, idle_timeout):
                    line = line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str:
                        continue
                    if data_str == "[DONE]":
                        if not saw_content and not saw_tool_calls and reasoning_buf:
                            yield StreamChunk(
                                content="".join(reasoning_buf), model=model
                            )
                            reasoning_buf.clear()
                        pending_calls = tool_acc.as_tool_calls() if tool_acc else []
                        tool_acc.clear()
                        _cache_read = _read_cached_tokens(stream_usage, stream_timings)
                        self.last_cache_read_tokens = _cache_read
                        _done_chunk = StreamChunk(
                            done=True,
                            model=model,
                            tool_calls=pending_calls,
                            finish_reason=last_finish_reason or ("tool_calls" if pending_calls else ""),
                        )
                        _done_chunk.cache_read_tokens = _cache_read  # type: ignore[attr-defined]
                        yield _done_chunk
                        emitted_done = True
                        return
                    data = json.loads(data_str)
                    if isinstance(data, dict):
                        _raise_on_sse_error(data, resp)
                        if isinstance(data.get("usage"), dict) and data["usage"]:
                            stream_usage = data["usage"]
                        if isinstance(data.get("timings"), dict) and data["timings"]:
                            stream_timings = data["timings"]
                    # Some AitherOS backends (MicroScheduler's /v1 facade, Genesis)
                    # answer stream=true with AitherOS-typed SSE events
                    # ({"type": "token", "t": ...}) instead of OpenAI chunks
                    # ({"choices": [{"delta": ...}]}). Parsing only the OpenAI
                    # shape turns such a stream into a perfectly silent EMPTY
                    # answer — zero chunks, no error, every probe green. Accept
                    # both dialects; "thinking"/other typed events are skipped.
                    if "choices" not in data and "type" in data:
                        ev = data.get("type")
                        if ev == "token":
                            t = data.get("t") or data.get("text") or ""
                            if t:
                                saw_content = True
                                yield StreamChunk(content=t, model=data.get("model", model))
                        elif ev == "answer" and not saw_content:
                            ans = data.get("answer") or ""
                            if ans:
                                saw_content = True
                                yield StreamChunk(content=ans, model=data.get("model", model))
                        elif ev == "complete":
                            if isinstance(data.get("usage"), dict) and data["usage"]:
                                stream_usage = data["usage"]
                            if isinstance(data.get("timings"), dict) and data["timings"]:
                                stream_timings = data["timings"]
                            _cache_read = _read_cached_tokens(stream_usage, stream_timings)
                            self.last_cache_read_tokens = _cache_read
                            _done_chunk = StreamChunk(done=True, model=data.get("model", model))
                            _done_chunk.cache_read_tokens = _cache_read  # type: ignore[attr-defined]
                            yield _done_chunk
                            emitted_done = True
                            return
                        continue
                    choices = data.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    delta = choice.get("delta") or {}
                    if delta.get("tool_calls"):
                        saw_tool_calls = True
                        tool_acc.feed(delta["tool_calls"])
                    chunk_content = delta.get("content", "") or ""
                    if chunk_content:
                        saw_content = True
                    else:
                        _r = delta.get("reasoning_content") or delta.get("reasoning") or ""
                        if _r:
                            reasoning_buf.append(_r)
                    _fr = choice.get("finish_reason")
                    _finished = _fr is not None
                    if _finished:
                        last_finish_reason = str(_fr)
                    # Flush the rescue BEFORE the terminal chunk so consumers that
                    # stop reading at done=True still receive the text.
                    if _finished and not saw_content and not saw_tool_calls and reasoning_buf:
                        yield StreamChunk(
                            content="".join(reasoning_buf),
                            model=data.get("model", model),
                        )
                        reasoning_buf.clear()
                    emitted_calls: list[ToolCall] = []
                    if _finished and tool_acc:
                        emitted_calls = tool_acc.as_tool_calls()
                        tool_acc.clear()
                        reasoning_buf.clear()
                    if _finished:
                        emitted_done = True
                    _chunk = StreamChunk(
                        content=chunk_content,
                        done=_finished,
                        model=data.get("model", model),
                        tool_calls=emitted_calls,
                        finish_reason=str(_fr) if _finished else "",
                    )
                    if _finished:
                        _cache_read = _read_cached_tokens(stream_usage, stream_timings)
                        self.last_cache_read_tokens = _cache_read
                        _chunk.cache_read_tokens = _cache_read  # type: ignore[attr-defined]
                    yield _chunk
                if not emitted_done:
                    if not saw_content and not saw_tool_calls and reasoning_buf:
                        yield StreamChunk(content="".join(reasoning_buf), model=model)
                    pending_calls = tool_acc.as_tool_calls() if tool_acc else []
                    _cache_read = _read_cached_tokens(stream_usage, stream_timings)
                    self.last_cache_read_tokens = _cache_read
                    _done_chunk = StreamChunk(
                        done=True,
                        model=model,
                        tool_calls=pending_calls,
                        finish_reason=last_finish_reason or ("tool_calls" if pending_calls else "stop"),
                    )
                    _done_chunk.cache_read_tokens = _cache_read  # type: ignore[attr-defined]
                    yield _done_chunk

    async def _post_stream_with_retry(
        self, client: httpx.AsyncClient, url: str, payload: dict, default_model: str
    ) -> dict:
        """Streaming POST with retry on transient errors and per-chunk idle timeout."""
        resp = None
        max_retries, floor = _retry_budget()
        idle_timeout = self._chunk_idle_timeout()
        req_payload = dict(payload)
        stripped_optional: set[str] = set()
        optional_fields = (
            "stream_options",
            "reasoning_budget",
            "reasoning_budget_tokens",
            "reasoning_effort",
            "top_k",
            "min_p",
        )
        attempt = 1
        while attempt <= max_retries:
            try:
                async with client.stream("POST", url, json=req_payload) as resp:
                    if resp.status_code < 400:
                        return await _accumulate_sse_response(
                            resp, default_model, idle_timeout
                        )
                    await resp.aread()
                    # Some older OpenAI-compatible servers reject optional local
                    # extension fields with 400; strip once and retry immediately
                    # without consuming a retry slot.
                    err_low = _body_of(resp).lower()
                    if resp.status_code == 400:
                        stripped_any = False
                        for field_name in optional_fields:
                            if (
                                field_name not in stripped_optional
                                and field_name in req_payload
                                and field_name in err_low
                            ):
                                stripped_optional.add(field_name)
                                req_payload.pop(field_name, None)
                                stripped_any = True
                        if stripped_any:
                            continue
            except httpx.TransportError as exc:
                if attempt == max_retries:
                    if isinstance(exc, httpx.ConnectError):
                        raise LLMBackendUnreachable(
                            url, request=getattr(exc, "_request", None)) from exc
                    raise
                wait = min(max(floor, min(2 ** attempt, 30)), 120)
                rem_dl = self._remaining_deadline()
                if rem_dl is not None:
                    if rem_dl <= 0.1 or (isinstance(exc, httpx.ConnectError) and rem_dl < 1.5):
                        if isinstance(exc, httpx.ConnectError):
                            raise LLMBackendUnreachable(
                                url, request=getattr(exc, "_request", None)) from exc
                        raise
                    wait = min(wait, max(0.0, rem_dl - 0.25))
                logger.warning(
                    "Transient %s from %s — retrying in %ds (%d/%d)...",
                    type(exc).__name__, url, wait, attempt, max_retries,
                )
                await asyncio.sleep(wait)
                attempt += 1
                continue

            if resp.status_code not in _RETRYABLE_STATUS:
                dump_refusal(req_payload, resp)
                _ensure_ok(resp)
            if _overflow_from_body(_body_of(resp))[0]:
                _ensure_ok(resp)
            if attempt == max_retries:
                break
            retry_after = resp.headers.get("retry-after", "")
            try:
                wait = int(retry_after) if retry_after else max(floor, min(2 ** attempt, 30))
            except (ValueError, TypeError):
                wait = max(floor, min(2 ** attempt, 30))
            wait = min(wait, 120)
            rem_dl = self._remaining_deadline()
            if rem_dl is not None:
                if rem_dl <= 0.1:
                    break
                wait = min(wait, max(0.0, rem_dl - 0.25))
            logger.warning(
                "Transient %s from %s — retrying in %ds (%d/%d)...",
                resp.status_code, url, wait, attempt, max_retries,
            )
            await asyncio.sleep(wait)
            attempt += 1
        if resp is not None and resp.status_code >= 400:
            dump_refusal(req_payload, resp)
        _ensure_ok(resp)
        return {}

    async def _post_with_retry(
        self, client: httpx.AsyncClient, url: str, payload: dict
    ) -> httpx.Response:
        """POST with retry on transient errors (429 + 5xx). Honors Retry-After,
        else exponential backoff. Surfaces the provider body on the final failure.
        """
        resp = None
        max_retries, floor = _retry_budget()
        for attempt in range(1, max_retries + 1):
            try:
                resp = await client.post(url, json=payload)
            except httpx.TransportError as exc:
                # A refused/reset/timed-out connection is the SAME transient as a 502
                # (measured 2026-09-21: a scheduler restart mid-run answered
                # "All connection attempts failed" and, unretried, killed the instance).
                if attempt == max_retries:
                    if isinstance(exc, httpx.ConnectError):
                        # Refused on every attempt: name the endpoint and the remedy
                        # (measured 2026-11-12: a default run ended in a bare
                        # "httpx.ConnectError: All connection attempts failed").
                        raise LLMBackendUnreachable(
                            url, request=getattr(exc, "_request", None)) from exc
                    raise
                wait = min(max(floor, min(2 ** attempt, 30)), 120)
                rem_dl = self._remaining_deadline()
                if rem_dl is not None:
                    if rem_dl <= 0.1 or (isinstance(exc, httpx.ConnectError) and rem_dl < 1.5):
                        if isinstance(exc, httpx.ConnectError):
                            raise LLMBackendUnreachable(
                                url, request=getattr(exc, "_request", None)) from exc
                        raise
                    wait = min(wait, max(0.0, rem_dl - 0.25))
                logger.warning(
                    "Transient %s from %s — retrying in %ds (%d/%d)...",
                    type(exc).__name__, url, wait, attempt, max_retries,
                )
                await asyncio.sleep(wait)
                continue
            if resp.status_code not in _RETRYABLE_STATUS:
                if resp.status_code >= 400:
                    dump_refusal(payload, resp)
                _ensure_ok(resp)   # 2xx returns; non-retryable 4xx raises with body
                return resp
            if _overflow_from_body(_body_of(resp))[0]:
                _ensure_ok(resp)   # deterministic: a 5xx wrapping an overflow is not transient
                return resp
            if attempt == max_retries:
                break  # exhausted — fall through and raise with body
            retry_after = resp.headers.get("retry-after", "")
            try:
                wait = int(retry_after) if retry_after else max(floor, min(2 ** attempt, 30))
            except (ValueError, TypeError):
                wait = max(floor, min(2 ** attempt, 30))
            wait = min(wait, 120)  # cap at 2 minutes
            rem_dl = self._remaining_deadline()
            if rem_dl is not None:
                if rem_dl <= 0.1:
                    break
                wait = min(wait, max(0.0, rem_dl - 0.25))
            logger.warning(
                "Transient %s from %s — retrying in %ds (%d/%d)...",
                resp.status_code, url, wait, attempt, max_retries,
            )
            await asyncio.sleep(wait)
        if resp is not None and resp.status_code >= 400:
            dump_refusal(payload, resp)
        _ensure_ok(resp)   # all retries exhausted — raise with the provider's body
        return resp

    async def list_models(self) -> list[str]:
        async with self._client() as client:
            try:
                resp = await client.get(f"{self.base_url}/models")
                resp.raise_for_status()
                data = resp.json()
            except (httpx.HTTPStatusError, json.JSONDecodeError):
                return []
        return [m["id"] for m in data.get("data", [])]

    async def health_check(self) -> bool:
        """Fast connectivity check — uses a 5s timeout instead of the default 120s."""
        try:
            kw: dict = {"timeout": 5.0, "headers": self._headers()}
            kw["verify"] = ssl_context(True if self._verify is None else self._verify)
            async with httpx.AsyncClient(**kw) as client:
                resp = await client.get(f"{self.base_url}/models")
                return resp.status_code == 200
        except Exception:
            return False

    async def submit_batch(self, requests: list[BatchRequest]) -> str:
        """Submit a batch of requests to OpenAI /v1/batches API.

        Local OpenAI-compatible engines (vLLM, LM Studio) don't have /v1/batches
        endpoint — they raise NotImplementedError on 404, allowing batch_runner
        to fall back to concurrent chat().
        """
        # Build JSONL payload: one request per line
        lines = []
        for req in requests:
            request_obj = {
                "custom_id": req.custom_id,
                "method": "POST",
                "url": "/v1/chat/completions",
                "body": {
                    "model": req.model or self.default_model,
                    "messages": _demote_nonleading_system(messages_to_dicts(req.messages)),
                    "temperature": req.temperature,
                    "max_tokens": req.max_tokens,
                }
            }
            if req.tools:
                request_obj["body"]["tools"] = req.tools
            lines.append(json.dumps(request_obj))

        jsonl_content = "\n".join(lines)

        # Upload JSONL file
        async with self._client() as client:
            resp = await client.post(
                f"{self.base_url}/files",
                files={"file": ("batch.jsonl", jsonl_content, "application/json")},
            )
            _ensure_ok(resp)
            file_data = resp.json()
            file_id = file_data.get("id", "")

            # Create batch
            batch_payload = {
                "input_file_id": file_id,
                "endpoint": "/v1/chat/completions",
                "completion_window": "24h",
            }
            resp = await self._post_with_retry(
                client, f"{self.base_url}/batches", batch_payload
            )
            batch_data = resp.json()

        return batch_data.get("id", "")

    async def poll_batch(self, batch_id: str) -> str:
        """Poll status of a batch."""
        async with self._client() as client:
            resp = await client.get(
                f"{self.base_url}/batches/{batch_id}",
                headers=self._headers(),
            )
            if resp.status_code == 404:
                raise NotImplementedError("Batch endpoint not found (local engine?)")
            resp.raise_for_status()
            data = resp.json()
        return data.get("status", "unknown")

    async def fetch_batch_results(self, batch_id: str) -> list[LLMResponse]:
        """Fetch results of a completed batch."""
        async with self._client() as client:
            resp = await client.get(
                f"{self.base_url}/batches/{batch_id}",
                headers=self._headers(),
            )
            if resp.status_code == 404:
                raise NotImplementedError("Batch endpoint not found (local engine?)")
            resp.raise_for_status()
            batch_data = resp.json()

            output_file_id = batch_data.get("output_file_id")
            if not output_file_id:
                return []

            # Download output file
            resp = await client.get(
                f"{self.base_url}/files/{output_file_id}/content",
                headers=self._headers(),
            )
            resp.raise_for_status()

        # Parse JSONL results
        results: dict[str, LLMResponse] = {}
        for line in resp.text.strip().split("\n"):
            if not line.strip():
                continue
            item = json.loads(line)
            custom_id = item.get("custom_id", "")
            result = item.get("result", {})
            body = result.get("body", {})

            # Handle error responses
            if "error" in body:
                results[custom_id] = LLMResponse(
                    content="",
                    finish_reason="error",
                )
                continue

            choice = (body.get("choices", [{}]) or [{}])[0]
            msg = choice.get("message", {})
            usage = body.get("usage", {})

            tool_calls = []
            for tc in msg.get("tool_calls", []):
                fn = tc.get("function", {})
                args = fn.get("arguments", "{}")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {}
                tool_calls.append(ToolCall(
                    id=tc.get("id", ""),
                    name=fn.get("name", ""),
                    arguments=args,
                ))

            content = _content_or_reasoning(msg)
            cache_read = _read_cached_tokens(usage)
            resp_obj = LLMResponse(
                content=content,
                model=body.get("model", ""),
                tokens_used=usage.get("total_tokens", 0),
                prompt_tokens=usage.get("prompt_tokens", 0),
                completion_tokens=usage.get("completion_tokens", 0),
                tool_calls=tool_calls,
                cache_status="hit" if cache_read else "",
                cache_read_tokens=cache_read,
                finish_reason=choice.get("finish_reason", "stop"),
            )
            results[custom_id] = resp_obj

        # Return results in sorted order by custom_id
        return [results[cid] for cid in sorted(results.keys()) if cid in results]
