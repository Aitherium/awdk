"""Canonical Virtual Phone Twin shared UI loader & standalone CLI.

Usage:
    python3 -m adk.phone_twin [status|qr|open|apps|launch <pkg>|url]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from importlib.resources import files
from pathlib import Path
from typing import Any, Optional, Sequence
from urllib.parse import urlencode

from adk.desk_bridge import DeskBridgeClient

_HTML_CACHE: tuple[float, str] | None = None


def _phone_twin_html_path() -> Path:
    return Path(__file__).resolve().parent / "webui" / "phone_twin.html"


def load_phone_twin_html(*, fresh: bool = False) -> str:
    """Load the canonical shared Virtual Phone Twin UI (``adk/webui/phone_twin.html``)."""
    global _HTML_CACHE
    disk_path = _phone_twin_html_path()
    if disk_path.is_file():
        try:
            mtime = disk_path.stat().st_mtime
            if not fresh and _HTML_CACHE is not None and _HTML_CACHE[0] == mtime:
                return _HTML_CACHE[1]
            html = disk_path.read_text(encoding="utf-8")
            _HTML_CACHE = (mtime, html)
            return html
        except OSError:
            pass
    try:
        html = (files("adk") / "webui" / "phone_twin.html").read_text(encoding="utf-8")
        _HTML_CACHE = (-1.0, html)
        return html
    except (FileNotFoundError, ModuleNotFoundError, OSError) as exc:
        raise FileNotFoundError(f"canonical phone_twin.html missing ({disk_path})") from exc


def phone_twin_url(
    base_url: str = "",
    *,
    compact: bool = False,
    api_base: str = "",
    ws_base: str = "",
    token: str = "",
) -> str:
    """Build the canonical browser URL for the Virtual Phone Twin UI."""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        port = (os.environ.get("AITHER_HARNESS_PORT") or "8362").strip() or "8362"
        host = os.environ.get("AITHER_HARNESS_HOST", "127.0.0.1").strip() or "127.0.0.1"
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        base = f"http://{host}:{port}"
    url = base if base.endswith("/phone-twin") else f"{base}/phone-twin"
    params: dict[str, str] = {}
    if compact:
        params["compact"] = "1"
    if api_base:
        params["apiBase"] = api_base
    if ws_base:
        params["wsBase"] = ws_base
    if token:
        params["token"] = token
    return f"{url}?{urlencode(params)}" if params else url


def _print_result(doc: dict[str, Any], *, as_json: bool, lines: Sequence[str]) -> None:
    if as_json:
        print(json.dumps(doc, indent=2, sort_keys=False))
        return
    for line in lines:
        print(line)


def _exit_for(doc: dict[str, Any]) -> int:
    if doc.get("ok"):
        return 0
    return 2 if doc.get("status") == "offline" else 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m adk.phone_twin",
        description="AitherOS Virtual Phone Twin CLI (talks to awdesk :47931 / harness :8362).",
    )
    parser.add_argument(
        "--bridge-url",
        default="",
        help="Override awdesk bridge base URL (default: AWDESK_BRIDGE_URL or http://127.0.0.1:47931).",
    )
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit raw JSON output.")

    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("status", help="Show Virtual Phone Twin connection & listener status.")

    p_qr = sub.add_parser("qr", help="Fetch zero-account QR pairing payload.")
    p_qr.add_argument("--refresh", action="store_true", help="Mint a fresh QR pairing code.")

    p_open = sub.add_parser("open", help="Pop out the native Desktop Virtual Phone Twin window.")
    p_open.add_argument("--pkg", default="", help="Optional Android package to launch immediately.")
    p_open.add_argument("--serial", default="", help="Optional device serial.")

    p_apps = sub.add_parser("apps", help="List synced Android phone apps.")
    p_apps.add_argument("--refresh", action="store_true", help="Request fresh app list from phone.")

    p_launch = sub.add_parser("launch", help="Launch an Android app inside Virtual Phone Twin.")
    p_launch.add_argument("pkg", help="Android package name (e.g. com.whatsapp).")
    p_launch.add_argument("--no-panel", action="store_true", help="Do not pop open the desktop panel.")

    p_url = sub.add_parser("url", help="Print the canonical browser URL for Virtual Phone Twin.")
    p_url.add_argument("--base", default="", help="Base URL (default: http://127.0.0.1:8362).")
    p_url.add_argument("--compact", action="store_true", help="Include ?compact=1 for sidepanel mode.")

    args = parser.parse_args(list(argv) if argv is not None else None)
    cmd = args.cmd or "status"

    if cmd == "url":
        url = phone_twin_url(getattr(args, "base", ""), compact=bool(getattr(args, "compact", False)))
        _print_result({"ok": True, "url": url}, as_json=args.as_json, lines=[url])
        return 0

    client = DeskBridgeClient(url=args.bridge_url.strip() or None)

    if cmd == "status":
        doc = client.phone_status()
        lan = ", ".join(doc.get("lanAddrs") or []) or "none"
        mesh = doc.get("meshAddr") or "none"
        port = doc.get("port") or 47938
        listening = "listening" if doc.get("meshListening") else "stopped"
        lines = [
            f"status: {doc.get('status', 'unknown')} ({doc.get('headline', '')})",
            f"link: {listening} (lan={lan}; mesh={mesh}; port={port})",
            f"mirror: {doc.get('mirrorState', 'stopped')} | apps={doc.get('appsCount', 0)} | notifications={doc.get('notificationsCount', 0)}",
            f"ui: {phone_twin_url()}",
        ]
        if doc.get("error"):
            lines.append(f"error: {doc['error']}")
        _print_result(doc, as_json=args.as_json, lines=lines)
        return _exit_for(doc)

    if cmd == "qr":
        doc = client.phone_qr(refresh=bool(getattr(args, "refresh", False)))
        lan = ", ".join(doc.get("lanAddrs") or []) or "none"
        lines = [
            f"ok: {doc.get('ok', False)}",
            f"uri: {doc.get('uri', '')}",
            f"code: {doc.get('code', '')}",
            f"endpoint: lan={lan}; port={doc.get('port', 47938)}",
            f"qrDataUrl: {'present (' + str(len(doc.get('qrDataUrl') or '')) + ' chars)' if doc.get('qrDataUrl') else 'missing'}",
        ]
        if doc.get("error"):
            lines.append(f"error: {doc['error']}")
        _print_result(doc, as_json=args.as_json, lines=lines)
        return _exit_for(doc)

    if cmd == "open":
        doc = client.phone_open(pkg=getattr(args, "pkg", ""), serial=getattr(args, "serial", ""))
        lines = [f"opened: {bool(doc.get('ok'))} ({doc.get('status', '')})"]
        if doc.get("error"):
            lines.append(f"error: {doc['error']}")
        _print_result(doc, as_json=args.as_json, lines=lines)
        return _exit_for(doc)

    if cmd == "apps":
        doc = client.phone_apps(refresh=bool(getattr(args, "refresh", False)))
        apps = doc.get("apps") or []
        lines = [f"apps ({len(apps)}):"]
        for app in apps:
            if isinstance(app, dict):
                lines.append(f"  - {app.get('label') or app.get('pkg')} ({app.get('pkg', '')})")
        if doc.get("error"):
            lines.append(f"error: {doc['error']}")
        _print_result(doc, as_json=args.as_json, lines=lines)
        return _exit_for(doc)

    if cmd == "launch":
        doc = client.phone_open_app(args.pkg, open_panel=not bool(getattr(args, "no_panel", False)))
        lines = [f"launch {args.pkg}: {'ok' if doc.get('ok') else doc.get('error', 'failed')}"]
        _print_result(doc, as_json=args.as_json, lines=lines)
        return _exit_for(doc)

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
