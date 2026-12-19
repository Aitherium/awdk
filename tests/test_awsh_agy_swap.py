"""Tests for agy-swap-rs multi-account Antigravity integration in awsh."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from adk.harnesses import agy_swap, mcp_stdio
from adk.harnesses.manager import ManagerError, SessionManager
from adk.harnesses.registry import LaunchSpec, get
from adk.harnesses.session import SessionConfig


def test_validate_account_selector_accepts_valid_and_rejects_flags() -> None:
    assert agy_swap.validate_account_selector("1") == "1"
    assert agy_swap.validate_account_selector("work-main") == "work-main"
    assert agy_swap.validate_account_selector("user.name+1@gmail.com") == "user.name+1@gmail.com"

    for bad in ("", "   ", "--force", "-1", "slot 1", "a;rm -rf /", "a\nb"):
        with pytest.raises(agy_swap.AgySwapError):
            agy_swap.validate_account_selector(bad)


def test_build_isolated_argv_separates_agy_args() -> None:
    argv = agy_swap.build_isolated_argv(
        "2",
        ["-p", "--json should not be eaten", "--model", "gemini-4-neon"],
        agy_swap_bin="/usr/local/bin/agy-swap-rs",
        agy_bin="/usr/local/bin/agy",
        dir_path="/tmp/repo",
    )
    assert argv == [
        "/usr/local/bin/agy-swap-rs",
        "run",
        "--use-account",
        "2",
        "--dir",
        "/tmp/repo",
        "--target",
        "/usr/local/bin/agy",
        "--",
        "-p",
        "--json should not be eaten",
        "--model",
        "gemini-4-neon",
    ]


def test_antigravity_argv_uses_agy_swap_when_account_set() -> None:
    spec = get("antigravity")
    launch_default = LaunchSpec(prompt="hello world")
    default_argv = spec.argv(launch_default)
    assert default_argv[0] == "agentapi"
    assert "new-conversation" in default_argv

    with patch.object(agy_swap, "find_agy_swap_binary", return_value="/usr/local/bin/agy-swap-rs"):
        with patch.object(agy_swap, "find_agy_binary", return_value=""):
            launch_isolated = LaunchSpec(
                cwd="/tmp/ws",
                model="gemini-4-neon",
                prompt="run review",
                account="work",
                extra_args=["--verbose"],
            )
            argv = spec.argv(launch_isolated)

    assert argv == [
        "/usr/local/bin/agy-swap-rs",
        "run",
        "--use-account",
        "work",
        "--dir",
        "/tmp/ws",
        "--",
        "-p",
        "run review",
        "--model",
        "gemini-4-neon",
        "--verbose",
    ]


def test_resolve_account_auto_picks_route() -> None:
    fake_route = {
        "ok": True,
        "command": "resolve-route",
        "data": {"selected_account": "slot2@example.com"},
    }
    with patch.object(agy_swap, "find_agy_swap_binary", return_value="/usr/local/bin/agy-swap-rs"):
        with patch.object(agy_swap, "resolve_route", return_value=fake_route):
            assert agy_swap.resolve_account("auto") == "slot2@example.com"


def test_resolve_account_auto_fails_cleanly_when_vault_empty() -> None:
    empty = {"ok": True, "data": {"account_count": 0, "active": None}}
    with patch.object(agy_swap, "find_agy_swap_binary", return_value="/usr/local/bin/agy-swap-rs"):
        with patch.object(agy_swap, "resolve_route", return_value={"ok": False}):
            with patch.object(agy_swap, "recommend", return_value={"ok": False}):
                with patch.object(agy_swap, "status", return_value=empty):
                    with pytest.raises(agy_swap.AgySwapError, match="no eligible accounts"):
                        agy_swap.resolve_account("auto")


def test_session_manager_validates_account_and_persists_info(tmp_path: Path) -> None:
    mgr = SessionManager(root=tmp_path)

    with pytest.raises(ManagerError, match="does not support multi-account"):
        mgr._build(SessionConfig(harness="claude", cwd=str(tmp_path), account="1"))

    with patch.object(agy_swap, "resolve_account", return_value="work"):
        session = mgr._build(
            SessionConfig(harness="antigravity", cwd=str(tmp_path), account="auto")
        )
    assert session.config.account == "work"
    assert session.info()["account"] == "work"


def test_daemon_antigravity_accounts_routes(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from adk.harnesses.daemon import create_app

    app = create_app(manager=SessionManager(root=tmp_path), token="test-tok")
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-tok"}

    fake_summary = {
        "ok": True,
        "installed": True,
        "binary": "/usr/local/bin/agy-swap-rs",
        "agy_binary": "",
        "status": {"account_count": 2, "active_account": "1"},
        "accounts": [{"slot": 1, "alias": "work"}, {"slot": 2, "alias": "personal"}],
        "limits": None,
    }
    with patch.object(agy_swap, "summary", return_value=fake_summary):
        resp = client.get("/antigravity/accounts", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["status"]["account_count"] == 2

    with patch.object(
        agy_swap,
        "rotate_after_failure",
        return_value={"ok": True, "command": "rotate-after-failure", "data": {"next": "2"}},
    ) as mock_rot:
        resp = client.post(
            "/antigravity/accounts",
            headers=headers,
            json={"action": "rotate-after-failure", "account": "1", "reason": "429"},
        )
    assert resp.status_code == 200
    assert resp.json()["data"]["next"] == "2"
    mock_rot.assert_called_once()

    bad = client.post(
        "/antigravity/accounts",
        headers=headers,
        json={"action": "nuke-everything"},
    )
    assert bad.status_code == 400


def test_mcp_tools_expose_account_and_awsh_agy_accounts() -> None:
    by_name = {t["name"]: t for t in mcp_stdio.TOOLS}
    assert "account" in by_name["awsh_spawn"]["schema"]["properties"]
    assert "awsh_agy_accounts" in by_name

    captured: list[tuple[str, str, Any]] = []

    def fake_req(method: str, path: str, body: Any = None, timeout: float = 30.0) -> dict[str, Any]:
        captured.append((method, path, body))
        return {"id": "sess123", "ok": True}

    with patch.object(mcp_stdio, "_req", side_effect=fake_req):
        out = mcp_stdio._spawn({"harness": "antigravity", "cwd": "/tmp", "account": "auto"})
        assert out["session_id"] == "sess123"
        assert captured[-1][2]["account"] == "auto"

        acc_out = mcp_stdio._agy_accounts({"action": "limits", "family": "gemini", "refresh": True})
        assert acc_out["ok"] is True
        assert captured[-1][0] == "POST"
        assert captured[-1][1] == "/antigravity/accounts"
        assert captured[-1][2]["action"] == "limits"
        assert captured[-1][2]["family"] == "gemini"
        assert captured[-1][2]["refresh"] is True


@pytest.mark.skipif(not shutil.which("agy-swap-rs"), reason="agy-swap-rs binary not installed")
def test_live_agy_swap_rs_status_contract() -> None:
    res = agy_swap.status()
    assert res["installed"] is True
    assert res["ok"] is True
    assert res["command"] == "status"
    assert res["schema_version"] == 1
    assert isinstance(res["data"], dict)
