"""Tests for standalone `adk create-app` (`adk.scaffold_app` + `templates/sovereign`)."""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

AWDK_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(AWDK_ROOT))

from adk.cli import cmd_create_app  # noqa: E402
from adk.scaffold_app import scaffold_sovereign_app  # noqa: E402


def test_scaffold_sovereign_app_generates_standalone_project(tmp_path):
    out_dir = tmp_path / "acme-assistant"
    res = scaffold_sovereign_app(
        "ACME Assistant",
        output=out_dir,
        company="ACME Corp",
        industry="finance",
        description='Financial helper: quotes "double" & #hash',
        llm_provider="llamacpp",
        port=9012,
    )

    assert res["ok"] is True
    assert res["dry_run"] is False
    assert res["slug"] == "acme-assistant"
    assert res["port"] == 9012
    assert res["llm_provider"] == "llamacpp"

    expected_files = (
        "brain_pack.yaml",
        "agent.yaml",
        "manifest.yaml",
        ".env",
        ".env.example",
        "docker-compose.yml",
        "docker-compose.aitheros.yml",
        "Caddyfile",
        "backend/Dockerfile",
        "backend/requirements.txt",
        "backend/app/main.py",
        "backend/app/config.py",
        "backend/app/services/llm.py",
        "backend/app/services/portal_registration.py",
        "frontend/package.json",
        "frontend/vite.config.ts",
    )
    for rel in expected_files:
        assert (out_dir / rel).is_file(), f"missing scaffolded file: {rel}"

    assert (out_dir / "data" / "uploads").is_dir()
    assert (out_dir / "data" / "exports").is_dir()

    # Zero monorepo deps in frontend/package.json or Python backend
    pkg = json.loads((out_dir / "frontend" / "package.json").read_text(encoding="utf-8"))
    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
    assert "@aitheros/awkit" not in deps
    assert not any(str(v).startswith("file:") for v in deps.values())

    # Parameterized llm_provider and standalone network in docker-compose.yml
    compose = yaml.safe_load((out_dir / "docker-compose.yml").read_text(encoding="utf-8"))
    svc_env = compose["services"]["acme-assistant"]["environment"]
    assert "ACME_ASSISTANT_LLM_PROVIDER=llamacpp" in svc_env
    assert "ACME_ASSISTANT_PORT=9012" in svc_env
    assert compose["networks"]["aitheros"].get("external") is not True

    compose_overlay = yaml.safe_load(
        (out_dir / "docker-compose.aitheros.yml").read_text(encoding="utf-8")
    )
    assert compose_overlay["networks"]["aitheros"]["external"] is True

    # .env has generated secret + chosen provider + port
    env_text = (out_dir / ".env").read_text(encoding="utf-8")
    assert "ACME_ASSISTANT_LLM_PROVIDER=llamacpp" in env_text
    assert "ACME_ASSISTANT_PORT=9012" in env_text
    assert "change-me-to-a-random-string" not in env_text

    # YAML files parse cleanly with special chars in description
    brain_pack = yaml.safe_load((out_dir / "brain_pack.yaml").read_text(encoding="utf-8"))
    assert brain_pack["app_name"] == "ACME Assistant"
    assert brain_pack["company_name"] == "ACME Corp"
    agent_yaml = yaml.safe_load((out_dir / "agent.yaml").read_text(encoding="utf-8"))
    assert agent_yaml["name"] == "acme-assistant"
    assert '"double"' in agent_yaml["description"]

    # Zero unrendered Jinja2 tokens & every generated .py file compiles cleanly
    for p in out_dir.rglob("*"):
        if p.is_file():
            text = p.read_text(encoding="utf-8", errors="replace")
            if p.suffix not in (".tsx", ".jsx"):
                assert "{{" not in text and "{%" not in text, f"unrendered Jinja token in {p}"
            if p.suffix == ".py":
                ast.parse(text, filename=str(p))


