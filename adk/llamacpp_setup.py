"""
AitherADK Local Orchestrator Setup (llama.cpp + AitherOrchestrator v18)
========================================================================

Cross-platform provisioner that:
  1. Detects GPU/accelerator (CUDA / Vulkan / Metal / CPU)
  2. Downloads matching llama.cpp prebuilt binary from GitHub releases
  3. Downloads the AitherOrchestrator v18 GGUF from the Aitherium weights mirror
     (Q8_0 where it fits, v18 Q4_K_M on small devices); `--model-repo` opts into an
     upstream Nemotron-Orchestrator-8B conversion from HuggingFace instead
  4. Installs llama-server as a background service (systemd / launchd / Task Scheduler)
  5. Registers OpenAI-compatible endpoint in ~/.aither/config.json

Designed for endpoint laptops/workstations that:
  - Have <16GB VRAM (vLLM doesn't fit)
  - Don't have Docker (or shouldn't run Docker for an inference daemon)
  - Need an always-on local orchestrator that survives reboots
  - Use Intel Arc / AMD / Apple Silicon (no CUDA, vLLM won't work)

Pure stdlib — no pip dependencies. Importable from CLI, MCP tools, and
PowerShell wrappers via subprocess.

Public API:
    detect_accel() -> AccelInfo
    pick_quant(vram_gb, ram_gb) -> str  ("Q3_K_M" / "Q4_K_M" / "Q5_K_M" / "Q6_K" / "Q8_0")
    install(quant=None, port=8200, model_repo=None,
            service=True, dry_run=False) -> InstallResult
        model_repo=None (the default) installs the v18 artifact from the mirror.
    status(port=8200) -> StatusResult
    uninstall(port=8200, purge=False) -> bool

CLI entrypoint:
    python -m adk.llamacpp_setup [--quant Q4_K_M] [--port 8200] [--no-service]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from adk._tls import urllib_context

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# The upstream HuggingFace repo, used ONLY when the caller passes `model_repo`
# (CLI `--model-repo`). The default install is the v18 artifact from the weights
# mirror -- see install_v18_model().
# NOT bartowski. That repo never existed -- HF answers 401 (not 404) for a
# nonexistent repo, which made this read as an auth failure. Measured
# 2026-08-22: the API confirms no such repo, while MaziyarPanahi's (92k
# downloads, ungated) and Mungert's are real.
DEFAULT_MODEL_REPO = "MaziyarPanahi/Nemotron-Orchestrator-8B-GGUF"

#: Tried in order after whatever repo the caller named. One dead repo must
#: not end the install when a sibling conversion exists.
DEFAULT_MODEL_REPO_FALLBACKS = [
    "Mungert/Nemotron-Orchestrator-8B-GGUF",
]

#: When the requested quant is not in a repo, walk DOWN this ladder and take
#: the first match. Substitution is announced, never silent.
QUANT_FALLBACK_LADDER = [
    "Q8_0", "Q6_K", "Q5_K_M", "Q5_K_S", "Q4_K_M", "Q4_K_S", "Q3_K_M",
]
DEFAULT_MODEL_DISPLAY = "nemotron-orchestrator-8b"
DEFAULT_SERVED_NAME = "aither-orchestrator"
DEFAULT_PORT = 8200
DEFAULT_CTX = 8192
# NOT /releases/latest. GitHub's `latest` EXCLUDES prereleases, and every
# llama.cpp build release (bNNNNN) is marked prerelease -- so `latest` returned
# `v0.2.0`, a non-build tag with a single asset, and the matcher never saw a
# build list. Measured 2026-08-22: that one line broke install on EVERY
# platform, and reported it as 'no matching build for linux/cpu/x64', which
# sent the investigation at the matcher instead of the URL.
#
# AND NOT "the newest build" either (2026-11-14). llama.cpp is semver from v1.0.0 on:
# a MAJOR breaks the public C API / server flags (v1 removed --defrag-thold and 35
# deprecated functions, and tightened mmproj loading). Following the newest nightly
# meant every first-run install could land on a breaking MAJOR nobody here had tried.
# The install is now PINNED to a named release, and the archive is verified before it
# is extracted (see verify_llamacpp_asset).
#
# v1.0.0 itself carries NO binaries (one asset, nightly-tag.txt, which reads "b12359");
# nightly b12359 is the same commit (b1b770d90d94cad9e9ea5b993bdbc383a522fb28,
# `compare b12359...v1.0.0` = identical), so its assets ARE the v1.0.0 build.
# Bump: change these three, regenerate LLAMACPP_ASSET_SHA256 from the release's asset
# `digest` fields (`gh api repos/ggml-org/llama.cpp/releases/tags/<tag>`), and check
# docs/plans/2026-11-14-llamacpp-v1.md for flags/API that the new MAJOR removed.
LLAMACPP_REPO = "ggml-org/llama.cpp"
LLAMACPP_RELEASE_NAME = "v1.0.0"
LLAMACPP_PINNED_TAG = "b12359"
LLAMACPP_PINNED_COMMIT = "b1b770d90d94cad9e9ea5b993bdbc383a522fb28"
#: An operator can point at another build (AITHER_LLAMACPP_TAG=b12400). There is no
#: recorded sha256 for an unpinned tag, so such an install REQUIRES a passing
#: `gh attestation verify` and refuses without one.
LLAMACPP_RELEASE_TAG = os.environ.get("AITHER_LLAMACPP_TAG", "").strip() or LLAMACPP_PINNED_TAG
LLAMACPP_RELEASES_API = (
    f"https://api.github.com/repos/{LLAMACPP_REPO}/releases/tags/{LLAMACPP_RELEASE_TAG}")

#: sha256 of every b12359 asset this installer can pick, read 2026-11-14 from the
#: release API's `digest` field and spot-checked locally (win-cpu-x64 hashed and
#: `gh attestation verify --repo ggml-org/llama.cpp` passed; a one-byte-appended copy
#: was refused with 404 no attestation). llama.cpp publishes no checksum files.
LLAMACPP_ASSET_SHA256 = {
    "llama-b12359-bin-win-cpu-x64.zip":
        "837c1655e87df3b66989f4be33a792a1399c785bf259038dc75c900096683e69",
    "llama-b12359-bin-win-cpu-arm64.zip":
        "d27564c754478d2832789dfcebfc5ace018e36a224c41d810b7cbc1ba8243ec0",
    "llama-b12359-bin-win-cuda-12.4-x64.zip":
        "e9c0abf442e8339c06728366c1ad2c711332f9939c0c00603fb75d85fd44c914",
    "llama-b12359-bin-win-cuda-13.5-x64.zip":
        "1de9ca1ff408d6e348ea0007c6880ad2393311a02e7799bcde26dc16daef03dd",
    "llama-b12359-bin-win-cuda-13.5-arm64.zip":
        "f40398808e74b88c3ccee904824667ef9825692843533e7fc22881ab2e4de9da",
    "llama-b12359-bin-win-vulkan-x64.zip":
        "e8d18c6e4210cca87e7307c2ea78363ac8d158e4e1397358ec96ab70b53a0d5e",
    "llama-b12359-bin-win-vulkan-arm64.zip":
        "62cd50089cffdd825524a91c5a8819041eb75d8e2beacd6eca68194dba50574f",
    "cudart-llama-bin-win-cuda-12.4-x64.zip":
        "8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6",
    "cudart-llama-bin-win-cuda-13.5-x64.zip":
        "c2bf4cc202bfbaaa7a0b75f5082457c3811326947bb216059b72839d844e9cba",
    "cudart-llama-bin-win-cuda-13.5-arm64.zip":
        "f89e7b2457f627d052dd99f42205ddfd01964454809754cdc649cffc74320dca",
    "llama-b12359-bin-ubuntu-x64.tar.gz":
        "0bc1f091e8916102b6d8f2cf944233a620e90a0f856c72d0ce41150c65c2e72e",
    "llama-b12359-bin-ubuntu-arm64.tar.gz":
        "dc7aa17a67884619b7223870aca9fd6addbc01717713b04a714add1c31137359",
    "llama-b12359-bin-ubuntu-vulkan-x64.tar.gz":
        "19b60f00395a3f4954e46a5037695bc1d843404fc9d3124f82a612ecd8fbe9f0",
    "llama-b12359-bin-ubuntu-vulkan-arm64.tar.gz":
        "3f8ae812a58ac92e5a596ca9fbc988f52854d147c5a7fe1264dddc90c1d085b4",
    "llama-b12359-bin-ubuntu-cuda-12.8-x64.tar.gz":
        "50c937bec5bbd9f74c99138034f7403283ee21f1943f2429d7b1e4c079eafc11",
    "llama-b12359-bin-ubuntu-cuda-13.5-x64.tar.gz":
        "9440f417615bed0e191acef03bff0249117d2be74335358265a6d28475a9baf0",
    "llama-b12359-bin-ubuntu-cuda-13.5-arm64.tar.gz":
        "e12fd3ca9a599349cac5ec767825e17f8cab9dc2dab8d8e5b85d50ce21ef6d7d",
    "cudart-llama-b12359-bin-ubuntu-cuda-12.8-x64.tar.gz":
        "75a12d227f44a391608992329241765343bd143ee9445b90dc62e154ee726e5d",
    "cudart-llama-b12359-bin-ubuntu-cuda-13.5-x64.tar.gz":
        "976a9146bb8a487a6ea701224d7fb14b05e494ab3c8f5c1799ffc4e5805d640c",
    "cudart-llama-b12359-bin-ubuntu-cuda-13.5-arm64.tar.gz":
        "998f62318999710d398dad40821d1d037731f360791e41628d9dfcde207909d1",
    "llama-b12359-bin-macos-arm64.tar.gz":
        "82b00abc740160e1b9980e6cc79c117345fa34af058c80e6c0a69aa8ddccde75",
    "llama-b12359-bin-macos-x64.tar.gz":
        "25320d529077ef5a3d16e7b5da26438f221d88c8c0930a32b0c79457f5eede56",
}
HF_RESOLVE_BASE = "https://huggingface.co/{repo}/resolve/main/{filename}"

# Quant catalog with approximate sizes (orchestrator 8B; v18 publishes Q8_0 + Q4_K_M)
#
# Q8_0 IS THE DEFAULT wherever it fits (owner decision 2026-10-05): pick_quant() walks
# largest-first, so it lands on Q8_0 whenever the memory pool allows and only drops to a
# smaller quant on a device that cannot fit it. Evidence, experiment
# run_e18eab0164e74e0b (v18 orchestrator on llama.cpp vs the f16 reference): Q8_0 PASS
# top-1 agreement 0.9976, exact 0.9375, 54 tok/s; Q4_K_M FAIL top-1 0.9598, exact
# 0.8125, 83 tok/s; f16 32.5 tok/s. `--quant Q4_K_M` stays available for small devices.
# Q8_0 size: the v18 artifact measures 8,709,518,176 B (~8.7 GB); Q4_K_M ~5.0 GB.
QUANTS = {
    "Q3_K_M": {"size_gb": 4.0, "ram_gb": 5.0, "quality": "OK for orchestrator-only"},
    "Q4_K_M": {"size_gb": 5.0, "ram_gb": 6.0, "quality": "Small devices (failed f16 parity)"},
    "Q5_K_M": {"size_gb": 5.7, "ram_gb": 7.0, "quality": "Higher fidelity"},
    "Q6_K":   {"size_gb": 6.6, "ram_gb": 8.0, "quality": "Near-lossless"},
    "Q8_0":   {"size_gb": 8.7, "ram_gb": 10.0, "quality": "Default — passed f16 parity"},
}

AITHER_HOME = Path.home() / ".aither"
LLAMACPP_DIR = AITHER_HOME / "llamacpp"
MODELS_DIR = AITHER_HOME / "models"
LOG_DIR = AITHER_HOME / "logs"
CONFIG_PATH = AITHER_HOME / "config.json"


# ---------------------------------------------------------------------------
# Accelerator detection
# ---------------------------------------------------------------------------

@dataclass
class AccelInfo:
    kind: str = "cpu"   # cuda | vulkan | metal | cpu
    name: str = "Unknown"
    vram_gb: float = 0.0
    ram_gb: float = 0.0
    cuda_version: str = ""
    os_family: str = ""  # windows | linux | macos
    arch: str = ""       # x64 | arm64
    notes: list = field(default_factory=list)


def _run(cmd: list[str], timeout: int = 8) -> Optional[str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def _detect_ram_gb() -> float:
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        return int(line.split()[1]) / (1024 * 1024)
        elif sys.platform == "darwin":
            out = _run(["sysctl", "-n", "hw.memsize"])
            return int(out) / (1024 ** 3) if out else 0.0
        elif sys.platform == "win32":
            # GlobalMemoryStatusEx via ctypes — NOT `wmic`, which Windows 11 has
            # REMOVED. The wmic call returned nothing on a current Windows box and
            # the failure was swallowed into the 0.0 below, which is not a visible
            # error: it silently makes pick_quant() compute a pool of zero, so a
            # CPU/Vulkan box picks the smallest quant no matter how much RAM it has.
            # Measured 2026-08-13 on Windows 11 26200: detect_accel() reported
            # ram_gb=0.0 on a machine with plenty.
            import ctypes

            class _MemStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemStatus()
            status.dwLength = ctypes.sizeof(_MemStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return status.ullTotalPhys / (1024 ** 3)
    except Exception:  # noqa: BLE001 — best-effort probe; 0.0 is the documented miss
        pass
    return 0.0


def detect_accel() -> AccelInfo:
    info = AccelInfo(ram_gb=_detect_ram_gb())

    if sys.platform == "win32":
        info.os_family = "windows"
    elif sys.platform == "darwin":
        info.os_family = "macos"
    else:
        info.os_family = "linux"

    info.arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"

    # macOS / Apple Silicon -> Metal
    if info.os_family == "macos" and info.arch == "arm64":
        chip = _run(["sysctl", "-n", "machdep.cpu.brand_string"]) or "Apple Silicon"
        info.kind = "metal"
        info.name = chip
        info.vram_gb = info.ram_gb  # unified memory
        return info

    # NVIDIA -> CUDA
    if shutil.which("nvidia-smi"):
        out = _run(["nvidia-smi", "--query-gpu=name,memory.total",
                    "--format=csv,noheader,nounits"])
        if out:
            best_vram = 0
            best_name = "NVIDIA GPU"
            for line in out.splitlines():
                parts = [p.strip() for p in line.split(",")]
                vram = int(float(parts[1])) if len(parts) > 1 else 0
                if vram > best_vram:
                    best_vram = vram
                    best_name = parts[0]
            cuda_ver = ""
            smi_out = _run(["nvidia-smi"])
            if smi_out:
                m = re.search(r"CUDA Version:\s*([\d.]+)", smi_out)
                if m:
                    cuda_ver = m.group(1)
            info.kind = "cuda"
            info.name = best_name
            info.vram_gb = best_vram / 1024
            info.cuda_version = cuda_ver
            return info

    # AMD ROCm -> Vulkan (llama.cpp ROCm builds exist but Vulkan is more portable)
    if shutil.which("rocm-smi") or shutil.which("rocminfo"):
        info.kind = "vulkan"
        info.name = "AMD GPU"
        info.notes.append("AMD detected — using Vulkan build")
        # Read the card's real capacity. Without this the branch returned with
        # vram_gb still 0.0, and `pick_quant` then took its "vulkan with under
        # 2GB" path and sized the quant from SYSTEM RAM -- so a 24GB card was
        # never once asked how much memory it had. It happens not to change the
        # answer for the quant table as it stands (every entry fits a 32GB
        # half-RAM pool), which is exactly why it went unnoticed; on an 8GB card
        # with 64GB of RAM it picks a quant that cannot fit on the GPU.
        smi = _run(["rocm-smi", "--showmeminfo", "vram", "--csv"])
        if smi:
            best_mb = 0.0
            for line in smi.splitlines():
                if "total" not in line.lower():
                    continue
                for tok in re.findall(r"(\d{4,})", line):
                    val = float(tok)
                    mb = val / (1024 * 1024) if val > 1_000_000 else val
                    best_mb = max(best_mb, mb)
            if best_mb > 0:
                info.vram_gb = best_mb / 1024
                info.name = f"AMD GPU ({info.vram_gb:.0f}GB)"
        return info

    # Intel Arc / iGPU on Windows -> Vulkan
    if info.os_family == "windows":
        # dxdiag check for Intel Arc / Iris Xe
        gpu_check = _run(["powershell", "-NoProfile", "-Command",
                          "Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name"])
        if gpu_check:
            names = gpu_check.strip().split("\n")
            for n in names:
                n_clean = n.strip()
                if any(x in n_clean.lower() for x in ("arc", "iris", "intel", "radeon", "amd")):
                    info.kind = "vulkan"
                    info.name = n_clean
                    info.notes.append("Using Vulkan build for non-NVIDIA GPU")
                    return info

    # Linux Intel Arc -> Vulkan (vulkaninfo present)
    if shutil.which("vulkaninfo"):
        info.kind = "vulkan"
        info.name = "Vulkan-capable GPU"
        return info

    info.kind = "cpu"
    info.name = platform.processor() or "CPU"
    return info


# ---------------------------------------------------------------------------
# Quantization selection
# ---------------------------------------------------------------------------

def pick_quant(vram_gb: float, ram_gb: float, accel_kind: str = "cuda") -> str:
    """Pick the largest quant that fits in available accelerator memory."""
    # For CPU/Vulkan-on-iGPU, we use system RAM as the memory pool
    if accel_kind in ("cpu", "vulkan") and vram_gb < 2:
        pool_gb = ram_gb * 0.5  # leave half RAM for OS + apps
    elif accel_kind == "metal":
        pool_gb = ram_gb * 0.6  # macOS unified memory, generous
    else:
        pool_gb = vram_gb * 0.85  # leave headroom for KV cache

    # Pick largest quant whose RAM estimate fits
    for q in ("Q8_0", "Q6_K", "Q5_K_M", "Q4_K_M", "Q3_K_M"):
        if QUANTS[q]["ram_gb"] <= pool_gb:
            return q
    return "Q3_K_M"  # fallback — smallest


# ---------------------------------------------------------------------------
# llama.cpp binary acquisition
# ---------------------------------------------------------------------------

#: Archive suffixes llama.cpp ships. Windows is .zip; Linux and macOS moved to
#: .tar.gz. A zip-only filter silently excluded both before scoring.
_ARCHIVE_SUFFIXES = (".zip", ".tar.gz")

#: Every accelerator/variant token llama.cpp puts in an asset name. The plain
#: CPU build carries NONE of these, so 'is this the CPU build' is decided by
#: their ABSENCE -- there is no `-cpu-` token on Linux to look for.
_ACCEL_TOKENS = ("cuda", "vulkan", "rocm", "sycl", "openvino", "opencl", "hip",
                 "metal", "cudart", "xcframework", "-ui")


def _is_archive(name: str) -> bool:
    return any(name.endswith(s) for s in _ARCHIVE_SUFFIXES)


def _is_plain_cpu_build(name: str) -> bool:
    """`llama-bNNN-bin-<os>-<arch>.<ext>` with no accelerator token at all."""
    return not any(tok in name for tok in _ACCEL_TOKENS)


def _version_tuple(text: str) -> Optional[tuple]:
    m = re.search(r"(\d+)(?:\.(\d+))?", text or "")
    return (int(m.group(1)), int(m.group(2) or 0)) if m else None


def _cuda_toolkit_score(name: str, driver_cuda: str) -> int:
    """Rank CUDA builds by whether this driver can load them.

    v1 ships cuda-12.x AND cuda-13.5 builds per OS. A toolkit newer than the
    driver's `CUDA Version` cannot initialise, and ggml then falls back to the
    CPU backend with no error (the same silent shape as the missing cudart
    below). So: the newest toolkit the driver supports wins; one it does not
    support is still a candidate (better than nothing) but always loses; with
    no driver version known, the OLDEST toolkit wins because it loads on more
    drivers. The old `cu12` bonus never matched an asset name (`cuda-12.4`).
    """
    tk = _version_tuple(name.split("cuda", 1)[-1]) if "cuda" in name else None
    if tk is None:
        return 0
    drv = _version_tuple(driver_cuda)
    if drv is None:
        return 50 - tk[0]
    if tk <= drv:
        return 50 + tk[0]
    return -50


def _pick_release_asset(assets: list, accel: AccelInfo) -> Optional[str]:
    """Pick the right llama.cpp release asset for this platform/accelerator.

    Asset naming (live, b10588):
      llama-b10588-bin-win-cuda-12.4-x64.zip
      llama-b10588-bin-win-cpu-x64.zip          <- Windows CPU HAS a tag
      llama-b10588-bin-ubuntu-vulkan-x64.tar.gz
      llama-b10588-bin-ubuntu-x64.tar.gz        <- Linux CPU has NO tag
      llama-b10588-bin-macos-arm64.tar.gz
    """
    os_tag = {"windows": "win", "linux": "ubuntu", "macos": "macos"}.get(
        accel.os_family, "ubuntu")
    arch = (accel.arch or "x64").lower()

    # macOS ships one build per arch (Metal is built in); match on arch only.
    if accel.os_family == "macos":
        for a in assets:
            name = a.get("name", "").lower()
            if "macos" in name and arch in name and _is_archive(name) \
                    and "xcframework" not in name:
                return a.get("browser_download_url")
        return None

    candidates = []
    for a in assets:
        name = a.get("name", "").lower()
        if not _is_archive(name):
            continue
        if not name.startswith("llama-") or os_tag not in name:
            continue
        if "cudart" in name or name.endswith("-ui.tar.gz"):
            continue  # runtime DLLs and the web UI are not the server
        if arch not in name:
            continue
        score = 0
        if accel.kind == "cpu":
            # Either an explicit -cpu- build (Windows) or the untagged plain
            # build (Linux). Both are the CPU build; neither name looks like
            # the other.
            if "-cpu-" in name or _is_plain_cpu_build(name):
                score = 100
        else:
            if accel.kind in name:
                score = 100
                if accel.kind == "cuda":
                    score += _cuda_toolkit_score(name, accel.cuda_version)
        if score:
            candidates.append((score, a.get("browser_download_url")))

    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1]

    # Accelerator requested but no such build: fall back to the CPU build for
    # this OS rather than failing. A slow model beats no model, and the
    # caller prints what it picked.
    for a in assets:
        name = a.get("name", "").lower()
        if (_is_archive(name) and name.startswith("llama-") and os_tag in name
                and arch in name and "cudart" not in name
                and ("-cpu-" in name or _is_plain_cpu_build(name))):
            return a.get("browser_download_url")
    return None

def verify_sha256(path: Path, expected: str, label: str = "artifact") -> bool:
    """Verify a downloaded artifact against an expected sha256. Fail closed.

    The vendored ODS catalog pins `gguf_sha256` for 49 of its 52 models. Carrying
    those pins and never checking them is a silent no-op: the integrity guarantee
    reads as present while nothing enforces it. A mismatching file is DELETED, so
    a corrupted or substituted download can never be picked up by the >100MB
    "looks like a real model" size check on the next run.

    An empty/absent `expected` returns True with a warning — the catalog genuinely
    has no pin for 3 multi-part models, and refusing those would break installs
    that upstream supports.
    """
    if not expected:
        print(f"  WARNING: no sha256 pin for {label}; integrity NOT verified")
        return True
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
    except OSError as e:
        print(f"  ERROR: cannot hash {path}: {e}", file=sys.stderr)
        return False
    actual = h.hexdigest()
    if actual == expected.strip().lower():
        print(f"  sha256 OK: {label} ({actual[:16]}...)")
        return True
    print(
        f"  ERROR: sha256 MISMATCH for {label}\n"
        f"    expected {expected}\n"
        f"    actual   {actual}\n"
        f"  Deleting the file; refusing to use an unverified model artifact.",
        file=sys.stderr,
    )
    path.unlink(missing_ok=True)
    return False


def _gh_attestation_verify(path: Path) -> Optional[bool]:
    """`gh attestation verify <file> --repo ggml-org/llama.cpp`.

    None when gh is not installed (the caller then relies on the sha256 pin);
    True/False otherwise. A file whose digest has no attestation answers
    `HTTP 404` and exits 1 -- measured on a one-byte-appended b12359 zip.
    """
    gh = shutil.which("gh")
    if not gh:
        return None
    try:
        proc = subprocess.run(
            [gh, "attestation", "verify", str(path), "--repo", LLAMACPP_REPO],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=180)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"  WARNING: gh attestation verify could not run: {e}", file=sys.stderr)
        return False
    if proc.returncode == 0:
        print(f"  attestation OK: {path.name} was built by {LLAMACPP_REPO} CI")
        return True
    tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or ["no output"]
    print(f"  WARNING: gh attestation verify failed for {path.name}: {tail[0]}",
          file=sys.stderr)
    return False


def verify_llamacpp_asset(path: Path, asset_name: str, tag: str = "") -> bool:
    """Verify a llama.cpp release archive BEFORE it is extracted. Fail closed.

    llama.cpp ships no checksum files; it does publish a GitHub artifact
    attestation for every asset. Order of trust:
      1. the sha256 we RECORDED for the pinned tag -- a mismatch deletes the file;
      2. `gh attestation verify` when gh is on PATH (both run when both exist);
      3. no pin (AITHER_LLAMACPP_TAG override) -> the attestation is REQUIRED.
    """
    tag = tag or LLAMACPP_RELEASE_TAG
    pin = LLAMACPP_ASSET_SHA256.get(asset_name, "") if tag == LLAMACPP_PINNED_TAG else ""
    if pin and not verify_sha256(path, pin, asset_name):
        return False
    attested = _gh_attestation_verify(path)
    if pin:
        if attested is None:
            print("  (gh not installed: the recorded sha256 pin is the integrity check)")
        elif attested is False:
            print("  NOTE: attestation not confirmed, but the recorded sha256 pin "
                  "matched -- accepting the pinned artifact")
        return True
    if attested:
        return True
    print(f"  ERROR: {asset_name} (tag {tag}) has no recorded sha256 pin and no "
          f"verified attestation{' (gh not installed)' if attested is None else ''}.\n"
          f"  Refusing an unverified llama.cpp binary. Install gh and `gh auth login`, "
          f"or unset AITHER_LLAMACPP_TAG to use the pinned {LLAMACPP_RELEASE_NAME} "
          f"build ({LLAMACPP_PINNED_TAG}).", file=sys.stderr)
    path.unlink(missing_ok=True)
    return False


def _download(
    url: str, dest: Path, label: str = "download", expected_sha256: str = "",
    verifier=None,
) -> bool:
    """Download `url` to `dest`, then verify it.

    `verifier(dest) -> bool` replaces the sha256 check when given (llama.cpp
    archives use verify_llamacpp_asset: pin + attestation).
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"  Downloading {label}: {url}")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "AitherADK-LocalOrchestrator/1.0"})
        with urllib.request.urlopen(req, timeout=60, context=urllib_context()) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            written = 0
            chunk = 256 * 1024
            with open(dest, "wb") as f:
                while True:
                    data = resp.read(chunk)
                    if not data:
                        break
                    f.write(data)
                    written += len(data)
                    if total:
                        pct = (written / total) * 100
                        print(f"\r    {pct:5.1f}%  ({written / 1e6:.1f} / {total / 1e6:.1f} MB)",
                              end="", flush=True)
            print()
        if verifier is not None:
            return bool(verifier(dest))
        return verify_sha256(dest, expected_sha256, label)
    except Exception as e:
        print(f"  ERROR: download failed: {e}", file=sys.stderr)
        return False


