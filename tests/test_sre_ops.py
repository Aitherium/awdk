"""Hermetic unit and security tests for adk.harnesses.sre_ops (/ops/sre/* routes)."""

from __future__ import annotations

import sys
from collections import namedtuple
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

AWDK_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = AWDK_ROOT.parent
if str(AWDK_ROOT) not in sys.path:
    sys.path.insert(0, str(AWDK_ROOT))

from adk.harnesses import sre_ops  # noqa: E402

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _healthy_disk(_path: str | Path) -> _DiskUsage:
    return _DiskUsage(total=200 * 1024**3, used=40 * 1024**3, free=160 * 1024**3)


def _low_disk(_path: str | Path) -> _DiskUsage:
    return _DiskUsage(total=100 * 1024**3, used=99 * 1024**3, free=50 * 1024**2)


def _seed_az(tmp_path: Path) -> Path:
    root = tmp_path / "az"
    root.mkdir(parents=True, exist_ok=True)
    (root / "AitherZero.psd1").write_text("@{ ModuleVersion = '1.0.0' }\n", encoding="utf-8")
    maint = root / "library" / "automation-scripts" / "70-maintenance"
    gated = root / "library" / "automation-scripts" / "30-deploy"
    pb = root / "library" / "playbooks"
    for d in (maint, gated, pb):
        d.mkdir(parents=True, exist_ok=True)
    (maint / "7002_Validate-Environment.ps1").write_text(
        "#Requires -Version 7.0\n"
        "<#\n.SYNOPSIS\n    Validate local environment.\n#>\n"
        "[CmdletBinding(SupportsShouldProcess = $true)]\n"
        "param()\n",
        encoding="utf-8",
    )
    (gated / "3010_Deploy-Prod.ps1").write_text("Write-Output 'gated'\n", encoding="utf-8")
    (pb / "health-check.psd1").write_text(
        "@{\nName = 'health-check'\nDescription = 'Local SRE check'\nVersion = '1.0.0'\n}\n",
        encoding="utf-8",
    )
    return root


def _make_client(
    tmp_path: Path,
    *,
    is_owner: bool = True,
    disk_usage_fn=_healthy_disk,
    run_cmd=None,
) -> TestClient:
    app = FastAPI()
    az_root = _seed_az(tmp_path)
    bridge_path = REPO_ROOT / "AitherOS" / "lib" / "sysadmin" / "aitherzero_pwsh.py"

    def _auth() -> str:
        return "agent"

    def _require_owner() -> str:
        if not is_owner:
            raise HTTPException(status_code=403, detail="owner required")
        return "owner"

    def _default_mock(argv: list[str], timeout_s: float = 20.0) -> tuple[int, str, str]:
        if "-Command" in argv:
            return 0, "7.4.6\n", ""
        return 0, "ok\n", ""

    sre_ops.mount(
        app,
        _auth,
        _require_owner,
        target_path=tmp_path,
        aitherzero_root=az_root,
        receipt_path=tmp_path / "receipt.json",
        audit_log_path=tmp_path / "audit.jsonl",
        run_cmd=run_cmd or _default_mock,
        disk_usage_fn=disk_usage_fn,
        bridge_path=bridge_path,
    )
    return TestClient(app)


def test_sre_status_and_low_disk_anomaly(tmp_path: Path) -> None:
    client = _make_client(tmp_path, disk_usage_fn=_healthy_disk)
    resp = client.get("/ops/sre/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert set(body["bricks"].keys()) == {
        "awlog",
        "awsvc",
        "awnetdiag",
        "awcert",
        "awstorage",
        "awdrift",
        "awpatch",
        "aitherzero_pwsh",
    }
    assert body["bricks"]["aitherzero_pwsh"]["pwsh7_available"] is True
    assert body["bricks"]["aitherzero_pwsh"]["script_count"] == 1
    assert body["bricks"]["aitherzero_pwsh"]["playbook_count"] == 1
    assert body["anomalies"] == []

    # Low disk headroom surfaces critical anomaly
    low_client = _make_client(tmp_path, disk_usage_fn=_low_disk)
    low_resp = low_client.get("/ops/sre/status")
    assert low_resp.status_code == 200
    low_body = low_resp.json()
    assert low_body["status"] == "critical"
    assert low_body["ok"] is False
    assert any(a["id"] == "disk-headroom-low" for a in low_body["anomalies"])


def test_sre_triage_ranks_findings_and_recommends_playbooks(tmp_path: Path) -> None:
    client = _make_client(tmp_path, disk_usage_fn=_low_disk)
    resp = client.post("/ops/sre/triage", json={"target_path": str(tmp_path)})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["status"] == "critical"
    assert body["finding_count"] >= 1
    assert body["findings"][0]["source"] == "awstorage"
    assert "7002" in body["recommended_playbooks"]


