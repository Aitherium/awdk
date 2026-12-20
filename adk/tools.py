"""Tool system — @tool decorator and ToolRegistry for agent function calling."""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from adk.auth import AuthContext

logger = logging.getLogger("adk.tools")

#: Name tokens that mark a tool as a pure read (see ToolRegistry.parallel_safe).
_READ_VERBS = frozenset({
    "read", "get", "list", "ls", "search", "find", "query", "recall", "fetch",
    "grep", "glob", "status", "health", "stat", "stats", "peek", "describe",
    "lookup", "inspect", "head", "tail", "view", "show", "browse", "explain",
    "summarize", "diff", "log", "info", "check", "probe", "web", "count",
})
#: Name tokens that mark a tool as mutating; they win over a read token
#: ("get_or_create" stays serial).
_WRITE_VERBS = frozenset({
    "write", "edit", "create", "update", "delete", "remove", "rm", "move", "mv",
    "rename", "set", "put", "post", "patch", "append", "insert", "replace",
    "run", "exec", "execute", "shell", "bash", "send", "commit", "push",
    "merge", "kill", "stop", "start", "restart", "deploy", "install", "spawn",
    "apply", "save", "store", "remember", "forget", "load", "acquire",
    "release", "cancel", "approve", "publish", "upload", "mint", "rotate",
})
_READ_ACTION_CLASSES = frozenset({"read", "query", "search", "observe"})

#: A tool whose backend REFUSES the connection is dead for this process for a while.
#: Measured 2026-10-29 on the daemon host: workspace_health was called ten times in one
#: "what time is it" turn (a new `days` each time, so the per-turn loop guard never
#: tripped), every call "[WinError 10061] ... actively refused it". After
#: _REFUSED_TRIP refusals in a row the tool leaves the menu for _REFUSED_COOLDOWN_S and
#: a call that still arrives answers at once instead of waiting on the connect.
_REFUSED_RE = re.compile(
    r"WinError 10061|actively refused|Connection refused|ConnectError|Errno 111", re.I)
_REFUSED_TRIP = 2
_REFUSED_COOLDOWN_S = 600.0
_refused: dict[str, list[float]] = {}  # name -> [consecutive refusals, open_until]


def _backend_down(name: str) -> bool:
    st = _refused.get(name)
    return bool(st) and st[1] > time.monotonic()


def _note_result(name: str, text: str) -> None:
    if text.lstrip().startswith('{"error"') and _REFUSED_RE.search(text[:600]):
        st = _refused.setdefault(name, [0, 0.0])
        st[0] += 1
        if st[0] >= _REFUSED_TRIP:
            st[1] = time.monotonic() + _REFUSED_COOLDOWN_S
            logger.warning("tool %s: backend refused %d calls in a row -- off the menu "
                           "for %ds", name, int(st[0]), int(_REFUSED_COOLDOWN_S))
    else:
        _refused.pop(name, None)


@dataclass
class ToolDef:
    """A registered tool definition."""
    name: str
    description: str
    parameters: dict  # JSON Schema
    fn: Callable
    is_async: bool = False
    required_clearance: int = 0  # Minimum clearance level required to execute
    action_class: str = ""  # Action class (e.g., "write", "delete", "admin")
    intent_categories: list[str] = field(default_factory=list)  # Intent types this tool is available for (empty=all)
    expose_to_a2a: bool = False  # Opt-in: remotely invokable over A2A skills/invoke (default: local-only)
    #: Safe to run a second time with the same arguments (idempotent or a pure
    #: read). A turn resumed after a kill re-runs such a call that was in flight;
    #: any other tool is NOT re-run and the model is told its outcome is unknown
    #: (adk.turn_journal). Default: not safe.
    repeat_safe: bool = False


