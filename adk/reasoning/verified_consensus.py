"""Execution-Verified Parallel Consensus + Quantitative Grounding.

Single source of truth for ``adk.reasoning.verified_consensus`` (standalone &
moat-clean for ``pip install awdk``; ``sympy`` and ``z3-solver`` are optional).

Provenance (MIT):
    Adapted from Ash Hart's Cortheon v2 (``ashhart/Cortheon``, commit
    ``a111aa000d2a3d0b5886188e63dc2ea48edfd317``, MIT License — ``flash_forge/reason_forge.py``,
    ``flash_forge/sandbox.py``, and ``flash_forge/think_forge.py``).

Key adaptations:
  * **Per-slot isolated ``httpx.AsyncClient``:** cancelling lagging GPU slots on
    ``FIRST_COMPLETED`` 2-of-N early-abort closes only that slot's TCP socket so
    ``llama-server`` / ``vLLM`` aborts decoding without poisoning any shared keep-alive
    pool.
  * **Bug fix:** calls ``_answers_equivalent()`` consistently in every path (fixing
    Cortheon's live ``NameError: answers_equivalent`` when the analytical stream
    completes before 2 PAL streams agree).
  * **Optional ``sympy`` / ``z3``:** degrades cleanly to stdlib ``fractions`` +
    safe AST numeric evaluation when ``sympy`` or ``z3-solver`` is not installed.
  * **Scrubbed-env subprocess runner:** ``start_new_session=True`` + ``os.killpg`` on
    timeout with a strict environment allowlist (never leaks host secrets).
  * **``VerifiedConsensusBackend``:** implements :class:`adk.core.model.ModelBackend`.
"""

from __future__ import annotations

import ast
import asyncio
import logging
import math
import operator
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

try:
    import sympy as _sp  # type: ignore[import-not-found]
except ImportError:
    _sp = None

from adk.core.model import Message, ModelResponse

logger = logging.getLogger("adk.reasoning.verified_consensus")

ALLOWED_ENV_KEYS: Tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "TERM",
    "USER",
)

# ---------------------------------------------------------------------------
# Scrubbed-env subprocess Python sandbox
# ---------------------------------------------------------------------------


