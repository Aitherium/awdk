"""Signed remote Pack Registry client, verifier, and generator for awdk.

Eliminates the local-repo-checkout requirement for ``adk pack install <org>/<pack>``
and ``adk pack search`` by resolving packs from a signed ``registry.json`` index
(default ``https://developer.aitherium.com/api/packs/registry.json``, overridable via
``AITHER_PACK_REGISTRY_URL``).

Every layer fails closed:
1. The ``registry.json`` document must carry a valid ``awseal`` Ed25519 envelope
   signed by a trusted publisher key (default: Aitherium's ``awseal`` public key,
   overridable via ``AITHER_PACK_REGISTRY_PUBLIC_KEY``).
2. Each downloaded ``.tar.gz`` archive must match its signed ``sha256`` digest AND
   verify its Ed25519 archive ``signature`` against the trusted key.
3. Each extracted pack directory must contain a valid ``awseal.json`` whose Ed25519
   signature, trusted public key, per-file SHA-256 map, and ``tree_digest`` all hold.
4. Any toolpack (containing ``.toolpack.yaml``) must pass ``adk.pack_author.validate``.

Zero AitherOS monorepo imports: works cleanly from ``/tmp`` with no git checkout.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

__all__ = [
    "AITHERIUM_AWSEAL_PUBLIC_KEY",
    "DEFAULT_REGISTRY_URL",
    "REGISTRY_PUBLIC_KEY_ENV",
    "REGISTRY_URL_ENV",
    "RegistryError",
    "build_pack_bundle",
    "build_registry",
    "canonical_json",
    "fetch_registry",
    "get_registry_public_key",
    "get_registry_url",
    "install_remote_pack",
    "is_remote_slug",
    "parse_slug",
    "publish_pack_to_registry",
    "search_registry",
    "verify_extracted_pack",
    "verify_pack_archive",
    "verify_registry_document",
]

#: Default public signed Pack Registry index URL.
DEFAULT_REGISTRY_URL = "https://developer.aitherium.com/api/packs/registry.json"

#: Environment override for the signed registry index URL (https://, http://, or file://).
REGISTRY_URL_ENV = "AITHER_PACK_REGISTRY_URL"

#: Environment override for the pinned Ed25519 public key (64-char hex).
REGISTRY_PUBLIC_KEY_ENV = "AITHER_PACK_REGISTRY_PUBLIC_KEY"

#: Pinned Aitherium ``awseal`` Ed25519 public key (safe to ship — verifies only).
AITHERIUM_AWSEAL_PUBLIC_KEY = (
    "0805de8b51c7dc0af15c695d04076b775b4e6abe8e41e2ade4da667c0be7571c"
)

#: First-party orgs accepted without ``--allow-community``.
FIRST_PARTY_ORGS = frozenset({"aitherium"})

#: Default excludes matching ``awseal.digest.DEFAULT_EXCLUDES`` + build/seal artifacts.
_BUILD_EXCLUDES = frozenset({
    "__pycache__",
    ".git",
    ".ruff_cache",
    ".pytest_cache",
    ".DS_Store",
    ".mypy_cache",
    ".venv",
    "node_modules",
    "dist",
    "build",
    "awseal.json",
})
_AWSEAL_VERIFY_EXCLUDES = frozenset({
    "__pycache__",
    ".git",
    ".ruff_cache",
    ".pytest_cache",
    ".DS_Store",
    ".mypy_cache",
    "awseal.json",
})

_ORG_SEG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_PACK_SEG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
_VERSION_SEG = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")

#: Safety limits for downloaded archives and extracted members.
_MAX_REGISTRY_BYTES = 10 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
_MAX_ARCHIVE_FILES = 2000
_MAX_EXTRACTED_BYTES = 100 * 1024 * 1024

Fetcher = Callable[[str], bytes]


class RegistryError(ValueError):
    """Fail-closed error raised on any signed registry fetch or verification failure."""

    def __init__(self, message: str, *, code: str = "registry_error") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def canonical_json(payload: Mapping[str, Any]) -> bytes:
    """Canonical JSON encoding matching ``awseal.seal.canonical``."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def get_registry_url(explicit: str | None = None) -> str:
    """Resolve the signed registry index URL."""
    raw = (explicit or os.environ.get(REGISTRY_URL_ENV) or "").strip()
    return raw or DEFAULT_REGISTRY_URL


def get_registry_public_key(explicit: str | None = None) -> str:
    """Resolve the trusted Ed25519 public key hex (never empty; fails closed)."""
    raw = (
        explicit
        or os.environ.get(REGISTRY_PUBLIC_KEY_ENV)
        or os.environ.get("AITHER_PACK_PUBLIC_KEY")
        or AITHERIUM_AWSEAL_PUBLIC_KEY
    ).strip().lower()
    _load_ed25519_public_key(raw)
    return raw


def is_remote_slug(ref: str) -> bool:
    """True when *ref* looks like ``<org>/<pack>`` or ``<org>/<pack>@<version>``.

    Excludes local paths (``./x``, ``../x``, ``/x``, ``~/x``, ``a/b/c``),
    tarballs (``*.tar.gz``), and scheme-prefixed refs (``https://``, ``awpack:``).
    """
    s = (ref or "").strip()
    if not s or "/" not in s:
        return False
    if s.startswith((".", "/", "~")) or ":" in s or "\\" in s:
        return False
    if s.endswith((".tar.gz", ".tgz", ".zip")):
        return False
    if s.count("/") != 1:
        return False
    try:
        parse_slug(s)
    except RegistryError:
        return False
    return True


