"""Tests for `adk auth approve` and phone-camera App Link normalization."""

from __future__ import annotations

import argparse
import json

from adk.commands.auth import (
    approve_device_code,
    cmd_auth,
    normalize_device_user_code,
    phone_link_url,
    register_parser,
)


def test_normalize_device_user_code_formats():
    assert normalize_device_user_code("abcd2345") == "ABCD-2345"
    assert normalize_device_user_code("  yjqa-xtm4  ") == "YJQA-XTM4"
    assert normalize_device_user_code("https://app.aitherium.com/auth/device?code=s9hv-z2ba") == "S9HV-Z2BA"
    assert normalize_device_user_code("https://idp.aitherium.com/link?user_code=6W2Z-LEJC") == "6W2Z-LEJC"
    assert normalize_device_user_code("aither://link?code=abcd-9999") == "ABCD-9999"
    assert normalize_device_user_code("short") is None
    assert normalize_device_user_code("way-too-long") is None
    assert normalize_device_user_code("") is None
    assert normalize_device_user_code("bad!code") is None


def test_phone_link_url():
    assert phone_link_url("yjqa-xtm4") == "https://app.aitherium.com/auth/device?code=YJQA-XTM4"
    assert phone_link_url("nope") == ""


def test_approve_device_code_happy_path():
    seen = {}

    def fake_opener(req, timeout):
        seen["url"] = req.full_url
        seen["method"] = req.get_method()
        seen["auth"] = req.get_header("Authorization")
        return 200, {"status": "authorized", "client_name": "awnix0-laptop"}

    status, body = approve_device_code(
        "yjqa-xtm4",
        identity_url="https://idp.aitherium.com/identity",
        token="tok_test_123",
        opener=fake_opener,
    )
    assert status == 200
    assert body["status"] == "authorized"
    assert seen["url"] == "https://idp.aitherium.com/identity/auth/device/authorize?user_code=YJQA-XTM4"
    assert seen["method"] == "POST"
    assert seen["auth"] == "Bearer tok_test_123"


def test_cmd_auth_approve_cli_and_json():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    register_parser(sub)
    args = parser.parse_args(["auth", "approve", "https://idp.aitherium.com/link?user_code=ab12-cd34", "--json"])

    lines: list[str] = []
    rc = cmd_auth(
        args,
        out=lines.append,
        approve_token="tok_live",
        approve_opener=lambda req, t: (200, {"status": "authorized", "client_name": "adk"}),
    )
    assert rc == 0
    payload = json.loads("\n".join(lines))
    assert payload["ok"] is True
    assert payload["user_code"] == "AB12-CD34"


def test_cmd_auth_approve_404_and_invalid():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    register_parser(sub)

    lines: list[str] = []
    args_404 = parser.parse_args(["auth", "approve", "ABCD-2345"])
    rc = cmd_auth(
        args_404,
        out=lines.append,
        approve_token="tok_live",
        approve_opener=lambda req, t: (404, {"detail": "Invalid or expired code"}),
    )
    assert rc == 1
    assert "not found or has expired" in lines[0]

    lines_bad: list[str] = []
    args_bad = parser.parse_args(["auth", "approve", "bad"])
    rc_bad = cmd_auth(args_bad, out=lines_bad.append, approve_token="tok_live")
    assert rc_bad == 1
    assert "ABCD-2345" in lines_bad[0]
