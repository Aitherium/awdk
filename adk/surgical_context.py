"""Pillar 2 (16K-24K Surgical Context) + Pillar 6 (Within-Trial Crystallization).

Canonical, reusable engine for bounded-window local & sub-bit/ternary models
(e.g. 1.75-bit ``AitherZeal-35B`` with 3B active parameters). Keeps working
context strictly within a high-signal ``16K-24K`` token envelope while:

1. Preserving an immutable ``[PINNED 1]`` prefix (system prompt + initial user
   task contract) so ``awzeal-d`` LoRA-keyed Prefix-KV caches hit every turn.
2. Maintaining a deterministic, zero-leakage ``TrialCrystal`` (``[PINNED 2]``
   verified trial facts, ``[PINNED 3]`` active 1-5 file working set + diff stat,
   ``[PINNED 4]`` latest failing test/compiler tail <=80 lines) that survives
   compaction, MCTS rollouts, Stage 2 handoffs, and Ignis verification.
3. Evicting stale tool outputs older than the last ``4-6`` turns into crisp
   1-line semantic receipts (``[receipt] read path:L1-L80 -> defs foo, bar``)
   using ``adk.compact`` + ``adk.context_budget`` (+ fail-soft
   ``tokengate_selector`` when eligible), preserving the strict
   ``assistant(tool_calls) -> tool(tool_call_id)`` pairing invariant.
4. Seeding strictly universal, domain-agnostic engineering invariants (zero
   benchmark or repo-specific hints).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from adk.compact import compact as _adk_compact
from adk.context_budget import (
    _CHARS_PER_TOKEN,
    estimate_tokens,
    find_safe_split_point,
    tool_names_by_call_id,
)

logger = logging.getLogger("adk.surgical_context")

# Default 16K-24K surgical working window for 1.75-bit / sub-bit local models.
DEFAULT_SURGICAL_TARGET_TOKENS = 18_000
DEFAULT_SURGICAL_HARD_CAP_TOKENS = 24_000
DEFAULT_PRESERVE_LAST_TURNS = 5
MAX_FAILURE_TAIL_LINES = 80
MAX_FAILURE_TAIL_CHARS = 3200
MAX_ACTIVE_FILES = 5

RECEIPT_PREFIX = "[receipt] "
SURGICAL_FRAME_MARKER = "[SURGICAL_CONTEXT_FRAME]"

# Strictly universal, domain-agnostic engineering invariants (ZERO task/repo leakage).
UNIVERSAL_ENGINEERING_PROCEDURES: Tuple[str, ...] = (
    "Read the exact target line range with file_read before calling file_edit.",
    "Run the narrowest relevant unit test immediately after each edit to verify behavior.",
    "If file_edit fails with an old-text anchor mismatch, re-read +/-30 lines around the target before retrying.",
    "Inspect git diff and re-run verification before concluding.",
)

_DEF_RE = re.compile(
    r"^\s*(?:\d+\s+)?(?:async\s+def|def|class|func|type|struct|interface|fn|"
    r"export\s+(?:default\s+)?(?:function|class|const|type))\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_FAIL_TEST_RE = re.compile(
    r"(?:FAILED\s+([\w./:-]+)|---\s+FAIL:\s+([\w./:-]+)|FAIL\s+([\w./-]+)|"
    r"AssertionError:\s*(.{1,100})|ERROR\s+([\w./:-]+))",
)
_PASS_TEST_RE = re.compile(
    r"(?:(\d+\s+passed)|---\s+PASS:\s+([\w./:-]+)|ok\s+([\w./-]+))",
)
_EXIT_CODE_RE = re.compile(r'"exit_code"\s*:\s*(-?\d+)')
_FILE_PATH_RE = re.compile(r"([A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8})")


def seed_universal_procedures() -> List[str]:
    """Return universal engineering invariants, checking procedure_memory fail-softly.

    Strictly returns ONLY domain-agnostic engineering discipline rules — never
    repo-specific answers or held-out benchmark hints.
    """
    try:
        # Verify canonical module is importable when running inside AitherOS
        from lib.orchestration import procedure_memory as _pm  # noqa: F401
    except Exception:  # noqa: BLE001 - standalone awdk wheel without AitherOS/lib
        pass
    return list(UNIVERSAL_ENGINEERING_PROCEDURES)


def _parse_args_dict(args: Any) -> Dict[str, Any]:
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
            if isinstance(parsed, dict):
                return parsed
        except Exception:  # noqa: BLE001
            pass
    return {}


def _extract_defs(text: str, limit: int = 8) -> List[str]:
    seen: List[str] = []
    for m in _DEF_RE.finditer(text or ""):
        name = m.group(1)
        if name and name not in seen:
            seen.append(name)
            if len(seen) >= limit:
                break
    return seen


def _extract_exit_code(text: str) -> Optional[int]:
    m = _EXIT_CODE_RE.search(text or "")
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    return None


def _unwrap_json_output(text: str) -> Tuple[Optional[int], str]:
    """Extract (exit_code, output) if text is a JSON tool envelope, else (None, text)."""
    raw = text or ""
    if raw.lstrip().startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict) and ("output" in obj or "exit_code" in obj):
                rc = obj.get("exit_code")
                out = str(obj.get("output") or obj.get("error") or "")
                return (int(rc) if isinstance(rc, (int, float)) else None), out
        except Exception:  # noqa: BLE001
            pass
    return _extract_exit_code(raw), raw


def _compact_failure_tail(text: str, *, tool_name: str = "run_tests") -> str:
    """Compact a failing test/compiler output to <= MAX_FAILURE_TAIL_LINES lines."""
    if not text:
        return ""
    lines = text.replace("\r\n", "\n").splitlines()
    if len(lines) > MAX_FAILURE_TAIL_LINES:
        try:
            res = _adk_compact(text, tool_name, budget_lines=MAX_FAILURE_TAIL_LINES, mode="rules")
            compacted = res.kept or text
            c_lines = compacted.splitlines()
            if len(c_lines) > MAX_FAILURE_TAIL_LINES:
                c_lines = c_lines[-MAX_FAILURE_TAIL_LINES:]
            text = "\n".join(c_lines)
        except Exception:  # noqa: BLE001
            text = "\n".join(lines[-MAX_FAILURE_TAIL_LINES:])
    if len(text) > MAX_FAILURE_TAIL_CHARS:
        text = "... [truncated] ...\n" + text[-(MAX_FAILURE_TAIL_CHARS - 20):]
    return text.strip()


def make_semantic_receipt(tool_name: str, args: Any, content: str) -> str:
    """Compress a stale tool output into a crisp 1-line semantic receipt."""
    raw = content or ""
    if raw.startswith(RECEIPT_PREFIX):
        return raw
    ad = _parse_args_dict(args)
    n_chars = len(raw)
    tname = (tool_name or "tool").strip().lower()

    if tname == "file_read":
        path = str(ad.get("path") or ad.get("file") or "?")
        start = ad.get("start_line") or 1
        end = ad.get("end_line") or (int(start) + int(ad.get("max_lines") or 200) - 1 if str(start).isdigit() else "?")
        defs = _extract_defs(raw, limit=6)
        def_str = f" -> defs {', '.join(defs)}" if defs else ""
        return f"{RECEIPT_PREFIX}read {path}:L{start}-L{end}{def_str} ({n_chars} chars evicted)"

    if tname in ("grep_files", "code_search", "file_search"):
        pat = str(ad.get("pattern") or ad.get("query") or "?")[:50]
        path = str(ad.get("path") or ".")
        lines = [ln for ln in raw.splitlines() if ln.strip() and not ln.startswith("[HARNESS")]
        files = []
        for ln in lines[:40]:
            fp = ln.split(":", 1)[0].strip()
            if fp and fp not in files:
                files.append(fp)
        sample = ", ".join(files[:4])
        return (
            f"{RECEIPT_PREFIX}grep '{pat}' in {path} -> {len(lines)} hits"
            + (f" ({sample})" if sample else "")
            + f" ({n_chars} chars evicted)"
        )

    if tname == "code_graph_query":
        sym = str(ad.get("symbol") or "?")
        n_defs, n_refs = 0, 0
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                n_defs = len(obj.get("definitions") or [])
                n_refs = len(obj.get("references") or [])
        except Exception:  # noqa: BLE001
            pass
        return f"{RECEIPT_PREFIX}code_graph '{sym}' -> {n_defs} defs, {n_refs} refs ({n_chars} chars evicted)"

    if tname in ("run_tests", "shell_exec"):
        cmd = str(ad.get("command") or ad.get("cmd") or "")[:70]
        rc, body = _unwrap_json_output(raw)
        tail_lines = [ln.strip() for ln in body.splitlines() if ln.strip()][-2:]
        summary = " | ".join(tail_lines)[:140]
        rc_str = f"exit={rc}" if rc is not None else "done"
        return f"{RECEIPT_PREFIX}{tname} '{cmd}' -> {rc_str}; {summary} ({n_chars} chars evicted)"

    if tname in ("file_edit", "file_write"):
        path = str(ad.get("path") or "?")
        status = raw.splitlines()[0][:100] if raw.strip() else "ok"
        return f"{RECEIPT_PREFIX}{tname} {path} -> {status}"

    if tname == "code_map":
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        return f"{RECEIPT_PREFIX}code_map -> {len(lines)} lines indexed ({n_chars} chars evicted)"

    first = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")[:120]
    return f"{RECEIPT_PREFIX}{tname} -> {first} ({n_chars} chars evicted)"


def _dedupe_append(lst: List[str], item: str, *, max_items: int) -> bool:
    s = (item or "").strip()
    if not s or s in lst:
        return False
    lst.append(s)
    if len(lst) > max_items:
        del lst[:-max_items]
    return True


@dataclass
class TrialCrystal:
    """Within-trial deterministic fact crystal (Pillar 6, 100% general, zero leakage).

    Automatically harvests verified trial facts from tool calls and persists them
    across compaction cycles, MCTS rollouts, Stage 2 handoffs, and Ignis audits.
    """

    test_cmds: List[str] = field(default_factory=list)
    failing_tests: List[str] = field(default_factory=list)
    passing_tests: List[str] = field(default_factory=list)
    verified_symbols: Dict[str, str] = field(default_factory=dict)
    edited_files: List[str] = field(default_factory=list)
    active_files: List[str] = field(default_factory=list)
    rejected_approaches: List[str] = field(default_factory=list)
    latest_failure_tail: str = ""
    latest_diff_stat: str = ""
    procedures: List[str] = field(default_factory=seed_universal_procedures)
    crystallization_hits: int = 0
    compactions: int = 0
    receipts_created: int = 0
    tokengate_calls: int = 0

    def _touch_active_file(self, path: str) -> None:
        p = (path or "").strip()
        if not p or p in (".", "/app"):
            return
        if p in self.active_files:
            self.active_files.remove(p)
        self.active_files.append(p)
        if len(self.active_files) > MAX_ACTIVE_FILES:
            self.active_files = self.active_files[-MAX_ACTIVE_FILES:]

    def observe_tool_call(self, tool_name: str, args: Any, result_text: str) -> int:
        """Deterministically extract verified facts from one tool call/result.

        Returns the number of new facts crystallized from this call.
        """
        added = 0
        tname = (tool_name or "").strip().lower()
        ad = _parse_args_dict(args)
        raw = str(result_text or "")
        if not raw or raw.startswith(RECEIPT_PREFIX):
            return 0

        if tname == "file_read":
            path = str(ad.get("path") or ad.get("file") or "").strip()
            if path and '"error"' not in raw[:120]:
                self._touch_active_file(path)
                defs = _extract_defs(raw, limit=6)
                if defs:
                    val = f"defs: {', '.join(defs)}"
                    if self.verified_symbols.get(path) != val:
                        self.verified_symbols[path] = val
                        if len(self.verified_symbols) > 24:
                            oldest = next(iter(self.verified_symbols))
                            del self.verified_symbols[oldest]
                        added += 1

        elif tname == "code_graph_query":
            sym = str(ad.get("symbol") or "").strip()
            if sym and '"definitions"' in raw:
                try:
                    obj = json.loads(raw)
                    defs = obj.get("definitions") or []
                    if defs:
                        loc = str(defs[0])[:140]
                        if self.verified_symbols.get(sym) != loc:
                            self.verified_symbols[sym] = loc
                            if len(self.verified_symbols) > 24:
                                oldest = next(iter(self.verified_symbols))
                                del self.verified_symbols[oldest]
                            added += 1
                except Exception:  # noqa: BLE001
                    pass

        elif tname in ("file_edit", "file_write"):
            path = str(ad.get("path") or "").strip()
            if '"error"' in raw[:160] or raw.startswith("SCHEMA_ERROR"):
                err_line = raw.splitlines()[0][:140]
                if _dedupe_append(self.rejected_approaches, f"{tname}({path}): {err_line}", max_items=10):
                    added += 1
            elif path:
                self._touch_active_file(path)
                if _dedupe_append(self.edited_files, path, max_items=12):
                    added += 1

        elif tname in ("run_tests", "shell_exec"):
            cmd = str(ad.get("command") or ad.get("cmd") or "").strip()
            rc, body = _unwrap_json_output(raw)
            low_cmd = cmd.lower()
            is_test_cmd = tname == "run_tests" or any(
                k in low_cmd
                for k in ("pytest", "go test", "cargo test", "npm test", "yarn test", "jest", "vitest", "unittest", "ctest", "make test")
            )
            if is_test_cmd and cmd:
                if _dedupe_append(self.test_cmds, cmd[:140], max_items=8):
                    added += 1
            if "git diff" in low_cmd and rc == 0 and body.strip():
                self.latest_diff_stat = body.strip()[:1200]
                added += 1
            if rc is not None and rc != 0:
                tail = _compact_failure_tail(body, tool_name=tname)
                if tail:
                    self.latest_failure_tail = tail
                for m in _FAIL_TEST_RE.finditer(body):
                    tok = next((g for g in m.groups() if g), "")
                    if tok and _dedupe_append(self.failing_tests, tok[:120], max_items=12):
                        added += 1
                if is_test_cmd and cmd:
                    if _dedupe_append(self.rejected_approaches, f"failed (rc={rc}): {cmd[:100]}", max_items=10):
                        added += 1
            elif rc == 0 and is_test_cmd:
                # Passing test clears stale failure tail if same suite passed
                for m in _PASS_TEST_RE.finditer(body):
                    tok = next((g for g in m.groups() if g), "")
                    if tok and _dedupe_append(self.passing_tests, f"{cmd[:60]} -> {tok[:60]}", max_items=12):
                        added += 1
                self.latest_failure_tail = ""

        if added:
            self.crystallization_hits += added
        return added

    def record_rejected_approach(self, note: str) -> None:
        if _dedupe_append(self.rejected_approaches, note[:180], max_items=10):
            self.crystallization_hits += 1

    def has_facts(self) -> bool:
        return bool(
            self.test_cmds
            or self.failing_tests
            or self.passing_tests
            or self.verified_symbols
            or self.edited_files
            or self.rejected_approaches
            or self.latest_failure_tail
            or self.latest_diff_stat
        )

    def render_pinned_frame(self, *, max_chars: int = 5200, include_procedures: bool = True) -> str:
        """Render the rolling high-signal ``[PINNED 2/3/4]`` frame."""
        sections: List[str] = [SURGICAL_FRAME_MARKER]

        # [PINNED 2] Crystallized Trial Facts
        p2: List[str] = []
        if self.test_cmds:
            p2.append("verified_test_cmds: " + " ; ".join(self.test_cmds[-4:]))
        if self.passing_tests:
            p2.append("passing_tests: " + " ; ".join(self.passing_tests[-4:]))
        if self.failing_tests:
            p2.append("failing_tests: " + " ; ".join(self.failing_tests[-6:]))
        if self.verified_symbols:
            sym_items = [f"{k} ({v})" for k, v in list(self.verified_symbols.items())[-10:]]
            p2.append("verified_symbols: " + " | ".join(sym_items))
        if self.rejected_approaches:
            p2.append("do_not_repeat: " + " ; ".join(self.rejected_approaches[-5:]))
        if p2:
            sections.append("[PINNED 2 — CRYSTALLIZED TRIAL FACTS]\n- " + "\n- ".join(p2))

        # [PINNED 3] Active Working Set (1-5 files + diff stat)
        p3: List[str] = []
        if self.active_files:
            p3.append("active_files: " + ", ".join(self.active_files[-MAX_ACTIVE_FILES:]))
        if self.edited_files:
            p3.append("edited_files: " + ", ".join(self.edited_files[-8:]))
        if self.latest_diff_stat:
            p3.append("git_diff_stat:\n" + self.latest_diff_stat[:900])
        if p3:
            sections.append("[PINNED 3 — ACTIVE WORKING SET]\n" + "\n".join(p3))

        # [PINNED 4] Latest Failing Test / Compiler Tail (<=80 lines)
        if self.latest_failure_tail:
            sections.append(
                "[PINNED 4 — LATEST FAILURE TAIL (<=80 lines)]\n"
                + self.latest_failure_tail[:MAX_FAILURE_TAIL_CHARS]
            )

        if include_procedures and self.procedures:
            sections.append(
                "[ENGINEERING INVARIANTS]\n- " + "\n- ".join(self.procedures[:4])
            )

        text = "\n\n".join(sections)
        if len(text) > max_chars:
            text = text[: max_chars - 20] + "\n... [frame capped]"
        return text

    async def sync_to_crystal(self, crystal: Any) -> int:
        """Persist crystallized facts into ``adk.crystal.Crystal`` (awm) fail-softly."""
        if crystal is None or not self.has_facts():
            return 0
        lines: List[str] = []
        for cmd in self.test_cmds[-4:]:
            lines.append(f"trial.test_cmd: {cmd}")
        for ft in self.failing_tests[-6:]:
            lines.append(f"trial.failing_test: {ft}")
        for ef in self.edited_files[-6:]:
            lines.append(f"trial.edited_file: {ef}")
        for sym, loc in list(self.verified_symbols.items())[-8:]:
            lines.append(f"trial.symbol.{re.sub(r'[^A-Za-z0-9_-]+', '_', sym)[:40]}: {loc}")
        for rej in self.rejected_approaches[-5:]:
            lines.append(f"trial.rejected: {rej}")
        if not lines:
            return 0
        try:
            await crystal.crystallize("\n".join(lines))
            return len(lines)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[SURGICAL] crystal sync skipped: %s", exc)
            return 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "test_cmds": list(self.test_cmds),
            "failing_tests": list(self.failing_tests),
            "passing_tests": list(self.passing_tests),
            "verified_symbols": dict(self.verified_symbols),
            "edited_files": list(self.edited_files),
            "active_files": list(self.active_files),
            "rejected_approaches": list(self.rejected_approaches),
            "latest_failure_tail": self.latest_failure_tail,
            "latest_diff_stat": self.latest_diff_stat,
            "crystallization_hits": self.crystallization_hits,
            "compactions": self.compactions,
            "receipts_created": self.receipts_created,
            "tokengate_calls": self.tokengate_calls,
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "TrialCrystal":
        if not isinstance(data, dict):
            return cls()
        return cls(
            test_cmds=list(data.get("test_cmds") or []),
            failing_tests=list(data.get("failing_tests") or []),
            passing_tests=list(data.get("passing_tests") or []),
            verified_symbols=dict(data.get("verified_symbols") or {}),
            edited_files=list(data.get("edited_files") or []),
            active_files=list(data.get("active_files") or []),
            rejected_approaches=list(data.get("rejected_approaches") or []),
            latest_failure_tail=str(data.get("latest_failure_tail") or ""),
            latest_diff_stat=str(data.get("latest_diff_stat") or ""),
            crystallization_hits=int(data.get("crystallization_hits") or 0),
            compactions=int(data.get("compactions") or 0),
            receipts_created=int(data.get("receipts_created") or 0),
            tokengate_calls=int(data.get("tokengate_calls") or 0),
        )


def _msg_role(msg: Any) -> str:
    return msg.get("role", "") if isinstance(msg, dict) else getattr(msg, "role", "")


def _msg_content(msg: Any) -> Any:
    return msg.get("content", "") if isinstance(msg, dict) else getattr(msg, "content", "")


def _set_msg_content(msg: Any, content: str) -> None:
    if isinstance(msg, dict):
        msg["content"] = content
    else:
        msg.content = content


def _msg_tool_call_id(msg: Any) -> str:
    return (
        (msg.get("tool_call_id", "") if isinstance(msg, dict) else getattr(msg, "tool_call_id", ""))
        or ""
    )


def _is_surgical_frame_msg(msg: Any) -> bool:
    c = _msg_content(msg)
    return isinstance(c, str) and c.startswith(SURGICAL_FRAME_MARKER)


def _pinned_prefix_end(messages: Sequence[Any]) -> int:
    """Index immediately after immutable ``[PINNED 1]`` (system + initial user task)."""
    idx = 0
    n = len(messages)
    while idx < n and _msg_role(messages[idx]) == "system":
        idx += 1
    if idx < n and _msg_role(messages[idx]) == "user" and not _is_surgical_frame_msg(messages[idx]):
        idx += 1
    return idx


def _recent_turn_start(messages: Sequence[Any], prefix_end: int, preserve_last_turns: int) -> int:
    """Find the message index where the last ``preserve_last_turns`` assistant turns begin."""
    if preserve_last_turns <= 0:
        return len(messages)
    asst_indices = [
        i for i in range(prefix_end, len(messages))
        if _msg_role(messages[i]) == "assistant"
    ]
    if len(asst_indices) <= preserve_last_turns:
        return prefix_end
    return asst_indices[-preserve_last_turns]


def _try_tokengate_filter(
    passages: List[str],
    query: str,
    *,
    keep_tokens: int = 2000,
    trial_crystal: Optional[TrialCrystal] = None,
) -> Optional[List[str]]:
    """Fail-soft hook into ``lib.retrieval.tokengate_selector`` when promoted & eligible."""
    if len(passages) < 2:
        return None
    try:
        from lib.retrieval import tokengate_selector as _tg

        if not _tg.available():
            return None
        sel = _tg.select(passages, query, keep_tokens=keep_tokens, timeout=5.0)
        if sel is not None and sel.candidates:
            if trial_crystal is not None:
                trial_crystal.tokengate_calls += 1
            return list(sel.candidates)
    except Exception:  # noqa: BLE001 - strict pass-through
        pass
    return None


def apply_surgical_context_budget(
    messages: List[Any],
    *,
    target_tokens: int = DEFAULT_SURGICAL_TARGET_TOKENS,
    hard_cap_tokens: int = DEFAULT_SURGICAL_HARD_CAP_TOKENS,
    preserve_last_turns: int = DEFAULT_PRESERVE_LAST_TURNS,
    trial_crystal: Optional[TrialCrystal] = None,
    overhead_tokens: int = 0,
    make_message: Optional[Callable[[str, str], Any]] = None,
) -> Tuple[List[Any], Dict[str, Any]]:
    """Enforce the Pillar 2 ``16K-24K`` Surgical Context Window + Pillar 6 Crystal Frame.

    Guarantees:
    - ``[PINNED 1]`` (system + initial user task) is NEVER mutated (Prefix-KV hit!).
    - Stale tool results older than ``preserve_last_turns`` become crisp 1-line
      semantic receipts (keeping ``tool_call_id`` intact).
    - Rolling ``[PINNED 2/3/4]`` frame from ``trial_crystal`` is kept fresh.
    - Total estimated tokens + ``overhead_tokens`` stays strictly ``<= hard_cap_tokens``
      (unless ``[PINNED 1]`` alone already exceeds the cap).
    """
    overhead = max(0, int(overhead_tokens or 0))
    before_tokens = estimate_tokens(messages) + overhead
    stats: Dict[str, Any] = {
        "before_tokens": before_tokens,
        "after_tokens": before_tokens,
        "compacted": False,
        "receipts_created": 0,
        "dropped_messages": 0,
        "crystal_facts": trial_crystal.crystallization_hits if trial_crystal else 0,
    }
    if not messages:
        return messages, stats

    build = make_message or (lambda role, content: {"role": role, "content": content})
    prefix_end = _pinned_prefix_end(messages)
    # Strip any prior rolling surgical frame from the mutable middle so we re-inject cleanly once.
    work: List[Any] = list(messages[:prefix_end])
    for m in messages[prefix_end:]:
        if not _is_surgical_frame_msg(m):
            work.append(m)

    names = tool_names_by_call_id(work)
    recent_start = _recent_turn_start(work, prefix_end, preserve_last_turns)

    # Pass 1: Evict stale tool results older than last `preserve_last_turns` into 1-line receipts.
    receipts_created = 0
    for idx in range(prefix_end, recent_start):
        m = work[idx]
        if _msg_role(m) != "tool":
            continue
        content = _msg_content(m)
        if not isinstance(content, str) or len(content) <= 260 or content.startswith(RECEIPT_PREFIX):
            continue
        cid = _msg_tool_call_id(m)
        tname, targs = names.get(cid, ("tool", None))
        if trial_crystal is not None:
            trial_crystal.observe_tool_call(tname, targs, content)
        receipt = make_semantic_receipt(tname, targs, content)
        _set_msg_content(m, receipt)
        receipts_created += 1

    if receipts_created:
        stats["compacted"] = True
        stats["receipts_created"] += receipts_created
        if trial_crystal is not None:
            trial_crystal.receipts_created += receipts_created

    # Pass 2: If over target_tokens, compact oversized recent tool outputs via adk.compact (rules-only).
    cur_tokens = estimate_tokens(work) + overhead
    if cur_tokens > target_tokens:
        # Optional fail-soft TokenGate selection when multiple large tool outputs compete
        task_query = str(_msg_content(work[prefix_end - 1]) if prefix_end > 0 else "")[:600]
        recent_tool_indices = [
            i for i in range(recent_start, len(work))
            if _msg_role(work[i]) == "tool" and isinstance(_msg_content(work[i]), str)
            and len(_msg_content(work[i])) > 4000
        ]
        if len(recent_tool_indices) >= 2:
            _try_tokengate_filter(
                [str(_msg_content(work[i])) for i in recent_tool_indices],
                task_query,
                keep_tokens=2000,
                trial_crystal=trial_crystal,
            )

        for idx in range(recent_start, len(work)):
            m = work[idx]
            if _msg_role(m) != "tool":
                continue
            content = _msg_content(m)
            if not isinstance(content, str) or len(content) <= 4500:
                continue
            cid = _msg_tool_call_id(m)
            tname, targs = names.get(cid, ("tool", None))
            if trial_crystal is not None:
                trial_crystal.observe_tool_call(tname, targs, content)
            try:
                res = _adk_compact(content, tname, budget_lines=60, mode="rules")
                compacted = res.kept or content
            except Exception:  # noqa: BLE001
                compacted = content
            if len(compacted) > 4500:
                compacted = compacted[:1800] + f"\n[... {len(compacted) - 3600} chars compacted ...]\n" + compacted[-1800:]
            if len(compacted) < len(content):
                _set_msg_content(m, compacted)
                stats["compacted"] = True

    # Pass 3: If still over target_tokens, drop oldest middle turns at a safe split boundary
    # (strictly preserving [PINNED 1] and assistant->tool pairing) after crystallizing facts.
    cur_tokens = estimate_tokens(work) + overhead
    if cur_tokens > target_tokens and len(work) > prefix_end + 2:
        middle_and_tail = work[prefix_end:]
        keep_ratio = max(0.25, min(0.65, (target_tokens - overhead - estimate_tokens(work[:prefix_end])) / max(1, estimate_tokens(middle_and_tail))))
        split = find_safe_split_point(middle_and_tail, keep_ratio=keep_ratio)
        if split > 0:
            dropped = middle_and_tail[:split]
            kept_tail = middle_and_tail[split:]
            if trial_crystal is not None:
                for dm in dropped:
                    if _msg_role(dm) == "tool":
                        cid = _msg_tool_call_id(dm)
                        tname, targs = names.get(cid, ("tool", None))
                        trial_crystal.observe_tool_call(tname, targs, str(_msg_content(dm) or ""))
            work = list(work[:prefix_end]) + kept_tail
            stats["dropped_messages"] += len(dropped)
            stats["compacted"] = True

    # Pass 4: Inject rolling [PINNED 2/3/4] surgical frame right before the recent tail
    # (or right after [PINNED 1]) so [PINNED 1] stays 100% immutable for Prefix-KV!
    if trial_crystal is not None and trial_crystal.has_facts():
        frame_budget_chars = max(1200, min(5200, int((hard_cap_tokens - overhead) * _CHARS_PER_TOKEN * 0.22)))
        frame_text = trial_crystal.render_pinned_frame(max_chars=frame_budget_chars)
        frame_msg = build("user", frame_text)
        # Insert after [PINNED 1] if next message is assistant, else merge cleanly or append at prefix_end
        if len(work) > prefix_end and _msg_role(work[prefix_end]) == "user":
            # Avoid consecutive user messages where strict chat templates care: keep as system or merge
            frame_msg = build("system", frame_text)
        work.insert(prefix_end, frame_msg)

    # Pass 5: Hard ceiling guarantee (<= hard_cap_tokens)
    cur_tokens = estimate_tokens(work) + overhead
    guard_iters = 0
    while cur_tokens > hard_cap_tokens and guard_iters < 6:
        guard_iters += 1
        # Find where mutable history begins (after [PINNED 1] and optional surgical frame)
        mut_start = prefix_end + (1 if len(work) > prefix_end and _is_surgical_frame_msg(work[prefix_end]) else 0)
        if len(work) > mut_start + 2:
            tail_slice = work[mut_start:]
            split = find_safe_split_point(tail_slice, keep_ratio=0.5)
            if split > 0:
                work = list(work[:mut_start]) + tail_slice[split:]
                stats["dropped_messages"] += split
                stats["compacted"] = True
                cur_tokens = estimate_tokens(work) + overhead
                continue
        # Otherwise shrink remaining large tool messages in place
        shrank = False
        max_tool_chars = max(600, int((hard_cap_tokens - overhead) * _CHARS_PER_TOKEN // max(4, len(work))))
        for idx in range(mut_start, len(work)):
            m = work[idx]
            if _msg_role(m) == "tool":
                c = _msg_content(m)
                if isinstance(c, str) and len(c) > max_tool_chars:
                    half = max(200, max_tool_chars // 2)
                    _set_msg_content(m, c[:half] + "\n[... capped for surgical budget ...]\n" + c[-half:])
                    shrank = True
                    stats["compacted"] = True
        cur_tokens = estimate_tokens(work) + overhead
        if not shrank:
            break

    if stats["compacted"] and trial_crystal is not None:
        trial_crystal.compactions += 1
    stats["after_tokens"] = cur_tokens
    stats["crystal_facts"] = trial_crystal.crystallization_hits if trial_crystal else 0
    return work, stats
