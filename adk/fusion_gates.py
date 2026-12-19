"""Reusable pure-Python verification gates for ``adk.fusion.FusionCenter``.

Zero runtime dependency on the external benchmark runner package so ``awdk``
works standalone while sharing the exact HARD-51 gate semantics:
- Task mode detection (``qa`` vs ``code_edit``) & ``<<FINAL_ANSWER>>`` wrapping
- Model-family-safe sampling parameters (Qwen/Bonsai vs DeepSeek vs Gemini)
- Frontier diff-vs-spec audit prompts & parser
- Clause-to-test traceability matrix parser & validator
- Native repo test runner detection, shell command classification, & native-first gate
- Mandatory Go ``-race`` gate, contract exported symbol audit, & schema/CUE gate
- Adversarial edge-case checklist & partial-verifier signal detection
- Target-agnostic ``probe_repo_profile`` & ``probe_contract_symbols_in_workspace``
"""

from __future__ import annotations

import inspect
import json
import re
import shlex
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional, Sequence, Tuple

QA_ANSWER_PATH = "/logs/agent/answer.txt"
QA_TAG = "<<FINAL_ANSWER>>"

_QA_MARKERS = (
    "/logs/agent/answer.txt",
    "<<FINAL_ANSWER>>",
    "Do NOT modify any files in the repository",
)

BOUNDARY_CATEGORIES: Tuple[str, ...] = (
    "empty_missing_state",
    "malformed_input",
    "tie_breakers",
    "multi_item_mid_stream",
)
CLAUSE_MATRIX_TAG: str = "<<CLAUSE_MATRIX>>"

_SKIP_DIRS = frozenset({".git", "node_modules", "vendor", "target", "__pycache__", ".venv", "venv"})

_ANSI_ESC_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_COMPOSE_BANNER_RE = re.compile(
    r"^(?:\x1b\[[0-9;]*[A-Za-z])*\s*(?:>>>>\s+Executing external compose provider.*|Executing external compose provider.*|podman-compose version.*|\['podman'.*\])(?:\x1b\[[0-9;]*[A-Za-z])*\s*$",
    re.MULTILINE,
)