_RELEASE_MARKER = "LLAMACPP_RELEASE"


def _installed_release_tag() -> str:
    try:
        return (LLAMACPP_DIR / _RELEASE_MARKER).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _write_installed_release_tag(tag: str) -> None:
    try:
        (LLAMACPP_DIR / _RELEASE_MARKER).write_text(tag + "\n", encoding="utf-8")
    except OSError as e:
        # Only the "which build is installed" note depends on it; the install stands.
        print(f"  WARNING: could not record the installed llama.cpp build: {e}",
              file=sys.stderr)


def _extract(archive: Path, dest: Path, flatten: bool = False) -> None:
    """Extract a .zip / .tar.gz into dest; `flatten` drops member directories."""
    import tarfile
    import zipfile
    dest.mkdir(parents=True, exist_ok=True)
    if archive.name.endswith(".tar.gz"):
        with tarfile.open(archive, "r:gz") as tf:
            members = None
            if flatten:
                members = [m for m in tf.getmembers() if not m.isdir()]
                for m in members:
                    m.name = Path(m.name).name
            kwargs = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
            tf.extractall(dest, members=members, **kwargs)
        return
    import stat as _stat
    base_real = os.path.realpath(str(dest))
    with zipfile.ZipFile(archive) as z:
        infos = z.infolist()
        for info in infos:
            name = info.filename
            if _stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(f"Refusing symlink member in archive: {name!r}")
            if (
                "\x00" in name
                or name.startswith(("/", "\\"))
                or "\\" in name
                or os.path.isabs(name)
                or ".." in Path(name).parts
            ):
                raise ValueError(f"Unsafe path in archive: {name!r}")
            target_real = os.path.realpath(os.path.join(base_real, name))
            if not (target_real == base_real or target_real.startswith(base_real + os.sep)):
                raise ValueError(f"Archive member escapes destination: {name!r}")
        if not flatten:
            z.extractall(dest)
            return
        for info in infos:
            if info.is_dir():
                continue
            leaf = Path(info.filename).name
            if not leaf or leaf in (".", "..") or "\x00" in leaf:
                raise ValueError(f"Unsafe flattened filename in archive: {info.filename!r}")
            with z.open(info) as src, open(dest / leaf, "wb") as out:
                shutil.copyfileobj(src, out)


