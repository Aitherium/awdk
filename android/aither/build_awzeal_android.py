"""Cross-compile awzeal-core's portable Bonsai engine + standalone runner for arm64 Android (NDK).

    python awdk/android/aither/build_awzeal_android.py [--src DIR] [--i8mm] [--dry-run]

Compiles ``bonsai.c`` (native ARM64 NEON + SDOT, PTQ2_A32 / PTQ1_0 / Q8_0+PTQ2_A32 / Q1_0 weights,
and 1.58-bit Hadamard TurboQuant ``tq2`` KV cache) into ``jniLibs/arm64-v8a/libawzeal_bonsai.so``
and builds ``native/awzeal_android_runner.c`` into ``jniLibs/arm64-v8a/libawzealrunner.so``
(Android W^X allows executing binaries only from ``nativeLibraryDir``).

Both ELF binaries are linked with 16 KB page-size alignment (``-Wl,-z,max-page-size=16384``) so
Google Play and Android 15+/16+ 16 KB page-size devices accept them, and verified for EM_AARCH64,
16 KB LOAD alignment, and exported ``bz_*`` symbols before finishing.

Needs the Android SDK package ``ndk;27.2.12479018`` (``sdkmanager``).
"""

from __future__ import annotations

import argparse
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNNER_C = HERE / "native" / "awzeal_android_runner.c"
NDK = "27.2.12479018"
ANDROID_API = 29
TARGET_TRIPLE = f"aarch64-linux-android{ANDROID_API}"
ARCH_FLAGS_DEFAULT = "-march=armv8.2-a+dotprod+fp16"
ARCH_FLAGS_I8MM = "-march=armv8.6-a+i8mm+dotprod+fp16"
PAGE_ALIGN = 16384
ELF_MACHINE_AARCH64 = 183  # EM_AARCH64 (0xB7)

#: Core exported entry points required by awzeal_android_runner.c for PTQ2_A32 / PTQ1_0 + tq2 KV
REQUIRED_SYMBOLS = (
    b"bz_init",
    b"bz_set_kv_quant",
    b"bz_get_kv_quant",
    b"bz_reset",
    b"bz_stat",
    b"bz_threads",
    b"bz_worker",
    b"bz_chat_ids",
    b"bz_eval",
    b"bz_argmax",
    b"bz_piece",
    b"bz_token_id",
)

#: Required source files inside the awzeal portable directory
PORTABLE_FILES = ("bonsai.c", "bonsai.h", "unicode_flags.h")


def sdk() -> Path:
    for env in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(env):
            return Path(os.environ[env])
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk"
    return local if local.exists() else Path.home() / "Android" / "Sdk"


def host_tag() -> str:
    if os.name == "nt":
        return "windows-x86_64"
    return "darwin-x86_64" if sys.platform == "darwin" else "linux-x86_64"


def find_ndk(root: Path | None = None) -> Path | None:
    """Locate the pinned NDK directory (or ANDROID_NDK_HOME / ANDROID_NDK_ROOT override)."""
    for env in ("ANDROID_NDK_HOME", "ANDROID_NDK_ROOT"):
        val = os.environ.get(env)
        if val and Path(val).exists():
            return Path(val)
    r = root if root is not None else sdk()
    pinned = r / "ndk" / NDK
    if pinned.exists():
        return pinned
    ndk_dir = r / "ndk"
    if ndk_dir.exists():
        candidates = sorted(p for p in ndk_dir.iterdir() if p.is_dir())
        if candidates:
            return candidates[-1]
    return None


