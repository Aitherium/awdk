"""Unit tests for Plane-3 Ops Veil Blog Auto-Sync (``adk.harnesses.blog_sync``)."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import subprocess
from typing import Any, Optional

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
import pytest

bs = pytest.importorskip(
    "adk.harnesses.blog_sync", reason="adk.harnesses.blog_sync is not shipped in standalone awdk"
)

NOW = datetime(2026, 12, 6, 2, 45, 0, tzinfo=timezone.utc)


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Bot",
        "GIT_AUTHOR_EMAIL": "bot@aitherium.com",
        "GIT_COMMITTER_NAME": "Test Bot",
        "GIT_COMMITTER_EMAIL": "bot@aitherium.com",
    }
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return proc.stdout.strip()


def _valid_post(title: str, body: str = "Real measured engineering body.\n", *, crlf: bool = False) -> bytes:
    text = (
        "---\n"
        f'title: "{title}"\n'
        'excerpt: "Summary"\n'
        'date: "2026-12-05"\n'
        "status: published\n"
        "ip_review: david 2026-12-05 cleared\n"
        "---\n\n"
        f"{body}"
    )
    if crlf:
        text = text.replace("\n", "\r\n")
    return text.encode("utf-8")


def _init_origin_and_worktree(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a bare `origin`, an authoring clone, and a shared worktree clone lagging behind."""
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "develop")

    author = tmp_path / "author"
    subprocess.run(["git", "clone", str(bare), str(author)], check=True, capture_output=True)
    _git(author, "config", "core.autocrlf", "false")
    _git(author, "checkout", "-B", "develop")

    blog_dir = author / "AitherOS" / "apps" / "AitherVeil" / "content" / "blog"
    img_dir = author / "AitherOS" / "apps" / "AitherVeil" / "public" / "images" / "blog"
    blog_dir.mkdir(parents=True)
    img_dir.mkdir(parents=True)

    (blog_dir / "initial-post.md").write_bytes(_valid_post("Initial Post", "Version 1\n"))
    (blog_dir / "peer-edited-post.md").write_bytes(_valid_post("Peer Edited Post", "Base v1\n"))
    (blog_dir / "_variables.json").write_text('{"services": 48}\n', encoding="utf-8")
    (img_dir / "cover-v1.png").write_bytes(b"\x89PNG\r\n\x1a\ncover1")

    _git(author, "add", "-A")
    _git(author, "commit", "-m", "initial develop")
    _git(author, "push", "origin", "develop")

    shared = tmp_path / "shared-worktree"
    subprocess.run(["git", "clone", str(bare), str(shared)], check=True, capture_output=True)
    _git(shared, "config", "core.autocrlf", "false")
    return bare, author, shared


def test_validate_markdown_post_enforces_frontmatter_sidecar_and_crlf():
    good = bs.validate_markdown_post(_valid_post("Clean Post"), "clean-post.md")
    assert good["ok"] is True
    assert good["errors"] == []
    assert b"\r" not in good["normalized_bytes"]
    assert good["slug"] == "clean-post"

    # Sidecar derivative filenames (BLOG004) are refused.
    sidecar = bs.validate_markdown_post(_valid_post("Review Notes"), "clean-post.md.review.md")
    assert sidecar["ok"] is False
    assert any("BLOG004" in e for e in sidecar["errors"])

    # Missing frontmatter or missing title is refused.
    no_fm = bs.validate_markdown_post(b"# Just a heading\nBody\n", "broken.md")
    assert no_fm["ok"] is False
    assert any("FM001" in e for e in no_fm["errors"])

    no_title = bs.validate_markdown_post(
        b"---\ndate: 2026-12-05\nstatus: published\n---\nBody\n",
        "untitled.md",
    )
    assert no_title["ok"] is False
    assert any("BLOG004" in e for e in no_title["errors"])

    # CRLF: normalized by default to pure LF; rejected when strict_crlf=True.
    crlf_raw = _valid_post("CRLF Post", crlf=True)
    assert b"\r\n" in crlf_raw
    norm = bs.validate_markdown_post(crlf_raw, "crlf-post.md", strict_crlf=False)
    assert norm["ok"] is True
    assert norm["crlf_normalized"] is True
    assert b"\r" not in norm["normalized_bytes"]

    strict = bs.validate_markdown_post(crlf_raw, "crlf-post.md", strict_crlf=True)
    assert strict["ok"] is False
    assert any("CRLF001" in e for e in strict["errors"])


