"""``adk auth`` — Device-login approval and OAuth provider authentication commands.

Currently supports:
    adk auth approve <CODE_OR_URL> [--identity-url URL] [--json]
    adk auth google-ai-plan [login] [--no-browser] [--client-id ID] [--client-secret-stdin] [--set-default] [--json]
    adk auth google-ai-plan status [--json]
    adk auth google-ai-plan refresh [--json]
    adk auth google-ai-plan logout [--revoke] [--json]
    adk auth google-ai-plan test [--model MODEL] [--simulate-429] [--json]
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from adk.llm.google_ai_plan import DEFAULT_MODEL, GoogleAIPlanQuotaError
from adk.llm.google_ai_plan_auth import (
    GoogleAIPlanAuthError,
    GoogleAIPlanConfigError,
    GoogleAIPlanCredentialStore,
    get_valid_access_token,
    login_google_ai_plan,
    revoke_token,
)

DEFAULT_IDENTITY_URL = "https://idp.aitherium.com/identity"
PHONE_LINK_BASE = "https://app.aitherium.com/auth/device?code="


def normalize_device_user_code(raw: str) -> str | None:
    """Normalize a bare code or link URL to canonical ``XXXX-XXXX`` (mirrors Android ``DeviceLink.codeFrom``)."""
    text = (raw or "").strip()
    if not text:
        return None
    if "://" in text:
        parsed = urllib.parse.urlparse(text)
        qs = urllib.parse.parse_qs(parsed.query)
        cand = (qs.get("user_code") or qs.get("code") or [""])[0]
        text = cand.strip()
        if not text:
            return None
    cleaned = "".join(
        ch.upper()
        for ch in text
        if ch not in ("-", " ", "\u2011", "\u2013", "\u2014", "\t")
    )
    if len(cleaned) != 8 or not cleaned.isalnum():
        return None
    return f"{cleaned[:4]}-{cleaned[4:]}"


def phone_link_url(user_code: str) -> str:
    """Return the verified Android App Link URL that opens ``LinkActivity`` directly on phone camera scan."""
    norm = normalize_device_user_code(user_code)
    return f"{PHONE_LINK_BASE}{norm}" if norm else ""


def approve_device_code(
    raw_code: str,
    *,
    identity_url: str | None = None,
    token: str | None = None,
    opener: Callable[[urllib.request.Request, float], tuple[int, dict[str, Any]]] | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict[str, Any]]:
    """Approve a pending RFC 8628 device code using this machine's signed-in session bearer."""
    code = normalize_device_user_code(raw_code)
    if not code:
        return 400, {"error": "invalid_code", "detail": "Expected an 8-character device code like ABCD-2345 (or link URL)."}

    bearer = (token if token is not None else "").strip()
    if not bearer:
        try:
            from adk.credentials import user_bearer
            bearer = user_bearer().strip()
        except Exception:
            bearer = ""
    if not bearer:
        return 401, {
            "error": "not_signed_in",
            "detail": "This machine is not signed in. Sign in with `adk login` here or approve from the Aither phone app (Settings > Link a device).",
        }

    base = (
        identity_url
        or os.environ.get("AITHERIDENTITY_URL")
        or os.environ.get("AITHERIUM_BASE_URL")
        or DEFAULT_IDENTITY_URL
    ).rstrip("/")
    url = f"{base}/auth/device/authorize?user_code={urllib.parse.quote(code, safe='')}"
    try:
        from adk import __version__ as _ver
    except Exception:
        _ver = "0"
    req = urllib.request.Request(
        url,
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"awdk/{_ver} (adk-auth-approve)",
        },
    )

    if opener is not None:
        return opener(req, timeout)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 -- explicit IdP URL
            raw_body = resp.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw_body) if raw_body else {}
            except ValueError:
                body = {"message": raw_body}
            return int(resp.status), body if isinstance(body, dict) else {"result": body}
    except urllib.error.HTTPError as exc:
        raw_err = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            body = json.loads(raw_err) if raw_err else {}
        except ValueError:
            body = {"detail": raw_err or str(exc)}
        return int(exc.code), body if isinstance(body, dict) else {"detail": str(body)}
    except (urllib.error.URLError, OSError) as exc:
        return 0, {"error": "network_error", "detail": f"Cannot reach {base}: {exc}"}


