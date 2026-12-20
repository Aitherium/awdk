"""
Local Backend Picker for ADK Quickstart
========================================

Pure functions for selecting the right inference backend based on
hardware capabilities and user preference.

Public API:
    pick_backend(accel, prefer: str = "auto",
                 docker_available: bool | None = None) -> str
    docker_available() -> bool
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import Optional

# ---------------------------------------------------------------------------
# Bonsai detection
# ---------------------------------------------------------------------------

BONSAI_LOCAL_PORT = 8090


def local_install_name(role: str) -> str:
    """Name of a local artefact adk installs on the user's machine: ``<prefix>-<role>``.

    The prefix is configuration (``AITHER_LOCAL_NAME_PREFIX``), not a literal at each
    call site, so the container / unit names the installer creates and the code that
    later finds or stops them are derived in ONE place and cannot drift apart.
    """
    return f"{os.environ.get('AITHER_LOCAL_NAME_PREFIX', 'aither')}-{role}"


def bonsai_container_name() -> str:
    """The local Bonsai container: ``AITHER_BONSAI_CONTAINER`` or the installer's default."""
    return os.environ.get("AITHER_BONSAI_CONTAINER", local_install_name("bonsai-local"))


def bonsai_available() -> bool:
    """Check if the Bonsai local container is running or the GGUF is present."""
    # Check running container
    if shutil.which("docker"):
        try:
            result = subprocess.run(
                ["docker", "ps", "-q", "-f", f"name=^{bonsai_container_name()}$"],
                capture_output=True, text=True, timeout=5,
            )
            if (result.stdout or "").strip():
                return True
        except Exception:
            pass

    # Check for downloaded GGUF model
    from pathlib import Path
    models_dir = Path.home() / ".aither" / "models"
    if any(models_dir.glob("**/Bonsai*Q1*.gguf")) if models_dir.exists() else False:
        return True
    if any(models_dir.glob("**/bonsai*.gguf")) if models_dir.exists() else False:
        return True

    # The one-click installer's server + weights (install-bonsai.ps1/.sh), which live
    # outside ~/.aither and were invisible here.
    from adk.local_model_server import find_local_model_server
    spec = find_local_model_server()
    return bool(spec and spec.get("kind") == "bonsai-selfhost")

# ---------------------------------------------------------------------------
# Docker detection
# ---------------------------------------------------------------------------


def docker_available() -> bool:
    """Check if Docker or Podman is installed and responsive."""
    for rt in ("docker", "podman"):
        if not shutil.which(rt):
            continue
        try:
            result = subprocess.run(
                [rt, "info"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                return True
        except Exception:
            continue
    return False


# ---------------------------------------------------------------------------
# Backend picker
# ---------------------------------------------------------------------------


def pick_backend(
    accel: object,
    prefer: str = "auto",
    docker_available_override: Optional[bool] = None,
) -> str:
    """
    Select the best local inference backend for this hardware.

    Args:
        accel: AccelInfo-like object with attributes:
               kind (cuda|vulkan|metal|cpu), vram_gb, name
        prefer: "auto", "llamacpp", "vllm", or "bonsai"
        docker_available_override: explicitly pass docker availability
                                   (for testing); None = auto-detect

    Returns:
        "bonsai" | "vllm" | "llamacpp"

    Logic (when prefer="auto"), first match wins:
      1. Bonsai already running or downloaded (host state) → bonsai
      2. NVIDIA CUDA + >=16GB VRAM + Docker available → vllm
      3. CPU-only or <6GB VRAM, with Docker → bonsai
      4. Otherwise → llamacpp (pure-stdlib, no Docker needed)

    Explicit prefer always wins.
    """
    # Explicit preference
    if prefer in ("llamacpp", "vllm", "bonsai", "aithercore"):
        return prefer

    # Auto-detection
    docker_ok = (
        docker_available_override
        if docker_available_override is not None
        else docker_available()
    )
    vram_gb = getattr(accel, "vram_gb", 0.0)
    accel_kind = getattr(accel, "kind", "cpu")

    # Bonsai already running or downloaded → use it (works on anything)
    if bonsai_available():
        return "bonsai"

    # CUDA with 6–15 GiB VRAM + Docker/Podman → AitherCore zero-PyTorch container (8B/14B-Mixed)
    if accel_kind == "cuda" and 6 <= vram_gb < 16 and docker_ok:
        return "aithercore"

    # CUDA with sufficient VRAM + Docker → vLLM (best throughput)
    if accel_kind == "cuda" and vram_gb >= 16 and docker_ok:
        return "vllm"

    # CPU-only or low-VRAM with Docker → recommend Bonsai (1-bit, runs anywhere)
    if (accel_kind == "cpu" or vram_gb < 6) and docker_ok:
        return "bonsai"

    # Fallback: llama.cpp (always works, no Docker)
    return "llamacpp"
