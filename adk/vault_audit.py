"""Live non-destructive token health & scope auditing for AitherSecrets.

Provides ``adk vault audit [--provider all|hf|gh|aws|cf]`` and shared provider
scope verification primitives reused by ``adk secret sync-targets``.

Security invariant:
  Secret values are held strictly in-memory for the duration of a single API
  verification request and are NEVER printed, logged, serialized to JSON, or
  included in exception messages.
"""

from __future__ import annotations

import datetime as _dt
import fnmatch
import hashlib
import hmac
import json
import os
import re
import socket
import xml.etree.ElementTree as _ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

try:
    from adk._tls import tls_verify
except Exception:  # pragma: no cover - standalone fallback
    def tls_verify():
        return True


# Default AitherMesh AitherSecrets URL (overrideable via AITHER_SECRETS_URL,
# --secrets-url, ~/.aither/vault.json, or OS keyring).
DEFAULT_LOCAL_SECRETS_URL = "https://127.0.0.1:8111"
DEFAULT_MESH_SECRETS_URL = ""

_VAULT_CONFIG_FILE = Path.home() / ".aither" / "vault.json"
_VAULT_MESH_CONFIG_FILE = Path.home() / ".aither" / "vault-mesh.json"
_INTERNAL_KEY_FILE = Path.home() / ".aither" / "internal_key.txt"
_SYSTEM_SECRETS_ENV = Path("/etc/aither/aitheros-secrets.env")
_FLEET_CA_CANDIDATES = (
    Path.home() / ".aither" / "tls" / "ca-bundle-with-fleet.pem",
    Path.home() / ".aither" / "aithernet-ca-bundle.pem",
)
_MESH_ROUTES_FILE = Path.home() / ".aither" / "mesh_routes.json"

_PROVIDER_ALIASES = {
    "all": "all",
    "hf": "hf",
    "huggingface": "hf",
    "hugging_face": "hf",
    "gh": "gh",
    "github": "gh",
    "aws": "aws",
    "amazon": "aws",
    "cf": "cf",
    "cloudflare": "cf",
}

# Suffixes / patterns that indicate non-token config keys rather than bearer/API tokens.
_NON_TOKEN_SUFFIXES = (
    "_REGION",
    "_DEFAULT_REGION",
    "_ZONE_ID",
    "_ACCOUNT_ID",
    "_ORG",
    "_ORG_ID",
    "_USER",
    "_USERNAME",
    "_EMAIL",
    "_URL",
    "_URI",
    "_ENDPOINT",
    "_HOST",
    "_PORT",
    "_BUCKET",
    "_REPO",
    "_REPOSITORY",
    "_HOME",
    "_DIR",
    "_PATH",
    "_ARN",
    "_ROLE",
    "_ROLE_ARN",
    "_APP_ID",
    "_INSTALLATION_ID",
    "_CLIENT_ID",
    "_CLIENT_SECRET",
    "_WEBHOOK_SECRET",
    "_TUNNEL_ID",
    "_TUNNEL_TOKEN",
    "_MODEL",
    "_NAMESPACE",
    "_PROJECT",
    "_PROJECT_ID",
    "_KEY_ID",  # handled explicitly for AWS_ACCESS_KEY_ID
    "_SECRET_ACCESS_KEY",  # paired with AWS_ACCESS_KEY_ID
    "_SESSION_TOKEN",  # paired with AWS_ACCESS_KEY_ID
)


@dataclass
class AuditResult:
    name: str
    provider: str
    status: str  # OK | REVOKED | SCOPE_DRIFT | ERROR | SKIPPED
    scopes: str
    expected_scopes: list[str] = field(default_factory=list)
    observed_scopes: list[str] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "provider": self.provider,
            "status": self.status,
            "scopes": self.scopes,
            "expected_scopes": list(self.expected_scopes),
            "observed_scopes": list(self.observed_scopes),
            "detail": self.detail,
        }


# ── Vault endpoint & credential resolution ───────────────────────────────────

def normalize_provider(raw: str | None) -> str:
    if not raw:
        return ""
    return _PROVIDER_ALIASES.get(str(raw).strip().lower(), str(raw).strip().lower())


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _read_env_key(path: Path, key: str) -> Optional[str]:
    try:
        if not path.is_file():
            return None
        for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if line.startswith(key + "="):
                val = line[len(key) + 1:].strip().strip('"').strip("'")
                if val:
                    return val
    except Exception:
        pass
    return None


