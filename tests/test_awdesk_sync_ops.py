"""Unit tests for adk.harnesses.awdesk_sync_ops (Plane-3 Ops /ops/awdesk/* routes)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

AWDK_ROOT = Path(__file__).resolve().parents[1]
if str(AWDK_ROOT) not in sys.path:
    sys.path.insert(0, str(AWDK_ROOT))

from adk.harnesses import awdesk_sync_ops  # noqa: E402


def _make_client(
    *,
    source_dir: Path,
    target_dir: Path,
    receipt_path: Path,
    opt_dir: Path,
    run_cmd=None,
) -> TestClient:
    app = FastAPI()

    def _ok() -> str:
        return "owner"

    awdesk_sync_ops.mount(
        app,
        _ok,
        _ok,
        source_dir=source_dir,
        target_dir=target_dir,
        receipt_path=receipt_path,
        opt_dir=opt_dir,
        run_cmd=run_cmd or (lambda argv, timeout_s=20: (0, "ok", "")),
    )
    return TestClient(app)


def test_awdesk_sync_additive_preserves_runtime_artifacts_and_excludes(tmp_path: Path) -> None:
    src = tmp_path / "aitheros-ui" / "apps" / "desk"
    dst = tmp_path / "desk"
    src.mkdir(parents=True)
    dst.mkdir(parents=True)

    # Valid source files
    (src / "package.json").write_text('{"name":"awdesk","version":"2.0.0"}\n', encoding="utf-8")
    (src / "electron").mkdir()
    (src / "electron" / "main.cjs").write_text("console.log('v2');\n", encoding="utf-8")

    # Excluded source files/dirs that MUST NOT be copied
    (src / ".git").mkdir()
    (src / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (src / "characters").mkdir()
    (src / "characters" / "new.vrm").write_bytes(b"vrmdata")
    (src / "node_modules").mkdir()
    (src / "node_modules" / "x.js").write_text("x", encoding="utf-8")
    (src / "desk-start.cmd").write_text("@echo off\n", encoding="utf-8")
    (src / "debug.log").write_text("log", encoding="utf-8")

    # Existing target files: one stale, plus local runtime artifacts that MUST NEVER be deleted
    (dst / "package.json").write_text('{"name":"awdesk","version":"1.0.0"}\n', encoding="utf-8")
    (dst / "characters").mkdir()
    (dst / "characters" / "aither.vrm").write_bytes(b"local-vrm")
    (dst / "_staging-shorts").mkdir()
    (dst / "_staging-shorts" / "clip.mp4").write_bytes(b"clip")
    (dst / "desk-start.cmd").write_text("@echo local custom start\n", encoding="utf-8")
    (dst / "custom-local-notes.txt").write_text("keep me", encoding="utf-8")
    (dst / "runtime.log").write_text("keep log", encoding="utf-8")

    receipt = tmp_path / "awdesk_sync_receipt.json"
    client = _make_client(
        source_dir=src,
        target_dir=dst,
        receipt_path=receipt,
        opt_dir=tmp_path / "opt-missing",
    )

    resp = client.post("/ops/awdesk/sync", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["action"] == "synced"
    assert body["counts"]["added"] == 1
    assert body["counts"]["updated"] == 1
    assert "electron/main.cjs" in body["added_files"]
    assert "package.json" in body["updated_files"]
    assert receipt.is_file()

    # Synced content matches source
    assert json.loads((dst / "package.json").read_text(encoding="utf-8"))["version"] == "2.0.0"
    assert (dst / "electron" / "main.cjs").read_text(encoding="utf-8") == "console.log('v2');\n"

    # Excluded source items were NOT copied
    assert not (dst / ".git").exists()
    assert not (dst / "characters" / "new.vrm").exists()
    assert not (dst / "node_modules").exists()
    assert not (dst / "debug.log").exists()

    # Local runtime artifacts in D:\desk were preserved untouched
    assert (dst / "characters" / "aither.vrm").read_bytes() == b"local-vrm"
    assert (dst / "_staging-shorts" / "clip.mp4").read_bytes() == b"clip"
    assert (dst / "desk-start.cmd").read_text(encoding="utf-8") == "@echo local custom start\n"
    assert (dst / "custom-local-notes.txt").read_text(encoding="utf-8") == "keep me"
    assert (dst / "runtime.log").read_text(encoding="utf-8") == "keep log"

    # Second tick is up_to_date
    resp2 = client.post("/ops/awdesk/sync", json={})
    assert resp2.status_code == 200
    assert resp2.json()["action"] == "up_to_date"
    assert resp2.json()["counts"]["added"] == 0
    assert resp2.json()["counts"]["updated"] == 0


def test_awdesk_sync_fails_closed_503_when_source_or_target_missing(tmp_path: Path) -> None:
    src = tmp_path / "missing-src"
    dst = tmp_path / "desk"
    dst.mkdir()
    client = _make_client(
        source_dir=src,
        target_dir=dst,
        receipt_path=tmp_path / "receipt.json",
        opt_dir=tmp_path / "opt-missing",
    )
    r1 = client.post("/ops/awdesk/sync", json={})
    assert r1.status_code == 503
    assert "source_dir_missing" in r1.json()["error"]

    src.mkdir()
    client2 = _make_client(
        source_dir=src,
        target_dir=tmp_path / "missing-dst",
        receipt_path=tmp_path / "receipt2.json",
        opt_dir=tmp_path / "opt-missing",
    )
    r2 = client2.post("/ops/awdesk/sync", json={})
    assert r2.status_code == 503
    assert "target_dir_missing" in r2.json()["error"]

    st = client.get("/ops/awdesk/status")
    assert st.status_code == 200
    assert st.json()["job_name"] == "awdesk-auto-sync"


def test_awdesk_ensure_schedule_command() -> None:
    cmd = awdesk_sync_ops.build_awrise_job_command(every="15m")
    assert cmd[cmd.index("--name") + 1] == "awdesk-auto-sync"
    assert cmd[cmd.index("--every") + 1] == "15m"
    assert cmd[cmd.index("--executor") + 1] == "http"
    assert cmd[cmd.index("--timeout") + 1] == "180"
    assert cmd[cmd.index("--report-relay") + 1] == "#decisions"
    assert cmd[cmd.index("--card-after") + 1] == "3"
    assert "POST http://127.0.0.1:8362/ops/awdesk/sync {}" in cmd


def test_resolve_source_dir_falls_back_to_existing_candidate(tmp_path: Path, monkeypatch) -> None:
    missing = tmp_path / "missing" / "apps" / "desk"
    present = tmp_path / "present" / "apps" / "desk"
    present.mkdir(parents=True)
    monkeypatch.delenv("AITHER_AWDESK_SOURCE_DIR", raising=False)
    monkeypatch.delenv("AITHER_UI_REPO_DIR", raising=False)
    monkeypatch.setattr(awdesk_sync_ops, "FALLBACK_SOURCE_DIRS", (missing, present))
    assert awdesk_sync_ops.resolve_source_dir() == present
