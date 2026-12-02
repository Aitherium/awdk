"""Regression tests for:
1. `adk solve --env debug` (`FailingTestEnv` registration, flags, scratch cleanup,
   and end-to-end scripted solve through `adk.cli.main`).
2. `adk.context_budget.context_limit_for` entries for `aither-zeal` / `zeal-27b`.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, List

import pytest

from adk import cli
from adk.commands import solve as solve_cmd
from adk.context_budget import context_limit_for
from adk.core.model import ModelResponse


def _parse(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="adk")
    sub = parser.add_subparsers(dest="command")
    cli._register_commands(sub)
    return parser.parse_args(argv)


def _main(monkeypatch: pytest.MonkeyPatch, argv: List[str]) -> int:
    monkeypatch.setattr(sys, "argv", ["adk"] + argv)
    monkeypatch.setattr(cli, "_cached_parser", None, raising=False)
    with pytest.raises(SystemExit) as ei:
        cli.main()
    return int(ei.value.code or 0)


# ─────────────────────────────────────────────────────────────────────────────
# 1. context_budget: aither-zeal / zeal-27b context limits
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model,expected",
    [
        ("aither-zeal-27b-5090", 32_768),
        ("aither-zeal", 32_768),
        ("zeal-27b", 32_768),
        ("AITHER-ZEAL-27B-5090", 32_768),
        ("aither-zeal-bonsai-27b", 32_768),
        ("bonsai2-27b", 16_384),
        ("bonsai-27b", 16_384),
    ],
)
def test_context_limit_for_zeal_and_bonsai(monkeypatch: pytest.MonkeyPatch, model: str, expected: int) -> None:
    monkeypatch.delenv("ADK_CONTEXT_LIMIT", raising=False)
    assert context_limit_for(model) == expected


# ─────────────────────────────────────────────────────────────────────────────
# 2. `adk solve --env debug`: parser, validation, end-to-end solve, cleanup
# ─────────────────────────────────────────────────────────────────────────────


def test_solve_debug_parses_flags() -> None:
    assert "debug" in solve_cmd.ENVIRONMENTS
    ns = _parse(
        [
            "solve",
            "--env",
            "debug",
            "--root",
            "/tmp/repo",
            "--test-cmd",
            "pytest -q",
            "--test-timeout",
            "45",
            "--mode",
            "sase",
            "--prism",
            "on",
            "--budget",
            "12",
            "--json",
        ]
    )
    assert ns.command == "solve"
    assert ns.env == "debug"
    assert ns.root == "/tmp/repo"
    assert ns.test_cmd == "pytest -q"
    assert ns.test_timeout == 45.0
    assert ns.budget == 12
    assert ns.json is True


def test_solve_debug_rejects_missing_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("numpy")
    missing = tmp_path / "does-not-exist"
    monkeypatch.setattr(
        solve_cmd,
        "build_backend",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("backend must not be built")),
    )
    rc = _main(monkeypatch, ["solve", "--env", "debug", "--root", str(missing)])
    out = capsys.readouterr().out
    assert rc == 2
    assert "not an existing directory" in out


def test_solve_debug_closes_scratch_dir_on_backend_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("numpy")
    created_roots: List[Path] = []
    real_factory = solve_cmd.ENVIRONMENTS["debug"]

    def _tracking_debug(args: Any) -> Any:
        env = real_factory(args)
        created_roots.append(env.root)
        return env

    monkeypatch.setitem(solve_cmd.ENVIRONMENTS, "debug", _tracking_debug)
    monkeypatch.setattr(
        solve_cmd,
        "build_backend",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("backend offline")),
    )
    rc = _main(monkeypatch, ["solve", "--env", "debug"])
    assert rc == 2
    assert len(created_roots) == 1
    assert not created_roots[0].exists(), "scratch dir leaked when backend failed to build"


def test_solve_debug_demo_end_to_end_wins_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("numpy")
    fix_reply = (
        "Fix off-by-one in calc.mean.\n"
        "```python\n"
        'pid = stage_patch("calc.py", "(len(xs) + 1)", "len(xs)")\n'
        "act(1, pid, 0)\n"
        "```"
    )

    class _Scripted:
        name = model = "scripted-debug"

        async def generate(self, messages: Any, **opts: Any) -> ModelResponse:
            return ModelResponse(
                text=fix_reply,
                model=self.model,
                finish_reason="stop",
                usage={"prompt_tokens": 20, "completion_tokens": 20},
            )

        async def stream(self, messages: Any, **opts: Any):
            raise NotImplementedError

    created_roots: List[Path] = []
    real_factory = solve_cmd.ENVIRONMENTS["debug"]

    def _tracking_debug(args: Any) -> Any:
        env = real_factory(args)
        created_roots.append(env.root)
        return env

    monkeypatch.setitem(solve_cmd.ENVIRONMENTS, "debug", _tracking_debug)
    monkeypatch.setattr(solve_cmd, "build_backend", lambda *_a, **_k: _Scripted())

    rc = _main(
        monkeypatch,
        ["solve", "--env", "debug", "--mode", "plain", "--prism", "off", "--budget", "4", "--json"],
    )
    out = capsys.readouterr().out.strip()
    payload = json.loads(out.splitlines()[-1])
    assert rc == 0
    assert payload["won"] is True
    assert payload["exit_code"] == 0
    assert len(created_roots) == 1
    assert not created_roots[0].exists(), "scratch dir must be removed after solve"


def test_solve_debug_custom_root_does_not_mutate_source_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("numpy")
    (tmp_path / "mod.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (tmp_path / "test_mod.py").write_text(
        "import unittest\nfrom mod import add\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )

    fix_reply = (
        "Fix subtraction bug.\n"
        "```python\n"
        'pid = stage_patch("mod.py", "return a - b", "return a + b")\n'
        "act(1, pid, 0)\n"
        "```"
    )

    class _Scripted:
        name = model = "scripted-root"

        async def generate(self, messages: Any, **opts: Any) -> ModelResponse:
            return ModelResponse(
                text=fix_reply,
                model=self.model,
                finish_reason="stop",
                usage={"prompt_tokens": 20, "completion_tokens": 20},
            )

        async def stream(self, messages: Any, **opts: Any):
            raise NotImplementedError

    monkeypatch.setattr(solve_cmd, "build_backend", lambda *_a, **_k: _Scripted())
    rc = _main(
        monkeypatch,
        [
            "solve",
            "--env",
            "debug",
            "--root",
            str(tmp_path),
            "--test-cmd",
            f"{sys.executable} -m unittest -q",
            "--mode",
            "plain",
            "--prism",
            "off",
            "--budget",
            "4",
            "--json",
        ],
    )
    out = capsys.readouterr().out.strip()
    payload = json.loads(out.splitlines()[-1])
    assert rc == 0
    assert payload["won"] is True
    # Caller's source tree stays untouched (FailingTestEnv operates on scratch copy).
    assert (tmp_path / "mod.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"
