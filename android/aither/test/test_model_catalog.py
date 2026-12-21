"""ModelCatalog.java + build_awzeal_android.py + LlmService.java verification suite.

    python -m pytest awdk/android/aither/test/test_model_catalog.py -q

Verifies without requiring a JDK:
- Exact byte sizes, SHA-256 hashes, and HuggingFace resolve URLs for:
  * AitherBits-4B-v3-Omni (AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf + 4 omni companions)
  * AitherCore-3B-PTQ2 (AitherCore-3B-Hadamard-PTQ2_A32.gguf)
  * AitherCore-3B-Mixed (AitherCore-3B-Hadamard-Mixed.gguf)
  * AitherBits-4B-v2 (multi-part GitHub release)
  * Bonsai 1.7B (matches LlmService.MODEL_* constants)
- Cross-checks local GGUFs under ~/.local/share/awnix/models/ when present on disk.
- Honest runnable gate: PTQ2_A32/PTQ1_0 models default to HAS_AWZEAL_ENGINE = false and flip
  to true ONLY in build.py --with-awzeal generated sources.
- RAM-aware recommendedForRamMb + LAN mesh URL override contracts.
- build_awzeal_android.py NDK command generation + host gcc compile check of awzeal_android_runner.c.
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
APP = HERE.parent
SRC_DIR = APP / "src" / "com" / "aitherium" / "aither"
SRC = (SRC_DIR / "ModelCatalog.java").read_text(encoding="utf-8")
LLM_SRC = (SRC_DIR / "LlmService.java").read_text(encoding="utf-8")
LOCAL_MODELS = Path.home() / ".local" / "share" / "awnix" / "models"

WHOLE_SHA = "3b50ace7772c2f734a830ea460130c45f2d2ef26c703a49fd9d247cdfc6e5b48"
WHOLE_BYTES = 2571373856
FILE = "AitherBits-4B-v2-Qwen35-PTQ1_0.gguf"

# Verified canonical HuggingFace + local-disk model pins
MODELS = {
    "aitherbits-4b-v3-omni": {
        "file": "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf",
        "quant": "PTQ2_A32",
        "bytes": 1502550848,
        "sha256": "475215361d12bd5661977426f3c5d2839916cee3aab791e8cc64036e645d3125",
        "repo": "Aitherium/AitherBits-4B-v3-Omni",
    },
    "aithercore-3b-ptq2": {
        "file": "AitherCore-3B-Hadamard-PTQ2_A32.gguf",
        "quant": "PTQ2_A32",
        "bytes": 1284525632,
        "sha256": "b90a25a543821a8748bd8a15696be3f21eed513aba167fbe91127bcfa889b473",
        "repo": "Aitherium/AitherCore-3B-Hadamard-PTQ2_A32",
    },
    "aithercore-3b-mixed": {
        "file": "AitherCore-3B-Hadamard-Mixed.gguf",
        "quant": "Q8_0+PTQ2_A32",
        "bytes": 1897942592,
        "sha256": "df367e4b25dd40097839ec0be6e8077c6d4a2c165440201fafe8c62aef3c9a71",
        "repo": "Aitherium/AitherCore-3B-Hadamard-PTQ2_A32",
    },
}

OMNI_COMPANIONS = {
    "mmproj": (
        "Ternary-Bonsai-2-4B-mmproj-Q8_0.gguf",
        366894624,
        "db939d5f9b7014137810205e91d05e5f54afd72b0b3af9d33bd7d82f7906a55d",
    ),
    "whisper": (
        "whisper-base-q8_0.gguf",
        83019616,
        "5a6caf7ea68df4ae93b2f195bb39d179686f56c94723ae39d9ced1e7f29e372c",
    ),
    "audioproj": (
        "AitherBits-4B-v3-WhisperBase-AudioProj.audioproj.gguf",
        27298784,
        "911aab5579b3854c5304aa4fffe616d00d328424f4fb0bf7ed4771927ae287b5",
    ),
    "lora": (
        "AitherBits-4B-v3-Omni-AudioVision-LoRA.gguf",
        60976320,
        "61a3d2e8b8c6ea2f88e531c70ace32154e18a06d3eb15e43135b96c131e51476",
    ),
}


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _parts() -> list[tuple[str, int, str]]:
    return [
        (suffix, int(size), sha)
        for suffix, size, sha in re.findall(
            r'AITHERBITS_RELEASE \+ "/" \+ AB_FILE \+ "(\.part\d\d)", (\d+)L,\s*"([0-9a-f]{64})"', SRC
        )
    ]


def test_parts_add_up_to_the_whole_file() -> None:
    parts = _parts()
    assert [p[0] for p in parts] == [".part00", ".part01"]
    assert sum(p[1] for p in parts) == WHOLE_BYTES
    assert all(p[1] < 2 * 1024**3 for p in parts), "a GitHub release asset is capped at 2 GiB"
    assert len({p[2] for p in parts}) == 2


def test_whole_file_row() -> None:
    assert f'"{WHOLE_SHA}"' in SRC
    assert f"{WHOLE_BYTES}L" in SRC
    assert f'AB_FILE = "{FILE}"' in SRC
    assert '"aitherbits-4b-v2", "AitherBits-4B v2", AB_FILE, "PTQ1_0", true,' in SRC


def test_url_points_at_the_published_release() -> None:
    assert 'RELEASE_BASE = "https://github.com/Aitherium/aitherkvcache/releases/download/"' in SRC
    assert 'AITHERBITS_RELEASE = "aitherbits-4b-v2-ptq1"' in SRC


def test_honest_runnable_gate_requires_awzeal_engine() -> None:
    # Default checked-in source MUST keep HAS_AWZEAL_ENGINE = false so llama.cpp-only builds
    # never offer PTQ2_A32 / PTQ1_0 models that llama.cpp cannot decode.
    assert SRC.count("static final boolean HAS_AWZEAL_ENGINE = false;") == 1
    for mid in ("aitherbits-4b-v3-omni", "aithercore-3b-ptq2", "aithercore-3b-mixed", "aitherbits-4b-v2"):
        pat = re.compile(rf'new Entry\("{re.escape(mid)}".*?HAS_AWZEAL_ENGINE, true,', re.S)
        assert pat.search(SRC), f"{mid} must gate runnable on HAS_AWZEAL_ENGINE"
    # bonsai-1.7b stays runnable=true, requiresAwzeal=false on all builds
    assert re.search(r'new Entry\("bonsai-1\.7b".*?true,\s*true,\s*false,', SRC, re.S)


def test_current_local_models_exact_bytes_sha256_and_hf_urls() -> None:
    assert 'HF_BASE = "https://huggingface.co/"' in SRC
    for mid, spec in MODELS.items():
        assert f'"{mid}"' in SRC, mid
        assert f'"{spec["file"]}"' in SRC, mid
        assert f'"{spec["quant"]}"' in SRC, mid
        assert f'{spec["bytes"]}L' in SRC, mid
        assert f'"{spec["sha256"]}"' in SRC, mid
        assert f'"{spec["repo"]}"' in SRC, mid


def test_omni_companion_assets_exact_metadata() -> None:
    for role, (fname, size, sha) in OMNI_COMPANIONS.items():
        assert f'"{role}"' in SRC, role
        assert f'"{fname}"' in SRC, role
        assert f"{size}L" in SRC, role
        assert f'"{sha}"' in SRC, role


def test_local_disk_models_match_catalog_bytes_when_present() -> None:
    for mid, spec in MODELS.items():
        p = LOCAL_MODELS / spec["file"]
        if p.exists():
            assert p.stat().st_size == spec["bytes"], f"{mid} disk byte mismatch"
    for role, (fname, size, sha) in OMNI_COMPANIONS.items():
        p = LOCAL_MODELS / fname
        if p.exists():
            assert p.stat().st_size == size, f"companion {role} disk byte mismatch"
            if size < 100_000_000:
                got = hashlib.sha256(p.read_bytes()).hexdigest()
                assert got == sha, f"companion {role} disk SHA-256 mismatch"


def test_pure_java_catalog_no_android_imports() -> None:
    assert "import android." not in SRC
    assert "static String recommendedForRamMb(long totalRamMb, boolean hasAwzealEngine)" in SRC
    assert "if (!hasAwzealEngine) return ACTIVE_ID;" in SRC
    assert "if (totalRamMb >= 6144L) return OMNI_ID;" in SRC
    assert 'if (totalRamMb >= 4096L) return "aithercore-3b-ptq2";' in SRC
    assert "static String lanModelUrl(String meshHost, String fileName)" in SRC
    assert "static String[] downloadUrls(Entry e, String meshHost)" in SRC
    assert 'FAMILY_MODELS_PATH = "/family/models/"' in SRC
    assert "FAMILY_MODEL_PORT = 8350;" in SRC


def test_bonsai_row_matches_llmservice() -> None:
    for name in ("MODEL_ID", "MODEL_FILE", "MODEL_SHA256"):
        value = re.search(rf'static final String {name} = "([^"]+)";', LLM_SRC).group(1)
        assert f'"{value}"' in SRC, name
    size = re.search(r"MODEL_BYTES = (\d+)L;", LLM_SRC).group(1)
    assert f"{size}L, BONSAI_SHA256" in SRC


def test_llmservice_supports_lan_mesh_pull_hf_fallback_and_awzeal_tq2() -> None:
    assert "ModelCatalog.downloadUrls(entry, meshHost)" in LLM_SRC
    assert "downloadLanDirect(" in LLM_SRC
    assert "downloadHttps(" in LLM_SRC
    assert "x-aither-sha256" in LLM_SRC
    assert "ModelCatalog.recommendedForRamMb(totalRamMb, hasAwzeal)" in LLM_SRC
    assert "Flavor.HAS_AWZEAL_ENGINE" in LLM_SRC
    assert "libawzeal_bonsai.so" in LLM_SRC
    assert "libawzealrunner.so" in LLM_SRC
    assert '"--kv-quant", "tq2"' in LLM_SRC
    # WorkerService compatibility preserved
    assert "static synchronized String download(File model)" in LLM_SRC


def test_build_awzeal_android_commands_and_dry_run(tmp_path: Path) -> None:
    mod = _load_mod("aither_build_awzeal", APP / "build_awzeal_android.py")
    src = mod.find_awzeal_src()
    assert (src / "bonsai.c").is_file()
    assert (src / "bonsai.h").is_file()
    assert (src / "unicode_flags.h").is_file()

    clang = tmp_path / "aarch64-linux-android29-clang"
    bcmd = mod.bonsai_compile_cmd(clang, src, tmp_path / "libawzeal_bonsai.so")
    assert "-shared" in bcmd and "-fPIC" in bcmd
    assert "-march=armv8.2-a+dotprod+fp16" in bcmd
    assert "-Wl,-z,max-page-size=16384" in bcmd
    assert str(src / "bonsai.c") in bcmd

    rcmd = mod.runner_compile_cmd(clang, mod.RUNNER_C, src, tmp_path / "libawzealrunner.so")
    assert "-pie" in rcmd and "-fPIE" in rcmd
    assert "-Wl,-z,max-page-size=16384" in rcmd
    assert str(mod.RUNNER_C) in rcmd

    assert mod.main(["--dry-run"]) == 0


def test_awzeal_runner_and_bonsai_compile_cleanly_on_host_gcc(tmp_path: Path) -> None:
    import platform

    gcc = shutil.which("gcc")
    if not gcc:
        pytest.skip("gcc not installed")
    mod = _load_mod("aither_build_awzeal_gcc", APP / "build_awzeal_android.py")
    src = mod.find_awzeal_src()
    so = tmp_path / "libawzeal_bonsai.so"
    runner = tmp_path / "awzealrunner"
    isa = ["-mavx2", "-mfma", "-mf16c"] if platform.machine().lower() in ("x86_64", "amd64") else []

    r1 = subprocess.run(
        [gcc, "-O2", "-fPIC", "-shared", *isa, "-Wall", "-Wno-unused-function", f"-I{src}",
         "-o", str(so), str(src / "bonsai.c"), "-lm"],
        capture_output=True, text=True,
    )
    assert r1.returncode == 0, r1.stderr
    assert mod.missing_symbols(so) == []

    r2 = subprocess.run(
        [gcc, "-O2", "-Wall", "-Wextra", f"-I{src}",
         "-o", str(runner), str(mod.RUNNER_C), "-pthread", "-ldl", "-lm"],
        capture_output=True, text=True,
    )
    assert r2.returncode == 0, r2.stderr

    r3 = subprocess.run([str(runner), "--help"], capture_output=True, text=True)
    assert r3.returncode == 0
    assert "--kv-quant" in r3.stderr and "tq2" in r3.stderr


def test_aitherbits_4b_v3_omni_row_and_awzeal_builder() -> None:
    assert 'OMNI_ID = "aitherbits-4b-v3-omni"' in SRC
    assert 'OMNI_FILE = "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf"' in SRC
    assert "OMNI_BYTES = 1502550848L" in SRC
    assert "475215361d12bd5661977426f3c5d2839916cee3aab791e8cc64036e645d3125" in SRC
    assert "static boolean offerable(String id, boolean hasAwzealEngine)" in SRC

    builder = (HERE.parent / "build_awzeal.py").read_text(encoding="utf-8")
    assert "-Wl,-z,max-page-size=16384" in builder
    assert "libawzeal_bonsai.so" in builder
    assert "libawzeal_vulkan.so" in builder
