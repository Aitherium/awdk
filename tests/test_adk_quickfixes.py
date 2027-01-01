"""Regression tests for the 4 surgical awdk 4.2.8 quickfixes:

1. `adk quickstart-local --dry-run` performs ZERO writes to `~/.aither/config.json`
   (and prints what it would write instead).
2. `adk backend set <provider>` clears stale local `inference_url`,
   `inference_model`, `setup_backend`, `local_model_id`, and stale `default_model`
   so `adk backend status` reflects the chosen backend accurately.
3. `adk backend guide <provider>` contains zero dead `adk ask`, legacy `aither`,
   or nonexistent subcommands — every printed `adk` command parses cleanly.
4. `adk models list` and `adk models fit` include `aitherbits-4b-v3-omni`
   (1.40 GiB / 1,502,550,848 B, SHA-256 verified, Apache-2.0, fast CPU chat +
   CUDA omni — empirically chat-only on CPU while vision/audio require CUDA
   `awzeal-d`), and no-GPU CPU onboarding honestly steers agent tool calling to
   verified CPU tool-capable models (`bonsai2-4b` / `aithercore-8b-mixed`) or
   hosted `mcp.aitherium.com/v1` / BYOK.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

AWDK_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(AWDK_ROOT))

from adk.cli import cmd_backend, cmd_quickstart_local  # noqa: E402
from adk.config import load_saved_config, save_saved_config  # noqa: E402
from adk.llm import onboarding  # noqa: E402
from adk.models import catalogue, cli as models_cli  # noqa: E402

_REAL_LOAD_SAVED_CONFIG = load_saved_config


# ---------------------------------------------------------------------------
# Fix 1: `adk quickstart-local --dry-run` performs ZERO writes
# ---------------------------------------------------------------------------


class TestQuickstartLocalDryRunZeroWrites:
    def test_dry_run_creates_zero_config_files_on_fresh_home(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("HOME", str(tmp_path))
        args = argparse.Namespace(
            backend="llamacpp",
            model=None,
            port=8209,
            dry_run=True,
            api_key=None,
        )
        fake_accel = MagicMock(
            os_family="linux", arch="x64", kind="cpu", name="CPU", vram_gb=0.0, ram_gb=16.0, notes=[]
        )
        fake_res = MagicMock(success=True, port=8209, quant="Q4_K_M", accel=fake_accel)

        with patch("adk.llamacpp_setup.detect_accel", return_value=fake_accel), \
             patch("adk.llamacpp_setup.install", return_value=fake_res):
            rc = cmd_quickstart_local(args)

        assert rc == 0
        cfg_file = tmp_path / ".aither" / "config.json"
        assert not cfg_file.exists(), "dry-run must never create ~/.aither/config.json"
        out = capsys.readouterr().out
        assert "[DRY] Would write to ~/.aither/config.json" in out
        assert "setup_backend: llamacpp" in out
        assert "inference_url: http://localhost:8209/v1" in out
        assert "inference_model: Q4_K_M" in out

    def test_dry_run_does_not_mutate_existing_config(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        cfg_file = tmp_path / ".aither" / "config.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        original = {"default_backend": "gateway", "tenant_id": "t-keep"}
        cfg_file.write_text(json.dumps(original, indent=2), encoding="utf-8")
        before_bytes = cfg_file.read_bytes()

        args = argparse.Namespace(
            backend="llamacpp",
            model=None,
            port=8209,
            dry_run=True,
            api_key=None,
        )
        fake_accel = MagicMock(
            os_family="linux", arch="x64", kind="cpu", name="CPU", vram_gb=0.0, ram_gb=16.0, notes=[]
        )
        fake_res = MagicMock(success=True, port=8209, quant="Q8_0", accel=fake_accel)

        with patch("adk.llamacpp_setup.detect_accel", return_value=fake_accel), \
             patch("adk.llamacpp_setup.install", return_value=fake_res):
            rc = cmd_quickstart_local(args)

        assert rc == 0
        assert cfg_file.read_bytes() == before_bytes
        assert json.loads(cfg_file.read_text(encoding="utf-8")) == original

    def test_dry_run_subprocess_writes_nothing_to_isolated_home(self, tmp_path):
        env = dict(os.environ)
        env["HOME"] = str(tmp_path)
        env["PYTHONPATH"] = str(AWDK_ROOT)
        r = subprocess.run(
            [sys.executable, "-m", "adk.cli", "quickstart-local", "--backend", "llamacpp", "--dry-run"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r.returncode == 0, r.stderr
        assert not (tmp_path / ".aither" / "config.json").exists()
        assert not (tmp_path / ".aither").exists(), (
            f"dry-run created unexpected paths: {list((tmp_path / '.aither').rglob('*'))}"
        )
        assert "[DRY] Would write to ~/.aither/config.json" in r.stdout


# ---------------------------------------------------------------------------
# Fix 2: `adk backend set <provider>` clears stale local keys & accurate status
# ---------------------------------------------------------------------------


class TestBackendSetClearsStaleLocalConfig:
    @pytest.fixture(autouse=True)
    def _use_real_config_loader_in_tmp_home(self, tmp_path, monkeypatch):
        """conftest.py stubs load_saved_config() to {} for default path; restore the real
        loader pointed at tmp_path via HOME so we test actual on-disk config mutations."""
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr("adk.config.load_saved_config", _REAL_LOAD_SAVED_CONFIG)

    @pytest.mark.parametrize("target", ["gateway", "anthropic", "openai", "google-ai-plan", "deepseek"])
    def test_switch_away_from_local_clears_stale_fields(self, tmp_path, monkeypatch, target, capsys):
        monkeypatch.setenv("HOME", str(tmp_path))
        cfg_file = tmp_path / ".aither" / "config.json"
        save_saved_config(
            {
                "setup_backend": "llamacpp",
                "default_backend": "llamacpp",
                "inference_url": "http://127.0.0.1:8209/v1",
                "inference_model": "aithercore-14b-mixed",
                "default_model": "aithercore-14b-mixed",
                "local_model_id": "aithercore-14b-mixed",
                "tenant_id": "t-preserved",
            },
            cfg_file,
        )

        args = argparse.Namespace(
            backend_command="set",
            provider=target,
            api_key=None,
            base_url=None,
            model=None,
        )
        rc = cmd_backend(args)
        assert rc == 0

        saved = load_saved_config(cfg_file)
        assert saved["default_backend"] == target
        assert saved["tenant_id"] == "t-preserved"
        for stale in ("inference_url", "inference_model", "setup_backend", "default_model", "local_model_id"):
            assert stale not in saved, f"{stale} leaked into config.json after `adk backend set {target}`"

    def test_re_running_backend_set_gateway_heals_already_poisoned_config(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        cfg_file = tmp_path / ".aither" / "config.json"
        save_saved_config(
            {
                "default_backend": "gateway",
                "setup_backend": "llamacpp",
                "inference_url": "http://127.0.0.1:8209/v1",
                "inference_model": "aithercore-14b-mixed",
            },
            cfg_file,
        )

        args = argparse.Namespace(
            backend_command="set",
            provider="gateway",
            api_key=None,
            base_url=None,
            model=None,
        )
        assert cmd_backend(args) == 0
        saved = load_saved_config(cfg_file)
        assert saved == {"default_backend": "gateway"}

    def test_explicit_base_url_and_model_are_honored(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        cfg_file = tmp_path / ".aither" / "config.json"
        save_saved_config(
            {
                "setup_backend": "llamacpp",
                "inference_url": "http://127.0.0.1:8209/v1",
                "inference_model": "aithercore-14b-mixed",
            },
            cfg_file,
        )

        args = argparse.Namespace(
            backend_command="set",
            provider="openai",
            api_key="sk-test-key",
            base_url="https://proxy.example.com/v1",
            model="gpt-4o",
        )
        assert cmd_backend(args) == 0
        saved = load_saved_config(cfg_file)
        assert saved["default_backend"] == "openai"
        assert saved["inference_url"] == "https://proxy.example.com/v1"
        assert saved["default_model"] == "gpt-4o"
        assert saved["openai_api_key"] == "sk-test-key"
        assert "setup_backend" not in saved
        assert "inference_model" not in saved

    def test_backend_status_after_set_gateway_probes_gateway_not_8209(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("HOME", str(tmp_path))
        cfg_file = tmp_path / ".aither" / "config.json"
        save_saved_config(
            {
                "setup_backend": "llamacpp",
                "inference_url": "http://127.0.0.1:8209/v1",
                "inference_model": "aithercore-14b-mixed",
            },
            cfg_file,
        )
        assert cmd_backend(argparse.Namespace(
            backend_command="set", provider="gateway", api_key=None, base_url=None, model=None
        )) == 0
        capsys.readouterr()

        probed: list[str] = []

        class _FakeResp:
            status_code = 200

        class _FakeClient:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, headers=None):
                probed.append(url)
                return _FakeResp()

        monkeypatch.setenv("AITHER_API_KEY", "test-gateway-key")
        with patch("httpx.AsyncClient", _FakeClient):
            rc = cmd_backend(argparse.Namespace(backend_command="status"))
        assert rc == 0
        out = capsys.readouterr().out
        assert "Backend:  gateway" in out
        assert "Endpoint: https://mcp.aitherium.com/v1" in out
        assert "127.0.0.1:8209" not in out
        assert "aithercore-14b-mixed" not in out
        assert "Status:   UP (responding)" in out
        assert probed == ["https://mcp.aitherium.com/v1/models"]

    def test_backend_status_anthropic_without_key_reports_cleanly(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.setenv("AITHER_DATA_DIR", str(tmp_path / ".aither"))
        save_saved_config(
            {
                "setup_backend": "llamacpp",
                "inference_url": "http://127.0.0.1:8209/v1",
                "inference_model": "aithercore-14b-mixed",
            }
        )
        assert cmd_backend(argparse.Namespace(
            backend_command="set", provider="anthropic", api_key=None, base_url=None, model=None
        )) == 0
        capsys.readouterr()

        rc = cmd_backend(argparse.Namespace(backend_command="status"))
        assert rc == 0
        out = capsys.readouterr().out
        assert "Backend:  anthropic" in out
        assert "Endpoint: https://api.anthropic.com/v1" in out
        assert "API KEY NOT SET" in out
        assert "ConnectError" not in out
        assert "127.0.0.1:8209" not in out

    def test_backend_set_gateway_subprocess_e2e_clears_stale_config(self, tmp_path):
        cfg_file = tmp_path / ".aither" / "config.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            json.dumps(
                {
                    "setup_backend": "llamacpp",
                    "inference_url": "http://127.0.0.1:8209/v1",
                    "inference_model": "aithercore-14b-mixed",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["HOME"] = str(tmp_path)
        env["PYTHONPATH"] = str(AWDK_ROOT)
        env["ADK_NO_UPDATE_CHECK"] = "1"

        r = subprocess.run(
            [sys.executable, "-m", "adk.cli", "backend", "set", "gateway"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 0, r.stderr
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert saved == {"default_backend": "gateway"}


# ---------------------------------------------------------------------------
# Fix 3: `adk backend guide <provider>` has zero dead `adk ask` / legacy `aither`
# ---------------------------------------------------------------------------


class TestBackendGuideNoDeadCommands:
    def test_no_dead_adk_ask_or_legacy_aither_in_any_provider_guide(self):
        for name in onboarding.PROVIDER_GUIDES:
            text = onboarding.guide(name)
            assert "adk ask" not in text, f"dead `adk ask` found in guide({name!r}):\n{text}"
            assert "adk node " not in text, f"dead `adk node` found in guide({name!r}):\n{text}"
            assert not re.search(r"(?<![A-Za-z0-9_.-])aither\s+register\b", text), (
                f"legacy `aither register` found in guide({name!r}):\n{text}"
            )
            assert "--tier awzeal" not in text, (
                f"invalid `--tier awzeal` found in guide({name!r}):\n{text}"
            )

    def test_anthropic_guide_has_real_commands(self):
        text = onboarding.guide("anthropic")
        assert "adk keys set anthropic" in text
        assert "adk backend set anthropic" in text
        assert "adk backend test" in text
        assert "adk ask" not in text

    def test_every_adk_command_in_provider_guides_is_a_real_subcommand(self):
        """Extract every `adk <subcmd> ...` invocation across all guides and verify its
        command path exists in the real `adk` CLI parser (`--help` exits 0)."""
        adk_cmd_re = re.compile(r"\badk\s+([a-z0-9-]+(?:\s+[a-z0-9-]+)?)")
        # Known 2-level subcommand families whose second word is a subcommand (not a positional arg)
        two_level_parents = {"keys", "backend", "auth", "models", "antigravity"}
        checked: set[tuple[str, ...]] = set()

        for provider in onboarding.PROVIDER_GUIDES:
            text = onboarding.guide(provider)
            for match in adk_cmd_re.finditer(text):
                tokens = shlex.split(match.group(1))
                if not tokens:
                    continue
                if tokens[0] in two_level_parents and len(tokens) >= 2:
                    cmd_tuple = (tokens[0], tokens[1])
                else:
                    cmd_tuple = (tokens[0],)
                checked.add(cmd_tuple)

        assert checked, "expected to discover adk commands in PROVIDER_GUIDES"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(AWDK_ROOT)
        for cmd_tuple in sorted(checked):
            r = subprocess.run(
                [sys.executable, "-m", "adk.cli", *cmd_tuple, "--help"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert r.returncode == 0, (
                f"Guide command `adk {' '.join(cmd_tuple)}` failed --help (rc={r.returncode}):\n"
                f"{r.stderr}"
            )


# ---------------------------------------------------------------------------
# Fix 4: `aitherbits-4b-v3-omni` in model catalog (`adk models list` / `fit`)
# ---------------------------------------------------------------------------


class TestAitherBits4Bv3OmniCatalog:
    EXPECTED_SHA256 = "475215361d12bd5661977426f3c5d2839916cee3aab791e8cc64036e645d3125"
    EXPECTED_BYTES = 1_502_550_848
    EXPECTED_FILE = "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf"
    EXPECTED_URL = (
        "https://huggingface.co/Aitherium/AitherBits-4B-v3-Omni/resolve/main/"
        "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf"
    )

    def test_catalog_entry_metadata_and_licence(self):
        cat = catalogue.load()
        m = catalogue.get(cat, "aitherbits-4b-v3-omni")
        assert m["file"] == self.EXPECTED_FILE
        assert m["size_bytes"] == self.EXPECTED_BYTES
        assert m["size_mb"] == 1433
        assert m["sha256"] == self.EXPECTED_SHA256
        assert self.EXPECTED_URL in m["urls"]
        assert m["licence"]["name"] == "ORRL-1.0"
        assert m["licence"]["redistribution_ok"] is True
        assert catalogue.licence_verdict(m).allowed is True
        # Commit 13674aee91 empirical capability truth: chat-only on CPU;
        # native vision/audio sidecars require CUDA awzeal-d.
        assert m["supports_tools"] is False
        assert m["supports_vision"] is False
        assert m["supports_thinking"] is True
        assert m["cuda_vision"] is True
        assert m["cuda_audio"] is True
        assert "chat-only on cpu" in m["purpose"].lower()
        assert "cuda" in m["purpose"].lower()

    def test_fits_on_cpu_only_and_gpu(self):
        cat = catalogue.load()
        # 4 GB RAM CPU-only machine: fits aitherbits-4b-v3-omni cleanly (cpu_only),
        # and flagship preset recommends it!
        cpu_4g = catalogue.fit_matrix(cat, vram_mb=0, ram_mb=4096, free_disk_mb=20480, cpu_only=True)
        by_id = {r["id"]: r for r in cpu_4g["models"]}
        assert "aitherbits-4b-v3-omni" in by_id
        assert by_id["aitherbits-4b-v3-omni"]["fit"] == "cpu_only"
        assert by_id["aitherbits-4b-v3-omni"]["mode"] == "cpu"
        assert by_id["aitherbits-4b-v3-omni"]["allowed"] is True
        assert cpu_4g["presets"]["flagship"]["recommended"] == "aitherbits-4b-v3-omni"

        # 4 GB GPU: fits in GPU mode with headroom (perfect)
        gpu_4g = catalogue.fit_matrix(cat, vram_mb=4096, ram_mb=16384, free_disk_mb=20480, cpu_only=False)
        gpu_by_id = {r["id"]: r for r in gpu_4g["models"]}
        assert gpu_by_id["aitherbits-4b-v3-omni"]["fit"] == "perfect"
        assert gpu_by_id["aitherbits-4b-v3-omni"]["mode"] == "gpu"

    def test_models_list_and_fit_cli_include_aitherbits_4b_v3_omni(self, capsys):
        assert models_cli.main(["list", "--budget-mb", "4096"]) == 0
        list_out = capsys.readouterr().out
        assert "aitherbits-4b-v3-omni" in list_out
        assert "1.4 GB" in list_out

        assert models_cli.main(["list", "--budget-mb", "4096", "--json"]) == 0
        list_json = json.loads(capsys.readouterr().out)
        rows = {r["id"]: r for r in list_json["models"]}
        assert rows["aitherbits-4b-v3-omni"]["fits"] is True
        assert rows["aitherbits-4b-v3-omni"]["allowed"] is True
        assert rows["aitherbits-4b-v3-omni"]["sha256"] is True

        assert models_cli.main(
            ["fit", "--budget-mb", "4096", "--ram-mb", "8192", "--disk-gb", "50", "--json"]
        ) == 0
        fit_json = json.loads(capsys.readouterr().out)
        fit_rows = {r["id"]: r for r in fit_json["models"]}
        assert "aitherbits-4b-v3-omni" in fit_rows
        assert fit_rows["aitherbits-4b-v3-omni"]["fit"] == "perfect"
        assert fit_rows["aitherbits-4b-v3-omni"]["mode"] == "gpu"
        assert fit_rows["aitherbits-4b-v3-omni"]["supports_tools"] is False
        assert fit_rows["aitherbits-4b-v3-omni"]["cuda_vision"] is True
        assert fit_rows["aitherbits-4b-v3-omni"]["cuda_audio"] is True

    def test_cpu_onboarding_steers_agent_tool_calling_honestly(self, tmp_path, monkeypatch, capsys):
        from adk.models import probe

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("AITHER_MODEL_DIRS", raising=False)

        # 1. `adk models info aitherbits-4b-v3-omni` clearly shows CPU chat-only + CUDA omni
        monkeypatch.setattr(
            "adk.models.cli._hardware",
            lambda _a: probe.Hardware("ram", 4096, "mock-cpu", 4096),
        )
        assert models_cli.main(["info", "aitherbits-4b-v3-omni"]) == 0
        info_out = capsys.readouterr().out
        assert "chat-only on CPU" in info_out
        assert "CUDA omni: vision, audio" in info_out

        # 2. `adk models recommend` on 4 GB CPU picks tool-capable bonsai2-4b and tags omni honestly
        # (when awzeal runtime is available so aitherbits-4b-v3-omni is offered as a candidate)
        monkeypatch.setattr(catalogue, "awzeal_runtime_available", lambda: True)
        assert models_cli.main(["recommend"]) == 0
        rec_4g = capsys.readouterr().out
        assert "Recommended: bonsai2-4b" in rec_4g
        assert "[tools]" in rec_4g
        assert "[CPU chat-only; CUDA omni]" in rec_4g
        assert "mcp.aitherium.com/v1" in rec_4g

        # 3. `adk models fit` on 4 GB CPU warns flagship pick is chat-only on CPU and guides tool users
        assert models_cli.main(["fit", "--disk-gb", "50"]) == 0
        fit_4g = capsys.readouterr().out
        assert "Recommended (flagship): aitherbits-4b-v3-omni" in fit_4g
        assert "chat-only on CPU" in fit_4g
        assert "bonsai2-4b" in fit_4g
        assert "adk models recommend" in fit_4g
        assert "mcp.aitherium.com/v1" in fit_4g

        assert models_cli.main(["fit", "--disk-gb", "50", "--json"]) == 0
        fit_4g_doc = json.loads(capsys.readouterr().out)
        assert fit_4g_doc["cpu_tool_guidance"]["recommended_supports_tools"] is False
        assert fit_4g_doc["cpu_tool_guidance"]["local_tool_calling_model"] == "bonsai2-4b"

        # 4. `adk models recommend` on 16 GB CPU (with awzeal runtime) picks
        # bonsai2.5-27b (verified CPU tools)
        monkeypatch.setattr(
            "adk.models.cli._hardware",
            lambda _a: probe.Hardware("ram", 16384, "mock-cpu", 16384),
        )
        assert models_cli.main(["recommend", "--json"]) == 0
        rec_16g_doc = json.loads(capsys.readouterr().out)
        assert rec_16g_doc["recommended"] == "bonsai2.5-27b"
        assert rec_16g_doc["cpu_tool_guidance"]["recommended_supports_tools"] is True

        # 5. Provider onboarding guides keep aitherbits-4b-v3-omni labeling honest
        awzeal_guide = onboarding.guide("awzeal")
        assert "fast CPU chat + CUDA omni" in awzeal_guide
        assert "adk models recommend" in awzeal_guide
        assert "mcp.aitherium.com/v1" in awzeal_guide

        # 6. `adk quickstart-local --dry-run` on CPU emits no-GPU tool-calling note with zero writes
        fake_accel = MagicMock(
            os_family="linux", arch="x64", kind="cpu", name="CPU", vram_gb=0.0, ram_gb=16.0, notes=[]
        )
        fake_res = MagicMock(success=True, port=8209, quant="Q4_K_M", accel=fake_accel)
        args = argparse.Namespace(backend="llamacpp", model=None, port=8209, dry_run=True, api_key=None)
        with patch("adk.llamacpp_setup.detect_accel", return_value=fake_accel), \
             patch("adk.llamacpp_setup.install", return_value=fake_res):
            assert cmd_quickstart_local(args) == 0
        qs_out = capsys.readouterr().out
        assert "No-GPU / CPU capability note:" in qs_out
        assert "aitherbits-4b-v3-omni" in qs_out and "chat-only on CPU" in qs_out
        assert "mcp.aitherium.com/v1" in qs_out
        assert not (tmp_path / ".aither" / "config.json").exists()
