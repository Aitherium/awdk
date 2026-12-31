"""Round 4/5 fixes: orchestrator licence/RAM, awzeal-core CPU engine, coherent CPU fit."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from adk.models import catalogue, probe, serve
from adk.models import cli as models_cli

REPO_ROOT = Path(__file__).resolve().parents[2]


# ── Fix 1: N26 + N32 + N33 (orchestrator-q4 & orchestrator-v18-q4) ──────────


def test_orchestrator_q4_fails_closed_under_nvidia_research_licence(capsys):
    cat = catalogue.load()
    q4 = catalogue.get(cat, "orchestrator-q4")
    assert q4["file"] == "aither-orchestrator-Q4_K_M.gguf"
    assert q4["size_bytes"] == 5_027_783_808
    assert q4["licence_id"] == "nemotron-orchestrator-8b"
    assert q4["licence"]["record"] == "nemotron-orchestrator-8b"
    assert q4["licence"]["commercial_ok"] is False
    assert q4["licence"]["redistribution_ok"] is False
    assert q4["min_ram_mb"] == 11264
    assert q4["supports_tools"] is True

    verdict = catalogue.licence_verdict(q4)
    assert verdict.allowed is False
    assert "redistribution_ok: false" in verdict.reason
    assert catalogue.is_pullable(q4) is False

    for verb in ("pull", "use"):
        assert models_cli.main([verb, "orchestrator-q4"]) == 1
        err = capsys.readouterr().err
        assert "redistribution_ok: false" in err


def test_orchestrator_v18_q4_is_pullable_verified_and_honest(capsys, monkeypatch):
    cat = catalogue.load()
    v18 = catalogue.get(cat, "orchestrator-v18-q4")
    assert v18["file"] == "aither-orchestrator-v18-Q4_K_M.gguf"
    assert v18["size_bytes"] == 5_027_783_520
    assert v18["sha256"] == "8a99577cd97222294d88e5957c4151adc114f59937b84866a6f4e1e2ac0a2d52"
    assert v18["parts"] == 3 and v18["join"] is True
    assert len(v18["urls"]) == 3
    assert all("fleet-orchestrator-v18-q4/" in u for u in v18["urls"])
    assert v18["licence_id"] == "aither-orchestrator"
    assert v18["licence"]["redistribution_ok"] is True
    assert v18["licence"]["commercial_ok"] is True
    assert v18["min_ram_mb"] == 11264
    assert v18["supports_tools"] is True
    assert catalogue.is_pullable(v18) is True

    orch_q8 = catalogue.get(cat, "orchestrator")
    assert orch_q8["supports_tools"] is True
    assert orch_q8["min_ram_mb"] == 11264

    hw = probe.Hardware("ram", 16384, "mock-cpu", 16384)
    monkeypatch.setattr("adk.models.cli._hardware", lambda _args: hw)
    assert models_cli.main(["info", "orchestrator-v18-q4"]) == 0
    out = capsys.readouterr().out
    assert "11.0 GB" in out
    assert "Capabilities: tools" in out
    assert "chat-only" not in out


def test_catalogue_awnode_copy_in_sync_and_beyond_ladder_pinned():
    adk_cat = REPO_ROOT / "awdk" / "adk" / "data" / "models_catalogue.json"
    if not adk_cat.is_file():
        adk_cat = Path(__file__).resolve().parent.parent / "adk" / "data" / "models_catalogue.json"
    awnode_cat = (
        REPO_ROOT / "AitherOS" / "apps" / "awnode" / "connector" / "catalogue"
        / "models_catalogue.json"
    )
    if awnode_cat.is_file():
        assert adk_cat.read_bytes() == awnode_cat.read_bytes()
    doc = json.loads(adk_cat.read_text(encoding="utf-8"))
    assert [e["id"] for e in doc["beyond_ladder"]] == ["gemma4-12b"]


# ── Fix 2: N11 + N27 (native awzeal-core CPU engine in serve.py) ────────────


@pytest.mark.parametrize(
    "mid,expected",
    [
        ("aithercore-8b-mixed", True),
        ("aithercore-14b-spine-v2.1-mixed", True),
        ("aitherbits-4b-v2", True),
        ("aitherbits-4b-v3-omni", True),
        ("aitherzeal-35b-v2", True),
        ("aithergale-95b-ptq1", True),
        ("aitherapex-552b", True),
        ("bonsai2-4b", False),
        ("bonsai2-27b", False),
        ("orchestrator-v18-q4", False),
        ("aither-code-embed", False),
    ],
)
def test_requires_awzeal_core_classification(mid, expected):
    cat = catalogue.load()
    m = catalogue.get(cat, mid)
    assert serve.requires_awzeal_core(m, Path(m["file"])) is expected


def test_requires_awzeal_core_matches_unlabeled_hadamard_and_ptq1_files():
    assert serve.requires_awzeal_core(
        {"id": "custom-hadamard", "role": "chat", "runtime": "llama.cpp"},
        Path("Custom-8B-Hadamard-Mixed.gguf"),
    )
    assert serve.requires_awzeal_core(
        {"id": "custom-mote", "role": "chat", "runtime": "llama.cpp"},
        Path("Custom-35B-PTQ1_0-MoTE.gguf"),
    )


def _make_fake_awzeal_core(base: Path) -> tuple[Path, Path]:
    serve_py = base / "python" / "awzeal_serve.py"
    lib_so = base / "build" / "libawzeal_bonsai.so"
    serve_py.parent.mkdir(parents=True, exist_ok=True)
    lib_so.parent.mkdir(parents=True, exist_ok=True)
    serve_py.write_text("# mock awzeal_serve\n", encoding="utf-8")
    lib_so.write_bytes(b"\x7fELF")
    return serve_py, lib_so


def test_start_launches_awzeal_core_and_never_llama_server(tmp_path, monkeypatch):
    cat = catalogue.load()
    core_dir = tmp_path / "awzeal-core"
    serve_py, lib_so = _make_fake_awzeal_core(core_dir)
    monkeypatch.setenv("AITHER_AWZEAL_CORE_DIR", str(core_dir))

    root = tmp_path / "bonsai"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "llama-server").write_bytes(b"#!/bin/sh\n")
    gguf = root / "models" / "AitherCore-8B-Hadamard-Mixed.gguf"
    gguf.parent.mkdir(parents=True)
    gguf.write_bytes(b"GGUF")

    spawned: list[list[str]] = []

    class FakeProc:
        pid = 4242

        def poll(self):
            return None

    def fake_popen(cmd, **_kw):
        spawned.append(list(cmd))
        return FakeProc()

    monkeypatch.setattr(serve.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(serve, "has_nvidia_gpu", lambda: False)
    monkeypatch.setattr(serve, "_answers", lambda _port, *_a, **_k: False)
    monkeypatch.setattr(serve, "_healthy", lambda _port: True)

    model = catalogue.get(cat, "aithercore-8b-mixed")
    pid = serve.start(model, gguf, 8080, root=root, say=lambda _s: None)
    assert pid == 4242
    assert len(spawned) == 1
    cmd = spawned[0]
    assert cmd == [
        sys.executable,
        str(serve_py),
        "--model",
        str(gguf),
        "--lib",
        str(lib_so),
        "--host",
        "127.0.0.1",
        "--port",
        "8080",
        "--ctx",
        "8192",
        "--slots",
        "1",
        "--kv-quant",
        "fp16",
        "--threads",
        str(serve.default_cpu_threads()),
        "--alias",
        "aithercore-8b-mixed",
    ]
    assert "llama-server" not in " ".join(cmd)

    cfg = serve.backend_config(model, 8080)
    assert cfg == {
        "default_backend": "vllm",
        "inference_url": "http://127.0.0.1:8080/v1",
        "default_model": "aithercore-8b-mixed",
        "local_model_id": "aithercore-8b-mixed",
    }

    # Standard llama.cpp models keep the installer bonsai-selfhost alias
    orch_cfg = serve.backend_config(catalogue.get(cat, "orchestrator-v18-q4"), 8080)
    assert orch_cfg["default_model"] == serve.CHAT_ALIAS


def test_awzeal_core_auto_bootstrap_clones_and_builds(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_AWZEAL_CORE_DIR", raising=False)
    monkeypatch.delenv("AITHER_OFFLINE", raising=False)

    calls: list[list[str]] = []
    target = tmp_path / ".aither" / "awzeal-core"

    def fake_which(name: str):
        return f"/usr/bin/{name}" if name in ("git", "make", "gcc") else None

    def fake_run(cmd, **_kw):
        calls.append(list(cmd))
        if cmd[:2] == ["git", "clone"]:
            target.mkdir(parents=True, exist_ok=True)
            (target / "Makefile").write_text("cpu:\n\t@true\n", encoding="utf-8")
            (target / "python").mkdir(exist_ok=True)
            (target / "python" / "awzeal_serve.py").write_text("# ok\n", encoding="utf-8")
        elif cmd[:1] == ["make"]:
            (target / "build").mkdir(exist_ok=True)
            (target / "build" / "libawzeal_bonsai.so").write_bytes(b"\x7fELF")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(serve.shutil, "which", fake_which)
    monkeypatch.setattr(serve.subprocess, "run", fake_run)

    notes: list[str] = []
    serve_py, lib_so = serve.ensure_awzeal_core(say=notes.append)
    assert serve_py == target / "python" / "awzeal_serve.py"
    assert lib_so == target / "build" / "libawzeal_bonsai.so"
    assert calls[0] == ["git", "clone", "--depth", "1", serve.AWZEAL_CORE_REPO_URL, str(target)]
    assert ["make", "-C", str(target), "cpu"] in calls
    assert any("bootstrapping awzeal-core" in line for line in notes)


@pytest.mark.parametrize("mode", ["offline", "no_compiler"])
def test_awzeal_core_missing_prints_two_line_instructions_and_never_falls_back(
    mode, tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_AWZEAL_CORE_DIR", raising=False)

    root = tmp_path / "bonsai"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "llama-server").write_bytes(b"#!/bin/sh\n")
    gguf = root / "models" / "AitherBits-4B-v2-Qwen35-PTQ1_0.gguf"
    gguf.parent.mkdir(parents=True)
    gguf.write_bytes(b"GGUF")

    if mode == "offline":
        monkeypatch.setenv("AITHER_OFFLINE", "1")
    else:
        monkeypatch.delenv("AITHER_OFFLINE", raising=False)
        monkeypatch.setattr(serve.shutil, "which", lambda _n: None)

    def boom(*_a, **_k):
        raise AssertionError("incompatible llama-server must never be launched")

    monkeypatch.setattr(serve.subprocess, "Popen", boom)

    cat = catalogue.load()
    model = catalogue.get(cat, "aitherbits-4b-v2")
    with pytest.raises(serve.ServeError) as exc_info:
        serve.start(model, gguf, 8080, root=root, say=lambda _s: None)
    msg = str(exc_info.value)
    assert "git clone --depth 1 https://github.com/Aitherium/awzeal-core" in msg
    assert "make -C" in msg and "cpu" in msg
    assert "llama-server" in msg


# ── Fix 3: #12 (Coherent CPU recommendations & honest RAM figures) ──────────


def test_honest_cpu_ram_floors_for_orchestrator_aithercore_and_bonsai2():
    cat = catalogue.load()
    orch = catalogue.get(cat, "orchestrator-v18-q4")
    core8 = catalogue.get(cat, "aithercore-8b-mixed")
    b4 = catalogue.get(cat, "bonsai2-4b")

    assert catalogue.floor_mb(cat, orch, cpu_only=True) == 11264
    assert catalogue.fits(cat, orch, 8192, cpu_only=True) is False
    assert catalogue.fits(cat, orch, 12288, cpu_only=True) is True

    assert 4096 < catalogue.floor_mb(cat, core8, cpu_only=True) <= 4608
    assert catalogue.fits(cat, core8, 4096, cpu_only=True) is False
    assert catalogue.fits(cat, core8, 8192, cpu_only=True) is True

    assert catalogue.floor_mb(cat, b4, cpu_only=True) == 3072
    assert catalogue.fits(cat, b4, 2048, cpu_only=True) is False
    assert catalogue.fits(cat, b4, 4096, cpu_only=True) is True


def test_coherent_cpu_recommend_and_fit_without_awzeal(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_AWZEAL_AVAILABLE", "0")
    monkeypatch.delenv("AITHER_MODEL_DIRS", raising=False)
    monkeypatch.setattr(catalogue, "_free_disk_mb", lambda _path=None: 102400)
    hw = probe.Hardware("ram", 16384, "mock-cpu", 16384)
    monkeypatch.setattr("adk.models.cli._hardware", lambda _args: hw)

    assert models_cli.main(["recommend", "--json"]) == 0
    rec_doc = json.loads(capsys.readouterr().out)
    assert models_cli.main(["fit", "--disk-gb", "100", "--json"]) == 0
    fit_doc = json.loads(capsys.readouterr().out)

    assert rec_doc["recommended"] == "bonsai2-4b"
    assert fit_doc["cpu_recommended"] == rec_doc["recommended"]
    assert fit_doc["cpu_next_command"] == "adk models pull bonsai2-4b && adk models use bonsai2-4b"
    assert rec_doc["cpu_tool_guidance"]["llamacpp_alternative"] == "orchestrator-v18-q4"
    assert rec_doc["cpu_tool_guidance"]["llamacpp_min_ram_mb"] == 11264
    assert (
        rec_doc["cpu_tool_guidance"]["llamacpp_command"]
        == "adk quickstart-local --backend llamacpp"
    )

    assert models_cli.main(["fit", "--disk-gb", "100"]) == 0
    fit_txt = capsys.readouterr().out
    assert "RAM" in fit_txt
    assert "CPU-ready pick: bonsai2-4b (3.0 GB RAM, prism-llama.cpp)" in fit_txt
    assert "adk models pull bonsai2-4b && adk models use bonsai2-4b" in fit_txt
    assert "orchestrator-v18-q4 (needs 11.0 GB RAM)" in fit_txt


def test_coherent_cpu_recommend_and_fit_detects_built_awzeal_core(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_AWZEAL_AVAILABLE", raising=False)
    monkeypatch.delenv("AITHER_MODEL_DIRS", raising=False)
    core_dir = tmp_path / ".aither" / "awzeal-core"
    _make_fake_awzeal_core(core_dir)
    monkeypatch.setenv("AITHER_AWZEAL_CORE_DIR", str(core_dir))
    monkeypatch.setattr(catalogue, "_free_disk_mb", lambda _path=None: 102400)
    hw = probe.Hardware("ram", 8192, "mock-cpu", 8192)
    monkeypatch.setattr("adk.models.cli._hardware", lambda _args: hw)

    assert catalogue.awzeal_runtime_available() is True

    assert models_cli.main(["recommend", "--json"]) == 0
    rec_doc = json.loads(capsys.readouterr().out)
    assert models_cli.main(["fit", "--disk-gb", "100", "--json"]) == 0
    fit_doc = json.loads(capsys.readouterr().out)

    assert rec_doc["recommended"] == "aithercore-8b-mixed"
    assert fit_doc["cpu_recommended"] == "aithercore-8b-mixed"
    assert (
        fit_doc["cpu_next_command"]
        == "adk models pull aithercore-8b-mixed && adk models use aithercore-8b-mixed"
    )
    # 8 GB RAM is below orchestrator-v18-q4's honest 11.0 GB RAM floor
    assert rec_doc["cpu_tool_guidance"]["llamacpp_alternative"] is None

    # Ensure subprocess.run in serve.py compiles cleanly (no syntax regressions)
    r = subprocess.run(
        [sys.executable, "-m", "py_compile", str(Path(serve.__file__))],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert r.returncode == 0, r.stderr
