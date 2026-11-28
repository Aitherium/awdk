"""Tests for awsupervise Antigravity supervision + silent_task (h) detector."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
from pathlib import Path


HARNESS_DIR = Path(__file__).resolve().parents[1] / "adk" / "harnesses"


def _load(name: str, filename: str):
    path = HARNESS_DIR / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_silent_task_detects_steers_and_nudges_child_pid():
    sup = _load("_test_awsupervise", "awsupervise.py")
    ag = _load("_test_awsupervise_ag", "awsupervise_antigravity.py")

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        sess_dir = root / "antigravity_sessions"
        sess_dir.mkdir()
        art_dir = root / "brain" / "conv-1234"
        tasks_dir = art_dir / ".system_generated" / "tasks"
        logs_dir = art_dir / ".system_generated" / "logs"
        tasks_dir.mkdir(parents=True)
        logs_dir.mkdir(parents=True)

        now = time.time()
        stuck_log = tasks_dir / "task-999.log"
        stuck_log.write_text("STEP 40/46: npm install --force\nnpm warn ...\n", encoding="utf-8")
        os.utime(stuck_log, (now - 900, now - 900))  # 15 min silent

        fresh_log = tasks_dir / "task-1000.log"
        fresh_log.write_text("building...\n", encoding="utf-8")
        os.utime(fresh_log, (now - 30, now - 30))  # 30s fresh

        tx = logs_dir / "transcript.jsonl"
        tx.write_text(json.dumps({
            "step_index": 1,
            "source": "MODEL",
            "status": "DONE",
            "created_at": "2026-11-26T22:00:00Z",
            "content": "run_command podman build",
        }) + "\n", encoding="utf-8")

        (sess_dir / "conv-1234.json").write_text(json.dumps({
            "sessionId": "conv-1234",
            "status": "busy",
            "cwd": "/tmp",
            "title": "Build veil",
            "transcriptPath": str(tx),
            "artifactDirectoryPath": str(art_dir),
            "modelName": "gemini-4-neon-high",
            "updatedTs": now - 60,
            "pid": 4242,
        }), encoding="utf-8")

        paths = sup.Paths(
            projects=root / "claude_projects",
            sessions=root / "claude_sessions",
            temp_claude=root / "temp_claude",
            trace=root / "trace",
            steer=root / "steer",
            decisions=root / "decisions",
            home=root / "supervisor",
            labels=root / "labels.json",
        )
        cfg = dict(sup.CONFIG)
        cfg["silent_task_minutes"] = 10
        cfg["silent_task_nudge"] = True

        killed: list[int] = []

        def fake_finder(log_path: Path, exclude: set[int]) -> list[int]:
            assert 4242 in exclude  # server PID must never be targeted
            return [99999] if log_path.name == "task-999.log" else [88888]

        def fake_killer(pid: int) -> str:
            killed.append(pid)
            return "sigterm_sent"

        # 1) Dry run detects silent_task on task-999.log ONLY, writes nothing, kills nothing
        dry_res = ag.scan_antigravity_once(
            cfg, now=now, dry=True, extra_dir=sess_dir, paths=paths,
            pid_finder=fake_finder, pid_killer=fake_killer,
        )
        detectors = [f.detector for f in dry_res["findings"]]
        assert "silent_task" in detectors
        assert len(dry_res["findings"]) == 1  # fresh task-1000.log NOT flagged
        assert killed == []
        assert not paths.steer.exists()
        assert dry_res["nudges"][0]["result"] == "would_sigterm"

        # 2) Live run writes PEER steer note AND signals wedged child PID 99999
        live_res = ag.scan_antigravity_once(
            cfg, now=now, dry=False, extra_dir=sess_dir, paths=paths,
            pid_finder=fake_finder, pid_killer=fake_killer,
        )
        assert killed == [99999]
        steer_files = list((paths.steer / "conv-1234").glob("*-supervise.md"))
        assert len(steer_files) == 1
        steer_text = steer_files[0].read_text(encoding="utf-8")
        assert 'authority="peer"' in steer_text
        assert "task-999.log" in steer_text
        assert "npm install --force" in steer_text
        assert live_res["nudges"][0]["result"] == "sigterm_sent"
        assert "silent_task" in ag.render_antigravity(live_res, verbose=True)
        payload = ag.as_json_antigravity(live_res)
        assert payload["findings"][0]["code"] == "h"


def test_hooks_wsl_daemon_fallback_and_var_mnt_c():
    hooks = _load("_test_ag_hooks", "antigravity_hooks.py")
    if hasattr(hooks, "daemon_base_url"):
        hooks._DAEMON_URL_CACHE = None
        url = hooks.daemon_base_url()
        assert url.startswith("http://") and ":8362" in url
        assert callable(hooks._wsl_live_windows_aither_dir)


if __name__ == "__main__":
    test_silent_task_detects_steers_and_nudges_child_pid()
    test_hooks_wsl_daemon_fallback_and_var_mnt_c()
    print("ALL_AWSUPERVISE_ANTIGRAVITY_TESTS_PASSED")
