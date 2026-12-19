"""Tests for autonomous host disk hygiene (adk.harnesses.host_hygiene)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
import pytest

from adk.harnesses import host_hygiene as hh

NOW = datetime(2026, 12, 4, 18, 0, 0, tzinfo=timezone.utc)


def _disk(used_pct: float, total_gb: float = 1000.0) -> dict[str, Any]:
    total = int(total_gb * (1024 ** 3))
    used = int(total * (used_pct / 100.0))
    free = total - used
    return {
        "mount": "/",
        "total_bytes": total,
        "used_bytes": used,
        "free_bytes": free,
        "total_gb": round(total / (1024 ** 3), 2),
        "used_gb": round(used / (1024 ** 3), 2),
        "free_gb": round(free / (1024 ** 3), 2),
        "used_pct": round(used_pct, 2),
    }


def test_parse_podman_created_at_handles_go_nanoseconds():
    dt = hh.parse_podman_created_at("2026-12-02 23:32:15.139094826 +0000 UTC")
    assert dt == datetime(2026, 12, 2, 23, 32, 15, tzinfo=timezone.utc)

    dt_off = hh.parse_podman_created_at("2026-12-02 15:32:15.5 -0800 PST")
    assert dt_off == datetime(2026, 12, 2, 23, 32, 15, tzinfo=timezone.utc)

    dt_iso = hh.parse_podman_created_at("2026-12-02T23:32:15.999999999Z")
    assert dt_iso == datetime(2026, 12, 2, 23, 32, 15, tzinfo=timezone.utc)

    assert hh.parse_podman_created_at("not-a-timestamp") is None
    assert hh.parse_podman_created_at("") is None


def test_settings_validation_and_persistence(tmp_path: Path):
    cfg = tmp_path / "hygiene.json"
    assert hh.load_settings(cfg) == hh.DEFAULT_SETTINGS

    saved = hh.save_settings({"warn_pct": 80, "critical_pct": 88, "keep_rollbacks": 2}, cfg)
    assert saved["warn_pct"] == 80
    assert saved["critical_pct"] == 88
    assert saved["keep_rollbacks"] == 2
    assert hh.load_settings(cfg) == saved

    with pytest.raises(ValueError, match="unsupported hygiene setting"):
        hh.save_settings({"shell_cmd": "echo bad"}, cfg)

    with pytest.raises(ValueError, match="critical_pct"):
        hh.save_settings({"warn_pct": 92, "critical_pct": 88}, cfg)

    with pytest.raises(ValueError, match="boolean"):
        hh.save_settings({"enabled": "yes"}, cfg)

    with pytest.raises(ValueError, match="integer"):
        hh.save_settings({"keep_rollbacks": True}, cfg)


def test_sweep_prunes_old_orphans_tags_and_veil_dirs_while_protecting_active_items(tmp_path: Path):
    cfg = tmp_path / "hygiene.json"
    receipt = tmp_path / "hygiene-last.json"
    cache = tmp_path / "cache"
    cache.mkdir()

    old_veil = cache / "veil-build-old"
    fresh_veil = cache / "veil-build-fresh"
    other_dir = cache / "other-dir"
    for d in (old_veil, fresh_veil, other_dir):
        d.mkdir()
    old_ts = (NOW - timedelta(hours=5)).timestamp()
    fresh_ts = (NOW - timedelta(minutes=20)).timestamp()
    os.utime(old_veil, (old_ts, old_ts))
    os.utime(fresh_veil, (fresh_ts, fresh_ts))
    os.utime(other_dir, (old_ts, old_ts))

    calls: list[list[str]] = []

    def fake_run(argv: list[str], timeout: int = 60) -> tuple[int, str, str]:
        calls.append(argv)
        if argv[:2] == ["ps", "-eo"]:
            return 0, "  PID ARGS\n  100 /usr/bin/python3.11 -m adk.server\n", ""
        if argv[:2] == ["podman", "ps"] and "--external" not in argv:
            return 0, "runimg111111\tlocalhost/aitheros-veil:rollback-20261201\n", ""
        if argv[:3] == ["podman", "ps", "-a"]:
            return (
                0,
                "\n".join([
                    # Old orphan -> REMOVE
                    "old111\tStorage\tpython-working-container-1\t2026-12-04 12:00:00.123456789 +0000 UTC",
                    # Second old orphan (batch fails, per-ID fallback succeeds) -> REMOVE
                    "old222\tStorage\tpython-working-container-2\t2026-12-04 14:00:00.000000000 +0000 UTC",
                    # Fresh <2h buildah container -> KEEP
                    "new333\tStorage\tactive-working-container\t2026-12-04 17:30:00.000000000 +0000 UTC",
                    # Running container -> KEEP
                    "run444\tUp 5 hours\taitheros-veil\t2026-12-01 00:00:00.000000000 +0000 UTC",
                    # Bad timestamp -> fail-safe KEEP
                    "bad555\tStorage\tbad-ts-working-container\tcorrupt-ts",
                ]),
                "",
            )
        if argv[:2] == ["podman", "rm"]:
            # Simulate batch failure so per-ID fallback path is exercised.
            if len(argv) > 4:
                return 125, "", "container has dependent children"
            return 0, argv[3], ""
        if argv[:2] == ["podman", "images"]:
            return (
                0,
                "\n".join([
                    "<none>\t<none>\tdang0001\t2026-12-03 00:00:00 +0000 UTC",
                    # Running rollback image -> KEEP even though old
                    "localhost/aitheros-veil\trollback-20261201\trunimg111111\t2026-12-01 00:00:00 +0000 UTC",
                    # Stale staging tag -> REMOVE
                    "localhost/aitheros-veil\tstaging-old\tstg111\t2026-12-04 10:00:00 +0000 UTC",
                    # Fresh staging tag (<2h) -> KEEP
                    "localhost/aitheros-veil\tstaging-new\tstg222\t2026-12-04 17:15:00 +0000 UTC",
                    # Two non-running rollbacks for gargbot: keep newest 1, remove older 1
                    "localhost/aitheros-gargbot\trollback-newest\trb222\t2026-12-04 10:00:00 +0000 UTC",
                    "localhost/aitheros-gargbot\trollback-older\trb111\t2026-12-03 10:00:00 +0000 UTC",
                ]),
                "",
            )
        if argv[:2] == ["podman", "rmi"]:
            return 0, f"Untagged: {argv[2]}", ""
        if argv[:3] == ["podman", "image", "prune"]:
            return 0, "Total reclaimed space: 12.5GB\n", ""
        return 0, "", ""

    disks = iter([_disk(86.0), _disk(81.0)])
    res = hh.run_sweep(
        settings_path=cfg,
        receipt_path=receipt,
        cache_dir=cache,
        run_cmd=fake_run,
        disk_usage_fn=lambda m: next(disks) if m == "/" else None,
        now_fn=lambda: NOW,
    )

    assert res["ok"] is True
    assert res["http_status"] == 200
    assert res["severity"] == "ok"
    assert res["exit_code"] == 0
    assert res["reclaimed_gb"] == 50.0
    assert res["actions"]["buildah_orphans_found"] == 2
    assert res["actions"]["buildah_orphans_removed"] == 2
    assert res["actions"]["stale_tags_found"] == 2
    assert res["actions"]["stale_tags_removed"] == 2
    assert res["actions"]["dangling_prune_ran"] is True
    assert res["actions"]["veil_dirs_removed"] == 1
    assert not old_veil.exists()
    assert fresh_veil.exists()
    assert other_dir.exists()

    rmi_refs = [c[2] for c in calls if c[:2] == ["podman", "rmi"]]
    assert set(rmi_refs) == {
        "localhost/aitheros-veil:staging-old",
        "localhost/aitheros-gargbot:rollback-older",
    }
    assert any(c == ["podman", "image", "prune", "-f", "--filter", "until=2h"] for c in calls)
    assert json.loads(receipt.read_text(encoding="utf-8"))["http_status"] == 200


def test_sweep_skips_veil_staging_during_active_veil_build(tmp_path: Path):
    cfg = tmp_path / "hygiene.json"
    receipt = tmp_path / "hygiene-last.json"
    cache = tmp_path / "cache"
    cache.mkdir()
    old_veil = cache / "veil-build-old"
    old_veil.mkdir()
    old_ts = (NOW - timedelta(hours=6)).timestamp()
    os.utime(old_veil, (old_ts, old_ts))

    def fake_run(argv: list[str], timeout: int = 60) -> tuple[int, str, str]:
        if argv[:2] == ["ps", "-eo"]:
            return 0, "  PID ARGS\n  999 podman build -t localhost/aitheros-veil:staging /var/cache/veil-build-x\n", ""
        return 0, "", ""

    res = hh.run_sweep(
        settings_path=cfg,
        receipt_path=receipt,
        cache_dir=cache,
        run_cmd=fake_run,
        disk_usage_fn=lambda m: _disk(75.0) if m == "/" else None,
        now_fn=lambda: NOW,
    )
    assert res["ok"] is True
    assert res["actions"].get("veil_dirs_skipped") == "active_veil_build"
    assert old_veil.exists()


def test_sweep_fails_closed_503_when_disk_remains_critical(tmp_path: Path):
    cfg = tmp_path / "hygiene.json"
    receipt = tmp_path / "hygiene-last.json"

    res = hh.run_sweep(
        settings_path=cfg,
        receipt_path=receipt,
        cache_dir=tmp_path,
        run_cmd=lambda argv, timeout=60: (0, "", ""),
        disk_usage_fn=lambda m: _disk(94.5) if m == "/" else None,
        now_fn=lambda: NOW,
    )
    assert res["ok"] is False
    assert res["http_status"] == 503
    assert res["severity"] == "critical"
    assert res["exit_code"] == 1
    assert "94.5%" in res["alert"]


def test_sweep_respects_disabled_setting(tmp_path: Path):
    cfg = tmp_path / "hygiene.json"
    hh.save_settings({"enabled": False}, cfg)
    res = hh.run_sweep(
        settings_path=cfg,
        receipt_path=tmp_path / "receipt.json",
        run_cmd=lambda argv, timeout=60: (_ for _ in ()).throw(AssertionError("should not run")),
        disk_usage_fn=lambda m: _disk(70.0) if m == "/" else None,
        now_fn=lambda: NOW,
    )
    assert res["ok"] is True
    assert res["http_status"] == 200
    assert res["skipped"] == "disabled"


def test_mounted_routes_enforce_auth_and_return_503_on_critical(tmp_path: Path):
    app = FastAPI()
    token = "test-owner-secret"

    def fake_auth(authorization: str = Header(default="")) -> str:
        if authorization != f"Bearer {token}":
            raise HTTPException(status_code=401, detail="missing or invalid bearer")
        return "owner"

    pct = {"value": 82.0}
    hh.mount(
        app,
        fake_auth,
        fake_auth,
        settings_path=tmp_path / "hygiene.json",
        receipt_path=tmp_path / "hygiene-last.json",
        cache_dir=tmp_path,
        run_cmd=lambda argv, timeout=60: (0, "", ""),
        disk_usage_fn=lambda m: _disk(pct["value"]) if m == "/" else None,
        now_fn=lambda: NOW,
    )
    client = TestClient(app)
    hdrs = {"Authorization": f"Bearer {token}"}

    # Unauthenticated is rejected.
    assert client.get("/ops/hygiene/status").status_code == 401
    assert client.post("/ops/hygiene/sweep").status_code == 401

    # Status + settings GET/PUT work.
    st = client.get("/ops/hygiene/status", headers=hdrs)
    assert st.status_code == 200
    assert st.json()["severity"] == "ok"

    bad = client.put("/ops/hygiene/settings", headers=hdrs, json={"critical_pct": 10})
    assert bad.status_code == 400

    put = client.put("/ops/hygiene/settings", headers=hdrs, json={"warn_pct": 80, "critical_pct": 90})
    assert put.status_code == 200
    assert put.json()["settings"]["warn_pct"] == 80

    # Sweep returns 200 under critical_pct, 503 at/above critical_pct.
    ok_resp = client.post("/ops/hygiene/sweep", headers=hdrs, json={})
    assert ok_resp.status_code == 200
    assert ok_resp.json()["ok"] is True

    pct["value"] = 93.0
    crit_resp = client.post("/ops/hygiene/sweep", headers=hdrs, json={})
    assert crit_resp.status_code == 503
    assert crit_resp.json()["ok"] is False
    assert crit_resp.json()["severity"] == "critical"


def test_sweep_reaps_stale_var_tmp_buildah_dirs_and_prunes_unused_under_pressure(tmp_path: Path):
    stale_tmp = tmp_path / "buildah3672071274"
    stale_tmp.mkdir()
    fresh_tmp = tmp_path / "buildah9999999999"
    fresh_tmp.mkdir()
    unrelated = tmp_path / "keep-me"
    unrelated.mkdir()
    old_ts = NOW.timestamp() - 4 * 3600
    os.utime(stale_tmp, (old_ts, old_ts))
    os.utime(fresh_tmp, (NOW.timestamp() - 300, NOW.timestamp() - 300))

    seen_cmds: list[list[str]] = []

    def fake_run(argv: list[str], timeout: int = 60):
        seen_cmds.append(list(argv))
        return 0, "", ""

    res = hh.run_sweep(
        settings_path=tmp_path / "hygiene.json",
        receipt_path=tmp_path / "receipt.json",
        cache_dir=tmp_path / "cache",
        tmp_dir=tmp_path,
        run_cmd=fake_run,
        disk_usage_fn=lambda m: _disk(88.0) if m == "/" else None,
        now_fn=lambda: NOW,
    )
    assert res["actions"]["buildah_tmp_found"] == 1
    assert res["actions"]["buildah_tmp_removed"] == 1
    assert not stale_tmp.exists()
    assert fresh_tmp.exists()
    assert unrelated.exists()
    assert res["actions"]["unused_image_prune_ran"] is True
    assert any(cmd[:4] == ["podman", "image", "prune", "-af"] for cmd in seen_cmds)


def test_dev_caches_respect_tool_native_runners_gradle_guard_and_symlink_safety(tmp_path: Path):
    home = tmp_path / "home"
    (home / ".cache" / "uv").mkdir(parents=True)
    (home / ".cache" / "uv" / "wheel.whl").write_bytes(b"u" * 2048)
    (home / ".cargo" / "registry" / "cache").mkdir(parents=True)
    (home / ".cargo" / "registry" / "cache" / "crate.crate").write_bytes(b"c" * 1024)
    (home / ".cargo" / "bin").mkdir(parents=True)
    (home / ".cargo" / "bin" / "rustc").write_bytes(b"keep-bin")
    (home / ".gradle" / "caches").mkdir(parents=True)
    (home / ".gradle" / "caches" / "g.jar").write_bytes(b"g" * 512)
    # Symlink trap under .cache/pip must be refused
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "important.txt").write_text("keep")
    (home / ".cache" / "pip").symlink_to(victim)

    calls: list[list[str]] = []

    def fake_run(argv: list[str], timeout: int = 60):
        calls.append(list(argv))
        if argv[:2] == ["ps", "-eo"]:
            return 0, "ARGS\n/usr/bin/java org.gradle.launcher.daemon.bootstrap.GradleDaemon\n", ""
        if argv[0] == "/usr/bin/uv" and argv[1:] == ["cache", "clean"]:
            for f in (home / ".cache" / "uv").iterdir():
                f.unlink()
            return 0, "Cleaned\n", ""
        return 0, "", ""

    def fake_which(name: str):
        return "/usr/bin/uv" if name == "uv" else None

    out = hh.clean_dev_caches(home_dir=home, run_cmd=fake_run, which_fn=fake_which)
    cleaned_ids = {c["id"] for c in out["cleaned"]}
    skipped_map = {s["id"]: s["reason"] for s in out["skipped"]}

    assert "uv" in cleaned_ids
    assert "cargo-registry-cache" in cleaned_ids
    assert (home / ".cargo" / "bin" / "rustc").is_file()  # cargo/bin NEVER touched
    assert skipped_map["gradle-caches"] == "active:GradleDaemon"
    assert (home / ".gradle" / "caches" / "g.jar").is_file()
    assert skipped_map["pip"] == "symlink-below-home"
    assert (victim / "important.txt").is_file()  # symlink target NEVER touched

    # Fail-closed when `ps` fails: nothing is deleted
    (home / ".cache" / "poetry_check").mkdir(parents=True)
    (home / ".cache" / "pypoetry").mkdir(parents=True)
    (home / ".cache" / "pypoetry" / "a").write_bytes(b"x")
    out_fc = hh.clean_dev_caches(
        home_dir=home,
        run_cmd=lambda argv, timeout=60: (1, "", "ps failed"),
        which_fn=lambda _n: None,
    )
    assert out_fc["cleaned"] == []
    assert (home / ".cache" / "pypoetry" / "a").is_file()
