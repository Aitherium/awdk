"""Tests for adk doctor command."""

from __future__ import annotations

import argparse
from unittest.mock import patch


def test_check_python():
    from adk.doctor import check_python

    # Current Python should pass (we're running >= 3.10)
    with patch("builtins.print"):
        assert check_python() is True


def test_check_version():
    from adk.doctor import check_version

    with patch("builtins.print"):
        assert check_version() is True


def test_check_disk():
    from adk.doctor import check_disk

    with patch("builtins.print"):
        assert check_disk() is True


def test_cmd_doctor_returns_zero_when_brain_passes():
    from adk import doctor

    patched_checks = [
        (name, (lambda: True) if name in ("Brain", "Python", "Version", "Disk", "Packs",
                                          "Graph sync", "Autostart") else fn)
        for name, fn in doctor.DOCTOR_CHECKS
    ]
    with patch.object(doctor, "DOCTOR_CHECKS", patched_checks), patch("builtins.print"):
        result = doctor.cmd_doctor()
    assert result == 0


def test_cmd_doctor_returns_nonzero_when_brain_fails():
    from adk import doctor

    patched_checks = [
        (name, (lambda: False) if name == "Brain" else (lambda: True))
        for name, _fn in doctor.DOCTOR_CHECKS
    ]
    with patch.object(doctor, "DOCTOR_CHECKS", patched_checks), patch("builtins.print"):
        result = doctor.cmd_doctor()
    assert result == 1


def test_check_docker_not_installed():
    from adk.doctor import check_docker

    with patch("shutil.which", return_value=None), patch("builtins.print"):
        assert check_docker() is False


def test_check_docker_accepts_podman_when_docker_absent():
    from adk import doctor

    def fake_which(cmd: str):
        return "/usr/bin/podman" if cmd == "podman" else None

    with (
        patch("shutil.which", side_effect=fake_which),
        patch.object(doctor, "_run", return_value="5.2.0"),
        patch("builtins.print"),
    ):
        assert doctor.check_docker() is True


def test_check_dgx_never_scans_lan_when_unconfigured(monkeypatch):
    import urllib.request

    from adk.doctor import check_dgx

    monkeypatch.delenv("AITHER_DGX_URL", raising=False)
    monkeypatch.delenv("AITHER_DGX_HOSTS", raising=False)

    probed_urls: list[str] = []

    def fail_urlopen(req, *args, **kwargs):
        probed_urls.append(getattr(req, "full_url", str(req)))
        raise AssertionError(f"Unexpected network probe: {probed_urls[-1]}")

    with patch.object(urllib.request, "urlopen", side_effect=fail_urlopen), patch("builtins.print"):
        ok, models = check_dgx()
    assert ok is False
    assert models == []
    assert probed_urls == []


def test_check_cloud_keys_warns_when_gated_without_allow_paid(monkeypatch, capsys, tmp_path):
    from adk.doctor import check_cloud_keys

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("ADK_ALLOW_PAID_CLOUD", raising=False)
    monkeypatch.delenv("AITHER_CLOUD_MODE", raising=False)

    ok = check_cloud_keys()
    out = capsys.readouterr().out
    assert ok is False
    assert "ADK_ALLOW_PAID_CLOUD=1" in out

    monkeypatch.setenv("ADK_ALLOW_PAID_CLOUD", "1")
    assert check_cloud_keys() is True


def test_check_packs_inspects_dot_aither_packs(monkeypatch, tmp_path):
    from adk.doctor import check_packs

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_PACKS_DIR", raising=False)
    pack_dir = tmp_path / ".aither" / "packs" / "demo-pack"
    pack_dir.mkdir(parents=True)
    (pack_dir / "pack.yaml").write_text("name: demo-pack\nversion: 1.0.0\n", encoding="utf-8")

    with patch("builtins.print"):
        assert check_packs() is True


