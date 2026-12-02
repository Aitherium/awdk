"""Canonical LLM-based intent router for AitherADK.

ONE shared place that decides, for a single chat turn:
  • intent type         (conversation, question, analysis, …)
  • effort              (1-10 — drives model tier + loop budget)
  • agentic             (whether the tool-using ReAct loop is even warranted)
  • reasoning_depth     (skip | gate | light | sase)

This replaces the brittle keyword classifiers that were copied across Genesis
(lib/faculties + lib/orchestration), awkit-backend (agent_core/intent.py),
and ad-hoc per-product logic — every surface now imports THIS.

Design:
  • A SINGLE fast LLM call. The caller supplies ``llm_complete`` (an async
    ``(messages) -> str``) so this module is backend-agnostic — it works with the
    ADK ``LLMRouter`` (``AitherAgent.classify_intent``), Genesis's gateway, or a
    direct MicroScheduler ``/llm/generate`` call. No hardcoded endpoints.
  • Thinking models are fine: MicroScheduler/vLLM separate ``<think>`` reasoning
    from the final ``content``, and we additionally extract the JSON object from
    whatever text we get, so a stray think block never breaks parsing.
  • NEVER raises. On any failure (LLM down, bad JSON) it falls back to a cheap
    keyword heuristic so callers degrade gracefully instead of crashing.
"""

from __future__ import annotations

import json as _json
import re as _re
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

INTENT_VALUES = (
    "conversation", "question", "analysis", "creation", "document",
    "generation", "command", "research", "planning", "business",
    "calendar", "email",
)


@dataclass
class IntentDecision:
    """The routing decision for one chat turn."""
    intent: str
    effort: int               # 1-10
    agentic: bool             # run the tool-using ReAct loop?
    reasoning_depth: str      # skip | gate | light | sase
    # requires_grounding: the answer DEPENDS on data/tools the model does not
    # have (calendar, email, files, web, account/live info) — so the instant
    # first-pass must NOT fabricate; it should honestly say it's retrieving it.
    requires_grounding: bool = False
    grounding_label: str = ""  # short honest phrase, e.g. "your calendar", "the web"
    source: str = "llm"       # llm | keyword (fallback)

    def as_dict(self) -> dict:
        return {
            "intent": self.intent, "effort": self.effort,
            "agentic": self.agentic, "reasoning_depth": self.reasoning_depth,
            "requires_grounding": self.requires_grounding,
            "grounding_label": self.grounding_label,
            "source": self.source,
        }


# Async (messages: list[{"role","content"}]) -> raw model text.
LLMComplete = Callable[[list], Awaitable[str]]

_SYS = (
    "You are the intent router for an AI assistant. Read the user's latest "
    "message (with any recent conversation for context) and decide how much "
    "work it actually needs. Respond with ONE compact JSON object and NOTHING "
    "else — no prose, no code fences:\n"
    '{"intent":"<conversation|question|analysis|creation|document|generation|'
    'command|research|planning|business|calendar|email>","effort":<1-10>,'
    '"agentic":<true|false>,"reasoning_depth":"<skip|gate|light|sase>",'
    '"requires_grounding":<true|false>,"grounding_label":"<short phrase or empty>"}\n'
    "Guidance: greetings, small talk, thanks, acknowledgements → "
    'intent="conversation", effort 1, agentic false, reasoning_depth "skip". '
    "A question answerable directly from general knowledge → "
    '"question", effort 2, agentic false. Set agentic=true ONLY when the '
    "request genuinely needs tools or multi-step work — reading/creating files "
    "or documents, calendar, email, web or workspace search, data analysis, or "
    "building an artifact. Scale effort with real complexity: 1-2 trivial, "
    "3-5 moderate, 6-8 complex, 9-10 deep multi-step.\n"
    "Set requires_grounding=true when answering DEPENDS on information you do "
    "NOT have and must fetch — the user's calendar, email, files/documents, "
    "bookings, account data, or live/web/current info. Set it false for general "
    "knowledge, reasoning, opinions, math, or chit-chat you can answer directly. "
    "This is critical: when true, the assistant must NOT guess the data. When "
    'true, set grounding_label to a SHORT human phrase for what is being '
    'retrieved (e.g. "your calendar", "the web", "your documents"); else "".'
)


