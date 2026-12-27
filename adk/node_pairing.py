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

import hmac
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
#: Native Home-Lab Hub claim endpoint (`adk homelab serve`).
HOMELAB_CLAIM_PATH = "/v1/nodes/pair/claim"

#: `adk pair` exit code for "the platform was briefly unavailable; mint a fresh code
#: and try again" (BSD EX_TEMPFAIL). Measured 2026-10-21: Identity answered 503 while
#: its Directory restarted and the installer read the plain exit 1 as final. The
#: retry cannot live here: Identity leaves a code SPENT on any 5xx (the write may
#: have begun -- identity_nodes.pairing_confirm), so only the caller that can mint a
#: new code (the installers, the portal) can retry. 1 stays "refused / bad code".
EXIT_TRANSIENT = 75
#: Statuses that mean "the platform is restarting", never "no".
TRANSIENT_STATUSES = (500, 502, 503, 504)


async def _verify_hub_health_fingerprint(
    client: Any,
    base: str,
    expected_fp: str,
) -> Dict[str, Any]:
    """Fetch ``GET {base}/health`` and compare its ``fingerprint`` against *expected_fp*."""
    health_url = f"{base}/health"
    resp = await client.get(health_url)
    if resp.status_code != 200:
        return {
            "ok": False,
            "error": (
                f"Hub health check at {health_url} returned HTTP {resp.status_code}; "
                "refusing to send join code"
            ),
            "http_status": resp.status_code,
            "transient": resp.status_code in TRANSIENT_STATUSES,
            "code_spent": False,
        }
    try:
        health_data = resp.json()
    except ValueError:
        health_data = None
    actual_fp = (
        str(health_data.get("fingerprint") or "").strip().lower()
        if isinstance(health_data, dict)
        else ""
    )
    if not actual_fp or not hmac.compare_digest(actual_fp, expected_fp.lower()):
        return {
            "ok": False,
            "error": (
                f"Hub fingerprint mismatch at {base} "
                f"(expected {expected_fp.lower()}, got {actual_fp or 'none'}) — "
                "refusing to send join code (possible impostor/MITM hub)"
            ),
            "fingerprint_mismatch": True,
            "code_spent": False,
        }
    return {"ok": True, "health": health_data}


