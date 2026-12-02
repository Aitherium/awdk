"""Regression tests for:
1. Fast-fail degraded embeddings, AITHER_EMBEDDINGS_DISABLED opt-out, and
   dimension-safe fallback (no 384-d vectors pushed into 1024-d indexes).
2. Standalone `adk claude-model` CLI packaging outside the AitherOS monorepo.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from adk import claude_model_profiles as cmp
from adk import embeddings as emb
from adk.graph_memory import GraphMemory


# ─────────────────────────────────────────────────────────────────────────────
# 1. Embeddings: fast-fail probes, env opt-out, and dimension-safe fallback
# ─────────────────────────────────────────────────────────────────────────────


def test_probe_timeout_defaults_are_fast_fail():
    """Fresh Turn 1 probes must never default to 15s per rung (30-60s stalls)."""
    assert 1.0 <= emb._PROBE_TIMEOUT <= 5.0
    assert 0.5 <= emb._PROBE_CONNECT_TIMEOUT <= 3.0
    assert emb._PROBE_TIMEOUT <= emb._PROBE_BUDGET_S <= 10.0


def test_hanging_microscheduler_probe_fails_fast_and_trips_breaker(monkeypatch):
    """A hung network embedder fails within the short probe budget, opens the
    circuit breaker, and returns empty vectors instead of 384-d hash/CPU."""
    import httpx

    calls = {"n": 0}

    class _HangingClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            calls["n"] += 1
            await asyncio.sleep(30.0)
            raise AssertionError("should have timed out before sleeping 30s")

    monkeypatch.setattr(httpx, "AsyncClient", _HangingClient)
    monkeypatch.setattr(emb, "_PROBE_TIMEOUT", 0.2)
    monkeypatch.setattr(emb, "_PROBE_CONNECT_TIMEOUT", 0.2)
    monkeypatch.setattr(emb, "_PROBE_BUDGET_S", 0.45)
    monkeypatch.setenv("AITHER_EMBED_MICROSCHEDULER", "1")
    monkeypatch.delenv("AITHER_EMBEDDINGS_URL", raising=False)
    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    monkeypatch.delenv("AITHER_GATEWAY_EMBEDDINGS_URL", raising=False)
    monkeypatch.setattr(
        emb.AdkEmbeddings,
        "_probe_sentence_transformers",
        lambda self: pytest.fail("must not spawn CPU sentence-transformers after network timeout"),
    )

    prov = emb.AdkEmbeddings()
    t0 = time.monotonic()
    vecs, dim = asyncio.run(prov.embed_texts(["turn 1 query"]))
    elapsed = time.monotonic() - t0

    assert elapsed < 1.5, f"probe took too long: {elapsed:.2f}s"
    assert vecs == [[]]
    assert prov.backend == "none"
    assert emb.embed_breaker_open()

    # A second fresh provider while the breaker is open skips network probes at once.
    calls_before = calls["n"]
    prov2 = emb.AdkEmbeddings()
    t1 = time.monotonic()
    vecs2, dim2 = asyncio.run(prov2.embed_texts(["turn 2 query"]))
    assert time.monotonic() - t1 < 0.1
    assert calls["n"] == calls_before
    assert vecs2 == [[]] and dim2 == 0


@pytest.mark.parametrize(
    "env_key,env_val",
    [
        ("AITHER_EMBEDDINGS_DISABLED", "1"),
        ("AITHER_EMBEDDINGS_DISABLED", "true"),
        ("AITHER_EMBED_DISABLED", "1"),
        ("AITHER_EMBEDDINGS", "off"),
        ("AITHER_EMBEDDINGS", "0"),
    ],
)
def test_embeddings_disabled_env_makes_zero_network_calls(
    monkeypatch, tmp_path, env_key, env_val
):
    """AITHER_EMBEDDINGS_DISABLED=1 (and equivalents) cleanly skips all probes."""
    import httpx

    monkeypatch.setenv(env_key, env_val)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *a, **kw: pytest.fail("network client must not be initialized when disabled"),
    )
    monkeypatch.setattr(
        emb.AdkEmbeddings,
        "_probe_sentence_transformers",
        lambda self: pytest.fail("CPU embedder must not be probed when disabled"),
    )

    assert emb.embeddings_disabled() is True
    prov = emb.AdkEmbeddings()
    vecs, dim = asyncio.run(prov.embed_texts(["hello", "world"]))
    assert vecs == [[], []] and dim == 0
    assert prov.backend == "disabled"
    assert asyncio.run(prov.embed_one("hello")) == []

    # GraphMemory stays keyword-only with zero errors in both default and legacy modes.
    emb.reset_provider()
    g = GraphMemory(agent_name="disabled-test", db_path=str(tmp_path / "g.db"))
    asyncio.run(g.add_node("Alpha", content="alpha content"))
    assert g.last_embedding_dim == 0

    monkeypatch.setenv("AITHER_GRAPH_EMBEDDER", "legacy")
    g_legacy = GraphMemory(agent_name="disabled-legacy", db_path=str(tmp_path / "gl.db"))
    assert asyncio.run(g_legacy._embed("hello")) == []


def test_degraded_1024d_microscheduler_timeout_never_emits_384d_into_graph(
    monkeypatch, tmp_path, caplog
):
    """Reproduces the live benchmark bug:
    - nomic space (CANONICAL_DIM=768), MicroScheduler answers 1024-d (degraded=True)
    - GraphMemory pins index to 1024-d
    - MicroScheduler later times out on a query -> breaker opens
    - _no_vectors MUST return [] (empty), NEVER 384-d feature-hash vectors!
    """
    import httpx

    state = {"fail_next": False, "calls": 0}

    class _Resp:
        status_code = 200
        text = ""

        def __init__(self, n):
            self._n = n

        def json(self):
            return {"data": [{"embedding": [0.25] * 1024} for _ in range(self._n)]}

    class _Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, **kw):
            state["calls"] += 1
            if state["fail_next"]:
                await asyncio.sleep(5.0)
            return _Resp(len((json or {}).get("input") or [0]))

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.setattr(emb, "EMBED_QUERY_DEADLINE_S", 0.15)
    monkeypatch.delenv("AITHER_EMBEDDINGS_URL", raising=False)
    monkeypatch.setenv("AITHER_EMBED_MICROSCHEDULER", "1")
    emb.reset_provider()

    db = tmp_path / "bench-coder.db"
    g = GraphMemory(agent_name="bench-coder", db_path=str(db))

    # Turn 1: probe succeeds with 1024-d and stores the first node (pins DB to 1024-d).
    asyncio.run(g.add_node("InitialFact", content="initial 1024-d vector"))
    assert g.last_embedding_dim == 1024
    assert emb.get_provider().backend == "microscheduler"
    assert emb.get_provider().dim == 1024

    # Turn 2: MicroScheduler times out -> breaker opens, no 384-d vector emitted!
    state["fail_next"] = True
    with caplog.at_level("ERROR", logger="adk.graph_memory"):
        asyncio.run(g.add_node("TimeoutFact", content="stored during timeout"))
        assert emb.embed_breaker_open()
        assert g.last_embedding_dim == 0

        # Turn 3: breaker still open -> fast return, still no 384-d vector!
        calls_before = state["calls"]
        t0 = time.monotonic()
        asyncio.run(g.add_node("BreakerFact", content="stored while breaker open"))
        assert time.monotonic() - t0 < 0.1
        assert state["calls"] == calls_before
        assert g.last_embedding_dim == 0

    refusals = [r.getMessage() for r in caplog.records if "REFUSING 384-d" in r.getMessage()]
    assert refusals == [], f"unexpected 384-d refusal errors: {refusals}"
    emb.reset_provider()


def test_graph_skips_degraded_384d_fallback_against_existing_1024d_index(
    monkeypatch, tmp_path, caplog
):
    """If a graph DB already holds 1024-d vectors and the default embedder fell
    back to a degraded 384-d CPU/hash backend, GraphMemory skips invoking it
    rather than repeatedly failing with REFUSING 384-d errors."""
    db = tmp_path / "existing.db"

    async def _seed_1024(_text):
        return [0.1] * 1024

    g_seed = GraphMemory(agent_name="bench-coder", db_path=str(db), embedder=_seed_1024)
    asyncio.run(g_seed.add_node("Seed", content="seeded at 1024-d"))
    assert g_seed.last_embedding_dim == 1024

    # Simulate a resolved degraded 384-d CPU provider whose _embed_st would fail if called.
    emb.reset_provider()
    prov = emb.get_provider()
    prov._resolved = True
    prov._backend = "cpu"
    prov._dim = 384
    prov._degraded = True
    monkeypatch.setattr(
        prov,
        "_embed_st",
        lambda texts: pytest.fail("must not invoke CPU sentence-transformers for mismatched index"),
    )

    g = GraphMemory(agent_name="bench-coder", db_path=str(db))
    with caplog.at_level("WARNING", logger="adk.graph_memory"):
        asyncio.run(g.add_node("Second", content="new fact"))
        asyncio.run(g.add_node("Third", content="another fact"))

    assert g.last_embedding_dim == 0
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert errors == []
    assert len(warnings) == 1
    assert "skipping degraded 384-d cpu fallback" in warnings[0].getMessage()
    emb.reset_provider()


# ─────────────────────────────────────────────────────────────────────────────
# 2. Standalone `adk claude-model` CLI outside the AitherOS monorepo
# ─────────────────────────────────────────────────────────────────────────────


def test_claude_model_standalone_list_status_use_restore_without_monorepo(
    monkeypatch, tmp_path, capsys
):
    """All core `adk claude-model` verbs work cleanly when no AitherOS repo exists."""
    monkeypatch.setattr(cmp, "_find_monorepo_root", lambda: None)
    monkeypatch.delenv("AITHEROS_ROOT", raising=False)
    monkeypatch.delenv("AITHER_CLAUDE_PROFILES_PATH", raising=False)
    settings_file = tmp_path / ".claude" / "settings.json"
    snap_file = tmp_path / ".claude" / "brain-snapshot.json"
    monkeypatch.setenv("CLAUDE_SETTINGS_PATH", str(settings_file))
    monkeypatch.setenv("CLAUDE_BRAIN_SNAPSHOT_PATH", str(snap_file))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-ds-fixture-token-987654321")
    monkeypatch.chdir(tmp_path)

    # 1. list
    rc = cmp.cmd_claude_model(type("A", (), {"claude_model_command": "list", "project": False})())
    out = capsys.readouterr().out
    assert rc == 0
    assert "anthropic" in out
    assert "deepseek-flash" in out
    assert "kimi-k3" in out
    assert "aither-orchestrator" in out

    # 2. status (stock)
    rc = cmp.cmd_claude_model(type("A", (), {"claude_model_command": "status", "project": False})())
    out = capsys.readouterr().out
    assert rc == 0
    assert "profile:  anthropic" in out

    # 3. use deepseek-flash --force (also verify stale ANTHROPIC_API_KEY is scrubbed)
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text(json.dumps({"env": {"ANTHROPIC_API_KEY": "stale-key"}}), encoding="utf-8")
    rc = cmp.cmd_claude_model(
        type(
            "A",
            (),
            {
                "claude_model_command": "use",
                "profile": "deepseek-flash",
                "project": False,
                "force": True,
                "timeout": 10.0,
                "bridge_url": None,
            },
        )()
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "Switched to 'deepseek-flash'" in out

    written = json.loads(settings_file.read_text(encoding="utf-8"))
    env_block = written["env"]
    assert env_block["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic"
    assert env_block["ANTHROPIC_AUTH_TOKEN"] == "test-ds-fixture-token-987654321"
    assert "ANTHROPIC_API_KEY" not in env_block
    assert env_block["CLAUDE_CODE_DISABLE_ARTIFACT"] == "1"
    for var in cmp.MODEL_VARS:
        assert env_block[var] == "deepseek-flash"

    # 4. status reflects deepseek-flash and masks the token
    rc = cmp.cmd_claude_model(type("A", (), {"claude_model_command": "status", "project": False})())
    out = capsys.readouterr().out
    assert rc == 0
    assert "profile:  deepseek-flash" in out
    assert "test-ds-fixture-token-987654321" not in out

    # 5. use anthropic clears all managed vars
    rc = cmp.cmd_claude_model(
        type(
            "A",
            (),
            {"claude_model_command": "use", "profile": "anthropic", "project": False, "force": False},
        )()
    )
    assert rc == 0
    capsys.readouterr()
    cleared = json.loads(settings_file.read_text(encoding="utf-8"))
    assert "env" not in cleared

    # 6. restore flips back to deepseek-flash from snapshot
    rc = cmp.cmd_claude_model(type("A", (), {"claude_model_command": "restore"})())
    assert rc == 0
    capsys.readouterr()
    restored = json.loads(settings_file.read_text(encoding="utf-8"))
    assert restored["env"]["ANTHROPIC_MODEL"] == "deepseek-flash"

    # 7. uses_login profile (fable) is refused with exit 3
    rc = cmp.cmd_claude_model(
        type("A", (), {"claude_model_command": "use", "profile": "fable", "project": False, "force": True})()
    )
    assert rc == 3
    capsys.readouterr()

    # 8. watch stays explicitly unimplemented (exit 2)
    rc = cmp.cmd_claude_model(type("A", (), {"claude_model_command": "watch"})())
    assert rc == 2


def test_claude_model_cli_runs_from_tmp_with_aitheros_root_unset():
    """End-to-end subprocess check from /tmp with AITHEROS_ROOT unset."""
    awdk_dir = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env.pop("AITHEROS_ROOT", None)
    env["PYTHONPATH"] = str(awdk_dir)

    proc = subprocess.run(
        [sys.executable, "-m", "adk.cli", "claude-model", "list"],
        cwd="/tmp",
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "Profile tool not found" not in proc.stderr
    assert "anthropic" in proc.stdout
    assert "deepseek-flash" in proc.stdout


def test_claude_model_profiles_module_works_from_isolated_site_packages_dir(tmp_path):
    """Simulate a real `pip install awdk` where `claude_model_profiles.py` sits
    in an isolated directory with NO `AitherOS/` sibling anywhere in its parents."""
    src = Path(__file__).resolve().parents[1] / "adk" / "claude_model_profiles.py"
    pkg_dir = tmp_path / "site-packages" / "adk"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "claude_model_profiles.py").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    env = dict(os.environ)
    env.pop("AITHEROS_ROOT", None)
    env.pop("AITHER_CLAUDE_PROFILES_PATH", None)
    env["PYTHONPATH"] = str(tmp_path / "site-packages")
    env["CLAUDE_SETTINGS_PATH"] = str(tmp_path / "settings.json")

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from types import SimpleNamespace; "
                "from adk.claude_model_profiles import cmd_claude_model; "
                "raise SystemExit(cmd_claude_model(SimpleNamespace(claude_model_command='list', project=False)))"
            ),
        ],
        cwd="/tmp",
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "anthropic" in proc.stdout
    assert "kimi-k3" in proc.stdout
