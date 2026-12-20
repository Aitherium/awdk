"""Unit tests for turnkey `adk aithercore` / `adk local` Docker+Podman bootstrap & awsh wiring."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from adk import aithercore_local as acl
from adk.local_backends import pick_backend


def test_select_aithercore_tier_by_vram_and_override() -> None:
    assert acl.select_aithercore_tier(12.0)["preset"] == "14b"
    assert acl.select_aithercore_tier(8.0)["preset"] == "8b"
    assert acl.select_aithercore_tier(4.0)["preset"] == "3b"
    assert acl.select_aithercore_tier(24.0, force_cpu=True)["preset"] == "3b"
    assert acl.select_aithercore_tier(24.0, requested="8b")["alias"] == "aithercore-8b-mixed"
    with pytest.raises(ValueError, match="Unsupported AitherCore model"):
        acl.select_aithercore_tier(12.0, requested="999b")


def test_build_container_run_cmd_docker_vs_podman_and_cpu() -> None:
    t8 = acl.select_aithercore_tier(8.0)
    cmd_docker = acl.build_container_run_cmd("docker", t8, use_gpu=True, port=8000, name="ac-test")
    assert cmd_docker[0] == "docker"
    assert "--gpus" in cmd_docker and "all" in cmd_docker
    assert "127.0.0.1:8000:8000" in cmd_docker
    assert "MODEL=8b" in cmd_docker
    assert cmd_docker[-1] == acl.GHCR_IMAGE_CUDA

    cmd_podman = acl.build_container_run_cmd("podman", t8, use_gpu=True, port=8123, name="ac-test")
    assert "--device" in cmd_podman and "nvidia.com/gpu=all" in cmd_podman
    assert "127.0.0.1:8123:8000" in cmd_podman

    t3 = acl.select_aithercore_tier(0.0, force_cpu=True)
    cmd_cpu = acl.build_container_run_cmd("docker", t3, use_gpu=False, port=8000, name="ac-cpu")
    assert "--gpus" not in cmd_cpu
    assert "FORCE_CPU=1" in cmd_cpu
    assert cmd_cpu[-1] == acl.GHCR_IMAGE_CPU


def test_wire_awsh_and_adk_config_preserves_existing_keys(tmp_path: Path) -> None:
    cfg_p = tmp_path / "config.json"
    cfg_p.write_text(json.dumps({"existing_key": "keep_me"}), encoding="utf-8")

    out = acl.wire_awsh_and_adk_config("http://127.0.0.1:8000/v1", "aithercore-8b-mixed", aither_dir=tmp_path)
    saved = json.loads(Path(out["config_json"]).read_text(encoding="utf-8"))
    assert saved["existing_key"] == "keep_me"
    assert saved["default_backend"] == "aithercore"
    assert saved["inference_url"] == "http://127.0.0.1:8000/v1"
    assert saved["default_model"] == "aithercore-8b-mixed"

    env_txt = Path(out["awsh_env"]).read_text(encoding="utf-8")
    assert "OPENAI_BASE_URL=http://127.0.0.1:8000/v1" in env_txt
    assert "AITHER_LOCAL_MODEL=aithercore-8b-mixed" in env_txt


def test_pick_backend_selects_aithercore_on_midrange_cuda_and_explicit(monkeypatch) -> None:
    monkeypatch.setattr("adk.local_backends.bonsai_available", lambda: False)
    rtx5070 = SimpleNamespace(kind="cuda", vram_gb=12.0, name="RTX 5070")
    assert pick_backend(rtx5070, prefer="auto", docker_available_override=True) == "aithercore"
    assert pick_backend(rtx5070, prefer="aithercore", docker_available_override=True) == "aithercore"


def test_cli_aithercore_dry_run_parses_and_exits_zero(capsys) -> None:
    import argparse
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command")
    acl.register_aithercore_subparsers(sub)
    ns = ap.parse_args(["local", "up", "--model", "8b", "--dry-run"])
    assert acl.cmd_aithercore(ns) == 0
    out = capsys.readouterr().out
    assert "ghcr.io/aitherium/aithercore" in out
    assert "MODEL=8b" in out