class ToolRegistry:
    """Registry of tool functions that agents can call."""

    def __init__(self):
        self._tools: dict[str, ToolDef] = {}
        #: Name of the agent that owns this registry; stamped on captured rows.
        self.agent_name: str = ""

    def register(
        self,
        fn: Callable,
        name: str | None = None,
        description: str | None = None,
        required_clearance: int = 0,
        action_class: str = "",
        intent_categories: list[str] | None = None,
        expose_to_a2a: bool = False,
        repeat_safe: bool = False,
    ) -> ToolDef:
        """Register a function as a tool.

        Args:
            fn: The function to register.
            name: Tool name (defaults to function name).
            description: Tool description (defaults to docstring first line).
            required_clearance: Minimum clearance level required (default 0, no restriction).
            action_class: Action class category (e.g., "write", "delete"). Empty = no restriction.
            intent_categories: Intent types this tool is available for (default None=all intents).
            expose_to_a2a: Allow remote invocation via A2A skills/invoke (default False =
                local-only). A remote peer can only reach tools explicitly opted in here.
            repeat_safe: Declare the tool safe to run again with the same arguments
                (idempotent or read-only). See :meth:`repeat_safe`.
        """
        tool_name = name or fn.__name__
        tool_desc = description or fn.__doc__ or f"Tool: {tool_name}"
        tool_desc = tool_desc.strip().split("\n")[0]  # First line only

        params = _extract_parameters(fn)
        is_async = inspect.iscoroutinefunction(fn)

        td = ToolDef(
            name=tool_name,
            description=tool_desc,
            parameters=params,
            fn=fn,
            is_async=is_async,
            required_clearance=required_clearance,
            action_class=action_class,
            intent_categories=intent_categories or [],
            expose_to_a2a=expose_to_a2a,
            repeat_safe=repeat_safe,
        )
        self._tools[tool_name] = td
        return td

    def repeat_safe(self, name: str) -> bool:
        """Whether a call to ``name`` that was in flight when the process died may
        simply be run again.

        Only what a tool DECLARES: ``repeat_safe=True`` at registration, or a
        declared read ``action_class``. The name's verb is not consulted here
        (unlike :meth:`parallel_safe`): a wrong guess there costs ordering, a
        wrong guess here runs a side effect twice. Unknown tool: not safe.
        """
        td = self._tools.get(name)
        if td is None:
            return False
        if td.repeat_safe:
            return True
        return bool(td.action_class) and td.action_class.lower() in _READ_ACTION_CLASSES

    def unregister(self, name: str) -> bool:
        """Remove a tool. Returns whether it was there.

        Registration used to be one-way, which is fine for a capability that is
        either present or absent for a whole process. It is NOT fine for a tool
        whose legality depends on the CURRENT model — the external-thinking
        scratchpad only works while the provider's native reasoning channel can
        be switched off, and swapping models mid-session changes that answer.
        Without this, such a tool stays armed after a swap and the model emits
        on two reasoning channels at once, or the request is rejected outright.

        Deliberately narrow: it removes the tool from the registry so it stops
        being exported to the model, and does nothing else. A caller re-adds it
        with :meth:`register`.
        """
        return self._tools.pop(name, None) is not None

    def get(self, name: str) -> ToolDef | None:
        return self._tools.get(name)

    def parallel_safe(self, name: str) -> bool:
        """Whether a call to ``name`` may run concurrently with its siblings.

        Only async tools that READ: a sync tool blocks the event loop inside
        :meth:`execute`, so a gather would still run it serially, and a write
        must keep the order the model emitted it in (edit-then-read of the same
        file). Read-ness is the declared ``action_class`` when one is set,
        otherwise the tool name's leading verb; an unknown verb is serial.
        """
        td = self._tools.get(name)
        if td is None or not td.is_async:
            return False
        if td.action_class:
            return td.action_class.lower() in _READ_ACTION_CLASSES
        tokens = name.lower().replace("-", "_").replace(".", "_").split("_")
        if any(t in _WRITE_VERBS for t in tokens):
            return False
        return any(t in _READ_VERBS for t in tokens)

    def list_tools(self) -> list[ToolDef]:
        return list(self._tools.values())

    def to_openai_format(self, tools: list["ToolDef"] | None = None) -> list[dict]:
        """Export tools in OpenAI function-calling format.

        tools: optional subset to export (e.g. an intent-filtered list). When
        None, exports the full registry (backward-compatible).
        """
        items = sorted(
            (tools if tools is not None else self._tools.values()),
            key=lambda td: td.name,
        )
        result = []
        for td in items:
            if _backend_down(td.name):
                continue
            result.append({
                "type": "function",
                "function": {
                    "name": td.name,
                    "description": td.description,
                    "parameters": td.parameters,
                },
            })
        return result

    async def execute(self, name: str, arguments: dict, auth: AuthContext | None = None) -> str:
        """Execute a tool by name with given arguments. Returns result as string.

        Args:
            name: Tool name.
            arguments: Arguments dict for the tool.
            auth: Optional AuthContext for authorization. If provided and the principal
                 is not authorized, returns a forbidden error without executing the tool.
                 If None (default), all tools execute normally (backward compatible).

        Returns:
            JSON string with tool result or error dict.

        Every call -- refused, failed or successful -- is appended as one redacted
        row by :mod:`adk.tool_capture` (off with ``AITHER_TOOL_CAPTURE=0``; private
        mode writes nothing). The capture never raises into this path.
        """
        t0 = time.perf_counter()
        text, error_kind = await self._execute(name, arguments, auth)
        if not error_kind and text.lstrip().startswith('{"error"'):
            error_kind = "error_envelope"
        _capture(getattr(self, "agent_name", ""), name, arguments, text, error_kind,
                 (time.perf_counter() - t0) * 1000.0)
        return text

    async def _execute(self, name: str, arguments: dict,
                       auth: AuthContext | None) -> tuple[str, str]:
        """The tool call itself. Returns ``(result text, error kind or "")``."""
        td = self._tools.get(name)
        if not td:
            return json.dumps({"error": f"Unknown tool: {name}"}), "unknown_tool"
        if _backend_down(name):
            return json.dumps({
                "error": f"{name} is unavailable: its backend refused the last calls. "
                         "Do not retry it; answer from what you already have."}), "backend_down"

        # Authorization check: if auth is provided, enforce it
        if auth is not None:
            if not auth.can(
                name,
                required_clearance=td.required_clearance,
                action_class=td.action_class,
            ):
                logger.warning(
                    f"Forbidden tool call: {name} by {auth.principal.subject_id} "
                    f"(clearance={auth.principal.clearance}, "
                    f"required={td.required_clearance}, "
                    f"verified={auth.principal.verified})"
                )
                return json.dumps({
                    "error": "forbidden",
                    "tool": name,
                    "reason": "principal not authorized",
                }), "forbidden"

        # Deterministic Tool-Arg Schema Guard: catch missing/empty required args
        # BEFORE execution and return a crisp 1-line schema correction without
        # polluting context with Python TypeError stack traces.
        arguments, schema_err = validate_tool_arguments(td, arguments)
        if schema_err is not None:
            _note_result(name, schema_err)
            return schema_err, "schema_error"

        try:
            # Coerce LLM-supplied args toward each parameter's annotated type. Models
            # routinely pass a scalar wrapped in a list/str (e.g. limit=["5"]) which
            # would otherwise crash the tool (int() of a list). Conservative: only
            # touches int/float/bool/str params.
            if isinstance(arguments, dict):
                arguments = _coerce_arguments(td.fn, arguments)
            if td.is_async:
                result = await td.fn(**arguments)
            else:
                result = td.fn(**arguments)

            text = result if isinstance(result, str) else json.dumps(result, default=str)
            _note_result(name, text)
            return _compact_result(name, arguments, text), ""
        except Exception as e:
            logger.error(f"Tool {name} failed: {e}")
            text = json.dumps({"error": str(e)})
            _note_result(name, text)
            return text, type(e).__name__


