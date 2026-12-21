"""``adk pool`` — Pool spare phones and PCs into one local AI inference endpoint.

One-command phone-to-PC RAM pooling over Tailscale, WireGuard, or LAN:

    adk pool worker [--port 50052] [--bind auto|<ip>] [--standalone] [--dry-run]
    adk pool hub --peers 100.64.0.10:50052,100.64.0.11:50052 [--model auto] [--dry-run]
    adk pool status [--port 8080] [--peers ...] [--json]
    adk pool plan --phones 4,4,3 --pc-ram 8 [--json]

Design laws:
  - Stdlib-only so it runs on Termux, Android Linux Terminal, Linux, macOS, and Windows.
  - Zero compilation by default: uses prebuilt ``llama-cpp`` (Termux) or GitHub release
    prebuilt ``llama-<tag>-bin-*`` archives with a pinned fallback tag.
  - Fail closed on unreachable RPC peers: never silently fall back to local-only when
    ``--peers`` were requested.
  - Bind ``llama-server`` to ``127.0.0.1`` by default; bind ``rpc-server`` to the
    detected Tailscale/WireGuard/LAN IP (never blindly public WAN).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

WEIGHTS_BASE = "https://weights.aitherium.com"
POOL_PAGE_URL = "https://aitherium.com/pool"
LLAMA_TAG_FALLBACK = "b10545"
GGUF_MAGIC = b"GGUF"

DEFAULT_RPC_PORT = 50052
DEFAULT_HUB_PORT = 8080
DEFAULT_CTX = 131072
DEFAULT_KV_QUANT = "tq2"


@dataclass(frozen=True)
class PoolModelSpec:
    id: str
    label: str
    filename: str
    url: str
    size_mb: int
    min_ram_gb: float
    runtime: str  # "llamacpp-rpc" | "awzeal-core"
    modalities: Tuple[str, ...]
    size_bytes: int = 0
    sha256: str = ""
    notes: str = ""


MODEL_CATALOG: Dict[str, PoolModelSpec] = {
    "bonsai-1.7b": PoolModelSpec(
        id="bonsai-1.7b",
        label="Bonsai 1.7B Q1_0 (Ultra-light Phone)",
        filename="Bonsai-1.7B-Q1_0.gguf",
        url=f"{WEIGHTS_BASE}/Bonsai-1.7B-Q1_0.gguf",
        size_mb=237,
        min_ram_gb=2.0,
        runtime="llamacpp-rpc",
        modalities=("text",),
        size_bytes=248302272,
        sha256="3d7c6c90dd98717a203adb22d5eacd2581850e40aa5327e144b97766cae5f7e3",
        notes="Mainline llama.cpp Q1_0 — instant start on 3 GB phones and CPU RPC pools.",
    ),
    "bonsai-4b": PoolModelSpec(
        id="bonsai-4b",
        label="Bonsai 4B Q1_0 (Phone + Small Pool)",
        filename="Bonsai-4B-Q1_0.gguf",
        url=f"{WEIGHTS_BASE}/Bonsai-4B-Q1_0.gguf",
        size_mb=546,
        min_ram_gb=3.5,
        runtime="llamacpp-rpc",
        modalities=("text",),
        size_bytes=572270624,
        notes="Mainline llama.cpp Q1_0 — fits a single 4 GB phone or pooled cluster.",
    ),
    "bonsai-8b": PoolModelSpec(
        id="bonsai-8b",
        label="Bonsai 8B Q1_0 (Multi-Phone Pool)",
        filename="Bonsai-8B-Q1_0.gguf",
        url="https://huggingface.co/prism-ml/Bonsai-8B-gguf/resolve/main/Bonsai-8B.gguf",
        size_mb=1150,
        min_ram_gb=6.0,
        runtime="llamacpp-rpc",
        modalities=("text",),
        notes="Strong 8B ternary model split cleanly across 2+ spare phones + PC.",
    ),
    "qwen3-30b-a3b-q2k": PoolModelSpec(
        id="qwen3-30b-a3b-q2k",
        label="Qwen3-30B-A3B MoE Q2_K (3B Active, Pooled RAM)",
        filename="Qwen3-30B-A3B-Q2_K.gguf",
        url="https://huggingface.co/unsloth/Qwen3-30B-A3B-GGUF/resolve/main/Qwen3-30B-A3B-Q2_K.gguf",
        size_mb=11300,
        min_ram_gb=14.0,
        runtime="llamacpp-rpc",
        modalities=("text", "tools"),
        notes="30B sparse MoE (only 3B active per token) — ideal when pooling 14+ GB RAM across phones + PC.",
    ),
    "aitherbits-4b-v2": PoolModelSpec(
        id="aitherbits-4b-v2",
        label="AitherBits-4B v2 PTQ1_0 (Universal Edge / Browser)",
        filename="AitherBits-4B-v2-Qwen35-PTQ1_0.gguf",
        url="https://huggingface.co/Aitherium/AitherBits-4B-v2-PTQ1_0/resolve/main/AitherBits-4B-v2-Qwen35-PTQ1_0.gguf",
        size_mb=2452,
        min_ram_gb=4.0,
        runtime="awzeal-core",
        modalities=("text", "vision"),
        size_bytes=2571373856,
        notes="Zero-PLE Aitherium 4B ternary QAT; runs on awzeal-core (CPU/Vulkan/WebGPU/31 KB WASM).",
    ),
    "aitherbits-4b-v3-omni": PoolModelSpec(
        id="aitherbits-4b-v3-omni",
        label="AitherBits-4B v3 Hadamard Omni (1.91 GiB Native Voice + Vision)",
        filename="AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf",
        url="https://huggingface.co/Aitherium/AitherBits-4B-v3-Omni/resolve/main/AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf",
        size_mb=1956,
        min_ram_gb=4.0,
        runtime="awzeal-core",
        modalities=("text", "vision", "audio"),
        size_bytes=1502550848,
        sha256="475215361d12bd5661977426f3c5d2839916cee3aab791e8cc64036e645d3125",
        notes="1.40 GiB Hadamard base + 26 MiB WhisperBase AudioProj + 58 MiB AudioVision LoRA + vision mmproj.",
    ),
    "aithercore-3b-mixed": PoolModelSpec(
        id="aithercore-3b-mixed",
        label="AitherCore-3B Hadamard Mixed (1.77 GiB, 262K YaRN + tq2 KV)",
        filename="AitherCore-3B-Hadamard-Mixed.gguf",
        url="https://huggingface.co/Aitherium/AitherCore-3B-Hadamard-PTQ2_A32/resolve/main/AitherCore-3B-Hadamard-Mixed.gguf",
        size_mb=1810,
        min_ram_gb=3.0,
        runtime="awzeal-core",
        modalities=("text", "tools"),
        size_bytes=1897942592,
        sha256="df367e4b25dd40097839ec0be6e8077c6d4a2c165440201fafe8c62aef3c9a71",
        notes="Q8_0-Attn + H_128 PTQ2_A32 (~103 tok/s b=1) with 131K+ context via aitherkvcache --kv-quant tq2.",
    ),
    "aithercore-8b-mixed": PoolModelSpec(
        id="aithercore-8b-mixed",
        label="AitherCore-8B Hadamard Mixed (3.98 GiB, 262K YaRN + tq2 KV)",
        filename="AitherCore-8B-Hadamard-Mixed.gguf",
        url="https://huggingface.co/Aitherium/AitherCore-8B-Hadamard-PTQ2_A32/resolve/main/AitherCore-8B-Hadamard-Mixed.gguf",
        size_mb=4079,
        min_ram_gb=6.0,
        runtime="awzeal-core",
        modalities=("text", "tools"),
        size_bytes=4276727616,
        sha256="6185f9e1a0775dcd8f537785f86a84616aad15f754429d560e81cdbf132f175c",
        notes="Q8_0-Attn + H_128 PTQ2_A32 dense 8B with 131K+ context via aitherkvcache --kv-quant tq2.",
    ),
    "aithercore-14b-mixed": PoolModelSpec(
        id="aithercore-14b-mixed",
        label="AitherCore-14B Hadamard Mixed (6.04 GiB, 262K YaRN + tq2 KV)",
        filename="AitherCore-14B-Hadamard-Mixed.gguf",
        url="https://huggingface.co/Aitherium/AitherCore-14B-Hadamard-PTQ2_A32/resolve/main/AitherCore-14B-Hadamard-Mixed.gguf",
        size_mb=6184,
        min_ram_gb=9.0,
        runtime="awzeal-core",
        modalities=("text", "tools"),
        size_bytes=6484511712,
        sha256="4c8774d3fad7a75957283eec70d3f52ceed1a304aedc445adf854ebe7ecb34b6",
        notes="Flagship dense 14B Hadamard-Mixed with 131K+ context via aitherkvcache --kv-quant tq2.",
    ),
    "aitherzeal-35b-v2": PoolModelSpec(
        id="aitherzeal-35b-v2",
        label="AitherZeal-35B v2 MoTE Orchestrator (21.9 GiB / 8.8 GiB PLE + 1M tq2 KV)",
        filename="AitherZeal-35B-v2-PTQ1_0-MoTE.gguf",
        url="https://huggingface.co/Aitherium/AitherZeal-35B-Orchestrator-v2-PTQ1_0-MoTE/resolve/main/AitherZeal-35B-v2-PTQ1_0-MoTE.gguf",
        size_mb=22460,
        min_ram_gb=15.0,
        runtime="awzeal-core",
        modalities=("text", "tools", "vision"),
        size_bytes=23550832512,
        sha256="100ba4d5f1bcc919d419416a03ae137d26d902785e11f52207d28cbfbf97c637",
        notes="AitherZeal-35B Orchestrator-v2 MoTE with aitherkvcache --kv-quant tq2.",
    ),
    "aitherzeal-35b-v2.1": PoolModelSpec(
        id="aitherzeal-35b-v2.1",
        label="AitherZeal-35B v2.1 256E MoTE (21.9 GiB / 8.8 GiB PLE + 1M tq2 KV)",
        filename="AitherZeal-35B-v2.1-PTQ1_0-MoTE.gguf",
        url="https://huggingface.co/Aitherium/AitherZeal-35B-v2.1-PTQ1_0-MoTE/resolve/main/AitherZeal-35B-v2.1-PTQ1_0-MoTE.gguf",
        size_mb=22460,
        min_ram_gb=15.0,
        runtime="awzeal-core",
        modalities=("text", "tools", "vision"),
        size_bytes=23550832512,
        sha256="803c874467dad2fce052e506d6e9902158dabe9e75a5de6ba4dd8c20cf112d1d",
        notes="AitherZeal-35B v2.1 256E MoTE with aitherkvcache --kv-quant tq2.",
    ),
}


def _pool_home() -> Path:
    return Path(os.environ.get("AITHER_HOME", str(Path.home() / ".aither"))).expanduser()


def _pool_state_path() -> Path:
    return _pool_home() / "pool.json"


def _save_pool_state(payload: Dict[str, Any]) -> None:
    p = _pool_state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _load_pool_state() -> Dict[str, Any]:
    p = _pool_state_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def detect_ram_gb() -> float:
    """Return total system RAM in GiB using stdlib only."""
    try:
        if sys.platform.startswith("linux") and Path("/proc/meminfo").exists():
            for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    return round(kb / (1024 * 1024), 2)
        if sys.platform == "darwin":
            out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=3).strip()
            return round(int(out) / (1024**3), 2)
        if os.name == "nt":
            import ctypes

            class _MemStat(ctypes.Structure):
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

            stat = _MemStat()
            stat.dwLength = ctypes.sizeof(_MemStat)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
            return round(stat.ullTotalPhys / (1024**3), 2)
    except Exception:
        pass
    return 4.0


def detect_tailscale_ip() -> Optional[str]:
    ts = shutil.which("tailscale")
    if not ts:
        return None
    try:
        out = subprocess.check_output([ts, "ip", "-4"], text=True, stderr=subprocess.DEVNULL, timeout=3)
        for line in out.splitlines():
            ip = line.strip()
            if ip.startswith("100."):
                return ip
    except Exception:
        return None
    return None


def detect_lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("1.1.1.1", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def detect_hardware() -> Dict[str, Any]:
    ts_ip = detect_tailscale_ip()
    lan_ip = detect_lan_ip()
    is_termux = bool(os.environ.get("TERMUX_VERSION") or Path("/data/data/com.termux/files/usr").exists())
    return {
        "os": platform.system().lower(),
        "arch": platform.machine().lower(),
        "cpus": os.cpu_count() or 2,
        "ram_gb": detect_ram_gb(),
        "is_termux": is_termux,
        "tailscale_ip": ts_ip,
        "lan_ip": lan_ip,
        "recommended_bind_ip": ts_ip or lan_ip,
    }


def parse_peers(raw: str) -> List[Tuple[str, int]]:
    peers: List[Tuple[str, int]] = []
    for item in (raw or "").split(","):
        s = item.strip()
        if not s:
            continue
        if ":" in s:
            host, port_s = s.rsplit(":", 1)
            try:
                port = int(port_s)
            except ValueError as exc:
                raise ValueError(f"Invalid peer port in {s!r}") from exc
        else:
            host, port = s, DEFAULT_RPC_PORT
        host = host.strip()
        if not host or not (1 <= port <= 65535):
            raise ValueError(f"Invalid RPC peer address: {s!r}")
        peers.append((host, port))
    return peers


def probe_tcp(host: str, port: int, timeout_s: float = 2.0) -> Tuple[bool, float, str]:
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True, round((time.monotonic() - t0) * 1000.0, 1), "ok"
    except OSError as exc:
        return False, round((time.monotonic() - t0) * 1000.0, 1), str(exc)


def recommend_model(total_ram_gb: float, prefer_rpc: bool = True) -> PoolModelSpec:
    if prefer_rpc:
        if total_ram_gb >= 15.0:
            return MODEL_CATALOG["aitherzeal-35b-v2"]
        if total_ram_gb >= 10.0:
            return MODEL_CATALOG["aithercore-14b-mixed"]
        if total_ram_gb >= 6.5:
            return MODEL_CATALOG["aithercore-8b-mixed"]
        if total_ram_gb >= 3.5:
            return MODEL_CATALOG["aithercore-3b-mixed"]
        if total_ram_gb >= 2.5:
            return MODEL_CATALOG["aitherbits-4b-v3-omni"]
        return MODEL_CATALOG["bonsai-1.7b"]
    if total_ram_gb >= 10.0:
        return MODEL_CATALOG["aithercore-14b-mixed"]
    if total_ram_gb >= 6.5:
        return MODEL_CATALOG["aithercore-8b-mixed"]
    if total_ram_gb >= 3.5:
        return MODEL_CATALOG["aitherbits-4b-v3-omni"]
    if total_ram_gb >= 2.8:
        return MODEL_CATALOG["aithercore-3b-mixed"]
    return MODEL_CATALOG["bonsai-1.7b"]


def build_join_url(ip: str, port: int, ram_gb: float) -> str:
    q = urllib.parse.urlencode({"peer": f"{ip}:{port}", "ram": f"{ram_gb:.1f}"})
    return f"{POOL_PAGE_URL}?{q}"


def find_llama_binary(name: str) -> Optional[Path]:
    """Locate rpc-server or llama-server without compiling."""
    candidates: List[Path] = []
    bin_dir = _pool_home() / "bin"
    ext = ".exe" if os.name == "nt" else ""
    candidates.append(bin_dir / f"{name}{ext}")
    candidates.append(Path.home() / ".aitherium" / "bonsai" / "bin" / f"{name}{ext}")
    found_path = shutil.which(name)
    if found_path:
        candidates.append(Path(found_path))
    for c in candidates:
        if c.exists() and os.access(c, os.X_OK):
            return c
    return None


def _release_asset_pattern(sys_name: str, arch: str) -> Optional[str]:
    sys_l = sys_name.lower()
    arch_l = arch.lower()
    if sys_l == "linux":
        if arch_l in ("aarch64", "arm64"):
            return "bin-ubuntu-arm64.tar.gz"
        if arch_l in ("x86_64", "amd64"):
            return "bin-ubuntu-x64.tar.gz"
    elif sys_l == "darwin":
        if arch_l in ("arm64", "aarch64"):
            return "bin-macos-arm64.tar.gz"
        return "bin-macos-x64.tar.gz"
    elif sys_l == "windows":
        return "bin-win-cpu-x64.zip"
    return None


def ensure_llama_binaries(need_rpc: bool = True, dry_run: bool = False) -> Tuple[Optional[Path], Optional[Path]]:
    """Ensure prebuilt llama-server (and rpc-server when requested) exist locally."""
    server = find_llama_binary("llama-server")
    rpc = find_llama_binary("rpc-server")
    if server and (not need_rpc or rpc):
        return server, rpc

    hw = detect_hardware()
    if hw["is_termux"] and shutil.which("pkg"):
        if dry_run:
            return Path("/data/data/com.termux/files/usr/bin/llama-server"), Path(
                "/data/data/com.termux/files/usr/bin/rpc-server"
            )
        subprocess.run(["pkg", "install", "-y", "llama-cpp"], check=False)
        server = find_llama_binary("llama-server")
        rpc = find_llama_binary("rpc-server")
        if server and (not need_rpc or rpc):
            return server, rpc

    pattern = _release_asset_pattern(hw["os"], hw["arch"])
    if not pattern:
        return server, rpc

    tag = LLAMA_TAG_FALLBACK
    url = f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/llama-{tag}-{pattern}"
    bin_dir = _pool_home() / "bin"
    if dry_run:
        return bin_dir / "llama-server", bin_dir / "rpc-server"

    bin_dir.mkdir(parents=True, exist_ok=True)
    archive_path = bin_dir / f"llama-{tag}-{pattern}"
    print(f"[adk pool] Downloading prebuilt llama.cpp ({tag}, {pattern})...")
    urllib.request.urlretrieve(url, archive_path)
    if pattern.endswith(".tar.gz"):
        with tarfile.open(archive_path, "r:gz") as tf:
            for member in tf.getmembers():
                base = Path(member.name).name
                if base in ("llama-server", "rpc-server", "llama-cli") or base.endswith((".so", ".dylib")):
                    if member.isfile():
                        out = bin_dir / base
                        with tf.extractfile(member) as src:
                            if src is not None:
                                out.write_bytes(src.read())
                        if not base.endswith((".so", ".dylib")):
                            out.chmod(0o755)
    elif pattern.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            for name in zf.namelist():
                base = Path(name).name
                if base in ("llama-server.exe", "rpc-server.exe", "llama-cli.exe") or base.endswith(".dll"):
                    out = bin_dir / base
                    out.write_bytes(zf.read(name))
    archive_path.unlink(missing_ok=True)
    return find_llama_binary("llama-server"), find_llama_binary("rpc-server")


def ensure_model_file(spec: PoolModelSpec, dry_run: bool = False) -> Path:
    search_dirs = [
        Path.home() / ".local" / "share" / "awnix" / "models",
        Path.home() / ".aither" / "models",
        Path("/models"),
        _pool_home() / "models",
    ]
    for sdir in search_dirs:
        cand = sdir / spec.filename
        if cand.exists() and cand.stat().st_size > 1024:
            with cand.open("rb") as fh:
                if fh.read(4) == GGUF_MAGIC:
                    return cand
    model_dir = _pool_home() / "models"
    dest = model_dir / spec.filename
    if dry_run:
        return dest
    model_dir.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    print(f"[adk pool] Downloading {spec.label} ({spec.size_mb} MB) from {spec.url} ...")
    req = urllib.request.Request(spec.url, headers={"User-Agent": "adk-pool/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp, tmp.open("wb") as out:
        shutil.copyfileobj(resp, out, length=1024 * 1024)
    with tmp.open("rb") as fh:
        if fh.read(4) != GGUF_MAGIC:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"Downloaded file {spec.filename} is not a valid GGUF binary")
    tmp.replace(dest)
    return dest


def cmd_pool_plan(args: argparse.Namespace) -> int:
    phones = [float(x.strip()) for x in (args.phones or "").split(",") if x.strip()]
    pc_ram = float(args.pc_ram)
    usable_phone_ram = round(sum(max(0.0, p - 1.2) for p in phones), 1)
    usable_pc_ram = round(max(0.0, pc_ram - 2.0), 1)
    total_usable = round(usable_phone_ram + usable_pc_ram, 1)
    rec_rpc = recommend_model(total_usable, prefer_rpc=True)
    rec_omni = MODEL_CATALOG["aitherbits-4b-v3-omni"]
    plan = {
        "ok": True,
        "phones_gb": phones,
        "pc_ram_gb": pc_ram,
        "usable_pooled_ram_gb": total_usable,
        "recommended_pooled_model": asdict(rec_rpc),
        "native_voice_vision_phone_model": asdict(rec_omni),
        "worker_command": "curl -fsSL https://aitherium.com/pool.sh | bash -s -- --worker",
        "hub_command_unix": f'curl -fsSL https://aitherium.com/pool.sh | bash -s -- --hub --peers "<PHONE_IP>:50052" --model {rec_rpc.id}',
        "hub_command_windows": f'$env:AITHER_POOL_PEERS="<PHONE_IP>:50052"; $env:AITHER_POOL_MODEL="{rec_rpc.id}"; irm https://aitherium.com/pool.ps1 | iex',
        "pool_url": POOL_PAGE_URL,
    }
    if args.json:
        print(json.dumps(plan, indent=2))
    else:
        print(f"Usable pooled RAM: {total_usable:.1f} GB ({len(phones)} phone(s) + {pc_ram:.1f} GB PC)")
        print(f"Recommended pooled model: {rec_rpc.label} ({rec_rpc.size_mb} MB)")
        print(f"Worker (each Android phone): {plan['worker_command']}")
        print(f"Hub (Linux/macOS PC):        {plan['hub_command_unix']}")
        print(f"Hub (Windows PowerShell):    {plan['hub_command_windows']}")
    return 0


def cmd_pool_worker(args: argparse.Namespace) -> int:
    hw = detect_hardware()
    bind_ip = hw["recommended_bind_ip"] if args.bind == "auto" else args.bind
    port = int(args.port)
    join_url = build_join_url(bind_ip, port, hw["ram_gb"])

    _, rpc_bin = ensure_llama_binaries(need_rpc=True, dry_run=args.dry_run)
    if not rpc_bin:
        print(
            "[adk pool] ERROR: prebuilt rpc-server not found for this arch.\n"
            "Install llama-cpp (`pkg install llama-cpp` on Termux) or build llama.cpp with -DGGML_RPC=ON.",
            file=sys.stderr,
        )
        return 1

    cmd = [str(rpc_bin), "-H", bind_ip, "-p", str(port)]
    if args.dry_run:
        print(json.dumps({
            "ok": True,
            "dry_run": True,
            "role": "worker",
            "bind": f"{bind_ip}:{port}",
            "ram_gb": hw["ram_gb"],
            "tailscale_ip": hw["tailscale_ip"],
            "join_url": join_url,
            "command": cmd,
        }, indent=2))
        return 0

    if hw["is_termux"] and shutil.which("termux-wake-lock"):
        subprocess.run(["termux-wake-lock"], check=False)

    print(f"[adk pool] Starting RPC worker on {bind_ip}:{port} ({hw['ram_gb']} GB RAM)")
    print(f"[adk pool] Add this phone to your PC hub:")
    print(f"           Peer address: {bind_ip}:{port}")
    print(f"           One-click PC link: {join_url}")
    if not hw["tailscale_ip"]:
        print("[adk pool] Tip: install Tailscale on both phone and PC to pool across any network/VPN.")

    _save_pool_state({
        "role": "worker",
        "bind": f"{bind_ip}:{port}",
        "ram_gb": hw["ram_gb"],
        "join_url": join_url,
        "updated_at": time.time(),
    })
    proc = subprocess.Popen(cmd)
    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        return 0


def cmd_pool_hub(args: argparse.Namespace) -> int:
    hw = detect_hardware()
    try:
        peers = parse_peers(args.peers or "")
    except ValueError as exc:
        print(f"[adk pool] ERROR: {exc}", file=sys.stderr)
        return 2

    if not peers and not args.local_only:
        print(
            "[adk pool] ERROR: pass --peers <ip:50052,...> (or --local-only for single-machine run).",
            file=sys.stderr,
        )
        return 2

    peer_results = []
    for host, port in peers:
        ok, ms, err = probe_tcp(host, port)
        peer_results.append({"peer": f"{host}:{port}", "ok": ok, "latency_ms": ms, "error": err})
    unreachable = [p for p in peer_results if not p["ok"]]
    if unreachable and not args.dry_run:
        print("[adk pool] ERROR: unreachable RPC worker(s) — refusing silent local-only fallback:", file=sys.stderr)
        for p in unreachable:
            print(f"  - {p['peer']}: {p['error']}", file=sys.stderr)
        print("Ensure `adk pool worker` is running on each phone and Tailscale/LAN allows TCP :50052.", file=sys.stderr)
        return 1

    model_id = args.model
    if model_id == "auto":
        est_ram = hw["ram_gb"] + len(peers) * 3.0
        spec = recommend_model(est_ram, prefer_rpc=True)
    else:
        if model_id not in MODEL_CATALOG:
            print(f"[adk pool] ERROR: unknown model {model_id!r}. Choices: {', '.join(MODEL_CATALOG)}", file=sys.stderr)
            return 2
        spec = MODEL_CATALOG[model_id]

    kv_quant = str(getattr(args, "kv_quant", DEFAULT_KV_QUANT) or DEFAULT_KV_QUANT)
    if spec.runtime == "awzeal-core":
        model_path = ensure_model_file(spec, dry_run=args.dry_run)
        cmd = [
            "awzeal-d",
            "--model", str(model_path),
            "--host", "127.0.0.1",
            "--port", str(int(args.port)),
            "--kv-quant", kv_quant,
            "--max-ctx", str(int(args.ctx)),
        ]
        if args.dry_run:
            print(json.dumps({
                "ok": True,
                "dry_run": True,
                "role": "hub",
                "model": asdict(spec),
                "kv_quant": kv_quant,
                "ctx": int(args.ctx),
                "peers": peer_results,
                "endpoint": f"http://127.0.0.1:{int(args.port)}/v1",
                "command": cmd,
            }, indent=2))
            return 0
        print(
            f"[adk pool] {spec.label} requires awzeal-core (`awzeal-d`), not stock llama.cpp RPC.\n"
            f"Model URL: {spec.url}\n"
            "Runtime:   https://github.com/Aitherium/awzeal-core",
            file=sys.stderr,
        )
        return 2

    server_bin, _ = ensure_llama_binaries(need_rpc=False, dry_run=args.dry_run)
    if not server_bin:
        print("[adk pool] ERROR: llama-server binary not available.", file=sys.stderr)
        return 1

    model_path = ensure_model_file(spec, dry_run=args.dry_run)
    rpc_arg = ",".join(f"{h}:{p}" for h, p in peers)
    cmd = [
        str(server_bin),
        "-m", str(model_path),
        "--host", "127.0.0.1",
        "--port", str(int(args.port)),
        "--ctx-size", str(int(args.ctx)),
        "--jinja",
    ]
    if rpc_arg:
        cmd.extend(["--rpc", rpc_arg])

    if args.dry_run:
        print(json.dumps({
            "ok": True,
            "dry_run": True,
            "role": "hub",
            "model": asdict(spec),
            "kv_quant": kv_quant,
            "ctx": int(args.ctx),
            "peers": peer_results,
            "endpoint": f"http://127.0.0.1:{int(args.port)}/v1",
            "command": cmd,
        }, indent=2))
        return 0

    _save_pool_state({
        "role": "hub",
        "model_id": spec.id,
        "peers": [f"{h}:{p}" for h, p in peers],
        "port": int(args.port),
        "endpoint": f"http://127.0.0.1:{int(args.port)}/v1",
        "updated_at": time.time(),
    })
    print(f"[adk pool] Launching {spec.label} across {len(peers)} RPC worker(s)...")
    print(f"[adk pool] OpenAI-compatible API: http://127.0.0.1:{int(args.port)}/v1")
    proc = subprocess.Popen(cmd)
    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        return 0


def cmd_pool_status(args: argparse.Namespace) -> int:
    state = _load_pool_state()
    port = int(args.port or state.get("port") or DEFAULT_HUB_PORT)
    peers_raw = args.peers or ",".join(state.get("peers") or [])
    peers = parse_peers(peers_raw) if peers_raw else []

    hub_ok = False
    hub_models: List[str] = []
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2.0) as r:
            hub_ok = r.status == 200
        if hub_ok:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=2.0) as r:
                data = json.loads(r.read().decode("utf-8", errors="ignore"))
                hub_models = [str(m.get("id", "")) for m in (data.get("data") or [])]
    except Exception:
        hub_ok = False

    peer_checks = []
    for h, p in peers:
        ok, ms, err = probe_tcp(h, p, timeout_s=1.5)
        peer_checks.append({"peer": f"{h}:{p}", "online": ok, "latency_ms": ms, "error": "" if ok else err})

    out = {
        "ok": hub_ok or any(x["online"] for x in peer_checks),
        "hub_url": f"http://127.0.0.1:{port}/v1",
        "hub_online": hub_ok,
        "models": hub_models,
        "peers": peer_checks,
        "hardware": detect_hardware(),
    }
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"Hub ({out['hub_url']}): {'ONLINE' if hub_ok else 'OFFLINE'}  models={hub_models}")
        for pc in peer_checks:
            st = f"ONLINE ({pc['latency_ms']} ms)" if pc["online"] else f"OFFLINE ({pc['error']})"
            print(f"  Worker {pc['peer']}: {st}")
    return 0 if out["ok"] else 1


def register_parser(subparsers: Any) -> None:
    p = subparsers.add_parser(
        "pool",
        help="Pool spare phones and PCs into one local AI endpoint (worker / hub / status / plan)",
    )
    sub = p.add_subparsers(dest="pool_command")

    w = sub.add_parser("worker", help="Turn this Android phone or spare machine into an RPC RAM donor")
    w.add_argument("--port", type=int, default=DEFAULT_RPC_PORT)
    w.add_argument("--bind", default="auto", help="Bind IP ('auto' prefers Tailscale, then LAN)")
    w.add_argument("--dry-run", action="store_true")

    h = sub.add_parser("hub", help="Start the PC hub pooling one or more phone RPC workers")
    h.add_argument("--peers", default="", help="Comma-separated worker host:port list (e.g. 100.64.0.10:50052)")
    h.add_argument("--model", default="auto", help=f"Model preset ({', '.join(MODEL_CATALOG)} or 'auto')")
    h.add_argument("--port", type=int, default=DEFAULT_HUB_PORT)
    h.add_argument("--ctx", type=int, default=DEFAULT_CTX)
    h.add_argument("--kv-quant", default=DEFAULT_KV_QUANT, choices=["tq2", "tq3", "k16v3", "fp16"])
    h.add_argument("--local-only", action="store_true", help="Allow running with zero remote workers")
    h.add_argument("--dry-run", action="store_true")

    st = sub.add_parser("status", help="Probe local hub and configured phone RPC workers")
    st.add_argument("--port", type=int, default=0)
    st.add_argument("--peers", default="")
    st.add_argument("--json", action="store_true")

    pl = sub.add_parser("plan", help="Calculate pooled RAM and recommended model for phones + PC")
    pl.add_argument("--phones", default="4,4", help="Comma-separated phone RAM sizes in GB (e.g. 6,4,3)")
    pl.add_argument("--pc-ram", type=float, default=8.0)
    pl.add_argument("--json", action="store_true")


def cmd_pool(args: argparse.Namespace) -> int:
    sub = getattr(args, "pool_command", None)
    if sub == "worker":
        return cmd_pool_worker(args)
    if sub == "hub":
        return cmd_pool_hub(args)
    if sub == "status":
        return cmd_pool_status(args)
    if sub == "plan":
        return cmd_pool_plan(args)
    print("Usage: adk pool {worker|hub|status|plan} --help")
    return 2
