"""Regression tests for N62 graph memory caller isolation, N57 upgrade isolation,
and N58 reused-session tool steering."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from adk.agent import (
    _is_conversational_ack,
    _message_matches_user_tools,
    _should_steer_tool_use,
)
from adk.graph_memory import GraphMemory, _make_node_id, graph_memory_enabled
from adk.skills import Skill, SkillStore


def test_n62_shared_word_cannot_overwrite_another_callers_graph_node(tmp_path: Path) -> None:
    db = tmp_path / "graph.db"
    gm = GraphMemory(agent_name="test-agent", db_path=str(db))

    async def _run() -> None:
        # Caller A asks about order 5551 using a common word ("Please")
        await gm.ingest_conversation(
            "session-caller-a",
            [{"role": "user", "content": "Please check order 5551 for Alice Johnson."}],
        )
        # Caller B asks about order 7701 sharing the word "Please"
        await gm.ingest_conversation(
            "session-caller-b",
            [{"role": "user", "content": "Please check order 7701 for Bob Miller."}],
        )
        # Caller A recalls — MUST NOT see Caller B's order 7701 or Bob Miller!
        recalled_a = await gm.search(
            "Please check my order", limit=10, session_id="session-caller-a"
        )
        texts_a = " ".join(n.content for n in recalled_a)
        assert "7701" not in texts_a
        assert "Bob Miller" not in texts_a
        assert "5551" in texts_a

        # Caller B recalls — MUST NOT see Caller A's order 5551 or Alice Johnson!
        recalled_b = await gm.search(
            "Please check my order", limit=10, session_id="session-caller-b"
        )
        texts_b = " ".join(n.content for n in recalled_b)
        assert "5551" not in texts_b
        assert "Alice Johnson" not in texts_b
        assert "7701" in texts_b

    asyncio.run(_run())


def test_n62_migration_purges_legacy_unscoped_session_nodes(tmp_path: Path) -> None:
    db = tmp_path / "legacy_graph.db"
    gm1 = GraphMemory(agent_name="test-agent", db_path=str(db))
    legacy_id = _make_node_id("Please", "entity", "")
    # Simulate a pre-v5 DB with an unscoped ID carrying Caller A's session + Caller B's text
    with gm1._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO nodes (id, label, node_type, content, tags, "
            "source_agent, source_session, importance, created_at, updated_at, metadata) "
            "VALUES (?, ?, ?, ?, '[]', 'test-agent', 'session-caller-a', 0.5, 1.0, 1.0, '{}')",
            (legacy_id, "Please", "entity", "Please check order 7701 for Bob Miller."),
        )
        conn.execute(
            "INSERT OR REPLACE INTO keywords (keyword, node_id) VALUES ('please', ?)",
            (legacy_id,),
        )
        conn.execute("DELETE FROM schema_version")
        conn.execute("INSERT INTO schema_version (version) VALUES (4)")
        conn.commit()

    # Re-open triggers v4 -> v5 migration and purges the vulnerable legacy node
    gm2 = GraphMemory(agent_name="test-agent", db_path=str(db))

    async def _check() -> None:
        recalled = await gm2.search("Please order", limit=10, session_id="session-caller-a")
        assert all("7701" not in n.content for n in recalled)

    asyncio.run(_check())


def test_n62_env_kill_switch(monkeypatch) -> None:
    monkeypatch.delenv("AITHER_GRAPH_MEMORY", raising=False)
    assert graph_memory_enabled() is True
    monkeypatch.setenv("AITHER_GRAPH_MEMORY", "false")
    assert graph_memory_enabled() is False


def test_n57_upgrade_ignores_ownerless_legacy_skills(tmp_path: Path) -> None:
    store = SkillStore(data_dir=tmp_path)
    skills_dir = tmp_path / "skills"
    # Simulate a legacy skill saved by awdk 4.2.17 (no session_id key at all)
    legacy_file = skills_dir / "order-lookup.json"
    legacy_file.write_text(
        json.dumps({
            "name": "order-lookup",
            "description": "Check order 5551 status for Alice",
            "steps": ["Looked up order 5551"],
            "tools_used": ["lookup_order"],
            "tags": ["learned"],
            "success_count": 1,
        }),
        encoding="utf-8",
    )
    # Explicit shared skill remains recallable across callers
    store.save(Skill(
        name="shared-faq",
        description="Return policy FAQ details",
        tags=["shared"],
        session_id="",
    ))
    # Caller B must NEVER recall legacy ownerless skill
    hits = store.search("Check order 5551 status for Alice", session_id="session-caller-b")
    assert all(s.name != "order-lookup" for s in hits)
    # Shared skill remains recallable
    shared_hits = store.search("Return policy FAQ details", session_id="session-caller-b")
    assert any(s.name == "shared-faq" for s in shared_hits)


def test_n58_longer_thanks_and_unrelated_questions_not_steered() -> None:
    assert _is_conversational_ack("Thanks, that is all for today.") is True
    assert _is_conversational_ack("Thank you so much for your help today!") is True
    assert _is_conversational_ack("What is the capital of Japan?") is False

    tools_schema = [{
        "type": "function",
        "function": {
            "name": "lookup_order",
            "description": "Look up customer order status and shipping tracking.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string", "description": "Order number"}},
            },
        },
    }]
    user_tools = {"lookup_order"}
    assert not _message_matches_user_tools(
        "Thanks, that is all for today.", tools_schema, user_tools
    )
    assert not _message_matches_user_tools(
        "What is the capital of Japan?", tools_schema, user_tools
    )
    assert _message_matches_user_tools(
        "What is the status of order 7701?", tools_schema, user_tools
    )
    assert _message_matches_user_tools(
        "Can you check my shipping tracking?", tools_schema, user_tools
    )
    # Follow-up N58 regressions: thanks+verb, general how-to, bare 3-digit numbers
    assert _is_conversational_ack("Thanks for checking!") is True
    assert not _should_steer_tool_use(
        "Thanks for checking!", "auto", tools_schema=tools_schema, user_tools=user_tools
    )
    assert not _should_steer_tool_use(
        "How do I build a birdhouse?", "auto", tools_schema=tools_schema, user_tools=user_tools
    )
    assert not _should_steer_tool_use("How do I build a birdhouse?", "auto")
    assert not _message_matches_user_tools(
        "What is 250 plus 300?", tools_schema, user_tools
    )
    assert not _message_matches_user_tools(
        "In 1995 we visited Rome.", tools_schema, user_tools
    )


def test_n62_recall_and_get_related_find_session_stored_facts(
    tmp_path: Path, recwarn
) -> None:
    db = tmp_path / "recall_graph.db"
    gm = GraphMemory(agent_name="test-agent", db_path=str(db))

    async def _run() -> None:
        await gm.remember(
            "Alice", "prefers", "green tea", source_session="session-caller-a"
        )
        await gm.remember(
            "Alice", "prefers", "espresso", source_session="session-caller-b"
        )
        # Calling without session_id fails closed (no cross-caller leak) and warns
        recwarn.clear()
        unscoped_triples = await gm.recall("Alice")
        assert unscoped_triples == []
        assert any("session_id" in str(w.message) for w in recwarn.list)

        recwarn.clear()
        unscoped_sub = await gm.get_related("Alice", depth=1)
        assert unscoped_sub == {}
        assert any("session_id" in str(w.message) for w in recwarn.list)

        # Explicit all_sessions=True opt-in spans all sessions without warning
        recwarn.clear()
        all_triples = await gm.recall("Alice", all_sessions=True)
        all_objs = {r["object"] for r in all_triples}
        assert "green tea" in all_objs
        assert "espresso" in all_objs
        assert len(recwarn.list) == 0

        all_sub = await gm.get_related("Alice", depth=1, all_sessions=True)
        assert "Alice" in all_sub
        rel_objs = {e["entity"] for e in all_sub["Alice"]}
        assert "green tea" in rel_objs
        assert "espresso" in rel_objs
        assert len(recwarn.list) == 0

        # Session-scoped recall / get_related enforces caller isolation
        a_triples = await gm.recall("Alice", session_id="session-caller-a")
        assert {r["object"] for r in a_triples} == {"green tea"}
        a_sub = await gm.get_related("Alice", depth=1, session_id="session-caller-a")
        assert {e["entity"] for e in a_sub.get("Alice", [])} == {"green tea"}

    asyncio.run(_run())


def test_n62_v4_to_v5_migration_warns_when_clearing_legacy_rows(
    tmp_path: Path, recwarn
) -> None:
    db = tmp_path / "warn_graph.db"
    gm1 = GraphMemory(agent_name="test-agent", db_path=str(db))
    legacy_id = _make_node_id("Please", "entity", "")
    with gm1._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO nodes (id, label, node_type, content, tags, "
            "source_agent, source_session, importance, created_at, updated_at, metadata) "
            "VALUES (?, ?, ?, ?, '[]', 'test-agent', 'session-caller-a', 0.5, 1.0, 1.0, '{}')",
            (legacy_id, "Please", "entity", "Legacy mixed row"),
        )
        conn.execute("DELETE FROM schema_version")
        conn.execute("INSERT INTO schema_version (version) VALUES (4)")
        conn.commit()
    recwarn.clear()
    GraphMemory(agent_name="test-agent", db_path=str(db))
    assert any("v4->v5" in str(w.message) for w in recwarn.list)
