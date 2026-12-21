"""Tests for quickstart-local command — local inference backend setup."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch
from dataclasses import dataclass

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from adk.cli import cmd_quickstart_local
from adk.local_backends import pick_backend, docker_available


# ---------------------------------------------------------------------------
# Test Fixtures
# ---------------------------------------------------------------------------


@dataclass
class MockAccelInfo:
    """Mock AccelInfo for testing pick_backend."""

    kind: str = "cpu"
    name: str = "Test GPU"
    vram_gb: float = 0.0
    ram_gb: float = 8.0
    cuda_version: str = ""
    os_family: str = "linux"
    arch: str = "x64"
    notes: list = None

    def __post_init__(self):
        if self.notes is None:
            self.notes = []


def _make_args(**kwargs) -> argparse.Namespace:
    """Build a minimal argparse.Namespace for CLI commands."""
    defaults = {
        "backend": "auto",
        "model": None,
        "port": 8200,
        "dry_run": False,
        "api_key": None,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


# ---------------------------------------------------------------------------
# Tests for pick_backend
# ---------------------------------------------------------------------------


class TestPickBackend:
    """Test the backend picker logic.

    ``pick_backend`` first asks ``bonsai_available()``, which reads HOST state
    (a running ``aither-bonsai-local`` container or a Bonsai GGUF under
    ``~/.aither/models``). Unpatched, every auto-pick test returned "bonsai" on
    any machine that had ever pulled Bonsai -- the picker was right,
    the tests leaked the developer's box into the assertion. Pin it off here;
    the bonsai branches have their own tests below.
    """

    @pytest.fixture(autouse=True)
    def _no_host_bonsai(self):
        with patch("adk.local_backends.bonsai_available", return_value=False):
            yield

    def test_bonsai_available_wins_auto(self):
        """A running/downloaded Bonsai is used before anything else."""
        accel = MockAccelInfo(kind="cuda", vram_gb=32.0)
        with patch("adk.local_backends.bonsai_available", return_value=True):
            result = pick_backend(accel, prefer="auto", docker_available_override=True)
        assert result == "bonsai"

    def test_cpu_with_docker_recommends_bonsai(self):
        """CPU-only + Docker -> bonsai (1-bit, runs anywhere)."""
        accel = MockAccelInfo(kind="cpu")
        result = pick_backend(accel, prefer="auto", docker_available_override=True)
        assert result == "bonsai"

    def test_explicit_prefer_beats_host_bonsai(self):
        accel = MockAccelInfo(kind="cpu")
        with patch("adk.local_backends.bonsai_available", return_value=True):
            assert pick_backend(accel, prefer="llamacpp") == "llamacpp"

    def test_prefer_explicit_llamacpp(self):
        """Explicit prefer=llamacpp always wins."""
        accel = MockAccelInfo(kind="cuda", vram_gb=32.0)
        result = pick_backend(accel, prefer="llamacpp")
        assert result == "llamacpp"

    def test_prefer_explicit_vllm(self):
        """Explicit prefer=vllm always wins."""
        accel = MockAccelInfo(kind="cpu")
        result = pick_backend(accel, prefer="vllm")
        assert result == "vllm"

    def test_cuda_16gb_docker_chooses_vllm(self):
        """CUDA with 16+GB VRAM + Docker available → vllm."""
        accel = MockAccelInfo(kind="cuda", vram_gb=16.0)
        with patch("adk.local_backends.docker_available", return_value=True):
            result = pick_backend(accel, prefer="auto")
        assert result == "vllm"

    def test_cuda_16gb_no_docker_chooses_llamacpp(self):
        """CUDA with 16+GB but no Docker → falls through to llamacpp."""
        accel = MockAccelInfo(kind="cuda", vram_gb=16.0)
        with patch("adk.local_backends.docker_available", return_value=False):
            result = pick_backend(accel, prefer="auto")
        assert result == "llamacpp"

    def test_cuda_small_vram_skips_vllm(self):
        """CUDA with <16GB VRAM → skips vllm even if Docker available (picks aithercore for 6-15GB)."""
        accel = MockAccelInfo(kind="cuda", vram_gb=8.0)
        with patch("adk.local_backends.docker_available", return_value=True):
            result = pick_backend(accel, prefer="auto")
        assert result == "aithercore"

    def test_cpu_llamacpp_fallback(self):
        """CPU without Docker → llamacpp (always-works fallback)."""
        accel = MockAccelInfo(kind="cpu")
        with patch("adk.local_backends.docker_available", return_value=False):
            result = pick_backend(accel, prefer="auto")
        assert result == "llamacpp"

    def test_docker_available_override(self):
        """docker_available_override parameter works."""
        accel = MockAccelInfo(kind="cuda", vram_gb=20.0)
        # Explicitly set docker_available_override=True
        result = pick_backend(accel, prefer="auto", docker_available_override=True)
        assert result == "vllm"

        # Explicitly set docker_available_override=False
        result = pick_backend(
            accel, prefer="auto", docker_available_override=False
        )
        assert result == "llamacpp"


# ---------------------------------------------------------------------------
# Tests for cmd_quickstart_local (with dry-run)
# ---------------------------------------------------------------------------


class TestCmdQuickstartLocal:
    """Test the quickstart-local command (with mocks)."""

    def test_dry_run_llamacpp(self, capsys, tmp_path):
        """Test dry-run flow for llamacpp backend."""
        args = _make_args(
            backend="llamacpp",
            dry_run=True,
            port=8200,
        )

        with patch("adk.llamacpp_setup.detect_accel") as mock_detect:
            mock_detect.return_value = MockAccelInfo(kind="cpu", ram_gb=16.0)

            with patch("adk.llamacpp_setup.install") as mock_install:
                result = MagicMock()
                result.success = True
                result.port = 8200
                result.quant = "Q4_K_M"
                result.accel = mock_detect.return_value
                mock_install.return_value = result

                with patch("adk.llamacpp_setup.smoke_test", return_value=True):
                    with patch(
                        "adk.cli.save_saved_config"
                    ) as mock_save:
                        exit_code = cmd_quickstart_local(args)

        assert exit_code == 0
        mock_install.assert_called_once()
        mock_save.assert_not_called()
        out = capsys.readouterr().out
        assert "[DRY] Would write to ~/.aither/config.json" in out
        assert "setup_backend: llamacpp" in out
        assert "inference_url: http://localhost:8200/v1" in out
        assert "inference_model: Q4_K_M" in out

    def test_non_dry_run_llamacpp_persists_config(self, tmp_path):
        """Non-dry-run quickstart-local persists setup_backend, inference_url, inference_model."""
        args = _make_args(
            backend="llamacpp",
            dry_run=False,
            port=8200,
        )

        with patch("adk.llamacpp_setup.detect_accel") as mock_detect:
            mock_detect.return_value = MockAccelInfo(kind="cpu", ram_gb=16.0)

            with patch("adk.llamacpp_setup.install") as mock_install:
                result = MagicMock()
                result.success = True
                result.port = 8200
                result.quant = "Q4_K_M"
                result.accel = mock_detect.return_value
                mock_install.return_value = result

                with patch("adk.llamacpp_setup.status") as mock_status:
                    mock_status.return_value = MagicMock(running=True)
                    with patch("adk.llamacpp_setup.smoke_test", return_value=True):
                        with patch("adk.cli.save_saved_config") as mock_save:
                            exit_code = cmd_quickstart_local(args)

        assert exit_code == 0
        mock_install.assert_called_once()
        mock_save.assert_called_once()
        saved_config = mock_save.call_args[0][0]
        assert saved_config["setup_backend"] == "llamacpp"
        assert saved_config["inference_url"] == "http://localhost:8200/v1"
        assert saved_config["inference_model"] == "Q4_K_M"

    def test_backend_auto_detection(self, tmp_path):
        """Test auto backend detection."""
        args = _make_args(
            backend="auto",
            dry_run=True,
        )

        with patch("adk.llamacpp_setup.detect_accel") as mock_detect:
            mock_detect.return_value = MockAccelInfo(kind="cpu")

            with patch("adk.local_backends.pick_backend") as mock_pick:
                mock_pick.return_value = "llamacpp"

                with patch("adk.llamacpp_setup.install") as mock_install:
                    result = MagicMock()
                    result.success = True
                    result.port = 8200
                    result.quant = "Q3_K_M"
                    result.accel = mock_detect.return_value
                    mock_install.return_value = result

                    with patch("adk.llamacpp_setup.smoke_test", return_value=True):
                        with patch(
                            "adk.cli.save_saved_config"
                        ):
                            exit_code = cmd_quickstart_local(args)

        assert exit_code == 0
        mock_pick.assert_called_once()

    def test_llamacpp_install_failure(self):
        """Test error handling when llamacpp install fails."""
        args = _make_args(
            backend="llamacpp",
            dry_run=False,
        )

        with patch("adk.llamacpp_setup.detect_accel") as mock_detect:
            mock_detect.return_value = MockAccelInfo(kind="cpu")

            with patch("adk.llamacpp_setup.install") as mock_install:
                result = MagicMock()
                result.success = False
                result.error = "Download failed"
                mock_install.return_value = result

                exit_code = cmd_quickstart_local(args)

        assert exit_code == 1

    def test_llamacpp_smoke_failure_returns_1(self):
        """A failed smoke test must FAIL the command, not falsely report success."""
        args = _make_args(backend="llamacpp", dry_run=False, port=8200)

        with patch("adk.llamacpp_setup.detect_accel") as mock_detect:
            mock_detect.return_value = MockAccelInfo(kind="cpu")

            with patch("adk.llamacpp_setup.install") as mock_install:
                result = MagicMock()
                result.success = True
                result.port = 8200
                result.quant = "Q4_K_M"
                mock_install.return_value = result

                with patch("adk.llamacpp_setup.status") as mock_status:
                    mock_status.return_value = MagicMock(running=True)
                    with patch("adk.llamacpp_setup.smoke_test", return_value=False):
                        with patch("adk.cli.save_saved_config"):
                            exit_code = cmd_quickstart_local(args)

        assert exit_code == 1


# ---------------------------------------------------------------------------
# Tests for docker_available helper
# ---------------------------------------------------------------------------


class TestDockerAvailable:
    """Test docker availability detection."""

    def test_docker_available_true(self):
        """docker_available returns True when docker is present and running."""
        with patch("adk.local_backends.shutil.which", return_value="/usr/bin/docker"):
            with patch("adk.local_backends.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0)
                result = docker_available()
        assert result is True

    def test_docker_not_found(self):
        """docker_available returns False when docker binary not found."""
        with patch("adk.local_backends.shutil.which", return_value=None):
            result = docker_available()
        assert result is False

    def test_docker_daemon_not_running(self):
        """docker_available returns False when daemon not running."""
        with patch("adk.local_backends.shutil.which", return_value="/usr/bin/docker"):
            with patch("adk.local_backends.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=1)
                result = docker_available()
        assert result is False

    def test_docker_info_timeout(self):
        """docker_available handles timeout gracefully."""
        with patch("adk.local_backends.shutil.which", return_value="/usr/bin/docker"):
            with patch("adk.local_backends.subprocess.run") as mock_run:
                mock_run.side_effect = subprocess.TimeoutExpired("docker", 5)
                result = docker_available()
        assert result is False


# Standalone import for timeout test
import subprocess


class TestLocalInstallNames:
    """The installer's container/unit names are derived, not literal -- and unchanged.

    The shipped tree (`adk/`) may not spell our roster serving names (ADK005), so the
    exact legacy defaults are pinned HERE, outside the payload, where existing installs
    keep working: a re-run of `adk bonsai-local` must find the container and the
    autostart unit an earlier run created.
    """

    def test_default_names_are_what_earlier_installs_created(self, monkeypatch):
        from adk import bonsai_native
        from adk.local_backends import bonsai_container_name
        monkeypatch.delenv("AITHER_BONSAI_CONTAINER", raising=False)
        assert bonsai_container_name() == "aither-bonsai-local"
        assert bonsai_native.UNIT_NAME == "aither-bonsai-local.service"

    def test_container_env_override_still_wins(self, monkeypatch):
        from adk.local_backends import bonsai_container_name
        monkeypatch.setenv("AITHER_BONSAI_CONTAINER", "my-box")
        assert bonsai_container_name() == "my-box"

    def test_prefix_is_configuration(self, monkeypatch):
        from adk.local_backends import bonsai_container_name
        monkeypatch.delenv("AITHER_BONSAI_CONTAINER", raising=False)
        monkeypatch.setenv("AITHER_LOCAL_NAME_PREFIX", "acme")
        assert bonsai_container_name() == "acme-bonsai-local"

    def test_bonsai_available_probes_the_configured_container(self, monkeypatch):
        from adk import local_backends
        seen = []
        monkeypatch.setattr(local_backends.shutil, "which", lambda _n: "/usr/bin/docker")
        monkeypatch.setenv("AITHER_BONSAI_CONTAINER", "my-box")

        def fake_run(cmd, **_k):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="abc123\n", stderr="")
        monkeypatch.setattr(local_backends.subprocess, "run", fake_run)
        assert local_backends.bonsai_available() is True
        assert "name=^my-box$" in seen[0]
