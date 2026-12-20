"""Gate 2 adversarial regression tests for R3 (ring-promote) and R4 (awdesk sync, rebuild-baked, drift-matrix/notify)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

AWDK_ROOT = Path(__file__).resolve().parents[1]
AITHEROS_ROOT = Path(__file__).resolve().parents[2] / "AitherOS"
for p in (str(AWDK_ROOT), str(AITHEROS_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from adk.decisions import card_recipes  # noqa: E402
from adk.decisions.store import DecisionStore  # noqa: E402
from adk.harnesses import awdesk_sync_ops, daemon  # noqa: E402
try:
    from adk.harnesses import fleet_ops  # noqa: E402
except ImportError:
    fleet_ops = None  # type: ignore[assignment]


def _seed_minimal_ui(ui_root: Path) -> None:
    d = ui_root / "desktop" / "linux"
    d.mkdir(parents=True, exist_ok=True)
    (d / "awnix-fleet-checkin").write_bytes(b"#!/usr/bin/env python3\n")


def _write_minimal_rings(cfg: Path) -> None:
    cfg.write_text(
        """
device_rings:
  ui_repo: "Aitherium/aitheros-ui"
  default_source_subdir: "desktop/linux"
  default_target_dir: "~/.local/bin"
  lanes:
    dev:
      ui_branch: "develop"
      approval_required: false
    staging:
      ui_branch: "main"
      approval_required: false
    prod:
      ui_branch: "release"
      approval_required: true
  devices:
    awnix0:
      ip: 192.168.1.19
      ring: staging
      tenant: aitherium
    garg-jason:
      ip: 192.168.1.217
      ring: prod
      tenant: garg
      approval_required: true
