"""Expose AitherMail + Proton Mail Bridge to Antigravity & MCP clients over stdio.

Connects directly to the host-published AitherMail / MailCore surface
(`https://127.0.0.1:8202`, backed by Proton Mail Bridge IMAP :1143 / SMTP :1025
and the shared Postgres mail queue) — replacing third-party Gmail plugins with
sovereign Proton + AitherMail tooling.

Security & hygiene invariants:
  - Stdlib only (`http.client`, `ssl`, `html.parser`) — <50ms startup, zero
    Windows proxy-registry latency.
  - Zero secrets in `mcp_config.json`: credentials are resolved lazily in-memory
    from `AITHER_INTERNAL_SECRET` / `AitherSecrets` (mode-600 temp file unlinked
    immediately) or saved `adk` Bearer credentials (`~/.aither/auth.json`).
  - `mail_send` is safe-by-default: without `confirm=True` it returns a dry-run
    preview and sends nothing.
  - HTML/CSS noise is stripped before returning message bodies so email reads
    never bloat agent context.

Usage:
    python3.11 -m adk.harnesses.mail_mcp
"""

from __future__ import annotations

import html
import http.client
import ipaddress
import json
import logging
import os
import re
import ssl
import subprocess
import sys
import tempfile
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

SERVER_NAME = "aither-mail"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"

DEFAULT_MAIL_URL = "https://127.0.0.1:8202"
DEFAULT_CA_BUNDLE = ""

_CONTAINER_NET_10_89 = ipaddress.ip_network("10.89.0.0/16")

_CACHED_INTERNAL_SECRET: Optional[str] = None
_WS_RE = re.compile(r"[ \t]+")
_NL_RE = re.compile(r"\n{3,}")