_NON_EMPTY_STR_PARAMS: frozenset[str] = frozenset({
    "path", "file", "file_path", "old", "old_text", "old_str",
    "symbol", "pattern", "command", "cmd", "query",
})


def validate_tool_arguments(td: ToolDef, arguments: Any) -> tuple[dict, str | None]:
    """Deterministic pre-execution schema guard for LLM tool calls.

    Returns ``(normalized_args_dict, None)`` when valid, or ``({}, crisp_1_line_error)``
    when required arguments are missing, null, or empty (e.g. ``file_edit`` missing
    ``path``/``old``/``new``, ``code_graph_query`` missing ``symbol``).
    """
    params = td.parameters if isinstance(td.parameters, dict) else {}
    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    required = list(params.get("required") or [])

    def _sig() -> str:
        parts = []
        for pname, pspec in props.items():
            ptype = pspec.get("type", "any") if isinstance(pspec, dict) else "any"
            req_mark = "" if pname in required else "?"
            parts.append(f"{pname}{req_mark}: {ptype}")
        return f"{td.name}({', '.join(parts)})"

    if arguments is None:
        args_dict: dict = {}
    elif isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
            if not isinstance(parsed, dict):
                return {}, f"SCHEMA_ERROR {td.name}: arguments must be a JSON object. Expected: {_sig()}"
            args_dict = parsed
        except Exception:  # noqa: BLE001
            return {}, f"SCHEMA_ERROR {td.name}: malformed JSON arguments. Expected: {_sig()}"
    elif isinstance(arguments, dict):
        args_dict = dict(arguments)
    else:
        return {}, f"SCHEMA_ERROR {td.name}: arguments must be an object, got {type(arguments).__name__}. Expected: {_sig()}"

    # Remap unambiguous LLM parameter aliases (e.g. Claude/OpenAI-style file_path/old_string/
    # new_string -> path/old/new) when the target parameter is declared and currently missing
    # and the alias itself is not a distinct parameter of this tool.
    _ALIAS_GROUPS: dict[str, tuple[str, ...]] = {
        "path": ("file_path", "filepath", "filename", "file"),
        "file_path": ("path", "filepath", "filename"),
        "old": ("old_string", "old_str", "old_text", "search", "find"),
        "new": ("new_string", "new_str", "new_text", "replace", "replacement"),
        "command": ("cmd",),
        "cmd": ("command",),
    }
    for target, aliases in _ALIAS_GROUPS.items():
        if target in props and (target not in args_dict or args_dict[target] is None):
            for alias in aliases:
                if alias not in props and alias in args_dict and args_dict[alias] is not None:
                    args_dict[target] = args_dict.pop(alias)
                    break

    missing: list[str] = []
    empty_req: list[str] = []
    for req in required:
        if req not in args_dict or args_dict[req] is None:
            missing.append(req)
        elif req in _NON_EMPTY_STR_PARAMS and isinstance(args_dict[req], str) and not args_dict[req].strip():
            empty_req.append(req)

    if missing:
        return {}, f"SCHEMA_ERROR {td.name}: missing required arg(s) ({', '.join(missing)}). Expected: {_sig()}"
    if empty_req:
        return {}, f"SCHEMA_ERROR {td.name}: required arg(s) cannot be empty ({', '.join(empty_req)}). Expected: {_sig()}"

    # Strip unknown keys when the function does not accept **kwargs so a stray LLM field
    # doesn't blow up a valid call.
    try:
        sig = inspect.signature(td.fn)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if not has_var_kw:
            allowed = set(sig.parameters.keys())
            unknown = [k for k in args_dict if k not in allowed]
            for k in unknown:
                args_dict.pop(k, None)
    except (TypeError, ValueError):
        pass

    return args_dict, None


