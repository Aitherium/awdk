"""Regression tests for awdk 4.2.22 audit fixes:

1. Follow-up numeric-ID tool-forcing ("What about 9246?") + false-positive guard
   ("What is the status of the Japanese economy?").
2. Stale awzeal-core checkout detection on upgrade (auto-update or fail-closed).
3. Cross-caller fact leak prevention in GraphMemory.recall() / get_related().
4. Pre-migration backup + upfront notice before destructive v4->v5 graph cleanup,
   and no false "migration skipped" warning on brand-new / empty stores.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest

from adk.agent import (
    AitherAgent,
    _is_followup_id_reference,
    _message_matches_user_tools,
    _should_steer_tool_use,
)
from adk.graph_memory import GraphMemory, _make_node_id
from adk.llm.base import LLMResponse, ToolCall
from adk.models import serve

_ORDER_TOOL_SCHEMA = [{
    "type": "function",
    "function": {
        "name": "lookup_order",
        "description": "Look up customer order status and shipping tracking.",
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Order number"},
            },
        },
    },
}]
_ORDER_USER_TOOLS = {"lookup_order"}


# ── 1. Follow-up numeric-ID tool forcing & Japanese economy false positive ──


def test_followup_id_reference_forces_tool_after_prior_numeric_id_call() -> None:
    prior_traces = [{
        "assistant_content": "Order 7701 is currently in transit.",
        "calls": [{
            "id": "call_1",
            "name": "lookup_order",
            "arguments": json.dumps({"order_id": "7701"}),
            "result": '{"status": "in_transit"}',
        }],
    }]

    assert _is_followup_id_reference("What about 9246?", prior_traces, _ORDER_USER_TOOLS)
    assert _is_followup_id_reference("And 1024?", prior_traces, _ORDER_USER_TOOLS)
    assert _is_followup_id_reference("Check 9246", prior_traces, _ORDER_USER_TOOLS)
    assert _is_followup_id_reference("9246?", prior_traces, _ORDER_USER_TOOLS)
    assert _should_steer_tool_use(
        "What about 9246?",
        "auto",
        tools_schema=_ORDER_TOOL_SCHEMA,
        user_tools=_ORDER_USER_TOOLS,
        prior_traces=prior_traces,
    )

    # Arithmetic, calendar years, acknowledgments, and unrelated questions must NOT force
    assert not _is_followup_id_reference("What is 250 plus 300?", prior_traces, _ORDER_USER_TOOLS)
    assert not _is_followup_id_reference("250 times 3", prior_traces, _ORDER_USER_TOOLS)
    assert not _is_followup_id_reference(
        "What is 1000 plus 2000?", prior_traces, _ORDER_USER_TOOLS
    )
    assert not _is_followup_id_reference(
        "In 1995 we visited Rome.", prior_traces, _ORDER_USER_TOOLS
    )
    assert not _is_followup_id_reference("Thanks for checking!", prior_traces, _ORDER_USER_TOOLS)
    assert not _is_followup_id_reference(
        "What is the status of the Japanese economy?", prior_traces, _ORDER_USER_TOOLS
    )

    # No prior numeric ID call -> bare 4-digit number does not force
    non_id_traces = [{
        "assistant_content": "It is sunny in Tokyo.",
        "calls": [{
            "id": "call_w",
            "name": "lookup_order",
            "arguments": json.dumps({"city": "Tokyo"}),
            "result": '{"weather": "sunny"}',
        }],
    }]
    assert not _is_followup_id_reference("What about 9246?", non_id_traces, _ORDER_USER_TOOLS)


def test_japanese_economy_status_does_not_force_tool() -> None:
    msg = "What is the status of the Japanese economy?"
    assert not _message_matches_user_tools(msg, _ORDER_TOOL_SCHEMA, _ORDER_USER_TOOLS)
    assert not _should_steer_tool_use(
        msg, "auto", tools_schema=_ORDER_TOOL_SCHEMA, user_tools=_ORDER_USER_TOOLS
    )
    assert not _should_steer_tool_use(msg, "auto")

    # Genuine order status queries still match
    assert _message_matches_user_tools(
        "What is the status of order 7701?", _ORDER_TOOL_SCHEMA, _ORDER_USER_TOOLS
    )
    assert _should_steer_tool_use(
        "What is the status of order 7701?",
        "auto",
        tools_schema=_ORDER_TOOL_SCHEMA,
        user_tools=_ORDER_USER_TOOLS,
    )


def test_agent_chat_e2e_forces_tool_on_9246_and_not_japanese_economy(tmp_path: Path) -> None:
    """End-to-end multi-turn ReAct test:
    - Turn 1 calls lookup_order(order_id="7701").
    - Turn 2 ("What about 9246?") initially tries to fabricate plain text ->
      agent forces retry with tool_choice="required" -> tool executes for 9246.
    - Turn 3 ("What is the status of the Japanese economy?") answers directly
      with ZERO forced tool retry.
    """
    class _FakeLLM:
        def __init__(self) -> None:
            self.calls: list[dict] = []
            self._turn2_attempts = 0

        async def chat(self, messages, tools=None, tool_choice=None, **_kw):
            last_user = next(
                (m.content for m in reversed(messages) if getattr(m, "role", "") == "user"),
                "",
            )
            has_tool_result = any(
                getattr(m, "role", "") == "tool" and "9246" in (m.content or "")
                for m in messages
            )
            has_7701_result = any(
                getattr(m, "role", "") == "tool" and "7701" in (m.content or "")
                for m in messages
            )
            self.calls.append({"last_user": last_user, "tool_choice": tool_choice})

            if "economy" in last_user.lower():
                return LLMResponse(
                    content="Japan has a large developed economy.",
                    model="fake-small-4b",
                    finish_reason="stop",
                )
            if tool_choice == "required" and not has_tool_result:
                return LLMResponse(
                    content="",
                    model="fake-small-4b",
                    tool_calls=[
                        ToolCall(id="tc_2", name="lookup_order", arguments={"order_id": "9246"})
                    ],
                    finish_reason="tool_calls",
                )
            if has_tool_result:
                return LLMResponse(
                    content="Order 9246 is backordered.",
                    model="fake-small-4b",
                    finish_reason="stop",
                )
            if "9246" in last_user:
                self._turn2_attempts += 1
                # Small model tries to invent an answer without calling the tool
                return LLMResponse(
                    content="Order 9246 was probably delivered yesterday.",
                    model="fake-small-4b",
                    finish_reason="stop",
                )
            if "7701" in last_user and not has_7701_result:
                return LLMResponse(
                    content="",
                    model="fake-small-4b",
                    tool_calls=[
                        ToolCall(
                            id="tc_1",
                            name="lookup_order",
                            arguments={"order_id": "7701"},
                        )
                    ],
                    finish_reason="tool_calls",
                )
            if has_7701_result and "economy" not in last_user:
                return LLMResponse(
                    content="Order 7701 shipped via UPS.",
                    model="fake-small-4b",
                    finish_reason="stop",
                )
            return LLMResponse(
                content="Japan has a large developed economy.",
                model="fake-small-4b",
                finish_reason="stop",
            )

    llm = _FakeLLM()
    agent = AitherAgent(
        name="order-assistant",
        llm=llm,
        builtin_tools=False,
        load_packs=False,
    )
    agent._graph = None
    invoked: list[str] = []

    def lookup_order(order_id: str) -> str:
        """Look up customer order status and shipping tracking."""
        invoked.append(order_id)
        if order_id == "9246":
            return json.dumps({"order_id": "9246", "status": "backordered"})
        return json.dumps({"order_id": order_id, "status": "shipped"})

    agent.tool(lookup_order)

    async def _run() -> None:
        r1 = await agent.chat("What is the status of order 7701?", session_id="s-order")
        assert "7701" in invoked
        assert "7701" in r1.content

        r2 = await agent.chat("What about 9246?", session_id="s-order")
        assert "9246" in invoked
        assert "backordered" in r2.content
        assert any(c["tool_choice"] == "required" for c in llm.calls)

        before_econ_calls = len(llm.calls)
        r3 = await agent.chat(
            "What is the status of the Japanese economy?", session_id="s-order"
        )
        econ_calls = llm.calls[before_econ_calls:]
        assert len(econ_calls) == 1
        assert econ_calls[0]["tool_choice"] != "required"
        assert "economy" in r3.content.lower()

    asyncio.run(_run())


# ── 2. Stale awzeal-core detection & auto-update / fail-closed refusal ──


def _make_fake_git_core(base: Path, *, commit: str) -> tuple[Path, Path]:
    (base / ".git").mkdir(parents=True, exist_ok=True)
    (base / "Makefile").write_text("cpu:\n\t@true\n", encoding="utf-8")
    (base / "python").mkdir(parents=True, exist_ok=True)
    serve_py = base / "python" / "awzeal_serve.py"
    serve_py.write_text("# fake serve\n", encoding="utf-8")
    (base / "build").mkdir(parents=True, exist_ok=True)
    lib_so = base / "build" / "libawzeal_bonsai.so"
    lib_so.write_bytes(b"\x7fELF")
    (base / serve.AWZEAL_CORE_BUILD_STAMP).write_text(f"{commit}\n", encoding="utf-8")
    return serve_py, lib_so


def test_stale_awzeal_core_auto_updates_and_rebuilds(tmp_path: Path, monkeypatch) -> None:
    old_sha = "a4f153ba5027e3dc5ee28c1681648469f943da3d"
    pinned = serve.AWZEAL_CORE_PINNED_COMMIT
    core_dir = tmp_path / "awzeal-core"
    serve_py, lib_so = _make_fake_git_core(core_dir, commit=old_sha)
    monkeypatch.setenv("AITHER_AWZEAL_CORE_DIR", str(core_dir))
    monkeypatch.delenv("AITHER_OFFLINE", raising=False)
    monkeypatch.delenv("AITHER_AWZEAL_ALLOW_STALE", raising=False)

    state = {"head": old_sha}
    calls: list[list[str]] = []

    def fake_which(name: str):
        return f"/usr/bin/{name}" if name in ("git", "make", "gcc") else None

    def fake_run(cmd, **_kw):
        calls.append(list(cmd))
        if "rev-parse" in cmd:
            return SimpleNamespace(returncode=0, stdout=state["head"] + "\n", stderr="")
        if "merge-base" in cmd:
            rc = 0 if state["head"] == pinned else 1
            return SimpleNamespace(returncode=rc, stdout="", stderr="")
        if "fetch" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "checkout" in cmd:
            state["head"] = pinned
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:1] == ["make"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(serve.shutil, "which", fake_which)
    monkeypatch.setattr(serve.subprocess, "run", fake_run)

    notes: list[str] = []
    got_serve, got_lib = serve.ensure_awzeal_core(say=notes.append)
    assert got_serve == serve_py
    assert got_lib == lib_so
    assert state["head"] == pinned
    assert (core_dir / serve.AWZEAL_CORE_BUILD_STAMP).read_text(encoding="utf-8").strip() == pinned
    assert any("fetch" in c and pinned in c for c in calls)
    assert any("checkout" in c and pinned in c for c in calls)
    assert any(c[:1] == ["make"] for c in calls)
    assert any("stale" in line.lower() and old_sha[:10] in line for line in notes)


def test_stale_awzeal_core_refuses_silent_carryover_when_offline(
    tmp_path: Path, monkeypatch
) -> None:
    old_sha = "a4f153ba5027e3dc5ee28c1681648469f943da3d"
    core_dir = tmp_path / "awzeal-core"
    _make_fake_git_core(core_dir, commit=old_sha)
    monkeypatch.setenv("AITHER_AWZEAL_CORE_DIR", str(core_dir))
    monkeypatch.setenv("AITHER_OFFLINE", "1")
    monkeypatch.delenv("AITHER_AWZEAL_ALLOW_STALE", raising=False)

    def fake_run(cmd, **_kw):
        if "rev-parse" in cmd:
            return SimpleNamespace(returncode=0, stdout=old_sha + "\n", stderr="")
        if "merge-base" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        raise AssertionError(f"unexpected command while offline: {cmd}")

    monkeypatch.setattr(serve.subprocess, "run", fake_run)

    with pytest.raises(serve.ServeError) as exc_info:
        serve.ensure_awzeal_core(say=lambda _s: None)
    msg = str(exc_info.value)
    assert old_sha[:10] in msg
    assert serve.AWZEAL_CORE_PINNED_COMMIT[:10] in msg
    assert "AITHER_OFFLINE=1" in msg


def test_stale_awzeal_core_allows_newer_descendant_commit(tmp_path: Path, monkeypatch) -> None:
    newer_sha = "ffffffffffffffffffffffffffffffffffffffff"
    core_dir = tmp_path / "awzeal-core"
    _make_fake_git_core(core_dir, commit=newer_sha)
    monkeypatch.setenv("AITHER_AWZEAL_CORE_DIR", str(core_dir))

    def fake_run(cmd, **_kw):
        if "rev-parse" in cmd:
            return SimpleNamespace(returncode=0, stdout=newer_sha + "\n", stderr="")
        if "merge-base" in cmd:
            # Pinned commit IS an ancestor of HEAD -> checkout is newer, not stale
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"should not update when HEAD includes pinned: {cmd}")

    monkeypatch.setattr(serve.subprocess, "run", fake_run)
    stale, installed = serve.is_awzeal_core_stale(core_dir)
    assert stale is False
    assert installed == newer_sha


def test_stale_awzeal_core_allow_stale_override_warns_loudly(
    tmp_path: Path, monkeypatch, recwarn
) -> None:
    old_sha = "a4f153ba5027e3dc5ee28c1681648469f943da3d"
    core_dir = tmp_path / "awzeal-core"
    serve_py, lib_so = _make_fake_git_core(core_dir, commit=old_sha)
    monkeypatch.setenv("AITHER_AWZEAL_CORE_DIR", str(core_dir))
    monkeypatch.setenv("AITHER_AWZEAL_ALLOW_STALE", "1")
    monkeypatch.setenv("AITHER_OFFLINE", "1")

    def fake_run(cmd, **_kw):
        if "rev-parse" in cmd:
            return SimpleNamespace(returncode=0, stdout=old_sha + "\n", stderr="")
        if "merge-base" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(serve.subprocess, "run", fake_run)
    recwarn.clear()
    notes: list[str] = []
    got_serve, got_lib = serve.ensure_awzeal_core(say=notes.append)
    assert got_serve == serve_py
    assert got_lib == lib_so
    assert any("AITHER_AWZEAL_ALLOW_STALE" in str(w.message) for w in recwarn.list)
    assert any(old_sha[:10] in line for line in notes)


def test_stale_awzeal_core_detected_via_build_stamp_without_git(
    tmp_path: Path, monkeypatch
) -> None:
    old_sha = "a4f153ba5027e3dc5ee28c1681648469f943da3d"
    core_dir = tmp_path / "awzeal-core-nogit"
    (core_dir / "python").mkdir(parents=True)
    (core_dir / "python" / "awzeal_serve.py").write_text("# serve\n", encoding="utf-8")
    (core_dir / "build").mkdir(parents=True)
    (core_dir / "build" / "libawzeal_bonsai.so").write_bytes(b"\x7fELF")
    (core_dir / serve.AWZEAL_CORE_BUILD_STAMP).write_text(f"{old_sha}\n", encoding="utf-8")
    monkeypatch.setenv("AITHER_AWZEAL_CORE_DIR", str(core_dir))
    monkeypatch.delenv("AITHER_OFFLINE", raising=False)
    monkeypatch.delenv("AITHER_AWZEAL_ALLOW_STALE", raising=False)

    stale, installed = serve.is_awzeal_core_stale(core_dir)
    assert stale is True
    assert installed == old_sha

    with pytest.raises(serve.ServeError) as exc_info:
        serve.ensure_awzeal_core(say=lambda _s: None)
    assert "not a git checkout" in str(exc_info.value)


def test_awdk_version_bumped_to_4_2_22() -> None:
    import re

    root = Path(__file__).resolve().parent.parent
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    init_py = (root / "adk" / "__init__.py").read_text(encoding="utf-8")
    m_py = re.search(r'^version\s*=\s*"(\d+\.\d+\.\d+)"', pyproject, re.MULTILINE)
    m_in = re.search(r'__version__\s*=\s*"(\d+\.\d+\.\d+)"', init_py)
    assert m_py and m_in
    assert m_py.group(1) == m_in.group(1)
    ver_tuple = tuple(int(p) for p in m_py.group(1).split("."))
    assert ver_tuple >= (4, 2, 22)


# ── 3. Cross-caller fact leak prevention in recall() & get_related() ──


def test_recall_and_get_related_fail_closed_and_warn_without_session_id(
    tmp_path: Path, recwarn
) -> None:
    db = tmp_path / "isolation.db"
    gm = GraphMemory(agent_name="test-agent", db_path=str(db))

    async def _run() -> None:
        # Global fact (unscoped) + two private session facts
        await gm.remember("Policy", "has", "30-day return window")
        await gm.remember("Policy", "override", "VIP-Alice-999", source_session="sess-a")
        await gm.remember("Policy", "override", "VIP-Bob-888", source_session="sess-b")

        # Without session_id: returns ONLY global fact, never leaks sess-a or sess-b, and warns
        recwarn.clear()
        triples = await gm.recall("Policy")
        assert {r["object"] for r in triples} == {"30-day return window"}
        assert any("session_id" in str(w.message) for w in recwarn.list)

        recwarn.clear()
        sub = await gm.get_related("Policy", depth=1)
        assert {e["entity"] for e in sub.get("Policy", [])} == {"30-day return window"}
        assert any("session_id" in str(w.message) for w in recwarn.list)

        # With explicit session_id: gets own session + global, zero warning
        recwarn.clear()
        triples_a = await gm.recall("Policy", session_id="sess-a")
        assert {r["object"] for r in triples_a} == {"30-day return window", "VIP-Alice-999"}
        sub_a = await gm.get_related("Policy", depth=1, session_id="sess-a")
        assert {e["entity"] for e in sub_a.get("Policy", [])} == {
            "30-day return window",
            "VIP-Alice-999",
        }
        assert not recwarn.list

        # With explicit all_sessions=True: gets all facts, zero warning
        recwarn.clear()
        triples_all = await gm.recall("Policy", all_sessions=True)
        assert {r["object"] for r in triples_all} == {
            "30-day return window",
            "VIP-Alice-999",
            "VIP-Bob-888",
        }
        sub_all = await gm.get_related("Policy", depth=1, all_sessions=True)
        assert {e["entity"] for e in sub_all.get("Policy", [])} == {
            "30-day return window",
            "VIP-Alice-999",
            "VIP-Bob-888",
        }
        assert not recwarn.list

        # Combining session_id and all_sessions=True raises ValueError
        with pytest.raises(ValueError):
            await gm.recall("Policy", session_id="sess-a", all_sessions=True)
        with pytest.raises(ValueError):
            await gm.get_related("Policy", session_id="sess-a", all_sessions=True)

    asyncio.run(_run())


def test_auto_detect_edges_never_links_across_sessions_or_same_label_with_live_embeddings(
    tmp_path: Path, monkeypatch
) -> None:
    """Deterministic regression test with non-empty constant embeddings:
    similarity auto-linking (EdgeType.RELATED) and TAG_SIBLING must never link
    nodes across different sessions or self-link identical labels across scopes.
    """
    db = tmp_path / "embed_isolation.db"
    gm = GraphMemory(agent_name="test-agent", db_path=str(db))

    async def _const_embed(_text: str) -> list[float]:
        return [1.0, 0.0, 0.0]

    monkeypatch.setattr(gm, "_embed", _const_embed)

    async def _run() -> None:
        await gm.remember("Policy", "has", "30-day return window")
        await gm.remember("Policy", "override", "VIP-Alice-999", source_session="sess-a")
        await gm.remember("Policy", "override", "VIP-Bob-888", source_session="sess-b")

        # recall() and get_related() must never return 'Policy' as a self-linked object
        # or leak another caller's session facts even when live embeddings match 1.0.
        triples_a = await gm.recall("Policy", session_id="sess-a")
        assert {r["object"] for r in triples_a} == {"30-day return window", "VIP-Alice-999"}
        triples_all = await gm.recall("Policy", all_sessions=True)
        assert {r["object"] for r in triples_all} == {
            "30-day return window",
            "VIP-Alice-999",
            "VIP-Bob-888",
        }
        sub_a = await gm.get_related("Policy", depth=1, session_id="sess-a")
        assert {e["entity"] for e in sub_a.get("Policy", [])} == {
            "30-day return window",
            "VIP-Alice-999",
        }
        sub_all = await gm.get_related("Policy", depth=1, all_sessions=True)
        assert {e["entity"] for e in sub_all.get("Policy", [])} == {
            "30-day return window",
            "VIP-Alice-999",
            "VIP-Bob-888",
        }

        # Shared tags across two different sessions must also never create cross-session edges
        await gm.add_node(
            "NoteA", content="Alpha secret", tags=["billing", "vip"], source_session="sess-a"
        )
        await gm.add_node(
            "NoteB", content="Beta secret", tags=["billing", "vip"], source_session="sess-b"
        )
        with gm._connect() as conn:
            cross_edges = conn.execute(
                "SELECT s.source_session, t.source_session, e.relation "
                "FROM edges e "
                "JOIN nodes s ON e.source_id = s.id "
                "JOIN nodes t ON e.target_id = t.id "
                "WHERE s.source_session != t.source_session"
            ).fetchall()
            assert cross_edges == [], f"Found cross-session edges: {cross_edges}"

        sub_a2 = await gm.get_related("Policy", depth=1, session_id="sess-a")
        entities_a2 = {e["entity"] for e in sub_a2.get("Policy", [])}
        assert "NoteB" not in entities_a2
        assert "VIP-Bob-888" not in entities_a2
        assert "Policy" not in entities_a2

    asyncio.run(_run())


# ── 4. Pre-migration backup, upfront notice, and no false "migration skipped" ──


def test_fresh_graph_store_never_logs_migration_skipped(
    tmp_path: Path, caplog, recwarn
) -> None:
    db = tmp_path / "brand_new.db"
    caplog.set_level(logging.WARNING, logger="adk.graph_memory")
    recwarn.clear()

    GraphMemory(agent_name="test-agent", db_path=str(db))

    assert not any("migration skipped" in rec.message.lower() for rec in caplog.records)
    assert not any("migration" in str(w.message).lower() for w in recwarn.list)
    # No backup file should be created for a fresh store
    assert list(tmp_path.glob("*backup*")) == []


def test_v4_to_v5_migration_backs_up_and_warns_before_deleting(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    db = tmp_path / "legacy_v4.db"
    gm1 = GraphMemory(agent_name="test-agent", db_path=str(db))
    legacy_id = _make_node_id("Passport", "entity", "")
    global_id = _make_node_id("CompanyPolicy", "entity", "")
    with gm1._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO nodes (id, label, node_type, content, tags, "
            "source_agent, source_session, importance, created_at, updated_at, metadata) "
            "VALUES (?, ?, ?, ?, '[]', 'test-agent', 'session-caller-a', 0.8, 1.0, 1.0, '{}')",
            (legacy_id, "Passport", "entity", "Legacy pre-4.2.20 user fact"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO nodes (id, label, node_type, content, tags, "
            "source_agent, source_session, importance, created_at, updated_at, metadata) "
            "VALUES (?, ?, ?, ?, '[]', 'test-agent', '', 0.8, 1.0, 1.0, '{}')",
            (global_id, "CompanyPolicy", "entity", "Global fact that must survive"),
        )
        conn.execute("DELETE FROM schema_version")
        conn.execute("INSERT INTO schema_version (version) VALUES (4)")
        conn.commit()

    # Verify ordering: backup + warning MUST happen BEFORE any DELETE executes
    events: list[str] = []
    orig_backup = GraphMemory._backup_db_before_migration
    orig_warn = warnings.warn

    def spy_backup(self_obj, conn, *, tag="pre-v5"):
        res = orig_backup(self_obj, conn, tag=tag)
        events.append("backup")
        return res

    def spy_warn(message, *args, **kwargs):
        if "v4->v5" in str(message):
            # Confirm legacy row STILL EXISTS in DB when the upfront notice fires!
            with sqlite3.connect(str(db)) as check_conn:
                still_present = check_conn.execute(
                    "SELECT COUNT(*) FROM nodes WHERE id = ?", (legacy_id,)
                ).fetchone()[0]
            assert still_present == 1, "Upfront notice must fire BEFORE destructive delete"
            events.append("notice")
        return orig_warn(message, *args, **kwargs)

    monkeypatch.setattr(GraphMemory, "_backup_db_before_migration", spy_backup)
    monkeypatch.setattr(warnings, "warn", spy_warn)

    gm2 = GraphMemory(agent_name="test-agent", db_path=str(db))
    captured = capsys.readouterr()

    # 1. Ordering verified: backup -> upfront notice -> delete
    assert events == ["backup", "notice"]
    assert gm2.last_migration_backup is not None
    backup_file = Path(gm2.last_migration_backup)
    assert backup_file.is_file()
    assert str(backup_file) in captured.err

    # 2. Backup file contains the intact pre-migration legacy row
    with sqlite3.connect(str(backup_file)) as bconn:
        row = bconn.execute(
            "SELECT label, content, source_session FROM nodes WHERE id = ?", (legacy_id,)
        ).fetchone()
    assert row == ("Passport", "Legacy pre-4.2.20 user fact", "session-caller-a")

    # 3. Live migrated DB purged the legacy unscoped session row and preserved global row
    with gm2._connect() as conn:
        legacy_count = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE id = ?", (legacy_id,)
        ).fetchone()[0]
        global_count = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE id = ?", (global_id,)
        ).fetchone()[0]
        assert legacy_count == 0
        assert global_count == 1
        meta_row = conn.execute(
            "SELECT value FROM meta WHERE key = 'v5_migration_backup'"
        ).fetchone()
        assert meta_row is not None and meta_row[0] == str(backup_file)


def test_cli_supports_short_version_flag(capsys) -> None:
    from adk import cli

    parser = cli.get_parser()
    with pytest.raises(SystemExit) as exc_short:
        parser.parse_args(["-V"])
    assert exc_short.value.code == 0
    out_short = capsys.readouterr().out
    assert "adk " in out_short

    with pytest.raises(SystemExit) as exc_long:
        parser.parse_args(["--version"])
    assert exc_long.value.code == 0
    out_long = capsys.readouterr().out
    assert out_short == out_long


# ── 5. v4.2.23 awzeal-core v1.8.0 pin & prebuilt Windows DLL download ──


def test_awdk_4223_pins_v180_and_downloads_verified_windows_dlls(
    tmp_path: Path, monkeypatch,
) -> None:
    import hashlib
    import io
    import zipfile

    assert serve.AWZEAL_CORE_RELEASE_TAG == "v1.8.0"
    assert serve.AWZEAL_CORE_PINNED_COMMIT == "1038a38433a2a44026702bee2964f071409becd0"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("libawzeal_bonsai.dll", b"MZ-bonsai")
        zf.writestr("libawzeal_qwen4_v2.dll", b"MZ-qwen4")
        zf.writestr("../escape.dll", b"MZ-evil")  # basename flattened safely
    zip_bytes = buf.getvalue()
    sha = hashlib.sha256(zip_bytes).hexdigest()
    sums_bytes = f"{sha}  awzeal-win64-dlls-v1.8.0.zip\n".encode("utf-8")

    class _Resp:
        def __init__(self, data: bytes) -> None:
            self._data = data

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=30):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.endswith("awzeal-win64-dlls-v1.8.0.SHA256SUMS.txt"):
            return _Resp(sums_bytes)
        if url.endswith("awzeal-win64-dlls-v1.8.0.zip"):
            return _Resp(zip_bytes)
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(serve.sys, "platform", "win32")
    monkeypatch.setattr(serve.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.delenv("AITHER_OFFLINE", raising=False)
    monkeypatch.delenv("AITHER_AWZEAL_BUILD_FROM_SOURCE", raising=False)

    target = tmp_path / "awzeal-core"
    target.mkdir()
    ok = serve._download_prebuilt_windows_dlls(target, release_tag="v1.8.0", say=lambda _s: None)
    assert ok is True
    assert (target / "build-win" / "libawzeal_bonsai.dll").read_bytes() == b"MZ-bonsai"
    assert (target / "build-win" / "libawzeal_qwen4_v2.dll").read_bytes() == b"MZ-qwen4"
    assert not (target / "escape.dll").exists()


def test_download_prebuilt_windows_dlls_rejects_bad_sha256(tmp_path: Path, monkeypatch) -> None:
    class _Resp:
        def __init__(self, data: bytes) -> None:
            self._data = data

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=30):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.endswith("awzeal-win64-dlls-v1.8.0.SHA256SUMS.txt"):
            return _Resp(b"0" * 64 + b"  awzeal-win64-dlls-v1.8.0.zip\n")
        return _Resp(b"corrupted-zip-bytes")

    monkeypatch.setattr(serve.sys, "platform", "win32")
    monkeypatch.setattr(serve.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.delenv("AITHER_OFFLINE", raising=False)

    target = tmp_path / "awzeal-core"
    target.mkdir()
    ok = serve._download_prebuilt_windows_dlls(target, release_tag="v1.8.0", say=lambda _s: None)
    assert ok is False
    assert not (target / "build-win" / "libawzeal_bonsai.dll").exists()
