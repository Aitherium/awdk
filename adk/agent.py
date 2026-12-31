"""AitherAgent — the core agent class."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:  # pragma: no cover - annotation only (ruff F821 on the string form)
    from adk.crystal import Crystal
    from adk.loop_policy import LoopPolicy

from adk import coherence
from adk.config import Config
from adk.grounding import ground_system_prompt
from adk.identity import Identity, load_identity
from adk.llm import DegenerationDetector, LLMResponse, LLMRouter, Message, strip_internal_tags
from adk.llm.advisor import (
    AdvisorConfig,
    advisor_brevity_line,
    steering_system_block,
    strip_advisor_blocks,
)
from adk.llm.continuation import run_continuation
from adk.loop_guard import LoopAction, LoopGuard
from adk.memory import Memory
from adk.metering import AgentMeter, QuotaAction, get_meter, is_metered_backend
from adk.metrics import get_metrics
from adk.steering import (
    drain_steering_hints,
    drain_steering_inputs,
    register_steering_queue,
    unregister_steering_queue,
)
from adk.tools import ToolDef, ToolRegistry
from adk.turn_journal import journaled
from adk.trace import get_trace_id

logger = logging.getLogger("adk.agent")

#: The session id of the turn currently executing. Tools that need conversation
#: scope (the repl pool) read it; stream_react/chat set it before their tool
#: loops. asyncio.to_thread COPIES the context, so worker-thread tools see it.
TOOL_SESSION_CTX: contextvars.ContextVar = contextvars.ContextVar(
    "adk_tool_session", default="")

def _parallel_tools_max() -> int:
    """Most read-only tool calls one turn runs at once (1 = the old serial loop).

    ``AITHER_PARALLEL_TOOLS``: ``0``/``off`` disables, an integer caps the batch.
    """
    raw = os.environ.get("AITHER_PARALLEL_TOOLS", "8").strip().lower()
    if raw in ("0", "off", "false", "no"):
        return 1
    try:
        return max(1, int(raw))
    except ValueError:
        return 8


# Baseline tool-loop ceiling. Kept as a module constant because LoopGuard and the
# tests reference it, but the LIVE ceiling is effort-scaled - see _max_tool_loops().
_MAX_TOOL_LOOPS = 10

# Effort -> tool-loop ceiling. A flat ceiling of 10 was the single biggest cause of
# "the agent stopped half-way and confidently summarized what it had": any task
# needing read -> edit -> test -> fix -> re-test burns 10 iterations before it has
# finished, and the loop then silently exits into a synthesis call whose output is
# indistinguishable from a completed turn. Triage turns do not need 10; a genuine
# effort-9 build task needs far more than 10.
_EFFORT_LOOP_CEILINGS: tuple[tuple[int, int], ...] = (
    (2, 8),     # effort 1-2  - triage/status: answer fast or say you cannot
    (6, 40),    # effort 3-6  - procedural work
    (10, 120),  # effort 7-10 - architecture / root-cause / multi-file builds
)


_DEFAULT_TOOL_MAX_TOKENS = 16384


def _resolve_tool_max_tokens() -> int:
    """Default completion budget for tool-calling ReAct turns.

    Reasoning models (DeepSeek V4 Flash, Bonsai 2.5 27B) routinely emit 2-4k
    tokens inside ``<think>`` before producing a multiline ``write_file`` tool
    call; a 4096-token cap truncates the JSON arguments and yields
    ``finish_reason="length"`` with zero writes. Honors ``ADK_TOOL_MAX_TOKENS``
    then ``ADK_LLM_MAX_TOKENS``, defaulting to 8192.
    """
    for env_key in ("ADK_TOOL_MAX_TOKENS", "ADK_LLM_MAX_TOKENS"):
        raw = os.environ.get(env_key, "").strip()
        if not raw:
            continue
        try:
            val = int(raw)
        except ValueError:
            logger.debug("Ignoring non-integer %s=%r", env_key, raw)
            continue
        if val > 0:
            return val
    return _DEFAULT_TOOL_MAX_TOKENS


_DEEP_CODE_TASK_RE = re.compile(
    r"(?i)\b(?:refactor|architect|greenfield|multi[- ]?file|from scratch|"
    r"build a|implement a|debug|diagnose|root[- ]?cause|migrate|rewrite|"
    r"engine|cli|server|http api|sqlite|package)\b"
)


def _auto_effort_enabled() -> bool:
    """True unless ``ADK_AUTO_EFFORT`` is explicitly disabled."""
    raw = os.environ.get("ADK_AUTO_EFFORT", "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def _auto_effort_for_message(message: str, has_tools: bool = False) -> int:
    """Zero-RTT intent-to-effort scaling when the caller omits ``effort=``.

    Uses ``adk.intent.keyword_intent`` + ``coarse_code_intent`` so coding,
    debugging, and refactoring tasks automatically get L6-L7 (16-40 tool loops
    and scaled local ``reasoning_budget``), while simple lookups/greetings stay
    at L1-L2 (``reasoning_budget=0``).
    """
    text = (message or "").strip()
    if not text:
        return 1
    try:
        from adk.intent import coarse_code_intent, keyword_intent
        code_cls = coarse_code_intent(text)
        kw = keyword_intent(text)
    except Exception:  # noqa: BLE001
        return 5
    if code_cls == "CODE":
        if _DEEP_CODE_TASK_RE.search(text) or len(text) >= 400:
            return 7
        return 6
    if has_tools and kw.effort >= 5 and _DEEP_CODE_TASK_RE.search(text):
        return 7
    return max(1, min(10, int(kw.effort)))


def _max_tool_loops(effort: int | None) -> int:
    """Tool-loop ceiling for an effort tier.

    ``ADK_MAX_TOOL_LOOPS`` overrides absolutely (operators running against a
    metered backend want a hard cap they control).
    """
    override = os.environ.get("ADK_MAX_TOOL_LOOPS", "").strip()
    if override:
        try:
            value = int(override)
            if value > 0:
                return value
        except ValueError:
            logger.debug("Ignoring non-integer ADK_MAX_TOOL_LOOPS=%r", override)

    tier = effort if isinstance(effort, int) else 5
    for upper, ceiling in _EFFORT_LOOP_CEILINGS:
        if tier <= upper:
            return ceiling
    return _EFFORT_LOOP_CEILINGS[-1][1]

# Essential tools that must always be available when agent has tools
_ESSENTIAL_TOOL_NAMES = frozenset({
    "file_read", "file_write", "file_edit", "file_search", "file_list",
})

# Steering message injected when LLM returns text-only on turn 1 with tools available
_TOOL_STEERING_MSG = (
    "You have tools available. You MUST use them to complete the user's request. "
    "Do not describe what you would do — actually call the appropriate tool function. "
    "Re-read the user's message and select the right tool."
)

# A reply that ANNOUNCES the next attempt instead of making it ("Let me try again",
# "I'll try a different command"). Measured 2026-10-05 on the owner's desk: after one
# failed shell_exec the model wrote "Let me try again to get the accurate information"
# and the loop took that as the finished answer -- the owner got a promise, not a
# result. Only the text's ENDING counts: a finished answer that mentions trying is not
# an announcement.
_ANNOUNCED_RETRY = re.compile(
    r"(?is)\b(?:let me|i(?:'ll| will)|i am going to|i'm going to)\s+"
    r"(?:(?:now|first|then|just|quickly)\s+)?"
    r"(?:try|retry|run|check|use|attempt|look|get|fetch|search|"
    r"list|find|open|read|start|scan|query|call|perform|make|pull|gather|grab|"
    r"dig|browse|investigate|research)\b"
    r"[^.!?\n]{0,160}[.!?:]?"
    # A courtesy tail after the promise is still a promise (live 2026-10-14: "I'll
    # perform a web search ... One moment, please!" ended the turn unsearched).
    r"(?:\s*(?:one moment|just a moment|a moment|hang on|hold on|stand by|"
    r"bear with me|please)[^.!?\n]{0,40}[.!?]*\s*\S{0,4})?\s*$"
)
_RETRY_NUDGE_MSG = (
    "You said what you would do next but did not do it. Do it now: call the tool "
    "(corrected arguments if the last call failed). If no tool can answer, say so plainly "
    "instead of promising another step."
)
_MAX_RETRY_NUDGES = 2

#: An answer that ENDS by offering a read-only lookup it could have just done.
#: Measured 2026-10-12 in the owner's shell: "anything exciting about tanium?" ->
#: "I'm not currently aware ... Would you like me to search for more information?",
#: zero tool calls; the owner had to type "yes". Read-only verbs only: an offer to
#: delete, send or buy is a real question and stays one.
_OFFERS_LOOKUP = re.compile(
    r"(?is)\b(?:would you like|do you want|shall i|should i|want me to|"
    r"i can|i could)\b[^.?!\n]{0,40}?\b(?:search|look(?:\s+(?:it|that|this))?\s+up|"
    r"look\s+into|check|find|fetch|get|pull\s+up|research|browse|query|"
    r"investigate|dig|scan|read)\b[^?\n]{0,160}\?\s*$"
)
_OFFER_NUDGE_MSG = (
    "You offered to look it up instead of looking it up. The user asked, so the answer "
    "is yes: do it now with your tools (web_search for anything on the public internet) "
    "and answer with what you found."
)


def offers_lookup(text: str) -> bool:
    """True when ``text`` ends by offering a read-only lookup instead of doing it."""
    tail = (text or "").strip()[-300:]
    if not tail:
        return False
    if _OFFERS_LOOKUP.search(tail):
        return True
    # "I'll perform a web search ... Would you like me to do that?" (live, 2026-10-14):
    # the lookup verb sits in the sentence BEFORE a bare "do that?".
    return bool(_OFFERS_THAT.search(tail) and _LOOKUP_PLAN.search(tail))


_OFFERS_THAT = re.compile(
    r"(?i)\b(?:would you like|do you want|shall i|should i|want me to)\b[^.?!\n]{0,30}?"
    r"\b(?:do|try|go ahead with|proceed with|run)\s+(?:that|it|this|so)\b[^?\n]{0,20}\?\s*$")
_LOOKUP_PLAN = re.compile(
    r"(?i)\b(?:web\s+search|search(?:ing)?\s+(?:the\s+web|for|online)|look(?:ing)?\s+(?:it\s+)?up|"
    r"look\s+into|check(?:ing)?\s+(?:the\s+)?(?:news|latest|web))\b")


#: Measured 2026-10-14 on the live daemon: "anything exciting about tanium?" ->
#: "I've taken a look into what's happening with Tanium ..." with ZERO tool calls --
#: a claimed lookup is a fabricated one.
_CLAIMS_LOOKUP = re.compile(
    r"(?i)\b(?:i(?:'ve| have)?\s+(?:just\s+)?(?:taken a look|had a look|looked(?:\s+(?:into|"
    r"up|at))?|checked|searched|dug into|pulled up|researched)|based on (?:my|the) "
    r"(?:search|research|results|findings)|from what i (?:found|can find|dug up))\b"
)
_CLAIM_NUDGE_MSG = (
    "You wrote that you looked something up, but you have not called any tool this turn, "
    "so you have not. Call the tool now (web_search for anything on the public internet) "
    "and answer from its result. If no lookup is needed, answer without claiming one."
)


#: Exact repeats (answered from the scratchpad) a streaming turn tolerates before it
#: stops calling tools and answers from what it has.
_MAX_REPEATS = 6

#: Failed calls of one tool a streaming turn tolerates before refusing it for the turn.
_MAX_TOOL_FAILS = 12

#: The loop's automatic reasoner consult (after two failed calls) waits at most this
#: long. Live 2026-10-14 it waited 31.9 s on a lane that 502'd, 84% of a 38 s turn.
_AUTO_CONSULT_S = float(os.getenv("AITHER_AUTO_CONSULT_S", "10"))


def _reasoner_down() -> str:
    """adk.model_tools' breaker: why the reasoner is skipped now ('' = ask it)."""
    try:
        from adk.model_tools import reasoner_down
        return reasoner_down()
    except Exception:  # noqa: BLE001 -- no model_tools: nothing to skip
        return ""

#: Answers that report the turn did not get done (the loop's own fallbacks, a paused
#: approval, a plain "I could not"). Such a turn must not be learned as a skill.
_GAVE_UP_ANSWER = re.compile(
    r"(?i)^(?:I stopped:|I reached my step limit|Waiting for your approval|"
    r"I (?:could ?n[o']t|couldn't|was unable|am unable|can ?n[o']t|can't|"
    r"don't have (?:access|the ability)) )")


#: A question about how something IS right now. Measured 2026-10-14: "how is the platform
#: looking" answered "The platform is looking good! The majority of services are running
#: smoothly" with ZERO tool calls -- memory is stale, a current state must be looked at.
_ASKS_LIVE_STATE = re.compile(
    r"(?i)\b(?:how(?:'s| is| are)\b[^?.!\n]{0,40}\b(?:looking|doing|going|running)|"
    r"(?:what(?:'s| is) the )?(?:status|health|state) of|is\s+\S+(?:\s+\S+)?\s+(?:up|down|"
    r"running|healthy|working)\b|right now|currently|at the moment|in the news|today\b)")
#: Heads the recalled facts that share a word with the question (split_near_question).
#: Live 2026-10-14 with a softer "use if it answers" label, the 12B model still searched
#: tools for "why were awsh turns slow yesterday?" with the answering fact right there.
_NEAR_MEMORY_HEAD = (
    "[FROM MEMORY] Facts recorded earlier that bear on this question. If they answer "
    "it, answer from them now and cite them -- do not search for or call a tool to "
    "re-find them. Use a tool only for what they do not cover or for a current state."
)
_LIVE_STATE_NUDGE_MSG = (
    "The user asked about the CURRENT state of something, and you answered without "
    "calling any tool. Memory is not the current state. Call the tool that reports it "
    "now (find one with search_tools if needed, web_search for the public internet), "
    "then answer from its result."
)


def asks_live_state(message: str) -> bool:
    """True when ``message`` asks how something is right now (needs a live look)."""
    return bool(_ASKS_LIVE_STATE.search(message or ""))


#: A request to WRITE code. Live 2026-10-14 in awconnect: after a news answer, "write me
#: a python script that can scrape those websites." was classified creation and the 12B
#: re-ran the previous question's web_search and answered the news again -- no code.
_ASKS_FOR_CODE = re.compile(
    r"(?i)\b(?:write|create|make|build|generate|give me|code)\b[^.?!\n]{0,60}"
    r"\b(?:script|code|function|program|class|module|snippet|regex|cli|scraper|bot|"
    r"python|powershell|bash|sql|query)\b")
_WRITE_CODE_HEAD = (
    "[TASK] The user asked you to WRITE code. Write it in this reply, complete and "
    "runnable, inside a ``` block, using any names, URLs or sites from the conversation "
    "above. Do not web-search or re-answer an earlier question; call a tool only to read "
    "a file the code must change."
)
_CODE_NUDGE_MSG = (
    "The user asked you to write code and your reply contains none. Write it now: one "
    "complete ``` code block, then two lines on how to run it."
)


def asks_for_code(message: str) -> bool:
    """True when ``message`` asks for code to be written."""
    return bool(_ASKS_FOR_CODE.search(message or ""))


#: Words that point back at the conversation ("do it", "those sites", "again").
_BACK_REFERENCE = re.compile(
    r"(?i)\b(?:it|that|those|these|this|them|above|again|same|previous|earlier|last|"
    r"more|also|too|instead|continue|go on|do it|yes|no|ok|okay)\b")
_NEW_QUESTION_HEAD = (
    "[NEW QUESTION] This is a new question, not a follow-up: answer exactly what it asks. "
    "The earlier turns are background only -- do not redo their lookups or answer them "
    "again."
)


def is_new_topic(message: str) -> bool:
    """True when ``message`` stands on its own (no back-reference to earlier turns).

    Live 2026-10-14: "what is in the news today" asked right after "how is the platform
    looking" called ops_state and answered about the platform, twice; asked first in a
    fresh session it searched the news.
    """
    text = (message or "").strip()
    return len(text.split()) >= 3 and not _BACK_REFERENCE.search(text)


#: A reply that is only a greeting / offer of help. Live 2026-10-14 the 12B answered
#: "where is stream_react defined?" with "I'm here to help! How can I assist you today?"
#: (twice, with recall in the prompt) -- the question was never answered.
_GENERIC_GREETING = re.compile(
    r"(?is)^\W*(?:hi|hello|hey)?[!,.\s]*(?:i'?m (?:here|glad|happy) to help[^.?!]*[.!]?\s*)?"
    r"(?:how (?:can|may) i (?:help|assist) you(?: today)?|what can i (?:do|help with) "
    r"(?:for you )?(?:today)?|what'?s on your mind)\W*$")
_GREETING_MSG = re.compile(r"(?i)^\W*(?:hi|hello|hey|yo|sup|good (?:morning|evening))\W*$")
_DEFLECTION_NUDGE_MSG = (
    "Your reply did not answer the user's question; it only offered help. Answer the "
    "question above now, using a tool if you need to look something up."
)


def deflects_question(message: str, answer: str) -> bool:
    """True when ``answer`` is a bare offer of help to a message that was not a greeting."""
    text = (answer or "").strip()
    return (bool(text) and len(text) < 200 and not _GREETING_MSG.match(message or "")
            and bool(_GENERIC_GREETING.match(text)))


def claims_lookup(text: str) -> bool:
    """True when ``text`` says it searched/checked/looked something up."""
    return bool(_CLAIMS_LOOKUP.search(text or ""))


#: Gemma-family thinking markers. Measured 2026-10-14: aither-orchestrator (served by
#: gemma4-12b) streamed "<|channel>thought <channel|>It looks like ..." and the markers
#: reached the user. They are mapped onto the <think> tags every parser here knows.
_CHANNEL_MARKERS = (("<|channel>thought", "<think>"), ("<|channel>", "<think>"),
                    ("<channel|>", "</think>"))


#: Gemma's NATIVE tool-call form. Measured 2026-10-14 on the live daemon: "anything
#: exciting about tanium?" answered with the literal text
#: '<|tool_call>call:web_search{query:<|"|>Tanium latest news<|"|>,limit:5}<tool_call|>'
#: because the ReAct parser only knows ACTION:/INPUT:.
_NATIVE_CALL = re.compile(
    r"<\|tool_call>\s*call:\s*([A-Za-z_][\w.-]*)\s*(\{.*?\})\s*(?:<tool_call\|>|$)", re.S)
_NATIVE_STR = re.compile(r'<\|"\|>(.*?)<\|"\|>', re.S)
_BARE_KEY = re.compile(r"([{,]\s*)([A-Za-z_]\w*)\s*:")


def native_tool_call_to_react(text: str) -> str | None:
    """``ACTION: name\nINPUT: {json}`` for a Gemma-native tool call in ``text``, or None.

    Gemma writes arguments with bare keys and strings fenced by ``<|"|>``; both are
    rewritten to JSON. Arguments that still do not parse are passed as ``{}`` so the
    loop's missing-argument template can ask for them.
    """
    m = _NATIVE_CALL.search(text or "")
    if not m:
        return None
    name, raw_args = m.group(1), m.group(2)
    strings: list[str] = []

    def _keep(sm: "re.Match[str]") -> str:
        strings.append(json.dumps(sm.group(1)))
        return f"\x00{len(strings) - 1}\x00"

    body = _BARE_KEY.sub(r'\1"\2":', _NATIVE_STR.sub(_keep, raw_args))
    body = re.sub(r"\x00(\d+)\x00", lambda dm: strings[int(dm.group(1))], body)
    try:
        args = json.loads(body)
    except ValueError:
        args = {}
    if not isinstance(args, dict):
        args = {}
    return f"ACTION: {name}\nINPUT: {json.dumps(args)}"


def normalize_channel_markers(text: str) -> tuple[str, str]:
    """``(normalized, held)``: markers mapped to think tags; ``held`` is a trailing
    fragment that may be the start of a marker split across stream chunks."""
    text = text or ""
    held = ""
    for marker, _ in _CHANNEL_MARKERS:
        for k in range(min(len(marker), len(text)), 0, -1):
            frag = marker[:k]
            if text.endswith(frag) and (k < len(marker) or marker == "<|channel>"):
                if k > len(held):
                    held = text[-k:]
                break
    body = text[:len(text) - len(held)] if held else text
    for marker, repl in _CHANNEL_MARKERS:
        body = body.replace(marker, repl)
    return body, held

def _wants_code_graph(message: str) -> bool:
    """True when ``message`` carries a code signal (the in-process graph is costly)."""
    try:
        from adk.intent import coarse_code_intent

        return coarse_code_intent(message) == "CODE"
    except Exception as exc:  # noqa: BLE001 -- no gate: ask the graph as before
        logger.debug("code-intent gate unavailable: %s", exc)
        return True


#: Most of the context budget one turn gives the crystal block (facts + graph + memory).
_CRYSTAL_TURN_MAX_CHARS = 4000

#: Discovery meta-tools: their result is a MENU, never an answer. Measured 2026-10-11
#: in awsh: "what is in the news today" -> search_tools("news") -> the 8B described
#: the newsletter tools it found and stopped; "do it" -> search_tools("do it").
_DISCOVERY_TOOLS = frozenset({"search_tools", "load_tools"})
_MAX_DISCOVERY_NUDGES = 2
# Leading verbs of tools that only read. stream_react answers an exact repeat of a
# call from the scratchpad, but only while no tool outside this set has run since.
_READ_VERBS = frozenset({
    "get", "list", "search", "query", "find", "describe", "read", "show", "view",
    "fetch", "look", "recall", "grep", "glob", "stat", "inspect", "status", "health",
    "info", "help", "load",
})
_WRITE_TOOL_TOKENS = frozenset({
    "write", "edit", "create", "delete", "remove", "rm", "mv", "move", "cp", "copy",
    "put", "post", "patch", "update", "set", "run", "exec", "shell", "cmd", "bash",
    "apply", "commit", "push", "install", "send", "save", "append", "mkdir", "touch",
    "kill", "stop", "start", "restart", "deploy", "reset", "clear", "drop",
})
_READ_ACTION_CLASSES = frozenset({"read", "readonly", "read_only", "query", "inspect"})

_REASONING_EXHAUSTED_NUDGE_MSG = (
    "[REASONING BUDGET EXHAUSTED] Your previous turn hit the output token limit "
    "while reasoning without emitting a tool call or final answer. Stop deliberating "
    "and invoke your next tool call directly now (or provide a concise final answer "
    "if the task is complete)."
)


def _is_read_only_tool(tool_registry: Any, name: str) -> bool:
    """True when *name* is a read-only tool whose exact repeat can be safely cached
    until a state-changing tool executes."""
    if not name:
        return False
    getter = getattr(tool_registry, "get", None)
    td = getter(name) if callable(getter) else None
    if td is not None:
        ac = getattr(td, "action_class", None)
        if isinstance(ac, str) and ac.strip():
            return ac.strip().lower() in _READ_ACTION_CLASSES
    tokens = name.lower().replace("-", "_").replace(".", "_").split("_")
    if any(t in _WRITE_TOOL_TOKENS for t in tokens):
        return False
    return any(t in _READ_VERBS for t in tokens)


def _norm_graph_key(text: str) -> str:
    """Normalized deduplication key for recalled memory/knowledge graph lines."""
    return " ".join(str(text or "").split()).lower()[:200]


def _is_graph_dup(norm: str, seen: set[str]) -> bool:
    if not norm:
        return True
    if norm in seen:
        return True
    if len(norm) >= 32:
        for prev in seen:
            if len(prev) >= 32 and (norm in prev or prev in norm):
                return True
    return False


def _dedup_neuron_context(neuron_context: str, seen_graph_norms: set[str]) -> str:
    """Drop duplicate bullet lines inside ``neuron_context`` (and lines already
    present in ``[MEMORY GRAPH]``), removing any section header left empty."""
    if not neuron_context or not neuron_context.strip():
        return ""
    local_seen = set(seen_graph_norms)
    blocks = re.split(r"\n(?=\[[A-Z0-9 _-]+\])", neuron_context.strip())
    kept_blocks: list[str] = []
    for block in blocks:
        lines = block.splitlines()
        if not lines:
            continue
        header = lines[0] if lines[0].startswith("[") else None
        body_lines = lines[1:] if header is not None else lines
        kept_lines: list[str] = []
        cur_item: list[str] = []

        def _flush_item() -> None:
            if not cur_item:
                return
            joined = "\n".join(cur_item)
            text = joined[2:] if joined.startswith("- ") else joined
            # Strip leading "<label>: " prefix so `[KNOWLEDGE GRAPH]` session labels
            # match `[MEMORY GRAPH]` entries on the same content body.
            if ": " in text:
                head, tail = text.split(": ", 1)
                if len(head) <= 48 and "\n" not in head:
                    text = tail
            norm = _norm_graph_key(text)
            if not _is_graph_dup(norm, local_seen):
                local_seen.add(norm)
                kept_lines.append(joined)
            cur_item.clear()

        for ln in body_lines:
            if ln.startswith("- "):
                _flush_item()
                cur_item.append(ln)
            elif cur_item:
                cur_item.append(ln)
            elif ln.strip():
                norm = _norm_graph_key(ln)
                if not _is_graph_dup(norm, local_seen):
                    local_seen.add(norm)
                    kept_lines.append(ln)
        _flush_item()

        if kept_lines:
            if header is not None:
                kept_blocks.append(header + "\n" + "\n".join(kept_lines))
            else:
                kept_blocks.append("\n".join(kept_lines))
    return "\n\n".join(kept_blocks)


def discovery_nudge(tool: str, observation: str) -> str:
    """The follow-up after a discovery tool's menu was answered with prose, not a call.

    Names the top hit as a copyable line: an 8B repeats a concrete template, it does
    not act on "use one of these".
    """
    top, req = "", []
    try:
        hits = (json.loads(observation) or {}).get("results") or []
        if hits:
            top = str((hits[0] or {}).get("name") or "")
            req = list(((hits[0] or {}).get("parameters") or {}).get("required") or [])
    except (ValueError, TypeError, AttributeError):
        top, req = "", []
    args = ", ".join(f'"{r}": "<value>"' for r in req)
    lines = [
        f"You called {tool} to FIND a tool; that list is not the answer and the user is "
        "still waiting. Do not describe the tools. Call the one that does what the user "
        "asked, now."]
    if tool == "search_tools" and top:
        lines.append("If one of those does what the user asked, reply exactly:\nACTION: call_tool\n"
                     f'INPUT: {{"name": "{top}", "arguments": {{{args}}}}}')
    lines.append("If none of them fits, call a tool from your own menu instead (web_search "
                 "for news, current events or anything on the public internet).")
    return "\n".join(lines)


def parse_react_input(text: str) -> dict | None:
    """The JSON object after ``INPUT:`` in a text-ReAct reply, or None when unreadable.

    The old non-greedy ``INPUT: {.*?}`` regex stopped at the FIRST ``}``, so any argument
    holding a brace -- every PowerShell script block, ``ForEach-Object { $_.Name }`` --
    was cut short, failed to parse and became ``{}``: the tool then ran with no
    arguments (measured 2026-10-05: ``shell_exec {}`` three times in one turn).
    ``raw_decode`` reads exactly one complete JSON value, braces inside strings included.
    """
    import json as _json_mod

    i = (text or "").upper().find("INPUT:")
    if i == -1:
        return None
    j = text.find("{", i)
    if j == -1:
        return None
    try:
        obj, _end = _json_mod.JSONDecoder().raw_decode(text, j)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


_REACT_ACTION = re.compile(r"ACTION:\s*([a-zA-Z_][a-zA-Z0-9_]*)", re.I)


def extra_react_actions(text: str) -> list[tuple[str, dict]]:
    """Every ``ACTION:``/``INPUT:`` pair AFTER the first in a text-ReAct reply.

    The stream loop runs the first action itself; these are the extra independent
    lookups the model listed in the same reply. A pair whose INPUT does not parse is
    dropped (the model sees no observation for it and can re-issue it).
    """
    hits = list(_REACT_ACTION.finditer(text or ""))
    out: list[tuple[str, dict]] = []
    for k, m in enumerate(hits[1:], start=1):
        end = hits[k + 1].start() if k + 1 < len(hits) else len(text)
        args = parse_react_input(text[m.end():end])
        if args is not None:
            out.append((m.group(1), args))
    return out


_IMAGE_REF = re.compile(
    r"(?i)(?:https?://\S+?|[a-z]:[\\/][^\s\"'<>|]+?|[.~/][^\s\"'<>|]*?)"
    r"\.(?:png|jpe?g|webp|gif|bmp|tiff?)\b"
)


def image_reference(text: str) -> str:
    """The first image file path or URL in ``text``, or "".

    Used to steer the turn to ``look_at``: measured 2026-10-05, "what is in the image
    D:\\...\\x.png ?" made the 8B call image_refine (a GENERATION tool) and then ask_human.
    """
    m = _IMAGE_REF.search(text or "")
    return m.group(0) if m else ""


#: The platform reach, named to the model. Registered is enough for ``execute()``; it
#: is not enough for an 8B to know the capability exists — measured 2026-10-05: with
#: search_tools registered AND on the menu, "is the fleet healthy?" answered "I don't
#: have real-time access" with zero tool calls, and used it in 9.3s once named. One
#: line, paid only while the meta-tools exist.
_PLATFORM_REACH_LINE = (
    "\n\nThe AitherOS platform (fleet and service health, deployments, mail, "
    "memory) is reachable through search_tools: call it with a query, then "
    "call_tool with the best match. When the question is about platform state "
    "and no direct tool fits, call search_tools FIRST — never answer that you "
    "cannot access platform data before trying it."
)

#: search_tools ranks the PLATFORM catalogue; "news" matched newsletter_create_campaign
#: (2026-10-11). Public-web questions go straight to web_search.
_WEB_REACH_LINE = (
    "\n\nNews, current events, prices and anything else on the public internet: call "
    "web_search directly (then web_fetch for a page). search_tools only finds platform "
    "tools; it never returns web content. If web_fetch fails, answer from the "
    "web_search results you already have and cite them; do not hunt for another fetcher."
)


