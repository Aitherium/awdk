"""``adk bonsai-local`` without containers: every Bonsai size, natively, on Windows/macOS/Linux.

What it does, in order (each step is idempotent, so a re-run resumes):

  1. measure   RAM and GPU memory (``llamacpp_setup.detect_accel``)
  2. choose    the size: ``--model <id>`` or ``--auto`` = the largest size that fits
               (on the GPU when there is one, else in system RAM) -- ``plan_sizes``
  3. server    the PrismML llama.cpp fork, pinned to ``PRISM_RELEASE``, sha256-checked
               against the digest GitHub publishes for that asset. ONE binary serves
               every size: Bonsai 1 Q1_0 needs the fork's 1-bit kernels, and Bonsai 2
               needs its Walsh-Hadamard transform -- a stock llama.cpp loads a Bonsai 2
               file without a warning and answers in gibberish.
  4. weights   from weights.aitherium.com (HuggingFace as the fallback rung), size- and
               sha256-checked; a file that fails either check is deleted
  5. autostart a hidden Task Scheduler task (Windows), a systemd user unit (Linux) or a
               LaunchAgent (macOS), started now
  6. prove it  ``/health``, one chat answer AND one tool call (``smoke_test``)

The server binds 127.0.0.1 only, serves ONE request at a time (``-np 1``) and answers
as the model name ``bonsai-local`` on :8090 -- the port the ``bonsai-local`` backend
preset already dials.

State lives in ``~/.aither/bonsai-local.json``; ``status_report()`` is the one JSON
answer the Desk app reads (``adk bonsai-local --status --json``).

Stdlib only, Python 3.10-compatible.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from adk import llamacpp_setup as lcs
from adk._tls import urllib_context
from adk.local_backends import local_install_name

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# What we serve
# ---------------------------------------------------------------------------

DEFAULT_PORT = 8090
SERVED_NAME = "bonsai-local"
DEFAULT_CTX = 8192
WEIGHTS_BASE = "https://weights.aitherium.com"
HF_BASE = "https://huggingface.co/{repo}/resolve/main/{file}"

#: The PrismML fork release every size is served with. prism-b12128 (2026-10-31) is the
#: first pinned build that loads Hadamard v2 (Bonsai 2 2B/4B/9B; prism-b10685 refused
#: them with "unsupported prism.hadamard.version: 2"). Some tags (prism-b10687) ship no
#: llama-* archives at all, so never bump without listing the release's assets first.
PRISM_RELEASE = "prism-b12128-d7b2896"
PRISM_DOWNLOAD = "https://github.com/PrismML-Eng/llama.cpp/releases/download/" + PRISM_RELEASE

#: (os, arch, build) -> (asset, sha256). Digests are the ones GitHub publishes for the
#: release's assets (``gh api repos/PrismML-Eng/llama.cpp/releases/tags/<tag>``).
PRISM_ASSETS: Dict[Tuple[str, str, str], Tuple[str, str]] = {
    ("windows", "x64", "cpu"): (
        "llama-prism-b12128-d7b2896-bin-win-cpu-x64.zip",
        "a6e41db401ce93a28f4a2ed20fb7809455302231dd37037c9f1b4505d33fe00b"),
    ("windows", "arm64", "cpu"): (
        "llama-prism-b12128-d7b2896-bin-win-cpu-arm64.zip",
        "e958470735549873af6f660424c20e8d227b1f9842600f91671185396e0f2ef6"),
    ("windows", "x64", "vulkan"): (
        "llama-prism-b12128-d7b2896-bin-win-vulkan-x64.zip",
        "ec1479514a34272c815b3d194046d27003867aa9c95069d9cd3031b5c31e01ff"),
    ("windows", "x64", "cuda"): (
        "llama-prism-b12128-d7b2896-bin-win-cuda-12.4-x64.zip",
        "14969ae6831abfc836295e8f4b8e09e686a063b559a8c974412001d9f5ce4f7f"),
    ("linux", "x64", "cpu"): (
        "llama-prism-b12128-d7b2896-bin-ubuntu-x64.tar.gz",
        "67bdd24e458715fd2fbb128297c44f480b3b4bbea254adf5e571feb3e82c5f53"),
    ("linux", "arm64", "cpu"): (
        "llama-prism-b12128-d7b2896-bin-ubuntu-arm64.tar.gz",
        "2f292d018686ad5cbba5743dbbcaaf8999fa8acb20a8b376090d91c5e7e8c35c"),
    ("linux", "x64", "vulkan"): (
        "llama-prism-b12128-d7b2896-bin-ubuntu-vulkan-x64.tar.gz",
        "a73a76f26b161e2fff3815cc3ae6f1daeee5991e1269982561aa620e8e07cca4"),
    ("linux", "arm64", "vulkan"): (
        "llama-prism-b12128-d7b2896-bin-ubuntu-vulkan-arm64.tar.gz",
        "ae8ecf507d7544d489191d121887832f84387d966a37d42bc30106277dec60a4"),
    ("linux", "x64", "cuda"): (
        "llama-prism-b12128-d7b2896-bin-linux-cuda-12.4-x64.tar.gz",
        "0d31cc673f400004533ff407a133d957f7fc322e67457958693f752c6d87d342"),
    ("macos", "arm64", "metal"): (
        "llama-prism-b12128-d7b2896-bin-macos-arm64.tar.gz",
        "7072bcece7b2ae5cc97db85b65f4a57d96a4f1b926555bc97cf48d6357b3e532"),
    ("macos", "arm64", "cpu"): (
        "llama-prism-b12128-d7b2896-bin-macos-arm64.tar.gz",
        "7072bcece7b2ae5cc97db85b65f4a57d96a4f1b926555bc97cf48d6357b3e532"),
    ("macos", "x64", "cpu"): (
        "llama-prism-b12128-d7b2896-bin-macos-x64.tar.gz",
        "50aa0c304908a12a6ddea723c111bd6abb91fbd6a8ccbb573874f47fb801d14f"),
}

#: The Windows CUDA build ships without the CUDA runtime; without these DLLs beside the
#: exe, llama-server silently runs on the CPU.
PRISM_WIN_CUDART = (
    "cudart-llama-bin-win-cuda-12.4-x64.zip",
    "8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6",
)


@dataclass(frozen=True)
class WeightFile:
    """One GGUF: its name on the mirror and on HuggingFace, its exact size and sha256."""

    file: str
    hf_repo: str
    size_bytes: int
    sha256: str
    #: Working memory (GB) to serve it at DEFAULT_CTX: weights + KV cache + runtime.
    ram_gb: float
    vram_gb: float


@dataclass(frozen=True)
class BonsaiSize:
    """One size Jason can pick. Bonsai 2 has two weight files; the hardware picks one."""

    id: str
    label: str
    generation: int
    params: str
    #: quant -> file. Bonsai 1: {"Q1_0"}; Bonsai 2: {"PQ2_0", "PTQ1_0"}.
    weights: Dict[str, WeightFile]


# Sizes and sha256 are HuggingFace's LFS records for prism-ml's repos, and the mirror
# answers the same byte counts (ranged GET, 2026-10-22). ram_gb/vram_gb follow the
# selfhost-bonsai sizing table; the 27B's 8 GB class was measured on the fleet (7.1 GB
# resident at 131k context).
BONSAI_SIZES: Dict[str, BonsaiSize] = {
    "bonsai-1.7b": BonsaiSize(
        "bonsai-1.7b", "Bonsai 1.7B", 1, "1.7B",
        {"Q1_0": WeightFile(
            "Bonsai-1.7B-Q1_0.gguf", "prism-ml/Bonsai-1.7B-gguf", 248_302_272,
            "3d7c6c90dd98717a203adb22d5eacd2581850e40aa5327e144b97766cae5f7e3", 2.0, 1.5)},
    ),
    "bonsai-4b": BonsaiSize(
        "bonsai-4b", "Bonsai 4B", 1, "4B",
        {"Q1_0": WeightFile(
            "Bonsai-4B-Q1_0.gguf", "prism-ml/Bonsai-4B-gguf", 572_270_624,
            "4524b3f997f0f06444e568d1f26e2efd69effa3218c7ad3047432fb171e42168", 3.0, 2.5)},
    ),
    "bonsai-8b": BonsaiSize(
        "bonsai-8b", "Bonsai 8B", 1, "8B",
        {"Q1_0": WeightFile(
            "Bonsai-8B-Q1_0.gguf", "prism-ml/Bonsai-8B-gguf", 1_158_654_496,
            "284a335aa3fb2ced3b1b01fcb40b08aa783e3b70832767f0dd2e3fdfa134bd54", 5.0, 4.0)},
    ),
    "bonsai-27b": BonsaiSize(
        "bonsai-27b", "Bonsai 27B (first generation)", 1, "27B",
        {"Q1_0": WeightFile(
            "Bonsai-27B-Q1_0.gguf", "prism-ml/Bonsai-27B-gguf", 3_803_452_480,
            "17ef842e47450caeb8eaa3ebfbbab5d2f2278b62b79be107985fb69a2f819aa0", 8.0, 7.0)},
    ),
    # Bonsai 2 small sizes: PrismML ships PTQ1_0 only, so every backend serves that file.
    # They need Hadamard v2, i.e. PRISM_RELEASE >= prism-b12128. Byte counts and sha256 from
    # the models catalogue; ram_gb/vram_gb sized like the Bonsai 1 file of similar size.
    "bonsai2-2b": BonsaiSize(
        "bonsai2-2b", "Bonsai 2 2B", 2, "2B",
        {"PTQ1_0": WeightFile(
            "Ternary-Bonsai-2-2B-PTQ1_0.gguf", "prism-ml/Ternary-Bonsai-2-2B-gguf", 429_183_456,
            "36061ad406df8a4903a6db005be350c50fabfaf717f9ef0acf4b76adcd9929fa", 2.0, 1.5)},
    ),
    "bonsai2-4b": BonsaiSize(
        "bonsai2-4b", "Bonsai 2 4B", 2, "4B",
        {"PTQ1_0": WeightFile(
            "Ternary-Bonsai-2-4B-PTQ1_0.gguf", "prism-ml/Ternary-Bonsai-2-4B-gguf", 949_549_920,
            "56711263ec9a9ffeaa74a3a0e58dece8127cf9268404746c721113ca76994d60", 3.0, 2.5)},
    ),
    "bonsai2-9b": BonsaiSize(
        "bonsai2-9b", "Bonsai 2 9B", 2, "9B",
        {"PTQ1_0": WeightFile(
            "Ternary-Bonsai-2-9B-PTQ1_0.gguf", "prism-ml/Ternary-Bonsai-2-9B-gguf",
            1_997_486_976,
            "3561df7ac7d26a71ffa991ac2db740b10841c3a350aa2676ccd3ff5d428b4e8b", 5.0, 4.0)},
    ),
    "bonsai2-27b": BonsaiSize(
        "bonsai2-27b", "Bonsai 2 27B", 2, "27B",
        {
            # CUDA / Metal fast lane.
            "PQ2_0": WeightFile(
                "Ternary-Bonsai-2-27B-PQ2_0.gguf", "prism-ml/Ternary-Bonsai-2-27B-gguf",
                7_206_168_928,
                "3907dc1658db1f78a9826bf8d5bcb8dc65db0d466388937af57f2294fae62ec1", 12.0, 10.0),
            # CPU / Vulkan: the smallest Bonsai 2 file.
            "PTQ1_0": WeightFile(
                "Ternary-Bonsai-2-27B-PTQ1_0.gguf", "prism-ml/Ternary-Bonsai-2-27B-gguf",
                5_946_648_928,
                "53107f530aa52eb00912263ab1ee29bd199261c87cd7b4ad4ca1318c1fe33ee3", 12.0, 8.0),
        },
    ),
}

#: Every size, largest download first (what ``plan_sizes`` lists and ``--model`` accepts).
SIZE_ORDER = ["bonsai2-27b", "bonsai-27b", "bonsai2-9b", "bonsai-8b", "bonsai2-4b",
              "bonsai-4b", "bonsai2-2b", "bonsai-1.7b"]

#: The order ``--auto`` tries sizes in: best MEASURED quality first, not biggest. AitherBench
#: overall (models catalogue): Bonsai 2 27B 0.90, Bonsai 27B 0.81, Bonsai 4B 0.53, Bonsai 8B
#: 0.43, Bonsai 1.7B 0.29. Bonsai 8B scores below the 4B, so ``--auto`` never picks it (it
#: stays installable by name). Bonsai 2 2B/4B/9B are the newer generation and sit above the
#: Bonsai 1 size they replace.
AUTO_ORDER = ["bonsai2-27b", "bonsai-27b", "bonsai2-9b", "bonsai2-4b", "bonsai-4b",
              "bonsai2-2b", "bonsai-1.7b"]

#: Share of each memory pool a model may take. The rest stays with the OS, the
#: browser and the apps the person is actually using.
GPU_SHARE = 0.85
RAM_SHARE = 0.5
UNIFIED_SHARE = 0.6  # Apple Silicon: one pool for both


def home_dir() -> Path:
    return Path.home() / ".aither"


def state_path() -> Path:
    return home_dir() / "bonsai-local.json"


def models_dir() -> Path:
    return home_dir() / "models"


def server_dir(build: str) -> Path:
    return home_dir() / "bonsai" / f"{PRISM_RELEASE}-{build}"


def log_path() -> Path:
    return home_dir() / "logs" / "bonsai-local.log"


# ---------------------------------------------------------------------------
# Choosing: which size, where, which file
# ---------------------------------------------------------------------------

@dataclass
class SizePlan:
    """How one size would run on this machine."""

    id: str
    label: str
    generation: int
    quant: str
    file: str
    disk_bytes: int
    fits: bool
    #: "gpu" | "cpu" | "" (does not fit)
    placement: str
    #: The llama.cpp build to run it with: cpu | cuda | vulkan | metal
    build: str
    need_gb: float
    reason: str

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _has_gpu(accel: lcs.AccelInfo) -> bool:
    return accel.kind in ("cuda", "metal") or (accel.kind == "vulkan" and accel.vram_gb >= 2)


def plan_size(size: BonsaiSize, accel: lcs.AccelInfo) -> SizePlan:
    """Where ``size`` runs on this hardware (GPU first, else system RAM), or that it does not fit.

    Bonsai 2's file follows the placement: PQ2_0 on a CUDA/Metal GPU, PTQ1_0 everywhere
    else (CPU and Vulkan), as PrismML ships them.
    """
    def plan(quant: str, fits: bool, placement: str, build: str, need: float,
             reason: str) -> SizePlan:
        w = size.weights[quant]
        return SizePlan(size.id, size.label, size.generation, quant, w.file, w.size_bytes,
                        fits, placement, build, need, reason)

    small_q = "PTQ1_0" if size.generation == 2 else "Q1_0"
    fast_q = "PQ2_0" if size.generation == 2 and "PQ2_0" in size.weights else small_q

    if accel.kind == "metal":
        pool = accel.ram_gb * UNIFIED_SHARE
        need = size.weights[fast_q].ram_gb
        if need <= pool:
            return plan(fast_q, True, "gpu", "metal", need,
                        f"needs {need:g} GB of {pool:.1f} GB usable unified memory")
        return plan(fast_q, False, "", "", need,
                    f"needs {need:g} GB; this Mac has {pool:.1f} GB to spare")

    if _has_gpu(accel):
        gpu_q = fast_q if accel.kind == "cuda" else small_q
        need = size.weights[gpu_q].vram_gb
        pool = accel.vram_gb * GPU_SHARE
        if need <= pool:
            return plan(gpu_q, True, "gpu", accel.kind, need,
                        f"needs {need:g} GB of {pool:.1f} GB usable GPU memory")

    need = size.weights[small_q].ram_gb
    pool = accel.ram_gb * RAM_SHARE
    if need <= pool:
        return plan(small_q, True, "cpu", "cpu", need,
                    f"runs on the processor: needs {need:g} GB of {pool:.1f} GB usable memory")
    return plan(small_q, False, "", "", need,
                f"needs {need:g} GB; this computer has {pool:.1f} GB to spare")


def plan_sizes(accel: lcs.AccelInfo) -> List[SizePlan]:
    """Every size, largest first, with where it would run here."""
    return [plan_size(BONSAI_SIZES[i], accel) for i in SIZE_ORDER]


def recommend(accel: lcs.AccelInfo, plans: Optional[List[SizePlan]] = None) -> Optional[SizePlan]:
    """``--auto``: the best size (``AUTO_ORDER``) that fits on the GPU; with no GPU fit, the
    best that fits in RAM.

    A GPU box prefers what the GPU can hold over a bigger size in system RAM: the same
    model on the processor is the slow path, so it is the fallback, not the pick.
    None when not even the 1.7B fits.
    """
    plans = plans if plans is not None else plan_sizes(accel)
    rank = {sid: i for i, sid in enumerate(AUTO_ORDER)}
    plans = sorted((p for p in plans if p.id in rank), key=lambda p: rank[p.id])
    gpu = [p for p in plans if p.fits and p.placement == "gpu"]
    if gpu:
        return gpu[0]
    cpu = [p for p in plans if p.fits]
    return cpu[0] if cpu else None


def override_placement(plan: SizePlan, size: BonsaiSize, accel: lcs.AccelInfo,
                       backend: str = "", quant: str = "") -> SizePlan:
    """Apply ``--backend`` / ``--quant`` to a plan. Explicit choices win over the fit check."""
    if backend:
        placement = "cpu" if backend == "cpu" else "gpu"
        if not quant and size.generation == 2:
            if backend in ("cuda", "metal") and "PQ2_0" in size.weights:
                quant = "PQ2_0"
            elif "PTQ1_0" in size.weights:
                quant = "PTQ1_0"
            else:
                quant = next(iter(size.weights))
        plan = SizePlan(plan.id, plan.label, plan.generation, plan.quant, plan.file,
                        plan.disk_bytes, True, placement, backend, plan.need_gb,
                        f"--backend {backend}")
    if quant:
        if quant not in size.weights:
            raise ValueError(f"{size.label} ships {', '.join(size.weights)}, not {quant}")
        w = size.weights[quant]
        plan = SizePlan(plan.id, plan.label, plan.generation, quant, w.file, w.size_bytes,
                        True, plan.placement or "cpu", plan.build or "cpu", plan.need_gb,
                        plan.reason)
    return plan


# ---------------------------------------------------------------------------
# The server binary
# ---------------------------------------------------------------------------

def server_asset(os_family: str, arch: str, build: str) -> Tuple[str, str, str]:
    """(url, sha256, actual_build) for this platform; an unshipped build falls to the CPU one."""
    key = (os_family, arch or "x64", build)
    if key not in PRISM_ASSETS:
        key = (os_family, arch or "x64", "cpu")
    if key not in PRISM_ASSETS:
        raise LookupError(f"the PrismML fork ships no build for {os_family}/{arch}")
    asset, sha = PRISM_ASSETS[key]
    return f"{PRISM_DOWNLOAD}/{asset}", sha, key[2]


def _binary_name(os_family: str) -> str:
    return "llama-server.exe" if os_family == "windows" else "llama-server"


def _safe_extract(archive: Path, dest: Path) -> None:
    """Unpack a release archive, refusing any member that would land outside ``dest``."""
    root = dest.resolve()

    def inside(name: str) -> bool:
        target = (dest / name).resolve()
        return target == root or root in target.parents

    if archive.name.endswith(".tar.gz"):
        with tarfile.open(archive, "r:gz") as tf:
            members = tf.getmembers()

            def link_ok(m: tarfile.TarInfo) -> bool:
                if m.issym():  # relative to the link's own directory (lib*.so -> lib*.so.0)
                    return inside(os.path.join(os.path.dirname(m.name), m.linkname))
                if m.islnk():  # relative to the archive root
                    return inside(m.linkname)
                return True

            bad = [m.name for m in members if not inside(m.name) or not link_ok(m)]
            if bad:
                raise ValueError(f"archive member outside the install dir: {bad[0]}")
            tf.extractall(dest)  # noqa: S202 - every member checked above
    else:
        with zipfile.ZipFile(archive) as zf:
            bad = [n for n in zf.namelist() if not inside(n)]
            if bad:
                raise ValueError(f"archive member outside the install dir: {bad[0]}")
            zf.extractall(dest)  # noqa: S202 - every member checked above


def find_server(build: str, os_family: str) -> Optional[Path]:
    d = server_dir(build)
    found = sorted(d.rglob(_binary_name(os_family))) if d.is_dir() else []
    return found[0] if found else None


def install_server(accel: lcs.AccelInfo, build: str, dry_run: bool = False,
                   download: Callable[..., bool] = lcs._download) -> Optional[Path]:
    """The pinned PrismML llama-server for ``build``, downloaded and sha256-checked once."""
    url, sha, actual = server_asset(accel.os_family, accel.arch, build)
    if actual != build:
        print(f"  NOTE: the PrismML fork ships no {build} build for {accel.os_family}; "
              "using its CPU build")
    existing = find_server(actual, accel.os_family)
    if existing:
        print(f"  Server: {existing} ({PRISM_RELEASE}, {actual})")
        return existing
    dest = server_dir(actual)
    if dry_run:
        print(f"  [DRY] Would download {url}")
        return dest / _binary_name(accel.os_family)
    dest.mkdir(parents=True, exist_ok=True)
    archive = dest / url.rsplit("/", 1)[-1]
    if not download(url, archive, f"llama.cpp {PRISM_RELEASE} ({actual})", expected_sha256=sha):
        return None
    try:
        _safe_extract(archive, dest)
    except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as e:
        print(f"  ERROR: could not unpack {archive.name}: {e}", file=sys.stderr)
        return None
    finally:
        archive.unlink(missing_ok=True)
    if accel.os_family == "windows" and actual == "cuda":
        rt_name, rt_sha = PRISM_WIN_CUDART
        rt = dest / rt_name
        if download(f"{PRISM_DOWNLOAD}/{rt_name}", rt, "CUDA runtime", expected_sha256=rt_sha):
            try:
                binary_dir = (find_server(actual, accel.os_family) or dest).parent
                _safe_extract(rt, binary_dir)
            except (OSError, ValueError, zipfile.BadZipFile) as e:
                print(f"  WARNING: CUDA runtime unpack failed ({e}); the server will run "
                      "on the processor", file=sys.stderr)
            finally:
                rt.unlink(missing_ok=True)
    binary = find_server(actual, accel.os_family)
    if binary is None:
        print("  ERROR: llama-server is not in the release archive", file=sys.stderr)
        return None
    if accel.os_family != "windows":
        for exe in binary.parent.iterdir():
            if exe.is_file() and (exe.name.startswith("llama-") or exe.suffix in ("", ".so")):
                exe.chmod(exe.stat().st_mode | 0o755)
    print(f"  Server: {binary} ({PRISM_RELEASE}, {actual})")
    return binary


# ---------------------------------------------------------------------------
# The weights
# ---------------------------------------------------------------------------

def weights_present(w: WeightFile, path: Optional[Path] = None) -> bool:
    """On disk at the catalogued size. The sha256 was checked when it was downloaded."""
    p = path or (models_dir() / w.file)
    try:
        return p.is_file() and p.stat().st_size == w.size_bytes
    except OSError:
        return False


def _download_resumable(url: str, dest: Path, w: WeightFile,
                        progress: Callable[[str], None] = print) -> bool:
    """Stream ``url`` into ``dest.part`` (resuming one left by an earlier run), then verify.

    Size AND sha256 must match before the file gets its real name; a mismatch deletes it.
    """
    part = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    stalls = 0
    while True:
        have = part.stat().st_size if part.exists() else 0
        if have >= w.size_bytes:
            break
        headers = {"User-Agent": "Mozilla/5.0 (awdk bonsai-local)"}
        if have:
            headers["Range"] = f"bytes={have}-"
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=60, context=urllib_context()) as resp:  # noqa: S310 - https only
                if have and resp.status != 206:
                    have = 0  # the server ignored Range: start over
                with open(part, "ab" if have else "wb") as f:
                    last_pct = -1
                    while True:
                        chunk = resp.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                        have += len(chunk)
                        pct = int(have * 100 / w.size_bytes)
                        if pct != last_pct:
                            last_pct = pct
                            progress(f"  Downloading {w.file}: {pct}% "
                                     f"({have / 1e9:.2f} of {w.size_bytes / 1e9:.2f} GB)")
            stalls = 0
        except urllib.error.HTTPError as e:
            print(f"  {url}: HTTP {e.code}", file=sys.stderr)
            return False
        except (OSError, ConnectionError) as e:
            stalls += 1
            if stalls >= 5:
                print(f"  Download kept failing ({e}); run the same command again to resume.",
                      file=sys.stderr)
                return False
            time.sleep(min(30, 3 * stalls))
    if part.stat().st_size != w.size_bytes:
        print(f"  ERROR: {w.file} is {part.stat().st_size} bytes, expected {w.size_bytes}; "
              "deleted it", file=sys.stderr)
        part.unlink(missing_ok=True)
        return False
    if not lcs.verify_sha256(part, w.sha256, w.file):
        return False  # verify_sha256 already deleted it
    os.replace(part, dest)
    return True


def _weight_search_dirs() -> List[Path]:
    """Candidate directories checked for already-downloaded Bonsai GGUF files (G10)."""
    home = Path.home()
    dirs: List[Path] = [
        models_dir(),
        home_dir() / "bonsai" / "models",
        home / ".aitherium" / "bonsai" / "models",
    ]
    try:
        from adk.models.serve import models_dir as _serve_models_dir

        serve_dir = _serve_models_dir()
        if serve_dir not in dirs:
            dirs.append(serve_dir)
    except (ImportError, OSError) as exc:
        logger.debug("adk.models.serve.models_dir unavailable: %s", exc)
    out: List[Path] = []
    seen: set[str] = set()
    for d in dirs:
        key = str(d)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def find_existing_weights(w: WeightFile) -> Optional[Path]:
    """Return an existing matching-size GGUF across ``~/.aither/models``,
    ``~/.aither/bonsai/models``, and ``~/.aitherium/bonsai/models`` (from ``adk models pull``).
    """
    for d in _weight_search_dirs():
        cand = d / w.file
        if weights_present(w, cand):
            return cand
    return None


def install_weights(w: WeightFile, dry_run: bool = False,
                    fetch: Callable[..., bool] = _download_resumable) -> Optional[Path]:
    """The GGUF in ~/.aither/models (reusing ~/.aitherium/bonsai/models if already pulled)."""
    existing = find_existing_weights(w)
    if existing is not None:
        print(f"  Weights: {existing} (already here)")
        return existing
    dest = models_dir() / w.file
    urls = [f"{WEIGHTS_BASE}/{w.file}", HF_BASE.format(repo=w.hf_repo, file=w.file)]
    if dry_run:
        print(f"  [DRY] Would download {urls[0]} ({w.size_bytes / 1e9:.2f} GB)")
        return dest
    if dest.exists():
        print(f"  ERROR: {dest} exists but is not the catalogued {w.file}; move it and "
              "run again. Nothing was changed.", file=sys.stderr)
        return None
    for url in urls:
        print(f"  Weights: {url}")
        if fetch(url, dest, w):
            return dest
    return None


# ---------------------------------------------------------------------------
# Serving
# ---------------------------------------------------------------------------

def server_argv(binary: Path, model: Path, port: int, plan: SizePlan,
                ctx: int = DEFAULT_CTX) -> List[str]:
    """llama-server on loopback, one request at a time, tool calling on (``--jinja``)."""
    argv = [str(binary), "-m", str(model), "--host", "127.0.0.1", "--port", str(port),
            "-np", "1", "-c", str(ctx), "--jinja", "--alias", SERVED_NAME]
    argv += ["-ngl", "99" if plan.placement == "gpu" else "0"]
    if plan.generation == 2:
        # PrismML's sampling for Bonsai 2, and a bound on its <think> block.
        argv += ["-fa", "on", "--temp", "1.0", "--top-p", "0.95", "--top-k", "20",
                 "--reasoning-budget", "2048"]
    return argv


def _http_json(url: str, body: Optional[dict] = None, timeout: float = 5.0) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - loopback
        return json.loads(r.read() or b"null")


def serving(port: int) -> bool:
    """OUR model answers on ``port`` -- not merely something listening there."""
    try:
        data = _http_json(f"http://127.0.0.1:{port}/v1/models", timeout=3)
    except (OSError, ValueError):
        return False
    ids = [m.get("id") for m in (data or {}).get("data", []) if isinstance(m, dict)]
    return SERVED_NAME in ids


def wait_until_serving(port: int, timeout_s: float = 300.0,
                       sleep: Callable[[float], None] = time.sleep,
                       proc: Optional[subprocess.Popen] = None,
                       poll_interval: float = 0.5) -> bool:
    """Wait until ``serving(port)`` is True, aborting immediately if ``proc`` exits."""
    waited = 0.0
    step = max(0.1, float(poll_interval))
    while waited < timeout_s:
        if proc is not None and proc.poll() is not None:
            return False
        if serving(port):
            return True
        if proc is not None and proc.poll() is not None:
            return False
        sleep(step)
        waited += step
    return False


def _read_new_log(offset: int, max_chars: int = 1200) -> str:
    """Read log output appended to ``log_path()`` since byte ``offset``."""
    lp = log_path()
    try:
        if not lp.is_file():
            return ""
        with open(lp, "rb") as f:
            if offset > 0:
                f.seek(offset)
            raw = f.read()
        text = raw.decode("utf-8", errors="replace").strip()
        if len(text) > max_chars:
            text = "...\n" + text[-max_chars:]
        return text
    except OSError:
        return ""


def _diagnose_startup_failure(stderr_text: str, port: int, exit_code: Optional[int]) -> str:
    """Produce a concise, actionable hint from llama-server's stderr."""
    low = (stderr_text or "").lower()
    hints: List[str] = []
    if "libgomp" in low or "cannot open shared object file" in low:
        hints.append(
            "Missing shared library (libgomp). Install it with "
            "`sudo apt-get install -y libgomp1` (Debian/Ubuntu) or "
            "`sudo dnf install -y libgomp` (Fedora/RHEL)."
        )
    if "couldn't bind" in low or "address already in use" in low or "failed to bind" in low:
        hints.append(
            f"Port {port} is already in use by another process — stop it or pass `--port <other>`."
        )
    if (
        "invalid ggml" in low
        or "failed to load model" in low
        or "unknown model architecture" in low
    ):
        hints.append("The GGUF file could not be loaded by this llama-server build.")
    if exit_code is not None:
        prefix = f"llama-server exited immediately (code {exit_code})"
    else:
        prefix = f"the server did not answer on :{port}"
    parts = [prefix]
    if hints:
        parts.append(" ".join(hints))
    if stderr_text:
        tail_lines = [ln.strip() for ln in stderr_text.splitlines() if ln.strip()][-6:]
        if tail_lines:
            parts.append("stderr: " + " | ".join(tail_lines))
    parts.append(f"see {log_path()}")
    return "; ".join(parts)


