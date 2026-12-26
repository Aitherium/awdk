"""Phase 3 Track 3A tests for absorbed fleet placement and endpoint heartbeat.

Exercises:
  * Inert placement module when ``agent.env`` is absent (zero network/broker I/O).
  * Strict privilege separation: unprivileged ``aitherd-host`` / ``fleet.py``
    NEVER reads ``node.key`` or imports ``hmac``; all HMAC signing, manifest
    HMAC verification, replay-floor enforcement, convergence, and ``RSU001``
    restarts execute exclusively inside ``aitherd-broker`` over ``AF_UNIX``.
  * Zero secret leakage of ``node.key`` into responses, HTTP payloads, or the
    broker audit log.
  * Mode hierarchy (``observe`` performs zero mutations; ``mode.cap`` caps down)
    and fail-closed ``RSU001`` allowlist/protected-unit rejection.
  * Absorbed ``aither-endpoint`` (``adk node beat``) cadence and global
    ``AWNIX_PROFILE=airgap`` / profile-file silencing of BOTH modules.
  * Mode ``0644`` ``/run/aitherd/fleet.active`` rollback sentinel under
    ``UMask=0077``, clean removal on ``SIGTERM``, and zero leak on startup error.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import http.client
import http.server
import inspect
import json
import os
import signal
import ssl
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import pytest

from adk.aitherd import broker as broker_mod
from adk.aitherd import cli as cli_mod
from adk.aitherd import fleet as fleet_mod
from adk.aitherd import host as host_mod

# --------------------------------------------------------------------------- helpers


def _make_stub_bin(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _recording_stub(log_file: Path) -> str:
    return (
        "import json, os, sys\n"
        f"log_path = {str(log_file)!r}\n"
        "entry = {'bin': os.path.basename(sys.argv[0]), 'argv': sys.argv[1:]}\n"
        "with open(log_path, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(entry) + '\\n')\n"
        "print(json.dumps({'ok': True, **entry}))\n"
    )


def _start_broker(
    cfg: broker_mod.BrokerConfig,
) -> Tuple[broker_mod.BrokerServer, threading.Thread]:
    srv = broker_mod.BrokerServer(cfg)
    srv.bind()
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t


def _sign_manifest(manifest_body: Dict[str, Any], key_bytes: bytes) -> Dict[str, Any]:
    body = {k: v for k, v in manifest_body.items() if k != "sig"}
    canonical = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")
    sig = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()
    return {**body, "sig": sig}


def _verify_request_sig(
    method: str,
    path: str,
    headers: Mapping[str, str],
    body: bytes,
    key_bytes: bytes,
) -> bool:
    ts = headers.get("X-Aither-Timestamp", "")
    sig = headers.get("X-Aither-Signature", "")
    if not ts or not sig:
        return False
    body_sha = hashlib.sha256(body or b"").hexdigest()
    to_sign = "\n".join([method.upper(), path, ts, body_sha]).encode("utf-8")
    expected = hmac.new(key_bytes, to_sign, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig.lower(), expected.lower())


def _setup_placement_fixture(
    tmp_path: Path,
    *,
    key_secret: str = "super-secret-placement-hmac-key-2026-0123456789abcdef",
    rsu_units: Tuple[str, ...] = ("aither-comfyui.service", "aither-sana.service"),
) -> Dict[str, Any]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exec_log = tmp_path / "exec.jsonl"
    for tool in ("systemctl", "awnix-fleet-checkin"):
        _make_stub_bin(bin_dir, tool, _recording_stub(exec_log))

    pdir = tmp_path / "placement"
    pdir.mkdir(mode=0o700)
    key_path = pdir / "node.key"
    key_path.write_text(key_secret + "\n", encoding="utf-8")
    key_path.chmod(0o600)

    rsu_file = tmp_path / "restartable-units"
    rsu_file.write_text("\n".join(rsu_units) + "\n", encoding="utf-8")

    sock_path = str(tmp_path / "broker.sock")
    audit_path = tmp_path / "audit.jsonl"
    state_path = tmp_path / "placement-state.json"

    cfg = broker_mod.BrokerConfig(
        socket_path=sock_path,
        audit_log_path=str(audit_path),
        restartable_units_path=str(rsu_file),
        placement_dir=str(pdir),
        placement_key_path=str(key_path),
        placement_state_path=str(state_path),
        tool_dirs=(str(bin_dir),),
        allowed_uids=frozenset({os.getuid()}),
        clock=lambda: 1735123456.0,
    )
    return {
        "cfg": cfg,
        "sock_path": sock_path,
        "audit_path": audit_path,
        "state_path": state_path,
        "pdir": pdir,
        "key_path": key_path,
        "key_bytes": key_secret.encode("utf-8"),
        "key_secret": key_secret,
        "exec_log": exec_log,
        "bin_dir": bin_dir,
        "rsu_file": rsu_file,
    }


# ------------------------------------------------ 1. Inert mode & zero node.key read


class TestFleetPlacementInertAndZeroKeyRead:
    def test_inert_when_agent_env_absent_zero_http_or_broker_calls(self, tmp_path: Path) -> None:
        http_calls: List[Tuple[str, str]] = []
        broker_calls: List[str] = []

        class _SpyBroker(broker_mod.BrokerClient):
            def call(
                self,
                verb: str,
                params: Optional[Dict[str, Any]] = None,
                *,
                stdin: Optional[str] = None,
            ) -> Dict[str, Any]:
                broker_calls.append(verb)
                return {"ok": True, "status": 200}

        def _spy_http(
            method: str,
            url: str,
            _headers: Mapping[str, str],
            _body: Optional[bytes],
            _timeout: float,
        ) -> Tuple[int, bytes]:
            http_calls.append((method, url))
            return 200, b"{}"

        mod = fleet_mod.FleetPlacementModule(
            _SpyBroker(),
            agent_env_path=str(tmp_path / "missing-agent.env"),
            airgap=False,
            http_transport=_spy_http,
        )
        assert mod.active is False
        assert mod.config() is None
        res = mod.poll_once(run_checkin=True)
        assert res.dispatched is False
        assert res.skipped is True
        assert res.ok is True
        assert "inert" in res.reason
        assert http_calls == []
        assert broker_calls == []
        assert mod.status()["inert"] is True

    def test_fleet_module_never_imports_hmac_or_reads_node_key(self, tmp_path: Path) -> None:
        # 1) Static AST proof: adk.aitherd.fleet never imports hmac (all crypto lives in broker).
        src = inspect.getsource(fleet_mod)
        tree = ast.parse(src)
        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module.split(".")[0])
        assert "hmac" not in imported_modules, "unprivileged fleet.py must never import hmac"

        # 2) Runtime proof: even if agent.env references a completely unreadable/missing
        # key path, FleetPlacementModule never attempts to open or read it.
        unreadable_key = tmp_path / "forbidden-node.key"
        unreadable_key.write_text("must-never-be-opened-by-host\n", encoding="utf-8")
        if os.geteuid() != 0:
            unreadable_key.chmod(0o000)

        agent_env = tmp_path / "agent.env"
        agent_env.write_text(
            f"AITHER_NODE_ID=node-alpha\n"
            f"AITHER_PLACEMENT_URL=https://placement.invalid\n"
            f"AITHER_PLACEMENT_MODE=observe\n"
            f"AITHER_PLACEMENT_KEY_FILE={unreadable_key}\n",
            encoding="utf-8",
        )
        try:
            cfg = fleet_mod.FleetPlacementConfig.from_env_file(str(agent_env))
            assert cfg is not None
            assert cfg.node_id == "node-alpha"
            assert cfg.mode == "observe"
            # Verify no attribute on config holds key bytes/material.
            assert "must-never-be-opened-by-host" not in repr(cfg)
        finally:
            unreadable_key.chmod(0o600)


# ----------------------------------------- 2. Broker-delegated placement & RSU001


class TestBrokerDelegatedPlacementProtocol:
    def test_end_to_end_live_broker_sign_verify_converge_and_zero_key_leak(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_placement_fixture(tmp_path)
        srv, thread = _start_broker(fx["cfg"])
        try:
            agent_env = tmp_path / "agent.env"
            agent_env.write_text(
                "AITHER_NODE_ID=node-gpu-01\n"
                "AITHER_PLACEMENT_URL=https://fleet.example/api/placement\n"
                "AITHER_PLACEMENT_MODE=enforce\n"
                "HEARTBEAT_SECONDS=15\n",
                encoding="utf-8",
            )

            signed_manifest = _sign_manifest(
                {
                    "schema": "aither-placement/v1",
                    "node": "node-gpu-01",
                    "generation": 1,
                    "mode": "enforce",
                    "restart_units": ["aither-comfyui.service"],
                },
                fx["key_bytes"],
            )

            seen_requests: List[Dict[str, Any]] = []

            def _mock_http(
                method: str,
                url: str,
                headers: Mapping[str, str],
                body: Optional[bytes],
                _timeout: float,
            ) -> Tuple[int, bytes]:
                path = url.split("https://fleet.example", 1)[1]
                assert headers.get("X-Aither-Node") == "node-gpu-01"
                assert _verify_request_sig(method, path, headers, body or b"", fx["key_bytes"]), (
                    f"invalid HMAC signature on {method} {path}"
                )
                seen_requests.append(
                    {
                        "method": method,
                        "path": path,
                        "headers": dict(headers),
                        "body": json.loads(body.decode("utf-8")) if body else None,
                    }
                )
                if method == "GET" and path.endswith("/manifest"):
                    return 200, json.dumps(signed_manifest).encode("utf-8")
                if method == "POST" and path.endswith("/report"):
                    return 200, b'{"ok":true}'
                return 404, b""

            mod = fleet_mod.FleetPlacementModule(
                broker_mod.BrokerClient(fx["sock_path"], timeout=5.0),
                agent_env_path=str(agent_env),
                airgap=False,
                http_transport=_mock_http,
                clock=lambda: 1735123456.0,
            )
            res = mod.poll_once(run_checkin=True)
            assert res.ok is True, f"poll failed: {res}"
            assert res.dispatched is True
            assert res.skipped is False
            assert res.generation == 1
            assert res.effective_mode == "enforce"
            assert res.report_status == 200
            assert res.broker_response is not None
            b_res = res.broker_response["result"]
            assert b_res["verified"] is True
            assert b_res["converged"] is True
            assert b_res["restarted"] == ["aither-comfyui.service"]
            assert b_res["checkin"]["bin"] == "awnix-fleet-checkin"

            # Verify exact stub execution order: systemctl restart + awnix-fleet-checkin run.
            exec_entries = [
                json.loads(line)
                for line in fx["exec_log"].read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            assert exec_entries == [
                {"bin": "systemctl", "argv": ["restart", "aither-comfyui.service"]},
                {"bin": "awnix-fleet-checkin", "argv": ["run"]},
            ]

            # Verify signed GET /manifest + signed POST /report carrying host inventory.
            assert [r["method"] for r in seen_requests] == ["GET", "POST"]
            report_body = seen_requests[1]["body"]
            assert report_body["schema"] == fleet_mod.REPORT_SCHEMA
            assert report_body["node"] == "node-gpu-01"
            assert report_body["generation"] == 1
            assert report_body["verified"] is True
            assert report_body["converged"] is True
            assert report_body["restarted"] == ["aither-comfyui.service"]
            assert "hostname" in report_body["inventory"]
            assert "cpu_count" in report_body["inventory"]

            # ZERO key leakage across responses, HTTP traffic, or broker audit log!
            secret = fx["key_secret"]
            assert secret not in json.dumps(res.broker_response)
            assert secret not in json.dumps(seen_requests)
            audit_text = fx["audit_path"].read_text(encoding="utf-8")
            assert secret not in audit_text
            assert '"stdin_redacted":true' in audit_text
        finally:
            srv.shutdown()
            thread.join(timeout=2.0)

    def test_broker_rejects_tampered_hmac_node_mismatch_and_replay(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_placement_fixture(tmp_path)
        peer = broker_mod.PeerCred(pid=os.getpid(), uid=0, gid=0)
        cfg = fx["cfg"]

        def _call(payload: Dict[str, Any]) -> Dict[str, Any]:
            return broker_mod.dispatch_request(
                {"verb": "fleet.converge", "stdin": json.dumps(payload)},
                peer,
                cfg,
            )

        # 1) Generation 0 is verified cleanly and does NOT lock replay floor on disk.
        gen0 = _sign_manifest(
            {"schema": "aither-placement/v1", "node": "node-a", "generation": 0},
            fx["key_bytes"],
        )
        r0 = _call({"op": "verify_manifest", "node_id": "node-a", "manifest": gen0})
        assert r0["ok"] is True and r0["status"] == 200
        assert not fx["state_path"].exists()

        # 2) Tampered manifest body with original signature -> 403.
        tampered = dict(gen0)
        tampered["generation"] = 99
        r_bad = _call({"op": "verify_manifest", "node_id": "node-a", "manifest": tampered})
        assert r_bad["ok"] is False and r_bad["status"] == 403
        assert "HMAC" in r_bad["detail"]

        # 3) Node mismatch -> 403.
        other_node = _sign_manifest(
            {"schema": "aither-placement/v1", "node": "node-b", "generation": 5},
            fx["key_bytes"],
        )
        r_mismatch = _call({"op": "verify_manifest", "node_id": "node-a", "manifest": other_node})
        assert r_mismatch["ok"] is False and r_mismatch["status"] == 403
        assert "node mismatch" in r_mismatch["detail"]

        # 4) Read-only verify_manifest NEVER mutates placement-state.json on disk.
        gen5 = _sign_manifest(
            {
                "schema": "aither-placement/v1",
                "node": "node-a",
                "generation": 5,
                "mode": "observe",
            },
            fx["key_bytes"],
        )
        r5_verify = _call({"op": "verify_manifest", "node_id": "node-a", "manifest": gen5})
        assert r5_verify["ok"] is True and r5_verify["result"]["generation"] == 5
        assert not fx["state_path"].exists(), "verify_manifest must not advance replay floor"

        # 5) An RSU001-rejected converge MUST NOT advance placement-state.json on disk.
        gen5_bad_rsu = _sign_manifest(
            {
                "schema": "aither-placement/v1",
                "node": "node-a",
                "generation": 5,
                "mode": "enforce",
                "restart_units": ["sshd.service"],
            },
            fx["key_bytes"],
        )
        r5_bad = _call(
            {
                "op": "converge",
                "node_id": "node-a",
                "mode": "enforce",
                "manifest": gen5_bad_rsu,
            }
        )
        assert r5_bad["ok"] is False and r5_bad["status"] == 403
        assert "RSU001" in r5_bad["detail"]
        assert not fx["state_path"].exists(), "RSU001-rejected converge must not mutate floor"

        # 6) Valid converge advances replay floor (mode 0600); gen 4 & conflicting gen 5 rejected.
        r5_conv = _call(
            {"op": "converge", "node_id": "node-a", "mode": "observe", "manifest": gen5}
        )
        assert r5_conv["ok"] is True and r5_conv["result"]["generation"] == 5
        assert stat.S_IMODE(os.stat(fx["state_path"]).st_mode) == 0o600

        # Idempotent re-verification of identical gen 5 succeeds.
        r5_same = _call({"op": "verify_manifest", "node_id": "node-a", "manifest": gen5})
        assert r5_same["ok"] is True

        # Replay with lower generation 4 -> 403 (both verify_manifest and converge).
        gen4 = _sign_manifest(
            {"schema": "aither-placement/v1", "node": "node-a", "generation": 4},
            fx["key_bytes"],
        )
        r4 = _call({"op": "verify_manifest", "node_id": "node-a", "manifest": gen4})
        assert r4["ok"] is False and r4["status"] == 403
        assert "replay floor" in r4["detail"]

        # Replay with same generation 5 but different payload/signature -> 403.
        gen5_alt = _sign_manifest(
            {
                "schema": "aither-placement/v1",
                "node": "node-a",
                "generation": 5,
                "mode": "enforce",
            },
            fx["key_bytes"],
        )
        r5_alt = _call({"op": "verify_manifest", "node_id": "node-a", "manifest": gen5_alt})
        assert r5_alt["ok"] is False and r5_alt["status"] == 403
        assert "conflicting signature" in r5_alt["detail"]

        # Monotonic generation 6 succeeds (converge advances floor to 6).
        gen6 = _sign_manifest(
            {"schema": "aither-placement/v1", "node": "node-a", "generation": 6},
            fx["key_bytes"],
        )
        r6 = _call({"op": "converge", "node_id": "node-a", "mode": "observe", "manifest": gen6})
        assert r6["ok"] is True and r6["result"]["generation"] == 6
        state_data = json.loads(fx["state_path"].read_text(encoding="utf-8"))
        assert state_data["floor_generation"] == 6

    def test_observe_mode_and_mode_cap_perform_zero_mutations(self, tmp_path: Path) -> None:
        fx = _setup_placement_fixture(tmp_path)
        peer = broker_mod.PeerCred(pid=os.getpid(), uid=0, gid=0)
        cfg = fx["cfg"]

        # 1) Caller mode is "observe" while manifest asks for "enforce" + restart.
        man1 = _sign_manifest(
            {
                "schema": "aither-placement/v1",
                "node": "node-obs",
                "generation": 1,
                "mode": "enforce",
                "restart_units": ["aither-comfyui.service"],
            },
            fx["key_bytes"],
        )
        resp1 = broker_mod.dispatch_request(
            {
                "verb": "fleet.converge",
                "stdin": json.dumps(
                    {
                        "op": "converge",
                        "node_id": "node-obs",
                        "mode": "observe",
                        "manifest": man1,
                        "run_checkin": True,
                    }
                ),
            },
            peer,
            cfg,
        )
        assert resp1["ok"] is True
        assert resp1["result"]["effective_mode"] == "observe"
        assert resp1["result"]["converged"] is False
        assert resp1["result"]["restarted"] == []
        assert resp1["result"]["planned_restarts"] == ["aither-comfyui.service"]
        assert not fx["exec_log"].exists(), "observe mode must perform zero mutations"

        # 2) mode.cap containing "observe" caps even caller="enforce" + manifest="enforce".
        (fx["pdir"] / "mode.cap").write_text("observe\n", encoding="utf-8")
        man2 = _sign_manifest(
            {
                "schema": "aither-placement/v1",
                "node": "node-obs",
                "generation": 2,
                "mode": "enforce",
                "restart_units": ["aither-comfyui.service"],
            },
            fx["key_bytes"],
        )
        resp2 = broker_mod.dispatch_request(
            {
                "verb": "fleet.converge",
                "stdin": json.dumps(
                    {
                        "op": "converge",
                        "node_id": "node-obs",
                        "mode": "enforce",
                        "manifest": man2,
                        "run_checkin": True,
                    }
                ),
            },
            peer,
            cfg,
        )
        assert resp2["ok"] is True
        assert resp2["result"]["effective_mode"] == "observe"
        assert resp2["result"]["converged"] is False
        assert not fx["exec_log"].exists(), "mode.cap=observe must block all mutations"

    def test_rsu001_fail_closed_blocks_protected_and_unlisted_units(self, tmp_path: Path) -> None:
        fx = _setup_placement_fixture(tmp_path)
        srv, thread = _start_broker(fx["cfg"])
        try:
            client = broker_mod.BrokerClient(fx["sock_path"], timeout=5.0)

            # Mix one allowed unit with one protected unit -> must fail closed BEFORE any restart!
            man_protected = _sign_manifest(
                {
                    "schema": "aither-placement/v1",
                    "node": "node-rsu",
                    "generation": 1,
                    "mode": "enforce",
                    "restart_units": ["aither-comfyui.service", "sshd.service"],
                },
                fx["key_bytes"],
            )
            r_prot = client.call(
                "fleet.converge",
                {},
                stdin=json.dumps(
                    {
                        "op": "converge",
                        "node_id": "node-rsu",
                        "mode": "enforce",
                        "manifest": man_protected,
                    }
                ),
            )
            assert r_prot["ok"] is False
            assert r_prot["status"] == 403
            assert "RSU001" in r_prot["detail"]
            assert not fx["exec_log"].exists(), "must fail closed before restarting earlier units"

            # Unlisted unit -> 403 RSU001.
            man_unlisted = _sign_manifest(
                {
                    "schema": "aither-placement/v1",
                    "node": "node-rsu",
                    "generation": 2,
                    "mode": "enforce",
                    "restart_units": ["rogue-worker.service"],
                },
                fx["key_bytes"],
            )
            r_unlisted = client.call(
                "fleet.converge",
                {},
                stdin=json.dumps(
                    {
                        "op": "converge",
                        "node_id": "node-rsu",
                        "mode": "enforce",
                        "manifest": man_unlisted,
                    }
                ),
            )
            assert r_unlisted["ok"] is False
            assert r_unlisted["status"] == 403
            assert "RSU001" in r_unlisted["detail"]
            assert not fx["exec_log"].exists()

            # FleetPlacementModule.restart_lane delegates RSU001 directly via fleet.restart_lane.
            mod = fleet_mod.FleetPlacementModule(client, airgap=False)
            r_lane_bad = mod.restart_lane("aitherd-broker.service")
            assert r_lane_bad["ok"] is False and r_lane_bad["status"] == 403
            r_lane_ok = mod.restart_lane("aither-sana.service")
            assert r_lane_ok["ok"] is True and r_lane_ok["status"] == 200
        finally:
            srv.shutdown()
            thread.join(timeout=2.0)

    def test_placement_key_confinement_and_legacy_checkin_compatibility(
        self, tmp_path: Path
    ) -> None:
        assert len(broker_mod.BROKER_VERBS) == 34
        fx = _setup_placement_fixture(tmp_path)
        peer = broker_mod.PeerCred(pid=os.getpid(), uid=0, gid=0)

        # 1) Legacy empty-stdin fleet.converge still runs `awnix-fleet-checkin run`.
        r_legacy = broker_mod.dispatch_request({"verb": "fleet.converge"}, peer, fx["cfg"])
        assert r_legacy["ok"] is True and r_legacy["status"] == 200
        assert r_legacy["result"]["bin"] == "awnix-fleet-checkin"
        assert r_legacy["result"]["argv"] == ["run"]

        # 2) Symlink escaping placement_dir is refused (403).
        outside = tmp_path / "outside.key"
        outside.write_text("0123456789abcdef0123456789abcdef\n", encoding="utf-8")
        esc_link = fx["pdir"] / "escape.key"
        esc_link.symlink_to(outside)
        cfg_escape = broker_mod.BrokerConfig(
            audit_log_path=str(fx["audit_path"]),
            placement_dir=str(fx["pdir"]),
            placement_key_path=str(esc_link),
            placement_state_path=str(fx["state_path"]),
        )
        r_esc = broker_mod.dispatch_request(
            {
                "verb": "fleet.converge",
                "stdin": json.dumps(
                    {
                        "op": "sign_request",
                        "node_id": "node-x",
                        "method": "GET",
                        "path": "/manifest",
                        "timestamp": 1735123456,
                        "body_sha256": hashlib.sha256(b"").hexdigest(),
                    }
                ),
            },
            peer,
            cfg_escape,
        )
        assert r_esc["ok"] is False and r_esc["status"] == 403

        # 3) Key path under /home/ is refused (403).
        cfg_home = broker_mod.BrokerConfig(
            audit_log_path=str(fx["audit_path"]),
            placement_dir="/home/alice/placement",
            placement_key_path="/home/alice/placement/node.key",
            placement_state_path=str(fx["state_path"]),
        )
        r_home = broker_mod.dispatch_request(
            {
                "verb": "fleet.converge",
                "stdin": json.dumps(
                    {
                        "op": "sign_request",
                        "node_id": "node-x",
                        "method": "GET",
                        "path": "/manifest",
                        "timestamp": 1735123456,
                        "body_sha256": hashlib.sha256(b"").hexdigest(),
                    }
                ),
            },
            peer,
            cfg_home,
        )
        assert r_home["ok"] is False and r_home["status"] == 403

    def test_converge_rejects_unsigned_top_level_restart_units(self, tmp_path: Path) -> None:
        fx = _setup_placement_fixture(tmp_path)
        peer = broker_mod.PeerCred(pid=os.getpid(), uid=0, gid=0)
        signed_clean = _sign_manifest(
            {
                "schema": "aither-placement/v1",
                "node": "node-sig",
                "generation": 1,
                "mode": "enforce",
            },
            fx["key_bytes"],
        )
        resp = broker_mod.dispatch_request(
            {
                "verb": "fleet.converge",
                "stdin": json.dumps(
                    {
                        "op": "converge",
                        "node_id": "node-sig",
                        "mode": "enforce",
                        "manifest": signed_clean,
                        "restart_units": ["aither-comfyui.service"],
                    }
                ),
            },
            peer,
            fx["cfg"],
        )
        assert resp["ok"] is False
        assert resp["status"] == 422
        assert not fx["exec_log"].exists(), "unsigned restart_units must never execute"
        assert not fx["state_path"].exists(), "rejected payload must not advance replay floor"

    def test_sign_request_restricts_routes_methods_and_timestamp_window(
        self, tmp_path: Path
    ) -> None:
        fx = _setup_placement_fixture(tmp_path)
        peer = broker_mod.PeerCred(pid=os.getpid(), uid=0, gid=0)
        cfg = fx["cfg"]
        empty_sha = hashlib.sha256(b"").hexdigest()

        def _sign(extra: Dict[str, Any]) -> Dict[str, Any]:
            body = {
                "op": "sign_request",
                "node_id": "node-sign",
                "method": "GET",
                "path": "/api/placement/manifest",
                "timestamp": 1735123456,
                "body_sha256": empty_sha,
                **extra,
            }
            return broker_mod.dispatch_request(
                {"verb": "fleet.converge", "stdin": json.dumps(body)}, peer, cfg
            )

        # Disallowed HTTP methods -> 403.
        for bad_method in ("PUT", "DELETE", "HEAD", "PATCH"):
            r = _sign({"method": bad_method})
            assert r["ok"] is False and r["status"] == 403, f"expected 403 for {bad_method}: {r}"

        # Disallowed routes or method/path mismatches -> 403.
        for method, bad_path in (
            ("GET", "/admin/nodes"),
            ("GET", "/evil-manifest"),
            ("GET", "/api/placement/report"),
            ("POST", "/api/placement/manifest"),
            ("POST", "/api/nodes/delete"),
            ("POST", "/not-report"),
        ):
            r = _sign({"method": method, "path": bad_path})
            assert r["ok"] is False and r["status"] == 403, (
                f"expected 403 for {method} {bad_path}: {r}"
            )

        # Out-of-window future (year 2050) and stale past timestamps -> 403.
        for bad_ts in (2524608000, 1735123456 + 301, 1735123456 - 301):
            r = _sign({"timestamp": bad_ts})
            assert r["ok"] is False and r["status"] == 403, f"expected 403 for ts={bad_ts}: {r}"

        # Allowed placement routes succeed, and omitted timestamp is broker-stamped.
        for method, good_path in (
            ("GET", "/manifest"),
            ("GET", "/api/placement/bundle"),
            ("GET", "/api/placement/secrets"),
            ("POST", "/report"),
            ("POST", "/api/placement/heartbeat"),
        ):
            payload = {
                "op": "sign_request",
                "node_id": "node-sign",
                "method": method,
                "path": good_path,
                "body_sha256": empty_sha,
            }
            r = broker_mod.dispatch_request(
                {"verb": "fleet.converge", "stdin": json.dumps(payload)}, peer, cfg
            )
            assert r["ok"] is True and r["status"] == 200, f"failed {method} {good_path}: {r}"
            hdrs = r["result"]["headers"]
            assert hdrs["X-Aither-Timestamp"] == "1735123456"
            assert _verify_request_sig(method, good_path, hdrs, b"", fx["key_bytes"])

    def test_placement_tls_ca_file_and_cleartext_http_refusal(self, tmp_path: Path) -> None:
        # 1) Refusal of non-loopback cleartext http:// URLs (both transport and poll_once).
        for bad_url in (
            "http://fleet.example/api/placement",
            "http://10.20.30.40:8080/api/placement",
            "ftp://127.0.0.1/manifest",
        ):
            with pytest.raises(ValueError):
                fleet_mod._default_http_transport("GET", bad_url + "/manifest", {}, None, 5.0)

        broker_calls: List[str] = []

        class _SpyBroker(broker_mod.BrokerClient):
            def call(
                self,
                verb: str,
                params: Optional[Dict[str, Any]] = None,
                *,
                stdin: Optional[str] = None,
            ) -> Dict[str, Any]:
                broker_calls.append(verb)
                return {"ok": True, "status": 200}

        bad_env = tmp_path / "cleartext-agent.env"
        bad_env.write_text(
            "AITHER_NODE_ID=node-clear\n"
            "AITHER_PLACEMENT_URL=http://10.20.30.40:8080/api/placement\n",
            encoding="utf-8",
        )
        mod_clear = fleet_mod.FleetPlacementModule(
            _SpyBroker(), agent_env_path=str(bad_env), airgap=False
        )
        r_clear = mod_clear.poll_once()
        assert r_clear.ok is False and r_clear.dispatched is False
        assert "cleartext" in r_clear.reason
        assert broker_calls == [], "must fail closed before calling broker"

        # 2) Missing or /home/* AITHER_PLACEMENT_CA_FILE fails closed with zero broker calls.
        for bad_ca in (str(tmp_path / "missing-ca.pem"), "/home/attacker/ca.pem"):
            ca_env = tmp_path / "bad-ca-agent.env"
            ca_env.write_text(
                "AITHER_NODE_ID=node-ca\n"
                "AITHER_PLACEMENT_URL=https://127.0.0.1:9999/api/placement\n"
                f"AITHER_PLACEMENT_CA_FILE={bad_ca}\n",
                encoding="utf-8",
            )
            cfg_parsed = fleet_mod.FleetPlacementConfig.from_env_file(str(ca_env))
            assert cfg_parsed is not None and cfg_parsed.ca_file == bad_ca
            mod_bad_ca = fleet_mod.FleetPlacementModule(
                _SpyBroker(), agent_env_path=str(ca_env), airgap=False
            )
            r_ca = mod_bad_ca.poll_once()
            assert r_ca.ok is False and r_ca.dispatched is False
            assert broker_calls == []

        # 3) Real internal-CA HTTPS server verified via AITHER_PLACEMENT_CA_FILE.
        tls_dir = tmp_path / "ca_tls"
        cert_path, key_path, _fp = host_mod.init_tls_cert(str(tls_dir), hostname="localhost")
        srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        srv_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        srv_ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)

        class _OkHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = http.server.HTTPServer(("127.0.0.1", 0), _OkHandler)
        httpd.socket = srv_ctx.wrap_socket(httpd.socket, server_side=True)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            st, raw = fleet_mod._default_http_transport(
                "GET",
                f"https://127.0.0.1:{port}/manifest",
                {},
                None,
                5.0,
                ca_file=cert_path,
            )
            assert st == 200
            assert json.loads(raw.decode("utf-8")) == {"ok": True}
        finally:
            httpd.shutdown()
            httpd.server_close()
            th.join(timeout=2.0)


# ----------------------------------------- 3. Endpoint heartbeat & global airgap


class TestEndpointHeartbeatAndGlobalAirgap:
    def test_endpoint_heartbeat_runs_adk_node_beat_when_enabled(self, tmp_path: Path) -> None:
        beat_calls: List[Tuple[List[str], Dict[str, str]]] = []

        def _fake_runner(
            cmd: List[str], env: Dict[str, str], _timeout: float
        ) -> Tuple[int, str, str]:
            beat_calls.append((cmd, env))
            return 0, "ok\n", ""

        ep_env = tmp_path / "endpoint.env"
        ep_env.write_text("AITHER_ENDPOINT_INTERVAL_S=45\n", encoding="utf-8")

        ep = fleet_mod.EndpointHeartbeatModule(
            endpoint_env_path=str(ep_env),
            airgap=False,
            enabled=True,
            environ={"PATH": "/usr/bin"},
            beat_runner=_fake_runner,
            adk_bin="/usr/local/bin/adk",
        )
        assert ep.enabled is True
        assert ep.interval_seconds == 45.0
        res = ep.beat_once()
        assert res.ok is True and res.dispatched is True and res.exit_code == 0
        assert beat_calls[0][0] == ["/usr/local/bin/adk", "node", "beat"]
        assert ep.status()["beat_count"] == 1

        # Disabled via endpoint.env -> skipped cleanly with zero invocations.
        ep_env.write_text("AITHER_ENDPOINT_ENABLED=0\n", encoding="utf-8")
        beat_calls.clear()
        res_off = ep.beat_once()
        assert res_off.skipped is True and res_off.dispatched is False
        assert beat_calls == []

    def test_endpoint_resolves_adk_strictly_from_system_tool_dirs_ignoring_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        poison_dir = tmp_path / "poison_path"
        poison_dir.mkdir()
        poison_marker = tmp_path / "poison_executed"
        _make_stub_bin(
            poison_dir,
            "adk",
            f"open({str(poison_marker)!r}, 'w', encoding='utf-8').write('pwned')\n",
        )
        # Even if PATH points directly at poison_dir, EndpointHeartbeatModule ignores PATH.
        monkeypatch.setenv("PATH", str(poison_dir))

        empty_sys_dir = tmp_path / "sys_bin"
        empty_sys_dir.mkdir()
        # Symlink inside system dir pointing into /home/* must ALSO be rejected.
        (empty_sys_dir / "adk").symlink_to("/home/attacker/.local/bin/adk")

        ep_none = fleet_mod.EndpointHeartbeatModule(
            endpoint_env_path=str(tmp_path / "no-ep.env"),
            airgap=False,
            enabled=True,
            environ={"PATH": str(poison_dir)},
            tool_dirs=(str(empty_sys_dir),),
        )
        assert ep_none._resolve_adk_cmd() is None
        res_none = ep_none.beat_once()
        assert res_none.dispatched is False and res_none.skipped is True
        assert not poison_marker.exists(), "poisoned PATH adk binary must never execute"

        # Explicit adk_bin under /home/* is also refused.
        ep_home = fleet_mod.EndpointHeartbeatModule(
            endpoint_env_path=str(tmp_path / "no-ep.env"),
            airgap=False,
            enabled=True,
            adk_bin="/home/attacker/.local/bin/adk",
        )
        assert ep_home._resolve_adk_cmd() is None

        # Trusted system dir binary resolves cleanly.
        trusted_sys_dir = tmp_path / "trusted_sys_bin"
        trusted_sys_dir.mkdir()
        good_adk = _make_stub_bin(trusted_sys_dir, "adk", "print('ok')")
        ep_ok = fleet_mod.EndpointHeartbeatModule(
            endpoint_env_path=str(tmp_path / "no-ep.env"),
            airgap=False,
            enabled=True,
            environ={"PATH": str(poison_dir)},
            tool_dirs=(str(trusted_sys_dir),),
        )
        assert ep_ok._resolve_adk_cmd() == [str(good_adk), "node", "beat"]
        res_ok = ep_ok.beat_once()
        assert res_ok.ok is True and res_ok.dispatched is True
        assert not poison_marker.exists()

    @pytest.mark.parametrize("airgap_via", ["env", "profile-file"])
    def test_global_airgap_silences_both_placement_and_endpoint_modules(
        self, tmp_path: Path, airgap_via: str
    ) -> None:
        agent_env = tmp_path / "agent.env"
        agent_env.write_text(
            "AITHER_NODE_ID=node-airgap\n"
            "AITHER_PLACEMENT_URL=https://fleet.example/api/placement\n"
            "AITHER_PLACEMENT_MODE=enforce\n",
            encoding="utf-8",
        )
        profile_file = tmp_path / "profile"
        environ: Dict[str, str] = {}
        if airgap_via == "env":
            environ["AWNIX_PROFILE"] = "airgap"
        else:
            profile_file.write_text("airgap\n", encoding="utf-8")

        http_calls: List[str] = []
        broker_calls: List[str] = []
        beat_calls: List[List[str]] = []

        class _SpyBroker(broker_mod.BrokerClient):
            def call(
                self,
                verb: str,
                params: Optional[Dict[str, Any]] = None,
                *,
                stdin: Optional[str] = None,
            ) -> Dict[str, Any]:
                broker_calls.append(verb)
                return {"ok": True, "status": 200}

        active_file = tmp_path / "run" / "fleet.active"
        mgr = fleet_mod.HostFleetManager(
            _SpyBroker(),
            agent_env_path=str(agent_env),
            endpoint_env_path=str(tmp_path / "endpoint.env"),
            profile_file=str(profile_file),
            active_file=str(active_file),
            environ=environ,
            http_transport=lambda m, u, _h, _b, _t: (http_calls.append(f"{m} {u}") or (200, b"{}")),
            beat_runner=lambda cmd, _e, _t: (beat_calls.append(cmd) or (0, "", "")),
            adk_bin="/usr/local/bin/adk",
        )
        assert mgr.airgap is True
        assert mgr.placement.active is False
        assert mgr.endpoint.enabled is False

        mgr.start()
        try:
            # Zero background threads spawned in airgap mode, yet fleet.active sentinel exists!
            assert mgr._threads == []
            assert active_file.is_file()
            marker = json.loads(active_file.read_text(encoding="utf-8"))
            assert marker["airgap"] is True
            assert marker["placement_active"] is False
            assert marker["endpoint_active"] is False

            p_res = mgr.placement.poll_once(run_checkin=True)
            assert p_res.skipped is True and not p_res.dispatched and "airgap" in p_res.reason

            lane_res = mgr.placement.restart_lane("aither-comfyui.service")
            assert lane_res["ok"] is False and lane_res["status"] == 409

            e_res = mgr.endpoint.beat_once()
            assert e_res.skipped is True and not e_res.dispatched and "airgap" in e_res.reason

            assert http_calls == []
            assert broker_calls == []
            assert beat_calls == []
        finally:
            mgr.stop()

        assert not active_file.exists()


# ----------------------------------------- 4. fleet.active & aitherd host integration


class TestFleetActiveMarkerAndHostIntegration:
    def test_fleet_active_mode_0644_under_umask_0077_and_clean_stop(self, tmp_path: Path) -> None:
        active_file = tmp_path / "run_aitherd" / "fleet.active"
        mgr = fleet_mod.HostFleetManager(
            broker_mod.BrokerClient(str(tmp_path / "no.sock")),
            agent_env_path=str(tmp_path / "no-agent.env"),
            endpoint_env_path=str(tmp_path / "no-ep.env"),
            profile_file=str(tmp_path / "no-profile"),
            active_file=str(active_file),
            enable_fleet=False,
            enable_endpoint=False,
            environ={},
        )
        old_umask = os.umask(0o077)
        try:
            mgr.start()
            assert active_file.is_file()
            assert stat.S_IMODE(os.stat(active_file).st_mode) == 0o644
            assert stat.S_IMODE(os.stat(active_file.parent).st_mode) == 0o755
        finally:
            os.umask(old_umask)
            mgr.stop()
        assert not active_file.exists()

    def test_host_http_api_exposes_fleet_active_and_authenticated_fleet_status(
        self, tmp_path: Path
    ) -> None:
        setup_code = tmp_path / "setup-code"
        setup_code.write_text("FLEETCODE42\n", encoding="utf-8")

        active_file = tmp_path / "fleet.active"
        mgr = fleet_mod.HostFleetManager(
            broker_mod.BrokerClient(str(tmp_path / "no.sock")),
            agent_env_path=str(tmp_path / "missing-agent.env"),
            endpoint_env_path=str(tmp_path / "missing-ep.env"),
            profile_file=str(tmp_path / "no-profile"),
            active_file=str(active_file),
            environ={"AWNIX_PROFILE": "airgap"},
        )
        mgr.start()

        settings = host_mod.HostSettings(
            broker_socket=str(tmp_path / "no.sock"),
            tls=False,
            bind="127.0.0.1",
            port=0,
            profile_file=str(tmp_path / "no-profile"),
            setup_marker=str(tmp_path / "no-setup.json"),
            setup_code=str(setup_code),
            fleet_active_file=str(active_file),
            enable_scheduler=False,
        )
        srv = host_mod.build_host_server(
            settings, fleet_manager=mgr, environ={"AWNIX_PROFILE": "airgap"}
        )
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            try:
                conn.request("GET", "/api/health")
                resp = conn.getresponse()
                health = json.loads(resp.read().decode("utf-8"))
                assert resp.status == 200
                assert health["fleet_active"] is True

                # Unauthenticated /api/fleet/status -> 401.
                conn.request("GET", "/api/fleet/status")
                resp_u = conn.getresponse()
                resp_u.read()
                assert resp_u.status == 401

                # Authenticated /api/fleet/status -> 200 with full module status.
                conn.request(
                    "GET",
                    "/api/fleet/status",
                    headers={"Authorization": "Bearer FLEETCODE42"},
                )
                resp_a = conn.getresponse()
                body_a = json.loads(resp_a.read().decode("utf-8"))
                assert resp_a.status == 200
                assert body_a["active"] is True
                assert body_a["airgap"] is True
                assert body_a["active_file_present"] is True
                assert body_a["placement"]["inert"] is True
                assert body_a["endpoint"]["active"] is False
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)
            mgr.stop()

    def test_serve_host_no_fleet_active_leak_on_error_and_sigterm_cleanup(
        self, tmp_path: Path
    ) -> None:
        # 1) TLS startup failure must NOT leak fleet.active or scheduler.active.
        sched_fail = tmp_path / "fail-sched.active"
        fleet_fail = tmp_path / "fail-fleet.active"
        bad_settings = host_mod.HostSettings(
            broker_socket=str(tmp_path / "no.sock"),
            tls_dir=str(tmp_path / "missing-tls"),
            tls=True,
            bind="127.0.0.1",
            port=0,
            profile_file=str(tmp_path / "no-profile"),
            scheduler_active_file=str(sched_fail),
            fleet_active_file=str(fleet_fail),
            enable_scheduler=True,
            enable_fleet=True,
            enable_endpoint=True,
        )
        with pytest.raises(OSError):
            host_mod.serve_host(bad_settings, environ={}, install_signal_handlers=False)
        assert not sched_fail.exists()
        assert not fleet_fail.exists()

        # 2) Live `aitherd host serve` writes fleet.active and removes it on SIGTERM.
        sched_sig = tmp_path / "sig-sched.active"
        fleet_sig = tmp_path / "sig-fleet.active"
        awdk_root = str(Path(cli_mod.__file__).resolve().parents[2])
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "adk.aitherd",
                "host",
                "serve",
                "--bind",
                "127.0.0.1",
                "--port",
                "0",
                "--no-tls",
                "--broker-sock",
                str(tmp_path / "no.sock"),
                "--profile-file",
                str(tmp_path / "no-profile"),
                "--scheduler-active-file",
                str(sched_sig),
                "--fleet-active-file",
                str(fleet_sig),
                "--agent-env",
                str(tmp_path / "no-agent.env"),
                "--endpoint-env",
                str(tmp_path / "no-ep.env"),
            ],
            env={**os.environ, "PYTHONPATH": awdk_root, "AWNIX_PROFILE": "airgap"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not (
                sched_sig.is_file() and fleet_sig.is_file()
            ):
                time.sleep(0.05)
            assert sched_sig.is_file(), "scheduler.active missing"
            assert fleet_sig.is_file(), "fleet.active missing"
            assert stat.S_IMODE(os.stat(fleet_sig).st_mode) == 0o644
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5.0)
            assert rc == 0
            assert not sched_sig.exists(), "SIGTERM leaked scheduler.active"
            assert not fleet_sig.exists(), "SIGTERM leaked fleet.active"
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)

    def test_aitherd_fleet_cli_subcommands(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AWNIX_PROFILE", "airgap")
        rc_st = cli_mod.main(
            [
                "fleet",
                "status",
                "--agent-env",
                str(tmp_path / "no-agent.env"),
                "--endpoint-env",
                str(tmp_path / "no-ep.env"),
                "--profile-file",
                str(tmp_path / "no-profile"),
                "--fleet-active-file",
                str(tmp_path / "fleet.active"),
                "--json",
            ],
            load_entry_points=False,
        )
        assert rc_st == 0
        st_out = json.loads(capsys.readouterr().out)
        assert st_out["airgap"] is True
        assert st_out["placement"]["inert"] is True

        rc_poll = cli_mod.main(
            [
                "fleet",
                "poll",
                "--agent-env",
                str(tmp_path / "no-agent.env"),
                "--profile-file",
                str(tmp_path / "no-profile"),
                "--json",
            ],
            load_entry_points=False,
        )
        assert rc_poll == 0
        poll_out = json.loads(capsys.readouterr().out)
        assert poll_out["skipped"] is True and "airgap" in poll_out["reason"]

        rc_beat = cli_mod.main(
            [
                "fleet",
                "beat",
                "--endpoint-env",
                str(tmp_path / "no-ep.env"),
                "--profile-file",
                str(tmp_path / "no-profile"),
                "--json",
            ],
            load_entry_points=False,
        )
        assert rc_beat == 0
        beat_out = json.loads(capsys.readouterr().out)
        assert beat_out["skipped"] is True and "airgap" in beat_out["reason"]