def test_blog_sync_syncs_new_and_clean_updates_while_preserving_dirty_peer_files(tmp_path: Path):
    _, author, shared = _init_origin_and_worktree(tmp_path)
    shared_blog = shared / "AitherOS" / "apps" / "AitherVeil" / "content" / "blog"
    shared_imgs = shared / "AitherOS" / "apps" / "AitherVeil" / "public" / "images" / "blog"

    # Simulate peer activity in the shared worktree:
    # 1. Untracked peer draft sitting in content/blog/
    untracked_draft = shared_blog / "untracked-peer-draft.md"
    untracked_bytes = _valid_post("Untracked Peer Draft", "Work in progress — do not touch!\n")
    untracked_draft.write_bytes(untracked_bytes)

    # 2. Uncommitted peer modification to an existing tracked post
    dirty_tracked = shared_blog / "peer-edited-post.md"
    dirty_bytes = _valid_post("Peer Edited Post", "LOCAL UNCOMMITTED PEER HUNK!\n")
    dirty_tracked.write_bytes(dirty_bytes)

    # Meanwhile on origin/develop:
    # - `new-merged-post.md` is added (with accidental CRLF from a Windows author)
    # - `initial-post.md` is updated to Version 2
    # - `peer-edited-post.md` is ALSO updated upstream (must NOT clobber peer's local edit!)
    # - `bad-sidecar.md.review.md` accidentally landed (must be rejected by BLOG004!)
    # - `new-cover.png` is added to public/images/blog
    author_blog = author / "AitherOS" / "apps" / "AitherVeil" / "content" / "blog"
    author_imgs = author / "AitherOS" / "apps" / "AitherVeil" / "public" / "images" / "blog"
    (author_blog / "new-merged-post.md").write_bytes(
        _valid_post("New Merged Post", "Freshly merged to develop.\n", crlf=True)
    )
    (author_blog / "initial-post.md").write_bytes(_valid_post("Initial Post", "Version 2 upstream\n"))
    (author_blog / "peer-edited-post.md").write_bytes(_valid_post("Peer Edited Post", "Upstream v2\n"))
    (author_blog / "bad-sidecar.md.review.md").write_bytes(_valid_post("Sidecar leak"))
    (author_imgs / "new-cover.png").write_bytes(b"\x89PNG\r\n\x1a\ncover2")
    _git(author, "add", "-A")
    _git(author, "commit", "-m", "merge blog updates")
    _git(author, "push", "origin", "develop")

    # Even if `.git/index.lock` exists in `shared`, blog_sync must NOT fail!
    index_lock = shared / ".git" / "index.lock"
    index_lock.write_text("held by concurrent agent", encoding="utf-8")

    settings_path = tmp_path / "blog-sync.json"
    state_path = tmp_path / "blog-sync-state.json"
    receipt_path = tmp_path / "blog-sync-last.json"
    bs.save_settings(
        {
            "repo_dir": str(shared),
            "target_dir": str(shared_blog),
            "images_target_dir": str(shared_imgs),
            "revalidate_url": "http://127.0.0.1:3000/api/blog/revalidate",
        },
        settings_path,
    )

    revalidated_calls: list[Optional[str]] = []

    def fake_revalidate(url: str, slug: Optional[str], timeout_s: int) -> tuple[bool, str]:
        revalidated_calls.append(slug)
        return True, "http_200"

    # First verify dry-run touches nothing on disk.
    dry = bs.run_blog_sync(
        dry_run=True,
        settings_path=settings_path,
        state_path=state_path,
        receipt_path=receipt_path,
        revalidate_fn=fake_revalidate,
        now_fn=lambda: NOW,
    )
    assert set(dry["would_sync"]) == {"initial-post.md", "new-merged-post.md"}
    assert not (shared_blog / "new-merged-post.md").exists()
    assert revalidated_calls == []

    # Execute real sync (note: bad-sidecar triggers validation error -> ok=False, HTTP 503,
    # while valid clean posts still sync and dirty peer files stay untouched).
    res = bs.run_blog_sync(
        dry_run=False,
        settings_path=settings_path,
        state_path=state_path,
        receipt_path=receipt_path,
        revalidate_fn=fake_revalidate,
        now_fn=lambda: NOW,
    )
    assert set(res["synced"]) == {"initial-post.md", "new-merged-post.md"}
    assert res["crlf_normalized"] == ["new-merged-post.md"]
    assert res["images"]["synced"] == ["new-cover.png"]

    # 1. Dirty peer file & untracked draft are 100% untouched byte-for-byte!
    assert dirty_tracked.read_bytes() == dirty_bytes
    assert untracked_draft.read_bytes() == untracked_bytes
    assert res["skipped_dirty"] == [{"file": "peer-edited-post.md", "reason": "uncommitted_peer_edit"}]

    # 2. Sidecar was rejected, never written to disk!
    assert not (shared_blog / "bad-sidecar.md.review.md").exists()
    assert len(res["validation_errors"]) == 1
    assert res["validation_errors"][0]["file"] == "bad-sidecar.md.review.md"
    assert res["http_status"] == 503

    # 3. Newly synced post is pure LF (0 CR bytes) and matches recorded SHA-256!
    merged_disk = (shared_blog / "new-merged-post.md").read_bytes()
    assert b"\r" not in merged_disk
    assert "Freshly merged to develop." in merged_disk.decode("utf-8")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["synced_files"]["new-merged-post.md"]["disk_sha256"] == hashlib.sha256(merged_disk).hexdigest()

    # 4. Veil cache revalidation fired for both synced slugs!
    assert set(revalidated_calls) == {"initial-post", "new-merged-post"}