SMOKE_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get the current weather for a city.",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "City name"}},
            "required": ["city"],
        },
    },
}


def smoke_test(port: int, timeout: float = 600.0,
               post: Callable[..., Any] = _http_json) -> Dict[str, Any]:
    """One plain answer and one tool call. Both must succeed.

    The tool call is the real test: a model that chats but never calls a tool cannot
    drive an agent. ``tool_choice: required`` makes the server constrain the output to
    a call, so a pass proves the template, the parser and the model agree.
    """
    url = f"http://127.0.0.1:{port}/v1/chat/completions"
    out: Dict[str, Any] = {"chat": False, "tool_call": False}
    t0 = time.monotonic()
    try:
        r = post(url, {"model": SERVED_NAME, "max_tokens": 600,
                       "messages": [{"role": "user", "content": "Say hello in five words."}]},
                 timeout=timeout)
        msg = (r.get("choices") or [{}])[0].get("message") or {}
        text = (msg.get("content") or "").strip()
        out["chat"] = bool(text or msg.get("reasoning_content"))
        out["chat_text"] = text[:200]
        out["chat_seconds"] = round(time.monotonic() - t0, 1)
    except (OSError, ValueError, AttributeError) as e:
        out["error"] = f"chat: {e}"
        return out
    t1 = time.monotonic()
    try:
        r = post(url, {"model": SERVED_NAME, "max_tokens": 600, "tools": [SMOKE_TOOL],
                       "tool_choice": "required",
                       "messages": [{"role": "user",
                                     "content": "What is the weather in Paris right now?"}]},
                 timeout=timeout)
        msg = (r.get("choices") or [{}])[0].get("message") or {}
        calls = msg.get("tool_calls") or []
        fn = (calls[0].get("function") or {}) if calls else {}
        out["tool_call"] = fn.get("name") == "get_weather"
        out["tool_call_args"] = str(fn.get("arguments", ""))[:200]
        out["tool_seconds"] = round(time.monotonic() - t1, 1)
    except (OSError, ValueError, AttributeError) as e:
        out["error"] = f"tool call: {e}"
    return out


