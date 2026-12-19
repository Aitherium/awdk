"""Proton Pass CLI (``pass-cli``) secret mirror and break-glass pull client.

Provides a zero-leak wrapper around the official Proton Pass CLI (``pass-cli``)
for:
  1. Mirroring operational secrets from ``AitherSecrets`` into a dedicated
     automation vault (default: ``AitherSecrets-Mirror``) using stdin JSON
     templates (``pass-cli item create custom --from-template -``).
  2. Break-glass restoration of secrets from a Proton Pass vault back into the
     local encrypted ADK keyring (``~/.aither/secrets.enc``).

Security invariants (NON-NEGOTIABLE):
  - Secret values, Personal Access Tokens (PATs), and encryption keys are NEVER
    passed on CLI ``argv`` (no ``--pat <token>``, no ``item update --field k=v``).
  - Secret values are NEVER logged, printed to stdout/stderr, embedded in item
    notes, or returned in exception messages.
  - Updates rotate atomically by creating the new custom item via stdin JSON
    first, confirming the new item ID exists, and ONLY THEN trashing the
    superseded item ID(s).
  - Unchanged secrets are skipped via SHA-256 fingerprint comparison.
  - Audited AI agent operations always propagate ``PROTON_PASS_AGENT_REASON``
    (non-empty, <= 300 chars).
  - Strict separation of duties: automated mirroring refuses to target the
    human-only break-glass vault (default: ``Aither-Breakglass``) or mirror
    root escrow passphrases.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

logger = logging.getLogger(__name__)

DEFAULT_MIRROR_VAULT = "AitherSecrets-Mirror"
DEFAULT_BREAKGLASS_VAULT = "Aither-Breakglass"
DEFAULT_SESSION_DIR = Path.home() / ".aither" / "proton-pass-session"
DEFAULT_SESSION_TTL_SECONDS = 5400  # 90m proactive refresh before 2h PAT expiry
MAX_AGENT_REASON_LEN = 300
DEFAULT_SYNC_REASON = "AitherSecrets automated mirror sync"
DEFAULT_PULL_REASON = "AitherSecrets break-glass restore"

# Root break-glass material that MUST NEVER be mirrored into a PAT-accessible vault.
BREAKGLASS_ONLY_KEYS: frozenset[str] = frozenset({
    "ROOT_KEY_ESCROW_PASSPHRASE",
})

# Self-referential Proton Pass credentials that MUST NEVER be mirrored into Proton Pass itself.
SELF_REFERENTIAL_MIRROR_KEYS: frozenset[str] = frozenset({
    "PROTON_PASS_MIRROR_TOKEN",
    "PROTON_PASS_AGENT_TOKEN",
    "PROTON_PASS_PERSONAL_ACCESS_TOKEN",
    "PROTON_PASS_ENCRYPTION_KEY",
})

_SHA256_NOTE_RE = re.compile(r"\bsha256=([0-9a-fA-F]{64})\b")
_ITEM_ID_LINE_RE = re.compile(
    r"(?:item[\s_-]*id|^\s*-?\s*id)\s*[:=]\s*([A-Za-z0-9_=-]{4,})",
    re.IGNORECASE | re.MULTILINE,
)
_SESSION_ERR_MARKERS = (
    "no session",
    "requires an authenticated client",
    "not logged in",
    "session expired",
    "invalid or expired",
    "unauthorized",
    "status 401",
    "401 unauthorized",
)


class ProtonPassError(RuntimeError):
    """Base error for Proton Pass CLI integration."""


class ProtonPassNotInstalledError(ProtonPassError):
    """Raised when the ``pass-cli`` binary cannot be located."""


class ProtonPassAuthError(ProtonPassError):
    """Raised when authentication/session establishment fails."""


class ProtonPassPolicyError(ProtonPassError):
    """Raised when a separation-of-duties policy check is violated."""


class ProtonPassCommandError(ProtonPassError):
    """Raised when a ``pass-cli`` subprocess invocation fails."""


@dataclass
class ProtonPassSyncResult:
    """Non-secret audit record for a single mirrored secret."""

    vault_name: str
    item_title: str
    action: str  # "created" | "rotated" | "unchanged" | "dry_run"
    item_id: str = ""
    trashed_item_ids: list[str] = field(default_factory=list)
    sha256_prefix: str = ""
    message: str = ""


def compute_secret_sha256(secret_value: str) -> str:
    """Compute hex SHA-256 digest of a secret value in-memory."""
    return hashlib.sha256(secret_value.encode("utf-8")).hexdigest()


def normalize_agent_reason(reason: Optional[str], default: str = DEFAULT_SYNC_REASON) -> str:
    """Normalize ``PROTON_PASS_AGENT_REASON`` to a non-empty <= 300 char string."""
    raw = (reason or "").replace("\r", " ").replace("\n", " ").strip()
    raw = re.sub(r"\s+", " ", raw)
    if not raw:
        raw = default.strip() or DEFAULT_SYNC_REASON
    if len(raw) > MAX_AGENT_REASON_LEN:
        raw = raw[: MAX_AGENT_REASON_LEN - 3].rstrip() + "..."
    return raw


def _sanitize_text(text: str, secrets: Sequence[str] = ()) -> str:
    """Redact any secret substrings from CLI stderr/stdout before surfacing errors."""
    out = text or ""
    for secret in secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "[REDACTED]")
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    summary = lines[-1] if lines else ""
    if len(summary) > 200:
        summary = summary[:197] + "..."
    return summary


def validate_mirror_vault_separation(
    vault_name: str,
    *,
    breakglass_vault: Optional[str] = None,
    vault_key: Optional[str] = None,
) -> None:
    """Enforce separation of duties between automated mirror and break-glass vaults."""
    vn = (vault_name or "").strip()
    if not vn:
        raise ProtonPassPolicyError("Proton Pass target vault name must be non-empty")

    bg = (
        breakglass_vault
        or os.environ.get("PROTON_PASS_BREAKGLASS_VAULT")
        or DEFAULT_BREAKGLASS_VAULT
    ).strip()
    if bg and vn.lower() == bg.lower():
        raise ProtonPassPolicyError(
            f"Refused automated mirror write to break-glass vault '{vn}': "
            "human-only break-glass vaults must remain separate from PAT mirror vaults"
        )

    vk_upper = vault_key.strip().upper() if vault_key else ""
    if vk_upper in BREAKGLASS_ONLY_KEYS:
        raise ProtonPassPolicyError(
            f"Refused to mirror break-glass root key '{vault_key.strip()}' into "
            f"PAT-accessible vault '{vn}'; store it only in the human-only break-glass vault"
        )

    if vk_upper in SELF_REFERENTIAL_MIRROR_KEYS:
        raise ProtonPassPolicyError(
            f"Refused to mirror Proton Pass credential '{vault_key.strip()}' into "
            f"Proton Pass vault '{vn}'; never mirror the mirror/agent token into itself"
        )


def resolve_pass_cli_path(explicit: Optional[str] = None) -> str:
    """Locate the ``pass-cli`` executable without invoking a shell."""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p)
        raise ProtonPassNotInstalledError(
            f"Configured pass-cli binary not found or not executable: {explicit}"
        )

    env_bin = os.environ.get("PROTON_PASS_CLI_BIN", "").strip()
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p)
        raise ProtonPassNotInstalledError(
            f"PROTON_PASS_CLI_BIN not found or not executable: {env_bin}"
        )

    which_hit = shutil.which("pass-cli")
    if which_hit:
        return which_hit

    local_bin = Path.home() / ".local" / "bin" / "pass-cli"
    if local_bin.is_file() and os.access(str(local_bin), os.X_OK):
        return str(local_bin)

    raise ProtonPassNotInstalledError(
        "pass-cli binary not found in PATH or ~/.local/bin/pass-cli. "
        "Install Proton Pass CLI from https://developer.proton.me/pass-cli."
    )


def build_custom_item_template(
    item_title: str,
    secret_value: str,
    *,
    sha256_hex: str,
    metadata: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Build a ``pass-cli item create custom --from-template -`` JSON payload.

    Matches ``pass-cli`` 2.8.x ``CustomTemplate``:
      ``{"title": ..., "note": ..., "sections": [], "extra_fields": [...]}``
    The secret value is placed ONLY in the ``hidden`` ``value`` extra field;
    ``note`` and text fields carry non-secret metadata only.
    """
    meta = dict(metadata or {})
    vault_key = str(meta.get("vault_key") or item_title).strip()
    synced_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    extra_fields: list[dict[str, str]] = [
        {"kind": "hidden", "title": "value", "value": secret_value},
        {"kind": "text", "title": "sha256", "value": sha256_hex},
        {"kind": "text", "title": "vault_key", "value": vault_key},
        {"kind": "text", "title": "managed_by", "value": "AitherSecrets"},
        {"kind": "text", "title": "synced_at", "value": synced_at},
    ]

    reserved = {"value", "sha256", "vault_key", "managed_by", "synced_at"}
    for key in sorted(meta):
        key_str = str(key).strip()
        if not key_str or key_str.lower() in reserved:
            continue
        raw_val = meta[key]
        if raw_val is None:
            continue
        val_str = str(raw_val).strip()
        # Defense-in-depth: never let metadata accidentally mirror the secret value in clear text.
        if not val_str or (secret_value and secret_value in val_str):
            continue
        extra_fields.append({"kind": "text", "title": key_str, "value": val_str})

    note = f"Managed by AitherSecrets mirror | key={vault_key} | sha256={sha256_hex}"
    return {
        "title": item_title,
        "note": note,
        "sections": [],
        "extra_fields": extra_fields,
    }


