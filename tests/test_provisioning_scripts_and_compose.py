"""Regression tests for cluster, Mac, Docker Compose, and Windows provisioning scripts.

Covers:
  - C-07: scripts/setup-cluster-node.sh (CMake static llama-server build, bartowski URL,
          atomic curl -fsSL, no --api-oai, clean ExecStart, systemctl restart)
  - C-08: scripts/setup-mac-node.sh (bartowski DeepSeek-R1 URL, Homebrew PATH init,
          atomic curl -fsSL, no --api-oai, modern launchctl bootout/bootstrap)
  - C-09: docker-compose.grid.yml & GRID_SETUP.md (no turboquant / TRITON_ATTN /
          --disable-log-requests / private ghcr.io adk-node image; no --api-oai)
  - C-10: adk-daemon-start.cmd (no C:\\AitherOS-Fresh or :8150 default, if-exist CA guards)
  - H-09: docker-compose.adk-vllm.yml primary port :8000 aligned with doctor.check_vllm()
"""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest import mock

import pytest
import yaml

AWDK_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not on PATH")
def test_c07_setup_cluster_node_script_valid_and_fixed():
    script_path = AWDK_ROOT / "scripts" / "setup-cluster-node.sh"
    res = subprocess.run(["bash", "-n", str(script_path)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr

    text = script_path.read_text(encoding="utf-8")
    assert "bartowski/Qwen2.5-32B-Instruct-GGUF/resolve/main/Qwen2.5-32B-Instruct-Q4_K_M.gguf" in text
    assert "Qwen/Qwen2.5-32B-Instruct-GGUF/resolve/main/qwen2.5-32b-instruct-q4_k_m.gguf" not in text
    assert "https://github.com/ggml-org/llama.cpp" in text
    assert "cmake -S" in text and "--target llama-server" in text
    assert "build/bin/llama-server" in text
    assert "DBUILD_SHARED_LIBS=OFF" in text
    assert "make -j" not in text
    assert "curl -fsSL" in text
    assert "TMP_MODEL=" in text and "mv -f" in text
    assert "--api-oai" not in text
    assert "--mlock\nRestart=always" in text
    assert "systemctl restart aither-llamacpp" in text


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not on PATH")
def test_c08_setup_mac_node_script_valid_and_fixed():
    script_path = AWDK_ROOT / "scripts" / "setup-mac-node.sh"
    res = subprocess.run(["bash", "-n", str(script_path)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr

    text = script_path.read_text(encoding="utf-8")
    assert "bartowski/deepseek-ai_DeepSeek-R1-0528-Qwen3-8B-GGUF/resolve/main/deepseek-ai_DeepSeek-R1-0528-Qwen3-8B-Q4_K_M.gguf" in text
    assert "bartowski/DeepSeek-R1-0528-Qwen3-8B-GGUF/" not in text
    assert "/opt/homebrew/bin/brew shellenv" in text
    assert "/usr/local/bin/brew shellenv" in text
    assert "curl -fsSL" in text
    assert "TMP_MODEL=" in text and "mv -f" in text
    assert "--api-oai" not in text
    assert "launchctl bootout" in text
    assert "launchctl bootstrap" in text
    assert "launchctl load " not in text
    assert "launchctl unload " not in text


def test_c09_docker_compose_grid_and_docs_cleaned():
    compose_path = AWDK_ROOT / "docker-compose.grid.yml"
    raw = compose_path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)

    assert set(data["services"]) >= {"adk-vllm-orchestrator", "adk-vllm-embed", "adk-node"}
    assert "--quantization turboquant" not in raw
    assert "--attention-backend TRITON_ATTN" not in raw
    assert "--disable-log-requests" not in raw

    adk_node = data["services"]["adk-node"]
    assert "image" not in adk_node
    assert adk_node["build"]["dockerfile"] == "Dockerfile"
    assert (AWDK_ROOT / adk_node["build"]["dockerfile"]).is_file()

    grid_doc = (AWDK_ROOT / "GRID_SETUP.md").read_text(encoding="utf-8")
    assert "--api-oai" not in grid_doc


def test_c10_windows_daemon_start_cmd_has_no_owner_paths_and_guards_ca():
    cmd_path = AWDK_ROOT / "adk-daemon-start.cmd"
    raw_bytes = cmd_path.read_bytes()
    assert b"\r\n" in raw_bytes, "adk-daemon-start.cmd should preserve Windows CRLF line endings"

    text = raw_bytes.decode("utf-8")
    assert "C:\\AitherOS-Fresh" not in text
    assert "https://127.0.0.1:8150" not in text
    assert 'if not defined AITHER_LLM_BACKEND set "AITHER_LLM_BACKEND=vllm"' in text
    assert 'if not defined AITHER_LLM_BASE_URL set "AITHER_LLM_BASE_URL=http://127.0.0.1:8000/v1"' in text
    assert 'if not defined AITHER_CORE_LLM_URL set "AITHER_CORE_LLM_URL=http://127.0.0.1:8000"' in text
    assert "--backend %AITHER_LLM_BACKEND%" in text

    # SSL_CERT_FILE and REQUESTS_CA_BUNDLE must only appear inside `if exist` guards
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if "SSL_CERT_FILE=" in line or "REQUESTS_CA_BUNDLE=" in line:
            window = "\n".join(lines[max(0, idx - 3) : idx])
            assert re.search(r"\bif\s+exist\b", window, re.IGNORECASE), (
                f"Unguarded CA env assignment at line {idx + 1}: {line}"
            )


def test_h09_adk_vllm_compose_aligns_with_doctor_check_vllm():
    compose_path = AWDK_ROOT / "docker-compose.adk-vllm.yml"
    raw = compose_path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)

    primary = data["services"]["adk-vllm-primary"]
    reasoning = data["services"]["adk-vllm-reasoning"]
    assert "${ADK_VLLM_PORT_PRIMARY:-8000}:8000" in primary["ports"]
    assert "${ADK_VLLM_PORT_REASONING:-8201}:8000" in reasoning["ports"]
    assert "--disable-log-requests" not in str(primary.get("command", ""))
    assert "--disable-log-requests" not in str(reasoning.get("command", ""))

    # Functional verification: doctor.check_vllm() discovers :8000
    from adk import doctor

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=3):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url in ("http://localhost:8000/v1/models", "http://127.0.0.1:8000/v1/models"):
            return _Resp(json.dumps({"data": [{"id": "nvidia/Nemotron-Orchestrator-8B"}]}).encode())
        raise OSError("connection refused")

    with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
        ok, models = doctor.check_vllm()
    assert ok is True
    assert "nvidia/Nemotron-Orchestrator-8B" in models
