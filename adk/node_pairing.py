"""Node-initiated pairing — `adk pair <CODE>`.

(Not adk/pairing.py — that module links CHAT identities across Telegram/Discord;
this one pairs THIS MACHINE with the portal as an inference node.)

The other half of AitherVeil's LOCAL_NODE_PAIRING_DESIGN.md (portal + identity
sides landed 2026-08-07). Safari and Firefox block HTTPS→loopback outright, so
the browser can NEVER auto-detect a local node there; and `adk enroll` requires
being signed in on THIS machine first, which is exactly the friction pairing
removes. The flow:

    portal (signed-in browser)  →  shows a 6-character code
    this machine                →  adk pair A7F2E9
    identity                    →  registers this node under the CODE's tenant

The code IS the credential (5-minute TTL, minted by an authenticated user,
tenant-capped) — so unlike `adk enroll` this command deliberately does NOT
require `adk login` here. The response is the standard registration response:
mTLS bundle, capability token, tunnel URL — persisted exactly where enroll
persists them, so everything downstream (heartbeats, gateway routing, the
portal's node list) cannot tell the two enrollment paths apart.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict
from adk.device_class import default_node_class  # noqa: E402

log = logging.getLogger("adk.node_pairing")

_CONFIRM_PATH = "/api/node-pairing/confirm"
#: Identity's own confirm route. The default since 2026-10-03: the portal proxy above
#: answered an anonymous confirm with 401 "Authentication required" (measured), so
#: `adk pair` with no --portal could never succeed.
IDENTITY_CONFIRM_PATH = "/v1/nodes/pairing/confirm"

#: `adk pair` exit code for "the platform was briefly unavailable; mint a fresh code
#: and try again" (BSD EX_TEMPFAIL). Measured 2026-10-21: Identity answered 503 while
#: its Directory restarted and the installer read the plain exit 1 as final. The
#: retry cannot live here: Identity leaves a code SPENT on any 5xx (the write may
#: have begun -- identity_nodes.pairing_confirm), so only the caller that can mint a
#: new code (the installers, the portal) can retry. 1 stays "refused / bad code".
EXIT_TRANSIENT = 75
#: Statuses that mean "the platform is restarting", never "no".
TRANSIENT_STATUSES = (500, 502, 503, 504)


async def pair_with_code(code: str, portal_url: str,
                         node_class: str = "",
                         confirm_path: str = _CONFIRM_PATH,
                         inference_url: str = "") -> Dict[str, Any]:
    """Present a portal pairing code and register this machine as a node.

    Returns ``{"paired": bool, ...}`` — never raises; failures carry ``error``.
    """
    code = (code or "").strip().upper()
    if not code:
        return {"paired": False, "error": "no code given — run `adk pair <CODE>`"}

    try:
        import httpx

        from adk.enrollment import _persist_device_cert, _save_workspace, build_registration
        from adk.fleet_enroll import _generate_node_id, _load_node_auth, _save_node_auth

        node_auth = _load_node_auth()
        node_id = node_auth.get("node_id") or _generate_node_id()

        # An explicit inference url wins over the probe ladder (a server on a port
        # the ladder does not walk, e.g. a pool router); empty = probe as before.
        reg = build_registration(node_id, node_class=node_class,
                                 inference_url=inference_url or None)
        payload = {"code": code, **reg}

        base = portal_url.rstrip("/")
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(f"{base}{confirm_path}", json=payload)

        if resp.status_code != 200:
            detail = resp.text[:200]
            # 400 is overwhelmingly "expired" in practice — say the useful thing.
            hint = " (codes live 5 minutes — mint a fresh one on the portal)" if resp.status_code == 400 else ""
            return {"paired": False, "error": f"HTTP {resp.status_code}: {detail}{hint}",
                    "http_status": resp.status_code,
                    "transient": resp.status_code in TRANSIENT_STATUSES}

        data = resp.json()
        tenant_id = data.get("tenant_id", "")

        # Persist EXACTLY what enroll persists, in the same places, so heartbeats
        # and every later `adk` command see a normally-enrolled node.
        _save_workspace(data.get("workspace", {}) or {})
        cert_result = _persist_device_cert(data)
        node_auth.update({
            "node_id": data.get("node_id", node_id),
            "tenant_id": tenant_id,
            "bearer_token": data.get("bearer_token", ""),
            "public_url": data.get("public_url", ""),
            "paired_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "enrolled_via": "pairing-code",
            # An Identity registration: every later start (`adk rc`, the daemon,
            # boot enrollment) runs the Identity heartbeat, as this device, with
            # bearer_token -- never the legacy hub loop.
            "mode": "rich",
            # Where the device beats with its own token (/v1/nodes/device/*).
            **({"enroll_base": base} if confirm_path == IDENTITY_CONFIRM_PATH else {}),
            "node_class": reg.get("node_class", node_class),
            "inference_url": reg.get("inference_url", ""),
        })
        _save_node_auth(node_auth)
        try:
            from adk.device_identity import record_facet
            record_facet("daemon", node_auth["node_id"],
                         capabilities=reg.get("capabilities") or [])
        except Exception:  # noqa: BLE001 -- the local record never fails pairing
            pass
        if data.get("command_key"):
            from adk import node_commands

            node_commands.save_key(node_auth["node_id"], str(data["command_key"]))

        return {
            "paired": True,
            "node_id": node_auth["node_id"],
            "tenant_id": tenant_id,
            "public_url": node_auth["public_url"],
            "cert_enrolled": cert_result.get("success", False),
        }
    except Exception as e:  # noqa: BLE001 — CLI surface; the message IS the product
        log.warning("Pairing failed: %s", e)
        is_transport = _is_transport_error(e)
        return {"paired": False, "error": str(e) or type(e).__name__,
                "transient": is_transport,
                "transport_error": is_transport,
                "code_spent": False if is_transport else None}


def _is_transport_error(exc: BaseException) -> bool:
    """True for a connection/timeout failure (the platform never answered)."""
    try:
        import httpx

        if isinstance(exc, httpx.TransportError):
            return True
    except ImportError:  # pragma: no cover - httpx is a core dependency
        pass
    return isinstance(exc, (ConnectionError, TimeoutError))


def cmd_pair(args: Any) -> int:
    """CLI entry: `adk pair <CODE> [--portal URL]`."""
    import asyncio
    import os

    portal_url = getattr(args, "portal", None) or os.environ.get("AITHER_PORTAL_URL", "")
    confirm_path = _CONFIRM_PATH
    if not portal_url:
        from adk.devices import enroll_base

        portal_url, confirm_path = enroll_base(), IDENTITY_CONFIRM_PATH
    # The code never needs argv: `-` reads it from stdin, and with no code at all it
    # comes from AITHER_PAIR_CODE (the installers do this). A process list shows argv to
    # every user on the machine; popped so a child never inherits a spent credential.
    code = (getattr(args, "code", "") or "").strip()
    if getattr(args, "join", False):
        # No code to type: ask to join, the owner approves by number (adk/node_join.py).
        try:
            import awseal  # noqa: F401
        except ImportError:
            print(
                "  ✗ `adk pair --join` requires awseal for device-key signing.\n"
                "    Install it with: pip install 'awdk[seal]'",
                file=__import__("sys").stderr,
            )
            return 4
        from adk.devices import enroll_base
        from adk.node_join import approved_code

        portal_url, confirm_path = enroll_base(), IDENTITY_CONFIRM_PATH
        code = approved_code(args, portal_url)
        if not code:
            return 1
    if code == "-":
        import sys

        code = sys.stdin.readline().strip()
    if not code:
        code = os.environ.pop("AITHER_PAIR_CODE", "").strip()
    if not code:
        print("  ✗ No pairing code: pass it, '-' for stdin, or set AITHER_PAIR_CODE")
        return 2

    print(f"  Pairing this machine with {portal_url} …")
    extra = {}
    if getattr(args, "inference_url", ""):
        extra["inference_url"] = args.inference_url
    result = asyncio.run(pair_with_code(
        code, portal_url, node_class=default_node_class(getattr(args, "node_class", None)),
        confirm_path=confirm_path, **extra))

    if not result.get("paired"):
        print(f"  ✗ Pairing failed: {result.get('error', 'unknown error')}")
        if result.get("transport_error"):
            print("    Could not reach the server; your join code was NOT spent. "
                  "Check your network connection and retry `adk pair` with the same code.")
            return EXIT_TRANSIENT
        if result.get("transient"):
            print("    The platform was briefly unavailable; this code is spent. "
                  "Mint a fresh code and run `adk pair` again in a minute.")
            return EXIT_TRANSIENT
        return 1

    print(f"  ✓ Paired as node {result['node_id']} (tenant {result.get('tenant_id') or '?'})")
    if not getattr(args, "no_autostart", False):
        # The device keeps beating (and taking the owner's commands) after this
        # command exits and after a reboot: a per-user autostart, no elevation.
        from adk.node_beat import install_autostart

        auto = install_autostart()
        if auto.get("autostart") not in (None, "failed", "unsupported"):
            print(f"    Heartbeat: running, starts at login ({auto['autostart']})")
        else:
            print(f"    Heartbeat: NOT installed ({auto.get('detail', auto.get('autostart'))});"
                  " run `python -m adk.node_beat` to keep this machine online")
    # File indexing is OPT-IN on `adk pair` (default OFF). Enable via --index-files
    # or AITHER_PAIR_FILE_INDEX=1; AITHER_NO_FILE_INDEX=1 / --no-autostart always disables.
    _env_index = os.environ.get("AITHER_PAIR_FILE_INDEX", "").strip().lower()
    _want_index = (
        bool(getattr(args, "index_files", False))
        or _env_index in ("1", "true", "yes", "on")
    )
    _blocked_index = (
        bool(getattr(args, "no_autostart", False))
        or os.environ.get("AITHER_NO_FILE_INDEX") == "1"
    )
    if _want_index and not _blocked_index:
        from adk import file_index
        print(f"    {file_index.summary_line(file_index.install(args))}")
    else:
        print(
            "    File index: off "
            "(opt-in; pass --index-files or set AITHER_PAIR_FILE_INDEX=1 to enable)"
        )
    if result.get("public_url"):
        print(f"    Reachable via {result['public_url']}")
    if not result.get("cert_enrolled"):
        print("    (device cert not issued — re-run `adk pair` with a fresh code to retry)")
    print("    The portal tab you minted the code in should flip to connected on its own.")
    return 0