def _tcp_open(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _keyring_stored(account: str) -> Optional[str]:
    try:
        from adk import vault_lockbox
        return vault_lockbox._get_stored(account)
    except Exception:
        return None


def _local_keyring_secret(name: str) -> Optional[str]:
    try:
        from adk.builtin_tools import _load_secrets
        val = _load_secrets().get(name)
        return str(val).strip() if val else None
    except Exception:
        return None


def _is_jwt(token: str) -> bool:
    parts = token.split(".")
    return len(parts) == 3 and all(len(p) >= 8 for p in parts)


def _read_key_file(path: Path) -> Optional[str]:
    try:
        if path.is_file():
            val = path.read_text(encoding="utf-8", errors="ignore").strip()
            if val:
                return val
    except Exception:
        pass
    return None


def resolve_vault_config(
    secrets_url: Optional[str] = None,
    api_key: Optional[str] = None,
    config_url_hint: Optional[str] = None,
) -> tuple[str, dict[str, str], Any, Any]:
    """Resolve ``(base_url, headers, verify, cert)`` for talking to AitherSecrets.

    Works zero-config on both local loopback (:8111) and configured mesh peers
    (via AITHER_SECRETS_URL, AITHER_MESH_SECRETS_URL, ~/.aither/vault-mesh.json,
    ~/.aither/internal_key.txt, or ~/.aither/tls/ca-bundle-with-fleet.pem).
    """
    vault_cfg = {**_read_json_file(_VAULT_CONFIG_FILE), **_read_json_file(_VAULT_MESH_CONFIG_FILE)}
    mesh_routes = _read_json_file(_MESH_ROUTES_FILE).get("routes", {})
    if not isinstance(mesh_routes, dict):
        mesh_routes = {}

    aither_env = Path.home() / ".aither" / ".env"

    # 1. URL resolution
    url = (
        secrets_url
        or os.environ.get("AITHER_SECRETS_URL")
        or vault_cfg.get("url")
        or vault_cfg.get("secrets_url")
        or _keyring_stored("url")
        or _read_env_key(aither_env, "AITHER_SECRETS_URL")
        or config_url_hint
        or mesh_routes.get("aitheros-secrets")
        or mesh_routes.get("aither-secrets")
        or mesh_routes.get("secrets")
    )
    if not url:
        if _tcp_open("127.0.0.1", 8111):
            url = DEFAULT_LOCAL_SECRETS_URL
        else:
            url = (
                os.environ.get("AITHER_MESH_SECRETS_URL")
                or DEFAULT_MESH_SECRETS_URL
                or DEFAULT_LOCAL_SECRETS_URL
            )
    url = str(url).strip().rstrip("/")

    # 2. Credential resolution (internal secret / X-API-Key first, then Bearer)
    internal_key = (
        api_key
        or os.environ.get("AITHER_INTERNAL_SECRET")
        or os.environ.get("AITHER_SECRETS_API_KEY")
        or vault_cfg.get("api_key")
        or vault_cfg.get("master_key")
        or _keyring_stored("master-key")
        or _read_key_file(_INTERNAL_KEY_FILE)
        or _read_env_key(aither_env, "AITHER_INTERNAL_SECRET")
        or _read_env_key(aither_env, "AITHER_SECRETS_API_KEY")
        or _read_env_key(_SYSTEM_SECRETS_ENV, "AITHER_INTERNAL_SECRET")
        or _local_keyring_secret("AITHER_INTERNAL_SECRET")
        or _local_keyring_secret("AITHER_SECRETS_API_KEY")
    )

    bearer = os.environ.get("AITHER_API_KEY") or os.environ.get("AITHER_AGENT_CREDENTIAL")
    if not bearer and not internal_key:
        try:
            from adk.shell.auth import AuthStore
            bearer = AuthStore.get_active_token()
        except Exception:
            bearer = None

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if internal_key:
        key_str = str(internal_key).strip()
        if _is_jwt(key_str):
            headers["Authorization"] = f"Bearer {key_str}"
        else:
            headers["X-API-Key"] = key_str
    elif bearer:
        headers["Authorization"] = f"Bearer {str(bearer).strip()}"

    # 3. Optional mTLS client cert
    cert_path = (
        os.environ.get("AITHER_SECRETS_CLIENT_CERT")
        or vault_cfg.get("client_cert")
    )
    key_path = (
        os.environ.get("AITHER_SECRETS_CLIENT_KEY")
        or vault_cfg.get("client_key")
    )
    cert: Any = None
    if cert_path and Path(str(cert_path)).is_file():
        if key_path and Path(str(key_path)).is_file():
            cert = (str(cert_path), str(key_path))
        else:
            cert = str(cert_path)

    # 4. TLS verify — respect explicit AITHER_TLS_VERIFY=false only if requested,
    # otherwise prefer explicit CA override or fleet CA bundle before tls_verify().
    tls_flag = os.environ.get("AITHER_TLS_VERIFY", "").strip().lower()
    if tls_flag in ("false", "0", "no", "off"):
        verify: Any = tls_verify()
    else:
        ca_override = (
            os.environ.get("AITHER_SECRETS_CA_BUNDLE")
            or os.environ.get("AITHER_CA_BUNDLE")
            or vault_cfg.get("ca_bundle")
        )
        if ca_override and Path(str(ca_override)).is_file():
            verify = str(ca_override)
        else:
            fleet_ca = next((str(p) for p in _FLEET_CA_CANDIDATES if p.is_file()), None)
            verify = fleet_ca if fleet_ca else tls_verify()

    return url, headers, verify, cert


def make_vault_client(
    secrets_url: Optional[str] = None,
    api_key: Optional[str] = None,
    config_url_hint: Optional[str] = None,
    timeout: float = 15.0,
):
    import httpx

    url, headers, verify, cert = resolve_vault_config(
        secrets_url=secrets_url,
        api_key=api_key,
        config_url_hint=config_url_hint,
    )
    kwargs: dict[str, Any] = {
        "base_url": url,
        "headers": headers,
        "verify": verify,
        "timeout": timeout,
    }
    if cert is not None:
        kwargs["cert"] = cert
    return httpx.Client(**kwargs)


def fetch_vault_secrets_metadata(client) -> list[dict[str, Any]]:
    """Fetch secret metadata rows from ``GET /secrets`` (never values)."""
    resp = client.get("/secrets")
    resp.raise_for_status()
    payload = resp.json()
    if isinstance(payload, dict):
        rows = payload.get("secrets", [])
    elif isinstance(payload, list):
        rows = payload
    else:
        rows = []

    out: list[dict[str, Any]] = []
    for item in rows:
        if isinstance(item, str):
            out.append({"name": item})
        elif isinstance(item, dict):
            name = item.get("name") or item.get("key")
            if name:
                # Explicitly drop any accidental value field from metadata dicts.
                safe = {k: v for k, v in item.items() if k != "value"}
                safe["name"] = str(name)
                out.append(safe)
    out.sort(key=lambda d: d["name"].lower())
    return out


def fetch_vault_secret_value(client, name: str) -> Optional[str]:
    """Fetch a single secret value in-memory from ``GET /secrets/{name}``."""
    resp = client.get(f"/secrets/{name}")
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        val = data.get("value")
        return str(val) if val is not None else None
    return None


# ── Provider classification & scope metadata extraction ──────────────────────

def extract_expected_scopes(item: dict[str, Any]) -> list[str]:
    """Extract declared expected scopes from secret metadata, if present."""
    raw = item.get("scopes")
    if raw is None and isinstance(item.get("metadata"), dict):
        raw = item["metadata"].get("scopes")
    if isinstance(raw, str):
        return [s.strip() for s in raw.split(",") if s.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(s).strip() for s in raw if str(s).strip()]
    return []


def classify_secret_provider(item: dict[str, Any]) -> Optional[str]:
    """Return canonical provider ('hf'|'gh'|'aws'|'cf') or None if not auditable."""
    name = str(item.get("name") or "").strip()
    if not name:
        return None
    upper = name.upper()

    # Check explicit structured metadata from AitherSecrets first.
    meta_provider = item.get("provider")
    if not meta_provider and isinstance(item.get("metadata"), dict):
        meta_provider = item["metadata"].get("provider")
    if meta_provider:
        norm = normalize_provider(str(meta_provider))
        if norm in ("hf", "gh", "aws", "cf"):
            # Skip secret-access-key half of AWS pairs (audited alongside access_key_id)
            if norm == "aws" and upper.endswith("_SECRET_ACCESS_KEY"):
                return None
            return norm

    # Explicit AWS access key pair anchor.
    if upper == "AWS_ACCESS_KEY_ID" or upper.endswith("_AWS_ACCESS_KEY_ID") or (
        upper.startswith("AWS_") and upper.endswith("_ACCESS_KEY_ID")
    ):
        return "aws"

    # Skip known non-token config keys.
    for suf in _NON_TOKEN_SUFFIXES:
        if upper.endswith(suf):
            return None

    # HuggingFace tokens
    if re.match(r"^(HF_TOKEN|HF_[A-Z0-9_]*TOKEN|HUGGING_?FACE_[A-Z0-9_]*TOKEN)(_[A-Z0-9_]+)?$", upper):
        return "hf"

    # GitHub tokens / PATs
    if re.match(r"^(GH_TOKEN|GH_[A-Z0-9_]*TOKEN|GH_PAT|GITHUB_TOKEN|GITHUB_[A-Z0-9_]*TOKEN|GITHUB_PAT)(_[A-Z0-9_]+)?$", upper):
        return "gh"

    # Cloudflare API tokens
    if re.match(r"^(CF_API_TOKEN|CF_[A-Z0-9_]*TOKEN|CLOUDFLARE_API_TOKEN|CLOUDFLARE_[A-Z0-9_]*TOKEN)(_[A-Z0-9_]+)?$", upper):
        return "cf"

    return None


def find_aws_pair_names(access_key_name: str, all_names: set[str]) -> tuple[Optional[str], Optional[str]]:
    """Find matching ``SECRET_ACCESS_KEY`` and optional ``SESSION_TOKEN`` names."""
    upper = access_key_name.upper()
    by_upper = {n.upper(): n for n in all_names}
    secret_candidate_u = upper.replace("ACCESS_KEY_ID", "SECRET_ACCESS_KEY")
    session_candidate_u = upper.replace("ACCESS_KEY_ID", "SESSION_TOKEN")
    return by_upper.get(secret_candidate_u), by_upper.get(session_candidate_u)


# ── Live non-destructive provider verifiers ──────────────────────────────────

def _check_expected_hf_scopes(
    expected_scopes: list[str],
    role: str,
    can_write: bool,
    orgs: list[tuple[str, str]],
    secret_name: str = "",
) -> tuple[bool, str]:
    """Return ``(ok, drift_reason)`` for a HuggingFace token."""
    required = [s.strip() for s in expected_scopes if s.strip()]
    if not required and "WRITE" in secret_name.upper():
        required = ["write"]

    org_roles = {org_name.lower(): org_role.lower() for org_name, org_role in orgs}

    missing: list[str] = []
    for req in required:
        low = req.lower()
        if low in ("write", "repo.write", "role:write"):
            if not can_write:
                missing.append(f"write (got {role or 'unknown'})")
        elif low in ("read", "repo.read", "role:read"):
            if role not in ("read", "write", "finegrained"):
                missing.append(f"read (got {role or 'unknown'})")
        elif low.startswith("org:"):
            # Supports "org:Aitherium" or "org:Aitherium:admin"
            parts = low.split(":")
            org_target = parts[1] if len(parts) > 1 else ""
            role_target = parts[2] if len(parts) > 2 else ""
            if org_target not in org_roles:
                missing.append(req)
            elif role_target and org_roles.get(org_target) != role_target:
                missing.append(f"{req} (got {org_roles.get(org_target) or 'member'})")
        elif " " in low or ":" in low:
            # Supports "Aitherium admin" or "Aitherium:admin"
            sep = ":" if ":" in low else " "
            org_target, role_target = [p.strip() for p in low.split(sep, 1)]
            if org_target in org_roles:
                if role_target and org_roles[org_target] != role_target:
                    missing.append(f"{req} (got {org_roles[org_target] or 'member'})")
            elif org_target not in ("role", "scope"):
                missing.append(req)

    if missing:
        return False, "missing: " + ", ".join(missing)
    return True, ""


def verify_hf_token(
    token: str,
    expected_scopes: Optional[list[str]] = None,
    secret_name: str = "",
    http_client=None,
) -> AuditResult:
    """Zero-cost non-destructive HF verification via ``GET /api/whoami-v2``."""
    import httpx

    expected = list(expected_scopes or [])
    if not token or not token.strip():
        return AuditResult(
            name=secret_name, provider="hf", status="REVOKED",
            scopes="empty value", expected_scopes=expected,
        )

    close_client = False
    if http_client is None:
        http_client = httpx.Client(timeout=10.0, verify=True)
        close_client = True

    try:
        resp = http_client.get(
            "https://huggingface.co/api/whoami-v2",
            headers={"Authorization": f"Bearer {token.strip()}"},
        )
    except Exception as exc:
        return AuditResult(
            name=secret_name, provider="hf", status="ERROR",
            scopes=f"network error: {type(exc).__name__}",
            expected_scopes=expected, detail=str(exc)[:120],
        )
    finally:
        if close_client:
            http_client.close()

    if resp.status_code in (401, 403):
        return AuditResult(
            name=secret_name, provider="hf", status="REVOKED",
            scopes=f"HTTP {resp.status_code} (invalid/revoked)",
            expected_scopes=expected,
        )
    if resp.status_code != 200:
        return AuditResult(
            name=secret_name, provider="hf", status="ERROR",
            scopes=f"HTTP {resp.status_code}",
            expected_scopes=expected,
        )

    data = resp.json() if resp.content else {}
    user = str(data.get("name") or "")
    auth = data.get("auth") or {}
    tok_meta = auth.get("accessToken") or {}
    raw_role = str(tok_meta.get("role") or "").strip()
    role_lower = raw_role.lower()

    can_write = role_lower == "write"
    fg_perms: list[str] = []
    if role_lower == "finegrained":
        scoped = (tok_meta.get("fineGrained") or {}).get("scoped") or []
        for entry in scoped:
            perms = entry.get("permissions") or []
            for p in perms:
                ps = str(p)
                if ps not in fg_perms:
                    fg_perms.append(ps)
                if "write" in ps.lower():
                    can_write = True

    orgs: list[tuple[str, str]] = []
    for org in data.get("orgs") or []:
        if isinstance(org, dict) and org.get("name"):
            orgs.append((str(org["name"]), str(org.get("roleInOrg") or "")))

    observed: list[str] = []
    if role_lower == "write":
        observed.append("write")
    elif role_lower == "read":
        observed.append("read")
    elif role_lower == "finegrained":
        observed.append("fineGrained:write" if can_write else "fineGrained:read")
        observed.extend(fg_perms[:4])
    elif raw_role:
        observed.append(raw_role)

    # Include org memberships in display when the token has write/org scope
    # (or if orgs are explicitly checked), while keeping read-only tokens clearly
    # labelled as read.
    scope_parts: list[str] = []
    if role_lower == "read":
        scope_parts.append("read")
    elif role_lower == "write":
        scope_parts.append("write")
        for org_name, org_role in orgs:
            label = f"{org_name} {org_role}".strip()
            scope_parts.append(label)
            observed.append(f"org:{org_name}")
    elif role_lower == "finegrained":
        scope_parts.append("fineGrained:write" if can_write else "fineGrained:read")
        for org_name, org_role in orgs:
            label = f"{org_name} {org_role}".strip()
            scope_parts.append(label)
            observed.append(f"org:{org_name}")
    else:
        scope_parts.append(raw_role or "unknown")
        for org_name, org_role in orgs:
            observed.append(f"org:{org_name}")

    scopes_str = ", ".join(scope_parts)
    if user:
        scopes_str = f"{scopes_str} (user:{user})"

    ok, drift_reason = _check_expected_hf_scopes(
        expected, role_lower, can_write, orgs, secret_name=secret_name,
    )
    if not ok:
        return AuditResult(
            name=secret_name, provider="hf", status="SCOPE_DRIFT",
            scopes=f"{scopes_str} [{drift_reason}]",
            expected_scopes=expected, observed_scopes=observed, detail=drift_reason,
        )
    return AuditResult(
        name=secret_name, provider="hf", status="OK",
        scopes=scopes_str, expected_scopes=expected, observed_scopes=observed,
    )


def verify_gh_token(
    token: str,
    expected_scopes: Optional[list[str]] = None,
    secret_name: str = "",
    http_client=None,
) -> AuditResult:
    """Zero-cost non-destructive GitHub verification via ``GET /user``."""
    import httpx

    expected = list(expected_scopes or [])
    if not token or not token.strip():
        return AuditResult(
            name=secret_name, provider="gh", status="REVOKED",
            scopes="empty value", expected_scopes=expected,
        )

    tok = token.strip()
    close_client = False
    if http_client is None:
        http_client = httpx.Client(timeout=10.0, verify=True)
        close_client = True

    try:
        resp = http_client.get(
            "https://api.github.com/user",
            headers={
                "Authorization": f"Bearer {tok}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "awdk-vault-audit",
            },
        )
    except Exception as exc:
        return AuditResult(
            name=secret_name, provider="gh", status="ERROR",
            scopes=f"network error: {type(exc).__name__}",
            expected_scopes=expected, detail=str(exc)[:120],
        )
    finally:
        if close_client:
            http_client.close()

    if resp.status_code == 401:
        return AuditResult(
            name=secret_name, provider="gh", status="REVOKED",
            scopes="HTTP 401 (bad credentials)", expected_scopes=expected,
        )
    if resp.status_code == 403:
        if resp.headers.get("x-ratelimit-remaining") == "0":
            return AuditResult(
                name=secret_name, provider="gh", status="ERROR",
                scopes="HTTP 403 (rate-limited)", expected_scopes=expected,
            )
        return AuditResult(
            name=secret_name, provider="gh", status="REVOKED",
            scopes="HTTP 403 (forbidden)", expected_scopes=expected,
        )
    if resp.status_code != 200:
        return AuditResult(
            name=secret_name, provider="gh", status="ERROR",
            scopes=f"HTTP {resp.status_code}", expected_scopes=expected,
        )

    data = resp.json() if resp.content else {}
    login = str(data.get("login") or "")
    raw_hdr = resp.headers.get("x-oauth-scopes") or resp.headers.get("X-OAuth-Scopes") or ""
    oauth_scopes = [s.strip() for s in raw_hdr.split(",") if s.strip()]
    is_fine_grained = tok.startswith("github_pat_")

    if is_fine_grained and not oauth_scopes:
        scopes_str = f"fine-grained (user:{login})" if login else "fine-grained"
        observed = ["fine-grained"]
        return AuditResult(
            name=secret_name, provider="gh", status="OK",
            scopes=scopes_str, expected_scopes=expected, observed_scopes=observed,
        )

    observed_lower = {s.lower() for s in oauth_scopes}
    missing: list[str] = []
    for req in expected:
        req_l = req.strip().lower()
        if not req_l:
            continue
        if req_l in observed_lower:
            continue
        # Classic `repo` encompasses `public_repo`, `repo:status`, etc.
        if req_l in ("public_repo", "repo:status", "repo_deployment") and "repo" in observed_lower:
            continue
        if req_l in ("read:org", "write:org") and "admin:org" in observed_lower:
            continue
        missing.append(req)

    base = ", ".join(oauth_scopes) if oauth_scopes else "none"
    scopes_str = f"{base} (user:{login})" if login else base
    if missing:
        reason = "missing: " + ", ".join(missing)
        return AuditResult(
            name=secret_name, provider="gh", status="SCOPE_DRIFT",
            scopes=f"{scopes_str} [{reason}]",
            expected_scopes=expected, observed_scopes=oauth_scopes, detail=reason,
        )
    return AuditResult(
        name=secret_name, provider="gh", status="OK",
        scopes=scopes_str, expected_scopes=expected, observed_scopes=oauth_scopes,
    )


def _aws_sigv4_headers(
    access_key: str,
    secret_key: str,
    body: str,
    session_token: Optional[str] = None,
    region: str = "us-east-1",
    service: str = "sts",
    host: str = "sts.amazonaws.com",
) -> dict[str, str]:
    """Minimal pure-Python AWS SigV4 signer (zero boto3/aws-cli dependency)."""
    now = _dt.datetime.now(_dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

    payload_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    headers = {
        "content-type": "application/x-www-form-urlencoded; charset=utf-8",
        "host": host,
        "x-amz-date": amz_date,
    }
    if session_token:
        headers["x-amz-security-token"] = session_token

    signed_keys = sorted(headers.keys())
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in signed_keys)
    signed_headers = ";".join(signed_keys)
    canonical_request = "\n".join([
        "POST",
        "/",
        "",
        canonical_headers,
        signed_headers,
        payload_hash,
    ])
    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        credential_scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])

    def _sign(key_bytes: bytes, msg: str) -> bytes:
        return hmac.new(key_bytes, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _sign(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, service)
    k_signing = _sign(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    out = {
        "Content-Type": headers["content-type"],
        "Host": host,
        "X-Amz-Date": amz_date,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    if session_token:
        out["X-Amz-Security-Token"] = session_token
    return out


def verify_aws_credentials(
    access_key: str,
    secret_key: str,
    session_token: Optional[str] = None,
    expected_scopes: Optional[list[str]] = None,
    secret_name: str = "AWS_ACCESS_KEY_ID",
    http_client=None,
) -> AuditResult:
    """Zero-cost non-destructive AWS verification via ``STS GetCallerIdentity``."""
    import httpx

    expected = list(expected_scopes or [])
    if not access_key or not access_key.strip() or not secret_key or not secret_key.strip():
        return AuditResult(
            name=secret_name, provider="aws", status="REVOKED",
            scopes="incomplete/empty AWS keypair", expected_scopes=expected,
        )

    body = "Action=GetCallerIdentity&Version=2011-06-15"
    headers = _aws_sigv4_headers(
        access_key.strip(),
        secret_key.strip(),
        body=body,
        session_token=session_token.strip() if session_token else None,
    )

    close_client = False
    if http_client is None:
        http_client = httpx.Client(timeout=10.0, verify=True)
        close_client = True

    try:
        resp = http_client.post(
            "https://sts.amazonaws.com/",
            content=body.encode("utf-8"),
            headers=headers,
        )
    except Exception as exc:
        return AuditResult(
            name=secret_name, provider="aws", status="ERROR",
            scopes=f"network error: {type(exc).__name__}",
            expected_scopes=expected, detail=str(exc)[:120],
        )
    finally:
        if close_client:
            http_client.close()

    if resp.status_code == 200:
        account, arn = "", ""
        try:
            root = _ET.fromstring(resp.text)
            for elem in root.iter():
                tag = elem.tag.rsplit("}", 1)[-1]
                if tag == "Account" and elem.text:
                    account = elem.text.strip()
                elif tag == "Arn" and elem.text:
                    arn = elem.text.strip()
        except Exception:
            pass
        observed = [f"account:{account}"] if account else []
        if arn:
            observed.append(arn)
        scopes_str = f"account:{account} ({arn})" if account and arn else (arn or account or "sts:ok")

        missing = []
        for req in expected:
            r = req.strip()
            if r.startswith("account:") and account and r != f"account:{account}":
                missing.append(r)
            elif r.startswith("arn:") and arn and not fnmatch.fnmatch(arn, r):
                missing.append(r)
        if missing:
            reason = "mismatch: " + ", ".join(missing)
            return AuditResult(
                name=secret_name, provider="aws", status="SCOPE_DRIFT",
                scopes=f"{scopes_str} [{reason}]",
                expected_scopes=expected, observed_scopes=observed, detail=reason,
            )
        return AuditResult(
            name=secret_name, provider="aws", status="OK",
            scopes=scopes_str, expected_scopes=expected, observed_scopes=observed,
        )

    err_code = f"HTTP {resp.status_code}"
    try:
        root = _ET.fromstring(resp.text)
        for elem in root.iter():
            if elem.tag.rsplit("}", 1)[-1] == "Code" and elem.text:
                err_code = elem.text.strip()
                break
    except Exception:
        pass
    status = "REVOKED" if resp.status_code in (401, 403) else "ERROR"
    return AuditResult(
        name=secret_name, provider="aws", status=status,
        scopes=err_code, expected_scopes=expected,
    )


def verify_cf_token(
    token: str,
    expected_scopes: Optional[list[str]] = None,
    secret_name: str = "",
    http_client=None,
) -> AuditResult:
    """Zero-cost non-destructive Cloudflare verification via ``/user/tokens/verify``."""
    import httpx

    expected = list(expected_scopes or [])
    if not token or not token.strip():
        return AuditResult(
            name=secret_name, provider="cf", status="REVOKED",
            scopes="empty value", expected_scopes=expected,
        )

    close_client = False
    if http_client is None:
        http_client = httpx.Client(timeout=10.0, verify=True)
        close_client = True

    try:
        resp = http_client.get(
            "https://api.cloudflare.com/client/v4/user/tokens/verify",
            headers={"Authorization": f"Bearer {token.strip()}"},
        )
    except Exception as exc:
        return AuditResult(
            name=secret_name, provider="cf", status="ERROR",
            scopes=f"network error: {type(exc).__name__}",
            expected_scopes=expected, detail=str(exc)[:120],
        )
    finally:
        if close_client:
            http_client.close()

    if resp.status_code in (401, 403):
        return AuditResult(
            name=secret_name, provider="cf", status="REVOKED",
            scopes=f"HTTP {resp.status_code} (invalid/revoked)",
            expected_scopes=expected,
        )

    try:
        data = resp.json()
    except Exception:
        return AuditResult(
            name=secret_name, provider="cf", status="ERROR",
            scopes=f"HTTP {resp.status_code} (non-JSON)", expected_scopes=expected,
        )

    if not data.get("success"):
        errs = data.get("errors") or []
        msg = str(errs[0].get("message")) if errs and isinstance(errs[0], dict) else "verify failed"
        return AuditResult(
            name=secret_name, provider="cf", status="REVOKED",
            scopes=msg[:80], expected_scopes=expected,
        )

    result = data.get("result") or {}
    tok_status = str(result.get("status") or "unknown").lower()
    expires = result.get("expires_on")
    if tok_status != "active":
        return AuditResult(
            name=secret_name, provider="cf", status="REVOKED",
            scopes=f"status:{tok_status}", expected_scopes=expected,
        )
    scopes_str = f"active (expires:{expires})" if expires else "active"
    return AuditResult(
        name=secret_name, provider="cf", status="OK",
        scopes=scopes_str, expected_scopes=expected, observed_scopes=["active"],
    )


def verify_secret_value(
    provider: str,
    value: str,
    expected_scopes: Optional[list[str]] = None,
    secret_name: str = "",
    secondary_value: Optional[str] = None,
    session_token: Optional[str] = None,
    http_client=None,
) -> AuditResult:
    """Dispatch live provider verification for an in-memory secret value."""
    norm = normalize_provider(provider)
    if norm == "hf":
        return verify_hf_token(value, expected_scopes=expected_scopes, secret_name=secret_name, http_client=http_client)
    if norm == "gh":
        return verify_gh_token(value, expected_scopes=expected_scopes, secret_name=secret_name, http_client=http_client)
    if norm == "aws":
        return verify_aws_credentials(
            value,
            secondary_value or "",
            session_token=session_token,
            expected_scopes=expected_scopes,
            secret_name=secret_name,
            http_client=http_client,
        )
    if norm == "cf":
        return verify_cf_token(value, expected_scopes=expected_scopes, secret_name=secret_name, http_client=http_client)
    # Non-provider / generic secret: non-empty check only.
    if not value or not value.strip():
        return AuditResult(
            name=secret_name, provider=norm or "generic", status="REVOKED",
            scopes="empty value", expected_scopes=list(expected_scopes or []),
        )
    return AuditResult(
        name=secret_name, provider=norm or "generic", status="OK",
        scopes="present (non-empty)", expected_scopes=list(expected_scopes or []),
    )


# ── Orchestration & table rendering ──────────────────────────────────────────

def audit_vault(
    provider: str = "all",
    name_filter: Optional[str] = None,
    secrets_url: Optional[str] = None,
    api_key: Optional[str] = None,
    vault_client=None,
    http_client=None,
) -> list[AuditResult]:
    """Run live liveness + scope checks across matching vault keys."""
    target_provider = normalize_provider(provider or "all")
    if target_provider not in ("all", "hf", "gh", "aws", "cf"):
        raise ValueError(f"Unsupported provider: {provider!r} (choose all|hf|gh|aws|cf)")

    close_vault = False
    if vault_client is None:
        vault_client = make_vault_client(secrets_url=secrets_url, api_key=api_key)
        close_vault = True

    try:
        items = fetch_vault_secrets_metadata(vault_client)
        all_names = {i["name"] for i in items}
        results: list[AuditResult] = []

        for item in items:
            name = item["name"]
            if name_filter:
                pat = name_filter.lower()
                if "*" in pat or "?" in pat:
                    if not fnmatch.fnmatch(name.lower(), pat):
                        continue
                elif pat not in name.lower():
                    continue

            prov = classify_secret_provider(item)
            if not prov:
                continue
            if target_provider != "all" and prov != target_provider:
                continue

            expected = extract_expected_scopes(item)
            try:
                val = fetch_vault_secret_value(vault_client, name)
            except Exception as exc:
                results.append(AuditResult(
                    name=name, provider=prov, status="ERROR",
                    scopes=f"vault fetch error: {type(exc).__name__}",
                    expected_scopes=expected,
                ))
                continue

            if val is None:
                results.append(AuditResult(
                    name=name, provider=prov, status="REVOKED",
                    scopes="missing from vault", expected_scopes=expected,
                ))
                continue

            if prov == "aws":
                sec_name, sess_name = find_aws_pair_names(name, all_names)
                if not sec_name:
                    results.append(AuditResult(
                        name=name, provider="aws", status="SKIPPED",
                        scopes="no paired SECRET_ACCESS_KEY", expected_scopes=expected,
                    ))
                    continue
                sec_val = fetch_vault_secret_value(vault_client, sec_name) or ""
                sess_val = fetch_vault_secret_value(vault_client, sess_name) if sess_name else None
                res = verify_aws_credentials(
                    val, sec_val, session_token=sess_val,
                    expected_scopes=expected, secret_name=name,
                    http_client=http_client,
                )
            else:
                res = verify_secret_value(
                    prov, val, expected_scopes=expected,
                    secret_name=name, http_client=http_client,
                )
            results.append(res)
        return results
    finally:
        if close_vault:
            vault_client.close()


def format_audit_table(results: list[AuditResult]) -> str:
    """Format audit results as a crisp ASCII table (never includes secret values)."""
    headers = ("NAME", "PROVIDER", "STATUS", "SCOPES")
    rows = [(r.name, r.provider, r.status, r.scopes) for r in results]
    widths = [
        max([len(headers[i])] + [len(row[i]) for row in rows])
        for i in range(4)
    ]
    fmt = f"{{:<{widths[0]}}} | {{:<{widths[1]}}} | {{:<{widths[2]}}} | {{}}"
    lines = [
        fmt.format(*headers),
        f"{'-' * widths[0]}-+-{'-' * widths[1]}-+-{'-' * widths[2]}-+-{'-' * max(widths[3], 6)}",
    ]
    for row in rows:
        lines.append(fmt.format(*row))

    ok_n = sum(1 for r in results if r.status == "OK")
    rev_n = sum(1 for r in results if r.status == "REVOKED")
    drift_n = sum(1 for r in results if r.status == "SCOPE_DRIFT")
    err_n = sum(1 for r in results if r.status == "ERROR")
    lines.append("")
    lines.append(
        f"Audit summary: {len(results)} checked "
        f"({ok_n} OK, {rev_n} REVOKED, {drift_n} SCOPE_DRIFT"
        + (f", {err_n} ERROR" if err_n else "")
        + ")"
    )
    return "\n".join(lines)


def cmd_audit(args) -> int:
    """CLI handler for ``adk vault audit``."""
    provider = getattr(args, "provider", "all") or "all"
    name_filter = getattr(args, "filter", None)
    secrets_url = getattr(args, "secrets_url", None)
    api_key = getattr(args, "api_key", None)
    as_json = bool(getattr(args, "json", False))

    try:
        results = audit_vault(
            provider=provider,
            name_filter=name_filter,
            secrets_url=secrets_url,
            api_key=api_key,
        )
    except Exception as exc:
        print(f"Vault audit failed: {exc}")
        return 1

    if as_json:
        print(json.dumps([r.to_dict() for r in results], indent=2))
    elif not results:
        print(f"No auditable secrets found for provider '{provider}'.")
    else:
        print(format_audit_table(results))

    unhealthy = [r for r in results if r.status in ("REVOKED", "SCOPE_DRIFT", "ERROR")]
    return 1 if unhealthy else 0