def _pick_cudart_asset(assets: list, accel: AccelInfo, server_asset: str) -> Optional[dict]:
    """The cudart archive for THIS os/arch, exact toolkit version preferred.

    The old loop took the first cudart asset of any OS/arch as its fallback, so
    a Windows x64 box could be handed the arm64 runtime.
    """
    os_tag = {"windows": "win", "linux": "ubuntu"}.get(accel.os_family, "ubuntu")
    arch = (accel.arch or "x64").lower()
    want = re.search(r"cuda-([\d.]+)-", server_asset.lower())
    best = None
    for a in assets:
        name = a.get("name", "").lower()
        if "cudart" not in name or f"-{os_tag}-" not in name or f"-{arch}." not in name:
            continue
        if want and f"cuda-{want.group(1)}-" in name:
            return a
        best = best or a
    return best


def _install_cudart(release: dict, accel: AccelInfo, server_asset: str, bin_dir: Path) -> None:
    lib_glob = "cudart64*.dll" if accel.os_family == "windows" else "libcudart.so*"
    cudart = _pick_cudart_asset(release.get("assets", []), accel, server_asset)
    if cudart:
        name = cudart.get("name", "")
        archive = LLAMACPP_DIR / name
        if _download(cudart.get("browser_download_url", ""), archive, "CUDA runtime",
                     verifier=lambda p: verify_llamacpp_asset(p, name)):
            try:
                _extract(archive, bin_dir, flatten=True)
                archive.unlink(missing_ok=True)
            except Exception as e:
                print(f"  WARNING: cudart extract failed ({e}) -- server will "
                      f"run CPU-only until {lib_glob} is placed beside it",
                      file=sys.stderr)
    if not list(bin_dir.glob(lib_glob)):
        print(f"  WARNING: CUDA build without {lib_glob} -- llama-server "
              "will SILENTLY run CPU-only. Extract the matching cudart-llama-*-cuda "
              f"archive from release {LLAMACPP_RELEASE_TAG} into {bin_dir}",
              file=sys.stderr)


