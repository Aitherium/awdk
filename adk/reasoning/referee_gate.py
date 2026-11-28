"""Mechanical Citation Verifier & Fail-Closed Spec-Arbiter Referee Gate.

Provides zero-LLM mechanical verification checks for autonomous verifier and
read-only audit tracks:

1. ``verify_citations_on_disk`` — extracts ``path:line`` and ``path:start-end``
   references from agent/verifier reports, enforces repository root confinement
   (rejecting path traversal), verifies file existence, and checks exact line
   bounds (``1 <= start <= end <= total_lines``) with zero LLM calls.
2. ``parse_spec_arbiter_verdict`` — fail-closed parser for ``VERDICT: VALID_BUG``
   vs ``VERDICT: INVALID_TEST``. Dismissing a failing adversarial test requires
   ``ok=True``, ``truncated=False``, and an explicit final ``INVALID_TEST``
   verdict; any error, truncation, missing verdict, or ``VALID_BUG`` fails
   closed (``is_valid_bug=True``).
3. ``build_spec_arbiter_prompt`` — structured message builder for clean-context
   spec-arbiter evaluation in verifier tracks.
4. ``check_edits_since_test`` — mechanical gate rejecting completion claims when
   edits occurred after the last passing test run.

Provenance:
    Adapted from Cortheon v2 (``flash_forge/referee.py``) by Ash Hart
    (https://github.com/ashhart/Cortheon, commit ``a111aa000d2a3d0b5886188e63dc2ea48edfd317``),
    licensed under the MIT License. Rewritten cleanly as a stdlib-only ``awdk``
    reasoning module with path-traversal hardening and fail-closed verdict parsing.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "SUPPORTED_CITATION_EXTENSIONS",
    "CitationCheckResult",
    "SpecArbiterResult",
    "verify_citations_on_disk",
    "parse_spec_arbiter_verdict",
    "build_spec_arbiter_prompt",
    "check_edits_since_test",
]

SUPPORTED_CITATION_EXTENSIONS: Tuple[str, ...] = (
    "py",
    "ts",
    "tsx",
    "js",
    "go",
    "rs",
    "zig",
    "sh",
    "yaml",
    "yml",
    "json",
    "md",
    "c",
    "h",
)

_EXT_GROUP = "|".join(SUPPORTED_CITATION_EXTENSIONS)

# Matches `path/to/file.ext:12` or `path/to/file.ext:12-34` (including `../` so
# traversal attempts are captured and explicitly rejected rather than silently ignored).
# Excludes URLs (`://`) via negative lookbehind on the scheme separator.
_CITATION_RE = re.compile(
    rf"(?<![A-Za-z0-9_:@/])"
    rf"(?P<path>(?:\.\./|\./|/)?[A-Za-z0-9_./-]+\.(?:{_EXT_GROUP}))"
    rf":(?P<start>\d+)(?:-(?P<end>\d+))?"
    rf"(?!\d)",
)

# Matches `VERDICT: VALID_BUG` or `VERDICT: INVALID_TEST` with optional markdown bolding
# (e.g. `VERDICT: VALID_BUG`, `**VERDICT**: VALID_BUG`, `**VERDICT:** **VALID_BUG**`).
_VERDICT_RE = re.compile(
    r"\bVERDICT\b\*{0,2}\s*:\s*(?:\*{1,2}\s*)*\b(VALID_BUG|INVALID_TEST)\b",
    re.IGNORECASE,
)


@dataclass
class CitationCheckResult:
    """Result of mechanical ``path:line`` verification against disk."""

    checked: int = 0
    errors: List[str] = field(default_factory=list)
    ok: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SpecArbiterResult:
    """Fail-closed verdict from the Spec-Arbiter."""

    is_valid_bug: bool
    verdict: str  # "VALID_BUG" | "INVALID_TEST" | "FAIL_CLOSED"
    reason: str
    raw_matches: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _is_url_prefix(text: str, match_start: int) -> bool:
    """Return True if the match sits immediately inside an http(s):// or file:// URL."""
    prefix = text[max(0, match_start - 16):match_start]
    return "://" in prefix and not any(ch.isspace() for ch in prefix.split("://", 1)[-1])