# ---------------------------------------------------------------------------
# Autostart + stop
# ---------------------------------------------------------------------------

TASK_NAME = "AitherBonsaiLocal"
UNIT_NAME = f"{local_install_name('bonsai-local')}.service"
LAUNCHD_LABEL = "com.aitherium.bonsai-local"


def pid_path() -> Path:
    return home_dir() / "bonsai-local.pid"


def _install_tag() -> str:
    """Short stable suffix when ``home_dir()`` is not the default ``~/.aither``.

    Prevents a second install for the same user (e.g. a dedicated home-lab dir)
    from overwriting or removing the primary install's autostart entry.
    """
    import hashlib as _hashlib

    try:
        cur = home_dir().resolve()
        default = (Path.home() / ".aither").resolve()
        if cur == default:
            return ""
        return "-" + _hashlib.sha256(str(cur).encode("utf-8")).hexdigest()[:8]
    except OSError:
        return ""


def _task_name() -> str:
    return f"{TASK_NAME}{_install_tag()}"


def _unit_name() -> str:
    tag = _install_tag()
    if not tag:
        return UNIT_NAME
    stem = UNIT_NAME[:-len(".service")] if UNIT_NAME.endswith(".service") else UNIT_NAME
    return f"{stem}{tag}.service"


def _launchd_label() -> str:
    return f"{LAUNCHD_LABEL}{_install_tag()}"


