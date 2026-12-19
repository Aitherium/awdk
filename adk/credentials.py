"""One login per machine: the single writer and reader of the user's bearer.

Two files hold the person's sign-in on a machine:

* ``~/.aither/auth.json`` -- the multi-profile store every CLI reads. Each
  sign-in lands in a profile keyed by the issuer's HOST (``idp.aitherium.com``),
  so signing in to a second issuer adds a profile instead of overwriting one.
  The profile name ``local`` is reserved for the built-in local root account.
* ``~/.aither/session-bearer`` -- the bare bearer the MCP stdio bridge and the
  desktop read. Same token, mode 600.

Before this module each tool wrote whichever of the two it knew about, under a
profile name of its own choosing, and the tools that READ a bearer picked up
whatever was nearest -- including a gateway API key exported in the shell. A
machine could be signed in three different ways at once.

:func:`save_login` writes both files. :func:`user_bearer` returns the person's
bearer and nothing else: a session token, a personal access token
(``aither_pat_``) or an OIDC token. It never returns an API key
(``aither_sk_live_``), an extension key (``aither_ext_``), the local-root
placeholder, or the value of an API-key environment variable. Past a token's
half-life it asks the issuer to extend it (``POST <issuer>/auth/refresh``) and
rewrites both files.

Standard library only: this module is imported by tools that run before any
dependency is installed.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlparse

AUTH_VERSION = 1
AUTH_FILE: Path = Path.home() / ".aither" / "auth.json"
BEARER_FILE: Path = Path.home() / ".aither" / "session-bearer"

#: Reserved profile name: the built-in local root account.
LOCAL_PROFILE = "local"

#: Token kinds that identify a PERSON and may be handed out as the bearer.
USER_KINDS = frozenset({"session", "pat", "oidc", "bearer"})

#: Prefixes of credentials that are NOT a person's login and must never be
#: returned as the user bearer.
NON_USER_PREFIXES = ("aither_sk_", "aither_ext_", "aither_root_local", "sk-")

#: Environment variables that carry API keys. Their values are never a user
#: bearer, even when the same string was stored in a profile.
API_KEY_ENVS = ("AITHERIUM_API_KEY", "AITHER_API_KEY", "AITHER_GATEWAY_KEY")

#: POST <issuer> + this path extends a session.
REFRESH_PATH = "/auth/refresh"

# (url, token, timeout) -> (status, body dict). Injected by tests.
Refresher = Callable[[str, str, float], Tuple[int, Dict[str, Any]]]


class TenantMismatchError(RuntimeError):
    """Raised when stored credentials do not belong to the requested tenant."""


def normalize_tenant(value: Any) -> str:
    """Lower-cased, trimmed tenant identifier or slug."""
    return str(value or "").strip().lower()


def tenant_matches(expected: Any, tenant_id: Any = "", tenant_slug: Any = "") -> bool:
    """True when ``tenant_id`` or ``tenant_slug`` matches ``expected`` (fail closed)."""
    want = normalize_tenant(expected)
    if not want:
        return True
    tid = normalize_tenant(tenant_id)
    slug = normalize_tenant(tenant_slug)
    candidates = {c for c in (tid, slug) if c}
    if not candidates:
        return False
    if tid.startswith("tnt_"):
        candidates.add(tid[4:])
    if slug and not slug.startswith("tnt_"):
        candidates.add(f"tnt_{slug}")
    if want in candidates:
        return True
    if want.startswith("tnt_") and want[4:] in candidates:
        return True
    if not want.startswith("tnt_") and f"tnt_{want}" in candidates:
        return True
    return False


def profile_tenant(profile: Dict[str, Any]) -> Tuple[str, str]:
    """Extract ``(tenant_id, tenant_slug)`` from a stored profile."""
    if not isinstance(profile, dict):
        return "", ""
    user = profile.get("user") if isinstance(profile.get("user"), dict) else {}
    tid = str(profile.get("tenant_id") or user.get("tenant_id") or "").strip()
    slug = str(profile.get("tenant_slug") or user.get("tenant_slug") or "").strip()
    return tid, slug


def profile_matches_tenant(profile: Dict[str, Any], expected_tenant: str) -> bool:
    """Fail-closed check: does ``profile`` belong to ``expected_tenant``?"""
    want = normalize_tenant(expected_tenant)
    if not want:
        return True
    tid, slug = profile_tenant(profile)
    return tenant_matches(want, tid, slug)


def profile_key(issuer: str, tenant: str = "") -> str:
    """Tenant-isolated profile key for ``~/.aither/auth.json``.

    When a tenant is present, keys the profile as ``<host>::<tenant>`` so
    multiple tenants sharing one IdP host (e.g. ``tnt_aitherium`` and
    ``tnt_garg`` on ``idp.aitherium.com``) NEVER overwrite or bleed into each
    other. When no tenant is supplied, preserves the legacy host key.
    """
    host = issuer_key(issuer)
    t = normalize_tenant(tenant)
    return f"{host}::{t}" if t else host


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_time(value: Any) -> Optional[datetime]:
    """ISO-8601 string or epoch seconds -> aware UTC datetime; None if absent."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (ValueError, TypeError, OSError, OverflowError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: Optional[datetime]) -> str:
    return dt.isoformat() if dt else ""


