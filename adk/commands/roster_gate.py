"""Unified multi-machine ``adk mesh roster`` and fail-closed ``adk desk gate``.

- ``adk desk gate on|off|status`` controls whether remote/cloud/mesh agents may
  invoke desktop actions on this machine, defaulting to fail-closed and requiring
  a signed Decision Card (``X-A2A-Grant``) approval on every remote request.
- ``adk mesh roster`` unifies this host and reachable AitherMesh peers into a
  single ``@handle`` multi-machine room roster showing online status, overlay IP,
  and remote desktop gate posture.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


DEFAULT_GATE_PATH = Path.home() / ".aither" / "desk_gate.yaml"


@dataclass
class DeskGatePolicy:
    enabled: bool = False
    require_decision_card: bool = True
    allowed_peers: List[str] = field(default_factory=list)
    allowed_commands: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "require_decision_card": bool(self.require_decision_card),
            "allowed_peers": list(self.allowed_peers),
            "allowed_commands": list(self.allowed_commands),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DeskGatePolicy":
        return cls(
            enabled=bool(data.get("enabled", False)),
            require_decision_card=bool(data.get("require_decision_card", True)),
            allowed_peers=[str(p) for p in (data.get("allowed_peers") or []) if str(p).strip()],
            allowed_commands=[str(c) for c in (data.get("allowed_commands") or []) if str(c).strip()],
        )


def load_desk_gate(path: Optional[Path] = None) -> DeskGatePolicy:
    p = (path or DEFAULT_GATE_PATH).expanduser()
    if not p.exists():
        return DeskGatePolicy()
    raw = p.read_text(encoding="utf-8")
    if not raw.strip():
        return DeskGatePolicy()
    try:
        import yaml

        data = yaml.safe_load(raw) or {}
    except Exception:
        data = json.loads(raw)
    if not isinstance(data, dict):
        return DeskGatePolicy()
    return DeskGatePolicy.from_dict(data)


def save_desk_gate(policy: DeskGatePolicy, path: Optional[Path] = None) -> Path:
    p = (path or DEFAULT_GATE_PATH).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        import yaml

        text = yaml.safe_dump(policy.to_dict(), sort_keys=False)
    except Exception:
        text = json.dumps(policy.to_dict(), indent=2)
    p.write_text(text, encoding="utf-8")
    return p


def evaluate_remote_desk_request(
    peer_id: str,
    command_id: str,
    *,
    has_decision_grant: bool = False,
    policy: Optional[DeskGatePolicy] = None,
) -> Dict[str, Any]:
    """Fail-closed policy check for a remote/cloud agent requesting a desktop action."""
    pol = policy if policy is not None else load_desk_gate()
    peer = (peer_id or "").strip()
    cmd = (command_id or "").strip()

    if not pol.enabled:
        return {
            "allowed": False,
            "requires_card": False,
            "reason": "remote desktop gate is off (run `adk desk gate on` to allow)",
        }
    if not peer:
        return {
            "allowed": False,
            "requires_card": False,
            "reason": "missing peer_id on remote desktop request",
        }
    if pol.allowed_peers and peer not in pol.allowed_peers:
        return {
            "allowed": False,
            "requires_card": False,
            "reason": f"peer {peer!r} is not in allowed_peers",
        }
    if pol.allowed_commands and not any(fnmatch.fnmatch(cmd, pat) for pat in pol.allowed_commands):
        return {
            "allowed": False,
            "requires_card": False,
            "reason": f"command {cmd!r} is not permitted by allowed_commands",
        }
    if pol.require_decision_card and not has_decision_grant:
        return {
            "allowed": False,
            "requires_card": True,
            "reason": "Decision Card approval required (missing X-A2A-Grant)",
        }
    return {
        "allowed": True,
        "requires_card": False,
        "reason": "permitted",
    }


def _slug_handle(name: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "-", (name or "").strip().lower()).strip("-")
    return f"@{clean or 'node'}"


def _probe_tailscale_peers() -> List[Dict[str, Any]]:
    """Read live AitherMesh peers from Tailscale (host or subnet-router container)."""
    cmds = (
        ["tailscale", "status", "--json"],
        ["podman", "exec", "aitheros-mesh-subnet-router", "tailscale", "status", "--json"],
    )
    for cmd in cmds:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=4)
            if proc.returncode != 0 or not proc.stdout.strip():
                continue
            data = json.loads(proc.stdout)
            rows: List[Dict[str, Any]] = []
            self_node = data.get("Self") or {}
            if self_node:
                ips = self_node.get("TailscaleIPs") or []
                hname = self_node.get("HostName") or socket.gethostname()
                rows.append({
                    "handle": _slug_handle(hname),
                    "node_id": hname,
                    "overlay_ip": ips[0] if ips else "",
                    "online": True,
                    "role": "self",
                })
            for peer in (data.get("Peer") or {}).values():
                ips = peer.get("TailscaleIPs") or []
                hname = peer.get("HostName") or peer.get("DNSName", "").split(".")[0] or "peer"
                rows.append({
                    "handle": _slug_handle(hname),
                    "node_id": hname,
                    "overlay_ip": ips[0] if ips else "",
                    "online": bool(peer.get("Online", False)),
                    "role": "mesh-peer",
                })
            if rows:
                return rows
        except Exception:
            continue
    return []


def build_mesh_roster(
    *,
    relay_room: str = "#agents",
    gate_path: Optional[Path] = None,
    peers_override: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Assemble the unified multi-machine @handle roster for group rooms."""
    gate = load_desk_gate(gate_path)
    peers = list(peers_override) if peers_override is not None else _probe_tailscale_peers()

    if not peers:
        hname = socket.gethostname()
        peers = [{
            "handle": _slug_handle(hname),
            "node_id": hname,
            "overlay_ip": "127.0.0.1",
            "online": True,
            "role": "self",
        }]

    roster: List[Dict[str, Any]] = []
    for p in peers:
        is_self = p.get("role") == "self"
        roster.append({
            "handle": p.get("handle") or _slug_handle(str(p.get("node_id") or "")),
            "node_id": p.get("node_id") or "",
            "overlay_ip": p.get("overlay_ip") or "",
            "online": bool(p.get("online", False)),
            "role": p.get("role") or "mesh-peer",
            "desk_gate": (
                ("on+card" if gate.require_decision_card else "on") if gate.enabled else "off"
            ) if is_self else "remote",
            "relay_room": relay_room,
        })

    return {
        "ok": True,
        "relay_room": relay_room,
        "online_count": sum(1 for r in roster if r["online"]),
        "total_count": len(roster),
        "desk_gate": gate.to_dict(),
        "roster": roster,
    }