def _autostart_owned_by_us(entry_path: Path, binary: str = "") -> bool:
    """True if an existing systemd/launchd autostart file belongs to this install."""
    if not entry_path.is_file():
        return True
    try:
        txt = entry_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    home_str = str(home_dir())
    if home_str and home_str in txt:
        return True
    if binary and binary in txt:
        return True
    # Only treat as foreign if the file explicitly points to a different .aither/bonsai path
    if "llama-server" in txt and home_str not in txt:
        return False
    return True


def install_autostart(argv: List[str], os_family: str, dry_run: bool = False) -> Any:
    """Start at sign-in (no visible window on Windows) and start it now."""
    log_path().parent.mkdir(parents=True, exist_ok=True)
    if os_family == "windows":
        return lcs._install_windows_task(argv, dry_run, task_name=_task_name(),
                                         wrapper_dir=home_dir() / "bonsai",
                                         log_stem="bonsai-local")
    if os_family == "macos":
        return lcs._install_launchd(argv, dry_run, label=_launchd_label(), log_stem="bonsai-local")
    if lcs._systemd_available():
        return lcs._install_systemd_user(argv, dry_run, unit_name=_unit_name(),
                                         description=f"Aither local Bonsai model ({home_dir()})",
                                         log_stem="bonsai-local")
    print("  NOTE: no systemd here; starting the server now. It will not come back after "
          "a reboot -- run `adk bonsai-local` again then.")
    return True if dry_run else start_now(argv)


