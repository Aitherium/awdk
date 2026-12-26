"""Tests for ``adk enterprise`` (init, up, down, doctor, backup)."""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import stat
from pathlib import Path

import pytest

from adk.commands import enterprise as ent


def _parse(argv: list[str]) -> argparse.Namespace:
    root = argparse.ArgumentParser(prog="adk")
    sub = root.add_subparsers(dest="command")
    ent.register_parser(sub)
    return root.parse_args(["enterprise", *argv])


def test_init_embedded_generates_0600_secrets_and_never_leaks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "stack"
    args = _parse([
        "init",
        "--dir",
        str(target),
        "--org",
        "Northstar Logistics",
        "--domain",
        "northstar.internal",
        "--postgres-mode",
        "embedded",
        "--non-interactive",
        "--json",
    ])
    rc = ent.cmd_enterprise(args)
    assert rc == 0

    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["postgres_mode"] == "embedded"
    assert payload["postgres_host"] == "postgres"
    assert payload["postgres_sslmode"] == "disable"

    env_path = target / ent.ENV_FILENAME
    assert env_path.is_file()
    if os.name == "posix":
        mode = stat.S_IMODE(env_path.stat().st_mode)
        assert mode == 0o600

    env_map = ent.parse_env_file(env_path)
    assert env_map["OPENAW_ORG_NAME"] == "Northstar Logistics"
    assert env_map["OPENAW_DOMAIN"] == "hub.northstar.internal"
    assert env_map["POSTGRES_MODE"] == "embedded"
    assert "REPLACE_WITH_" not in env_path.read_text(encoding="utf-8")

    # Verify exact 32-byte base64 master keys and 64-hex secrets
    for key in ent.BASE64_32_KEYS:
        raw = base64.b64decode(env_map[key], validate=True)
        assert len(raw) == 32
        assert env_map[key] not in out
    for key in ent.HEX_64_KEYS:
        assert len(env_map[key]) == 64
        assert env_map[key] not in out
    assert env_map["POSTGRES_PASSWORD"] not in out


def test_up_dry_run_switches_embedded_db_profile_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Embedded Postgres mode -> includes --profile embedded-db
    emb_dir = tmp_path / "emb"
    emb_dir.mkdir()
    (emb_dir / ent.COMPOSE_FILENAME).write_text("services: {}\n", encoding="utf-8")
    assert ent.cmd_enterprise(
        _parse(["init", "--dir", str(emb_dir), "--postgres-mode", "embedded", "-y"])
    ) == 0
    capsys.readouterr()

    assert ent.cmd_enterprise(
        _parse(["up", "--dir", str(emb_dir), "--dry-run", "--json"])
    ) == 0
    emb_out = json.loads(capsys.readouterr().out)
    assert emb_out["postgres_mode"] == "embedded"
    assert "embedded-db" in emb_out["profiles"]
    assert "--profile" in emb_out["command"]
    assert "embedded-db" in emb_out["command"]

    # 2. External BYO Postgres mode -> omits embedded-db completely!
    ext_dir = tmp_path / "ext"
    ext_dir.mkdir()
    (ext_dir / ent.COMPOSE_FILENAME).write_text("services: {}\n", encoding="utf-8")
    assert ent.cmd_enterprise(
        _parse([
            "init",
            "--dir",
            str(ext_dir),
            "--postgres-mode",
            "external",
            "--postgres-host",
            "pg.corp.internal",
            "--postgres-port",
            "5433",
            "--postgres-sslmode",
            "verify-full",
            "--postgres-skip-init",
            "--company-brain",
            "-y",
        ])
    ) == 0
    capsys.readouterr()

    assert ent.cmd_enterprise(
        _parse(["up", "--dir", str(ext_dir), "--dry-run", "--json"])
    ) == 0
    ext_out = json.loads(capsys.readouterr().out)
    assert ext_out["postgres_mode"] == "external"
    assert "embedded-db" not in ext_out["profiles"]
    assert "company-brain" in ext_out["profiles"]
    assert "embedded-db" not in ext_out["command"]
    assert "company-brain" in ext_out["command"]


def test_doctor_checks_external_postgres_tcp_and_rejects_placeholders(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    try:
        stack = tmp_path / "byo"
        stack.mkdir()
        (stack / ent.COMPOSE_FILENAME).write_text("services: {}\n", encoding="utf-8")
        assert ent.cmd_enterprise(
            _parse([
                "init",
                "--dir",
                str(stack),
                "--postgres-mode",
                "external",
                "--postgres-host",
                "127.0.0.1",
                "--postgres-port",
                str(port),
                "--postgres-skip-init",
                "-y",
            ])
        ) == 0
        capsys.readouterr()

        rc = ent.cmd_enterprise(_parse(["doctor", "--dir", str(stack), "--json"]))
        assert rc == 0
        doc = json.loads(capsys.readouterr().out)
        assert doc["ok"] is True
        by_name = {c["name"]: c for c in doc["checks"]}
        assert by_name["external_postgres_tcp"]["ok"] is True
        assert by_name["secret_hygiene"]["ok"] is True

        # Now inject a placeholder -> doctor & up must both fail closed
        env_path = stack / ent.ENV_FILENAME
        raw = env_path.read_text(encoding="utf-8")
        env_path.write_text(
            raw + "\nSESSION_SECRET=REPLACE_WITH_64_HEX_OPENAW_SESSION_SECRET\n",
            encoding="utf-8",
        )
        assert ent.cmd_enterprise(_parse(["doctor", "--dir", str(stack), "--json"])) == 1
        bad = json.loads(capsys.readouterr().out)
        assert bad["ok"] is False
        assert ent.cmd_enterprise(_parse(["up", "--dir", str(stack), "--dry-run"])) == 1
    finally:
        srv.close()


def test_backup_dry_run_builds_vacuum_into_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stack = tmp_path / "bak"
    stack.mkdir()
    (stack / ent.COMPOSE_FILENAME).write_text("services: {}\n", encoding="utf-8")
    assert ent.cmd_enterprise(_parse(["init", "--dir", str(stack), "-y"])) == 0
    capsys.readouterr()

    rc = ent.cmd_enterprise(
        _parse([
            "backup",
            "--dir",
            str(stack),
            "--out",
            str(tmp_path / "snap.sqlite"),
            "--dry-run",
            "--json",
        ])
    )
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True
    assert "--backup" in data["command"]
    assert "src/selfhost-server.mjs" in data["command"]
