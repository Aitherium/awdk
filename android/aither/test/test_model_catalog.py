"""ModelCatalog.java: the AitherBits-4B v2 row is byte/SHA/URL-consistent and not yet offered.

    python -m pytest awdk/android/aither/test/test_model_catalog.py -q

The Java source is the one table the app uses, so this parses it (no JDK needed).
"""

from __future__ import annotations

import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = (HERE.parent / "src" / "com" / "aitherium" / "aither" / "ModelCatalog.java").read_text(
    encoding="utf-8"
)

WHOLE_SHA = "3b50ace7772c2f734a830ea460130c45f2d2ef26c703a49fd9d247cdfc6e5b48"
WHOLE_BYTES = 2571373856
FILE = "AitherBits-4B-v2-Qwen35-PTQ1_0.gguf"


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
    assert '"aitherbits-4b-v2", "AitherBits-4B v2", AB_FILE, "PTQ1_0", true, false,' in SRC


def test_url_points_at_the_published_release() -> None:
    assert 'RELEASE_BASE = "https://github.com/Aitherium/aitherkvcache/releases/download/"' in SRC
    assert 'AITHERBITS_RELEASE = "aitherbits-4b-v2-ptq1"' in SRC


def test_not_offered_until_an_engine_can_decode_ptq1_0() -> None:
    # runnable=false is the 7th positional argument of the AitherBits row (zeroPle=true, runnable=false)
    assert re.search(r'"PTQ1_0", true, false,\s*' + str(WHOLE_BYTES), SRC)


def test_bonsai_row_matches_llmservice() -> None:
    llm = (HERE.parent / "src" / "com" / "aitherium" / "aither" / "LlmService.java").read_text(
        encoding="utf-8"
    )
    for name in ("MODEL_ID", "MODEL_FILE", "MODEL_SHA256"):
        value = re.search(rf'static final String {name} = "([^"]+)";', llm).group(1)
        assert f'"{value}"' in SRC, name
    size = re.search(r"MODEL_BYTES = (\d+)L;", llm).group(1)
    assert f"{size}L, BONSAI_SHA256" in SRC


def test_aitherbits_4b_v3_omni_row_and_awzeal_builder() -> None:
    assert 'OMNI_ID = "aitherbits-4b-v3-omni"' in SRC
    assert 'OMNI_FILE = "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf"' in SRC
    assert "OMNI_BYTES = 1502550848L" in SRC
    assert "475215361d12bd5661977426f3c5d2839916cee3aab791e8cc64036e645d3125" in SRC
    assert '"PTQ2_A32", true, false,' in SRC
    assert "static boolean offerable(String id, boolean hasAwzealEngine)" in SRC

    builder = (HERE.parent / "build_awzeal.py").read_text(encoding="utf-8")
    assert "-Wl,-z,max-page-size=16384" in builder
    assert "libawzeal_bonsai.so" in builder
    assert "libawzeal_vulkan.so" in builder