def install_llamacpp(accel: AccelInfo, dry_run: bool = False) -> Optional[Path]:
    """Download + extract llama.cpp; return path to llama-server binary."""
    binary_name = "llama-server.exe" if accel.os_family == "windows" else "llama-server"
    existing = list(LLAMACPP_DIR.rglob(binary_name)) if LLAMACPP_DIR.exists() else []
    if existing:
        print(f"  Found existing llama-server: {existing[0]}")
        installed = _installed_release_tag()
        if installed != LLAMACPP_RELEASE_TAG:
            # Not replaced in place: the running service holds the binary open
            # (Windows refuses the overwrite) and a MAJOR bump changes flags.
            print(f"  NOTE: it is build {installed or 'unknown (pre-pin install)'}; "
                  f"the pinned build is {LLAMACPP_RELEASE_NAME} ({LLAMACPP_RELEASE_TAG}). "
                  f"Stop the service and delete {LLAMACPP_DIR} to move to it.")
        return existing[0]

    if dry_run:
        print(f"  [DRY] Would download llama.cpp {LLAMACPP_RELEASE_TAG} for "
              f"{accel.os_family}/{accel.kind}")
        return LLAMACPP_DIR / binary_name

    LLAMACPP_DIR.mkdir(parents=True, exist_ok=True)

    pinned = LLAMACPP_RELEASE_TAG == LLAMACPP_PINNED_TAG
    print(f"  Fetching pinned llama.cpp release {LLAMACPP_RELEASE_TAG} "
          f"({LLAMACPP_RELEASE_NAME if pinned else 'operator override'})...")
    try:
        req = urllib.request.Request(LLAMACPP_RELEASES_API,
                                     headers={"User-Agent": "AitherADK/1.0",
                                              "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=15, context=urllib_context()) as resp:
            release = json.loads(resp.read())
        if not any(a.get("name", "").startswith("llama-") and "-bin-" in a.get("name", "")
                   for a in release.get("assets", [])):
            # A semver tag (v1.0.0) carries no binaries -- only its bNNNNN twin does.
            print(f"  ERROR: release {LLAMACPP_RELEASE_TAG} carries no server build "
                  f"(a vX.Y.Z tag has none; use its bNNNNN nightly)", file=sys.stderr)
            return None
        print(f"  Release: {release.get('tag_name')}")
    except Exception as e:
        print(f"  ERROR: GitHub API failed: {e}", file=sys.stderr)
        return None

    asset_url = _pick_release_asset(release.get("assets", []), accel)
    # SAY when the accelerator the user has is not the build they got (e.g. a ROCm
    # box mapped to vulkan on an OS with no vulkan build). The CPU fallback is
    # right, but reads as 'my GPU is not being used' unless it is stated here,
    # where the decision was made.
    if asset_url and accel.kind != "cpu" and accel.kind not in asset_url.lower():
        print(f"  NOTE: no {accel.kind} build for {accel.os_family}; using the CPU "
              f"build. For GPU, install a vulkan-capable driver or build "
              f"llama.cpp from source.")
    if not asset_url:
        print(f"  ERROR: no matching llama.cpp build for "
              f"{accel.os_family}/{accel.kind}/{accel.arch}", file=sys.stderr)
        return None

    asset_name = asset_url.rsplit("/", 1)[-1]
    archive = LLAMACPP_DIR / asset_name
    if not _download(asset_url, archive, "llama.cpp",
                     verifier=lambda p: verify_llamacpp_asset(p, asset_name)):
        return None

    print("  Extracting...")
    try:
        # .zip on Windows, .tar.gz on Linux and macOS. zipfile alone meant a
        # correctly chosen Linux asset still failed here, one step after the
        # matcher was fixed -- the fourth bug hiding behind the third.
        _extract(archive, LLAMACPP_DIR)
        archive.unlink(missing_ok=True)
    except Exception as e:
        print(f"  ERROR: extract failed: {e}", file=sys.stderr)
        return None

    found = list(LLAMACPP_DIR.rglob(binary_name))
    if not found:
        print("  ERROR: llama-server binary not found after extract", file=sys.stderr)
        return None

    # A CUDA build ships WITHOUT the CUDA runtime -- the release has a separate
    # cudart-llama-*-cuda-* archive (Windows zip; Linux tar.gz since v1 ships Linux
    # CUDA builds). Without it ggml-cuda fails to load and llama-server SILENTLY
    # runs CPU-only: measured 2026-08-09, Bonsai-27B at 3.85 tok/s on a 32GB-VRAM
    # box, healthy and error-free. The runtime goes BESIDE the binary: the v1
    # Linux tarball nests everything under llama-bNNNNN/.
    if "cuda" in asset_name.lower() and accel.os_family in ("windows", "linux"):
        _install_cudart(release, accel, asset_name, found[0].parent)

    _write_installed_release_tag(LLAMACPP_RELEASE_TAG)

    # Mark executable on POSIX
    if accel.os_family != "windows":
        try:
            os.chmod(found[0], 0o755)
        except Exception:
            pass

    print(f"  llama-server installed: {found[0]}")
    return found[0]


# ---------------------------------------------------------------------------
# GGUF model download
# ---------------------------------------------------------------------------

def v18_file_for_quant(quant: str) -> tuple:
    """Map a fit-based quant choice onto the v18 artifact that serves it.

    Returns (filename, actual_quant). The v18 build is published at Q8_0 and
    Q4_K_M only, so every quant below Q8_0 resolves to the v18 Q4_K_M -- the
    small-device option. The caller announces a substitution.
    """
    from adk.models import mirror

    filename = mirror.V18_ORCHESTRATOR_FILES.get(quant)
    if filename:
        return filename, quant
    return mirror.V18_SMALL_DEVICE_ORCHESTRATOR_FILE, "Q4_K_M"


def install_v18_model(quant: str, dry_run: bool = False) -> tuple:
    """Download the v18 orchestrator GGUF for `quant` from the weights mirror.

    Reuses adk.models.mirror's resumable download and its catalogue size/sha256
    verification -- there is no second downloader here.

    Args:
        quant: The fit-based pick from pick_quant() (or --quant).
        dry_run: Report the file that would be fetched; download nothing.

    Returns:
        (path, actual_quant); path is None when the download or verification failed.
    """
    from adk.models import mirror

    filename, actual = v18_file_for_quant(quant)
    if actual != quant:
        print(f"  NOTE: the v18 orchestrator ships Q8_0 and Q4_K_M only; "
              f"{quant} -> {actual}")
    entry = mirror.CATALOG[filename]
    dest = MODELS_DIR / filename
    if dest.exists() and dest.stat().st_size == entry.approx_size_bytes:
        print(f"  Found existing model: {dest} ({dest.stat().st_size / 1e9:.2f} GB)")
        return dest, actual
    url = f"{mirror.MIRROR_BASE_URL}/{filename}"
    if dry_run:
        print(f"  [DRY] Would download {url}")
        return dest, actual
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    print(f"  Downloading {filename} ({entry.approx_size_bytes / 1e9:.2f} GB): {url}")
    # Unlimited rate: the mirror client's 256 KB/s default is for background
    # prefetch; at that pace the 8.7 GB Q8_0 would take ~9.5 hours to install.
    try:
        mirror.MirrorClient(rate_limit_bytes_per_sec=0).download(filename, str(dest))
    except mirror.MirrorError as e:
        print(f"  ERROR: v18 orchestrator download failed: {e}", file=sys.stderr)
        print("  Re-run to resume, or pass --model-repo "
              f"{DEFAULT_MODEL_REPO} for the upstream conversion.", file=sys.stderr)
        return None, actual
    return dest, actual


def catalog_sha256_for(filename: str) -> str:
    """Look up the vendored ODS catalog's sha256 pin for a GGUF filename.

    Returns "" when the catalog is unavailable or the file is not a catalog model
    (this module must keep working for arbitrary HF repos, and it is pure-stdlib
    by contract, so adk.ods is imported lazily and best-effort).

    This lookup is what makes the pins actually load-bearing. Adding an
    `expected_sha256` parameter and leaving every caller to pass it would have
    been inert plumbing — nothing did.
    """
    try:
        from adk.ods import OdsResolver
    except Exception:
        return ""
    try:
        for model in OdsResolver().catalog.get("models", []):
            if model.get("gguf_file") == filename:
                return str(model.get("gguf_sha256") or "")
    except Exception as e:  # catalog missing/corrupt must not block an install
        print(f"  WARNING: ODS catalog unavailable for sha256 lookup: {e}")
    return ""


def _hf_list_gguf_files(repo: str, hf_token: str = "") -> Optional[list]:
    """The repo's REAL .gguf filenames, from the HF API. None if unreachable.

    None (not []) on failure, deliberately: 'the API is down' and 'the repo
    has no GGUFs' need different fallbacks. The first retries with guessed
    names; the second moves to the next repo."""
    url = f"https://huggingface.co/api/models/{repo}"
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "AitherADK/1.0",
            **({"Authorization": f"Bearer {hf_token}"} if hf_token else {}),
        })
        with urllib.request.urlopen(req, timeout=20, context=urllib_context()) as resp:
            data = json.loads(resp.read())
    except Exception:
        return None
    return [s.get("rfilename", "") for s in data.get("siblings", [])
            if s.get("rfilename", "").endswith(".gguf")]