def find_awzeal_src(explicit: str = "") -> Path:
    """Resolve the directory holding portable bonsai.c, bonsai.h, and unicode_flags.h."""
    candidates: list[Path] = []
    if explicit:
        p = Path(explicit)
        candidates.extend([p, p / "src" / "portable"])
    if os.environ.get("AITHER_AWZEAL_SRC"):
        p = Path(os.environ["AITHER_AWZEAL_SRC"])
        candidates.extend([p, p / "src" / "portable"])
    repo_parent = HERE.parents[3]  # e.g. /home/wzns/dev
    for sibling in ("awzeal-core-swarm", "awzeal-core", "awzeal"):
        candidates.append(repo_parent / sibling / "src" / "portable")
    candidates.append(Path.home() / "dev" / "awzeal-core-swarm" / "src" / "portable")

    for c in candidates:
        if all((c / f).is_file() for f in PORTABLE_FILES):
            return c.resolve()
    searched = ", ".join(str(c) for c in candidates[:5])
    raise SystemExit(
        f"build_awzeal_android: could not find {', '.join(PORTABLE_FILES)} "
        f"(pass --src DIR or set AITHER_AWZEAL_SRC; checked: {searched})"
    )


def ndk_tools(ndk: Path) -> tuple[Path, Path]:
    """Return (aarch64-linux-android29-clang, llvm-strip) inside the NDK prebuilt toolchain."""
    bin_dir = ndk / "toolchains" / "llvm" / "prebuilt" / host_tag() / "bin"
    cc_ext = ".cmd" if os.name == "nt" else ""
    strip_ext = ".exe" if os.name == "nt" else ""
    clang = bin_dir / f"{TARGET_TRIPLE}-clang{cc_ext}"
    strip = bin_dir / f"llvm-strip{strip_ext}"
    return clang, strip


def bonsai_compile_cmd(
    clang: Path, src_dir: Path, out_so: Path, arch_flags: str = ARCH_FLAGS_DEFAULT
) -> list[str]:
    """Command to cross-compile bonsai.c into 16 KB page-aligned libawzeal_bonsai.so."""
    return [
        str(clang),
        "-O3",
        "-fPIC",
        "-shared",
        arch_flags,
        "-Wall",
        "-Wno-unused-function",
        f"-Wl,-z,max-page-size={PAGE_ALIGN}",
        "-Wl,-soname,libawzeal_bonsai.so",
        f"-I{src_dir}",
        "-o",
        str(out_so),
        str(src_dir / "bonsai.c"),
        "-lm",
    ]


def runner_compile_cmd(
    clang: Path,
    runner_c: Path,
    src_dir: Path,
    out_bin: Path,
    arch_flags: str = ARCH_FLAGS_DEFAULT,
) -> list[str]:
    """Command to cross-compile awzeal_android_runner.c into 16 KB page-aligned libawzealrunner.so."""
    return [
        str(clang),
        "-O3",
        "-fPIE",
        "-pie",
        arch_flags,
        "-Wall",
        "-Wextra",
        f"-Wl,-z,max-page-size={PAGE_ALIGN}",
        f"-I{src_dir}",
        "-o",
        str(out_bin),
        str(runner_c),
        "-pthread",
        "-ldl",
        "-lm",
    ]


def inspect_elf(path: Path) -> tuple[int, int]:
    """Return (e_machine, min_pt_load_align) for a 64-bit little-endian ELF binary."""
    b = path.read_bytes()
    if len(b) < 64 or b[:4] != b"\x7fELF" or b[4] != 2 or b[5] != 1:
        raise SystemExit(f"build_awzeal_android: {path.name} is not a 64-bit little-endian ELF")
    e_machine = struct.unpack_from("<H", b, 0x12)[0]
    phoff = struct.unpack_from("<Q", b, 0x20)[0]
    phentsize, phnum = struct.unpack_from("<HH", b, 0x36)
    aligns = [
        struct.unpack_from("<IIQQQQQQ", b, phoff + i * phentsize)[7]
        for i in range(phnum)
        if struct.unpack_from("<I", b, phoff + i * phentsize)[0] == 1  # PT_LOAD
    ]
    return e_machine, (min(aligns) if aligns else 0)


def missing_symbols(so_path: Path) -> list[str]:
    """Return any REQUIRED_SYMBOLS missing from the compiled shared library."""
    data = so_path.read_bytes()
    return [s.decode() for s in REQUIRED_SYMBOLS if s not in data]