def test_blog_sync_retries_pending_revalidation_when_veil_recovers(tmp_path: Path):
    _, author, shared = _init_origin_and_worktree(tmp_path)
    shared_blog = shared / "AitherOS" / "apps" / "AitherVeil" / "content" / "blog"
    author_blog = author / "AitherOS" / "apps" / "AitherVeil" / "content" / "blog"

    (author_blog / "retry-post.md").write_bytes(_valid_post("Retry Post"))
    _git(author, "add", "-A")
    _git(author, "commit", "-m", "add retry-post")
    _git(author, "push", "origin", "develop")

    settings_path = tmp_path / "blog-sync.json"
    state_path = tmp_path / "blog-sync-state.json"
    receipt_path = tmp_path / "blog-sync-last.json"
    bs.save_settings(
        {
            "repo_dir": str(shared),
            "target_dir": str(shared_blog),
            "sync_images": False,
        },
        settings_path,
    )

    veil_up = {"up": False}
    purged: list[Optional[str]] = []

    def flaky_revalidate(url: str, slug: Optional[str], timeout_s: int) -> tuple[bool, str]:
        if not veil_up["up"]:
            return False, "ConnectionRefusedError"
        purged.append(slug)
        return True, "http_200"

    # Tick 1: disk writes succeed, Veil is temporarily restarting -> pending_revalidation saved.
    r1 = bs.run_blog_sync(
        settings_path=settings_path,
        state_path=state_path,
        receipt_path=receipt_path,
        revalidate_fn=flaky_revalidate,
        now_fn=lambda: NOW,
    )
    assert r1["ok"] is True
    assert r1["synced"] == ["retry-post.md"]
    assert r1["pending_revalidation"] == ["retry-post"]

    # Tick 2: no new git commits, disk SHA already matches, Veil is back -> retries revalidate!
    veil_up["up"] = True
    r2 = bs.run_blog_sync(
        settings_path=settings_path,
        state_path=state_path,
        receipt_path=receipt_path,
        revalidate_fn=flaky_revalidate,
        now_fn=lambda: NOW,
    )
    assert r2["ok"] is True
    assert r2["synced"] == []
    assert r2["revalidated"] == ["retry-post"]
    assert r2["pending_revalidation"] == []
    assert purged == ["retry-post"]

    # Tick 3: pending_revalidation is now empty and blog_tree is unchanged -> O(1) fast_path!
    r3 = bs.run_blog_sync(
        settings_path=settings_path,
        state_path=state_path,
        receipt_path=receipt_path,
        revalidate_fn=flaky_revalidate,
        now_fn=lambda: NOW,
    )
    assert r3["ok"] is True
    assert r3["fast_path"] == "tree_unchanged"