def _resolve_gguf(files: list, quant: str) -> tuple:
    """(filename, actual_quant) from real filenames, or (None, None).

    Case-insensitive on purpose: MaziyarPanahi writes `.Q6_K.gguf`, Mungert
    writes `-q8_0.gguf`, and a case-exact match sees only one of them.
    Excludes imatrix/bf16/f16-only artifacts, which contain no usable quant
    for a plain llama-server run."""
    def hit(q: str) -> Optional[str]:
        ql = q.lower()
        for f in files:
            fl = f.lower()
            if "imatrix" in fl:
                continue
            if ql in fl:
                return f
        return None

    found = hit(quant)
    if found:
        return found, quant
    for q in QUANT_FALLBACK_LADDER:
        if q.lower() == quant.lower():
            continue
        found = hit(q)
        if found:
            return found, q
    return None, None


def install_model(
    repo: str, quant: str, dry_run: bool = False, expected_sha256: str = ""
) -> Optional[Path]:
    """Download the requested quant GGUF from HuggingFace; return path to file.

    Args:
        expected_sha256: sha256 pin for the artifact, e.g. from the vendored ODS
            catalog (`ModelRecord.gguf_sha256`). When supplied, a mismatching
            download is deleted and treated as a failure. Empty means unpinned
            (3 of the 52 catalog models are multi-part and carry no single hash).
    """
    # Kimi-K3 dispatch: multi-shard vision model requires dedicated provisioner
    if "kimi-k3" in repo.lower():
        raise NotImplementedError(
            f"Kimi-K3 model '{repo}' requires multi-shard download. "
            "Use adk.unsloth_gguf_download or the upcoming "
            "'adk mesh serve kimi-k3' surface instead."
        )

    if not dry_run:
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
    hf_token = os.environ.get("HF_TOKEN", "")

    # ASK, do not guess. The guessed-convention approach shipped three
    # spellings of a filename for a repo that did not exist, and real
    # uploaders disagree with each other anyway (dot vs dash, upper vs
    # lower). The API returns what is actually there; the wanted quant is
    # matched against that, with a downward ladder when it is absent --
    # announced, because a silent substitution reads as 'wrong model'.
    candidates = []
    files = _hf_list_gguf_files(repo, hf_token)
    if files:
        resolved, actual = _resolve_gguf(files, quant)
        if resolved:
            if actual != quant:
                print(f"  NOTE: {repo} has no {quant}; using {actual} instead")
            candidates = [resolved]
        else:
            print(f"  NOTE: {repo} exists but ships no usable quant")
    elif files is None:
        print(f"  NOTE: HF API unreachable for {repo}; falling back to "
              f"guessed filenames")

    if not candidates:
        # The API said nothing usable, or was unreachable: the old guesses,
        # covering the dot AND dash conventions this time.
        repo_short = repo.split("/")[-1].replace("-GGUF", "")
        candidates = [
            f"{repo_short}-{quant}.gguf",
            f"{repo_short}.{quant}.gguf",
            f"{repo_short.lower()}-{quant.lower()}.gguf",
            f"{repo_short.replace('_', '-')}-{quant}.gguf",
        ]

    for filename in candidates:
        dest = MODELS_DIR / filename
        if dest.exists() and dest.stat().st_size > 100 * 1024 * 1024:  # >100MB sanity
            print(f"  Found existing model: {dest} ({dest.stat().st_size / 1e9:.2f} GB)")
            return dest

    if dry_run:
        print(f"  [DRY] Would download {repo} {quant}")
        return MODELS_DIR / candidates[0]

    # Try each candidate filename
    last_err = None
    for filename in candidates:
        url = HF_RESOLVE_BASE.format(repo=repo, filename=filename)
        dest = MODELS_DIR / filename
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "AitherADK/1.0",
                **({"Authorization": f"Bearer {hf_token}"} if hf_token else {}),
            })
            # HEAD-style: try to download. urllib doesn't HEAD cleanly across mirrors, just GET.
            print(f"  Trying: {url}")
            # Explicit pin wins; otherwise resolve it from the vendored catalog so
            # catalog models are verified without every caller having to opt in.
            pin = expected_sha256 or catalog_sha256_for(filename)
            if _download(url, dest, f"{quant} GGUF", expected_sha256=pin):
                if dest.stat().st_size > 100 * 1024 * 1024:
                    return dest
                else:
                    dest.unlink(missing_ok=True)
                    last_err = "file too small (likely 404 HTML)"
            else:
                # _download() now also returns False on a sha256 mismatch, and has
                # already deleted the bad file — do not fall through to the size check.
                last_err = "download failed or failed integrity verification"
        except Exception as e:
            last_err = str(e)
            continue

    print(f"  ERROR: could not download {quant} from {repo}: {last_err}", file=sys.stderr)
    print(f"  Try manually: huggingface-cli download {repo} --include '*{quant}*' --local-dir {MODELS_DIR}")
    return None