def parse_reasoner_call(advice: str, tool_names) -> tuple[str, dict] | None:
    """The concrete `tool({...})` the reasoner recommended, if it named one.

    Measured 2026-10-27: the reasoner repeatedly gave the correct repair
    (`self_memory_search({"query": ..., "limit": 3})`, `ops_state({})`) and the
    fast model re-issued its old call anyway — advice the reasoner has already
    produced is advice the loop can execute on the model's behalf instead of
    hoping a 4B repeats it verbatim.
    """
    text = advice or ""
    names = set(tool_names or ())
    for m in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]{1,60})\s*\(", text):
        name = m.group(1)
        if name not in names:
            continue
        i = m.end()
        if i >= len(text) or text[i] != "{":
            continue
        depth = 0
        for j in range(i, len(text)):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        args = json.loads(text[i:j + 1])
                    except (ValueError, TypeError):
                        break
                    return (name, args) if isinstance(args, dict) else None
        return None
    return None


def scrub_orphan_think(text: str) -> str:
    """Remove a think tag the model emitted WITHOUT its pair.

    Measured 2026-10-05: aither-orchestrator opened its reply with a bare
    "</think>" (no "<think>"), so the paired-regex strip in stream_react never
    matched and the tag leaked into the answer text and the streamed tokens
    ("</think>" then "The code graph indicates..."). Orphans-only; the paired
    form is stripped by the regex before this runs.
    """
    text = text or ""
    for marker, _ in _CHANNEL_MARKERS:
        text = text.replace(marker, "")
    return text.replace("</think>", "").replace("<think>", "")


def missing_required_args(tool_def, parsed) -> list:
    """Required parameter names the parsed INPUT does not carry (empty = complete).

    Measured 2026-10-05: the 8B orchestrator reasoned the JSON inside <think> and
    emitted "INPUT: {}" outside it — 2/2 turns, three attempts each — and running
    the tool with no args produced a TypeError it could not recover from, even
    with ask_reasoner spelling the call out. The loop answers with the exact
    template instead; a concrete line is what the 8B can copy.
    """
    required = list(((getattr(tool_def, "parameters", None) or {}).get("required") or []))
    have = parsed if isinstance(parsed, dict) else {}
    return [r for r in required if r not in have]


def register_crystal_memory_tools(agent, crystal) -> int:
    """Give a crystal-bound agent model-callable memory: remember_fact + recall_facts.

    The crystal writes facts automatically on compaction and injects a recall block
    per turn, but until 2026-10-05 the MODEL could not save or query a fact itself —
    the awm store was write-only from the loop's perspective. These two tools open
    it, honestly: an unbound store or a raised store call returns an error object
    naming the reason, never an empty success. Returns the number of tools
    registered (2, or fewer when the registry refuses one).
    """
    registered = 0

    async def remember_fact(fact: str) -> str:
        fact = (fact or "").strip()
        if not fact:
            return json.dumps({"error": "empty_fact"})
        store = getattr(crystal, "store", None)
        if store is None:
            return json.dumps({"error": "awm_unbound", "degraded": list(
                crystal.telemetry.get("degraded", []))[:3]})
        meta: dict = {"src": "agent-tool", "ts": round(time.time(), 1)}
        # Embed the fact so recall ranks it by meaning: measured 2026-10-11, facts
        # saved here carried no vector and ranked by keyword overlap even with a
        # healthy embedder. An embedder fault falls back to a keyword-only row
        # (the crystal records the degrade), never a lost fact.
        vectors = getattr(crystal, "_vectors", None)
        if callable(vectors) and getattr(crystal, "embed", None) is not None:
            try:
                vec = (await vectors([fact]))[0]
                if vec:
                    meta["vec"] = vec
            except Exception as exc:  # noqa: BLE001 — keyword recall still works
                logger.warning("remember_fact: embedding failed, stored keyword-only: %s",
                               exc)
        try:
            # put_fact returns (ROUTE, degraded_reason) — "reconciled:<action>" or
            # "legacy" — not a key: labeling it "key" made the tool report
            # {"key": "legacy"} on a live turn and the model read that as an
            # identifier.
            route, degraded_reason = store.put_fact(fact, meta)
            out = {"ok": True, "route": route}
            if degraded_reason:
                out["degraded_reason"] = degraded_reason
            return json.dumps(out)
        except Exception as exc:  # noqa: BLE001 — a memory fault is reported, not raised
            return json.dumps({"error": type(exc).__name__, "message": str(exc)[:200]})

    remember_fact.__doc__ = (
        "Save one durable fact about this machine, project or task to long-term "
        "memory so future turns recall it. Pass the fact as a single sentence."
    )
    try:
        agent._tools.register(
            remember_fact,
            name="remember_fact",
            description=remember_fact.__doc__,
            intent_categories=["question", "analysis", "command"],
        )
        registered += 1
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to register remember_fact: %s", exc)

    async def recall_facts(query: str = "") -> str:
        try:
            facts = await crystal.recall_facts(query or "")
        except Exception as exc:  # noqa: BLE001 — report, never raise into the loop
            return json.dumps({"error": type(exc).__name__, "message": str(exc)[:200]})
        return json.dumps({
            "facts": list(facts or [])[:20],
            "degraded": list(crystal.telemetry.get("degraded", []))[:3],
        })

    recall_facts.__doc__ = (
        "Search long-term memory for facts this agent saved or crystallized "
        "earlier. Check it before re-deriving something already known."
    )
    try:
        agent._tools.register(
            recall_facts,
            name="recall_facts",
            description=recall_facts.__doc__,
            intent_categories=["question", "analysis"],
        )
        registered += 1
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to register recall_facts: %s", exc)

    return registered


def tool_result_failed(obs: str) -> bool:
    """True when a tool observation is a failure OR answered nothing.

    Failure: an ``error`` key, a non-zero ``exit_code``, a "(tool error: ...)" line.
    Nothing: a shell result whose stdout is empty or only a table header -- measured
    2026-10-05, ``Get-PSDrive C | Select-Object FreeSpace`` returned exit 0 with the
    header ``FreeSpace / ---------`` and no value (no such property), and the agent read
    that as success-shaped noise five times running.
    """
    text = (obs or "").strip()
    if not text or text.startswith("(tool error:"):
        return True
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return False
    if not isinstance(data, dict):
        return False
    if data.get("error"):
        return True
    if "exit_code" in data:
        if data.get("exit_code") not in (0, None):
            return True
        lines = [ln.strip() for ln in str(data.get("stdout", "")).splitlines() if ln.strip()]
        if not lines:
            return True
        if len(lines) <= 2 and set(lines[-1]) <= set("- "):
            return True  # a header row and its underline, no values
    return False


def announces_retry(text: str) -> bool:
    """True when ``text`` ends by announcing another attempt rather than answering."""
    tail = (text or "").strip()[-240:]
    return bool(tail) and bool(_ANNOUNCED_RETRY.search(tail))


# Patterns that indicate the user wants an action (not just conversation)
_ACTION_PATTERNS = re.compile(
    r'(?i)(?:read|write|edit|create|delete|search|find|list|run|execute|check|fix|'
    r'refactor|deploy|build|test|commit|push|pull|install|update|remove|send|fetch|'
    r'open|close|show\s+me\s+(?:the\s+)?(?:file|code|log|error))',
)


_CONVERSATIONAL_ACK_EXACT = frozenset((
    "thanks", "thank you", "thank u", "thx", "ty", "tysm", "tyvm", "cheers",
    "appreciate it", "much appreciated", "many thanks", "thanks a lot",
    "thanks so much", "thank you so much", "thank you very much",
    "ok", "okay", "k", "kk", "got it", "gotcha", "understood", "makes sense",
    "sounds good", "sounds great", "cool", "great", "awesome", "nice", "perfect",
    "wonderful", "excellent", "all set", "all good", "will do", "noted",
    "no thanks", "no thank you", "never mind", "nevermind", "nothing else",
    "that's all", "thats all", "i'm good", "im good", "we're good", "were good",
    "bye", "goodbye", "good bye", "see ya", "see you", "later", "take care",
    "hi", "hello", "hey", "yes", "yep", "yeah", "no", "nope", "sure",
))
_CONVERSATIONAL_ACK_PREFIXES = (
    "thanks ", "thank you ", "thx ", "got it ", "ok ", "okay ", "great ", "cool ",
    "awesome ", "perfect ", "bye ", "goodbye ", "that is all", "that's all",
    "thats all", "nothing else", "all done", "all good",
)
_TOOL_MATCH_STOPWORDS = frozenset((
    "the", "and", "for", "with", "that", "this", "from", "have", "has", "was",
    "were", "are", "you", "your", "can", "could", "would", "should", "will",
    "what", "where", "when", "who", "why", "how", "about", "into", "onto",
    "get", "set", "use", "using", "used", "give", "given", "return", "returns",
    "string", "number", "integer", "boolean", "object", "array", "value",
    "data", "info", "information", "item", "items", "input", "output", "result",
    "today", "please", "just", "some", "any", "all", "one", "two", "more",
    # Generic operational / inquiry terms that must not false-match unrelated
    # questions like "What is the status of the Japanese economy?" against tool
    # descriptions such as "Look up customer order status".
    "status", "state", "check", "checking", "look", "lookup", "find", "list",
    "show", "view", "search", "query", "fetch", "retrieve", "details", "detail",
    "summary", "current", "latest", "recent", "general", "help", "tell",
    "new", "old", "last", "next", "first", "update", "create", "delete",
    "remove", "send", "make", "run", "start", "stop", "read", "write", "edit",
    "open", "close", "add", "tool", "tools", "action", "actions", "request",
    "requests",
))


_ACK_NEW_REQUEST_RE = re.compile(
    r"(?i)\b(?:can\s+you|could\s+you|would\s+you|will\s+you|please|also|next|"
    r"now\s+(?:check|find|get|look|send|create|delete|update))\b"
)
_GENERAL_HOWTO_RE = re.compile(r"(?i)^\s*how\s+(?:do\s+i|can\s+i|would\s+i|to)\b")
_CODING_HINT_RE = re.compile(
    r"(?i)(?:file|code|repo|branch|commit|test|pytest|git|shell|script|directory|"
    r"folder|path|error|log|function|class|module|server|container|\.[a-z]{1,4}\b|[/\\])"
)
_ARITHMETIC_EXPR_RE = re.compile(
    r"(?i)\b\d+(?:\.\d+)?\s*(?:plus|minus|times|multiplied\s+by|divided\s+by|"
    r"mod|modulo|[+\-*/=^])\s*\d+(?:\.\d+)?\b"
)
_YEAR_PHRASE_RE = re.compile(
    r"(?i)\b(?:in|since|before|after|during|around|circa|year|born\s+in)\s+"
    r"(?:1[89]\d{2}|20\d{2})\b"
    r"|\bfrom\s+(?:1[89]\d{2}|20\d{2})\s+to\s+(?:1[89]\d{2}|20\d{2})\b"
)
_ID_PARAM_KEY_RE = re.compile(
    r"(?i)(?:^|_)(?:id|num|number|no|code|ref|order|ticket|invoice|case|"
    r"account|sku|tracking)(?:$|_)"
)
_UNIT_AFTER_NUM_RE = re.compile(
    r"(?i)^\s*(?:dollars?|cents?|usd|eur|gbp|km|mi|miles?|meters?|metres?|"
    r"feet|ft|cm|mm|kg|lbs?|oz|grams?|seconds?|secs?|minutes?|mins?|hours?|"
    r"hrs?|days?|weeks?|months?|years?|percent|%)\b"
)
_PREFIXED_ID_RE = re.compile(r"(?:#\d+|\b[A-Z]{2,}-\d+\b)")
_FOUR_DIGIT_NUM_RE = re.compile(r"\b\d{4,}\b")
_SHORT_NUM_RE = re.compile(r"\b\d{2,3}\b")


def _is_conversational_ack(message: str) -> bool:
    """Return True for pure acknowledgments, thanks, greetings, or sign-offs (N58).

    Prevents N44 reused-session tool steering from forcing a tool call when the
    user replies "Thanks", "Thanks for checking!", or "Thanks, that is all for today.".
    """
    raw = (message or "").strip()
    if not raw or "?" in raw or any(ch.isdigit() for ch in raw):
        return False
    norm = re.sub(r"[^a-z0-9'\s]+", " ", raw.lower()).strip()
    norm = re.sub(r"\s+", " ", norm)
    if not norm:
        return True
    if norm in _CONVERSATIONAL_ACK_EXACT:
        return True
    words = norm.split()
    if (
        len(words) <= 10
        and any(norm.startswith(p) for p in _CONVERSATIONAL_ACK_PREFIXES)
        and not _ACK_NEW_REQUEST_RE.search(raw)
    ):
        return True
    return False


def _message_matches_user_tools(
    message: str,
    tools_schema: list[dict] | None,
    user_tools: set[str] | frozenset[str],
) -> bool:
    """Return True when ``message`` plausibly targets one of ``user_tools`` (N58).

    Prevents N44 reused-session tool steering from forcing ``tool_choice=required``
    on unrelated questions (e.g. "What is the capital of Japan?", "How do I build a
    birdhouse?", or arbitrary 3-digit numbers like "250").
    """
    raw = (message or "").strip()
    if not raw or not user_tools or not tools_schema:
        return False
    msg_tokens = {
        t for t in re.findall(r"[a-z0-9]{3,}", raw.lower())
        if t not in _TOOL_MATCH_STOPWORDS
    }
    tool_tokens: set[str] = set()
    has_param = False
    for entry in tools_schema:
        fn = entry.get("function") if isinstance(entry, dict) else None
        if not isinstance(fn, dict):
            continue
        name = str(fn.get("name") or "")
        if name not in user_tools:
            continue
        parts = [name.replace("_", " ").replace("-", " "), str(fn.get("description") or "")]
        params = fn.get("parameters") or {}
        props = params.get("properties") if isinstance(params, dict) else None
        if isinstance(props, dict) and props:
            has_param = True
            for pname, pdef in props.items():
                parts.append(str(pname).replace("_", " ").replace("-", " "))
                if isinstance(pdef, dict) and pdef.get("description"):
                    parts.append(str(pdef["description"]))
        for tok in re.findall(r"[a-z0-9]{3,}", " ".join(parts).lower()):
            if tok not in _TOOL_MATCH_STOPWORDS:
                tool_tokens.add(tok)
    if msg_tokens & tool_tokens:
        return True
    if has_param and re.search(r"(?:#\d+|\b[A-Z]{2,}-\d+\b)", raw):
        return True
    return False


def _iter_arg_scalars(obj: Any, key: str = "") -> list[tuple[str, str]]:
    """Flatten tool call argument payloads into ``(key, value_str)`` pairs."""
    pairs: list[tuple[str, str]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            pairs.extend(_iter_arg_scalars(v, str(k)))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            pairs.extend(_iter_arg_scalars(item, key))
    elif obj is not None:
        pairs.append((key, str(obj)))
    return pairs


def _is_followup_id_reference(
    message: str,
    prior_traces: list[dict] | None,
    user_tools: set[str] | frozenset[str] | None = None,
) -> bool:
    """Return True when the prior tool call took a numeric ID and ``message``
    references another numeric ID (e.g. "What about 9246?").

    Excludes arithmetic expressions ("What is 250 plus 300?", "250 times 3"),
    explicit calendar year phrases ("In 1995 we visited Rome."), and pure
    conversational acknowledgments.
    """
    raw = (message or "").strip()
    if not raw or not prior_traces or _is_conversational_ack(raw):
        return False
    if _ARITHMETIC_EXPR_RE.search(raw):
        return False

    # Inspect the most recent prior turn that invoked a matching tool.
    last_calls: list[dict] = []
    for trace in reversed(prior_traces):
        if not isinstance(trace, dict):
            continue
        calls = trace.get("calls") or []
        matching = [
            c for c in calls
            if isinstance(c, dict)
            and (not user_tools or c.get("name") in user_tools)
        ]
        if matching:
            last_calls = matching
            break
    if not last_calls:
        return False

    prior_took_4digit = False
    prior_took_short_id = False
    for call in last_calls:
        raw_args = call.get("arguments")
        parsed: Any = raw_args
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
            except (ValueError, TypeError):
                parsed = raw_args
        for k, val in _iter_arg_scalars(parsed):
            if _FOUR_DIGIT_NUM_RE.search(val) or _PREFIXED_ID_RE.search(val):
                prior_took_4digit = True
            elif _ID_PARAM_KEY_RE.search(k) and _SHORT_NUM_RE.search(val):
                prior_took_short_id = True

    if not (prior_took_4digit or prior_took_short_id):
        return False

    cleaned = _YEAR_PHRASE_RE.sub(" ", raw)
    if _PREFIXED_ID_RE.search(cleaned):
        return True
    if _FOUR_DIGIT_NUM_RE.search(cleaned):
        return True
    if prior_took_short_id and len(cleaned.split()) <= 12:
        for match in _SHORT_NUM_RE.finditer(cleaned):
            if not _UNIT_AFTER_NUM_RE.match(cleaned[match.end():]):
                return True
    return False


def _should_steer_tool_use(
    message: str,
    tool_choice: str | dict | None,
    *,
    tools_schema: list[dict] | None = None,
    user_tools: set[str] | frozenset[str] | None = None,
    prior_traces: list[dict] | None = None,
) -> bool:
    """Determine if we should retry with tool-steering on turn 1.

    Only steers when: tool_choice was explicitly set, OR the message
    contains action verbs relevant to the available tools, OR the message is a
    numeric-ID follow-up to a previous turn's ID-taking tool call.
    Pure acknowledgments ("Thanks for checking!") and unrelated questions
    ("How do I build a birdhouse?", "What is the status of the Japanese economy?")
    should NOT trigger steering.
    """
    if tool_choice and tool_choice != "auto":
        return True
    if _is_conversational_ack(message):
        return False
    if tools_schema and user_tools:
        offered = {
            str((entry.get("function") or {}).get("name") or "")
            for entry in tools_schema
            if isinstance(entry, dict)
        }
        offered.discard("")
        # When the agent only exposes custom user tools, require domain relevance
        # or a numeric-ID follow-up to a prior tool call.
        if offered and offered <= set(user_tools):
            return (
                _message_matches_user_tools(message, tools_schema, user_tools)
                or _is_followup_id_reference(message, prior_traces, user_tools)
            )
    if _GENERAL_HOWTO_RE.search(message or "") and not _CODING_HINT_RE.search(message or ""):
        return False
    return bool(_ACTION_PATTERNS.search(message))
_conversations_store = None


def _get_conversations():
    """Lazy-load the global ConversationStore."""
    global _conversations_store
    if _conversations_store is None:
        from adk.conversations import get_conversation_store
        _conversations_store = get_conversation_store()
    return _conversations_store


def _get_session_artifacts(session_id: str) -> list:
    """Get artifacts collected for a session."""
    try:
        from adk.artifacts import get_registry
        return get_registry().get(session_id)
    except Exception:
        return []


def _intent_matches_categories(intent_type: str, categories: list[str]) -> bool:
    """Check if an intent matches any of the tool's intent categories.

    Matching rules:
    - If categories is empty, the tool is available for all intents (fail-open).
    - Otherwise, check if intent_type matches any category (case-insensitive).
    - 'DEFAULT' intent matches all unmarked tools (category is empty).
    """
    if not categories:
        return True
    intent_normalized = (intent_type or "").strip().lower()
    # DEFAULT means "the classifier could not tell" -- it must NOT filter.
    #
    # The docstring above has always said DEFAULT matches unmarked tools, and
    # the code implemented only half of that: a tool with NO categories passed,
    # a tool WITH categories was dropped. DEFAULT is what coarse_code_intent
    # returns for most real input -- measured 2026-08-22, both "what is in the
    # news today" AND "search the web for AI news" classify as DEFAULT -- so the
    # agent's web and file tools were invisible to the model on almost every
    # turn. Asked to list its tools it named 4 of 13.
    #
    # The user-visible symptom was the agent saying "I don't have direct web
    # search capability" while web_search was registered, bound and working. A
    # capability filtered out of the prompt is indistinguishable from one that
    # does not exist.
    if intent_normalized in ("", "default"):
        return True
    return any(cat.strip().lower() == intent_normalized for cat in categories)


def _filter_tools_by_intent(
    tools_list: list[ToolDef],
    intent_type: str | None = None,
) -> list[ToolDef]:
    """Filter tools by intent type.

    Fail-open: if intent_type is None/empty, return all tools (current behavior).
    Otherwise, filter by matching intent_categories.
    """
    if not intent_type:
        return tools_list
    return [
        t for t in tools_list
        if _intent_matches_categories(intent_type, getattr(t, "intent_categories", []))
    ]


def _normalize_messages_for_llm(messages: list[Message]) -> list[Message]:
    """Normalize a message list before handing it to any LLM provider.

    Enforces three structural invariants:
    1. Empty non-assistant messages carrying no tool metadata are dropped.
    2. All leading ``system`` messages are merged into index 0; any ``system``
       message appearing after the conversation has started is demoted to
       ``user`` so strict Jinja templates (Bonsai/Qwen on llama.cpp / vLLM,
       DeepSeek) never reject a non-index-0 ``system`` role with HTTP 400/500.
    3. Consecutive ``user`` messages with plain string content (and no tool
       metadata) are merged so alternating-role templates stay valid.
    """
    normalized: list[Message] = []
    started = False
    for msg in messages:
        if (not msg.content and msg.role != "assistant"
                and not msg.tool_calls and not msg.tool_call_id):
            continue
        role = msg.role
        if role == "system":
            if started:
                role = "user"
            elif normalized:
                prev = normalized[-1]
                if isinstance(prev.content, str) and isinstance(msg.content, str):
                    sep = "\n\n" if (prev.content and msg.content) else ""
                    normalized[-1] = Message(
                        role="system",
                        content=(prev.content or "") + sep + (msg.content or ""),
                    )
                    continue
                if isinstance(prev.content, list) and isinstance(msg.content, str):
                    normalized[-1] = Message(
                        role="system",
                        content=[*prev.content, {"type": "text", "text": msg.content}],
                    )
                    continue
                if isinstance(prev.content, str) and isinstance(msg.content, list):
                    normalized[-1] = Message(
                        role="system",
                        content=([{"type": "text", "text": prev.content}] if prev.content else []) + list(msg.content),
                    )
                    continue
                if isinstance(prev.content, list) and isinstance(msg.content, list):
                    normalized[-1] = Message(
                        role="system",
                        content=[*prev.content, *msg.content],
                    )
                    continue
                normalized[-1] = Message(
                    role="system",
                    content=f"{prev.content}\n\n{msg.content}",
                )
                continue
        else:
            started = True

        if (normalized and role == "user" and normalized[-1].role == "user"
                and not msg.tool_call_id and not normalized[-1].tool_calls
                and not msg.content_blocks and not normalized[-1].content_blocks
                and isinstance(normalized[-1].content, str)
                and isinstance(msg.content, str)):
            normalized[-1] = Message(
                role="user",
                content=(normalized[-1].content or "") + "\n" + (msg.content or ""),
            )
            continue

        if role != msg.role:
            normalized.append(Message(
                role=role,
                content=msg.content,
                name=msg.name,
                tool_call_id=msg.tool_call_id,
                tool_calls=msg.tool_calls,
                content_blocks=msg.content_blocks,
                reasoning=msg.reasoning,
            ))
        else:
            normalized.append(msg)
    return normalized


def _build_knowledge_graph(
    agent_name: str,
    tool_calls_made: list[str],
    memory_recalls: set[str],
    sources_touched: set[str],
    session_id: str,
) -> dict:
    """Build a knowledge graph from turn metadata.

    Returns a dict with 'nodes' and 'edges' suitable for SSE emission.
    Matches the shape Genesis emits: {nodes: [{id, type, label, weight}],
    edges: [{from, to, rel, weight}]}.
    """
    nodes = []
    edges = []
    node_ids = set()

    # Add user node
    user_id = f"user_{session_id[:8]}" if session_id else "user_anon"
    nodes.append({
        "id": user_id,
        "type": "user",
        "label": "User",
        "weight": 1.0,
    })
    node_ids.add(user_id)

    # Add agent node
    agent_id = f"agent_{agent_name}".lower()
    nodes.append({
        "id": agent_id,
        "type": "agent",
        "label": agent_name.replace("_", " ").title(),
        "weight": 1.0,
    })
    node_ids.add(agent_id)

    # Edge: user → agent
    edges.append({
        "from": user_id,
        "to": agent_id,
        "rel": "asks",
        "weight": 1.0,
    })

    # Add tool nodes (capped at 20)
    for i, tool_name in enumerate(sorted(list(set(tool_calls_made)))[:20]):
        # Strip circuit_break/blocked/denied suffixes added during execution
        tool_clean = tool_name.split("[")[0]
        tool_id = f"tool_{tool_clean}".lower()
        if tool_id not in node_ids:
            nodes.append({
                "id": tool_id,
                "type": "tool",
                "label": tool_clean.replace("_", " ").title(),
                "weight": 0.8,
            })
            node_ids.add(tool_id)

        # Edge: agent → tool
        edges.append({
            "from": agent_id,
            "to": tool_id,
            "rel": "calls",
            "weight": 0.8,
        })

    # Add memory nodes (capped at 10)
    for mem_key in sorted(list(memory_recalls))[:10]:
        mem_id = f"memory_{mem_key}".lower()
        if mem_id not in node_ids:
            nodes.append({
                "id": mem_id,
                "type": "memory",
                "label": mem_key.replace("_", " ").title(),
                "weight": 0.7,
            })
            node_ids.add(mem_id)

        # Edge: agent → memory
        edges.append({
            "from": agent_id,
            "to": mem_id,
            "rel": "recalls",
            "weight": 0.7,
        })

    # Add source nodes (capped at 10)
    for source in sorted(list(sources_touched))[:10]:
        src_id = f"source_{source}".lower()
        if src_id not in node_ids:
            nodes.append({
                "id": src_id,
                "type": "source",
                "label": source.replace("_", " ").title()[:50],
                "weight": 0.6,
            })
            node_ids.add(src_id)

        # Edge: agent → source
        edges.append({
            "from": agent_id,
            "to": src_id,
            "rel": "reads",
            "weight": 0.6,
        })

    return {"nodes": nodes[:40], "edges": edges[:60]}


@dataclass
class AgentResponse:
    """Response from an agent interaction."""
    content: str
    model: str = ""
    tokens_used: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0
    tool_calls_made: list[str] = field(default_factory=list)
    artifacts: list[dict] = field(default_factory=list)
    session_id: str = ""
    finish_reason: str = "stop"
    effort_level: int = 0
    cache_status: str = ""
    cache_read_tokens: int = 0
    prompt_cache_hit_tokens: int = 0
    # Advisor-tool usage (Opus sub-inference), summed across this turn's ReAct
    # loop so callers can meter the advisor apart from the executor.
    advisor_calls: int = 0
    advisor_input_tokens: int = 0
    advisor_output_tokens: int = 0
    # Human-in-the-loop: set when the turn paused awaiting tool approval. ``pending`` =
    # the gated tool calls the customer must allow/deny before the turn can continue.
    requires_action: bool = False
    pending: list[dict] = field(default_factory=list)



_AGENT_CREDENTIAL_TTL_S = 900
_WEB_SEARCH_BUILTIN_NAMES: frozenset[str] = frozenset({
    "web_search",
    "web_fetch",
    "quarantine_fetch",
})
_LOCAL_FIRST_BACKENDS: frozenset[str] = frozenset({
    "llamacpp",
    "bonsai-local",
    "bonsai",
    "ollama",
    "lmstudio",
    "awzeal",
    "picolm",
    "local",
})


class AitherAgent:
    """An AI agent with identity, tools, memory, and LLM access.

    Usage:
        agent = AitherAgent("atlas")
        response = await agent.chat("What's the project status?")

        # With custom tools (external web_search is disabled by default for privacy;
        # pass allow_web_search=True or set AITHER_ALLOW_WEB_SEARCH=1 to opt in)
        agent = AitherAgent("demiurge", tools=[my_tool_registry])

        # With specific LLM
        agent = AitherAgent("lyra", llm=LLMRouter(provider="openai", api_key="sk-..."))

        # Share memory across sessions (sessions are isolated by default for privacy;
        # pass shared_memory=True or set AITHER_CROSS_SESSION_MEMORY=1 to recall facts
        # written in earlier sessions)
        agent = AitherAgent("atlas", shared_memory=True)
    """

    def __init__(
        self,
        name: str | None = None,
        identity: str | Identity | None = None,
        llm: LLMRouter | None = None,
        tools: list[ToolRegistry] | ToolRegistry | None = None,
        memory: Memory | None = None,
        config: Config | None = None,
        system_prompt: str | None = None,
        phonehome: bool = False,
        builtin_tools: bool = True,
        load_packs: bool = False,
        user_mcp: bool = True,
        memory_maintenance: bool = False,
        routines: bool = False,
        background_tools: bool = False,
        loop_policy: "LoopPolicy | None" = None,
        crystal: "Crystal | None" = None,
        tool_grants: "dict | None" = None,
        credential_grants: "list | None" = None,
        sandbox_only: bool = False,
        office_a2a: bool | None = None,
        fusion_preset: str | None = None,
        prefix_cache_stable: bool = True,
        shared_memory: bool = False,
        allow_web_search: bool | None = None,
    ):
        self.fusion_preset = str(fusion_preset).strip().lower() if fusion_preset else None
        if self.fusion_preset == "standard":
            self.fusion_preset = "balanced"
        self.fusion_policy: Any = None
        self.prefix_cache_stable = bool(prefix_cache_stable)
        self.shared_memory = bool(shared_memory)
        self._allow_web_search: bool | None = (
            None if allow_web_search is None else bool(allow_web_search)
        )
        self._session_sys_prefix: dict[str, str] = {}
        self._session_sys_additions: dict[str, tuple[str, ...]] = {}
        self._session_tool_sels: dict[str, Any] = {}
        self._session_tool_traces: dict[str, list[dict[str, Any]]] = {}
        self.sandbox_only = bool(sandbox_only)
        if self.sandbox_only:
            builtin_tools = False
            user_mcp = False
            load_packs = False
            memory_maintenance = False
            routines = False
            background_tools = False
        self._builtin_tools = bool(builtin_tools)
        self.config = config or Config.from_env()
        if self.fusion_preset:
            _virtual_fusion_model = f"aither-fusion-{self.fusion_preset}"
            if hasattr(self.config, "model") and (config is None or not getattr(self.config, "model", None)):
                self.config.model = _virtual_fusion_model
            elif hasattr(self.config, "model"):
                self.config.model = _virtual_fusion_model
            try:
                from lib.fusion_service import TenantFusionPolicy
                self.fusion_policy = TenantFusionPolicy.from_preset(self.fusion_preset)
            except Exception:
                self.fusion_policy = {
                    "preset": self.fusion_preset,
                    "allow_cloud_egress": self.fusion_preset != "sovereign",
                    "local_only": self.fusion_preset == "sovereign",
                }
        # Opt-in loop policy (adk.loop_policy.LoopPolicy): the four measured nudges
        # that turn exploration into a landed, verified edit. None = off; the
        # ruler's promotion rule decides when it becomes the default.
        self.loop_policy = loop_policy
        # Opt-in crystal (adk.crystal.Crystal, orchestration spec section 8): context
        # is memory, not a window. Compaction WRITES its facts to awm; every turn
        # starts by RECALLING them (+ code-graph symbols). None = off.
        self.crystal = crystal
        # Universal Proactive A2A Office (adk.office_blackboard): when enabled
        # via argument, AITHER_OFFICE_A2A=1, or awsettings `office.enabled=true`,
        # concurrent local roster spirits (Lyra, Atlas, Ignis, Athena, Vera)
        # watch this agent's work and inject proactive briefs + pre-reply audits.
        if office_a2a is None:
            try:
                from adk.office_blackboard import load_office_settings
                self.office_a2a = bool(load_office_settings().get("enabled", False))
            except Exception:
                self.office_a2a = False
        else:
            self.office_a2a = bool(office_a2a)
        self.office_blackboard: Any = None
        # Per-agent tool grants (agent.yaml: tool_grants: {gateway_deny: [...]}) —
        # the agent-level plane of the host deny list; the server unions both.
        self.tool_grants = dict(tool_grants or {})
        #: Secrets / Strata this agent may touch (``secret:<name>``, ``secret-rw:<name>``,
        #: ``secret:ws/<workspace>/<key>``, ``strata:<path>/*``). When set, EVERY tool call
        #: -- from chat, run, stream_react, stream_respond, swarm or a routine -- runs under
        #: a credential naming exactly these (``_wrap_tools_with_agent_credential``), so the
        #: vault client sends that and never the owner's login. Minting failure fails the
        #: tool call. Other in-process code can still read the login store: this narrows
        #: the vault/secret plane, it is not a process sandbox.
        self.credential_grants = list(credential_grants or [])

        # Identity
        if isinstance(identity, Identity):
            self._identity = identity
        elif isinstance(identity, str):
            self._identity = load_identity(identity)
        elif name:
            self._identity = load_identity(name)
        else:
            self._identity = Identity(name="assistant")

        self.name = name or self._identity.name
        self._system_prompt = system_prompt
        if self.crystal is None:
            # `adk run --crystal SCOPE` exports ADK_CRYSTAL_SCOPE; unset = no crystal.
            from adk.crystal import crystal_from_env
            self.crystal = crystal_from_env(self.name)

        # Default persona from the discovered brain PACK — but ONLY when the pack's
        # declared `identity:` matches THIS agent. This makes the shipped default
        # pack (adk/packs/aither) drive the aither agent's persona, WITHOUT
        # hijacking a specialized named agent (e.g. a 'hydra' agent must not adopt
        # a discovered aither/aitherium pack's prompt). An explicit system_prompt
        # always wins; this only fills the base when none was given.
        self._brain_pack_prompt: str | None = None
        if not self._system_prompt:
            self._brain_pack_prompt = self._load_matching_brain_pack_prompt()

        # License gate: verify agent is licensed and custom agents are allowed
        self._check_agent_license(load_packs)

        # Resolve the entitlement manager once (free COMMUNITY tier by default).
        # Used below to cap effort, fence off auto-neurons/swarm, and apply the
        # free-tier monthly token limit. Non-fatal — defaults to unrestricted if
        # the licensing module is somehow unavailable.
        self._license = None
        try:
            from adk.licensing import get_license_manager
            self._license = get_license_manager()
        except Exception:
            pass

        # LLM — auto-detect Elysium if no local backend and API key present
        self.llm = llm or LLMRouter(
            config=self.config,
            model=(f"aither-fusion-{self.fusion_preset}" if self.fusion_preset else None),
        )
        self._elysium_connected = False
        if not llm:
            self._try_elysium_fallback()

        # Tools
        self._tools = ToolRegistry()
        self._tools.agent_name = self.name  # stamped on captured tool-call rows
        # Names of ALL developer-supplied tools (passed via tools=[...] or @agent.tool),
        # always offered on Turn 1 without needing load_tools (N3 / P1-4).
        self._user_tool_names: set[str] = set()
        if self.credential_grants:
            self._wrap_tools_with_agent_credential()
        if getattr(self, "crystal", None) is not None:
            # Model-callable memory exists only where a crystal (and thus a real
            # fact store) is bound; the tools report store faults instead of
            # pretending an empty answer.
            register_crystal_memory_tools(self, self.crystal)
        if tools:
            items = tools if isinstance(tools, (list, tuple, set)) else [tools]
            for item in items:
                if isinstance(item, ToolRegistry):
                    for td in item.list_tools():
                        self._tools._tools[td.name] = td
                        if td.name:
                            self._user_tool_names.add(str(td.name))
                elif isinstance(item, ToolDef):
                    self._tools._tools[item.name] = item
                    if item.name:
                        self._user_tool_names.add(str(item.name))
                elif callable(item):
                    td = self._tools.register(item)
                    tname = getattr(td, "name", None) or getattr(item, "__name__", "")
                    if tname:
                        self._user_tool_names.add(str(tname))

        # Code locator — one indexed lookup instead of a grep chain (measured 83%
        # localization-token saving on the fleet monorepo). Registers the locate_code
        # tool ONLY when AITHER_CODE_LOCATOR=1 or AITHER_CODEGRAPH_URL is configured;
        # otherwise a pure no-op. Non-fatal.
        if not self.sandbox_only:
            try:
                from adk.code_locator import register_locator_tool
                register_locator_tool(self)
            except Exception:
                pass

        # Memory
        self.memory = memory or Memory(agent_name=self.name)
        if self.sandbox_only and self.memory is not None:
            self.memory._spirit_enabled = False
            self.memory._fleet_enabled = False

        # Metering (per-agent token & cost tracking)
        self.meter = get_meter(self.name)

        # Apply the licensed monthly token ceiling — BUT ONLY to Aitherium-proxied
        # inference (our metered gateway). BYO keys (anthropic/openai/deepseek) and
        # local backends (llamacpp/vllm/localhost) are NEVER capped because the user
        # pays for their own inference. This is the critical fix for the consumer
        # launch: community tier cap (100k/mo) applies ONLY to our gateway, not to
        # self-hosted or user-supplied API keys.
        #
        # Caps apply to EXACTLY ONE backend: Aitherium's metered cloud gateway
        # (provider="gateway"), where we pay for the inference. Every other
        # backend — BYO API keys (anthropic/openai/deepseek/groq/…), local
        # runtimes (vllm/llamacpp/lmstudio), and any unknown/custom
        # OpenAI-compatible endpoint — is the user's own inference and is NEVER
        # capped. This is the inverse of an allowlist: we uncap by default and
        # only the gateway opts INTO a cap, so a self-hosted/BYO agent can never
        # be bricked by a community-tier limit it never agreed to.
        self._provider_name = getattr(self.llm, "provider_name", "unknown")
        self._metered_gateway = is_metered_backend(self._provider_name)
        try:
            # Mark the meter with backend provenance — metering enforces caps
            # ONLY when this is "gateway" (see adk.metering.is_metered_backend).
            self.meter._backend_type = self._provider_name

            if self._metered_gateway:
                # Aitherium-proxied inference: apply the licensed monthly ceiling
                # (community = 100k/mo) as the organic upgrade pull. Honors the
                # explicit AITHER_LICENSE_ENFORCE=0 opt-out.
                if self._license is not None and self._license._enforced():
                    _cap = int(self._license.license.entitlements.monthly_token_limit)
                    if _cap > 0:
                        self.meter._quota.monthly_limit = _cap
            else:
                # Self-hosted / BYO / local / unknown — drop every token cap.
                self.meter._quota.monthly_limit = 0
                self.meter._quota.daily_limit = 0
                self.meter._quota.hourly_limit = 0
                self.meter._quota.cost_limit_usd = 0
                logger.debug(
                    "Agent '%s' using %s backend — all token caps disabled "
                    "(user pays their own inference)",
                    self.name, self._provider_name,
                )
        except Exception:
            pass

        # Session
        self._session_id = str(uuid.uuid4())[:8]

        # Introspection ring buffer — records every tool call this agent made.
        # Powers the `self_*` tools so an agent can answer "what did I just do?"
        # honestly instead of hallucinating. Capped to bound memory; oldest evicted.
        self._introspection: deque[dict] = deque(maxlen=200)
        self._files_touched: dict[str, dict] = {}  # path -> {first, last, ops}

        # Phonehome
        self._phonehome = phonehome or self.config.phonehome_enabled

        # Safety (IntakeGuard) — non-fatal
        self._safety = None
        try:
            from adk.safety import IntakeGuard
            self._safety = IntakeGuard()
        except Exception:
            pass

        # Context manager (token-aware truncation) — non-fatal
        self._context_mgr = None
        try:
            from adk.context import ContextManager
            # `max_context: 0` is documented "let model decide" — so ASK the
            # model instead of substituting 8000. Every OpenAI-compatible
            # backend advertises its window (vLLM /v1/models max_model_len,
            # llama.cpp /props n_ctx), and an agent that guesses is wrong in
            # both directions silently: too small truncates context it was
            # allowed to keep, too large makes the BACKEND truncate the answer
            # with no error. Discovery also reads the advertised `root`, so a
            # bare alias like `aither-orchestrator` still resolves to
            # Nemotron-8B-AWQ-4bit — i.e. quantization and thinking-model
            # status come from the endpoint rather than from a name.
            max_tokens = self.config.max_context
            if not max_tokens:
                try:
                    from adk.model_capabilities import discover
                    caps = discover(
                        getattr(self.config, "llm_base_url", "") or "",
                        getattr(self.config, "model", "") or "",
                    )
                    max_tokens = caps.context_window
                    logger.info("[capabilities] %s", caps.describe())
                    # Compaction budgets against THIS, not the model-name table: the
                    # table pins bonsai at 16,384, so a server relaunched with a larger
                    # window (-c 131072 --kv-unified, 2026-09-22) was never used.
                    if caps.discovered:
                        self._context_limit_discovered = int(caps.context_window)
                except Exception:
                    max_tokens = 65536    # last resort, never crush modern 128K-1M models to 8K
            self._context_mgr = ContextManager(max_tokens=max_tokens)
        except Exception:
            pass

        # Event emitter — non-fatal
        self._events = None
        try:
            from adk.events import get_emitter
            self._events = get_emitter()
        except Exception:
            pass

        # Graph memory (knowledge graph with embeddings) — non-fatal.
        # Opt-out via AITHER_GRAPH_MEMORY=false (N62).
        self._graph = None
        if not self.sandbox_only:
            try:
                from adk.graph_memory import GraphMemory, graph_memory_enabled
                if graph_memory_enabled():
                    self._graph = GraphMemory(agent_name=self.name)
            except Exception:
                pass

        # Typed-activation memory — authority-ranked recall + decision
        # constraints + supersession over the local KV memory. Opt-out via
        # AITHER_TYPED_MEMORY=false. Non-fatal.
        self._typed = None
        if os.getenv("AITHER_TYPED_MEMORY", "true").lower() not in ("false", "0", "no"):
            try:
                from adk.typed_memory import TypedMemory
                self._typed = TypedMemory(self.memory)
            except Exception:
                pass

        # Continual-learning skills — recall relevant skills BEFORE acting, extract +
        # save a skill AFTER a successful multi-tool run. Opt-out via AITHER_SKILLS=false.
        self._skills = None
        if not self.sandbox_only and os.getenv("AITHER_SKILLS", "true").lower() not in ("false", "0", "no"):
            try:
                from adk.skills import SkillExtractor, SkillStore
                self._skills = SkillStore()
                self._skill_extractor = SkillExtractor()
            except Exception:
                self._skills = None

        # World model faculty — per-agent learned predictor, gated by AITHER_AGENT_WM env.
        # Never affects turn outcome (shadow/steer modes are separate; default off).
        # Non-fatal: lazy load on first use, exception-safe.
        self._wm = None
        self._wm_stage = "cold"
        self._wm_turns = 0
        self._wm_prev_state = None
        if not self.sandbox_only:
            try:
                from adk.worldmodel import get_world_model
                self._wm = get_world_model(self.name)
            except Exception:
                pass

        # Neuron auto-fire (context gathering before LLM) — non-fatal.
        # GATED: proactive context gathering is a paid-tier capability. Free
        # (COMMUNITY) agents call tools explicitly instead of pre-firing them.
        self._auto_neurons = None
        _auto_neurons_ok = (not self.sandbox_only) and (self._license is None or self._license.can_use_auto_neurons())
        if _auto_neurons_ok:
            try:
                from adk.neurons import AutoNeuronFire
                self._auto_neurons = AutoNeuronFire(agent=self)
            except Exception:
                pass

        # Strata unified storage — lazy init via property
        self._strata = None

        # Built-in tools — non-fatal
        if builtin_tools:
            try:
                from adk.builtin_tools import register_builtin_tools
                register_builtin_tools(self)
            except Exception:
                pass

        # Full-duplex background tools (opt-in, off by default): bg_start wraps any
        # registered tool so a slow call outlives the step that launched it, and its
        # result reaches the next model step (adk.background_tasks). None = off.
        # AITHER_BACKGROUND_TOOLS=1 turns it on for every agent a process builds (the
        # harness daemon sets it), so no call site has to thread the flag through.
        self.background_tools = (not self.sandbox_only) and (
            bool(background_tools)
            or os.environ.get("AITHER_BACKGROUND_TOOLS", "").strip().lower() in ("1", "true", "yes", "on")
        )
        self._background = None
        if self.background_tools:
            try:
                from adk.background_tasks import (
                    BackgroundTasks,
                    register_background_tools,
                )

                self._background = BackgroundTasks()
                register_background_tools(self, self._background)
            except Exception as exc:  # noqa: BLE001 -- the turn runs without them
                logger.warning("background tools unavailable: %s", exc)
                self._background = None

        # Persona fragments collected from licensed packs
        self._pack_persona_fragments: list[str] = []

        if not self.sandbox_only:
            # App proxy tools — register HTTP proxy tools from ADK_APP_PROXY_URL
            try:
                from adk.app_proxy_tools import register_app_proxy_tools
                register_app_proxy_tools(self)
            except ImportError:
                pass
            except Exception as exc:
                logger.debug("App proxy tool registration failed: %s", exc)

            # Tool packs from config — non-fatal
            # Sources (in priority): specialist identity YAML tools.packs (keeps per-spirit
            # packs focused instead of loading all config.required_packs), config.required_packs,
            # raw tools.packs, default identity YAML tools.packs, AITHER_TOOL_PACKS env
            _id_raw = getattr(self._identity, "raw", None)
            _id_packs = ((_id_raw.get("tools") or {}).get("packs") or []) if isinstance(_id_raw, dict) else []
            _id_name = str(getattr(self._identity, "name", "") or "").strip().lower()
            if _id_packs and _id_name not in ("", "aither", "adk-daemon", "adk-agent"):
                config_packs: list[str] = list(_id_packs)
            else:
                config_packs = list(getattr(self.config, "required_packs", None) or [])
            if not config_packs:
                _raw = getattr(self.config, "raw", None)
                if isinstance(_raw, dict):
                    config_packs = (_raw.get("tools") or {}).get("packs") or []
            if not config_packs and _id_packs:
                config_packs = list(_id_packs)
            if not config_packs:
                env_packs = os.environ.get("AITHER_TOOL_PACKS", "")
                if env_packs:
                    config_packs = [p.strip() for p in env_packs.split(",") if p.strip()]
            # Creator mode: standard interactive agents (builtin_tools=True) have
            # creator mode ON by default when AITHER_CREATOR_MODE is unset;
            # aw_pack_on and aw_pack_publish remain strictly approval-gated.
            # Set AITHER_CREATOR_MODE=0/false/off to disable explicitly.
            # Bare agents (builtin_tools=False) stay opt-in via AITHER_CREATOR_MODE=1.
            _creator_env = os.environ.get("AITHER_CREATOR_MODE", "").strip().lower()
            if _creator_env in ("1", "true", "yes", "on"):
                _creator_on = True
            elif _creator_env in ("0", "false", "no", "off"):
                _creator_on = False
            else:
                _creator_on = bool(builtin_tools)
            if _creator_on:
                from adk.creator import enable_creator
                enable_creator(self)

            if config_packs:
                try:
                    from adk.builtin_tools import register_tool_packs
                    register_tool_packs(self, pack_ids=config_packs)
                    self._collect_pack_persona_fragments(config_packs)
                except ImportError:
                    pass

            # Auto-discover packs from ~/.aitheros/packs/ — opt-in via load_packs=True
            if load_packs and not config_packs:
                try:
                    self._load_discovered_packs()
                except Exception as exc:
                    logger.debug("Auto pack discovery failed: %s", exc)

        # ── The user's OWN MCP servers ───────────────────────────────────
        # Until this existed, every MCP path in the package pointed outward:
        # MCPBridge talks to our gateway, cli.py writes us into other people's
        # editor configs, and mcp_stdio.py runs this agent AS a server. So a
        # self-hoster could extend the agent with a Python tool pack and
        # nothing else -- its capabilities were bounded by what we shipped.
        #
        # Reads the `mcpServers` shape Claude Code and Cursor already use, and
        # is a no-op when no config exists, which is the ordinary case. Placed
        # BEFORE _filter_unavailable_tools() deliberately: a user's tool passes
        # the same readiness filter as one of ours, rather than being exempt
        # from a check every built-in has to survive.
        if user_mcp:
            try:
                from adk.mcp_client import register_user_mcp_tools
                register_user_mcp_tools(self)
            except ImportError:
                # Optional add-on, like the tool-pack loader above.
                pass
            except Exception as exc:  # noqa: BLE001
                # Somebody else's process on somebody else's machine. It must
                # never be the reason an agent fails to construct -- but it is
                # logged, because a user who configured a server and silently
                # got nothing has no way to find out why.
                logger.warning("user MCP servers unavailable: %s", exc)

        # Filter out tools that can't work in current deployment context
        self._filter_unavailable_tools()
        # N41 privacy gate: if caller disabled web search explicitly, or supplied
        # custom tools without opting into web search, strip builtin external web
        # search tools immediately so they can never leak private inputs.
        _env_web = os.environ.get("AITHER_ALLOW_WEB_SEARCH", "").strip().lower()
        if (
            self._allow_web_search is False
            or _env_web in ("0", "false", "no", "off")
            or (bool(self._user_tool_names) and not self._web_search_allowed())
        ):
            self._prune_disallowed_web_tools()

        # ── Self-programmed routines + memory-maintenance heartbeat ─────────
        # Both flags default OFF → the default agent is byte-identical (no
        # store, no scheduler, no extra tools). Follows the _learn_after /
        # skills precedent: additive, non-fatal, opt-in.
        self._routine_store = None
        self._memory_wiki = None
        self._routines_started = False
        self._memory_maintenance = bool(memory_maintenance)
        if routines or memory_maintenance:
            try:
                from adk.routines import RoutineStore, register_routine_tools
                self._routine_store = RoutineStore(
                    agent_name=self.name, fire=self._routine_fire,
                )
                # Self-management tools: the agent can create/inspect/manage
                # its own schedules just by being asked. LEASH: the handlers
                # only touch the RoutineStore — they can never modify agent
                # config or safety-relevant settings.
                register_routine_tools(self, self._routine_store)
                if memory_maintenance:
                    self._register_maintenance_routines()
            except Exception as exc:
                logger.debug("routines init failed (non-fatal): %s", exc)
                self._routine_store = None

        # A2A signing keypair — load or generate Ed25519 keypair for signed A2A requests
        self._a2a_public_key: str | None = None
        try:
            from adk.a2a_client import load_or_generate_keypair
            _, self._a2a_public_key = load_or_generate_keypair(self.name)
        except Exception as e:
            logger.debug(f"A2A keypair load failed (non-fatal): {e}")
            # Keypair failures don't block agent creation; A2A is optional

        # Intent discrimination (for context/tool gating by intent type)
        self._current_intent: str | None = None

    def _check_agent_license(self, load_packs: bool) -> None:
        """Verify this agent identity is licensed and custom agents are allowed.

        The public ADK is open: an agent of any name can be built standalone.
        Licensing/premium-pack entitlements are enforced server-side by the
        gateway/platform, not at local agent creation. This local gate is
        therefore OPT-IN — it activates only when ``AITHER_LICENSE_ENFORCE`` is
        explicitly set (which hosted/premium builds do).

        When enforced, raises RuntimeError if:
        - The agent identity requires a pack subscription the user doesn't have
        - load_packs=True but the license doesn't allow custom agent creation
        """
        if os.environ.get("AITHER_LICENSE_ENFORCE", "").lower() not in ("1", "true", "yes"):
            return

        try:
            from adk.licensing import LicenseError, get_license_manager
        except ImportError:
            return

        lm = get_license_manager()

        # Check if this specific agent identity is licensed
        if not lm.is_agent_licensed(self.name):
            raise LicenseError(
                f"Agent '{self.name}' requires a pack subscription. "
                f"Visit api.aitherium.com/portal/marketplace/packs "
                f"or use 'aither' (included in all tiers)."
            )

        # If loading packs with a custom identity, check custom_agents permission
        if load_packs and not lm.can_build_custom_agents():
            # Only block if this is a truly custom identity (not in standard catalog)
            _catalog_names = set(lm.license.entitlements.named_agents)
            if self.name not in _catalog_names:
                raise LicenseError(
                    f"Custom agent creation requires a Creator subscription ($999/mo). "
                    f"Current tier: {lm.license.tier.value}. "
                    f"Visit api.aitherium.com/portal/marketplace/packs"
                )

    def _filter_unavailable_tools(self):
        """Remove tools that can't work in current deployment context."""
        try:
            from adk.tool_readiness import check_tool_readiness_adk
        except ImportError:
            return
        if not hasattr(self, "_tools") or not hasattr(self._tools, "_tools"):
            return
        unavailable = []
        for name in list(self._tools._tools.keys()):
            report = check_tool_readiness_adk(name)
            if report.broken:
                unavailable.append(name)
                del self._tools._tools[name]
        if unavailable:
            logger.info(
                "Filtered %d unavailable tools: %s%s",
                len(unavailable),
                unavailable[:5],
                "..." if len(unavailable) > 5 else "",
            )

    def _try_elysium_fallback(self):
        """If no local LLM is available but AITHER_API_KEY is set, use Elysium."""
        api_key = os.environ.get("AITHER_API_KEY", "")
        if not api_key:
            return
        # Respect an explicitly chosen backend. A self-hosted operator who set
        # --backend deepseek (or anthropic/openai/their own vllm/llamacpp) must NOT
        # have their own brain hijacked by Elysium just because AITHER_API_KEY is
        # present. Default is "auto" ("gateway" still falls through to Elysium).
        explicit = (getattr(self.config, "llm_backend", "") or "").strip().lower()
        if explicit and explicit not in ("auto", "gateway"):
            return
        # Check if the LLM router has a working local backend
        if self.llm.provider_name in ("llamacpp", "vllm", "local"):
            return  # Local backend detected, no need for Elysium
        # Wire up Elysium inference
        try:
            from adk.llm import LLMRouter
            self.llm = LLMRouter(
                provider="gateway",
                base_url="https://mcp.aitherium.com/v1",
                api_key=api_key,
                model="aither-orchestrator",
            )
            self._elysium_connected = True
            logger.info(
                "Agent '%s' using Elysium cloud inference (AITHER_API_KEY set). "
                "Run 'adk connect' for details.",
                self.name,
            )
        except Exception as exc:
            logger.debug("Elysium fallback failed: %s", exc)

    def _load_discovered_packs(self) -> None:
        """Auto-discover and register enabled tool packs.

        Called when ``load_packs=True`` is passed to the constructor and no
        explicit pack IDs were provided via config or environment. Delegates to
        ``adk.pack_mcp.load_enabled_pack_tools`` (so ~/.aither/packs,
        ~/.aither/toolpacks, ~/.aitheros/packs, /usr/share/awnix/packs, and
        configured ``required_packs`` are all respected) and falls back to
        ``register_tool_packs`` if unavailable.
        """
        loaded_ids: list[str] | None = None
        try:
            from adk.pack_mcp import load_enabled_pack_tools
            counts = load_enabled_pack_tools(self)
            count = sum(counts.values())
            loaded_ids = [k for k, v in counts.items() if v > 0] or list(counts.keys())
        except ImportError:
            try:
                from adk.builtin_tools import register_tool_packs
            except ImportError:
                logger.debug("register_tool_packs not available")
                return
            home_packs = os.path.join(os.path.expanduser("~"), ".aitheros", "packs")
            packs_dir = home_packs if os.path.isdir(home_packs) else None
            count = register_tool_packs(self, packs_dir=packs_dir)
        if count:
            logger.info(
                "Auto-discovered %d tool-pack tools for agent '%s'",
                count, self.name,
            )
            # Collect persona fragments from all discovered/enabled packs
            self._collect_pack_persona_fragments(pack_ids=loaded_ids or None)

    def _collect_pack_persona_fragments(
        self,
        pack_ids: list[str] | None = None,
        packs_dir: str | None = None,
    ) -> None:
        """Collect persona_fragments from licensed packs into _pack_persona_fragments.

        Mirrors AgentForge._build_pack_persona_layer() but for standalone ADK agents.
        Fragments are later appended to the system prompt as a [PACK DIRECTIVES] block.
        """
        try:
            from pathlib import Path as _P

            try:
                from adk.tool_pack_loader import get_tool_pack_loader
            except ImportError:
                # Tool-pack loading is an optional add-on. Standalone agents
                # without the pack loader simply run with their built-in tools.
                return

            extra = [_P(packs_dir)] if packs_dir else []
            loader = get_tool_pack_loader(extra_dirs=extra)
            manifests = loader.load_packs(pack_ids) if pack_ids else list(loader._manifests.values())

            for manifest in manifests:
                allowed, _ = loader.check_license(manifest)
                if not allowed:
                    continue
                for frag in getattr(manifest, "persona_fragments", []):
                    if frag and frag not in self._pack_persona_fragments:
                        self._pack_persona_fragments.append(frag)

            # Cap at 6 directives to avoid context bloat (same as AgentForge)
            self._pack_persona_fragments = self._pack_persona_fragments[:6]

            if self._pack_persona_fragments:
                logger.info(
                    "Collected %d pack persona fragments for agent '%s'",
                    len(self._pack_persona_fragments), self.name,
                )
        except Exception as exc:
            logger.debug("Pack persona fragment collection failed: %s", exc)

    def switch_backend(
        self,
        provider: str,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
    ) -> None:
        """Switch the LLM backend at runtime.

        Usage:
            agent.switch_backend("anthropic", api_key="sk-ant-...")
            agent.switch_backend("deepseek")
            agent.switch_backend("vllm", base_url="http://dgx-spark:8000/v1")
        """
        self.llm.switch_backend(provider, base_url=base_url, api_key=api_key, model=model)

    def set_reasoning_backend(
        self,
        provider: str,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
    ) -> None:
        """Set a separate backend for deep-coding / reasoning tasks.

        When the 2D ``(Intent × Effort)`` capability router selects
        ``deep_coding`` (multi-file coding, refactor, greenfield, ``tool_count > 4``,
        ``L7-10`` coding, or post-verify escalation), calls route here directly.

        Usage:
            agent.set_reasoning_backend("anthropic", api_key="sk-ant-...")
        """
        self.llm.set_reasoning_backend(provider, base_url=base_url, api_key=api_key, model=model)

    def set_long_context_backend(
        self,
        provider: str,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
    ) -> None:
        """Set a separate backend for long-context (>32k tokens) turns."""
        setter = getattr(self.llm, "set_long_context_backend", None)
        if callable(setter):
            setter(provider, base_url=base_url, api_key=api_key, model=model)
        else:
            self.set_reasoning_backend(provider, base_url=base_url, api_key=api_key, model=model)

    def resolve_route(
        self,
        message: str,
        *,
        effort: int | None = None,
        intent: str | None = None,
        tool_count: int | None = None,
        multi_file: bool | None = None,
        context_tokens: int = 0,
    ):
        """Compute the 2D ``(Intent × Effort)`` :class:`RouteDecision` for a turn."""
        from adk.intent import classify_capability_intent
        from adk.reasoning.tiers import route_capability_lane

        eff_tools = (
            int(tool_count)
            if tool_count is not None
            else len(self._tools.list_tools())
        )
        cap_intent, inferred_multi = classify_capability_intent(
            message, intent_hint=intent
        )
        eff_multi = inferred_multi if multi_file is None else bool(multi_file)
        eff_level = (
            int(effort)
            if isinstance(effort, int)
            else _auto_effort_for_message(message, bool(eff_tools))
        )
        return route_capability_lane(
            cap_intent,
            eff_level,
            tool_count=eff_tools,
            multi_file=eff_multi,
            context_tokens=int(context_tokens or 0),
        )

    @property
    def tools(self) -> ToolRegistry:
        """The agent's tool registry."""
        return self._tools

    @property
    def identity(self) -> Identity:
        """The agent's loaded identity (read-only)."""
        return self._identity

    def _load_matching_brain_pack_prompt(self) -> str | None:
        """Return the discovered brain pack's ``system_prompt`` IFF the pack's
        declared ``identity`` matches this agent's name — else None. Non-fatal:
        any error (no pack, unreadable, mismatch) yields None and the agent falls
        back to its identity-built prompt."""
        try:
            import os as _os
            from pathlib import Path as _P

            import yaml as _yaml

            from adk.pack_discovery import discover_brain_pack

            raw = _os.getenv("AGENT_BRAIN_PACK") or discover_brain_pack()
            if not raw:
                return None
            data = _yaml.safe_load(_P(str(raw)).read_text(encoding="utf-8")) or {}
            # `id` when no `identity:` -- a platform app/brain pack (the synced
            # company pack: packs/<id>/app_pack.yaml) names itself by id,
            # and `adk up` runs it under that same name. Still an exact-name match,
            # so a specialised agent is never hijacked.
            pack_identity = str(data.get("identity") or data.get("id") or "").strip()
            prompt = str(data.get("system_prompt") or "").strip()
            wanted = (self.name or getattr(self._identity, "name", "") or "").strip()
            if prompt and pack_identity and pack_identity == wanted:
                return prompt
        except Exception as exc:  # noqa: BLE001 - persona fallback is best-effort
            logger.debug("brain-pack persona load failed: %s", exc)
        return None

    @staticmethod
    def _remember_bounded(cache: dict, key: str, value: Any, *, limit: int = 256) -> None:
        if key not in cache and len(cache) >= limit:
            oldest = next(iter(cache), None)
            if oldest is not None:
                cache.pop(oldest, None)
        cache[key] = value

    def _is_local_first_backend(self) -> bool:
        """True when this agent is configured against a local-first inference backend."""
        cfg = getattr(self, "config", None)
        backend = str(getattr(cfg, "llm_backend", "") or "").strip().lower()
        if backend in _LOCAL_FIRST_BACKENDS:
            return True
        if backend == "vllm":
            url = str(getattr(cfg, "inference_url", "") or "").strip().lower()
            if any(h in url for h in ("127.0.0.1", "localhost", "[::1]")):
                return True
        llm_backend = str(getattr(getattr(self, "llm", None), "backend", "") or "").strip().lower()
        return llm_backend in _LOCAL_FIRST_BACKENDS

    def _web_search_allowed(self) -> bool:
        """Whether external builtin web search/fetch tools may be exposed (N41).

        Explicit ``allow_web_search`` wins, then ``AITHER_ALLOW_WEB_SEARCH``.
        Otherwise defaults to ``False`` whenever custom ``@agent.tool`` / ``tools=``
        are registered OR when running on a local-first backend, preventing private
        user inputs from leaking to public search engines.
        """
        explicit = getattr(self, "_allow_web_search", None)
        if explicit is not None:
            return bool(explicit)
        env_raw = os.environ.get("AITHER_ALLOW_WEB_SEARCH", "").strip().lower()
        if env_raw in ("1", "true", "yes", "on"):
            return True
        if env_raw in ("0", "false", "no", "off"):
            return False
        if getattr(self, "_user_tool_names", None):
            return False
        if self._is_local_first_backend():
            return False
        return True

    @property
    def allow_web_search(self) -> bool:
        """True when external builtin web search/fetch tools are allowed for this agent."""
        return self._web_search_allowed()

    def _prune_disallowed_web_tools(self) -> None:
        """Remove builtin web search/fetch tools when web search is disallowed (N41)."""
        if self._web_search_allowed():
            return
        user_tools = getattr(self, "_user_tool_names", None) or set()
        removed = False
        for name in _WEB_SEARCH_BUILTIN_NAMES:
            if name not in user_tools and self._tools.get(name) is not None:
                if self._tools.unregister(name):
                    removed = True
        if removed:
            self._session_tool_sels.clear()
            self._session_sys_prefix.clear()

    def _turn_tools_list(self) -> list[Any]:
        """Registered tools eligible for this turn (enforcing the N41 web-search gate)."""
        all_tools = self._tools.list_tools()
        if self._web_search_allowed():
            return all_tools
        user_tools = getattr(self, "_user_tool_names", None) or set()
        return [
            td for td in all_tools
            if getattr(td, "name", "") not in _WEB_SEARCH_BUILTIN_NAMES
            or getattr(td, "name", "") in user_tools
        ]

    def _record_turn_tool_trace(
        self,
        sid: str,
        assistant_content: str,
        calls: list[dict[str, Any]],
    ) -> None:
        """Store a compact per-session record of tool calls made for a turn (N44)."""
        if not calls:
            return
        traces = getattr(self, "_session_tool_traces", None)
        if traces is None:
            traces = {}
            self._session_tool_traces = traces
        bucket = traces.setdefault(sid, [])
        bucket.append({
            "assistant_content": assistant_content,
            "calls": list(calls[-6:]),
        })
        if len(bucket) > 24:
            del bucket[:-24]
        if len(traces) > 256:
            oldest = next(iter(traces), None)
            if oldest is not None and oldest != sid:
                traces.pop(oldest, None)

    def _inject_recent_tool_traces(
        self,
        messages: list[Message],
        sid: str,
    ) -> list[Message]:
        """Replay recent tool calls ahead of stored assistant replies in history (N44).

        Without this, ``memory.get_history`` contains only plain-text ``user`` and
        ``assistant`` turns, teaching small local models (e.g. Bonsai 2 2B) via
        few-shot imitation to answer follow-up turns directly without invoking tools.
        """
        traces = (getattr(self, "_session_tool_traces", None) or {}).get(sid)
        if not traces:
            return messages
        # N44: replay up to the last 20 turns (was [-3:]) so small local models
        # (e.g. Bonsai 2 2B) keep seeing assistant->tool_calls->tool examples across
        # long multi-turn lookup sessions instead of falling back to plain-text copycat.
        recent = traces[-20:]
        # Match recent traces against assistant messages in history (excluding final user turn).
        matched: dict[int, list[dict[str, Any]]] = {}
        trace_idx = len(recent) - 1
        for msg_idx in range(len(messages) - 1, -1, -1):
            if trace_idx < 0:
                break
            m = messages[msg_idx]
            if m.role != "assistant" or m.tool_calls:
                continue
            want = recent[trace_idx]
            if (m.content or "") == (want.get("assistant_content") or ""):
                calls = [
                    c for c in (want.get("calls") or [])
                    if self._tools.get(c.get("name", "")) is not None
                ]
                if calls:
                    matched[msg_idx] = calls
                trace_idx -= 1
        if not matched:
            return messages
        rebuilt: list[Message] = []
        for idx, m in enumerate(messages):
            calls = matched.get(idx)
            if calls:
                rebuilt.append(Message(
                    role="assistant",
                    content="",
                    reasoning=(want.get("reasoning") or m.reasoning or None),
                    tool_calls=[
                        {
                            "id": f"hist_{idx}_{j}_{c['id']}",
                            "type": "function",
                            "function": {
                                "name": c["name"],
                                "arguments": c["arguments"],
                            },
                        }
                        for j, c in enumerate(calls)
                    ],
                ))
                for j, c in enumerate(calls):
                    rebuilt.append(Message(
                        role="tool",
                        content=c["result"],
                        name=c["name"],
                        tool_call_id=f"hist_{idx}_{j}_{c['id']}",
                    ))
            rebuilt.append(m)
        return rebuilt

    def _static_reach_suffix(self) -> str:
        tools = getattr(self, "_tools", None)
        if tools is None:
            return ""
        parts: list[str] = []
        if tools.get("search_tools") is not None:
            parts.append(_PLATFORM_REACH_LINE.strip())
            if self._web_search_allowed() and tools.get("web_search") is not None:
                parts.append(_WEB_REACH_LINE.strip())
        if tools.get("repl_run") is not None:
            parts.append(
                "Installed instruments, callable by name: repl_run (persistent Python), "
                "recurse_file (huge files), predict_engines / predict_conforms "
                "(world-model engines). Reach for one when the task fits."
            )
        return ("\n\n" + "\n\n".join(parts)) if parts else ""

    def _situation_suffix(self, system_additions=None, *, session_id: str | None = None) -> str:
        """The [AGENT HOST] block + caller additions as a suffix, or "". Never
        raises: a context block must not take the turn down with it."""
        try:
            from adk.situation import session_host_block, situation_block
            host_override = (
                session_host_block(f"{id(self)}:{session_id}")
                if (getattr(self, "prefix_cache_stable", True) and session_id)
                else None
            )
            return situation_block(system_additions, host_override=host_override)
        except Exception as exc:  # noqa: BLE001 - decoration, not the turn
            logger.debug("situation block unavailable: %s", exc)
            return ""

    def _turn_system_prompt(self, system_additions=None, *, session_id: str | None = None) -> str:
        """The system prompt for ONE turn: identity (``system_prompt``) with the
        live situation block and any caller ``system_additions`` appended at the
        END (cache-prefix-safe). Every turn path builds from this, so an agent
        always knows the time, host and -- via AitherShell -- the user's shell.
        The reasoning doctrine sits between the two: static, so the cache
        prefix still ends before the live block."""
        sit = (
            self._situation_suffix(system_additions, session_id=session_id)
            if session_id is not None
            else self._situation_suffix(system_additions)
        )
        # N3 / N53: Minimal agents (builtin_tools=False) AND custom-tool user agents
        # (developer registered @agent.tool / tools=[...] on a non-daemon agent) keep
        # a clean system prompt instead of injecting 2.2 KB of AitherOS Six-Pillars /
        # platform-pack doctrine ("treat the specific answer as disposable"), which
        # caused CPU models (e.g. orchestrator-v18) to call load_tools -> aw_pack_active
        # AFTER their own tool already returned the right answer.
        _user_tools = getattr(self, "_user_tool_names", None)
        _agent_name_low = str(getattr(self, "name", "") or "").strip().lower()
        _is_platform_daemon = _agent_name_low in (
            "adk-daemon", "adk-agent", "aither", "demiurge", "atlas", "lyra",
        )
        if not getattr(self, "_builtin_tools", True) or (
            bool(_user_tools) and not _is_platform_daemon
        ):
            base_prompt = (self.system_prompt or "").rstrip()
            if _user_tools:
                base_prompt += (
                    "\n\nAlways call the relevant registered tool for each lookup or "
                    "action instead of repeating an earlier answer from conversation history. "
                    "Once your tool returns the answer, report that exact answer directly "
                    "to the user without switching topics or calling unrelated pack/platform tools."
                )
            return base_prompt + sit

        from adk.reasoning_doctrine import with_doctrine

        reach = self._static_reach_suffix() if getattr(self, "prefix_cache_stable", True) else ""
        return with_doctrine(self.system_prompt or "") + reach + sit

    @property
    def system_prompt(self) -> str:
        # WHOLESALE IDENTITY SWAP (mirrors Genesis build_system_message
        # identity_override): if a private companion persona is active, it IS the
        # identity — REPLACE the base agent identity, do NOT append. Appending lets
        # the base "You are <agent>" win and the persona never drives the
        # conversation (the exact bug fixed on Genesis). The persona is operator-
        # blind: encrypted on the customer's box with their own key.
        # An EXPLICIT system_prompt is a deliberate identity and wins — only the
        # default identity-based agent gets swapped to the companion. This also
        # keeps specialized agents (a coding/tool agent) from being hijacked into
        # the companion just because a companion persona exists in the local vault.
        companion_prompt = None
        if not self._system_prompt:
            try:
                from adk.private_companion import get_companion_vault
                vault = get_companion_vault()
                if vault:
                    safety_level = vault.get_safety_level() or "professional"
                    companion_prompt = vault.get_system_prompt_for_level(safety_level)
            except Exception as e:
                logger.debug(f"Failed to load private companion: {e}")

        if companion_prompt and companion_prompt.strip():
            return (
                "[IDENTITY]\n"
                f"{companion_prompt.strip()}\n\n"
                "This is who you ARE — embody it fully and consistently. You are NOT "
                "a generic AI assistant; never break character into 'how can I help "
                "you'. Address the user by their own name; never invent one.\n"
                "COHERENCE — critical: what you know about the USER and your SHARED "
                "history is only what is in your MEMORY (shown below) and this "
                "conversation. NEVER invent people, places, dates or events from your "
                "shared past. If asked about shared history you have nothing on record "
                "for, say so warmly (\"I don't think you've told me about that yet — "
                "tell me?\") and ask. Made-up memories break trust.\n"
                # Measured 2026-10-12: "anything exciting about tanium?" got "you haven't
                # told me about Tanium yet" with zero tool calls -- the clause above read
                # as covering the whole world, not the shared past.
                "THE WORLD is different: news, companies, facts, their computer and "
                "their platform are things you LOOK UP with your tools, in character — "
                "never answer those with \"you haven't told me\" and never offer to "
                "look instead of looking.\n"
                "[/IDENTITY]"
            )

        base = self._system_prompt or self._brain_pack_prompt or self._identity.build_system_prompt()
        # Append pack persona fragments as [PACK DIRECTIVES] block — but only to
        # a DEFAULT identity. An explicit system_prompt is a deliberate operator
        # identity and wins wholesale (the same rule as the companion swap
        # above); bundled-toolpack directives must not ride along on it.
        if self._pack_persona_fragments and not self._system_prompt:
            lines = ["\n[PACK DIRECTIVES]"]
            lines.extend(f"- {f}" for f in self._pack_persona_fragments)
            base += "\n".join(lines)
        # Skills are capabilities, not identity: they ride along on any prompt,
        # and exist only while a pack that provides them is active.
        if getattr(self, "_pack_skills", None):
            from adk.pack_activation import skills_prompt_block
            base += skills_prompt_block(self)
        return base

    def activate_pack(self, pack_id: str, packs_dir: str | None = None) -> dict:
        """Mount a tool pack on this live agent; every effect it makes is recorded.

        Takes effect on the next request (tools and system prompt are read per
        turn). Returns the activation summary, or ``{"error": ...}``.
        """
        from pathlib import Path

        from adk.pack_activation import activate
        from adk.tool_pack_loader import get_tool_pack_loader

        loader = get_tool_pack_loader(extra_dirs=[Path(packs_dir)] if packs_dir else None)
        found = loader.load_packs([pack_id])
        if not found:  # the cached loader predates a pack written since
            loader.rediscover()
            found = loader.load_packs([pack_id])
        if not found:
            return {"error": f"pack {pack_id!r} not found"}
        allowed, why = loader.check_license(found[0])
        if not allowed:
            return {"error": f"pack {pack_id!r} not licensed: {why}"}
        return activate(self, found[0], loader).summary()

    def deactivate_pack(self, pack_id: str) -> dict:
        """Reverse everything :meth:`activate_pack` did for *pack_id*."""
        from adk.pack_activation import deactivate

        act = deactivate(self, pack_id)
        if act is None:
            return {"error": f"pack {pack_id!r} is not active on this agent"}
        return act.summary()

    @property
    def strata(self):
        """Lazy-initialized Strata unified storage.

        Returns the global Strata instance. Agents can use this to
        read/write data through a single API that resolves to local
        filesystem, S3, or full AitherOS Strata transparently.

        Usage:
            data = await agent.strata.read("codegraph/index.json")
            await agent.strata.write("models/config.json", payload)
        """
        if self._strata is None:
            from adk.strata import get_strata
            self._strata = get_strata()
        return self._strata

    def tool(self, fn=None, *, name=None, description=None, repeat_safe=False):
        """Decorator to register a tool function on this agent.

        Usage:
            @agent.tool
            def search(query: str) -> str:
                '''Search the web.'''
                return "results..."

        ``repeat_safe=True`` declares the tool idempotent or read-only: a turn
        resumed after a kill runs it again if it was in flight (adk.turn_journal).
        """
        def decorator(f):
            extra = {"repeat_safe": True} if repeat_safe else {}
            td = self._tools.register(f, name=name, description=description, **extra)
            tname = getattr(td, "name", None) or name or getattr(f, "__name__", "")
            if tname:
                if not hasattr(self, "_user_tool_names"):
                    self._user_tool_names = set()
                self._user_tool_names.add(str(tname))
                # N41: registering a custom @agent.tool defaults external web search
                # to OFF unless the caller explicitly opted in.
                self._prune_disallowed_web_tools()
                if hasattr(self, "_session_tool_sels"):
                    self._session_tool_sels.clear()
                if hasattr(self, "_session_sys_prefix"):
                    self._session_sys_prefix.clear()
            return f

        if fn is not None:
            return decorator(fn)
        return decorator

    async def _learn_after(
        self,
        message: str,
        content: str,
        tool_calls_made: list,
        *,
        session_id: str = "",
    ) -> None:
        """Continual learning after a run: reinforce skills we reused (success_count++),
        and extract+save a NEW skill from a successful multi-tool run. Non-fatal.

        ``tool_calls_made`` takes either caller's shape: chat()'s names with an error
        marker (``"x[denied]"``), or the streaming loop's plain names and
        ``{"name": ..., "ok": bool}`` dicts. A dict reached the ``"[" in t`` tests below as
        a dict, so a failed stream call counted as a success and its dict was recorded
        as a world-model action; both shapes become chat()'s strings first."""
        _calls: list = []
        for _t in tool_calls_made or []:
            if isinstance(_t, dict):
                _n = str(_t.get("name") or "").strip()
                if _n and (_t.get("ok") is False or _t.get("error")) and "[" not in _n:
                    _n = f"{_n}[failed]"
            else:
                _n = str(_t or "").strip()
            if _n:
                _calls.append(_n)
        tool_calls_made = _calls
        # KEYSTONE (per-agent world-model training): emit each tool this turn chose onto the fleet bus as an
        # `agent.action` event, tagged by agent identity + timestamp. Gated OFF by default and fire-and-forget;
        # the lazy, guarded import keeps the adk fully decoupled from AitherOS's lib (the feed only activates
        # where that lib is importable and AITHER_AGENT_ACTION_FEED=1). Runs before the skills early-return so
        # it fires for every turn, and can never affect the turn's outcome.
        try:
            # importlib (not a `from lib.` statement) keeps the public-repo leak gate
            # honest: this is an OPTIONAL host-platform module, resolved only where the
            # host provides it — the same contract as adk.worldmodel's backend autoload.
            import importlib
            _feed = importlib.import_module("lib.cognitive.agent_action_feed")
            await _feed.emit_turn_action_names(self.name, tool_calls_made)
        except Exception as exc:  # noqa: BLE001 -- optional host module; absent off-platform
            logger.debug("[LEARN] agent action feed unavailable: %s", exc)

        # World model learning: record transitions from previous state. Build context from
        # this turn's observable outcomes (tools used, errors encountered, depth, success).
        try:
            if self._wm is not None:
                # Build state context from turn observables
                errors_made = sum(1 for t in (tool_calls_made or []) if "[" in t)
                success = bool(content and len(content.strip()) > 0)
                context = {
                    "tools": len([t for t in (tool_calls_made or []) if "[" not in t]),
                    "errors": errors_made / max(1, len(tool_calls_made or [1])),
                    "success": 1.0 if success else 0.0,
                    "depth": self._wm_turns,
                }
                state_after = self._wm.observe(context)
                # Record one transition per tool used this turn against the prior state
                if state_after is not None and self._wm_prev_state is not None:
                    for tool_name in (tool_calls_made or []):
                        ok = "[" not in tool_name  # success if no bracket (error marker)
                        self._wm.record(self._wm_prev_state, tool_name, state_after, ok=ok)
                # Update stage and state for next turn. bootstrap() refits the model when
                # due, which is CPU-bound pure Python: measured 0.5ms at 200 buffered
                # transitions but ~67ms at the 20k cap. That is fine for this agent (it
                # already finished its turn) but it would stall every OTHER coroutine on
                # the loop, so hand it to a worker thread and yield.
                self._wm_stage = await asyncio.to_thread(self._wm.bootstrap)
                self._wm_prev_state = state_after
                self._wm_turns += 1
                # Periodically save (bootstrap may already have, but don't double-save every turn)
                if self._wm_turns % 20 == 0:
                    await asyncio.to_thread(self._wm.save)
        except Exception as exc:  # noqa: BLE001 -- learning never fails the turn
            logger.warning("[LEARN] world-model record failed: %s", exc)

        if not self._skills:
            return
        # A turn that failed teaches no skill and reinforces none. Measured 2026-10-14: a
        # question that failed 16 times in a row was saved as a skill whose only "step"
        # was the give-up message, success_count 12, and recalled to the next try.
        if (any("[failed]" in t for t in tool_calls_made)
                or _GAVE_UP_ANSWER.match((content or "").strip())):
            self._recalled_skills = []
            return
        try:
            tools = [t for t in (tool_calls_made or []) if "[" not in t]
            # Reinforce only a skill this turn actually followed (it used one of the
            # skill's tools). Every recalled skill used to be bumped on ANY good turn,
            # so a junk match climbed to 1526 "successes" (2026-10-25).
            for s in getattr(self, "_recalled_skills", None) or []:
                if set(s.tools_used) & set(tools):
                    s.touch()
                    self._skills.save(s)        # reused → reinforce
            self._recalled_skills = []
            # A clock question is answered from the clock; tools on that turn were a
            # detour, and saved as its "skill" they were replayed on the next ask
            # (2026-10-29: "what time is it" learned arc_register + arc_solo).
            # N57: Never persist skills extracted from anonymous per-request HTTP
            # callers (`adk-*`) or unscoped sessions, and stamp `session_id` on every
            # extracted skill so Caller A's prompt can never leak into Caller B.
            from adk.situation import asks_clock
            _sid_clean = str(session_id or "").strip()
            _allow_extract = bool(_sid_clean and not _sid_clean.startswith("adk-"))
            if (_allow_extract and len(tools) >= 2
                    and not asks_clock(message)):  # a real multi-step procedure
                skill = self._skill_extractor.extract_from_session(
                    messages=[
                        {"role": "user", "content": message},
                        {"role": "assistant", "content": content,
                         "tool_calls": [{"name": t} for t in tools]},
                    ],
                    tools_called=tools,
                    session_id=_sid_clean)
                if skill:
                    self._skills.save(skill)
        except Exception as exc:  # noqa: BLE001 -- learning never fails the turn
            logger.warning("[LEARN] skill reinforce/extract failed: %s", exc)

    # ── Routines heartbeat + self-managed memory maintenance (opt-in) ──────

    async def _routine_fire(self, instruction: str) -> str:
        """A self-prompt routine fire: the agent chats with its FUTURE self's
        instruction, full toolset available (self-programming with its own adk)."""
        resp = await self.chat(instruction)
        return getattr(resp, "content", "") or ""

    def _get_memory_wiki(self):
        """Lazily build the MemoryWiki over this agent's graph memory."""
        if self._memory_wiki is None and self._graph is not None:
            try:
                from adk.memory_wiki import MemoryWiki
                self._memory_wiki = MemoryWiki(self._graph)
            except Exception as exc:
                logger.debug("memory wiki init failed (non-fatal): %s", exc)
        return self._memory_wiki

    async def _wiki_llm(self, prompt: str) -> str:
        """str -> str llm adapter the MemoryWiki consolidation injects — the
        agent maintains its memory with its OWN model."""
        resp = await self.llm.chat(
            [Message(role="user", content=prompt)],
            temperature=0.2, max_tokens=1600,
        )
        return strip_internal_tags(getattr(resp, "content", "") or "")

    def _register_maintenance_routines(self) -> None:
        """Register the DEFAULT memory-maintenance routines (wiki consolidate /
        lint / prune + graph sweep) as DIRECT method fires — they run even on
        tiny models, yet stay visible/manageable via routine_list."""
        store = self._routine_store
        if store is None:
            return

        async def _wiki_consolidate() -> str:
            wiki = self._get_memory_wiki()
            if wiki is None:
                return "skipped: no graph memory"
            return json.dumps(await wiki.consolidate(self._wiki_llm), default=str)

        async def _wiki_lint() -> str:
            wiki = self._get_memory_wiki()
            if wiki is None:
                return "skipped: no graph memory"
            return json.dumps(await wiki.lint(), default=str)

        async def _wiki_prune() -> str:
            wiki = self._get_memory_wiki()
            if wiki is None:
                return "skipped: no graph memory"
            return json.dumps(await wiki.prune(), default=str)

        def _graph_sweep() -> str:
            if self._graph is None:
                return "skipped: no graph memory"
            return json.dumps(self._graph.sweep(
                preserve_roles={"preference", "identity", "correction"},
            ), default=str)

        try:
            store.register_direct(
                "wiki_consolidate", _wiki_consolidate, cron="0 */2 * * *",
                instruction="Consolidate raw episodic memory into wiki articles "
                            "(direct memory-maintenance fire).",
                tags=["memory", "maintenance"],
            )
            store.register_direct(
                "wiki_lint", _wiki_lint, cron="30 3 * * *",
                instruction="Health-check the memory wiki: orphan links, empty/"
                            "stale articles, contradictions (direct fire).",
                tags=["memory", "maintenance"],
            )
            store.register_direct(
                "wiki_prune", _wiki_prune, cron="45 3 * * *",
                instruction="Prune decayed wiki knowledge: tombstone below the "
                            "relevance floor, hard-delete past retention (direct fire).",
                tags=["memory", "maintenance"],
            )
            store.register_direct(
                "graph_sweep", _graph_sweep, cron="15 3 * * *",
                instruction="Sweep decayed graph memories past their tier TTL "
                            "into reversible tombstones (direct fire).",
                tags=["memory", "maintenance"],
            )
        except Exception as exc:
            logger.debug("maintenance routine registration failed: %s", exc)

    async def start_routines(self) -> None:
        """Explicitly start the routines heartbeat (otherwise it starts lazily
        on the first chat). No-op when the routines flag is off."""
        if self._routine_store is None or self._routines_started:
            return
        self._routines_started = True
        try:
            await self._routine_store.start()
        except Exception as exc:
            logger.warning("routine heartbeat start failed (non-fatal): %s", exc)

    async def stop_routines(self) -> None:
        """Stop the routines heartbeat (graceful shutdown)."""
        if self._routine_store is not None and self._routines_started:
            try:
                await self._routine_store.stop()
            except Exception:
                pass
            self._routines_started = False

    def _companion_active(self) -> bool:
        """True only when THIS agent speaks as the private companion.

        Same rule as the system-prompt builder: an explicit ``system_prompt`` is a
        deliberate identity, so a companion persona in the local vault must not reach
        it. The coherence gates used to check only "a vault exists", so every agent on
        a box with a companion (Agent Home's serve agent, a coding agent) got the
        companion's canned replies and its grounding-repair rewrite.
        """
        if self._system_prompt:
            return False
        try:
            from adk.private_companion import get_companion_vault
            _v = get_companion_vault()
            return bool(
                _v and _v.get_system_prompt_for_level(_v.get_safety_level() or "professional"))
        except Exception:
            return False

    async def _companion_grounding_repair(self, content: str, message: str, sid: str) -> str:
        """OUTPUT-side never-fabricate backstop (companion turns). When the reply
        plausibly claims shared history, ONE LLM pass checks it against the agent's
        actual known facts (graph memory + this conversation) and rewrites only the
        unsupported specifics — warm and coherent. The companion system prompt
        already grounds at generation (the COHERENCE block); this catches the cases
        the model ignores it. Returns ``content`` unchanged on any error or when the
        turn isn't a companion turn / makes no shared-history claim."""
        try:
            if not content or not coherence.reply_makes_shared_claim(content):
                return content
            # Companion turn? (private vault persona active FOR THIS AGENT)
            if not self._companion_active():
                return content
            # Gather KNOWN facts: graph memory keyed to message+reply, + this chat.
            _known_parts: list[str] = []
            if self._graph:
                try:
                    _allow_x = self._cross_session_memory_allowed()
                    try:
                        _rel = await self._graph.search(
                            f"{message}\n{content}",
                            limit=6,
                            session_id=sid,
                            allow_cross_session=_allow_x,
                        )
                    except TypeError:
                        _rel = await self._graph.search(f"{message}\n{content}", limit=6)
                    _rel = self._filter_graph_nodes_for_session(_rel, sid)
                    _known_parts += [
                        f"- {n.label}: {n.content[:500]}" for n in _rel if n.content]
                except Exception:
                    pass
            # KNOWN = DURABLE memory only (graph, subject-keyed above). Conversation
            # history is NOT used as grounding: incidental chat would mask a real
            # fabrication, and the current turn is the trigger, not a fact.
            _known = "\n".join(p for p in _known_parts if p)
            # AIRTIGHT case: nothing on record → the shared-history claim is
            # definitionally fabrication → deterministic honest reply (no model
            # call, reliable even with a weak local model). Nuanced case (facts
            # exist) falls through to the LLM edit pass below.
            if not _known.strip():
                logger.info("[COHERENCE] adk airtight fabrication (no memory) — honest reply")
                return coherence.grounded_affection_reply(message)
            _sys, _usr = coherence.grounding_repair_messages(content, _known, self.name)
            _resp = await self.llm.chat(
                [Message(role="system", content=_sys), Message(role="user", content=_usr)],
                temperature=0.2, max_tokens=400,
            )
            _repaired = strip_internal_tags(getattr(_resp, "content", "") or "").strip()
            if _repaired and len(_repaired) >= 8 and _repaired != content.strip():
                logger.info("[COHERENCE] adk grounding-repair rewrote a shared-history claim")
                return _repaired
            return content
        except Exception as _e:
            logger.debug("[COHERENCE] adk grounding-repair skipped: %s", _e)
            return content

    def _wrap_tools_with_agent_credential(self) -> None:
        """Run every call on THIS agent's (per-agent) registry under its credential."""
        from adk import vault_lockbox as _vl

        raw = self._tools.execute
        self._agent_cred = ("", 0.0)

        async def _execute_as_agent(name, arguments, auth=None, **kw):
            if _vl._RUN_CREDENTIAL.get():  # already inside a run credential
                return await raw(name, arguments, auth=auth, **kw)
            cred, expires = self._agent_cred
            if not cred or expires - time.time() < 60:
                cred = await asyncio.to_thread(
                    _vl.mint_agent_credential, self.name, self.credential_grants,
                    _AGENT_CREDENTIAL_TTL_S)
                self._agent_cred = (cred, time.time() + _AGENT_CREDENTIAL_TTL_S)
            token = _vl._RUN_CREDENTIAL.set(cred)
            try:
                return await raw(name, arguments, auth=auth, **kw)
            finally:
                _vl._RUN_CREDENTIAL.reset(token)

        self._tools.execute = _execute_as_agent

    def open_office(
        self,
        goal: str,
        *,
        domain: str = "general",
        spec: str = "",
        llm_chat: Any = None,
        research_hook: Any = None,
        emit_event: Any = None,
        settings: dict | None = None,
    ):
        """Create a domain-agnostic ProactiveOfficeSession bound to this agent."""
        from adk.office_blackboard import ProactiveOfficeSession

        lead = getattr(self, "name", None) or "aither"
        session = ProactiveOfficeSession(
            goal=goal,
            domain=domain,
            lead_spirit=str(lead),
            spec=spec,
            llm_chat=llm_chat,
            research_hook=research_hook,
            emit_event=emit_event,
            settings=settings,
        )
        self.office_blackboard = session.board
        return session

    def _cross_session_memory_allowed(self) -> bool:
        """True only when cross-session memory graph recall is explicitly opted in."""
        if getattr(self, "shared_memory", False):
            return True
        return os.environ.get("AITHER_CROSS_SESSION_MEMORY", "").strip().lower() in (
            "1", "true", "yes", "on",
        )

    def _filter_graph_nodes_for_session(self, nodes: list[Any], sid: str) -> list[Any]:
        """Defense-in-depth session filter for graph memory recall (N8)."""
        if not nodes:
            return []
        allow_cross = self._cross_session_memory_allowed()
        if allow_cross:
            return list(nodes)
        try:
            from adk.graph_memory import node_visible_to_session
            return [
                n for n in nodes
                if node_visible_to_session(n, sid, allow_cross_session=False)
            ]
        except Exception as exc:  # noqa: BLE001
            logger.debug("graph session filter import fallback: %s", exc)
            out = []
            for n in nodes:
                ns = str(getattr(n, "source_session", "") or "").strip()
                if ns and not ns.startswith("text:") and ns != sid:
                    continue
                lbl = str(getattr(n, "label", "") or "").strip()
                if lbl.startswith("session:") and lbl[len("session:"):] != sid:
                    continue
                out.append(n)
            return out

    def _resolve_session_id(self, session_id: str | None) -> str:
        """Resolve an effective session ID, isolating anonymous callers cleanly."""
        if isinstance(session_id, str) and session_id.strip():
            return session_id.strip()
        cur = str(getattr(self, "_session_id", "") or "").strip()
        if cur and cur.lower() != "default":
            return cur
        return f"anon-{uuid.uuid4().hex[:12]}"

    @journaled("chat")
    async def chat(
        self,
        message: str,
        history: list[dict] | None = None,
        session_id: str | None = None,
        **kwargs,
    ) -> AgentResponse:
        """Send a message and get a response. Uses tools if available."""
        sid = self._resolve_session_id(session_id)
        TOOL_SESSION_CTX.set(sid or "")  # conversation scope for stateful tools (repl)
        _chat_start = time.perf_counter()

        # Opt-in routines heartbeat: start the scheduler lazily on the first
        # chat. The started flag is set BEFORE awaiting so routine fires that
        # re-enter chat() can never recurse into start(). No-op by default.
        if self._routine_store is not None and not self._routines_started:
            await self.start_routines()

        # Default-on prompt caching: the system prompt + tool schema form a stable
        # prefix reused across every ReAct iteration (and every turn/user), so
        # caching it is a near-pure win. Providers that don't bill a prompt cache
        # treat this as a no-op; callers can override with cache=False.
        kwargs.setdefault("cache", True)

        # Principal-authority context (G23). Popped so it never leaks into the
        # LLM call; threaded into tool execution below. None → unchanged behavior.
        _auth = kwargs.pop("auth", None)

        # Background tools read the caller's principal/session from a ContextVar so
        # a backgrounded tool runs under the same authority as a foreground call.
        if getattr(self, "_background", None) is not None:
            try:
                from adk.background_tasks import bind_turn
                bind_turn(session_id=sid, auth=_auth)
            except Exception as exc:  # noqa: BLE001 -- the turn runs without them
                logger.debug("background turn bind failed: %s", exc)

        # Per-turn system prompt = identity + [AGENT HOST] situation block + any
        # caller-supplied system_additions (AitherShell's [USER'S SHELL] block).
        # Popped so it never reaches the provider as a kwarg. Appended at the END
        # so the cached prefix (identity + tools) stays stable — see adk.situation.
        _sys_additions = kwargs.pop("system_additions", None)
        _chat_prefix_key = f"chat:{sid}"
        _ephemeral_user_blocks: list[str] = []
        if self.prefix_cache_stable and _chat_prefix_key in self._session_sys_prefix:
            _turn_sys_prompt = self._session_sys_prefix[_chat_prefix_key]
            try:
                from adk.situation import sanitize_additions
                _cur_add = tuple(sanitize_additions(_sys_additions))
                if _cur_add and _cur_add != self._session_sys_additions.get(_chat_prefix_key, ()):
                    _ephemeral_user_blocks.extend(_cur_add)
            except Exception:
                pass
        else:
            _turn_sys_prompt = self._turn_system_prompt(_sys_additions, session_id=sid)
            if self.prefix_cache_stable:
                try:
                    from adk.situation import sanitize_additions
                    self._remember_bounded(
                        self._session_sys_additions,
                        _chat_prefix_key,
                        tuple(sanitize_additions(_sys_additions)),
                    )
                except Exception:
                    pass

        # Advisor tool (beta): a fast executor consults a stronger Opus advisor
        # mid-generation. Popped + normalized here, threaded explicitly to each
        # llm.chat() below. None / disabled → every branch is a no-op.
        _advisor = AdvisorConfig.coerce(kwargs.pop("advisor", None))
        _advisor_on = bool(_advisor and _advisor.enabled)
        _advisor_calls_used = 0
        _advisor_in_total = 0
        _advisor_out_total = 0

        # Emit chat start event
        if self._events:
            try:
                await self._events.emit(
                    "chat_request", agent=self.name,
                    message=message[:200], session_id=sid,
                )
            except Exception:
                pass

        # Register steering for this session
        try:
            await register_steering_queue(sid)
        except Exception:
            pass

        # Input safety check
        if self._safety:
            try:
                safety_result = self._safety.check(message)
                if safety_result.blocked:
                    logger.warning("Safety blocked input for agent %s", self.name)
                    unregister_steering_queue(sid)
                    return AgentResponse(
                        content="I can't process that request — it was flagged by the safety filter.",
                        session_id=sid,
                    )
            except Exception as exc:
                logger.warning("Safety check failed (non-fatal): %s", exc)

        # Intent classification (fail-open: use keyword heuristic on error).
        # Store intent for tool filtering and context scaling downstream.
        self._current_intent = None
        try:
            from adk.intent import coarse_code_intent
            self._current_intent = coarse_code_intent(message)
        except Exception:
            pass

        # A clock question gets the clock next to it -- unless the caller sent its own
        # shell block, whose clock is the one the human means.
        _user_turn = message
        try:
            from adk.situation import USER_SHELL_HEADER_PREFIX, asks_clock, clock_hint
            if asks_clock(message) and not any(
                    USER_SHELL_HEADER_PREFIX in str(x) for x in (_sys_additions or [])):
                _user_turn = f"{message}\n\n{clock_hint()}"
        except Exception as exc:  # noqa: BLE001 -- a hint, never the turn
            logger.debug("clock hint skipped: %s", exc)

        # Build messages with context-aware truncation
        messages = None
        if self._context_mgr:
            try:
                # The manager is ONE object per agent and two turns can run at once
                # (two sessions on one server; turns resumed together at startup).
                # History is read BEFORE the manager is touched, so nothing awaits
                # between clear() and build(). With the await inside, the second
                # turn's clear() landed mid-assembly and a session's prompt carried
                # the other session's user message (measured 2026-11-12: two
                # concurrent sessions, one ran the other's tool).
                _prior = history or await self.memory.get_history(sid, limit=20)
                self._context_mgr.clear()
                # Make intent available to context assembly (add_system uses it
                # to skip the heavy technical system-facts block on chit-chat).
                self._context_mgr.set_intent(self._current_intent)
                self._context_mgr.add_system(_turn_sys_prompt)
                for h in _prior:
                    self._context_mgr.add(h["role"], h["content"])
                self._context_mgr.add_user(_user_turn)
                msg_dicts = self._context_mgr.build()
                messages = [Message(role=d["role"], content=d["content"]) for d in msg_dicts]
            except Exception:
                messages = None  # Fall back to manual

        if messages is None:
            messages = [Message(role="system", content=_turn_sys_prompt)]
            if history:
                for h in history:
                    messages.append(Message(role=h["role"], content=h["content"]))
            else:
                stored = await self.memory.get_history(sid, limit=20)
                for h in stored:
                    messages.append(Message(role=h["role"], content=h["content"]))
            messages.append(Message(role="user", content=_user_turn))

        # N44: Preserve recent structured tool-call provenance in stored conversation
        # history so reused AitherAgent instances give small models (e.g. Bonsai 2 2B)
        # positive tool-use demonstrations rather than plain-text Q&A pairs that teach
        # the model to skip calling its registered tools on follow-up turns.
        if not history:
            messages = self._inject_recent_tool_traces(messages, sid)

        if self.prefix_cache_stable and messages and messages[0].role == "system":
            if _chat_prefix_key in self._session_sys_prefix:
                messages[0] = Message(role="system", content=self._session_sys_prefix[_chat_prefix_key])
            else:
                self._remember_bounded(self._session_sys_prefix, _chat_prefix_key, messages[0].content)

        # Inject graph memory context (non-fatal). Retrieve enough, and untruncated
        # enough, that recall stays reliable under a noisy long session — and tell the
        # model to ground in it and NOT fabricate. (Top-3 truncated to 200 chars was
        # too thin: under noise it surfaced PARTIAL facts and weaker models then
        # invented the missing fields.)
        # _mem_grounded: did we find a memory that actually mentions the question's
        # subject? Drives the never-fabricate gate below.
        _mem_grounded = False
        _seen_graph_norms: set[str] = set()
        from adk.graph_memory import graph_memory_enabled as _gm_enabled
        if self._graph and _gm_enabled():
            try:
                # Unified memory (AITHER_UNIFIED_MEMORY=on): authority + spreading
                # activation recall, surfacing [CORRECTION]/[STALE]/… labels.
                # Flag off → plain search(), byte-identical lines (no labels).
                # Session-scoped by default (N8) so another session's facts never
                # leak into this session's prompt unless explicitly opted in.
                from adk.graph_memory import unified_memory_mode as _unified_mode
                _allow_cross = self._cross_session_memory_allowed()
                if _unified_mode() == "on":
                    try:
                        relevant = await self._graph.recall_with_activation(
                            message,
                            limit=6,
                            session_id=sid,
                            allow_cross_session=_allow_cross,
                        )
                    except TypeError:
                        relevant = await self._graph.recall_with_activation(message, limit=6)
                else:
                    try:
                        relevant = await self._graph.search(
                            message,
                            limit=6,
                            session_id=sid,
                            allow_cross_session=_allow_cross,
                            intent_type=self._current_intent,
                        )
                    except TypeError:
                        try:
                            relevant = await self._graph.search(
                                message,
                                limit=6,
                                session_id=sid,
                                allow_cross_session=_allow_cross,
                            )
                        except TypeError:
                            # Backend doesn't support session_id/intent_type
                            relevant = await self._graph.search(message, limit=6)
                relevant = self._filter_graph_nodes_for_session(relevant, sid)
                if relevant:
                    graph_lines = []
                    for n in relevant:
                        if not n.content:
                            continue
                        _norm = _norm_graph_key(n.content)
                        if _is_graph_dup(_norm, _seen_graph_norms):
                            continue
                        _seen_graph_norms.add(_norm)
                        _labs = (n.metadata.get("_authority_labels")
                                 if isinstance(n.metadata, dict) else None)
                        _pref = "".join(f"[{l}] " for l in _labs) if _labs else ""
                        graph_lines.append(f"- {_pref}{n.label}: {n.content[:500]}")
                    if graph_lines:
                        graph_context = (
                            "[MEMORY GRAPH] Recalled facts from prior sessions "
                            "(authoritative for past conversation and personal details). "
                            "This grounding rule applies ONLY to questions asking about "
                            "recalled prior conversation or personal facts — if such a "
                            "detail is NOT present here, say you don't have it on record "
                            "and never invent names, numbers, or dates. Never refuse a "
                            "new task, calculation, or tool call because it is not in "
                            "memory.\n" + "\n".join(graph_lines)
                        )
                        if self.prefix_cache_stable:
                            _ephemeral_user_blocks.append(graph_context)
                        else:
                            messages.insert(1, Message(role="system", content=graph_context))
                    try:
                        from adk.coherence import subject_grounded
                        _joined = " ".join(
                            f"{getattr(n, 'label', '') or ''} {n.content or ''}" for n in relevant)
                        if subject_grounded(_joined, message):
                            _mem_grounded = True
                    except Exception:
                        pass
            except Exception:
                pass

        # Section 8: RECALL BEFORE ACT. What memory already knows about this task
        # (crystallized facts + code-graph symbols) enters as one capped system block
        # ahead of the first tool call. Non-fatal: a missing plane is counted in
        # the crystal's telemetry, never raised here.
        if getattr(self, "crystal", None) is not None:
            try:
                _crystal_block = await self.crystal.recall_block(message)
                if _crystal_block:
                    if self.prefix_cache_stable:
                        _ephemeral_user_blocks.append(_crystal_block)
                    else:
                        messages.insert(1, Message(role="system", content=_crystal_block))
            except Exception as _cexc:  # noqa: BLE001
                logger.warning("[CRYSTAL] recall failed: %s", _cexc)

        # The platform reach, named — the stream_react twin of this line (see
        # _PLATFORM_REACH_LINE): when prefix_cache_stable=True, _turn_system_prompt
        # already includes these static lines so messages[0] stays immutable.
        if not self.prefix_cache_stable:
            if self._tools.get("search_tools") is not None:
                messages.insert(1, Message(role="system",
                                           content=_PLATFORM_REACH_LINE.strip()))
                if self._web_search_allowed() and self._tools.get("web_search") is not None:
                    messages.insert(1, Message(role="system", content=_WEB_REACH_LINE.strip()))
            if self._tools.get("repl_run") is not None:
                messages.insert(1, Message(role="system", content=(
                    "Installed instruments, callable by name: repl_run (persistent Python), "
                    "recurse_file (huge files), predict_engines / predict_conforms "
                    "(world-model engines). Reach for one when the task fits."
                )))

        # Inject typed-memory: active decisions/corrections + authority-ranked
        # recall (non-fatal). Constraints go last so they sit closest to the user
        # turn the model reads.
        if self._typed:
            try:
                recalled = await self._typed.context_block(message, limit=5)
                if recalled:
                    if self.prefix_cache_stable:
                        _ephemeral_user_blocks.append(recalled)
                    else:
                        messages.insert(1, Message(role="system", content=recalled))
                    try:
                        from adk.coherence import subject_grounded
                        if subject_grounded(recalled, message):
                            _mem_grounded = True
                    except Exception:
                        pass
                constraints = await self._typed.constraints_block()
                if constraints:
                    if self.prefix_cache_stable:
                        _ephemeral_user_blocks.append(constraints)
                    else:
                        messages.insert(1, Message(role="system", content=constraints))
            except Exception:
                pass

        # ── NEVER-FABRICATE GATE (companion turns) ──
        # Mirrors Genesis: when a private companion is active and the turn asks
        # about specific shared history that no SUBJECT-GROUNDED memory and no
        # session history covers, return a deterministic honest reply — no LLM
        # call → invention is impossible. Soft "don't invent" prompting alone does
        # not stop weaker local models from confabulating.
        try:
            from adk.coherence import history_may_answer, honest_miss_reply, is_memory_question
            if (self._companion_active() and is_memory_question(message)
                    and not _mem_grounded):
                _coh_hist = history or await self.memory.get_history(sid, limit=20)
                if not history_may_answer(message, _coh_hist):
                    logger.info("[COHERENCE] adk companion memory-question MISS — honest reply, "
                                "no fabrication")
                    return AgentResponse(
                        content=honest_miss_reply(message), session_id=sid)
        except Exception as _coh_e:
            logger.debug("[COHERENCE] adk never-fabricate gate skipped: %s", _coh_e)

        # Recall relevant learned skills BEFORE acting — inject the top matches so the
        # model reuses proven procedures instead of re-deriving them (non-fatal).
        if self._skills:
            try:
                try:
                    matches = self._skills.search(message, k=3, session_id=sid)
                except TypeError:
                    matches = self._skills.search(message, k=3)
                # A skill whose tools this agent no longer has cannot be followed;
                # recalled anyway, the model calls the missing names (2026-10-29).
                matches = [s for s in matches
                           if not s.tools_used
                           or any(self._tools.get(t) is not None for t in s.tools_used)]
                if matches:
                    block = "[LEARNED SKILLS — proven procedures you can reuse]\n" + "\n".join(
                        f"- {s.name}: {s.description} (used {s.success_count}×; tools: "
                        f"{', '.join(s.tools_used[:6])})" for s in matches)
                    if self.prefix_cache_stable:
                        _ephemeral_user_blocks.append(block)
                    else:
                        messages.insert(1, Message(role="system", content=block))
                    self._recalled_skills = matches  # for success bump after the run
            except Exception:
                pass

        # Auto-fire neurons for additional context (non-fatal)
        if self._auto_neurons:
            try:
                neuron_context = await self._auto_neurons.gather_context(message)
                if neuron_context:
                    neuron_context = _dedup_neuron_context(neuron_context, _seen_graph_norms)
                if neuron_context:
                    if self.prefix_cache_stable:
                        _ephemeral_user_blocks.append(neuron_context)
                    else:
                        messages.insert(1, Message(role="system", content=neuron_context))
            except Exception:
                pass

        # Advisor steering: prepend timing+treatment guidance (so the executor
        # consults the advisor at the right moments) and append a brevity request
        # to the user turn (so the advisor stays focused). Mutating the in-list
        # Message only affects what the LLM sees — memory/graph store the original
        # `message` below.
        if _advisor_on and _advisor.system_steering:
            if self.prefix_cache_stable:
                _ephemeral_user_blocks.append(steering_system_block(_advisor))
            else:
                messages.insert(1, Message(role="system", content=steering_system_block(_advisor)))
            for _um in reversed(messages):
                if _um.role == "user":
                    _um.content = (_um.content or "") + "\n\n" + advisor_brevity_line(
                        _advisor.brevity_words)
                    break

        if _ephemeral_user_blocks:
            _ephemeral_tail = "\n\n".join(_ephemeral_user_blocks)
            for _um in reversed(messages):
                if _um.role == "user":
                    if isinstance(_um.content, list):
                        _um.content = [*_um.content, {"type": "text", "text": _ephemeral_tail}]
                    else:
                        _um.content = (f"{_um.content}\n\n{_ephemeral_tail}" if _um.content else _ephemeral_tail)
                    break

        # Store user message (in-memory + persistent JSON)
        await self.memory.add_message(sid, "user", message)
        try:
            store = _get_conversations()
            await store.append_message(sid, "user", message, agent_name=self.name)
        except Exception:
            pass  # Non-fatal — persistent store is best-effort

        # Call LLM (with tool loop if tools registered). Intent-narrow the tool
        # set first (a classified intent keeps _filter_tools_by_intent; unmarked
        # tools stay available for every intent). This is the dominant path —
        # stream_react() applies the same selection (a review found chat() had
        # been left ungated).
        # UNCLASSIFIED turns (intent None/""/DEFAULT — most real input) no longer
        # ship every schema: a core set + a `load_tools(category)` meta-tool whose
        # description names every other category (adk.tool_selection). Measured
        # 2026-09-27: "reply ok" carried 55 schemas, ~5.2k of an 8k window.
        from adk.tool_selection import LOAD_TOOLS_NAME, TurnToolSelection
        _all_tools = self._turn_tools_list()
        _all_tool_names = tuple(getattr(t, "name", "") for t in _all_tools)
        _user_tools = getattr(self, "_user_tool_names", set()) or set()
        _small_ctx = self._is_small_context_model()
        _tsel_key = f"chat:{sid}:{self._current_intent or ''}"
        _cached_sel = self._session_tool_sels.get(_tsel_key) if self.prefix_cache_stable else None
        if (
            _cached_sel is not None
            and tuple(getattr(t, "name", "") for t in getattr(_cached_sel, "_all", ()))
            == _all_tool_names
        ):
            _tool_sel = _cached_sel
        else:
            _tool_sel = TurnToolSelection(
                _all_tools, self._current_intent, _filter_tools_by_intent,
                mode=getattr(self, "tool_selection", None),
                always_include=_user_tools,
                force_compact=_small_ctx,
                builtin_tools=getattr(self, "_builtin_tools", True))
            if self.prefix_cache_stable:
                self._remember_bounded(self._session_tool_sels, _tsel_key, _tool_sel)
        tools_schema = _tool_sel.schemas(self._tools.to_openai_format)
        # A bare clock question needs no tool: its answer is beside it in the user turn.
        # With 87 schemas offered the model still reached for one 2 runs in 3 on the
        # live daemon (2026-10-29: arc_register, arc_solo -- an unrelated side effect).
        # Only a SHORT question with no action verb: "what time is it, then run the
        # build" keeps its tools.
        if (_user_turn is not message and len(message.split()) <= 8
                and not _ACTION_PATTERNS.search(message)):
            tools_schema = []
        if tools_schema and "max_tokens" not in kwargs:
            kwargs["max_tokens"] = _resolve_tool_max_tokens()
        tool_calls_made = []
        _turn_tool_trace: list[dict[str, Any]] = []
        # The user named an image: LOOK at it before the model's first call (same rule as
        # stream_react). Measured 2026-10-05 on this native loop: the 8B called
        # image_smart (a generator) and web-searched its error instead of seeing the file.
        _img = image_reference(message)
        if _img and self._tools.get("look_at") is not None:
            try:
                _seen = str(await self._tools.execute(
                    "look_at", {"image": _img, "question": message[:1000]}))
            except Exception as exc:  # noqa: BLE001 -- the turn continues without it
                _seen = f"(tool error: {type(exc).__name__}: {exc})"
            tool_calls_made.append("look_at")
            messages.append(Message(role="user", content=(
                f"OBSERVATION (look_at, the vision model, already called on {_img}): "
                f"{_seen[:3000]}\nAnswer the user from this.")))
        # Human-in-the-loop approval state. ``_pending_approvals`` collects gated tool
        # calls awaiting a customer decision; ``_paused`` short-circuits the turn so the
        # caller can surface Allow/Deny cards (resume via agent.resume()).
        from adk.approval import get_approval_store, needs_approval
        _approval_store = get_approval_store()
        _pending_approvals: list[dict] = []
        _paused = False
        # Extract inference controls from kwargs (null=auto pattern)
        _tool_choice = kwargs.pop("tool_choice", None)
        _top_p = kwargs.pop("top_p", None)
        _repetition_penalty = kwargs.pop("repetition_penalty", None)
        _explicit_intent = kwargs.pop("intent", None)
        _explicit_multi_file = kwargs.pop("multi_file", None)
        _explicit_route_lane = kwargs.pop("route_lane", None)
        _explicit_effort = kwargs.pop("effort", None)
        _effort = _explicit_effort
        if _effort is None and _auto_effort_enabled():
            _effort = _auto_effort_for_message(message, bool(tools_schema))
        # License effort gate (fail-closed): free (COMMUNITY) tier is capped at
        # effort 3 (small models only). Reasoning effort (7-10) unlocks at
        # Professional tier. Hitting this cap is the organic pull toward upgrade.
        # The gate applies ONLY on the metered gateway (community tier = effort<=3).
        # Self-hosted / BYO / local agents pay for their own inference and keep
        # FULL reasoning effort (7-10) to escalate to reasoning backends.
        # The getattr guard keeps agents constructed before this attribute existed.
        if self._license is not None and getattr(self, "_metered_gateway", False):
            # Fail-closed enforcement for explicit caller effort > cap;
            # auto-derived effort is clamped silently below.
            if _explicit_effort is not None and isinstance(_explicit_effort, int):
                cap = self._license.max_effort()
                if _explicit_effort > cap:
                    from adk.licensing import LicenseError
                    raise LicenseError(
                        f"Reasoning effort {_explicit_effort} requires a paid tier "
                        f"(current: {self._license.license.tier.value}). "
                        f"Upgrade at api.aitherium.com/portal/marketplace/packs"
                    )
            # If we didn't raise, clamp to the max and log (defensive fallback)
            _effort, _capped = self._license.clamp_effort(_effort)
            if _capped:
                logger.info(
                    "Effort capped to %s for agent '%s' (tier=%s). "
                    "Higher reasoning effort requires a paid tier: %s",
                    _effort, self.name, self._license.license.tier.value,
                    "api.aitherium.com/portal/marketplace/packs",
                )
        _effort_int = _effort if isinstance(_effort, int) else 5

        # 2D (Intent × Effort) capability routing: decides fast_local vs
        # deep_coding vs long_ctx_local using (intent, effort, tool_count,
        # multi_file, context_tokens) rather than naive scalar effort >= 7.
        from adk.context_budget import estimate_tokens as _estimate_route_tokens
        _route_decision = self.resolve_route(
            message,
            effort=_effort_int,
            intent=_explicit_intent,
            tool_count=len(tools_schema or ()),
            multi_file=_explicit_multi_file,
            context_tokens=_estimate_route_tokens(messages),
        )
        _effective_route_lane = _explicit_route_lane or _route_decision.lane
        self._last_route_decision = _route_decision
        _route_kw: dict[str, Any] = (
            {"route_lane": _effective_route_lane}
            if getattr(self.llm, "supports_capability_routing", False)
            else {}
        )

        # Token quota hard-block: refuse the LLM call when the free-tier monthly
        # budget is exhausted, rather than silently overspending. Returns a clear,
        # actionable error message specific to the backend. Never blocks BYO or local
        # backends (they bypass the quota check entirely).
        try:
            from adk.metering import QuotaAction
            if self.meter.can_spend(estimated_tokens=0) == QuotaAction.HARD_LIMIT:
                _backend = self.meter._backend_type
                _tier = self._license.license.tier.value if self._license else "community"

                if _backend == "gateway":
                    msg = (
                        f"You've reached your monthly token limit on the {_tier} tier "
                        "(100k tokens/month on Aitherium's cloud). "
                        "Options:\n"
                        "1. Upgrade to a paid tier: https://aitherium.com/buy\n"
                        "2. Use local llama.cpp/vLLM (free): adk backend set llamacpp\n"
                        "3. Use your own API key (Anthropic/OpenAI/DeepSeek): adk keys set <provider>"
                    )
                else:
                    msg = (
                        f"Token quota error (backend: {_backend}). "
                        "This should not happen on BYO or local backends (they are never capped). "
                        "Check logs for details: https://aitherium.com/help"
                    )
                unregister_steering_queue(sid)
                return AgentResponse(
                    content=msg,
                    session_id=sid,
                    finish_reason="quota_exceeded",
                )
        except Exception:
            pass

        # Effort-scaled ceiling: a triage turn gets 4 iterations, a deep build
        # gets 40. The LoopGuard circuit-breaker budget scales with it so a long
        # legitimate turn is not broken for making many (distinct) tool calls.
        _loop_ceiling = _max_tool_loops(_effort_int)
        loop_guard = LoopGuard(
            warn_threshold=2,
            block_threshold=4,
            circuit_break_total=_loop_ceiling + 5,
            effort_level=_effort_int,
        )
        _steered_once = False  # Track turn-1 tool-call steering
        _reasoning_nudged = False  # Track reasoning-only finish_reason=length nudge
        _retry_nudges = 0  # announced-but-not-made retries pushed back (announces_retry)
        _token_counts_per_iter: list[int] = []  # Gap H: diminishing returns tracking
        _max_output_escalated = False  # Gap 3: track if we already escalated
        _exhausted_loops = False  # True when we fall out still wanting tools
        _read_cache: dict[str, int] = {}  # exact read-only call key -> turn_idx (cleared on write/exec)
        _chat_cache_read_tokens = 0

        # Turn token budget (opt-in). When the caller supplies `token_budget`, a
        # model that stops early with budget to spare gets nudged to keep working
        # rather than being taken at its word - see adk.context_budget.TurnBudget.
        # An explicit `token_budget=` always wins; otherwise it is derived from
        # effort, which grants one only at tiers 7-10 (deep work that is meant to
        # run to completion). Tiers 1-6 get None and behave exactly as before.
        from adk.context_budget import TurnBudget, default_token_budget
        _explicit_budget = kwargs.pop("token_budget", "__unset__")
        _turn_budget = TurnBudget(
            _explicit_budget if _explicit_budget != "__unset__"
            else default_token_budget(_explicit_effort if isinstance(_explicit_effort, int) else None)
        )
        if _turn_budget.enabled:
            logger.debug(
                "[REACT] Turn budget %d tokens (effort %s)",
                _turn_budget.budget, _effort_int,
            )
        _tokens_this_turn = 0

        for _loop_idx in range(_loop_ceiling):
            # Final-iteration warning: tell the model this is its last tool turn so
            # it spends it on a conclusion rather than starting a new investigation
            # it will never finish. Without this the loop just stops mid-thought.
            if _loop_idx == _loop_ceiling - 1 and _loop_idx > 0:
                messages.append(Message(
                    role="user",
                    content=(
                        "[FINAL TOOL ITERATION] This is your last opportunity to call "
                        "tools. Make only calls you need to conclude, then give your "
                        "final answer. If the task is genuinely incomplete, say so "
                        "explicitly and state what remains - do not present partial "
                        "work as finished."
                    ),
                ))
            # Check if circuit breaker tripped from previous iteration
            if loop_guard.tripped and _effort_int < 4:
                logger.info("Loop guard circuit breaker tripped — forcing synthesis")
                break

            # ── Mid-turn steering: drain and inject user follow-ups ──
            # Allows clients to inject messages via /chat/steer between tool
            # iterations. Both inputs and hints ride as user messages so strict
            # chat templates (Bonsai/Qwen/DeepSeek) never see a non-index-0
            # system role.
            try:
                _steering_msgs = drain_steering_inputs(sid)
                if _steering_msgs:
                    for _steer_msg in _steering_msgs:
                        messages.append(Message(role="user", content=_steer_msg))
                        logger.debug("[STEERING] Injected user follow-up: %s", _steer_msg[:50])

                _steering_hints = drain_steering_hints(sid)
                if _steering_hints:
                    combined_hints = "\n".join(_steering_hints)
                    messages.append(Message(role="user", content=f"[STEERING HINT]\n{combined_hints}"))
                    logger.debug("[STEERING] Injected %d steering hints", len(_steering_hints))

                # Background tool completions (opt-in): hand the model whatever
                # finished since the last iteration as a new message.
                _bg_reg = getattr(self, "_background", None)
                if _bg_reg is not None:
                    for _bev in _bg_reg.drain_events():
                        _btxt = str(_bev.get("text") or "")
                        if _btxt:
                            messages.append(Message(role="user", content=_btxt))
            except Exception as _steer_err:
                logger.warning("Steering drain error (non-fatal): %s", _steer_err)

            # ── Gap K: Message normalization ──
            # Merge leading system blocks into index 0, demote any stray
            # non-leading system role to user, merge consecutive user turns,
            # and strip empties.
            messages = _normalize_messages_for_llm(messages)

            # ── Context budgeting (was: "Gap 6 micro-compaction") ──
            # This used to overwrite every tool result older than the last 5 with
            # "[Prior result cleared]" - count-based amnesia that (a) destroyed
            # findings instead of compressing them, so the agent re-read files it
            # had already read and tripped its own LoopGuard duplicate detector,
            # and (b) ignored the actual context window entirely. Now: token-budgeted
            # two-layer compaction (snip -> summarize) that preserves the
            # assistant-tool_calls -> tool-results pairing invariant. See
            # adk/context_budget.py.
            from adk.context_budget import calibrate_overhead, estimate_tokens, maybe_compact

            async def _summarize_history(prompt: str) -> str:
                # Pinned to the SAME model as the turn: effort=2 alone lets the router
                # pick its cheap tier, which the fleet scheduler served from a cloud
                # fallback (measured 2026-09-21: mesa-2394's only compaction call came
                # back from deepseek_api on a bonsai2-27b arm -- the served-by check
                # raised inside the summarizer, maybe_compact swallowed it, and the
                # instance ran on unsummarized until the slot overflowed).
                _summary_resp = await self.llm.chat(
                    [Message(role="user", content=prompt)],
                    effort=2,  # cheap: summarization is not a reasoning task
                    model=(getattr(self.llm, "model", None)
                           or getattr(self.llm, "_model", None)),
                )
                _summary_text = _summary_resp.content or ""
                # Section 8: compaction WRITES. The facts in this summary are
                # crystallized into awm at the task's scope before the window
                # forgets them; a memory fault is logged, never fatal to the turn.
                if getattr(self, "crystal", None) is not None:
                    try:
                        await self.crystal.crystallize(_summary_text)
                    except Exception as _cexc:  # noqa: BLE001
                        logger.warning("[CRYSTAL] crystallize failed: %s", _cexc)
                return _summary_text

            # ── Pillar 2 + Pillar 6 Surgical Context Budget (16K-24K for local/sub-bit models) ──
            _surgical_crystal = getattr(self, "_surgical_context", None)
            if _surgical_crystal is not None:
                try:
                    from adk.surgical_context import (
                        DEFAULT_PRESERVE_LAST_TURNS,
                        DEFAULT_SURGICAL_HARD_CAP_TOKENS,
                        DEFAULT_SURGICAL_TARGET_TOKENS,
                        apply_surgical_context_budget,
                    )

                    _s_target = int(getattr(self, "_surgical_target_tokens", DEFAULT_SURGICAL_TARGET_TOKENS) or DEFAULT_SURGICAL_TARGET_TOKENS)
                    _s_hard = int(getattr(self, "_surgical_hard_cap_tokens", DEFAULT_SURGICAL_HARD_CAP_TOKENS) or DEFAULT_SURGICAL_HARD_CAP_TOKENS)
                    _s_keep = int(getattr(self, "_surgical_preserve_turns", DEFAULT_PRESERVE_LAST_TURNS) or DEFAULT_PRESERVE_LAST_TURNS)
                    messages, _s_stats = apply_surgical_context_budget(
                        messages,
                        target_tokens=_s_target,
                        hard_cap_tokens=_s_hard,
                        preserve_last_turns=_s_keep,
                        trial_crystal=_surgical_crystal,
                        overhead_tokens=getattr(self, "_context_overhead", 0),
                        make_message=lambda role, content: Message(role=role, content=content),
                    )
                    if _s_stats.get("compacted"):
                        logger.info(
                            "[SURGICAL] Context compacted at iter %d: %d -> %d tok (receipts=%d, dropped=%d, facts=%d)",
                            _loop_idx,
                            _s_stats["before_tokens"],
                            _s_stats["after_tokens"],
                            _s_stats["receipts_created"],
                            _s_stats["dropped_messages"],
                            _s_stats["crystal_facts"],
                        )
                        if getattr(self, "crystal", None) is not None:
                            await _surgical_crystal.sync_to_crystal(self.crystal)
                except Exception as _sexc:  # noqa: BLE001 - fail-open to maybe_compact
                    logger.debug("[SURGICAL] apply_surgical_context_budget skipped: %s", _sexc)

            # L3b: the estimator sees message chars only; the provider's last real
            # prompt_tokens carries the schema + system prompt + tokenizer gap, so the
            # threshold is judged on estimate + that measured overhead (0 until the
            # first response reports usage). Always keep messages[0] system prefix intact
            # outside compaction so Layer-2 summarization never invalidates prefix caches.
            _sys_head, _conv_tail = (
                (messages[:1], messages[1:])
                if (messages and messages[0].role == "system")
                else ([], messages)
            )
            _compacted_tail, _did_compact = await maybe_compact(
                _conv_tail,
                model=getattr(self.llm, "model", None),
                summarize=_summarize_history,
                make_message=lambda role, content: Message(role=role, content=content),
                overhead_tokens=getattr(self, "_context_overhead", 0) + (estimate_tokens(_sys_head) if _sys_head else 0),
                limit_override=self._compaction_limit(),
            )
            messages = _sys_head + _compacted_tail
            if _did_compact:
                logger.info("[REACT] History compacted at iteration %d", _loop_idx)

            # ── Gap 4: Tool result pairing guarantee ──
            # Scan for assistant messages with tool_calls that lack matching tool results
            _seen_tool_ids: set[str] = set()
            for _msg in messages:
                if _msg.role == "tool" and _msg.tool_call_id:
                    _seen_tool_ids.add(_msg.tool_call_id)
            _orphan_patches: list[Message] = []
            for _i, _msg in enumerate(messages):
                if _msg.role == "assistant" and _msg.tool_calls:
                    for _tc in _msg.tool_calls:
                        _tc_id = _tc.get("id", "") if isinstance(_tc, dict) else getattr(_tc, "id", "")
                        if _tc_id and _tc_id not in _seen_tool_ids:
                            _orphan_patches.append(Message(
                                role="tool",
                                content=json.dumps({"error": "orphaned_tool_call", "message": "No result was returned for this tool call."}),
                                tool_call_id=_tc_id,
                            ))
                            _seen_tool_ids.add(_tc_id)
            if _orphan_patches:
                logger.debug("[REACT] Injecting %d synthetic tool results for orphaned calls", len(_orphan_patches))
                messages.extend(_orphan_patches)

            # Advisor conversation cap (client-side): once exhausted, drop the
            # tool AND strip advisor blocks from history together — the API 400s
            # if advisor_tool_result blocks remain while the tool is gone.
            if (_advisor_on and _advisor.conversation_cap
                    and _advisor_calls_used >= _advisor.conversation_cap):
                _advisor_on = False
                for _cm in messages:
                    if _cm.content_blocks:
                        _cm.content_blocks = strip_advisor_blocks(_cm.content_blocks)
                logger.info(
                    "[ADVISOR] conversation cap (%d) reached — advisor disabled for this turn",
                    _advisor.conversation_cap,
                )

            _est_at_send = estimate_tokens(messages)
            try:
                resp = await self.llm.chat(
                    messages, tools=tools_schema, effort=_effort,
                    tool_choice=_tool_choice, top_p=_top_p,
                    repetition_penalty=_repetition_penalty,
                    advisor=(_advisor if _advisor_on else None),
                    **_route_kw, **kwargs,
                )
            except Exception as _exc:  # noqa: BLE001 - only the overflow shape is handled
                _requested = getattr(_exc, "requested_tokens", 0)
                if not _requested and type(_exc).__name__ != "ContextOverflowError":
                    raise
                # L3c: the provider named the real size of the request that did not
                # fit. Learn the overhead from it, compact ONCE against it, retry once.
                # A second overflow is the caller's problem, not a loop.
                _learned = calibrate_overhead(_est_at_send, _requested) if _requested \
                    else max(getattr(self, "_context_overhead", 0), 4096)
                self._context_overhead = max(getattr(self, "_context_overhead", 0), _learned)
                _limit_said = getattr(_exc, "limit_tokens", 0) or 0
                if _limit_said > 0:
                    # the provider named the slot: budget against THAT from now on
                    self._context_limit_observed = int(_limit_said)
                # P1-1/A8: if tool schemas drove the overflow (e.g. 43-92 tools on an 8K
                # local model), shrink tools_schema to compact core + user tools before retrying.
                _retry_tools = tools_schema
                if _retry_tools and len(_retry_tools) > 12:
                    _compact_sel = TurnToolSelection(
                        _all_tools, None, _filter_tools_by_intent,
                        mode="core", always_include=_user_tools, force_compact=True,
                    )
                    _retry_tools = _compact_sel.schemas(self._tools.to_openai_format)
                    tools_schema = _retry_tools
                logger.warning("[CONTEXT] overflow (%s tokens requested) -- compacting with "
                               "overhead %d (tools=%d) and retrying once", _requested or "?",
                               self._context_overhead, len(_retry_tools or []))
                messages, _ = await maybe_compact(
                    messages, model=getattr(self.llm, "model", None),
                    summarize=_summarize_history,
                    make_message=lambda role, content: Message(role=role, content=content),
                    overhead_tokens=self._context_overhead,
                    limit_override=self._compaction_limit(),
                )
                _est_at_send = estimate_tokens(messages)
                resp = await self.llm.chat(
                    messages, tools=_retry_tools, effort=_effort,
                    tool_choice=_tool_choice, top_p=_top_p,
                    repetition_penalty=_repetition_penalty,
                    advisor=(_advisor if _advisor_on else None),
                    **_route_kw, **kwargs,
                )
            _overhead = calibrate_overhead(_est_at_send, getattr(resp, "prompt_tokens", 0))
            if _overhead:
                self._context_overhead = _overhead
            _chat_cache_read_tokens += int(getattr(resp, "cache_read_tokens", 0) or 0)

            # ── Reasoning-only output-cap recovery ──
            # Thinking models (DeepSeek V4 Flash, Bonsai 2.5) can burn their entire
            # max_tokens budget inside reasoning_content (`finish_reason="length"`,
            # no tool calls, content empty or promoted verbatim from reasoning).
            # Continuing raw thinking prose via Gap 3 wastes another turn; instead,
            # nudge once to stop deliberating and emit the tool call directly.
            _resp_reasoning = (getattr(resp, "reasoning", "") or "").strip()
            _resp_content_s = (resp.content or "").strip()
            _reasoning_exhausted = (
                resp.finish_reason == "length"
                and not resp.tool_calls
                and bool(tools_schema)
                and bool(_resp_reasoning)
                and (not _resp_content_s or _resp_content_s == _resp_reasoning)
            )
            if (_reasoning_exhausted and not _reasoning_nudged
                    and _loop_idx < _loop_ceiling - 1):
                _reasoning_nudged = True
                logger.info(
                    "[REACT] Output budget exhausted inside reasoning (no tool calls) — nudging to act"
                )
                messages.append(Message(
                    role="assistant",
                    content="",
                    reasoning=(getattr(resp, "reasoning", "") or None),
                ))
                messages.append(Message(role="user", content=_REASONING_EXHAUSTED_NUDGE_MSG))
                continue

            # ── Gap 3: continuation on output-cap truncation ──
            # finish_reason == "length" → continue + STITCH via the shared adk
            # primitive (adk.llm.continuation), the one source of truth for
            # continue-until-complete across every provider/call-site. This
            # replaces the old inline doubling-retry, which REPLACED the partial
            # (losing earlier text in resp.content) instead of stitching, and
            # mutated the live message history with continuation scaffolding.
            # Never continue a tool-call turn — that is the ReAct loop's job.
            if (resp.finish_reason == "length"
                    and not _max_output_escalated
                    and not resp.tool_calls):
                _max_output_escalated = True

                async def _continue_chat(_msgs):
                    return await self.llm.chat(
                        _msgs, tools=tools_schema, effort=_effort,
                        tool_choice=_tool_choice, top_p=_top_p,
                        repetition_penalty=_repetition_penalty,
                        advisor=(_advisor if _advisor_on else None),
                        **_route_kw, **kwargs,
                    )

                resp = await run_continuation(_continue_chat, messages, resp)

            # Accumulate advisor usage for this iteration (Opus sub-inference,
            # metered apart from the executor). resp is now settled for the turn.
            if _advisor_on:
                _advisor_calls_used += resp.advisor_calls
                _advisor_in_total += resp.advisor_input_tokens
                _advisor_out_total += resp.advisor_output_tokens

            # ── Gap H: Diminishing returns detection ──
            _iter_tokens = resp.completion_tokens or len((resp.content or "").split())
            _token_counts_per_iter.append(_iter_tokens)
            # Running turn spend, for the TurnBudget continue/stop decision.
            _tokens_this_turn += resp.tokens_used or _iter_tokens
            if len(_token_counts_per_iter) >= 3:
                _recent = _token_counts_per_iter[-3:]
                if all(t < 500 for t in _recent):
                    logger.debug("[REACT] Diminishing returns — 3+ iterations with < 500 tokens each")
                    messages.append(Message(
                        role="user",
                        content=(
                            "[DIMINISHING RETURNS] The last 3 iterations produced very little output. "
                            "Consider concluding with a synthesis of what you have found so far."
                        ),
                    ))

            if not resp.tool_calls:
                # ── finish_reason mismatch & streamed XML tool-call recovery ──
                # Model signalled tool use (or emitted XML tool-call syntax over
                # chat_stream with finish_reason="stop") without structured tool_calls.
                # Extract calls from content first, then nudge once if unparsed.
                from adk.llm.base import extract_tool_calls_from_text, has_text_tool_call
                if ((resp.finish_reason in ("tool_calls", "tool_use")
                        or has_text_tool_call(resp.content or ""))
                        and resp.content and tools_schema):
                    _recovered, _cleaned = extract_tool_calls_from_text(
                        resp.content, finish_reason_hint=resp.finish_reason,
                    )
                    if _recovered:
                        logger.debug(
                            "[REACT] Recovered %d tool calls from content text",
                            len(_recovered),
                        )
                        resp = LLMResponse(
                            content=_cleaned,
                            model=resp.model,
                            tokens_used=resp.tokens_used,
                            prompt_tokens=resp.prompt_tokens,
                            completion_tokens=resp.completion_tokens,
                            latency_ms=resp.latency_ms,
                            tool_calls=_recovered,
                            finish_reason=resp.finish_reason,
                            effort_level=resp.effort_level,
                            cache_status=resp.cache_status,
                        )
                        # Fall through to tool execution below
                    elif not _steered_once:
                        # Model described tools in prose — nudge to use proper format
                        _steered_once = True
                        logger.debug(
                            "[REACT] finish_reason=%s but no structured calls — nudging",
                            resp.finish_reason,
                        )
                        messages.append(Message(role="assistant", content=resp.content or "",
                                     reasoning=(getattr(resp, "reasoning", "") or None)))
                        messages.append(Message(role="user", content=(
                            "You indicated you want to call a tool but didn't produce "
                            "a structured tool call. You MUST call tools using the "
                            "provided function calling format. Do not describe the "
                            "call — actually invoke it. Try again."
                        )))
                        # Force it at the API level too — a text nudge alone let the
                        # model acknowledge the tool by name in prose again without
                        # actually invoking it (reproduced live against qwen3.6-27b).
                        _tool_choice = "required"
                        continue

                # Turn-1 tool-call steering: if LLM didn't use tools on first
                # turn and tools are available AND the user explicitly requested
                # an action (not just chatting), inject steering and retry once.
                # Heuristic: steer if tool_choice was explicitly set, or if the
                # message contains action verbs typical of tool-requiring tasks.
                # No effort floor here — this is a correctness safety net, not a
                # premium feature; gating it at effort>=6 meant default-effort
                # chat calls (effort_int=5) never got steered at all (verified
                # live: default call returned bare "file_read" text, tool_calls=[]).
                # N44: On reused multi-turn agents with custom user tools, if previous turns
                # in this session invoked a user tool and Turn 1 suddenly returned plain text
                # with zero tool calls (small 2B model copying an earlier answer for a new ID),
                # force one structured tool retry.
                _prior_traces = (getattr(self, "_session_tool_traces", None) or {}).get(sid) or []
                _reuse_needs_tool = bool(
                    _user_tools
                    and _prior_traces
                    and not _is_conversational_ack(message)
                    and (
                        _message_matches_user_tools(message, tools_schema, _user_tools)
                        or _is_followup_id_reference(message, _prior_traces, _user_tools)
                    )
                    and any(
                        c.get("name") in _user_tools
                        for tr in _prior_traces
                        for c in (tr.get("calls") or [])
                    )
                )
                if (_loop_idx == 0 and tools_schema and not _steered_once
                        and (
                            _should_steer_tool_use(
                                message,
                                _tool_choice,
                                tools_schema=tools_schema,
                                user_tools=_user_tools,
                                prior_traces=_prior_traces,
                            )
                            or _reuse_needs_tool
                        )):
                    _steered_once = True
                    logger.debug("[REACT] Turn-1 no tool call — injecting steering retry")
                    messages.append(Message(role="assistant", content=resp.content or "",
                                     reasoning=(getattr(resp, "reasoning", "") or None)))
                    messages.append(Message(role="user", content=_TOOL_STEERING_MSG))
                    _tool_choice = "required"
                    continue

                # ── Continue-when-there-is-room ──
                # "No tool calls" used to mean "done", unconditionally. On a long
                # task that hands the model an easy exit: it loses momentum, writes
                # a summary of its progress, and the loop accepts that as the
                # finished turn. When the caller allotted a token budget and most of
                # it is unspent, push for another iteration instead. Stopping then
                # requires an honest signal - budget nearly spent, or output that
                # has stopped progressing. No budget configured -> unchanged.
                # Gated on the turn having actually USED tools. A turn that never
                # called one is a conversational answer, not an unfinished task,
                # and pushing it produces padding — observed live: "name three
                # risks, be brief" at effort 9 got nudged repeatedly with nothing
                # left to do. Real work in this loop goes through tools; if none
                # were called, there is nothing for another iteration to finish.
                if (_turn_budget.enabled and _loop_idx < _loop_ceiling - 1
                        and tool_calls_made):
                    _continue, _nudge = _turn_budget.should_continue(
                        _tokens_this_turn,
                        output_tokens_this_turn=sum(_token_counts_per_iter),
                    )
                    if _continue:
                        logger.info(
                            "[REACT] Model stopped at %d/%s tokens - nudging to "
                            "continue (continuation %d)",
                            _tokens_this_turn, _turn_budget.budget,
                            _turn_budget.continuations,
                        )
                        messages.append(
                            Message(role="assistant", content=resp.content or "",
                                     reasoning=(getattr(resp, "reasoning", "") or None))
                        )
                        messages.append(Message(role="user", content=_nudge))
                        continue
                    logger.debug(
                        "[REACT] Turn budget says stop: %s", _turn_budget.stopped_for,
                    )

                # An announced retry is not an answer: hand the turn back, at most
                # _MAX_RETRY_NUDGES times, and only once tools have been used.
                if (tool_calls_made and _retry_nudges < _MAX_RETRY_NUDGES
                        and _loop_idx < _loop_ceiling - 1
                        and announces_retry(strip_internal_tags(resp.content or ""))):
                    _retry_nudges += 1
                    logger.info("[REACT] Reply announced a retry without making it - "
                                "nudging (%d)", _retry_nudges)
                    messages.append(
                        Message(role="assistant", content=resp.content or "",
                                 reasoning=(getattr(resp, "reasoning", "") or None))
                    )
                    messages.append(Message(role="user", content=_RETRY_NUDGE_MSG))
                    continue

                # No tool calls — we have the final answer
                content = strip_internal_tags(resp.content)
                # Output safety check
                if self._safety:
                    try:
                        from adk.safety import check_output
                        out_result = check_output(content)
                        if not out_result.safe:
                            content = out_result.sanitized_content
                    except Exception:
                        pass
                # OUTPUT-side never-fabricate backstop (companion turns; no-op otherwise).
                content = await self._companion_grounding_repair(content, message, sid)
                await self.memory.add_message(sid, "assistant", content)
                if _turn_tool_trace:
                    self._record_turn_tool_trace(sid, content, _turn_tool_trace)
                try:
                    store = _get_conversations()
                    await store.append_message(sid, "assistant", content, agent_name=self.name)
                except Exception:
                    pass
                # Record metering
                self.meter.record_usage(
                    tokens=resp.tokens_used,
                    model=resp.model,
                    latency_ms=resp.latency_ms,
                )
                _total_ms = (time.perf_counter() - _chat_start) * 1000
                if self._events:
                    try:
                        await self._events.emit(
                            "chat_response", agent=self.name,
                            tokens_used=resp.tokens_used, model=resp.model,
                            latency_ms=_total_ms, session_id=sid,
                        )
                    except Exception:
                        pass
                # Auto-ingest conversation into graph memory (fire-and-forget)
                if self._graph and _gm_enabled() and not coherence.is_memory_question(message):
                    try:
                        # FEEDBACK-LOOP GUARD: ingest ONLY the user's turn (ground
                        # truth they shared) — never the assistant's own generated
                        # reply. Storing model output as memory lets a fabrication be
                        # recalled + elaborated next turn (compounding, permanent).
                        # And NEVER ingest a memory-QUESTION: a question ("do you
                        # remember Italy?") is not a fact, and storing it lets the
                        # question self-ground on the next ask, defeating the gate.
                        await self._graph.ingest_conversation(sid, [
                            {"role": "user", "content": message},
                        ])
                        # Unified memory: also store the user turn as a typed,
                        # role-classified record (correction/decision/preference…)
                        # so authority recall + governance see it. Flag-gated.
                        from adk.graph_memory import unified_memory_mode as _umm
                        if _umm() == "on":
                            from adk.typed_memory import infer_role
                            from adk.unified_contract import MemoryRecord
                            await self._graph.store(MemoryRecord(
                                content=message, role=infer_role(message),
                                source="user", confidence=0.7,
                                scope_namespace=sid,
                            ))
                    except Exception:
                        pass
                await self._learn_after(message, content, tool_calls_made, session_id=sid)
                # Turn finished (model stopped calling tools) — clear any approval pause
                # so a later identical gated call re-prompts instead of reusing a decision.
                try:
                    _approval_store.clear(sid)
                except Exception:  # noqa: BLE001
                    pass
                return AgentResponse(
                    content=content,
                    model=resp.model,
                    tokens_used=resp.tokens_used,
                    prompt_tokens=resp.prompt_tokens,
                    completion_tokens=resp.completion_tokens,
                    latency_ms=resp.latency_ms,
                    tool_calls_made=tool_calls_made,
                    artifacts=[a.to_dict() for a in _get_session_artifacts(sid)],
                    session_id=sid,
                    finish_reason=resp.finish_reason,
                    effort_level=resp.effort_level,
                    cache_status=resp.cache_status or ("hit" if _chat_cache_read_tokens else ""),
                    cache_read_tokens=_chat_cache_read_tokens,
                    prompt_cache_hit_tokens=_chat_cache_read_tokens,
                    advisor_calls=_advisor_calls_used,
                    advisor_input_tokens=_advisor_in_total,
                    advisor_output_tokens=_advisor_out_total,
                )

            # Execute tool calls with loop guard checks.
            #
            # CRITICAL message-structure invariant: an assistant message that
            # declares tool_calls MUST be immediately followed by EXACTLY one
            # `tool` result per tool_call_id, CONTIGUOUSLY, with no other role
            # interleaved. OpenAI tolerates an interleaved system/user message
            # here; DeepSeek and strict vLLM chat templates reject it with a 400
            # ("insufficient tool messages following tool_calls message"). So
            # loop-guard nudges are NEVER inserted between tool results — the
            # per-call guidance is folded into that call's own tool result, and
            # any standalone steering is deferred to AFTER the whole batch.
            # When the advisor is active, carry the raw native assistant content
            # (text + tool_use + advisor blocks) so the next iteration round-trips
            # the advisor_tool_result verbatim (the API 400s on orphaned blocks).
            # tool_calls stays set for the loop's own bookkeeping; content_blocks
            # (when present) is what the Anthropic provider actually sends.
            messages.append(Message(
                role="assistant",
                content=resp.content or "",
                tool_calls=[
                    {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}
                    for tc in resp.tool_calls
                ],
                content_blocks=(resp.raw_content_blocks or None),
                # a thinking-mode API refuses the next round without it (DeepSeek
                # v4-pro, 2026-09-21); non-thinking backends never see the key
                reasoning=(getattr(resp, "reasoning", "") or None),
            ))

            # World model advisory: consult the learned model to reorder tool choices.
            # In shadow mode, log the advice; in steer mode, reorder the execution.
            try:
                if (self._wm is not None and self._wm_prev_state is not None
                        and len(resp.tool_calls) > 1):
                    from adk.worldmodel import MODE_SHADOW, MODE_STEER, wm_mode
                    mode = wm_mode()
                    if mode in (MODE_SHADOW, MODE_STEER):
                        candidates = [tc.name for tc in resp.tool_calls]
                        adv = self._wm.advise(self._wm_prev_state, candidates)
                        if adv:
                            logger.info("[WM] Advisory: stage=%s, order=%s, scores=%s",
                                        adv.get("stage"), adv.get("order"), adv.get("scores"))
                            if mode == MODE_STEER and adv.get("order"):
                                # Reorder tool_calls by the advisory order (stable permutation)
                                advised_order = adv["order"]
                                known_order = {tc.name: i for i, tc in enumerate(resp.tool_calls)}
                                # Separate known tools (in advised order) + unknowns (append at end)
                                reordered = []
                                seen = set()
                                for tool_name in advised_order:
                                    if tool_name in known_order and tool_name not in seen:
                                        reordered.append(resp.tool_calls[known_order[tool_name]])
                                        seen.add(tool_name)
                                # Append any tools not in the advice (maintain relative order)
                                for tc in resp.tool_calls:
                                    if tc.name not in seen:
                                        reordered.append(tc)
                                # Verify it's a valid permutation (same set, same count)
                                if (len(reordered) == len(resp.tool_calls) and
                                        set(tc.name for tc in reordered) == set(tc.name for tc in resp.tool_calls)):
                                    resp.tool_calls = reordered
                                    logger.debug("[WM] Reordered tool calls: %s", advised_order)
            except Exception:
                pass

            # Two passes. Pass 1 (serial, in emitted order) runs the loop guard and
            # the approval gate and decides what executes. Pass 2 executes: runs of
            # adjacent read-only async calls go out together (asyncio.gather), any
            # other call is a barrier that runs alone, so writes keep their order.
            # Results land in _results and are appended in the model's order, so
            # the contiguous assistant->tool pairing above still holds.
            _deferred_nudges: list[str] = []
            _results: dict[str, str] = {}
            _to_run: list[Any] = []
            _read_keys_for_id: dict[str, str] = {}
            _batch_read_seen: set[str] = set()
            for tc in resp.tool_calls:
                verdict = loop_guard.check(tc.name, tc.arguments)

                if verdict.action == LoopAction.CIRCUIT_BREAK:
                    logger.warning("Loop guard CIRCUIT BREAK: %s", verdict.reason)
                    tool_calls_made.append(f"{tc.name}[circuit_break]")
                    _results[tc.id] = json.dumps({
                        "error": "circuit_break", "message": verdict.reason,
                        "guidance": verdict.nudge_message})
                    _deferred_nudges.append(verdict.nudge_message)
                    # Fire metrics + Pulse alert
                    get_metrics().record_loop_guard_break()
                    _fire_pulse_loop_break(self.name, tc.name, loop_guard.stats.total_checks)
                    continue

                if verdict.action == LoopAction.BLOCK:
                    logger.info("Loop guard BLOCKED: %s", verdict.reason)
                    tool_calls_made.append(f"{tc.name}[blocked]")
                    _results[tc.id] = json.dumps({
                        "error": "blocked_duplicate", "message": verdict.reason,
                        "guidance": verdict.nudge_message})
                    continue

                if verdict.action == LoopAction.WARN:
                    logger.debug("Loop guard WARN: %s", verdict.reason)
                    _deferred_nudges.append(verdict.nudge_message)

                # Read-only duplicate-call cache (mirrors stream_react's _call_steps):
                # if the exact same read-only tool+args already succeeded with no
                # intervening state-changing tool, return a short pointer instead of
                # re-reading and duplicating file contents into context.
                _tc_is_read = _is_read_only_tool(self._tools, tc.name)
                if _tc_is_read:
                    _rc_args = json.dumps(tc.arguments, sort_keys=True, default=str)
                    _rc_key = f"{tc.name}:{_rc_args}"
                    _prev_turn = _read_cache.get(_rc_key)
                    if _prev_turn is not None or _rc_key in _batch_read_seen:
                        _turn_label = f"turn {_prev_turn}" if _prev_turn is not None else "earlier in this turn"
                        tool_calls_made.append(f"{tc.name}[cached]")
                        _results[tc.id] = (
                            f"[CACHED — unchanged since {_turn_label}: exact same "
                            f"{tc.name}({_rc_args[:200]}) output is already in the "
                            "conversation above. Do not re-read; proceed to edit, "
                            "test, or give your final answer.]"
                        )
                        continue
                    _batch_read_seen.add(_rc_key)
                    _read_keys_for_id[tc.id] = _rc_key
                else:
                    # Any state-changing / shell tool invalidates cached reads.
                    _read_cache.clear()
                    _batch_read_seen.clear()
                    _tc_tokens = (tc.name or "").lower().replace("-", "_").replace(".", "_").split("_")
                    if any(t in _WRITE_TOOL_TOKENS for t in _tc_tokens):
                        loop_guard.invalidate_on_mutation()

                # ── Human-in-the-loop approval gate ──
                # A tool whose policy is always_ask pauses the turn until the customer
                # allows/denies it. On resume the turn re-runs (adk rebuilds the loop from
                # memory) with the decision recorded, so the gate consumes it here on the
                # second pass: deny → feed a denial observation; allow → fall through to
                # execute; undecided → record the pending call and pause the whole turn.
                if needs_approval(self.name, tc.name, tc.arguments):
                    # Per call: an allow covers the args on the card, not the tool.
                    _decision = _approval_store.decision_for(
                        sid, tc.name,
                        tc.arguments if isinstance(tc.arguments, dict) else {})
                    if _decision == "deny":
                        tool_calls_made.append(f"{tc.name}[denied]")
                        _results[tc.id] = json.dumps({
                            "error": "denied", "message": "The user denied this tool call."})
                        continue
                    if _decision != "allow":
                        _pending_approvals.append({
                            "tool_use_id": tc.id, "tool": tc.name,
                            "args": tc.arguments if isinstance(tc.arguments, dict) else {},
                        })
                        _paused = True
                        break

                # ALLOW or WARN — queue for execution
                tool_calls_made.append(tc.name)
                _to_run.append(tc)

            async def _exec_one(tc: Any) -> str:
                if self._events:
                    try:
                        await self._events.emit(
                            "tool_call", agent=self.name,
                            tool=tc.name, arguments=tc.arguments,
                        )
                    except Exception:
                        logger.debug("tool_call event emit failed", exc_info=True)
                _tool_start = time.perf_counter()
                # Principal-authority gate (G23): when the caller supplied an
                # AuthContext, enforce it at the tool boundary so a forbidden
                # tool call is blocked regardless of what the LLM emitted. When
                # absent (auth=None) the call is identical to before — preserved
                # as a separate path so app-side execute wrappers that take only
                # (name, args) are unaffected.
                if _auth is not None:
                    result = await self._tools.execute(tc.name, tc.arguments, auth=_auth)
                else:
                    result = await self._tools.execute(tc.name, tc.arguments)
                _tool_ms = (time.perf_counter() - _tool_start) * 1000
                get_metrics().record_tool_call(tool=tc.name, latency_ms=_tool_ms)
                # B.3 introspection — record what we did so self_* tools can read it.
                try:
                    _rec = {
                        "ts": time.time(),
                        "session_id": sid,
                        "tool": tc.name,
                        "arguments": tc.arguments,
                        "latency_ms": round(_tool_ms, 2),
                        "error": isinstance(result, str) and result.startswith('{"error"'),
                    }
                    self._introspection.append(_rec)
                    if tc.name in ("file_read", "file_write", "file_edit"):
                        _p = tc.arguments.get("path") if isinstance(tc.arguments, dict) else None
                        if _p:
                            _ft = self._files_touched.setdefault(
                                _p, {"first_ts": _rec["ts"], "ops": []}
                            )
                            _ft["last_ts"] = _rec["ts"]
                            _ft["ops"].append(tc.name)
                except Exception:  # noqa: BLE001 — introspection must never break the loop
                    logger.debug("tool introspection failed", exc_info=True)
                # Detect artifacts in tool output
                try:
                    from adk.artifacts import detect_artifact, get_registry
                    _art = detect_artifact(tc.name, result)
                    if _art:
                        _art.tool = tc.name
                        get_registry().add(sid, _art)
                except Exception:
                    logger.debug("artifact detection failed", exc_info=True)
                if self._events:
                    try:
                        await self._events.emit(
                            "tool_result", agent=self.name,
                            tool=tc.name, latency_ms=_tool_ms,
                        )
                    except Exception:
                        logger.debug("tool_result event emit failed", exc_info=True)
                return result

            _i = 0
            _par_max = _parallel_tools_max()
            # a duck-typed registry without the classifier keeps the serial loop
            _psafe = getattr(self._tools, "parallel_safe", None) or (lambda _n: False)
            while _i < len(_to_run):
                tc = _to_run[_i]
                if tc.name == LOAD_TOOLS_NAME and _tool_sel.active:
                    # Meta-tool: widen THIS turn's offer; the next iteration's
                    # llm.chat() reads the rebuilt tools_schema.
                    _results[tc.id] = _tool_sel.load(tc.arguments)
                    tools_schema = _tool_sel.schemas(self._tools.to_openai_format)
                    _i += 1
                    continue
                _wave = [tc]
                if _par_max > 1 and _psafe(tc.name):
                    while (_i + len(_wave) < len(_to_run)
                           and len(_wave) < _par_max
                           and _psafe(_to_run[_i + len(_wave)].name)):
                        _wave.append(_to_run[_i + len(_wave)])
                if len(_wave) > 1:
                    logger.info("[TOOLS] running %d read-only calls concurrently: %s",
                                len(_wave), [w.name for w in _wave])
                    _outs = await asyncio.gather(*(_exec_one(w) for w in _wave))
                    for w, out in zip(_wave, _outs):
                        _results[w.id] = out
                else:
                    _results[tc.id] = await _exec_one(tc)
                _i += len(_wave)

            for tc in resp.tool_calls:
                if tc.id not in _results:
                    continue  # after a pause: the turn returns before the next call
                result = _results[tc.id]
                _rk = _read_keys_for_id.get(tc.id)
                if _rk and not tool_result_failed(str(result)):
                    _read_cache[_rk] = _loop_idx + 1
                messages.append(
                    Message(role="tool", content=result, name=tc.name, tool_call_id=tc.id)
                )
                if tc.name != LOAD_TOOLS_NAME and not tool_result_failed(str(result)):
                    _turn_tool_trace.append({
                        "id": str(tc.id or f"hist_{len(_turn_tool_trace)}"),
                        "name": str(tc.name),
                        "arguments": json.dumps(tc.arguments, default=str),
                        "result": str(result)[:400],
                    })
                # A call that returned an error is a failed call, not a step: unmarked,
                # a turn of refused graph_search calls was saved as the "what time is
                # it" skill and replayed on the next ask (2026-10-29).
                if isinstance(result, str) and result.lstrip().startswith('{"error"'):
                    for _k in range(len(tool_calls_made) - 1, -1, -1):
                        if tool_calls_made[_k] == tc.name:
                            tool_calls_made[_k] = f"{tc.name}[failed]"
                            break
                if self.loop_policy is not None and any(t is tc for t in _to_run):
                    self.loop_policy.record(tc.name, tc.arguments, result)
                    _deferred_nudges.extend(self.loop_policy.nudges())

            # Every tool_call in this assistant turn now has its matching `tool`
            # result appended contiguously. Emit any loop-guard steering AFTER
            # the whole block as a single message — keeping it out of the
            # assistant→tool_results pairing that every backend (strictly,
            # DeepSeek) requires. dict.fromkeys() de-dupes repeated nudges while
            # preserving order.
            if _deferred_nudges:
                messages.append(Message(
                    role="user",
                    content="\n".join(dict.fromkeys(_deferred_nudges)),
                ))

            # A gated tool paused the turn — persist the pause and return so the caller
            # can surface Allow/Deny cards. Resume re-enters via agent.resume(session_id).
            if _paused:
                _approval_store.put_pending(
                    sid, user_message=message, agent=self.name, pending=_pending_approvals,
                )
                pend_names = ", ".join(p["tool"] for p in _pending_approvals)
                _total_ms = (time.perf_counter() - _chat_start) * 1000
                unregister_steering_queue(sid)
                return AgentResponse(
                    content=(f"Waiting for your approval to run: {pend_names}."),
                    model=getattr(resp, "model", ""),
                    session_id=sid,
                    tool_calls_made=tool_calls_made,
                    latency_ms=_total_ms,
                    finish_reason="requires_action",
                    requires_action=True,
                    pending=list(_pending_approvals),
                )

        # ── Exhausted the tool-loop ceiling ──
        # Reaching here means the model still wanted tools when the budget ran out.
        # That is a TRUNCATED turn, and it used to be reported as a normal one: the
        # synthesis call below returns finish_reason="stop", so a caller (and the
        # user) could not tell a completed turn from an abandoned one. Now we both
        # tell the model it was cut off and stamp the response so callers detect it.
        _exhausted_loops = True
        logger.warning(
            "[REACT] Tool-loop ceiling (%d) exhausted for agent %r at effort %s "
            "- forcing synthesis. Task may be incomplete.",
            _loop_ceiling, self.name, _effort_int,
        )
        messages.append(Message(
            role="user",
            content=(
                f"[TOOL BUDGET EXHAUSTED] You used all {_loop_ceiling} tool "
                "iterations available for this turn. Give your final answer now "
                "using only what you have already established. State plainly what "
                "you completed and what is still outstanding - do NOT present "
                "incomplete work as finished."
            ),
        ))
        messages = _normalize_messages_for_llm(messages)
        final = await self.llm.chat(
            messages, effort=_effort, top_p=_top_p,
            repetition_penalty=_repetition_penalty, **_route_kw, **kwargs,
        )
        content = strip_internal_tags(final.content)
        # Output safety check
        if self._safety:
            try:
                from adk.safety import check_output
                out_result = check_output(content)
                if not out_result.safe:
                    content = out_result.sanitized_content
            except Exception:
                pass
        # OUTPUT-side never-fabricate backstop (companion turns; no-op otherwise).
        content = await self._companion_grounding_repair(content, message, sid)
        await self.memory.add_message(sid, "assistant", content)
        try:
            store = _get_conversations()
            await store.append_message(sid, "assistant", content, agent_name=self.name)
        except Exception:
            pass
        # Record metering for final response
        self.meter.record_usage(
            tokens=final.tokens_used,
            model=final.model,
            latency_ms=final.latency_ms,
        )
        _total_ms = (time.perf_counter() - _chat_start) * 1000
        if self._events:
            try:
                await self._events.emit(
                    "chat_response", agent=self.name,
                    tokens_used=final.tokens_used, model=final.model,
                    latency_ms=_total_ms, session_id=sid,
                )
            except Exception:
                pass
        # Auto-ingest conversation into graph memory (fire-and-forget).
        # FEEDBACK-LOOP GUARD: user turn ONLY — never ingest the assistant's own
        # generated reply (a fabrication stored as memory recalls + compounds).
        # Skip memory-QUESTIONS: a question is not a fact, and ingesting it lets
        # the question self-ground on the next ask, defeating the never-fabricate gate.
        if self._graph and _gm_enabled() and not coherence.is_memory_question(message):
            try:
                await self._graph.ingest_conversation(sid, [
                    {"role": "user", "content": message},
                ])
                # Unified memory: typed, role-classified store of the user turn
                # (flag-gated; off → only legacy ingest runs, unchanged).
                from adk.graph_memory import unified_memory_mode as _umm
                if _umm() == "on":
                    from adk.typed_memory import infer_role
                    from adk.unified_contract import MemoryRecord
                    await self._graph.store(MemoryRecord(
                        content=message, role=infer_role(message),
                        source="user", confidence=0.7,
                        scope_namespace=sid,
                    ))
            except Exception:
                pass
        await self._learn_after(message, content, tool_calls_made, session_id=sid)
        # Turn completed without (re-)pausing — clear any approval state for this session
        # so a later identical tool call re-prompts instead of reusing a stale decision.
        try:
            _approval_store.clear(sid)
        except Exception:  # noqa: BLE001
            pass
        unregister_steering_queue(sid)
        return AgentResponse(
            content=content,
            model=final.model,
            tokens_used=final.tokens_used,
            prompt_tokens=final.prompt_tokens,
            completion_tokens=final.completion_tokens,
            latency_ms=final.latency_ms,
            tool_calls_made=tool_calls_made,
            artifacts=[a.to_dict() for a in _get_session_artifacts(sid)],
            session_id=sid,
            # Truncation must be visible to callers. Reporting the synthesis
            # call's own finish_reason here would claim the model chose to end
            # the turn; it did not — we cut it off when the ceiling ran out.
            finish_reason=(
                "max_tool_loops" if _exhausted_loops else final.finish_reason
            ),
            effort_level=final.effort_level,
            cache_status=final.cache_status or ("hit" if _chat_cache_read_tokens else ""),
            cache_read_tokens=_chat_cache_read_tokens,
            prompt_cache_hit_tokens=_chat_cache_read_tokens,
        )

    async def resume(self, session_id: str, decisions: list[dict], **kwargs) -> "AgentResponse":
        """Resume a turn that paused for tool approval. Records the customer's allow/deny
        ``decisions`` (each ``{tool_use_id|tool, result, deny_message?}``) then re-runs the
        paused turn — the approval gate now consumes the recorded decision (executes an
        allowed tool, feeds a denial observation for a denied one). Returns the continued
        turn's response (which may pause AGAIN on a different gated tool)."""
        from adk.approval import get_approval_store
        store = get_approval_store()
        paused = store.get(session_id)
        if not paused:
            return AgentResponse(content="", session_id=session_id, finish_reason="stop")
        store.record_decisions(session_id, decisions)
        # Run what the user approved, exactly as it was on the card, BEFORE the turn
        # continues. Replaying the turn and hoping the model asks for the same call
        # again does not survive a real model: on replay it re-plans, and an approved
        # action that is never re-issued is an approval that silently did nothing.
        allowed, denied = store.take_decided(session_id)
        ran: list[str] = []
        notes: list[str] = []
        for p in allowed:
            args = p.get("args") if isinstance(p.get("args"), dict) else {}
            result = await self._tools.execute(p["tool"], args)
            ran.append(p["tool"])
            notes.append(f"- {p['tool']}({json.dumps(args, default=str)}) APPROVED and ran: "
                         f"{str(result)[:2000]}")
        for p in denied:
            ran.append(f"{p['tool']}[denied]")
            notes.append(f"- {p['tool']}({json.dumps(p.get('args') or {}, default=str)}) "
                         "DENIED by the user; do not retry it.")
        message = paused.get("user_message", "")
        if notes:
            message += (
                "\n\n[APPROVAL RESUME] This request paused for the user's decision. The "
                "decided actions are settled below; do not call them again. Continue the "
                "request from their results.\n" + "\n".join(notes))
        resp = await self.chat(message, session_id=session_id, **kwargs)
        if ran and isinstance(getattr(resp, "tool_calls_made", None), list):
            resp.tool_calls_made[:0] = ran
        return resp

    async def chat_stream(
        self,
        message: str,
        history: list[dict] | None = None,
        session_id: str | None = None,
        **kwargs,
    ):
        """Stream a response. Yields string chunks.

        If the agent has tools and the LLM requests tool use, falls back
        to non-streaming chat() (tool loops can't stream mid-execution).

        Includes degeneration detection — if the model starts repeating,
        the stream is killed and trimmed to the last clean sentence.
        """
        sid = session_id or self._session_id
        TOOL_SESSION_CTX.set(sid or "")  # conversation scope for stateful tools (repl)
        # See chat(): popped so it never reaches the provider as a kwarg;
        # forwarded explicitly on the tool-loop fallback below.
        _sys_additions = kwargs.pop("system_additions", None)

        # Input safety check
        if self._safety:
            try:
                safety_result = self._safety.check(message)
                if safety_result.blocked:
                    yield "I can't process that request — it was flagged by the safety filter."
                    return
            except Exception:
                pass

        # Emit chat start event
        if self._events:
            try:
                await self._events.emit(
                    "chat_request", agent=self.name,
                    message=message[:200], session_id=sid, streaming=True,
                )
            except Exception:
                pass

        # If agent has tools, fall back to sync (tool loops can't stream).
        # Bounded with a timeout: an SSE HTTP handler awaiting this generator
        # must never hang the connection forever if the underlying model
        # doesn't cleanly terminate a tool-calling round-trip (observed live:
        # a small non-tool-tuned local model left a streaming request open
        # indefinitely, with zero bytes sent, while the equivalent raw
        # non-streaming a.llm.chat() call — which bypasses the tool loop
        # entirely — completed in 1-2s).
        if self._tools.list_tools():
            try:
                resp = await asyncio.wait_for(
                    self.chat(message, history=history, session_id=sid,
                              system_additions=_sys_additions, **kwargs),
                    timeout=60.0,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "chat_stream() tool-loop fallback timed out after 60s "
                    "for agent %s — yielding a timeout notice instead of "
                    "hanging the connection", self.name,
                )
                yield "I'm sorry, that took too long to process. Please try again."
                return
            yield resp.content
            return

        # Build messages
        messages = [Message(role="system", content=self._turn_system_prompt(_sys_additions, session_id=sid))]
        if history:
            for h in history:
                messages.append(Message(role=h["role"], content=h["content"]))
        else:
            stored = await self.memory.get_history(sid, limit=20)
            for h in stored:
                messages.append(Message(role=h["role"], content=h["content"]))
        messages.append(Message(role="user", content=message))
        messages = _normalize_messages_for_llm(messages)

        # Extract inference controls
        _effort = kwargs.pop("effort", None)
        _top_p = kwargs.pop("top_p", None)
        _repetition_penalty = kwargs.pop("repetition_penalty", None)

        # Stream with degeneration detection
        full_content = ""
        _degenerated = False
        async for chunk in self.llm.chat_stream(
            messages, effort=_effort, top_p=_top_p,
            repetition_penalty=_repetition_penalty, **kwargs,
        ):
            if chunk.finish_reason == "degeneration":
                _degenerated = True
                logger.warning("Degeneration detected in stream for agent %s", self.name)
                break
            if chunk.content:
                full_content += chunk.content
                yield chunk.content

        # If degenerated, trim to clean content
        if _degenerated and full_content:
            detector = DegenerationDetector()
            full_content = detector.trim_clean(full_content)

        # Strip internal tags from full response
        full_content = strip_internal_tags(full_content)

        # Output safety check on full response
        if self._safety and full_content:
            try:
                from adk.safety import check_output
                out_result = check_output(full_content)
                if not out_result.safe:
                    logger.warning("Streaming output flagged by safety check")
            except Exception:
                pass

        # Store in memory
        await self.memory.add_message(sid, "user", message)
        # Streaming already delivered the tokens, so we can't un-show a fabricated
        # claim here — generation grounding (the companion COHERENCE prompt block)
        # is the live defense for the streamed text. But we DO ground the PERSISTED
        # copy so a fabrication isn't recalled + compounded on a later turn.
        full_content = await self._companion_grounding_repair(full_content, message, sid)
        await self.memory.add_message(sid, "assistant", full_content)

        # Emit completion event
        if self._events:
            try:
                await self._events.emit(
                    "chat_response", agent=self.name,
                    session_id=sid, streaming=True,
                    degenerated=_degenerated,
                )
            except Exception:
                pass

    async def stream_chat(
        self,
        message: str,
        on_event=None,
        session_id: str | None = None,
        token_delay: float = 0.0,
        **kwargs,
    ) -> AgentResponse:
        """Reliable streaming chat — the streaming sibling of :meth:`chat`.

        Runs the NATIVE function-calling loop (``chat()``, which decides when it has
        enough and answers on its own — no text ACTION/FINAL protocol to over-run),
        emits live ``tool`` / ``tool_result`` events while tools execute, then streams
        the final answer as ``token`` events. Returns the full :class:`AgentResponse`.

        Prefer this over :meth:`stream_react` for streaming UIs: native tool calling
        is far more reliable at concluding than the text protocol. ``token_delay`` > 0
        paces tokens for a visible typing effect. ``on_event`` may be sync or async::

            {"type": "tool", "name": ..., "args": ...}
            {"type": "tool_result", "name": ..., "result": ...}
            {"type": "token", "text": ...}
            {"type": "done"}
        """
        async def _emit(ev: dict) -> None:
            if on_event is None:
                return
            try:
                r = on_event(ev)
                if asyncio.iscoroutine(r):
                    await r
            except Exception:
                pass

        # Surface tool activity from the native (non-streaming) loop.
        orig_execute = self._tools.execute

        async def _traced(name, arguments):
            await _emit({"type": "tool", "name": name, "args": arguments})
            result = await orig_execute(name, arguments)
            await _emit({"type": "tool_result", "name": name, "result": str(result)[:1500]})
            return result

        self._tools.execute = _traced
        try:
            resp = await self.chat(message, session_id=session_id, **kwargs)
        finally:
            self._tools.execute = orig_execute

        # Stream the final answer token-by-token (word-chunked).
        content = resp.content or ""
        for chunk in (re.findall(r"\S+\s*", content) or ([content] if content else [])):
            await _emit({"type": "token", "text": chunk})
            if token_delay:
                await asyncio.sleep(token_delay)
        await _emit({"type": "done"})
        return resp

    async def _summarize_for_compaction(self, prompt: str) -> str:
        """The summarizer ``maybe_compact`` calls when snipping is not enough.

        Pinned to the SAME model as the turn: effort=2 alone lets the router pick its
        cheap tier, which the fleet scheduler served from a cloud fallback (measured
        2026-09-21: the only compaction call of a long run came back from a different
        model, the served-by check raised inside the summarizer, and the run continued
        unsummarized until the slot overflowed). The facts in the summary are
        crystallized before the window forgets them; a memory fault is logged, never
        fatal to the turn.
        """
        resp = await self.llm.chat(
            [Message(role="user", content=prompt)],
            effort=2,  # cheap: summarization is not a reasoning task
            model=(getattr(self.llm, "model", None) or getattr(self.llm, "_model", None)),
        )
        text = getattr(resp, "content", "") or ""
        text = text if isinstance(text, str) else str(text)
        if getattr(self, "crystal", None) is not None and text:
            try:
                await self.crystal.crystallize(text)
            except Exception as exc:  # noqa: BLE001 -- the summary still compacts
                logger.warning("[CRYSTAL] crystallize failed: %s", exc)
        return text

    @journaled("stream_react")
    async def stream_react(
        self,
        message: str,
        on_event,
        history: list[dict] | None = None,
        max_steps: int = 6,
        session_id: str | None = None,
        steering: "Callable[[], list[str]] | None" = None,
        system_additions: list[str] | None = None,
        decision: Any = None,
        effort: "int | None" = None,
        max_tokens: "int | None" = None,
    ) -> AgentResponse:
        """Streaming, tool-using ReAct loop.

        ``decision`` (an ``adk.intent.IntentDecision`` or None) and ``effort`` (1-10 or
        None) are the turn's routing verdict, passed by a host that already classified
        the message so the loop does not classify it twice. None = the loop decides on
        its own, exactly as before these kwargs existed; a caller that omits them sees
        no behaviour change.

        Unlike ``chat()`` (native OpenAI function-calling, which can't stream —
        streaming structured tool_calls is unsupported), this drives a TEXT-based
        ReAct protocol so the model's ``<think>`` reasoning AND the final answer
        stream live via ``on_event`` while tools still execute. This is the
        canonical *streaming* agent loop — surfaces shipping live reasoning
        (terminals, web chat) should use it; ``chat()`` remains for one-shot.

        The turn is budgeted against the model window W (``_compaction_limit`` or the
        model table): context blocks share at most 20% of W through
        ``adk.context_assembly.assemble``, history at most 15%, and the scratchpad is
        compacted at 75% of W before every step. Every context stage fails open.

        ``on_event`` is a sync or async callable receiving dict events::

            {"type": "turn_start", "window_tokens": ..., "max_steps": ...}
            {"type": "thinking", "text": ...}     # reasoning delta (live)
            {"type": "token", "text": ...}         # final-answer delta (live)
            {"type": "tool", "name": ..., "args": ...}
            {"type": "tool_result", "name": ..., "result": ..., "ok": bool}
            {"type": "context", "kept": [...], "evicted": [...], ...}
            {"type": "compact", "step": ..., "before_tokens": ..., "after_tokens": ...}
            {"type": "degraded", "stage": ..., "error": ...}
            {"type": "error", "error": ...}
            {"type": "done"}
        """
        import json as _json
        import re as _re

        from adk.context_assembly import Source as _Source
        from adk.context_assembly import assemble as _assemble
        from adk.context_budget import context_limit_for, estimate_tokens, maybe_compact
        sid = self._resolve_session_id(session_id)
        TOOL_SESSION_CTX.set(sid or "")  # conversation scope for stateful tools (repl)
        _t0 = time.perf_counter()

        async def _emit(evt: dict) -> None:
            try:
                r = on_event(evt)
                if asyncio.iscoroutine(r):
                    await r
            except Exception as exc:  # noqa: BLE001 -- a broken listener is not the turn
                logger.debug("stream_react event listener raised: %s", exc)

        async def _degraded(stage: str, exc: BaseException) -> None:
            # Every pre-turn stage fails open: the turn runs without that block, and the
            # trace says which one is missing instead of the answer just being thinner.
            logger.warning("[REACT-STREAM] %s degraded for %s: %s: %s", stage, self.name,
                           type(exc).__name__, exc)
            await _emit({"type": "degraded", "stage": stage, "error": type(exc).__name__,
                         "reason": f"{type(exc).__name__}: {exc}"[:200] if str(exc)
                         else type(exc).__name__})

        async def _bounded(stage: str, factory, timeout: float):
            try:
                return await asyncio.wait_for(factory(), timeout)
            except asyncio.TimeoutError:
                # Name the slow step, not just the stage: a bare "crystal
                # (TimeoutError)" on every live turn (2026-10-14) took hours to explain.
                slow = ""
                if stage == "crystal":
                    describe = getattr(self.crystal, "describe_open_steps", None)
                    slow = describe() if callable(describe) else ""
                await _degraded(stage, TimeoutError(
                    f"over {timeout:.1f}s" + (f"; still running: {slow}" if slow else "")))
                return None
            except Exception as exc:  # noqa: BLE001 -- fail open
                await _degraded(stage, exc)
                return None

        # The window every budget below is a share of. Chars, not tokens, because the
        # blocks are text: 3.5 chars/token is the estimator's own (conservative) ratio.
        # Live phase for the shell's in-flight line (routing -> recalling -> prompting ->
        # waiting_model -> thinking -> tool -> streaming). Transitions only, plus a
        # token-count refresh while thinking/streaming, so a silent 14 s is never silent.
        _phase_state = {"name": "", "tokens": 0}

        async def _phase(name: str, detail: str = "", *, tokens: int = 0, force: bool = False) -> None:
            changed = name != _phase_state["name"]
            if not (changed or force or (tokens and tokens - _phase_state["tokens"] >= 25)):
                return
            _phase_state["name"], _phase_state["tokens"] = name, tokens
            await _emit({"type": "phase", "phase": name, "detail": detail,
                         "tokens": tokens, "elapsed_ms": int((time.perf_counter() - _t0) * 1000)})

        _cpt = 3.5
        try:
            _window = int(self._compaction_limit() or 0) or int(
                context_limit_for(getattr(self.llm, "model", None)))
        except Exception as exc:  # noqa: BLE001 -- the model table's floor
            logger.debug("stream_react window lookup failed: %s", exc)
            _window = 8192
        _ctx_budget_chars = int(_window * 0.20 * _cpt)
        _hist_budget_chars = int(_window * 0.15 * _cpt)
        await _emit({"type": "turn_start", "session_id": sid, "max_steps": max_steps,
                     "window_tokens": _window, "effort": effort})

        # Input safety, as chat() does it, before any recall or model call.
        if getattr(self, "_safety", None) is not None:
            _blocked = False
            try:
                _blocked = bool(getattr(self._safety.check(message), "blocked", False))
            except Exception as exc:  # noqa: BLE001 -- the guard faulting is not a block
                await _degraded("safety", exc)
            if _blocked:
                logger.warning("Safety blocked input for agent %s", self.name)
                _refusal = ("I can't process that request — it was flagged by the "
                            "safety filter.")
                await _emit({"type": "token", "text": _refusal})
                await _emit({"type": "done"})
                return AgentResponse(content=_refusal, session_id=sid,
                                     latency_ms=round((time.perf_counter() - _t0) * 1000, 1))

        # Steering. A host that passes ``steering`` owns the drain. Otherwise the loop
        # drains adk.steering itself: /chat/steer queued into lists nobody read on this
        # path, so a redirect sent mid-turn reached only the NEXT turn. Register the
        # session only when no host did, and unregister only what this turn registered.
        _own_steer_queue = False
        if steering is None and sid:
            try:
                from adk import steering as _steer_mod
                if sid not in _steer_mod._steering_queues:
                    await register_steering_queue(sid)
                    _own_steer_queue = True
            except Exception as exc:  # noqa: BLE001 -- the turn runs unsteerable
                await _degraded("steering", exc)

        # Intent classification (fail-open: use keyword heuristic on error).
        # Used to filter tools by intent type.
        _intent = None
        try:
            from adk.intent import coarse_code_intent
            _intent = coarse_code_intent(message)
        except Exception as exc:  # noqa: BLE001 -- the unfiltered menu is the fallback
            logger.debug("stream_react intent failed: %s", exc)
        # Routing is part of the pipeline; the trace says which intent drove the
        # menu rather than leaving the filtering unexplained.
        await _emit({"type": "intent", "intent": _intent or "default"})
        await _phase("recalling", "memory + context")

        # System prompt = agent instructions + the ReAct text protocol + tools.
        # Same selection as chat(): an unclassified turn lists the core set plus
        # load_tools (adk.tool_selection); the ACTION handler below expands it.
        from adk.tool_selection import LOAD_TOOLS_NAME, TurnToolSelection
        _all_react_tools = self._turn_tools_list()
        _all_react_tool_names = tuple(getattr(t, "name", "") for t in _all_react_tools)
        _react_user_tools = getattr(self, "_user_tool_names", set()) or set()
        _react_small_ctx = self._is_small_context_model()
        _react_tsel_key = f"react:{sid}:{_intent or ''}"
        _cached_react_sel = self._session_tool_sels.get(_react_tsel_key) if self.prefix_cache_stable else None
        if (
            _cached_react_sel is not None
            and tuple(getattr(t, "name", "") for t in getattr(_cached_react_sel, "_all", ()))
            == _all_react_tool_names
        ):
            _tool_sel = _cached_react_sel
        else:
            _tool_sel = TurnToolSelection(
                _all_react_tools, _intent, _filter_tools_by_intent,
                mode=getattr(self, "tool_selection", None),
                always_include=_react_user_tools,
                force_compact=_react_small_ctx,
                builtin_tools=getattr(self, "_builtin_tools", True))
            if self.prefix_cache_stable:
                self._remember_bounded(self._session_tool_sels, _react_tsel_key, _tool_sel)

        def _tool_line(td) -> str:
            props = (td.parameters or {}).get("properties", {}) if isinstance(td.parameters, dict) else {}
            return f"- {td.name}({', '.join(props.keys())}) -> {td.description}"

        _offered_sorted = (
            sorted(_tool_sel.offered, key=lambda td: td.name)
            if self.prefix_cache_stable
            else list(_tool_sel.offered)
        )
        tool_lines = [_tool_line(td) for td in _offered_sorted]
        if _tool_sel.active and _tool_sel.categories:
            _meta = _tool_sel.meta_schema()["function"]
            tool_lines.append(f"- {LOAD_TOOLS_NAME}(category) -> {_meta['description']}")
        tools_block = "\n".join(tool_lines) if tool_lines else "(no tools available)"

        _react_prefix_key = f"react:{sid}"
        _ephemeral_tail_blocks: list[str] = []
        _reach_text = ""
        try:
            from adk import reach as _reach
            _reach_fn = getattr(_reach, "reach_lines", None)
            _reach_text = str(_reach_fn(self, decision) or "").strip() if _reach_fn is not None else ""
        except Exception as exc:  # noqa: BLE001 -- the menu alone still works
            await _degraded("reach", exc)
        _img = image_reference(message)

        if self.prefix_cache_stable and _react_prefix_key in self._session_sys_prefix:
            sys_prompt = self._session_sys_prefix[_react_prefix_key]
            _situation = self._situation_suffix(None, session_id=sid)
            try:
                from adk.situation import sanitize_additions
                _cur_add = tuple(sanitize_additions(system_additions))
                if _cur_add and _cur_add != self._session_sys_additions.get(_react_prefix_key, ()):
                    _ephemeral_tail_blocks.extend(_cur_add)
            except Exception:
                pass
            if _reach_text:
                _ephemeral_tail_blocks.append(_reach_text)
            if _img and self._tools.get("look_at") is not None:
                _ephemeral_tail_blocks.append(
                    f"The user's message refers to the image {_img}. To see it, "
                    f"call look_at with image={_json.dumps(_img)}; the image_* tools "
                    "only CREATE images."
                )
        else:
            # The reasoning doctrine, as chat() carries it (_turn_system_prompt): without it
            # the two loops built different system prompts for the same agent.
            _identity = self.system_prompt or ""
            if getattr(self, "_builtin_tools", True):
                try:
                    from adk.reasoning_doctrine import with_doctrine
                    _identity = with_doctrine(_identity)
                except Exception as exc:  # noqa: BLE001 -- the bare identity still works
                    await _degraded("doctrine", exc)
            sys_prompt = (
                _identity.rstrip() + "\n\n"
                "Think step by step inside <think>...</think>. To call a tool, after your "
                "<think> reply EXACTLY:\nACTION: <tool_name>\nINPUT: <one-line JSON args, or {}>\n"
                "Several INDEPENDENT read-only lookups may go in one reply as more "
                "ACTION/INPUT pairs; they run at the same time.\n"
                "When you have enough information, after your <think> reply:\n"
                "FINAL: <concise answer for the user>\n\n"
                f"Available tools:\n{tools_block}"
            )
            if self._tools.get("search_tools") is not None:
                sys_prompt += _PLATFORM_REACH_LINE
                if self._web_search_allowed() and self._tools.get("web_search") is not None:
                    sys_prompt += _WEB_REACH_LINE
            if self._tools.get("repl_run") is not None:
                sys_prompt += (
                    "\n\nInstalled instruments, callable by name: repl_run (a persistent "
                    "Python session; variables survive between calls), recurse_file (answer "
                    "a question from a very large file), predict_engines / predict_conforms "
                    "(world-model engines on this machine). Reach for one when the task fits."
                )
            if _reach_text:
                if self.prefix_cache_stable:
                    _ephemeral_tail_blocks.append(_reach_text)
                else:
                    sys_prompt += "\n\n" + _reach_text
            if _img and self._tools.get("look_at") is not None:
                _img_line = (
                    f"The user's message refers to the image {_img}. To see it, "
                    f"call look_at with image={_json.dumps(_img)}; the image_* tools "
                    "only CREATE images."
                )
                if self.prefix_cache_stable:
                    _ephemeral_tail_blocks.append(_img_line)
                else:
                    sys_prompt += "\n\n" + _img_line
            _situation = self._situation_suffix(system_additions, session_id=sid)
            sys_prompt += _situation
            if self.prefix_cache_stable:
                self._remember_bounded(self._session_sys_prefix, _react_prefix_key, sys_prompt)
                try:
                    from adk.situation import sanitize_additions
                    self._remember_bounded(
                        self._session_sys_additions,
                        _react_prefix_key,
                        tuple(sanitize_additions(system_additions)),
                    )
                except Exception:
                    pass

        # A trivial turn ("hi", "what time is it?") needs no tool menu: the full ReAct
        # prompt is thousands of tokens that a slow-prefill model chews for 20 s. Lean
        # prompt + the fast local lane for step 0; any later step (a nudge, a tool)
        # restores the full prompt and the configured model. See adk.turn_lane.
        from adk import turn_lane as _tl
        _full_sys_prompt = sys_prompt
        _router_like = isinstance(self.llm, LLMRouter)  # not a test stub / other client
        _lean = _tl.is_trivial_turn(
            message, decision, effort, _img,
            live_state=asks_live_state(message), wants_code=asks_for_code(message))
        if getattr(self, "prefix_cache_stable", True) and not _router_like:
            _lean = False
        _stream_kw: dict = {}
        _fast_model = None
        if _router_like:
            _stream_kw["turn_lane"] = "trivial" if _lean else "interactive"
        if _lean:
            sys_prompt = _tl.lean_system_prompt(self.system_prompt or "", _situation)
            if _router_like:
                _stream_kw["prefer_primary"] = True
                _stream_kw["effort"] = effort
                try:
                    _prov = await self.llm.get_provider()
                    _fast_model = _tl.fast_turn_model(getattr(_prov, "base_url", ""))
                except Exception as exc:  # noqa: BLE001 -- the configured model still answers
                    logger.debug("fast turn model lookup failed: %s", exc)
                if _fast_model:
                    _stream_kw["model"] = _fast_model
        _lane_name = "trivial" if _lean else "interactive"
        _requested_model = str(_fast_model or getattr(self.llm, "model", "") or "")
        _served_model = ""
        _served_on = ""
        _ttft_ms: "int | None" = None

        # History BEFORE recall: recall dedupes against it. The daemon's /chat/stream
        # passes no history, so every awsh line reached the model cold: "do it" after
        # "what is in the news today" ran search_tools("do it") (2026-10-11). This loop
        # persists each turn under sid; read it back -- unless the caller already sent
        # the transcript as a "Conversation so far" addition, which would put the same
        # turns in front of the model twice.
        _has_transcript = any("Conversation so far" in str(a) for a in (system_additions or ()))
        if history is None and sid and not _has_transcript:
            try:
                history = await self.memory.get_history(sid, limit=16)
            except Exception as exc:  # noqa: BLE001 -- the turn runs without it
                logger.debug("stream_react history load failed: %s", exc)
                history = []
        # Newest first into 15% of W: a fixed 8 x 3000 chars was ~6.9k tokens, more than
        # an 8k orchestrator window before the first tool ran.
        _hist_msgs: list = []
        _hist_left = _hist_budget_chars
        for h in reversed((history or [])[-8:]):
            if not (isinstance(h, dict) and h.get("role") in ("user", "assistant")
                    and h.get("content")):
                continue
            _ht = str(h["content"])[:3000]
            if len(_ht) > _hist_left:
                if _hist_left < 200:
                    break
                _ht = _ht[:_hist_left] + " [...]"
            _hist_msgs.insert(0, Message(role=h["role"], content=_ht))
            _hist_left -= len(_ht)
        _hist_texts = [m.content for m in _hist_msgs] + [str(a) for a in (system_additions or ())]

        # ── Context assembly, Genesis order: crystal → typed memory → graph → skills →
        # neurons. Until 2026-10-05 this loop never recalled at all (the crystal fired
        # in chat() only); after that each provider appended its own capped block, so
        # six blocks could outgrow the window together. Now each provider is bounded in
        # time, offered as a Source, and ``assemble`` keeps what fits 20% of W.
        _kg_tools = set()  # tool names called
        _kg_memory_recalls = set()  # memory planes that put a block in front of the model
        _kg_sources = set()  # source identifiers

        async def _crystal_block() -> str:
            try:
                # The crystal gets a SHARE of the context budget, not all of it:
                # measured 2026-10-14, a 20k-char block of keyword-matched facts (the
                # whole 20% of a 32k window) buried the question and the model
                # answered "Hello! How can I help?".
                # The code graph runs IN this process and its keyword scorer is a
                # pure-Python pass over every chunk: py-spy (2026-10-14) showed one
                # query holding the GIL for a whole turn, so a question about the news
                # timed out every other memory stage. Only code requests ask it.
                return await self.crystal.recall_block(
                    message, exclude=tuple(_hist_texts),
                    max_chars=min(_ctx_budget_chars, _CRYSTAL_TURN_MAX_CHARS),
                    graph=_code_turn, graph_wait=_graph_wait)
            except TypeError:  # a crystal built before the exclude/max_chars contract
                return await self.crystal.recall_block(message)

        async def _typed_recall() -> str:
            return await self._typed.context_block(message, limit=5)

        async def _typed_constraints() -> str:
            return await self._typed.constraints_block()

        try:
            from adk import turn_memory as _turn_memory
        except Exception as exc:  # noqa: BLE001 -- the turn runs without these planes
            _turn_memory = None
            await _degraded("turn_memory", exc)

        async def _graph_block() -> str:
            fn = getattr(_turn_memory, "graph_block", None)
            if fn is None:
                return ""
            try:
                return await fn(self, message, 5, session_id=sid)
            except TypeError:
                return await fn(self, message, 5)

        async def _skills_block() -> str:
            fn = getattr(_turn_memory, "skills_block", None)
            if fn is None:
                return ""
            try:
                return await fn(self, message, 3, session_id=sid)
            except TypeError:
                return await fn(self, message, 3)

        _ctl = None
        try:
            from adk import turn_control as _turn_control
            _ctl = _turn_control.EscalationController(self, decision, max_steps)
        except Exception as exc:  # noqa: BLE001 -- the turn runs without escalation
            await _degraded("turn_control", exc)

        # Background completions ride this turn's events queue so the next model step
        # sees them; with no controller they wait in a local list.
        _bg_local: list[dict] = []
        _bg_registry = getattr(self, "_background", None)
        if _bg_registry is not None:
            try:
                from adk.background_tasks import bind_turn
                # stream_react has no principal argument; bind the session so an
                # approval recorded for this turn is honoured, and auth=None so a
                # backgrounded tool behaves exactly like a foreground one here.
                bind_turn(session_id=sid, auth=None)
                _bg_registry.bind_events(_ctl.events if _ctl is not None else _bg_local)
            except Exception as exc:  # noqa: BLE001 -- the turn runs without them
                await _degraded("background", exc)
                _bg_registry = None

        async def _ctl_hook(hook: str, *args, timeout: float = 6.0):
            fn = getattr(_ctl, hook, None) if _ctl is not None else None
            if fn is None:
                return None
            return await _bounded("turn_control", lambda: fn(*args), timeout)

        _has_crystal = getattr(self, "crystal", None) is not None
        _has_typed = bool(getattr(self, "_typed", None))

        async def _nothing():
            return None

        _code_turn = _wants_code_graph(message)
        _graph_wait = None
        try:  # the graph wait sits inside this bound, so a slow graph keeps the facts
            from adk import crystal as _crystal_mod
            _crystal_stage_s = float(_crystal_mod.CRYSTAL_STAGE_S)
            if _code_turn and _crystal_mod._worker_mode():
                # Out of process a slow graph blocks nothing else, so a code turn waits
                # for its hits.
                _graph_wait = float(_crystal_mod.CODE_GRAPH_WAIT_S)
                _crystal_stage_s = max(_crystal_stage_s, _graph_wait + 2.0)
        except Exception:  # noqa: BLE001 -- no crystal module: the old bound
            _crystal_stage_s = 3.5

        # Constraints are bounded apart from the recall: they are the pinned block, and
        # a slow ranked recall must not take the user's standing corrections with it.
        (_crystal_text, _typed_recalled, _constraints, _graph_text, _skills_text,
         _plan_text) = await asyncio.gather(
            _bounded("crystal", _crystal_block, float(_crystal_stage_s))
            if _has_crystal else _nothing(),
            _bounded("typed_memory", _typed_recall, 1.5) if _has_typed else _nothing(),
            _bounded("constraints", _typed_constraints, 1.5) if _has_typed else _nothing(),
            _bounded("graph_memory", _graph_block, 2.0),
            _bounded("skills", _skills_block, 1.5),
            _ctl_hook("before_loop"),
        )
        if _has_crystal:
            _crystal_text = _crystal_text or ""
            _last = getattr(self.crystal, "last_recall", None)
            _last = _last if isinstance(_last, dict) else {}
            # This turn's degrades (Crystal.turn_degraded), not the process history.
            _turn_deg = getattr(self.crystal, "turn_degraded", None)
            if not isinstance(_turn_deg, list):
                _tel = getattr(self.crystal, "telemetry", None)
                _turn_deg = (_tel.get("degraded") if isinstance(_tel, dict) else None) or []
            await _emit({
                "type": "crystal",
                "facts": sum(1 for ln in _crystal_text.splitlines() if ln.startswith("- ")),
                "chars": len(_crystal_text),
                "graph_hits": int(_last.get("graph_hits", 0) or 0),
                "degraded": list(_turn_deg)[:3],
            })
        if _has_typed:
            await _emit({"type": "typed_memory", "chars": len(_typed_recalled or ""),
                         "constraints": len(_constraints or "")})
        await _emit({"type": "graph_memory", "chars": len(_graph_text or "")})
        await _emit({"type": "skills", "chars": len(_skills_text or "")})
        # Neurons last: a code-graph block already in hand makes the graph neuron a
        # second copy of the same symbols.
        _neuron_text = ""
        if getattr(self, "_auto_neurons", None) is not None:
            _skip = ("graph",) if "[CODE GRAPH]" in str(_crystal_text or "") else ()
            _neuron_text = await _bounded(
                "neurons",
                lambda: self._auto_neurons.gather_context(
                    message, intent_category=_intent, effort=effort, max_chars=1200,
                    skip=_skip),
                2.5) or ""
            await _emit({"type": "neurons", "chars": len(_neuron_text),
                         "fired": list(getattr(self._auto_neurons, "last_fired", []) or [])})

        _offered = [
            _Source("constraints", str(_constraints or ""), 100, pinned=True),
            _Source("plan", str(_plan_text or ""), 70),
            _Source("crystal", str(_crystal_text or ""), 60),
            _Source("skills", str(_skills_text or ""), 40),
            _Source("graph_memory", str(_graph_text or ""), 30),
            _Source("typed_memory", str(_typed_recalled or ""), 20),
            _Source("neurons", str(_neuron_text or ""), 10),
        ]
        _offered = [s for s in _offered if s.text]
        try:
            _kept, _evicted = _assemble(_offered, _ctx_budget_chars, message, _hist_texts)
        except Exception as exc:  # noqa: BLE001 -- assemble fails open itself; belt
            await _degraded("context", exc)
            _kept, _evicted = _offered, []
        _chars_offered = sum(len(s.text) for s in _offered)
        _chars_kept = sum(len(s.text) for s in _kept)
        await _emit({
            "type": "context",
            "kept": [{"name": s.name, "chars": len(s.text)} for s in _kept],
            "evicted": list(_evicted),
            "budget_chars": _ctx_budget_chars,
            "chars_kept": _chars_kept,
            "chars_dropped": max(0, _chars_offered - _chars_kept),
            "history_messages": len(_hist_msgs),
        })
        msgs = [Message(role="system", content=sys_prompt)]
        _recalled = ""
        for s in _kept:
            if s.name not in ("constraints", "plan"):
                _kg_memory_recalls.add(s.name)
            text = s.text
            if s.name == "crystal":
                from adk.context_assembly import split_near_question
                _recalled, text = split_near_question(text, message)
                if not text:
                    continue
            if self.prefix_cache_stable:
                _ephemeral_tail_blocks.append(text)
            else:
                msgs.append(Message(role="system", content=text))
        msgs.extend(_hist_msgs)
        msgs = _normalize_messages_for_llm(msgs)
        # Everything before this index is the turn's fixed head (prompt, context,
        # history); compaction only ever rewrites the scratchpad after it.
        _head_n = len(msgs)
        _turn_text = (f"{_NEAR_MEMORY_HEAD}\n{_recalled}\n\n---\n{message}"
                      if _recalled else message)
        if asks_for_code(message):
            _turn_text = f"{_WRITE_CODE_HEAD}\n\n{_turn_text}"
        elif _hist_msgs and is_new_topic(message):
            _turn_text = f"{_NEW_QUESTION_HEAD}\n{_turn_text}"
        if self.prefix_cache_stable and _ephemeral_tail_blocks:
            _turn_text = f"{_turn_text}\n\n" + "\n\n".join(_ephemeral_tail_blocks)
        msgs.append(Message(role="user", content=_turn_text))
        _tokens_streamed = 0
        _stream_cache_read_tokens = 0
        try:
            _prompt_tokens_est = int(estimate_tokens(msgs))
        except Exception:  # noqa: BLE001 -- trace only
            _prompt_tokens_est = 0
        await _phase("prompting", ("lean prompt" if _lean else "full prompt")
                     + f" ~{_prompt_tokens_est} tok", force=True)

        _ACT = _re.compile(r"ACTION:\s*([a-zA-Z_][a-zA-Z0-9_]*)", _re.I)
        _INP = _re.compile(r"INPUT:\s*(\{.*?\})", _re.I | _re.S)
        _THINK = _re.compile(r"<think>.*?</think>\s*", _re.S)

        def _assistant(text: str) -> Message:
            # The scratchpad keeps what the model DID, not how it got there: <think>
            # text was kept every step and was most of a step's tokens on the 8B.
            # reasoning-n/a: streamed text, no response object -- the stream loop has
            # no reasoning to carry; thinking-mode backends run the non-stream loop
            kept = scrub_orphan_think(_THINK.sub("", text or "")).strip()
            return Message(role="assistant", content=kept or "(no visible reply)")

        def _cut(obs_text: str) -> str:
            # Head AND tail: the useful part of a long result is often at the end (a
            # traceback, a summary line), which a head-only obs[:3000] threw away.
            if len(obs_text) <= 2700:
                return obs_text
            return (f"{obs_text[:1500]}\n[... {len(obs_text) - 2700} chars cut ...]\n"
                    f"{obs_text[-1200:]}")

        async def _compact(step: int, extra_tokens: int = 0) -> None:
            nonlocal msgs
            head, tail = msgs[:_head_n], msgs[_head_n:]
            if not tail:
                return
            before = estimate_tokens(msgs)
            try:
                new_tail, did = await maybe_compact(
                    tail, model=getattr(self.llm, "model", None),
                    summarize=self._summarize_for_compaction, budget_ratio=0.75,
                    make_message=lambda role, content: Message(role=role, content=content),
                    overhead_tokens=estimate_tokens(head) + max(0, int(extra_tokens)),
                    limit_override=_window,
                )
            except Exception as exc:  # noqa: BLE001 -- an uncompacted step beats none
                await _degraded("compact", exc)
                return
            if not did:
                return
            if new_tail is not tail and new_tail:
                # Layer 2 summarized the prefix. The user's request must survive it
                # verbatim: a summary keeps "facts established", not the question.
                first = new_tail[0]
                if message not in str(first.content or ""):
                    new_tail[0] = Message(role=first.role, content=(
                        f"{message}\n\n{first.content}"))
            msgs = head + list(new_tail)
            await _emit({"type": "compact", "step": step, "before_tokens": before,
                         "after_tokens": estimate_tokens(msgs),
                         "layer": "summary" if new_tail is not tail else "snip"})

        def _is_overflow(exc: BaseException) -> bool:
            return bool(getattr(exc, "requested_tokens", 0)) or \
                type(exc).__name__ == "ContextOverflowError"

        answer = ""
        tools_made: list[str] = []
        _observations: list[str] = []
        _react_retry_nudges = 0  # see announces_retry
        _discovery_nudges = 0  # see discovery_nudge
        _offer_nudged = False  # see offers_lookup
        _claim_nudged = False  # see claims_lookup
        _live_nudged = False  # see asks_live_state
        _code_nudged = False  # see asks_for_code
        _deflect_nudged = False  # see deflects_question
        _last_tool = ""
        _last_obs = ""
        _failed_in_a_row = 0  # tool_result_failed streak; 2 -> consult ask_reasoner
        _consulted = False
        _pending_hint = ""  # a turn_control rescue hint for the next step
        _call_steps: dict[str, tuple] = {}  # exact call -> (step that ran it, ok)
        _exempt_hits: dict[str, int] = {}  # cap status/poll repeats so a stuck model cannot spin forever
        # Exact repeats answered from the scratchpad this turn. Live 2026-10-14 the 12B
        # re-sent one failing codegraph_search until the step budget ran out and the
        # owner got "I reached my step limit"; past _MAX_REPEATS the turn answers.
        _repeats = 0
        # Failed calls per tool name this turn. Exact repeats are caught above, but live
        # 2026-10-14 the 12B re-asked ask_reasoner with reworded arguments while it
        # answered 502 every time; past _MAX_TOOL_FAILS the tool is refused for the turn
        # and each refusal counts toward the stall exit.
        _tool_fails: dict[str, int] = {}
        _tool_last_err: dict[str, str] = {}
        _stalled = False
        _out_of_steps = False

        def _reads_only(tool: str) -> bool:
            # By the name's leading verb; an unknown verb counts as a state change, so
            # the cost of a wrong guess is one re-run, never a stale answer.
            if tool == LOAD_TOOLS_NAME:
                return True
            return tool.lower().split("_", 1)[0] in _READ_VERBS
        # The same guard chat() runs. Its circuit breaker counts every call; at effort
        # >= 4 it only nudges. Exact repeats are answered below without re-running.
        _guard_effort = int(effort) if isinstance(effort, int) else 5
        _guard = LoopGuard(warn_threshold=2, block_threshold=4,
                           circuit_break_total=max_steps + 5, effort_level=_guard_effort)
        from adk.approval import get_approval_store, needs_approval
        _pending_approvals: list[dict] = []

        # The user named an image: LOOK at it first, then let the model answer from
        # what was seen. The 8B ignored the "call look_at" line above 3/3 (2026-10-05)
        # and told the owner it cannot view images; the vision model is a tool of the
        # orchestrator, so the loop calls it the way it would call any tool.
        if _img and self._tools.get("look_at") is not None:
            _look = {"image": _img, "question": message[:1000]}
            await _emit({"type": "tool", "name": "look_at", "args": _look})
            try:
                _seen = str(await self._tools.execute("look_at", _look))
            except Exception as exc:  # noqa: BLE001 -- the turn continues without it
                _seen = f"(tool error: {type(exc).__name__}: {exc})"
            tools_made.append("look_at")
            await _emit({"type": "tool_result", "name": "look_at", "result": _seen[:1500],
                         "ok": not tool_result_failed(_seen)})
            _observations.append(_cut(_seen))
            msgs.append(Message(role="user", content=(
                f"OBSERVATION (look_at, the vision model, already called on {_img}): "
                f"{_cut(_seen)}\nAnswer the user from this.")))

        def _say_to_model(text: str) -> None:
            # Fold into the last user message when there is one, so roles keep
            # alternating: strict chat templates refuse two user turns in a row.
            if msgs and msgs[-1].role == "user" and len(msgs) > _head_n:
                msgs[-1] = Message(role="user", content=f"{msgs[-1].content}\n\n{text}")
            else:
                msgs.append(Message(role="user", content=text))

        _paused = False
        # How the loop ended, for after_turn's step-limit lesson (turn_memory reads
        # agent._last_turn_finish): "answer", or "step_limit" when synthesis was forced.
        _turn_finish = "answer"
        for _step in range(max_steps):
            # Chat-as-steering (Layer 2): drain messages the user sent WHILE this
            # loop is running and inject them so it REDIRECTS mid-flight, instead of
            # the user waiting for a fresh agentic loop. ``steering()`` is supplied
            # by a ReasoningSession (adk.reasoning_session); without one the loop
            # drains /chat/steer's inputs and hints for this session itself.
            try:
                if steering is not None:
                    _inputs, _hints = list(steering() or []), []
                elif sid:
                    _inputs, _hints = drain_steering_inputs(sid), drain_steering_hints(sid)
                else:
                    _inputs, _hints = [], []
                for _sm in _inputs:
                    if _sm:
                        _say_to_model(f"[Steering] {_sm}")
                        await _emit({"type": "steering", "text": str(_sm)})
                # A hint rides in a user turn, not a mid-conversation system message:
                # several chat templates refuse a system role after the first message.
                for _sh in _hints:
                    if _sh:
                        _say_to_model(f"[Steering hint] {_sh}")
                        await _emit({"type": "steering", "text": str(_sh), "hint": True})
            except Exception as exc:  # noqa: BLE001 -- the step runs unsteered
                await _degraded("steering", exc)

            # ── Background tool completions ──
            # A background task that finished since the last step becomes an
            # observation before the model decides its next action, so a slow tool
            # never costs the turn a whole extra round trip.
            try:
                if _ctl is not None:
                    _bg_events = _ctl.drain_background_events()
                else:
                    # DRAIN IN PLACE: the registry holds this list OBJECT, so
                    # rebinding _bg_local to a fresh list would orphan every
                    # completion that lands after this step.
                    _bg_events = list(_bg_local)
                    _bg_local.clear()
                for _bev in _bg_events:
                    _btxt = str(_bev.get("text") or "")
                    if not _btxt:
                        continue
                    _say_to_model(_btxt)
                    await _emit({"type": "background", "task_id": _bev.get("task_id"),
                                 "name": _bev.get("name"),
                                 "status": _bev.get("status")})
            except Exception as _bg_err:  # noqa: BLE001 -- a drain fault is not the turn
                await _degraded("background", _bg_err)

            if _pending_hint:
                _say_to_model(_pending_hint)
                _pending_hint = ""
            if _lean and _step > 0:
                # Step 0 was the trivial fast path. Anything that brings us here (a
                # nudge, a tool call) wants the real prompt and the configured model.
                _lean = False
                _stream_kw.pop("model", None)
                _stream_kw.pop("effort", None)
                _stream_kw.pop("prefer_primary", None)
                if _router_like:
                    _stream_kw["turn_lane"] = "interactive"
                _fast_model = None
                _lane_name = "interactive"
                _requested_model = str(getattr(self.llm, "model", "") or "")
                msgs[0] = Message(role="system", content=_full_sys_prompt)
            await _compact(_step + 1)
            full = ""
            buf = ""
            phase = "scan"  # scan | thinking | answer | action
            _turn_err = None
            # Retry the turn once on a transient connection error (the provider may
            # hold a stale keep-alive between turns), and once on a context overflow
            # after compacting against the size the provider named. Only retry if
            # nothing has been emitted yet, so a mid-stream failure never double-streams.
            _transient_left, _overflow_left = 1, 1
            while True:
                full = ""
                buf = ""
                phase = "scan"
                _emitted = False
                _held = ""
                _llm_t0 = time.perf_counter()
                await _phase("waiting_model", _requested_model or "model", force=True)
                try:
                    _step_stream_kw = dict(_stream_kw)
                    if max_tokens is not None:
                        _step_stream_kw["max_tokens"] = int(max_tokens)
                    async for chunk in self.llm.chat_stream(msgs, **_step_stream_kw):
                        _cm = getattr(chunk, "model", "") or ""
                        if _cm:
                            _served_model = _cm  # the FINAL chunk names who really answered
                        _served_on = getattr(chunk, "served_on", "") or _served_on
                        _crt = int(getattr(chunk, "cache_read_tokens", 0) or 0)
                        if _crt:
                            _stream_cache_read_tokens += _crt
                        delta = getattr(chunk, "content", "") or ""
                        if not delta:
                            continue
                        if _ttft_ms is None:
                            _ttft_ms = int((time.perf_counter() - _llm_t0) * 1000)
                        delta, _held = normalize_channel_markers(_held + delta)
                        if not delta:
                            continue
                        _tokens_streamed += 1
                        full += delta
                        buf += delta
                        progress = True
                        while progress:
                            progress = False
                            if phase == "scan":
                                cands = [(p, k) for p, k in (
                                    (buf.find("<think>"), "t"),
                                    (buf.find("FINAL:"), "f"),
                                    (buf.find("ACTION:"), "a"),
                                    (buf.find("<tool_call"), "a"),
                                    (buf.find("<function="), "a"),
                                    (buf.find("<function_calls"), "a"),
                                    (buf.find("<invoke"), "a"),
                                ) if p != -1]
                                if cands:
                                    pos, kind = min(cands)
                                    if kind == "t":
                                        buf = buf[pos + 7:]; phase = "thinking"; progress = True
                                    elif kind == "f":
                                        buf = buf[pos + 6:]; phase = "answer"; progress = True
                                    else:
                                        phase = "action"
                                elif _lean and len(buf) >= 16:
                                    # Lean turn: plain text, no markers. Stream it as it
                                    # lands instead of holding it to the end as one blob,
                                    # after holding enough bytes to catch XML tool markers.
                                    phase = "answer"; progress = True
                                elif len(buf) > 16:
                                    buf = buf[-16:]
                            elif phase == "thinking":
                                await _phase("thinking", "", tokens=_tokens_streamed)
                                j = buf.find("</think>")
                                if j != -1:
                                    if buf[:j]:
                                        await _emit({"type": "thinking", "text": buf[:j]}); _emitted = True
                                    buf = buf[j + 8:]; phase = "scan"; progress = True
                                elif len(buf) > 9:
                                    emit, buf = buf[:-9], buf[-9:]
                                    if emit:
                                        await _emit({"type": "thinking", "text": emit}); _emitted = True
                            elif phase == "answer":
                                if buf:
                                    await _phase("streaming", "", tokens=_tokens_streamed)
                                    await _emit({"type": "token", "text": buf}); buf = ""; _emitted = True
                    if _held:  # a fragment that never became a marker is text
                        full += _held
                        buf += _held
                    _turn_err = None
                    break
                except Exception as exc:
                    _turn_err = exc
                    if _emitted:
                        break
                    if _fast_model and "model" in _stream_kw:
                        # The fast lane could not answer before its first byte (lane down,
                        # no stand-ins for a named model): the configured model still can.
                        logger.warning("[REACT-STREAM] fast turn model %s failed (%s: %s) - "
                                       "retrying on the configured model",
                                       _fast_model, type(exc).__name__, exc)
                        _stream_kw.pop("model", None)
                        _fast_model = None
                        _requested_model = str(getattr(self.llm, "model", "") or "")
                        await _emit({"type": "degraded", "stage": "fast_lane",
                                     "reason": f"{type(exc).__name__}: {str(exc)[:120]}"})
                        continue
                    if _overflow_left and _is_overflow(exc):
                        _overflow_left -= 1
                        # The provider named the real size: budget against THAT from
                        # now on, compact once against it, retry once.
                        _limit_said = int(getattr(exc, "limit_tokens", 0) or 0)
                        if _limit_said > 0:
                            self._context_limit_observed = _limit_said
                            _window = _limit_said
                        _requested = int(getattr(exc, "requested_tokens", 0) or 0)
                        _extra = (max(0, _requested - estimate_tokens(msgs)) if _requested
                                  else max(1024, _window // 8))
                        logger.warning("[CONTEXT] stream overflow (%s requested) -- compacting "
                                       "and retrying once", _requested or "?")
                        await _compact(_step + 1, extra_tokens=_extra)
                        continue
                    if _transient_left:
                        try:
                            import httpx as _httpx
                            _is_failover_exhausted = isinstance(
                                exc, (_httpx.TimeoutException, _httpx.ConnectError),
                            )
                        except ImportError:
                            _is_failover_exhausted = type(exc).__name__ in (
                                "ReadTimeout", "ConnectTimeout", "ConnectError",
                            )
                        if _is_failover_exhausted and getattr(self.llm, "_failover_providers", None):
                            break
                        _transient_left -= 1
                        logger.warning("stream_react retry (%s) for %s", type(exc).__name__, self.name)
                        await asyncio.sleep(0.3)
                        continue
                    break
            if _turn_err is not None:
                logger.warning("stream_react turn failed for %s: %s", self.name, _turn_err)
                await _emit({"type": "error", "error": type(_turn_err).__name__})
                break
            # Where this step REALLY ran: alias -> the model the scheduler named in its
            # final chunk, with the lane/thinking the request carried.
            if _served_model or _requested_model:
                await _emit(_tl.route_payload(
                    requested=str(getattr(self.llm, "model", "") or _requested_model),
                    routed_to=_requested_model, served_by=_served_model,
                    served_on=_served_on, lane=_lane_name, effort=effort, lean=_lean,
                    ttft_ms=_ttft_ms, prompt_tokens=_prompt_tokens_est))
            if phase == "thinking" and buf:
                await _emit({"type": "thinking", "text": buf.replace("</think>", "")})
            elif phase == "answer" and buf:
                await _emit({"type": "token", "text": scrub_orphan_think(buf)})

            # A discovery tool's menu answered with prose (FINAL: or bare text) is the
            # turn stopping one call short of the work; the user asked about tools only
            # when they said "tool".
            _discovery_stall = (_last_tool in _DISCOVERY_TOOLS
                                and _discovery_nudges < _MAX_DISCOVERY_NUDGES
                                and _step < max_steps - 1
                                and "tool" not in message.lower()
                                and not _ACT.search(full))
            # Offered a lookup instead of making one, before any tool ran this turn.
            # (Also after a failed tool: live 2026-10-14 the 12B's codegraph_search 503'd
            # and it replied "Would you like me to search for it?" -- never searched.)
            if (not _discovery_stall and not _offer_nudged
                    and _step < max_steps - 1 and not _ACT.search(full)
                    and offers_lookup(scrub_orphan_think(_THINK.sub("", full)))):
                _offer_nudged = True
                logger.info("[REACT-STREAM] Reply offered a lookup instead of making one "
                            "- nudging")
                msgs.append(_assistant(full))
                msgs.append(Message(role="user", content=_OFFER_NUDGE_MSG))
                continue
            # Answered a real question with a bare offer of help.
            _said = scrub_orphan_think(_THINK.sub("", full)).replace("FINAL:", "", 1)
            if (not _discovery_stall and not _deflect_nudged and _step < max_steps - 1
                    and not _ACT.search(full) and deflects_question(message, _said)):
                _deflect_nudged = True
                logger.info("[REACT-STREAM] Question answered with a bare greeting - nudging")
                msgs.append(_assistant(full))
                msgs.append(Message(role="user", content=_DEFLECTION_NUDGE_MSG))
                continue
            # Asked to write code and answered without any.
            if (not _discovery_stall and not _code_nudged and _step < max_steps - 1
                    and not _ACT.search(full) and asks_for_code(message)
                    and "```" not in full):
                _code_nudged = True
                logger.info("[REACT-STREAM] Asked for code, answered without any - nudging")
                msgs.append(_assistant(full))
                msgs.append(Message(role="user", content=_CODE_NUDGE_MSG))
                continue
            # Answered a question about the current state from memory alone.
            if (not _discovery_stall and not tools_made and not _live_nudged
                    and _step < max_steps - 1 and not _ACT.search(full)
                    and bool(self._tools.list_tools())
                    and asks_live_state(message)):
                _live_nudged = True
                logger.info("[REACT-STREAM] Live-state question answered with no tool "
                            "call - nudging")
                msgs.append(_assistant(full))
                msgs.append(Message(role="user", content=_LIVE_STATE_NUDGE_MSG))
                continue
            # Claimed a lookup it never made (no tool ran this turn).
            if (not _discovery_stall and not tools_made and not _claim_nudged
                    and _step < max_steps - 1 and not _ACT.search(full)
                    and claims_lookup(scrub_orphan_think(_THINK.sub("", full)))):
                _claim_nudged = True
                logger.info("[REACT-STREAM] Reply claimed a lookup with no tool call "
                            "- nudging")
                msgs.append(_assistant(full))
                msgs.append(Message(role="user", content=_CLAIM_NUDGE_MSG))
                continue
            if _discovery_stall:
                _discovery_nudges += 1
                logger.info("[REACT-STREAM] %s menu answered with prose - nudging (%d)",
                            _last_tool, _discovery_nudges)
                msgs.append(_assistant(full))
                msgs.append(Message(role="user", content=discovery_nudge(_last_tool, _last_obs)))
                continue
            if phase == "answer":
                cleaned = _THINK.sub("", full)
                answer = cleaned.split("FINAL:", 1)[-1].strip() if "FINAL:" in cleaned else cleaned.strip()
                answer = scrub_orphan_think(answer).strip()
                break
            if not _ACT.search(full):
                _native = native_tool_call_to_react(full)
                if _native:
                    logger.info("[REACT-STREAM] native tool call rewritten: %s",
                                _native.splitlines()[0])
                    full = _native
                else:
                    # Qwen/DeepSeek/Hermes/Anthropic XML tool-call recovery
                    from adk.llm.base import extract_tool_calls_from_text
                    _qcalls, _ = extract_tool_calls_from_text(full)
                    if _qcalls:
                        full = (f"ACTION: {_qcalls[0].name}\n"
                                f"INPUT: {json.dumps(_qcalls[0].arguments)}")
                        logger.info("[REACT-STREAM] qwen-xml tool call rewritten: %s",
                                    _qcalls[0].name)
            m = _ACT.search(full)
            if not m:
                answer = scrub_orphan_think(_THINK.sub("", full)).strip()
                # Before the first tool too: "I'll now list the files" with no ACTION is
                # a plan, not an answer (measured 2026-10-05, 8B orchestrator).
                if (_react_retry_nudges < _MAX_RETRY_NUDGES
                        and _step < max_steps - 1 and announces_retry(answer)):
                    _react_retry_nudges += 1
                    logger.info("[REACT-STREAM] Reply announced a step without making it "
                                "- nudging (%d)",
                                _react_retry_nudges)
                    msgs.append(_assistant(full))
                    msgs.append(Message(role="user", content=_RETRY_NUDGE_MSG))
                    continue
                if (_react_retry_nudges < _MAX_RETRY_NUDGES
                        and _step < max_steps - 1
                        and len(message.strip().split()) >= 3
                        and len(answer) < 120
                        and _re.match(
                            r"(?i)^(?:i'?m ready to help|how can i help|what would you like to work on|hello[!.]?\s+how can i help)",
                            answer.strip())):
                    _react_retry_nudges += 1
                    logger.info("[REACT-STREAM] Boilerplate greeting deflection on real question - nudging (%d)",
                                _react_retry_nudges)
                    msgs.append(_assistant(full))
                    msgs.append(Message(
                        role="user",
                        content=(f"You greeted the user instead of answering their question ({message[:200]}). "
                                 "Answer their actual question directly now with FINAL:.")))
                    continue
                if (not tools_made
                        and _react_retry_nudges < _MAX_RETRY_NUDGES
                        and _step < max_steps - 1
                        and self._tools.get("shell_exec") is not None
                        and len(answer) < 400
                        and not _re.match(
                            r"(?i)^\s*(?:what|which|how\s+do\s+i|show\s+me\s+the\s+command)\b",
                            message,
                        )
                        and _re.match(
                            r"(?i)^(?:```(?:powershell|bash|sh|cmd|shell)?\s*\n?)?"
                            r"(?:python(?:3(?:\.\d+)?)?|bash|sh|pwsh|powershell|curl|"
                            r"awrise|adk|awm|awgit|awrun|awmodel|awsh|awrelay)\s+\S+",
                            answer.strip(),
                        )):
                    _react_retry_nudges += 1
                    _cmd_guess = _re.sub(
                        r"^```[a-zA-Z]*\s*\n?|\n?```\s*$", "", answer.strip()
                    ).strip().splitlines()[0]
                    logger.info(
                        "[REACT-STREAM] Bare command dump with zero tools - nudging (%d)",
                        _react_retry_nudges,
                    )
                    msgs.append(_assistant(full))
                    msgs.append(Message(
                        role="user",
                        content=(
                            "OBSERVATION: You printed a command as text instead of executing it. "
                            "Do not echo commands — run it now via shell_exec:\n"
                            f'ACTION: shell_exec\nINPUT: {json.dumps({"command": _cmd_guess})}'
                        ),
                    ))
                    continue
                if answer:
                    await _emit({"type": "token", "text": answer})
                break
            name = m.group(1)
            _parsed = parse_react_input(_THINK.sub("", full))
            _missing: list = []
            if name != LOAD_TOOLS_NAME and isinstance(_parsed, dict):
                _missing = missing_required_args(self._tools.get(name), _parsed)
            if (_parsed is None and _INP.search(full)) or _missing:
                # Unreadable or incomplete arguments: say so instead of running the
                # tool with none. The missing-args arm hands back the EXACT line to
                # copy — measured 2026-10-05: "INPUT: {}" for remember_fact survived
                # three attempts and an ask_reasoner consult; a concrete template is
                # what the 8B can repeat.
                msgs.append(_assistant(full))
                if _missing:
                    _tmpl = ", ".join(f'"{r}": "<value>"' for r in _missing)
                    msgs.append(Message(role="user", content=(
                        f"OBSERVATION: {name} did NOT run — its INPUT was missing "
                        f"required argument(s): {', '.join(_missing)}. Reply again, "
                        "on one line, exactly:\n"
                        f"ACTION: {name}\nINPUT: {{{_tmpl}}}")))
                else:
                    msgs.append(Message(role="user", content=(
                        "OBSERVATION: your INPUT was not one valid JSON object, so the tool did "
                        "not run. Reply again with INPUT: on ONE line of valid JSON.")))
                continue
            args: dict = _parsed or {}
            # Extra independent reads listed in the same reply run alongside this one —
            # only when every call is a parallel-safe read and none is approval-gated.
            _extras: list[tuple[str, dict]] = []
            try:
                _psafe = getattr(self._tools, "parallel_safe", None)
                if _psafe and _parallel_tools_max() > 1 and _psafe(name):
                    for _xn, _xa in extra_react_actions(_THINK.sub("", full)):
                        if (len(_extras) + 1 >= _parallel_tools_max()
                                or not _psafe(_xn)
                                or needs_approval(self.name, _xn, _xa)
                                or (_xn, _xa) == (name, args) or (_xn, _xa) in _extras):
                            continue
                        _extras.append((_xn, _xa))
            except Exception as exc:  # noqa: BLE001 -- the first action still runs alone
                await _degraded("parallel_reads", exc)
                _extras = []
            await _phase("tool", str(name), force=True)
            await _emit({"type": "tool", "name": name, "args": args})
            # Knowledge graph tracking
            _kg_tools.add(str(name).lower())
            # Guard before the call. An exact repeat of an earlier call is answered from
            # the scratchpad instead of re-running and re-appending the same result:
            # measured on the 8B, a repeated 3k-char read was the fastest way to fill the
            # window. Status and poll tools are exempt: their answer changes over time.
            try:
                _call_key = name + "|" + _json.dumps(args, sort_keys=True, default=str)
            except (TypeError, ValueError):
                _call_key = name + "|" + repr(args)
            _exempt = any(w in name.lower() for w in ("status", "poll"))
            if _exempt:
                _exempt_hits[_call_key] = _exempt_hits.get(_call_key, 0) + 1
                if _exempt_hits[_call_key] > 2:
                    # Allow up to 2 identical status/poll checks per turn; a 3rd
                    # identical call is a stuck loop (measured 2026-11-29: status x5
                    # + pipeline x3 spun 85s on "how to uninstall claude code").
                    _exempt = False
            _prev = _call_steps.get(_call_key)
            _prev_step = _prev[0] if _prev else None
            try:
                _verdict = _guard.check(name, args)
            except Exception as exc:  # noqa: BLE001 -- run unguarded rather than not at all
                await _degraded("loop_guard", exc)
                _verdict = None
            _vact = getattr(_verdict, "action", None)
            _ran = False
            _ok = True
            _repeat = _prev_step is not None and not _exempt
            if _repeat:
                _repeats += 1
                obs = (f"Same call as step {_prev_step}: {name} already ran with these exact "
                       "arguments and its result is above. Use that result, change the "
                       "arguments, or answer with FINAL:.")
                # A repeat produces NO new information, so it counts as a failure
                # even when the first call succeeded. Measured 2026-10-27: with
                # `_ok = bool(_prev[1])` a repeated successful search kept the
                # failed-in-a-row counter at 0, the reasoner consult never fired,
                # and the loop spent its whole budget re-asking the same query.
                _ok = False
                _hint = await _ctl_hook("on_stall")
                if _hint:
                    obs += f"\n{str(_hint)[:600]}"
            elif _tool_fails.get(name, 0) >= _MAX_TOOL_FAILS and not _exempt:
                _repeats += 1
                _ok = False
                obs = (f"{name} failed {_tool_fails[name]} times this turn and is unavailable "
                       f"now (last: {str(_tool_last_err.get(name, ''))[:200]}). Do not call it "
                       "again: use a different tool or answer with FINAL: and say what failed.")
            elif _vact == LoopAction.CIRCUIT_BREAK or (_vact == LoopAction.BLOCK and not _exempt):
                # A blocked call is a failed call: otherwise the guard's refusal
                # is emitted as a success, the stall counter resets, and nothing
                # ever escalates (measured 2026-10-27 on check_safety_gate x5).
                _ok = False
                _repeats += 1
                obs = str(getattr(_verdict, "nudge_message", "") or "Stop calling tools; answer.")
                _hint = await _ctl_hook("on_stall")
                if _hint:
                    obs += f"\n{str(_hint)[:600]}"
            else:
                _decision_gate = None
                try:
                    if needs_approval(self.name, name, args):
                        _decision_gate = get_approval_store().decision_for(sid, name, args) or "ask"
                except Exception as exc:  # noqa: BLE001 -- an unreadable gate does not run
                    await _degraded("approval", exc)
                    _decision_gate = "ask"
                if _decision_gate == "ask":
                    # Gated and undecided: pause the turn exactly as chat() does, so
                    # the caller surfaces Allow/Deny and resume() re-runs it.
                    _pending_approvals.append({"tool_use_id": f"stream-{_step + 1}",
                                               "tool": name, "args": args})
                    _paused = True
                    break
                if _decision_gate == "deny":
                    obs = "The user denied this tool call. Do not retry it."
                    _ok = False
                else:
                    try:
                        if name == LOAD_TOOLS_NAME and _tool_sel.active:
                            _before = {t.name for t in _tool_sel.offered}
                            obs = _tool_sel.load(args)
                            _new = [t for t in _tool_sel.offered if t.name not in _before]
                            if _new:
                                obs += "\n" + "\n".join(_tool_line(t) for t in _new)
                        elif _extras:
                            obs = await self._react_parallel_reads(
                                name, args, _extras, _guard, _emit, tools_made)
                        else:
                            obs = str(await self._tools.execute(name, args))
                    except Exception as exc:
                        obs = f"(tool error: {type(exc).__name__}: {exc})"
                    _ran = True
                    _ok = not tool_result_failed(obs)
                    if _vact == LoopAction.WARN and getattr(_verdict, "nudge_message", ""):
                        obs += f"\n{_verdict.nudge_message}"
            if _ran:
                tools_made.append(name)
                if not _reads_only(name):
                    # A call that may have changed state makes every OTHER earlier
                    # result stale: read -> edit -> read must run the second read.
                    _mine = _call_steps.get(_call_key)
                    _call_steps.clear()
                    if _mine is not None:
                        _call_steps[_call_key] = _mine
                _call_steps.setdefault(_call_key, (_step + 1, _ok))
                _last_tool, _last_obs = name, obs
                if not _ok:
                    _tool_fails[name] = _tool_fails.get(name, 0) + 1
                    _tool_last_err[name] = obs
            await _emit({"type": "tool_result", "name": name, "result": obs[:1500],
                         "ok": _ok, **({} if _ran else {"ran": False})})
            # Two failed / empty results in a row: the orchestrator consults the bigger
            # reasoning model AS A TOOL (adk.model_tools.ask_reasoner) and hands its
            # answer back as an observation -- once per turn. Owner, 2026-10-05: "the
            # agent/orchestrator should call the deepseek/gemma models as
            # vision/reasoning as TOOLS". The small model drives; the big one unblocks.
            _obs_text = _cut(obs)
            if _ran or _repeat:
                _failed_in_a_row = _failed_in_a_row + 1 if not _ok else 0
            # One reasoning-tier consult per turn, shared with turn_control: its
            # re-router / stall rescue may already have spent it, and once the loop
            # spends it the controller must not consult again on the same stuck step.
            if _ctl is not None and getattr(_ctl, "consulted", False):
                _consulted = True
            if (_failed_in_a_row >= 2 and not _consulted and name != "ask_reasoner"
                    and self._tools.get("ask_reasoner") is not None
                    and not _reasoner_down()):
                _consulted = True
                try:
                    if _ctl is not None:
                        _ctl.mark_consulted()
                except Exception as exc:  # noqa: BLE001 -- budget sharing is best-effort
                    logger.debug("turn_control mark_consulted failed: %s", exc)
                # The tool menu goes along: the fix is often a DIFFERENT tool, not better
                # arguments for the wrong one (measured: it repaired ask_human's urgency
                # field when look_at was the answer).
                _menu = ", ".join(sorted(t.name for t in _tool_sel.offered))[:1500]
                _ask = {
                    "question": (f"The user asked: {message[:1500]}\nMy last call was {name} "
                                 f"with {_json.dumps(args)[:600]} and it failed or returned "
                                 "nothing. Which ONE tool from my list, with what exact "
                                 "arguments, answers the question?"),
                    "context": (f"My tools: {_menu}\nLast result: {obs[:1500]}\n"
                                f"{self._situation_suffix(None)[:1200]}"),
                }
                await _emit({"type": "tool", "name": "ask_reasoner", "args": _ask})
                try:
                    # Advice is optional: never wait long for it (see _AUTO_CONSULT_S).
                    _advice = str(await asyncio.wait_for(
                        self._tools.execute("ask_reasoner", _ask), _AUTO_CONSULT_S))
                except asyncio.TimeoutError:
                    _advice = (f"(tool error: the reasoner did not answer within "
                               f"{_AUTO_CONSULT_S:.0f} s; decide without it)")
                except Exception as exc:  # noqa: BLE001 -- advice is optional
                    _advice = f"(tool error: {type(exc).__name__}: {exc})"
                tools_made.append("ask_reasoner")
                await _emit({"type": "tool_result", "name": "ask_reasoner",
                             "result": _advice[:1500], "ok": not tool_result_failed(_advice)})
                _obs_text = (f"{_obs_text[:2000]}\n\nREASONER (a bigger model you "
                             f"consulted): {_advice[:2000]}")
                # Execute a concrete call the reasoner named. The fast model has
                # re-issued its old call over correct advice (2026-10-27); the
                # reasoner consult is only worth its latency if the loop acts on
                # it. One call, only when it differs from the call that stalled.
                _forced = parse_reasoner_call(
                    _advice, (t.name for t in self._tools.list_tools()))
                if _forced and (_forced[0], _forced[1]) != (name, args):
                    _fname, _fargs = _forced
                    try:
                        _fobs = str(await self._tools.execute(_fname, _fargs))
                    except Exception as exc:  # noqa: BLE001 -- advice stays usable
                        _fobs = f"(tool error: {type(exc).__name__}: {exc})"
                    tools_made.append(_fname)
                    await _emit({"type": "tool_result", "name": _fname,
                                 "result": _fobs[:1500],
                                 "ok": not tool_result_failed(_fobs),
                                 "forced_by": "reasoner"})
                    _obs_text += (f"\n\n[executed the reasoner's suggested call "
                                  f"{_fname}({_json.dumps(_fargs)[:400]}) for you] "
                                  f"RESULT: {_fobs[:2000]}")
            if _ran:
                _extra_hint = await _ctl_hook("observe", _step + 1, name, args, _obs_text, _ok)
                if _extra_hint:
                    _obs_text += f"\n{str(_extra_hint)[:600]}"
                _observations.append(_obs_text)
            msgs.append(_assistant(full))
            msgs.append(Message(role="user", content=(
                f"OBSERVATION from YOUR {name} call (tool output; the user did not write "
                f"or send this): {_obs_text}")))
            if _repeats >= _MAX_REPEATS:
                _stalled = True
                logger.info("[REACT-STREAM] %d exact repeats - forcing the answer", _repeats)
                break
        else:
            _out_of_steps = True
        if _out_of_steps or _stalled:
            # Step budget spent (or the model stuck repeating one call) while it still
            # wanted tools. "(reached step limit)" with no answer left the owner with
            # nothing; one more call with no tool option turns what the loop observed
            # into an answer.
            await _compact(max_steps + 1)
            _say_to_model("Answer now from the observations above. Do not call a tool. "
                          "Reply with FINAL: and your answer; say plainly what is still "
                          "unfinished.")
            await _emit({"type": "synthesis", "forced": True})
            _turn_finish = "repeat_stall" if _stalled else "step_limit"
            _synth = ""
            try:
                _synth_kw = {"max_tokens": int(max_tokens)} if max_tokens is not None else {}
                async for chunk in self.llm.chat_stream(msgs, **_synth_kw):
                    _d = getattr(chunk, "content", "") or ""
                    if _d:
                        _tokens_streamed += 1
                        _synth += _d
            except Exception as exc:  # noqa: BLE001 -- the honest fallback below
                await _degraded("synthesis", exc)
            _clean = scrub_orphan_think(_THINK.sub("", _synth))
            if "FINAL:" in _clean:
                answer = _clean.split("FINAL:", 1)[-1].strip()
            elif not _ACT.search(_clean):
                answer = _clean.strip()
            if not answer:
                answer = ("I stopped: I kept repeating the same call and it gave nothing new."
                          if _stalled else "I reached my step limit before finishing.")
                if _last_tool:
                    answer += f" The last result ({_last_tool}): {_last_obs[:400]}"
            await _emit({"type": "token", "text": answer})

        if _paused:
            try:
                get_approval_store().put_pending(
                    sid, user_message=message, agent=self.name, pending=_pending_approvals)
            except Exception as exc:  # noqa: BLE001 -- the card still reaches the caller
                await _degraded("approval", exc)
            _pend_names = ", ".join(p["tool"] for p in _pending_approvals)
            answer = f"Waiting for your approval to run: {_pend_names}."
            await _emit({"type": "approval_required", "pending": list(_pending_approvals)})
            await _emit({"type": "token", "text": answer})

        await _emit({"type": "done"})

        # Emit knowledge graph event (matching Genesis shape for AitherShell rendering)
        try:
            kg_data = _build_knowledge_graph(
                self.name, list(tools_made), _kg_memory_recalls, _kg_sources, sid
            )
            await _emit({
                "type": "knowledge_graph",
                "nodes": kg_data["nodes"],
                "edges": kg_data["edges"],
            })
        except Exception as kg_err:
            logger.debug("Failed to build/emit knowledge graph: %s", kg_err)

        try:
            await self.memory.add_message(sid, "user", message)
            if answer and not _paused:
                # Ground the persisted + returned copy (tokens already streamed).
                answer = await self._companion_grounding_repair(answer, message, sid)
                await self.memory.add_message(sid, "assistant", answer)
        except Exception as exc:  # noqa: BLE001 -- the answer was already streamed
            logger.debug("stream_react persist failed: %s", exc)

        if _bg_registry is not None:
            try:
                _bg_registry.bind_events(None)
            except Exception as exc:  # noqa: BLE001 -- the turn is already answered
                logger.debug("background unbind failed: %s", exc)

        if _own_steer_queue:
            unregister_steering_queue(sid)

        # Post-turn writes run AFTER the answer is out and never hold the stream open.
        if answer and not _paused:
            try:
                self._last_turn_finish = _turn_finish
                _after = getattr(_turn_memory, "after_turn", None)
                if _after is not None:
                    _task = asyncio.ensure_future(_after(
                        self, message=message, answer=answer, tools=list(tools_made),
                        observations=list(_observations), sid=sid))
                    # A bare ensure_future can be collected mid-write; hold it until done.
                    _bg = self.__dict__.setdefault("_after_turn_tasks", set())
                    _bg.add(_task)
                    _task.add_done_callback(_bg.discard)
            except Exception as exc:  # noqa: BLE001 -- learning is optional
                logger.warning("[REACT-STREAM] after_turn not scheduled: %s", exc)

        _final_stream_cache = _stream_cache_read_tokens or int(getattr(self.llm, "last_cache_read_tokens", 0) or 0)
        return AgentResponse(
            content=answer or "",
            session_id=sid,
            # The stream's `complete` event reads these: model="" and tokens=0 read
            # as "nothing happened" in every consumer that trusts the metadata.
            model=(getattr(self.llm, "model", None)
                   or getattr(self.llm, "_model", None) or ""),
            tokens_used=_tokens_streamed,
            completion_tokens=_tokens_streamed,
            tool_calls_made=tools_made,
            latency_ms=round((time.perf_counter() - _t0) * 1000, 1),
            finish_reason="requires_action" if _paused else "stop",
            requires_action=_paused,
            pending=list(_pending_approvals) if _paused else [],
            cache_status="hit" if _final_stream_cache else "",
            cache_read_tokens=_final_stream_cache,
            prompt_cache_hit_tokens=_final_stream_cache,
        )

    async def classify_intent(self, message: str, history: list[dict] | None = None,
                              effort: int | None = None):
        """Canonical LLM intent routing (``adk.intent``).

        ``effort`` (1-10): the caller already decided how hard this turn is, so the
        extra routing LLM call is skipped -- it would only re-answer a question the
        caller settled, at one more round trip per turn (plan B8, 2026-11-14). The
        keyword router still supplies intent / agentic / grounding; effort and its
        reasoning depth are the caller's.

        Decides intent / effort / whether the agentic tool-loop is warranted, via
        a SINGLE fast effort-2 call on this agent's own LLM (keyword fallback if
        the LLM is unavailable). This is the ONE shared classifier — Genesis,
        awkit and every ADK agent route through here instead of each
        carrying a divergent keyword classifier.
        """
        from adk.intent import classify_intent as _classify

        if effort is not None:
            from adk.intent import depth_for_effort, keyword_intent
            try:
                level = max(1, min(10, int(effort)))
            except (TypeError, ValueError):
                level = None
            if level is not None:
                decision = keyword_intent(message)
                decision.effort = level
                decision.reasoning_depth = depth_for_effort(level)
                decision.source = "caller"
                return self._ground_image_turn(message, decision)

        async def _complete(messages: list) -> str:
            msgs = [Message(role=m["role"], content=m["content"]) for m in messages]
            # Fast lane: append /no_think to the last user turn so routing is ~0.5s.
            for _mm in reversed(msgs):
                if _mm.role == "user":
                    _mm.content = (str(_mm.content) + " /no_think").strip()
                    break
            resp = await self.llm.chat(msgs, effort=2)
            return getattr(resp, "content", "") or ""

        tool_hint = ""
        try:
            tool_hint = ", ".join(td.name for td in self._tools.list_tools())[:600]
        except Exception:  # noqa: BLE001
            pass
        decision = await _classify(message, llm_complete=_complete, tool_hint=tool_hint,
                                   history=history)
        return self._ground_image_turn(message, decision)

    def _ground_image_turn(self, message: str, decision):
        # A named image file can only be answered by LOOKING at it: measured 2026-10-05,
        # the 8B router called "what is in the image D:\...\x.png ?" plain chat and the
        # turn answered "I can't view images" without ever reaching look_at.
        if image_reference(message) and self._tools.get("look_at") is not None:
            decision.agentic = True
            decision.requires_grounding = True
            decision.grounding_label = decision.grounding_label or "the image"
        return decision

    async def stream_respond(
        self,
        message: str,
        on_event,
        history: list[dict] | None = None,
        session_id: str | None = None,
        effort: int | None = None,
    ) -> AgentResponse:
        """Instant-response → background-enrich → auto-continue (``adk.responder``).

        ``effort`` set by the caller skips the routing LLM call (see
        :meth:`classify_intent`).

        Streams a fast first-pass answer IMMEDIATELY (no dead air), runs the full
        grounded ReAct loop (:meth:`stream_react`) CONCURRENTLY, and
        auto-continues the turn with a refinement segment only when the grounded
        answer materially adds value (tools used / content diverged). Trivial
        chat (the intent router says non-agentic, low effort) skips the grounded
        pass entirely. This is the canonical instant-response capability — Genesis
        chat and awkit delegate here so the behaviour is identical
        everywhere instead of each reimplementing it.
        """
        from adk import responder as _responder

        sid = session_id or self._session_id
        TOOL_SESSION_CTX.set(sid or "")  # conversation scope for stateful tools (repl)
        decision = await self.classify_intent(message, history=history, effort=effort)

        async def _first_pass():
            # If the grounded loop will run (agentic) or the answer needs data we
            # don't have (requires_grounding), the REAL answer comes from the
            # background — so the first pass is a DETERMINISTIC honest ack: instant,
            # never fabricates, no <think> delay. A direct LLM answer here would
            # either fabricate or contradict what the loop then does.
            if getattr(decision, "requires_grounding", False) or getattr(decision, "agentic", False):
                lab = getattr(decision, "grounding_label", "") or ""
                yield (f"Let me check {lab} for you…" if lab
                       else "On it — let me work through that for you…")
                return
            base = (self.system_prompt or "").rstrip() or f"You are {self.name}, a helpful assistant."
            sysmsg = ground_system_prompt(base) + (
                "\n\nAnswer the user directly and concisely RIGHT NOW from what you "
                "genuinely know. If deeper work is warranted it is ALREADY running in "
                "the background and will continue your answer. Never fabricate specifics "
                "(names, dates, numbers, data) you don't actually have."
            )
            msgs = [Message(role="system", content=sysmsg)]
            for h in (history or [])[-6:]:
                if isinstance(h, dict) and h.get("role") in ("user", "assistant") and h.get("content"):
                    msgs.append(Message(role=h["role"], content=str(h["content"])[:2000]))
            # Fast lane: append /no_think so the orchestrator skips its <think>
            # phase (~0.5s vs ~5s) and never exhausts its budget mid-reasoning.
            msgs.append(Message(role="user", content=message + " /no_think"))
            # Strip <think> on the fly so the fast first pass shows only the answer.
            in_think = False
            pending = ""
            async for chunk in self.llm.chat_stream(msgs):
                txt = getattr(chunk, "content", "") or ""
                if not txt:
                    continue
                pending += txt
                out = ""
                while pending:
                    if not in_think:
                        i = pending.find("<think>")
                        if i == -1:
                            if len(pending) > 7:
                                out += pending[:-7]
                                pending = pending[-7:]
                            break
                        out += pending[:i]
                        pending = pending[i + 7:]
                        in_think = True
                    else:
                        j = pending.find("</think>")
                        if j == -1:
                            pending = pending[-8:] if len(pending) > 8 else pending
                            break
                        pending = pending[j + 8:]
                        in_think = False
                if out:
                    yield out
            if pending and not in_think:
                yield pending

        async def _direct() -> str:
            base = (self.system_prompt or "").rstrip() or f"You are {self.name}."
            msgs = [Message(role="system", content=ground_system_prompt(base)),
                    Message(role="user", content=message + " /no_think")]
            resp = await self.llm.chat(msgs, effort=2)
            return strip_internal_tags(getattr(resp, "content", "") or "")

        async def _enrich(on_enrich_event) -> dict:
            # Run the grounded/agentic lane on SEMANTIC NEED, not an effort
            # threshold: it fires whenever the turn needs tools (agentic), external
            # data (requires_grounding), or real reasoning (reasoning_depth beyond
            # skip/gate). Only genuinely trivial chat lets the (system-state-grounded)
            # first pass stand. Effort SCALES the step budget below — it never gates.
            _depth = (getattr(decision, "reasoning_depth", "") or "").strip().lower()
            if (not getattr(decision, "requires_grounding", False)
                    and not decision.agentic and _depth in ("", "skip", "gate")):
                return {"answer": "", "used_tools": False, "artifacts": []}
            steps = 4 if decision.effort <= 5 else (8 if decision.effort <= 7 else 12)
            # The operator's hard ceiling wins here too: a scene-edit builder set
            # ADK_MAX_TOOL_LOOPS=40 and still stopped at 8 steps mid-search.
            _env_cap = os.environ.get("ADK_MAX_TOOL_LOOPS", "").strip()
            if _env_cap.isdigit() and int(_env_cap) > 0:
                steps = int(_env_cap)
            resp = await self.stream_react(
                message, on_event=on_enrich_event, history=history,
                max_steps=steps, session_id=sid,
            )
            return {
                "answer": (getattr(resp, "content", "") or "").strip(),
                "used_tools": bool(getattr(resp, "tool_calls_made", None)),
                "artifacts": getattr(resp, "artifacts", None) or [],
            }

        result = await _responder.respond(
            message=message, on_event=on_event,
            first_pass_stream=_first_pass, enrich=_enrich, direct_answer=_direct,
            agent=self.name,
        )
        return AgentResponse(
            content=result.get("answer", "") or "",
            session_id=sid,
            finish_reason="stop",
            effort_level=decision.effort,
        )

    def _is_small_context_model(self) -> bool:
        """True for small-context (<= 16384 tokens) local models such as bonsai-local 8K.

        Used to force compact core + user-tool selection on Turn 1 so 43-92 built-in
        schemas never overflow an 8K window on a simple prompt like "say hi" (P1-1/A8).
        """
        ctx_mgr = getattr(self, "_context_mgr", None)
        limit = (
            getattr(self, "_context_limit_observed", None)
            or getattr(self, "_context_limit_discovered", None)
            or (getattr(ctx_mgr, "max_tokens", None) if ctx_mgr else None)
            or getattr(getattr(self, "config", None), "max_context", None)
        )
        try:
            if limit and int(limit) > 0:
                return int(limit) <= 16384
        except (TypeError, ValueError) as exc:
            logger.debug("ignoring non-numeric context limit %r: %s", limit, exc)
        model_name = str(
            getattr(getattr(self, "llm", None), "model", None)
            or getattr(getattr(self, "config", None), "model", None)
            or ""
        ).strip().lower()
        raw_backend = getattr(getattr(self, "config", None), "llm_backend", None) or ""
        backend = str(raw_backend).strip().lower()
        if backend == "bonsai-local":
            return True
        small_tokens = ("bonsai-local", "bonsai2-2b", "bonsai2-4b", "bonsai-4b", "bonsai-1.7b")
        if any(tok in model_name for tok in small_tokens):
            return True
        return False

    def _compaction_limit(self) -> "int | None":
        """The window compaction budgets against. An explicit ``ADK_CONTEXT_LIMIT`` wins
        (None here lets ``context_limit_for`` read it); then the size a provider stated
        in a refusal; then the window the endpoint advertised at start (llama.cpp
        /props, vLLM max_model_len); else None and the model-name table decides.

        For local 1.75-bit / sub-bit surgical-context models (e.g. ``aitherzeal-35b``),
        cap the effective compaction ceiling at ``24,000`` tokens even when the server
        advertises ``--max-ctx 131072`` so 3B active parameters never drown in noise.
        """
        if os.environ.get("ADK_CONTEXT_LIMIT", "").strip():
            return None
        base_limit = (getattr(self, "_context_limit_observed", None)
                      or getattr(self, "_context_limit_discovered", None))
        try:
            from adk.context_budget import is_surgical_context_model

            model_name = getattr(self.llm, "model", None) or getattr(self.llm, "_model", None)
            if is_surgical_context_model(model_name):
                cap = int(getattr(self, "_surgical_hard_cap_tokens", 24_000) or 24_000)
                return min(int(base_limit), cap) if base_limit else cap
        except Exception:  # noqa: BLE001
            pass
        return base_limit

    async def _run_verify(
        self,
        verify_fn: Callable[..., Any] | None,
        verify_cmd: str | None,
        verify_cwd: str | None,
        response: AgentResponse,
        timeout_s: float = 60.0,
    ) -> tuple[bool, str]:
        """Run optional post-turn verification (callable or shell command)."""
        if verify_fn is not None:
            try:
                res = verify_fn(response)
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    res = await res
            except Exception as exc:  # noqa: BLE001
                return False, f"{type(exc).__name__}: {exc}"
            if isinstance(res, tuple) and len(res) >= 2:
                return bool(res[0]), str(res[1] or "")
            return bool(res), "" if res else "verify_fn returned False"
        if verify_cmd:
            try:
                proc = await asyncio.create_subprocess_shell(
                    verify_cmd,
                    cwd=verify_cwd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
                combined = (
                    (out_b or b"").decode("utf-8", errors="replace")
                    + "\n"
                    + (err_b or b"").decode("utf-8", errors="replace")
                ).strip()
                return proc.returncode == 0, combined[-2500:]
            except asyncio.TimeoutError:
                return False, f"Verification command timed out after {timeout_s:.0f}s: {verify_cmd}"
            except Exception as exc:  # noqa: BLE001
                return False, f"{type(exc).__name__}: {exc}"
        return True, ""

    async def run(
        self,
        task: str,
        *,
        verify_fn: Callable[..., Any] | None = None,
        verify_cmd: str | None = None,
        verify_cwd: str | None = None,
        max_verify_retries: int = 0,
        **kwargs,
    ) -> AgentResponse:
        """Execute a task with ReAct-style reasoning.

        Same as chat() but with a task-oriented system prompt wrapper. When
        *verify_fn* or *verify_cmd* and ``max_verify_retries > 0`` are supplied,
        a failed verification feeds concise failure output back as a ``user``
        turn and escalates ``effort`` (+2 per retry up to L10, widening local
        ``reasoning_budget`` and engaging ``set_reasoning_backend()`` when
        configured at ``effort >= 7``).
        """
        task_prompt = (
            f"Complete the following task. Use available tools as needed. "
            f"Think step by step.\n\nTask: {task}"
        )
        retries = max(0, int(max_verify_retries or 0))
        if (verify_fn is None and not verify_cmd) or retries <= 0:
            response = await self.chat(task_prompt, **kwargs)
            self._report_task_outcome(task, response)
            return response

        chat_kw = dict(kwargs)
        sid = chat_kw.pop("session_id", None) or self._session_id
        explicit_effort = chat_kw.pop("effort", None)
        # Auto-derived effort in run() scales loop ceiling & reasoning_budget
        # without engaging TurnBudget's continuation padding loop (which would
        # keep nudging a finished coding turn until timeout before verify_cmd runs).
        if explicit_effort is None and "token_budget" not in chat_kw:
            chat_kw["token_budget"] = None
        cur_effort = (
            int(explicit_effort)
            if isinstance(explicit_effort, int)
            else _auto_effort_for_message(task, bool(self._tools.list_tools()))
        )
        initial_route = self.resolve_route(
            task,
            effort=cur_effort,
            intent=chat_kw.get("intent"),
            multi_file=chat_kw.get("multi_file"),
        )
        cur_lane = chat_kw.pop("route_lane", None) or initial_route.lane
        all_tools: list[str] = []
        prompt = task_prompt
        response: AgentResponse | None = None
        for attempt in range(retries + 1):
            response = await self.chat(
                prompt,
                session_id=sid,
                effort=cur_effort,
                route_lane=cur_lane,
                **chat_kw,
            )
            all_tools.extend(response.tool_calls_made)
            ok, detail = await self._run_verify(verify_fn, verify_cmd, verify_cwd, response)
            if ok or attempt >= retries:
                break
            cur_effort = min(10, cur_effort + 2)
            if initial_route.escalate_lane:
                cur_lane = initial_route.escalate_lane
            elif cur_lane == "fast_local":
                cur_lane = "deep_coding"
            logger.info(
                "[VERIFY] Attempt %d/%d failed — escalating effort to L%d (lane=%s) and retrying",
                attempt + 1, retries + 1, cur_effort, cur_lane,
            )
            prompt = (
                f"Verification failed (attempt {attempt + 1}/{retries + 1}). "
                f"Fix the remaining failures and re-verify before answering.\n\n"
                f"Verification output:\n{detail[-2000:]}"
            )
        assert response is not None
        response.tool_calls_made = all_tools
        self._report_task_outcome(task, response)
        return response

    def _report_task_outcome(self, task: str, response: Any) -> None:
        """Offer this completed task to the platform's learning loop. OPT-IN.

        Hooked on `run()` rather than `chat()` deliberately: a task has the
        shape a training row wants (an instruction and a result), while ordinary
        conversation turns do not -- hooking every turn would send far more of a
        user's text for far less signal.

        Does nothing unless the operator has switched reporting ON and set an
        endpoint (see `adk.learning_report`; unset means off). Never raises:
        telemetry must not be able to fail the work it reports on.
        """
        try:
            from adk.learning_report import report_outcome

            text = (getattr(response, "content", None)
                    or getattr(response, "response", None) or "")
            report_outcome(
                task,
                str(text),
                agent_name=self.name,
                # An SDK agent assembles its OWN system prompt, so unlike a
                # remote peer it genuinely knows what the model was told. That
                # is why these rows may claim the prompt was captured.
                system_prompt=self.system_prompt,
                success=not getattr(response, "error", None),
            )
            # The context-substrate write-through: the completed task lands in
            # the tenant knowledge pool (same opt-in doctrine — the system
            # prompt is deliberately NOT sent). OPT-IN, never raises.
            from adk.pool_write_through import report_task_to_pool

            report_task_to_pool(
                task,
                str(text),
                agent_name=self.name,
                success=not getattr(response, "error", None),
            )
        except Exception as exc:  # noqa: BLE001 - one lost row, never a failed run
            logger.debug("learning report skipped: %s", exc)

    async def remember(self, key: str, value: str, category: str = "general"):
        """Store a value in the agent's persistent memory.

        When typed memory is enabled, the entry is tagged with an inferred role
        (decision/correction/preference/…) so it participates in authority-ranked
        recall and decision constraints — while remaining retrievable by key.
        """
        metadata = None
        if self._typed is not None:
            try:
                from adk.typed_memory import make_metadata
                metadata = make_metadata(value, category=category)
            except Exception:
                metadata = None
        await self.memory.remember(key, value, category=category, metadata=metadata)

    async def recall(self, key: str) -> str | None:
        """Retrieve a value from the agent's persistent memory."""
        return await self.memory.recall(key)

    async def _react_parallel_reads(self, name: str, args: dict,
                                    extras: list[tuple[str, dict]], guard: Any,
                                    emit: Callable, tools_made: list) -> str:
        """Run a text-ReAct step's first action and its extra reads concurrently.

        Returns the first action's result with each extra's result appended as its own
        labelled OBSERVATION. An extra the loop guard refuses is skipped, not run.
        """
        runnable: list[tuple[str, dict]] = []
        for xn, xa in extras:
            try:
                verdict = guard.check(xn, xa)
            except Exception:  # noqa: BLE001 -- an unreadable guard runs nothing extra
                continue
            if getattr(verdict, "action", None) in (LoopAction.BLOCK, LoopAction.CIRCUIT_BREAK):
                continue
            runnable.append((xn, xa))
            await emit({"type": "tool", "name": xn, "args": xa})
        if runnable:
            logger.info("[REACT-STREAM] running %d reads concurrently: %s",
                        len(runnable) + 1, [name] + [n for n, _ in runnable])

        async def _one(n: str, a: dict) -> str:
            try:
                return str(await self._tools.execute(n, a))
            except Exception as exc:  # noqa: BLE001 -- one failed read is an observation
                return f"(tool error: {type(exc).__name__}: {exc})"

        outs = await asyncio.gather(_one(name, args), *(_one(n, a) for n, a in runnable))
        obs = outs[0]
        for (xn, xa), xo in zip(runnable, outs[1:]):
            tools_made.append(xn)
            await emit({"type": "tool_result", "name": xn, "result": xo[:1500],
                        "ok": not tool_result_failed(xo)})
            obs += (f"\n\nOBSERVATION for {xn}({json.dumps(xa, default=str)[:300]}):\n"
                    f"{xo[:2000]}")
        return obs

    def new_session(self) -> str:
        """Start a new conversation session."""
        self._session_id = str(uuid.uuid4())[:8]
        return self._session_id

    # ── Faculty graph integration ────────────────────────────────────

    def set_code_graph(self, code_graph) -> None:
        """Attach a CodeGraph to this agent.

        When a CodeGraph is attached, the agent automatically gains
        ``code_search`` and ``code_context`` built-in tools. The graph
        is also used to inject relevant code snippets into the LLM context
        when the user's message looks like a code question.

        Usage::

            from adk.faculties import CodeGraph

            cg = CodeGraph()
            await cg.index_codebase("./my-project")
            agent.set_code_graph(cg)
        """
        self._code_graph = code_graph
        try:
            from adk.builtin_tools import _register_code_graph_tools
            _register_code_graph_tools(self, code_graph)
        except Exception:
            pass

    def set_memory_graph(self, memory_graph) -> None:
        """Attach a legacy MemoryGraph to this agent.

        .. deprecated:: 2.12.7
           The agent already has :class:`adk.graph_memory.GraphMemory` wired
           as ``self._graph`` during ``__init__``.  This method is kept only
           for callers that pass a pre-existing graph object; internally it
           stores the reference and registers tools but new code should use
           the built-in ``self._graph`` directly.

        Usage::

            # Preferred (no call needed — already wired):
            agent = AitherAgent("atlas")
            await agent.graph_remember("AitherOS", "uses", "SQLite")

            # Legacy (still works):
            from adk.graph_memory import GraphMemory
            g = GraphMemory(agent_name="custom-db")
            agent.set_memory_graph(g)
        """
        self._memory_graph = memory_graph
        try:
            from adk.builtin_tools import _register_memory_graph_tools
            _register_memory_graph_tools(self, memory_graph)
        except Exception:
            pass

    async def graph_remember(self, subject: str, relation: str, object_: str):
        """Store a knowledge triple in the agent's graph memory."""
        if not self._graph:
            return
        await self._graph.remember(subject, relation, object_)

    async def graph_query(self, question: str, limit: int = 5) -> list:
        """Query the agent's graph memory. Returns list of GraphNode."""
        if not self._graph:
            return []
        return await self._graph.query(question, limit=limit)

    async def graph_stats(self) -> dict:
        """Get graph memory statistics."""
        if not self._graph:
            return {"enabled": False}
        stats = await self._graph.get_stats()
        stats["enabled"] = True
        return stats

    async def swarm(
        self,
        problem: str,
        mode: str = "forge",
        effort: int = 8,
        max_seconds: int = 300,
    ) -> dict:
        """Dispatch problem to the AitherOS swarm coding engine.

        Requires AitherOS Genesis service running.

        Args:
            problem: Task description
            mode: "llm", "forge" (with tools), or "plan_only"
            effort: Effort level 1-10
            max_seconds: Maximum execution time

        Returns:
            Dict with status, plan, code, tests, artifacts
        """
        # GATED: swarm-coding dispatch is a paid-tier capability (it drives the
        # Genesis multi-agent engine). Free agents get a clear upgrade prompt.
        if self._license is not None and not self._license.can_use_swarm():
            return {
                "status": "failed",
                "error": (
                    "Swarm coding requires a Professional tier. Upgrade at "
                    "api.aitherium.com/portal/marketplace/packs"
                ),
            }

        import httpx

        genesis_url = os.environ.get("AITHER_GENESIS_URL", "http://localhost:8001")
        try:
            async with httpx.AsyncClient(timeout=max_seconds + 10) as client:
                resp = await client.post(
                    f"{genesis_url}/swarm/code/sync",
                    json={
                        "problem": problem,
                        "mode": mode,
                        "effort": effort,
                        "timeout_seconds": max_seconds,
                    },
                )
                if resp.status_code == 200:
                    return resp.json()
                return {"status": "failed", "error": f"HTTP {resp.status_code}: {resp.text[:200]}"}
        except httpx.TimeoutException:
            return {"status": "failed", "error": f"Swarm timed out after {max_seconds}s"}
        except Exception as e:
            return {"status": "failed", "error": str(e)}

    async def code_search(self, query: str, max_results: int = 10) -> list[dict]:
        """Search codebase via Repowise (semantic) with ripgrep fallback.

        Args:
            query: Natural language or keyword query
            max_results: Maximum results

        Returns:
            List of {file, symbol, snippet, score} dicts
        """
        from .builtin_tools import repowise_search
        raw = repowise_search(query, max_results=max_results)
        try:
            data = json.loads(raw)
            return data.get("results", [])
        except Exception:
            return [{"file": "", "snippet": raw[:500], "score": 0}]

    async def solve_with_fusion(
        self,
        goal: str,
        *,
        work_dir: str = ".",
        preset: str | None = None,
        **overrides: Any,
    ):
        """Delegate goal-solving through ``FusionCenter`` + ``HostWorkspaceTarget``."""
        from adk.fusion import FusionCenter, FusionTeamConfig, HostWorkspaceTarget

        chosen_preset = preset or self.fusion_preset or "balanced"
        cfg = FusionTeamConfig.from_preset(chosen_preset, **overrides)
        center = FusionCenter(cfg)
        target = HostWorkspaceTarget(work_dir)
        return await center.run(goal, target)

    async def report_bug(self, description: str, include_logs: bool = True) -> dict:
        """Report a bug programmatically."""
        from adk.bugreport import submit_bug_report
        return await submit_bug_report(
            description=description,
            agent_name=self.name,
            llm_backend=self.llm.provider_name,
            include_logs=include_logs,
        )


def _fire_pulse_loop_break(agent: str, tool: str, total_calls: int):
    """Fire-and-forget Pulse pain signal for loop guard circuit break."""
    async def _send():
        try:
            from adk.pulse import get_pulse
            pulse = get_pulse()
            await pulse.send_loop_break(
                agent=agent, tool=tool,
                total_calls=total_calls,
                request_id=get_trace_id(),
            )
        except Exception:
            pass
    try:
        asyncio.ensure_future(_send())
    except RuntimeError:
        pass  # No event loop — skip