def test_discover_veil_mounts_and_mounted_fastapi_routes(tmp_path: Path):
    _, _, shared = _init_origin_and_worktree(tmp_path)
    shared_blog = shared / "AitherOS" / "apps" / "AitherVeil" / "content" / "blog"

    fake_mounts = json.dumps(
        [
            {"Destination": "/app/content/blog", "Source": str(shared_blog)},
            {"Destination": "/app/public/images/blog", "Source": "/tmp/img"},
        ]
    )
    discovered = bs.discover_veil_blog_mounts(
        "aitheros-veil",
        run_cmd=lambda argv, timeout=10, **kw: (0, fake_mounts, ""),
    )
    assert discovered == {"blog_dir": str(shared_blog), "images_dir": "/tmp/img"}

    app = FastAPI()
    token = "test-owner-secret"

    def fake_auth(authorization: str = Header(default="")) -> str:
        if authorization != f"Bearer {token}":
            raise HTTPException(status_code=401, detail="unauthorized")
        return "owner"

    settings_path = tmp_path / "blog-sync.json"
    state_path = tmp_path / "blog-sync-state.json"
    receipt_path = tmp_path / "blog-sync-last.json"
    bs.save_settings(
        {
            "repo_dir": str(shared),
            "target_dir": str(shared_blog),
            "sync_images": False,
        },
        settings_path,
    )

    bs.mount(
        app,
        fake_auth,
        fake_auth,
        settings_path=settings_path,
        state_path=state_path,
        receipt_path=receipt_path,
        revalidate_fn=lambda u, s, t: (True, "http_200"),
        now_fn=lambda: NOW,
    )

    client = TestClient(app)
    hdrs = {"Authorization": f"Bearer {token}"}

    assert client.get("/ops/blog-sync/status").status_code == 401
    assert client.post("/ops/blog-sync/sync").status_code == 401

    st = client.get("/ops/blog-sync/status", headers=hdrs)
    assert st.status_code == 200
    assert st.json()["served_md_count"] == 2

    bad = client.put("/ops/blog-sync/settings", headers=hdrs, json={"unknown_key": 1})
    assert bad.status_code == 400

    sync_resp = client.post("/ops/blog-sync/sync", headers=hdrs, json={"skip_fetch": True})
    assert sync_resp.status_code == 200
    assert sync_resp.json()["ok"] is True

    sched = client.post("/ops/blog-sync/ensure-schedule", headers=hdrs, json={"dry_run": True})
    assert sched.status_code == 200
    argv = sched.json()["argv"]
    assert "--name" in argv and argv[argv.index("--name") + 1] == "veil-blog-auto-sync"
    assert "--executor" in argv and argv[argv.index("--executor") + 1] == "http"
    assert "--report-relay" in argv and argv[argv.index("--report-relay") + 1] == "#decisions"
    assert "--run" in argv and argv[argv.index("--run") + 1].startswith("POST ")


