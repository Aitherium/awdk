#!/usr/bin/env python3
"""Zero-touch ADB provisioning for spare Android phones & Android TV boxes.

Inspired by dzaczek/phoneborg (Apache-2.0):
plug any spare Android phone or TV box into USB (or network ADB), probe its ABI
and RAM, pick the best-fitting PrismML Bonsai 1-bit/ternary model, and push an
aarch64 zero-libc node binary to `/data/local/tmp/aither-node` with zero Termux
or APK sideloading.

Usage:
    adk devices add --adb [--serial <id>] [--binary <path>] [--dry-run]
    python -m adk.adb_provision --self-test
"""
from __future__ import annotations

import dataclasses
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional


@dataclasses.dataclass(frozen=True)
class BonsaiFit:
    model_id: str
    gguf_file: str
    size_gb: float
    min_ram_gb: float
    note: str


BONSAI_TIERS: tuple[BonsaiFit, ...] = (
    BonsaiFit(
        model_id="bonsai-2.5-27b",
        gguf_file="Ternary-Bonsai-2.5-27B-PQ2_0.gguf",
        size_gb=8.33,
        min_ram_gb=11.0,
        note="Fits unsharded on 12 GB+ phones (Pixel 8 Pro / Fold / OnePlus 10 Pro)",
    ),
    BonsaiFit(
        model_id="bonsai-2-4b",
        gguf_file="Ternary-Bonsai-2-4B-PTQ1_0.gguf",
        size_gb=0.95,
        min_ram_gb=4.5,
        note="Ideal for 6-8 GB drawer phones (POCO F3 / Xiaomi Mi 8/9)",
    ),
    BonsaiFit(
        model_id="bonsai-1.7b",
        gguf_file="Bonsai-1.7B-Q1_0.gguf",
        size_gb=0.25,
        min_ram_gb=2.0,
        note="Fits on 3-4 GB Android TV boxes (2017 NVIDIA Shield TV, budget phones)",
    ),
)


@dataclasses.dataclass(frozen=True)
class AdbDeviceInfo:
    serial: str
    state: str
    model: str
    abi: str
    ram_gb: float
    recommended: BonsaiFit


def recommend_bonsai_model(ram_gb: float) -> BonsaiFit:
    """Pick the largest PrismML Bonsai 1-bit/ternary model that fits in *ram_gb*."""
    for tier in BONSAI_TIERS:
        if ram_gb >= tier.min_ram_gb:
            return tier
    return BONSAI_TIERS[-1]


def find_adb() -> Optional[str]:
    """Locate `adb` on PATH, ANDROID_HOME/ANDROID_SDK_ROOT, or common WSL2 SDK paths."""
    found = shutil.which("adb")
    if found:
        return found
    for env_key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        sdk_root = (os.environ.get(env_key) or "").strip()
        if sdk_root:
            for bin_name in ("adb", "adb.exe"):
                cand = Path(sdk_root).expanduser() / "platform-tools" / bin_name
                if cand.is_file():
                    return str(cand)
    home_adb = Path.home() / "Android" / "Sdk" / "platform-tools" / "adb"
    if home_adb.is_file():
        return str(home_adb)
    for candidate in ("/mnt/c/platform-tools/adb.exe", "/var/mnt/c/platform-tools/adb.exe"):
        if Path(candidate).is_file():
            return candidate
    for users_root in (Path("/mnt/c/Users"), Path("/var/mnt/c/Users")):
        if not users_root.is_dir():
            continue
        try:
            for user_dir in sorted(users_root.iterdir()):
                if user_dir.name in ("Public", "Default", "Default User", "All Users"):
                    continue
                cand = (
                    user_dir / "AppData" / "Local" / "Android" / "Sdk"
                    / "platform-tools" / "adb.exe"
                )
                if cand.is_file():
                    return str(cand)
        except OSError:
            continue
    return None


def parse_adb_devices(output: str) -> list[tuple[str, str]]:
    """Parse `adb devices -l` into `(serial, state)` pairs."""
    rows: list[tuple[str, str]] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            rows.append((parts[0], parts[1]))
    return rows


def parse_meminfo_gb(meminfo: str) -> float:
    """Parse `MemTotal: <kB> kB` from `/proc/meminfo` into GiB."""
    m = re.search(r"MemTotal:\s+(\d+)\s+kB", meminfo)
    if not m:
        return 0.0
    return round(int(m.group(1)) / (1024 * 1024), 2)


