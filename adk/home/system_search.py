"""Unified HomeOS / Hearth system + a30.sh web search and Headscale/Tailscale mesh helper.

Combines local personal state (Hearth calendar, to-dos, known LAN devices, and local
Headscale/Tailscale mesh peers) with live a30.sh 12-specialist web search in one call,
and builds canonical ``aither://mesh?...&login_server=https://hs.aitherium.com&hearth=1``
pairing URIs for Aither Android + Hearth plugin packs.
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
import json
import logging
import os
import shutil
import subprocess
from typing import Any, Dict, List
from urllib.parse import urlencode

HEADSCALE_DEFAULT_URL = "https://hs.aitherium.com"
_log = logging.getLogger(__name__)


def headscale_status() -> Dict[str, Any]:
    """Read local Tailscale/Headscale status without raising when tailscale is absent."""
    login_server = (
        os.environ.get("AITHER_HEADSCALE_URL")
        or os.environ.get("HEADSCALE_URL")
        or HEADSCALE_DEFAULT_URL
    ).strip()
    ts_bin = shutil.which("tailscale")
    if not ts_bin:
        return {
            "installed": False,
            "connected": False,
            "self_ip": "",
            "hostname": "",
            "login_server": login_server,
            "peers": [],
            "join_command": (
                f"tailscale up --login-server={login_server} --accept-dns=true"
            ),
        }
    try:
        proc = subprocess.run(
            [ts_bin, "status", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            check=False,
        )
        data = json.loads(proc.stdout or "{}")
    except Exception:
        return {
            "installed": True,
            "connected": False,
            "self_ip": "",
            "hostname": "",
            "login_server": login_server,
            "peers": [],
            "join_command": (
                f"tailscale up --login-server={login_server} --accept-dns=true"
            ),
        }

    self_node = data.get("Self") or {}
    ips = [
        str(ip)
        for ip in (self_node.get("TailscaleIPs") or [])
        if str(ip).startswith("100.")
    ]
    self_ip = ips[0] if ips else ""
    hostname = str(self_node.get("HostName") or "").strip()
    backend_state = str(data.get("BackendState") or "")
    peers: List[Dict[str, Any]] = []
    for peer in (data.get("Peer") or {}).values():
        if not isinstance(peer, dict):
            continue
        p_ips = [
            str(ip)
            for ip in (peer.get("TailscaleIPs") or [])
            if str(ip).startswith("100.")
        ]
        peers.append({
            "hostname": str(peer.get("HostName") or "").strip(),
            "ip": p_ips[0] if p_ips else "",
            "online": bool(peer.get("Online")),
            "os": str(peer.get("OS") or ""),
        })
    return {
        "installed": True,
        "connected": backend_state == "Running" and bool(self_ip),
        "backend_state": backend_state,
        "self_ip": self_ip,
        "hostname": hostname,
        "login_server": login_server,
        "peers": peers,
        "join_command": (
            f"tailscale up --login-server={login_server} --accept-dns=true"
        ),
    }


def build_android_pair_uri(
    hub_ip: str,
    token: str = "",
    *,
    port: int = 9448,
    login_server: str = HEADSCALE_DEFAULT_URL,
    node: str = "auto",
) -> str:
    """Build an ``aither://mesh?...&hearth=1`` deep-link for Aither Android + Hearth."""
    host = (hub_ip or "").strip()
    if not host:
        return ""
    hub = host if host.startswith("https://") else f"https://{host}:{int(port)}"
    params = {
        "hub": hub,
        "login_server": (login_server or HEADSCALE_DEFAULT_URL).strip(),
        "node": (node or "auto").strip(),
        "hearth": "1",
    }
    if token and token.strip():
        params["token"] = token.strip()
    return "aither://mesh?" + urlencode(params)


async def unified_home_search(
    query: str,
    *,
    planner: Any = None,
    include_web: bool = True,
    limit: int = 6,
) -> Dict[str, Any]:
    """Search both local HomeOS/Hearth system state and live a30.sh web results."""
    q = (query or "").strip()
    q_low = q.lower()
    if not q:
        mesh_empty = await asyncio.to_thread(headscale_status)
        return {
            "query": "",
            "system_hits": [],
            "web_results": [],
            "provider": "none",
            "mesh": mesh_empty,
        }

    system_hits: List[Dict[str, Any]] = []

    # 1. Local Hearth planner (to-dos + upcoming calendar)
    if planner is not None:
        try:
            todo_getter = getattr(planner, "todos", None) or getattr(planner, "todo_list", None)
            todo_items = todo_getter() if callable(todo_getter) else []
            for item in todo_items or []:
                raw_txt = (
                    item.get("text", "")
                    if isinstance(item, dict)
                    else getattr(item, "text", "")
                )
                text = str(raw_txt)
                if q_low in text.lower():
                    system_hits.append({
                        "kind": "hearth_todo",
                        "title": text[:160],
                        "source": "hearth:planner",
                    })
        except Exception as exc:
            _log.debug("Hearth todo search skipped: %s", exc)
        try:
            today = date.today()
            try:
                agenda_raw = planner.agenda(today, today + timedelta(days=7), refresh=False)
            except TypeError:
                agenda_raw = planner.agenda("this week")
            events = (
                agenda_raw[0]
                if isinstance(agenda_raw, tuple) and len(agenda_raw) >= 1
                else agenda_raw
            )
            for ev in events or []:
                raw_title = (
                    ev.get("title", "")
                    if isinstance(ev, dict)
                    else getattr(ev, "title", "")
                )
                title = str(raw_title)
                if q_low in title.lower():
                    system_hits.append({
                        "kind": "hearth_event",
                        "title": title[:160],
                        "source": "hearth:calendar",
                    })
        except Exception as exc:
            _log.debug("Hearth calendar search skipped: %s", exc)

    # 2. Local Headscale / Tailscale secure mesh peers
    mesh = await asyncio.to_thread(headscale_status)
    mesh_terms = ("mesh", "tailscale", "headscale", "peer", "device")
    for peer in mesh.get("peers") or []:
        hay = f"{peer.get('hostname', '')} {peer.get('ip', '')} {peer.get('os', '')}".lower()
        if q_low in hay or any(k in q_low for k in mesh_terms):
            system_hits.append({
                "kind": "mesh_peer",
                "title": f"{peer.get('hostname') or 'peer'} ({peer.get('ip') or 'pending'})",
                "online": bool(peer.get("online")),
                "source": "aithermesh:headscale",
            })

    # 3. Live web & 12-specialist search via a30.sh (through adk.builtin_tools.web_search)
    web_results: List[Dict[str, Any]] = []
    provider = "hearth:local"
    specialists: List[str] = []
    if include_web:
        try:
            from adk.builtin_tools import web_search

            raw = await web_search(q, limit=limit)
            parsed = json.loads(raw) if raw and raw.strip().startswith("{") else {}
            if isinstance(parsed, dict) and parsed.get("results"):
                web_results = list(parsed["results"])[:limit]
                provider = str(parsed.get("provider") or "a30.sh")
                specialists = list(parsed.get("specialists_dispatched") or [])
        except Exception as exc:
            _log.debug("Hearth a30.sh web search fallback skipped: %s", exc)

    return {
        "query": q,
        "system_hits": system_hits[:limit],
        "web_results": web_results,
        "provider": provider,
        "specialists_dispatched": specialists,
        "mesh": mesh,
    }
