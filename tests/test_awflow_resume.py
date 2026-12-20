"""Tests for M2: `awflow` checkpoint resume, journal inspection, and `adk solve --resume-flow`."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_AWDK = _ROOT / "awdk"
_AWFLOW = _ROOT / "AitherOS" / "packages" / "awflow"
for _p in (_AWDK, _AWFLOW):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

awflow_cli = pytest.importorskip(
    "awflow.__main__", reason="awflow package not installed in standalone awdk test env"
)


def _cli_env(journal_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    pp = os.pathsep.join([str(_AWFLOW), str(_AWDK), str(_ROOT / "AitherOS")])
    if env.get("PYTHONPATH"):
        pp = f"{pp}{os.pathsep}{env['PYTHONPATH']}"
    env["PYTHONPATH"] = pp
    env["AWFLOW_JOURNAL_ROOT"] = str(journal_dir)
    env["AITHER_AWFLOW_MIRROR"] = "0"
    return env


def test_default_journal_root_is_data_workflows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AWFLOW_JOURNAL_ROOT", raising=False)
    assert str(awflow_cli.DEFAULT_JOURNAL_ROOT) == "/data/workflows"
    assert awflow_cli.resolve_journal_root() == Path("/data/workflows")
    monkeypatch.setenv("AWFLOW_JOURNAL_ROOT", "/tmp/custom-wf")
    assert awflow_cli.resolve_journal_root() == Path("/tmp/custom-wf")
    assert awflow_cli.resolve_journal_root("/tmp/explicit-wf") == Path("/tmp/explicit-wf")


def test_awflow_self_test_and_checkpoint_resume_roundtrip(tmp_path: Path) -> None:
    jdir = tmp_path / "journals"
    jdir.mkdir()
    counter_file = tmp_path / "step1_count.txt"
    fail_flag = tmp_path / "should_fail.txt"
    fail_flag.write_text("1", encoding="utf-8")

    script = tmp_path / "flow_script.py"
    script.write_text(
        f"""
from pathlib import Path
import awflow

async def workflow():
    a = await awflow.agent("step one", label="s1")
    if Path({str(fail_flag)!r}).exists():
        raise RuntimeError("transient step 2 crash")
    return f"{{a}}+two-ok"
""",
        encoding="utf-8",
    )

    # 1. --self-test works
    st_proc = subprocess.run(
        [sys.executable, "-m", "awflow", "--self-test"],
        env=_cli_env(jdir),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert st_proc.returncode == 0, st_proc.stderr
    assert "PASS:" in st_proc.stdout

    # 2. Run script initially with offline dispatcher -> crashes on step 2 after journaling step 1
    import asyncio
    from awflow import run_workflow

    calls: list[str] = []

    async def _offline_dispatcher(*args, **kw):
        calls.append(str(kw.get("prompt") or (args[0] if args else "")))
        return "one-ok", 10, None

    run_id = "m2-resume-roundtrip-1"
    with pytest.raises(RuntimeError, match="transient step 2 crash"):
        asyncio.run(
            run_workflow(
                awflow_cli.load_workflow_callable(script, entrypoint="main"),
                journal_path=jdir,
                run_id=run_id,
                mirror=False,
                dispatcher=_offline_dispatcher,
            )
        )
    assert calls == ["step one"]

    # 3. --list finds the paused run_id
    runs = awflow_cli.list_runs(jdir)
    assert len(runs) == 1
    assert runs[0]["run_id"] == run_id
    assert runs[0]["call_count"] == 1
    assert runs[0]["resumable"] is True

    # 4. --inspect via CLI returns valid JSON
    ins_proc = subprocess.run(
        [sys.executable, "-m", "awflow", "--journal-dir", str(jdir), "--inspect", run_id, "--json"],
        env=_cli_env(jdir),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ins_proc.returncode == 0, ins_proc.stderr
    ins_doc = json.loads(ins_proc.stdout)
    assert ins_doc["run_id"] == run_id
    assert ins_doc["call_count"] == 1

    # 5. Clear failure condition & resume via CLI `--resume <run_id> --script <path>` (zero network!)
    fail_flag.unlink()
    res_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "awflow",
            "--journal-dir",
            str(jdir),
            "--resume",
            run_id,
            "--script",
            str(script),
            "--json",
        ],
        env=_cli_env(jdir),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res_proc.returncode == 0, res_proc.stderr
    res_doc = json.loads(res_proc.stdout)
    assert res_doc["result"] == "one-ok+two-ok"
    assert res_doc["journal"]["status"] == "completed"


def test_adk_solve_resume_flow_wiring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from adk.commands.solve import cmd_solve

    seen: dict[str, object] = {}

    def _fake_resume_script(run_id: str, script_path: Path, *, entrypoint="main", journal_dir=None, **kw):
        seen["run_id"] = run_id
        seen["script_path"] = Path(script_path)
        seen["journal_dir"] = Path(journal_dir) if journal_dir else None
        seen["entrypoint"] = entrypoint
        return "resumed-ok"

    monkeypatch.setattr(awflow_cli, "resume_script", _fake_resume_script)
    monkeypatch.setattr(
        awflow_cli,
        "inspect_run",
        lambda rid, jdir=None: {"run_id": rid, "exists": True, "call_count": 1, "status": "completed", "last_phase": "done", "resumable": False},
    )

    script = tmp_path / "wf.py"
    script.write_text("def main():\n    return 'ok'\n", encoding="utf-8")

    args = SimpleNamespace(
        prompt=None,
        goal=None,
        fusion=False,
        preset="balanced",
        work_dir=str(tmp_path),
        resume_flow="run-123",
        flow_script=str(script),
        flow_entrypoint="main",
        journal_dir=str(tmp_path / "j"),
        env="counter",
        mode="base",
        prism=False,
        door=False,
        target=5,
        steps=10,
        json=True,
    )
    rc = cmd_solve(args)
    assert rc == 0
    assert seen["run_id"] == "run-123"
    assert seen["script_path"] == script
    assert seen["entrypoint"] == "main"
