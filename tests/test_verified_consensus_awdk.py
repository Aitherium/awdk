"""Wave 7 Track 1 — standalone ``awdk`` tests for ``adk.reasoning.verified_consensus``.

Tests:
  1. ``VerifiedConsensusBackend`` implements ``ModelBackend`` contract (``name``,
     ``model``, ``generate`` -> ``ModelResponse``, ``stream`` -> async iterator).
  2. ``run_verified_consensus`` works standalone via ``adk.reasoning.verified_consensus``
     (2/4 early-abort + Wave-2 falsifier path).
  3. Graceful fallback when ``sympy`` is unavailable (``sys.modules['sympy'] = None``):
     module still imports, normalizes ``Fraction`` / LaTeX ``\\frac`` / ``\\boxed``,
     and evaluates equivalence cleanly without raising ``ImportError``.
  4. Moat cleanliness: zero ``AitherOS`` imports in ``verified_consensus.py``.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path

_AWDK_DIR = Path(__file__).resolve().parents[1]
if str(_AWDK_DIR) not in sys.path:
    sys.path.insert(0, str(_AWDK_DIR))

from adk.core.model import Message, ModelResponse  # noqa: E402
from adk.reasoning import verified_consensus as VC  # noqa: E402


def test_verified_consensus_backend_generate_and_stream():
    async def mock_complete(messages, slot_name, max_tokens, temperature, seed):
        if slot_name == "pal_exact":
            return {
                "content": "```python\nfrom fractions import Fraction\nprint(Fraction(8, 15))\n```",
                "model": "mock-27b",
                "prompt_tokens": 50,
                "completion_tokens": 20,
            }
        if slot_name == "pal_alt_z3":
            return {
                "content": "```python\nprint('8/15')\n```",
                "model": "mock-27b",
                "prompt_tokens": 50,
                "completion_tokens": 15,
            }
        await asyncio.sleep(3.0)
        return {"content": "FINAL_ANSWER: 8/15", "model": "mock-27b"}

    backend = VC.VerifiedConsensusBackend(model="mock-27b", complete_fn=mock_complete)
    assert backend.name == "verified_consensus"
    assert backend.model == "mock-27b"

    msgs = [Message(role="user", content="Compute exact probability 8/15.")]
    resp = asyncio.run(backend.generate(msgs))
    assert isinstance(resp, ModelResponse)
    assert resp.text == "8/15"
    assert resp.model == "mock-27b"
    assert resp.finish_reason == "stop"
    assert isinstance(resp.raw, VC.VerifiedConsensusTrace)
    assert resp.raw.verified is True
    assert resp.raw.early_aborted is True
    assert resp.usage["total_tokens"] > 0

    async def _collect_stream():
        chunks = []
        async for ch in backend.stream(msgs):
            chunks.append(ch)
        return chunks

    assert asyncio.run(_collect_stream()) == ["8/15"]


def test_run_verified_consensus_wave2_disagreement_standalone():
    async def mock_complete(messages, slot_name, max_tokens, temperature, seed):
        if slot_name == "pal_exact":
            return {"content": "```python\nprint(10)\n```", "model": "mock-27b"}
        if slot_name == "pal_alt_z3":
            return {"content": "```python\nprint(12)\n```", "model": "mock-27b"}
        if slot_name == "pal_skeptic":
            return {"content": "```python\nprint(14)\n```", "model": "mock-27b"}
        if slot_name == "analytical":
            return {"content": "FINAL_ANSWER: 12", "model": "mock-27b"}
        return {"content": "```python\nprint(3 * 4)\n```", "model": "mock-27b"}

    trace = asyncio.run(VC.run_verified_consensus("What is 3 * 4?", llm_call=mock_complete))
    assert isinstance(trace, VC.VerifiedConsensusTrace)
    assert trace.wave2_triggered is True
    assert trace.verified is True
    assert trace.final_answer == "12"
    assert trace.consensus_type == "wave2_falsifier_consensus"


def test_graceful_fallback_without_sympy(monkeypatch):
    monkeypatch.setitem(sys.modules, "sympy", None)
    # Reloading with sympy blocked must succeed cleanly
    reloaded = importlib.reload(VC)
    try:
        assert reloaded._get_sympy() is None
        assert reloaded.normalize_answer(r"\frac{14}{24}") == "7/12"
        assert reloaded.normalize_answer(r"\boxed{\dfrac{7}{12}}") == "7/12"
        assert reloaded._answers_equivalent("7/12", "0.5833333333333334")
        assert reloaded._answers_equivalent(r"\frac{7}{12}", "7/12")
        assert reloaded._answers_equivalent(r"\sqrt{8}", "2*sqrt(2)")
        assert not reloaded._answers_equivalent("7/12", "5/12")
    finally:
        monkeypatch.undo()
        importlib.reload(VC)


def test_moat_clean_no_aitheros_imports():
    src = Path(VC.__file__).read_text(encoding="utf-8")
    assert "AitherOS" not in src
    assert "from lib." not in src
    assert "import lib." not in src
