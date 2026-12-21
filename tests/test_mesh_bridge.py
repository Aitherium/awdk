"""Tests for root systemd units, bootc templates, and bytecode-free execution."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

AWDK_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = AWDK_ROOT.parent
sys.path.insert(0, str(AWDK_ROOT))

from adk import mesh_bridge, mesh_pxe  # noqa: E402


def _service_section_lines(unit_text: str) -> list[str]:
    in_service = False
    lines: list[str] = []
    for raw in unit_text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            in_service = line == "[Service]"
            continue
        if in_service and line:
            lines.append(line)
    return lines


def test_render_systemd_unit_sets_pythondontwritebytecode():
    unit = mesh_bridge._render_systemd_unit(
        "/home/user/.local/share/uv/tools/awdk/bin/python",
        "/home/user/.local/share/uv/tools/awdk/lib/python3.14/site-packages",
    )
    service_lines = _service_section_lines(unit)
    assert "Environment=PYTHONDONTWRITEBYTECODE=1" in service_lines
    assert (
        "Environment=PYTHONPATH=/home/user/.local/share/uv/tools/awdk/lib/python3.14/site-packages"
        in service_lines
    )
    assert (
        "ExecStart=/home/user/.local/share/uv/tools/awdk/bin/python "
        "-m adk.mesh_bridge --target headscale --listen 127.0.0.1:443"
        in service_lines
    )
    assert f"EnvironmentFile={mesh_bridge.ENV_MARKER_PATH}" in service_lines


def test_bootc_headscale_bridge_unit_sets_pythondontwritebytecode():
    bootc_unit = REPO_ROOT / ".DEPLOYMENT" / "standalone" / "bootc" / "aither-headscale-bridge.service"
    if not bootc_unit.is_file():
        pytest.skip(f"monorepo bootc unit not present in standalone checkout: {bootc_unit}")
    service_lines = _service_section_lines(bootc_unit.read_text(encoding="utf-8"))
    assert "Environment=PYTHONDONTWRITEBYTECODE=1" in service_lines
    assert "EnvironmentFile=/etc/aither/headscale-bridge.env" in service_lines


def test_bootc_awpack_sync_unit_sets_pythondontwritebytecode():
    bootc_unit = REPO_ROOT / ".DEPLOYMENT" / "standalone" / "bootc" / "awpack-sync.service"
    if not bootc_unit.is_file():
        pytest.skip(f"monorepo bootc unit not present in standalone checkout: {bootc_unit}")
    service_lines = _service_section_lines(bootc_unit.read_text(encoding="utf-8"))
    assert "Environment=PYTHONDONTWRITEBYTECODE=1" in service_lines


def test_bootc_pxe_server_unit_sets_pythondontwritebytecode():
    bootc_unit = REPO_ROOT / ".DEPLOYMENT" / "standalone" / "bootc" / "aither-pxe-server.service"
    if not bootc_unit.is_file():
        pytest.skip(f"monorepo bootc unit not present in standalone checkout: {bootc_unit}")
    service_lines = _service_section_lines(bootc_unit.read_text(encoding="utf-8"))
    assert "Environment=PYTHONDONTWRITEBYTECODE=1" in service_lines
    assert "EnvironmentFile=/etc/aither/pxe-server.env" in service_lines


def test_bootc_awpack_sync_script_disables_bytecode_writes():
    script = REPO_ROOT / ".DEPLOYMENT" / "standalone" / "bootc" / "awpack-sync.sh"
    if not script.is_file():
        pytest.skip(f"monorepo bootc script not present in standalone checkout: {script}")
    lines = [raw.strip() for raw in script.read_text(encoding="utf-8").splitlines()]
    assert "export PYTHONDONTWRITEBYTECODE=1" in lines
    pm_lines = [
        ln
        for ln in lines
        if ("import adk.pack_manager_cli" in ln or "-m adk.pack_manager_cli" in ln)
        and not ln.startswith("#")
    ]
    assert len(pm_lines) >= 5, f"expected >=5 adk.pack_manager_cli python invocations, got {len(pm_lines)}"
    for ln in pm_lines:
        assert " -B " in f" {ln} ", f"missing -B flag on root python invocation: {ln}"


def test_mesh_pxe_enable_writes_pythondontwritebytecode_to_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env_file = tmp_path / "pxe-server.env"
    monkeypatch.setattr(mesh_pxe, "ENV_PATH", env_file)
    monkeypatch.setattr(mesh_pxe, "discover_ethernet_interfaces", lambda: [{"name": "eth0"}])
    monkeypatch.setattr(mesh_pxe.subprocess, "run", lambda *a, **kw: None)
    monkeypatch.setattr(mesh_pxe, "pxe_status", lambda: {"ok": True})

    res = mesh_pxe.enable_pxe_service(iface="eth0")
    assert res == {"ok": True}
    env_lines = env_file.read_text(encoding="utf-8").splitlines()
    assert "PYTHONDONTWRITEBYTECODE=1" in env_lines
    assert "AITHER_PXE_IFACE=eth0" in env_lines
