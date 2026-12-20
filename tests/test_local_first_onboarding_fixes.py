"""Unit tests for external developer local-first onboarding fixes (awdk)."""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


# ---------------------------------------------------------------------------
# 1. adk quickstart-local --dry-run must not mutate ~/.aither/config.json
# ---------------------------------------------------------------------------


def test_quickstart_local_dry_run_does_not_mutate_config_file(tmp_path: Path, monkeypatch):
    from adk import cli, config as adk_cfg

    cfg_path = tmp_path / "config.json"
    original = {"default_backend": "gateway", "inference_url": "https://mcp.aitherium.com/v1"}
    cfg_path.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setattr(adk_cfg, "_CONFIG_PATH", cfg_path)
    monkeypatch.setattr(adk_cfg, "_CONFIG_PATH_JSON", cfg_path)
    monkeypatch.setattr(adk_cfg, "_CONFIG_PATH_YAML", tmp_path / "config.yaml")

    args = argparse.Namespace(
        backend="bonsai",
        model=None,
        port=8209,
        dry_run=True,
        api_key=None,
    )
    accel = SimpleNamespace(
        os_family="linux", arch="x64", kind="cpu", name="CPU", vram_gb=0.0, ram_gb=16.0
    )

    with patch("adk.llamacpp_setup.detect_accel", return_value=accel), \
         patch("adk.local_backends.pick_backend", return_value="bonsai"), \
         patch("adk.local_backends.docker_available", return_value=True), \
         patch("adk.local_model_server.find_local_model_server", return_value=None), \
         patch("adk.cli.cmd_bonsai_local", return_value=0):
        rc = cli.cmd_quickstart_local(args)

    assert rc == 0
    assert json.loads(cfg_path.read_text(encoding="utf-8")) == original


# ---------------------------------------------------------------------------
# 2. adk backend set <provider> clears stale inference_url & default_model
# ---------------------------------------------------------------------------


def test_backend_set_gateway_clears_stale_local_url_and_model(tmp_path: Path, monkeypatch):
    from adk import cli, config as adk_cfg

    cfg_path = tmp_path / "config.json"
    adk_cfg.save_saved_config(
        {
            "setup_backend": "bonsai",
            "default_backend": "bonsai-local",
            "inference_url": "http://127.0.0.1:8209/v1",
            "inference_model": "bonsai-27b",
            "default_model": "bonsai-27b",
        },
        config_path=cfg_path,
    )

    monkeypatch.setattr(cli, "load_saved_config", lambda: adk_cfg.load_saved_config(cfg_path))
    monkeypatch.setattr(
        cli,
        "save_saved_config",
        lambda data, **kw: adk_cfg.save_saved_config(data, config_path=cfg_path, **kw),
    )

    args = argparse.Namespace(
        backend_command="set",
        provider="gateway",
        api_key=None,
        base_url=None,
        model=None,
    )
    rc = cli.cmd_backend(args)
    assert rc == 0

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["default_backend"] == "gateway"
    assert saved["inference_url"] == "https://mcp.aitherium.com/v1"
    assert "default_model" not in saved
    assert "inference_model" not in saved
    assert "setup_backend" not in saved


def test_backend_set_cloud_provider_unsets_stale_local_url_and_model(tmp_path: Path, monkeypatch):
    from adk import cli, config as adk_cfg

    cfg_path = tmp_path / "config.json"
    adk_cfg.save_saved_config(
        {
            "default_backend": "bonsai-local",
            "inference_url": "http://127.0.0.1:8090/v1",
            "default_model": "bonsai-27b",
            "inference_model": "bonsai-27b",
        },
        config_path=cfg_path,
    )

    monkeypatch.setattr(cli, "load_saved_config", lambda: adk_cfg.load_saved_config(cfg_path))
    monkeypatch.setattr(
        cli,
        "save_saved_config",
        lambda data, **kw: adk_cfg.save_saved_config(data, config_path=cfg_path, **kw),
    )

    args = argparse.Namespace(
        backend_command="set",
        provider="openai",
        api_key=None,
        base_url=None,
        model=None,
    )
    assert cli.cmd_backend(args) == 0

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["default_backend"] == "openai"
    assert "inference_url" not in saved
    assert "default_model" not in saved
    assert "inference_model" not in saved