""",
        encoding="utf-8",
    )


def test_r3_ring_promote_tamper_expiry_freetext_and_no_token_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AITHER_DECISIONS_DIR", str(tmp_path / "decisions"))
    monkeypatch.setenv("AITHER_STEER_DIR", str(tmp_path / "steer"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    aither_dir = tmp_path / "home" / ".aither"
    aither_dir.mkdir(parents=True, exist_ok=True)
    secret_tok = "tok-never-persist-in-card-json"
    (aither_dir / "harness_token").write_text(secret_tok + "\n", encoding="utf-8")

    store = DecisionStore(tmp_path / "decisions")

    # 1. Tampered card JSON on disk MUST fail closed at apply time
    for bad_vars in (
        {"source_ring": "dev", "target_ring": "prod", "promotion_id": "p1"},
        {"source_ring": "staging", "target_ring": "dev", "promotion_id": "p1"},
        {"source_ring": "staging;rm -rf /", "target_ring": "prod", "promotion_id": "p1"},
        {"source_ring": "staging", "target_ring": "prod", "promotion_id": "../evil"},
        {"source_ring": "staging", "target_ring": "prod", "promotion_id": "-help"},
        {"source_ring": "staging", "target_ring": "prod", "promotion_id": "a b"},
        {"source_ring": "staging", "target_ring": "prod", "promotion_id": ""},
    ):
        card = store.create(
            card_recipes.build_card(
                "ring-promote",
                {
                    "source_ring": "staging",
                    "target_ring": "prod",
                    "promotion_id": f"p-{abs(hash(str(bad_vars))) % 100000}",
                },
            )
        )
        card_file = tmp_path / "decisions" / f"{card.id}.json"
        raw = json.loads(card_file.read_text(encoding="utf-8"))
        assert secret_tok not in json.dumps(raw)
        raw["recipe_vars"].update(bad_vars)
        raw["status"] = "answered"
        raw["answer"] = "approve"
        card_file.write_text(json.dumps(raw), encoding="utf-8")
        loaded = store.get(card.id)
        assert loaded is not None
        ok, why = card_recipes.apply_answer(loaded)
        assert ok is False, f"expected refusal for {bad_vars}, got {why}"

    # 2. Expired card MUST default to deny and never trigger steerback promotion
    expired_card = store.create(
        card_recipes.build_card(
            "ring-promote",
            {"source_ring": "staging", "target_ring": "prod", "promotion_id": "exp-1"},
            now=time.time() - 999999,
        )
    )
    assert expired_card.default_key == "deny"
    assert secret_tok not in (tmp_path / "decisions" / f"{expired_card.id}.json").read_text(encoding="utf-8")
    refreshed = next(c for c in store.list(status=None) if c.id == expired_card.id)
    assert refreshed.status == "expired"
    assert refreshed.answer == "deny"
    assert not any("HTTP" in n.text or "FAILED" in n.text for n in refreshed.notes)

    # 3. Free-text terminal reply that does not explicitly name an option is rejected
    open_card = store.create(
        card_recipes.build_card(
            "ring-promote",
            {"source_ring": "staging", "target_ring": "prod", "promotion_id": "ft-1"},
        )
    )
    with pytest.raises(Exception):
        store.answer(open_card.id, "approve", via="terminal", note="looks fine maybe", deliver=False)


@pytest.mark.skipif(fleet_ops is None, reason="adk.harnesses.fleet_ops is not shipped in standalone awdk")
def test_r3_promote_apply_bypass_attempts_fail_closed_403_and_entitlement_gated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AITHER_DECISIONS_DIR", str(tmp_path / "decisions"))
    monkeypatch.setenv("AITHER_STEER_DIR", str(tmp_path / "steer"))
    ui = tmp_path / "ui"
    _seed_minimal_ui(ui)
    cfg = tmp_path / "rings.yaml"
    _write_minimal_rings(cfg)

    app = FastAPI()
    fleet_ops.mount(
        app,
        lambda: "owner",
        lambda: "owner",
        config_path=cfg,
        source_root=ui,
        receipt_path=tmp_path / "conv.json",
        checkin_path=tmp_path / "chk.json",
        decisions_dir=tmp_path / "decisions",
        promote_receipt_path=tmp_path / "prom.json",
        ui_repo_dir=ui,
        run_cmd=lambda argv, timeout_s=20, **kw: (0, "ok", ""),
    )
    client = TestClient(app)
    store = DecisionStore(tmp_path / "decisions")

    open_card = store.create(
        card_recipes.build_card(
            "ring-promote",
            {"source_ring": "staging", "target_ring": "prod", "promotion_id": "open-1"},
        )
    )
    denied_card = store.create(
        card_recipes.build_card(
            "ring-promote",
            {"source_ring": "staging", "target_ring": "prod", "promotion_id": "den-1"},
        )
    )
    store.answer(denied_card.id, "deny", via="pytest", deliver=False)

    monkeypatch.setattr(card_recipes, "apply_answer", lambda card: (True, "noop"))
    wrong_recipe = store.create(
        card_recipes.build_card(
            "wake-proposal",
            {"job": "j1", "root_cause": "x", "proposal": "y"},
        )
    )
    store.answer(wrong_recipe.id, "approve", via="pytest", deliver=False)

    dev_to_staging = store.create(
        card_recipes.build_card(
            "ring-promote",
            {"source_ring": "dev", "target_ring": "staging", "promotion_id": "ds-1"},
        )
    )
    store.answer(dev_to_staging.id, "approve", via="pytest", deliver=False)

    staging_to_prod = store.create(
        card_recipes.build_card(
            "ring-promote",
            {"source_ring": "staging", "target_ring": "prod", "promotion_id": "sp-1"},
        )
    )
    store.answer(staging_to_prod.id, "approve", via="pytest", deliver=False)

    for bad_payload in (
        {"source": "staging", "target": "prod"},
        {"source": "staging", "target": "prod", "force": True},
        {"source": "staging", "target": "prod", "card_id": "d-nope", "force": True},
        {"source": "staging", "target": "prod", "card_id": open_card.id},
        {"source": "staging", "target": "prod", "card_id": denied_card.id},
        {"source": "staging", "target": "prod", "card_id": wrong_recipe.id},
        {"source": "staging", "target": "prod", "card_id": dev_to_staging.id, "promotion_id": "ds-1"},
        {"source": "staging", "target": "prod", "card_id": staging_to_prod.id, "promotion_id": "wrong-pid"},
    ):
        resp = client.post("/ops/fleet/promote-apply", json=bad_payload)
        assert resp.status_code == 403, f"expected 403 for {bad_payload}, got {resp.status_code} {resp.text}"

    # Scoped principal without fleet:promote MUST be refused 403 on raise & answer
    tok_no_promote = "tok-no-promote"
    tok_with_promote = "tok-with-promote"
    principals_file = tmp_path / "principals.json"
    principals_file.write_text(
        json.dumps(
            {
                hashlib.sha256(tok_no_promote.encode()).hexdigest(): {
                    "principal": "user:limited",
                    "plan": "pro",
                    "entitlements": ["wakes:mutate"],
                    "paths": ["/decisions"],
                },
                hashlib.sha256(tok_with_promote.encode()).hexdigest(): {
                    "principal": "user:promoter",
                    "plan": "pro",
                    "entitlements": ["fleet:promote"],
                    "paths": ["/decisions"],
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AITHER_HARNESS_PRINCIPALS", str(principals_file))
    monkeypatch.setattr(daemon, "PRINCIPALS_PATH", principals_file)
    dclient = TestClient(daemon.create_app(token="tok-owner"))

    r_no = dclient.post(
        "/decisions",
        headers={"Authorization": f"Bearer {tok_no_promote}"},
        json={
            "title": "Promote",
            "card_recipe": "ring-promote",
            "recipe_vars": {"source_ring": "staging", "target_ring": "prod", "promotion_id": "auth-1"},
        },
    )
    assert r_no.status_code == 403

    r_ok = dclient.post(
        "/decisions",
        headers={"Authorization": f"Bearer {tok_with_promote}"},
        json={
            "title": "Promote",
            "card_recipe": "ring-promote",
            "recipe_vars": {"source_ring": "staging", "target_ring": "prod", "promotion_id": "auth-2"},
        },
    )
    assert r_ok.status_code == 200
    cid = r_ok.json()["id"]
    r_ans_no = dclient.post(
        f"/decisions/{cid}/answer",
        headers={"Authorization": f"Bearer {tok_no_promote}"},
        json={"choice": "approve"},
    )
    assert r_ans_no.status_code == 403


def test_r4_awdesk_sync_refuses_target_symlink_traversal_outside_target_dir(tmp_path: Path) -> None:
    """Regression: a symlinked subdir inside D:\\desk must never allow writing outside target_dir."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    outside = tmp_path / "outside"
    src.mkdir()
    dst.mkdir()
    outside.mkdir()
    (outside / "keep.txt").write_text("do-not-touch", encoding="utf-8")

    (src / "legit.txt").write_text("ok", encoding="utf-8")
    (src / "sub").mkdir()
    (src / "sub" / "escaped.txt").write_text("pwned", encoding="utf-8")
    # Symlinked directory inside target pointing outside target_dir
    (dst / "sub").symlink_to(outside)

    res = awdesk_sync_ops.run_awdesk_sync(
        source_dir=src,
        target_dir=dst,
        receipt_path=tmp_path / "receipt.json",
        opt_dir=tmp_path / "opt-missing",
    )
    assert not (outside / "escaped.txt").exists(), "awdesk sync traversed symlinked target dir outside target_dir"
    assert res["ok"] is False
    assert res["http_status"] == 503


