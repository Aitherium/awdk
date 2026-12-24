"""Latency class of one streamed turn, and the telemetry that names where it ran.

Measured 2026-12-05 on a live AitherShell (``adk-daemon`` -> MicroScheduler :8150):

    "hi"                  23.1 s for 17 tok
    "what time is it?"    30.3 s for 45 tok

The turn was already in the right lane (scheduler: ``queue=34ms priority=user``). The time
was EXEC: ``stream_react`` sent every turn -- including a greeting -- the full ReAct
prompt (identity + doctrine + the whole tool menu, thousands of tokens) to the configured
model, ``deepseek-v4-flash-pool``, whose prefill is ~100 tok/s (a 7 200-token prompt took
70 s; the same model answers a bare ``hi`` in 0.6 s). Nothing told the scheduler or the
shell that the turn was trivial, and nothing told the user where it ran.

This module is the pure part of the fix:

* ``is_trivial_turn``  -- a short, non-agentic, effort<=2 turn needs no tool menu.
* ``lean_system_prompt`` -- identity + situation only (no doctrine, no tool menu).
* ``fast_turn_model``  -- the local flagship lane a trivial turn goes to.
* ``backend_label`` / ``route_payload`` -- the REAL answering model + backend for the trace.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

#: Messages explicitly naming a tool or CLI command to execute are never trivial chat turns.
_EXPLICIT_TOOL_OR_CMD_RE = re.compile(
    r"\b(?:shell_exec|file_read|file_write|file_edit|web_search|web_fetch|repl_run|"
    r"python3?(?:\.\d+)?\s+-m\b|curl\s+|systemctl\s+|git\s+|awrise\s+|awgit\s+|awrun\s+|adk\s+)"
    r"|^(?:call|run|execute|invoke)\s+[a-z0-9_.-]+",
    re.IGNORECASE,
)

#: A turn at or under this effort, that the classifier did not call agentic, is trivial.
TRIVIAL_MAX_EFFORT = 2
#: ...and short: a greeting or a one-line question, not a pasted task.
TRIVIAL_MAX_CHARS = 160

#: Default fast lane for a trivial turn on the local MicroScheduler: the 5090 flagship.
DEFAULT_FAST_TURN_MODEL = "aitherzeal-35b"

_OFF = ("", "0", "off", "none", "false", "no")

# model-id substring -> human backend label. Overridable with ADK_BACKEND_LABELS (JSON).
_BACKEND_LABELS: tuple[tuple[str, str], ...] = (
    ("aitherzeal", "RTX 5090"),
    ("aither-zeal", "RTX 5090"),
    ("deepseek-v4-flash-pool", "DGX pool"),
    ("-pool", "DGX pool"),
    ("-dgx", "DGX Spark"),
    ("bonsai", "local llama.cpp"),
    ("claude", "Anthropic"),
    ("gpt", "OpenAI"),
    ("gemini", "Google"),
)


def trivial_turns_enabled() -> bool:
    return os.environ.get("ADK_LEAN_TRIVIAL_TURNS", "1").strip().lower() not in _OFF[1:]


def is_trivial_turn(message: str, decision: Any, effort: "int | None",
                    image: Any = None, *, live_state: bool = False,
                    wants_code: bool = False) -> bool:
    """True when this turn can skip the tool menu and take the interactive fast lane.

    Fail-safe by construction: no classifier verdict (``decision``/``effort`` is None),
    an agentic verdict, an image, a live-state or code question, or a long / multi-line
    message all keep the full ReAct prompt exactly as before.
    """
    if not trivial_turns_enabled():
        return False
    if image or decision is None or effort is None:
        return False
    try:
        if int(effort) > TRIVIAL_MAX_EFFORT:
            return False
    except (TypeError, ValueError):
        return False
    if bool(getattr(decision, "agentic", False)):
        return False
    text = (message or "").strip()
    if not text or len(text) > TRIVIAL_MAX_CHARS or "\n" in text:
        return False
    if not any(ch.isprintable() and not ch.isspace() for ch in text):
        return False
    if _EXPLICIT_TOOL_OR_CMD_RE.search(text):
        return False
    return not (live_state or wants_code)


def lean_system_prompt(identity: str, situation_suffix: str = "") -> str:
    """Identity + situation, and the instruction that makes the reply plain text.

    No ReAct protocol, no doctrine, no tool menu. If the model nevertheless asks for a
    tool the loop restores the full prompt for the next step (see ``stream_react``).
    """
    return (
        _lean_identity(identity)
        + "\n\nThis is a short conversational turn. Reply directly in plain text, "
        "briefly. Do not think out loud and do not call tools; the date, time and "
        "host are given below."
        + (situation_suffix or "")
    )


#: A persona's opening statement, not its operating manual, is all a greeting needs.
LEAN_IDENTITY_MAX_CHARS = 700


def _lean_identity(identity: str) -> str:
    """The persona up to its first ``#`` heading (its self-description), capped.

    The live ``aither`` persona is 4.6k chars of orchestration procedure after a
    three-line introduction; sending the procedure to answer ``hi`` is ~1.3k prompt
    tokens of pure prefill.
    """
    text = (identity or "").strip()
    head: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("#") and head:
            break
        head.append(line)
    intro = "\n".join(head).strip() or text
    return intro[:LEAN_IDENTITY_MAX_CHARS].rstrip()


def fast_turn_model(base_url: str) -> "str | None":
    """The model a trivial turn goes to, or None to keep the configured one.

    ``ADK_FAST_TURN_MODEL`` wins (``off``/empty disables). Otherwise the default applies
    only on the local MicroScheduler (:8150), which is the one endpoint that serves it.
    """
    env = os.environ.get("ADK_FAST_TURN_MODEL")
    if env is not None:
        v = env.strip()
        return None if v.lower() in _OFF else v
    url = (base_url or "").lower()
    if ":8150" in url or "microscheduler" in url:
        return DEFAULT_FAST_TURN_MODEL
    return None


#: Router tier (``LLMRouter`` failover rung / primary) -> where that tier runs. A rung
#: names the HARDWARE regardless of the model id it was given (``deepseek-v4-flash`` on the
#: Spark rung is Spark's, not the pool's).
_TIER_LABELS = {
    "llamacpp_spark": "DGX Spark :8124",
    "llamacpp_spark_retry": "DGX Spark :8124",
    "llamacpp_local": "RTX 5090 :8098",
    "microscheduler_pool": "DGX pool via :8150",
}


def backend_label(served_by: str, served_on: str = "") -> str:
    """Short human label for where ``served_by`` ran (``RTX 5090``, ``DGX pool`` ...)."""
    on = (served_on or "").strip()
    if on in _TIER_LABELS:
        return _TIER_LABELS[on]
    labels = _BACKEND_LABELS
    raw = os.environ.get("ADK_BACKEND_LABELS", "").strip()
    if raw:
        try:
            extra = json.loads(raw)
            if isinstance(extra, dict):
                labels = tuple((str(k).lower(), str(v)) for k, v in extra.items()) + labels
        except ValueError:
            pass
    m = (served_by or "").lower()
    for key, label in labels:
        if key in m:
            return label
    return on or ""


def thinking_label(lane: str, template_kwargs_env: str = "") -> str:
    """``off`` / ``on`` / ``budget N`` -- what the request asked of the model."""
    if lane == "trivial":
        return "off (trivial turn)"
    raw = (template_kwargs_env or "").strip()
    if raw:
        try:
            ctk = json.loads(raw)
            if isinstance(ctk, dict) and ctk.get("enable_thinking") is False:
                return "off"
            if isinstance(ctk, dict) and ctk.get("enable_thinking") is True:
                return "on"
        except ValueError:
            pass
    return "auto (scheduler ThinkGate)"


def route_payload(*, requested: str, routed_to: str = "", served_by: str = "",
                  served_on: str = "",
                  lane: str = "interactive", effort: "int | None" = None,
                  lean: bool = False, ttft_ms: "int | None" = None,
                  prompt_tokens: "int | None" = None) -> dict:
    """The ``route`` SSE event body: alias -> the model that REALLY answered."""
    served = served_by or requested
    out: dict = {
        "type": "route",
        "requested": requested,
        "routed_to": routed_to or requested,
        "served_by": served,
        "served_on": served_on or "",
        "backend_label": backend_label(served, served_on),
        "lane": lane,
        "priority": "interactive",
        "thinking": thinking_label(lane, os.environ.get("ADK_CHAT_TEMPLATE_KWARGS", "")),
        "effort": effort,
        "lean_prompt": bool(lean),
        "source": _scheduler_source(),
    }
    if ttft_ms is not None:
        out["ttft_ms"] = int(ttft_ms)
    if prompt_tokens is not None:
        out["prompt_tokens"] = int(prompt_tokens)
    return out


def _scheduler_source() -> str:
    raw = os.environ.get("ADK_SCHEDULER_METADATA", "").strip()
    if raw:
        try:
            md = json.loads(raw)
            if isinstance(md, dict) and md.get("source"):
                return str(md["source"])
        except ValueError:
            pass
    return "adk.server"


def config_live_payload(*, daemon_url: str, identity: str, model_alias: str,
                        last_route: "dict | None", tool_names: "list[str]",
                        hooks: "list[dict]", version: str, inference_url: str = "",
                        fast_model: "str | None" = None) -> dict:
    """``GET /config/live``: what a shell's ``/config`` prints, from the running daemon.

    ``resolved`` is the LAST observed alias -> real model/backend (None until a turn has
    run on this process), so the shell never has to guess what the alias maps to.
    """
    route = dict(last_route or {})
    served = str(route.get("served_by") or "")
    names = sorted(str(n) for n in tool_names)
    return {
        "daemon_url": daemon_url,
        "identity": identity,
        "version": version,
        "model_alias": model_alias,
        "inference_url": inference_url,
        "resolved": {
            "served_by": served or None,
            "served_on": route.get("served_on") or None,
            "backend_label": route.get("backend_label") or (backend_label(served) or None),
            "observed_at": route.get("at"),
            "ttft_ms": route.get("ttft_ms"),
        },
        "thinking_mode": thinking_label("interactive",
                                        os.environ.get("ADK_CHAT_TEMPLATE_KWARGS", "")),
        "auto_effort": {
            "enabled": True,
            "classifier": "keyword intent, then LLM classifier on ambiguous turns",
            "trivial_max_effort": TRIVIAL_MAX_EFFORT,
            "trivial_max_chars": TRIVIAL_MAX_CHARS,
            "lean_trivial_turns": trivial_turns_enabled(),
            "last_effort": route.get("effort"),
        },
        "lane": "interactive",
        "priority": os.environ.get("ADK_LLM_PRIORITY", "").strip().lower() or "interactive",
        "fast_turn_model": fast_model,
        "scheduler_metadata": _scheduler_metadata(),
        "tools": {"count": len(names), "names": names},
        "hooks": hooks,
    }


def _scheduler_metadata() -> dict:
    raw = os.environ.get("ADK_SCHEDULER_METADATA", "").strip()
    if raw:
        try:
            md = json.loads(raw)
            if isinstance(md, dict):
                return md
        except ValueError:
            pass
    return {}