def depth_for_effort(effort: int) -> str:
    """Canonical effort → reasoning-depth mapping (matches EffortScaler).

    Effort here only scales REASONING DEPTH / step budget — never what a tool
    is allowed to do. A caller that reads a low number back from this function
    and treats it as "therefore safe to skip an authorization check" has
    misread it: authorization is entitlements + origin re-authorization (see
    e.g. the harness daemon's ``/wakes`` window), never this scale.
    """
    if effort <= 1:
        return "skip"
    if effort <= 5:
        return "gate"
    if effort <= 6:
        return "light"
    return "sase"


def _extract_json(text: str) -> Optional[dict]:
    if not text:
        return None
    m = _re.search(r"\{.*\}", text, _re.DOTALL)
    if not m:
        return None
    try:
        obj = _json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:  # noqa: BLE001
        return None


# ── Keyword fallback (cheap, never calls the network, never raises) ──────────
_GREETING = _re.compile(r"^\s*(hi|hey|hello|yo|sup|thanks|thank you|ty|gm|good (morning|evening|afternoon)|how are you|how's it going|what's up)\b", _re.I)
_TOOL_VERB = _re.compile(
    r"\b(search|look up|find|email|send|schedule|book|calendar|read|open|upload|download|"
    r"create|build|generate|write|draft|analyze|analyse|compare|research|investigate|deploy|"
    r"run|execute|fix|debug|"
    # awrise (wakes/recurring-job scheduler) command verbs — see _WAKE_NOUN/_STATUS_VERB
    # below for the read-shaped counterparts of these same jobs.
    r"add|set|enable|disable|delete|remove|pause|resume|turn (on|off))\b",
    _re.I,
)
# Read-shaped: a status/explain/history question about something that already
# exists (a wake, a job, ...) — needs a tool call to answer honestly, but at
# LOW effort, unlike the command verbs above. Checked only when no _TOOL_VERB
# matched, so an imperative ("disable nightly-backup") still takes the command
# branch while its question form ("is nightly-backup disabled") lands here.
_STATUS_VERB = _re.compile(
    r"\b(list|show|status|explain|history|fired|failed|fail|ran|enabled|disabled|running)\b",
    _re.I,
)
# The awrise domain noun. Present with no _TOOL_VERB match ("what wakes do I
# have") still means a tool call is needed to answer honestly.
_WAKE_NOUN = _re.compile(r"\b(wakes?|awrise)\b", _re.I)


def keyword_intent(message: str) -> IntentDecision:
    """Last-resort heuristic used only when the LLM router is unavailable."""
    msg = (message or "").strip()
    if not msg:
        return IntentDecision(intent="conversation", effort=1, agentic=False,
                              reasoning_depth="skip", requires_grounding=False, source="keyword")
    if _GREETING.search(msg) and len(msg) <= 60:
        return IntentDecision(intent="conversation", effort=1, agentic=False,
                              reasoning_depth="skip", requires_grounding=False, source="keyword")
    needs_tools = bool(_TOOL_VERB.search(msg))
    if needs_tools:
        # Tool/data verbs imply we'll need to fetch something — ground it, don't guess.
        return IntentDecision(intent="command", effort=5, agentic=True,
                              reasoning_depth="gate", requires_grounding=True,
                              grounding_label="your data", source="keyword")
    if _STATUS_VERB.search(msg) or _WAKE_NOUN.search(msg):
        # A read that still needs a tool call (a status/history check, or the
        # wake domain named outright) — agentic, but cheap: LOW effort, not the
        # mutate-verb tier above.
        label = "your wakes" if _WAKE_NOUN.search(msg) else "your data"
        return IntentDecision(intent="question", effort=2, agentic=True,
                              reasoning_depth="gate", requires_grounding=True,
                              grounding_label=label, source="keyword")
    # A plain question / statement: answer directly, no loop.
    return IntentDecision(intent="question", effort=2, agentic=False,
                          reasoning_depth="gate", requires_grounding=False, source="keyword")