@pytest.mark.skipif(fleet_ops is None, reason="adk.harnesses.fleet_ops is not shipped in standalone awdk")
def test_r4_rebuild_baked_does_not_leak_lock_when_async_early_return_with_running_job(
    tmp_path: Path,
) -> None:
    """Regression: run_async=True early return (low_ram) must release _REBUILD_LOCK even if _REBUILD_JOBS has a running entry."""
    monorepo = tmp_path / "repo"
    monorepo.mkdir()
    quadlets = tmp_path / "quadlets"
    quadlets.mkdir()
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 16000000 kB\nMemAvailable: 2000000 kB\n", encoding="utf-8")

    saved_jobs = dict(fleet_ops._REBUILD_JOBS)
    saved_err = fleet_ops._LAST_ASYNC_REBUILD_ERROR
    try:
        fleet_ops._REBUILD_JOBS.clear()
        fleet_ops._LAST_ASYNC_REBUILD_ERROR = None
        fleet_ops._REBUILD_JOBS["rbjob-stale"] = {"status": "running", "job_id": "rbjob-stale"}

        r1 = fleet_ops.run_baked_rebuild(
            run_async=True,
            monorepo_dir=monorepo,
            quadlet_dir=quadlets,
            meminfo_path=meminfo,
            receipt_path=tmp_path / "rb1.json",
        )
        assert r1["action"] == "skipped_low_ram"
        assert fleet_ops._REBUILD_LOCK.locked() is False, "_REBUILD_LOCK leaked on async early return"

        r2 = fleet_ops.run_baked_rebuild(
            run_async=False,
            monorepo_dir=monorepo,
            quadlet_dir=quadlets,
            meminfo_path=meminfo,
            receipt_path=tmp_path / "rb2.json",
        )
        assert r2["action"] == "skipped_low_ram"
    finally:
        if fleet_ops._REBUILD_LOCK.locked():
            try:
                fleet_ops._REBUILD_LOCK.release()
            except RuntimeError:
                pass
        fleet_ops._REBUILD_JOBS.clear()
        fleet_ops._REBUILD_JOBS.update(saved_jobs)
        fleet_ops._LAST_ASYNC_REBUILD_ERROR = saved_err


