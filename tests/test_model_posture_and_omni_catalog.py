"""Tests for standalone awzeal-model-posture routes, port 10000 discovery, and AitherBits-4B-v3-Omni catalogs."""

from __future__ import annotations

import importlib.util
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

from adk import aithercore_local, default_stack, local_inference
from adk.commands import pool
from adk.models import mirror

ROOT = Path(__file__).resolve().parent.parent


def _load_module(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_local_inference_and_default_stack_probe_awnix_port_10000() -> None:
    assert local_inference.SELFHOST_PORTS[:4] == (8126, 8124, 8125, 8098)
    assert 10000 in local_inference.SELFHOST_PORTS
    assert any(
        ep.port == 10000 and ep.base_url == "http://127.0.0.1:10000"
        for ep in default_stack.DEFAULT_INFERENCE_ENDPOINTS
    )


def test_aithercore_local_pool_and_mirror_have_aitherbits_4b_v3_omni() -> None:
    omni_sha = "475215361d12bd5661977426f3c5d2839916cee3aab791e8cc64036e645d3125"
    assert aithercore_local.select_aithercore_tier(8.0, "aither-bits-omni")["preset"] == "aitherbits-4b-omni"
    assert aithercore_local.select_aithercore_tier(8.0, "skydive-4b-omni")["preset"] == "aitherbits-4b-omni"
    assert aithercore_local.select_aithercore_tier(32.0, "zeal-engineer")["preset"] == "aitherzeal-35b-engineer"
    assert aithercore_local.TIERS["aitherbits-4b-omni"]["gguf"] == "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf"

    p_omni = pool.MODEL_CATALOG["aitherbits-4b-v3-omni"]
    assert p_omni.sha256 == omni_sha
    assert p_omni.size_bytes == 1502550848
    assert p_omni.size_mb in (1433, 1956)
    assert "aithercore-3b-mixed" in pool.MODEL_CATALOG
    assert "aithercore-8b-mixed" in pool.MODEL_CATALOG

    m_omni = mirror.CATALOG["AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf"]
    assert m_omni.sha256 == omni_sha
    assert m_omni.approx_size_bytes == 1_502_550_848
    assert "AitherCore-14B-Hadamard-Mixed.gguf" in mirror.CATALOG
    assert "AitherZeal-35B-Engineer-v1-Mixed.gguf" in mirror.CATALOG


def test_standalone_awzeal_model_posture_fallback(tmp_path: Path, monkeypatch) -> None:
    mpr = _load_module("adk/harnesses/model_posture_routes.py", "_test_mpr_standalone")
    fake = tmp_path / "awzeal-model-posture"
    fake.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent(
            """\
            import json, sys
            args = sys.argv[1:]
            cmd = args[0]
            if cmd == "auto":
                doc = {
                    "recommended": "skydive-4b-omni",
                    "current": "aithercore-8b",
                    "reason": "12 GiB VRAM detected",
                    "hardware": {"gpu_name": "RTX 5070", "vram_total_mb": 12288, "ram_total_gb": 32},
                    "gpu_lease_active": False,
                }
                if "--apply" in args:
                    doc["applied"] = "--dry-run" not in args
                    doc["dry_run"] = "--dry-run" in args
                    doc["apply_output"] = "switched to skydive-4b-omni"
                print(json.dumps(doc))
                sys.exit(0)
            if cmd == "set":
                name = args[1]
                dry = "--dry-run" in args
                print(f"awzeal-model-posture: switched to {name} (dry_run={dry})")
                sys.exit(0)
            sys.exit(2)
            """
        ),
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)

    monkeypatch.setattr(mpr, "find_tool", lambda: None)
    monkeypatch.setattr(mpr, "find_awzeal_posture_tool", lambda: fake)

    st = mpr.run_status()
    assert st["ok"] is True, st
    assert st["backend"] == "awzeal-model-posture"
    assert st["status"]["active"] == "aithercore-8b"
    assert "skydive-4b-omni" in st["status"]["available_postures"]

    pl = mpr.run_plan("skydive-4b-omni")
    assert pl["ok"] is True
    assert pl["plan"]["posture"] == "skydive-4b-omni"
    assert pl["plan"]["fit"]["ok"] is True

    pl_bad = mpr.run_plan("totally-fake-posture")
    assert pl_bad["ok"] is False
    assert "unknown posture" in pl_bad["error"]

    u_dry = mpr.run_use("skydive-4b-omni", dry_run=True)
    assert u_dry["ok"] is True
    assert u_dry["dry_run"] is True
    assert u_dry["applied"] is False

    u_auto = mpr.run_use("auto", dry_run=False)
    assert u_auto["ok"] is True
    assert u_auto["applied"] is True
    assert u_auto["posture"] == "skydive-4b-omni"

    assert "awnix0" in mpr.SKIP_HOSTS
    assert "optiplex" in mpr.SKIP_HOSTS


def test_android_build_awzeal_dry_run() -> None:
    script = ROOT / "android" / "aither" / "build_awzeal.py"
    res = subprocess.run(
        [sys.executable, str(script), "--dry-run"],
        capture_output=True,
        text=True,
        check=True,
    )
    out = res.stdout
    assert "libawzeal_bonsai.so" in out
    assert "libawzeal_vulkan.so" in out
    assert "-Wl,-z,max-page-size=16384" in out
    assert "-march=armv8.2-a+dotprod+fp16" in out