def issuer_key(issuer: str) -> str:
    """The profile name for an issuer: its lower-cased host.

    Raises ValueError for an issuer with no host, or one whose host is the
    reserved ``local`` name.
    """
    raw = (issuer or "").strip()
    host = (urlparse(raw if "://" in raw else f"https://{raw}").hostname or "").lower()
    if not host:
        raise ValueError(f"issuer has no host: {issuer!r}")
    if host == LOCAL_PROFILE:
        raise ValueError("the profile name 'local' is reserved for the local root account")
    return host


def is_user_token(token: str, kind: str = "") -> bool:
    """True when ``token`` may be handed out as the person's bearer."""
    tok = (token or "").strip()
    if not tok:
        return False
    if kind and kind.lower() not in USER_KINDS:
        return False
    if tok.startswith(NON_USER_PREFIXES):
        return False
    for env in API_KEY_ENVS:
        val = os.environ.get(env, "").strip()
        if val and val == tok:
            return False
    return True


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically with mode 600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink()
    try:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        if os.name == "posix":  # Windows ACLs ignore POSIX modes; POSIX must not
            raise


def _load_store(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != AUTH_VERSION:
        return {}
    if not isinstance(data.get("profiles"), dict):
        data["profiles"] = {}
    return data


# ---------------------------------------------------------------------------
# write
# ---------------------------------------------------------------------------


def save_login(
    issuer: str,
    token: str,
    expires_at: Any = "",
    kind: str = "session",
    user: Optional[Dict[str, Any]] = None,
    *,
    tenant: str = "",
    scopes: Optional[list] = None,
    extra: Optional[Dict[str, Any]] = None,
    auth_path: Optional[Path] = None,
    bearer_path: Optional[Path] = None,
) -> str:
    """Persist one sign-in, isolated per ``(issuer, tenant)``. Returns the profile name.

    When ``tenant`` or ``user["tenant_id"]`` / ``user["tenant_slug"]`` is set,
    the profile is keyed as ``<host>::<tenant>`` so signing in to two tenants
    on the same IdP host never overwrites or mixes credentials.
    """
    tok = (token or "").strip()
    if not tok:
        raise ValueError("save_login needs a token")
    user_dict = dict(user or {})
    resolved_tid = str(user_dict.get("tenant_id") or tenant or "").strip()
    resolved_slug = str(user_dict.get("tenant_slug") or "").strip()
    tenant_key = resolved_tid or resolved_slug
    name = profile_key(issuer, tenant_key)
    kind = (kind or "session").lower()
    apath = auth_path or AUTH_FILE
    bpath = bearer_path or BEARER_FILE

    exp = _parse_time(expires_at)
    profile: Dict[str, Any] = dict(extra or {})
    profile.update({
        "issuer": issuer.rstrip("/"),
        "endpoint": profile.get("endpoint") or issuer.rstrip("/"),
        "token_type": profile.get("token_type") or kind,
        "kind": kind,
        "access_token": tok,
        "issued_at": _iso(_now()),
        "expires_at": _iso(exp) if exp else "",
        "tenant_id": resolved_tid,
        "tenant_slug": resolved_slug,
        "user": user_dict,
    })
    if scopes is not None:
        profile["scopes"] = list(scopes)
    if user_dict.get("account_tier"):
        profile["account_tier"] = str(user_dict["account_tier"])

    store = _load_store(apath) or {"version": AUTH_VERSION, "profiles": {}}
    store["version"] = AUTH_VERSION
    store["profiles"][name] = profile
    store["active_profile"] = name
    store["active_tenant_id"] = resolved_tid or resolved_slug
    _write_private(apath, json.dumps(store, indent=2, default=str))

    if is_user_token(tok, kind):
        _write_private(bpath, tok)
    return name


def write_session_bearer(token: str, *, bearer_path: Optional[Path] = None) -> None:
    """Write an already-stored user bearer to the session-bearer file."""
    if not is_user_token(token):
        raise ValueError("refusing to write a non-user credential as the session bearer")
    _write_private(bearer_path or BEARER_FILE, token.strip())


def clear_active_profile(*, auth_path: Optional[Path] = None) -> bool:
    """Sign out: no profile is active. Returns True when auth.json changed."""
    apath = auth_path or AUTH_FILE
    store = _load_store(apath)
    if not store or not store.get("active_profile"):
        return False
    store["active_profile"] = ""
    store["active_tenant_id"] = ""
    _write_private(apath, json.dumps(store, indent=2, default=str))
    return True


def list_tenant_profiles(*, auth_path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Return non-local profiles from ``~/.aither/auth.json`` keyed by profile name."""
    store = _load_store(auth_path or AUTH_FILE)
    profiles = store.get("profiles", {}) if store else {}
    return {k: v for k, v in profiles.items() if k != LOCAL_PROFILE and isinstance(v, dict)}


def select_tenant_profile(
    tenant: str,
    *,
    auth_path: Optional[Path] = None,
    bearer_path: Optional[Path] = None,
) -> Optional[str]:
    """Activate the stored profile matching ``tenant``, or return None (never cross-fallback)."""
    want = normalize_tenant(tenant)
    if not want:
        return None
    apath = auth_path or AUTH_FILE
    bpath = bearer_path or BEARER_FILE
    store = _load_store(apath)
    if not store:
        return None
    profiles = store.get("profiles", {})
    matches = [
        name for name, prof in profiles.items()
        if name != LOCAL_PROFILE and isinstance(prof, dict) and profile_matches_tenant(prof, want)
    ]
    if not matches:
        return None
    matches.sort(key=lambda n: _iso(_parse_time((profiles[n] or {}).get("issued_at"))), reverse=True)
    chosen = matches[0]
    prof = profiles[chosen]
    tid, slug = profile_tenant(prof)
    store["active_profile"] = chosen
    store["active_tenant_id"] = tid or slug
    _write_private(apath, json.dumps(store, indent=2, default=str))
    tok = str(prof.get("access_token") or "").strip()
    if is_user_token(tok, str(prof.get("kind") or "")):
        _write_private(bpath, tok)
    return chosen


# ---------------------------------------------------------------------------
# read (+ refresh)
# ---------------------------------------------------------------------------


def _default_refresher(url: str, token: str, timeout: float) -> Tuple[int, Dict[str, Any]]:
    req = urllib.request.Request(
        url,
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 -- https issuer
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def _usable(profile: Dict[str, Any], now: datetime) -> bool:
    if not isinstance(profile, dict):
        return False
    if not is_user_token(str(profile.get("access_token") or ""), str(profile.get("kind") or "")):
        return False
    exp = _parse_time(profile.get("expires_at"))
    return exp is None or exp > now


def _past_half_life(profile: Dict[str, Any], now: datetime) -> bool:
    exp = _parse_time(profile.get("expires_at"))
    issued = _parse_time(profile.get("issued_at"))
    if exp is None or issued is None or exp <= issued:
        return False
    return now >= issued + (exp - issued) / 2


def _refresh(
    name: str,
    profile: Dict[str, Any],
    refresher: Refresher,
    auth_path: Path,
    bearer_path: Path,
    timeout: float,
) -> Optional[Dict[str, Any]]:
    """Extend ``profile`` at its issuer. Returns the new profile, or None."""
    issuer = str(profile.get("issuer") or profile.get("endpoint") or "").rstrip("/")
    if not issuer.startswith(("https://", "http://")):
        return None
    token = str(profile.get("access_token") or "")
    try:
        status, body = refresher(issuer + REFRESH_PATH, token, timeout)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if status != 200 or not isinstance(body, dict):
        return None
    new_token = str(body.get("access_token") or token)
    new_exp = body.get("expires_at")
    if not new_exp and body.get("expires_in"):
        try:
            from datetime import timedelta

            new_exp = _iso(_now() + timedelta(seconds=int(body["expires_in"])))
        except (TypeError, ValueError):
            new_exp = ""
    keep = {k: v for k, v in profile.items()
            if k not in ("access_token", "expires_at", "issued_at")}
    tid, _slug = profile_tenant(profile)
    saved_name = save_login(
        issuer,
        new_token,
        new_exp or profile.get("expires_at", ""),
        str(profile.get("kind") or "session"),
        profile.get("user") if isinstance(profile.get("user"), dict) else {},
        tenant=tid,
        scopes=profile.get("scopes") if isinstance(profile.get("scopes"), list) else None,
        extra=keep,
        auth_path=auth_path,
        bearer_path=bearer_path,
    )
    return _load_store(auth_path).get("profiles", {}).get(saved_name)


def user_bearer(
    *,
    auth_path: Optional[Path] = None,
    bearer_path: Optional[Path] = None,
    refresher: Optional[Refresher] = None,
    refresh: bool = True,
    timeout: float = 10.0,
    tenant: str = "",
    strict_tenant: bool = False,
) -> str:
    """The person's bearer on this machine, strictly tenant-isolated.

    Security invariants (fail closed):
      1. When ``tenant`` (or ``AITHER_TENANT_ID`` / ``AITHER_TENANT``) is set,
         ONLY profiles matching that exact tenant qualify — NEVER falls back to
         a profile for another tenant or to unscoped ``session-bearer``.
         When ``strict_tenant=True`` and no matching profile exists, raises
         :class:`TenantMismatchError`.
      2. When no explicit tenant is requested and an explicit non-local
         ``active_profile`` is configured, never silently falls back to a
         DIFFERENT tenant's profile if the active profile is expired/invalid.
      3. When ``active_profile`` is unset or ``"local"`` and profiles span
         MULTIPLE distinct tenants, refuses to guess which tenant you meant
         (returns ``""``) instead of silently bleeding across tenants.
    """
    apath = auth_path or AUTH_FILE
    bpath = bearer_path or BEARER_FILE
    now = _now()
    store = _load_store(apath)
    profiles: Dict[str, Any] = store.get("profiles", {}) if store else {}
    active = str(store.get("active_profile") or "") if store else ""
    expected_tenant = normalize_tenant(
        tenant or os.environ.get("AITHER_TENANT_ID") or os.environ.get("AITHER_TENANT") or ""
    )

    ordered = []
    if expected_tenant:
        # Strict tenant filter: consider active first ONLY if it matches, then
        # other profiles matching the SAME expected_tenant. Never cross tenants.
        if active in profiles and profile_matches_tenant(profiles[active], expected_tenant):
            ordered.append(active)
        same_tenant = [
            n for n in profiles
            if n != active and n != LOCAL_PROFILE and profile_matches_tenant(profiles[n], expected_tenant)
        ]
        same_tenant.sort(key=lambda n: _iso(_parse_time((profiles[n] or {}).get("issued_at"))), reverse=True)
        ordered.extend(same_tenant)
    else:
        if active in profiles and active != LOCAL_PROFILE:
            ordered.append(active)
        else:
            others = [n for n in profiles if n != active and n != LOCAL_PROFILE]
            distinct_tenants = {
                normalize_tenant(profile_tenant(profiles[n])[0] or profile_tenant(profiles[n])[1])
                for n in others
                if isinstance(profiles.get(n), dict)
            }
            distinct_tenants.discard("")
            # Ambiguous multi-tenant store with no active tenant selected: fail closed!
            if len(distinct_tenants) > 1:
                return ""
            others.sort(key=lambda n: _iso(_parse_time((profiles[n] or {}).get("issued_at"))), reverse=True)
            ordered.extend(others)

    for name in ordered:
        profile = profiles.get(name) or {}
        if not _usable(profile, now):
            continue
        if refresh and _past_half_life(profile, now):
            renewed = _refresh(name, profile, refresher or _default_refresher,
                               apath, bpath, timeout)
            if renewed and _usable(renewed, _now()):
                return str(renewed["access_token"]).strip()
        return str(profile["access_token"]).strip()

    # Never fall back to unscoped session-bearer when a specific tenant was requested
    # or when an explicit active profile was already judged unusable.
    if expected_tenant:
        if strict_tenant:
            active_tid = normalize_tenant(store.get("active_tenant_id") or "") if store else ""
            raise TenantMismatchError(
                f"No valid session for tenant '{expected_tenant}'"
                + (f" (active tenant is '{active_tid}')" if active_tid else "")
                + f". Run: adk login --tenant {expected_tenant}"
            )
        return ""
    if active and active != LOCAL_PROFILE and active in profiles:
        return ""

    try:
        tok = bpath.read_text(encoding="utf-8").strip()
    except OSError:
        tok = ""
    # A bearer file carries no expiry. When auth.json holds the same token, the
    # profile already judged it (expired / not a user token), so do not revive it.
    if any(isinstance(p, dict) and str(p.get("access_token") or "").strip() == tok
           for p in profiles.values()):
        return ""
    return tok if is_user_token(tok) else ""


def main(argv: Optional[list] = None) -> int:
    """``python -m adk.credentials``: say whether a user bearer exists (never print it)."""
    tok = user_bearer(refresh=False)
    if tok:
        print(f"signed in: user bearer present ({len(tok)} chars)")
        return 0
    print("not signed in: run `adk login`", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