async def classify_intent(
    message: str,
    *,
    llm_complete: LLMComplete,
    tool_hint: str = "",
    history: Optional[list] = None,
) -> IntentDecision:
    """Classify one chat turn via a single fast LLM call.

    ``llm_complete`` is an async ``(messages) -> str``; ``messages`` are
    OpenAI-style ``{"role","content"}`` dicts. Returns an :class:`IntentDecision`;
    falls back to :func:`keyword_intent` on any error (never raises).
    """
    msg = (message or "").strip()
    if not msg:
        return IntentDecision(intent="conversation", effort=1, agentic=False,
                              reasoning_depth="skip", requires_grounding=False, source="keyword")

    sys = _SYS + (f"\nTools available to the assistant: {tool_hint}." if tool_hint else "")
    messages: list = [{"role": "system", "content": sys}]
    for m in (history or [])[-4:]:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content"):
            messages.append({"role": m["role"], "content": str(m["content"])[:1000]})
    messages.append({"role": "user", "content": msg})

    try:
        raw = await llm_complete(messages)
    except Exception:  # noqa: BLE001
        return keyword_intent(msg)

    obj = _extract_json(raw or "")
    if not obj:
        return keyword_intent(msg)

    intent = str(obj.get("intent", "")).lower().strip()
    if intent not in INTENT_VALUES:
        intent = "question"
    try:
        effort = max(1, min(int(obj.get("effort", 2)), 10))
    except Exception:  # noqa: BLE001
        effort = 2
    agentic = bool(obj.get("agentic", False))
    depth = str(obj.get("reasoning_depth", "")).lower().strip()
    if depth not in ("skip", "gate", "light", "sase"):
        depth = depth_for_effort(effort)
    grounding = bool(obj.get("requires_grounding", False))
    glabel = str(obj.get("grounding_label", "") or "").strip()[:40]
    return IntentDecision(intent=intent, effort=effort, agentic=agentic,
                          reasoning_depth=depth, requires_grounding=grounding,
                          grounding_label=glabel, source="llm")


# ── Coarse code intent — fail-open fallback when classifier is skipped ──────────
# Mirrors ContextPipeline._coarse_code_intent for intent-gated context assembly
# in the public SDK. Used when classify_intent() is unavailable or to gate tool
# availability by intent (CODE vs CONVERSATION). Cheap, regex-only, non-fatal.
_CODE_KEYWORD_RE = _re.compile(
    r"\b(?:def|class|import|function|method|module|traceback|exception|"
    r"stack ?trace|bug|refactor|implement|compile|endpoint|repo|commit|"
    r"api|regex|async|await|null|None)\b",
    _re.I,
)
_CODE_IDENT_RE = _re.compile(
    r"`[^`]+`|[A-Za-z_][A-Za-z0-9_]*\([^)]*\)|[a-z0-9]+_[a-z0-9]+|"
    r"[a-z][a-zA-Z0-9]*[A-Z][a-z]|"
    r"\.(?:py|ts|tsx|js|jsx|go|rs|java|cpp|sh|yaml|yml|json|md)\b"
)
_CONVERSATIONAL_RE = _re.compile(
    r"\b(hi|hello|hey|thanks|thank you|good (?:morning|evening|afternoon)|"
    r"how are you|who are you|what can you do|what'?s up|what time|"
    r"sup|yo|please|nevermind)\b",
    _re.I,
)


def coarse_code_intent(prompt: str) -> str:
    """Cheap keyword heuristic for intent type (fail-open fallback).

    Used to gate tool availability and context scaling when a full intent
    classifier is skipped (low-effort trivial turns) or unavailable. Returns
    'CODE' on code-like signals, 'CONVERSATION' on short conversational
    queries, else 'DEFAULT' (neutral, current behavior).

    Never raises; regex-only, instant.
    """
    p = (prompt or "").strip()
    if not p:
        return "DEFAULT"
    if _CODE_KEYWORD_RE.search(p) or _CODE_IDENT_RE.search(p):
        return "CODE"
    if len(p.split()) <= 8 and _CONVERSATIONAL_RE.search(p):
        return "CONVERSATION"
    return "DEFAULT"


# ── Zero-RTT 2D Capability Intent Classifier ────────────────────────────────