@pytest.mark.skipif(fleet_ops is None, reason="adk.harnesses.fleet_ops is not shipped in standalone awdk")
def test_r4_rebuild_baked_concurrent_lock_and_drift_notify_state_change(tmp_path: Path) -> None:
    ui = tmp_path / "ui"
    _seed_minimal_ui(ui)
    cfg = tmp_path / "rings.yaml"
    _write_minimal_rings(cfg)
    monorepo = tmp_path / "repo"
    monorepo.mkdir()
    quadlets = tmp_path / "quadlets"
    quadlets.mkdir()
    (quadlets / "aither-worker.container").write_text("ContainerName=aither-worker\n", encoding="utf-8")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 32000000 kB\nMemAvailable: 16777216 kB\n", encoding="utf-8")

    # 1. Concurrent _REBUILD_LOCK returns busy immediately without blocking
    entered = threading.Event()
    release = threading.Event()

    def slow_cmd(argv, timeout_s=20, **kw):
        if argv[:3] == ["podman", "inspect", "--format"]:
            entered.set()
            release.wait(timeout=3)
            return (0, "2026-12-13T00:00:00Z", "")
        return (0, "", "")

    results: list[dict] = []

    def _run_one() -> None:
        results.append(
            fleet_ops.run_baked_rebuild(
                services=["aither-worker"],
                skip_fetch=True,
                monorepo_dir=monorepo,
                quadlet_dir=quadlets,
                meminfo_path=meminfo,
                receipt_path=tmp_path / "rb_conc.json",
                run_cmd=slow_cmd,
            )
        )

    t = threading.Thread(target=_run_one, daemon=True)
    t.start()
    assert entered.wait(timeout=2)
    try:
        busy = fleet_ops.run_baked_rebuild(
            services=["aither-worker"],
            skip_fetch=True,
            monorepo_dir=monorepo,
            quadlet_dir=quadlets,
            meminfo_path=meminfo,
            receipt_path=tmp_path / "rb_busy.json",
            run_cmd=slow_cmd,
        )
        assert busy["http_status"] == 200
        assert busy["action"] == "busy"
    finally:
        release.set()
        t.join(timeout=3)
    assert len(results) == 1
    assert results[0]["action"] == "up_to_date"

    # 2. drift-matrix/notify posts on first call, dedupes identical, and re-posts when state changes
    drift_state = tmp_path / "drift_notify_state.json"
    posted: list[tuple[str, str]] = []
    dev_online = {"v": False}

    def dev_probe(_dev: dict) -> dict:
        if not dev_online["v"]:
            return {"online": False}
        return {"online": True, "checkin": {"branch": "main", "packs": {"in_sync": True}}}

    n1 = fleet_ops.notify_drift_matrix(
        config_path=cfg,
        receipt_path=tmp_path / "c.json",
        checkin_path=tmp_path / "k.json",
        drift_state_path=drift_state,
        portal_prober=lambda _h: (200, "in_sync"),
        device_prober=dev_probe,
        relay_sender=lambda ch, msg: posted.append((ch, msg)) and None,
    )
    n2 = fleet_ops.notify_drift_matrix(
        config_path=cfg,
        receipt_path=tmp_path / "c.json",
        checkin_path=tmp_path / "k.json",
        drift_state_path=drift_state,
        portal_prober=lambda _h: (200, "in_sync"),
        device_prober=dev_probe,
        relay_sender=lambda ch, msg: posted.append((ch, msg)) and None,
    )
    dev_online["v"] = True
    n3 = fleet_ops.notify_drift_matrix(
        config_path=cfg,
        receipt_path=tmp_path / "c.json",
        checkin_path=tmp_path / "k.json",
        drift_state_path=drift_state,
        portal_prober=lambda _h: (200, "in_sync"),
        device_prober=dev_probe,
        relay_sender=lambda ch, msg: posted.append((ch, msg)) and None,
    )
    assert n1["notified"] is True
    assert n2["notified"] is False and n2["reason"] == "unchanged"
    assert n3["notified"] is True
    assert len(posted) == 2