def _capture(agent: str, name: str, arguments: Any, text: str, error_kind: str,
             latency_ms: float) -> None:
    """Hand one call to :mod:`adk.tool_capture`; nothing here may raise."""
    try:
        from adk import tool_capture
        tool_capture.record_tool_call(
            tool=name, args=arguments, result=text, ok=not error_kind,
            error_kind=error_kind, latency_ms=latency_ms, agent=agent)
    except Exception as exc:  # noqa: BLE001 -- capture must never break a tool call
        logger.debug("tool capture skipped for %s: %s", name, type(exc).__name__)


#: Compaction at the ONE point every tool result passes on its way into the
#: conversation (native tool loop, ReAct loop, streaming -- all call execute()).
#: This is append-time compaction: the result is shrunk BEFORE it becomes a
#: message, so nothing above it in the history changes and no prompt-cache
#: prefix is invalidated. Off with AITHER_COMPACT_TOOL_RESULTS=0; threshold
#: AITHER_COMPACT_MIN_LINES (default 60). Every failure path returns the
#: original text -- the door being away must never eat a tool result.
_COMPACT_ENV = "AITHER_COMPACT_TOOL_RESULTS"


def _compact_result(name: str, arguments: Any, text: str) -> str:
    if os.environ.get(_COMPACT_ENV, "1").strip().lower() in ("0", "false", "no", "off"):
        return text
    try:
        from adk.shell.mods.compact_tool_output import MIN_LINES, on_tool_result
    except Exception:  # noqa: BLE001 -- the mod is optional
        return text
    if not text or text.count("\n") + 1 < MIN_LINES:
        return text
    hint = name
    if isinstance(arguments, dict):
        for key in ("command", "cmd", "script", "args"):
            v = arguments.get(key)
            if isinstance(v, str) and v.strip():
                hint = f"{name} {v}"
                break
    try:
        return on_tool_result(hint, text) or text
    except Exception as exc:  # noqa: BLE001 -- never raise into the tool stream
        logger.debug(f"compact left {name} result alone: {exc}")
        return text