_FILE_PATH_RE = _re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|jsx|go|rs|java|cpp|c|h|sh|yaml|yml|json|toml|sql|md))\b"
)
_MULTI_FILE_RE = _re.compile(
    r"\b(?:multi[- ]?file|across files|multiple files|all files|whole repo|"
    r"codebase|entire project|package|from scratch|greenfield)\b",
    _re.I,
)
_AITHERZERO_RE = _re.compile(r"\b(?:aitherzero|awzero|aither[- ]?os|playbook)\b", _re.I)
_REPL_RE = _re.compile(r"\b(?:repl|interactive shell|python -i|jupyter|notebook|ipython)\b", _re.I)
_GREENFIELD_RE = _re.compile(
    r"\b(?:greenfield|from scratch|scaffold|new service|new cli|build a (?:new |complete |full )?(?:cli|server|api|app|engine|tool))\b",
    _re.I,
)
_REFACTOR_RE = _re.compile(r"\b(?:refactor|rewrite|migrate|extract module|split into|redesign)\b", _re.I)
_DEBUG_RE = _re.compile(
    r"\b(?:debug|diagnose|root[- ]?cause|traceback|stack ?trace|failing test|"
    r"bug|bugfix|regression|crash)\b",
    _re.I,
)
_PLANNING_RE = _re.compile(r"\b(?:plan|roadmap|schedule|milestone|strategy|design doc|checklist|steps to)\b", _re.I)
_LOGIC_RE = _re.compile(r"\b(?:logic|puzzle|riddle|proof|deduce|syllogism|constraint|paradox|fallacy)\b", _re.I)
_WORKFLOW_RE = _re.compile(r"\b(?:workflow|pipeline|dag|orchestrat|automation|cron|wake|runbook)\b", _re.I)
_WORLD_MODEL_RE = _re.compile(r"\b(?:world model|simulate|counterfactual|predict outcome|state transition|rollout)\b", _re.I)
_CONTEXT_RE = _re.compile(r"\b(?:summarize|digest|context|recall|memory|transcript|compare documents)\b", _re.I)
_VISION_RE = _re.compile(r"\b(?:screenshot|image|photo|diagram|ocr|picture|frame|webcam|visual)\b", _re.I)
_VOICE_RE = _re.compile(r"\b(?:speak|tts|voice|pronounce|read aloud|audio clip)\b", _re.I)
_LOOKUP_RE = _re.compile(r"^\s*(?:what is|who is|when is|where is|define|capital of|list my|status of|show me)\b", _re.I)


def classify_capability_intent(
    prompt: str,
    *,
    intent_hint: Optional[str] = None,
) -> tuple[str, bool]:
    """Zero-RTT classifier returning ``(capability_intent, multi_file)``.

    Feeds ``adk.reasoning.tiers.route_capability_lane()`` without making an
    extra LLM call. Honors an explicit *intent_hint* if provided while still
    detecting ``multi_file`` signals from *prompt*.
    """
    text = (prompt or "").strip()
    distinct_files = {m.group(1).lower() for m in _FILE_PATH_RE.finditer(text)}
    multi_file = bool(len(distinct_files) >= 2 or _MULTI_FILE_RE.search(text))

    if intent_hint:
        hint = intent_hint.strip().lower().replace("-", "_").replace(" ", "_")
        if hint in ("refactor", "greenfield", "multi_file_coding", "coding_multi"):
            multi_file = True
        return hint, multi_file

    if not text:
        return "chat", False

    # Explicit high-specificity coding/automation domains first
    if _AITHERZERO_RE.search(text):
        return "aitherzero", multi_file
    if _REPL_RE.search(text):
        return "repl", multi_file
    if _GREENFIELD_RE.search(text):
        return "greenfield", True
    if _REFACTOR_RE.search(text):
        return "refactor", True

    code_cls = coarse_code_intent(text)
    if code_cls == "CODE":
        if _DEBUG_RE.search(text):
            return "debug", multi_file
        return "coding", multi_file

    if _DEBUG_RE.search(text):
        return "debug", multi_file
    if _WORLD_MODEL_RE.search(text):
        return "world_model", False
    if _LOGIC_RE.search(text):
        return "logic", False
    if _WORKFLOW_RE.search(text):
        return "workflow", False
    if _PLANNING_RE.search(text):
        return "planning", False
    if _VISION_RE.search(text):
        return "vision", False
    if _CONTEXT_RE.search(text):
        return "context", False
    if _VOICE_RE.search(text):
        return "voice", False
    if code_cls == "CONVERSATION" or (_GREETING.search(text) and len(text) <= 60):
        return "chat", False
    if _LOOKUP_RE.search(text):
        return "lookup", False

    kw = keyword_intent(text)
    if kw.intent == "conversation":
        return "chat", False
    if kw.intent == "question":
        return "lookup", False
    return kw.intent, multi_file


__all__ = [
    "IntentDecision", "classify_intent", "keyword_intent",
    "depth_for_effort", "INTENT_VALUES", "LLMComplete",
    "coarse_code_intent",  # NEW: intent discrimination gate
    "classify_capability_intent",
]