def start_now(argv: List[str]) -> Optional[subprocess.Popen]:
    """Start the server detached, with no window, logging to ~/.aither/logs.

    Returns the ``Popen`` handle (truthy on success, None on OSError) and writes
    ``bonsai-local.pid`` so ``stop_server`` can stop it cleanly without ``pkill``.
    """
    log_path().parent.mkdir(parents=True, exist_ok=True)
    kwargs: Dict[str, Any] = {"stdin": subprocess.DEVNULL, "cwd": str(Path(argv[0]).parent)}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000  # detached, no window
    else:
        kwargs["start_new_session"] = True
    try:
        with open(log_path(), "ab") as log:
            proc = subprocess.Popen(argv, stdout=log, stderr=log, **kwargs)  # noqa: S603
        try:
            pid_path().parent.mkdir(parents=True, exist_ok=True)
            pid_path().write_text(f"{proc.pid}\n", encoding="utf-8")
        except OSError as exc:
            logger.debug("could not write bonsai pidfile: %s", exc)
        return proc
    except OSError as e:
        print(f"  ERROR: could not start {argv[0]}: {e}", file=sys.stderr)
        return None


def remove_autostart(os_family: str, *, binary: str = "") -> None:
    if os_family == "windows":
        tname = _task_name()
        for verb in ("/end", "/delete"):
            extra = ["/f"] if verb == "/delete" else []
            subprocess.run(["schtasks", verb, "/tn", tname, *extra], capture_output=True,
                           check=False, creationflags=0x08000000)
    elif os_family == "macos":
        plist = Path.home() / "Library" / "LaunchAgents" / f"{_launchd_label()}.plist"
        if plist.exists() and _autostart_owned_by_us(plist, binary=binary):
            subprocess.run(["launchctl", "unload", str(plist)], capture_output=True, check=False)
            plist.unlink(missing_ok=True)
    elif shutil.which("systemctl"):
        uname = _unit_name()
        unit_file = Path.home() / ".config" / "systemd" / "user" / uname
        if not unit_file.exists() or _autostart_owned_by_us(unit_file, binary=binary):
            subprocess.run(["systemctl", "--user", "disable", "--now", uname],
                           capture_output=True, check=False)
            unit_file.unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # On Linux, an unreaped zombie still succeeds os.kill(pid, 0); treat State: Z as exited.
    status_f = Path(f"/proc/{pid}/status")
    try:
        if status_f.is_file():
            for line in status_f.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("State:"):
                    return not line.split(":", 1)[1].strip().startswith("Z")
    except OSError as exc:
        logger.debug("could not read /proc/%s/status: %s", pid, exc)
    return True