def parse_slug(ref: str) -> tuple[str, str, str]:
    """Parse ``<org>/<pack>[@<version>]`` into ``(org, pack_id, version)``."""
    s = (ref or "").strip()
    if s.count("/") != 1:
        raise RegistryError(f"invalid pack slug {ref!r}: expected <org>/<pack>", code="invalid_slug")
    org_raw, rest = s.split("/", 1)
    pack_raw, _, ver_raw = rest.partition("@")
    org = org_raw.strip().lower()
    pack_id = pack_raw.strip().lower()
    version = ver_raw.strip()
    if not _ORG_SEG.match(org):
        raise RegistryError(f"invalid org segment {org_raw!r} in {ref!r}", code="invalid_slug")
    if not _PACK_SEG.match(pack_id) or ".." in pack_id:
        raise RegistryError(f"invalid pack id {pack_raw!r} in {ref!r}", code="invalid_slug")
    if version and not _VERSION_SEG.match(version):
        raise RegistryError(f"invalid version {ver_raw!r} in {ref!r}", code="invalid_slug")
    return org, pack_id, version


# ── Ed25519 / awseal cryptographic primitives ───────────────────────────────────


def _load_ed25519_public_key(pub_hex: str):
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise RegistryError(
            "cryptography package is required to verify Ed25519 pack signatures",
            code="missing_crypto",
        ) from exc
    if not isinstance(pub_hex, str) or not pub_hex.strip():
        raise RegistryError("trusted public key must be non-empty hex", code="invalid_key")
    try:
        raw = bytes.fromhex(pub_hex.strip())
    except ValueError as exc:
        raise RegistryError(f"trusted public key is not valid hex: {exc}", code="invalid_key") from exc
    if len(raw) != 32:
        raise RegistryError(
            f"Ed25519 public key must be 32 bytes (64 hex chars), got {len(raw)}",
            code="invalid_key",
        )
    try:
        return Ed25519PublicKey.from_public_bytes(raw)
    except Exception as exc:  # noqa: BLE001
        raise RegistryError(f"invalid Ed25519 public key: {exc}", code="invalid_key") from exc


def _verify_ed25519_signature(message: bytes, signature_hex: str, public_key_hex: str) -> None:
    """Verify an Ed25519 signature; raises RegistryError on any failure."""
    if not isinstance(signature_hex, str) or not signature_hex.strip():
        raise RegistryError("missing Ed25519 signature", code="missing_signature")
    pub = _load_ed25519_public_key(public_key_hex)
    try:
        sig = bytes.fromhex(signature_hex.strip())
    except ValueError as exc:
        raise RegistryError(f"malformed signature hex: {exc}", code="invalid_signature") from exc
    if len(sig) != 64:
        raise RegistryError(
            f"Ed25519 signature must be 64 bytes (128 hex chars), got {len(sig)}",
            code="invalid_signature",
        )
    try:
        pub.verify(sig, message)
    except Exception as exc:  # noqa: BLE001
        raise RegistryError(f"Ed25519 signature verification failed: {exc}", code="invalid_signature") from exc


