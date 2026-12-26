"""Tests for AWDK-06 (`adk wizard` non-TTY, persistence, llama.cpp honesty, token redaction)."""

from __future__ import annotations

import argparse
import io
import json
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from adk import setup_cli


def _fake_system():
    return SimpleNamespace(
        ram_gb=16.0,
        cpu_cores=8,
        gpu_vendor="none",
        gpu_name="",
        gpu_vram_mb=0,
    )


def _fake_rec(backend: str = "local", local_model: str | None = "nemotron-8b"):
    return SimpleNamespace(
        backend=backend,
        local_model=local_model,
        local_model_gb=5.0,
        local_vram_gb=0.0,
        rationale="test rationale",
        warnings=[],
    )


def test_cmd_wizard_non_tty_exits_zero_and_persists_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    fake_install_result = SimpleNamespace(success=False, error="not installed", port=8200)
    fake_lm = SimpleNamespace(license=None)
    saved_payloads: list[dict] = []

    def fake_save(cfg: dict):
        saved_payloads.append(dict(cfg))
        cfg_path = tmp_path / ".aither" / "config.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    with (
        patch("adk.hardware_probe.detect_system", return_value=_fake_system()),
        patch("adk.hardware_probe.recommend_setup", return_value=_fake_rec("local")),
        patch("adk.llamacpp_setup.install", return_value=fake_install_result),
        patch("adk.licensing.get_license_manager", return_value=fake_lm),
        patch("adk.config.load_saved_config", return_value={}),
        patch("adk.config.save_saved_config", side_effect=fake_save),
        patch("shutil.which", return_value=None),
    ):
        rc = setup_cli.cmd_wizard(argparse.Namespace(yes=False))

    out = capsys.readouterr().out
    assert rc == 0
    assert saved_payloads, "cmd_wizard must persist chosen config via save_saved_config"
    assert saved_payloads[-1]["setup_backend"] == "cloud"
    assert "llama.cpp ready" not in out
    token_path = tmp_path / ".aither" / "room_auth.txt"
    assert token_path.is_file()
    raw_token = token_path.read_text(encoding="utf-8").strip()
    assert raw_token not in out, "cmd_wizard must never echo raw bearer token to stdout"
    assert "http://localhost:8350?token=" not in out


def test_cmd_wizard_skipping_llamacpp_does_not_claim_ready(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))

    class FakeTTY(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("sys.stdin", FakeTTY(""))
    fake_lm = SimpleNamespace(license=None)
    answers = iter(["yes", "no"])

    with (
        patch("adk.hardware_probe.detect_system", return_value=_fake_system()),
        patch("adk.hardware_probe.recommend_setup", return_value=_fake_rec("local")),
        patch("adk.licensing.get_license_manager", return_value=fake_lm),
        patch("adk.config.load_saved_config", return_value={}),
        patch("adk.config.save_saved_config"),
        patch.object(setup_cli, "ask", side_effect=lambda *a, **kw: next(answers)),
        patch("builtins.input", side_effect=EOFError),
        patch("shutil.which", return_value=None),
    ):
        rc = setup_cli.cmd_wizard(argparse.Namespace(yes=False))

    out = capsys.readouterr().out
    assert rc == 0
    assert "llama.cpp ready" not in out
    assert "llama.cpp not installed yet" in out


_INSTALL_SH = Path(__file__).resolve().parents[1] / "install" / "install.sh"


@pytest.mark.skipif(
    sys.platform == "win32"
    or shutil.which("setsid") is None
    or not _INSTALL_SH.is_file(),
    reason="POSIX setsid and awdk/install/install.sh required",
)
def test_install_sh_non_tty_falls_back_to_wizard_yes(tmp_path):
    install_sh = _INSTALL_SH

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    adk_log = tmp_path / "adk_calls.log"

    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  --version) echo 'uv 0.5.0' ;;\n"
        "  tool)\n"
        "    shift\n"
        "    case \"$1\" in\n"
        "      install) exit 0 ;;\n"
        "      dir) echo '" + str(bin_dir) + "' ;;\n"
        "      list) echo 'awdk v4.2.9' ;;\n"
        "    esac\n"
        "    ;;\n"
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    uv_stub.chmod(uv_stub.stat().st_mode | stat.S_IXUSR)

    adk_stub = bin_dir / "adk"
    adk_stub.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$*\" >> \"$ADK_STUB_LOG\"\n"
        "exit 0\n",
        encoding="utf-8",
    )
    adk_stub.chmod(adk_stub.stat().st_mode | stat.S_IXUSR)

    env = {
        "HOME": str(home_dir),
        "PATH": f"{bin_dir}:/usr/local/bin:/usr/bin:/bin",
        "ADK_NO_WIZARD": "0",
        "ADK_STUB_LOG": str(adk_log),
    }
    proc = subprocess.run(
        ["setsid", "sh", str(install_sh)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "cannot open /dev/tty" not in proc.stderr
    assert adk_log.is_file(), f"adk stub was never invoked; stdout={proc.stdout!r}"
    assert adk_log.read_text(encoding="utf-8").splitlines() == ["wizard --yes"]