# ---------------------------------------------------------------------------
# Service installation (systemd / launchd / Task Scheduler)
# ---------------------------------------------------------------------------

def _build_server_cmd(binary: Path, model: Path, port: int, accel: AccelInfo,
                      ctx: int = DEFAULT_CTX) -> list[str]:
    cmd = [
        str(binary),
        "-m", str(model),
        "-c", str(ctx),
        "--port", str(port),
        "--host", "127.0.0.1",
        "--alias", DEFAULT_SERVED_NAME,
        "--jinja",  # use model's chat template
    ]
    # GPU layer offload — -1 = all layers
    if accel.kind in ("cuda", "vulkan", "metal"):
        cmd.extend(["-ngl", "99"])
    return cmd


def _spawn_detached(cmd: list, log_path: Path) -> bool:
    """Run llama-server as a plain detached process. The no-systemd fallback.

    A service is a convenience (survive reboots); it is not a precondition
    for serving. Containers, minimal distros and systemd-less WSL have no
    service manager, and crashing AFTER the multi-GB download -- with binary
    and weights already on disk -- was the worst place this could fail.
    """
    try:
        with open(log_path, "ab") as log:
            subprocess.Popen(
                cmd, stdout=log, stderr=log,
                stdin=subprocess.DEVNULL,
                start_new_session=True,  # survives THIS process; not a reboot
            )
        return True
    except Exception as e:  # noqa: BLE001 - report, never crash post-download
        print(f"  ERROR: could not start llama-server directly: {e}",
              file=sys.stderr)
        return False


def _systemd_available() -> bool:
    """Is systemd both PRESENT and MANAGING this machine?

    shutil.which alone is not enough: systemctl can exist on a box where
    PID 1 is not systemd (a container with the binary installed), and then
    every call fails one step later with a different, stranger error."""
    if shutil.which("systemctl") is None:
        return False
    try:
        return Path("/run/systemd/system").exists()
    except OSError:
        return False


def install_service(binary: Path, model: Path, port: int, accel: AccelInfo,
                    dry_run: bool = False) -> bool:
    """Install background service for this OS."""
    if not dry_run:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
    cmd = _build_server_cmd(binary, model, port, accel)

    if accel.os_family == "linux":
        if _systemd_available():
            return _install_systemd_user(cmd, dry_run)
        # No service manager. Serve NOW as a plain process and say what the
        # difference is -- silently skipping the service would read as
        # installed-and-persistent when it is neither.
        print("  NOTE: no systemd here (container/minimal OS); starting "
              "llama-server directly. It will serve now but will NOT "
              "restart after a reboot -- re-run `adk gobbonet --setup-model` "
              "or start it yourself then.")
        if dry_run:
            return True
        return _spawn_detached(cmd, LOG_DIR / "llama-server.log")
    elif accel.os_family == "macos":
        return _install_launchd(cmd, dry_run)
    elif accel.os_family == "windows":
        return _install_windows_task(cmd, dry_run)
    return False


def _install_systemd_user(cmd: list[str], dry_run: bool,
                          unit_name: str = "aither-orchestrator.service",
                          description: str = "AitherOS Local Orchestrator "
                                             "(llama.cpp + AitherOrchestrator)",
                          log_stem: str = "orchestrator") -> bool:
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_path = unit_dir / unit_name
    exec_start = " ".join(f'"{c}"' if " " in c else c for c in cmd)
    unit = f"""[Unit]
Description={description}
After=network.target

[Service]
Type=simple
ExecStart={exec_start}
Restart=on-failure
RestartSec=5
StandardOutput=append:{LOG_DIR}/{log_stem}.log
StandardError=append:{LOG_DIR}/{log_stem}.err

[Install]
WantedBy=default.target
"""
    if dry_run:
        print(f"  [DRY] Would write systemd unit: {unit_path}")
        print(f"  [DRY] {exec_start}")
        return True
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(unit)
    print(f"  Wrote: {unit_path}")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "--user", "enable", "--now", unit_name], check=False)
    print("  Service enabled + started (systemctl --user)")
    return True


def _install_launchd(cmd: list[str], dry_run: bool, label: str = "com.aitherium.orchestrator",
                    log_stem: str = "orchestrator") -> bool:
    plist_dir = Path.home() / "Library" / "LaunchAgents"
    plist_path = plist_dir / f"{label}.plist"
    args_xml = "\n".join(f"        <string>{c}</string>" for c in cmd)
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{label}</string>
    <key>ProgramArguments</key>
    <array>
{args_xml}
    </array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>StandardOutPath</key><string>{LOG_DIR}/{log_stem}.log</string>
    <key>StandardErrorPath</key><string>{LOG_DIR}/{log_stem}.err</string>