class _TextExtractor(HTMLParser):
    """Strip <style>, <script>, and HTML tags into readable plain text."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._chunks: List[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        t = tag.lower()
        if t in ("style", "script", "head"):
            self._skip_depth += 1
        elif self._skip_depth == 0 and t in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"):
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("style", "script", "head") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = html.unescape("".join(self._chunks))
        lines = [_WS_RE.sub(" ", ln).strip() for ln in raw.splitlines()]
        cleaned = "\n".join(ln for ln in lines if ln)
        return _NL_RE.sub("\n\n", cleaned).strip()


def clean_body(raw: str, max_chars: int = 4000) -> str:
    """Convert raw email HTML/CSS or plain text into compact readable text."""
    text = str(raw or "")
    if "<" in text and ">" in text:
        parser = _TextExtractor()
        try:
            parser.feed(text)
            extracted = parser.get_text()
            if extracted:
                text = extracted
        except Exception:  # noqa: BLE001
            pass
    # Strip leftover CSS blocks common in stripped-tag newsletter bodies
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"[^{}\n]{0,120}\{[^{}]{0,600}\}", " ", text)
    lines = [_WS_RE.sub(" ", ln).strip() for ln in text.splitlines()]
    text = "\n".join(ln for ln in lines if ln)
    if len(text) > max_chars:
        text = text[: max_chars - 24].rstrip() + "\n...[truncated]"
    return text


def _mail_base_url() -> str:
    return (os.environ.get("AITHER_MAIL_URL") or DEFAULT_MAIL_URL).rstrip("/")


def _find_aither_secret_tool() -> Optional[Path]:
    env_tool = (os.environ.get("AITHER_SECRET_TOOL") or "").strip()
    if not env_tool:
        return None
    p = Path(env_tool).expanduser()
    return p if p.is_file() else None


def _resolve_internal_secret() -> str:
    global _CACHED_INTERNAL_SECRET
    env_val = (os.environ.get("AITHER_INTERNAL_SECRET") or "").strip()
    if env_val:
        return env_val
    if _CACHED_INTERNAL_SECRET is not None:
        return _CACHED_INTERNAL_SECRET

    tool = _find_aither_secret_tool()
    if tool is None:
        _CACHED_INTERNAL_SECRET = ""
        return ""

    tmp_path = ""
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="aithermail_sec_")
        os.close(fd)
        os.chmod(tmp_path, 0o600)
        res = subprocess.run(
            [sys.executable, str(tool), "AITHER_INTERNAL_SECRET", "--to-file", tmp_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=25,
            check=False,
        )
        if res.returncode == 0 and Path(tmp_path).is_file():
            _CACHED_INTERNAL_SECRET = Path(tmp_path).read_text(encoding="utf-8").strip()
            return _CACHED_INTERNAL_SECRET
    except Exception:  # noqa: BLE001
        pass
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    _CACHED_INTERNAL_SECRET = ""
    return ""


def _resolve_bearer_token() -> str:
    env_key = (os.environ.get("AITHER_API_KEY") or "").strip()
    if env_key:
        return env_key
    auth_file = Path.home() / ".aither" / "auth.json"
    if auth_file.is_file():
        try:
            data = json.loads(auth_file.read_text(encoding="utf-8"))
            prof = (data.get("profiles") or {}).get(data.get("active_profile") or "", {})
            tok = str(prof.get("access_token") or data.get("access_token") or "").strip()
            if tok:
                return tok
        except Exception:  # noqa: BLE001
            pass
    return ""


def _auth_headers() -> Dict[str, str]:
    hdrs: Dict[str, str] = {"Accept": "application/json", "X-Caller-Type": "platform"}
    isec = _resolve_internal_secret()
    if isec:
        hdrs["X-Internal-Key"] = isec
    bearer = _resolve_bearer_token()
    if bearer:
        hdrs["Authorization"] = f"Bearer {bearer}"
    return hdrs


def _is_local_mail_host(host: str) -> bool:
    """Return True strictly for loopback hosts or valid IPv4 addresses inside 10.89.0.0/16."""
    h = (host or "").strip().lower().strip("[]").rstrip(".")
    if h in ("127.0.0.1", "localhost", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return ip.is_loopback or (
        isinstance(ip, ipaddress.IPv4Address) and ip in _CONTAINER_NET_10_89
    )


def _ssl_context(host: str) -> ssl.SSLContext:
    explicit_ca = (os.environ.get("AITHER_CA_BUNDLE") or DEFAULT_CA_BUNDLE or "").strip()
    is_local = _is_local_mail_host(host)
    if explicit_ca and Path(explicit_ca).is_file():
        ctx = ssl.create_default_context(cafile=explicit_ca)
        if is_local:
            ctx.check_hostname = False
        return ctx

    verify: Any = True
    try:
        from adk._tls import tls_verify

        verify = tls_verify()
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).debug("adk._tls tls_verify unavailable: %s", exc)
        flag = (os.environ.get("AITHER_TLS_VERIFY") or "true").strip().lower()
        verify = False if flag in ("false", "0", "no", "off") else True

    if verify is False:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    if isinstance(verify, str) and Path(verify).is_file():
        ctx = ssl.create_default_context(cafile=verify)
        if is_local:
            ctx.check_hostname = False
        return ctx
    if is_local:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


HttpCaller = Callable[[str, str, Optional[Dict[str, Any]], float], Tuple[int, Any]]


def _default_request(
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    timeout: float = 20.0,
) -> Tuple[int, Any]:
    base = _mail_base_url()
    parsed = urllib.parse.urlsplit(base)
    host = parsed.hostname or "127.0.0.1"
    is_https = parsed.scheme.lower() == "https"
    port = parsed.port or (443 if is_https else 80)
    full_path = (parsed.path.rstrip("/") + "/" + path.lstrip("/")) if parsed.path else path
    headers = _auth_headers()
    payload: Optional[bytes] = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    conn: http.client.HTTPConnection
    if is_https:
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=_ssl_context(host))
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(method.upper(), full_path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            data = {"raw": raw[:2000]}
        return resp.status, data
    finally:
        conn.close()


def _summarize_msg(m: Dict[str, Any], snippet_chars: int = 260) -> Dict[str, Any]:
    body_clean = clean_body(str(m.get("body") or m.get("text") or m.get("snippet") or ""), max_chars=snippet_chars)
    return {
        "id": m.get("id") or m.get("message_id") or m.get("email_id"),
        "from": m.get("from") or m.get("from_addr") or m.get("sender") or "",
        "to": m.get("to") or m.get("to_addr") or m.get("recipient") or "",
        "subject": m.get("subject") or "(no subject)",
        "date": m.get("received_at") or m.get("created_at") or m.get("date") or "",
        "unread": not bool(m.get("read", False)) if "read" in m else bool(m.get("unread", False)),
        "category": m.get("category") or "",
        "snippet": body_clean,
    }


TOOLS: List[Dict[str, Any]] = [
    {
        "name": "mail_status",
        "description": "Check live Proton Mail Bridge & AitherMail/AitherSMTP status, queue depth, inbox counts, and last IMAP poll timestamp.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "mail_accounts",
        "description": "Inspect connected Proton Bridge IMAP poller state and configured AitherMail mailboxes.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "mail_inbox",
        "description": "List recent emails from the live Proton-synced AitherMail inbox with clean text snippets.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 100},
                "unread_only": {"type": "boolean", "default": False},
                "category": {"type": "string", "default": ""},
                "archived": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "mail_search",
        "description": "Search the live Proton-synced AitherMail inbox by keyword, sender, or subject.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Case-insensitive text to match in subject, sender, or body."},
                "sender": {"type": "string", "default": "", "description": "Optional sender substring filter."},
                "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 50},
                "scan_limit": {"type": "integer", "default": 200, "minimum": 20, "maximum": 500},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mail_read",
        "description": "Read a specific email by message_id from AitherMail/Proton with HTML stripped into clean readable text.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "Message ID from mail_inbox, mail_search, or mail_sent."},
                "max_chars": {"type": "integer", "default": 6000, "minimum": 500, "maximum": 30000},
            },
            "required": ["message_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mail_mark_read",
        "description": "Mark an inbox message as read in AitherMail.",
        "inputSchema": {
            "type": "object",
            "properties": {"message_id": {"type": "string"}},
            "required": ["message_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mail_archive",
        "description": "Archive an inbox message in AitherMail.",
        "inputSchema": {
            "type": "object",
            "properties": {"message_id": {"type": "string"}},
            "required": ["message_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mail_sent",
        "description": "List recently sent outbound emails dispatched via AitherSMTP / Proton Bridge.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 100},
                "offset": {"type": "integer", "default": 0, "minimum": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "mail_sync",
        "description": "Trigger an immediate Proton Mail Bridge IMAP poll to fetch fresh inbound mail.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "mail_send",
        "description": "Send an email via AitherSMTP / Proton Mail Bridge. Safe-by-default: set confirm=true only after the user approves sending; otherwise returns a dry-run preview.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Recipient email address."},
                "subject": {"type": "string"},
                "body": {"type": "string", "description": "Plain-text email body."},
                "from_email": {"type": "string", "default": "", "description": "Optional verified sender address (e.g. aither@aitherium.com)."},
                "confirm": {"type": "boolean", "default": False, "description": "Must be true to actually dispatch; false returns a dry-run preview."},
            },
            "required": ["to", "subject", "body"],
            "additionalProperties": False,
        },
    },
]


def call_tool(
    name: str,
    arguments: Optional[Dict[str, Any]] = None,
    *,
    requester: HttpCaller = _default_request,
) -> Dict[str, Any]:
    args = arguments or {}

    if name == "mail_status":
        st_s, smtp = requester("GET", "/smtp/status", None, 15.0)
        st_m, stats = requester("GET", "/mail/stats", None, 15.0)
        return {
            "mail_url": _mail_base_url(),
            "smtp_http": st_s,
            "smtp": smtp,
            "stats_http": st_m,
            "stats": stats,
        }

    if name == "mail_accounts":
        st_a, accts = requester("GET", "/mail/accounts", None, 15.0)
        st_b, boxes = requester("GET", "/smtp/mailboxes", None, 15.0)
        mb_list = (boxes.get("mailboxes") if isinstance(boxes, dict) else []) or []
        return {
            "imap_poller_http": st_a,
            "imap_poller": accts,
            "mailboxes_http": st_b,
            "mailbox_count": len(mb_list),
            "mailboxes": mb_list[:30],
        }

    if name == "mail_inbox":
        params = {
            "limit": max(1, min(int(args.get("limit", 15)), 100)),
            "unread_only": "true" if args.get("unread_only") else "false",
            "archived": "true" if args.get("archived") else "false",
        }
        if args.get("category"):
            params["category"] = str(args["category"])
        q = urllib.parse.urlencode(params)
        st, data = requester("GET", f"/mail/inbox?{q}", None, 20.0)
        if st >= 400:
            return {"error": f"HTTP {st}", "detail": data}
        msgs = data.get("messages") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        return {
            "count": len(msgs),
            "messages": [_summarize_msg(m) for m in msgs if isinstance(m, dict)],
        }

    if name == "mail_search":
        query = str(args.get("query") or "").strip().lower()
        sender_f = str(args.get("sender") or "").strip().lower()
        limit = max(1, min(int(args.get("limit", 15)), 50))
        scan_limit = max(20, min(int(args.get("scan_limit", 200)), 500))
        st, data = requester("GET", f"/mail/inbox?limit={scan_limit}&unread_only=false&archived=false", None, 25.0)
        if st >= 400:
            return {"error": f"HTTP {st}", "detail": data}
        msgs = data.get("messages") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        hits: List[Dict[str, Any]] = []
        for m in msgs:
            if not isinstance(m, dict):
                continue
            sender = str(m.get("from") or m.get("from_addr") or m.get("sender") or "")
            subj = str(m.get("subject") or "")
            body = clean_body(str(m.get("body") or m.get("text") or ""), max_chars=2500)
            if sender_f and sender_f not in sender.lower():
                continue
            hay = f"{sender}\n{subj}\n{body}".lower()
            if not query or query in hay:
                hits.append(_summarize_msg(m, snippet_chars=360))
                if len(hits) >= limit:
                    break
        return {"query": args.get("query"), "scanned": len(msgs), "matches": len(hits), "messages": hits}

    if name == "mail_read":
        mid = str(args.get("message_id") or "").strip()
        if not mid:
            return {"error": "message_id is required"}
        max_chars = max(500, min(int(args.get("max_chars", 6000)), 30000))
        st, data = requester("GET", f"/smtp/email/{urllib.parse.quote(mid, safe='')}", None, 15.0)
        if st == 200 and isinstance(data, dict) and (data.get("id") or data.get("subject") or data.get("body")):
            out = dict(data)
            if "body" in out:
                out["body_clean"] = clean_body(str(out.get("body") or ""), max_chars=max_chars)
                out.pop("body", None)
            return out
        # Fallback: locate inbox message (`in_*`) from /mail/inbox
        st_i, inbox = requester("GET", "/mail/inbox?limit=300&unread_only=false&archived=false", None, 25.0)
        if st_i == 200 and isinstance(inbox, dict):
            for m in inbox.get("messages") or []:
                if isinstance(m, dict) and str(m.get("id") or "") == mid:
                    summary = _summarize_msg(m, snippet_chars=max_chars)
                    summary["body"] = summary.pop("snippet")
                    return summary
        return {"error": "not_found", "message_id": mid, "smtp_http": st}

    if name == "mail_mark_read":
        mid = str(args.get("message_id") or "").strip()
        st, data = requester("POST", f"/mail/read/{urllib.parse.quote(mid, safe='')}", {}, 15.0)
        return {"http_status": st, "result": data}

    if name == "mail_archive":
        mid = str(args.get("message_id") or "").strip()
        st, data = requester("POST", f"/mail/archive/{urllib.parse.quote(mid, safe='')}", {}, 15.0)
        return {"http_status": st, "result": data}

    if name == "mail_sent":
        limit = max(1, min(int(args.get("limit", 15)), 100))
        offset = max(0, int(args.get("offset", 0)))
        st, data = requester("GET", f"/smtp/sent?limit={limit}&offset={offset}", None, 15.0)
        if st >= 400:
            return {"error": f"HTTP {st}", "detail": data}
        emails = data.get("emails") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        return {"count": len(emails), "emails": emails}

    if name == "mail_sync":
        st, data = requester("POST", "/mail/accounts/sync", {}, 30.0)
        return {"http_status": st, "result": data}

    if name == "mail_send":
        to_addr = str(args.get("to") or "").strip()
        subject = str(args.get("subject") or "").strip()
        body = str(args.get("body") or "")
        from_email = str(args.get("from_email") or "").strip()
        confirm = bool(args.get("confirm", False))
        if not to_addr or not subject:
            return {"error": "to and subject are required"}
        payload: Dict[str, Any] = {
            "to": to_addr,
            "subject": subject,
            "body": body,
            "agent": "Antigravity",
        }
        if from_email:
            payload["from_email"] = from_email
        if not confirm:
            return {
                "dry_run": True,
                "sent": False,
                "message": "Preview only (confirm=false). Re-call with confirm=true after user approval to send via Proton/AitherSMTP.",
                "payload": payload,
            }
        st, data = requester("POST", "/smtp/send", payload, 25.0)
        return {"sent": st in (200, 201, 202), "http_status": st, "result": data}

    return {"error": f"unknown tool: {name}"}


def handle_rpc(req: Dict[str, Any], *, requester: HttpCaller = _default_request) -> Optional[Dict[str, Any]]:
    method = req.get("method")
    req_id = req.get("id")

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = req.get("params") or {}
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            res = call_tool(tool_name, tool_args, requester=requester)
            is_err = isinstance(res, dict) and "error" in res and not res.get("sent")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, indent=2, default=str)}],
                    "isError": is_err,
                },
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                    "isError": True,
                },
            }
    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_rpc(req)
        if resp is not None:
            try:
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()
            except BrokenPipeError:
                return


if __name__ == "__main__":
    main()