def _read_pidfile() -> Optional[int]:
    try:
        raw = pid_path().read_text(encoding="utf-8").strip().split()[0]
        pid = int(raw)
        return pid if pid > 0 else None
    except (OSError, ValueError, IndexError):
        return None


def _find_bonsai_pids(
    binary: str, pid_hint: Optional[int] = None, proc_root: str = "/proc"
) -> List[int]:
    """Pure-Python discovery of running PIDs for OUR ``binary`` (PID file + /proc scan)."""
    me = os.getpid()
    found: set[int] = set()
    bin_norm = os.path.realpath(binary) if binary and os.path.exists(binary) else (binary or "")

    for cand in (pid_hint, _read_pidfile()):
        if isinstance(cand, int) and cand > 0 and cand != me and _pid_alive(cand):
            # If /proc exists, verify the PID is not a recycled unrelated process
            cmd_f = Path(proc_root) / str(cand) / "cmdline"
            if cmd_f.is_file():
                try:
                    raw = (
                        cmd_f.read_bytes()
                        .replace(b"\x00", b" ")
                        .decode("utf-8", errors="replace")
                    )
                    if (
                        (not binary)
                        or (binary in raw)
                        or (bin_norm and bin_norm in raw)
                        or ("llama-server" in raw)
                    ):
                        found.add(cand)
                except OSError:
                    found.add(cand)
            else:
                found.add(cand)

    if binary and os.path.isdir(proc_root):
        try:
            for name in os.listdir(proc_root):
                if not name.isdigit():
                    continue
                p = int(name)
                if p == me or p in found:
                    continue
                pdir = Path(proc_root) / name
                try:
                    cmdline = (
                        (pdir / "cmdline")
                        .read_bytes()
                        .replace(b"\x00", b" ")
                        .decode("utf-8", errors="replace")
                    )
                except OSError:
                    cmdline = ""
                exe = ""
                try:
                    exe = os.readlink(pdir / "exe")
                except OSError as exc:
                    logger.debug("could not readlink /proc/%s/exe: %s", name, exc)
                if (binary in cmdline) or (bin_norm and (bin_norm in cmdline or exe == bin_norm)):
                    found.add(p)
        except OSError as exc:
            logger.debug("could not list %s: %s", proc_root, exc)
    return sorted(found)