# Module-level registry for the @tool decorator
_global_registry = ToolRegistry()


def tool(
    fn: Callable | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    intent_categories: list[str] | None = None,
    repeat_safe: bool = False,
):
    """Decorator to register a function as an agent tool.

    Usage:
        @tool
        def search_web(query: str) -> str:
            '''Search the web for information.'''
            ...

        @tool(name="calculator", description="Evaluate math expressions")
        def calc(expression: str) -> str:
            ...

        @tool(intent_categories=["code", "analysis"])
        def file_read(path: str) -> str:
            '''Read a file.'''
            ...
    """
    def decorator(f: Callable) -> Callable:
        td = _global_registry.register(
            f,
            name=name,
            description=description,
            intent_categories=intent_categories,
            repeat_safe=repeat_safe,
        )
        f._tool_def = td
        f.name = td.name
        f.description = td.description
        return f

    if fn is not None:
        return decorator(fn)
    return decorator


def get_global_registry() -> ToolRegistry:
    """Get the global tool registry (populated by @tool decorator)."""
    return _global_registry


# ─────────────────────────────────────────────────────────────────────────────
# Native FunctionTool / ToolContext
# Standalone replacements for google.adk.tools.{FunctionTool, ToolContext} so the
# kit never *requires* google-adk. Platform modules import these via a guarded
# fallback (google's classes when google-adk is installed, these otherwise).
# ─────────────────────────────────────────────────────────────────────────────


class FunctionTool:
    """Wrap a plain function as a tool object (mirrors the minimal surface of
    ``google.adk.tools.FunctionTool``: ``.func``, ``.name``, callable)."""

    def __init__(self, func: Callable):
        self.func = func
        self.name = getattr(func, "name", None) or getattr(func, "__name__", "tool")
        self.__name__ = self.name
        doc = getattr(func, "__doc__", "") or ""
        self.description = doc.strip().split("\n")[0] if doc else f"Tool: {self.name}"
        self.is_long_running = False

    def __call__(self, *args, **kwargs):
        return self.func(*args, **kwargs)

    def __repr__(self) -> str:  # pragma: no cover
        return f"FunctionTool({self.name})"


class ToolContext:
    """Minimal stand-in for ``google.adk.tools.ToolContext``.

    google-adk passes a rich per-call context (state + artifact service) to
    tools. Standalone, tools that accept ``tool_context`` still import and run;
    artifact persistence is a no-op unless a real context is supplied.
    """

    def __init__(self, state: dict | None = None, **_kw):
        self.state: dict = state if state is not None else {}

    async def save_artifact(self, *_args, **_kwargs):  # pragma: no cover
        return None

    async def load_artifact(self, *_args, **_kwargs):  # pragma: no cover
        return None


#: Conservative synonym table for tool parameters when an LLM passes a standard
#: alias from another coding harness (e.g. ``file_path`` instead of ``path`` or
#: ``old_string`` instead of ``old``). Only applied when the canonical parameter
#: exists on the target function, is missing from the supplied arguments, and
#: the alias is not itself a declared parameter of the function.
_PARAM_ALIASES: dict[str, tuple[str, ...]] = {
    "path": ("file_path", "filepath", "filename", "file", "target_path"),
    "old": ("old_string", "old_text", "old_str", "search", "find"),
    "new": ("new_string", "new_text", "new_str", "replace", "replacement"),
    "content": ("text", "body", "contents", "file_content"),
    "command": ("cmd", "shell_command", "bash_command"),
    "pattern": ("query", "regex", "search_pattern"),
    "start_line": ("offset", "from_line", "line_start"),
    "end_line": ("to_line", "line_end"),
}


def _coerce_arguments(fn: Callable, arguments: dict) -> dict:
    """Coerce LLM-supplied args toward each parameter's annotated type.

    LLMs frequently pass an int as a list or string (``limit=["5"]``,
    ``angles="3 angles"``) or pass a standard cross-harness alias
    (``file_path`` for ``path``, ``old_string`` for ``old``); calling the tool
    then raises ``TypeError`` mid-loop. This conservatively resolves missing
    canonical params from unambiguous aliases and coerces int/float/bool/str
    params, leaving everything else untouched. Never raises — returns the args
    as-is on any problem.
    """
    try:
        # Same postponed-annotations issue as _extract_parameters: modules with
        # `from __future__ import annotations` store hints as strings, so a raw
        # `__annotations__` lookup never matches _coerce_value's real type-object
        # checks and this coercion silently no-ops for every builtin tool.
        import typing
        try:
            hints = typing.get_type_hints(fn) or {}
        except Exception:
            hints = getattr(fn, "__annotations__", {}) or {}
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return arguments
    out = dict(arguments)
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    for canonical, aliases in _PARAM_ALIASES.items():
        if canonical in params and canonical not in out:
            for alias in aliases:
                if alias in out and alias not in params:
                    out[canonical] = out.pop(alias) if not has_var_kw else out[alias]
                    break
    for pname, value in list(out.items()):
        if pname in params:
            out[pname] = _coerce_value(value, hints.get(pname))
    return out


