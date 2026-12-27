"""``awzeal`` — 3-command local inference & coding-agent front-door CLI.

Provides an ``omlx``-style zero-YAML front door inside ``awdk``:

  1. ``awzeal start [--model-dir ~/models] [--port 8000]``
     Auto-detects hardware tier, auto-discovers local ``.gguf`` + ``mmproj`` + ``.mtp.gguf``
     weights in ``--model-dir`` (with optional 1-click verified pull from ``Aitherium/*``
     Hugging Face repositories or ``weights.aitherium.com``), and serves OpenAI
     ``/v1/chat/completions`` + Anthropic ``/v1/messages`` + ``/v1/models`` + ``/health``
     over loopback HTTP.

  2. ``awzeal status`` / ``awzeal stop`` / ``awzeal models``
     Instant hardware tier, active model, vision/MTP readiness, VRAM + live ``tok/s``
     telemetry, clean process teardown, and local model directory inventory.

  3. ``awzeal launch <claude|codex|copilot|opencode|cursor> [--model <id>]``
     One-command coding-agent launcher that wires the local ``awzeal`` endpoint, model
     catalog, and safe context-window headroom strictly below the server's ``--max-context``
     so client auto-compaction never overflows or thrashes, while preserving existing
     user authentication/settings and writing ``0600`` owner-only files wherever keys
     or provider configs are stored.
"""

from __future__ import annotations

import argparse
import http.client
import json
import logging
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from adk._private_file import restrict_owner_only, write_private_text
from adk.models import download as model_download
from adk.models import probe as hw_probe

logger = logging.getLogger("adk.awzeal_cli")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
WEIGHTS_MIRROR_BASE = "https://weights.aitherium.com"
HF_ORG = "Aitherium"
AWZEAL_RELEASE_REPO = "Aitherium/awzeal"
AWZEAL_RELEASES_URL = f"https://github.com/{AWZEAL_RELEASE_REPO}/releases"

SUPPORTED_LAUNCH_AGENTS: Tuple[str, ...] = (
    "claude",
    "codex",
    "copilot",
    "opencode",
    "cursor",
)

#: Browser origins permitted to read local loopback /health and /v1/models from AitherOS Desktop.
ALLOWED_CORS_ORIGINS: frozenset[str] = frozenset({
    "https://aitherium.com",
    "https://app.aitherium.com",
    "https://demo.aitherium.com",
    "https://bonsai.aitherium.com",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
})

#: Known local native engine ports (RTX 5090 / workstation 35B and 27B lanes).
KNOWN_ENGINE_PORTS: Tuple[int, ...] = (8126, 8098, 8124)


# ---------------------------------------------------------------------------
# Catalog & Hardware Tiering
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CompanionArtifact:
    """Verified companion GGUF (vision projector or MTP speculative drafter)."""

    kind: str  # "mmproj" | "mtp"
    file: str
    size_bytes: int
    sha256: str
    urls: Tuple[str, ...]


@dataclass(frozen=True)
class CatalogModel:
    """One official Aitherium GGUF release pullable via ``awzeal``."""

    id: str
    aliases: Tuple[str, ...]
    label: str
    tier: str  # workstation_gpu | laptop_gpu | cpu_edge
    hf_repo: str
    file: str
    size_bytes: int
    sha256: str
    urls: Tuple[str, ...]
    min_vram_gb: float
    default_max_context: int
    family: str  # qwen4_35b | bonsai_27b | qwen35_4b
    mmproj: Optional[CompanionArtifact] = None
    mtp: Optional[CompanionArtifact] = None


_QWEN4_MMPROJ_Q8 = CompanionArtifact(
    kind="mmproj",
    file="mmproj-Qwen4-35B-A3B-Q8_0.gguf",
    size_bytes=614_194_208,
    sha256="a9a7a9f782a7865bf7df063814d0c7914d4c726979c397f9bcad7bd8a79cc491",
    urls=(
        f"https://huggingface.co/{HF_ORG}/AitherZeal-35B-v2-PTQ1_0-MoTE/resolve/main/mmproj-Qwen4-35B-A3B-Q8_0.gguf",
        f"{WEIGHTS_MIRROR_BASE}/mmproj-Qwen4-35B-A3B-Q8_0.gguf",
    ),
)

_QWEN4_MTP_V1 = CompanionArtifact(
    kind="mtp",
    file="AitherZeal-35B-v2-MTP-v1-PTQ1_0.mtp.gguf",
    size_bytes=264_850_848,
    sha256="ac650497c91661fc812adf187471b0f19a1d698ec09561cf2034eb4f7c91a08b",
    urls=(
        f"https://huggingface.co/{HF_ORG}/AitherZeal-35B-v2-PTQ1_0-MoTE/resolve/main/AitherZeal-35B-v2-MTP-v1-PTQ1_0.mtp.gguf",
        f"{WEIGHTS_MIRROR_BASE}/AitherZeal-35B-v2-MTP-v1-PTQ1_0.mtp.gguf",
    ),
)

AWZEAL_CATALOG: Tuple[CatalogModel, ...] = (
    CatalogModel(
        id="aitherzeal-35b-v2-ptq1_0-mote",
        aliases=(
            "aitherzeal-35b",
            "aitherzeal-35b-v2",
            "aitherzeal-35b-256e",
            "aitherzeal-35b-v2-256e",
            "35b",
            "35b-256e",
        ),
        label="AitherZeal-35B-v2-PTQ1_0-MoTE + mmproj-Q8_0 + MTP",
        tier="workstation_gpu",
        hf_repo=f"{HF_ORG}/AitherZeal-35B-v2-PTQ1_0-MoTE",
        file="AitherZeal-35B-v2-PTQ1_0-MoTE.gguf",
        size_bytes=23_550_832_512,
        sha256="100ba4d5f1bcc919d419416a03ae137d26d902785e11f52207d28cbfbf97c637",
        urls=(
            f"https://huggingface.co/{HF_ORG}/AitherZeal-35B-v2-PTQ1_0-MoTE/resolve/main/AitherZeal-35B-v2-PTQ1_0-MoTE.gguf",
            f"{WEIGHTS_MIRROR_BASE}/AitherZeal-35B-v2-PTQ1_0-MoTE.gguf",
        ),
        min_vram_gb=24.0,
        default_max_context=131072,
        family="qwen4_35b",
        mmproj=_QWEN4_MMPROJ_Q8,
        mtp=_QWEN4_MTP_V1,
    ),
    CatalogModel(
        id="aitherzeal-35b-v2-lb2-v2",
        aliases=(
            "aitherzeal-35b-lb2",
            "aitherzeal-35b-v2-128e",
            "aitherzeal-35b-128e",
            "lb2",
            "35b-lb2",
            "35b-128e",
        ),
        label="AitherZeal-35B-v2-LB2-v2 (5.21 GiB sub-1-bit MoE)",
        tier="laptop_gpu",
        hf_repo=f"{HF_ORG}/AitherZeal-35B-v2-LB2-v2",
        file="AitherZeal-35B-v2-LB2-v2.gguf",
        size_bytes=5_591_492_480,
        sha256="53b1cc51655e4080f90eda69f98c4a35583608b947bc0af53e259da7e3346327",
        urls=(
            f"{WEIGHTS_MIRROR_BASE}/AitherZeal-35B-v2-LB2-v2.gguf",
            f"https://huggingface.co/{HF_ORG}/AitherZeal-35B-v2-LB2-v2/resolve/main/AitherZeal-35B-v2-LB2-v2.gguf",
        ),
        min_vram_gb=8.0,
        default_max_context=32768,
        family="qwen4_35b",
        mmproj=_QWEN4_MMPROJ_Q8,
        mtp=None,
    ),
    CatalogModel(
        id="aitherbits-4b-v2",
        aliases=(
            "aitherbits-4b-v2-ptq1_0",
            "aitherbits-4b",
            "bits-4b",
            "4b",
        ),
        label="AitherBits-4B-v2 (2.40 GiB PTQ1_0)",
        tier="cpu_edge",
        hf_repo=f"{HF_ORG}/AitherBits-4B-v2-PTQ1_0",
        file="AitherBits-4B-v2-Qwen35-PTQ1_0.gguf",
        size_bytes=2_571_373_856,
        sha256="3b50ace7772c2f734a830ea460130c45f2d2ef26c703a49fd9d247cdfc6e5b48",
        urls=(
            f"{WEIGHTS_MIRROR_BASE}/AitherBits-4B-v2-Qwen35-PTQ1_0.gguf",
            f"https://huggingface.co/{HF_ORG}/AitherBits-4B-v2-PTQ1_0/resolve/main/AitherBits-4B-v2-Qwen35-PTQ1_0.gguf",
        ),
        min_vram_gb=0.0,
        default_max_context=16384,
        family="qwen35_4b",
        mmproj=None,
        mtp=None,
    ),
)


def resolve_catalog_model(query: str) -> Optional[CatalogModel]:
    """Resolve a catalog entry by id, alias, HF repo slug, or filename."""
    q = (query or "").strip().lower()
    if not q:
        return None
    if "/" in q:
        q_slug = q.rsplit("/", 1)[-1]
    else:
        q_slug = q
    for item in AWZEAL_CATALOG:
        names = {
            item.id.lower(),
            item.hf_repo.lower(),
            item.hf_repo.rsplit("/", 1)[-1].lower(),
            item.file.lower(),
            item.file[:-5].lower(),
            *(a.lower() for a in item.aliases),
        }
        if q in names or q_slug in names:
            return item
    return None