def test_backend_set_respects_explicit_base_url_and_model_and_keeps_same_provider_url(
    tmp_path: Path, monkeypatch
):
    from adk import cli, config as adk_cfg

    cfg_path = tmp_path / "config.json"
    adk_cfg.save_saved_config(
        {
            "default_backend": "vllm",
            "inference_url": "http://127.0.0.1:8000/v1",
            "default_model": "old-model",
        },
        config_path=cfg_path,
    )

    monkeypatch.setattr(cli, "load_saved_config", lambda: adk_cfg.load_saved_config(cfg_path))
    monkeypatch.setattr(
        cli,
        "save_saved_config",
        lambda data, **kw: adk_cfg.save_saved_config(data, config_path=cfg_path, **kw),
    )

    # Same provider, updating only --model keeps existing inference_url
    rc = cli.cmd_backend(
        argparse.Namespace(
            backend_command="set",
            provider="vllm",
            api_key=None,
            base_url=None,
            model="aitherbits-4b-v3-omni",
        )
    )
    assert rc == 0
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["inference_url"] == "http://127.0.0.1:8000/v1"
    assert saved["default_model"] == "aitherbits-4b-v3-omni"

    # Switching to gateway with explicit --base-url and --model honors both
    rc = cli.cmd_backend(
        argparse.Namespace(
            backend_command="set",
            provider="gateway",
            api_key=None,
            base_url="https://custom-gw.example/v1",
            model="aither-small",
        )
    )
    assert rc == 0
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["default_backend"] == "gateway"
    assert saved["inference_url"] == "https://custom-gw.example/v1"
    assert saved["default_model"] == "aither-small"


def test_backend_status_handles_cloud_provider_without_inference_url(capsys, monkeypatch):
    from adk import cli

    monkeypatch.setattr(cli, "load_saved_config", lambda: {"default_backend": "anthropic"})
    rc = cli.cmd_backend(argparse.Namespace(backend_command="status"))
    assert rc == 0
    out = capsys.readouterr().out
    assert "anthropic" in out
    assert "UnsupportedProtocol" not in out


# ---------------------------------------------------------------------------
# 3. Dead CLI commands in onboarding / deploy hints & dry-run / docker gates
# ---------------------------------------------------------------------------


def test_onboarding_guides_have_no_dead_cli_commands():
    from adk.llm import onboarding

    for name in onboarding.PROVIDER_GUIDES:
        rendered = onboarding.guide(name)
        assert "adk ask" not in rendered, f"dead `adk ask` found in guide({name!r})"
        assert "aither register" not in rendered, f"dead `aither register` found in guide({name!r})"

    gw = onboarding.guide("gateway")
    assert "adk register" in gw
    assert "adk backend test" in gw


def test_deploy_require_auth_uses_adk_commands_and_node_dry_run_allows_no_key(
    capsys, monkeypatch
):
    from adk import deploy

    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    monkeypatch.setattr(deploy, "_get_api_key", lambda _arg=None: None)

    assert deploy._require_auth(None) is None
    err_out = capsys.readouterr().out
    assert "adk register" in err_out
    assert "adk deploy node --api-key" in err_out
    assert "aither register" not in err_out
    assert "aither deploy node" not in err_out

    # Both ADK-native and Genesis `deploy node --dry-run` succeed without API key
    with patch.object(deploy, "_check_docker", return_value=(True, "Docker 27.0")), \
         patch.object(deploy, "_resolve_compose_file", return_value=True):
        assert deploy.deploy_adk_node(dry_run=True) == 0
        assert deploy.deploy_node(dry_run=True) == 0


def test_deploy_agent_docker_target_does_not_require_api_key(tmp_path: Path, capsys, monkeypatch):
    from adk import cli

    project = tmp_path / "my-local-agent"
    project.mkdir()
    (project / "agent.py").write_text("from adk import AitherAgent\nagent = AitherAgent('x')\n", encoding="utf-8")

    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "empty-home"))

    # Dry-run succeeds with no API key and no Docker calls
    args_dry = argparse.Namespace(
        name="local-bot",
        directory=str(project),
        api_key=None,
        gateway=None,
        capabilities=None,
        description=None,
        version=None,
        target="docker",
        port=8088,
        dry_run=True,
    )
    assert cli.cmd_deploy(args_dry) == 0
    out = capsys.readouterr().out
    assert "docker build" in out
    assert "No API key" not in out

    # Non-dry-run generates Dockerfile and invokes docker build + run without API key
    args_real = argparse.Namespace(**{**vars(args_dry), "dry_run": False})
    cmds: list[list[str]] = []

    def fake_run(cmd, **_kw):
        cmds.append(list(cmd))
        return SimpleNamespace(returncode=0)

    with patch("shutil.which", return_value="/usr/bin/docker"), \
         patch("subprocess.run", side_effect=fake_run):
        assert cli.cmd_deploy(args_real) == 0

    assert (project / "Dockerfile").is_file()
    assert any(c[:2] == ["docker", "build"] for c in cmds)
    assert any(c[:2] == ["docker", "run"] for c in cmds)


