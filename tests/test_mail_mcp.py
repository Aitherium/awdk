"""Unit tests for the sovereign Proton + AitherMail MCP stdio server."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_AWDK_ROOT = Path(__file__).resolve().parents[1]
if str(_AWDK_ROOT) not in sys.path:
    sys.path.insert(0, str(_AWDK_ROOT))

from adk.harnesses import mail_mcp  # noqa: E402


class _FakeMailAPI:
    def __init__(self) -> None:
        self.calls: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []

    def __call__(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        timeout: float = 20.0,
    ) -> Tuple[int, Any]:
        self.calls.append((method, path, body))
        if path == "/smtp/status":
            return 200, {"service": "AitherSMTP", "provider": "protonmail", "configured": True}
        if path == "/mail/stats":
            return 200, {"inbox_count": 2, "unread_count": 1, "admin_email": "david@aitherium.com"}
        if path == "/mail/accounts":
            return 200, {"enabled": True, "running": True, "port": 1143}
        if path == "/smtp/mailboxes":
            return 200, {"mailboxes": [{"username": "david", "email_address": "david@aitherium.com"}]}
        if path.startswith("/mail/inbox"):
            return 200, {
                "messages": [
                    {
                        "id": "in_1",
                        "from": "chris@doikayt.org",
                        "subject": "qwiki + Auto Ontology",
                        "body": "<html><style>body{color:red}</style><body><p>Hello from Chris Bedford!</p></body></html>",
                        "read": False,
                    },
                    {
                        "id": "in_2",
                        "from": "alerts@aitherium.com",
                        "subject": "Tunnel OK",
                        "body": "All clear",
                        "read": True,
                    },
                ]
            }
        if path == "/smtp/email/in_1":
            return 404, {"detail": "not in smtp table"}
        if path == "/smtp/send" and method == "POST":
            return 200, {"id": "msg_99", "status": "queued"}
        return 404, {"detail": "not found"}


def test_initialize_and_tools_list() -> None:
    init = mail_mcp.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init["result"]["serverInfo"]["name"] == "aither-mail"

    listed = mail_mcp.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in listed["result"]["tools"]}
    assert {"mail_status", "mail_accounts", "mail_inbox", "mail_search", "mail_read", "mail_send"} <= names


def test_search_and_read_strip_html_and_css() -> None:
    fake = _FakeMailAPI()
    res = mail_mcp.call_tool("mail_search", {"query": "Bedford"}, requester=fake)
    assert res["matches"] == 1
    assert res["messages"][0]["id"] == "in_1"
    assert "color:red" not in res["messages"][0]["snippet"]
    assert "Hello from Chris Bedford!" in res["messages"][0]["snippet"]

    read = mail_mcp.call_tool("mail_read", {"message_id": "in_1"}, requester=fake)
    assert read["id"] == "in_1"
    assert "Hello from Chris Bedford!" in read["body"]


def test_mail_send_is_dry_run_unless_confirmed() -> None:
    fake = _FakeMailAPI()
    preview = mail_mcp.call_tool(
        "mail_send",
        {"to": "chris@doikayt.org", "subject": "Hi", "body": "Test"},
        requester=fake,
    )
    assert preview["dry_run"] is True
    assert preview["sent"] is False
    assert not any(c[1] == "/smtp/send" for c in fake.calls)

    sent = mail_mcp.call_tool(
        "mail_send",
        {"to": "chris@doikayt.org", "subject": "Hi", "body": "Test", "confirm": True},
        requester=fake,
    )
    assert sent["sent"] is True
    assert sent["result"]["id"] == "msg_99"


def test_rpc_tools_call_round_trip() -> None:
    fake = _FakeMailAPI()
    resp = mail_mcp.handle_rpc(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "mail_status", "arguments": {}}},
        requester=fake,
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["smtp"]["provider"] == "protonmail"
    assert payload["stats"]["inbox_count"] == 2
