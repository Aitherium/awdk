"""Unit tests for position-debiased order-swapped pairwise_vote in speculative.py.

Covers Wave 6 Slice 3 requirements:
  (a) Consistent preference returns "A" or "B".
  (b) Position-biased verifier (always picks first/second option) returns "TIE".
  (c) SpeculativeBackend(..., pairwise=True) selects the consensus winner across
      k=3 drafts (and tracks pairwise_ties on ties).
  (d) Default pairwise=False preserves exact prior single-pass verifier behavior,
      while AITHER_SPECULATIVE_PAIRWISE=1 enables pairwise mode opt-in.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, AsyncIterator, Callable

import pytest

_AWDK_DIR = Path(__file__).resolve().parents[1]
if str(_AWDK_DIR) not in sys.path:
    sys.path.insert(0, str(_AWDK_DIR))

from adk.core.model import Message, ModelResponse
from adk.reasoning.speculative import SpeculativeBackend, SpeculativeStats, pairwise_vote


class _StubBackend:
    """Minimal ModelBackend double for deterministic speculative tests."""

    def __init__(
        self,
        model: str,
        fn: Callable[[list[Message], dict[str, Any]], str],
    ) -> None:
        self.model = model
        self._fn = fn
        self.calls: list[list[Message]] = []

    async def generate(self, messages: list[Message], **opts: Any) -> ModelResponse:
        self.calls.append(messages)
        return ModelResponse(
            text=self._fn(messages, opts),
            model=self.model,
            finish_reason="stop",
        )

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[str]:
        yield self._fn(messages, opts)


def _extract_ab(prompt: str) -> tuple[str, str]:
    """Extract the [A] and [B] candidate bodies from the pairwise prompt."""
    _, after_a = prompt.split("[A]\n", 1)
    body_a, after_b = after_a.split("\n\n[B]\n", 1)
    body_b = after_b.split("\n\nBetter reply", 1)[0]
    return body_a.strip(), body_b.strip()


def _content_scoring_verifier(scores: dict[str, int]) -> _StubBackend:
    """Content-aware verifier that genuinely prefers whichever candidate scores higher."""

    def _pick(messages: list[Message], _opts: dict[str, Any]) -> str:
        a, b = _extract_ab(messages[-1].content)
        sa = scores.get(a, 0)
        sb = scores.get(b, 0)
        if sa > sb:
            return "A"
        if sb > sa:
            return "B"
        return "A"  # breaks equal-score ties by position (order-swapped will cancel this!)

    return _StubBackend("verifier-content", _pick)


@pytest.mark.asyncio
async def test_pairwise_vote_consistent_preference_a_and_b():
    msgs = [Message(role="user", content="What is 2 + 2?")]
    verifier = _content_scoring_verifier({"4 (exact)": 10, "maybe 5": 1})

    assert await pairwise_vote(verifier, msgs, "4 (exact)", "maybe 5") == "A"
    assert await pairwise_vote(verifier, msgs, "maybe 5", "4 (exact)") == "B"
    # Each pairwise_vote issues 2 calls: (A, B) and (B, A)
    assert len(verifier.calls) == 4


@pytest.mark.asyncio
async def test_pairwise_vote_cancels_position_bias():
    msgs = [Message(role="user", content="Explain TCP.")]

    # Always picks option A (first slot bias)
    first_biased = _StubBackend("biased-first", lambda _m, _o: "A")
    assert await pairwise_vote(first_biased, msgs, "good answer", "bad answer") == "TIE"
    assert len(first_biased.calls) == 2

    # Always picks option B (second slot bias)
    second_biased = _StubBackend("biased-second", lambda _m, _o: "Option B")
    assert await pairwise_vote(second_biased, msgs, "good answer", "bad answer") == "TIE"
    assert len(second_biased.calls) == 2

    # Unparseable/ambiguous verifier output also returns TIE
    garbled = _StubBackend("garbled", lambda _m, _o: "Both A and B look okay.")
    assert await pairwise_vote(garbled, msgs, "x", "y") == "TIE"


@pytest.mark.asyncio
async def test_speculative_pairwise_selects_consensus_winner_across_k3():
    drafts = ["weak draft 0", "strong consensus draft 1", "mediocre draft 2"]
    idx = 0

    def _next_draft(_m: list[Message], _o: dict[str, Any]) -> str:
        nonlocal idx
        out = drafts[idx]
        idx += 1
        return out

    draft_backend = _StubBackend("fast-draft", _next_draft)
    verifier = _content_scoring_verifier(
        {
            "weak draft 0": 1,
            "strong consensus draft 1": 10,
            "mediocre draft 2": 5,
        }
    )

    backend = SpeculativeBackend(draft_backend, verifier, k=3, pairwise=True)
    resp = await backend.generate([Message(role="user", content="Solve it.")])

    assert resp.text == "strong consensus draft 1"
    assert backend.stats.calls == 1
    assert backend.stats.verifier_picked == 1
    assert backend.stats.draft_only == 0
    assert backend.stats.pairwise_ties == 0
    # 3 unordered pairs * 2 orders = 6 verifier calls
    assert len(verifier.calls) == 6


@pytest.mark.asyncio
async def test_speculative_pairwise_all_ties_falls_back_to_draft0_and_tracks_ties():
    drafts = ["draft-0", "draft-1", "draft-2"]
    idx = 0

    def _next_draft(_m: list[Message], _o: dict[str, Any]) -> str:
        nonlocal idx
        out = drafts[idx]
        idx += 1
        return out

    draft_backend = _StubBackend("fast-draft", _next_draft)
    # Pure first-slot position bias -> every pair ties
    biased_verifier = _StubBackend("biased-verifier", lambda _m, _o: "A")

    backend = SpeculativeBackend(draft_backend, biased_verifier, k=3, pairwise=True)
    resp = await backend.generate([Message(role="user", content="Pick one.")])

    assert resp.text == "draft-0"
    assert backend.stats.draft_only == 1
    assert backend.stats.verifier_picked == 0
    assert backend.stats.pairwise_ties == 3


@pytest.mark.asyncio
async def test_default_pairwise_false_preserves_prior_single_pass_behavior(monkeypatch):
    monkeypatch.delenv("AITHER_SPECULATIVE_PAIRWISE", raising=False)
    drafts = ["draft-0", "draft-1", "draft-2"]
    idx = 0

    def _next_draft(_m: list[Message], _o: dict[str, Any]) -> str:
        nonlocal idx
        out = drafts[idx]
        idx += 1
        return out

    draft_backend = _StubBackend("fast-draft", _next_draft)
    single_pass_verifier = _StubBackend("single-pass", lambda _m, _o: "2")

    backend = SpeculativeBackend(draft_backend, single_pass_verifier, k=3)
    assert backend.pairwise is False
    resp = await backend.generate([Message(role="user", content="Pick best.")])

    assert resp.text == "draft-2"
    assert len(single_pass_verifier.calls) == 1
    assert backend.stats.verifier_picked == 1
    assert backend.stats.pairwise_ties == 0

    # Env opt-in enables pairwise when pairwise=None
    monkeypatch.setenv("AITHER_SPECULATIVE_PAIRWISE", "1")
    env_backend = SpeculativeBackend(draft_backend, single_pass_verifier, k=2)
    assert env_backend.pairwise is True
    assert SpeculativeStats().pairwise_ties == 0
