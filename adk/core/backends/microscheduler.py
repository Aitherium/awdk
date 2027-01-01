"""A synchronous ModelBackend over a fleet MicroScheduler (OpenAI-shaped ``/v1``).

Every LLM call in a fleet goes through its MicroScheduler, which queues and routes
to the served models. This backend is the reasoning loop's and the ARC eval's way
in:

* **synchronous** ``chat(messages, max_tokens=..., temperature=...)`` -- the call
  shape a blocking reasoning loop uses (it returns :class:`ChatReply`); the async
  ``generate`` / ``stream`` of :class:`adk.core.model.ModelBackend` wrap it;
* **https with the internal CA**: ``verify`` comes from :func:`adk._tls.tls_verify`
  (the installed AitherNet CA bundle, else the system store). Verification is
  never switched off here;
* **counts tokens**: ``calls``, ``prompt_tokens``, ``completion_tokens`` and
  ``llm_s`` accumulate across calls (from the response's ``usage``; a reply
  without usage is estimated at 4 characters per token and flagged);
* **fails loudly**: an unreachable scheduler, a 5xx or a reply with no choices
  raises :class:`SchedulerUnavailableError` (``backend_dead = True``), which the
  ARC suite turns into exit 2 rather than a scored zero;
* **labels a stand-in, never hides it**: when the scheduler answers from a
  different model than the one asked for (``aither_route.cross_model``), the
  reply comes back with ``model`` = who served, ``requested`` = who was asked and
  ``cross_model = True``; it is logged once per served model and counted in
  ``cross_model_replies``. Evals pass ``allow_cross_model=False`` explicitly and
  get :class:`CrossModelRouteError` instead (a row scored on a stand-in measures
  the wrong model).

Where it points: ``base_url=`` > ``$AITHER_MICROSCHEDULER_URL`` > the in-fleet
name when running inside a container > ``https://127.0.0.1:8150`` on a host.

Which model: ``model=`` > ``$ADK_SOLVE_MODEL`` > ``"auto"``. ``"auto"`` asks the
scheduler for its model list and takes the first of :data:`PREFERRED_MODELS` it
serves (the strongest local model first; paid cloud routes are never auto-picked).
The choice is recorded in ``self.model`` and ``self.model_source``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence, Union

from adk.core.model import Message, ModelResponse

logger = logging.getLogger("adk.backends.microscheduler")

__all__ = [
    "ChatReply",
    "MicroSchedulerBackend",
    "PREFERRED_MODELS",
    "CrossModelRouteError",
    "SchedulerUnavailableError",
    "default_scheduler_url",
]

HOST_URL = "https://127.0.0.1:8150"
FLEET_URL = "https://aitheros-microscheduler:8150"
URL_VAR = "AITHER_MICROSCHEDULER_URL"
MODEL_VAR = "ADK_SOLVE_MODEL"

#: ``"auto"`` takes the first of these the scheduler lists. Strongest first; all
#: are locally served (no per-token spend). Live verified fleet: AitherZeal-35B
#: (5090 / Spark / pool), Bonsai 2.5 27B on Spark, then legacy/fallback lanes.
PREFERRED_MODELS: tuple = (
    "aitherzeal-35b",
    "aitherzeal-35b-v3",
    "aither-awzeal-pool",
    "aitherzeal-35b-engineer-mixed",
    "bonsai2.5-27b",
    "bonsai2-27b",
    "gemma4-reasoning",
    "gemma4-12b",
)


class SchedulerUnavailableError(RuntimeError):
    """The scheduler cannot answer (down, 5xx, or an empty reply). Never a scored zero."""

    backend_dead = True

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class CrossModelRouteError(SchedulerUnavailableError):
    """The scheduler answered with a DIFFERENT model than the one requested.

    MicroScheduler falls a busy or down lane over to a cloud peer
    (``aither_route.cross_model``); an eval row scored on that answer measures the
    wrong model, so it is refused -- a dead backend, never a scored row. Raised
    only when the backend was built with ``allow_cross_model=False`` (evals); the
    default labels the reply instead (``ChatReply.cross_model``).
    """

    def __init__(self, requested: str, served_by: str) -> None:
        super().__init__(
            "MicroScheduler answered '%s' with '%s' (cross-model route); refusing it"
            % (requested, served_by)
        )
        self.requested = requested
        self.served_by = served_by


@dataclass
class ChatReply:
    content: str
    usage: Dict[str, int] = field(default_factory=dict)
    latency_s: float = 0.0
    model: str = ""
    finish_reason: Optional[str] = None
    #: The model the caller asked for; ``model`` is who actually answered.
    requested: str = ""
    #: True when the scheduler served a stand-in (``model != requested``).
    cross_model: bool = False
    #: Structured reasoning channel (``reasoning_content`` / ``reasoning``) when present.
    reasoning_content: str = ""
    #: True when an initial empty-content reasoning-only reply was recovered via retry.
    recovered_from_empty: bool = False


_TOOL_ERROR_SIGNALS = (
    "traceback",
    "assertionerror",
    "exception",
    "failed",
    "error:",
    "syntaxerror",
    "panic:",
)


def _looks_like_routine_tool_followup(messages: Sequence[Dict[str, Any]]) -> bool:
    """True when the conversation ends with a non-failing OpenAI ``role='tool'`` result."""
    if not messages:
        return False
    last = messages[-1]
    if not isinstance(last, dict) or last.get("role") != "tool":
        return False
    txt = str(last.get("content") or "").lower()
    return not any(sig in txt for sig in _TOOL_ERROR_SIGNALS)


def _in_container() -> bool:
    return Path("/run/.containerenv").exists() or Path("/.dockerenv").exists()


def default_scheduler_url() -> str:
    explicit = os.environ.get(URL_VAR, "").strip()
    if explicit:
        return explicit.rstrip("/")
    return FLEET_URL if _in_container() else HOST_URL


def _as_dicts(messages: Sequence[Union[Message, Dict[str, Any]]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for m in messages:
        out.append(m.as_dict() if isinstance(m, Message) else dict(m))
    return out


class MicroSchedulerBackend:
    """``ModelBackend`` + a blocking ``chat()`` over a MicroScheduler."""

    name = "microscheduler"

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        timeout: float = 300.0,
        token: Optional[str] = None,
        source: str = "adk.reasoning",
        allow_cross_model: bool = True,
        local_only: bool = True,
        prefer: Optional[Sequence[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        recover_empty_content: bool = True,
    ) -> None:
        self.base_url = (base_url or default_scheduler_url()).rstrip("/")
        self.timeout = float(timeout)
        self.token = token if token is not None else os.environ.get("AITHER_NODE_TOKEN", "")
        self.source = source
        wanted = (model or os.environ.get(MODEL_VAR, "") or "auto").strip()
        self.model = wanted
        self.model_source = "explicit" if wanted != "auto" else "unresolved"
        self.calls = 0
        self.errors = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.usage_estimated = 0
        self.llm_s = 0.0
        self.allow_cross_model = bool(allow_cross_model)
        self.cross_model_replies = 0
        self._cross_model_logged: set = set()
        # Owner rule 2026-09-25: reasoning-loop and eval runs are LOCAL ONLY. The
        # scheduler honours metadata.local_only BEFORE any cloud hop (a busy local
        # slot queues or fails retryably), so refusing a cross-model reply after
        # the fact is the backstop, not the guard -- by then the call was paid.
        self.local_only = bool(local_only)
        #: ``"auto"`` takes the first of these the scheduler serves (default
        #: :data:`PREFERRED_MODELS`; interactive callers pass a faster ladder).
        self.prefer: tuple = tuple(prefer) if prefer else PREFERRED_MODELS
        #: Extra scheduler hints sent on every call (e.g. ``{"priority": "user"}``).
        #: ``ADK_SCHEDULER_METADATA`` JSON env is merged beneath explicit constructor metadata.
        #: ``source`` and ``local_only`` are set from the constructor, never dropped.
        env_meta: Dict[str, Any] = {}
        raw_env_meta = os.environ.get("ADK_SCHEDULER_METADATA", "").strip()
        if raw_env_meta:
            try:
                parsed_meta = json.loads(raw_env_meta)
                if isinstance(parsed_meta, dict):
                    env_meta.update(parsed_meta)
            except ValueError:
                logger.warning("ADK_SCHEDULER_METADATA is not valid JSON; ignored")
        self.metadata: Dict[str, Any] = {**env_meta, **(metadata or {})}
        self.recover_empty_content = bool(recover_empty_content)
        self.empty_content_recoveries = 0
        self._client: Any = None

    # -- transport -------------------------------------------------------------
    def _http(self) -> Any:
        if self._client is None:
            import httpx

            from adk._tls import ssl_context, tls_verify

            self._client = httpx.Client(
                base_url=self.base_url, timeout=self.timeout, verify=ssl_context(tls_verify())
            )
        return self._client

    def _headers(self, priority: Optional[str] = None) -> Dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.token:
            h["Authorization"] = "Bearer %s" % self.token
        prio = str(priority or self.metadata.get("priority") or "").strip().lower()
        if prio in ("user", "interactive", "critical", "high"):
            h["X-Priority"] = "critical"
            h["X-Caller-Priority"] = "0"
        return h

    def _request(self, method: str, path: str, *, _headers_extra: Optional[Dict[str, str]] = None, **kw: Any) -> Any:
        import httpx
        from adk._router_probe import alternate_router_scheme_url, should_retry_alternate_scheme

        hdrs = self._headers()
        if _headers_extra:
            hdrs.update(_headers_extra)
        try:
            r = self._http().request(method, path, headers=hdrs, **kw)
        except httpx.HTTPError as exc:
            alt = alternate_router_scheme_url(self.base_url)
            if alt and should_retry_alternate_scheme(self.base_url, exc):
                self.base_url = alt
                self.close()
                try:
                    r = self._http().request(method, path, headers=hdrs, **kw)
                except httpx.HTTPError as alt_exc:
                    raise SchedulerUnavailableError(
                        "MicroScheduler at %s unreachable: %s: %s"
                        % (self.base_url, type(alt_exc).__name__, alt_exc)
                    ) from alt_exc
            else:
                raise SchedulerUnavailableError(
                    "MicroScheduler at %s unreachable: %s: %s"
                    % (self.base_url, type(exc).__name__, exc)
                ) from exc
        if r.status_code >= 500:
            # the scheduler's own error sits AFTER a long route header in the body; a plain
            # 200-char prefix cut it off, so "upstream timed out" read like any other 5xx
            why = ""
            try:
                err = r.json().get("error")
                if isinstance(err, dict):
                    why = " [error: %s]" % str(err.get("message", ""))[:200]
            except (ValueError, AttributeError):
                why = " [error body is not a JSON object]"
            raise SchedulerUnavailableError(
                "MicroScheduler %s %s returned %d%s: %s"
                % (method, path, r.status_code, why, r.text[:200]),
                status=r.status_code,
            )
        if r.status_code >= 400:
            raise RuntimeError(
                "MicroScheduler %s %s refused (%d): %s"
                % (method, path, r.status_code, r.text[:300])
            )
        try:
            return r.json()
        except ValueError as exc:
            raise SchedulerUnavailableError(
                "MicroScheduler %s %s returned non-JSON: %s" % (method, path, r.text[:200])
            ) from exc

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    # -- discovery -------------------------------------------------------------
    def health(self) -> Dict[str, Any]:
        return self._request("GET", "/health")

    def list_models(self) -> List[str]:
        data = self._request("GET", "/v1/models")
        return [str(m.get("id")) for m in (data.get("data") or []) if m.get("id")]

    def resolve_model(self) -> str:
        """Pin ``self.model`` (querying the model list when it is ``"auto"``)."""
        if self.model != "auto":
            return self.model
        served = self.list_models()
        for name in self.prefer:
            if name in served:
                self.model = name
                self.model_source = "auto: first preferred model in /v1/models"
                return name
        raise SchedulerUnavailableError(
            "MicroScheduler at %s serves none of %s (it lists %s); pass model="
            % (self.base_url, list(self.prefer), served[:12])
        )

    # -- the blocking call -----------------------------------------------------
    def chat(
        self,
        messages: Sequence[Union[Message, Dict[str, Any]]],
        max_tokens: int = 1000,
        temperature: float = 0.4,
        extra: Optional[Dict[str, Any]] = None,
    ) -> ChatReply:
        model = self.resolve_model()
        msg_dicts = _as_dicts(messages)
        meta: Dict[str, Any] = {
            **self.metadata,
            "source": self.metadata.get("source") or self.source,
        }
        if self.source == "adk.reasoning":
            if os.environ.get("ADK_AUTO_EFFORT", "").strip().lower() in ("1", "true", "yes", "on"):
                meta.setdefault("effort", 7)
        payload: Dict[str, Any] = {
            "model": model,
            "messages": msg_dicts,
            "max_tokens": int(max_tokens),
            "temperature": float(temperature),
            "stream": False,
            "metadata": meta,
        }
        if self.local_only:
            payload["metadata"]["local_only"] = True
        if extra:
            extra = dict(extra)
            # Merge, never replace: an `extra` carrying its own metadata must not
            # silently drop the local_only opt-out or effort/intent tags.
            extra_meta = extra.pop("metadata", None)
            extra_tool_turn = extra.pop("tool_turn", None)
            extra_enable_thinking = extra.pop("enable_thinking", None)
            payload.update(extra)
            if isinstance(extra_meta, dict):
                payload["metadata"].update(extra_meta)
                if self.local_only:
                    payload["metadata"]["local_only"] = True
            if extra_tool_turn is not None:
                payload["metadata"]["tool_turn"] = bool(extra_tool_turn)
            if extra_enable_thinking is not None:
                payload["metadata"]["enable_thinking"] = bool(extra_enable_thinking)

        # Auto-tag routine tool-result follow-up turns for ThinkGate tool_turn_no_think
        # when caller did not explicitly override thinking.
        md = payload["metadata"]
        if (
            "enable_thinking" not in md
            and "tool_turn" not in md
            and _looks_like_routine_tool_followup(msg_dicts)
        ):
            md["tool_turn"] = True
        if md.get("tool_turn") and "enable_thinking" not in md:
            md["enable_thinking"] = False
        if "enable_thinking" in md:
            ctk = dict(payload.get("chat_template_kwargs") or {})
            ctk.setdefault("enable_thinking", bool(md["enable_thinking"]))
            payload["chat_template_kwargs"] = ctk
            if not bool(md["enable_thinking"]):
                payload.setdefault("reasoning_budget", 0)
                payload.setdefault("reasoning_budget_tokens", 0)

        prio = str(payload["metadata"].get("priority") or "").strip().lower()
        hdrs_extra: Optional[Dict[str, str]] = None
        if prio in ("user", "interactive", "critical", "high"):
            payload.setdefault("priority", "interactive")
            hdrs_extra = {"X-Priority": "critical", "X-Caller-Priority": "0"}

        def _post_and_parse(req_payload: Dict[str, Any]) -> tuple[
            str, str, list, Optional[str], Dict[str, int], float, str, bool
        ]:
            t0 = time.perf_counter()
            try:
                data = self._request(
                    "POST", "/v1/chat/completions", json=req_payload, _headers_extra=hdrs_extra
                )
            except Exception:
                self.errors += 1
                raise
            dt_s = time.perf_counter() - t0
            choices = data.get("choices") or []
            if not choices:
                self.errors += 1
                raise SchedulerUnavailableError("MicroScheduler returned no choices: %r" % (data,))
            route = data.get("aither_route") if isinstance(data.get("aither_route"), dict) else {}
            served = str(route.get("served_by") or data.get("model") or model)
            cross = bool(route.get("cross_model") or (route and served != model))
            if cross:
                self.cross_model_replies += 1
                if not self.allow_cross_model:
                    self.errors += 1
                    raise CrossModelRouteError(model, served)
                if served not in self._cross_model_logged:
                    self._cross_model_logged.add(served)
                    logger.info(
                        "MicroScheduler answered '%s' with stand-in '%s'; labelled on the reply",
                        model,
                        served,
                    )
            m0 = choices[0].get("message") or {}
            txt = str(m0.get("content") or "")
            reas = str(m0.get("reasoning_content") or m0.get("reasoning") or "")
            tcs = m0.get("tool_calls") or []
            fr = choices[0].get("finish_reason")
            u = {k: int(v) for k, v in (data.get("usage") or {}).items() if isinstance(v, int)}
            if not u.get("prompt_tokens") and not u.get("completion_tokens"):
                prompt_chars = sum(len(str(m.get("content", ""))) for m in req_payload["messages"])
                u = {
                    "prompt_tokens": max(1, prompt_chars // 4),
                    "completion_tokens": max(1, len(txt or reas) // 4),
                }
                self.usage_estimated += 1
            self.calls += 1
            self.llm_s += dt_s
            self.prompt_tokens += u.get("prompt_tokens", 0)
            self.completion_tokens += u.get("completion_tokens", 0)
            return txt, reas, tcs, fr, u, dt_s, served, cross

        content, reasoning, tool_calls, finish_reason, usage, dt, served_by, cross_model = (
            _post_and_parse(payload)
        )
        recovered = False

        # Never silently return empty `content: ""` when completion tokens went into
        # `reasoning_content` or hit `finish_reason="length"`. Log clearly and recover
        # once via an explicit `enable_thinking=False` continuation/retry.
        spent_in_reasoning = bool(reasoning.strip()) or finish_reason == "length" or (
            int(usage.get("completion_tokens") or 0) > 0
        )
        if (
            self.recover_empty_content
            and not content.strip()
            and not tool_calls
            and spent_in_reasoning
        ):
            logger.warning(
                "MicroScheduler returned empty content for model=%s "
                "(finish_reason=%s, completion_tokens=%d, reasoning_chars=%d) "
                "-- recovering with enable_thinking=False retry",
                served_by,
                finish_reason,
                int(usage.get("completion_tokens") or 0),
                len(reasoning),
            )
            retry_payload = dict(payload)
            retry_meta = dict(payload["metadata"])
            retry_meta["enable_thinking"] = False
            retry_meta["empty_content_recovery"] = True
            retry_payload["metadata"] = retry_meta
            retry_payload["chat_template_kwargs"] = {
                **(payload.get("chat_template_kwargs") or {}),
                "enable_thinking": False,
            }
            retry_payload["reasoning_budget"] = 0
            retry_payload["reasoning_budget_tokens"] = 0
            if finish_reason == "length":
                retry_payload["max_tokens"] = max(int(payload.get("max_tokens") or 1000), 2048)
            retry_msgs = [dict(m) for m in payload["messages"]]
            if reasoning.strip():
                retry_msgs.append(
                    {
                        "role": "user",
                        "content": (
                            "Your previous response spent its tokens inside internal reasoning "
                            "and emitted no final answer. Using your reasoning below, output "
                            "ONLY the complete final answer directly now (no <think> block):\n\n"
                            + reasoning.strip()[-1800:]
                        ),
                    }
                )
            else:
                retry_msgs.append(
                    {
                        "role": "user",
                        "content": (
                            "Your previous response returned empty content. "
                            "Output ONLY the complete final answer directly now (no <think> block)."
                        ),
                    }
                )
            retry_payload["messages"] = retry_msgs
            try:
                c2, r2, _tc2, fr2, u2, dt2, served2, cross2 = _post_and_parse(retry_payload)
                dt += dt2
                usage = {
                    "prompt_tokens": usage.get("prompt_tokens", 0) + u2.get("prompt_tokens", 0),
                    "completion_tokens": (
                        usage.get("completion_tokens", 0) + u2.get("completion_tokens", 0)
                    ),
                    "total_tokens": (
                        usage.get("prompt_tokens", 0)
                        + u2.get("prompt_tokens", 0)
                        + usage.get("completion_tokens", 0)
                        + u2.get("completion_tokens", 0)
                    ),
                }
                if c2.strip():
                    content = c2
                    finish_reason = fr2
                    served_by = served2
                    cross_model = cross_model or cross2
                    recovered = True
                    self.empty_content_recoveries += 1
                    logger.info(
                        "MicroScheduler empty-content recovery SUCCEEDED for model=%s "
                        "(recovered_chars=%d, finish_reason=%s)",
                        served_by,
                        len(content),
                        finish_reason,
                    )
                else:
                    if r2.strip() and not reasoning.strip():
                        reasoning = r2
                    logger.warning(
                        "MicroScheduler empty-content recovery still returned empty content "
                        "for model=%s (finish_reason=%s)",
                        served2,
                        fr2,
                    )
            except Exception as exc:  # noqa: BLE001 - never turn a 200 into an unhandled crash
                logger.warning(
                    "MicroScheduler empty-content recovery retry failed for model=%s: %s",
                    served_by,
                    exc,
                )

        return ChatReply(
            content=content,
            usage=usage,
            latency_s=dt,
            model=served_by,
            finish_reason=finish_reason,
            requested=model,
            cross_model=cross_model,
            reasoning_content=reasoning,
            recovered_from_empty=recovered,
        )

    def stats(self) -> Dict[str, Any]:
        return {
            "model": self.model,
            "model_source": self.model_source,
            "llm_calls": self.calls,
            "llm_errors": self.errors,
            "llm_s": round(self.llm_s, 3),
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "tokens": self.prompt_tokens + self.completion_tokens,
            "usage_estimated": self.usage_estimated,
            "cross_model_replies": self.cross_model_replies,
            "empty_content_recoveries": self.empty_content_recoveries,
            "local_only": self.local_only,
        }

    # -- ModelBackend ----------------------------------------------------------
    async def generate(
        self,
        messages: list[Message],
        *,
        temperature: float = 0.7,
        max_tokens: int | None = None,
        **opts: Any,
    ) -> ModelResponse:
        reply = await asyncio.to_thread(
            self.chat, messages, max_tokens or 1000, temperature, opts or None
        )
        return ModelResponse(
            text=reply.content,
            model=reply.model,
            finish_reason=reply.finish_reason,
            usage=dict(reply.usage),
            raw={"requested": reply.requested, "served_by": reply.model, "cross_model": True}
            if reply.cross_model
            else None,
        )

    async def stream(
        self,
        messages: list[Message],
        *,
        temperature: float = 0.7,
        max_tokens: int | None = None,
        **opts: Any,
    ) -> AsyncIterator[str]:
        resp = await self.generate(messages, temperature=temperature, max_tokens=max_tokens, **opts)
        yield resp.text