def test_daemon_create_app_mounts_blog_sync_and_release_checkout():
    from adk.harnesses import daemon

    app = daemon.create_app(token="unit-test-token")
    paths = {getattr(r, "path", "") for r in app.routes}
    assert "/ops/blog-sync/status" in paths
    assert "/ops/blog-sync/sync" in paths
    assert "/ops/blog-sync/ensure-schedule" in paths
    assert "/ops/blog-sync/openaw-webhook" in paths
    assert "/ops/release-checkout/status" in paths
    assert "/ops/release-checkout/sync" in paths
    assert "/ops/mesh/ssh-status" in paths
    assert "/ops/hygiene/status" in paths


def _sign_openaw(raw_body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def test_openaw_webhook_hmac_traversal_test_ping_writeback_and_ship_share(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _, _, shared = _init_origin_and_worktree(tmp_path)
    shared_blog = shared / "AitherOS" / "apps" / "AitherVeil" / "content" / "blog"
    settings_path = tmp_path / "blog-sync.json"
    state_path = tmp_path / "blog-sync-state.json"
    webhook_rc = tmp_path / "blog-webhook-last.json"
    queue_path = tmp_path / "ship-share-queue.json"
    ss_state = tmp_path / "ship_share" / "state.json"

    bs.save_settings(
        {
            "repo_dir": str(shared),
            "target_dir": str(shared_blog),
            "sync_images": False,
            "revalidate_url": "http://127.0.0.1:3000/api/blog/revalidate",
        },
        settings_path,
    )

    monkeypatch.delenv("OPENAW_BLOG_WEBHOOK_SECRET", raising=False)
    # 1. Fail-closed 503 when no webhook secret is configured
    unconfigured = bs.handle_openaw_blog_webhook(
        b'{"event":"post.published"}',
        {"X-OpenAW-Signature": "sha256=" + "0" * 64},
        webhook_secret="",
        settings_path=settings_path,
        state_path=state_path,
        receipt_path=webhook_rc,
        queue_path=queue_path,
        ship_share_state_path=ss_state,
        now_fn=lambda: NOW,
    )
    assert unconfigured["ok"] is False
    assert unconfigured["http_status"] == 503
    assert unconfigured["error"] == "webhook_secret_not_configured"

    secret = "whsec_openaw_test_0123456789abcdef"
    revalidated: list[Optional[str]] = []

    app = FastAPI()

    def fake_auth(authorization: str = Header(default="")) -> str:
        return "owner"

    bs.mount(
        app,
        fake_auth,
        fake_auth,
        settings_path=settings_path,
        state_path=state_path,
        webhook_secret=secret,
        webhook_receipt_path=webhook_rc,
        queue_path=queue_path,
        ship_share_state_path=ss_state,
        revalidate_fn=lambda u, s, t: (revalidated.append(s) or True, "http_200"),
        now_fn=lambda: NOW,
    )
    client = TestClient(app)

    # 2. Invalid/missing HMAC signature rejected with 401
    bad_payload = json.dumps({"event": "post.published", "post_slug": "good-slug"}).encode("utf-8")
    r_nosig = client.post("/ops/blog-sync/openaw-webhook", content=bad_payload, headers={"Content-Type": "application/json"})
    assert r_nosig.status_code == 401
    r_badsig = client.post(
        "/ops/blog-sync/openaw-webhook",
        content=bad_payload,
        headers={"Content-Type": "application/json", "X-OpenAW-Signature": "sha256=" + "a" * 64},
    )
    assert r_badsig.status_code == 401

    # 3. Signed test=True ping returns 200 without writing any file or queueing ship_share
    ping_body = json.dumps({
        "event": "post.published",
        "delivery_id": "whd_ping_1",
        "emitted_at": "2026-12-07T20:00:00Z",
        "test": True,
        "site_slug": "aitherium",
        "post_slug": "test-ping-should-not-write",
    }).encode("utf-8")
    r_ping = client.post(
        "/ops/blog-sync/openaw-webhook",
        content=ping_body,
        headers={
            "Content-Type": "application/json",
            "X-OpenAW-Event": "post.published",
            "X-OpenAW-Delivery": "whd_ping_1",
            "X-OpenAW-Signature": _sign_openaw(ping_body, secret),
        },
    )
    assert r_ping.status_code == 200
    assert r_ping.json()["test"] is True
    assert r_ping.json()["verified"] is True
    assert not (shared_blog / "test-ping-should-not-write.md").exists()
    assert not queue_path.exists()

    # 4. Path-traversal slugs rejected with 400
    for evil in ("../pwned", "a/b", ".env", "_secret", "post.md.bak", "BadUpper"):
        eb = json.dumps({
            "event": "post.published",
            "test": False,
            "site_slug": "aitherium",
            "post_slug": evil,
            "post": {"slug": evil, "title": "Evil", "content_md": "nope"},
        }).encode("utf-8")
        r_ev = client.post(
            "/ops/blog-sync/openaw-webhook",
            content=eb,
            headers={"Content-Type": "application/json", "X-OpenAW-Signature": _sign_openaw(eb, secret)},
        )
        assert r_ev.status_code == 400, f"Expected 400 for slug {evil!r}, got {r_ev.status_code}"
    assert not (shared_blog.parent / "pwned.md").exists()

    # 5. Valid signed post.published webhook -> writes LF Markdown + frontmatter, revalidates Veil, enqueues ship_share
    md_full = (
        "---\r\n"
        'title: "Sovereign Office Parity"\r\n'
        'excerpt: "Native OOXML and bidirectional sync."\r\n'
        'date: "2026-12-07"\r\n'
        "track: engineering\r\n"
        "status: published\r\n"
        "---\r\n\r\n"
        "Measured native OOXML exports on awnix.\r\n"
    )
    pub_body = json.dumps({
        "event": "post.published",
        "delivery_id": "whd_pub_42",
        "emitted_at": "2026-12-07T20:15:00Z",
        "test": False,
        "site_slug": "aitherium",
        "post_slug": "sovereign-office-parity",
        "track": "engineering",
        "canonical_url": "https://blog.aitherium.com/sovereign-office-parity",
        "substack_sync": False,
        "markdown_full": md_full,
        "post": {
            "slug": "sovereign-office-parity",
            "site_slug": "aitherium",
            "title": "Sovereign Office Parity",
            "excerpt": "Native OOXML and bidirectional sync.",
            "content_md": "Measured native OOXML exports on awnix.",
            "track": "engineering",
            "status": "published",
            "published_at": "2026-12-07T20:15:00Z",
            "author": "Vera",
            "canonical_url": "https://blog.aitherium.com/sovereign-office-parity",
        },
    }).encode("utf-8")
    r_pub = client.post(
        "/ops/blog-sync/openaw-webhook",
        content=pub_body,
        headers={
            "Content-Type": "application/json",
            "X-OpenAW-Event": "post.published",
            "X-OpenAW-Delivery": "whd_pub_42",
            "X-OpenAW-Site": "aitherium",
            "X-OpenAW-Signature": _sign_openaw(pub_body, secret),
        },
    )
    assert r_pub.status_code == 200
    body_json = r_pub.json()
    assert body_json["ok"] is True
    assert body_json["slug"] == "sovereign-office-parity"
    assert body_json["revalidated"] is True
    assert revalidated == ["sovereign-office-parity"]

    # Written Markdown is pure LF and valid frontmatter
    written = (shared_blog / "sovereign-office-parity.md").read_bytes()
    assert b"\r" not in written
    assert b'title: "Sovereign Office Parity"' in written
    assert b"Measured native OOXML exports on awnix." in written

    # Enqueued into ship_share handoff queue AND ship_share state.json for Hera/Vera
    q = json.loads(queue_path.read_text(encoding="utf-8"))
    assert "sovereign-office-parity" in q["items"]
    assert q["items"]["sovereign-office-parity"]["owners"] == ["hera", "vera"]
    ss = json.loads(ss_state.read_text(encoding="utf-8"))
    iid = body_json["ship_share"]["item_id"]
    assert ss["items"][iid]["status"] == "draft_retry_pending"
    assert ss["items"][iid]["slug"] == "sovereign-office-parity"
    assert "sovereign-office-parity" in ss["ledger"]
