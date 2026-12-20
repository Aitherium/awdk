"""Tests for Plane-3 Ops editorial publish-due routes (/ops/editorial/*)."""

from __future__ import annotations

from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

import pytest

eo = pytest.importorskip(
    "adk.harnesses.editorial_ops",
    reason="adk.harnesses.editorial_ops is not shipped in standalone awdk",
)


def _make_app(tmp_path: Path, *, publish_fn=None, blog_dir: Path | None = None):
    app = FastAPI()

    def auth(authorization: str = Header(default="")):
        if authorization != "Bearer test-token":
            raise HTTPException(status_code=401, detail="unauthorized")
        return {"role": "owner"}

    def require_owner(user=Depends(auth)):
        return user

    eo.mount(
        app,
        auth,
        require_owner,
        blog_dir=blog_dir,
        state_path=tmp_path / "released.json",
        receipt_path=tmp_path / "receipt.json",
        publish_fn=publish_fn,
    )
    return TestClient(app)


def test_editorial_ops_requires_auth_and_succeeds_200(tmp_path: Path):
    blog_dir = tmp_path / "blog"
    blog_dir.mkdir()

    def fake_publish_due(**kw):
        return {
            "checked_at": "2026-12-07T20:00:00+00:00",
            "newly_live": [{"slug": "demo-ship", "http_status": 200}],
            "pending_future": [],
            "pages_triggered": True,
            "openaw_synced": {"skipped": False, "synced": 1},
            "errors": [],
        }

    client = _make_app(tmp_path, publish_fn=fake_publish_due, blog_dir=blog_dir)
    assert client.get("/ops/editorial/status").status_code == 401
    assert client.post("/ops/editorial/publish-due", json={}).status_code == 401

    hdrs = {"Authorization": "Bearer test-token"}
    resp = client.post("/ops/editorial/publish-due", headers=hdrs, json={})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["newly_live"][0]["slug"] == "demo-ship"

    st = client.get("/ops/editorial/status", headers=hdrs)
    assert st.status_code == 200
    assert st.json()["last_receipt"]["ok"] is True


def test_editorial_ops_fails_closed_503_on_publish_error(tmp_path: Path):
    blog_dir = tmp_path / "blog"
    blog_dir.mkdir()

    def failing_publish_due(**kw):
        return {
            "checked_at": "2026-12-07T20:00:00+00:00",
            "newly_live": [],
            "pending_future": [],
            "pages_triggered": False,
            "errors": [{"slug": "broken-post", "error": "HTTP 502"}],
        }

    client = _make_app(tmp_path, publish_fn=failing_publish_due, blog_dir=blog_dir)
    hdrs = {"Authorization": "Bearer test-token"}
    resp = client.post("/ops/editorial/publish-due", headers=hdrs, json={})
    assert resp.status_code == 503
    assert resp.json()["ok"] is False
    assert resp.json()["errors"][0]["slug"] == "broken-post"


def test_editorial_ops_fails_closed_503_when_blog_dir_missing(tmp_path: Path):
    missing = tmp_path / "does-not-exist"
    client = _make_app(tmp_path, blog_dir=missing)
    hdrs = {"Authorization": "Bearer test-token"}
    resp = client.post("/ops/editorial/publish-due", headers=hdrs, json={})
    assert resp.status_code == 503
    assert "blog_dir_missing" in resp.json()["error"]


def test_build_awrise_job_command_uses_http_executor_and_decisions_relay():
    cmd = eo.build_awrise_job_command(every="15m")
    assert "--executor" in cmd and cmd[cmd.index("--executor") + 1] == "http"
    assert "--report-relay" in cmd and cmd[cmd.index("--report-relay") + 1] == "#decisions"
    assert "--card-after" in cmd and cmd[cmd.index("--card-after") + 1] == "3"
    assert "POST http://127.0.0.1:8362/ops/editorial/publish-due {}" in cmd
