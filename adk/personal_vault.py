"""Personal E2EE Credential, Login, Username & TOTP Vault (`adk vault pass`).

Hybrid two-plane architecture:
  1. **Encrypted Trust Plane** (`~/.aither/personal_vault.enc`, mode 0600 +
     optional encrypted blob sync via `adk.vault_lockbox` / `UserLockbox`):
     Every login, username, email, password, TOTP URI, alias, card, and private
     note is sealed client-side with AES-256-GCM (`APV1 | key_id(8) | nonce(12)
     | ct+tag`, header authenticated as AAD). Plaintext never leaves this device
     and never touches `awsettings`.
  2. **Non-Secret Index Plane** (`~/.aither/vault.json` → `awsettings --domain vault`):
     Publishes ONLY non-secret metadata (`title`, `domain`, `category`,
     `vault_name`, `has_totp`, `source`, `updated_at`) so every enrolled device
     knows what exists without ever exposing usernames, passwords, or TOTP seeds.

Importers:
  * Proton Pass exports: unencrypted JSON, ZIP (`data.json`), or PGP-encrypted
    `.pgp`/`.asc` (passphrase piped to gpg via stdin, never argv).
  * Chromium/Firefox password CSV exports (`name,url,username,password,note`).
  * Manual CRUD + RFC 6238 TOTP code generation + clipboard copy by default.
"""
from __future__ import annotations

import argparse
import base64
import csv
import getpass
import hashlib
import hmac
import io
import json
import logging
import os
import secrets as _secrets
import shutil
import stat
import struct
import subprocess
import sys
import time
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlsplit

logger = logging.getLogger("adk.personal_vault")

MAGIC = b"APV1"
BACKUP_MAGIC = b"APB1"
_KEY_LEN = 32
_PBKDF2_ITERS = 600_000
_KR_SERVICE = "aither-personal-vault"
_KR_KEY_ACCOUNT = "data-key-b64"
_LOCKBOX_BLOB_SLOT = "AITHER_PERSONAL_VAULT_BLOB"
_LOCKBOX_KEY_SLOT = "AITHER_PERSONAL_VAULT_KEY"

VALID_CATEGORIES = frozenset({"login", "note", "alias", "card", "identity"})