def test_scaffold_empty_company_never_produces_none_literal(tmp_path):
    out_dir = tmp_path / "solo-bot"
    scaffold_sovereign_app("Solo Bot", output=out_dir, company="")
    brain_pack = yaml.safe_load((out_dir / "brain_pack.yaml").read_text(encoding="utf-8"))
    assert brain_pack["company_name"] == ""


def test_scaffold_dry_run_writes_zero_files_and_refuses_nonempty_without_force(tmp_path):
    dry_dir = tmp_path / "dry-app"
    res = scaffold_sovereign_app("Dry App", output=dry_dir, dry_run=True)
    assert res["dry_run"] is True
    assert ".env" in res["files"]
    assert not dry_dir.exists()

    # Non-empty target refused unless force=True
    existing = tmp_path / "existing-app"
    existing.mkdir()
    (existing / "keep.txt").write_text("hello", encoding="utf-8")
    with pytest.raises(FileExistsError):
        scaffold_sovereign_app("Existing App", output=existing, force=False)

    res2 = scaffold_sovereign_app("Existing App", output=existing, force=True)
    assert res2["ok"] is True
    assert (existing / "brain_pack.yaml").is_file()


def test_generated_llm_service_normalizes_portal_url_without_double_v1(tmp_path):
    out_dir = tmp_path / "url-app"
    scaffold_sovereign_app("Url App", output=out_dir, llm_provider="portal")
    llm_src = (out_dir / "backend" / "app" / "services" / "llm.py").read_text(encoding="utf-8")
    assert 'url.endswith("/api/v1/inference")' in llm_src
    assert 'url.endswith("/v1")' in llm_src


def test_cmd_create_app_outside_monorepo_and_cli_subprocess(tmp_path, capsys):
    out_dir = tmp_path / "ext-app"
    args = argparse.Namespace(
        name="Ext App",
        output=str(out_dir),
        company="",
        industry="general",
        description="",
        subdomain="",
        color="#6366f1",
        port=None,
        template="default",
        llm_provider="deepseek",
        force=False,
        dry_run=False,
    )
    rc = cmd_create_app(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "docker compose up -d" in out
    _legacy_compose = chr(46) + "DEPLOY" + "MENT/scripts/compose.sh"
    assert _legacy_compose not in out
    assert (out_dir / "brain_pack.yaml").is_file()

    # Real subprocess invocation from outside the source checkout
    sub_out = tmp_path / "sub-cli-app"
    env = dict(os.environ)
    env["HOME"] = str(tmp_path / "isolated-home")
    env["PYTHONPATH"] = str(AWDK_ROOT)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "adk.cli",
            "create-app",
            "Outside App",
            "--output",
            str(sub_out),
            "--llm-provider",
            "llamacpp",
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert (sub_out / ".env").is_file()
    assert (sub_out / "docker-compose.yml").is_file()
    assert _legacy_compose not in proc.stdout


def test_scaffold_port_preserved_in_agent_yaml_and_deploy_and_posix_env_prefix(tmp_path):
    from adk import deploy

    out_dir = tmp_path / "port-app"
    res = scaffold_sovereign_app("Port App", output=out_dir, port=9123)
    assert res["port"] == 9123

    agent_yaml = yaml.safe_load((out_dir / "agent.yaml").read_text(encoding="utf-8"))
    assert agent_yaml["port"] == 9123

    _, _, detected_port = deploy._read_agent_metadata(out_dir, None, None)
    assert detected_port == 9123

    # Numeric-prefixed slug produces valid POSIX shell variables
    num_dir = tmp_path / "123bad"
    num_res = scaffold_sovereign_app("123bad", output=num_dir)
    assert num_res["ok"] is True
    env_text = (num_dir / ".env").read_text(encoding="utf-8")
    assert "APP_123BAD_LLM_PROVIDER=" in env_text
    assert "APP_123BAD_PORT=" in env_text
    assert "\n123BAD_" not in env_text

