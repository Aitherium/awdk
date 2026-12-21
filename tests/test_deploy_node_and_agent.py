"""Tests for `adk deploy node --dry-run`, `adk deploy agent --target docker|gateway`, and hint cleanup."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

AWDK_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(AWDK_ROOT))

from adk import deploy  # noqa: E402
from adk.cli import cmd_deploy  # noqa: E402
from adk.config import load_saved_config as _REAL_LOAD_SAVED_CONFIG  # noqa: E402


def test_bundled_compose_path_resolves_in_editable_checkout():
    p_adk = deploy._bundled_compose_path("docker-compose.node-adk.yml")
    p_node = deploy._bundled_compose_path("docker-compose.node.yml")
    if not p_adk.is_file() and not (AWDK_ROOT / "deploy" / "compose" / "docker-compose.node-adk.yml").is_file():
        pytest.skip("monorepo node compose files stripped in standalone awdk")
    assert p_adk.is_file(), f"missing compose file: {p_adk}"
    assert p_node.is_file(), f"missing compose file: {p_node}"


def test_get_api_key_reads_auth_json_via_load_saved_config(tmp_path, monkeypatch):
    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    aither_dir = tmp_path / ".aither"
    aither_dir.mkdir(parents=True)
    (aither_dir / "auth.json").write_text(
        json.dumps(
            {
                "active_profile": "default",
                "profiles": {"default": {"access_token": "tok_from_auth_json"}},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("adk.config.load_saved_config", _REAL_LOAD_SAVED_CONFIG)
    assert deploy._get_api_key() == "tok_from_auth_json"


@pytest.mark.parametrize(
    "fn,kwargs",
    [
        (deploy.deploy_adk_node, {"dry_run": True}),
        (deploy.deploy_node, {"dry_run": True}),
        (deploy.deploy_core, {"dry_run": True}),
        (deploy.deploy_full, {"dry_run": True}),
        (deploy.deploy_sovereign, {"dry_run": True}),
        (deploy.deploy_addons, {"addon_ids": ["qdrant"], "dry_run": True}),
        (deploy.deploy_grid, {"dry_run": True}),
    ],
)
def test_deploy_dry_run_exits_zero_without_key_docker_or_writes(
    fn, kwargs, tmp_path, monkeypatch, capsys
):
    fake_aither = tmp_path / ".aither"
    monkeypatch.setattr(deploy, "AITHER_DIR", fake_aither)
    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    monkeypatch.setattr(deploy.shutil, "which", lambda _name: None)

    fake_gpu = MagicMock(vendor="none", name="CPU", vram_mb=0)
    monkeypatch.setattr(deploy, "detect_gpu", lambda: fake_gpu)
    monkeypatch.setattr(
        "adk.config.save_saved_config",
        lambda *_a, **_k: pytest.fail("dry_run must never call save_saved_config"),
    )

    if fn is deploy.deploy_addons:
        from adk.addon_manager import load_addon_manifest
        if load_addon_manifest("qdrant") is None:
            pytest.skip("monorepo addon manifests absent in standalone awdk")
    rc = fn(**kwargs)
    assert rc == 0
    out = capsys.readouterr().out
    assert not re.search(r"\baither\s+(register|connect|init|deploy|setup)\b", out)
    assert not fake_aither.exists(), f"dry_run wrote files: {list(fake_aither.rglob('*'))}"


def test_deploy_node_dry_run_clean_room_subprocess(tmp_path):
    iso_home = tmp_path / "clean-home"
    iso_home.mkdir()
    clean_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(iso_home),
        "PYTHONPATH": str(AWDK_ROOT),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "adk.cli", "deploy", "node", "--dry-run"],
        cwd=str(tmp_path),
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert not (iso_home / ".aither").exists()
    assert not re.search(r"\baither\s+(register|connect|init|deploy|setup)\b", proc.stdout)


def test_deploy_agent_docker_fails_closed_without_project_or_runtime(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("AITHER_API_KEY", raising=False)

    # 1. Empty dir -> return 1
    args_empty = argparse.Namespace(
        target="docker", directory=str(tmp_path), name=None, port=None, strategy="rolling", dry_run=False
    )
    assert cmd_deploy(args_empty) == 1

    # 2. Has agent.py, but docker & podman missing -> return 1
    (tmp_path / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    monkeypatch.setattr(deploy.shutil, "which", lambda _name: None)
    assert cmd_deploy(args_empty) == 1
    assert "No running container runtime" in capsys.readouterr().out


def test_deploy_agent_docker_builds_and_runs_without_api_key(tmp_path, monkeypatch):
    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    (tmp_path / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    (tmp_path / "config.yaml").write_text("identity: local-bot\nport: 9101\n", encoding="utf-8")

    monkeypatch.setattr(deploy.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)

    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return MagicMock(returncode=0, stdout="engine-id\n", stderr="")

    monkeypatch.setattr(deploy.subprocess, "run", fake_run)

    # Dry-run writes no Dockerfile
    args_dry = argparse.Namespace(
        target="docker", directory=str(tmp_path), name=None, port=None, strategy="rolling", dry_run=True
    )
    assert cmd_deploy(args_dry) == 0
    assert not (tmp_path / "Dockerfile").exists()

    # Real run generates Dockerfile and invokes build + run -d
    args_real = argparse.Namespace(
        target="docker", directory=str(tmp_path), name=None, port=None, strategy="rolling", dry_run=False
    )
    assert cmd_deploy(args_real) == 0
    dockerfile = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "EXPOSE 9101" in dockerfile
    assert 'CMD ["adk", "run", "--host", "0.0.0.0", "--port", "9101"]' in dockerfile
    assert any(c[:2] == ["docker", "build"] for c in calls)
    assert any(c[:3] == ["docker", "run", "-d"] for c in calls)


def test_deploy_agent_docker_fails_closed_on_build_or_run_error(tmp_path, monkeypatch):
    (tmp_path / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    monkeypatch.setattr(deploy.shutil, "which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    def fail_on_build(cmd, **_kwargs):
        rc = 1 if cmd[:2] == ["podman", "build"] else 0
        return MagicMock(returncode=rc, stdout="podman-id\n", stderr="build error")

    monkeypatch.setattr(deploy.subprocess, "run", fail_on_build)
    args = argparse.Namespace(
        target="docker", directory=str(tmp_path), name="fail-bot", port=8080, strategy="rolling", dry_run=False
    )
    assert cmd_deploy(args) == 1

    def fail_on_run(cmd, **_kwargs):
        rc = 1 if cmd[:2] == ["podman", "run"] else 0
        return MagicMock(returncode=rc, stdout="podman-id\n", stderr="run error")

    monkeypatch.setattr(deploy.subprocess, "run", fail_on_run)
    assert cmd_deploy(args) == 1


def test_detect_container_engine_podman_without_docker_id_template(tmp_path, monkeypatch):
    """Regression: Podman exits 125 on `info --format '{{.ID}}'` but 0 on `podman info`."""
    monkeypatch.setattr(deploy.shutil, "which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    calls: list[list[str]] = []

    def fake_podman(cmd, **_kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["podman", "info"]:
            if "--format" in cmd:
                return MagicMock(
                    returncode=125,
                    stdout="",
                    stderr=(
                        'Error: template: info:1:2: executing "info" at <.ID>: '
                        "can't evaluate field ID in type system.infoReport\n"
                    ),
                )
            return MagicMock(returncode=0, stdout="version:\n  Version: 5.8.2\n", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(deploy.subprocess, "run", fake_podman)

    assert deploy._detect_container_engine() == "podman"
    assert calls == [["podman", "info"]]

    # End-to-end `adk deploy agent --target docker` selects podman cleanly
    (tmp_path / "agent.py").write_text("print('podman-agent')\n", encoding="utf-8")
    args = argparse.Namespace(
        target="docker", directory=str(tmp_path), name="podman-bot", port=9102, strategy="rolling", dry_run=False
    )
    assert cmd_deploy(args) == 0
    assert any(c[:2] == ["podman", "build"] for c in calls)
    assert any(c[:3] == ["podman", "run", "-d"] for c in calls)


def test_detect_container_engine_fallback_and_fail_closed(monkeypatch):
    monkeypatch.setattr(
        deploy.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in ("docker", "podman") else None,
    )

    # Docker daemon stopped (exit 1), Podman healthy (exit 0) -> selects podman
    def docker_down_podman_up(cmd, **_kwargs):
        if cmd == ["docker", "info"]:
            return MagicMock(returncode=1, stdout="", stderr="Cannot connect to the Docker daemon")
        if cmd == ["podman", "info"]:
            return MagicMock(returncode=0, stdout="version:\n  Version: 5.8.2\n", stderr="")
        return MagicMock(returncode=125, stdout="", stderr="unexpected")

    monkeypatch.setattr(deploy.subprocess, "run", docker_down_podman_up)
    assert deploy._detect_container_engine() == "podman"

    # Both docker and podman unreachable -> fails closed (None)
    def both_down(cmd, **_kwargs):
        rc = 1 if cmd[0] == "docker" else 125
        return MagicMock(returncode=rc, stdout="", stderr="unreachable")

    monkeypatch.setattr(deploy.subprocess, "run", both_down)
    assert deploy._detect_container_engine() is None

    # Docker healthy -> selects docker
    def docker_up(cmd, **_kwargs):
        if cmd == ["docker", "info"]:
            return MagicMock(returncode=0, stdout="Server Version: 27.5.1\n", stderr="")
        return MagicMock(returncode=125, stdout="", stderr="unexpected")

    monkeypatch.setattr(deploy.subprocess, "run", docker_up)
    assert deploy._detect_container_engine() == "docker"


def test_check_docker_supports_podman_docker_shim_and_fails_closed(monkeypatch):
    monkeypatch.setattr(deploy.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)

    # podman-docker rejects --format '{{.ServerVersion}}' with exit 125, succeeds on `docker info`
    def fake_podman_shim(cmd, **_kwargs):
        if cmd == ["docker", "info"]:
            return MagicMock(returncode=0, stdout="host:\n  arch: amd64\nversion:\n  Version: 5.8.2\n", stderr="")
        return MagicMock(
            returncode=125,
            stdout="",
            stderr="can't evaluate field ServerVersion in type system.infoReport",
        )

    monkeypatch.setattr(deploy.subprocess, "run", fake_podman_shim)
    assert deploy._check_docker() == (True, "Podman 5.8.2 (docker shim)")

    # Native Docker daemon
    monkeypatch.setattr(
        deploy.subprocess,
        "run",
        lambda cmd, **_kw: MagicMock(returncode=0, stdout="Server:\n Server Version: 27.5.1\n", stderr="")
        if cmd == ["docker", "info"]
        else MagicMock(returncode=1, stdout="", stderr=""),
    )
    assert deploy._check_docker() == (True, "Docker 27.5.1")

    # Daemon down -> fails closed
    monkeypatch.setattr(
        deploy.subprocess,
        "run",
        lambda _cmd, **_kw: MagicMock(returncode=1, stdout="", stderr="Cannot connect to the Docker daemon"),
    )
    assert deploy._check_docker() == (False, "Docker daemon is not running")


@pytest.mark.parametrize("status_code", [404, 500])
def test_deploy_agent_gateway_fails_closed_on_non_2xx(status_code, tmp_path, monkeypatch):
    (tmp_path / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    monkeypatch.setattr("adk.cli.load_saved_config", lambda: {"access_token": "tok_auth_json"})

    reg_resp = MagicMock(status_code=201)
    reg_resp.json.return_value = {"agent_id": "agt_123"}
    dep_resp = MagicMock(status_code=status_code, text="error")

    async def fake_post(url, **_kwargs):
        return reg_resp if url.endswith("/register") else dep_resp

    fake_client = MagicMock()
    fake_client.__aenter__ = MagicMock(return_value=fake_client)
    async def _aenter():
        return fake_client
    async def _aexit(*_a):
        return False
    fake_client.__aenter__ = _aenter
    fake_client.__aexit__ = _aexit
    fake_client.post = fake_post

    args = argparse.Namespace(
        target="gateway",
        directory=str(tmp_path),
        name="gw-bot",
        api_key=None,
        gateway="https://gateway.aitherium.com",
        capabilities=None,
        description=None,
        version=None,
        dry_run=False,
    )
    with patch("httpx.AsyncClient", return_value=fake_client):
        rc = cmd_deploy(args)
    assert rc == 1


@pytest.mark.parametrize("target", ["kubernetes", "systemd", "cloud-gpu"])
def test_deploy_agent_unsupported_targets_fail_closed(target, tmp_path):
    args = argparse.Namespace(target=target, directory=str(tmp_path))
    assert cmd_deploy(args) == 1