def test_deploy_agent_gateway_missing_key_recommends_adk_login(tmp_path: Path, capsys, monkeypatch):
    from adk import cli

    project = tmp_path / "gw-agent"
    project.mkdir()
    (project / "agent.py").write_text("pass\n", encoding="utf-8")

    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "empty-home"))

    args = argparse.Namespace(
        name="gw-bot",
        directory=str(project),
        api_key=None,
        gateway=None,
        capabilities=None,
        description=None,
        version=None,
        target="gateway",
        dry_run=False,
    )
    assert cli.cmd_deploy(args) == 1
    out = capsys.readouterr().out
    assert "adk login" in out
    assert "aither connect" not in out


# ---------------------------------------------------------------------------
# 4. adk harness parts detects uv tool-installed bricks (including awneuron)
# ---------------------------------------------------------------------------


def test_harness_parts_detects_uv_tool_bricks_with_versions(tmp_path: Path, monkeypatch):
    from adk import harness_parts

    fake_home = tmp_path / "home"
    tools_dir = fake_home / ".local" / "share" / "uv" / "tools"
    bin_dir = fake_home / ".local" / "bin"
    bin_dir.mkdir(parents=True)

    for pkg, ver in (("awnode", "0.3.7"), ("awneuron", "0.3.0"), ("awrepl", "0.2.1")):
        dist_info = tools_dir / pkg / "lib" / "python3.12" / "site-packages" / f"{pkg}-{ver}.dist-info"
        dist_info.mkdir(parents=True)
        (dist_info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {pkg}\nVersion: {ver}\n\n",
            encoding="utf-8",
        )
        exe = bin_dir / pkg
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("UV_TOOL_DIR", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(
        harness_parts.shutil,
        "which",
        lambda cmd: str(bin_dir / cmd) if (bin_dir / cmd).is_file() else None,
    )

    # Pip-declared brick installed in its own uv tool venv
    row_node = harness_parts.probe(
        {"id": "awnode", "install": "pip install awnode"},
        pip_probe=lambda _dist: None,
    )
    assert row_node["state"] == "installed"
    assert row_node["version"] == "0.3.7"
    assert row_node["via"] == "uv-tool"

    # Brick with install=None (like awneuron in family.json) installed via uv tool
    row_neuron = harness_parts.probe(
        {"id": "awneuron", "install": None},
        pip_probe=lambda _dist: None,
    )
    assert row_neuron["state"] == "installed"
    assert row_neuron["version"] == "0.3.0"
    assert row_neuron["via"] == "uv-tool"

    # Truly absent brick with install=None remains unknown
    row_absent = harness_parts.probe(
        {"id": "awghost", "install": None},
        pip_probe=lambda _dist: None,
    )
    assert row_absent["state"] == "unknown"


# ---------------------------------------------------------------------------
# 5. aitherbits-4b-v3-omni in models catalog + model_licenses.yaml
# ---------------------------------------------------------------------------


def test_aitherbits_4b_v3_omni_in_models_catalogue_and_licenses(capsys):
    import yaml

    from adk.models import catalogue, cli as models_cli

    cat = catalogue.load()
    model = catalogue.get(cat, "aitherbits-4b-v3-omni")
    assert model["file"] == "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf"
    assert model["size_mb"] == 1433
    assert model["size_bytes"] == 1502550848
    assert model["quant"] == "PTQ2_A32"
    assert model["runtime"] == "awzeal-bonsai"
    assert model["licence"]["name"] == "ORRL-1.0"
    assert catalogue.licence_verdict(model).allowed is True

    # Verify bundled model_licenses.yaml agrees
    lic_path = Path(__file__).resolve().parents[1] / "adk" / "data" / "model_licenses.yaml"
    lic_doc = yaml.safe_load(lic_path.read_text(encoding="utf-8"))
    rec = lic_doc["models"]["aitherbits-4b-v3-omni"]
    assert rec["license"] == "ORRL-1.0"
    assert rec["license_flags"]["redistribution_ok"] is True

    # Fits both GPU and CPU-only compact boxes
    fit_gpu = catalogue.classify_fit(cat, model, vram_mb=4096, ram_mb=8192, free_disk_mb=10240)
    assert fit_gpu["fit"] == "perfect" and fit_gpu["mode"] == "gpu"

    fit_cpu = catalogue.classify_fit(
        cat, model, vram_mb=0, ram_mb=4096, free_disk_mb=10240, cpu_only=True
    )
    assert fit_cpu["fit"] == "cpu_only" and fit_cpu["mode"] == "cpu"

    # Compact 4 GB CPU machine recommends aitherbits-4b-v3-omni in fit presets
    matrix_4g_cpu = catalogue.fit_matrix(
        cat, vram_mb=0, ram_mb=4096, free_disk_mb=10240, cpu_only=True
    )
    assert matrix_4g_cpu["presets"]["flagship"]["recommended"] == "aitherbits-4b-v3-omni"
    assert matrix_4g_cpu["presets"]["assistant"]["recommended"] == "aitherbits-4b-v3-omni"

    # Visible in `adk models list --json`
    assert models_cli.main(["list", "--budget-mb", "4096", "--json"]) == 0
    rows = {r["id"]: r for r in json.loads(capsys.readouterr().out)["models"]}
    assert "aitherbits-4b-v3-omni" in rows
    assert rows["aitherbits-4b-v3-omni"]["allowed"] is True
    assert rows["aitherbits-4b-v3-omni"]["fits"] is True


# ---------------------------------------------------------------------------
# 6. adk create-app offline fallback scaffold (no HTTP 404)
# ---------------------------------------------------------------------------


def test_create_app_offline_fallback_scaffold(tmp_path: Path, monkeypatch):
    from adk import cli

    out_dir = tmp_path / "pulse-demo"
    monkeypatch.delenv("AITHER_WORKSPACE_SCAFFOLD", raising=False)
    monkeypatch.delenv("AITHER_WORKSPACE_SCAFFOLD_URL", raising=False)
    monkeypatch.chdir(tmp_path)

    args = argparse.Namespace(
        name="Pulse Demo",
        output=str(out_dir),
        subdomain="",
        company="Acme",
        industry="devops",
        description="Local ops assistant",
        color="#111111",
        llm_provider="aitheros",
        force=False,
    )
    rc = cli.cmd_create_app(args)
    assert rc == 0

    for fname in ("app.py", "agent.py", "config.yaml", "requirements.txt", "Dockerfile", "docker-compose.yml"):
        assert (out_dir / fname).is_file(), f"missing {fname}"

    # Generated Python modules must be syntactically valid and wire FastAPI + AitherAgent
    app_src = (out_dir / "app.py").read_text(encoding="utf-8")
    agent_src = (out_dir / "agent.py").read_text(encoding="utf-8")
    ast.parse(app_src)
    ast.parse(agent_src)
    assert "FastAPI" in app_src and '"/health"' in app_src and '"/chat"' in app_src
    assert "AitherAgent" in agent_src

    # Re-running without --force refuses overwrite; with --force succeeds
    assert cli.cmd_create_app(args) == 1
    args.force = True
    assert cli.cmd_create_app(args) == 0


def test_create_app_falls_back_when_scaffold_url_404s(tmp_path: Path, monkeypatch):
    from urllib.error import HTTPError

    from adk import cli

    out_dir = tmp_path / "fallback-app"
    monkeypatch.delenv("AITHER_WORKSPACE_SCAFFOLD", raising=False)
    monkeypatch.setenv("AITHER_WORKSPACE_SCAFFOLD_URL", "https://example.invalid/scaffold.py")
    monkeypatch.chdir(tmp_path)

    def fake_retrieve(url, _dst):
        raise HTTPError(url, 404, "Not Found", {}, None)

    args = argparse.Namespace(
        name="Fallback App",
        output=str(out_dir),
        subdomain="",
        company="",
        industry="general",
        description="",
        color="#6366f1",
        llm_provider="aitheros",
        force=False,
    )
    with patch("urllib.request.urlretrieve", side_effect=fake_retrieve):
        rc = cli.cmd_create_app(args)

    assert rc == 0
    assert (out_dir / "app.py").is_file()
    assert (out_dir / "agent.py").is_file()


# ---------------------------------------------------------------------------
# 7. adk doctor does not report GPU absence as failing check #1 when a brain answers
# ---------------------------------------------------------------------------


def test_doctor_gpu_absence_is_not_a_failure_when_cpu_or_cloud_brain_answers():
    from adk import doctor

    results = [
        {
            "name": "Brain",
            "passed": True,
            "warned": False,
            "severity": 0,
            "summary": "Brain: bonsai-local http://127.0.0.1:8090/v1 answers",
            "output": "  [OK] Brain: bonsai-local http://127.0.0.1:8090/v1 answers\n",
            "remedy": "run `adk setup`, then `adk backend test`",
        },
        {
            "name": "GPU",
            "passed": False,
            "warned": False,
            "severity": 1,
            "summary": "GPU: none detected",
            "output": "  [!!] GPU: none detected\n",
            "remedy": "run `adk setup` (it picks a CPU or cloud backend)",
        },
        {
            "name": "Python",
            "passed": True,
            "warned": False,
            "severity": 0,
            "summary": "Python 3.12.16",
            "output": "  [OK] Python 3.12.16\n",
            "remedy": "install Python >= 3.10",
        },
    ]

    marked = doctor.mark_brain_alternatives(results)
    by_name = {r["name"]: r for r in marked}
    assert by_name["GPU"]["passed"] is True
    assert by_name["GPU"]["severity"] == 0
    assert by_name["GPU"]["warned"] is False

    rendered = "\n".join(doctor.render_doctor(marked, "4.2.8"))
    assert "Nothing needs you — 3/3 checks passed." in rendered
    assert "adk setup" not in rendered


def test_doctor_gpu_still_reports_when_no_brain_answers():
    from adk import doctor

    results = [
        {
            "name": "Brain",
            "passed": False,
            "warned": False,
            "severity": 2,
            "summary": "Brain: no backend answers",
            "output": "  [--] Brain: no backend answers\n",
            "remedy": "run `adk setup`, then `adk backend test`",
        },
        {
            "name": "GPU",
            "passed": False,
            "warned": False,
            "severity": 1,
            "summary": "GPU: none detected",
            "output": "  [!!] GPU: none detected\n",
            "remedy": "run `adk setup` (it picks a CPU or cloud backend)",
        },
    ]

    marked = doctor.mark_brain_alternatives(results)
    by_name = {r["name"]: r for r in marked}
    assert by_name["GPU"]["passed"] is False


# ---------------------------------------------------------------------------
# 8. Cloud APIs + Google Antigravity / Google AI Plan OAuth backend flows
# ---------------------------------------------------------------------------


def test_backend_switch_local_to_google_ai_plan_and_local_bridge_and_back(
    tmp_path: Path, monkeypatch
):
    from adk import cli, config as adk_cfg

    cfg_path = tmp_path / "config.json"
    adk_cfg.save_saved_config(
        {
            "setup_backend": "bonsai",
            "default_backend": "bonsai-local",
            "inference_url": "http://127.0.0.1:8090/v1",
            "inference_model": "bonsai-27b",
            "default_model": "bonsai-27b",
        },
        config_path=cfg_path,
    )

    monkeypatch.setattr(cli, "load_saved_config", lambda: adk_cfg.load_saved_config(cfg_path))
    monkeypatch.setattr(
        cli,
        "save_saved_config",
        lambda data, **kw: adk_cfg.save_saved_config(data, config_path=cfg_path, **kw),
    )

    # Switch local -> Google AI Plan via google-ai-ultra alias
    rc = cli.cmd_backend(
        argparse.Namespace(
            backend_command="set",
            provider="google-ai-ultra",
            api_key=None,
            base_url=None,
            model=None,
        )
    )
    assert rc == 0
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["default_backend"] == "google-ai-plan"
    assert "inference_url" not in saved
    assert "default_model" not in saved
    assert "inference_model" not in saved
    assert "setup_backend" not in saved

    # Switch Google AI Plan -> local-bridge (:8287)
    monkeypatch.delenv("AITHER_LOCAL_BRIDGE_URL", raising=False)
    rc = cli.cmd_backend(
        argparse.Namespace(
            backend_command="set",
            provider="local-bridge",
            api_key=None,
            base_url=None,
            model=None,
        )
    )
    assert rc == 0
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["default_backend"] == "local-bridge"
    assert saved["inference_url"] == "http://127.0.0.1:8287/v1"

    # Switch local-bridge -> gemini with --api-key stores gemini_api_key and clears local URL
    rc = cli.cmd_backend(
        argparse.Namespace(
            backend_command="set",
            provider="gemini",
            api_key="test-gemini-key",
            base_url=None,
            model="gemini-2.5-flash",
        )
    )
    assert rc == 0
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["default_backend"] == "gemini"
    assert saved["gemini_api_key"] == "test-gemini-key"
    assert saved["default_model"] == "gemini-2.5-flash"
    assert "inference_url" not in saved

    # Config.from_env picks up gemini_api_key and has no stale local llm_base_url
    _orig_load = adk_cfg.load_saved_config
    monkeypatch.setattr(adk_cfg, "load_saved_config", lambda p=None: _orig_load(p or cfg_path))
    monkeypatch.delenv("AITHER_LLM_BACKEND", raising=False)
    monkeypatch.delenv("AITHER_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("AITHER_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    live_cfg = adk_cfg.Config.from_env()
    assert live_cfg.llm_backend == "gemini"
    assert live_cfg.gemini_api_key == "test-gemini-key"
    assert live_cfg.llm_base_url == ""

    # Switch back to bonsai-local restores loopback :8090 and drops gemini model
    rc = cli.cmd_backend(
        argparse.Namespace(
            backend_command="set",
            provider="bonsai-local",
            api_key=None,
            base_url=None,
            model=None,
        )
    )
    assert rc == 0
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["default_backend"] == "bonsai-local"
    assert saved["inference_url"] == "http://127.0.0.1:8090/v1"
    assert "default_model" not in saved


def test_auth_google_ai_plan_set_default_clears_stale_local_config(tmp_path: Path, monkeypatch):
    from adk import config as adk_cfg
    from adk.commands import auth as auth_cmd

    cfg_path = tmp_path / "config.json"
    adk_cfg.save_saved_config(
        {
            "setup_backend": "bonsai",
            "default_backend": "bonsai-local",
            "inference_url": "http://127.0.0.1:8090/v1",
            "default_model": "bonsai-27b",
            "inference_model": "bonsai-27b",
        },
        config_path=cfg_path,
    )

    monkeypatch.setattr(adk_cfg, "_CONFIG_PATH", cfg_path)
    monkeypatch.setattr(adk_cfg, "_CONFIG_PATH_JSON", cfg_path)
    monkeypatch.setattr(adk_cfg, "_CONFIG_PATH_YAML", tmp_path / "config.yaml")

    fake_cred = SimpleNamespace(jwk_thumbprint="abcdef1234567890", client_id="cid", expires_at=9999999999.0, bound_at=0)

    class _FakeStore:
        storage_backend = "memory"

        def load(self, verify_binding=False):
            return fake_cred

        def binding_status(self, _cred):
            return "unsealed"

    async def _fake_login(**_kw):
        return fake_cred

    monkeypatch.setattr(auth_cmd, "login_google_ai_plan", _fake_login)
    monkeypatch.setattr(auth_cmd, "_probe_local_bridge", lambda: {"url": "http://127.0.0.1:8287", "reachable": False, "marker_ok": False})

    args = SimpleNamespace(
        auth_provider="google-ai-plan",
        action="login",
        client_id=None,
        client_secret_stdin=False,
        no_browser=True,
        set_default=True,
        json=False,
    )
    lines: list[str] = []
    rc = auth_cmd.cmd_auth(args, out=lines.append, store=_FakeStore())
    assert rc == 0

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["default_backend"] == "google-ai-plan"
    assert "inference_url" not in saved
    assert "default_model" not in saved
    assert "inference_model" not in saved
    assert "setup_backend" not in saved


def test_keys_set_gemini_and_onboarding_google_ai_ultra_aliases(tmp_path: Path, monkeypatch):
    from adk import cli, config as adk_cfg
    from adk.llm import onboarding

    assert onboarding.resolve_name("google-ai-ultra") == "google-ai-plan"
    assert onboarding.resolve_name("antigravity") == "google-ai-plan"
    g_plan = onboarding.guide("google-ai-ultra")
    assert "adk auth google-ai-plan --set-default" in g_plan
    assert "adk ask" not in g_plan

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(cli, "_push_key_to_vault", lambda *_a, **_k: False)
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    rc = cli.cmd_keys(argparse.Namespace(keys_command="set", provider="gemini", key="AIza-test-key"))
    assert rc == 0

    cfg = adk_cfg.Config(data_dir=str(fake_home / ".aither"), gemini_api_key="")
    cfg._apply_provider_keys()
    assert cfg.gemini_api_key == "AIza-test-key"


def test_quickstart_cloud_switches_from_local_and_clears_stale_local_config(
    tmp_path: Path, monkeypatch
):
    from adk import cli, config as adk_cfg

    cfg_path = tmp_path / "config.json"
    adk_cfg.save_saved_config(
        {
            "setup_backend": "bonsai",
            "default_backend": "bonsai-local",
            "inference_url": "http://127.0.0.1:8090/v1",
            "default_model": "bonsai-27b",
            "inference_model": "bonsai-27b",
        },
        config_path=cfg_path,
    )
    monkeypatch.setattr(cli, "load_saved_config", lambda: adk_cfg.load_saved_config(cfg_path))
    monkeypatch.setattr(
        cli,
        "save_saved_config",
        lambda data, **kw: adk_cfg.save_saved_config(data, config_path=cfg_path, **kw),
    )
    monkeypatch.setattr(cli, "_load_provider_keys", lambda: {"openai": "sk-test-123456"})
    monkeypatch.setattr(cli, "_save_provider_keys", lambda _d: None)
    monkeypatch.setattr(cli, "cmd_routing", lambda _a: 0)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")

    with patch("httpx.post", side_effect=OSError("offline")):
        rc = cli.cmd_quickstart(argparse.Namespace(cloud=True, api_key=None))
    assert rc == 0

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["setup_backend"] == "cloud"
    assert saved["cloud_mode"] == "cloud_first"
    assert "openai" in saved["configured_providers"]
    assert "default_backend" not in saved
    assert "inference_url" not in saved
    assert "default_model" not in saved
    assert "inference_model" not in saved


def test_create_app_scaffold_supports_local_cloud_and_google_oauth_env(
    tmp_path: Path, monkeypatch
):
    from adk import cli

    out_dir = tmp_path / "hybrid-app"
    monkeypatch.delenv("AITHER_WORKSPACE_SCAFFOLD", raising=False)
    monkeypatch.delenv("AITHER_WORKSPACE_SCAFFOLD_URL", raising=False)
    monkeypatch.chdir(tmp_path)

    args = argparse.Namespace(
        name="Hybrid App",
        output=str(out_dir),
        subdomain="",
        company="",
        industry="general",
        description="",
        color="#6366f1",
        llm_provider="google-ai-plan",
        force=False,
    )
    assert cli.cmd_create_app(args) == 0

    compose = (out_dir / "docker-compose.yml").read_text(encoding="utf-8")
    # Must NOT force a hardcoded local :8090 inference_url over cloud/OAuth backends
    assert "AITHER_LLM_BASE_URL=${AITHER_LLM_BASE_URL:-}" in compose
    assert "AITHER_LLM_BACKEND=${AITHER_LLM_BACKEND:-google-ai-plan}" in compose
    assert "OPENAI_API_KEY=" in compose
    assert "ANTHROPIC_API_KEY=" in compose
    assert "GEMINI_API_KEY=" in compose
    assert "AITHER_LOCAL_BRIDGE_URL=" in compose
    assert "AITHER_GOOGLE_AI_PLAN_CLIENT_ID=" in compose

    agent_src = (out_dir / "agent.py").read_text(encoding="utf-8")
    ast.parse(agent_src)
    assert "Config.from_env()" in agent_src


def test_try_cloud_apis_picks_up_gemini_and_openrouter_and_keeps_priority(monkeypatch):
    import asyncio

    from adk.config import Config
    from adk.llm import LLMRouter

    for var in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
        "MOONSHOT_API_KEY",
        "DEEPSEEK_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    # Gemini via Config.gemini_api_key
    r_gem = LLMRouter(config=Config(gemini_api_key="AIza-cfg-key"))
    prov = asyncio.run(r_gem._try_cloud_apis())
    assert prov is not None and r_gem.provider_name == "gemini"

    # Gemini via GOOGLE_API_KEY env fallback (when config is None)
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza-env-google")
    r_goog = LLMRouter()
    r_goog._config = None
    prov = asyncio.run(r_goog._try_cloud_apis())
    assert prov is not None and r_goog.provider_name == "gemini"
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    # OpenRouter via Config.openrouter_api_key
    r_or = LLMRouter(config=Config(openrouter_api_key="sk-or-cfg-key"))
    prov = asyncio.run(r_or._try_cloud_apis())
    assert prov is not None and r_or.provider_name == "openrouter"

    # OpenRouter via env fallback (when config is None)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env-key")
    r_or_env = LLMRouter()
    r_or_env._config = None
    prov = asyncio.run(r_or_env._try_cloud_apis())
    assert prov is not None and r_or_env.provider_name == "openrouter"
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    # Anthropic -> OpenAI priority preserved over Gemini/OpenRouter
    r_prio = LLMRouter(
        config=Config(
            anthropic_api_key="sk-ant-1",
            openai_api_key="sk-oai-1",
            gemini_api_key="AIza-1",
            openrouter_api_key="sk-or-1",
        )
    )
    asyncio.run(r_prio._try_cloud_apis())
    assert r_prio.provider_name == "anthropic"

    r_prio2 = LLMRouter(
        config=Config(openai_api_key="sk-oai-1", gemini_api_key="AIza-1", openrouter_api_key="sk-or-1")
    )
    asyncio.run(r_prio2._try_cloud_apis())
    assert r_prio2.provider_name == "openai"

    # DeepSeek remains excluded from auto-selection
    r_ds = LLMRouter(config=Config(deepseek_api_key="sk-ds-1"))
    assert asyncio.run(r_ds._try_cloud_apis()) is None


def test_deploy_agent_docker_forwards_env_by_name_without_leaking_secrets(
    tmp_path: Path, capsys, monkeypatch
):
    from adk import cli

    project = tmp_path / "cloud-docker-agent"
    project.mkdir()
    (project / "agent.py").write_text("from adk import AitherAgent\nagent = AitherAgent('x')\n", encoding="utf-8")

    secrets = {
        "AITHER_API_KEY": "aither_sk_super_secret_12345",
        "OPENAI_API_KEY": "sk-openai-super-secret-67890",
        "ANTHROPIC_API_KEY": "sk-ant-super-secret-abcde",
        "GEMINI_API_KEY": "AIza-super-secret-fghij",
        "OPENROUTER_API_KEY": "sk-or-super-secret-klmno",
    }
    for k, v in secrets.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("AITHER_LLM_BACKEND", "openrouter")
    monkeypatch.setenv("AITHER_LOCAL_BRIDGE_URL", "http://127.0.0.1:8287")

    args = argparse.Namespace(
        name="cloud-bot",
        directory=str(project),
        api_key=None,
        gateway=None,
        capabilities=None,
        description=None,
        version=None,
        target="docker",
        port=8089,
        dry_run=True,
    )
    assert cli.cmd_deploy(args) == 0
    out = capsys.readouterr().out

    # Every set var is forwarded via `-e KEY`, and ZERO secret values appear in output
    for k in (
        "AITHER_LLM_BACKEND",
        "AITHER_LOCAL_BRIDGE_URL",
        "AITHER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        assert f"-e {k}" in out
        assert f"{k}=" not in out
    for secret_val in secrets.values():
        assert secret_val not in out

    # Non-dry-run also never puts raw secret values in docker run argv
    args_real = argparse.Namespace(**{**vars(args), "dry_run": False})
    cmds: list[list[str]] = []

    def fake_run(cmd, **_kw):
        cmds.append(list(cmd))
        return SimpleNamespace(returncode=0)

    with patch("shutil.which", return_value="/usr/bin/docker"), \
         patch("subprocess.run", side_effect=fake_run):
        assert cli.cmd_deploy(args_real) == 0

    run_cmds = [c for c in cmds if c[:2] == ["docker", "run"]]
    assert len(run_cmds) == 1
    run_argv = run_cmds[0]
    joined = " ".join(run_argv)
    for secret_val in secrets.values():
        assert secret_val not in joined
    assert "-e" in run_argv and "OPENAI_API_KEY" in run_argv and "AITHER_LLM_BACKEND" in run_argv