</dict>
</plist>
"""
    if dry_run:
        print(f"  [DRY] Would write launchd plist: {plist_path}")
        return True
    plist_dir.mkdir(parents=True, exist_ok=True)
    plist_path.write_text(plist)
    print(f"  Wrote: {plist_path}")
    subprocess.run(["launchctl", "unload", str(plist_path)], check=False,
                   capture_output=True)
    subprocess.run(["launchctl", "load", str(plist_path)], check=False)
    print("  Service loaded (launchctl)")
    return True


# A GUI-subsystem launcher: WScript.Shell.Run(cmd, 0, True) starts the payload with
# window style 0 (hidden) and waits, so the payload's exit code still propagates.
# `wscript.exe` is itself GUI-subsystem, so Task Scheduler allocates NO console for
# it — which is the whole point (see _install_windows_task).
_RUN_HIDDEN_VBS = (
    "' Launch a console payload with no visible window.\r\n"
    "' Generated by adk.llamacpp_setup — do not edit; it is rewritten on install.\r\n"
    "Set sh = CreateObject(\"WScript.Shell\")\r\n"
    "args = \"\"\r\n"
    "For i = 0 To WScript.Arguments.Count - 1\r\n"
    "  args = args & \"\"\"\" & WScript.Arguments(i) & \"\"\" \"\r\n"
    "Next\r\n"
    "WScript.Quit sh.Run(args, 0, True)\r\n"
)


# schtasks caps /tr at 261 characters and fails the whole create when it is
# exceeded — measured, not documented. Routing through the shim roughly doubles
# the length (two quoted paths instead of one), so a long user profile can push a
# previously-fine task over the edge. Callers get a clear error rather than a
# task that silently was never created.
_SCHTASKS_TR_MAX = 261


def write_hidden_launch_shim(directory: Path) -> Path:
    """Write ``run-hidden.vbs`` into *directory* and return its path.

    Public so the other installers in this package share ONE copy of the fix.
    The console-window defect this shim exists to prevent propagated by
    copy-paste — ``agent_daemon._install_windows_task``'s own docstring says it
    "mirrors" the version here — so a fourth private copy is how it comes back.
    """
    directory.mkdir(parents=True, exist_ok=True)
    shim = directory / "run-hidden.vbs"
    shim.write_text(_RUN_HIDDEN_VBS)
    return shim


def vbscript_available() -> bool:
    """True when this Windows can run a .vbs (the VBScript feature is installed).

    VBScript is an optional Windows feature and newer builds ship without it (measured
    2026-11-16 on Windows build 26300: no vbscript.dll, ``wscript.exe run-hidden.vbs`` fails
    with "There is no script engine for file extension .vbs" and Last Result 1). A logon task
    built on the shim then does nothing at every logon, silently.
    """
    root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return (Path(root) / "System32" / "vbscript.dll").exists()


def hidden_launch_command(shim: Path, payload: Path) -> str:
    """The command line (a task's ``/tr``, a Run value) that starts *payload* with no window.

    Through the VBScript shim when VBScript exists. Without it, ``conhost.exe --headless``:
    a GUI-subsystem program (so no console is ever allocated to take the desktop's focus)
    that runs the payload under cmd. Measured working through Task Scheduler with no
    VBScript installed, Last Result 0.
    """
    if vbscript_available():
        return f'wscript.exe //B //Nologo "{shim}" "{payload}"'
    return f'conhost.exe --headless cmd.exe /d /c ""{payload}""'


def hidden_task_run(shim: Path, payload: Path) -> str:
    """The ``schtasks /tr`` value that launches *payload* with no visible window."""
    value = hidden_launch_command(shim, payload)
    if len(value) > _SCHTASKS_TR_MAX:
        raise ValueError(
            f"schtasks /tr would be {len(value)} chars, over the {_SCHTASKS_TR_MAX} "
            f"limit — schtasks would reject the create. Shorten the install path."
        )
    return value


def _install_windows_task(cmd: list[str], dry_run: bool, task_name: str = "AitherOrchestrator",
                          wrapper_dir: Optional[Path] = None,
                          log_stem: str = "orchestrator") -> bool:
    # Build a wrapper .cmd so we can capture logs cleanly
    wrapper_dir = wrapper_dir or LLAMACPP_DIR
    wrapper = wrapper_dir / ("aither-orchestrator.cmd" if task_name == "AitherOrchestrator"
                             else f"{task_name}.cmd")
    shim = wrapper_dir / "run-hidden.vbs"
    log_out = LOG_DIR / f"{log_stem}.log"
    cmd_line = " ".join(f'"{c}"' if " " in c else c for c in cmd)
    wrapper_content = f"@echo off\r\ncd /d \"%~dp0\"\r\n{cmd_line} 1>>\"{log_out}\" 2>&1\r\n"

    # Route the task through the GUI-subsystem shim rather than at the .cmd directly.
    #
    # A task with an INTERACTIVE logon trigger (`/sc onlogon` + `/rl limited`) that
    # launches a console-subsystem program makes Task Scheduler open a real console
    # on the logged-on desktop, and that console TAKES FOCUS — it eats keystrokes and
    # clicks for as long as the program runs. llama-server runs FOREVER, so this is
    # not a flash at logon: it is a permanent console window sitting on the user's
    # desktop stealing input. On an unattended box that is merely ugly; on a shop
    # counter or a kiosk it makes the machine unusable.
    #
    # It is invisible to every cheap check: schtasks reports the task created, the
    # task runs on time, the server serves, and the log file fills up normally. The
    # only signal is a human being interrupted.
    #
    # `-WindowStyle Hidden` is NOT a fix — the console is allocated before any shell
    # can hide it, so it still appears. The shim works because wscript.exe is
    # GUI-subsystem, so no console is ever allocated to begin with.
    task_run = hidden_task_run(shim, wrapper)

    if dry_run:
        print(f"  [DRY] Would write wrapper: {wrapper}")
        print(f"  [DRY] Would write hidden-launch shim: {shim}")
        print(f"  [DRY] schtasks /create /tn {task_name} /sc onlogon ...")
        print(f"  [DRY]   /tr {task_run}")
        return True
    wrapper_dir.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(wrapper_content)
    write_hidden_launch_shim(wrapper_dir)
    print(f"  Wrote wrapper: {wrapper}")
    print(f"  Wrote hidden-launch shim: {shim}")
    # Create scheduled task — runs at user logon, restart on failure
    rc = subprocess.run([
        "schtasks", "/create", "/f",
        "/tn", task_name,
        "/tr", task_run,
        "/sc", "onlogon",
        "/rl", "limited",
    ], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if rc.returncode != 0:
        print(f"  WARN: schtasks failed: {rc.stderr}", file=sys.stderr)
        print("  Falling back to inline launch — service will not restart on reboot.")
        # Fire-and-forget start. CREATE_NO_WINDOW, not DETACHED_PROCESS: this path
        # runs from whatever shell invoked the installer, and a console payload
        # started without it pops a window here too.
        subprocess.Popen([str(wrapper)], creationflags=0x08000000)  # CREATE_NO_WINDOW
        return True
    print("  Task scheduled (runs at user logon, no visible window)")
    # Start now too
    subprocess.run(["schtasks", "/run", "/tn", task_name],
                   capture_output=True, text=True, encoding="utf-8", errors="replace")
    return True


# ---------------------------------------------------------------------------
# Config registration
# ---------------------------------------------------------------------------

def register_config(
    port: int,
    model_path: Path,
    quant: str,
    accel: AccelInfo,
    backend: str = "llamacpp",
) -> None:
    AITHER_HOME.mkdir(parents=True, exist_ok=True)
    cfg: dict = {}
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
    resolved_backend = (backend or "llamacpp").strip() or "llamacpp"
    if resolved_backend == "openai":
        resolved_backend = "llamacpp"
    cfg["default_backend"] = resolved_backend
    cfg["setup_backend"] = resolved_backend
    cfg["inference_url"] = f"http://localhost:{port}/v1"
    cfg["orchestrator_model"] = DEFAULT_SERVED_NAME
    cfg["llamacpp"] = {
        "port": port,
        "model_path": str(model_path),
        "quant": quant,
        "accel": accel.kind,
        "accel_name": accel.name,
    }
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    print(f"  Config saved: {CONFIG_PATH}")


# ---------------------------------------------------------------------------
# Health + status
# ---------------------------------------------------------------------------

@dataclass
class StatusResult:
    running: bool
    port: int
    url: str
    model: str = ""
    error: str = ""


def status(port: int = DEFAULT_PORT, served_name: str = DEFAULT_SERVED_NAME) -> StatusResult:
    """Running means OUR model answers on ``port``, not just that something does.

    Measured 2026-10-03: another local server held 8200 and served its own models;
    this reported "Running" and named that server's first model, so install and
    quickstart believed the orchestrator was up when it was not.
    """
    url = f"http://localhost:{port}/v1/models"
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            data = json.loads(resp.read())
    except Exception as e:
        return StatusResult(running=False, port=port, url=url, error=str(e))
    models = [m.get("id", "") for m in (data.get("data") or []) if isinstance(m, dict)]
    if served_name in models:
        return StatusResult(running=True, port=port, url=url, model=served_name)
    shown = ", ".join(models[:3]) or "no models"
    return StatusResult(
        running=False, port=port, url=url, model="",
        error=f"port {port} is held by another server (serving {shown}), not {served_name}; "
              f"use --port to pick a free port",
    )


def smoke_test(port: int = DEFAULT_PORT, timeout: int = 60, model: Optional[str] = None) -> bool:
    """Verify the local OpenAI-compatible server returns a real completion.

    Uses ``max_tokens: 64`` and ``chat_template_kwargs: {"enable_thinking": False}``
    (with fallback to ``reasoning_content``/``reasoning``) so thinking-tuned models
    do not spend a tiny token cap inside reasoning and return empty ``content`` (P1-5/A7).
    """
    served_model = (model or "").strip()
    if not served_model:
        try:
            with urllib.request.urlopen(f"http://localhost:{port}/v1/models", timeout=5) as mresp:
                mdata = json.loads(mresp.read())
                mids = [
                    m.get("id", "")
                    for m in (mdata.get("data") or [])
                    if isinstance(m, dict) and m.get("id")
                ]
                if DEFAULT_SERVED_NAME in mids:
                    served_model = DEFAULT_SERVED_NAME
                elif mids:
                    served_model = mids[0]
        except Exception as exc:
            logging.getLogger(__name__).debug(
                "could not query /v1/models on port %s: %s", port, exc
            )
    if not served_model:
        served_model = DEFAULT_SERVED_NAME

    url = f"http://localhost:{port}/v1/chat/completions"
    payload = json.dumps({
        "model": served_model,
        "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
        "max_tokens": 64,
        "chat_template_kwargs": {"enable_thinking": False},
    }).encode()
    try:
        req = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
            msg = data.get("choices", [{}])[0].get("message", {}) or {}
            content = (msg.get("content") or "").strip()
            if not content:
                content = (msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
            print(f"  Smoke test: {content!r}")
            return bool(content)
    except Exception as e:
        print(f"  Smoke test failed: {e}", file=sys.stderr)
        return False


# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------

def uninstall(port: int = DEFAULT_PORT, purge: bool = False) -> bool:
    osf = "windows" if sys.platform == "win32" else ("macos" if sys.platform == "darwin" else "linux")
    if osf == "linux":
        subprocess.run(["systemctl", "--user", "disable", "--now",
                        "aither-orchestrator.service"], check=False)
        unit = Path.home() / ".config" / "systemd" / "user" / "aither-orchestrator.service"
        unit.unlink(missing_ok=True)
    elif osf == "macos":
        plist = Path.home() / "Library" / "LaunchAgents" / "com.aitherium.orchestrator.plist"
        if plist.exists():
            subprocess.run(["launchctl", "unload", str(plist)], check=False)
            plist.unlink(missing_ok=True)
    elif osf == "windows":
        subprocess.run(["schtasks", "/delete", "/tn", "AitherOrchestrator", "/f"],
                       check=False, capture_output=True)
    if purge:
        shutil.rmtree(LLAMACPP_DIR, ignore_errors=True)
        shutil.rmtree(MODELS_DIR, ignore_errors=True)
    print("  Uninstalled.")
    return True


# ---------------------------------------------------------------------------
# Main install flow
# ---------------------------------------------------------------------------

@dataclass
class InstallResult:
    success: bool
    port: int = DEFAULT_PORT
    binary: Optional[Path] = None
    model: Optional[Path] = None
    quant: str = ""
    accel: Optional[AccelInfo] = None
    service_installed: bool = False
    error: str = ""


def install(
    quant: Optional[str] = None,
    port: int = DEFAULT_PORT,
    model_repo: Optional[str] = None,
    service: bool = True,
    dry_run: bool = False,
) -> InstallResult:
    """Install local orchestrator end-to-end. Returns InstallResult.

    model_repo=None (the default) installs the AitherOrchestrator v18 artifact from
    the weights mirror. A HuggingFace repo id opts into that upstream GGUF instead.
    """
    print()
    print("=" * 60)
    print("  AitherOS Local Orchestrator — llama.cpp + AitherOrchestrator v18")
    print("=" * 60)

    # 1. Detect accelerator
    accel = detect_accel()
    print(f"\n  [1/5] Hardware: {accel.os_family}/{accel.arch}, accel={accel.kind}, "
          f"GPU={accel.name}, VRAM={accel.vram_gb:.1f}GB, RAM={accel.ram_gb:.1f}GB")
    for n in accel.notes:
        print(f"        {n}")

    # 2. Pick quant
    if not quant:
        quant = pick_quant(accel.vram_gb, accel.ram_gb, accel.kind)
    if quant not in QUANTS:
        return InstallResult(success=False, error=f"unknown quant {quant!r}")
    qmeta = QUANTS[quant]
    print(f"  [2/5] Quant: {quant} (~{qmeta['size_gb']:.1f} GB on disk, "
          f"~{qmeta['ram_gb']:.1f} GB working — {qmeta['quality']})")

    # 3. Install llama.cpp
    print(f"  [3/5] llama.cpp:")
    binary = install_llamacpp(accel, dry_run=dry_run)
    if not binary:
        return InstallResult(success=False, accel=accel,
                             error="llama.cpp install failed")

    # 4. Download model
    print(f"  [4/5] Model:")
    if model_repo is None:
        # No fallback to an upstream conversion: v18 is a different model, and a
        # silent swap would read as the default while serving something else.
        model, quant = install_v18_model(quant, dry_run=dry_run)
    else:
        model = install_model(model_repo, quant, dry_run=dry_run)
    # Fallback repos apply ONLY when the caller is on the default. A user who
    # pinned --model-repo asked for THAT model; silently handing them a
    # Nemotron conversion from someone else would be worse than failing.
    if not model and model_repo == DEFAULT_MODEL_REPO:
        for _fb in DEFAULT_MODEL_REPO_FALLBACKS:
            print(f"  Primary repo yielded nothing; trying {_fb}")
            model = install_model(_fb, quant, dry_run=dry_run)
            if model:
                break
    if not model:
        return InstallResult(success=False, accel=accel, binary=binary,
                             error="model download failed")

    # 5. Service + config
    print(f"  [5/5] Service:")
    svc_ok = False
    if service:
        svc_ok = install_service(binary, model, port, accel, dry_run=dry_run)
    else:
        print(f"  Skipping service install (--no-service)")
        cmd = _build_server_cmd(binary, model, port, accel)
        print(f"  Run manually: {' '.join(cmd)}")

    if not dry_run:
        register_config(port, model, quant, accel)

    print()
    print("=" * 60)
    print(f"  Endpoint: http://localhost:{port}/v1  (OpenAI-compatible)")
    print(f"  Model:    {DEFAULT_SERVED_NAME}  ({quant})")
    print(f"  Logs:     {LOG_DIR}")
    if accel.os_family == "linux":
        print(f"  Manage:   systemctl --user status aither-orchestrator")
    elif accel.os_family == "macos":
        print(f"  Manage:   launchctl list | grep aitherium")
    else:
        print(f"  Manage:   schtasks /query /tn AitherOrchestrator")
    print("=" * 60)
    print()
    return InstallResult(success=True, port=port, binary=binary, model=model,
                         quant=quant, accel=accel, service_installed=svc_ok)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(
        prog="aither-local-orchestrator",
        description="Install + run the local AitherOrchestrator v18 via llama.cpp.",
    )
    sub = p.add_subparsers(dest="command")

    pi = sub.add_parser("install", help="Download + install + start the service")
    pi.add_argument("--quant", choices=list(QUANTS.keys()),
                    help="GGUF quant (auto-picked from hardware if omitted)")
    pi.add_argument("--port", type=int, default=DEFAULT_PORT)
    pi.add_argument("--model-repo", default=None,
                    help="HuggingFace GGUF repo to install instead of the v18 artifact "
                         f"(e.g. {DEFAULT_MODEL_REPO})")
    pi.add_argument("--no-service", action="store_true",
                    help="Skip auto-start service install — print run command instead")
    pi.add_argument("--dry-run", action="store_true")

    sub.add_parser("status", help="Check if local orchestrator is running")
    sub.add_parser("smoke", help="Run a chat completion to verify end-to-end")

    pu = sub.add_parser("uninstall", help="Remove service and (optionally) all files")
    pu.add_argument("--purge", action="store_true",
                    help="Also delete llama.cpp binary and GGUF model")

    args = p.parse_args(argv)
    cmd = args.command or "install"

    if cmd == "install":
        r = install(
            quant=getattr(args, "quant", None),
            port=getattr(args, "port", DEFAULT_PORT),
            model_repo=getattr(args, "model_repo", None),
            service=not getattr(args, "no_service", False),
            dry_run=getattr(args, "dry_run", False),
        )
        return 0 if r.success else 1
    elif cmd == "status":
        s = status()
        if s.running:
            print(f"  Running on {s.url}  (model: {s.model})")
            return 0
        print(f"  Not running. Last error: {s.error}")
        return 1
    elif cmd == "smoke":
        return 0 if smoke_test() else 1
    elif cmd == "uninstall":
        return 0 if uninstall(purge=getattr(args, "purge", False)) else 1
    else:
        p.print_help()
        return 1


if __name__ == "__main__":
    sys.exit(main())