def register_parser(sub: Any) -> None:
    """Attach ``auth`` to the top-level ``adk`` subparsers."""
    p = sub.add_parser(
        "auth",
        help="Approve device logins and authenticate external OAuth providers",
    )
    asub = p.add_subparsers(dest="auth_provider")

    ap = asub.add_parser(
        "approve",
        help="Approve a pending device-login code (XXXX-XXXX or URL) from this already-signed-in machine",
    )
    ap.add_argument(
        "code",
        help="Device code shown on the other device (e.g. ABCD-2345) or its full link URL",
    )
    ap.add_argument(
        "--identity-url",
        default=None,
        help=f"AitherIdentity base URL (default: {DEFAULT_IDENTITY_URL})",
    )
    ap.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    gp = asub.add_parser(
        "google-ai-plan",
        help="Sign in with Google AI Plan (Desktop PKCE + RFC 9449 DPoP)",
    )
    gp.add_argument(
        "action",
        nargs="?",
        default="login",
        choices=("login", "status", "refresh", "logout", "test"),
        help="Action to perform (default: login)",
    )
    gp.add_argument("--no-browser", action="store_true", help="Do not launch browser (SSH/headless paste mode)")
    gp.add_argument("--client-id", default=None, help="Google Desktop OAuth client_id")
    gp.add_argument(
        "--client-secret-stdin",
        action="store_true",
        help="Read Google Desktop OAuth client_secret from stdin (never passed on argv)",
    )
    gp.add_argument("--set-default", action="store_true", help="Set default_backend to google-ai-plan after login")
    gp.add_argument("--revoke", action="store_true", help="Revoke refresh token with Google on logout")
    gp.add_argument("--model", default=DEFAULT_MODEL, help=f"Model for test probe (default: {DEFAULT_MODEL})")
    gp.add_argument(
        "--simulate-429",
        action="store_true",
        help="Inject a synthetic daily-quota 429 on primary to test :8287 local-bridge failover",
    )
    gp.add_argument("--json", action="store_true", help="Machine-readable JSON output")


def _mask_client_id(client_id: str) -> str:
    cid = (client_id or "").strip()
    if not cid:
        return ""
    if len(cid) <= 12:
        return "..." + cid[-4:]
    return f"{cid[:6]}...{cid[-10:]}"


def _probe_local_bridge() -> dict[str, Any]:
    base = os.environ.get("AITHER_LOCAL_BRIDGE_URL", "").strip()
    if not base:
        host = os.environ.get("AITHER_LOCAL_BRIDGE_HOST", "127.0.0.1").strip() or "127.0.0.1"
        port = os.environ.get("AITHER_LOCAL_BRIDGE_PORT", "8287").strip() or "8287"
        base = f"http://{host}:{port}"
    base = base.rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    result: dict[str, Any] = {"url": base, "reachable": False, "marker_ok": False}
    try:
        with urllib.request.urlopen(f"{base}/__local_bridge_health", timeout=2.0) as resp:
            result["reachable"] = resp.status == 200
            body = resp.read().decode("utf-8", errors="replace")
            result["marker_ok"] = "aither-local-bridge" in body
    except Exception:
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=2.0) as resp:
                result["reachable"] = resp.status == 200
        except Exception as exc:
            result["detail"] = str(exc)
    return result