@dataclass(frozen=True)
class HardwareTier:
    """Resolved hardware tier and recommended model bundle for this host."""

    tier: str  # workstation_gpu | laptop_gpu | cpu_edge
    tier_label: str
    accelerator: str  # nvidia | apple | gpu | cpu
    device_name: str
    vram_gb: float
    ram_gb: float
    recommended_model_id: str
    recommended_display: str
    recommended_candidates: Tuple[str, ...]
    pull_model_id: str
    hf_repo: str
    expect_vision: bool
    expect_mtp: bool
    default_max_context: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def detect_hardware_tier(
    *,
    hardware: Optional[hw_probe.Hardware] = None,
    vram_gb: Optional[float] = None,
    ram_gb: Optional[float] = None,
    gpu_name: Optional[str] = None,
    accelerator: Optional[str] = None,
) -> HardwareTier:
    """Classify host compute into one of the three ``awzeal`` hardware tiers.

    Tiers:
      - ``workstation_gpu`` (RTX 5090 / >= 24 GB VRAM, or >= 48 GB Apple unified):
        ``AitherZeal-35B-v2-PTQ1_0-MoTE`` + ``mmproj-Q8_0`` + ``MTP``
      - ``laptop_gpu`` (8–23.9 GB discrete VRAM, or 16–47.9 GB Apple unified):
        ``AitherZeal-35B-v2-128E`` / ``Bonsai-2.5-27B + VL`` (1-click pull: ``AitherZeal-35B-v2-LB2-v2``)
      - ``cpu_edge`` (CPU / no-GPU / < 8 GB VRAM):
        ``AitherBits-4B-v2``
    """
    hw = hardware if hardware is not None else (
        None if (vram_gb is not None or accelerator is not None) else hw_probe.detect()
    )
    if hw is not None:
        kind = accelerator or hw.kind
        dev = gpu_name or hw.detail or "CPU"
        sys_ram_gb = round(ram_gb if ram_gb is not None else (hw.ram_mb / 1024.0), 2)
        if kind in ("nvidia", "gpu"):
            eff_vram_gb = round(vram_gb if vram_gb is not None else (hw.budget_mb / 1024.0), 2)
        elif kind == "apple":
            # Apple Silicon shares unified RAM with the GPU (~75% usable budget).
            eff_vram_gb = round(
                vram_gb if vram_gb is not None else ((hw.budget_mb / 1024.0) * 0.75), 2
            )
        else:
            kind = "cpu"
            eff_vram_gb = round(vram_gb or 0.0, 2)
    else:
        eff_vram_gb = round(float(vram_gb or 0.0), 2)
        sys_ram_gb = round(float(ram_gb if ram_gb is not None else 16.0), 2)
        kind = accelerator or ("nvidia" if eff_vram_gb > 0 else "cpu")
        dev = gpu_name or ("NVIDIA GPU" if eff_vram_gb > 0 else "CPU")

    # Tier 1: Workstation / Flagship GPU (RTX 5090 / RTX 4090 / >= 24 GB VRAM)
    if kind in ("nvidia", "gpu", "apple") and eff_vram_gb >= 23.5:
        return HardwareTier(
            tier="workstation_gpu",
            tier_label="Workstation GPU (>=24 GB)",
            accelerator=kind,
            device_name=dev,
            vram_gb=eff_vram_gb,
            ram_gb=sys_ram_gb,
            recommended_model_id="aitherzeal-35b-v2-ptq1_0-mote",
            recommended_display="AitherZeal-35B-v2-PTQ1_0-MoTE + mmproj-Q8_0 + MTP",
            recommended_candidates=(
                "AitherZeal-35B-v2-PTQ1_0-MoTE",
                "AitherZeal-35B-v2-128E",
                "AitherZeal-35B-v2-LB2-v2",
                "Bonsai-2.5-27B-VL",
                "AitherBits-4B-v2",
            ),
            pull_model_id="aitherzeal-35b-v2-ptq1_0-mote",
            hf_repo=f"{HF_ORG}/AitherZeal-35B-v2-PTQ1_0-MoTE",
            expect_vision=True,
            expect_mtp=True,
            default_max_context=131072,
        )

    # Tier 2: 8–16 GB (up to <24 GB) Laptop / Mid-Range GPU
    if kind in ("nvidia", "gpu", "apple") and eff_vram_gb >= 7.8:
        return HardwareTier(
            tier="laptop_gpu",
            tier_label="Laptop / Mid-Range GPU (8–16 GB)",
            accelerator=kind,
            device_name=dev,
            vram_gb=eff_vram_gb,
            ram_gb=sys_ram_gb,
            recommended_model_id="aitherzeal-35b-v2-128e",
            recommended_display="AitherZeal-35B-v2-128E / Bonsai-2.5-27B + VL",
            recommended_candidates=(
                "AitherZeal-35B-v2-128E",
                "Bonsai-2.5-27B-VL",
                "AitherZeal-35B-v2-LB2-v2",
                "AitherBits-4B-v2",
            ),
            pull_model_id="aitherzeal-35b-v2-lb2-v2",
            hf_repo=f"{HF_ORG}/AitherZeal-35B-v2-LB2-v2",
            expect_vision=True,
            expect_mtp=False,
            default_max_context=32768,
        )

    # Tier 3: CPU / Integrated / <8 GB Edge
    return HardwareTier(
        tier="cpu_edge",
        tier_label="CPU / No-GPU Edge",
        accelerator="cpu" if eff_vram_gb < 2.0 else kind,
        device_name=dev,
        vram_gb=eff_vram_gb,
        ram_gb=sys_ram_gb,
        recommended_model_id="aitherbits-4b-v2",
        recommended_display="AitherBits-4B-v2",
        recommended_candidates=("AitherBits-4B-v2", "Bonsai-2-4B", "Bonsai-1.7B"),
        pull_model_id="aitherbits-4b-v2",
        hf_repo=f"{HF_ORG}/AitherBits-4B-v2-PTQ1_0",
        expect_vision=False,
        expect_mtp=False,
        default_max_context=16384,
    )


# ---------------------------------------------------------------------------
# Zero-YAML Local Model Directory Auto-Discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DiscoveredModel:
    """A runnable GGUF weight discovered on disk, paired with optional vision + MTP."""

    id: str
    family: str  # qwen4_35b | bonsai_27b | qwen35_4b | generic_gguf
    gguf_path: Path
    size_bytes: int
    mmproj_path: Optional[Path] = None
    mtp_path: Optional[Path] = None
    default_max_context: int = 32768

    @property
    def vision_ready(self) -> bool:
        return self.mmproj_path is not None and self.mmproj_path.is_file()

    @property
    def mtp_ready(self) -> bool:
        return self.mtp_path is not None and self.mtp_path.is_file()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "family": self.family,
            "file": self.gguf_path.name,
            "path": str(self.gguf_path),
            "size_bytes": self.size_bytes,
            "size_gb": round(self.size_bytes / (1024 ** 3), 2),
            "vision": self.vision_ready,
            "mmproj": self.mmproj_path.name if self.mmproj_path else None,
            "mmproj_path": str(self.mmproj_path) if self.mmproj_path else None,
            "mtp": self.mtp_ready,
            "mtp_file": self.mtp_path.name if self.mtp_path else None,
            "mtp_path": str(self.mtp_path) if self.mtp_path else None,
            "default_max_context": self.default_max_context,
        }


_NON_CHAT_STEM_TOKENS = ("embed", "whisper", "wav2vec", "kokoro", "rerank", "vad", "chatterbox", "t3-turbo")