def verify_citations_on_disk(root: Path, text: str) -> CitationCheckResult:
    """Mechanically verify every ``path:line`` and ``path:start-end`` citation in ``text``.

    - Enforces that every resolved target stays strictly inside ``root.resolve()``
      (rejects ``..`` traversal and out-of-tree absolute paths).
    - Verifies the file exists on disk.
    - Verifies ``1 <= start <= end <= total_lines``.
    - Performs zero LLM calls.
    """
    root_resolved = Path(root).resolve()
    raw_text = str(text or "")
    checked = 0
    errors: List[str] = []
    line_count_cache: Dict[Path, int] = {}
    seen: set[Tuple[str, int, int]] = set()

    for m in _CITATION_RE.finditer(raw_text):
        if _is_url_prefix(raw_text, m.start()):
            continue
        raw_path = m.group("path")
        start = int(m.group("start"))
        end = int(m.group("end")) if m.group("end") is not None else start
        key = (raw_path, start, end)
        if key in seen:
            continue
        seen.add(key)
        checked += 1

        label = f"{raw_path}:{start}" if m.group("end") is None else f"{raw_path}:{start}-{end}"

        p = Path(raw_path)
        try:
            candidate = p.resolve() if p.is_absolute() else (root_resolved / p).resolve()
        except OSError as exc:
            errors.append(f"{label}: invalid path ({exc})")
            continue

        if not candidate.is_relative_to(root_resolved):
            errors.append(f"{label}: path escapes repository root")
            continue

        if not candidate.is_file():
            errors.append(f"{label}: file not found")
            continue

        total_lines = line_count_cache.get(candidate)
        if total_lines is None:
            try:
                content = candidate.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                errors.append(f"{label}: unreadable file ({exc})")
                continue
            total_lines = len(content.splitlines())
            line_count_cache[candidate] = total_lines

        if start < 1 or end < start or end > total_lines:
            errors.append(
                f"{label}: line range {start}-{end} out of bounds (file has {total_lines} lines)"
            )

    return CitationCheckResult(checked=checked, errors=errors, ok=(len(errors) == 0))


def parse_spec_arbiter_verdict(
    response_text: str,
    *,
    ok: bool = True,
    truncated: bool = False,
) -> SpecArbiterResult:
    """Fail-closed parser for Spec-Arbiter ``VERDICT: VALID_BUG | INVALID_TEST``.

    Only returns ``is_valid_bug=False`` (dismissing a failing adversarial test)
    when ``ok and not truncated`` AND the final explicit verdict in
    ``response_text`` is ``INVALID_TEST``. Any error, truncation, missing
    verdict, or ``VALID_BUG`` fails closed with ``is_valid_bug=True``.
    """
    if not ok:
        return SpecArbiterResult(
            is_valid_bug=True,
            verdict="FAIL_CLOSED",
            reason="arbiter call failed (ok=False); failing closed as valid bug",
        )
    if truncated:
        return SpecArbiterResult(
            is_valid_bug=True,
            verdict="FAIL_CLOSED",
            reason="arbiter response was truncated; failing closed as valid bug",
        )

    matches = [m.group(1).upper() for m in _VERDICT_RE.finditer(str(response_text or ""))]
    if not matches:
        return SpecArbiterResult(
            is_valid_bug=True,
            verdict="FAIL_CLOSED",
            reason="no explicit VERDICT: VALID_BUG | INVALID_TEST found; failing closed",
        )

    final_verdict = matches[-1]
    if final_verdict == "INVALID_TEST":
        return SpecArbiterResult(
            is_valid_bug=False,
            verdict="INVALID_TEST",
            reason="arbiter explicitly ruled the failing adversarial test invalid",
            raw_matches=matches,
        )

    return SpecArbiterResult(
        is_valid_bug=True,
        verdict="VALID_BUG",
        reason="arbiter confirmed the failing adversarial test exposes a valid bug",
        raw_matches=matches,
    )


def build_spec_arbiter_prompt(
    mission: str,
    test_code: str,
    traceback: str,
) -> List[Dict[str, str]]:
    """Build clean-context chat messages for a Spec-Arbiter evaluation call."""
    system = (
        "You are an impartial Spec-Arbiter for an autonomous verification gate. "
        "An adversarial test failed against the implementation. Your ONLY job is to decide "
        "whether the test exposes a real violation of the mission specification (VALID_BUG) "
        "or whether the test itself contradicts the specification, uses wrong imports/fixtures, "
        "or asserts behavior never requested (INVALID_TEST). "
        "When uncertain, rule VALID_BUG. "
        "Explain your reasoning concisely, then end your response with a final line containing "
        "exactly `VERDICT: VALID_BUG` or `VERDICT: INVALID_TEST`."
    )
    user = (
        f"## Mission Specification\n{str(mission or '').strip()}\n\n"
        f"## Failing Adversarial Test\n```python\n{str(test_code or '').strip()}\n```\n\n"
        f"## Failure Traceback\n```\n{str(traceback or '').strip()}\n```\n\n"
        "Respond with your analysis followed by a final line: "
        "`VERDICT: VALID_BUG` or `VERDICT: INVALID_TEST`."
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def check_edits_since_test(
    modified_files: List[str],
    edits_since_last_test: int,
    last_test_ok: bool,
) -> Optional[str]:
    """Mechanical gate: reject completion if files were edited since the last passing test.

    Returns a crisp rejection string when the gate fails, or ``None`` when clean.
    """
    files = [str(f).strip() for f in (modified_files or []) if str(f).strip()]
    edits = int(edits_since_last_test or 0)
    if edits > 0:
        sample = ", ".join(files[:5]) + ("..." if len(files) > 5 else "")
        file_note = f" ({sample})" if sample else ""
        return (
            f"Completion rejected: {edits} edit(s) occurred after the last test run"
            f"{file_note}. Re-run tests before claiming completion."
        )
    if files and not last_test_ok:
        sample = ", ".join(files[:5]) + ("..." if len(files) > 5 else "")
        return (
            f"Completion rejected: modified file(s) ({sample}) have no passing test run. "
            f"Run and pass tests before claiming completion."
        )
    return None
