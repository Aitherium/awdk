"""Cross-compile awzeal-core (libawzeal_bonsai.so + libawzeal_vulkan.so) for arm64 Android.

    python awdk/android/aither/build_awzeal.py [--src DIR] [--no-vulkan] [--dry-run]

Uses the same pinned Android NDK r27 toolchain and 16 KB page-size alignment flags as
``build_llama.py`` (``-march=armv8.2-a+dotprod+fp16``, ``-Wl,-z,max-page-size=16384``,
``android-29``, ``arm64-v8a``) so the resulting libraries pass Google Play's 16 KB ELF
alignment requirement and enable on-device ``PTQ2_A32`` / ``PTQ1_0`` inference for
``AitherBits-4B-v3-Omni`` and ``AitherBits-4B-v2``.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

HERE = Path(__file__).resolve().parent
REPO = "https://github.com/Aitherium/awzeal-core"
NDK = "27.2.12479018"
API_LEVEL = 29
FLAGS = ("-O3", "-fPIC", "-shared", "-march=armv8.2-a+dotprod+fp16", "-Wall", "-Wno-unused-function")
PAGE_ALIGN_FLAG = "-Wl,-z,max-page-size=16384"


def sdk() -> Path:
    for env in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(env):
            return Path(os.environ[env])
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Android" / "Sdk"


def default_source_dir() -> Path:
    """Prefer a sibling awzeal-core checkout when present, else out/awzeal-core."""
    for cand in (
        HERE.parents[2] / "awzeal-core",
        HERE.parents[3] / "awzeal-core",
    ):
        if (cand / "src" / "portable" / "bonsai.c").is_file():
            return cand
    return HERE / "out" / "awzeal-core"


def host_tag() -> str:
    if os.name == "nt":
        return "windows-x86_64"
    if sys.platform == "darwin":
        return "darwin-x86_64"
    return "linux-x86_64"


def compiler_paths(ndk: Path) -> Dict[str, Path]:
    exe = ".exe" if os.name == "nt" else ""
    cmd_ext = ".cmd" if os.name == "nt" else ""
    llvm_bin = ndk / "toolchains" / "llvm" / "prebuilt" / host_tag() / "bin"
    return {
        "cc": llvm_bin / f"aarch64-linux-android{API_LEVEL}-clang{cmd_ext}",
        "strip": llvm_bin / f"llvm-strip{exe}",
    }


def compile_commands(
    src: Path,
    dest_dir: Path,
    cc: Path,
    *,
    with_vulkan: bool = True,
) -> List[Dict[str, object]]:
    """Return ordered NDK compile specs for libawzeal_bonsai.so (+ optional libawzeal_vulkan.so)."""
    inc = str(src / "src")
    specs: List[Dict[str, object]] = [
        {
            "name": "libawzeal_bonsai.so",
            "source": src / "src" / "portable" / "bonsai.c",
            "output": dest_dir / "libawzeal_bonsai.so",
            "argv": [
                str(cc),
                *FLAGS,
                PAGE_ALIGN_FLAG,
                f"-I{inc}",
                "-o",
                str(dest_dir / "libawzeal_bonsai.so"),
                str(src / "src" / "portable" / "bonsai.c"),
                "-lm",
            ],
        }
    ]
    if with_vulkan:
        specs.append(
            {
                "name": "libawzeal_vulkan.so",
                "source": src / "src" / "vulkan" / "awzeal_vulkan_hooks.c",
                "output": dest_dir / "libawzeal_vulkan.so",
                "argv": [
                    str(cc),
                    *FLAGS,
                    PAGE_ALIGN_FLAG,
                    f"-I{inc}",
                    "-o",
                    str(dest_dir / "libawzeal_vulkan.so"),
                    str(src / "src" / "vulkan" / "awzeal_vulkan_hooks.c"),
                    "-ldl",
                    "-lm",
                ],
            }
        )
    return specs


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--src", default=str(default_source_dir()))
    ap.add_argument("--no-vulkan", action="store_true", help="Build CPU-only libawzeal_bonsai.so")
    ap.add_argument("--dry-run", action="store_true", help="Print NDK commands without compiling")
    a = ap.parse_args(argv)

    src = Path(a.src)
    ndk = sdk() / "ndk" / NDK
    tools = compiler_paths(ndk)
    dest_dir = HERE / "jniLibs" / "arm64-v8a"
    specs = compile_commands(src, dest_dir, tools["cc"], with_vulkan=not a.no_vulkan)

    if a.dry_run:
        for sp in specs:
            print(" ".join(str(x) for x in sp["argv"]))  # type: ignore[union-attr]
        return 0

    if not tools["cc"].exists():
        print(f"build_awzeal: need sdkmanager 'ndk;{NDK}' (missing {tools['cc']})", file=sys.stderr)
        return 2

    if not (src / "src" / "portable" / "bonsai.c").is_file():
        subprocess.run(["git", "clone", "--depth", "1", REPO, str(src)], check=True)

    dest_dir.mkdir(parents=True, exist_ok=True)
    for sp in specs:
        src_file = Path(sp["source"])  # type: ignore[arg-type]
        out_file = Path(sp["output"])  # type: ignore[arg-type]
        if not src_file.is_file():
            print(f"build_awzeal: missing source {src_file}", file=sys.stderr)
            return 1
        subprocess.run(list(sp["argv"]), check=True)  # type: ignore[arg-type]
        if tools["strip"].exists():
            subprocess.run([str(tools["strip"]), "--strip-unneeded", str(out_file)], check=True)
        print(f"build_awzeal: built {out_file} ({out_file.stat().st_size >> 10} KiB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