def _load_private_key(key_path: str | Path | None = None):
    """Load an Ed25519 private key from ``awseal`` PEM or raw 32-byte hex seed."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as exc:
        raise RegistryError(
            "cryptography package is required to sign pack registries",
            code="missing_crypto",
        ) from exc

    resolved: Path
    if key_path is not None:
        resolved = Path(key_path).expanduser()
    else:
        env_key = os.environ.get("AWSEAL_KEY_PATH", "").strip()
        resolved = Path(env_key).expanduser() if env_key else Path.home() / ".aither" / "awseal" / "signing.key"

    if not resolved.is_file():
        raise RegistryError(
            f"no awseal signing key at {resolved}; run `awseal keygen` or pass --key",
            code="missing_key",
        )
    raw = resolved.read_bytes()
    if b"BEGIN PRIVATE KEY" in raw or b"BEGIN " in raw:
        try:
            key = serialization.load_pem_private_key(raw, password=None)
        except Exception as exc:  # noqa: BLE001
            raise RegistryError(f"cannot load PEM signing key {resolved}: {exc}", code="invalid_key") from exc
        if not isinstance(key, Ed25519PrivateKey):
            raise RegistryError(f"{resolved} is not an Ed25519 private key", code="invalid_key")
        return key
    text = raw.decode("utf-8", errors="strict").strip()
    try:
        seed = bytes.fromhex(text)
        return Ed25519PrivateKey.from_private_bytes(seed)
    except Exception as exc:  # noqa: BLE001
        raise RegistryError(f"cannot load hex Ed25519 signing key {resolved}: {exc}", code="invalid_key") from exc


def _public_key_hex_from_private(private_key) -> str:
    from cryptography.hazmat.primitives import serialization

    return private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()


def _tree_digest(file_hashes: Mapping[str, str]) -> str:
    """Compute awseal-compatible tree digest over ``{posix_path: sha256}``."""
    canonical = json.dumps(dict(file_hashes), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _file_map_for_dir(root: Path, excludes: frozenset[str] = _AWSEAL_VERIFY_EXCLUDES) -> dict[str, str]:
    """Build deterministic ``{posix_rel_path: sha256}`` matching ``awseal.digest.file_map``."""
    files: dict[str, str] = {}
    paths: list[Path] = []
    for p in root.rglob("*"):
        if p.is_symlink():
            raise RegistryError(
                f"pack contains symlink {p.relative_to(root).as_posix()!r}; refusing",
                code="unsafe_pack",
            )
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if any(part in excludes for part in rel.parts):
            continue
        if rel.name.endswith(".pyc"):
            continue
        paths.append(p)
    paths.sort(key=lambda item: item.relative_to(root).as_posix())
    for p in paths:
        rel_posix = p.relative_to(root).as_posix()
        files[rel_posix] = hashlib.sha256(p.read_bytes()).hexdigest()
    return files


# ── Verification (strictly fail-closed) ─────────────────────────────────────────


def _registry_payload(doc: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": doc.get("schema_version"),
        "registry": doc.get("registry"),
        "generated_at": doc.get("generated_at"),
        "base_url": doc.get("base_url"),
        "packs": doc.get("packs"),
    }


def verify_registry_document(
    doc: Mapping[str, Any],
    *,
    public_key_hex: str | None = None,
) -> dict[str, Any]:
    """Verify the ``awseal`` Ed25519 envelope on ``registry.json``. Fails closed."""
    if not isinstance(doc, Mapping):
        raise RegistryError("registry document must be a JSON object", code="invalid_registry")
    if doc.get("schema_version") != 1:
        raise RegistryError(
            f"unsupported registry schema_version {doc.get('schema_version')!r}",
            code="unsupported_schema",
        )
    if not isinstance(doc.get("packs"), list):
        raise RegistryError("registry document missing 'packs' list", code="invalid_registry")

    seal = doc.get("awseal")
    if not isinstance(seal, Mapping):
        raise RegistryError("registry document is missing 'awseal' signature envelope", code="missing_signature")
    if seal.get("version") != 1:
        raise RegistryError(
            f"unsupported registry awseal version {seal.get('version')!r}",
            code="unsupported_seal",
        )

    trusted_key = get_registry_public_key(public_key_hex)
    declared_key = str(seal.get("public_key") or "").strip().lower()
    if not declared_key:
        raise RegistryError("registry awseal envelope missing public_key", code="missing_key")
    if not hmac.compare_digest(declared_key, trusted_key):
        raise RegistryError(
            f"untrusted registry signing key {declared_key[:16]}... "
            f"(expected {trusted_key[:16]}...)",
            code="untrusted_key",
        )

    payload = _registry_payload(doc)
    computed_payload_sha = hashlib.sha256(canonical_json(payload)).hexdigest()
    declared_payload_sha = str(seal.get("payload_sha256") or "").strip().lower()
    if not declared_payload_sha or not hmac.compare_digest(computed_payload_sha, declared_payload_sha):
        raise RegistryError(
            "registry payload_sha256 mismatch (index tampered)",
            code="digest_mismatch",
        )

    signed_obj = {
        "version": seal.get("version"),
        "subject": seal.get("subject", ""),
        "created": seal.get("created", ""),
        "payload_sha256": declared_payload_sha,
    }
    _verify_ed25519_signature(
        canonical_json(signed_obj),
        str(seal.get("signature") or ""),
        trusted_key,
    )
    return {
        "ok": True,
        "public_key": trusted_key,
        "payload_sha256": computed_payload_sha,
        "pack_count": len(doc["packs"]),
    }


def verify_pack_archive(
    archive_bytes: bytes,
    entry: Mapping[str, Any],
    *,
    public_key_hex: str | None = None,
) -> dict[str, Any]:
    """Verify downloaded archive SHA-256 and Ed25519 signature. Fails closed."""
    if not archive_bytes:
        raise RegistryError("downloaded pack archive is empty", code="empty_archive")
    if len(archive_bytes) > _MAX_ARCHIVE_BYTES:
        raise RegistryError(
            f"pack archive exceeds {_MAX_ARCHIVE_BYTES} bytes limit",
            code="archive_too_large",
        )
    expected_sha = str(entry.get("sha256") or "").strip().lower()
    if len(expected_sha) != 64:
        raise RegistryError("registry entry missing valid 64-char sha256 digest", code="missing_digest")
    actual_sha = hashlib.sha256(archive_bytes).hexdigest()
    if not hmac.compare_digest(actual_sha, expected_sha):
        raise RegistryError(
            f"pack archive sha256 mismatch: expected {expected_sha[:16]}..., "
            f"got {actual_sha[:16]}...",
            code="digest_mismatch",
        )

    trusted_key = get_registry_public_key(public_key_hex)
    sig_hex = str(entry.get("signature") or "").strip()
    if not sig_hex:
        raise RegistryError(
            f"pack {entry.get('slug') or entry.get('id')!r} missing Ed25519 archive signature",
            code="missing_signature",
        )
    _verify_ed25519_signature(archive_bytes, sig_hex, trusted_key)
    return {
        "ok": True,
        "sha256": actual_sha,
        "public_key": trusted_key,
    }


def verify_extracted_pack(
    pack_dir: Path,
    entry: Mapping[str, Any] | None = None,
    *,
    public_key_hex: str | None = None,
) -> dict[str, Any]:
    """Verify an extracted pack directory's ``awseal.json`` against trusted key & files."""
    trusted_key = get_registry_public_key(public_key_hex)
    seal_file = pack_dir / "awseal.json"
    if not seal_file.is_file():
        raise RegistryError(
            f"extracted pack {pack_dir.name!r} is missing awseal.json",
            code="missing_seal",
        )
    try:
        seal = json.loads(seal_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RegistryError(f"cannot read awseal.json: {exc}", code="invalid_seal") from exc
    if not isinstance(seal, dict) or seal.get("version") != 1:
        raise RegistryError("unsupported or malformed awseal.json", code="invalid_seal")
    for req in ("tree_digest", "files", "public_key", "signature", "created"):
        if req not in seal:
            raise RegistryError(f"awseal.json missing required field {req!r}", code="invalid_seal")
    if not isinstance(seal["files"], dict) or not seal["files"]:
        raise RegistryError("awseal.json covers no files", code="invalid_seal")

    declared_key = str(seal["public_key"]).strip().lower()
    if not hmac.compare_digest(declared_key, trusted_key):
        raise RegistryError(
            f"awseal.json signed by untrusted key {declared_key[:16]}...",
            code="untrusted_key",
        )

    payload = {
        "version": seal["version"],
        "tree_digest": seal["tree_digest"],
        "files": seal["files"],
        "created": seal["created"],
        "subject": seal.get("subject", ""),
        "meta": seal.get("meta") or {},
    }
    _verify_ed25519_signature(canonical_json(payload), str(seal["signature"]), trusted_key)

    actual_files = _file_map_for_dir(pack_dir, excludes=_AWSEAL_VERIFY_EXCLUDES)
    actual_tree = _tree_digest(actual_files)
    if not hmac.compare_digest(actual_tree, str(seal["tree_digest"]).lower()):
        raise RegistryError(
            f"extracted pack tree_digest mismatch: expected {str(seal['tree_digest'])[:16]}..., "
            f"got {actual_tree[:16]}...",
            code="content_mismatch",
        )
    if entry is not None:
        entry_tree = str(entry.get("tree_digest") or "").strip().lower()
        if entry_tree and not hmac.compare_digest(actual_tree, entry_tree):
            raise RegistryError(
                "extracted pack tree_digest does not match signed registry entry",
                code="content_mismatch",
            )
        entry_seal = entry.get("awseal")
        if isinstance(entry_seal, Mapping):
            entry_sig = str(entry_seal.get("signature") or "").strip().lower()
            if entry_sig and not hmac.compare_digest(str(seal["signature"]).strip().lower(), entry_sig):
                raise RegistryError(
                    "extracted pack awseal signature differs from signed registry entry",
                    code="signature_mismatch",
                )
    return {
        "ok": True,
        "tree_digest": actual_tree,
        "public_key": trusted_key,
        "files": len(actual_files),
    }


# ── HTTP / file:// transport ────────────────────────────────────────────────────


def _default_fetch(url: str, *, max_bytes: int = _MAX_ARCHIVE_BYTES) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "file":
        local_path = Path(urllib.request.url2pathname(parsed.path))
        if not local_path.is_file():
            raise RegistryError(f"local registry file not found: {local_path}", code="not_found")
        data = local_path.read_bytes()
        if len(data) > max_bytes:
            raise RegistryError(f"resource {url} exceeds size limit", code="too_large")
        return data
    if parsed.scheme not in ("https", "http"):
        raise RegistryError(f"unsupported registry URL scheme {parsed.scheme!r}", code="invalid_url")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; awdk-pack-registry/1.0)",
            "Accept": "application/json, application/gzip, */*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            data = resp.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        raise RegistryError(f"HTTP {exc.code} fetching {url}", code=f"http_{exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise RegistryError(f"network error fetching {url}: {exc}", code="network_error") from exc
    if len(data) > max_bytes:
        raise RegistryError(f"resource {url} exceeds {max_bytes} byte limit", code="too_large")
    return data


def _resolve_download_url(registry_url: str, entry: Mapping[str, Any]) -> str:
    dl = str(entry.get("download_url") or "").strip()
    archive = str(entry.get("archive") or "").strip()
    if dl:
        if registry_url.startswith("file://") and dl.startswith(("http://", "https://")) and archive:
            # Local mirror override: prefer sibling bundles/<archive> when loading a file:// mirror
            mirror_base = Path(urllib.request.url2pathname(urllib.parse.urlparse(registry_url).path)).parent
            candidate = mirror_base / "bundles" / archive
            if candidate.is_file():
                return candidate.as_uri()
        return urllib.parse.urljoin(registry_url, dl)
    if archive:
        return urllib.parse.urljoin(registry_url, f"bundles/{archive}")
    raise RegistryError("registry entry missing download_url", code="invalid_entry")


# ── Safe tarball extraction ─────────────────────────────────────────────────────


def _safe_extract_tarball(archive_bytes: bytes, dest_dir: Path) -> Path:
    """Extract a ``.tar.gz`` safely into *dest_dir*, refusing escapes and links."""
    dest_root = dest_dir.resolve()
    total_bytes = 0
    file_count = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
            members = tf.getmembers()
            if not members:
                raise RegistryError("pack archive is empty", code="empty_archive")
            for member in members:
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    raise RegistryError(
                        f"unsafe archive member {member.name!r} (links/devices forbidden)",
                        code="unsafe_archive",
                    )
                if member.name.startswith("/") or member.name.startswith("\\"):
                    raise RegistryError(
                        f"unsafe absolute path in archive: {member.name!r}",
                        code="unsafe_archive",
                    )
                parts = Path(member.name).parts
                if any(part in ("..", "") for part in parts):
                    raise RegistryError(
                        f"unsafe path traversal in archive: {member.name!r}",
                        code="unsafe_archive",
                    )
                target = (dest_root / member.name).resolve()
                if target != dest_root and dest_root not in target.parents:
                    raise RegistryError(
                        f"archive member escapes extraction root: {member.name!r}",
                        code="unsafe_archive",
                    )
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isfile():
                    raise RegistryError(
                        f"unsupported archive member type: {member.name!r}",
                        code="unsafe_archive",
                    )
                file_count += 1
                if file_count > _MAX_ARCHIVE_FILES:
                    raise RegistryError("archive exceeds maximum file count", code="unsafe_archive")
                total_bytes += member.size
                if total_bytes > _MAX_EXTRACTED_BYTES:
                    raise RegistryError("archive exceeds maximum extracted size", code="unsafe_archive")
                fh = tf.extractfile(member)
                if fh is None:
                    raise RegistryError(f"cannot read archive member {member.name!r}", code="corrupt_archive")
                data = fh.read()
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
    except RegistryError:
        raise
    except (tarfile.TarError, gzip.BadGzipFile, OSError, EOFError) as exc:
        raise RegistryError(f"cannot extract pack archive: {exc}", code="corrupt_archive") from exc

    entries = [p for p in dest_root.iterdir() if not p.name.startswith(".")]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return dest_root


# ── Client API: fetch, search, install ──────────────────────────────────────────


def fetch_registry(
    url: str | None = None,
    *,
    public_key_hex: str | None = None,
    fetcher: Fetcher | None = None,
) -> dict[str, Any]:
    """Fetch and cryptographically verify ``registry.json``. Fails closed."""
    target_url = get_registry_url(url)
    fetch_fn = fetcher or (lambda u: _default_fetch(u, max_bytes=_MAX_REGISTRY_BYTES))
    raw = fetch_fn(target_url)
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RegistryError(f"registry at {target_url} is not valid JSON: {exc}", code="invalid_json") from exc
    verify_registry_document(doc, public_key_hex=public_key_hex)
    return doc


def search_registry(
    query: str = "",
    *,
    url: str | None = None,
    public_key_hex: str | None = None,
    fetcher: Fetcher | None = None,
) -> list[dict[str, Any]]:
    """Search packs in the verified remote registry."""
    doc = fetch_registry(url=url, public_key_hex=public_key_hex, fetcher=fetcher)
    q = (query or "").strip().lower()
    hits: list[dict[str, Any]] = []
    for entry in doc.get("packs") or []:
        if not isinstance(entry, dict):
            continue
        if not q:
            hits.append(entry)
            continue
        haystack = [
            str(entry.get("slug") or ""),
            str(entry.get("id") or ""),
            str(entry.get("name") or ""),
            str(entry.get("summary") or ""),
            str(entry.get("license") or ""),
            *(str(t) for t in (entry.get("tags") or [])),
            *(str(t) for t in (entry.get("tools") or [])),
        ]
        if any(q in item.lower() for item in haystack):
            hits.append(entry)
    return hits


def _lookup_entry(doc: Mapping[str, Any], org: str, pack_id: str, version: str = "") -> dict[str, Any]:
    want_slug = f"{org}/{pack_id}"
    matches = [
        p for p in (doc.get("packs") or [])
        if isinstance(p, dict)
        and str(p.get("slug") or "").lower() == want_slug
        and (not version or str(p.get("version") or "") == version)
    ]
    if not matches:
        spec = f"{want_slug}@{version}" if version else want_slug
        raise RegistryError(f"pack {spec!r} not found in signed registry", code="not_found")
    return matches[0]


def install_remote_pack(
    slug: str,
    *,
    dest_dir: str | Path | None = None,
    url: str | None = None,
    public_key_hex: str | None = None,
    replace: bool = False,
    allow_community: bool = False,
    fetcher: Fetcher | None = None,
    record_lock: bool = True,
) -> dict[str, Any]:
    """Download, verify (awseal Ed25519 + SHA-256), validate, and install ``<org>/<pack>``.

    Works with zero local git checkout (e.g., from ``/tmp``). Fails closed on any
    missing/invalid signature, tampered archive, untrusted key, or validation error.
    """
    org, pack_id, version = parse_slug(slug)
    registry_url = get_registry_url(url)
    doc = fetch_registry(url=registry_url, public_key_hex=public_key_hex, fetcher=fetcher)
    entry = _lookup_entry(doc, org, pack_id, version)

    trust = str(entry.get("trust") or ("official" if org in FIRST_PARTY_ORGS else "community"))
    if trust not in ("official", "community", "local"):
        trust = "community"
    if (org not in FIRST_PARTY_ORGS or trust != "official") and not allow_community:
        raise RegistryError(
            f"{entry.get('slug', slug)!r} is a community pack; re-run with --allow-community",
            code="community_consent_required",
        )

    download_url = _resolve_download_url(registry_url, entry)
    fetch_fn = fetcher or (lambda u: _default_fetch(u, max_bytes=_MAX_ARCHIVE_BYTES))
    try:
        archive_bytes = fetch_fn(download_url)
    except RegistryError as exc:
        inline_b64 = str(entry.get("archive_b64") or "").strip()
        if exc.code in ("http_401", "http_403", "http_404") and inline_b64:
            try:
                archive_bytes = base64.b64decode(inline_b64, validate=True)
            except Exception as b64_exc:  # noqa: BLE001
                raise RegistryError(f"corrupt inline archive_b64: {b64_exc}", code="corrupt_archive") from b64_exc
        else:
            raise

    # 1. Verify archive SHA-256 + Ed25519 signature (fail-closed)
    archive_verdict = verify_pack_archive(archive_bytes, entry, public_key_hex=public_key_hex)

    packs_root = Path(dest_dir).expanduser() if dest_dir else Path.home() / ".aitheros" / "packs"
    packs_root.mkdir(parents=True, exist_ok=True)
    target = (packs_root / pack_id).resolve()
    if target.parent != packs_root.resolve():
        raise RegistryError(f"refusing to install outside {packs_root}: {pack_id!r}", code="unsafe_path")

    with tempfile.TemporaryDirectory(prefix=".pack-install-", dir=packs_root) as tmp:
        stage = Path(tmp) / "extract"
        stage.mkdir(parents=True, exist_ok=True)
        src = _safe_extract_tarball(archive_bytes, stage)

        # 2. Verify extracted awseal.json tree digest + Ed25519 signature (fail-closed)
        seal_verdict = verify_extracted_pack(src, entry, public_key_hex=public_key_hex)

        # 3. Validate toolpack structure when .toolpack.yaml is present
        if (src / ".toolpack.yaml").is_file():
            from adk import pack_author

            rep = pack_author.validate(src, community=False)
            if not rep.ok:
                details = "; ".join(str(f) for f in rep.findings)
                raise RegistryError(f"extracted pack failed validation: {details}", code="validation_failed")
            manifest_id = str((rep.manifest or {}).get("id") or "").strip().lower()
            if manifest_id and manifest_id != pack_id:
                raise RegistryError(
                    f"manifest id {manifest_id!r} does not match registry pack id {pack_id!r}",
                    code="manifest_mismatch",
                )
        elif (src / "pack.yaml").is_file():
            import yaml

            pdoc = yaml.safe_load((src / "pack.yaml").read_text(encoding="utf-8")) or {}
            declared_id = str(pdoc.get("id") or "").strip().lower()
            if declared_id and declared_id != pack_id:
                raise RegistryError(
                    f"pack.yaml id {declared_id!r} does not match registry pack id {pack_id!r}",
                    code="manifest_mismatch",
                )

        if target.exists():
            if not replace:
                raise RegistryError(
                    f"pack {pack_id!r} is already installed at {target}; pass --replace to overwrite",
                    code="already_installed",
                )
            old_tmp = packs_root / f".{pack_id}.replacing"
            if old_tmp.exists():
                shutil.rmtree(old_tmp)
            os.replace(target, old_tmp)
            try:
                os.replace(src, target)
            except BaseException:
                if not target.exists() and old_tmp.exists():
                    os.replace(old_tmp, target)
                raise
            shutil.rmtree(old_tmp, ignore_errors=True)
        else:
            os.replace(src, target)

    lock_row = None
    if record_lock:
        from adk.addon_lock import record_install

        lock_row = record_install(
            "library",
            pack_id,
            version=str(entry.get("version") or "0.0.0"),
            source=f"registry:{registry_url}#{entry['slug']}",
            sha256=archive_verdict["sha256"],
            trust=trust,
            hash_of="tarball",
            signature="verified",
            dest=str(target),
            extra={
                "slug": entry["slug"],
                "tree_digest": seal_verdict["tree_digest"],
                "public_key": archive_verdict["public_key"],
                "license": str(entry.get("license") or ""),
            },
        )

    return {
        "ok": True,
        "slug": entry["slug"],
        "org": org,
        "id": pack_id,
        "version": str(entry.get("version") or ""),
        "license": str(entry.get("license") or ""),
        "sha256": archive_verdict["sha256"],
        "tree_digest": seal_verdict["tree_digest"],
        "public_key": archive_verdict["public_key"],
        "dest": str(target),
        "registry_url": registry_url,
        "download_url": download_url,
        "record": lock_row,
    }


# ── Registry Generator & Publisher (awseal Ed25519) ─────────────────────────────


def _load_yaml_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def build_pack_bundle(
    pack_dir: str | Path,
    bundles_dir: str | Path,
    *,
    org: str = "aitherium",
    base_url: str = "https://developer.aitherium.com/api/packs/bundles",
    key_path: str | Path | None = None,
    created: str | None = None,
) -> dict[str, Any]:
    """Package one pack directory into a reproducible, ``awseal``-signed ``.tar.gz``."""
    src_dir = Path(pack_dir).expanduser().resolve()
    if not src_dir.is_dir():
        raise RegistryError(f"pack directory not found: {src_dir}", code="not_found")

    pack_meta = _load_yaml_dict(src_dir / "pack.yaml")
    toolpack_meta = _load_yaml_dict(src_dir / ".toolpack.yaml")
    agent_meta = _load_yaml_dict(src_dir / "agent.yaml")
    brain_meta = _load_yaml_dict(src_dir / "brain_pack.yaml")

    if toolpack_meta:
        from adk import pack_author

        rep = pack_author.validate(src_dir, community=False)
        if not rep.ok:
            raise RegistryError(
                f"pack {src_dir.name} failed validation: " + "; ".join(str(f) for f in rep.findings),
                code="validation_failed",
            )

    pack_id = str(
        toolpack_meta.get("id")
        or pack_meta.get("id")
        or agent_meta.get("name")
        or brain_meta.get("identity")
        or src_dir.name
    ).strip().lower()
    if not _PACK_SEG.match(pack_id):
        raise RegistryError(f"invalid pack id {pack_id!r}", code="invalid_pack")

    version = str(
        toolpack_meta.get("version")
        or pack_meta.get("version")
        or agent_meta.get("version")
        or "0.1.0"
    ).strip()
    org_clean = org.strip().lower()
    if not _ORG_SEG.match(org_clean):
        raise RegistryError(f"invalid org {org!r}", code="invalid_org")

    slug = f"{org_clean}/{pack_id}"
    private_key = _load_private_key(key_path)
    pub_hex = _public_key_hex_from_private(private_key)
    timestamp = created or datetime.now(timezone.utc).isoformat(timespec="seconds")

    # Collect clean deterministic file map
    files_map = _file_map_for_dir(src_dir, excludes=_BUILD_EXCLUDES)
    if not files_map:
        raise RegistryError(f"pack {src_dir} contains no packageable files", code="empty_pack")
    t_digest = _tree_digest(files_map)

    seal_payload = {
        "version": 1,
        "tree_digest": t_digest,
        "files": files_map,
        "created": timestamp,
        "subject": f"{slug}@{version}",
        "meta": {
            "slug": slug,
            "id": pack_id,
            "version": version,
        },
    }
    seal_sig = private_key.sign(canonical_json(seal_payload)).hex()
    seal_doc = {
        **seal_payload,
        "public_key": pub_hex,
        "signature": seal_sig,
    }
    seal_bytes = (json.dumps(seal_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")

    # Build reproducible .tar.gz containing all source files + awseal.json
    archive_stem = f"{pack_id}-{version}"
    archive_name = f"{archive_stem}.tar.gz"
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for rel_posix in sorted(files_map):
            data = (src_dir / rel_posix).read_bytes()
            info = tarfile.TarInfo(f"{archive_stem}/{rel_posix}")
            info.size = len(data)
            info.mtime = 0
            info.mode = 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tf.addfile(info, io.BytesIO(data))
        seal_info = tarfile.TarInfo(f"{archive_stem}/awseal.json")
        seal_info.size = len(seal_bytes)
        seal_info.mtime = 0
        seal_info.mode = 0o644
        seal_info.uid = seal_info.gid = 0
        seal_info.uname = seal_info.gname = ""
        tf.addfile(seal_info, io.BytesIO(seal_bytes))

    gz = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=gz, mtime=0, compresslevel=9) as g:
        g.write(raw.getvalue())
    archive_bytes = gz.getvalue()
    archive_sha256 = hashlib.sha256(archive_bytes).hexdigest()
    archive_sig = private_key.sign(archive_bytes).hex()

    out_bundles = Path(bundles_dir).expanduser().resolve()
    out_bundles.mkdir(parents=True, exist_ok=True)
    archive_path = out_bundles / archive_name
    archive_path.write_bytes(archive_bytes)
    (out_bundles / f"{archive_name}.sha256").write_text(
        f"{archive_sha256}  {archive_name}\n",
        encoding="utf-8",
        newline="\n",
    )
    (out_bundles / f"{archive_name}.sig").write_text(
        archive_sig + "\n",
        encoding="utf-8",
        newline="\n",
    )

    name = str(
        toolpack_meta.get("name")
        or pack_meta.get("name")
        or agent_meta.get("name")
        or pack_id
    ).strip()
    summary = " ".join(
        str(
            toolpack_meta.get("description")
            or pack_meta.get("summary")
            or agent_meta.get("description")
            or f"AitherOS pack {pack_id}"
        ).split()
    )
    license_id = str(
        pack_meta.get("licence")
        or pack_meta.get("license")
        or toolpack_meta.get("license")
        or "Apache-2.0"
    ).strip()
    tags = list(toolpack_meta.get("tags") or pack_meta.get("tags") or [])
    tools = list(pack_meta.get("tools") or [])
    kind = "toolpack" if toolpack_meta else ("agent-pack" if (agent_meta or brain_meta) else "pack")
    tier = str(toolpack_meta.get("tier") or pack_meta.get("tier") or "free").strip()
    status = str(pack_meta.get("status") or "stable").strip()
    runtime = str(pack_meta.get("runtime") or "").strip()

    download_url = f"{base_url.rstrip('/')}/{archive_name}" if base_url else f"bundles/{archive_name}"
    entry_doc: dict[str, Any] = {
        "slug": slug,
        "org": org_clean,
        "id": pack_id,
        "name": name,
        "version": version,
        "summary": summary,
        "license": license_id,
        "status": status,
        "tier": tier,
        "trust": "official" if org_clean in FIRST_PARTY_ORGS else "community",
        "kind": kind,
        "tags": tags,
        "tools": tools,
        "runtime": runtime,
        "archive": archive_name,
        "download_url": download_url,
        "sha256": archive_sha256,
        "size": len(archive_bytes),
        "tree_digest": t_digest,
        "signature": archive_sig,
        "awseal": seal_doc,
    }
    if len(archive_bytes) <= 512 * 1024:
        entry_doc["archive_b64"] = base64.b64encode(archive_bytes).decode("ascii")
    return entry_doc


def _sign_registry_entries(
    entries: list[dict[str, Any]],
    *,
    base_url: str,
    key_path: str | Path | None = None,
    registry_name: str = "aitherium",
    generated_at: str | None = None,
) -> dict[str, Any]:
    private_key = _load_private_key(key_path)
    pub_hex = _public_key_hex_from_private(private_key)
    ts = generated_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    sorted_entries = sorted(entries, key=lambda e: (str(e.get("slug") or ""), str(e.get("version") or "")))
    payload = {
        "schema_version": 1,
        "registry": registry_name,
        "generated_at": ts,
        "base_url": base_url.rstrip("/"),
        "packs": sorted_entries,
    }
    payload_sha256 = hashlib.sha256(canonical_json(payload)).hexdigest()
    seal_body = {
        "version": 1,
        "subject": f"{registry_name}/pack-registry",
        "created": ts,
        "payload_sha256": payload_sha256,
    }
    sig_hex = private_key.sign(canonical_json(seal_body)).hex()
    return {
        **payload,
        "awseal": {
            **seal_body,
            "public_key": pub_hex,
            "signature": sig_hex,
        },
    }


def build_registry(
    packs_dir: str | Path,
    out_dir: str | Path,
    *,
    org: str = "aitherium",
    base_url: str = "https://developer.aitherium.com/api/packs/bundles",
    key_path: str | Path | None = None,
    registry_name: str = "aitherium",
) -> dict[str, Any]:
    """Scan *packs_dir* and generate a signed ``registry.json`` + ``bundles/`` tree."""
    src_root = Path(packs_dir).expanduser().resolve()
    if not src_root.is_dir():
        raise RegistryError(f"packs directory not found: {src_root}", code="not_found")
    dest_root = Path(out_dir).expanduser().resolve()
    bundles_dir = dest_root / "bundles"
    bundles_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    entries: list[dict[str, Any]] = []
    for child in sorted(src_root.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        if not any((child / marker).is_file() for marker in ("pack.yaml", ".toolpack.yaml", "agent.yaml", "brain_pack.yaml")):
            continue
        entries.append(
            build_pack_bundle(
                child,
                bundles_dir,
                org=org,
                base_url=base_url,
                key_path=key_path,
                created=timestamp,
            )
        )
    if not entries:
        raise RegistryError(f"no packs found in {src_root}", code="empty_registry")

    doc = _sign_registry_entries(
        entries,
        base_url=base_url,
        key_path=key_path,
        registry_name=registry_name,
        generated_at=timestamp,
    )
    reg_path = dest_root / "registry.json"
    reg_path.write_text(json.dumps(doc, indent=2, sort_keys=False) + "\n", encoding="utf-8", newline="\n")
    return doc


def publish_pack_to_registry(
    pack_dir: str | Path,
    out_dir: str | Path,
    *,
    org: str = "aitherium",
    base_url: str = "https://developer.aitherium.com/api/packs/bundles",
    key_path: str | Path | None = None,
    registry_name: str = "aitherium",
) -> dict[str, Any]:
    """Add or update one pack in a signed ``registry.json`` + ``bundles/`` directory."""
    dest_root = Path(out_dir).expanduser().resolve()
    bundles_dir = dest_root / "bundles"
    bundles_dir.mkdir(parents=True, exist_ok=True)

    existing_entries: list[dict[str, Any]] = []
    reg_path = dest_root / "registry.json"
    if reg_path.is_file():
        prior = json.loads(reg_path.read_text(encoding="utf-8"))
        if isinstance(prior, dict) and isinstance(prior.get("packs"), list):
            existing_entries = [p for p in prior["packs"] if isinstance(p, dict)]

    new_entry = build_pack_bundle(
        pack_dir,
        bundles_dir,
        org=org,
        base_url=base_url,
        key_path=key_path,
    )
    filtered = [e for e in existing_entries if e.get("slug") != new_entry["slug"]]
    filtered.append(new_entry)

    doc = _sign_registry_entries(
        filtered,
        base_url=base_url,
        key_path=key_path,
        registry_name=registry_name,
    )
    reg_path.write_text(json.dumps(doc, indent=2, sort_keys=False) + "\n", encoding="utf-8", newline="\n")
    return new_entry


# ── CLI entrypoint ──────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m adk.remote_pack_registry",
        description="Build, verify, search, and install packs from a signed Pack Registry.",
    )
    sub = parser.add_subparsers(dest="cmd")

    b = sub.add_parser("build", help="Generate signed registry.json + bundles from a packs directory")
    b.add_argument("--packs-dir", required=True, help="Directory containing pack subdirectories")
    b.add_argument("--out-dir", required=True, help="Output directory for registry.json and bundles/")
    b.add_argument("--org", default="aitherium", help="Publisher org slug (default: aitherium)")
    b.add_argument(
        "--base-url",
        default="https://developer.aitherium.com/api/packs/bundles",
        help="Public base URL for bundle downloads",
    )
    b.add_argument("--key", default=None, help="Path to awseal Ed25519 private key")

    v = sub.add_parser("verify", help="Verify a registry.json URL or file")
    v.add_argument("target", nargs="?", default=None, help="Registry URL or file path")
    v.add_argument("--public-key", default=None, help="Expected 64-char hex Ed25519 public key")

    s = sub.add_parser("search", help="Search the signed remote registry")
    s.add_argument("query", nargs="?", default="")
    s.add_argument("--url", default=None)
    s.add_argument("--public-key", default=None)
    s.add_argument("--json", dest="as_json", action="store_true")

    i = sub.add_parser("install", help="Install <org>/<pack> from the signed remote registry")
    i.add_argument("slug", help="Remote pack slug (e.g. aitherium/smb-invoicing)")
    i.add_argument("--dest", default=None, help="Install directory (default: ~/.aitheros/packs)")
    i.add_argument("--url", default=None)
    i.add_argument("--public-key", default=None)
    i.add_argument("--replace", action="store_true")
    i.add_argument("--allow-community", action="store_true")
    i.add_argument("--json", dest="as_json", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "build":
            doc = build_registry(
                args.packs_dir,
                args.out_dir,
                org=args.org,
                base_url=args.base_url,
                key_path=args.key,
            )
            print(
                f"built signed registry: {len(doc['packs'])} packs -> {Path(args.out_dir) / 'registry.json'} "
                f"(key {doc['awseal']['public_key'][:16]}...)"
            )
            return 0
        if args.cmd == "verify":
            target = args.target
            if target and Path(target).is_file():
                target = Path(target).resolve().as_uri()
            doc = fetch_registry(url=target, public_key_hex=args.public_key)
            print(
                f"OK verified {len(doc['packs'])} packs "
                f"(key {doc['awseal']['public_key'][:16]}..., sha256 {doc['awseal']['payload_sha256'][:16]}...)"
            )
            return 0
        if args.cmd == "search":
            hits = search_registry(args.query, url=args.url, public_key_hex=args.public_key)
            if args.as_json:
                print(json.dumps({"query": args.query, "count": len(hits), "packs": hits}, indent=2))
                return 0
            for p in hits:
                print(f"{p['slug']:<32} {p.get('version', '?'):<8} {p.get('license', '?'):<12} {p.get('summary', '')[:60]}")
            return 0
        if args.cmd == "install":
            res = install_remote_pack(
                args.slug,
                dest_dir=args.dest,
                url=args.url,
                public_key_hex=args.public_key,
                replace=args.replace,
                allow_community=args.allow_community,
            )
            if args.as_json:
                print(json.dumps(res, indent=2, default=str))
            else:
                print(
                    f"installed {res['slug']} v{res['version']} -> {res['dest']} "
                    f"(sha256 {res['sha256'][:16]}..., awseal verified)"
                )
            return 0
    except RegistryError as exc:
        print(f"ERROR [{exc.code}]: {exc.message}")
        return 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