def default_model_dir(env: Optional[Dict[str, str]] = None, home: Optional[Path] = None) -> Path:
    """Default ``--model-dir`` (`$AWZEAL_MODEL_DIR` or `~/models`)."""
    env_map = os.environ if env is None else env
    override = (env_map.get("AWZEAL_MODEL_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    base_home = home if home is not None else Path.home()
    return base_home / "models"


def _classify_gguf_kind(path: Path) -> str:
    low = path.name.lower()
    if low.endswith(".part") or ".part" in low:
        return "ignore"
    if low.endswith(".mtp.gguf") or "-mtp-" in low or "_mtp_" in low or low.startswith("mtp"):
        return "mtp"
    if "mmproj" in low:
        return "mmproj"
    if any(tok in low for tok in _NON_CHAT_STEM_TOKENS):
        return "ignore"
    return "model"


def _infer_family_and_id(path: Path) -> Tuple[str, str, int]:
    import re

    low = path.stem.lower()
    if low.endswith(".mtp"):
        low = low[:-4]
    has_14b = bool(re.search(r"(?<![0-9])14b(?![0-9])", low))
    has_8b = bool(re.search(r"(?<![0-9])8b(?![0-9])", low))
    has_4b = bool(re.search(r"(?<![0-9])4b(?![0-9])", low))
    has_3b = bool(re.search(r"(?<![0-9])3b(?![0-9])", low))
    if "35b" in low or "qwen4" in low or "aitherzeal" in low:
        if "lb2" in low:
            return "qwen4_35b", "aitherzeal-35b-v2-lb2-v2", 32768
        if "128e" in low:
            return "qwen4_35b", "aitherzeal-35b-v2-128e", 65536
        return "qwen4_35b", "aitherzeal-35b-v2-ptq1_0-mote", 131072
    if "27b" in low:
        return "bonsai_27b", "bonsai-2.5-27b", 32768
    if "aithercore" in low or has_14b or has_8b or has_3b:
        return "aithercore", path.stem.lower(), 32768
    if "aitherbits" in low:
        if "v3" in low:
            return "qwen35_4b", "aitherbits-4b-v3-omni", 16384
        return "qwen35_4b", "aitherbits-4b-v2", 16384
    if has_4b and "v2" in low:
        return "qwen35_4b", "aitherbits-4b-v2", 16384
    if has_4b:
        return "qwen35_4b", path.stem.lower(), 16384
    return "generic_gguf", path.stem.lower(), 16384


def _pick_best_mmproj(family: str, mmprojs: Sequence[Path], model_parent: Path) -> Optional[Path]:
    if not mmprojs:
        return None

    def _score(p: Path) -> Tuple[int, int, int, str]:
        low = p.name.lower()
        same_dir = 1 if p.parent == model_parent else 0
        fam_match = 0
        if family == "qwen4_35b" and ("qwen4" in low or "35b" in low or "aitherzeal" in low):
            fam_match = 2
        elif family == "bonsai_27b" and ("27b" in low or "bonsai" in low or "qwen3" in low):
            fam_match = 2
        elif family == "generic_gguf" and same_dir:
            fam_match = 1
        # Q8_0 is the default resident vision tower (~581 MiB vs ~856 MiB F16).
        q8_pref = 1 if "q8_0" in low else 0
        return (fam_match, same_dir, q8_pref, p.name)

    ranked = sorted(mmprojs, key=_score, reverse=True)
    best = ranked[0]
    low = best.name.lower()
    if family == "qwen35_4b":
        return None
    if family == "generic_gguf":
        if best.parent != model_parent or any(t in low for t in ("qwen4", "35b", "27b", "bonsai")):
            return None
    if family == "qwen4_35b" and ("27b" in low and "qwen4" not in low and "35b" not in low):
        return None
    if family == "bonsai_27b" and ("qwen4" in low or "35b" in low):
        return None
    return best


def _pick_best_mtp(family: str, mtps: Sequence[Path], model_parent: Path) -> Optional[Path]:
    if family != "qwen4_35b" or not mtps:
        return None
    ranked = sorted(
        mtps,
        key=lambda p: (
            1 if p.parent == model_parent else 0,
            1 if ("v2" in p.name.lower() or "blk40" in p.name.lower()) else 0,
            p.stat().st_mtime if p.exists() else 0.0,
        ),
        reverse=True,
    )
    return ranked[0]


def discover_model_dir(
    model_dir: Path,
    *,
    extra_dirs: Sequence[Path] = (),
) -> List[DiscoveredModel]:
    """Auto-discover runnable ``.gguf`` weights + ``mmproj`` + ``.mtp.gguf`` with zero YAML."""
    roots: List[Path] = []
    for candidate in (model_dir, *extra_dirs):
        p = Path(candidate).expanduser()
        if p.is_dir() and p not in roots:
            roots.append(p)

    all_ggufs: List[Path] = []
    seen_real: set[Path] = set()
    for root in roots:
        # Depth <= 2 keeps discovery fast even on large home directories.
        candidates = list(root.glob("*.gguf")) + list(root.glob("*/*.gguf"))
        for f in sorted(candidates):
            if not f.is_file():
                continue
            try:
                rp = f.resolve()
            except OSError:
                rp = f
            if rp in seen_real:
                continue
            seen_real.add(rp)
            all_ggufs.append(f)

    model_files: List[Path] = []
    mmproj_files: List[Path] = []
    mtp_files: List[Path] = []
    for f in all_ggufs:
        kind = _classify_gguf_kind(f)
        if kind == "model":
            model_files.append(f)
        elif kind == "mmproj":
            mmproj_files.append(f)
        elif kind == "mtp":
            mtp_files.append(f)

    discovered: List[DiscoveredModel] = []
    for mf in model_files:
        try:
            sz = mf.stat().st_size
        except OSError:
            continue
        family, mid, default_ctx = _infer_family_and_id(mf)
        mmproj = _pick_best_mmproj(family, mmproj_files, mf.parent)
        mtp = _pick_best_mtp(family, mtp_files, mf.parent)
        discovered.append(
            DiscoveredModel(
                id=mid,
                family=family,
                gguf_path=mf,
                size_bytes=sz,
                mmproj_path=mmproj,
                mtp_path=mtp,
                default_max_context=default_ctx,
            )
        )

    # Sort largest / highest-capability models first, preferring files directly inside model_dir.
    primary_root = Path(model_dir).expanduser()
    discovered.sort(
        key=lambda d: (
            1 if (d.gguf_path.parent == primary_root or primary_root in d.gguf_path.parents) else 0,
            d.size_bytes,
        ),
        reverse=True,
    )
    return discovered


def select_model_for_tier(
    discovered: Sequence[DiscoveredModel],
    tier: HardwareTier,
    requested_model: str = "",
) -> Optional[DiscoveredModel]:
    """Pick the best discovered local GGUF for ``tier`` (or ``requested_model`` when given)."""
    if not discovered:
        return None
    req = (requested_model or "").strip().lower()
    if req:
        cat = resolve_catalog_model(req)
        target_ids = {req}
        if cat is not None:
            target_ids.update({cat.id.lower(), cat.file.lower(), *(a.lower() for a in cat.aliases)})
        for d in discovered:
            if (
                d.id.lower() in target_ids
                or d.gguf_path.name.lower() in target_ids
                or d.gguf_path.stem.lower() in target_ids
                or req in d.gguf_path.name.lower()
            ):
                return d
        return None

    if tier.tier == "workstation_gpu":
        # Prefer full 256E MoTE > 128E / LB2 > 27B > 4B
        prefs = (
            "aitherzeal-35b-v2-ptq1_0-mote",
            "aitherzeal-35b-v2-128e",
            "aitherzeal-35b-v2-lb2-v2",
            "bonsai-2.5-27b",
            "aitherbits-4b-v2",
        )
    elif tier.tier == "laptop_gpu":
        # Prefer 128E / Bonsai 2.5 27B / LB2 (~5-8 GiB weights) that fit 8-16 GB VRAM
        prefs = (
            "aitherzeal-35b-v2-128e",
            "bonsai-2.5-27b",
            "aitherzeal-35b-v2-lb2-v2",
            "aitherbits-4b-v2",
        )
        max_bytes = int(max(tier.vram_gb, 8.0) * (1024 ** 3) * 0.92)
        fitting = [d for d in discovered if d.size_bytes <= max_bytes]
        pool = fitting if fitting else list(discovered)
        for pid in prefs:
            for d in pool:
                if d.id.lower() == pid:
                    return d
        return pool[0]
    else:
        # CPU / no-GPU: cap to compact <= 4.5 GB models first so decode stays interactive
        prefs = ("aitherbits-4b-v2",)
        compact = [d for d in discovered if d.size_bytes <= int(4.5 * (1024 ** 3))]
        pool = compact if compact else list(discovered)
        for pid in prefs:
            for d in pool:
                if d.id.lower() == pid:
                    return d
        return pool[-1]  # smallest available fallback

    for pid in prefs:
        for d in discovered:
            if d.id.lower() == pid:
                return d
    return discovered[0]


def pull_awzeal_model(
    model_id: str,
    model_dir: Path,
    *,
    include_vision: bool = True,
    include_mtp: bool = True,
    say: Callable[[str], None] = print,
    fetcher: Callable[..., Path] = model_download.fetch,
) -> Dict[str, Any]:
    """One-click verified pull from ``Aitherium/*`` Hugging Face or ``weights.aitherium.com``."""
    cat = resolve_catalog_model(model_id)
    if cat is None:
        known = ", ".join(m.id for m in AWZEAL_CATALOG)
        raise ValueError(f"Unknown awzeal model '{model_id}'. Available: {known}")

    dest_root = Path(model_dir).expanduser()
    dest_root.mkdir(parents=True, exist_ok=True)

    say(f"Pulling {cat.label} ({cat.hf_repo}) -> {dest_root}")
    gguf_dest = fetcher(
        list(cat.urls),
        dest_root / cat.file,
        size_bytes=cat.size_bytes,
        sha256=cat.sha256,
        say=say,
    )
    mmproj_dest: Optional[Path] = None
    if include_vision and cat.mmproj is not None:
        mmproj_dest = fetcher(
            list(cat.mmproj.urls),
            dest_root / cat.mmproj.file,
            size_bytes=cat.mmproj.size_bytes,
            sha256=cat.mmproj.sha256,
            say=say,
        )
    mtp_dest: Optional[Path] = None
    if include_mtp and cat.mtp is not None:
        mtp_dest = fetcher(
            list(cat.mtp.urls),
            dest_root / cat.mtp.file,
            size_bytes=cat.mtp.size_bytes,
            sha256=cat.mtp.sha256,
            say=say,
        )

    return {
        "ok": True,
        "id": cat.id,
        "hf_repo": cat.hf_repo,
        "gguf_path": str(gguf_dest),
        "mmproj_path": str(mmproj_dest) if mmproj_dest else None,
        "mtp_path": str(mtp_dest) if mtp_dest else None,
    }


# ---------------------------------------------------------------------------
# Safe Context-Window Headroom & 1-Command Agent Launcher
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContextBudget:
    """Safe client context budget strictly below ``server_max_context``."""

    server_max_context: int
    agent_context_window: int
    auto_compact_window: int
    max_output_tokens: int
    reserved_headroom_tokens: int

    def to_dict(self) -> Dict[str, int]:
        return asdict(self)


def compute_agent_context_headroom(server_max_context: int) -> ContextBudget:
    """Compute coding-agent context limits strictly below ``server_max_context``.

    Coding agents (Claude Code, Codex, Copilot, OpenCode, Cursor) append system prompts,
    MCP tool schemas, and ``max_output_tokens`` on top of their tracked conversation
    budget. Setting the client's context limit equal to ``--max-context`` causes HTTP 400
    context overflows and infinite auto-compaction thrashing right at the boundary.
    """
    srv = max(2048, int(server_max_context))
    max_out = min(8192, max(512, srv // 8))
    # Reserve at least 15% (or max_output + tool-schema cushion) strictly below server cap.
    headroom = max(max_out + 1024, int(srv * 0.15))
    if headroom >= srv:
        headroom = max(256, srv // 5)
    agent_ctx = srv - headroom
    if agent_ctx >= srv:
        agent_ctx = srv - 256
    # Trigger smooth background compaction at 85% of the safe client cap.
    compact_ctx = max(1024, min(agent_ctx - 256, int(agent_ctx * 0.85)))
    return ContextBudget(
        server_max_context=srv,
        agent_context_window=agent_ctx,
        auto_compact_window=compact_ctx,
        max_output_tokens=max_out,
        reserved_headroom_tokens=srv - agent_ctx,
    )


def _aither_state_dir(home: Optional[Path] = None) -> Path:
    base = home if home is not None else Path.home()
    return base / ".aither"


def state_file_path(home: Optional[Path] = None) -> Path:
    return _aither_state_dir(home) / "awzeal-state.json"


def local_token_path(home: Optional[Path] = None) -> Path:
    return _aither_state_dir(home) / "awzeal-local.key"


def ensure_local_token(home: Optional[Path] = None, *, dry_run: bool = False) -> str:
    """Return or mint a 0600 local bearer token for coding-agent SDKs that require non-empty keys."""
    p = local_token_path(home)
    if p.is_file():
        try:
            existing = p.read_text(encoding="utf-8").strip()
            if existing:
                if not dry_run:
                    restrict_owner_only(p)
                return existing
        except OSError:
            pass
    tok = f"awzeal-local-{secrets.token_hex(12)}"
    if not dry_run:
        write_private_text(p, tok + "\n")
    return tok


def _upsert_codex_awzeal_toml(existing_toml: str, base_v1: str) -> str:
    """Insert or update a fenced ``[model_providers.awzeal]`` section without clobbering user config."""
    begin = "# BEGIN AWZEAL LOCAL PROVIDER"
    end = "# END AWZEAL LOCAL PROVIDER"
    block = (
        f"{begin}\n"
        "[model_providers.awzeal]\n"
        'name = "awzeal Local Engine"\n'
        f'base_url = "{base_v1}"\n'
        'env_key = "AWZEAL_LOCAL_API_KEY"\n'
        'wire_api = "chat"\n'
        f"{end}\n"
    )
    if begin in existing_toml and end in existing_toml:
        pre = existing_toml.split(begin, 1)[0]
        post = existing_toml.split(end, 1)[1].lstrip("\n")
        sep = "" if (not pre or pre.endswith("\n")) else "\n"
        return pre + sep + block + post
    trimmed = existing_toml.rstrip()
    if not trimmed:
        return block
    return trimmed + "\n\n" + block


def probe_awzeal_endpoint(base_url: str, timeout: float = 1.5) -> Optional[Dict[str, Any]]:
    """Probe ``/health`` and ``/v1/models`` on a local ``awzeal`` endpoint."""
    base = base_url.rstrip("/")
    health_data: Dict[str, Any] = {}
    ok = False
    try:
        req = urllib.request.Request(f"{base}/health", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - loopback probe
            if resp.status == 200:
                ok = True
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
                if isinstance(parsed, dict):
                    health_data = parsed
    except Exception:  # noqa: BLE001
        pass

    models: List[str] = []
    model_ctx: Optional[int] = None
    try:
        req_m = urllib.request.Request(f"{base}/v1/models", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req_m, timeout=timeout) as resp_m:  # noqa: S310 - loopback probe
            if resp_m.status == 200:
                ok = True
                doc = json.loads(resp_m.read().decode("utf-8", errors="replace") or "{}")
                for item in (doc.get("data") or []) if isinstance(doc, dict) else []:
                    if isinstance(item, dict) and item.get("id"):
                        models.append(str(item["id"]))
                        if model_ctx is None:
                            for k in ("max_context", "context_window", "max_model_len"):
                                if isinstance(item.get(k), int) and item[k] > 0:
                                    model_ctx = int(item[k])
                                    break
    except Exception:  # noqa: BLE001
        pass

    if not ok:
        return None

    active_model = (
        str(health_data.get("model") or "")
        or (models[0] if models else "")
        or "aitherzeal-35b"
    )
    max_ctx = int(
        health_data.get("max_context")
        or health_data.get("context_window")
        or model_ctx
        or 32768
    )
    # Extract tok/s from either frontdoor or native engine telemetry fields.
    tps: Optional[float] = None
    for key in ("tok_per_sec", "last_single_tps", "decode_tps"):
        val = health_data.get(key)
        if isinstance(val, (int, float)) and val > 0:
            tps = round(float(val), 2)
            break
    if tps is None and isinstance(health_data.get("scheduler"), dict):
        s_tps = health_data["scheduler"].get("last_single_tps")
        if isinstance(s_tps, (int, float)) and s_tps > 0:
            tps = round(float(s_tps), 2)

    return {
        "online": True,
        "base_url": base,
        "model": active_model,
        "models": models or [active_model],
        "max_context": max_ctx,
        "vision": bool(health_data.get("vision")),
        "mmproj": health_data.get("mmproj"),
        "mtp": bool(
            health_data.get("mtp")
            or (isinstance(health_data.get("speculative"), dict) and health_data["speculative"].get("enabled"))
        ),
        "tok_per_sec": tps,
        "vram_mib": health_data.get("vram_mib") or health_data.get("mmproj_vram_mib"),
        "raw_health": health_data,
    }


def resolve_active_endpoint(port: int = DEFAULT_PORT, home: Optional[Path] = None) -> Dict[str, Any]:
    """Find the active ``awzeal`` endpoint across ``--port``, saved state, or native engine ports."""
    candidates: List[str] = [f"http://127.0.0.1:{port}"]
    st_file = state_file_path(home)
    if st_file.is_file():
        try:
            st = json.loads(st_file.read_text(encoding="utf-8"))
            saved_port = int(st.get("port") or 0)
            if saved_port > 0:
                u = f"http://127.0.0.1:{saved_port}"
                if u not in candidates:
                    candidates.insert(0, u)
        except (OSError, ValueError):
            pass
    for kp in KNOWN_ENGINE_PORTS:
        u = f"http://127.0.0.1:{kp}"
        if u not in candidates:
            candidates.append(u)

    for url in candidates:
        probed = probe_awzeal_endpoint(url)
        if probed is not None:
            return probed

    return {
        "online": False,
        "base_url": f"http://127.0.0.1:{port}",
        "model": "aitherzeal-35b",
        "models": ["aitherzeal-35b"],
        "max_context": 32768,
        "vision": False,
        "mmproj": None,
        "mtp": False,
        "tok_per_sec": None,
        "vram_mib": None,
        "raw_health": {},
    }


def prepare_agent_launch(
    agent: str,
    *,
    endpoint_url: str = f"http://127.0.0.1:{DEFAULT_PORT}",
    model: str = "",
    server_max_context: int = 32768,
    extra_args: Sequence[str] = (),
    home: Optional[Path] = None,
    base_env: Optional[Dict[str, str]] = None,
    dry_run: bool = False,
    os_tier: str = "",
    b2_approved: bool = False,
) -> Dict[str, Any]:
    """Build the non-destructive launch plan (env, argv, 0600 files, context headroom) for ``agent``."""
    target = (agent or "").strip().lower()
    if target not in SUPPORTED_LAUNCH_AGENTS:
        raise ValueError(
            f"Unsupported agent {agent!r}. Choose from: {', '.join(SUPPORTED_LAUNCH_AGENTS)}"
        )

    eff_os_tier = ""
    if str(os_tier or "").strip():
        from adk.model_forge_cli import normalize_os_tier

        eff_os_tier = normalize_os_tier(str(os_tier))

    user_home = Path(home).expanduser() if home is not None else Path.home()
    env_in = dict(os.environ if base_env is None else base_env)
    child_env = dict(env_in)

    base = endpoint_url.rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    base_v1 = f"{base}/v1"

    chosen_model = (model or "").strip() or "aitherzeal-35b"
    budget = compute_agent_context_headroom(server_max_context)
    token = ensure_local_token(user_home, dry_run=dry_run)
    written_files: List[str] = []
    key_file = str(local_token_path(user_home))
    if not dry_run:
        written_files.append(key_file)

    if target == "claude":
        # Session-scoped env wiring: never overwrites ~/.claude/.credentials.json or stock settings!
        # Clear ambient ANTHROPIC_API_KEY in the child process so Claude Code uses ANTHROPIC_AUTH_TOKEN -> awzeal.
        child_env.pop("ANTHROPIC_API_KEY", None)
        env_updates = {
            "ANTHROPIC_BASE_URL": base,
            "ANTHROPIC_AUTH_TOKEN": token,
            "ANTHROPIC_MODEL": chosen_model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": chosen_model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": chosen_model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": chosen_model,
            "CLAUDE_CODE_SUBAGENT_MODEL": chosen_model,
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(budget.agent_context_window),
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(budget.auto_compact_window),
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(budget.max_output_tokens),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        child_env.update(env_updates)
        binary = shutil.which("claude") or "claude"
        argv = [binary, "--model", chosen_model, *extra_args]

    elif target == "codex":
        # Preserve ~/.codex/auth.json and existing config.toml sections; write fenced provider block (0600).
        codex_cfg = user_home / ".codex" / "config.toml"
        old_toml = codex_cfg.read_text(encoding="utf-8") if codex_cfg.is_file() else ""
        new_toml = _upsert_codex_awzeal_toml(old_toml, base_v1)
        if not dry_run:
            write_private_text(codex_cfg, new_toml)
            written_files.append(str(codex_cfg))
        env_updates = {
            "AWZEAL_LOCAL_API_KEY": token,
            "OPENAI_BASE_URL": base_v1,
        }
        child_env.update(env_updates)
        binary = shutil.which("codex") or "codex"
        argv = [
            binary,
            "-c",
            'model_provider="awzeal"',
            "-m",
            chosen_model,
            "-c",
            f"model_context_window={budget.agent_context_window}",
            "-c",
            f"model_auto_compact_token_limit={budget.auto_compact_window}",
            "-c",
            f"model_max_output_tokens={budget.max_output_tokens}",
            *extra_args,
        ]

    elif target == "copilot":
        # Preserve ~/.config/github-copilot/ OAuth tokens; write 0600 local provider profile.
        copilot_cfg = user_home / ".config" / "copilot" / "awzeal-provider.json"
        existing_cp: Dict[str, Any] = {}
        if copilot_cfg.is_file():
            try:
                existing_cp = json.loads(copilot_cfg.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing_cp = {}
        existing_cp["awzeal"] = {
            "type": "openai-compatible",
            "base_url": base_v1,
            "api_key": token,
            "model": chosen_model,
            "context_window": budget.agent_context_window,
            "auto_compact_window": budget.auto_compact_window,
            "max_output_tokens": budget.max_output_tokens,
        }
        if not dry_run:
            write_private_text(copilot_cfg, json.dumps(existing_cp, indent=2) + "\n")
            written_files.append(str(copilot_cfg))
        env_updates = {
            "OPENAI_BASE_URL": base_v1,
            "OPENAI_API_KEY": token,
            "COPILOT_CUSTOM_BASE_URL": base_v1,
            "COPILOT_MODEL": chosen_model,
            "COPILOT_MAX_PROMPT_TOKENS": str(budget.agent_context_window),
            "COPILOT_AUTO_COMPACT_TOKENS": str(budget.auto_compact_window),
            "COPILOT_MAX_OUTPUT_TOKENS": str(budget.max_output_tokens),
        }
        child_env.update(env_updates)
        binary = shutil.which("copilot") or shutil.which("opencopilot") or "copilot"
        argv = [binary, "--model", chosen_model, *extra_args]

    elif target == "opencode":
        # Merge provider.awzeal into ~/.config/opencode/opencode.json without clobbering other providers/MCPs.
        oc_cfg = user_home / ".config" / "opencode" / "opencode.json"
        existing_oc: Dict[str, Any] = {}
        if oc_cfg.is_file():
            try:
                existing_oc = json.loads(oc_cfg.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing_oc = {}
        providers = dict(existing_oc.get("provider") or {})
        providers["awzeal"] = {
            "npm": "@ai-sdk/openai-compatible",
            "name": "awzeal Local Engine",
            "options": {
                "baseURL": base_v1,
                "apiKey": token,
            },
            "models": {
                chosen_model: {
                    "name": f"{chosen_model} (awzeal local)",
                    "limit": {
                        "context": budget.agent_context_window,
                        "output": budget.max_output_tokens,
                    },
                }
            },
        }
        existing_oc["provider"] = providers
        if not dry_run:
            write_private_text(oc_cfg, json.dumps(existing_oc, indent=2) + "\n")
            written_files.append(str(oc_cfg))
        env_updates = {
            "OPENAI_BASE_URL": base_v1,
            "OPENAI_API_KEY": token,
            "AWZEAL_MAX_CONTEXT_TOKENS": str(budget.agent_context_window),
        }
        child_env.update(env_updates)
        binary = shutil.which("opencode") or "opencode"
        argv = [binary, "--model", f"awzeal/{chosen_model}", *extra_args]

    else:  # cursor
        cursor_cfg = user_home / ".cursor" / "awzeal-provider.json"
        existing_cur: Dict[str, Any] = {}
        if cursor_cfg.is_file():
            try:
                existing_cur = json.loads(cursor_cfg.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing_cur = {}
        existing_cur["awzeal"] = {
            "provider": "openai-compatible",
            "openai.baseUrl": base_v1,
            "openai.apiKey": token,
            "model": chosen_model,
            "contextWindow": budget.agent_context_window,
            "autoCompactWindow": budget.auto_compact_window,
            "maxOutputTokens": budget.max_output_tokens,
        }
        if not dry_run:
            write_private_text(cursor_cfg, json.dumps(existing_cur, indent=2) + "\n")
            written_files.append(str(cursor_cfg))
        env_updates = {
            "OPENAI_BASE_URL": base_v1,
            "OPENAI_API_KEY": token,
            "CURSOR_CUSTOM_MODEL": chosen_model,
            "CURSOR_MAX_CONTEXT_TOKENS": str(budget.agent_context_window),
        }
        child_env.update(env_updates)
        binary = shutil.which("cursor-agent") or shutil.which("cursor") or "cursor"
        argv = [binary, *extra_args]

    if eff_os_tier:
        env_updates["AITHER_OS_TIER"] = eff_os_tier
        child_env["AITHER_OS_TIER"] = eff_os_tier
    if b2_approved:
        env_updates["AITHER_B2_APPROVED"] = "1"
        child_env["AITHER_B2_APPROVED"] = "1"

    return {
        "agent": target,
        "endpoint": base,
        "openai_base_url": base_v1,
        "anthropic_base_url": base,
        "model": chosen_model,
        "os_tier": eff_os_tier or None,
        "b2_approved": bool(b2_approved),
        "context_budget": budget.to_dict(),
        "argv": argv,
        "env_updates": env_updates,
        "child_env": child_env,
        "written_files": written_files,
        "key_file": key_file,
    }


# ---------------------------------------------------------------------------
# Dual-Protocol Front-Door HTTP Server (/v1/chat/completions + /v1/messages + /health)
# ---------------------------------------------------------------------------


@dataclass
class FrontdoorRuntime:
    """State for the local ``awzeal`` dual-protocol HTTP front door."""

    upstream_url: str
    model: str
    tier: HardwareTier
    max_context: int
    discovered_models: List[DiscoveredModel] = field(default_factory=list)
    active_gguf: Optional[str] = None
    active_mmproj: Optional[str] = None
    active_mtp: Optional[str] = None
    os_tier: str = ""
    b2_approved: bool = False
    timeout_s: float = 300.0
    transport: Optional[
        Callable[[str, str, Optional[Dict[str, Any]], bool], Tuple[int, Dict[str, str], Any]]
    ] = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _last_tps: Optional[float] = None
    _requests_total: int = 0

    def record_completion_metrics(self, completion_tokens: int, elapsed_s: float) -> None:
        if completion_tokens > 0 and elapsed_s > 0.005:
            with self._lock:
                self._last_tps = round(completion_tokens / elapsed_s, 2)
        with self._lock:
            self._requests_total += 1

    def call_upstream(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        stream: bool = False,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, Dict[str, str], Any]:
        if self.transport is not None:
            return self.transport(method, path, payload, stream)

        parsed = urllib.parse.urlparse(self.upstream_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        full_path = (parsed.path.rstrip("/") + path) if parsed.path else path

        conn = http.client.HTTPConnection(host, port, timeout=self.timeout_s)
        headers = {"Accept": "text/event-stream" if stream else "application/json"}
        if self.os_tier:
            headers["X-Aither-OS-Tier"] = self.os_tier
        if self.b2_approved:
            headers["X-Aither-B2-Approved"] = "true"
        if extra_headers:
            headers.update(extra_headers)
        body_bytes: Optional[bytes] = None
        if payload is not None:
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(body_bytes))

        conn.request(method, full_path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        if stream and resp.status == 200:
            def _iter_lines() -> Iterator[bytes]:
                try:
                    while True:
                        line = resp.readline()
                        if not line:
                            break
                        yield line
                finally:
                    conn.close()

            return resp.status, resp_hdrs, _iter_lines()
        raw = resp.read()
        conn.close()
        return resp.status, resp_hdrs, raw

    def health_payload(self) -> Dict[str, Any]:
        up_health: Dict[str, Any] = {}
        up_ok = False
        try:
            st, _, raw = self.call_upstream("GET", "/health", None, stream=False)
            if st == 200:
                up_ok = True
                if isinstance(raw, (bytes, bytearray)):
                    up_health = json.loads(raw.decode("utf-8", errors="replace") or "{}")
                elif isinstance(raw, dict):
                    up_health = raw
        except Exception:  # noqa: BLE001
            up_ok = False

        with self._lock:
            tps = self._last_tps
            reqs = self._requests_total

        if tps is None:
            for k in ("last_single_tps", "tok_per_sec", "decode_tps"):
                v = up_health.get(k)
                if isinstance(v, (int, float)) and v > 0:
                    tps = round(float(v), 2)
                    break
            if tps is None and isinstance(up_health.get("scheduler"), dict):
                sv = up_health["scheduler"].get("last_single_tps")
                if isinstance(sv, (int, float)) and sv > 0:
                    tps = round(float(sv), 2)

        vision_ready = bool(self.active_mmproj or up_health.get("vision"))
        mtp_ready = bool(
            self.active_mtp
            or up_health.get("mtp")
            or (isinstance(up_health.get("speculative"), dict) and up_health["speculative"].get("enabled"))
        )

        return {
            "status": "ok" if up_ok else "degraded",
            "ok": up_ok,
            "service": "awzeal",
            "tier": self.tier.tier,
            "tier_label": self.tier.tier_label,
            "os_tier": self.os_tier or None,
            "b2_approved": bool(self.b2_approved),
            "hardware": {
                "accelerator": self.tier.accelerator,
                "device": self.tier.device_name,
                "vram_gb": self.tier.vram_gb,
                "ram_gb": self.tier.ram_gb,
            },
            "model": self.model,
            "gguf": self.active_gguf or up_health.get("gguf"),
            "vision": vision_ready,
            "mmproj": self.active_mmproj or up_health.get("mmproj"),
            "mmproj_vram_mib": up_health.get("mmproj_vram_mib"),
            "mtp": mtp_ready,
            "mtp_file": self.active_mtp,
            "max_context": self.max_context,
            "tok_per_sec": tps,
            "requests_total": reqs,
            "upstream_url": self.upstream_url,
            "endpoints": [
                "/v1/chat/completions",
                "/v1/messages",
                "/v1/models",
                "/health",
            ],
        }

    def models_payload(self) -> Dict[str, Any]:
        seen: set[str] = set()
        rows: List[Dict[str, Any]] = []

        def _add(mid: str, ctx: int, vision: bool, mtp: bool) -> None:
            if not mid or mid in seen:
                return
            seen.add(mid)
            rows.append({
                "id": mid,
                "object": "model",
                "owned_by": "awzeal",
                "max_context": ctx,
                "context_window": ctx,
                "vision": vision,
                "mtp": mtp,
            })

        _add(self.model, self.max_context, bool(self.active_mmproj), bool(self.active_mtp))
        for dm in self.discovered_models:
            _add(dm.id, dm.default_max_context, dm.vision_ready, dm.mtp_ready)
        return {"object": "list", "data": rows}


def make_frontdoor_handler(rt: FrontdoorRuntime) -> type[BaseHTTPRequestHandler]:
    """HTTP handler serving OpenAI ``/v1/chat/completions``, Anthropic ``/v1/messages``, and ``/health``."""

    class AwzealFrontdoorHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug("awzeal http: " + fmt, *args)

        def _cors_headers(self) -> Dict[str, str]:
            origin = (self.headers.get("Origin") or "").strip()
            hdrs: Dict[str, str] = {}
            if origin in ALLOWED_CORS_ORIGINS or origin.startswith("http://127.0.0.1:") or origin.startswith("http://localhost:"):
                hdrs["Access-Control-Allow-Origin"] = origin
                hdrs["Vary"] = "Origin"
                hdrs["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
                hdrs["Access-Control-Allow-Headers"] = (
                    "Authorization, Content-Type, X-Api-Key, Anthropic-Version, "
                    "Anthropic-Beta, X-Aither-OS-Tier, X-Aither-B2-Approved"
                )
                hdrs["Access-Control-Allow-Private-Network"] = "true"
            return hdrs

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            for k, v in self._cors_headers().items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                doc = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                return {}
            return doc if isinstance(doc, dict) else {}

        def _stream_sse(self, chunks: Iterator[bytes]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            for k, v in self._cors_headers().items():
                self.send_header(k, v)
            self.end_headers()
            for chunk in chunks:
                if chunk:
                    self.wfile.write(chunk)
                    self.wfile.flush()
            self.close_connection = True

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self.send_header("Content-Length", "0")
            for k, v in self._cors_headers().items():
                self.send_header(k, v)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
            if path in ("/", "/health"):
                hp = rt.health_payload()
                self._send_json(200 if hp.get("ok") else 503, hp)
                return
            if path in ("/v1/models", "/models"):
                self._send_json(200, rt.models_payload())
                return
            self._send_json(404, {"error": f"Unknown route: {path}"})

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path.rstrip("/")
            if path.startswith("/v1/v1/"):
                path = path[3:]
            body = self._read_json()

            if path in ("/v1/messages/count_tokens", "/anthropic/v1/messages/count_tokens"):
                est = max(1, len(json.dumps(body, ensure_ascii=False)) // 4)
                self._send_json(200, {"input_tokens": est})
                return

            if path in ("/v1/messages", "/anthropic/v1/messages"):
                from adk.harnesses.local_bridge import (
                    anthropic_to_openai_request,
                    iter_openai_sse_to_anthropic_sse,
                    openai_to_anthropic_response,
                )

                req_model = str(body.get("model") or rt.model)
                want_stream = bool(body.get("stream", False))
                oai_req = anthropic_to_openai_request(body, target_model=rt.model)
                fwd_hdrs: Dict[str, str] = {}
                in_tier = (self.headers.get("X-Aither-OS-Tier") or "").strip()
                if in_tier:
                    from adk.model_forge_cli import normalize_os_tier

                    try:
                        fwd_hdrs["X-Aither-OS-Tier"] = normalize_os_tier(in_tier)
                    except ValueError as exc:
                        self._send_json(400, {"type": "error", "error": {"message": str(exc)}})
                        return
                if (self.headers.get("X-Aither-B2-Approved") or "").strip().lower() in (
                    "1", "true", "yes"
                ):
                    fwd_hdrs["X-Aither-B2-Approved"] = "true"
                t0 = time.perf_counter()
                try:
                    status, _hdrs, resp_data = rt.call_upstream(
                        "POST",
                        "/v1/chat/completions",
                        oai_req,
                        stream=want_stream,
                        extra_headers=fwd_hdrs or None,
                    )
                except Exception as exc:  # noqa: BLE001
                    self._send_json(
                        503,
                        {"type": "error", "error": {"type": "overloaded_error", "message": str(exc)}},
                    )
                    return

                if status != 200:
                    err_txt = (
                        resp_data.decode("utf-8", errors="replace")
                        if isinstance(resp_data, (bytes, bytearray))
                        else str(resp_data)
                    )
                    self._send_json(
                        status,
                        {"type": "error", "error": {"type": "api_error", "message": err_txt[:600]}},
                    )
                    return

                if want_stream:
                    self._stream_sse(
                        iter_openai_sse_to_anthropic_sse(resp_data, requested_model=req_model)
                    )
                    rt.record_completion_metrics(0, time.perf_counter() - t0)
                    return

                oai_doc = (
                    json.loads(resp_data.decode("utf-8", errors="replace"))
                    if isinstance(resp_data, (bytes, bytearray))
                    else resp_data
                )
                comp_toks = int(((oai_doc.get("usage") or {}).get("completion_tokens")) or 0)
                rt.record_completion_metrics(comp_toks, time.perf_counter() - t0)
                self._send_json(200, openai_to_anthropic_response(oai_doc, requested_model=req_model))
                return

            if path in ("/v1/chat/completions", "/chat/completions"):
                want_stream = bool(body.get("stream", False))
                fwd = dict(body)
                fwd["model"] = str(body.get("model") or rt.model)
                fwd_hdrs_oai: Dict[str, str] = {}
                in_tier_oai = (self.headers.get("X-Aither-OS-Tier") or "").strip()
                if in_tier_oai:
                    from adk.model_forge_cli import normalize_os_tier

                    try:
                        fwd_hdrs_oai["X-Aither-OS-Tier"] = normalize_os_tier(in_tier_oai)
                    except ValueError as exc:
                        self._send_json(400, {"error": {"message": str(exc)}})
                        return
                if (self.headers.get("X-Aither-B2-Approved") or "").strip().lower() in (
                    "1", "true", "yes"
                ):
                    fwd_hdrs_oai["X-Aither-B2-Approved"] = "true"
                t0 = time.perf_counter()
                try:
                    status, _hdrs, resp_data = rt.call_upstream(
                        "POST",
                        "/v1/chat/completions",
                        fwd,
                        stream=want_stream,
                        extra_headers=fwd_hdrs_oai or None,
                    )
                except Exception as exc:  # noqa: BLE001
                    self._send_json(503, {"error": {"message": str(exc), "type": "upstream_error"}})
                    return

                if status != 200:
                    err_txt = (
                        resp_data.decode("utf-8", errors="replace")
                        if isinstance(resp_data, (bytes, bytearray))
                        else str(resp_data)
                    )
                    self._send_json(status, {"error": {"message": err_txt[:600], "type": "upstream_error"}})
                    return

                if want_stream:
                    self._stream_sse(resp_data)
                    rt.record_completion_metrics(0, time.perf_counter() - t0)
                    return

                oai_doc = (
                    json.loads(resp_data.decode("utf-8", errors="replace"))
                    if isinstance(resp_data, (bytes, bytearray))
                    else resp_data
                )
                comp_toks = int(((oai_doc.get("usage") or {}).get("completion_tokens")) or 0)
                rt.record_completion_metrics(comp_toks, time.perf_counter() - t0)
                self._send_json(200, oai_doc)
                return

            self._send_json(404, {"error": f"Unknown route: {path}"})

    return AwzealFrontdoorHandler


def create_frontdoor_server(
    host: str,
    port: int,
    runtime: FrontdoorRuntime,
) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), make_frontdoor_handler(runtime))
    srv.daemon_threads = True
    return srv


# ---------------------------------------------------------------------------
# Engine Discovery & Backend Spawning
# ---------------------------------------------------------------------------


def _find_native_engine_argv(
    chosen: DiscoveredModel,
    backend_port: int,
    max_context: int,
) -> Optional[List[str]]:
    """Build the local engine command (`awzeal` CUDA runtime if present, else `llama-server`)."""
    opt_root = Path("/opt/awzeal")
    if chosen.family == "qwen4_35b" and (opt_root / "awzeal_qwen4_v2_serve.py").is_file():
        argv = [
            sys.executable,
            str(opt_root / "awzeal_qwen4_v2_serve.py"),
            "--gguf",
            str(chosen.gguf_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(backend_port),
            "--max-seq-len",
            str(max_context),
        ]
        if chosen.mmproj_path:
            argv.extend(["--mmproj", str(chosen.mmproj_path)])
        if chosen.mtp_path:
            argv.extend(["--mtp-weights", str(chosen.mtp_path)])
        return argv

    if (opt_root / "awzeal_serve.py").is_file() and chosen.family != "qwen4_35b":
        argv = [
            sys.executable,
            str(opt_root / "awzeal_serve.py"),
            "--model",
            str(chosen.gguf_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(backend_port),
            "--ctx-size",
            str(max_context),
        ]
        if chosen.mmproj_path:
            argv.extend(["--mmproj", str(chosen.mmproj_path)])
        return argv

    # Portable fallback across Windows / macOS / Linux laptops (PrismML / llama-server).
    exe_candidates: List[Path] = []
    which_ls = shutil.which("llama-server")
    if which_ls:
        exe_candidates.append(Path(which_ls))
    home = Path.home()
    for pat in (
        home / ".aither" / "bonsai",
        home / ".aitherium" / "bonsai" / "bin",
        home / ".aither" / "llamacpp",
    ):
        if pat.is_dir():
            name = "llama-server.exe" if sys.platform == "win32" else "llama-server"
            exe_candidates.extend(sorted(pat.rglob(name)))

    if exe_candidates:
        exe = exe_candidates[0]
        argv = [
            str(exe),
            "--model",
            str(chosen.gguf_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(backend_port),
            "--ctx-size",
            str(max_context),
            "--alias",
            chosen.id,
            "-fa",
            "on",
            "-ngl",
            "99",
        ]
        if chosen.mmproj_path:
            argv.extend(["--mmproj", str(chosen.mmproj_path)])
        return argv
    return None


def _pid_is_ours(pid: int, expected_token: str) -> bool:
    if pid <= 0:
        return False
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    if proc_cmdline.is_file():
        try:
            raw = proc_cmdline.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace")
            return expected_token in raw
        except OSError:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# CLI Subcommand Handlers
# ---------------------------------------------------------------------------


def _default_extra_search_dirs(explicit_model_dir: str) -> List[Path]:
    if explicit_model_dir:
        return []
    extras = [
        Path("/srv/aither-models/aitherzeal-35b"),
        Path("/srv/aither-models"),
        Path.home() / ".aither" / "models",
        Path.home() / ".aitherium" / "bonsai" / "models",
    ]
    return [p for p in extras if p.is_dir()]


def cmd_start(args: argparse.Namespace) -> int:
    raw_dir = getattr(args, "model_dir", "") or ""
    mdir = Path(raw_dir).expanduser() if raw_dir else default_model_dir()
    host = getattr(args, "host", DEFAULT_HOST) or DEFAULT_HOST
    port = int(getattr(args, "port", DEFAULT_PORT) or DEFAULT_PORT)
    req_model = getattr(args, "model", "") or ""
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))
    do_pull = bool(getattr(args, "pull", False))
    explicit_upstream = (getattr(args, "upstream", "") or "").strip()
    if explicit_upstream:
        from adk.model_forge_cli import validate_service_url

        try:
            explicit_upstream = validate_service_url(explicit_upstream, allow_public=False)
        except Exception as exc:
            if as_json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 2
    raw_os_tier = (getattr(args, "os_tier", "") or "").strip()
    b2_approved = bool(getattr(args, "b2_approved", False))
    eff_os_tier = ""
    if raw_os_tier:
        from adk.model_forge_cli import normalize_os_tier

        try:
            eff_os_tier = normalize_os_tier(raw_os_tier)
        except ValueError as exc:
            if as_json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 2

    tier = detect_hardware_tier()
    discovered = discover_model_dir(mdir, extra_dirs=_default_extra_search_dirs(raw_dir))
    chosen = select_model_for_tier(discovered, tier, requested_model=req_model)

    if chosen is None and do_pull and not dry_run:
        pull_target = req_model or tier.pull_model_id
        pull_awzeal_model(pull_target, mdir, include_vision=tier.expect_vision, include_mtp=tier.expect_mtp)
        discovered = discover_model_dir(mdir, extra_dirs=_default_extra_search_dirs(raw_dir))
        chosen = select_model_for_tier(discovered, tier, requested_model=req_model)

    # R1: When the caller explicitly requested --model <id> and it is not present on disk
    # (nor reachable on an already-running engine when not --upstream), refuse loudly
    # instead of silently substituting another GGUF or launching an empty frontdoor.
    if req_model and chosen is None and not explicit_upstream:
        running_match = False
        if not dry_run:
            for kp in KNOWN_ENGINE_PORTS:
                if kp == port:
                    continue
                probed = probe_awzeal_endpoint(f"http://127.0.0.1:{kp}")
                if probed is not None and (
                    req_model.lower() in str(probed.get("model") or "").lower()
                ):
                    running_match = True
                    break
        if not running_match:
            err_msg = (
                f"Requested model '{req_model}' was not found in {mdir}. "
                f"Pull it first (`adk models pull {req_model}` or pass `--pull`)."
            )
            if as_json:
                print(json.dumps({"ok": False, "error": err_msg, "model": req_model}, indent=2))
            else:
                print(f"Error: {err_msg}", file=sys.stderr)
            return 1

    max_ctx = int(
        getattr(args, "max_context", 0)
        or (chosen.default_max_context if chosen else tier.default_max_context)
    )

    # Determine upstream engine: explicit --upstream, already-healthy local engine, or spawned child.
    upstream_url = explicit_upstream
    reused_existing = False
    if not upstream_url and not dry_run:
        for kp in KNOWN_ENGINE_PORTS:
            if kp == port:
                continue
            probed = probe_awzeal_endpoint(f"http://127.0.0.1:{kp}")
            if probed is not None:
                if not req_model or req_model.lower() in str(probed.get("model") or "").lower():
                    upstream_url = f"http://127.0.0.1:{kp}"
                    reused_existing = True
                    break

    backend_port = port + 100 if port < 65000 else port - 100
    engine_argv = (
        None
        if upstream_url
        else (_find_native_engine_argv(chosen, backend_port, max_ctx) if chosen else None)
    )
    if not upstream_url:
        upstream_url = f"http://127.0.0.1:{backend_port}"

    active_model_id = (
        chosen.id
        if chosen is not None
        else (req_model or tier.recommended_model_id)
    )

    plan = {
        "ok": True,
        "dry_run": dry_run,
        "host": host,
        "port": port,
        "frontdoor_url": f"http://{host}:{port}",
        "model_dir": str(mdir),
        "tier": tier.to_dict(),
        "os_tier": eff_os_tier or None,
        "b2_approved": b2_approved,
        "selected_model": chosen.to_dict() if chosen else None,
        "active_model_id": active_model_id,
        "max_context": max_ctx,
        "upstream_url": upstream_url,
        "reused_existing_engine": reused_existing,
        "engine_argv": engine_argv,
        "pull_hint": f"awzeal start --model-dir {mdir} --pull" if chosen is None else None,
        "endpoints": {
            "openai_chat": f"http://{host}:{port}/v1/chat/completions",
            "anthropic_messages": f"http://{host}:{port}/v1/messages",
            "models": f"http://{host}:{port}/v1/models",
            "health": f"http://{host}:{port}/health",
        },
    }

    req_cat = resolve_catalog_model(req_model) if req_model else None
    if req_model and chosen is None and not do_pull:
        want_label = req_cat.label if req_cat is not None else req_model
        want_repo = req_cat.hf_repo if req_cat is not None else req_model
        msg = (
            f"Requested model '{req_model}' ({want_label}) was not found in {mdir}.\n"
            f"Refusing to silently substitute another model. Pull it first:\n"
            f"  awzeal start --model {req_model} --model-dir {mdir} --pull\n"
            f"  # or: adk models pull {req_model}  ({want_repo})"
        )
        if as_json:
            print(json.dumps({"ok": False, "error": msg, "requested_model": req_model}, indent=2))
        else:
            print(msg, file=sys.stderr)
        return 1

    if dry_run:
        if as_json:
            print(json.dumps(plan, indent=2))
        else:
            print(f"[dry-run] awzeal start on http://{host}:{port}")
            print(f"  hardware tier : {tier.tier_label} ({tier.device_name}, {tier.vram_gb} GB VRAM)")
            if req_model:
                print(f"  requested     : {req_cat.label if req_cat else req_model}")
            else:
                print(f"  recommended   : {tier.recommended_display}")
            print(f"  model_dir     : {mdir} ({len(discovered)} local GGUF model(s) discovered)")
            if chosen:
                print(f"  selected gguf : {chosen.gguf_path} (vision={chosen.vision_ready}, mtp={chosen.mtp_ready})")
            else:
                hint_repo = req_cat.hf_repo if req_cat else tier.hf_repo
                print(
                    f"  selected gguf : (none on disk yet — add `--pull` to fetch {hint_repo})"
                )
            print(f"  max_context   : {max_ctx}")
            print(f"  endpoints     : /v1/chat/completions · /v1/messages · /v1/models · /health")
        return 0

    if not reused_existing and not explicit_upstream:
        if chosen is None:
            msg = (
                f"No GGUF weights found in {mdir} for tier '{tier.tier_label}'.\n"
                f"Pull verified weights in one command:\n"
                f"  awzeal start --model-dir {mdir} --port {port} --pull\n"
                f"Or pull a specific model:\n"
                f"  awzeal models --model-dir {mdir} --pull {tier.pull_model_id}"
            )
            if as_json:
                print(json.dumps({"ok": False, "error": msg, "tier": tier.to_dict()}, indent=2))
            else:
                print(msg, file=sys.stderr)
            return 1
        if engine_argv is None:
            msg = (
                f"Found weights {chosen.gguf_path.name}, but neither /opt/awzeal nor llama-server "
                "is installed on PATH. Run `adk bonsai-local --auto` once or pass `--upstream <url>`."
            )
            if as_json:
                print(json.dumps({"ok": False, "error": msg}, indent=2))
            else:
                print(msg, file=sys.stderr)
            return 1

    # Background daemon mode unless --foreground or --_serve-internal is passed.
    if not getattr(args, "foreground", False) and not getattr(args, "serve_internal", False):
        already = probe_awzeal_endpoint(f"http://{host}:{port}")
        if already is not None:
            if as_json:
                print(json.dumps({"ok": True, "already_running": True, **already}, indent=2))
            else:
                print(f"awzeal already running at http://{host}:{port} (model: {already['model']})")
            return 0

        log_dir = _aither_state_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "awzeal-frontdoor.log"
        bg_argv = [
            sys.executable,
            "-m",
            "adk.awzeal_cli",
            "start",
            "--host",
            host,
            "--port",
            str(port),
            "--model-dir",
            str(mdir),
            "--max-context",
            str(max_ctx),
            "--_serve-internal",
        ]
        if req_model:
            bg_argv.extend(["--model", req_model])
        if explicit_upstream:
            bg_argv.extend(["--upstream", explicit_upstream])
        if eff_os_tier:
            bg_argv.extend(["--os-tier", eff_os_tier])
        if b2_approved:
            bg_argv.append("--b2-approved")

        popen_kw: Dict[str, Any] = {"stdin": subprocess.DEVNULL}
        if sys.platform == "win32":
            popen_kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000
        else:
            popen_kw["start_new_session"] = True
        with open(log_file, "ab") as lf:
            proc = subprocess.Popen(bg_argv, stdout=lf, stderr=lf, **popen_kw)

        deadline = time.monotonic() + 45.0
        while time.monotonic() < deadline:
            probed = probe_awzeal_endpoint(f"http://{host}:{port}")
            if probed is not None:
                if as_json:
                    print(json.dumps({"ok": True, "pid": proc.pid, **probed}, indent=2))
                else:
                    print(f"awzeal ready on http://{host}:{port} (pid {proc.pid})")
                    print(f"  tier      : {tier.tier_label} ({tier.device_name})")
                    print(f"  model     : {probed['model']} (vision={probed['vision']}, mtp={probed['mtp']})")
                    print(f"  openai    : http://{host}:{port}/v1/chat/completions")
                    print(f"  anthropic : http://{host}:{port}/v1/messages")
                    print(f"  next      : awzeal launch claude")
                return 0
            if proc.poll() is not None:
                break
            time.sleep(0.4)

        err_msg = f"awzeal exited or timed out while starting; inspect {log_file}"
        if as_json:
            print(json.dumps({"ok": False, "error": err_msg}, indent=2))
        else:
            print(err_msg, file=sys.stderr)
        return 1

    # Foreground / internal daemon execution
    child_proc: Optional[subprocess.Popen[bytes]] = None
    if engine_argv is not None and not reused_existing and not explicit_upstream:
        log_dir = _aither_state_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        eng_log = log_dir / "awzeal-engine.log"
        with open(eng_log, "ab") as elf:
            child_proc = subprocess.Popen(
                engine_argv,
                stdin=subprocess.DEVNULL,
                stdout=elf,
                stderr=elf,
                start_new_session=(sys.platform != "win32"),
            )
        # Wait for child engine readiness
        eng_deadline = time.monotonic() + 120.0
        while time.monotonic() < eng_deadline:
            if probe_awzeal_endpoint(upstream_url) is not None:
                break
            if child_proc.poll() is not None:
                print(f"Engine exited ({child_proc.returncode}); see {eng_log}", file=sys.stderr)
                return 1
            time.sleep(0.5)

    runtime = FrontdoorRuntime(
        upstream_url=upstream_url,
        model=active_model_id,
        tier=tier,
        max_context=max_ctx,
        discovered_models=discovered,
        active_gguf=chosen.gguf_path.name if chosen else None,
        active_mmproj=chosen.mmproj_path.name if (chosen and chosen.mmproj_path) else None,
        active_mtp=chosen.mtp_path.name if (chosen and chosen.mtp_path) else None,
        os_tier=eff_os_tier,
        b2_approved=b2_approved,
    )
    server = create_frontdoor_server(host, port, runtime)
    state_doc = {
        "pid": os.getpid(),
        "engine_pid": child_proc.pid if child_proc is not None else None,
        "host": host,
        "port": port,
        "model": active_model_id,
        "os_tier": eff_os_tier or None,
        "b2_approved": b2_approved,
        "max_context": max_ctx,
        "upstream_url": upstream_url,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    write_private_text(state_file_path(), json.dumps(state_doc, indent=2) + "\n")

    if not getattr(args, "serve_internal", False):
        print(f"awzeal listening on http://{host}:{port} (upstream: {upstream_url})", flush=True)
        print("  OpenAI    : POST /v1/chat/completions", flush=True)
        print("  Anthropic : POST /v1/messages", flush=True)
        print("  Health    : GET  /health", flush=True)

    def _shutdown_handler(_sig: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown_handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if child_proc is not None and child_proc.poll() is None:
            child_proc.terminate()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    port = int(getattr(args, "port", DEFAULT_PORT) or DEFAULT_PORT)
    raw_dir = getattr(args, "model_dir", "") or ""
    mdir = Path(raw_dir).expanduser() if raw_dir else default_model_dir()
    as_json = bool(getattr(args, "json", False))

    tier = detect_hardware_tier()
    endpoint = resolve_active_endpoint(port=port)
    discovered = discover_model_dir(mdir, extra_dirs=_default_extra_search_dirs(raw_dir))

    raw_os_tier = (getattr(args, "os_tier", "") or "").strip()
    active_os_tier = ""
    if raw_os_tier:
        from adk.model_forge_cli import normalize_os_tier

        try:
            active_os_tier = normalize_os_tier(raw_os_tier)
        except ValueError as exc:
            if as_json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 2
    else:
        try:
            from adk.model_forge_cli import read_local_os_tier

            active_os_tier = str(read_local_os_tier().get("tier") or "aitheros")
        except Exception as exc:
            logger.debug("Could not read local OS tier: %s", exc)
            active_os_tier = "aitheros"

    payload = {
        "hardware": tier.to_dict(),
        "os_tier": active_os_tier,
        "server": endpoint,
        "model_dir": str(mdir),
        "local_models_count": len(discovered),
    }
    if as_json:
        print(json.dumps(payload, indent=2))
        return 0

    print(f"Hardware : {tier.device_name} ({tier.vram_gb} GB VRAM, {tier.ram_gb} GB RAM) -> {tier.tier_label}")
    print(f"OS Tier  : {active_os_tier}")
    print(f"Tier Pick: {tier.recommended_display}")
    if endpoint["online"]:
        tps_str = f"{endpoint['tok_per_sec']} tok/s" if endpoint.get("tok_per_sec") else "idle"
        vis_str = f"vision ({endpoint['mmproj']})" if endpoint.get("vision") else "text-only"
        mtp_str = " + MTP" if endpoint.get("mtp") else ""
        vram_str = f" · {endpoint['vram_mib']} MiB" if endpoint.get("vram_mib") else ""
        print(
            f"Server   : ONLINE at {endpoint['base_url']} · model={endpoint['model']} "
            f"· {vis_str}{mtp_str} · {tps_str}{vram_str} · ctx={endpoint['max_context']}"
        )
        print("Launch   : awzeal launch claude   (or: codex | copilot | opencode | cursor)")
    else:
        print(f"Server   : OFFLINE (start with: awzeal start --port {port})")
    print(f"Models   : {len(discovered)} GGUF weight(s) discovered in {mdir}")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    st_path = state_file_path()
    stopped_pids: List[int] = []
    if st_path.is_file():
        try:
            st = json.loads(st_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            st = {}
        fd_pid = int(st.get("pid") or 0)
        eng_pid = int(st.get("engine_pid") or 0)
        if fd_pid and _pid_is_ours(fd_pid, "awzeal_cli"):
            try:
                os.kill(fd_pid, signal.SIGTERM)
                stopped_pids.append(fd_pid)
            except OSError:
                pass
        if eng_pid and (_pid_is_ours(eng_pid, "awzeal") or _pid_is_ours(eng_pid, "llama-server")):
            try:
                os.kill(eng_pid, signal.SIGTERM)
                stopped_pids.append(eng_pid)
            except OSError:
                pass
        st_path.unlink(missing_ok=True)

    res = {"ok": True, "stopped_pids": stopped_pids}
    if as_json:
        print(json.dumps(res, indent=2))
    elif stopped_pids:
        print(f"Stopped awzeal (pids: {', '.join(str(p) for p in stopped_pids)})")
    else:
        print("No managed awzeal background process was running.")
    return 0


def cmd_models(args: argparse.Namespace) -> int:
    raw_dir = getattr(args, "model_dir", "") or ""
    mdir = Path(raw_dir).expanduser() if raw_dir else default_model_dir()
    pull_id = (getattr(args, "pull", "") or "").strip()
    as_json = bool(getattr(args, "json", False))

    if pull_id:
        try:
            out = pull_awzeal_model(
                pull_id,
                mdir,
                include_vision=not bool(getattr(args, "no_vision", False)),
                include_mtp=not bool(getattr(args, "no_mtp", False)),
            )
        except Exception as exc:  # noqa: BLE001
            if as_json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"awzeal models --pull failed: {exc}", file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(out, indent=2))
        return 0

    tier = detect_hardware_tier()
    discovered = discover_model_dir(mdir, extra_dirs=_default_extra_search_dirs(raw_dir))
    local_files = {d.gguf_path.name.lower() for d in discovered}

    catalog_rows = []
    for c in AWZEAL_CATALOG:
        fits = (c.min_vram_gb == 0.0) or (tier.vram_gb >= c.min_vram_gb - 0.5)
        catalog_rows.append({
            "id": c.id,
            "label": c.label,
            "tier": c.tier,
            "hf_repo": c.hf_repo,
            "file": c.file,
            "size_gb": round(c.size_bytes / (1024 ** 3), 2),
            "fits_hardware": fits,
            "downloaded": c.file.lower() in local_files,
            "has_vision_companion": c.mmproj is not None,
            "has_mtp_companion": c.mtp is not None,
        })

    if as_json:
        print(
            json.dumps(
                {
                    "model_dir": str(mdir),
                    "hardware": tier.to_dict(),
                    "local": [d.to_dict() for d in discovered],
                    "catalog": catalog_rows,
                },
                indent=2,
            )
        )
        return 0

    print(f"Model Directory: {mdir} (Hardware: {tier.device_name}, {tier.vram_gb} GB VRAM)")
    print("\nDiscovered Local GGUF Weights:")
    if not discovered:
        print("  (none yet — run `awzeal models --pull " + tier.pull_model_id + "`)")
    for d in discovered:
        extras = []
        if d.vision_ready and d.mmproj_path:
            extras.append(f"vision:{d.mmproj_path.name}")
        if d.mtp_ready and d.mtp_path:
            extras.append(f"mtp:{d.mtp_path.name}")
        ext_s = f" [{', '.join(extras)}]" if extras else ""
        print(f"  - {d.id:<30s} {d.size_bytes / (1024 ** 3):5.2f} GiB  {d.gguf_path}{ext_s}")

    print("\nOfficial Aitherium Hugging Face & Mirror Catalog:")
    for r in catalog_rows:
        state = "READY" if r["downloaded"] else ("FITS" if r["fits_hardware"] else "NEEDS MORE VRAM")
        print(f"  - {r['id']:<30s} {r['size_gb']:5.2f} GiB  [{state}]  https://huggingface.co/{r['hf_repo']}")
    return 0


def cmd_pull(args: argparse.Namespace) -> int:
    raw_dir = getattr(args, "model_dir", "") or ""
    mdir = Path(raw_dir).expanduser() if raw_dir else default_model_dir()
    as_json = bool(getattr(args, "json", False))
    try:
        out = pull_awzeal_model(
            args.model_id,
            mdir,
            include_vision=not bool(getattr(args, "no_vision", False)),
            include_mtp=not bool(getattr(args, "no_mtp", False)),
        )
    except Exception as exc:  # noqa: BLE001
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"awzeal pull: {exc}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(out, indent=2))
    return 0


def cmd_launch(args: argparse.Namespace) -> int:
    port = int(getattr(args, "port", DEFAULT_PORT) or DEFAULT_PORT)
    explicit_url = (getattr(args, "url", "") or "").strip()
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))
    extra = list(getattr(args, "extra_args", None) or [])
    if extra and extra[0] == "--":
        extra = extra[1:]

    if explicit_url:
        probed = probe_awzeal_endpoint(explicit_url)
        endpoint = explicit_url
    else:
        probed = resolve_active_endpoint(port=port)
        endpoint = str(probed["base_url"])

    srv_ctx = int(
        getattr(args, "max_context", 0)
        or (probed["max_context"] if probed else 32768)
    )
    chosen_model = (
        (getattr(args, "model", "") or "").strip()
        or (str(probed["model"]) if probed and probed.get("model") else "aitherzeal-35b")
    )
    raw_os_tier = (getattr(args, "os_tier", "") or "").strip()
    b2_approved = bool(getattr(args, "b2_approved", False))
    eff_os_tier = ""
    if raw_os_tier:
        from adk.model_forge_cli import normalize_os_tier

        try:
            eff_os_tier = normalize_os_tier(raw_os_tier)
        except ValueError as exc:
            if as_json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 2

    plan = prepare_agent_launch(
        args.agent,
        endpoint_url=endpoint,
        model=chosen_model,
        server_max_context=srv_ctx,
        extra_args=extra,
        dry_run=dry_run,
        os_tier=eff_os_tier,
        b2_approved=b2_approved,
    )

    if dry_run:
        summary = {k: v for k, v in plan.items() if k != "child_env"}
        # Redact actual minted secret credentials while keeping numeric *_TOKENS limits visible.
        secret_vars = {"ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AWZEAL_LOCAL_API_KEY"}
        redacted_env = {
            k: ("<redacted-0600-token>" if k in secret_vars else v)
            for k, v in plan["env_updates"].items()
        }
        summary["env_updates"] = redacted_env
        if as_json:
            print(json.dumps(summary, indent=2))
        else:
            b = plan["context_budget"]
            print(f"[dry-run] awzeal launch {plan['agent']} -> {plan['endpoint']} (model: {plan['model']})")
            print(
                f"  context  : agent_cap={b['agent_context_window']} · "
                f"auto_compact={b['auto_compact_window']} · "
                f"server_max={b['server_max_context']} "
                f"(headroom={b['reserved_headroom_tokens']} tok)"
            )
            print(f"  command  : {' '.join(plan['argv'])}")
            for ek, ev in redacted_env.items():
                print(f"  env      : {ek}={ev}")
        return 0

    # If launching Claude Code against a raw OpenAI-only engine (:8126 / :8098) with no /v1/messages,
    # auto-start the dual-protocol awzeal front door on `port` so Anthropic Messages API works seamlessly.
    if (
        not dry_run
        and not explicit_url
        and args.agent == "claude"
        and probed is not None
        and "/v1/messages" not in (probed.get("raw_health", {}).get("endpoints") or [])
    ):
        ns = argparse.Namespace(
            model_dir="",
            host=DEFAULT_HOST,
            port=port,
            model=chosen_model,
            max_context=srv_ctx,
            pull=False,
            upstream=endpoint,
            foreground=False,
            dry_run=False,
            json=True,
            serve_internal=False,
            os_tier=eff_os_tier,
            b2_approved=b2_approved,
        )
        if cmd_start(ns) == 0:
            endpoint = f"http://{DEFAULT_HOST}:{port}"
            plan = prepare_agent_launch(
                args.agent,
                endpoint_url=endpoint,
                model=chosen_model,
                server_max_context=srv_ctx,
                extra_args=extra,
                dry_run=False,
                os_tier=eff_os_tier,
                b2_approved=b2_approved,
            )

    exe = plan["argv"][0]
    if not (Path(exe).is_file() or shutil.which(exe)):
        msg = f"'{args.agent}' CLI executable ({exe!r}) was not found on PATH."
        if as_json:
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            print(msg, file=sys.stderr)
        return 127

    completed = subprocess.run(
        plan["argv"],
        env=plan["child_env"],
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return int(completed.returncode)


def cmd_lora(args: argparse.Namespace) -> int:
    """Manage hot-swappable LoRA adapters on a trusted local/mesh ``awzeal`` engine."""
    from adk.model_forge_cli import lora_list, lora_load, lora_unload, redact_secrets

    subcmd = getattr(args, "lora_command", None)
    as_json = bool(getattr(args, "json", False))
    engine_url = (getattr(args, "url", "") or "").strip()

    try:
        if subcmd == "list":
            code, res = lora_list(awzeal_url=engine_url)
            if as_json:
                print(json.dumps(redact_secrets(res), indent=2))
            elif res.get("ok"):
                adapters = res.get("adapters") or []
                print(f"Loaded LoRA adapters ({len(adapters)}) [{res['awzeal_url']}]:")
                if not adapters:
                    print("  (none)")
                for item in adapters:
                    if isinstance(item, dict):
                        aid = item.get("id", "?")
                        rank = item.get("rank", "?")
                        scale = item.get("scale", 0.0)
                        path = item.get("path", item.get("name", ""))
                        print(f"  - id={aid} rank={rank} scale={scale} {path}")
            else:
                print(f"Error (HTTP {code}): {redact_secrets(res)}", file=sys.stderr)
            return 0 if res.get("ok") else 1

        if subcmd == "load":
            code, res = lora_load(
                args.lora_path,
                name=(getattr(args, "name", "") or "").strip(),
                tenant_id=(getattr(args, "tenant", "") or "").strip(),
                scale=float(getattr(args, "scale", 1.0)),
                awzeal_url=engine_url,
                verify_awseal=not bool(getattr(args, "no_verify_awseal", False)),
                awseal_pubkey=(getattr(args, "awseal_pubkey", "") or "").strip(),
            )
            if as_json:
                print(json.dumps(redact_secrets(res), indent=2))
            elif res.get("ok"):
                print(
                    f"Loaded LoRA '{res.get('name')}' (id={res.get('id', '?')}) "
                    f"on {res['awzeal_url']} [awseal={res.get('awseal', {}).get('verified')}]"
                )
            else:
                print(f"Error (HTTP {code}): {redact_secrets(res)}", file=sys.stderr)
            return 0 if res.get("ok") else 1

        if subcmd == "unload":
            code, res = lora_unload(args.lora_id, awzeal_url=engine_url)
            if as_json:
                print(json.dumps(redact_secrets(res), indent=2))
            elif res.get("ok"):
                print(f"Unloaded LoRA id={res['id']} from {res['awzeal_url']}")
            else:
                print(f"Error (HTTP {code}): {redact_secrets(res)}", file=sys.stderr)
            return 0 if res.get("ok") else 1
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"awzeal lora error: {exc}", file=sys.stderr)
        return 1

    print("usage: awzeal lora {list | load <path> | unload <id>}", file=sys.stderr)
    return 1


# ---------------------------------------------------------------------------
# Parser Wiring (`awzeal` console_script + `adk awzeal` / `adk zeals`)
# ---------------------------------------------------------------------------


def _populate_subparsers(sub: Any) -> None:
    st_p = sub.add_parser(
        "start",
        help="Auto-detect hardware tier, discover/pull GGUF + mmproj + MTP, and serve OpenAI + Anthropic HTTP",
    )
    st_p.add_argument("--model-dir", default="", help="Local GGUF directory (default: ~/models)")
    st_p.add_argument("--host", default=DEFAULT_HOST, help="Bind host (default: 127.0.0.1)")
    st_p.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind port (default: 8000)")
    st_p.add_argument("--model", default="", help="Specific model id or GGUF filename")
    st_p.add_argument("--max-context", type=int, default=0, help="Server max context window (0 = tier default)")
    st_p.add_argument("--pull", action="store_true", help="Pull recommended verified GGUF if missing")
    st_p.add_argument("--upstream", default="", help="Attach front door to an existing local OpenAI engine URL")
    st_p.add_argument(
        "--os-tier",
        default="",
        help="Default OS tier header forwarded upstream (homeos|aitheros|upriseos|fairies)",
    )
    st_p.add_argument(
        "--b2-approved",
        action="store_true",
        help="Forward X-Aither-B2-Approved: true for Fairies spend-gated routes",
    )
    st_p.add_argument("--foreground", action="store_true", help="Run in foreground instead of backgrounding")
    st_p.add_argument("--dry-run", action="store_true", help="Print resolved tier, GGUF, and endpoints without starting")
    st_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    st_p.add_argument("--_serve-internal", dest="serve_internal", action="store_true", help=argparse.SUPPRESS)

    stat_p = sub.add_parser("status", help="Instant hardware tier, active model, VRAM/tok-s, and local model count")
    stat_p.add_argument("--port", type=int, default=DEFAULT_PORT, help="Front-door port to probe (default: 8000)")
    stat_p.add_argument("--model-dir", default="", help="Local GGUF directory (default: ~/models)")
    stat_p.add_argument("--os-tier", default="", help="Override displayed OS tier")
    stat_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    stop_p = sub.add_parser("stop", help="Stop the managed awzeal front-door and engine processes")
    stop_p.add_argument("--port", type=int, default=DEFAULT_PORT, help="Front-door port (default: 8000)")
    stop_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    mod_p = sub.add_parser("models", help="List discovered local GGUF + mmproj models and Aitherium HF catalog")
    mod_p.add_argument("--model-dir", default="", help="Local GGUF directory (default: ~/models)")
    mod_p.add_argument("--pull", default="", metavar="MODEL_ID", help="One-click verified pull into --model-dir")
    mod_p.add_argument("--no-vision", action="store_true", help="Skip mmproj vision companion when pulling")
    mod_p.add_argument("--no-mtp", action="store_true", help="Skip MTP speculative drafter companion when pulling")
    mod_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    pull_p = sub.add_parser("pull", help="One-click pull of verified Aitherium GGUF + mmproj + MTP weights")
    pull_p.add_argument("model_id", help="Model id (e.g. aitherzeal-35b-v2-ptq1_0-mote, aitherzeal-35b-v2-lb2-v2, aitherbits-4b-v2)")
    pull_p.add_argument("--model-dir", default="", help="Destination directory (default: ~/models)")
    pull_p.add_argument("--no-vision", action="store_true", help="Skip mmproj vision companion")
    pull_p.add_argument("--no-mtp", action="store_true", help="Skip MTP speculative drafter companion")
    pull_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    ln_p = sub.add_parser(
        "launch",
        help="Launch a coding agent wired to local awzeal with safe context-window headroom",
    )
    ln_p.add_argument("agent", choices=list(SUPPORTED_LAUNCH_AGENTS), help="Coding agent to launch")
    ln_p.add_argument("--model", default="", help="Override model id passed to the agent")
    ln_p.add_argument("--port", type=int, default=DEFAULT_PORT, help="Local awzeal port (default: 8000)")
    ln_p.add_argument("--url", default="", help="Explicit local awzeal base URL override")
    ln_p.add_argument("--max-context", type=int, default=0, help="Override server --max-context used for headroom")
    ln_p.add_argument(
        "--os-tier",
        default="",
        help="Export AITHER_OS_TIER to launched agent (homeos|aitheros|upriseos|fairies)",
    )
    ln_p.add_argument(
        "--b2-approved",
        action="store_true",
        help="Export AITHER_B2_APPROVED=1 for Fairies spend-gated routes",
    )
    ln_p.add_argument("--dry-run", action="store_true", help="Preview env, 0600 config, and context headroom without launching")
    ln_p.add_argument("--json", action="store_true", help="Emit JSON launch plan (with --dry-run)")

    lora_p = sub.add_parser(
        "lora",
        help="Hot-swap LoRA adapters on local/mesh awzeal engine (list | load | unload)",
    )
    lora_sub = lora_p.add_subparsers(dest="lora_command")

    ll_p = lora_sub.add_parser("list", help="List currently loaded LoRA adapters")
    ll_p.add_argument(
        "--url", default="", help="Trusted awzeal engine URL (default: http://127.0.0.1:8126)"
    )
    ll_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    ld_p = lora_sub.add_parser("load", help="Verify awseal and hotload a .lora.gguf adapter")
    ld_p.add_argument("lora_path", help="Local path to .lora.gguf")
    ld_p.add_argument("--name", default="", help="Adapter display name")
    ld_p.add_argument(
        "--tenant", default="", help="Owning tenant ID (enforces tenant isolation)"
    )
    ld_p.add_argument("--scale", type=float, default=1.0, help="LoRA scale factor (default: 1.0)")
    ld_p.add_argument(
        "--url", default="", help="Trusted awzeal engine URL (default: http://127.0.0.1:8126)"
    )
    ld_p.add_argument(
        "--awseal-pubkey", default="", help="Expected Ed25519 publisher pubkey hex"
    )
    ld_p.add_argument(
        "--no-verify-awseal",
        action="store_true",
        help="Skip local awseal signature check (unsigned local dev only)",
    )
    ld_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    lu_p = lora_sub.add_parser("unload", help="Unload a hot-mounted LoRA adapter by id")
    lu_p.add_argument("lora_id", help="Adapter id to unload")
    lu_p.add_argument(
        "--url", default="", help="Trusted awzeal engine URL (default: http://127.0.0.1:8126)"
    )
    lu_p.add_argument("--json", action="store_true", help="Machine-readable JSON output")


def add_parser(sub: Any) -> None:
    """Register ``adk awzeal`` (and alias ``adk zeals``) onto top-level ``adk`` subparsers."""
    p = sub.add_parser(
        "awzeal",
        aliases=["zeals"],
        help="Local awzeal inference, LoRA hotload & agent launcher (start|status|models|lora)",
        epilog=(
            "Sovereign stack: awsh (bash + AI) · awdk (Python + AI) · "
            "awnix (Linux + AI) · AitherOS (Mac + RHEL)"
        ),
    )
    az_sub = p.add_subparsers(dest="awzeal_command")
    _populate_subparsers(az_sub)


def run(args: argparse.Namespace) -> int:
    """Dispatch ``awzeal`` / ``adk awzeal`` / ``adk zeals`` subcommands."""
    cmd = getattr(args, "awzeal_command", None)
    handlers = {
        "start": cmd_start,
        "status": cmd_status,
        "stop": cmd_stop,
        "models": cmd_models,
        "pull": cmd_pull,
        "launch": cmd_launch,
        "lora": cmd_lora,
    }
    handler = handlers.get(cmd or "")
    if handler is None:
        print(
            "usage: awzeal {start | status | stop | models | pull | lora | "
            "launch <claude|codex|copilot|opencode|cursor>}",
            file=sys.stderr,
        )
        return 1
    return handler(args)


def build_standalone_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="awzeal",
        description="3-command local awzeal inference & coding-agent front door",
        epilog="Sovereign stack: awsh (bash + AI) · awdk (Python + AI) · awnix (Linux + AI) · AitherOS (Mac + RHEL)",
    )
    sub = parser.add_subparsers(dest="awzeal_command")
    _populate_subparsers(sub)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    passthrough: List[str] = []
    if "--" in raw:
        sep = raw.index("--")
        passthrough = raw[sep + 1 :]
        raw = raw[:sep]
    parser = build_standalone_parser()
    if raw and raw[0] == "launch":
        args, unknown = parser.parse_known_args(raw)
        args.extra_args = [*unknown, *passthrough]
    else:
        args = parser.parse_args(raw)
        if passthrough:
            args.extra_args = passthrough
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
