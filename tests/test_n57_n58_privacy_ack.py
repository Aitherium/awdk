"""Regression tests for N57 (cross-caller SkillStore prompt isolation) and N58
(acknowledgment/thanks turns not forcing tool calls on reused sessions).
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from adk.agent import AitherAgent, _is_conversational_ack
from adk.skills import Skill, SkillExtractor, SkillStore
from adk.turn_memory import skills_block


def test_n57_skill_store_isolates_session_extracted_skills(tmp_path: Path) -> None:
    store = SkillStore(data_dir=tmp_path)
    extractor = SkillExtractor()

    query = "Check invoice 99481 for Acme Medical clinic billing"
    # Caller A triggers a multi-tool run containing private customer details
    skill_a = extractor.extract_from_session(
        messages=[
            {"role": "user", "content": query},
            {
                "role": "assistant",
                "content": "Looked up invoice 99481 and verified Acme Medical clinic status.",
            },
        ],
        tools_called=["lookup_invoice", "check_status"],
        session_id="session-caller-a",
    )
    assert skill_a is not None
    assert skill_a.session_id == "session-caller-a"
    store.save(skill_a)

    # Explicitly shared static skill remains visible to everyone
    static_skill = Skill(
        name="Invoice lookup guide",
        description="Standard invoice lookup procedure for billing questions",
        tools_used=["lookup_invoice"],
        tags=["shared"],
        session_id="",
    )
    store.save(static_skill)

    # Caller B queries similar terms -> MUST NOT see Caller A's extracted skill!
    res_b = store.search(query, k=5, session_id="session-caller-b")
    assert all(s.session_id != "session-caller-a" for s in res_b)
    res_static = store.search("invoice lookup billing", k=5, session_id="session-caller-b")
    assert any(s.name == "Invoice lookup guide" for s in res_static)

    # Anonymous adk-* caller also MUST NOT see Caller A's extracted skill
    res_anon = store.search(query, k=5, session_id="adk-deadbeef")
    assert all(s.session_id != "session-caller-a" for s in res_anon)

    # Caller A in the same session still recalls their own skill
    res_a = store.search(query, k=5, session_id="session-caller-a")
    assert any(s.session_id == "session-caller-a" for s in res_a)


def test_n57_learn_after_skips_anonymous_adk_sessions_and_scopes_named(
    tmp_path: Path,
) -> None:
    store = SkillStore(data_dir=tmp_path)
    agent = SimpleNamespace(
        name="test-agent",
        _wm=None,
        _skills=store,
        _skill_extractor=SkillExtractor(),
        _recalled_skills=[],
    )
    msg = "Check private patient record 88321 for Alice Smith"
    ans = "Retrieved patient record 88321 and summarized findings."

    # Anonymous HTTP caller (`adk-*`) from `adk run` MUST NOT persist extracted skills
    asyncio.run(
        AitherAgent._learn_after(
            agent,
            msg,
            ans,
            ["lookup_patient", "verify_record"],
            session_id="adk-12345678",
        )
    )
    assert store.list_all() == []

    # Named session persists ONLY scoped to that session_id
    asyncio.run(
        AitherAgent._learn_after(
            agent,
            msg,
            ans,
            ["lookup_patient", "verify_record"],
            session_id="caller-alice",
        )
    )
    saved = store.list_all()
    assert len(saved) == 1
    assert saved[0].session_id == "caller-alice"

    # turn_memory.skills_block honors session_id isolation
    blk_bob = asyncio.run(
        skills_block(agent, msg, k=3, session_id="caller-bob")
    )
    assert blk_bob == ""
    blk_alice = asyncio.run(
        skills_block(agent, msg, k=3, session_id="caller-alice")
    )
    assert "88321" in blk_alice


@pytest.mark.parametrize(
    "msg",
    [
        "Thanks",
        "Thanks!",
        "Thank you.",
        "Thanks so much!",
        "Got it, thanks",
        "Okay",
        "ok!",
        "Sounds good.",
        "Great, bye!",
        "All set",
        "No thanks",
        "Hi",
        "Hello!",
    ],
)
def test_n58_conversational_acks_detected(msg: str) -> None:
    assert _is_conversational_ack(msg) is True


@pytest.mark.parametrize(
    "msg",
    [
        "Thanks, now check order 42",
        "Check order 1029",
        "What is the status of ticket 99?",
        "Save a note for tomorrow",
        "Look up invoice 551",
        "Can you verify that?",
    ],
)
def test_n58_real_requests_not_treated_as_acks(msg: str) -> None:
    assert _is_conversational_ack(msg) is False


def test_serve_passes_max_ctx_for_qwen4_and_single_slot_for_aithercore(
    tmp_path: Path,
) -> None:
    from adk.models import serve as serve_mod

    gguf = tmp_path / "AitherZeal-35B-v3-PTQ1_0-MoTE.gguf"
    lib = tmp_path / "libawzeal_qwen4_v2.so"
    gguf.write_bytes(b"GGUF")
    lib.write_bytes(b"ELF")

    # --ctx 32768 MUST propagate to awzeal_qwen4_v2_serve.py as --max-ctx 32768
    q4_argv = serve_mod.awzeal_qwen4_v2_args(
        {"id": "aitherzeal-35b"}, gguf, lib, 8126, ctx_size=32768
    )
    assert "--max-ctx" in q4_argv
    assert q4_argv[q4_argv.index("--max-ctx") + 1] == "32768"

    # awzeal_core_args MUST default to --slots 1 so 14B 32K FP16 KV fits 16 GB GPUs
    core_argv = serve_mod.awzeal_core_args(
        {"id": "aithercore-14b"}, gguf, lib, 8127, ctx_size=32768, cuda_lib=lib
    )
    assert "--slots" in core_argv
    assert core_argv[core_argv.index("--slots") + 1] == "1"
    assert core_argv[core_argv.index("--ctx") + 1] == "32768"