def cmd_desk_gate(args: Any) -> int:
    """CLI handler for ``adk desk gate on|off|status``."""
    verb = getattr(args, "gate_verb", None) or "status"
    as_json = bool(getattr(args, "json_output", False))
    gate_path = Path(args.config).expanduser() if getattr(args, "config", None) else DEFAULT_GATE_PATH

    pol = load_desk_gate(gate_path)
    if verb == "on":
        pol.enabled = True
        if getattr(args, "no_card", False):
            pol.require_decision_card = False
        elif getattr(args, "require_card", False):
            pol.require_decision_card = True
        for peer in getattr(args, "allow_peer", None) or []:
            if peer not in pol.allowed_peers:
                pol.allowed_peers.append(peer)
        for peer in getattr(args, "deny_peer", None) or []:
            pol.allowed_peers = [p for p in pol.allowed_peers if p != peer]
        for pat in getattr(args, "allow_cmd", None) or []:
            if pat not in pol.allowed_commands:
                pol.allowed_commands.append(pat)
        save_desk_gate(pol, gate_path)
    elif verb == "off":
        pol.enabled = False
        save_desk_gate(pol, gate_path)

    payload = {"ok": True, "config": str(gate_path), "policy": pol.to_dict()}
    if as_json:
        print(json.dumps(payload, indent=2))
        return 0

    state = "ON" if pol.enabled else "OFF (fail-closed)"
    card = "required (Decision Card / X-A2A-Grant)" if pol.require_decision_card else "not required"
    peers = ", ".join(pol.allowed_peers) if pol.allowed_peers else "any paired mesh peer"
    cmds = ", ".join(pol.allowed_commands) if pol.allowed_commands else "all desk palette commands"
    print(f"  Remote Desktop Gate: {state}")
    print(f"  Decision Card gate:  {card}")
    print(f"  Allowed peers:       {peers}")
    print(f"  Allowed commands:    {cmds}")
    print(f"  Config file:         {gate_path}")
    return 0


def cmd_mesh_roster(args: Any) -> int:
    """CLI handler for ``adk mesh roster``."""
    room = getattr(args, "relay_room", None) or "#agents"
    as_json = bool(getattr(args, "json_output", False))
    data = build_mesh_roster(relay_room=room)
    if as_json:
        print(json.dumps(data, indent=2))
        return 0

    print()
    print(f"  AitherMesh Multi-Machine Roster  (room: {data['relay_room']}, {data['online_count']}/{data['total_count']} online)")
    print("  ------------------------------------------------------------------------")
    print(f"  {'HANDLE':<18} {'OVERLAY IP':<16} {'STATE':<9} {'ROLE':<10} {'DESK GATE'}")
    for row in data["roster"]:
        st = "online" if row["online"] else "offline"
        print(f"  {row['handle']:<18} {row['overlay_ip'] or '-':<16} {st:<9} {row['role']:<10} {row['desk_gate']}")
    print()
    return 0
