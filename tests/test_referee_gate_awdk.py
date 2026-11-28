"""Standalone tests for ``adk.reasoning.referee_gate`` (zero AitherOS dependencies)."""

from __future__ import annotations

import sys
from pathlib import Path

AWDK_ROOT = Path(__file__).resolve().parents[1]
if str(AWDK_ROOT) not in sys.path:
    sys.path.insert(0, str(AWDK_ROOT))

import adk.reasoning.referee_gate as rg  # noqa: E402
from adk.reasoning.referee_gate import (  # noqa: E402
    SUPPORTED_CITATION_EXTENSIONS,
    CitationCheckResult,
    SpecArbiterResult,
    build_spec_arbiter_prompt,
    check_edits_since_test,
    parse_spec_arbiter_verdict,
    verify_citations_on_disk,
)


def test_moat_clean_stdlib_only():
    src = Path(rg.__file__).read_text(encoding="utf-8")
    assert "AitherOS" not in src
    assert "SwarmBoardEngine" not in src
    assert "py" in SUPPORTED_CITATION_EXTENSIONS


def test_verify_citations_on_disk_valid_and_invalid(tmp_path):
    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "main.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    (tmp_path / "outside.py").write_text("SECRET = 1\n", encoding="utf-8")

    ok = verify_citations_on_disk(repo, "See main.py:1-3 and main.py:2.")
    assert isinstance(ok, CitationCheckResult)
    assert ok.ok is True and ok.checked == 2 and ok.errors == []

    bad = verify_citations_on_disk(repo, "Bad main.py:99, missing nope.rs:1, escape ../outside.py:1")
    assert bad.ok is False and bad.checked == 3 and len(bad.errors) == 3
    assert any("out of bounds" in e for e in bad.errors)
    assert any("file not found" in e for e in bad.errors)
    assert any("escapes repository root" in e for e in bad.errors)


def test_parse_spec_arbiter_verdict_fail_closed():
    ok_inv = parse_spec_arbiter_verdict("Bad test fixture.\nVERDICT: INVALID_TEST", ok=True, truncated=False)
    assert isinstance(ok_inv, SpecArbiterResult)
    assert ok_inv.is_valid_bug is False and ok_inv.verdict == "INVALID_TEST"

    assert parse_spec_arbiter_verdict("VERDICT: INVALID_TEST", ok=False).is_valid_bug is True
    assert parse_spec_arbiter_verdict("VERDICT: INVALID_TEST", truncated=True).is_valid_bug is True
    assert parse_spec_arbiter_verdict("no verdict line").is_valid_bug is True
    assert parse_spec_arbiter_verdict("**VERDICT:** **VALID_BUG**").verdict == "VALID_BUG"


def test_prompt_builder_and_edits_since_test():
    msgs = build_spec_arbiter_prompt("Spec X", "def test_x(): ...", "AssertionError")
    assert len(msgs) == 2 and msgs[0]["role"] == "system" and msgs[1]["role"] == "user"
    assert check_edits_since_test(["a.py"], 0, True) is None
    assert check_edits_since_test(["a.py"], 1, True) is not None
    assert check_edits_since_test(["a.py"], 0, False) is not None