def stop_server(binary: str, os_family: str, *, pid: Optional[int] = None,
                timeout_s: float = 8.0) -> bool:
    """Stop only processes running OUR binary -- pure-Python PID + /proc + SIGTERM->SIGKILL.

    Never relies solely on ``pkill`` (which is absent on minimal Linux images).
    Returns True iff all targeted processes actually exited (or none were running).
    """
    if not binary and pid is None and _read_pidfile() is None:
        return True
    if os_family == "windows":
        script = ("Get-CimInstance Win32_Process -Filter \"Name='llama-server.exe'\" | "
                  "Where-Object { $_.ExecutablePath -eq $env:AW_BONSAI_BIN } | "
                  "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                       capture_output=True, check=False, creationflags=0x08000000,
                       env={**os.environ, "AW_BONSAI_BIN": binary})
        pid_path().unlink(missing_ok=True)
        return True

    import signal as _signal

    pids = _find_bonsai_pids(binary, pid_hint=pid)
    if not pids and os_family == "macos" and binary and shutil.which("pgrep"):
        r = subprocess.run(
            ["pgrep", "-f", binary],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        for ln in (r.stdout or "").splitlines():
            if ln.strip().isdigit():
                p = int(ln.strip())
                if p != os.getpid():
                    pids.append(p)

    for p in pids:
        try:
            os.kill(p, _signal.SIGTERM)
        except ProcessLookupError as exc:
            logger.debug("bonsai pid %s already exited before SIGTERM: %s", p, exc)
        except PermissionError as exc:
            logger.debug("no permission to SIGTERM bonsai pid %s: %s", p, exc)

    deadline = time.monotonic() + max(0.5, float(timeout_s))
    while time.monotonic() < deadline:
        alive = [p for p in pids if _pid_alive(p)]
        if not alive:
            pid_path().unlink(missing_ok=True)
            return True
        time.sleep(0.15)

    # Escalate to SIGKILL for any stubborn survivor
    alive = [p for p in pids if _pid_alive(p)]
    for p in alive:
        try:
            os.kill(p, _signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError) as exc:
            logger.debug("could not SIGKILL bonsai pid %s: %s", p, exc)
    kill_deadline = time.monotonic() + 2.0
    while time.monotonic() < kill_deadline:
        alive = [p for p in pids if _pid_alive(p)]
        if not alive:
            pid_path().unlink(missing_ok=True)
            return True
        time.sleep(0.1)

    still_alive = [p for p in pids if _pid_alive(p)]
    if not still_alive:
        pid_path().unlink(missing_ok=True)
    return not still_alive


# ---------------------------------------------------------------------------
# State + status
# ---------------------------------------------------------------------------

def read_state() -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_state(state: Dict[str, Any]) -> None:
    state_path().parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path().with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(tmp, state_path())


def status_report(accel: Optional[lcs.AccelInfo] = None,
                  is_serving: Callable[[int], bool] = serving) -> Dict[str, Any]:
    """Everything the Desk's Local AI screen shows, in one JSON object."""
    accel = accel or lcs.detect_accel()
    plans = plan_sizes(accel)
    rec = recommend(accel, plans)
    state = read_state()
    port = int((state or {}).get("port") or DEFAULT_PORT)
    downloaded = {p.id: weights_present(BONSAI_SIZES[p.id].weights[p.quant]) for p in plans}
    return {
        "installed": state is not None,
        "running": bool(state) and is_serving(port),
        "model": (state or {}).get("model"),
        "quant": (state or {}).get("quant"),
        "placement": (state or {}).get("placement"),
        "port": port,
        "endpoint": f"http://127.0.0.1:{port}/v1",
        "served_name": SERVED_NAME,
        "recommended": rec.id if rec else None,
        "hardware": {"kind": accel.kind, "gpu": accel.name, "vram_gb": round(accel.vram_gb, 1),
                     "ram_gb": round(accel.ram_gb, 1), "os": accel.os_family,
                     "arch": accel.arch},
        "sizes": [{**p.as_dict(), "downloaded": downloaded[p.id]} for p in plans],
        "release": PRISM_RELEASE,
    }


# ---------------------------------------------------------------------------
# The flows
# ---------------------------------------------------------------------------

@dataclass
class InstallOutcome:
    ok: bool
    model: str = ""
    port: int = DEFAULT_PORT
    error: str = ""
    smoke: Optional[Dict[str, Any]] = None


def install(model: str = "", auto: bool = False, port: int = DEFAULT_PORT,
            backend: str = "", quant: str = "", autostart: bool = True,
            smoke: bool = True, dry_run: bool = False,
            accel: Optional[lcs.AccelInfo] = None) -> InstallOutcome:
    """Install (or switch to) one size and prove it serves. See the module docstring."""
    accel = accel or lcs.detect_accel()
    print(f"  Hardware: {accel.os_family}/{accel.arch}, {accel.kind} ({accel.name}), "
          f"GPU memory {accel.vram_gb:.1f} GB, RAM {accel.ram_gb:.1f} GB")
    plans = {p.id: p for p in plan_sizes(accel)}
    if auto or not model:
        rec = recommend(accel, list(plans.values()))
        if rec is None:
            return InstallOutcome(False, error="no Bonsai size fits this computer's memory")
        model = rec.id
        print(f"  Picked: {rec.label} -- the best that fits ({rec.reason})")
    if model not in BONSAI_SIZES:
        return InstallOutcome(False, error=f"unknown size {model!r}; choose one of "
                                           + ", ".join(SIZE_ORDER))
    size = BONSAI_SIZES[model]
    plan = plans[model]
    try:
        plan = override_placement(plan, size, accel, backend=backend, quant=quant)
    except ValueError as e:
        return InstallOutcome(False, model=model, error=str(e))
    if not plan.fits:
        return InstallOutcome(False, model=model,
                              error=f"{size.label} does not fit: {plan.reason}. Pick a "
                                    "smaller size, or force it with --backend cpu")
    print(f"  Size: {size.label} {plan.quant} on the {plan.placement.upper()} "
          f"({plan.disk_bytes / 1e9:.2f} GB download)")

    binary = install_server(accel, plan.build, dry_run=dry_run)
    if binary is None:
        return InstallOutcome(False, model=model, error="could not install the model server")
    weights = install_weights(size.weights[plan.quant], dry_run=dry_run)
    if weights is None:
        return InstallOutcome(False, model=model, error="could not download the model")

    argv = server_argv(binary, weights, port, plan)
    if dry_run:
        print("  [DRY] Would serve: " + " ".join(argv))
        return InstallOutcome(True, model=model, port=port)

    # Switching sizes: the old server holds the port until it is stopped.
    previous = read_state()
    if previous:
        prev_bin = str(previous.get("binary") or "")
        remove_autostart(accel.os_family, binary=prev_bin)
        stop_server(prev_bin, accel.os_family, pid=previous.get("pid"))
        time.sleep(1)
    elif serving(port):
        return InstallOutcome(False, model=model,
                              error=f"another bonsai-local server already answers :{port}")

    log_offset = log_path().stat().st_size if log_path().is_file() else 0
    if autostart:
        started = install_autostart(argv, accel.os_family)
    else:
        started = start_now(argv)
    if not started:
        return InstallOutcome(False, model=model, error="could not start the model server")
    proc_handle = started if isinstance(started, subprocess.Popen) else None
    proc_pid = proc_handle.pid if proc_handle is not None else _read_pidfile()
    write_state({"model": model, "quant": plan.quant, "placement": plan.placement,
                 "build": plan.build, "port": port, "binary": str(binary),
                 "weights": str(weights), "argv": argv, "cwd": str(binary.parent),
                 "pid": proc_pid, "home": str(home_dir()),
                 "release": PRISM_RELEASE, "autostart": autostart,
                 "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S")})

    print(f"  Waiting for {size.label} to load ...")
    if not wait_until_serving(port, proc=proc_handle):
        exit_code = proc_handle.poll() if proc_handle is not None else None
        stderr_tail = _read_new_log(log_offset)
        err_msg = _diagnose_startup_failure(stderr_tail, port, exit_code)
        return InstallOutcome(False, model=model, port=port, error=err_msg)
    if not smoke:
        return InstallOutcome(True, model=model, port=port)
    print("  Checking it answers and calls a tool ...")
    result = smoke_test(port)
    ok = bool(result.get("chat") and result.get("tool_call"))
    if ok:
        print(f"  Smoke test passed: chat {result.get('chat_seconds')} s, "
              f"tool call {result.get('tool_seconds')} s")
    return InstallOutcome(ok, model=model, port=port, smoke=result,
                          error="" if ok else f"smoke test failed: {result}")