def short_text(text: str, limit: int) -> str:
    s = text or ""
    if len(s) <= limit:
        return s
    half = max(32, limit // 2)
    return s[:half] + "\n... [truncated] ...\n" + s[-half:]


def strip_thinking(text: str) -> str:
    return re.sub(r"<think>.*?(?:</think>|$)", "", text or "", flags=re.S | re.I).strip()


def strip_compose_banners(text: str, *, preserve_trailing_newline: bool = False) -> str:
    if not text:
        return ""
    kept = [
        ln
        for ln in text.splitlines(keepends=True)
        if not _COMPOSE_BANNER_RE.match(_ANSI_ESC_RE.sub("", ln.rstrip("\r\n")).strip())
    ]
    out = "".join(kept)
    return out if preserve_trailing_newline else out.strip()


def detect_task_mode(instruction: str) -> str:
    """Classify a task prompt as ``'qa'`` or ``'code_edit'``."""
    text = instruction or ""
    if any(marker in text for marker in _QA_MARKERS):
        return "qa"
    return "code_edit"


def wrap_final_answer(answer: str) -> str:
    """Wrap ``answer`` cleanly in ``<<FINAL_ANSWER>>`` delimiters on both ends."""
    body = (answer or "").strip()
    if not body:
        return ""
    if "DSML" in body:
        m = re.search(
            r"<[｜|]+DSML[｜|]+parameter[^>]*>(.*?)(?:</[｜|]+DSML[｜|]+parameter>|$)",
            body,
            flags=re.S,
        )
        if m and m.group(1).strip():
            body = m.group(1).strip()
        body = re.sub(r"</?[｜|]+DSML[｜|]+[^>]*>", "", body).strip()
    if not body:
        return ""
    cleaned = body.replace(QA_TAG, "").strip()
    if not cleaned:
        return ""
    return f"{QA_TAG}\n{cleaned}\n{QA_TAG}\n"


def model_sampling_params(model: str, *, thinking: bool = True) -> Dict[str, Any]:
    """Return model-family-safe sampling kwargs for OpenAI-compatible endpoints."""
    low = (model or "").lower()
    params: Dict[str, Any] = {}
    if "deepseek-reasoner" in low or "deepseek-r1" in low:
        params["temperature"] = 0.7
    elif "deepseek" in low:
        params["temperature"] = 0.7
        params["presence_penalty"] = 0.0
        if not thinking:
            params["chat_template_kwargs"] = {"enable_thinking": False}
    elif "gemini" in low:
        params["temperature"] = 0.2
        if not thinking:
            params["reasoning_effort"] = "low"
    elif any(k in low for k in ("bonsai", "qwen", "aitherzeal", "aither-zeal")):
        params["temperature"] = 0.2
        params["presence_penalty"] = 1.0
        if not thinking:
            params["chat_template_kwargs"] = {"enable_thinking": False}
    else:
        params["temperature"] = 0.2
    return params


async def exec_on_target(
    target: Any,
    command: str,
    *,
    work_dir: str = "/app",
    timeout: int = 60,
) -> Tuple[int, str]:
    """Execute ``command`` on an ``ExecutionTarget`` or Harbor environment cleanly."""
    exec_fn = getattr(target, "exec", None)
    if exec_fn is None:
        return 127, "target has no exec method"
    try:
        params = inspect.signature(exec_fn).parameters
    except (TypeError, ValueError):
        params = {}
    if "timeout_sec" in params and "timeout" not in params:
        wrapped = f"cd {shlex.quote(work_dir)} 2>/dev/null || true; {command}"
        res = await exec_fn(wrapped, timeout_sec=max(timeout, 30))
        rc = int(getattr(res, "return_code", 0) or 0)
        out = strip_compose_banners(getattr(res, "stdout", "") or "", preserve_trailing_newline=True)
        return rc, out
    rc, out = await exec_fn(command, timeout=timeout)
    return int(rc), strip_compose_banners(out or "", preserve_trailing_newline=True)


_BOUNDARY_PATTERNS: Dict[str, re.Pattern[str]] = {
    "empty_missing_state": re.compile(
        r"\b(?:"
        r"empty\s+(?:input|file|list|dict|array|string|str|payload|body|response|state|queue|buffer|stream|config|dir|directory)"
        r"|missing\s+(?:file|key|field|header|param|parameter|arg|argument|config|env|value|section)"
        r"|(?:null|none|zero[- ]length|absent)\s+(?:input|value|key|field|file|state)"
        r"|when\s+(?:not\s+found|absent|missing|empty)"
        r")\b",
        re.IGNORECASE,
    ),
    "malformed_input": re.compile(
        r"\b(?:"
        r"malformed"
        r"|corrupt(?:ed)?"
        r"|invalid\s+(?:input|syntax|format|json|yaml|xml|utf-?8|header|token|arg|type|payload|schema|encoding)"
        r"|syntax\s+error"
        r"|unparseable"
        r"|out[- ]of[- ]range"
        r"|bad\s+(?:input|request|format|encoding)"
        r"|xss"
        r"|sql\s+injection"
        r"|path\s+traversal"
        r")\b",
        re.IGNORECASE,
    ),
    "tie_breakers": re.compile(
        r"\b(?:"
        r"tie[- ]?break(?:ers?|ing)?"
        r"|in\s+case\s+of\s+a?\s*tie"
        r"|when\s+tied"
        r"|equal\s+(?:score|priority|rank|weight|timestamp|length|count)s?"
        r"|deterministic\s+(?:order|ordering|sort|tie)"
        r"|stable\s+sort"
        r"|lexicographical(?:ly)?\s+first"
        r")\b",
        re.IGNORECASE,
    ),
    "multi_item_mid_stream": re.compile(
        r"\b(?:"
        r"mid[- ]?stream"
        r"|partial\s+(?:chunk|read|write|batch|failure|flush)"
        r"|chunk\s+boundar(?:y|ies)"
        r"|streaming\s+(?:transition|state|parse|buffer)"
        r"|multi[- ]?(?:item|line|record|part|chunk|message)\s+(?:batch|stream|transition|input|payload)"
        r"|state\s+transition"
        r"|eof\s+without\s+newline"
        r"|backpressure"
        r")\b",
        re.IGNORECASE,
    ),
}

_TRIVIAL_PROOF_STRINGS = frozenset({
    "none", "n/a", "na", "skipped", "skip", "todo", "tbd", "placeholder",
    "verified", "passed", "pass", "tested", "true", "ok", "works",
})

_NEGATED_PROOF_RE = re.compile(
    r"\b(?:no|zero|without|never)\s+"
    r"(?:(?:error|errors|failure|failures|exception|exceptions|crash|crashes|issue|issues|bug|bugs)"
    r"(?:\s*(?:,|/|or|and)\s*)?)+",
    re.IGNORECASE,
)

_SUBSTANTIVE_PROOF_RE = re.compile(
    r"(?:assert|error|exception|fail(?:ed|s|ing)?|exit[_ ]?code|rc\s*=\s*[1-9]|"
    r"returncode|non[- ]?zero|traceback|panic|reject(?:ed|s)?|mismatch|"
    r"400|401|403|404|422|500|status\s*(?:=|code)?\s*[45]\d\d|"
    r"repro(?:duce[ds]?)?|before\b.*\b(?:fix|after|pass|patch)|"
    r"stub|baseline|round[- ]?1|timeout|timed\s+out|crash(?:ed|es)?|raised?)",
    re.IGNORECASE,
)

_NATIVE_CMD_RE = re.compile(
    r"(?:"
    r"\bpytest\b"
    r"|\bpython(?:3(?:\.\d+)?)?\s+-m\s+(?:pytest|unittest)\b"
    r"|\bansible-test\b"
    r"|\b(?:npx\s+)?(?:jest|vitest|mocha|ava)\b"
    r"|\b(?:npm|pnpm|yarn|bun)\s+(?:(?:(?:--filter|--workspace|--cwd|--prefix)(?:=\S+|\s+\S+)|workspace\s+\S+)\s+)*(?:run\s+)?test\b"
    r"|\bgo\s+test\b"
    r"|\bcargo\s+(?:test|nextest)\b"
    r"|\bnode\s+--test\b"
    r"|\bmake\s+test\b"
    r"|\bctest\b"
    r"|\b(?:tox|nox)\b"
    r")",
    re.IGNORECASE,
)

_INTERPRETER_RUNNERS = frozenset({
    "python", "python3", "bash", "sh", "zsh", "dash",
    "node", "bun", "deno", "tsx", "ts-node", "ruby", "perl",
})

_SYNTHETIC_RUNNERS = _INTERPRETER_RUNNERS | frozenset({
    "pytest", "ansible-test", "npx", "go", "cargo", "jest", "vitest",
    "mocha", "ava", "npm", "pnpm", "yarn", "make", "ctest", "tox", "nox",
})

_VALUE_FLAGS = frozenset({
    "-k", "-m", "-c", "-o", "-p", "-W", "-n", "--rootdir", "--confcutdir",
    "--junitxml", "--log-file", "--ignore", "--deselect", "--filter",
    "--config", "--testNamePattern", "-t", "--run",
})

_JS_TS_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")


def _has_tool_call_leak(text: str) -> bool:
    low = (text or "").lower()
    return ("dsml" in low) or ("<tool_call" in low)


def _strip_code_fences(text: str) -> str:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[A-Za-z0-9_-]*\s*\n?", "", s)
        s = re.sub(r"\n?```\s*$", "", s)
    return s.strip()


def _extract_first_json_dict(text: str) -> Optional[Dict[str, Any]]:
    decoder = json.JSONDecoder()
    cleaned = _strip_code_fences(text)
    candidates: List[Dict[str, Any]] = []
    for idx, ch in enumerate(cleaned):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(cleaned, idx)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            candidates.append(obj)
    if not candidates:
        return None
    for cand in candidates:
        if "passed" in cand or "clauses" in cand:
            return cand
    return candidates[0]


def find_prior_session_failures(events: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return all recorded ``session_timeout`` or ``session_error`` events."""
    return [
        ev for ev in (events or ())
        if isinstance(ev, dict) and ev.get("kind") in ("session_timeout", "session_error")
    ]


def build_frontier_diff_audit_prompts(problem_statement: str, git_diff: str) -> Tuple[str, str]:
    """Build ``(sys_prompt, user_prompt)`` containing strictly problem statement + git diff."""
    sys_prompt = (
        "You are an independent Frontier Diff-vs-Spec Auditor.\n"
        "Compare ONLY the PROBLEM STATEMENT against the GIT DIFF below.\n"
        "Identify any missing requirements, broken edge cases (empty/missing state, malformed input, "
        "tie-breakers, mid-stream/partial failures), schema/path/CLI mismatches, or incomplete logic.\n"
        "Do NOT assume hidden tests pass or rely on unshown summaries.\n"
        "Output PLAIN-TEXT JSON ONLY (no XML, no DSML, no <tool_call>, no prose outside JSON) "
        "with this exact schema:\n"
        '{"passed": true|false, "gaps": ["concise gap 1", "..."], "delta": "exact fix delta if passed is false, else empty string"}'
    )
    user_prompt = (
        f"PROBLEM STATEMENT:\n{short_text(problem_statement, 12000)}\n\n"
        f"GIT DIFF:\n{short_text(git_diff or '(empty diff)', 24000)}"
    )
    return sys_prompt, user_prompt


def parse_frontier_diff_audit(raw_reply: str) -> Dict[str, Any]:
    """Parse frontier diff-vs-spec audit reply, failing closed on empty/leaked/invalid replies."""
    cleaned = strip_thinking(raw_reply or "")
    if not cleaned or _has_tool_call_leak(cleaned):
        return {
            "passed": False,
            "gaps": [],
            "delta": "Frontier diff-vs-spec audit returned empty or leaked tool-call output.",
            "parse_error": True,
        }

    obj = _extract_first_json_dict(cleaned)
    if obj is not None and "passed" in obj:
        raw_passed = obj.get("passed")
        passed_val: Optional[bool] = None
        if isinstance(raw_passed, bool):
            passed_val = raw_passed
        elif isinstance(raw_passed, str) and raw_passed.strip().lower() in ("true", "false"):
            passed_val = raw_passed.strip().lower() == "true"

        if passed_val is not None:
            raw_gaps = obj.get("gaps")
            if isinstance(raw_gaps, list):
                gaps = [str(g).strip() for g in raw_gaps if str(g).strip()]
            elif isinstance(raw_gaps, str) and raw_gaps.strip():
                gaps = [raw_gaps.strip()]
            else:
                gaps = []
            delta = str(obj.get("delta") or "").strip()
            if not passed_val and not delta:
                delta = "; ".join(gaps) if gaps else "Frontier diff-vs-spec audit flagged contract gaps."
            return {
                "passed": passed_val,
                "gaps": gaps,
                "delta": delta,
                "parse_error": False,
            }

    gaps_fb = [m.group(1).strip() for m in re.finditer(r"(?im)^\s*GAP:\s*(.+)$", cleaned) if m.group(1).strip()]
    rev_m = re.search(r"(?im)^\s*(?:REVISE|FAIL)\s*:\s*(.+)$", cleaned, flags=re.S)
    pass_m = re.search(r"(?im)^\s*PASS\b(?:\s*:\s*(.*))?$", cleaned)

    if gaps_fb or rev_m:
        delta = rev_m.group(1).strip() if rev_m else "; ".join(gaps_fb)
        return {
            "passed": False,
            "gaps": gaps_fb or ([delta] if delta else []),
            "delta": delta or "Frontier diff-vs-spec audit flagged contract gaps.",
            "parse_error": False,
        }
    if pass_m:
        return {
            "passed": True,
            "gaps": [],
            "delta": (pass_m.group(1) or "").strip(),
            "parse_error": False,
        }

    return {
        "passed": False,
        "gaps": [],
        "delta": short_text(cleaned, 400),
        "parse_error": True,
    }


def extract_prompt_boundary_signals(instruction: str, atlas_spec: str = "") -> List[str]:
    """Detect high-risk boundary categories signaled by the prompt or Atlas spec."""
    combined = f"{instruction or ''}\n{atlas_spec or ''}"
    return [cat for cat in BOUNDARY_CATEGORIES if _BOUNDARY_PATTERNS[cat].search(combined)]


def _normalize_boundary_category(category: str) -> str:
    norm = re.sub(r"[\s-]+", "_", (category or "").strip().lower())
    if norm in BOUNDARY_CATEGORIES:
        return norm
    alias_map = {
        "empty": "empty_missing_state",
        "missing": "empty_missing_state",
        "empty_state": "empty_missing_state",
        "missing_state": "empty_missing_state",
        "empty_missing": "empty_missing_state",
        "empty_or_missing": "empty_missing_state",
        "null_empty": "empty_missing_state",
        "malformed": "malformed_input",
        "invalid": "malformed_input",
        "invalid_input": "malformed_input",
        "corrupt": "malformed_input",
        "bad_input": "malformed_input",
        "tie": "tie_breakers",
        "ties": "tie_breakers",
        "tie_breaker": "tie_breakers",
        "tiebreaker": "tie_breakers",
        "tiebreakers": "tie_breakers",
        "stream": "multi_item_mid_stream",
        "multi": "multi_item_mid_stream",
        "mid_stream": "multi_item_mid_stream",
        "multi_item": "multi_item_mid_stream",
        "streaming": "multi_item_mid_stream",
        "chunk_boundary": "multi_item_mid_stream",
    }
    if norm in alias_map:
        return alias_map[norm]
    if "empty" in norm or "missing" in norm:
        return "empty_missing_state"
    if "malformed" in norm or "invalid" in norm or "corrupt" in norm:
        return "malformed_input"
    if "tie" in norm:
        return "tie_breakers"
    if "mid_stream" in norm or "multi_item" in norm or "stream" in norm:
        return "multi_item_mid_stream"
    return norm


def _is_substantive_failing_proof(proof: str) -> bool:
    s = (proof or "").strip()
    if len(s) < 12 or len(s.split()) < 3:
        return False
    low = re.sub(r"[\s.!?:;]+$", "", s.lower())
    if low in _TRIVIAL_PROOF_STRINGS:
        return False
    scrubbed = _NEGATED_PROOF_RE.sub(" ", s)
    return bool(_SUBSTANTIVE_PROOF_RE.search(scrubbed))


def parse_clause_matrix(ignis_reply: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Extract and decode the JSON block enclosed by ``<<CLAUSE_MATRIX>> ... <<CLAUSE_MATRIX>>``."""
    text = ignis_reply or ""
    positions = [m.start() for m in re.finditer(re.escape(CLAUSE_MATRIX_TAG), text)]
    if len(positions) < 2:
        return None, "missing_clause_matrix"

    decoder = json.JSONDecoder()
    saw_dict = False
    for i in range(len(positions) - 1):
        after_start = positions[i] + len(CLAUSE_MATRIX_TAG)
        end = positions[i + 1]
        inner = _strip_code_fences(text[after_start:end])
        if not inner:
            continue
        idx = inner.find("{")
        if idx < 0:
            continue
        try:
            obj, _ = decoder.raw_decode(inner, idx)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        saw_dict = True
        clauses = obj.get("clauses")
        if isinstance(clauses, list) and len(clauses) > 0:
            return obj, None

    if saw_dict:
        return None, "empty_clause_matrix"
    return None, "malformed_clause_matrix"


def validate_ignis_traceability(
    ignis_reply: str,
    ignis_state: Optional[Dict[str, Any]],
    *,
    instruction: str = "",
    atlas_spec: str = "",
    require_failing_first_proof: bool = True,
) -> Tuple[bool, List[str]]:
    """Validate Ignis ``VERDICT: PASS`` against clause-to-test traceability rules."""
    reasons: List[str] = []
    reply_text = ignis_reply or ""
    upper = reply_text.upper()
    state = ignis_state if isinstance(ignis_state, dict) else {}

    if "VERDICT: FAIL" in upper:
        reasons.append("verdict_fail_present")
    elif "VERDICT: PASS" not in upper:
        reasons.append("verdict_not_pass")

    if _has_tool_call_leak(reply_text):
        reasons.append("tool_call_leak")

    if int(state.get("calls") or 0) <= 0:
        reasons.append("zero_tool_calls")

    if bool(state.get("timed_out")) or bool(state.get("error")):
        reasons.append("ignis_session_failed")

    matrix, parse_err = parse_clause_matrix(reply_text)
    if parse_err is not None or matrix is None:
        reasons.append(parse_err or "missing_clause_matrix")
        return False, reasons

    clauses = matrix.get("clauses")
    if not isinstance(clauses, list) or len(clauses) == 0:
        reasons.append("empty_clause_matrix")
        return False, reasons

    covered_boundary_cats = set()
    covered_edge_cats = set()
    for idx, entry in enumerate(clauses, start=1):
        if not isinstance(entry, dict):
            reasons.append(f"malformed_clause_entry:{idx}")
            continue
        cid = str(entry.get("id") or "").strip()
        ctext = str(entry.get("clause") or "").strip()
        label = cid or f"idx_{idx}"
        if not cid:
            reasons.append("missing_clause_id")
        if not ctext:
            reasons.append("missing_clause_text")

        test_name = str(entry.get("test_name") or "").strip()
        if not test_name:
            reasons.append(f"missing_test_name:{label}")

        if require_failing_first_proof:
            proof = str(entry.get("failing_first_proof") or "").strip()
            if not _is_substantive_failing_proof(proof):
                reasons.append(f"missing_failing_first_proof:{label}")

        status = str(entry.get("status") or "").strip().upper()
        if status != "PASS":
            reasons.append(f"clause_not_passed:{label}")

        raw_cat = str(entry.get("category") or "")
        norm_cat = _normalize_boundary_category(raw_cat)
        if norm_cat in BOUNDARY_CATEGORIES:
            covered_boundary_cats.add(norm_cat)
        norm_edge = _normalize_edge_category(raw_cat)
        if norm_edge in ADVERSARIAL_EDGE_CATEGORIES:
            covered_edge_cats.add(norm_edge)

    command_log = state.get("command_log")
    if isinstance(command_log, list) and len(command_log) > 0:
        executed = any(
            isinstance(ev, dict)
            and (
                ev.get("tool") in ("shell_exec", "run_tests")
                or bool(str(ev.get("command") or "").strip())
            )
            for ev in command_log
        )
        if not executed:
            reasons.append("no_test_command_logged")

    if not covered_boundary_cats and (require_failing_first_proof or not covered_edge_cats):
        reasons.append("missing_boundary_clauses")

    for sig_cat in extract_prompt_boundary_signals(instruction, atlas_spec):
        if sig_cat not in covered_boundary_cats:
            reasons.append(f"missing_boundary_category:{sig_cat}")

    req_ids = set(re.findall(r"\bREQ-[A-Za-z0-9_-]+\b", atlas_spec or ""))
    if len(req_ids) >= 2 and len(clauses) < min(len(req_ids), 2):
        reasons.append("insufficient_clause_coverage")

    return len(reasons) == 0, reasons


def _clean_workspace_path(path: str) -> str:
    p = (path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _has_skipped_segment(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return any(part in _SKIP_DIRS for part in parts)


def classify_repo_files(
    files: Sequence[str],
    touched_files: Sequence[str] = (),
    package_json_text: str = "",
    pyproject_text: str = "",
) -> Dict[str, Any]:
    """Classify scanned workspace files for Go/TS/Rust markers, test files, and native runners."""
    clean_files: List[str] = []
    seen_files = set()
    for raw in files or ():
        p = _clean_workspace_path(str(raw))
        if not p or p == "." or _has_skipped_segment(p):
            continue
        if p not in seen_files:
            seen_files.add(p)
            clean_files.append(p)

    clean_touched: List[str] = []
    seen_touched = set()
    for raw in touched_files or ():
        p = _clean_workspace_path(str(raw))
        if not p or p == ".":
            continue
        if p not in seen_touched:
            seen_touched.add(p)
            clean_touched.append(p)

    markers: List[str] = []
    markers_seen = set()

    def _add_marker(m: str) -> None:
        if m not in markers_seen:
            markers_seen.add(m)
            markers.append(m)

    test_files: List[str] = []
    fixture_files: List[str] = []
    schema_files: List[str] = []
    schema_test_files: List[str] = []

    has_go = False
    has_go_mod = False
    has_go_test = False
    has_ts = False
    has_rust = False
    has_cargo_toml = False
    has_rust_test_dir_or_rs = False
    has_py_test = False
    has_pytest_ini = False
    has_js_ts_test = False
    has_jest_marker = False
    has_vitest_marker = False

    for p in clean_files:
        pp = PurePosixPath(p)
        name = pp.name
        low_name = name.lower()
        parts_low = [part.lower() for part in pp.parts[:-1]]

        if name in ("go.mod", "go.work"):
            has_go = True
            has_go_mod = True
            _add_marker(name)
        elif low_name.endswith(".go"):
            has_go = True
            _add_marker("*.go")
            if low_name.endswith("_test.go"):
                has_go_test = True

        if low_name == "tsconfig.json" or (low_name.startswith("tsconfig.") and low_name.endswith(".json")):
            has_ts = True
            _add_marker(name)
        elif low_name == "package.json":
            has_ts = True
            _add_marker("package.json")
        elif low_name.endswith((".ts", ".tsx")):
            has_ts = True
            _add_marker("*.ts" if low_name.endswith(".ts") else "*.tsx")

        if name in ("Cargo.toml", "Cargo.lock"):
            has_rust = True
            if name == "Cargo.toml":
                has_cargo_toml = True
            _add_marker(name)
        elif low_name.endswith(".rs"):
            has_rust = True
            has_rust_test_dir_or_rs = True
            _add_marker("*.rs")

        if low_name == "pytest.ini":
            has_pytest_ini = True
            _add_marker("pytest.ini")
        elif low_name == "pyproject.toml":
            _add_marker("pyproject.toml")

        if low_name.startswith("jest.config."):
            has_js_ts_test = True
            has_jest_marker = True
        elif low_name.startswith("vitest.config."):
            has_js_ts_test = True
            has_vitest_marker = True

        if low_name.endswith((".cue", ".proto", ".graphql", ".gql", ".schema.json")) or (
            (low_name.startswith(("openapi", "swagger")) and low_name.endswith((".yaml", ".yml", ".json")))
        ):
            schema_files.append(p)

        is_fixture_dir = any(seg in ("fixtures", "fixture", "testdata", "__fixtures__") for seg in parts_low)
        if is_fixture_dir or ".fixture." in low_name:
            fixture_files.append(p)
            continue

        in_test_dir = any(seg in ("tests", "test", "__tests__") for seg in parts_low)
        is_py_test_name = low_name.endswith(".py") and (
            low_name.startswith("test_") or low_name.endswith("_test.py") or in_test_dir
        )
        is_js_test_name = low_name.endswith(_JS_TS_EXTS) and (
            ".test." in low_name
            or "-test." in low_name
            or "_test." in low_name
            or ".spec." in low_name
            or "-spec." in low_name
            or in_test_dir
        )
        is_generic_test_name = (
            low_name.startswith("test_")
            or "_test." in low_name
            or "-test." in low_name
            or ".test." in low_name
            or ".spec." in low_name
            or "-spec." in low_name
            or in_test_dir
        )

        if is_py_test_name:
            has_py_test = True
        if is_js_test_name:
            has_js_ts_test = True
        if in_test_dir and low_name.endswith(".rs"):
            has_rust_test_dir_or_rs = True
        if is_generic_test_name:
            test_files.append(p)
            low_path = p.lower()
            if any(tok in low_path for tok in ("cue", "schema", "contract", "openapi", "swagger", "proto")):
                schema_test_files.append(p)

    native_runners: List[str] = []

    if has_py_test or has_pytest_ini or "[tool.pytest" in (pyproject_text or "").lower():
        native_runners.append("pytest")

    pkg_test_script = ""
    if package_json_text:
        try:
            pkg_obj = json.loads(package_json_text)
            if isinstance(pkg_obj, dict) and isinstance(pkg_obj.get("scripts"), dict):
                cand_script = str(pkg_obj["scripts"].get("test") or "").strip()
                if cand_script and "no test specified" not in cand_script.lower():
                    pkg_test_script = cand_script
        except json.JSONDecodeError:
            m_scripts = re.search(r'"scripts"\s*:\s*\{([^}]{1,8000})', package_json_text, flags=re.S)
            if m_scripts:
                m_test = re.search(r'"test"\s*:\s*"((?:\\.|[^"\\])+)"', m_scripts.group(1))
                if m_test:
                    cand_script = m_test.group(1).strip()
                    if cand_script and "no test specified" not in cand_script.lower():
                        pkg_test_script = cand_script

    if has_js_ts_test or pkg_test_script:
        low_pkg_test = pkg_test_script.lower()
        if has_vitest_marker or "vitest" in low_pkg_test:
            native_runners.append("vitest")
        elif "mocha" in low_pkg_test:
            native_runners.append("mocha")
        elif has_jest_marker or "jest" in low_pkg_test or has_js_ts_test:
            native_runners.append("jest")
        if pkg_test_script and "npm test" not in native_runners:
            native_runners.append("npm test")

    if has_go_mod and has_go_test:
        native_runners.append("go test")

    if has_cargo_toml and has_rust_test_dir_or_rs:
        native_runners.append("cargo test")

    return {
        "is_go_ts_rust": bool(has_go or has_ts or has_rust),
        "has_go": bool(has_go),
        "has_ts": bool(has_ts),
        "has_rust": bool(has_rust),
        "markers": markers,
        "native_runners": native_runners,
        "test_files": test_files,
        "fixture_files": fixture_files,
        "schema_files": schema_files,
        "schema_test_files": schema_test_files,
        "touched_files": clean_touched,
    }


def _parse_porcelain_paths(text: str) -> List[str]:
    paths: List[str] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.rstrip("\r\n")
        if not line:
            continue
        if len(line) >= 4 and line[2] == " ":
            body = line[3:].strip()
        else:
            body = line.strip()
        if " -> " in body:
            body = body.split(" -> ", 1)[1].strip()
        body = body.strip('"')
        if body:
            paths.append(body)
    return paths


async def probe_repo_profile(target: Any, work_dir: str = "/app") -> Dict[str, Any]:
    """Run one read-only probe on ``target`` to classify repo language, runners, and tests."""
    prune = (
        "\\( -name .git -o -name node_modules -o -name vendor -o -name target "
        "-o -name __pycache__ -o -name .venv -o -name venv \\) -prune"
    )
    script = (
        "echo '=== __CAI_GIT_STATUS__ ==='; "
        "git status --porcelain 2>/dev/null || true; "
        "echo '=== __CAI_GIT_DIFF__ ==='; "
        "git diff --name-only 2>/dev/null || true; "
        "echo '=== __CAI_FILES__ ==='; "
        f"(find . -maxdepth 2 {prune} -o -type f -print 2>/dev/null | head -n 150; "
        f"find . -maxdepth 5 {prune} -o -type f "
        "\\( -path '*/test/*' -o -path '*/tests/*' -o -path '*/__tests__/*' "
        "-o -name '*test*' -o -name '*spec*' -o -name 'jest.config*' -o -name 'vitest.config*' "
        "-o -name 'pytest.ini' -o -name 'go.mod' -o -name 'Cargo.toml' -o -name 'tsconfig*.json' "
        "-o -name '*.cue' -o -name '*.proto' -o -name '*.schema.json' -o -name 'openapi*' -o -name 'swagger*' \\) "
        "-print 2>/dev/null | head -n 300; "
        f"find . -maxdepth 5 {prune} -o -type f -print 2>/dev/null | head -n 250) | head -n 700; "
        "echo '=== __CAI_PKG_JSON__ ==='; "
        "head -c 65536 package.json 2>/dev/null || true; "
        "echo ''; "
        "echo '=== __CAI_PYPROJECT__ ==='; "
        "head -c 8192 pyproject.toml 2>/dev/null || true"
    )
    _, out = await exec_on_target(target, script, work_dir=work_dir, timeout=30)

    sections: Dict[str, List[str]] = {
        "status": [], "diff": [], "files": [], "pkg": [], "pyproject": [],
    }
    cur: Optional[str] = None
    marker_map = {
        "=== __CAI_GIT_STATUS__ ===": "status",
        "=== __CAI_GIT_DIFF__ ===": "diff",
        "=== __CAI_FILES__ ===": "files",
        "=== __CAI_PKG_JSON__ ===": "pkg",
        "=== __CAI_PYPROJECT__ ===": "pyproject",
    }
    for line in (out or "").splitlines():
        stripped = line.strip()
        if stripped in marker_map:
            cur = marker_map[stripped]
            continue
        if cur is not None:
            sections[cur].append(line)

    touched = _parse_porcelain_paths("\n".join(sections["status"]))
    for line in sections["diff"]:
        p = line.strip()
        if p:
            touched.append(p)

    files = [ln.strip() for ln in sections["files"] if ln.strip()]
    pkg_text = "\n".join(sections["pkg"]).strip()
    pyproject_text = "\n".join(sections["pyproject"]).strip()

    return classify_repo_files(
        files,
        touched_files=touched,
        package_json_text=pkg_text,
        pyproject_text=pyproject_text,
    )


def compute_ignis_round_budget(
    remaining_s: float,
    *,
    round_idx: int,
    is_go_ts_rust: bool,
) -> float:
    """Compute Ignis round timeout budget, raising Round-2+ floor to 180s for Go/TS/Rust."""
    floor_s = 180.0 if (round_idx >= 2 and is_go_ts_rust) else 90.0
    raw = max(floor_s, min(float(remaining_s) * 0.35, 600.0))
    cap = max(45.0, float(remaining_s) - 10.0)
    return min(cap, raw)


def _split_shell_segments_with_seps(command: str) -> List[Tuple[str, str]]:
    text = command or ""
    segments: List[Tuple[str, str]] = []
    buf: List[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if ch == "\\" and not in_single and i + 1 < n:
            buf.append(ch)
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue

        if not in_single and not in_double:
            if text.startswith("&&", i) or text.startswith("||", i):
                sep = text[i : i + 2]
                seg = "".join(buf).strip()
                if seg:
                    segments.append((seg, sep))
                buf.clear()
                i += 2
                continue
            if ch in (";", "\n"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append((seg, ch))
                buf.clear()
                i += 1
                continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        segments.append((tail, ""))
    return segments


def _strip_pipeline_and_redirs(tokens: List[str]) -> List[str]:
    primary: List[str] = []
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        if tok == "|":
            break
        if tok in (">", ">>", "<", "1>", "2>", "&>", "1>>", "2>>"):
            skip_next = True
            continue
        if re.match(r"^(?:[012&]?>>?|<)/", tok) or re.match(r"^(?:[012&]?>>?|<)\S+$", tok):
            continue
        primary.append(tok)
    return primary


def _unwrap_exec_prefix(tokens: List[str]) -> List[str]:
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=.*", tok):
            idx += 1
            continue
        if tok == "env":
            idx += 1
            while idx < n and (tokens[idx].startswith("-") or "=" in tokens[idx]):
                idx += 1
            continue
        if tok == "timeout":
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                idx += 1
            if idx < n and re.match(r"^\d+(?:\.\d+)?[smhd]?$", tokens[idx]):
                idx += 1
            continue
        break
    return tokens[idx:]


def _tokenize_segment(segment: str) -> List[str]:
    try:
        tokens = shlex.split(segment)
    except ValueError:
        tokens = segment.split()
    return _unwrap_exec_prefix(_strip_pipeline_and_redirs(tokens))


def _classify_segment(segment: str, *, cwd_is_tmp: bool = False) -> str:
    tokens = _tokenize_segment(segment)
    if not tokens:
        return "other"

    exe = tokens[0]
    exe_base = PurePosixPath(exe).name.lower()

    if exe.startswith("/tmp/"):
        return "synthetic"

    is_native_match = bool(_NATIVE_CMD_RE.search(" ".join(tokens)))
    exe_norm = "python3" if exe_base.startswith("python") else exe_base
    is_interpreter = exe_norm in _INTERPRETER_RUNNERS
    is_runner = is_interpreter or exe_norm in _SYNTHETIC_RUNNERS

    if exe_norm == "python3":
        for i, tok in enumerate(tokens[1:], start=1):
            if tok == "--":
                break
            if tok == "-c" or (tok.startswith("-c") and len(tok) > 2):
                code_str = tokens[i + 1] if (tok == "-c" and i + 1 < len(tokens)) else tok[2:]
                tail_args = tokens[i + 2 :] if tok == "-c" else tokens[i + 1 :]
                if "/tmp/" in code_str or any(a.startswith("/tmp/") for a in tail_args):
                    return "synthetic"
                if _NATIVE_CMD_RE.search(code_str) or "unittest" in code_str:
                    has_repo_target = bool(
                        re.search(r"(?:^|['\"\s])(?:tests?/|test_\w+\.py|\w+_test\.py)", code_str)
                        or any(
                            not a.startswith("-") and not a.startswith("/tmp/")
                            for a in tail_args
                        )
                    )
                    return "synthetic" if not has_repo_target else "other"
                return "other"

    pos_args: List[str] = []
    if is_runner:
        skip_val = False
        idx = 1
        is_python_mod = exe_norm == "python3" and idx + 1 < len(tokens) and tokens[idx] == "-m"
        if is_python_mod:
            idx += 2
        elif exe_norm in ("go", "cargo") and idx < len(tokens):
            idx += 1
        elif exe_norm in ("npm", "pnpm", "yarn", "bun"):
            while idx < len(tokens):
                t = tokens[idx]
                if t in ("--filter", "--workspace", "--cwd", "--prefix"):
                    idx += 2
                    continue
                if t.startswith(("--filter=", "--workspace=", "--cwd=", "--prefix=")):
                    idx += 1
                    continue
                if t == "workspace" and idx + 1 < len(tokens):
                    idx += 2
                    continue
                if t == "run":
                    idx += 1
                    continue
                if t == "test":
                    idx += 1
                    break
                if t.startswith("-"):
                    idx += 1
                    continue
                break
        elif exe_norm == "npx" and idx < len(tokens):
            idx += 1

        if is_interpreter and not is_python_mod:
            scan_idx = idx
            interp_val_flags = frozenset({"-r", "--require", "--loader", "-e", "--eval"})
            while scan_idx < len(tokens):
                tok = tokens[scan_idx]
                if tok == "--":
                    scan_idx += 1
                    break
                if tok in interp_val_flags:
                    scan_idx += 2
                    continue
                if tok.startswith("-"):
                    scan_idx += 1
                    continue
                break
            if scan_idx < len(tokens) and tokens[scan_idx].startswith("/tmp/"):
                return "synthetic"

        while idx < len(tokens):
            tok = tokens[idx]
            if skip_val:
                skip_val = False
                idx += 1
                continue
            if tok == "--":
                pos_args.extend(tokens[idx + 1 :])
                break
            if tok in _VALUE_FLAGS:
                skip_val = True
                idx += 1
                continue
            if tok.startswith("-"):
                idx += 1
                continue
            pos_args.append(tok)
            idx += 1

        tmp_targets = [a for a in pos_args if a.startswith("/tmp/")]
        non_tmp_targets = [a for a in pos_args if not a.startswith("/tmp/")]
        if tmp_targets and not non_tmp_targets:
            return "synthetic"

    if cwd_is_tmp and (
        is_native_match
        or (is_interpreter and not any(a.startswith("/app") for a in pos_args))
    ):
        return "synthetic"

    if is_native_match:
        return "native"

    return "other"


def classify_shell_command(command: str) -> List[Dict[str, Any]]:
    """Split a shell command on unquoted compound operators and classify each segment."""
    out: List[Dict[str, Any]] = []
    cwd_is_tmp = False
    for seg, sep_after in _split_shell_segments_with_seps(command):
        tokens = _tokenize_segment(seg)
        if tokens and tokens[0] == "cd":
            target = tokens[1] if len(tokens) >= 2 else ""
            cwd_is_tmp = target == "/tmp" or target.startswith("/tmp/")
            kind = "other"
        else:
            kind = _classify_segment(seg, cwd_is_tmp=cwd_is_tmp)
        out.append({"segment": seg, "kind": kind, "sep_after": sep_after})
    return out


def has_passing_test_command(state: Optional[Dict[str, Any]]) -> bool:
    """Return True iff ``state['command_log']`` records a passing test/verification command."""
    if not isinstance(state, dict):
        return False
    for ev in state.get("command_log") or ():
        if not isinstance(ev, dict):
            continue
        rc = ev.get("exit_code")
        if rc is None or int(rc) != 0:
            continue
        if ev.get("tool") == "run_tests":
            return True
        cmd = str(ev.get("command") or "")
        segs = classify_shell_command(cmd)
        if any(seg["kind"] in ("native", "synthetic") for seg in segs):
            return True
    return False


def validate_native_tests_first(
    ignis_state: Optional[Dict[str, Any]],
    repo_profile: Dict[str, Any],
) -> Tuple[bool, List[str]]:
    """Enforce that native repo tests ran before synthetic scripts and finished passing."""
    state = ignis_state if isinstance(ignis_state, dict) else {}
    command_log = state.get("command_log") or []
    if not isinstance(command_log, list):
        command_log = []
    profile = repo_profile if isinstance(repo_profile, dict) else {}
    native_runners = profile.get("native_runners") or []

    ordered_segments: List[Tuple[int, int, str, str, Any, str, bool]] = []
    order_idx = 0
    for entry_idx, entry in enumerate(command_log):
        if not isinstance(entry, dict):
            continue
        cmd = str(entry.get("command") or "")
        rc = entry.get("exit_code")
        seg_list = classify_shell_command(cmd)
        n_segs = len(seg_list)
        for sub_idx, seg_info in enumerate(seg_list):
            ordered_segments.append((
                order_idx,
                entry_idx,
                seg_info["kind"],
                seg_info["segment"],
                rc,
                str(seg_info.get("sep_after") or ""),
                sub_idx + 1 < n_segs,
            ))
            order_idx += 1

    if native_runners:
        native_items = [item for item in ordered_segments if item[2] == "native"]
        synthetic_items = [item for item in ordered_segments if item[2] == "synthetic"]
        reasons: List[str] = []
        if not native_items:
            reasons.append("native_tests_not_run")
        else:
            if synthetic_items and min(s[0] for s in synthetic_items) < min(n[0] for n in native_items):
                reasons.append("synthetic_ran_before_native")
            latest_native = native_items[-1]
            latest_entry_idx = latest_native[1]
            masked = any(
                item[1] == latest_entry_idx and item[5] in (";", "||") and item[6]
                for item in native_items
            )
            if masked:
                reasons.append("native_test_exit_masked")
            latest_rc = latest_native[4]
            if latest_rc is None or int(latest_rc) != 0:
                reasons.append("native_tests_failed")
        return len(reasons) == 0, reasons

    if not command_log:
        return False, ["no_verification_commands_run"]
    has_passing = any(
        isinstance(ev, dict) and ev.get("exit_code") is not None and int(ev["exit_code"]) == 0
        for ev in command_log
    )
    if not has_passing:
        return False, ["verification_commands_failed"]
    return True, []


def build_ignis_prompt(
    *,
    instruction: str,
    atlas_spec: str,
    builder_summary: str,
    repo_profile: Dict[str, Any],
    round_idx: int,
    require_failing_first_proof: bool = True,
    require_go_race: bool = False,
    require_schema_tests: bool = False,
    contract_audit: Optional[Dict[str, Any]] = None,
    edge_signals: Optional[Sequence[str]] = None,
) -> str:
    """Build the Ignis Round-N adversarial prompt enforcing native-first tests & clause traceability."""
    profile = repo_profile if isinstance(repo_profile, dict) else {}
    touched = profile.get("touched_files") or []
    native_runners = profile.get("native_runners") or []
    test_files = profile.get("test_files") or []
    fixture_files = profile.get("fixture_files") or []
    schema_files = profile.get("schema_files") or []
    schema_test_files = profile.get("schema_test_files") or []
    has_go = bool(profile.get("has_go"))
    signaled_bounds = extract_prompt_boundary_signals(instruction, atlas_spec)
    detected_edges = list(edge_signals) if edge_signals is not None else extract_adversarial_edge_signals(
        instruction, atlas_spec, touched
    )

    touched_txt = ", ".join(touched[:25]) if touched else "(none detected)"
    runners_txt = ", ".join(native_runners) if native_runners else "(none detected)"
    tests_preview = ", ".join(test_files[:20]) if test_files else "(none detected)"
    fixtures_preview = ", ".join(fixture_files[:15]) if fixture_files else "(none detected)"
    bounds_txt = ", ".join(signaled_bounds) if signaled_bounds else ", ".join(BOUNDARY_CATEGORIES)

    extra_mandates: List[str] = []
    if require_go_race and has_go and "go test" in native_runners:
        extra_mandates.append(
            "- MANDATORY GO RACE DETECTOR: This is a Go repository. You MUST run `go test -race` "
            "(standalone command, no trailing `;` or `||`) on all touched Go packages and verify exit_code=0 "
            "with ZERO `WARNING: DATA RACE` or `race detected` output before reporting VERDICT: PASS."
        )
    if require_schema_tests and _schema_contract_tests_required(profile):
        extra_mandates.append(
            "- MANDATORY SCHEMA / CONTRACT TEST SUITE: Schema or contract definitions/tests exist in this repo "
            f"(schema tests: {', '.join(schema_test_files[:10])}; schemas: {', '.join(schema_files[:10])}). "
            "You MUST execute those existing schema/CUE/contract test suites and verify exit_code=0!"
        )
    if isinstance(contract_audit, dict) and contract_audit.get("checked"):
        missing_syms = list(contract_audit.get("missing") or [])
        present_syms = list(contract_audit.get("present") or [])
        if missing_syms:
            extra_mandates.append(
                "- CONTRACT-FIRST EXPORTED SYMBOL AUDIT (CRITICAL): The task spec explicitly mentions these "
                f"identifiers that were NOT found in workspace: {', '.join(missing_syms[:16])}. "
                "Verify exact spelling, casing, and exported visibility against the task spec — if any required "
                "public type/constant/method/flag is missing or misnamed, return VERDICT: FAIL with exact symbol names!"
            )
        elif present_syms:
            extra_mandates.append(
                "- CONTRACT-FIRST EXPORTED SYMBOL AUDIT: Verify all spec-referenced identifiers compile and match "
                f"exact signatures/visibility ({', '.join(present_syms[:16])})."
            )
    extra_block = ("\n" + "\n".join(extra_mandates) + "\n") if extra_mandates else ""

    if not require_failing_first_proof:
        edge_checklist = format_adversarial_edge_checklist(detected_edges)
        return (
            f"You are Ignis, the Adversarial QA & Red-Team Verifier of AitherOS (Round {round_idx}).\n"
            "YOUR ONLY MISSION: TRY TO BREAK THE CURRENT IMPLEMENTATION IN THE WORKSPACE.\n"
            "STRICT RULES:\n"
            "1. Do NOT edit or mutate solution files (`git status` on tracked solution files must remain clean; "
            "remove any temporary scratch test files inside the workspace before finishing; NEVER run `git checkout` or `git reset`).\n"
            "2. NATIVE REPO TESTS FIRST, ADVERSARIAL EDGE-CASE SELF-TESTS SECOND:\n"
            "   - FIRST: When native test runners exist, run the repository's native test suite "
            "(e.g. pytest / jest / vitest / mocha / go test -race / cargo test) on touched modules and existing fixtures "
            "as a standalone command (NO trailing `;` or `||`) BEFORE running any /tmp script.\n"
            f"{extra_block}"
            "   - SECOND: After native tests pass, write and execute targeted fresh adversarial edge-case unit tests "
            "(via /tmp/ignis_audit.py or /tmp/ignis_audit.sh) to try to break subtle contracts the existing test suite may not cover.\n"
            f"3. ADVERSARIAL EDGE-CASE CHECKLIST (detected signals: {', '.join(detected_edges) or 'general'}):\n"
            f"{edge_checklist}\n"
            "   Also verify boundary categories where relevant: empty_missing_state, malformed_input, "
            f"tie_breakers, multi_item_mid_stream (detected: {bounds_txt}).\n"
            "4. Emit a concise structured JSON block wrapped in <<CLAUSE_MATRIX>> ... <<CLAUSE_MATRIX>> tags before your verdict:\n"
            "<<CLAUSE_MATRIX>>\n"
            "{\n"
            '  "clauses": [\n'
            "    {\n"
            '      "id": "C1",\n'
            '      "category": "empty_missing_state",\n'
            '      "clause": "Exact behavioral or edge-case requirement",\n'
            '      "test_name": "tests/test_mod.py::test_edge",\n'
            '      "observed_result": "Passed with exact assertion output (exit_code=0)",\n'
            '      "status": "PASS"\n'
            "    }\n"
            "  ],\n"
            '  "native_tests_run": ["pytest -q"],\n'
            '  "fixtures_mirrored": ["tests/fixtures/sample.json"]\n'
            "}\n"
            "<<CLAUSE_MATRIX>>\n"
            "5. End your reply with either:\n"
            "   - 'VERDICT: PASS' ONLY if native tests (incl. `-race` for Go and schema/CUE tests when present) "
            "AND every adversarial edge-case self-test passed with exit_code=0.\n"
            "   - 'VERDICT: FAIL' followed by the EXACT failing checks, tracebacks, symbol mismatches, and root causes.\n\n"
            f"REPO PROFILE:\n"
            f"- TOUCHED FILES: {touched_txt}\n"
            f"- NATIVE TEST RUNNERS: {runners_txt}\n"
            f"- EXISTING TEST & FIXTURE FILES:\n"
            f"  - EXISTING TEST FILES: {tests_preview}\n"
            f"  - EXISTING FIXTURE FILES: {fixtures_preview}\n"
            + (f"  - SCHEMA / CONTRACT TEST FILES: {', '.join(schema_test_files[:10])}\n" if schema_test_files else "")
            + "\n"
            f"TASK:\n{short_text(instruction, 16000)}\n\n"
            f"ATLAS SPEC:\n{short_text(atlas_spec, 12000)}\n\n"
            f"BUILDER SUMMARY:\n{short_text(builder_summary, 8000)}"
        )

    return (
        f"You are Ignis, the Adversarial QA & Red-Team Verifier of AitherOS (Round {round_idx}).\n"
        "YOUR ONLY MISSION: TRY TO BREAK THE CURRENT IMPLEMENTATION IN THE WORKSPACE.\n"
        "STRICT RULES:\n"
        "1. Do NOT edit or mutate solution files (`git status` on tracked solution files must remain clean).\n"
        "2. NATIVE REPO TESTS FIRST, SYNTHETIC SECOND:\n"
        "   - FIRST: When native test runners exist, run the repository's native test suite BEFORE running any /tmp script.\n"
        f"{extra_block}"
        "   - SECOND: Execute /tmp/ignis_audit.py (or /tmp/ignis_audit.sh) as a supplementary adversarial probe.\n"
        "3. Emit a structured JSON block wrapped in <<CLAUSE_MATRIX>> ... <<CLAUSE_MATRIX>> tags before your final verdict.\n"
        "4. End your reply with 'VERDICT: PASS' ONLY if native tests and every clause check passed with exit_code=0, otherwise 'VERDICT: FAIL'.\n\n"
        f"REPO PROFILE:\n"
        f"- TOUCHED FILES: {touched_txt}\n"
        f"- NATIVE TEST RUNNERS: {runners_txt}\n"
        f"- EXISTING TEST FILES: {tests_preview}\n"
        f"- EXISTING FIXTURE FILES: {fixtures_preview}\n\n"
        f"TASK:\n{short_text(instruction, 16000)}\n\n"
        f"ATLAS SPEC:\n{short_text(atlas_spec, 12000)}\n\n"
        f"BUILDER SUMMARY:\n{short_text(builder_summary, 8000)}"
    )


_PARTIAL_FAILURE_OUTPUT_RE = re.compile(
    r"(?:"
    r"\b[1-9]\d*\s+failed\b"
    r"|Test\s+Suites:\s*[1-9]\d*\s+failed"
    r"|Tests:\s*[1-9]\d*\s+failed"
    r"|---\s*FAIL:\s*\S+"
    r"|\bFAILURES:\s*[1-9]\d*\b"
    r"|\b[1-9]\d*\s+failing\b"
    r"|\bERRORS?\s*=\s*[1-9]\d*\b"
    r")",
    re.IGNORECASE,
)


def detect_partial_verifier_signals(
    ignis_reply: str,
    ignis_state: Optional[Dict[str, Any]],
    repo_profile: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, List[str]]:
    """Detect failed/partial verifier signals or un-run repo test suites."""
    reasons: List[str] = []
    txt = ignis_reply or ""
    upper = txt.upper()
    state = ignis_state if isinstance(ignis_state, dict) else {}
    profile = repo_profile if isinstance(repo_profile, dict) else {}

    if "VERDICT: PARTIAL" in upper or "PARTIAL PASS" in upper:
        reasons.append("partial_verdict_reported")

    cmd_outputs = state.get("command_outputs")
    if isinstance(cmd_outputs, list) and cmd_outputs:
        native_entries = [
            ev for ev in cmd_outputs
            if isinstance(ev, dict)
            and any(seg["kind"] == "native" for seg in classify_shell_command(str(ev.get("command") or "")))
        ]
        if native_entries:
            latest = native_entries[-1]
            rc = latest.get("exit_code")
            out_txt = str(latest.get("output") or "")
            if rc is not None and int(rc) != 0:
                reasons.append("latest_native_test_nonzero")
            elif _PARTIAL_FAILURE_OUTPUT_RE.search(out_txt):
                reasons.append("partial_native_test_failure_in_output")
        elif profile.get("native_runners"):
            has_native_in_log = any(
                isinstance(ev, dict)
                and any(seg["kind"] == "native" for seg in classify_shell_command(str(ev.get("command") or "")))
                for ev in (state.get("command_log") or [])
            )
            if not has_native_in_log:
                reasons.append("unrun_native_test_suite")

    return len(reasons) == 0, reasons


def format_failing_test_handoff(
    ignis_state: Optional[Dict[str, Any]],
    demi_state: Optional[Dict[str, Any]] = None,
    repo_profile: Optional[Dict[str, Any]] = None,
    *,
    max_chars: int = 8000,
) -> str:
    """Build a concise verbatim failing-test output block for Closer escalation."""
    sections: List[str] = []
    profile = repo_profile if isinstance(repo_profile, dict) else {}
    native_runners = list(profile.get("native_runners") or [])
    test_files = list(profile.get("test_files") or [])

    def _collect_entries(st: Optional[Dict[str, Any]], label: str) -> List[str]:
        if not isinstance(st, dict):
            return []
        outs = st.get("command_outputs")
        if not isinstance(outs, list) or not outs:
            return []
        picked: List[Dict[str, Any]] = []
        for ev in outs:
            if not isinstance(ev, dict):
                continue
            rc = ev.get("exit_code")
            cmd = str(ev.get("command") or "")
            is_native = any(seg["kind"] == "native" for seg in classify_shell_command(cmd))
            if (rc is not None and int(rc) != 0) or is_native:
                picked.append(ev)
        if not picked:
            picked = [ev for ev in outs[-3:] if isinstance(ev, dict)]
        blocks: List[str] = []
        for ev in picked[-5:]:
            cmd = str(ev.get("command") or "")
            rc = ev.get("exit_code")
            out = str(ev.get("output") or "").strip()
            blocks.append(
                f"[{label} | exit_code={rc}] $ {cmd}\n"
                f"{short_text(out, 1800) if out else '(no output)'}"
            )
        return blocks

    ignis_blocks = _collect_entries(ignis_state, "ignis")
    if ignis_blocks:
        sections.extend(ignis_blocks)
    else:
        demi_blocks = _collect_entries(demi_state, "demiurge")
        if demi_blocks:
            sections.extend(demi_blocks)

    ignis_log = (ignis_state or {}).get("command_log") if isinstance(ignis_state, dict) else []
    native_ran = any(
        isinstance(ev, dict)
        and any(seg["kind"] == "native" for seg in classify_shell_command(str(ev.get("command") or "")))
        for ev in (ignis_log or [])
    )
    if native_runners and not native_ran:
        tests_hint = ", ".join(test_files[:10]) if test_files else "(discover under test/ or tests/)"
        sections.append(
            f"[UN-RUN NATIVE TEST SUITE] Repo has native runners {native_runners} "
            f"(tests: {tests_hint}) that did NOT complete in Ignis — run the native test suite "
            "on touched modules FIRST and fix every failure before finishing."
        )

    if not sections:
        return ""
    return short_text("\n\n".join(sections), max_chars)


ADVERSARIAL_EDGE_CATEGORIES: Tuple[str, ...] = (
    "byte_crlf_fidelity",
    "async_promise_cleanup",
    "mime_header_preservation",
    "error_timeout_policy_matrix",
    "alias_table_boundary_inputs",
    "concurrency_race_safety",
    "public_contract_schema",
)

_ADVERSARIAL_EDGE_PATTERNS: Dict[str, re.Pattern[str]] = {
    "byte_crlf_fidelity": re.compile(
        r"\b(?:crlf|multipart|boundary|binary|byte[s]?|newline|line[- ]ending|wire[- ]format|"
        r"serializ\w+|encoding|utf-?8|marc|record|fixture|delimiter|whitespace)\b|\\r\\n",
        re.IGNORECASE,
    ),
    "async_promise_cleanup": re.compile(
        r"\b(?:async|await|promise|cleanup|teardown|waituntil|timer|callback|event[- ]loop|"
        r"process|signal|debounce|throttle|playback|chunk|seek|skip|retry|retries|loading)\b",
        re.IGNORECASE,
    ),
    "mime_header_preservation": re.compile(
        r"\b(?:mime|content[- ]type|header[s]?|png|jpeg|jpg|webp|svg|image|artwork|resize|"
        r"media[- ]type|http[- ]header|metadata)\b",
        re.IGNORECASE,
    ),
    "error_timeout_policy_matrix": re.compile(
        r"\b(?:timeout|policy|warn|ignore|fallback|retry|exception|error[- ]handling|"
        r"on[-_]?error|mode|enum|branch|exit[- ]code)\b",
        re.IGNORECASE,
    ),
    "alias_table_boundary_inputs": re.compile(
        r"\b(?:alias|lookup|mapping|table|language|locale|abbrev|unicode|kernel|version|"
        r"empty|missing|malformed|tie[- ]?breaker|mid[- ]?stream|edge[- ]?case)\b",
        re.IGNORECASE,
    ),
    "concurrency_race_safety": re.compile(
        r"\b(?:race|goroutine|concurrent|concurrency|mutex|rwmutex|lock|atomic|channel|"
        r"thread[- ]?safe|parallel|shared[- ]?state|cache)\b",
        re.IGNORECASE,
    ),
    "public_contract_schema": re.compile(
        r"\b(?:schema|cue|proto|openapi|swagger|exported|constant|enum|interface|"
        r"struct|type|contract|api|signature|validation|credential|auth)\b",
        re.IGNORECASE,
    ),
}

_ADVERSARIAL_EDGE_GUIDANCE: Dict[str, str] = {
    "byte_crlf_fidelity": (
        "Byte/CRLF & Wire Fidelity: verify exact byte-for-byte output, CRLF (`\\r\\n`) vs LF "
        "delimiters, trailing separators, and binary/structured serialization fixtures."
    ),
    "async_promise_cleanup": (
        "Async/Promise Awaits & Cleanup Timing: verify every async helper is awaited (no leaked "
        "Promise objects), async state transitions/seeks invoke target handlers, and cleanup/teardown "
        "completes deterministically within tight timeouts (`waitUntil`, deleted resource counts)."
    ),
    "mime_header_preservation": (
        "MIME/Header & Format Preservation: verify original format/MIME type (e.g. PNG vs JPEG, "
        "Content-Type, response headers) is preserved across transforms and resizing."
    ),
    "error_timeout_policy_matrix": (
        "Full Error/Timeout Policy Branch Matrix: test EVERY configured mode/policy branch "
        "(e.g. warn/error/ignore/default/None) and verify no unhandled exception escapes."
    ),
    "alias_table_boundary_inputs": (
        "Alias/Lookup Tables & Boundary Inputs: test edge/alias/unicode/non-canonical entries, "
        "empty/missing states, malformed inputs, ordering/tie-breakers, and multi-item streams."
    ),
    "concurrency_race_safety": (
        "Concurrency & Race Safety: exercise concurrent callers/goroutines and run `go test -race` "
        "(or thread-stress tests) to prove zero data races or shared-map/cache mutations."
    ),
    "public_contract_schema": (
        "Public Exported Contract & Schema Validation: verify all spec-named exported symbols, "
        "constants, types, and schema/CUE/OpenAPI validators compile and pass strictly."
    ),
}


def _normalize_edge_category(category: str) -> str:
    norm = re.sub(r"[\s-]+", "_", (category or "").strip().lower())
    if norm in ADVERSARIAL_EDGE_CATEGORIES:
        return norm
    if any(k in norm for k in ("byte", "crlf", "wire", "binary", "multipart")):
        return "byte_crlf_fidelity"
    if any(k in norm for k in ("async", "promise", "cleanup", "teardown", "wait")):
        return "async_promise_cleanup"
    if any(k in norm for k in ("mime", "header", "png", "image", "content_type")):
        return "mime_header_preservation"
    if any(k in norm for k in ("timeout", "policy", "error_matrix", "branch")):
        return "error_timeout_policy_matrix"
    if any(k in norm for k in ("alias", "lookup", "table", "edge", "boundary")):
        return "alias_table_boundary_inputs"
    if any(k in norm for k in ("race", "concurren", "lock", "mutex", "thread")):
        return "concurrency_race_safety"
    if any(k in norm for k in ("contract", "schema", "cue", "symbol", "export")):
        return "public_contract_schema"
    return norm


def extract_adversarial_edge_signals(
    instruction: str,
    atlas_spec: str = "",
    touched_files: Sequence[str] = (),
) -> List[str]:
    """Detect general high-risk engineering edge-case surfaces from task spec + touched files."""
    combined = f"{instruction or ''}\n{atlas_spec or ''}\n{' '.join(str(p) for p in (touched_files or ()))}"
    hits = [cat for cat in ADVERSARIAL_EDGE_CATEGORIES if _ADVERSARIAL_EDGE_PATTERNS[cat].search(combined)]
    if any(str(p).lower().endswith(".go") for p in (touched_files or ())):
        if "concurrency_race_safety" not in hits:
            hits.append("concurrency_race_safety")
    if any(str(p).lower().endswith((".cue", ".proto", ".schema.json")) for p in (touched_files or ())):
        if "public_contract_schema" not in hits:
            hits.append("public_contract_schema")
    return hits


def format_adversarial_edge_checklist(edge_signals: Sequence[str]) -> str:
    """Format a concise, general adversarial edge-case self-test checklist."""
    chosen = [cat for cat in edge_signals if cat in _ADVERSARIAL_EDGE_GUIDANCE]
    if not chosen:
        chosen = [
            "byte_crlf_fidelity",
            "async_promise_cleanup",
            "error_timeout_policy_matrix",
            "alias_table_boundary_inputs",
            "public_contract_schema",
        ]
    return "\n".join(f"   - [{cat}] {_ADVERSARIAL_EDGE_GUIDANCE[cat]}" for cat in chosen[:6])


_GO_RACE_OUTPUT_RE = re.compile(
    r"(?:WARNING:\s*DATA\s+RACE|race\s+detected\s+during\s+execution|FAIL:\s*.*race\s+detected)",
    re.IGNORECASE,
)


def _is_go_test_race_segment(segment: str) -> bool:
    tokens = _tokenize_segment(segment)
    if len(tokens) < 2:
        return False
    exe_base = PurePosixPath(tokens[0]).name.lower()
    if exe_base != "go" or tokens[1] != "test":
        return False
    return any(tok in ("-race", "--race") or tok.startswith("-race=") for tok in tokens[2:])


def has_passing_go_race_test(state: Optional[Dict[str, Any]]) -> bool:
    """Return True iff ``state`` records a passing ``go test -race`` run with zero race warnings."""
    if not isinstance(state, dict):
        return False
    cmd_log = state.get("command_log") or []
    cmd_outs = state.get("command_outputs") or []
    race_entries: List[Tuple[int, int, str, bool]] = []
    for idx, ev in enumerate(cmd_log):
        if not isinstance(ev, dict):
            continue
        cmd = str(ev.get("command") or "")
        rc = ev.get("exit_code")
        segs = classify_shell_command(cmd)
        n_segs = len(segs)
        for sub_idx, seg_info in enumerate(segs):
            if seg_info["kind"] == "native" and _is_go_test_race_segment(seg_info["segment"]):
                masked = seg_info.get("sep_after") in (";", "||") and (sub_idx + 1 < n_segs)
                race_entries.append((idx, -1 if rc is None else int(rc), cmd, masked))
    if not race_entries:
        return False
    latest_idx, latest_rc, _, latest_masked = race_entries[-1]
    if latest_masked or latest_rc != 0:
        return False
    for ev in cmd_outs:
        if not isinstance(ev, dict):
            continue
        cmd = str(ev.get("command") or "")
        if any(_is_go_test_race_segment(s["segment"]) for s in classify_shell_command(cmd)):
            if _GO_RACE_OUTPUT_RE.search(str(ev.get("output") or "")):
                return False
    return latest_idx >= 0


def validate_go_race_tests(
    ignis_state: Optional[Dict[str, Any]],
    repo_profile: Optional[Dict[str, Any]],
) -> Tuple[bool, List[str]]:
    """Enforce mandatory ``go test -race`` execution and zero data races on Go repositories."""
    profile = repo_profile if isinstance(repo_profile, dict) else {}
    native_runners = profile.get("native_runners") or []
    if not profile.get("has_go") or "go test" not in native_runners:
        return True, []

    state = ignis_state if isinstance(ignis_state, dict) else {}
    command_log = state.get("command_log") or []
    if not isinstance(command_log, list):
        command_log = []

    race_runs: List[Tuple[int, Any, bool]] = []
    for entry_idx, entry in enumerate(command_log):
        if not isinstance(entry, dict):
            continue
        cmd = str(entry.get("command") or "")
        rc = entry.get("exit_code")
        segs = classify_shell_command(cmd)
        n_segs = len(segs)
        for sub_idx, seg_info in enumerate(segs):
            if seg_info["kind"] == "native" and _is_go_test_race_segment(seg_info["segment"]):
                masked = seg_info.get("sep_after") in (";", "||") and (sub_idx + 1 < n_segs)
                race_runs.append((entry_idx, rc, masked))

    if not race_runs:
        return False, ["missing_go_race_test"]

    reasons: List[str] = []
    _, latest_rc, latest_masked = race_runs[-1]
    if latest_masked:
        reasons.append("go_race_exit_masked")
    if latest_rc is None or int(latest_rc) != 0:
        reasons.append("go_race_detected")

    cmd_outputs = state.get("command_outputs") or []
    if isinstance(cmd_outputs, list):
        for ev in cmd_outputs:
            if not isinstance(ev, dict):
                continue
            cmd = str(ev.get("command") or "")
            if any(_is_go_test_race_segment(s["segment"]) for s in classify_shell_command(cmd)):
                if _GO_RACE_OUTPUT_RE.search(str(ev.get("output") or "")):
                    if "go_race_detected" not in reasons:
                        reasons.append("go_race_detected")
    return len(reasons) == 0, reasons


_SCHEMA_TOUCH_KEYWORDS = (
    "schema", "cue", "config", "spec", "proto", "openapi",
    "swagger", "types", "auth", "api", "rpc",
)


def _schema_contract_tests_required(repo_profile: Optional[Dict[str, Any]]) -> bool:
    profile = repo_profile if isinstance(repo_profile, dict) else {}
    schema_tests = profile.get("schema_test_files") or []
    if not schema_tests:
        return False
    touched = profile.get("touched_files") or []
    if not touched:
        return False
    schema_dirs = {
        str(PurePosixPath(p).parent).lower()
        for p in (list(profile.get("schema_files") or []) + list(schema_tests))
    }
    for raw_t in touched:
        low_t = str(raw_t).lower()
        t_dir = str(PurePosixPath(raw_t).parent).lower()
        if low_t.endswith((".cue", ".proto", ".graphql", ".gql", ".schema.json")):
            return True
        if any(kw in low_t for kw in _SCHEMA_TOUCH_KEYWORDS):
            return True
        if any(t_dir == sd or t_dir.startswith(sd + "/") or sd.startswith(t_dir + "/") for sd in schema_dirs if sd and sd != "."):
            return True
    return False


def _command_covers_schema_tests(command: str, schema_test_files: Sequence[str]) -> bool:
    low = (command or "").lower()
    if re.search(r"\bgo\s+test\b[^\n]*\./\.\.\.", low):
        return True
    if re.search(r"\b(?:cue|schema|contract|openapi|swagger|proto)\b", low):
        return True
    if re.search(r"\b(?:pytest|npm\s+test|npm\s+run\s+test|make\s+test|cargo\s+test)\b", low):
        tokens = _tokenize_segment(command)
        has_narrow_path = any(
            ("/" in t or t.endswith((".py", ".ts", ".js", ".go")))
            and not any(k in t.lower() for k in ("cue", "schema", "contract", "openapi", "swagger", "proto"))
            for t in tokens[1:]
            if not t.startswith("-")
        )
        if not has_narrow_path:
            return True
    for stf in schema_test_files:
        p = PurePosixPath(stf)
        if p.name.lower() in low:
            return True
        parent_str = str(p.parent).lower()
        if parent_str and parent_str != "." and parent_str in low:
            return True
    return False


def validate_schema_contract_tests(
    ignis_state: Optional[Dict[str, Any]],
    repo_profile: Optional[Dict[str, Any]],
) -> Tuple[bool, List[str]]:
    """Require existing schema/CUE/contract tests to run when schemas/configs/types change."""
    profile = repo_profile if isinstance(repo_profile, dict) else {}
    if not _schema_contract_tests_required(profile):
        return True, []
    schema_tests = list(profile.get("schema_test_files") or [])
    state = ignis_state if isinstance(ignis_state, dict) else {}
    command_log = state.get("command_log") or []
    if not isinstance(command_log, list):
        command_log = []

    covered_runs: List[Any] = []
    for entry in command_log:
        if not isinstance(entry, dict):
            continue
        cmd = str(entry.get("command") or "")
        rc = entry.get("exit_code")
        for seg_info in classify_shell_command(cmd):
            if seg_info["kind"] == "native" and _command_covers_schema_tests(seg_info["segment"], schema_tests):
                covered_runs.append(rc)
    if not covered_runs:
        return False, ["schema_contract_tests_not_run"]
    if covered_runs[-1] is None or int(covered_runs[-1]) != 0:
        return False, ["schema_contract_tests_failed"]
    return True, []


_SPEC_SYMBOL_STOPWORDS = frozenset({
    "true", "false", "null", "none", "error", "errors", "string", "bool", "boolean",
    "integer", "float", "number", "object", "array", "list", "dict", "slice", "bytes",
    "pass", "fail", "todo", "fixme", "note", "http", "https", "json", "yaml", "toml",
    "html", "utf8", "ascii", "bash", "python", "python3", "pytest", "jest", "mocha",
    "vitest", "cargo", "make", "node", "golang", "rust", "linux", "docker", "podman",
    "head", "main", "master", "develop", "origin", "index", "readme", "license",
    "default", "value", "values", "config", "options", "params", "result", "output",
    "input", "request", "response", "status", "message", "header", "headers", "body",
})

_FILE_EXT_RE = re.compile(
    r"\.(?:py|go|ts|tsx|js|jsx|mjs|cjs|rs|c|h|cpp|hpp|java|rb|sh|md|txt|json|ya?ml|toml|cue|proto|xml|html|css|png|jpe?g|webp|svg|lock|ini|cfg)$",
    re.IGNORECASE,
)


def extract_spec_contract_symbols(
    instruction: str,
    atlas_spec: str = "",
    *,
    max_symbols: int = 24,
) -> List[str]:
    """Extract backtick-quoted public/contract identifiers named in the task specification."""
    combined = f"{instruction or ''}\n{atlas_spec or ''}"
    found_priority: List[str] = []
    found_secondary: List[str] = []
    seen: set[str] = set()

    for m in re.finditer(r"`([^`\n]{3,90})`", combined):
        raw = m.group(1).strip()
        if not raw or any(ch in raw for ch in (" ", "\t", "/", "\\", ":", "=", "{", "}", "[", "]", ";", "|", ">", "<")):
            continue
        if raw.startswith(("-", ".", "~", "$", "@", "#")):
            continue
        if _FILE_EXT_RE.search(raw):
            continue
        cand = raw[:-2] if raw.endswith("()") else raw
        if "." in cand:
            parts = [p for p in cand.split(".") if p]
            if not parts:
                continue
            cand = parts[-1]
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{3,64}", cand):
            continue
        low = cand.lower()
        if low in _SPEC_SYMBOL_STOPWORDS or re.fullmatch(r"req[_-]?\d+", low):
            continue
        if cand in seen:
            continue
        seen.add(cand)
        is_pascal = bool(re.match(r"^[A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]*)+$", cand))
        is_upper_snake = bool(re.match(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$", cand))
        is_camel = bool(re.match(r"^[a-z]+[A-Z][A-Za-z0-9]*$", cand))
        is_snake = "_" in cand and not cand.startswith("_")
        if is_pascal or is_upper_snake:
            found_priority.append(cand)
        elif is_camel or is_snake:
            found_secondary.append(cand)

    return (found_priority + found_secondary)[:max(1, int(max_symbols))]


async def probe_contract_symbols_in_workspace(
    target: Any,
    symbols: Sequence[str],
    *,
    work_dir: str = "/app",
) -> Dict[str, Any]:
    """Check in one fast read-only probe which spec-named identifiers exist in workspace."""
    clean_syms = [str(s).strip() for s in (symbols or ()) if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{2,64}", str(s).strip())][:24]
    if not clean_syms:
        return {"checked": [], "present": [], "missing": [], "probe_ok": True}

    syms_json = json.dumps(clean_syms)
    py_script = (
        "import json, os, re, sys\n"
        "syms = json.loads(sys.argv[1])\n"
        "skip = {'.git','node_modules','vendor','target','__pycache__','.venv','venv','dist','build'}\n"
        "exts = ('.py','.go','.ts','.tsx','.js','.jsx','.mjs','.cjs','.rs','.c','.h','.cpp','.hpp','.cue','.proto')\n"
        "remaining = {s: re.compile(r'\\b' + re.escape(s) + r'\\b') for s in syms}\n"
        "present = set()\n"
        "for dp, dns, fns in os.walk('.'):\n"
        "    dns[:] = [d for d in dns if d not in skip]\n"
        "    if not remaining:\n"
        "        break\n"
        "    for fn in fns:\n"
        "        if not fn.endswith(exts):\n"
        "            continue\n"
        "        fp = os.path.join(dp, fn)\n"
        "        try:\n"
        "            txt = open(fp, 'r', errors='ignore').read()\n"
        "        except Exception:\n"
        "            continue\n"
        "        hit = [s for s, pat in remaining.items() if pat.search(txt)]\n"
        "        for s in hit:\n"
        "            present.add(s)\n"
        "            del remaining[s]\n"
        "        if not remaining:\n"
        "            break\n"
        "print('__CAI_SYM_AUDIT__')\n"
        "print(json.dumps({'present': [s for s in syms if s in present], 'missing': [s for s in syms if s not in present]}))\n"
    )
    cmd = f"python3 -c {shlex.quote(py_script)} {shlex.quote(syms_json)}"
    rc, out = await exec_on_target(target, cmd, work_dir=work_dir, timeout=25)
    if rc != 0 or "__CAI_SYM_AUDIT__" not in (out or ""):
        return {"checked": clean_syms, "present": [], "missing": [], "probe_ok": False}
    tail = (out or "").split("__CAI_SYM_AUDIT__", 1)[1].strip()
    try:
        parsed = json.loads(tail.splitlines()[0].strip())
        present = [str(s) for s in (parsed.get("present") or [])]
        missing = [str(s) for s in (parsed.get("missing") or [])]
        return {"checked": clean_syms, "present": present, "missing": missing, "probe_ok": True}
    except Exception:
        return {"checked": clean_syms, "present": [], "missing": [], "probe_ok": False}