def _run_adb(adb: str, serial: Optional[str], *args: str, timeout: float = 20.0) -> subprocess.CompletedProcess:
    cmd = [adb]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def probe_adb_device(adb: str, serial: str, state: str = "device") -> AdbDeviceInfo:
    """Query model, CPU ABI, and total RAM from one ADB-attached device."""
    if state != "device":
        return AdbDeviceInfo(serial, state, "unknown", "unknown", 0.0, BONSAI_TIERS[-1])
    model = _run_adb(adb, serial, "shell", "getprop", "ro.product.model").stdout.strip() or "Android"
    abi = _run_adb(adb, serial, "shell", "getprop", "ro.product.cpu.abi").stdout.strip() or "unknown"
    meminfo = _run_adb(adb, serial, "shell", "cat", "/proc/meminfo").stdout
    ram_gb = parse_meminfo_gb(meminfo)
    return AdbDeviceInfo(
        serial=serial,
        state=state,
        model=model,
        abi=abi,
        ram_gb=ram_gb,
        recommended=recommend_bonsai_model(ram_gb),
    )


def run_adb_add(
    *,
    serial: Optional[str] = None,
    binary: Optional[str] = None,
    dry_run: bool = False,
    out: Callable[[str], None] = print,
) -> int:
    """Zero-touch ADB discovery + optional binary push for `adk devices add --adb`."""
    adb = find_adb()
    if not adb:
        out("x `adb` not found on PATH. Install Android platform-tools and enable USB/network debugging.")
        return 1

    res = _run_adb(adb, None, "devices", "-l")
    if res.returncode != 0:
        out(f"x `adb devices -l` failed: {res.stderr.strip() or res.stdout.strip()}")
        return 1

    raw_devices = parse_adb_devices(res.stdout)
    if serial:
        raw_devices = [d for d in raw_devices if d[0] == serial]
    if not raw_devices:
        out("No ADB devices found. Plug in an Android phone/TV box with USB debugging enabled (or run `adb connect <ip>:5555`).")
        return 1

    out(f"ADB Zero-Touch Provisioning ({len(raw_devices)} device(s) detected via {adb})")
    out("=" * 72)
    rc = 0
    for dev_serial, state in raw_devices:
        info = probe_adb_device(adb, dev_serial, state)
        out(f"  Device:  {info.model}  [{info.serial}]  ({info.state})")
        out(f"  Hardware:{info.abi}  |  RAM: {info.ram_gb:.2f} GiB")
        out(f"  Bonsai:  {info.recommended.gguf_file} ({info.recommended.size_gb} GB) — {info.recommended.note}")
        if info.state != "device":
            out("  ! Authorize USB debugging on the device screen and re-run.")
            rc = 1
            continue
        if binary:
            bin_path = Path(binary)
            if not bin_path.is_file():
                out(f"  x Binary not found: {bin_path}")
                rc = 1
                continue
            remote = "/data/local/tmp/aither-node"
            if dry_run:
                out(f"  [dry-run] {adb} -s {info.serial} push {bin_path} {remote}")
                out(f"  [dry-run] {adb} -s {info.serial} shell chmod 0755 {remote}")
            else:
                p = _run_adb(adb, info.serial, "push", str(bin_path), remote, timeout=60.0)
                if p.returncode != 0:
                    out(f"  x adb push failed: {p.stderr.strip() or p.stdout.strip()}")
                    rc = 1
                    continue
                _run_adb(adb, info.serial, "shell", "chmod", "0755", remote)
                chk = _run_adb(adb, info.serial, "shell", remote, "--help")
                out(f"  ok pushed {bin_path.name} -> {remote} (probe rc={chk.returncode})")
        else:
            out("  Next: pass `--binary <aarch64-binary>` (e.g. awzeal-arm64-o3) to push & verify live.")
        out("")
    return rc


def self_test() -> int:
    sample = "List of devices attached\nR5CT12345\tdevice usb:1-1 model:Pixel_8_Pro\n192.168.1.50:5555\tunauthorized\n"
    devs = parse_adb_devices(sample)
    assert devs == [("R5CT12345", "device"), ("192.168.1.50:5555", "unauthorized")]
    assert parse_meminfo_gb("MemTotal:       12582912 kB\nMemFree: 100 kB\n") == 12.0
    assert recommend_bonsai_model(3.0).model_id == "bonsai-1.7b"
    assert recommend_bonsai_model(6.0).model_id == "bonsai-2-4b"
    assert recommend_bonsai_model(12.0).model_id == "bonsai-2.5-27b"
    print("SELF-TEST PASS (adb_provision: parse + RAM-tier Bonsai fit)")
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    sys.exit(run_adb_add(dry_run="--dry-run" in sys.argv))