def _coerce_value(value, hint):
    """Best-effort coerce a single value toward an int/float/bool/str hint."""
    if hint not in (int, float, bool, str) or value is None:
        return value
    if isinstance(value, hint) and not (hint is int and isinstance(value, bool)):
        return value
    # Models often wrap a scalar in a list/tuple, e.g. limit=["5"] or angles=["a","b"].
    if isinstance(value, (list, tuple, set)):
        seq = list(value)
        if hint in (int, float):
            value = seq[0] if len(seq) == 1 else len(seq)  # one→that number; many→count
        else:
            value = seq[0] if len(seq) == 1 else " ".join(map(str, seq))
    try:
        if hint is str:
            return str(value)
        if hint is bool:
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "y", "on")
            return bool(value)
        if hint is int:
            if isinstance(value, str):
                import re as _re
                m = _re.search(r"-?\d+", value)
                return int(m.group()) if m else value
            return int(value)
        if hint is float:
            return float(value)
    except (TypeError, ValueError):
        return value
    return value


def _extract_parameters(fn: Callable) -> dict:
    """Extract JSON Schema parameters from function signature and type hints."""
    sig = inspect.signature(fn)
    # `get_type_hints` (not raw `__annotations__`) is required: modules using
    # `from __future__ import annotations` (e.g. builtin_tools.py) store hints
    # as unevaluated strings ("int", not the int type), so a raw dict lookup
    # against _type_to_schema's type-object keys always misses and silently
    # degrades every non-str param to {"type": "string"} — verified live: this
    # broke file_read's start_line/end_line (declared `int`), causing the model
    # to pass "0"/"1" strings straight into `start_line - 1` and crash with
    # "unsupported operand type(s) for -: 'str' and 'int'" on every call that
    # used them.
    import typing
    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        hints = getattr(fn, "__annotations__", {})

    properties: dict[str, Any] = {}
    required: list[str] = []

    for param_name, param in sig.parameters.items():
        if param_name in ("self", "cls"):
            continue
        # *args / **kwargs are not parameters a caller names. Measured 2026-09-21
        # on SWE-bench-Live: a wrapper `translated(*a, **kw)` advertised `a` and
        # `kw`, and the builtin file tools' `**_ignored` advertised `_ignored`;
        # the model passed exactly what it was shown and every call died in a
        # TypeError. The schema is the only thing the model ever sees.
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue

        hint = hints.get(param_name, str)
        prop = _type_to_schema(hint)
        prop_desc = ""

        # Try to extract from docstring
        doc = fn.__doc__ or ""
        for line in doc.split("\n"):
            stripped = line.strip()
            if stripped.startswith(f"{param_name}:") or stripped.startswith(f"{param_name} "):
                prop_desc = stripped.split(":", 1)[-1].strip() if ":" in stripped else ""
                break

        if prop_desc:
            prop["description"] = prop_desc

        properties[param_name] = prop

        if param.default is inspect.Parameter.empty:
            required.append(param_name)

    schema: dict = {
        "type": "object",
        "properties": properties,
    }
    if required:
        schema["required"] = required
    return schema


def _type_to_schema(hint) -> dict:
    """Convert a Python type hint to a JSON Schema type."""
    type_map = {
        str: {"type": "string"},
        int: {"type": "integer"},
        float: {"type": "number"},
        bool: {"type": "boolean"},
    }
    if hint in type_map:
        return dict(type_map[hint])

    origin = getattr(hint, "__origin__", None)
    if origin is list:
        args = getattr(hint, "__args__", (str,))
        return {"type": "array", "items": _type_to_schema(args[0] if args else str)}
    if origin is dict:
        return {"type": "object"}

    return {"type": "string"}