def verify_artifact(path: Path, check_symbols: bool = False) -> None:
    machine, align = inspect_elf(path)
    if machine != ELF_MACHINE_AARCH64:
        raise SystemExit(
            f"build_awzeal_android: {path.name} e_machine={machine}, expected EM_AARCH64 ({ELF_MACHINE_AARCH64})"
        )
    if align < PAGE_ALIGN:
        raise SystemExit(
            f"build_awzeal_android: {path.name} PT_LOAD align={align}, Android/Play requires >= {PAGE_ALIGN}"
        )
    if check_symbols:
        miss = missing_symbols(path)
        if miss:
            raise SystemExit(
                f"build_awzeal_android: {path.name} missing required symbols: {', '.join(miss)}"
            )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--src",
        default="",
        help="Path to awzeal-core-swarm repo or its src/portable dir (default: auto-discover)",
    )
    ap.add_argument(
        "--out-dir",
        default=str(HERE / "jniLibs" / "arm64-v8a"),
        help="Destination directory for libawzeal_bonsai.so and libawzealrunner.so",
    )
    ap.add_argument(
        "--i8mm",
        action="store_true",
        help="Target armv8.6-a+i8mm+dotprod+fp16 (Tensor G4+ / Snapdragon 8 Gen 2+)",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the exact NDK clang commands without executing them",
    )
    a = ap.parse_args(argv)

    src_dir = find_awzeal_src(a.src)
    if not RUNNER_C.is_file():
        raise SystemExit(f"build_awzeal_android: missing {RUNNER_C}")

    arch_flags = ARCH_FLAGS_I8MM if a.i8mm else ARCH_FLAGS_DEFAULT
    out_dir = Path(a.out_dir)
    out_lib = out_dir / "libawzeal_bonsai.so"
    out_runner = out_dir / "libawzealrunner.so"

    ndk = find_ndk()
    if a.dry_run:
        sim_ndk = ndk or (sdk() / "ndk" / NDK)
        clang, strip = ndk_tools(sim_ndk)
        print("DRY-RUN bonsai:", " ".join(bonsai_compile_cmd(clang, src_dir, out_lib, arch_flags)))
        print("DRY-RUN runner:", " ".join(runner_compile_cmd(clang, RUNNER_C, src_dir, out_runner, arch_flags)))
        print("DRY-RUN strip :", f"{strip} --strip-unneeded {out_lib} && {strip} {out_runner}")
        return 0

    if ndk is None:
        print(
            f"build_awzeal_android: need sdkmanager 'ndk;{NDK}' (or set ANDROID_NDK_HOME)",
            file=sys.stderr,
        )
        return 2

    clang, strip = ndk_tools(ndk)
    if not clang.exists() or not strip.exists():
        print(
            f"build_awzeal_android: NDK toolchain missing under {ndk} (expected {clang.name})",
            file=sys.stderr,
        )
        return 2

    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="awzeal-android-") as tmp:
        t = Path(tmp)
        raw_lib = t / "libawzeal_bonsai.unstripped.so"
        raw_runner = t / "libawzealrunner.unstripped.so"

        subprocess.run(bonsai_compile_cmd(clang, src_dir, raw_lib, arch_flags), check=True)
        subprocess.run(
            runner_compile_cmd(clang, RUNNER_C, src_dir, raw_runner, arch_flags), check=True
        )
        subprocess.run([str(strip), "--strip-unneeded", "-o", str(out_lib), str(raw_lib)], check=True)
        subprocess.run([str(strip), "-o", str(out_runner), str(raw_runner)], check=True)

    verify_artifact(out_lib, check_symbols=True)
    verify_artifact(out_runner, check_symbols=False)
    print(
        f"build_awzeal_android: {out_lib} ({out_lib.stat().st_size // 1024} KB) + "
        f"{out_runner} ({out_runner.stat().st_size // 1024} KB) [{arch_flags}, 16KB aligned]"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