async def pair_with_code(
    code: str,
    portal_url: str,
    node_class: str = "",
    confirm_path: str = _CONFIRM_PATH,
    inference_url: str = "",
    hub_fingerprint: str = "",
) -> Dict[str, Any]:
    """Present a portal or Home-Lab pairing code and register this machine as a node.

    When *code* is a pinned Home-Lab token (``ahlab1:...``) or *hub_fingerprint* is
    provided, ``GET {base}/health`` is verified against the pinned SHA-256 fingerprint
    BEFORE sending the one-time join code.

    Returns ``{"paired": bool, ...}`` — never raises; failures carry ``error``.
    """
    from adk.homelab_hub import decode_join_token, is_join_token

    raw_code = (code or "").strip()
    if not raw_code:
        return {"paired": False, "error": "no code given — run `adk pair <CODE>`"}

    expected_fp = (hub_fingerprint or "").strip().lower()
    effective_portal = (portal_url or "").strip()
    effective_confirm = confirm_path

    if is_join_token(raw_code):
        try:
            decoded = decode_join_token(raw_code)
        except ValueError as exc:
            return {"paired": False, "error": str(exc), "code_spent": False}
        token_fp = decoded["fingerprint"]
        if expected_fp and not hmac.compare_digest(expected_fp, token_fp):
            return {
                "paired": False,
                "error": (
                    f"Conflicting --hub-fingerprint ({expected_fp}) and join token "
                    f"fingerprint ({token_fp})"
                ),
                "fingerprint_mismatch": True,
                "code_spent": False,
            }
        expected_fp = token_fp
        if not effective_portal:
            effective_portal = decoded["hub_url"]
        if effective_confirm == _CONFIRM_PATH:
            effective_confirm = HOMELAB_CLAIM_PATH
        effective_code = decoded["code"]
    else:
        effective_code = raw_code.upper()

    if not effective_portal:
        return {"paired": False, "error": "no hub or portal URL configured"}

    try:
        import httpx

        from adk.enrollment import _persist_device_cert, _save_workspace, build_registration
        from adk.fleet_enroll import _generate_node_id, _load_node_auth, _save_node_auth

        base = effective_portal.rstrip("/")
        async with httpx.AsyncClient(timeout=30.0) as client:
            if expected_fp:
                check = await _verify_hub_health_fingerprint(client, base, expected_fp)
                if not check.get("ok"):
                    return {"paired": False, **{k: v for k, v in check.items() if k != "ok"}}

            node_auth = _load_node_auth()
            node_id = node_auth.get("node_id") or _generate_node_id()

            # An explicit inference url wins over the probe ladder (a server on a port
            # the ladder does not walk, e.g. a pool router); empty = probe as before.
            reg = build_registration(
                node_id,
                node_class=node_class,
                inference_url=inference_url or None,
            )
            payload = {"code": effective_code, **reg}
            resp = await client.post(f"{base}{effective_confirm}", json=payload)

        if resp.status_code != 200:
            detail = resp.text[:200]
            # 400 is overwhelmingly "expired" in practice — say the useful thing.
            hint = (
                " (codes expire quickly — mint a fresh one and retry)"
                if resp.status_code == 400
                else ""
            )
            return {
                "paired": False,
                "error": f"HTTP {resp.status_code}: {detail}{hint}",
                "http_status": resp.status_code,
                "transient": resp.status_code in TRANSIENT_STATUSES,
            }

        data = resp.json()
        tenant_id = data.get("tenant_id", "")

        # Persist EXACTLY what enroll persists, in the same places, so heartbeats
        # and every later `adk` command see a normally-enrolled node.
        _save_workspace(data.get("workspace", {}) or {})
        cert_result = _persist_device_cert(data)
        save_enroll_base = effective_confirm in (IDENTITY_CONFIRM_PATH, HOMELAB_CLAIM_PATH)
        node_auth.update({
            "node_id": data.get("node_id", node_id),
            "tenant_id": tenant_id,
            "bearer_token": data.get("bearer_token", ""),
            "public_url": data.get("public_url", ""),
            "paired_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "enrolled_via": "pairing-code",
            # An Identity / Home-Lab registration: every later start runs the
            # device-token heartbeat against enroll_base.
            "mode": "rich",
            **({"enroll_base": base} if save_enroll_base else {}),
            **({"hub_fingerprint": expected_fp} if expected_fp else {}),
            **({"hub_model_url": str(data["model_url"])} if data.get("model_url") else {}),
            "node_class": reg.get("node_class", node_class),
            "inference_url": reg.get("inference_url", ""),
        })
        _save_node_auth(node_auth)
        try:
            from adk.device_identity import record_facet

            record_facet(
                "daemon",
                node_auth["node_id"],
                capabilities=reg.get("capabilities") or [],
            )
        except Exception as exc:  # noqa: BLE001 -- the local record never fails pairing
            log.debug("record_facet skipped after pairing: %s", exc)
        if data.get("command_key"):
            from adk import node_commands

            node_commands.save_key(node_auth["node_id"], str(data["command_key"]))

        return {
            "paired": True,
            "node_id": node_auth["node_id"],
            "tenant_id": tenant_id,
            "public_url": node_auth["public_url"],
            "cert_enrolled": cert_result.get("success", False),
            "hub_fingerprint": expected_fp or str(data.get("hub_fingerprint") or ""),
            "remote_exec": bool(data.get("remote_exec", False)),
        }
    except Exception as e:  # noqa: BLE001 — CLI surface; the message IS the product
        log.warning("Pairing failed: %s", e)
        is_transport = _is_transport_error(e)
        return {
            "paired": False,
            "error": str(e) or type(e).__name__,
            "transient": is_transport,
            "transport_error": is_transport,
            "code_spent": False if is_transport else None,
        }