def stop() -> bool:
    """Stop the server (autostart stays, so it comes back at the next sign-in).

    Verifies that the server process actually exited before returning True.
    """
    state = read_state()
    if not state:
        return False
    accel_os = "windows" if sys.platform == "win32" else (
        "macos" if sys.platform == "darwin" else "linux")
    if accel_os == "windows":
        subprocess.run(["schtasks", "/end", "/tn", _task_name()], capture_output=True,
                       check=False, creationflags=0x08000000)
    exited = stop_server(
        str(state.get("binary") or ""),
        accel_os,
        pid=state.get("pid") if isinstance(state.get("pid"), int) else None,
    )
    port = int(state.get("port") or DEFAULT_PORT)
    if not exited or serving(port):
        return False
    return True


def remove(purge: bool = False) -> bool:
    """Stop it, remove autostart, forget it; ``purge`` also deletes weights and server."""
    state = read_state()
    os_family = "windows" if sys.platform == "win32" else (
        "macos" if sys.platform == "darwin" else "linux")
    bin_path = str((state or {}).get("binary") or "")
    remove_autostart(os_family, binary=bin_path)
    if state:
        stop_server(bin_path, os_family,
                    pid=state.get("pid") if isinstance(state.get("pid"), int) else None)
    state_path().unlink(missing_ok=True)
    if purge:
        time.sleep(1)  # Windows holds the exe and the mapped GGUF until the process is gone
        for size in BONSAI_SIZES.values():
            for w in size.weights.values():
                (models_dir() / w.file).unlink(missing_ok=True)
                (models_dir() / (w.file + ".part")).unlink(missing_ok=True)
        shutil.rmtree(home_dir() / "bonsai", ignore_errors=True)
    return state is not None