def test_check_api_key_uses_api_aitherium_com(monkeypatch):
    import urllib.request

    from adk.doctor import check_api_key

    monkeypatch.setenv("AITHER_API_KEY", "aither_sk_test")
    monkeypatch.delenv("AITHER_GATEWAY_URL", raising=False)

    seen_urls: list[str] = []

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"email": "dev@example.com"}'

    def fake_urlopen(req, *args, **kwargs):
        seen_urls.append(req.full_url)
        return FakeResp()

    with patch.object(urllib.request, "urlopen", side_effect=fake_urlopen), patch("builtins.print"):
        assert check_api_key() is True
    assert seen_urls == ["https://api.aitherium.com/v1/auth/me"]


def test_cmd_doctor_default_surfaces_gated_cloud_key_without_all(monkeypatch, capsys, tmp_path):
    from adk import doctor
    from adk.llm import NoLLMBackendError

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    for var in (
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "ADK_ALLOW_PAID_CLOUD",
        "AITHER_CLOUD_MODE",
        "AITHER_DGX_URL",
        "AITHER_DGX_HOSTS",
        "AITHER_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    async def _gated_get_provider(self):
        raise NoLLMBackendError(
            "No LLM backend available.\n"
            "Note: Found configured cloud API key(s) (ANTHROPIC_API_KEY), "
            "but paid cloud spend is gated by default.\n"
            "  Enable paid cloud:  export ADK_ALLOW_PAID_CLOUD=1\n"
            "  Or configure cloud: adk setup --mode cloud"
        )

    def _fail_vllm():
        doctor._fail("vLLM: no instances found on ports 8000, 8201-8203, 8209")
        return False

    def _warn_gpu():
        doctor._warn("GPU: none detected")
        return False

    def _warn_llama():
        doctor._warn("llama.cpp: no llama-server answering at http://127.0.0.1:8200 (optional)")
        return False

    def _warn_dgx():
        doctor._warn("DGX/Remote: none configured (set AITHER_DGX_URL or AITHER_DGX_HOSTS)")
        return False

    def _warn_api():
        doctor._warn("API Key: not set (local-only mode)")
        return False

    def _pass(label: str):
        def _inner():
            doctor._ok(label)
            return True
        return _inner

    patched_checks = [
        ("Brain", doctor.check_brain),
        ("Python", _pass("Python 3.12")),
        ("Version", _pass("ADK version: 4.2.9")),
        ("GPU", _warn_gpu),
        ("Docker", _pass("Docker: 27.0")),
        ("llama.cpp", _warn_llama),
        ("vLLM", _fail_vllm),
        ("DGX/Remote", _warn_dgx),
        ("API Key", _warn_api),
        ("Cloud APIs", doctor.check_cloud_keys),
        ("Disk", _pass("Disk: ok")),
        ("Packs", _pass("Packs: none installed")),
        ("Graph sync", _pass("Graph sync: off")),
        ("Autostart", _pass("Autostart: not used")),
    ]

    with (
        patch.object(doctor, "DOCTOR_CHECKS", patched_checks),
        patch("adk.llm.LLMRouter.get_provider", new=_gated_get_provider),
    ):
        rc = doctor.cmd_doctor(argparse.Namespace(all=False))

    out = capsys.readouterr().out
    assert rc == 1
    assert "ADK_ALLOW_PAID_CLOUD=1" in out
    assert "adk setup --mode cloud" in out
    assert "Cloud APIs:" in out


def test_cmd_doctor_exits_zero_with_gated_cloud_key_when_local_brain_answers(
    monkeypatch, capsys, tmp_path
):
    from adk import doctor

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("ADK_ALLOW_PAID_CLOUD", raising=False)
    monkeypatch.delenv("AITHER_CLOUD_MODE", raising=False)

    def _ok_check(msg: str):
        def _inner():
            doctor._ok(msg)
            return True
        return _inner

    patched_checks = [
        (
            name,
            doctor.check_cloud_keys
            if name == "Cloud APIs"
            else _ok_check(f"{name}: ok"),
        )
        for name, _fn in doctor.DOCTOR_CHECKS
    ]

    with patch.object(doctor, "DOCTOR_CHECKS", patched_checks):
        rc = doctor.cmd_doctor(argparse.Namespace(all=False))

    out = capsys.readouterr().out
    assert rc == 0, out
    assert "14/14 checks passed" in out