def _extract_field_value(raw_field: Any) -> Optional[str]:
    """Extract string value from a Proton Pass JSON field entry."""
    if not isinstance(raw_field, dict):
        return None
    if isinstance(raw_field.get("value"), str):
        return raw_field["value"]
    content = raw_field.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        for variant in ("Hidden", "hidden", "Text", "text", "Totp", "totp", "Value", "value"):
            v = content.get(variant)
            if isinstance(v, str):
                return v
            if isinstance(v, dict):
                # Nested protobuf/serde wrappers like {"Hidden": {"content": "..."}}
                inner = v.get("content") or v.get("value")
                if isinstance(inner, str):
                    return inner
    return None


def _extract_field_name(raw_field: Any) -> str:
    if not isinstance(raw_field, dict):
        return ""
    for key in ("name", "title", "field_name", "label"):
        val = raw_field.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _unwrap_item_dict(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    if isinstance(payload.get("item"), dict):
        return payload["item"]
    return payload


def extract_item_id(item: Any) -> str:
    obj = _unwrap_item_dict(item)
    for key in ("item_id", "id", "ItemID"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def extract_item_title(item: Any) -> str:
    obj = _unwrap_item_dict(item)
    content = obj.get("content")
    if isinstance(content, dict):
        title = content.get("title")
        if isinstance(title, str) and title.strip():
            return title.strip()
    for key in ("title", "name"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def extract_item_note(item: Any) -> str:
    obj = _unwrap_item_dict(item)
    content = obj.get("content")
    if isinstance(content, dict):
        note = content.get("note")
        if isinstance(note, str):
            return note
    note = obj.get("note")
    return note if isinstance(note, str) else ""


def extract_item_fields(payload: Any) -> dict[str, str]:
    """Extract custom fields (case-preserved; lookup helpers normalize) from item JSON."""
    obj = _unwrap_item_dict(payload)
    fields: dict[str, str] = {}

    def _collect(field_list: Any) -> None:
        if not isinstance(field_list, list):
            return
        for entry in field_list:
            fname = _extract_field_name(entry)
            fval = _extract_field_value(entry)
            if fname and fval is not None:
                fields[fname] = fval

    content = obj.get("content")
    if isinstance(content, dict):
        _collect(content.get("extra_fields"))
        inner_content = content.get("content")
        if isinstance(inner_content, dict):
            custom = inner_content.get("Custom") or inner_content.get("custom")
            if isinstance(custom, dict):
                for sec in custom.get("sections") or []:
                    if isinstance(sec, dict):
                        _collect(sec.get("section_fields") or sec.get("fields"))
            login = inner_content.get("Login") or inner_content.get("login")
            if isinstance(login, dict) and isinstance(login.get("password"), str):
                fields.setdefault("password", login["password"])
        for sec in content.get("sections") or []:
            if isinstance(sec, dict):
                _collect(sec.get("section_fields") or sec.get("fields"))

    _collect(obj.get("extra_fields"))
    for sec in obj.get("sections") or []:
        if isinstance(sec, dict):
            _collect(sec.get("section_fields") or sec.get("fields"))

    return fields


def extract_item_sha256(payload: Any) -> Optional[str]:
    """Extract non-secret SHA-256 fingerprint from an item's fields or note."""
    fields = extract_item_fields(payload)
    for k, v in fields.items():
        if k.lower() == "sha256" and re.fullmatch(r"[0-9a-fA-F]{64}", v.strip()):
            return v.strip().lower()
    note = extract_item_note(payload)
    match = _SHA256_NOTE_RE.search(note)
    if match:
        return match.group(1).lower()
    return None


def extract_secret_value(payload: Any) -> Optional[str]:
    """Extract the secret value from a viewed Proton Pass item JSON payload."""
    fields = extract_item_fields(payload)
    lower_map = {k.lower(): v for k, v in fields.items()}
    for preferred in ("value", "secret", "secret_value", "token", "api_key", "password"):
        val = lower_map.get(preferred)
        if val is not None and val != "":
            return val
    return None


def _parse_created_item_id(stdout: str) -> str:
    """Extract item ID from ``pass-cli item create`` stdout (JSON or human format)."""
    text = (stdout or "").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except Exception:
        parsed = None
    if isinstance(parsed, dict):
        item_id = extract_item_id(parsed)
        if item_id:
            return item_id
    match = _ITEM_ID_LINE_RE.search(text)
    if match:
        return match.group(1).strip()
    return ""


def _parse_item_list_json(stdout: str) -> list[dict[str, Any]]:
    text = (stdout or "").strip()
    if not text:
        return []
    parsed = json.loads(text)
    if isinstance(parsed, list):
        return [x for x in parsed if isinstance(x, dict)]
    if isinstance(parsed, dict):
        items = parsed.get("items")
        if isinstance(items, list):
            return [x for x in items if isinstance(x, dict)]
    return []


class ProtonPassClient:
    """Isolated, auto-refreshing wrapper around ``pass-cli``."""

    def __init__(
        self,
        *,
        cli_path: Optional[str] = None,
        session_dir: Optional[str | Path] = None,
        key_provider: Optional[str] = None,
        encryption_key: Optional[str] = None,
        pat_token: Optional[str] = None,
        timeout: float = 30.0,
        session_ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
        runner: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
    ) -> None:
        self._explicit_cli_path = cli_path
        self._resolved_cli_path: Optional[str] = None
        env_session = os.environ.get("PROTON_PASS_SESSION_DIR", "").strip()
        self.session_dir = Path(session_dir or env_session or DEFAULT_SESSION_DIR).expanduser()

        self.pat_token = (
            pat_token
            if pat_token is not None
            else os.environ.get("PROTON_PASS_PERSONAL_ACCESS_TOKEN", "").strip()
        )
        self.encryption_key = (
            encryption_key
            if encryption_key is not None
            else os.environ.get("PROTON_PASS_ENCRYPTION_KEY", "")
        )
        env_provider = os.environ.get("PROTON_PASS_KEY_PROVIDER", "").strip()
        if key_provider:
            self.key_provider = key_provider.strip()
        elif env_provider:
            self.key_provider = env_provider
        elif self.encryption_key:
            self.key_provider = "env"
        else:
            self.key_provider = "fs"

        self.timeout = timeout
        self.session_ttl_seconds = session_ttl_seconds
        self._runner = runner
        self._last_verified_at: Optional[float] = None

    @property
    def cli_path(self) -> str:
        if self._resolved_cli_path is None:
            if self._explicit_cli_path and self._runner is not None:
                self._resolved_cli_path = self._explicit_cli_path
            else:
                self._resolved_cli_path = resolve_pass_cli_path(self._explicit_cli_path)
        return self._resolved_cli_path

    def _get_runner(self) -> Callable[..., subprocess.CompletedProcess[str]]:
        return self._runner if self._runner is not None else subprocess.run

    def _ensure_session_dir(self) -> None:
        self.session_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.session_dir, 0o700)
        except OSError as exc:
            logger.debug("Unable to chmod Proton Pass session dir %s: %s", self.session_dir, exc)

    def _base_secrets(self, extra: Sequence[str] = ()) -> tuple[str, ...]:
        vals: list[str] = []
        if self.pat_token:
            vals.append(self.pat_token)
        if self.encryption_key:
            vals.append(self.encryption_key)
        for s in extra:
            if s:
                vals.append(s)
        return tuple(vals)

    def _build_env(
        self,
        *,
        reason: Optional[str] = None,
        include_pat: bool = False,
    ) -> dict[str, str]:
        env = os.environ.copy()
        env["PROTON_PASS_SESSION_DIR"] = str(self.session_dir)
        env["PROTON_PASS_KEY_PROVIDER"] = self.key_provider
        env["PROTON_PASS_DISABLE_TELEMETRY"] = "1"
        env["PROTON_PASS_NO_UPDATE_CHECK"] = "1"

        if self.encryption_key:
            env["PROTON_PASS_ENCRYPTION_KEY"] = self.encryption_key

        if include_pat and self.pat_token:
            env["PROTON_PASS_PERSONAL_ACCESS_TOKEN"] = self.pat_token
        else:
            env.pop("PROTON_PASS_PERSONAL_ACCESS_TOKEN", None)

        if reason is not None:
            env["PROTON_PASS_AGENT_REASON"] = normalize_agent_reason(reason)

        return env

    def _exec(
        self,
        args: list[str],
        *,
        reason: Optional[str] = None,
        include_pat: bool = False,
        stdin_data: Optional[str] = None,
    ) -> subprocess.CompletedProcess[str]:
        self._ensure_session_dir()
        cmd = [self.cli_path, *args]
        runner = self._get_runner()
        try:
            return runner(
                cmd,
                input=stdin_data,
                text=True,
                capture_output=True,
                check=False,
                timeout=self.timeout,
                env=self._build_env(reason=reason, include_pat=include_pat),
            )
        except FileNotFoundError as exc:
            raise ProtonPassNotInstalledError(
                f"pass-cli executable not found at '{self.cli_path}'"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise ProtonPassCommandError(
                f"pass-cli timed out after {self.timeout:.0f}s ({' '.join(args[:3])})"
            ) from exc

    def check_session(self) -> bool:
        """Check whether the isolated ``pass-cli`` session is currently valid."""
        proc = self._exec(["info", "--output", "json"])
        if proc.returncode == 0:
            self._last_verified_at = time.monotonic()
            return True
        return False

    def login(self) -> None:
        """Authenticate non-interactively via ``PROTON_PASS_PERSONAL_ACCESS_TOKEN`` env."""
        if not self.pat_token:
            raise ProtonPassAuthError(
                "Proton Pass session is inactive and PROTON_PASS_PERSONAL_ACCESS_TOKEN is unset"
            )
        # NEVER pass --pat on argv; pass-cli login reads PROTON_PASS_PERSONAL_ACCESS_TOKEN from env.
        proc = self._exec(["login"], include_pat=True)
        if proc.returncode != 0:
            detail = _sanitize_text(
                proc.stderr or proc.stdout or "", self._base_secrets()
            )
            raise ProtonPassAuthError(
                f"pass-cli login failed (exit {proc.returncode})"
                + (f": {detail}" if detail else "")
            )
        self._last_verified_at = time.monotonic()

    def ensure_session(self, *, force_check: bool = False) -> None:
        """Ensure an active session exists, auto-relogging if expired (2h PAT TTL)."""
        now = time.monotonic()
        stale = (
            force_check
            or self._last_verified_at is None
            or (now - self._last_verified_at) >= self.session_ttl_seconds
        )
        if stale and not self.check_session():
            self.login()

    def _is_session_error(self, proc: subprocess.CompletedProcess[str]) -> bool:
        combined = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
        return any(marker in combined for marker in _SESSION_ERR_MARKERS)

    def _run_with_relogin(
        self,
        args: list[str],
        *,
        reason: Optional[str] = None,
        stdin_data: Optional[str] = None,
        secrets_to_redact: Sequence[str] = (),
    ) -> subprocess.CompletedProcess[str]:
        self.ensure_session()
        proc = self._exec(args, reason=reason, stdin_data=stdin_data)
        if proc.returncode != 0 and self._is_session_error(proc) and self.pat_token:
            self.login()
            proc = self._exec(args, reason=reason, stdin_data=stdin_data)
        if proc.returncode != 0:
            detail = _sanitize_text(
                proc.stderr or proc.stdout or "",
                self._base_secrets(secrets_to_redact),
            )
            raise ProtonPassCommandError(
                f"pass-cli {' '.join(args[:3])} failed (exit {proc.returncode})"
                + (f": {detail}" if detail else "")
            )
        return proc

    def list_items(self, vault_name: str, *, state: str = "active") -> list[dict[str, Any]]:
        """List items in ``vault_name`` as JSON (never passes ``--show-secrets``)."""
        proc = self._run_with_relogin(
            [
                "item",
                "list",
                "--vault-name",
                vault_name,
                "--filter-state",
                state,
                "--output",
                "json",
            ]
        )
        try:
            return _parse_item_list_json(proc.stdout)
        except json.JSONDecodeError as exc:
            raise ProtonPassCommandError("pass-cli item list returned invalid JSON") from exc

    def view_item(
        self,
        vault_name: str,
        item_id: str,
        *,
        reason: str = DEFAULT_PULL_REASON,
    ) -> dict[str, Any]:
        """View a single item by ID with ``PROTON_PASS_AGENT_REASON`` set."""
        proc = self._run_with_relogin(
            [
                "item",
                "view",
                "--vault-name",
                vault_name,
                "--item-id",
                item_id,
                "--output",
                "json",
            ],
            reason=normalize_agent_reason(reason, DEFAULT_PULL_REASON),
        )
        try:
            parsed = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise ProtonPassCommandError("pass-cli item view returned invalid JSON") from exc
        return parsed if isinstance(parsed, dict) else {}

    def create_custom_item(
        self,
        vault_name: str,
        template: dict[str, Any],
        *,
        reason: str = DEFAULT_SYNC_REASON,
        secrets_to_redact: Sequence[str] = (),
    ) -> str:
        """Create a custom item by piping template JSON over stdin (NEVER argv)."""
        payload = json.dumps(template)
        proc = self._run_with_relogin(
            [
                "item",
                "create",
                "custom",
                "--vault-name",
                vault_name,
                "--from-template",
                "-",
            ],
            reason=normalize_agent_reason(reason, DEFAULT_SYNC_REASON),
            stdin_data=payload,
            secrets_to_redact=secrets_to_redact,
        )
        return _parse_created_item_id(proc.stdout)

    def trash_item(
        self,
        vault_name: str,
        item_id: str,
        *,
        reason: str = DEFAULT_SYNC_REASON,
    ) -> None:
        """Move a superseded item to trash by ID."""
        self._run_with_relogin(
            [
                "item",
                "trash",
                "--vault-name",
                vault_name,
                "--item-id",
                item_id,
            ],
            reason=normalize_agent_reason(reason, DEFAULT_SYNC_REASON),
        )


def sync_secret_to_proton_pass(
    vault_name: str,
    item_title: str,
    secret_value: str,
    *,
    metadata: Optional[dict[str, Any]] = None,
    reason: str = DEFAULT_SYNC_REASON,
    client: Optional[ProtonPassClient] = None,
    breakglass_vault: Optional[str] = None,
    dry_run: bool = False,
) -> ProtonPassSyncResult:
    """Mirror one secret into Proton Pass using stdin JSON + atomic create-then-trash.

    - Skips writes cleanly when an active item with ``item_title`` already carries
      the matching SHA-256 fingerprint.
    - When rotating an existing item, creates the updated custom item via stdin
      ``--from-template -`` FIRST, confirms the new item ID exists, and ONLY THEN
      trashes superseded item ID(s).
    """
    title = (item_title or "").strip()
    if not title:
        raise ValueError("item_title must be non-empty")
    if not secret_value or not str(secret_value).strip():
        raise ValueError("refused to mirror empty secret value")

    vault_key = str((metadata or {}).get("vault_key") or title).strip()
    validate_mirror_vault_separation(
        vault_name,
        breakglass_vault=breakglass_vault,
        vault_key=vault_key,
    )

    sha256_hex = compute_secret_sha256(secret_value)
    norm_reason = normalize_agent_reason(reason, DEFAULT_SYNC_REASON)

    if dry_run:
        return ProtonPassSyncResult(
            vault_name=vault_name,
            item_title=title,
            action="dry_run",
            sha256_prefix=sha256_hex[:12],
            message=f"would mirror to Proton Pass vault '{vault_name}' (dry-run)",
        )

    pp = client if client is not None else ProtonPassClient()
    active_items = pp.list_items(vault_name, state="active")

    matching: list[tuple[str, dict[str, Any]]] = []
    for raw in active_items:
        if extract_item_title(raw) == title:
            iid = extract_item_id(raw)
            if iid:
                matching.append((iid, raw))

    # Inspect existing items for matching SHA-256 fingerprint (no-op skip).
    unchanged_id: Optional[str] = None
    for iid, summary in matching:
        existing_sha = extract_item_sha256(summary)
        if existing_sha is None:
            viewed = pp.view_item(vault_name, iid, reason=norm_reason)
            existing_sha = extract_item_sha256(viewed)
            if existing_sha is None:
                existing_val = extract_secret_value(viewed)
                if existing_val is not None:
                    existing_sha = compute_secret_sha256(existing_val)
        if existing_sha == sha256_hex:
            unchanged_id = iid
            break

    if unchanged_id is not None:
        trashed_dups: list[str] = []
        for iid, _ in matching:
            if iid != unchanged_id:
                pp.trash_item(
                    vault_name,
                    iid,
                    reason=normalize_agent_reason(
                        f"{norm_reason} (clean duplicate superseded item)",
                        DEFAULT_SYNC_REASON,
                    ),
                )
                trashed_dups.append(iid)
        return ProtonPassSyncResult(
            vault_name=vault_name,
            item_title=title,
            action="unchanged",
            item_id=unchanged_id,
            trashed_item_ids=trashed_dups,
            sha256_prefix=sha256_hex[:12],
            message=f"unchanged in Proton Pass (sha256:{sha256_hex[:12]})",
        )

    # Create new custom item via stdin JSON BEFORE trashing any superseded item.
    old_ids = [iid for iid, _ in matching]
    old_id_set = set(old_ids)
    template = build_custom_item_template(
        title,
        secret_value,
        sha256_hex=sha256_hex,
        metadata=metadata,
    )
    new_id = pp.create_custom_item(
        vault_name,
        template,
        reason=norm_reason,
        secrets_to_redact=(secret_value,),
    )

    if not new_id or new_id in old_id_set:
        # Confirm created item via re-listing before touching old items.
        refreshed = pp.list_items(vault_name, state="active")
        candidates = [
            extract_item_id(raw)
            for raw in refreshed
            if extract_item_title(raw) == title and extract_item_id(raw) not in old_id_set
        ]
        candidates = [cid for cid in candidates if cid]
        if candidates:
            new_id = candidates[-1]

    if not new_id or new_id in old_id_set:
        raise ProtonPassCommandError(
            f"Created item '{title}' could not be confirmed in vault '{vault_name}'; "
            "superseded items were NOT trashed"
        )

    trashed_ids: list[str] = []
    for old_id in old_ids:
        pp.trash_item(
            vault_name,
            old_id,
            reason=normalize_agent_reason(
                f"{norm_reason} (trash superseded item after rotation)",
                DEFAULT_SYNC_REASON,
            ),
        )
        trashed_ids.append(old_id)

    action = "rotated" if trashed_ids else "created"
    return ProtonPassSyncResult(
        vault_name=vault_name,
        item_title=title,
        action=action,
        item_id=new_id,
        trashed_item_ids=trashed_ids,
        sha256_prefix=sha256_hex[:12],
        message=f"{action} in Proton Pass via stdin template (sha256:{sha256_hex[:12]})",
    )


def _item_sort_key(item: dict[str, Any]) -> tuple[int, str]:
    obj = _unwrap_item_dict(item)
    for key in ("modify_time", "create_time"):
        val = obj.get(key)
        if isinstance(val, int):
            return (val, extract_item_id(obj))
    return (0, extract_item_id(obj))


def pull_secrets_from_proton_pass(
    vault_name: str,
    *,
    keys: Optional[Sequence[str]] = None,
    reason: str = DEFAULT_PULL_REASON,
    client: Optional[ProtonPassClient] = None,
    dry_run: bool = False,
) -> dict[str, str]:
    """Break-glass restore secrets from a Proton Pass vault into local encrypted keyring.

    Returns a dict mapping restored secret names to their values (callers MUST
    never log or print the values).
    """
    vn = (vault_name or "").strip()
    if not vn:
        raise ValueError("vault_name must be non-empty")

    requested: Optional[set[str]] = None
    if keys:
        requested = {str(k).strip() for k in keys if str(k).strip()}

    norm_reason = normalize_agent_reason(reason, DEFAULT_PULL_REASON)
    pp = client if client is not None else ProtonPassClient()
    active_items = pp.list_items(vn, state="active")

    # Sort ascending by modify_time so newest item wins if duplicates exist.
    ordered_items = sorted(active_items, key=_item_sort_key)

    restored: dict[str, str] = {}
    for summary in ordered_items:
        iid = extract_item_id(summary)
        title = extract_item_title(summary)
        if not iid:
            continue
        if requested is not None and title and title not in requested:
            # Also allow matching by metadata vault_key if already visible in summary.
            summary_fields = extract_item_fields(summary)
            summary_vk = summary_fields.get("vault_key") or summary_fields.get("VAULT_KEY")
            if summary_vk not in requested:
                continue

        viewed = pp.view_item(vn, iid, reason=norm_reason)
        fields = extract_item_fields(viewed)
        canonical_key = (
            fields.get("vault_key")
            or fields.get("VAULT_KEY")
            or extract_item_title(viewed)
            or title
        ).strip()
        if not canonical_key:
            continue
        if requested is not None and canonical_key not in requested and title not in requested:
            continue

        secret_val = extract_secret_value(viewed)
        if secret_val is None or not str(secret_val).strip():
            continue

        target_key = canonical_key
        if requested is not None and canonical_key not in requested and title in requested:
            target_key = title
        restored[target_key] = secret_val

    if restored and not dry_run:
        from adk.builtin_tools import _load_secrets, _save_secrets

        local = _load_secrets()
        local.update(restored)
        _save_secrets(local)

    return restored