def _is_transport_error(exc: BaseException) -> bool:
    """True for a connection/timeout failure (the platform never answered)."""
    try:
        import httpx

        if isinstance(exc, httpx.TransportError):
            return True
    except ImportError as exc:  # pragma: no cover - httpx is a core dependency
        log.debug("httpx unavailable while classifying transport error: %s", exc)
    return isinstance(exc, (ConnectionError, TimeoutError))


def cmd_pair(args: Any) -> int:
    """CLI entry: `adk pair <CODE|TOKEN> [--portal URL] [--join [TOKEN]] [--hub-fingerprint FP]`."""
    import asyncio
    import os
    import sys

    from adk.homelab_hub import decode_join_token, is_join_token

    explicit_portal = (getattr(args, "portal", None) or "").strip()
    env_portal = (os.environ.get("AITHER_PORTAL_URL") or "").strip()
    env_enroll = (os.environ.get("AITHER_ENROLL_BASE") or "").strip()
    hub_fp = (getattr(args, "hub_fingerprint", None) or "").strip()

    portal_url = explicit_portal or env_portal
    confirm_path = _CONFIRM_PATH
    if not portal_url:
        from adk.devices import enroll_base

        portal_url, confirm_path = enroll_base(), IDENTITY_CONFIRM_PATH

    # The code never needs argv: `-` reads it from stdin, and with no code at all it
    # comes from AITHER_PAIR_CODE (the installers do this). A process list shows argv to
    # every user on the machine; popped so a child never inherits a spent credential.
    code = (getattr(args, "code", "") or "").strip()
    join_opt = getattr(args, "join", False)
    if isinstance(join_opt, str) and join_opt.strip():
        code = join_opt.strip()
        if env_enroll and not explicit_portal:
            portal_url = env_enroll
            confirm_path = HOMELAB_CLAIM_PATH
    elif join_opt is True:
        # No code to type: ask to join, the owner approves by number (adk/node_join.py).
        try:
            import awseal  # noqa: F401
        except ImportError:
            print(
                "  ✗ `adk pair --join` requires awseal for device-key signing.\n"
                "    Install it with: pip install 'awdk[seal]'",
                file=sys.stderr,
            )
            return 4
        from adk.devices import enroll_base
        from adk.node_join import approved_code

        portal_url, confirm_path = enroll_base(), IDENTITY_CONFIRM_PATH
        code = approved_code(args, portal_url)
        if not code:
            return 1
    if code == "-":
        code = sys.stdin.readline().strip()
    if not code:
        code = os.environ.pop("AITHER_PAIR_CODE", "").strip()
    if not code:
        print("  ✗ No pairing code: pass it, '-' for stdin, or set AITHER_PAIR_CODE")
        return 2

    if is_join_token(code):
        try:
            decoded = decode_join_token(code)
        except ValueError as exc:
            print(f"  ✗ Invalid Home-Lab join token: {exc}")
            return 2
        if not explicit_portal:
            portal_url = env_enroll or decoded["hub_url"]
        confirm_path = HOMELAB_CLAIM_PATH
        if not hub_fp:
            hub_fp = decoded["fingerprint"]

    print(f"  Pairing this machine with {portal_url} …")
    extra: Dict[str, Any] = {}
    if getattr(args, "inference_url", ""):
        extra["inference_url"] = args.inference_url
    if hub_fp:
        extra["hub_fingerprint"] = hub_fp
    result = asyncio.run(
        pair_with_code(
            code,
            portal_url,
            node_class=default_node_class(getattr(args, "node_class", None)),
            confirm_path=confirm_path,
            **extra,
        )
    )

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