class PersonalVaultError(Exception):
    """Raised when the personal vault cannot unlock, decrypt, or parse."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _aither_home() -> Path:
    override = (os.environ.get("AITHER_HOME") or "").strip()
    return Path(override).expanduser() if override else Path.home() / ".aither"


def vault_blob_path() -> Path:
    override = (os.environ.get("AITHER_PERSONAL_VAULT_FILE") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return _aither_home() / "personal_vault.enc"


def vault_key_path() -> Path:
    override = (os.environ.get("AITHER_PERSONAL_VAULT_KEY_FILE") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return _aither_home() / "personal_vault.key"


def vault_manifest_path() -> Path:
    override = (os.environ.get("AWSETTINGS_VAULT_FILE") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return _aither_home() / "vault.json"


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        try:
            os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        except OSError as exc:
            logger.debug("chmod 0600 skipped on %s: %s", tmp, exc)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError as exc:
            logger.debug("cleanup temp file %s failed: %s", tmp, exc)
        raise


def shred_file(path: Path) -> bool:
    """Overwrite a plaintext export file with random bytes and unlink it."""
    p = Path(path)
    if not p.is_file():
        return False
    try:
        size = p.stat().st_size
        if size > 0:
            with open(p, "r+b") as fh:
                fh.seek(0)
                fh.write(_secrets.token_bytes(min(size, 4 * 1024 * 1024)))
                fh.flush()
                os.fsync(fh.fileno())
        p.unlink()
        return True
    except OSError:
        try:
            p.unlink()
            return True
        except OSError:
            return False


# ── crypto (AES-256-GCM with header AAD) ─────────────────────────────────────


def key_id(key: bytes) -> bytes:
    return hashlib.sha256(key).digest()[:8]


def _aesgcm(key: bytes) -> Any:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise PersonalVaultError(
            "cryptography package is required for personal vault encryption "
            "(pip install cryptography)"
        ) from exc
    return AESGCM(key)


def seal_bytes(key: bytes, plaintext: bytes) -> bytes:
    if len(key) != _KEY_LEN:
        raise PersonalVaultError("vault key must be 32 bytes")
    nonce = _secrets.token_bytes(12)
    header = MAGIC + key_id(key) + nonce
    return header + _aesgcm(key).encrypt(nonce, plaintext, header)


def open_bytes(key: bytes, blob: bytes) -> bytes:
    if len(key) != _KEY_LEN:
        raise PersonalVaultError("vault key must be 32 bytes")
    if len(blob) < 4 + 8 + 12 + 16 or blob[:4] != MAGIC:
        raise PersonalVaultError("not a valid APV1 personal vault blob")
    if blob[4:12] != key_id(key):
        raise PersonalVaultError("vault blob was sealed with a different key")
    header, body = blob[:24], blob[24:]
    try:
        return _aesgcm(key).decrypt(blob[12:24], body, header)
    except Exception as exc:
        raise PersonalVaultError(
            "vault blob failed authentication (wrong key or tampered)"
        ) from exc


def seal_with_passphrase(passphrase: str, plaintext: bytes) -> bytes:
    """Wrap plaintext into a portable passphrase-encrypted backup (APB1)."""
    if not passphrase:
        raise PersonalVaultError("passphrase cannot be empty")
    salt = _secrets.token_bytes(16)
    nonce = _secrets.token_bytes(12)
    key = hashlib.pbkdf2_hmac(
        "sha256", passphrase.encode("utf-8"), salt, _PBKDF2_ITERS, dklen=_KEY_LEN
    )
    header = BACKUP_MAGIC + salt + nonce
    return header + _aesgcm(key).encrypt(nonce, plaintext, header)


def open_with_passphrase(passphrase: str, blob: bytes) -> bytes:
    if len(blob) < 4 + 16 + 12 + 16 or blob[:4] != BACKUP_MAGIC:
        raise PersonalVaultError("not a valid APB1 encrypted vault backup")
    salt, nonce = blob[4:20], blob[20:32]
    header, body = blob[:32], blob[32:]
    key = hashlib.pbkdf2_hmac(
        "sha256", passphrase.encode("utf-8"), salt, _PBKDF2_ITERS, dklen=_KEY_LEN
    )
    try:
        return _aesgcm(key).decrypt(nonce, body, header)
    except Exception as exc:
        raise PersonalVaultError(
            "could not decrypt backup (wrong passphrase or corrupted)"
        ) from exc


def load_or_create_key(*, key_file: Optional[Path] = None, use_keyring: bool = True) -> bytes:
    """Load the 32-byte personal vault key from file or OS keychain; create if absent."""
    kf = key_file or vault_key_path()
    if kf.is_file():
        raw = kf.read_bytes()
        if len(raw) == _KEY_LEN:
            return raw
        try:
            decoded = base64.b64decode(raw.strip())
            if len(decoded) == _KEY_LEN:
                return decoded
        except Exception as exc:
            logger.debug("base64 decode of key file failed: %s", exc)
        raise PersonalVaultError(f"corrupt vault key file: {kf}")

    if use_keyring and key_file is None and not os.environ.get("AITHER_PERSONAL_VAULT_KEY_FILE"):
        try:
            import keyring

            stored = keyring.get_password(_KR_SERVICE, _KR_KEY_ACCOUNT)
            if stored:
                decoded = base64.b64decode(stored.strip())
                if len(decoded) == _KEY_LEN:
                    return decoded
        except Exception as exc:
            logger.debug("OS keyring read unavailable: %s", exc)

    new_key = _secrets.token_bytes(_KEY_LEN)
    _write_private(kf, new_key)
    if use_keyring and key_file is None and not os.environ.get("AITHER_PERSONAL_VAULT_KEY_FILE"):
        try:
            import keyring

            encoded = base64.b64encode(new_key).decode("ascii")
            keyring.set_password(_KR_SERVICE, _KR_KEY_ACCOUNT, encoded)
        except Exception as exc:
            logger.debug("OS keyring write unavailable: %s", exc)
    return new_key


# ── RFC 6238 TOTP generator ──────────────────────────────────────────────────


def generate_totp(totp_uri: str, *, now: Optional[float] = None) -> tuple[str, int]:
    """Generate a live RFC 6238 TOTP code + seconds remaining from an otpauth:// URI."""
    raw = (totp_uri or "").strip()
    if not raw:
        raise PersonalVaultError("entry has no TOTP URI configured")

    secret_b32 = ""
    digits = 6
    period = 30
    algo_name = "SHA1"

    if raw.lower().startswith("otpauth://"):
        parsed = urlsplit(raw)
        params = parse_qs(parsed.query)
        secret_b32 = (params.get("secret") or [""])[0].strip()
        if params.get("digits"):
            digits = max(6, min(8, int(params["digits"][0])))
        if params.get("period"):
            period = max(1, int(params["period"][0]))
        if params.get("algorithm"):
            algo_name = params["algorithm"][0].strip().upper()
    else:
        # Allow a bare Base32 secret string as well.
        secret_b32 = raw

    cleaned = "".join(secret_b32.upper().split()).replace("-", "")
    if not cleaned:
        raise PersonalVaultError("TOTP URI is missing a secret parameter")
    pad = (-len(cleaned)) % 8
    try:
        secret_bytes = base64.b32decode(cleaned + ("=" * pad), casefold=True)
    except Exception as exc:
        raise PersonalVaultError("invalid Base32 TOTP secret") from exc

    digestmod = {
        "SHA1": hashlib.sha1,
        "SHA256": hashlib.sha256,
        "SHA512": hashlib.sha512,
    }.get(algo_name)
    if digestmod is None:
        raise PersonalVaultError(f"unsupported TOTP algorithm: {algo_name}")

    ts = int(time.time() if now is None else now)
    counter = ts // period
    remaining = period - (ts % period)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(secret_bytes, msg, digestmod).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    code = str(code_int % (10 ** digits)).zfill(digits)
    return code, remaining


# ── domain normalization + entry model ───────────────────────────────────────