def _status_payload(store: GoogleAIPlanCredentialStore) -> dict[str, Any]:
    """Build sanitized status payload — NEVER includes tokens or private JWK scalars."""
    cred = None
    binding = "unsealed"
    load_error = ""
    try:
        cred = store.load(verify_binding=False)
        if cred is not None:
            binding = store.binding_status(cred)
    except Exception as exc:
        load_error = str(exc)

    now = time.time()
    bridge = _probe_local_bridge()

    if cred is None:
        return {
            "provider": "google-ai-plan",
            "signed_in": False,
            "storage_backend": store.storage_backend,
            "device_binding": binding,
            "local_bridge": bridge,
            "error": load_error,
        }

    ttl_s = max(0, int(cred.expires_at - now))
    return {
        "provider": "google-ai-plan",
        "signed_in": True,
        "storage_backend": store.storage_backend,
        "client_id_masked": _mask_client_id(cred.client_id),
        "expires_at": cred.expires_at,
        "remaining_ttl_s": ttl_s,
        "jwk_thumbprint": cred.jwk_thumbprint,
        "device_binding": binding,
        "bound_at": cred.bound_at,
        "local_bridge": bridge,
    }


def cmd_auth(
    args: Any,
    out: Callable[[str], None] = print,
    *,
    store: GoogleAIPlanCredentialStore | None = None,
    approve_opener: Callable[[urllib.request.Request, float], tuple[int, dict[str, Any]]] | None = None,
    approve_token: str | None = None,
) -> int:
    """Dispatch ``adk auth <subcommand>``."""
    provider = getattr(args, "auth_provider", None)
    as_json = bool(getattr(args, "json", False))

    if provider == "approve":
        raw_code = str(getattr(args, "code", "") or "")
        norm = normalize_device_user_code(raw_code)
        status, body = approve_device_code(
            raw_code,
            identity_url=getattr(args, "identity_url", None),
            token=approve_token,
            opener=approve_opener,
        )
        ok = status == 200 and body.get("status") == "authorized"
        if as_json:
            out(json.dumps({"ok": ok, "status": status, "user_code": norm or raw_code, **body}, indent=2))
            return 0 if ok else 1
        if ok:
            client_name = str(body.get("client_name") or "Device")
            out(f"  [+] Approved {norm} ({client_name}). The device will finish signing in within a few seconds.")
            return 0
        detail = str(body.get("detail") or body.get("error") or body.get("message") or f"HTTP {status}")
        if status == 401 and body.get("error") != "not_signed_in":
            detail = "This machine's session expired — run `adk login` here or approve from the Aither phone app."
        elif status == 404:
            detail = f"Code {norm or raw_code} was not found or has expired — generate a fresh code on the device."
        out(f"  [!] {detail}")
        return 1

    if provider != "google-ai-plan":
        out("Usage: adk auth approve <CODE> | adk auth google-ai-plan [login|status|refresh|logout|test]")
        return 2

    action = getattr(args, "action", None) or "login"
    cred_store = store or GoogleAIPlanCredentialStore()

    if action == "status":
        payload = _status_payload(cred_store)
        if as_json:
            out(json.dumps(payload, indent=2))
            return 0 if payload["signed_in"] else 1
        out("Google AI Plan Auth")
        out(f"  signed_in:      {payload['signed_in']}")
        out(f"  storage:        {payload['storage_backend']}")
        if payload["signed_in"]:
            out(f"  client_id:      {payload['client_id_masked']}")
            out(f"  remaining_ttl:  {payload['remaining_ttl_s']}s")
            out(f"  dpop_jwk_sha256:{payload['jwk_thumbprint']}")
            binding_str = payload["device_binding"]
            if binding_str == "unsealed":
                binding_str = "unsealed (install awdk[seal] to enable)"
            out(f"  device_binding: {binding_str}")
        elif payload.get("error"):
            out(f"  [!] {payload['error']}")
        bridge = payload["local_bridge"]
        out(
            f"  local_bridge:   {bridge['url']} "
            f"({'reachable' if bridge['reachable'] else 'unreachable'})"
        )
        return 0 if payload["signed_in"] else 1

    if action == "login":
        client_id = getattr(args, "client_id", None)
        client_secret = None
        if getattr(args, "client_secret_stdin", False):
            client_secret = sys.stdin.readline().strip()
        try:
            cred = asyncio.run(
                login_google_ai_plan(
                    store=cred_store,
                    client_id=client_id,
                    client_secret=client_secret,
                    no_browser=bool(getattr(args, "no_browser", False)),
                    out=(lambda _s: None) if as_json else out,
                )
            )
        except (GoogleAIPlanConfigError, GoogleAIPlanAuthError) as exc:
            if as_json:
                out(json.dumps({"ok": False, "error": str(exc)}))
            else:
                out(f"  [!] {exc}")
            return 1

        if getattr(args, "set_default", False):
            try:
                from adk.config import save_saved_config
                save_saved_config(
                    {"default_backend": "google-ai-plan"},
                    unset=("inference_url", "default_model", "inference_model", "setup_backend"),
                )
            except Exception as exc:
                if not as_json:
                    out(f"  [!] Could not set default backend: {exc}")

        payload = _status_payload(cred_store)
        if as_json:
            out(json.dumps({"ok": True, **payload}, indent=2))
        else:
            out(f"  [+] Signed in to Google AI Plan (storage={cred_store.storage_backend}, thumbprint={cred.jwk_thumbprint[:12]}...)")
            if getattr(args, "set_default", False):
                out("  [+] Set default_backend = google-ai-plan")
        return 0

    if action == "refresh":
        try:
            _, cred = asyncio.run(
                get_valid_access_token(cred_store, force_refresh=True)
            )
        except (GoogleAIPlanConfigError, GoogleAIPlanAuthError) as exc:
            if as_json:
                out(json.dumps({"ok": False, "error": str(exc)}))
            else:
                out(f"  [!] {exc}")
            return 1
        payload = _status_payload(cred_store)
        if as_json:
            out(json.dumps({"ok": True, **payload}, indent=2))
        else:
            out(f"  [+] Token refreshed (remaining_ttl={payload['remaining_ttl_s']}s, thumbprint={cred.jwk_thumbprint[:12]}...)")
        return 0

    if action == "logout":
        revoked = False
        if getattr(args, "revoke", False):
            try:
                cred = cred_store.load(verify_binding=False)
                if cred and cred.refresh_token:
                    revoked = asyncio.run(revoke_token(cred.refresh_token))
            except Exception:
                revoked = False
        removed = cred_store.delete()
        if as_json:
            out(json.dumps({"ok": True, "removed": removed, "revoked": revoked}))
        else:
            out(f"  [+] Google AI Plan credentials cleared (removed={removed}, revoked={revoked})")
        return 0

    if action == "test":
        from adk.llm import LLMRouter, Message

        model = getattr(args, "model", None) or DEFAULT_MODEL
        simulate_429 = bool(getattr(args, "simulate_429", False))

        async def _run_test():
            router = LLMRouter(provider="google-ai-plan", model=model)
            await router.get_provider()
            if simulate_429:
                async def _raise_429(*_a: Any, **_kw: Any):
                    raise GoogleAIPlanQuotaError(
                        f"Simulated daily limit for {model}",
                        scope="daily",
                        model=model,
                    )
                router._provider.chat = _raise_429  # type: ignore[union-attr,method-assign]
            return await router.chat(
                [Message(role="user", content="Reply with OK.")],
                model=model,
                max_tokens=32,
            )

        try:
            resp = asyncio.run(_run_test())
        except Exception as exc:
            if as_json:
                out(json.dumps({"ok": False, "error": str(exc)}))
            else:
                out(f"  [!] Test failed: {exc}")
            return 1

        if as_json:
            out(json.dumps({
                "ok": True,
                "simulated_429": simulate_429,
                "model": resp.model,
                "content": resp.content,
                "finish_reason": resp.finish_reason,
            }, indent=2))
        else:
            out(f"  [+] Test succeeded (model={resp.model}, simulated_429={simulate_429}): {resp.content[:120]}")
        return 0

    out(f"  [!] Unknown action: {action}")
    return 2
