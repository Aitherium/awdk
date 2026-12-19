"""Verify `adk secret set` automatically mirrors secrets into fleet AitherSecrets."""
from __future__ import annotations

import argparse
import json
from unittest import mock

import adk.cli as cli


def _make_args(**kw):
    defaults = {
        "secret_command": "set",
        "name": "TEST_MIRROR_KEY",
        "value": "whsec_unit_test_dummy_value_99999",
        "from_file": None,
        "stdin": False,
        "delete_source": False,
        "local_only": False,
    }
    defaults.update(kw)
    return argparse.Namespace(**defaults)


def test_secret_set_mirrors_to_fleet_by_default(capsys):
    mirrored = []

    def fake_mirror(name, value):
        mirrored.append((name, value))
        return True, "fleet-bridge (aither_secret.py)"

    with mock.patch("adk.builtin_tools.secret_set", return_value=json.dumps({"success": True})),          mock.patch.object(cli, "_mirror_secret_to_fleet", side_effect=fake_mirror):
        rc = cli.cmd_secret(_make_args())

    assert rc == 0
    assert mirrored == [("TEST_MIRROR_KEY", "whsec_unit_test_dummy_value_99999")]
    out = capsys.readouterr().out
    assert "Mirrored to fleet AitherSecrets" in out
    assert "whsec_unit_test_dummy_value_99999" not in out


def test_secret_set_local_only_skips_fleet_mirror(capsys):
    with mock.patch("adk.builtin_tools.secret_set", return_value=json.dumps({"success": True})),          mock.patch.object(cli, "_mirror_secret_to_fleet") as m_mirror:
        rc = cli.cmd_secret(_make_args(local_only=True))

    assert rc == 0
    m_mirror.assert_not_called()
    out = capsys.readouterr().out
    assert "Stored secret 'TEST_MIRROR_KEY'" in out
    assert "whsec_unit_test_dummy_value_99999" not in out


def test_secret_set_fail_soft_when_fleet_unreachable(capsys):
    with mock.patch("adk.builtin_tools.secret_set", return_value=json.dumps({"success": True})),          mock.patch.object(cli, "_mirror_secret_to_fleet", return_value=(False, "fleet vault unreachable")):
        rc = cli.cmd_secret(_make_args())

    assert rc == 0
    out = capsys.readouterr().out
    assert "local keyring only" in out
    assert "whsec_unit_test_dummy_value_99999" not in out
