"""Tests for Antigravity cross-node handoff (`adk antigravity handoff`) and
fleet version-skew auditing (`adk antigravity doctor` AGD008).
"""

from __future__ import annotations

import argparse
import json
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace

from adk import antigravity_handoff as agho
from adk.antigravity_setup import (
    add_parsers,
    cmd_antigravity,
    doctor_antigravity,
    self_test,
    setup_antigravity,
)


def _make_fake_asar(path: Path, version: str) -> Path:
    """Build a minimal valid Electron ASAR binary containing package.json."""
    pkg_bytes = json.dumps({"name": "antigravity", "version": version}).encode("utf-8")
    header_json = json.dumps(
        {"files": {"package.json": {"size": len(pkg_bytes), "offset": "0"}}}
    ).encode("utf-8")
    # Pad header JSON to 4-byte alignment like Electron asar
    pad = (-len(header_json)) % 4
    header_json_padded = header_json + (b"\x00" * pad)
    header_obj_size = len(header_json_padded) + 4
    header_size = header_obj_size + 4
    hdr = struct.pack("<IIII", 4, header_size, header_obj_size, len(header_json))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(hdr + header_json_padded + pkg_bytes)
    return path


def _populate_brain_conv(
    brain_root: Path,
    conv_id: str,
    *,
    nested_system_generated: bool = True,
    board_count: int = 45,
) -> Path:
    conv_dir = brain_root / conv_id
    swarm_dir = (
        conv_dir / ".system_generated" / "swarm"
        if nested_system_generated
        else conv_dir / "swarm"
    )
    logs_dir = (
        conv_dir / ".system_generated" / "logs"
        if nested_system_generated
        else conv_dir
    )
    swarm_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    (conv_dir / "scratch").mkdir(parents=True, exist_ok=True)

    (swarm_dir / "swarm.json").write_text(
        json.dumps({"version": 1, "swarm_id": conv_id}), encoding="utf-8"
    )
    (swarm_dir / "plan.json").write_text(
        json.dumps(
            {
                "goal": {
                    "title": "AitherCore Fleet Cutover",
                    "line": "Finish live cutover and roll out AitherCore models.",
                },
                "tasks": {
                    "fleet-models": "Audit and roll out primary models",
                    "verifier": "Verify live TPS across fleet",
                },
                "threads": [
                    {
                        "id": "t-fleet",
                        "title": "Framework Rollout",
                        "goal": "Deploy and verify AitherCore-14B-Omni",
                        "tasks": ["fleet-models", "verifier"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (swarm_dir / "members.json").write_text(
        json.dumps(
            {
                "title": "AitherCore Swarm",
                "members": {
                    "coordinator": {
                        "role": "coordinator",
                        "applied_model": "gemini-4-neon-high",
                        "phase": "RUNNING",
                        "last_read_seq": board_count,
                        "killed": False,
                    },
                    "verifier": {
                        "role": "worker",
                        "applied_model": "gemini-4-neon-high",
                        "phase": "WAITING",
                        "last_read_seq": board_count - 1,
                        "killed": False,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    board_lines = []
    for seq in range(1, board_count + 1):
        if seq == board_count:
            agent = "coordinator"
        elif seq % 2 == 0:
            agent = "verifier"
        else:
            agent = "fleet-models"
        text = (
            "[done] All 5/5 live cutover checks passed; "
            "secret Bearer supersecretvalue1234567890 must be scrubbed."
            if seq == board_count
            else f"Progress update #{seq} from {agent}."
        )
        board_lines.append(
            json.dumps(
                {
                    "seq": seq,
                    "agent": agent,
                    "time": f"2026-12-25 16:{seq % 60:02d}:00",
                    "text": text,
                }
            )
        )
    (swarm_dir / "board.jsonl").write_text("\n".join(board_lines) + "\n", encoding="utf-8")

    transcript_lines = [
        json.dumps(
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-25T21:21:31Z",
                "content": "<USER_REQUEST>\nShip the AitherCore cutover cleanly.\n</USER_REQUEST>",
            }
        ),
        json.dumps(
            {
                "step_index": 1,
                "source": "SYSTEM_SDK",
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-25T21:21:35Z",
                "content": "Internal noisy system message that should be skipped",
            }
        ),
        json.dumps(
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "created_at": "2026-12-25T21:21:40Z",
                "content": "raw tool dump ignored",
            }
        ),
        json.dumps(
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-high",
                "created_at": "2026-12-26T00:28:45Z",
                "content": (
                    "Cutover complete. "
                    "Token ghp_1234567890abcdef1234567890abcdef1234 never leaks."
                ),
            }
        ),
    ]
    (logs_dir / "transcript.jsonl").write_text("\n".join(transcript_lines) + "\n", encoding="utf-8")
    (conv_dir / "implementation_plan.md").write_text("# Plan\nDone.\n", encoding="utf-8")
    (conv_dir / "scratch" / "probe.json").write_text('{"ok": true}\n', encoding="utf-8")
    return conv_dir


def test_local_handoff_nested_layout_prefix_and_redaction(tmp_path: Path):
    full_id = "4f4d5d9d-fc5f-43cb-a7d3-c19c15242da9"
    _populate_brain_conv(tmp_path, full_id, nested_system_generated=True, board_count=45)

    out_md = tmp_path / "out" / "handoff.md"
    res = agho.generate_handoff(
        "4f4d5d9d",
        source_peer="local",
        out_path=out_md,
        max_messages=5,
        brain_dir=str(tmp_path),
    )

    assert res["ok"] is True
    assert res["conv_id"] == full_id
    assert res["swarm"]["board_total"] == 45
    assert res["swarm"]["board_latest_seq"] == 45
    assert len(res["swarm"]["board_messages"]) == 5
    assert out_md.is_file()

    md = out_md.read_text(encoding="utf-8")
    assert "# Antigravity Session Handoff: AitherCore Swarm" in md
    assert "### #45 — `coordinator`" in md
    assert "### #41 —" in md
    assert "### #40 —" not in md
    assert "Ship the AitherCore cutover cleanly." in md
    assert "implementation_plan.md" in md
    assert "scratch/probe.json" in md
    # Secret redaction must scrub bearer and GitHub tokens
    assert "supersecretvalue1234567890" not in md
    assert "ghp_1234567890abcdef1234567890abcdef1234" not in md
    assert "[REDACTED]" in md
    assert "[REDACTED_GH_TOKEN]" in md


def test_local_handoff_flat_swarm_layout(tmp_path: Path):
    cid = "aaaa1111-2222-3333-4444-555566667777"
    _populate_brain_conv(tmp_path, cid, nested_system_generated=False, board_count=3)

    res = agho.generate_handoff(cid, max_messages=10, brain_dir=str(tmp_path))
    assert res["ok"] is True
    assert res["swarm"]["present"] is True
    assert res["swarm"]["board_total"] == 3
    assert "### #3 — `coordinator`" in res["markdown"]


def test_remote_ssh_handoff_mocked_executes_batchmode_readonly(tmp_path: Path):
    full_id = "4f4d5d9d-fc5f-43cb-a7d3-c19c15242da9"
    _populate_brain_conv(tmp_path, full_id, nested_system_generated=True, board_count=45)
    local_snapshot = agho.collect_local_handoff_data(full_id, max_messages=4, brain_dir=tmp_path)
    local_snapshot["host"] = "DESKTOP-EG38V5F"

    captured_cmds: list[list[str]] = []
    captured_inputs: list[str] = []

    def fake_runner(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        captured_inputs.append(str(kwargs.get("input") or ""))
        return SimpleNamespace(returncode=0, stdout=json.dumps(local_snapshot), stderr="")

    res = agho.generate_handoff(
        "4f4d5d9d",
        source_peer="desktop-wsl",
        max_messages=4,
        runner=fake_runner,
    )

    assert res["ok"] is True
    assert res["source"] == "desktop-wsl"
    assert res["host"] == "DESKTOP-EG38V5F"
    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    assert cmd[:6] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "--"]
    assert cmd[6] == "desktop-wsl"
    assert cmd[7:11] == ["python3", "-", "4f4d5d9d", "4"]
    assert "board.jsonl" in captured_inputs[0]
    assert "### #45 — `coordinator`" in res["markdown"]
    assert "ssh -o BatchMode=yes desktop-wsl" in res["markdown"]


def test_remote_ssh_handoff_handles_errors_and_validation():
    # Path traversal and SSH flag injection rejected before invoking subprocess
    bad_cid = agho.generate_handoff("../etc/passwd", source_peer="desktop-wsl")
    assert bad_cid["ok"] is False
    assert "Invalid conversation ID" in bad_cid["error"]

    bad_peer = agho.generate_handoff("4f4d5d9d", source_peer="-oProxyCommand=id")
    assert bad_peer["ok"] is False
    assert "Invalid peer name" in bad_peer["error"]

    # SSH non-zero exit
    def fail_ssh(cmd, **kwargs):
        return SimpleNamespace(returncode=255, stdout="", stderr="Permission denied (publickey)")

    err_res = agho.generate_handoff("4f4d5d9d", source_peer="desktop-wsl", runner=fail_ssh)
    assert err_res["ok"] is False
    assert "exited 255" in err_res["error"]

    # SSH timeout
    def timeout_ssh(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=15)

    to_res = agho.generate_handoff("4f4d5d9d", source_peer="desktop-wsl", runner=timeout_ssh)
    assert to_res["ok"] is False
    assert "failed" in to_res["error"]


def test_asar_and_local_version_detection(tmp_path: Path):
    asar = _make_fake_asar(tmp_path / "opt" / "antigravity" / "resources" / "app.asar", "2.37.0")
    assert agho.read_asar_package_version(asar) == "2.37.0"

    unpacked = tmp_path / "unpacked" / "resources" / "app" / "package.json"
    unpacked.parent.mkdir(parents=True, exist_ok=True)
    unpacked.write_text(json.dumps({"name": "antigravity", "version": "2.43.1"}), encoding="utf-8")
    assert agho.read_asar_package_version(unpacked) == "2.43.1"

    def fake_agy_runner(cmd, **kwargs):
        return SimpleNamespace(returncode=0, stdout="1.6.4\n", stderr="")

    fake_home = tmp_path / "home"
    agy_bin = fake_home / ".local" / "bin" / "agy"
    agy_bin.parent.mkdir(parents=True, exist_ok=True)
    agy_bin.write_text("#!/bin/sh\necho 1.6.4\n", encoding="utf-8")
    agy_bin.chmod(0o755)

    info = agho.detect_local_antigravity_version(
        run_cli=True,
        home=fake_home,
        app_dirs=[tmp_path / "opt" / "antigravity"],
        runner=fake_agy_runner,
    )
    assert info.desktop_version == "2.37.0"
    assert info.cli_version == "1.6.4"


def test_version_skew_evaluation_and_doctor_agd008(tmp_path: Path):
    cfg = tmp_path / "cfg"
    setup_antigravity(cfg, include_bundled_skills=False)

    local_v = agho.AntigravityVersionInfo(
        host="awnix0", desktop_version="2.37.0", cli_version="1.6.4"
    )
    peer_skewed = agho.AntigravityVersionInfo(
        host="desktop-wsl", desktop_version="2.43.1", cli_version=None
    )
    peer_headless = agho.AntigravityVersionInfo(
        host="dgx-spark", desktop_version=None, cli_version=None
    )
    peer_down = agho.AntigravityVersionInfo(host="awnix-garg", reachable=False, error="timed out")

    # 1. Skewed fleet triggers AGD008 warning (exit 0 so warnings don't fail offline/fleet laptops)
    rep_skew = doctor_antigravity(
        cfg,
        run_live=True,
        peers=["desktop-wsl", "dgx-spark", "awnix-garg"],
        local_version_fn=lambda: local_v,
        peer_version_fn=lambda _peers: [peer_skewed, peer_headless, peer_down],
    )
    agd008 = [f for f in rep_skew.findings if f.code == "AGD008"]
    assert len(agd008) == 1
    assert agd008[0].severity == "warning"
    assert "2.37.0" in agd008[0].message
    assert "2.43.1" in agd008[0].message
    assert "desktop-wsl" in agd008[0].message
    assert "behind" in agd008[0].message
    assert rep_skew.exit_code == 0

    # 2. Matching fleet produces zero AGD008 findings and logs parity note
    peer_match = agho.AntigravityVersionInfo(
        host="desktop-wsl", desktop_version="2.37.0", cli_version="1.6.4"
    )
    rep_ok = doctor_antigravity(
        cfg,
        run_live=True,
        peers=["desktop-wsl"],
        local_version_fn=lambda: local_v,
        peer_version_fn=lambda _peers: [peer_match],
    )
    assert not any(f.code == "AGD008" for f in rep_ok.findings)
    assert any("version parity ok" in n for n in rep_ok.notes)

    # 3. Offline mode never calls peer_version_fn and still records local version cleanly
    called_peers = []
    rep_offline = doctor_antigravity(
        cfg,
        run_live=False,
        local_version_fn=lambda: local_v,
        peer_version_fn=lambda p: called_peers.append(p) or [],
    )
    assert called_peers == []
    assert any("local awnix0" in n and "2.37.0" in n for n in rep_offline.notes)
    assert not any(f.code == "AGD008" for f in rep_offline.findings)

    # 4. CLI skew is also caught
    peer_cli_skew = agho.AntigravityVersionInfo(
        host="desktop-wsl", desktop_version="2.37.0", cli_version="1.7.0"
    )
    summary = agho.evaluate_version_skew(local_v, [peer_cli_skew])
    assert summary["has_skew"] is True
    assert summary["skews"][0]["component"] == "cli"
    assert "1.6.4" in summary["skews"][0]["message"] and "1.7.0" in summary["skews"][0]["message"]


def test_discover_mesh_ssh_peers_and_remote_probe(tmp_path: Path):
    ssh_cfg = tmp_path / "ssh_config"
    ssh_cfg.write_text(
        "Host *\n  ServerAliveInterval 60\n\n"
        "Host desktop-wsl\n  HostName 100.64.0.2\n\n"
        "Host dgx-spark\n  HostName 100.64.0.1\n",
        encoding="utf-8",
    )
    ts_payload = {
        "Self": {"HostName": "rtx5070-awnix0"},
        "Peer": {
            "p1": {"HostName": "desktop-wsl", "Online": True, "OS": "linux"},
            "p2": {"HostName": "dgx-spark", "Online": True, "OS": "linux"},
            "p3": {"HostName": "aitheros-fleet-subnet", "Online": True, "OS": "linux"},
            "p4": {"HostName": "awnix-garg", "Online": False, "OS": "linux"},
        },
    }

    def fake_ts(cmd, **kwargs):
        return SimpleNamespace(returncode=0, stdout=json.dumps(ts_payload), stderr="")

    peers = agho.discover_mesh_ssh_peers(runner=fake_ts, ssh_config_path=ssh_cfg)
    assert peers == ["desktop-wsl", "dgx-spark"]

    def fake_ssh_ver(cmd, **kwargs):
        assert cmd[:6] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2", "--"]
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "host": "DESKTOP-EG38V5F",
                    "desktop_version": "2.43.1",
                    "cli_version": None,
                    "reachable": True,
                }
            ),
            stderr="",
        )

    pv = agho.probe_peer_antigravity_version("desktop-wsl", runner=fake_ssh_ver)
    assert pv.reachable is True
    assert pv.host == "desktop-wsl"
    assert pv.desktop_version == "2.43.1"


def test_cli_parsers_handoff_and_doctor_end_to_end(tmp_path: Path, capsys):
    cid = "99998888-7777-6666-5555-444433332222"
    _populate_brain_conv(tmp_path, cid, nested_system_generated=True, board_count=6)

    parser = argparse.ArgumentParser(prog="adk-antigravity")
    sub = parser.add_subparsers(dest="antigravity_command")
    add_parsers(sub)

    out_file = tmp_path / "brief.md"
    args = parser.parse_args(
        [
            "handoff",
            "99998888",
            "--from",
            "local",
            "--out",
            str(out_file),
            "--max-messages",
            "3",
            "--brain-dir",
            str(tmp_path),
        ]
    )
    rc = cmd_antigravity(args)
    assert rc == 0
    assert out_file.is_file()
    out_stdout = capsys.readouterr().out
    assert cid in out_stdout
    assert "### #6 — `coordinator`" in out_file.read_text(encoding="utf-8")

    # --json mode
    args_json = parser.parse_args(
        ["handoff", cid, "--brain-dir", str(tmp_path), "--max-messages", "2", "--json"]
    )
    assert cmd_antigravity(args_json) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True
    assert doc["conv_id"] == cid
    assert len(doc["swarm"]["board_messages"]) == 2

    # doctor --offline --json runs cleanly and includes local version note
    cfg = tmp_path / "cfg"
    setup_antigravity(cfg, include_bundled_skills=False)
    doc_args = parser.parse_args(["doctor", "--config-dir", str(cfg), "--offline", "--json"])
    assert cmd_antigravity(doc_args) == 0
    ddoc = json.loads(capsys.readouterr().out)
    assert ddoc["exit_code"] == 0
    assert any("antigravity version (local" in n for n in ddoc["notes"])

    # self_test remains clean
    assert self_test() == 0