@dataclass
class SandboxResult:
    ok: bool
    stdout: str = ""
    stderr: str = ""
    returncode: int = -1
    timed_out: bool = False
    error: Optional[str] = None
    duration_ms: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def scrubbed_env() -> Dict[str, str]:
    """Return a minimal environment containing only allowlisted keys."""
    env = {k: os.environ[k] for k in ALLOWED_ENV_KEYS if k in os.environ}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_python_sandbox(code: str, *, timeout_s: float = 10.0) -> SandboxResult:
    """Execute ``code`` in a scrubbed-env subprocess with process-group kill on timeout."""
    t0 = time.monotonic()
    if not (code or "").strip():
        return SandboxResult(ok=False, error="empty code block")
    try:
        ast.parse(code)
    except SyntaxError as exc:
        return SandboxResult(ok=False, error=f"SyntaxError: {exc}")

    with tempfile.TemporaryDirectory(prefix="adk_vc_") as td:
        script = Path(td) / "solve.py"
        script.write_text(code, encoding="utf-8")
        proc: Optional[subprocess.Popen[str]] = None
        try:
            proc = subprocess.Popen(
                [sys.executable, str(script)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=td,
                env=scrubbed_env(),
                start_new_session=True,
            )
            stdout, stderr = proc.communicate(timeout=timeout_s)
            dur = round((time.monotonic() - t0) * 1000.0, 2)
            ok = proc.returncode == 0
            return SandboxResult(
                ok=ok,
                stdout=(stdout or "")[:8000],
                stderr=(stderr or "")[:4000],
                returncode=proc.returncode,
                timed_out=False,
                error=None if ok else (stderr.strip().splitlines()[-1] if stderr.strip() else f"exit {proc.returncode}"),
                duration_ms=dur,
            )
        except subprocess.TimeoutExpired:
            if proc is not None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            dur = round((time.monotonic() - t0) * 1000.0, 2)
            return SandboxResult(
                ok=False,
                timed_out=True,
                error=f"timeout after {timeout_s:.1f}s",
                duration_ms=dur,
            )
        except Exception as exc:
            dur = round((time.monotonic() - t0) * 1000.0, 2)
            return SandboxResult(ok=False, error=f"{type(exc).__name__}: {exc}", duration_ms=dur)


async def arun_python_sandbox(code: str, *, timeout_s: float = 10.0) -> SandboxResult:
    return await asyncio.to_thread(run_python_sandbox, code, timeout_s=timeout_s)


_CODE_FENCE_RE = re.compile(r"```(?:python|py)?\s*\n([\s\S]*?)```", re.IGNORECASE)


def extract_python_blocks(text: str) -> List[str]:
    """Extract AST-valid Python code blocks from an LLM response."""
    blocks: List[str] = []
    for match in _CODE_FENCE_RE.finditer(text or ""):
        candidate = match.group(1).strip()
        if not candidate:
            continue
        try:
            ast.parse(candidate)
            blocks.append(candidate)
        except SyntaxError:
            continue
    return blocks


# ---------------------------------------------------------------------------
# Canonical answer extraction, normalization & equivalence clustering
# ---------------------------------------------------------------------------


def _get_sympy() -> Any:
    """Return ``sympy`` module if available and not blocked in ``sys.modules``."""
    if "sympy" in sys.modules:
        return sys.modules["sympy"]
    return _sp


def _extract_boxed(text: str) -> Optional[str]:
    """Extract the last ``\\boxed{...}`` expression, supporting nested braces."""
    idx = text.rfind("\\boxed{")
    if idx == -1:
        return None
    i = idx + len("\\boxed{")
    depth = 1
    out: List[str] = []
    while i < len(text) and depth > 0:
        ch = text[i]
        if ch == "{":
            depth += 1
            out.append(ch)
        elif ch == "}":
            depth -= 1
            if depth > 0:
                out.append(ch)
        else:
            out.append(ch)
        i += 1
    return "".join(out).strip() if depth == 0 else None


def _latex_to_expr(s: str) -> str:
    """Convert common LaTeX math constructs into SymPy/Fraction-parseable syntax."""
    s = (s or "").strip()
    if s.startswith("$$") and s.endswith("$$"):
        s = s[2:-2].strip()
    elif s.startswith("$") and s.endswith("$"):
        s = s[1:-1].strip()
    boxed = _extract_boxed(s)
    if boxed is not None:
        s = boxed
    s = s.replace("\\left", "").replace("\\right", "")
    s = s.replace("\\cdot", "*").replace("\\times", "*").replace("\\div", "/")
    s = s.replace("\\pi", "pi").replace("\\infty", "oo")
    frac_re = re.compile(r"\\[dt]?frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}")
    for _ in range(6):
        ns = frac_re.sub(r"((\1)/(\2))", s)
        if ns == s:
            break
        s = ns
    sqrt_re = re.compile(r"\\sqrt\s*\{([^{}]+)\}")
    for _ in range(4):
        ns = sqrt_re.sub(r"sqrt(\1)", s)
        if ns == s:
            break
        s = ns
    s = re.sub(r"(?<=\d),(?=\d{3}\b)", "", s)
    s = s.replace("^", "**")
    s = s.strip().rstrip(".,;:")
    return s


def extract_final_answer(text: str, *, from_stdout: bool = False) -> str:
    """Extract the final answer string from stdout or analytical prose."""
    raw = (text or "").strip()
    if not raw:
        return ""
    m_all = list(re.finditer(r"(?im)^\s*(?:FINAL[_ ]ANSWER|ANSWER)\s*[:=]\s*(.+?)\s*$", raw))
    if m_all:
        return m_all[-1].group(1).strip()
    if from_stdout:
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        return lines[-1] if lines else ""
    boxed = _extract_boxed(raw)
    if boxed is not None:
        return boxed
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def _try_fraction(expr: str) -> Optional[Fraction]:
    s = expr.strip()
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        balanced = True
        for idx, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(s) - 1:
                    balanced = False
                    break
        if balanced and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    m = re.fullmatch(r"\(?\s*([+-]?\d+)\s*\)?\s*/\s*\(?\s*([+-]?\d+)\s*\)?", s)
    if m:
        denom = int(m.group(2))
        if denom != 0:
            return Fraction(int(m.group(1)), denom)
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", s):
        try:
            return Fraction(s)
        except Exception:
            return None
    return None


_SAFE_BINOPS: Dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: operator.pow,
}
_SAFE_UNARYOPS: Dict[type, Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_SAFE_FUNCS: Dict[str, Callable[[float], float]] = {
    "sqrt": math.sqrt,
    "abs": abs,
}
_SAFE_CONSTS: Dict[str, float] = {
    "pi": math.pi,
    "e": math.e,
}


def _safe_eval_numeric(expr: str) -> Optional[float]:
    """Evaluate a pure constant arithmetic expression safely via ``ast`` (no SymPy required)."""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def _eval(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name) and node.id in _SAFE_CONSTS:
            return _SAFE_CONSTS[node.id]
        if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARYOPS:
            return float(_SAFE_UNARYOPS[type(node.op)](_eval(node.operand)))
        if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BINOPS:
            left, right = _eval(node.left), _eval(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 1000:
                raise ValueError("exponent too large")
            return float(_SAFE_BINOPS[type(node.op)](left, right))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _SAFE_FUNCS
            and len(node.args) == 1
            and not node.keywords
        ):
            return float(_SAFE_FUNCS[node.func.id](_eval(node.args[0])))
        raise ValueError("unsupported AST node")

    try:
        val = _eval(tree)
        return val if math.isfinite(val) else None
    except Exception:
        return None


def _try_sympy(expr: str) -> Any:
    sp = _get_sympy()
    if sp is None:
        return None
    try:
        val = sp.sympify(expr, locals={"pi": sp.pi, "e": sp.E, "sqrt": sp.sqrt, "oo": sp.oo})
        return sp.simplify(val)
    except Exception:
        return None


def normalize_answer(raw: str) -> str:
    """Canonicalize an answer to an exact Fraction/int, simplified SymPy expr, or clean text."""
    expr = _latex_to_expr(raw)
    if not expr:
        return ""
    frac = _try_fraction(expr)
    if frac is not None:
        if frac.denominator == 1:
            return str(frac.numerator)
        if frac.denominator <= 10**6:
            return f"{frac.numerator}/{frac.denominator}"
        return str(float(frac))
    sym = _try_sympy(expr)
    if sym is not None:
        sp = _get_sympy()
        try:
            if sym.is_Integer:
                return str(int(sym))
            if sym.is_Rational:
                return f"{sym.p}/{sym.q}" if sym.q != 1 else str(sym.p)
            return str(sp.nsimplify(sym) if (sp is not None and not sym.free_symbols and sym.is_Float) else sym)
        except Exception:
            return str(sym)
    return re.sub(r"\s+", " ", expr).strip().lower()


def _to_float(expr: str) -> Optional[float]:
    frac = _try_fraction(expr)
    if frac is not None:
        return float(frac)
    sym = _try_sympy(expr)
    if sym is not None:
        try:
            return float(sym.evalf())
        except Exception:
            return None
    val = _safe_eval_numeric(expr)
    if val is not None:
        return val
    try:
        return float(expr)
    except Exception:
        return None


def _answers_equivalent(a: str, b: str, *, rel_tol: float = 1e-9, abs_tol: float = 1e-9) -> bool:
    """Return True iff answers ``a`` and ``b`` are mathematically or canonically equivalent."""
    ea = _latex_to_expr(a)
    eb = _latex_to_expr(b)
    if not ea or not eb:
        return False
    na = normalize_answer(ea)
    nb = normalize_answer(eb)
    if na == nb:
        return True
    fa, fb = _try_fraction(ea), _try_fraction(eb)
    if fa is not None and fb is not None:
        if fa == fb:
            return True
        if math.isclose(float(fa), float(fb), rel_tol=rel_tol, abs_tol=abs_tol):
            return True
        return False
    sp = _get_sympy()
    sa, sb = _try_sympy(ea), _try_sympy(eb)
    if sp is not None and sa is not None and sb is not None:
        try:
            diff = sp.simplify(sa - sb)
            if diff == 0:
                return True
            try:
                va, vb = float(sa.evalf()), float(sb.evalf())
                if math.isclose(va, vb, rel_tol=rel_tol, abs_tol=abs_tol):
                    return True
            except Exception:
                pass
            return False
        except Exception:
            pass
    va, vb = _to_float(ea), _to_float(eb)
    if va is not None and vb is not None:
        return math.isclose(va, vb, rel_tol=rel_tol, abs_tol=abs_tol)
    return False


def _cluster_answers(answers: Sequence[str]) -> List[List[int]]:
    """Cluster indices of equivalent non-empty answers, sorted largest cluster first."""
    clusters: List[Tuple[str, List[int]]] = []
    for idx, ans in enumerate(answers):
        if not (ans or "").strip():
            continue
        placed = False
        for rep, members in clusters:
            if _answers_equivalent(rep, ans):
                members.append(idx)
                placed = True
                break
        if not placed:
            clusters.append((ans, [idx]))
    clusters.sort(key=lambda item: -len(item[1]))
    return [members for _, members in clusters]


# ---------------------------------------------------------------------------
# Per-slot isolated HTTP client (safe GPU early-abort without pool poisoning)
# ---------------------------------------------------------------------------

SlotLLMCallable = Callable[
    [List[Dict[str, str]], str, int, float, int],
    Awaitable[Dict[str, Any]],
]


def _strip_think(text: str) -> str:
    return re.sub(r"<think>[\s\S]*?</think>", "", text or "").strip()


async def isolated_slot_complete(
    messages: List[Dict[str, str]],
    *,
    base_url: str,
    model: str,
    max_tokens: int = 1200,
    temperature: float = 0.2,
    seed: int = 0,
    timeout_s: float = 180.0,
    verify: Any = True,
) -> Dict[str, Any]:
    """Run one chat completion on a dedicated per-slot ``httpx.AsyncClient``.

    Cancelling the wrapping ``asyncio.Task`` immediately closes this slot's TCP
    socket, aborting ``llama-server`` / ``vLLM`` slot generation cleanly without
    poisoning any shared keep-alive pool.
    """
    import httpx

    url = base_url.rstrip("/")
    if not url.endswith("/v1/chat/completions"):
        if url.endswith("/v1"):
            url = url + "/chat/completions"
        else:
            url = url + "/v1/chat/completions"

    body = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": int(max_tokens),
        "seed": int(seed),
        "chat_template_kwargs": {"enable_thinking": False},
    }
    t0 = time.monotonic()
    async with httpx.AsyncClient(timeout=timeout_s, verify=verify) as client:
        r = await client.post(url, json=body)
        r.raise_for_status()
        data = r.json()
    ch = (data.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    content = _strip_think(msg.get("content") or "")
    reasoning = (msg.get("reasoning_content") or "").strip()
    usage = data.get("usage") or {}
    return {
        "content": content or reasoning,
        "model": data.get("model") or model,
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
    }


# ---------------------------------------------------------------------------
# Stream specs, outcomes & prompts (shared system+problem prefix for KV reuse)
# ---------------------------------------------------------------------------

_SHARED_SYSTEM_PREFIX = (
    "You are a rigorous mathematical and algorithmic problem solver. "
    "Prioritize exact arithmetic (fractions.Fraction, integer math, sympy) over floating-point approximations. "
    "Always end your answer clearly."
)

WAVE1_SPECS: Tuple[Tuple[str, bool, float, str], ...] = (
    (
        "pal_exact",
        True,
        0.15,
        "Solve the problem by writing a self-contained Python script inside a ```python``` block. "
        "Use exact arithmetic (`fractions.Fraction`, `math`, `itertools`, or `sympy`). "
        "Print ONLY the final exact answer on the last line (or `FINAL_ANSWER: <exact>`).",
    ),
    (
        "pal_alt_z3",
        True,
        0.30,
        "Solve the problem via an INDEPENDENT formulation in a ```python``` block "
        "(use `sympy` symbolic algebra, constraint solving with `z3` if installed — fall back to `sympy`/exact DP if not — "
        "or an independent recurrence/enumeration). Print ONLY the final exact answer on the last line.",
    ),
    (
        "pal_skeptic",
        True,
        0.35,
        "Act as a skeptical verifier: check boundary cases, off-by-one traps, and alternate interpretations, "
        "then write a clean ```python``` script to compute the exact answer and print it on the last line.",
    ),
    (
        "analytical",
        False,
        0.10,
        "Solve the problem analytically step by step without writing code. "
        "End with a single line: `FINAL_ANSWER: <exact answer>`.",
    ),
)

WAVE2_SPECS: Tuple[Tuple[str, float, str], ...] = (
    (
        "falsifier_bruteforce",
        0.15,
        "Previous attempts disagreed on the candidates below. Write a direct brute-force or exact DP ```python``` script "
        "that enumerates/verifies the problem from first principles (do NOT copy a candidate blindly). "
        "Print ONLY the verified exact answer on the last line.",
    ),
    (
        "falsifier_reread",
        0.25,
        "Previous attempts disagreed. Re-read the problem statement word for word for subtle constraints, "
        "boundary conditions, or misread definitions. Write a clean ```python``` script implementing the exact reading "
        "and print ONLY the exact answer on the last line.",
    ),
    (
        "falsifier_z3_sympy",
        0.20,
        "Previous attempts disagreed. Encode the problem symbolically with `sympy` (or `z3` if installed, else `sympy`/"
        "`fractions.Fraction`) in a ```python``` block to resolve the disagreement. "
        "Print ONLY the exact answer on the last line.",
    ),
)


@dataclass
class BranchOutcome:
    name: str
    wave: int
    is_pal: bool
    raw_response: str = ""
    code: str = ""
    exec_ok: bool = False
    stdout: str = ""
    stderr: str = ""
    raw_answer: str = ""
    norm_answer: str = ""
    cancelled: bool = False
    error: Optional[str] = None
    latency_ms: float = 0.0
    model: str = ""
    tokens_in: int = 0
    tokens_out: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# Backward-compatible alias
StreamOutcome = BranchOutcome


@dataclass
class VerifiedConsensusTrace:
    final_answer: str
    verified: bool
    consensus_type: str
    early_aborted: bool
    wave2_triggered: bool
    wall_s: float
    wave1_outcomes: List[Dict[str, Any]] = field(default_factory=list)
    wave2_outcomes: List[Dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# Backward-compatible alias
ConsensusResult = VerifiedConsensusTrace


async def _run_one_stream(
    *,
    name: str,
    wave: int,
    is_pal: bool,
    instruction: str,
    problem: str,
    candidates_note: str,
    llm_call: SlotLLMCallable,
    max_tokens: int,
    temperature: float,
    seed: int,
    sandbox_timeout_s: float,
) -> BranchOutcome:
    user_body = f"Problem:\n{problem}\n"
    if candidates_note:
        user_body += f"\n{candidates_note}\n"
    user_body += f"\nInstructions ({name}):\n{instruction}"
    messages = [
        {"role": "system", "content": _SHARED_SYSTEM_PREFIX},
        {"role": "user", "content": user_body},
    ]
    t0 = time.monotonic()
    try:
        resp = await llm_call(messages, name, max_tokens, temperature, seed)
    except asyncio.CancelledError:
        return BranchOutcome(
            name=name,
            wave=wave,
            is_pal=is_pal,
            cancelled=True,
            latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
        )
    except Exception as exc:
        return BranchOutcome(
            name=name,
            wave=wave,
            is_pal=is_pal,
            error=f"{type(exc).__name__}: {exc}",
            latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
        )

    content = str(resp.get("content") or "")
    out = BranchOutcome(
        name=name,
        wave=wave,
        is_pal=is_pal,
        raw_response=content,
        model=str(resp.get("model") or ""),
        tokens_in=int(resp.get("prompt_tokens") or 0),
        tokens_out=int(resp.get("completion_tokens") or 0),
    )

    if is_pal:
        blocks = extract_python_blocks(content)
        if not blocks:
            out.error = "no valid python block extracted"
        else:
            sb = await arun_python_sandbox(blocks[-1], timeout_s=sandbox_timeout_s)
            out.code = blocks[-1]
            out.exec_ok = sb.ok
            out.stdout = sb.stdout
            out.stderr = sb.stderr
            if sb.ok:
                out.raw_answer = extract_final_answer(sb.stdout, from_stdout=True)
                out.norm_answer = normalize_answer(out.raw_answer)
                if not out.norm_answer:
                    out.exec_ok = False
                    out.error = "python exited 0 but printed no answer"
            else:
                out.error = sb.error or "sandbox execution failed"
    else:
        out.raw_answer = extract_final_answer(content, from_stdout=False)
        out.norm_answer = normalize_answer(out.raw_answer)
        if not out.norm_answer:
            out.error = "analytical stream produced no extractable answer"

    out.latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
    return out


# ---------------------------------------------------------------------------
# Main entry point: Wave-1 (B=4 + FIRST_COMPLETED early-abort) + Wave-2 (B=3)
# ---------------------------------------------------------------------------


async def run_verified_consensus(
    problem: str,
    *,
    llm_call: Optional[SlotLLMCallable] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    verify: Any = True,
    seed: int = 7,
    max_tokens: int = 1200,
    sandbox_timeout_s: float = 10.0,
    slot_timeout_s: float = 180.0,
) -> VerifiedConsensusTrace:
    """Run execution-verified parallel consensus over ``problem``.

    Provide either ``llm_call`` (custom async callable, e.g. for tests) or
    ``base_url`` + ``model`` (which uses isolated per-slot ``httpx.AsyncClient``
    instances for safe ``FIRST_COMPLETED`` early-abort).
    """
    t0 = time.monotonic()
    if llm_call is None:
        if not base_url or not model:
            raise ValueError("run_verified_consensus requires either llm_call or (base_url, model)")

        async def _default_slot_call(
            messages: List[Dict[str, str]],
            slot_name: str,
            mt: int,
            temp: float,
            sd: int,
        ) -> Dict[str, Any]:
            return await isolated_slot_complete(
                messages,
                base_url=base_url,
                model=model,
                max_tokens=mt,
                temperature=temp,
                seed=sd,
                timeout_s=slot_timeout_s,
                verify=verify,
            )

        llm_call = _default_slot_call

    # ── Wave 1: B=4 parallel streams with FIRST_COMPLETED 2-of-N early-abort ──
    task_to_meta: Dict[asyncio.Task[BranchOutcome], Tuple[str, bool]] = {}
    for idx, (sname, is_pal, temp, instr) in enumerate(WAVE1_SPECS):
        t = asyncio.create_task(
            _run_one_stream(
                name=sname,
                wave=1,
                is_pal=is_pal,
                instruction=instr,
                problem=problem,
                candidates_note="",
                llm_call=llm_call,
                max_tokens=max_tokens,
                temperature=temp,
                seed=seed + idx,
                sandbox_timeout_s=sandbox_timeout_s,
            ),
            name=f"vc-w1-{sname}",
        )
        task_to_meta[t] = (sname, is_pal)

    pending: set[asyncio.Task[BranchOutcome]] = set(task_to_meta.keys())
    wave1_outcomes: List[BranchOutcome] = []
    early_aborted = False
    early_winner: Optional[str] = None

    while pending:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            try:
                wave1_outcomes.append(task.result())
            except asyncio.CancelledError:
                sname, is_pal = task_to_meta[task]
                wave1_outcomes.append(BranchOutcome(name=sname, wave=1, is_pal=is_pal, cancelled=True))
            except Exception as exc:
                sname, is_pal = task_to_meta[task]
                wave1_outcomes.append(BranchOutcome(name=sname, wave=1, is_pal=is_pal, error=str(exc)))

        valid_pals = [o for o in wave1_outcomes if o.is_pal and o.exec_ok and o.norm_answer]
        if len(valid_pals) >= 2:
            clusters = _cluster_answers([o.norm_answer for o in valid_pals])
            if clusters and len(clusters[0]) >= 2 and len(clusters) == 1:
                top_ans = valid_pals[clusters[0][0]].norm_answer
                analytical_contradicts = any(
                    (not o.is_pal)
                    and bool(o.norm_answer)
                    and not _answers_equivalent(o.norm_answer, top_ans)
                    for o in wave1_outcomes
                )
                if not analytical_contradicts:
                    early_winner = top_ans
                    if pending:
                        early_aborted = True
                        for lag in pending:
                            lag.cancel()
                        cancelled_results = await asyncio.gather(*pending, return_exceptions=True)
                        for lag, res in zip(pending, cancelled_results):
                            sname, is_pal = task_to_meta[lag]
                            if isinstance(res, BranchOutcome):
                                wave1_outcomes.append(res)
                            else:
                                wave1_outcomes.append(
                                    BranchOutcome(name=sname, wave=1, is_pal=is_pal, cancelled=True)
                                )
                        pending = set()
                    break

    if early_winner is not None:
        return VerifiedConsensusTrace(
            final_answer=early_winner,
            verified=True,
            consensus_type="wave1_pal_early_abort" if early_aborted else "wave1_pal_consensus",
            early_aborted=early_aborted,
            wave2_triggered=False,
            wall_s=round(time.monotonic() - t0, 3),
            wave1_outcomes=[o.to_dict() for o in wave1_outcomes],
            wave2_outcomes=[],
        )

    # ── Evaluate Wave-1 completion to decide whether Wave-2 falsifiers run ──
    valid_pals = [o for o in wave1_outcomes if o.is_pal and o.exec_ok and o.norm_answer]
    pal_clusters = _cluster_answers([o.norm_answer for o in valid_pals])
    analytical_done = [o for o in wave1_outcomes if (not o.is_pal) and o.norm_answer]

    top_pal_ans = valid_pals[pal_clusters[0][0]].norm_answer if pal_clusters else ""
    pal_disagreement = len(pal_clusters) > 1
    analytical_contradiction = bool(
        top_pal_ans
        and analytical_done
        and any(not _answers_equivalent(a.norm_answer, top_pal_ans) for a in analytical_done)
    )

    if len(valid_pals) >= 2 and not pal_disagreement and not analytical_contradiction:
        return VerifiedConsensusTrace(
            final_answer=top_pal_ans,
            verified=True,
            consensus_type="wave1_pal_consensus",
            early_aborted=False,
            wave2_triggered=False,
            wall_s=round(time.monotonic() - t0, 3),
            wave1_outcomes=[o.to_dict() for o in wave1_outcomes],
            wave2_outcomes=[],
        )
    if len(valid_pals) == 1 and analytical_done and not analytical_contradiction:
        return VerifiedConsensusTrace(
            final_answer=top_pal_ans,
            verified=True,
            consensus_type="wave1_pal_analytical_agree",
            early_aborted=False,
            wave2_triggered=False,
            wall_s=round(time.monotonic() - t0, 3),
            wave1_outcomes=[o.to_dict() for o in wave1_outcomes],
            wave2_outcomes=[],
        )

    # ── Wave 2: B=3 clean-context disagreement falsifiers ──
    distinct_cands: List[str] = []
    for o in wave1_outcomes:
        if o.norm_answer and not any(_answers_equivalent(o.norm_answer, c) for c in distinct_cands):
            distinct_cands.append(o.norm_answer)
    candidates_note = (
        "Disputed candidate answers from Wave 1 (at least one may be wrong): "
        + ", ".join(distinct_cands)
        if distinct_cands
        else "Wave 1 produced no verified Python answer; solve cleanly from scratch."
    )

    w2_tasks = [
        asyncio.create_task(
            _run_one_stream(
                name=sname,
                wave=2,
                is_pal=True,
                instruction=instr,
                problem=problem,
                candidates_note=candidates_note,
                llm_call=llm_call,
                max_tokens=max_tokens,
                temperature=temp,
                seed=seed + 100 + idx,
                sandbox_timeout_s=sandbox_timeout_s,
            ),
            name=f"vc-w2-{sname}",
        )
        for idx, (sname, temp, instr) in enumerate(WAVE2_SPECS)
    ]
    w2_raw = await asyncio.gather(*w2_tasks, return_exceptions=True)
    wave2_outcomes: List[BranchOutcome] = []
    for (sname, _, _), res in zip(WAVE2_SPECS, w2_raw):
        if isinstance(res, BranchOutcome):
            wave2_outcomes.append(res)
        else:
            wave2_outcomes.append(BranchOutcome(name=sname, wave=2, is_pal=True, error=str(res)))

    all_valid_pals = [
        o for o in (wave1_outcomes + wave2_outcomes) if o.is_pal and o.exec_ok and o.norm_answer
    ]
    if all_valid_pals:
        clusters = _cluster_answers([o.norm_answer for o in all_valid_pals])
        best_cluster = max(
            clusters,
            key=lambda idxs: (
                len(idxs),
                sum(1 for i in idxs if all_valid_pals[i].wave == 2),
            ),
        )
        winner = all_valid_pals[best_cluster[0]].norm_answer
        verified = len(best_cluster) >= 2
        ctype = "wave2_falsifier_consensus" if verified else "wave2_single_pal"
        return VerifiedConsensusTrace(
            final_answer=winner,
            verified=verified,
            consensus_type=ctype,
            early_aborted=False,
            wave2_triggered=True,
            wall_s=round(time.monotonic() - t0, 3),
            wave1_outcomes=[o.to_dict() for o in wave1_outcomes],
            wave2_outcomes=[o.to_dict() for o in wave2_outcomes],
        )

    if analytical_done:
        return VerifiedConsensusTrace(
            final_answer=analytical_done[0].norm_answer,
            verified=False,
            consensus_type="analytical_fallback",
            early_aborted=False,
            wave2_triggered=True,
            wall_s=round(time.monotonic() - t0, 3),
            wave1_outcomes=[o.to_dict() for o in wave1_outcomes],
            wave2_outcomes=[o.to_dict() for o in wave2_outcomes],
        )

    return VerifiedConsensusTrace(
        final_answer="",
        verified=False,
        consensus_type="failed",
        early_aborted=False,
        wave2_triggered=True,
        wall_s=round(time.monotonic() - t0, 3),
        wave1_outcomes=[o.to_dict() for o in wave1_outcomes],
        wave2_outcomes=[o.to_dict() for o in wave2_outcomes],
        error="neither Wave-1 nor Wave-2 produced a valid answer",
    )


# ---------------------------------------------------------------------------
# ModelBackend implementation for awdk
# ---------------------------------------------------------------------------


def _messages_to_problem(messages: Sequence[Any]) -> str:
    """Extract the problem statement from a list of ``Message`` or dict turns."""
    user_parts: List[str] = []
    other_parts: List[str] = []
    for m in messages:
        role = getattr(m, "role", None) if not isinstance(m, dict) else m.get("role")
        content = getattr(m, "content", None) if not isinstance(m, dict) else m.get("content")
        text = str(content or "").strip()
        if not text:
            continue
        if role == "user":
            user_parts.append(text)
        else:
            other_parts.append(text)
    if user_parts:
        return "\n\n".join(user_parts)
    return "\n\n".join(other_parts)


class VerifiedConsensusBackend:
    """``ModelBackend`` running execution-verified parallel consensus.

    Wraps any OpenAI-compatible ``base_url`` + ``model`` (via isolated per-slot
    ``httpx.AsyncClient`` calls) or a custom async ``complete_fn`` for tests /
    non-HTTP backends.
    """

    name: str = "verified_consensus"

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        model: str = "bonsai2-27b",
        complete_fn: Optional[SlotLLMCallable] = None,
        verify: Any = True,
        seed: int = 7,
        max_tokens: int = 1200,
        sandbox_timeout_s: float = 10.0,
        slot_timeout_s: float = 180.0,
    ) -> None:
        if complete_fn is None and not base_url:
            raise ValueError("VerifiedConsensusBackend requires either base_url or complete_fn")
        self.base_url = base_url
        self.model = model
        self.complete_fn = complete_fn
        self.verify = verify
        self.seed = seed
        self.max_tokens = max_tokens
        self.sandbox_timeout_s = sandbox_timeout_s
        self.slot_timeout_s = slot_timeout_s
        self.last_trace: Optional[VerifiedConsensusTrace] = None

    async def generate(
        self,
        messages: list[Message],
        *,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        **opts: Any,
    ) -> ModelResponse:
        """Run :func:`run_verified_consensus` and return a :class:`ModelResponse`."""
        problem = _messages_to_problem(messages)
        trace = await run_verified_consensus(
            problem,
            llm_call=self.complete_fn,
            base_url=self.base_url,
            model=self.model,
            verify=self.verify,
            seed=int(opts.get("seed", self.seed)),
            max_tokens=int(max_tokens or self.max_tokens),
            sandbox_timeout_s=float(opts.get("sandbox_timeout_s", self.sandbox_timeout_s)),
            slot_timeout_s=float(opts.get("slot_timeout_s", self.slot_timeout_s)),
        )
        self.last_trace = trace
        outcomes = (trace.wave1_outcomes or []) + (trace.wave2_outcomes or [])
        prompt_tokens = sum(int(o.get("tokens_in") or 0) for o in outcomes)
        completion_tokens = sum(int(o.get("tokens_out") or 0) for o in outcomes)
        return ModelResponse(
            text=trace.final_answer,
            model=self.model,
            finish_reason="stop" if trace.final_answer else "error",
            usage={
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
            raw=trace,
        )

    async def stream(
        self,
        messages: list[Message],
        *,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        **opts: Any,
    ) -> AsyncIterator[str]:
        """Yield the verified consensus answer as a single chunk."""
        resp = await self.generate(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            **opts,
        )
        if resp.text:
            yield resp.text


# ---------------------------------------------------------------------------
# Delphi / council quantitative / invariant grounding helper
# ---------------------------------------------------------------------------

_QUANT_SIGNAL_RE = re.compile(
    r"\b(sla|p99|p95|p50|latency|throughput|qps|rps|vram|ram|memory|gb|gib|mb|mib|tb|"
    r"tokens?|budget|cost|ratio|percent|capacity|concurrency|slots?|kv[- ]?cache|"
    r"sizing|invariant|bounds?|threshold|headroom|bandwidth|iops|replicas?)\b|"
    r"\b\d+(?:\.\d+)?\s*(?:%|ms|s|gb|gib|mb|mib|kb|k|m|x)\b",
    re.IGNORECASE,
)


def should_run_quant_grounding(question: str, context: str, setting: Any) -> bool:
    """Return True if a council should run pre-panel Python quantitative grounding."""
    if setting is True:
        return True
    if not setting:
        return False
    if isinstance(setting, str) and setting.strip().lower() == "auto":
        return bool(_QUANT_SIGNAL_RE.search(f"{question or ''}\n{context or ''}"))
    return bool(setting)


def run_quant_grounding(
    question: str,
    context: str,
    llm_fn: Callable[[List[Dict[str, str]]], Dict[str, Any]],
    *,
    timeout_s: float = 10.0,
) -> Dict[str, Any]:
    """Generate and execute a short stdlib Python sizing/invariant check in the scrubbed sandbox."""
    msgs = [
        {
            "role": "system",
            "content": (
                "You are a quantitative systems verifier. Write a short, self-contained stdlib Python script "
                "inside a ```python``` block that computes the exact sizing, capacity, latency, or invariant "
                "table relevant to the question. Print a concise plain-text table of verified numbers."
            ),
        },
        {
            "role": "user",
            "content": f"Question: {question}\n" + (f"Context: {context}\n" if context else ""),
        },
    ]
    try:
        resp = llm_fn(msgs)
    except Exception as exc:
        return {"ok": False, "error": f"quant grounding LLM failed: {exc}", "table": ""}
    blocks = extract_python_blocks(str(resp.get("content") or ""))
    if not blocks:
        return {"ok": False, "error": "quant grounding produced no valid Python block", "table": ""}
    sb = run_python_sandbox(blocks[-1], timeout_s=timeout_s)
    table = (sb.stdout or "").strip()[:3000]
    return {
        "ok": sb.ok and bool(table),
        "code": blocks[-1],
        "table": table,
        "stderr": sb.stderr[:1000],
        "error": sb.error if not sb.ok else (None if table else "script printed no output"),
        "duration_ms": sb.duration_ms,
    }


__all__ = [
    "ALLOWED_ENV_KEYS",
    "BranchOutcome",
    "ConsensusResult",
    "SandboxResult",
    "SlotLLMCallable",
    "StreamOutcome",
    "VerifiedConsensusBackend",
    "VerifiedConsensusTrace",
    "WAVE1_SPECS",
    "WAVE2_SPECS",
    "_answers_equivalent",
    "_cluster_answers",
    "arun_python_sandbox",
    "extract_final_answer",
    "extract_python_blocks",
    "isolated_slot_complete",
    "normalize_answer",
    "run_python_sandbox",
    "run_quant_grounding",
    "run_verified_consensus",
    "scrubbed_env",
    "should_run_quant_grounding",
]