def test_sre_owner_auth_enforced_before_writes(tmp_path: Path) -> None:
    non_owner = _make_client(tmp_path, is_owner=False)

    # Read-only endpoints allowed for authenticated non-owner
    assert non_owner.get("/ops/sre/status").status_code == 200
    assert non_owner.post("/ops/sre/triage", json={}).status_code == 200
    assert non_owner.get("/ops/sre/aitherzero/scripts").status_code == 200

    # Mutating / scheduling endpoints MUST require owner auth (403)
    assert non_owner.post("/ops/sre/self-heal", json={"action": "auto"}).status_code == 403
    assert (
        non_owner.post("/ops/sre/aitherzero/run", json={"script_number": "7002"}).status_code
        == 403
    )
    assert non_owner.post("/ops/sre/ensure-schedule", json={"dry_run": True}).status_code == 403


def test_sre_self_heal_dry_run_prod_gate_and_validation(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    # Unknown action -> 400
    assert client.post("/ops/sre/self-heal", json={"action": "rm_rf_root"}).status_code == 400

    # Dry-run default (apply omitted -> False)
    r_auto = client.post("/ops/sre/self-heal", json={"action": "auto"})
    assert r_auto.status_code == 200
    assert r_auto.json()["dry_run"] is True
    assert r_auto.json()["apply"] is False
    assert r_auto.json()["receipt"]["logged"] is True

    # Prod target with apply=True blocked without approval card (403)
    r_prod = client.post(
        "/ops/sre/self-heal",
        json={
            "action": "aitherzero_script",
            "script_number": "7002",
            "target": "prod",
            "apply": True,
        },
    )
    assert r_prod.status_code == 403
    assert r_prod.json()["blocked_reason"] == "prod_approval_required"

    # Shell injection in service name rejected (400)
    r_bad_svc = client.post(
        "/ops/sre/self-heal",
        json={"action": "awsvc_restart", "service": "nginx; rm -rf /"},
    )
    assert r_bad_svc.status_code == 400


def test_sre_aitherzero_scripts_and_run_endpoints(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def runner(argv: list[str], timeout_s: float = 20.0) -> tuple[int, str, str]:
        if "-Command" in argv:
            return 0, "7.4.6\n", ""
        seen.append(argv)
        return 0, "WhatIf ok\n", ""

    client = _make_client(tmp_path, run_cmd=runner)

    r_list = client.get("/ops/sre/aitherzero/scripts")
    assert r_list.status_code == 200
    data = r_list.json()
    assert data["script_count"] == 1
    assert data["scripts"][0]["number"] == "7002"
    assert data["playbook_count"] == 1

    # Invalid script number -> 400
    assert (
        client.post("/ops/sre/aitherzero/run", json={"script_number": "7002; whoami"}).status_code
        == 400
    )
    # Gated script number -> 404
    assert client.post("/ops/sre/aitherzero/run", json={"script_number": "3010"}).status_code == 404

    # Allowlisted script runs with -WhatIf by default
    r_run = client.post("/ops/sre/aitherzero/run", json={"script_number": "7002"})
    assert r_run.status_code == 200
    assert r_run.json()["dry_run"] is True
    assert "-WhatIf" in seen[-1]


def test_sre_ensure_schedule_and_awrise_command(tmp_path: Path) -> None:
    cmd = sre_ops.build_awrise_job_command(every="15m")
    assert cmd[cmd.index("--name") + 1] == "sre-local-observability"
    assert cmd[cmd.index("--every") + 1] == "15m"
    assert cmd[cmd.index("--executor") + 1] == "http"
    assert cmd[cmd.index("--report-relay") + 1] == "#decisions"
    assert cmd[cmd.index("--card-after") + 1] == "3"
    assert any("/ops/sre/self-heal" in arg for arg in cmd)

    client = _make_client(tmp_path)
    r_dry = client.post("/ops/sre/ensure-schedule", json={"dry_run": True, "every": "10m"})
    assert r_dry.status_code == 200
    assert r_dry.json()["dry_run"] is True
    assert r_dry.json()["job"] == "sre-local-observability"

    # Rejects malformed schedule interval
    r_bad = client.post("/ops/sre/ensure-schedule", json={"dry_run": True, "every": "15m; id"})
    assert r_bad.status_code == 400

    # Registers new job cleanly
    r_add = client.post("/ops/sre/ensure-schedule", json={"dry_run": False, "every": "15m"})
    assert r_add.status_code == 200
    assert r_add.json()["ok"] is True