def normalize_domain(url_or_domain: str) -> str:
    raw = (url_or_domain or "").strip().lower()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    host = (urlsplit(raw).hostname or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def make_entry_id(category: str, domain: str, username: str, title: str) -> str:
    key = f"{category.lower()}|{domain.lower()}|{username.lower()}|{title.lower()}"
    return "pv_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


@dataclass
class VaultEntry:
    entry_id: str
    category: str = "login"
    title: str = ""
    domain: str = ""
    urls: list[str] = field(default_factory=list)
    username: str = ""
    email: str = ""
    password: str = ""
    totp_uri: str = ""
    note: str = ""
    vault_name: str = "Personal"
    tags: list[str] = field(default_factory=list)
    source: str = "manual"
    created_at: str = ""
    updated_at: str = ""
    deleted_at: str = ""

    def __post_init__(self) -> None:
        if self.category not in VALID_CATEGORIES:
            self.category = "login"
        if not self.domain and self.urls:
            self.domain = normalize_domain(self.urls[0])
        elif self.domain:
            self.domain = normalize_domain(self.domain)
        now = _utc_now()
        if not self.created_at:
            self.created_at = now
        if not self.updated_at:
            self.updated_at = now
        if not self.entry_id:
            self.entry_id = make_entry_id(
                self.category,
                self.domain,
                self.username or self.email,
                self.title,
            )

    @property
    def is_deleted(self) -> bool:
        return bool(self.deleted_at)

    def to_index_entry(self) -> dict[str, Any]:
        """Strictly NON-SECRET metadata safe for awsettings --domain vault."""
        return {
            "title": self.title[:160],
            "domain": self.domain[:160],
            "category": self.category,
            "vault_name": self.vault_name[:80],
            "has_totp": bool(self.totp_uri),
            "source": self.source[:40],
            "updated_at": self.updated_at,
        }

    def to_safe_dict(self) -> dict[str, Any]:
        """Unlocked local display view (includes username/urls, NEVER raw password/totp)."""
        return {
            "entry_id": self.entry_id,
            "category": self.category,
            "title": self.title,
            "domain": self.domain,
            "urls": list(self.urls),
            "username": self.username or self.email,
            "email": self.email,
            "has_password": bool(self.password),
            "has_totp": bool(self.totp_uri),
            "vault_name": self.vault_name,
            "tags": list(self.tags),
            "source": self.source,
            "updated_at": self.updated_at,
        }

    def to_full_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "VaultEntry":
        return cls(
            entry_id=str(raw.get("entry_id") or ""),
            category=str(raw.get("category") or "login"),
            title=str(raw.get("title") or ""),
            domain=str(raw.get("domain") or ""),
            urls=[str(u) for u in (raw.get("urls") or []) if u],
            username=str(raw.get("username") or ""),
            email=str(raw.get("email") or ""),
            password=str(raw.get("password") or ""),
            totp_uri=str(raw.get("totp_uri") or ""),
            note=str(raw.get("note") or ""),
            vault_name=str(raw.get("vault_name") or "Personal"),
            tags=[str(t) for t in (raw.get("tags") or []) if t],
            source=str(raw.get("source") or "manual"),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
            deleted_at=str(raw.get("deleted_at") or ""),
        )


# ── importers: Proton Pass (JSON / ZIP / PGP) + Browser CSV ──────────────────


def _decrypt_pgp_bytes(raw: bytes, passphrase: str) -> bytes:
    gpg = shutil.which("gpg") or shutil.which("gpg2")
    if not gpg:
        raise PersonalVaultError(
            "gpg is required to decrypt a PGP-encrypted Proton Pass export "
            "(install GnuPG or export as unencrypted JSON and pass --shred-source)"
        )
    done = subprocess.run(
        [
            gpg, "--batch", "--yes", "--pinentry-mode", "loopback",
            "--passphrase-fd", "0", "--decrypt",
        ],
        input=(passphrase + "\n").encode("utf-8") + raw,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if done.returncode != 0 or not done.stdout:
        raise PersonalVaultError("gpg decryption failed (check export passphrase)")
    return done.stdout


def _extract_proton_json_bytes(raw: bytes, passphrase: Optional[str] = None) -> dict[str, Any]:
    """Unwrap Proton Pass export bytes: raw JSON, ZIP containing data.json, or PGP."""
    payload = raw
    # PGP armored or binary OpenPGP packet
    if payload.lstrip().startswith(b"-----BEGIN PGP") or (
        payload and not payload.lstrip().startswith((b"{", b"PK\x03\x04"))
    ):
        if not passphrase:
            raise PersonalVaultError(
                "export appears PGP-encrypted; supply --passphrase-file "
                "or enter passphrase when prompted"
            )
        payload = _decrypt_pgp_bytes(payload, passphrase)

    if payload.startswith(b"PK\x03\x04"):
        with zipfile.ZipFile(io.BytesIO(payload)) as zf:
            json_names = [n for n in zf.namelist() if n.lower().endswith(".json")]
            if not json_names:
                raise PersonalVaultError("Proton Pass ZIP archive contains no .json file")
            # Prefer data.json if present.
            chosen = next((n for n in json_names if n.lower().endswith("data.json")), json_names[0])
            payload = zf.read(chosen)

    try:
        data = json.loads(payload.decode("utf-8"))
    except Exception as exc:
        raise PersonalVaultError("invalid Proton Pass JSON export") from exc

    if not isinstance(data, dict):
        raise PersonalVaultError("Proton Pass export root must be a JSON object")
    if data.get("encrypted") is True:
        raise PersonalVaultError(
            "this Proton Pass JSON is marked encrypted — supply the PGP export (.pgp) "
            "with a passphrase or export unencrypted JSON with --shred-source"
        )
    return data


def parse_proton_pass_export(raw: bytes, *, passphrase: Optional[str] = None) -> list[VaultEntry]:
    """Parse Proton Pass JSON/ZIP/PGP export into canonical VaultEntry records."""
    data = _extract_proton_json_bytes(raw, passphrase=passphrase)
    vaults = data.get("vaults") or {}
    if not isinstance(vaults, dict):
        raise PersonalVaultError("Proton Pass export missing 'vaults' map")

    entries: list[VaultEntry] = []
    for vid, vdata in vaults.items():
        if not isinstance(vdata, dict):
            continue
        vname = str(vdata.get("name") or vid)
        for item in vdata.get("items") or []:
            if not isinstance(item, dict):
                continue
            if item.get("state") == 2:  # Proton Pass trashed item
                continue
            idata = item.get("data") if isinstance(item.get("data"), dict) else {}
            meta = idata.get("metadata") if isinstance(idata.get("metadata"), dict) else {}
            content = idata.get("content") if isinstance(idata.get("content"), dict) else {}
            raw_type = str(idata.get("type") or "login").lower()
            category = {
                "login": "login",
                "note": "note",
                "alias": "alias",
                "creditcard": "card",
                "identity": "identity",
            }.get(raw_type, "login")

            title = str(meta.get("name") or "").strip()
            note = str(meta.get("note") or "").strip()
            urls = [
                str(u).strip()
                for u in (content.get("urls") or [])
                if isinstance(u, str) and u.strip()
            ]
            username = str(content.get("username") or content.get("itemUsername") or "").strip()
            email = str(content.get("itemEmail") or item.get("aliasEmail") or "").strip()
            if not username and email:
                username = email
            password = str(content.get("password") or "")
            totp_uri = str(content.get("totpUri") or "").strip()
            domain = normalize_domain(urls[0]) if urls else ""

            if not (title or username or email or urls or note):
                continue
            if not title:
                title = domain or username or email or "Untitled"

            entries.append(
                VaultEntry(
                    entry_id=make_entry_id(category, domain, username or email, title),
                    category=category,
                    title=title,
                    domain=domain,
                    urls=urls,
                    username=username,
                    email=email,
                    password=password,
                    totp_uri=totp_uri,
                    note=note,
                    vault_name=vname,
                    tags=["proton-pass"],
                    source="proton-pass",
                )
            )
    return entries


def parse_browser_csv(text: str, *, source: str = "browser") -> list[VaultEntry]:
    """Parse Chrome / Edge / Brave / Vivaldi / Firefox password CSV exports."""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    entries: list[VaultEntry] = []
    for row in reader:
        if not isinstance(row, dict):
            continue
        norm = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        url = norm.get("url") or norm.get("origin") or norm.get("hostname") or ""
        username = norm.get("username") or norm.get("user") or norm.get("email") or ""
        password = norm.get("password") or ""
        title = norm.get("name") or norm.get("title") or normalize_domain(url) or username
        note = norm.get("note") or norm.get("notes") or ""
        if not (url or username or password):
            continue
        domain = normalize_domain(url)
        entries.append(
            VaultEntry(
                entry_id=make_entry_id("login", domain, username, title),
                category="login",
                title=title or "Untitled",
                domain=domain,
                urls=[url] if url else [],
                username=username,
                email=username if "@" in username else "",
                password=password,
                note=note,
                vault_name="Browser",
                tags=[source],
                source=source,
            )
        )
    return entries


# ── PersonalVault store ──────────────────────────────────────────────────────


class PersonalVault:
    """Encrypted local+hybrid store for personal logins, usernames, passwords, and TOTP."""

    def __init__(
        self,
        *,
        blob_path: Optional[Path] = None,
        key_path: Optional[Path] = None,
        manifest_path: Optional[Path] = None,
        use_keyring: bool = True,
    ) -> None:
        self.blob_path = blob_path or vault_blob_path()
        self.key_path = key_path or vault_key_path()
        self.manifest_path = manifest_path or vault_manifest_path()
        self._use_keyring = use_keyring
        self._key: Optional[bytes] = None
        self._entries: dict[str, VaultEntry] = {}
        self._loaded = False

    def _get_key(self) -> bytes:
        if self._key is None:
            explicit = (
                self.key_path
                if self.key_path != vault_key_path() or self.key_path.exists()
                else None
            )
            self._key = load_or_create_key(key_file=explicit, use_keyring=self._use_keyring)
        return self._key

    def load(self) -> dict[str, VaultEntry]:
        if not self.blob_path.is_file():
            self._entries = {}
            self._loaded = True
            return self._entries
        key = self._get_key()
        raw = open_bytes(key, self.blob_path.read_bytes())
        data = json.loads(raw.decode("utf-8"))
        entries_raw = data.get("entries") if isinstance(data, dict) else {}
        self._entries = {}
        if isinstance(entries_raw, dict):
            for eid, rec in entries_raw.items():
                if isinstance(rec, dict):
                    rec = {**rec, "entry_id": rec.get("entry_id") or eid}
                    entry = VaultEntry.from_dict(rec)
                    self._entries[entry.entry_id] = entry
        self._loaded = True
        return self._entries

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.load()

    def save(self) -> Path:
        self._ensure_loaded()
        key = self._get_key()
        payload = {
            "version": 1,
            "updated_at": _utc_now(),
            "entries": {eid: e.to_full_dict() for eid, e in sorted(self._entries.items())},
        }
        plaintext = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        _write_private(self.blob_path, seal_bytes(key, plaintext))
        self.sync_awsettings_index()
        return self.blob_path

    def sync_awsettings_index(self) -> Path:
        """Write ONLY non-secret domain metadata into ~/.aither/vault.json for awsettings."""
        self._ensure_loaded()
        existing: dict[str, Any] = {}
        if self.manifest_path.is_file():
            try:
                raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    existing = raw
            except (OSError, ValueError):
                existing = {}

        active = [e for e in self._entries.values() if not e.is_deleted]
        sources = sorted(
            set(existing.get("sources") or [])
            | {e.source for e in active if e.source}
        )
        surfaces = sorted(
            set(existing.get("autofill_surfaces") or [])
            | {"cli", "awconnect", "android", "veil"}
        )
        # Keep index compact so awsettings preferences PUT stays well under 32 KB.
        index = {
            e.entry_id: e.to_index_entry()
            for e in sorted(active, key=lambda x: (x.domain, x.title))
        }
        updated = {
            "version": 1,
            "provider": existing.get("provider") or "hybrid-lockbox",
            "lockbox_scope": existing.get("lockbox_scope") or "user",
            "cipher": "aes-256-gcm",
            "signer": existing.get("signer") or key_id(self._get_key()).hex(),
            "sources": sources,
            "autofill_surfaces": surfaces,
            "item_index": index,
        }
        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.manifest_path.with_name(self.manifest_path.name + ".tmp")
        tmp.write_text(json.dumps(updated, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, self.manifest_path)
        return self.manifest_path

    def upsert(self, entry: VaultEntry) -> VaultEntry:
        self._ensure_loaded()
        prior = self._entries.get(entry.entry_id)
        if prior and not prior.is_deleted:
            entry.created_at = prior.created_at
            entry.tags = sorted(set(prior.tags) | set(entry.tags))
            entry.urls = list(dict.fromkeys([*prior.urls, *entry.urls]))
            if not entry.password:
                entry.password = prior.password
            if not entry.totp_uri:
                entry.totp_uri = prior.totp_uri
        entry.updated_at = _utc_now()
        entry.deleted_at = ""
        self._entries[entry.entry_id] = entry
        return entry

    def delete(self, entry_id: str) -> bool:
        self._ensure_loaded()
        entry = self._entries.get(entry_id)
        if not entry or entry.is_deleted:
            return False
        now = _utc_now()
        entry.deleted_at = now
        entry.updated_at = now
        entry.password = ""
        entry.totp_uri = ""
        return True

    def list_active(self, *, category: str = "") -> list[VaultEntry]:
        self._ensure_loaded()
        cat = (category or "").strip().lower()
        out = [e for e in self._entries.values() if not e.is_deleted]
        if cat:
            out = [e for e in out if e.category == cat]
        return sorted(out, key=lambda e: (e.domain, e.title.lower(), e.username.lower()))

    def search(self, query: str = "", *, domain: str = "", category: str = "") -> list[VaultEntry]:
        items = self.list_active(category=category)
        dom = normalize_domain(domain) if domain else ""
        q = (query or "").strip().lower()
        hits: list[VaultEntry] = []
        for e in items:
            if dom:
                url_domains = [normalize_domain(u) for u in e.urls]
                if not (
                    dom == e.domain
                    or e.domain.endswith("." + dom)
                    or dom.endswith("." + e.domain if e.domain else "\x00")
                    or any(dom in ud or ud in dom for ud in url_domains if ud)
                ):
                    continue
            if q:
                blob = " ".join([
                    e.entry_id, e.title, e.domain, e.username, e.email,
                    e.vault_name, " ".join(e.tags), " ".join(e.urls),
                ]).lower()
                if q not in blob:
                    continue
            hits.append(e)
        return hits

    def get(self, query_or_id: str) -> Optional[VaultEntry]:
        self._ensure_loaded()
        if query_or_id in self._entries and not self._entries[query_or_id].is_deleted:
            return self._entries[query_or_id]
        hits = self.search(query_or_id)
        if len(hits) == 1:
            return hits[0]
        dom_hits = self.search(domain=query_or_id)
        if dom_hits:
            return dom_hits[0]
        return hits[0] if hits else None

    def merge_entries(self, incoming: list[VaultEntry]) -> dict[str, int]:
        """Union-merge incoming entries by (entry_id, updated_at) without clobbering."""
        self._ensure_loaded()
        added = 0
        updated = 0
        for inc in incoming:
            cur = self._entries.get(inc.entry_id)
            if cur is None:
                self._entries[inc.entry_id] = inc
                added += 1
            elif inc.updated_at >= cur.updated_at:
                # Preserve existing password/totp if incoming omits them unless deleted.
                if not inc.is_deleted:
                    if not inc.password and cur.password:
                        inc.password = cur.password
                    if not inc.totp_uri and cur.totp_uri:
                        inc.totp_uri = cur.totp_uri
                    inc.tags = sorted(set(cur.tags) | set(inc.tags))
                    inc.urls = list(dict.fromkeys([*cur.urls, *inc.urls]))
                self._entries[inc.entry_id] = inc
                updated += 1
        return {"added": added, "updated": updated, "total": len(self.list_active())}

    def import_proton_file(
        self,
        path: Path,
        *,
        passphrase: Optional[str] = None,
        dry_run: bool = False,
        shred_source: bool = False,
    ) -> dict[str, Any]:
        raw = Path(path).read_bytes()
        entries = parse_proton_pass_export(raw, passphrase=passphrase)
        if dry_run:
            return {"imported": len(entries), "dry_run": True, "shredded": False}
        counts = self.merge_entries(entries)
        self.save()
        shredded = shred_file(Path(path)) if shred_source else False
        return {"imported": len(entries), **counts, "dry_run": False, "shredded": shredded}

    def import_csv_file(
        self,
        path: Path,
        *,
        source: str = "browser",
        dry_run: bool = False,
        shred_source: bool = False,
    ) -> dict[str, Any]:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        entries = parse_browser_csv(text, source=source)
        if dry_run:
            return {"imported": len(entries), "dry_run": True, "shredded": False}
        counts = self.merge_entries(entries)
        self.save()
        shredded = shred_file(Path(path)) if shred_source else False
        return {"imported": len(entries), **counts, "dry_run": False, "shredded": shredded}

    def export_encrypted_backup(self, dest: Path, passphrase: str) -> Path:
        self._ensure_loaded()
        payload = {
            "version": 1,
            "exported_at": _utc_now(),
            "entries": {eid: e.to_full_dict() for eid, e in sorted(self._entries.items())},
        }
        blob = seal_with_passphrase(passphrase, json.dumps(payload, sort_keys=True).encode("utf-8"))
        _write_private(dest, blob)
        return dest

    def import_encrypted_backup(self, src: Path, passphrase: str) -> dict[str, int]:
        raw = open_with_passphrase(passphrase, Path(src).read_bytes())
        data = json.loads(raw.decode("utf-8"))
        entries = [
            VaultEntry.from_dict({**rec, "entry_id": rec.get("entry_id") or eid})
            for eid, rec in (data.get("entries") or {}).items()
            if isinstance(rec, dict)
        ]
        counts = self.merge_entries(entries)
        self.save()
        return counts

    def push_encrypted_to_lockbox(
        self,
        *,
        set_fn: Optional[Callable[[str, str, str], bool]] = None,
    ) -> dict[str, Any]:
        """Push the AES-256-GCM ciphertext blob (base64) to UserLockbox / vault_lockbox."""
        self._ensure_loaded()
        self.save()
        if set_fn is None:
            from adk import vault_lockbox

            set_fn = vault_lockbox.set_secret
        blob_b64 = base64.b64encode(self.blob_path.read_bytes()).decode("ascii")
        key_b64 = base64.b64encode(self._get_key()).decode("ascii")
        ok_key = set_fn(_LOCKBOX_KEY_SLOT, key_b64, "private_key")
        ok_blob = set_fn(_LOCKBOX_BLOB_SLOT, blob_b64, "generic")
        return {
            "ok": bool(ok_key and ok_blob),
            "bytes": len(blob_b64),
            "entries": len(self.list_active()),
            "key_id": key_id(self._get_key()).hex(),
        }

    def pull_encrypted_from_lockbox(
        self,
        *,
        get_fn: Optional[Callable[[str], Optional[str]]] = None,
    ) -> dict[str, Any]:
        """Pull + decrypt + union-merge the E2EE blob from UserLockbox / vault_lockbox."""
        self._ensure_loaded()
        if get_fn is None:
            from adk import vault_lockbox

            get_fn = vault_lockbox.get_secret
        remote_key_b64 = get_fn(_LOCKBOX_KEY_SLOT)
        remote_blob_b64 = get_fn(_LOCKBOX_BLOB_SLOT)
        if not remote_blob_b64:
            return {
                "ok": True,
                "added": 0,
                "updated": 0,
                "total": len(self.list_active()),
                "remote_empty": True,
            }
        key = base64.b64decode(remote_key_b64.strip()) if remote_key_b64 else self._get_key()
        if remote_key_b64 and not self.key_path.exists():
            _write_private(self.key_path, key)
            self._key = key
        raw = open_bytes(key, base64.b64decode(remote_blob_b64.strip()))
        data = json.loads(raw.decode("utf-8"))
        incoming = [
            VaultEntry.from_dict({**rec, "entry_id": rec.get("entry_id") or eid})
            for eid, rec in (data.get("entries") or {}).items()
            if isinstance(rec, dict)
        ]
        counts = self.merge_entries(incoming)
        self.save()
        return {"ok": True, **counts, "remote_empty": False}

    def status(self) -> dict[str, Any]:
        self._ensure_loaded()
        active = self.list_active()
        by_cat: dict[str, int] = {}
        by_src: dict[str, int] = {}
        totp_count = 0
        for e in active:
            by_cat[e.category] = by_cat.get(e.category, 0) + 1
            by_src[e.source] = by_src.get(e.source, 0) + 1
            if e.totp_uri:
                totp_count += 1
        return {
            "blob_path": str(self.blob_path),
            "blob_present": self.blob_path.is_file(),
            "manifest_path": str(self.manifest_path),
            "manifest_present": self.manifest_path.is_file(),
            "entries": len(active),
            "with_totp": totp_count,
            "by_category": by_cat,
            "by_source": by_src,
            "cipher": "aes-256-gcm",
        }


# ── CLI wiring (`adk vault pass ...`) ────────────────────────────────────────


def add_pass_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="pass_command")

    p_st = sub.add_parser(
        "status", help="Show personal E2EE vault counts, cipher, and index status"
    )
    p_st.add_argument("--json", action="store_true")

    p_add = sub.add_parser("add", help="Add or update a personal login/note/alias entry")
    p_add.add_argument("title")
    p_add.add_argument("--category", default="login", choices=sorted(VALID_CATEGORIES))
    p_add.add_argument("--url", action="append", default=[])
    p_add.add_argument("--username", default="")
    p_add.add_argument("--email", default="")
    p_add.add_argument("--password-stdin", action="store_true", help="Read password from stdin")
    p_add.add_argument("--generate", action="store_true", help="Generate a strong random password")
    p_add.add_argument("--length", type=int, default=24)
    p_add.add_argument("--totp", default="", help="otpauth://totp/... URI or Base32 secret")
    p_add.add_argument("--vault", default="Personal")
    p_add.add_argument("--tag", action="append", default=[])
    p_add.add_argument("--note", default="")

    p_ip = sub.add_parser("import-proton", help="Import Proton Pass JSON, ZIP, or PGP export")
    p_ip.add_argument("file")
    p_ip.add_argument("--passphrase-file", default="")
    p_ip.add_argument("--dry-run", action="store_true")
    p_ip.add_argument("--shred-source", action="store_true",
                      help="Overwrite and delete the export file after verified import")

    p_ic = sub.add_parser("import-csv", help="Import Chrome/Edge/Brave/Firefox password CSV")
    p_ic.add_argument("file")
    p_ic.add_argument(
        "--source", default="browser", choices=["browser", "chrome", "edge", "brave", "firefox"]
    )
    p_ic.add_argument("--dry-run", action="store_true")
    p_ic.add_argument("--shred-source", action="store_true",
                      help="Overwrite and delete the plaintext CSV after verified import")

    p_find = sub.add_parser("find", help="Search personal vault entries (never prints passwords)")
    p_find.add_argument("query", nargs="?", default="")
    p_find.add_argument("--domain", default="")
    p_find.add_argument("--category", default="")
    p_find.add_argument("--json", action="store_true")

    p_get = sub.add_parser("get", help="Fetch an entry (copies password to clipboard by default)")
    p_get.add_argument("query")
    p_get.add_argument(
        "--field", default="password", choices=["password", "username", "totp", "all"]
    )
    p_get.add_argument("--show", action="store_true", help="Print the secret value to stdout")

    p_totp = sub.add_parser("totp", help="Generate live 6-digit TOTP code for an entry")
    p_totp.add_argument("query")
    p_totp.add_argument("--show", action="store_true", help="Print the TOTP code to stdout")

    p_del = sub.add_parser("delete", help="Delete an entry by ID (propagates tombstone on sync)")
    p_del.add_argument("entry_id")

    p_sync = sub.add_parser(
        "sync", help="Sync encrypted vault via Lockbox and update awsettings index"
    )
    p_sync.add_argument("--push", action="store_true")
    p_sync.add_argument("--pull", action="store_true")


def _copy_clipboard(value: str) -> bool:
    try:
        from adk.vault_lockbox import _to_clipboard

        return bool(_to_clipboard(value))
    except Exception:
        return False


def dispatch_pass(args: argparse.Namespace) -> int:
    sub = getattr(args, "pass_command", None) or "status"
    vault = PersonalVault()

    try:
        if sub == "status":
            st = vault.status()
            if getattr(args, "json", False):
                print(json.dumps(st, indent=2))
                return 0
            store_state = "present" if st["blob_present"] else "absent"
            idx_state = "present" if st["manifest_present"] else "absent"
            print(f"Cipher   : {st['cipher']}")
            print(f"Store    : {st['blob_path']} ({store_state})")
            print(f"Index    : {st['manifest_path']} ({idx_state})")
            print(f"Entries  : {st['entries']} ({st['with_totp']} with TOTP)")
            if st["by_source"]:
                print(f"Sources  : {st['by_source']}")
            return 0

        if sub == "add":
            password = ""
            if getattr(args, "generate", False):
                length = max(12, min(128, int(getattr(args, "length", 24) or 24)))
                password = _secrets.token_urlsafe(length)[:length]
            elif getattr(args, "password_stdin", False):
                password = sys.stdin.read().strip()
            elif args.category == "login" and sys.stdin.isatty():
                password = getpass.getpass("Password (blank to skip): ")
            entry = VaultEntry(
                entry_id="",
                category=args.category,
                title=args.title,
                urls=list(args.url or []),
                username=args.username or args.email,
                email=args.email or (args.username if "@" in (args.username or "") else ""),
                password=password,
                totp_uri=args.totp,
                note=args.note,
                vault_name=args.vault,
                tags=list(args.tag or []),
                source="manual",
            )
            saved = vault.upsert(entry)
            vault.save()
            dom_label = saved.domain or "no-domain"
            if getattr(args, "generate", False) and password:
                copied = _copy_clipboard(password)
                pw_state = "copied" if copied else "stored"
                print(
                    f"saved {saved.entry_id}: {saved.title} ({dom_label}) "
                    f"[generated password {pw_state}]"
                )
            else:
                print(f"saved {saved.entry_id}: {saved.title} ({dom_label})")
            return 0

        if sub == "import-proton":
            src = Path(args.file).expanduser()
            if not src.is_file():
                print(f"DEAD: file not found: {src}")
                return 2
            passphrase = None
            pf = (getattr(args, "passphrase_file", "") or "").strip()
            if pf:
                passphrase = Path(pf).expanduser().read_text(encoding="utf-8").strip()
            res = vault.import_proton_file(
                src,
                passphrase=passphrase,
                dry_run=bool(args.dry_run),
                shred_source=bool(args.shred_source),
            )
            print(
                f"imported {res['imported']} Proton Pass item(s) "
                f"(total={res.get('total', res['imported'])}, shredded={res['shredded']})"
            )
            return 0

        if sub == "import-csv":
            src = Path(args.file).expanduser()
            if not src.is_file():
                print(f"DEAD: file not found: {src}")
                return 2
            res = vault.import_csv_file(
                src,
                source=args.source,
                dry_run=bool(args.dry_run),
                shred_source=bool(args.shred_source),
            )
            print(
                f"imported {res['imported']} {args.source} login(s) "
                f"(total={res.get('total', res['imported'])}, shredded={res['shredded']})"
            )
            return 0

        if sub == "find":
            hits = vault.search(
                getattr(args, "query", ""),
                domain=getattr(args, "domain", ""),
                category=getattr(args, "category", ""),
            )
            if getattr(args, "json", False):
                print(json.dumps([e.to_safe_dict() for e in hits], indent=2))
                return 0
            for e in hits:
                totp_badge = " [TOTP]" if e.totp_uri else ""
                who = e.username or e.email
                print(f"  {e.entry_id}  {e.title}  <{who}>  {e.domain}{totp_badge}")
            print(f"{len(hits)} entry(ies)")
            return 0

        if sub == "get":
            entry = vault.get(args.query)
            if not entry:
                print(f"No personal vault entry matching {args.query!r}")
                return 1
            fld = getattr(args, "field", "password")
            show = bool(getattr(args, "show", False))
            if fld == "username":
                val = entry.username or entry.email
            elif fld == "totp":
                code, rem = generate_totp(entry.totp_uri)
                copied = _copy_clipboard(code)
                disp = code if show else "••••••"
                clip = "copied" if copied else "no clipboard"
                print(f"{entry.title} TOTP: {disp} ({rem}s remaining, {clip})")
                return 0
            elif fld == "all":
                print(f"id       : {entry.entry_id}")
                print(f"title    : {entry.title}")
                print(f"domain   : {entry.domain}")
                print(f"username : {entry.username or entry.email}")
                if entry.password:
                    copied = _copy_clipboard(entry.password)
                    disp_pw = entry.password if show else "••••••••"
                    clip = "copied" if copied else "stored"
                    print(f"password : {disp_pw} ({clip})")
                if entry.totp_uri:
                    code, rem = generate_totp(entry.totp_uri)
                    print(f"totp     : {code if show else '••••••'} ({rem}s)")
                return 0
            else:
                val = entry.password
            if not val:
                print(f"Entry {entry.entry_id} has no {fld}")
                return 1
            copied = _copy_clipboard(val)
            if show:
                print(val)
            else:
                status = "copied to clipboard" if copied else "stored (pass --show to print)"
                print(f"{entry.title} ({fld}): {status}")
            return 0

        if sub == "totp":
            entry = vault.get(args.query)
            if not entry:
                print(f"No personal vault entry matching {args.query!r}")
                return 1
            code, rem = generate_totp(entry.totp_uri)
            copied = _copy_clipboard(code)
            if getattr(args, "show", False):
                print(f"{code}  ({rem}s)")
            else:
                clip = "copied to clipboard" if copied else "generated (pass --show)"
                print(f"{entry.title} TOTP: {clip} ({rem}s remaining)")
            return 0

        if sub == "delete":
            if not vault.delete(args.entry_id):
                print(f"No active entry {args.entry_id!r}")
                return 1
            vault.save()
            print(f"deleted {args.entry_id}")
            return 0

        if sub == "sync":
            do_push = bool(getattr(args, "push", False))
            do_pull = bool(getattr(args, "pull", False))
            if not do_push and not do_pull:
                do_pull = True
                do_push = True
            if do_pull:
                res = vault.pull_encrypted_from_lockbox()
                print(f"pull: added={res['added']} updated={res['updated']} total={res['total']}")
            if do_push:
                res = vault.push_encrypted_to_lockbox()
                print(
                    f"push: ok={res['ok']} entries={res['entries']} "
                    f"bytes={res['bytes']} key_id={res['key_id']}"
                )
            return 0
    except PersonalVaultError as exc:
        print(f"REFUSED: {exc}")
        return 1
    return 1
