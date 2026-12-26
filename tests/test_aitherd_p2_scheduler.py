"""Phase 2 Track A tests for ``aitherd-host`` unified airgap-aware scheduler.

Covers:
  * All 8 legacy host timer jobs + 2 inotify file triggers + ``login1``
    ``PrepareForSleep`` wake hook + NetworkManager connectivity hook + one-shot
    ``awnix-tz-auto`` dispatched end-to-end through ``aitherd-broker``.
  * Single-flight concurrency deduplication across concurrent timer + wake + NM
    triggers (zero duplicate concurrent broker calls).
  * Burst-window coalescing deduplication across boot/sleep/NM flap storms.
  * Global ``AWNIX_PROFILE=airgap`` and ``/usr/lib/awnix/profile`` cutoff
    silencing every outbound job while permitting offline-safe ``license.evaluate``.
  * ``/run/aitherd/scheduler.active`` mode ``0644`` under ``UMask=0077`` and clean
    removal on shutdown.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from adk.aitherd import broker as broker_mod
from adk.aitherd import scheduler as sched_mod


def _make_stub_bin(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


DEFAULT_STUB_BODY = """
import json, os, sys
out = {
    "ok": True,
    "bin": os.path.basename(sys.argv[0]),
    "argv": sys.argv[1:],
}
print(json.dumps(out))
"""


def _setup_scheduler_stubs(bin_dir: Path) -> None:
    for tool in (
        "awnix-update",
        "aitheros",
        "awnix-renewal",
        "awpack-sync",
        "awnix-mesh",
        "awnix-enroll",
        "adk",
        "aither-spark-selfheal",
        "awnix-fleet-checkin",
        "awnix-timezone",
        "awnix-tz-auto",
    ):
        _make_stub_bin(bin_dir, tool, DEFAULT_STUB_BODY)


def _start_broker(
    cfg: broker_mod.BrokerConfig,
) -> Tuple[broker_mod.BrokerServer, threading.Thread]:
    srv = broker_mod.BrokerServer(cfg)
    srv.bind()
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t


class TestPhase2SchedulerCatalogAndBrokerDispatch:
    def test_all_8_host_timer_jobs_plus_tz_auto_dispatch_via_live_broker(
        self, tmp_path: Path
    ) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _setup_scheduler_stubs(bin_dir)

        sock_path = str(tmp_path / "broker.sock")
        audit_path = str(tmp_path / "audit.jsonl")
        cfg = broker_mod.BrokerConfig(
            socket_path=sock_path,
            audit_log_path=audit_path,
            tool_dirs=(str(bin_dir),),
            allowed_uids=frozenset({os.getuid()}),
        )
        srv, t = _start_broker(cfg)
        try:
            done_marker = tmp_path / "tz-auto.done"
            jobs = sched_mod.default_jobs(
                incoming_lic_path=str(tmp_path / "incoming.lic"),
                mesh_pending_path=str(tmp_path / "pending.json"),
                tz_auto_done_path=str(done_marker),
            )
            by_legacy = {j.legacy_unit: j for j in jobs if j.legacy_unit}

            # All 8 legacy host timer units + one-shot awnix-tz-auto are represented.
            expected_legacy_units = {
                "aither-license.timer": ("license.refresh", True),
                "aither-license-lifecycle.timer": ("license.evaluate", False),
                "awnix-update.timer": ("update.check", True),
                "awpack-sync.timer": ("awpack.sync", True),
                "awnix-mesh.timer": ("mesh.retry", True),
                "awnix-reconcile.timer": ("enroll.reconcile", True),
                "aither-beacon-refresh.timer": ("beacon.refresh", True),
                "aither-spark-selfheal.timer": ("selfheal.nic_tune", True),
                "awnix-tz-auto.service": ("desktop.timezone", True),
            }
            for unit, (expected_verb, expected_outbound) in expected_legacy_units.items():
                assert unit in by_legacy, f"missing scheduled job for {unit}"
                assert by_legacy[unit].verb == expected_verb
                assert by_legacy[unit].outbound is expected_outbound

            # Verify wake and NM triggers cover awpack-sync + awnix-mesh.
            by_name = {j.name: j for j in jobs}
            assert "login1.resume" in by_name["awpack-sync"].dbus_triggers
            assert "nm.online" in by_name["awpack-sync"].dbus_triggers
            assert "nm.online" in by_name["mesh-retry"].dbus_triggers

            scheduler = sched_mod.HostScheduler(
                broker_mod.BrokerClient(sock_path, timeout=5.0),
                jobs=jobs,
                profile_file=str(tmp_path / "no-profile"),
                active_file=str(tmp_path / "scheduler.active"),
                environ={},
                coalesce_window_seconds=0.0,
                enable_dbus=False,
                enable_inotify=False,
            )

            for unit in expected_legacy_units:
                job = by_legacy[unit]
                res = scheduler.trigger_job(job.name, reason="test")
                assert res.dispatched is True, f"{unit} did not dispatch: {res}"
                assert res.response is not None and res.response["ok"] is True, (
                    f"{unit} failed via broker: {res.response}"
                )

            # Verify tz-auto invoked literal `awnix-tz-auto` and does not re-run once completed.
            res_tz_again = scheduler.trigger_job("tz-auto", reason="test-repeat")
            assert res_tz_again.dispatched is False
            assert res_tz_again.skipped is True
            assert res_tz_again.reason == "oneshot:already-done"

            audit_entries = [
                json.loads(ln)
                for ln in Path(audit_path).read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            audited_verbs = {e["verb"] for e in audit_entries}
            assert audited_verbs >= {v for v, _ in expected_legacy_units.values()}
        finally:
            srv.shutdown()
            t.join(timeout=2.0)

    def test_broker_desktop_timezone_auto_and_validation(self, tmp_path: Path) -> None:
        assert len(broker_mod.BROKER_VERBS) == 34
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _setup_scheduler_stubs(bin_dir)

        cfg = broker_mod.BrokerConfig(
            audit_log_path=str(tmp_path / "audit.jsonl"),
            tool_dirs=(str(bin_dir),),
        )
        peer = broker_mod.PeerCred(pid=1, uid=0, gid=0)

        r_auto = broker_mod.dispatch_request(
            {"verb": "desktop.timezone", "params": {"timezone": "auto"}}, peer, cfg
        )
        assert r_auto["ok"] is True
        assert r_auto["result"]["bin"] == "awnix-tz-auto"
        assert r_auto["result"]["argv"] == []

        r_utc = broker_mod.dispatch_request(
            {"verb": "desktop.timezone", "params": {"timezone": "UTC"}}, peer, cfg
        )
        assert r_utc["ok"] is True
        assert r_utc["result"]["bin"] == "awnix-timezone"
        assert r_utc["result"]["argv"] == ["set", "UTC"]

        for bad in ("auto;id", "-auto", "AUTO", "../etc/passwd"):
            r_bad = broker_mod.dispatch_request(
                {"verb": "desktop.timezone", "params": {"timezone": bad}}, peer, cfg
            )
            assert r_bad["ok"] is False
            assert r_bad["status"] == 422

    def test_default_tool_dirs_includes_usr_local_bin_and_blocks_home_symlinks(
        self, tmp_path: Path
    ) -> None:
        assert "/usr/local/bin" in broker_mod.DEFAULT_TOOL_DIRS
        assert "/usr/libexec/awnix" in broker_mod.DEFAULT_TOOL_DIRS

        # Symlink inside an otherwise allowed dir pointing into /home/* must be refused.
        sys_dir = tmp_path / "usr_local_bin"
        sys_dir.mkdir()
        good_adk = _make_stub_bin(sys_dir, "adk", DEFAULT_STUB_BODY)
        assert broker_mod.resolve_tool("adk", (str(sys_dir),)) == [str(good_adk)]

        evil_link = sys_dir / "evil-adk"
        evil_link.symlink_to("/home/nonexistent-user/.local/bin/adk")
        assert broker_mod.resolve_tool("evil-adk", (str(sys_dir),)) is None
        assert (
            broker_mod.resolve_tool("adk", ("/home/alice/.local/bin", "/var/home/bob/bin")) is None
        )

    def test_inotify_watches_both_incoming_lic_and_mesh_pending_json(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _setup_scheduler_stubs(bin_dir)

        sock_path = str(tmp_path / "broker.sock")
        audit_path = str(tmp_path / "audit.jsonl")
        cfg = broker_mod.BrokerConfig(
            socket_path=sock_path,
            audit_log_path=audit_path,
            tool_dirs=(str(bin_dir),),
            allowed_uids=frozenset({os.getuid()}),
        )
        srv, t = _start_broker(cfg)
        try:
            incoming_lic = tmp_path / "lic" / "incoming.lic"
            mesh_pending = tmp_path / "mesh" / "pending.json"
            done_marker = tmp_path / "tz-auto.done"
            incoming_lic.parent.mkdir(parents=True)
            mesh_pending.parent.mkdir(parents=True)
            done_marker.write_text("UTC\n", encoding="utf-8")

            scheduler = sched_mod.HostScheduler(
                broker_mod.BrokerClient(sock_path, timeout=5.0),
                jobs=sched_mod.default_jobs(
                    incoming_lic_path=str(incoming_lic),
                    mesh_pending_path=str(mesh_pending),
                    tz_auto_done_path=str(done_marker),
                ),
                profile_file=str(tmp_path / "no-profile"),
                active_file=str(tmp_path / "scheduler.active"),
                environ={},
                tick_seconds=0.2,
                enable_dbus=False,
                enable_inotify=True,
            )
            scheduler.start()
            try:
                time.sleep(0.15)
                incoming_lic.write_text("AITHER1.payload.sig\n", encoding="utf-8")
                mesh_pending.write_text('{"stage":"pending"}\n', encoding="utf-8")

                deadline = time.monotonic() + 3.0
                seen: set[str] = set()
                while time.monotonic() < deadline:
                    if Path(audit_path).exists():
                        seen = {
                            json.loads(ln)["verb"]
                            for ln in Path(audit_path).read_text(encoding="utf-8").splitlines()
                            if ln.strip()
                        }
                        if {"license.refresh", "mesh.retry"} <= seen:
                            break
                    time.sleep(0.05)
                assert "license.refresh" in seen, f"incoming.lic missed: {seen}"
                assert "mesh.retry" in seen, f"pending.json missed: {seen}"
            finally:
                scheduler.stop()
        finally:
            srv.shutdown()
            t.join(timeout=2.0)


class TestSingleFlightAndCoalescingDeduplication:
    def test_single_flight_dedupes_concurrent_timer_wake_and_nm_triggers(
        self, tmp_path: Path
    ) -> None:
        entered = threading.Event()
        release = threading.Event()
        call_log: List[str] = []
        call_lock = threading.Lock()
        active_concurrency = {"cur": 0, "max": 0}

        class _BlockingBroker(broker_mod.BrokerClient):
            def call(
                self,
                verb: str,
                params: Optional[Dict[str, Any]] = None,
                *,
                stdin: Optional[str] = None,
            ) -> Dict[str, Any]:
                with call_lock:
                    call_log.append(verb)
                    active_concurrency["cur"] += 1
                    active_concurrency["max"] = max(
                        active_concurrency["max"], active_concurrency["cur"]
                    )
                if verb == "awpack.sync":
                    entered.set()
                    release.wait(timeout=5.0)
                with call_lock:
                    active_concurrency["cur"] -= 1
                return {"ok": True, "verb": verb, "status": 200}

        jobs = [
            sched_mod.ScheduledJob(
                name="awpack-sync",
                verb="awpack.sync",
                interval_seconds=10.0,
                outbound=True,
                dbus_triggers=("login1.resume", "nm.online"),
            )
        ]
        scheduler = sched_mod.HostScheduler(
            _BlockingBroker(),
            jobs=jobs,
            profile_file=str(tmp_path / "no-profile"),
            active_file=str(tmp_path / "scheduler.active"),
            environ={},
            coalesce_window_seconds=2.0,
            enable_dbus=False,
            enable_inotify=False,
        )

        results: List[sched_mod.JobRunResult] = []
        res_lock = threading.Lock()

        def _run_periodic() -> None:
            r = scheduler.run_due_jobs(now=1000.0)
            with res_lock:
                results.extend(r)

        def _run_wake() -> None:
            r = scheduler.on_prepare_for_sleep(False)
            with res_lock:
                results.extend(r)

        def _run_nm() -> None:
            r = scheduler.on_network_connectivity_change(True)
            with res_lock:
                results.extend(r)

        # Start first flight via periodic timer, wait until broker call is genuinely in-flight.
        t_periodic = threading.Thread(target=_run_periodic)
        t_periodic.start()
        assert entered.wait(timeout=3.0), "first broker call never entered"
        assert scheduler.status()["in_flight"] == ["awpack-sync"]

        # While first flight is running, fire concurrent wake + 2x NM flap events!
        concurrent = [
            threading.Thread(target=_run_wake),
            threading.Thread(target=_run_nm),
            threading.Thread(target=_run_nm),
        ]
        for th in concurrent:
            th.start()
        for th in concurrent:
            th.join(timeout=3.0)

        release.set()
        t_periodic.join(timeout=3.0)

        assert call_log == ["awpack.sync"], f"expected exactly 1 broker call, got {call_log}"
        assert active_concurrency["max"] == 1
        assert len(results) == 4
        assert sum(1 for r in results if r.dispatched) == 1
        assert sum(1 for r in results if r.skipped and r.reason.startswith("dedup:in-flight")) == 3
        assert scheduler.status()["in_flight"] == []
        assert scheduler.status()["deduped_total"] == 3

    def test_burst_coalescing_dedupes_sequential_boot_sleep_nm_flap_storm(
        self, tmp_path: Path
    ) -> None:
        calls: List[str] = []

        class _CountingBroker(broker_mod.BrokerClient):
            def call(
                self,
                verb: str,
                params: Optional[Dict[str, Any]] = None,
                *,
                stdin: Optional[str] = None,
            ) -> Dict[str, Any]:
                calls.append(verb)
                return {"ok": True, "verb": verb, "status": 200}

        now = [1000.0]
        done_marker = tmp_path / "tz-auto.done"
        done_marker.write_text("UTC\n", encoding="utf-8")
        scheduler = sched_mod.HostScheduler(
            _CountingBroker(),
            jobs=sched_mod.default_jobs(tz_auto_done_path=str(done_marker)),
            profile_file=str(tmp_path / "no-profile"),
            active_file=str(tmp_path / "scheduler.active"),
            environ={},
            clock=lambda: now[0],
            coalesce_window_seconds=5.0,
            enable_dbus=False,
            enable_inotify=False,
        )

        # T=1000.0: Sleep resume triggers awpack-sync + mesh-retry.
        r1 = scheduler.on_prepare_for_sleep(False)
        assert {r.job for r in r1 if r.dispatched} == {"awpack-sync", "mesh-retry"}

        # T=1000.5 & T=1001.5: Rapid NM flap storm inside 5s coalesce window.
        now[0] = 1000.5
        r2 = scheduler.on_network_connectivity_change(True)
        # enroll-reconcile was not dispatched yet -> runs once; awpack-sync & mesh-retry coalesced!
        by_job_r2 = {r.job: r for r in r2}
        assert by_job_r2["awpack-sync"].skipped is True
        assert by_job_r2["awpack-sync"].reason.startswith("dedup:coalesced")
        assert by_job_r2["mesh-retry"].skipped is True
        assert by_job_r2["mesh-retry"].reason.startswith("dedup:coalesced")
        assert by_job_r2["enroll-reconcile"].dispatched is True

        # Second NM flap at T=1001.5 -> ALL three coalesced, zero new broker calls!
        now[0] = 1001.5
        before_flap = list(calls)
        r3 = scheduler.on_network_connectivity_change(True)
        assert calls == before_flap
        assert all(r.skipped for r in r3)

        # After coalesce window expires (T=1010.0), next wake dispatches again cleanly.
        now[0] = 1010.0
        r4 = scheduler.on_prepare_for_sleep(False)
        assert {r.job for r in r4 if r.dispatched} == {"awpack-sync", "mesh-retry"}

    def test_bounded_pool_prevents_head_of_line_blocking_across_periodic_and_watch_jobs(
        self, tmp_path: Path
    ) -> None:
        slow_entered = threading.Event()
        slow_release = threading.Event()
        fast_done = threading.Event()
        watch_done = threading.Event()
        seen: List[str] = []
        seen_lock = threading.Lock()

        class _MixedSpeedBroker(broker_mod.BrokerClient):
            def call(
                self,
                verb: str,
                params: Optional[Dict[str, Any]] = None,
                *,
                stdin: Optional[str] = None,
            ) -> Dict[str, Any]:
                with seen_lock:
                    seen.append(verb)
                if verb == "awpack.sync":
                    slow_entered.set()
                    slow_release.wait(timeout=5.0)
                elif verb == "selfheal.nic_tune":
                    fast_done.set()
                elif verb == "mesh.retry":
                    watch_done.set()
                return {"ok": True, "verb": verb, "status": 200}

        pending = tmp_path / "mesh" / "pending.json"
        pending.parent.mkdir(parents=True)
        jobs = [
            sched_mod.ScheduledJob(
                name="awpack-sync",
                verb="awpack.sync",
                interval_seconds=0.05,
                outbound=True,
                dbus_triggers=("nm.online",),
            ),
            sched_mod.ScheduledJob(
                name="selfheal-nic",
                verb="selfheal.nic_tune",
                interval_seconds=0.05,
                outbound=True,
            ),
            sched_mod.ScheduledJob(
                name="mesh-retry",
                verb="mesh.retry",
                interval_seconds=600.0,
                outbound=True,
                watch_path=str(pending),
                dbus_triggers=("nm.online",),
            ),
        ]
        scheduler = sched_mod.HostScheduler(
            _MixedSpeedBroker(),
            jobs=jobs,
            profile_file=str(tmp_path / "no-profile"),
            active_file=str(tmp_path / "scheduler.active"),
            environ={},
            tick_seconds=0.05,
            coalesce_window_seconds=0.0,
            max_workers=4,
            enable_dbus=False,
            enable_inotify=True,
        )
        scheduler.start()
        try:
            # Wait for slow awpack-sync to block mid-flight.
            assert slow_entered.wait(timeout=3.0), "slow awpack-sync never entered"

            # Fast periodic selfheal-nic must NOT be head-of-line blocked by slow awpack-sync!
            assert fast_done.wait(timeout=3.0), "fast periodic selfheal-nic stalled behind slow job"

            # Watch event on pending.json must ALSO execute while awpack-sync is still blocked!
            pending.write_text('{"stage":"retry"}\n', encoding="utf-8")
            assert watch_done.wait(timeout=3.0), "watch mesh-retry stalled behind slow job"
            assert not slow_release.is_set()
        finally:
            slow_release.set()
            scheduler.stop()

    def test_mid_flight_and_coalesce_window_spool_writes_trigger_one_trailing_pass(
        self, tmp_path: Path
    ) -> None:
        first_entered = threading.Event()
        first_release = threading.Event()
        second_done = threading.Event()
        call_count = {"n": 0, "cur": 0, "max": 0}
        lock = threading.Lock()

        class _WatchBroker(broker_mod.BrokerClient):
            def call(
                self,
                verb: str,
                params: Optional[Dict[str, Any]] = None,
                *,
                stdin: Optional[str] = None,
            ) -> Dict[str, Any]:
                with lock:
                    call_count["n"] += 1
                    n = call_count["n"]
                    call_count["cur"] += 1
                    call_count["max"] = max(call_count["max"], call_count["cur"])
                if n == 1:
                    first_entered.set()
                    first_release.wait(timeout=5.0)
                elif n == 2:
                    second_done.set()
                with lock:
                    call_count["cur"] -= 1
                return {"ok": True, "verb": verb, "status": 200}

        jobs = [
            sched_mod.ScheduledJob(
                name="license-refresh",
                verb="license.refresh",
                interval_seconds=2700.0,
                outbound=True,
                watch_path=str(tmp_path / "incoming.lic"),
            )
        ]
        scheduler = sched_mod.HostScheduler(
            _WatchBroker(),
            jobs=jobs,
            profile_file=str(tmp_path / "no-profile"),
            active_file=str(tmp_path / "scheduler.active"),
            environ={},
            coalesce_window_seconds=0.15,
            enable_dbus=False,
            enable_inotify=False,
        )

        # 1) Start flight #1; mid-flight, send 3 burst writes -> collapsed into 1 trailing pass!
        t1 = threading.Thread(
            target=lambda: scheduler.trigger_job("license-refresh", reason="inotify", is_watch=True)
        )
        t1.start()
        assert first_entered.wait(timeout=3.0)

        for _ in range(3):
            r = scheduler.trigger_job("license-refresh", reason="inotify", is_watch=True)
            assert r.skipped is True
            assert r.reason.startswith("dedup:in-flight")

        first_release.set()
        assert second_done.wait(timeout=3.0), "mid-flight spool write did not trigger trailing pass"
        t1.join(timeout=3.0)
        assert call_count["n"] == 2, f"expected initial + 1 trailing pass, got {call_count['n']}"
        assert call_count["max"] == 1, "strict single-flight violated"

        # 2) Watch write inside 0.15s coalesce window schedules 1 trailing pass (never dropped).
        r_coal = scheduler.trigger_job("license-refresh", reason="inotify", is_watch=True)
        assert r_coal.skipped is True
        assert r_coal.reason.startswith("dedup:coalesced")
        # Second burst write inside same window collapses into the same single trailing timer.
        r_coal2 = scheduler.trigger_job("license-refresh", reason="inotify", is_watch=True)
        assert r_coal2.skipped is True

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and call_count["n"] < 3:
            time.sleep(0.02)
        assert call_count["n"] == 3, f"coalesced spool write was dropped (calls={call_count['n']})"
        scheduler.stop()

    def test_boot_spool_pickup_post_attach_dir_creation_and_eacces_reporting(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        dispatched: List[str] = []
        disp_lock = threading.Lock()
        lic_seen = threading.Event()
        mesh_seen = threading.Event()

        class _SpyBroker(broker_mod.BrokerClient):
            def call(
                self,
                verb: str,
                params: Optional[Dict[str, Any]] = None,
                *,
                stdin: Optional[str] = None,
            ) -> Dict[str, Any]:
                with disp_lock:
                    dispatched.append(verb)
                if verb == "license.refresh":
                    lic_seen.set()
                elif verb == "mesh.retry":
                    mesh_seen.set()
                return {"ok": True, "verb": verb, "status": 200}

        # (a) Pre-existing non-empty incoming.lic at boot must be picked up immediately.
        lic_dir = tmp_path / "boot_lic"
        lic_dir.mkdir()
        boot_lic = lic_dir / "incoming.lic"
        boot_lic.write_text("AITHER1.seed.sig\n", encoding="utf-8")

        # (b) Mesh dir does NOT exist yet at boot; created + written later (post-attach race).
        late_mesh_dir = tmp_path / "late_mesh"
        late_pending = late_mesh_dir / "pending.json"

        # (c) Unreadable directory triggers EACCES once-per-path warning & status().watch_errors.
        locked_dir = tmp_path / "locked_dir"
        locked_dir.mkdir()
        locked_file = locked_dir / "spool.dat"
        if os.geteuid() != 0:
            locked_dir.chmod(0o000)

        jobs = [
            sched_mod.ScheduledJob(
                name="license-refresh",
                verb="license.refresh",
                interval_seconds=2700.0,
                outbound=True,
                watch_path=str(boot_lic),
            ),
            sched_mod.ScheduledJob(
                name="mesh-retry",
                verb="mesh.retry",
                interval_seconds=600.0,
                outbound=True,
                watch_path=str(late_pending),
            ),
            sched_mod.ScheduledJob(
                name="locked-watch",
                verb="update.check",
                interval_seconds=21600.0,
                outbound=True,
                watch_path=str(locked_file),
            ),
        ]
        scheduler = sched_mod.HostScheduler(
            _SpyBroker(),
            jobs=jobs,
            profile_file=str(tmp_path / "no-profile"),
            active_file=str(tmp_path / "scheduler.active"),
            environ={},
            tick_seconds=0.1,
            coalesce_window_seconds=0.0,
            enable_dbus=False,
            enable_inotify=True,
        )
        try:
            with caplog.at_level(logging.WARNING, logger="adk.aitherd.scheduler"):
                scheduler.start()
                # (a) Pre-existing boot spool picked up immediately.
                assert lic_seen.wait(timeout=3.0), (
                    "pre-existing boot incoming.lic was not picked up"
                )

                # (b) Create dir and write file immediately -> post-attach check catches it!
                late_mesh_dir.mkdir()
                late_pending.write_text('{"stage":"join"}\n', encoding="utf-8")
                assert mesh_seen.wait(timeout=3.0), (
                    "late-created pending.json missed after dir attach"
                )

                # (c) Wait >2 poll ticks and confirm EACCES logged once and exposed in status().
                if os.geteuid() != 0:
                    time.sleep(0.4)
                    st = scheduler.status()
                    assert str(locked_dir) in st["watch_errors"]
                    assert "EACCES" in st["watch_errors"][str(locked_dir)]
                    eacces_warnings = [
                        r for r in caplog.records if str(locked_dir) in r.getMessage()
                    ]
                    assert len(eacces_warnings) == 1, (
                        f"expected 1 EACCES warning, got {len(eacces_warnings)}"
                    )
        finally:
            if locked_dir.exists():
                locked_dir.chmod(0o700)
            scheduler.stop()


class TestAirgapAndActiveMarkerHardening:
    def test_airgap_blocks_all_outbound_including_tz_auto_but_runs_license_evaluate(
        self, tmp_path: Path
    ) -> None:
        calls: List[str] = []

        class _RecordingBroker(broker_mod.BrokerClient):
            def call(
                self,
                verb: str,
                params: Optional[Dict[str, Any]] = None,
                *,
                stdin: Optional[str] = None,
            ) -> Dict[str, Any]:
                calls.append(verb)
                return {"ok": True, "verb": verb, "status": 200}

        now = [50000.0]
        active_file = tmp_path / "run" / "scheduler.active"
        scheduler = sched_mod.HostScheduler(
            _RecordingBroker(),
            jobs=sched_mod.default_jobs(
                incoming_lic_path=str(tmp_path / "incoming.lic"),
                mesh_pending_path=str(tmp_path / "pending.json"),
                tz_auto_done_path=str(tmp_path / "tz-auto.done"),
                feeds_incoming_dir=str(tmp_path / "feeds-in"),
            ),
            profile_file=str(tmp_path / "no-profile"),
            active_file=str(active_file),
            environ={"AWNIX_PROFILE": "airgap"},
            clock=lambda: now[0],
            enable_dbus=False,
            enable_inotify=False,
        )
        assert scheduler.airgap is True

        # Start under systemd UMask=0077 and verify scheduler.active is still 0644.
        old_umask = os.umask(0o077)
        try:
            scheduler.start()
            assert active_file.is_file()
            assert stat.S_IMODE(os.stat(active_file).st_mode) == 0o644
            assert stat.S_IMODE(os.stat(active_file.parent).st_mode) == 0o755
            marker = json.loads(active_file.read_text(encoding="utf-8"))
            assert marker["airgap"] is True
            assert marker["outbound_enabled"] is False
            assert marker["jobs_enabled"] == ["license-evaluate", "feeds-import-staged"]
        finally:
            os.umask(old_umask)

        try:
            # Advance clock past 24h -> ONLY offline-safe license.evaluate runs.
            now[0] += 90000.0
            due = scheduler.run_due_jobs()
            assert [r.verb for r in due] == ["license.evaluate"]

            # Wake, NM online, and explicit tz-auto trigger are ALL blocked.
            calls.clear()
            for r in scheduler.on_prepare_for_sleep(False):
                assert r.skipped and not r.dispatched and "airgap" in r.reason
            for r in scheduler.on_network_connectivity_change(True):
                assert r.skipped and not r.dispatched and "airgap" in r.reason
            tz_res = scheduler.trigger_job("tz-auto", force=True)
            assert tz_res.skipped and not tz_res.dispatched and "airgap" in tz_res.reason
            assert calls == []
        finally:
            scheduler.stop()

        assert not active_file.exists()
