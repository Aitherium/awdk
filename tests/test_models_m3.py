"""M3.4 tests: 5-family Aither model catalog, local GGUF auto-discovery, and aitherkvcache (tq2) setup."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from adk.commands import pool
from adk.hardware_probe import SystemInfo
from adk.llm import LLMRouter, _EFFORT_MODELS, onboarding
from adk.models import catalogue, cli as models_cli, fit as models_fit, mirror, serve


def test_five_family_catalog_entries_and_presets():
    cat = catalogue.load()
    models = cat["models"]
    expected = (
        "aitherbits-4b-v3-omni",
        "aitherbits-4b-v2",
        "aithercore-3b-mixed",
        "aithercore-3b-ptq2",
        "aithercore-8b-mixed",
        "aithercore-8b-ptq2",
        "aithercore-14b-mixed",
        "aithercore-14b-ptq2",
        "aitherzeal-35b-v2-lb2",
        "aitherzeal-35b-v2-128e",
        "aitherzeal-35b-v2.1",
        "aitherzeal-35b-v2",
        "aitherzeal-35b-engineer-mixed",
        "aithergale-95b-mixedv3",
        "aithergale-95b-ptq1",
        "aitherapex-284b",
        "aitherapex-552b",
    )
    for mid in expected:
        assert mid in models, f"missing catalog model: {mid}"
        entry = models[mid]
        assert catalogue.licence_verdict(entry).allowed is True, mid
        assert entry.get("kv_quant") == "tq2", mid
        assert int(entry.get("max_ctx") or 0) >= 131072, mid

    # Orchestrator-v2 alias resolves to aitherzeal-35b-v2
    resolved = catalogue.resolve_model(cat, "Orchestrator-v2")
    assert resolved is not None and resolved["id"] == "aitherzeal-35b-v2"

    # Presets prioritize 5-family Aither models rather than bonsai2-*
    for pname in ("flagship", "assistant", "engineer", "private"):
        order = cat["presets"][pname]["order"]
        assert not any(m.startswith("bonsai2-") for m in order), (pname, order)
    assert "aithercore-14b-mixed" in cat["presets"]["flagship"]["order"]
    assert "aitherapex-552b" in cat["presets"]["flagship"]["order"]


def test_discover_local_ggufs_scans_awnix_and_excludes_companions(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_MODEL_DIRS", raising=False)

    awnix_dir = tmp_path / ".local" / "share" / "awnix" / "models"
    aither_dir = tmp_path / ".aither" / "models"
    awnix_dir.mkdir(parents=True)
    aither_dir.mkdir(parents=True)

    # Recognized 5-family weights
    core8 = awnix_dir / "AitherCore-8B-Hadamard-Mixed.gguf"
    core8.write_bytes(b"GGUF" + b"\x00" * 4096)
    bits3 = aither_dir / "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf"
    bits3.write_bytes(b"GGUF" + b"\x00" * 2048)
    # Unrecognized custom weight
    custom = awnix_dir / "custom-research-7b.gguf"
    custom.write_bytes(b"GGUF" + b"\x00" * 1024)

    # Companion attachments + symlinks + non-GGUFs that MUST be excluded
    (awnix_dir / "mmproj-Qwen4-35B-A3B-Q8_0.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    (awnix_dir / "current-mmproj.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    (awnix_dir / "AitherBits-4B-v3-Omni-AudioVision-LoRA.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    (awnix_dir / "AitherCore-14B-Mixed-8Expert-MoLoRA-Router.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    (awnix_dir / "AitherCore-14B-Spine-v2-Rank64-Delta.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    (awnix_dir / "AitherBits-4B-v3-WhisperBase-AudioProj.audioproj.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    (awnix_dir / "AitherZeal-35B-v2-MTP-v2-blk40-1207-PTQ1_0.mtp.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    (awnix_dir / "whisper-small-q8_0.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    (awnix_dir / "aither-voice.onnx").write_bytes(b"ONNX")
    (awnix_dir / "current.gguf").symlink_to(core8)
    # Spine v2.1 + MolmoWeb2 should both be recognized!
    spine = awnix_dir / "AitherCore-14B-Spine-v2.1-Hadamard-Mixed.gguf"
    spine.write_bytes(b"GGUF" + b"\x00" * 2048)
    molmo = awnix_dir / "AitherBits-2B-MolmoWeb2-Hadamard-PTQ2_A32.gguf"
    molmo.write_bytes(b"GGUF" + b"\x00" * 1024)

    cat = catalogue.load()
    discovered = catalogue.discover_local_ggufs(cat)
    files = {d["file"]: d for d in discovered}

    assert set(files) == {
        "AitherCore-8B-Hadamard-Mixed.gguf",
        "AitherCore-14B-Spine-v2.1-Hadamard-Mixed.gguf",
        "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf",
        "AitherBits-2B-MolmoWeb2-Hadamard-PTQ2_A32.gguf",
        "custom-research-7b.gguf",
    }
    assert files["AitherCore-8B-Hadamard-Mixed.gguf"]["catalog_id"] == "aithercore-8b-mixed"
    assert files["AitherCore-8B-Hadamard-Mixed.gguf"]["family"] == "AitherCore"
    assert files["AitherCore-14B-Spine-v2.1-Hadamard-Mixed.gguf"]["catalog_id"] == "aithercore-14b-spine-v2.1-mixed"
    assert files["AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf"]["catalog_id"] == "aitherbits-4b-v3-omni"
    assert files["AitherBits-2B-MolmoWeb2-Hadamard-PTQ2_A32.gguf"]["catalog_id"] == "aitherbits-2b-molmoweb2"
    assert files["custom-research-7b.gguf"]["recognized"] is False
    assert files["custom-research-7b.gguf"]["size_bytes"] == 1028


def test_tq2_kv_cache_sizing_and_fit_matrix_on_disk(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_MODEL_DIRS", raising=False)

    awnix_dir = tmp_path / ".local" / "share" / "awnix" / "models"
    awnix_dir.mkdir(parents=True)
    (awnix_dir / "AitherCore-8B-Hadamard-Mixed.gguf").write_bytes(b"GGUF" + b"\x00" * 4096)
    (awnix_dir / "AitherZeal-35B-v2-PTQ1_0-MoTE.gguf").write_bytes(b"GGUF" + b"\x00" * 4096)

    # tq2 yields ~7-8x smaller KV cache than fp16
    assert catalogue.kv_cache_mb(131072, kv_quant="tq2") * 6 < catalogue.kv_cache_mb(131072, kv_quant="fp16")
    assert models_fit.kv_cache_gb(131072, kv_quant="tq2") < 2.0

    cat = catalogue.load()
    matrix = catalogue.fit_matrix(cat, vram_mb=12288, ram_mb=32768, free_disk_mb=60000)
    by_id = {r["id"]: r for r in matrix["models"]}
    assert by_id["aithercore-8b-mixed"]["on_disk"] is True
    assert by_id["aithercore-8b-mixed"]["kv_quant"] == "tq2"
    assert by_id["aithercore-8b-mixed"]["recommended_ctx"] >= 131072
    assert by_id["aitherzeal-35b-v2"]["recommended_ctx"] >= 131072

    # fit_models also surfaces on_disk and tq2 max_ctx
    sys_info = SystemInfo(cpu_cores=8, gpu_vendor="nvidia", gpu_name="RTX 5090", gpu_vram_mb=32768, ram_gb=64.0)
    fits = models_fit.fit_models(sys_info, mirror.CATALOG)
    zeal_fit = next(f for f in fits if f.filename == "AitherZeal-35B-v2-PTQ1_0-MoTE.gguf")
    assert zeal_fit.on_disk is True
    assert zeal_fit.kv_quant == "fp16"
    assert zeal_fit.max_ctx == 131072


def test_models_setup_dry_run_and_apply_isolated_home(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_MODEL_DIRS", raising=False)
    monkeypatch.setattr("adk.models.cli._hardware", lambda _args: _fake_hw(vram=0, ram=16384))

    awnix_dir = tmp_path / ".local" / "share" / "awnix" / "models"
    awnix_dir.mkdir(parents=True)
    (awnix_dir / "AitherCore-8B-Hadamard-Mixed.gguf").write_bytes(b"GGUF" + b"\x00" * 4096)

    # Dry-run writes zero files and prints fp16 default + 131072 ctx (N51)
    rc = models_cli.main(["setup", "--dry-run", "--json"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["dry_run"] is True
    assert doc["kv_quant"] == "fp16"
    assert doc["ctx"] == 131072
    assert doc["model"] == "aithercore-8b-mixed"
    assert doc["on_disk"] is True
    assert "--kv-quant" in doc["aitherkvcache"]["args"]
    assert not (tmp_path / ".aither" / "config.json").exists()

    # Live setup (non-dry-run) writes config.json and active-model.json
    rc2 = models_cli.main(["setup", "--json"])
    assert rc2 == 0
    doc2 = json.loads(capsys.readouterr().out)
    assert doc2["dry_run"] is False
    cfg_path = tmp_path / ".aither" / "config.json"
    assert cfg_path.is_file()
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["local_model_id"] == "aithercore-8b-mixed"
    assert saved["kv_quant"] == "fp16"
    assert saved["context_length"] == 131072


def test_models_list_and_use_find_awnix_models(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_BONSAI_ROOT", str(tmp_path / "bonsai"))
    monkeypatch.delenv("AITHER_MODEL_DIRS", raising=False)

    awnix_dir = tmp_path / ".local" / "share" / "awnix" / "models"
    awnix_dir.mkdir(parents=True)
    gguf = awnix_dir / "AitherCore-3B-Hadamard-Mixed.gguf"
    with gguf.open("wb") as fh:
        fh.write(b"GGUF")
        fh.truncate(1897942592)

    assert models_cli.main(["list", "--budget-mb", "8192", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    by_id = {r["id"]: r for r in listed["models"]}
    assert by_id["aithercore-3b-mixed"]["on_disk"] is True
    assert by_id["aithercore-3b-mixed"]["local_path"] == str(gguf)

    import adk.config

    saved = {}
    monkeypatch.setattr(adk.config, "save_saved_config", lambda d, *a, **k: saved.update(d))
    assert models_cli.main(["use", "aithercore-3b-mixed", "--no-start"]) == 0
    assert saved["local_model_id"] == "aithercore-3b-mixed"
    state = json.loads(serve.active_model_state_path().read_text(encoding="utf-8"))
    assert state["id"] == "aithercore-3b-mixed"
    assert state["kv_quant"] == "fp16"
    assert state["max_ctx"] == 32768


def test_serve_omni_and_pool_and_llm_defaults():
    argv = serve.omni_server_args(Path("/models/AitherCore-8B-Hadamard-Mixed.gguf"))
    assert "--kv-quant" in argv
    assert argv[argv.index("--kv-quant") + 1] == "fp16"
    assert argv[argv.index("--ctx") + 1] == "131072"

    cfg = serve.omni_backend_config("aithercore-8b-mixed")
    assert cfg["default_model"] == "aithercore-8b-mixed"
    assert cfg["kv_quant"] == "fp16"
    assert cfg["context_length"] == 131072

    assert pool.DEFAULT_CTX == 131072
    assert "aithercore-14b-mixed" in pool.MODEL_CATALOG
    assert "aitherzeal-35b-v2" in pool.MODEL_CATALOG

    assert "adk models setup --kv-quant tq2" in onboarding.guide("awzeal")
    assert onboarding.MODEL_HINTS["aithercore"] == "awzeal"
    assert onboarding.MODEL_HINTS["bonsai"] == "awzeal"

    assert _EFFORT_MODELS["dual"]["small"] == "aitherbits-4b-v3-omni"
    assert _EFFORT_MODELS["local-bridge"]["large"] == "aitherzeal-35b-v2"
    # Legacy compat aliases stay intact
    router = LLMRouter(config=None)
    assert router._COMPAT_MODELS["bonsai"] == "bonsai-selfhost"
    assert router._COMPAT_MODELS["bonsai-local"] == "bonsai-27b"


def test_pool_hub_auto_dry_run_emits_tq2(capsys):
    args = argparse.Namespace(
        peers="100.64.0.10:50052",
        model="auto",
        port=8080,
        ctx=pool.DEFAULT_CTX,
        kv_quant="tq2",
        local_only=False,
        dry_run=True,
    )
    rc = pool.cmd_pool_hub(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["kv_quant"] == "tq2"
    assert out["ctx"] == 131072


def _fake_hw(*, vram: int, ram: int):
    from adk.models import probe

    return probe.Hardware("ram" if vram <= 0 else "nvidia", vram or ram, "mock", ram)


@pytest.mark.parametrize("ram_mb,expected", [
    (4096, "bonsai2-4b"),
    (8192, "aithercore-8b-mixed"),
    (16384, "bonsai2.5-27b"),
    (32768, "bonsai2.5-27b"),
])
def test_models_recommend_cpu_prefers_verified_tool_capable_model(ram_mb, expected, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_MODEL_DIRS", raising=False)
    monkeypatch.setenv("AITHER_AWZEAL_AVAILABLE", "1")
    cat = catalogue.load()
    assert catalogue.recommend_aither(cat, ram_mb, cpu_only=True) == expected

    monkeypatch.setattr("adk.models.cli._hardware", lambda _args: _fake_hw(vram=0, ram=ram_mb))
    assert models_cli.main(["recommend", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["recommended"] == expected
    assert doc["aither_recommended"] == expected
    assert doc["choices"][0]["id"] == expected


def test_quickstart_local_bonsai_branch_defaults_to_bonsai2_27b_and_honors_dry_run(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, patch
    from adk.cli import cmd_quickstart_local

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_BONSAI_MODEL", raising=False)

    seen_models: list[str] = []
    saved_configs: list[dict] = []

    def fake_bonsai_local(b_args):
        seen_models.append(getattr(b_args, "model", ""))
        return 0

    fake_accel = MagicMock(
        os_family="linux", arch="x64", kind="cpu", name="CPU", vram_gb=0.0, ram_gb=16.0, notes=[]
    )
    args = argparse.Namespace(backend="bonsai", model=None, port=8090, dry_run=True, api_key=None)
    with patch("adk.llamacpp_setup.detect_accel", return_value=fake_accel), \
         patch("adk.local_backends.pick_backend", return_value="bonsai"), \
         patch("adk.local_backends.docker_available", return_value=True), \
         patch("adk.local_model_server.find_local_model_server", return_value=None), \
         patch("adk.cli.cmd_bonsai_local", side_effect=fake_bonsai_local), \
         patch("adk.cli.save_saved_config", side_effect=lambda d, *a, **k: saved_configs.append(d)):
        rc = cmd_quickstart_local(args)

    assert rc == 0
    assert seen_models == [""]
    assert saved_configs == []
    assert not (tmp_path / ".aither" / "config.json").exists()

    # Non-dry-run explicit --model propagates cleanly
    args_live = argparse.Namespace(
        backend="bonsai", model="ling-tiny-8b", port=8090, dry_run=False, api_key=None
    )
    with patch("adk.llamacpp_setup.detect_accel", return_value=fake_accel), \
         patch("adk.local_backends.pick_backend", return_value="bonsai"), \
         patch("adk.local_backends.docker_available", return_value=True), \
         patch("adk.local_model_server.find_local_model_server", return_value=None), \
         patch("adk.cli.cmd_bonsai_local", side_effect=fake_bonsai_local), \
         patch("adk.llamacpp_setup.smoke_test", return_value=True), \
         patch("adk.cli.save_saved_config", side_effect=lambda d, *a, **k: saved_configs.append(d)):
        rc2 = cmd_quickstart_local(args_live)

    assert rc2 == 0
    assert seen_models == ["", "ling-tiny-8b"]
    assert saved_configs[0]["inference_model"] == "ling-tiny-8b"
    assert saved_configs[0]["default_model"] == "ling-tiny-8b"


def test_models_setup_and_use_reject_negative_ctx_and_corrupt_gguf_safe(
    tmp_path: Path, monkeypatch, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path))
    gguf_dir = tmp_path / "models"
    gguf_dir.mkdir(parents=True)
    (gguf_dir / "empty.gguf").write_bytes(b"")
    (gguf_dir / "corrupt.gguf").write_bytes(b"\x00\xffCORRUPT")

    rc_setup = models_cli.main(["setup", "--dry-run", "--ctx", "-1", "--json"])
    assert rc_setup == 2
    assert "--ctx" in capsys.readouterr().err

    rc_use = models_cli.main(["use", "aitherbits-4b-v3-omni", "--ctx", "-5", "--no-start"])
    assert rc_use == 2
    assert "--ctx" in capsys.readouterr().err

    rc_list = models_cli.main(["list", "--dir", str(gguf_dir), "--json"])
    assert rc_list == 0
    doc = json.loads(capsys.readouterr().out)
    assert isinstance(doc.get("models"), list)
    assert len(doc.get("local_ggufs") or []) == 2

