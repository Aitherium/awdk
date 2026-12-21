"""Turnkey local AitherCore bootstrapper for `adk` & `awsh`.

Pulls the public zero-PyTorch `ghcr.io/aitherium/aithercore` container (`:latest`
for NVIDIA CUDA `sm_75..sm_120`, `:cpu` for CPU-only), auto-selects the optimal
AitherCore dense tier (`3b` / `8b` / `14b` Mixed) from local VRAM, verifies
`/health` + a live OpenAI completion, persists `~/.aither/config.json` and
`~/.aither/awsh-llm-resolved.env`, and optionally launches `awsh` directly
against the running model.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

GHCR_IMAGE_CUDA = "ghcr.io/aitherium/aithercore:latest"
GHCR_IMAGE_CPU = "ghcr.io/aitherium/aithercore:cpu"
DEFAULT_PORT = 8000
DEFAULT_VOLUME = "aithercore-models"
DEFAULT_CARTRIDGE_DIR = Path.home() / ".local" / "share" / "awnix" / "models" / "aithercore"
CARTRIDGE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CARTRIDGE_PUBLIC_KEY_ENV = "AITHER_CARTRIDGE_PUBLIC_KEY"
_RESERVED_CARTRIDGE_FILENAMES = frozenset({"awseal.json", "cert.json", "seal.json"})

logger = logging.getLogger(__name__)


class CartridgeVerificationError(RuntimeError):
    """Raised when a downloaded cartridge fails SHA-256 or awseal Ed25519 verification."""


class CartridgePullError(RuntimeError):
    """Raised when pulling a tenant cartridge from Genesis or S3 fails."""

# Canonical mapping from adk packs/bundles -> signed FP16 LoRA cartridges
PACK_TO_CARTRIDGE: Dict[str, str] = {
    "dev-bundle": "coding",
    "demiurge-pack": "coding",
    "hydra-pack": "coding",
    "claude-code-pack": "coding",
    "code-tools": "coding",
    "codegraph": "coding",
    "prospector": "coding",
    "headroom": "coding",
    "athena-pack": "engineering",
    "knights-pack": "engineering",
    "infrastructure-tools": "engineering",
    "creative-bundle": "multimedia",
    "iris-pack": "multimedia",
    "saga-pack": "multimedia",
    "media-forge": "multimedia",
    "edge-voice": "multimedia",
    "creative-tools": "multimedia",
    "roboflow": "multimedia",
    "business-bundle": "business-ops",
    "prospero-pack": "business-ops",
    "analyst-pack": "business-ops",
    "hera-pack": "business-ops",
    "hermes-pack": "business-ops",
    "lyra-wiki": "business-ops",
    "commerce-tools": "business-ops",
    "communication-tools": "business-ops",
    "automation-tools": "business-ops",
    "hearth-pack": "homeos",
    "personal-bundle": "homeos",
    "brain-pack": "homeos",
    "home-automation": "homeos",
    "core-bundle": "aitheros",
    "awsh-pack": "aitheros",
    "browser-pack": "aitheros",
    "search-pack": "aitheros",
    "mesh-bundle": "uprizeos",
    "spatial-pack": "uprizeos",
    "fleet-ops": "uprizeos",
}

CARTRIDGE_CATALOG: Dict[str, Dict[str, Any]] = {
    "coding": {
        "alias": "aithercore/coding",
        "gguf_14b": "AitherCore-14B-Coding-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-Coding-LoRA.gguf",
        "bundles": ["dev-bundle"],
        "summary": "Coding, codegraph/prospector/headroom, concurrent-safe awgit, adversarial verification",
    },
    "engineering": {
        "alias": "aithercore/engineering",
        "gguf_14b": "AitherCore-14B-Engineering-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-Engineering-LoRA.gguf",
        "bundles": ["athena-pack", "knights-pack"],
        "summary": "Infra, AitherMesh, AitherZero, security (awwall/secretguard), GPU/quantization",
    },
    "multimedia": {
        "alias": "aithercore/multimedia",
        "gguf_14b": "AitherCore-14B-Multimedia-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-Multimedia-LoRA.gguf",
        "bundles": ["creative-bundle"],
        "summary": "Iris, Saga, Media-Forge, Blender Cycles OPTIX, Character Forge, awvision/awvoice/xy-charts",
    },
    "business-ops": {
        "alias": "aithercore/business-ops",
        "gguf_14b": "AitherCore-14B-BusinessOps-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-BusinessOps-LoRA.gguf",
        "bundles": ["business-bundle"],
        "summary": "Sovereign aither-mail, SalesCompel CRM, Decision Cards, awrise, awbrain, awdelphi",
    },
    "homeos": {
        "alias": "aithercore/homeos",
        "gguf_14b": "AitherCore-14B-HomeOS-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-HomeOS-LoRA.gguf",
        "bundles": ["personal-bundle", "hearth-pack"],
        "summary": "HomeOS / Hearth living seed (/api/grow cards), two-tier Brain privacy, family/local automations",
    },
    "aitheros": {
        "alias": "aithercore/aitheros",
        "gguf_14b": "AitherCore-14B-AitherOS-Universe-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-AitherOS-Universe-LoRA.gguf",
        "bundles": ["core-bundle", "awsh-pack"],
        "summary": "AitherOS Command Cockpit, awdive/SkyDive computer-use, AitherSearch/Nexus, A2A C2, aw* bricks",
    },
    "uprizeos": {
        "alias": "aithercore/uprizeos",
        "gguf_14b": "AitherCore-14B-UpRizeOS-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-UpRizeOS-LoRA.gguf",
        "bundles": ["mesh-bundle", "spatial-pack"],
        "summary": "UpRizeOS 3D BeadSpace & Globe spatial orchestration, a2a:workforce clustering, AitherMesh failover",
    },
}


def cartridge_for_pack(pack_id: str) -> Optional[str]:
    """Return the recommended AitherCore LoRA cartridge id for an adk pack/bundle."""
    return PACK_TO_CARTRIDGE.get((pack_id or "").strip().lower())


def list_cartridge_status(
    *,
    tier: str = "14b",
    cartridge_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Return install/verification status for all registered AitherCore LoRA cartridges."""
    root = cartridge_dir or DEFAULT_CARTRIDGE_DIR
    key = "gguf_8b" if str(tier).startswith("8b") else "gguf_14b"
    out: List[Dict[str, Any]] = []
    for cid, meta in CARTRIDGE_CATALOG.items():
        fname = meta[key]
        fpath = root / fname
        installed = fpath.is_file() and fpath.stat().st_size > 0
        out.append({
            "id": cid,
            "alias": meta["alias"],
            "file": fname,
            "path": str(fpath),
            "installed": installed,
            "bytes": fpath.stat().st_size if installed else 0,
            "bundles": meta["bundles"],
            "summary": meta["summary"],
        })
    return out


def _load_cartridge_registry(aroot: Path) -> Tuple[Path, Dict[str, Any]]:
    reg_path = aroot / "aithercore-cartridges.json"
    reg: Dict[str, Any] = {"mounted": {}, "pulled": {}}
    if reg_path.is_file():
        try:
            loaded = json.loads(reg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                reg = loaded
        except Exception as exc:
            logger.debug("Failed to load cartridge registry %s: %s", reg_path, exc)
    if not isinstance(reg.get("mounted"), dict):
        reg["mounted"] = {}
    return reg_path, reg


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError as exc:
                logger.debug("Failed to clean temp file %s: %s", tmp, exc)


def register_mounted_cartridge(
    cartridge_id: str,
    *,
    tier: str = "14b",
    cartridge_dir: Optional[Path] = None,
    aither_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Record a mounted cartridge in ~/.aither/aithercore-cartridges.json for awzeal/awsh."""
    cid = (cartridge_id or "").strip().lower()
    aroot = aither_dir or (Path.home() / ".aither")
    aroot.mkdir(parents=True, exist_ok=True)
    reg_path, reg = _load_cartridge_registry(aroot)

    if cid in CARTRIDGE_CATALOG:
        meta = CARTRIDGE_CATALOG[cid]
        root = cartridge_dir or DEFAULT_CARTRIDGE_DIR
        key = "gguf_8b" if str(tier).startswith("8b") else "gguf_14b"
        fpath = root / meta[key]
        entry: Dict[str, Any] = {
            "alias": meta["alias"],
            "tier": tier,
            "path": str(fpath),
            "installed": fpath.is_file() and fpath.stat().st_size > 0,
        }
    else:
        pulled = reg.get("pulled") if isinstance(reg.get("pulled"), dict) else {}
        pulled_entry = pulled.get(cid) or pulled.get((cartridge_id or "").strip())
        if not isinstance(pulled_entry, dict):
            raise ValueError(
                f"Unknown cartridge {cartridge_id!r}; expected one of "
                f"{sorted(CARTRIDGE_CATALOG)} or a pulled <tenant>/<expert>"
            )
        fpath = Path(str(pulled_entry.get("path") or ""))
        eff_tier = str(pulled_entry.get("spine") or tier)
        entry = {
            "alias": pulled_entry.get("alias") or cid,
            "tier": eff_tier,
            "spine": eff_tier,
            "tenant": pulled_entry.get("tenant"),
            "expert": pulled_entry.get("expert"),
            "cartridge_id": pulled_entry.get("cartridge_id"),
            "path": str(fpath),
            "sha256": pulled_entry.get("sha256"),
            "verified": bool(pulled_entry.get("verified", True)),
            "installed": fpath.is_file() and fpath.stat().st_size > 0,
        }

    mounted = reg.setdefault("mounted", {})
    mounted[cid] = entry
    _atomic_write_bytes(reg_path, (json.dumps(reg, indent=2) + "\n").encode("utf-8"))
    return {"registry": str(reg_path), "entry": mounted[cid]}


def register_pulled_cartridge(
    *,
    tenant: str,
    expert: str,
    cartridge_id: str,
    spine: str,
    artifact_path: Path,
    dest_dir: Path,
    cert_path: Optional[Path],
    seal_path: Path,
    sha256: str,
    public_key: str,
    mount: bool = False,
    aither_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Persist a verified pulled tenant cartridge in ~/.aither/aithercore-cartridges.json."""
    aroot = Path(aither_dir).expanduser() if aither_dir is not None else (Path.home() / ".aither")
    aroot.mkdir(parents=True, exist_ok=True)
    reg_path, reg = _load_cartridge_registry(aroot)

    alias = f"{tenant}/{expert}"
    pulled = reg.setdefault("pulled", {})
    pulled_entry: Dict[str, Any] = {
        "cartridge_id": cartridge_id,
        "tenant": tenant,
        "expert": expert,
        "alias": alias,
        "spine": spine,
        "path": str(artifact_path),
        "dir": str(dest_dir),
        "cert_path": str(cert_path) if cert_path is not None else None,
        "seal_path": str(seal_path),
        "sha256": sha256,
        "bytes": artifact_path.stat().st_size if artifact_path.is_file() else 0,
        "public_key": public_key,
        "verified": True,
        "installed": artifact_path.is_file() and artifact_path.stat().st_size > 0,
        "pulled_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    pulled[alias] = pulled_entry

    mounted_entry: Optional[Dict[str, Any]] = None
    if mount:
        mounted = reg.setdefault("mounted", {})
        mounted_entry = {
            "alias": alias,
            "tier": spine,
            "spine": spine,
            "tenant": tenant,
            "expert": expert,
            "cartridge_id": cartridge_id,
            "path": str(artifact_path),
            "sha256": sha256,
            "verified": True,
            "installed": True,
        }
        mounted[alias] = mounted_entry

    _atomic_write_bytes(reg_path, (json.dumps(reg, indent=2) + "\n").encode("utf-8"))
    return {
        "registry": str(reg_path),
        "pulled": pulled_entry,
        "mounted": mounted_entry,
    }


def parse_cartridge_ref(ref: str) -> Tuple[str, str]:
    """Parse and validate a `<tenant>/<expert>` cartridge reference (rejecting path traversal)."""
    clean = (ref or "").strip()
    if (
        not clean
        or "\\" in clean
        or ":" in clean
        or ".." in clean
        or clean.startswith((".", "/", "~"))
        or clean.count("/") != 1
    ):
        raise ValueError(f"Invalid cartridge target {ref!r}; expected <tenant>/<expert>")
    tenant, expert = clean.split("/", 1)
    if not CARTRIDGE_SLUG_RE.fullmatch(tenant) or not CARTRIDGE_SLUG_RE.fullmatch(expert):
        raise ValueError(f"Invalid cartridge target {ref!r}; expected <tenant>/<expert>")
    return tenant, expert


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _is_sha256_hex(val: Any) -> bool:
    s = str(val or "").strip().lower()
    return len(s) == 64 and all(c in "0123456789abcdef" for c in s)


def verify_cartridge_seal(
    seal_doc: Any,
    artifact_path: Path,
    expected_sha256: str,
    *,
    artifact_name: Optional[str] = None,
    expect_public_key: Optional[str] = None,
    cert_bytes: Optional[bytes] = None,
) -> Dict[str, Any]:
    """Verify artifact SHA-256 and awseal Ed25519 signature (failing closed on any mismatch)."""
    want_sha = (expected_sha256 or "").strip().lower()
    if not _is_sha256_hex(want_sha):
        raise CartridgeVerificationError("Missing or invalid expected SHA-256 digest")

    if not artifact_path.is_file() or artifact_path.stat().st_size <= 0:
        raise CartridgeVerificationError(
            f"Downloaded cartridge file is missing or empty: {artifact_path}"
        )

    actual_sha = _sha256_file(artifact_path)
    if not hmac.compare_digest(actual_sha, want_sha):
        raise CartridgeVerificationError(
            f"SHA-256 mismatch: expected {want_sha}, got {actual_sha}"
        )

    if not isinstance(seal_doc, dict) or seal_doc.get("version") != 1:
        raise CartridgeVerificationError("Invalid or unsupported awseal signature envelope")

    for req_key in ("tree_digest", "files", "public_key", "signature", "created"):
        if not seal_doc.get(req_key):
            raise CartridgeVerificationError(f"awseal signature missing required field {req_key!r}")

    files = seal_doc["files"]
    if not isinstance(files, dict) or not files:
        raise CartridgeVerificationError("awseal signature has empty 'files' map")

    if artifact_name and artifact_name in files:
        artifact_key = artifact_name
    elif artifact_path.name in files:
        artifact_key = artifact_path.name
    else:
        non_cert_keys = [str(k) for k in files.keys() if str(k) != "cert.json"]
        if len(non_cert_keys) == 1:
            artifact_key = non_cert_keys[0]
        else:
            raise CartridgeVerificationError(
                "Sealed file map does not reference downloaded cartridge artifact"
            )

    sealed_sha = str(files[artifact_key] or "").strip().lower()
    if not _is_sha256_hex(sealed_sha) or not hmac.compare_digest(actual_sha, sealed_sha):
        raise CartridgeVerificationError(
            f"awseal file digest mismatch for {artifact_key!r}"
        )

    actual_files: Dict[str, str] = {artifact_key: actual_sha}
    if "cert.json" in files:
        if cert_bytes is None:
            raise CartridgeVerificationError(
                "Sealed cert.json bytes are required when 'cert.json' is covered by awseal"
            )
        sealed_cert_sha = str(files["cert.json"] or "").strip().lower()
        if not _is_sha256_hex(sealed_cert_sha):
            raise CartridgeVerificationError(
                "Invalid sha256 digest in awseal files for 'cert.json'"
            )
        actual_cert_sha = hashlib.sha256(cert_bytes).hexdigest().lower()
        if not hmac.compare_digest(actual_cert_sha, sealed_cert_sha):
            raise CartridgeVerificationError("Sealed cert.json digest mismatch")
        actual_files["cert.json"] = actual_cert_sha

    expect_key = (
        expect_public_key
        or os.environ.get(CARTRIDGE_PUBLIC_KEY_ENV)
        or os.environ.get("AITHER_PACK_PUBLIC_KEY")
        or ""
    ).strip().lower() or None

    try:
        import awseal  # type: ignore[import-not-found]
        from awseal.digest import SealError  # type: ignore[import-not-found]

        try:
            seal_obj = awseal.from_dict(seal_doc)
        except SealError as exc:
            raise CartridgeVerificationError(f"Malformed awseal document: {exc}") from exc

        if awseal.tree_digest(seal_obj.files) != seal_obj.tree_digest:
            raise CartridgeVerificationError("awseal tree_digest mismatch")

        res = awseal.verify_files(seal_obj, actual_files, expect_key=expect_key)

        if not res.get("ok"):
            raise CartridgeVerificationError(
                f"awseal verification failed (signature_ok={res.get('signature_ok')}, "
                f"content_ok={res.get('content_ok')}, key_trusted={res.get('key_trusted')})"
            )
        return {
            "ok": True,
            "verifier": "awseal",
            "actual_sha256": actual_sha,
            "artifact_key": artifact_key,
            "public_key": seal_obj.public_key,
        }
    except ImportError as exc:
        logger.debug("awseal not installed (%s); falling back to cryptography Ed25519", exc)

    # Fallback path when optional `awseal` package is not installed:
    # `cryptography>=41.0.0` is a hard runtime dependency of `awdk`.
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise CartridgeVerificationError(
            "cryptography is required to verify awseal Ed25519 signatures "
            "when awseal is not installed"
        ) from exc

    pub_hex = str(seal_doc["public_key"]).strip().lower()
    sig_hex = str(seal_doc["signature"]).strip().lower()
    if expect_key is not None and not hmac.compare_digest(pub_hex, expect_key):
        raise CartridgeVerificationError("awseal public_key does not match expected trusted key")

    try:
        pub_raw = bytes.fromhex(pub_hex)
        sig_raw = bytes.fromhex(sig_hex)
    except ValueError as exc:
        raise CartridgeVerificationError(f"Invalid hex in awseal key/signature: {exc}") from exc
    if len(pub_raw) != 32 or len(sig_raw) != 64:
        raise CartridgeVerificationError("Invalid Ed25519 public_key or signature length")

    clean_files: Dict[str, str] = {}
    for fk, fv in files.items():
        fv_s = str(fv or "").strip().lower()
        if not _is_sha256_hex(fv_s):
            raise CartridgeVerificationError(f"Invalid sha256 digest in awseal files for {fk!r}")
        clean_files[str(fk)] = fv_s

    if set(clean_files.keys()) != set(actual_files.keys()):
        raise CartridgeVerificationError("awseal files map contains unverified entries")
    for fk, actual_fv in actual_files.items():
        if not hmac.compare_digest(actual_fv, clean_files[fk]):
            raise CartridgeVerificationError(f"awseal file digest mismatch for {fk!r}")

    computed_tree = hashlib.sha256(
        json.dumps(actual_files, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest().lower()
    want_tree = str(seal_doc["tree_digest"]).strip().lower()
    if not hmac.compare_digest(computed_tree, want_tree):
        raise CartridgeVerificationError("awseal tree_digest mismatch")

    payload = {
        "version": 1,
        "tree_digest": seal_doc["tree_digest"],
        "files": files,
        "created": seal_doc["created"],
        "subject": seal_doc.get("subject", ""),
        "meta": seal_doc.get("meta") or {},
    }
    canonical_bytes = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    try:
        Ed25519PublicKey.from_public_bytes(pub_raw).verify(sig_raw, canonical_bytes)
    except Exception as exc:
        raise CartridgeVerificationError(f"Ed25519 signature verification failed: {exc}") from exc

    return {
        "ok": True,
        "verifier": "cryptography",
        "actual_sha256": actual_sha,
        "artifact_key": artifact_key,
        "public_key": pub_hex,
    }


def _pull_tls_verify() -> Any:
    try:
        from adk._tls import ssl_context, tls_verify

        return ssl_context(tls_verify())
    except ImportError:
        return True


def _pull_resolve_token(
    *, token: Optional[str], tenant: str, aither_dir: Optional[Path]
) -> str:
    try:
        from adk.forge_bench_cli import resolve_genesis_token

        return resolve_genesis_token(token=token, tenant=tenant, aither_dir=aither_dir)
    except ImportError:
        return (
            (token or "").strip()
            or (os.environ.get("AITHER_TOKEN") or "").strip()
            or (os.environ.get("AITHER_API_KEY") or "").strip()
        )


def pull_cartridge(
    target: str,
    *,
    spine: Optional[str] = None,
    mount: bool = False,
    genesis_url: Optional[str] = None,
    out_dir: Optional[Path] = None,
    aither_dir: Optional[Path] = None,
    token: Optional[str] = None,
    expect_public_key: Optional[str] = None,
    timeout: float = 120.0,
) -> Dict[str, Any]:
    """Pull a tenant cartridge from AitherGenesis, verify its seal, and register it."""
    tenant, expert = parse_cartridge_ref(target)
    base = (
        genesis_url
        or os.environ.get("AITHER_GENESIS_URL")
        or os.environ.get("AITHER_GATEWAY_URL")
        or "https://api.aitherium.com"
    ).strip().rstrip("/")
    tok = _pull_resolve_token(token=token, tenant=tenant, aither_dir=aither_dir)

    headers: Dict[str, str] = {"Accept": "application/json"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    import httpx

    verify = _pull_tls_verify()
    if isinstance(verify, str):
        verify = (
            ssl.create_default_context(capath=verify)
            if os.path.isdir(verify)
            else ssl.create_default_context(cafile=verify)
        )
    encoded_slug = urllib.parse.quote(f"{tenant}/{expert}", safe="")
    dl_endpoint = f"{base}/v1/model-forge/cartridges/{encoded_slug}/download"
    params: Dict[str, str] = {}
    if spine:
        params["spine"] = str(spine).strip().lower()

    with httpx.Client(timeout=timeout, follow_redirects=True, verify=verify) as client:
        dl_resp = client.get(dl_endpoint, params=params or None, headers=headers)
        if dl_resp.status_code >= 400:
            try:
                err_payload = dl_resp.json()
            except ValueError:
                err_payload = dl_resp.text[:300]
            raise CartridgePullError(
                f"Genesis download failed (HTTP {dl_resp.status_code}): {err_payload}"
            )
        try:
            meta = dl_resp.json()
        except ValueError as exc:
            raise CartridgePullError(f"Genesis returned invalid JSON from {dl_endpoint}") from exc
        if not isinstance(meta, dict):
            raise CartridgePullError("Genesis download metadata must be a JSON object")

        download_url = str(meta.get("download_url") or "").strip()
        expected_sha = str(meta.get("sha256") or "").strip().lower()
        seal_doc = meta.get("awseal_signature")
        if not download_url or not expected_sha or not isinstance(seal_doc, dict):
            raise CartridgePullError(
                "Genesis download response missing required fields "
                "(download_url, sha256, awseal_signature)"
            )

        eff_spine = str(meta.get("spine_version") or spine or "14b").strip().lower()
        cartridge_id = str(meta.get("cartridge_id") or f"{tenant}/{expert}").strip()
        raw_meta_filename = meta.get("filename")
        if raw_meta_filename is not None and str(raw_meta_filename).strip():
            orig_name = str(raw_meta_filename).strip()
            if "/" in orig_name or "\\" in orig_name or ".." in orig_name:
                raise CartridgePullError(
                    f"Refusing unsafe cartridge filename {orig_name!r}"
                )
            raw_name = Path(orig_name).name
        else:
            raw_name = f"{expert}-{eff_spine}.gguf"

        if (
            not raw_name
            or raw_name in (".", "..")
            or raw_name.startswith(".")
            or raw_name.lower() in _RESERVED_CARTRIDGE_FILENAMES
        ):
            raise CartridgePullError(
                f"Refusing reserved or invalid cartridge filename {raw_name!r}"
            )

        base_dir = Path(out_dir).expanduser() if out_dir is not None else DEFAULT_CARTRIDGE_DIR
        if base_dir.is_symlink():
            raise CartridgePullError(f"Refusing symlink cartridge root: {base_dir}")
        tenant_dir = base_dir / tenant
        if tenant_dir.is_symlink():
            raise CartridgePullError(f"Refusing symlink tenant cartridge directory: {tenant_dir}")
        dest_dir = tenant_dir / expert
        if dest_dir.is_symlink():
            raise CartridgePullError(f"Refusing symlink destination directory: {dest_dir}")
        try:
            dest_dir.resolve().relative_to(base_dir.resolve())
        except ValueError as exc:
            raise ValueError(f"Refusing path outside cartridge root: {dest_dir}") from exc

        tenant_dir_existed = tenant_dir.exists()
        dest_dir_existed = dest_dir.exists()
        dest_dir.mkdir(parents=True, exist_ok=True)
        artifact_path = dest_dir / raw_name
        cert_dest = dest_dir / "cert.json"
        seal_dest = dest_dir / "awseal.json"
        for target_p in (artifact_path, cert_dest, seal_dest):
            if target_p.is_symlink():
                raise CartridgePullError(f"Refusing symlink destination file: {target_p}")
        tmp_path = dest_dir / f".{raw_name}.{os.getpid()}.part"
        cert_tmp = dest_dir / f".cert.json.{os.getpid()}.part"
        seal_tmp = dest_dir / f".awseal.json.{os.getpid()}.part"
        for stage_p in (tmp_path, cert_tmp, seal_tmp):
            if stage_p.is_symlink():
                raise CartridgePullError(f"Refusing symlink staging file: {stage_p}")
            if stage_p.exists():
                stage_p.unlink()
        placed_files: List[Path] = []

        def _open_nofollow_exclusive(path: Path):
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(path), flags, 0o600)
            return os.fdopen(fd, "wb")

        try:
            # IMPORTANT: Never forward Genesis Authorization headers to presigned S3 URLs.
            bytes_written = 0
            with client.stream("GET", download_url) as s3_resp:
                if s3_resp.status_code >= 400:
                    raise CartridgePullError(
                        f"Artifact download failed (HTTP {s3_resp.status_code}) from {download_url}"
                    )
                with _open_nofollow_exclusive(tmp_path) as fh:
                    for chunk in s3_resp.iter_bytes():
                        if chunk:
                            fh.write(chunk)
                            bytes_written += len(chunk)
            if bytes_written <= 0:
                raise CartridgePullError("Downloaded cartridge payload is empty (0 bytes)")

            seal_files = seal_doc.get("files") if isinstance(seal_doc.get("files"), dict) else {}
            cert_is_sealed = "cert.json" in seal_files
            cert_bytes: Optional[bytes] = None
            cert_doc: Optional[Dict[str, Any]] = None

            cert_resp = None
            cert_dl_url = str(meta.get("cert_download_url") or "").strip()
            if cert_dl_url:
                # Presigned S3 URL: NEVER forward Genesis Authorization headers.
                cert_resp = client.get(cert_dl_url)

            if cert_resp is None or (
                cert_resp.status_code >= 400
                and (meta.get("cert_raw_url") or meta.get("cert_url"))
            ):
                cert_rel = str(meta.get("cert_raw_url") or meta.get("cert_url") or "").strip()
                cert_url = (
                    urllib.parse.urljoin(f"{base}/", cert_rel)
                    if cert_rel
                    else f"{base}/v1/model-forge/cartridges/{encoded_slug}/cert"
                )
                base_parsed = urllib.parse.urlsplit(base)
                cert_parsed = urllib.parse.urlsplit(cert_url)
                if (
                    cert_parsed.scheme.lower() not in ("http", "https")
                    or cert_parsed.scheme.lower() != base_parsed.scheme.lower()
                    or cert_parsed.netloc.lower() != base_parsed.netloc.lower()
                ):
                    raise CartridgePullError(
                        f"Refusing cross-origin cert_url {cert_url!r} (expected origin {base!r})"
                    )
                cert_params = dict(urllib.parse.parse_qsl(cert_parsed.query))
                cert_params.update(params)
                if cert_is_sealed:
                    cert_params["raw"] = "1"
                cert_clean_url = urllib.parse.urlunsplit(
                    (cert_parsed.scheme, cert_parsed.netloc, cert_parsed.path, "", "")
                )
                cert_resp = client.get(
                    cert_clean_url, params=cert_params or None, headers=headers
                )

            if cert_resp.status_code == 200:
                try:
                    parsed_cert = cert_resp.json()
                except ValueError as exc:
                    if cert_is_sealed:
                        raise CartridgeVerificationError(
                            "Sealed cert.json response is not valid JSON"
                        ) from exc
                    parsed_cert = None
                if isinstance(parsed_cert, dict):
                    cert_doc = parsed_cert
                    cert_bytes = cert_resp.content
                elif cert_is_sealed:
                    raise CartridgeVerificationError(
                        "Sealed cert.json response must be a JSON object"
                    )
            elif cert_is_sealed:
                raise CartridgePullError(
                    f"Sealed cert.json could not be fetched (HTTP {cert_resp.status_code})"
                )

            ver = verify_cartridge_seal(
                seal_doc,
                tmp_path,
                expected_sha,
                artifact_name=raw_name,
                expect_public_key=expect_public_key,
                cert_bytes=cert_bytes,
            )

            cert_path: Optional[Path] = None
            if cert_doc is not None:
                cert_path = cert_dest
                raw_cert_out = (
                    cert_bytes
                    if cert_bytes is not None
                    else (json.dumps(cert_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
                )
                with _open_nofollow_exclusive(cert_tmp) as cfh:
                    cfh.write(raw_cert_out)

            seal_path = seal_dest
            with _open_nofollow_exclusive(seal_tmp) as sfh:
                sfh.write((json.dumps(seal_doc, indent=2, sort_keys=True) + "\n").encode("utf-8"))

            for dest_p in (cert_path, seal_path, artifact_path):
                if dest_p is not None and dest_p.is_symlink():
                    raise CartridgePullError(f"Refusing symlink destination file: {dest_p}")

            if cert_path is not None:
                had_cert = cert_path.exists()
                os.replace(cert_tmp, cert_path)
                if not had_cert:
                    placed_files.append(cert_path)
            had_seal = seal_path.exists()
            os.replace(seal_tmp, seal_path)
            if not had_seal:
                placed_files.append(seal_path)
            had_art = artifact_path.exists()
            os.replace(tmp_path, artifact_path)
            if not had_art:
                placed_files.append(artifact_path)

            reg_res = register_pulled_cartridge(
                tenant=tenant,
                expert=expert,
                cartridge_id=cartridge_id,
                spine=eff_spine,
                artifact_path=artifact_path,
                dest_dir=dest_dir,
                cert_path=cert_path,
                seal_path=seal_path,
                sha256=ver["actual_sha256"],
                public_key=ver["public_key"],
                mount=mount,
                aither_dir=aither_dir,
            )
        except Exception:
            for p in (tmp_path, cert_tmp, seal_tmp, *placed_files):
                if p.exists():
                    try:
                        p.unlink()
                    except OSError as exc:
                        logger.debug("Cleanup unlink failed for %s: %s", p, exc)
            if not dest_dir_existed and dest_dir.exists():
                try:
                    if not any(dest_dir.iterdir()):
                        dest_dir.rmdir()
                except OSError as exc:
                    logger.debug("Cleanup rmdir failed for %s: %s", dest_dir, exc)
            if not tenant_dir_existed and tenant_dir.exists():
                try:
                    if not any(tenant_dir.iterdir()):
                        tenant_dir.rmdir()
                except OSError as exc:
                    logger.debug("Cleanup rmdir failed for %s: %s", tenant_dir, exc)
            raise

    return {
        "ok": True,
        "target": f"{tenant}/{expert}",
        "tenant": tenant,
        "expert": expert,
        "cartridge_id": cartridge_id,
        "spine": eff_spine,
        "path": str(artifact_path),
        "dir": str(dest_dir),
        "cert_path": str(cert_path) if cert_path is not None else None,
        "seal_path": str(seal_path),
        "sha256": ver["actual_sha256"],
        "bytes": artifact_path.stat().st_size,
        "public_key": ver["public_key"],
        "verifier": ver["verifier"],
        "verified": True,
        "mounted": bool(mount),
        "registry": reg_res["registry"],
    }

TIERS: Dict[str, Dict[str, Any]] = {
    "3b": {
        "preset": "3b",
        "alias": "aithercore-3b-mixed",
        "gguf": "AitherCore-3B-Hadamard-Mixed.gguf",
        "min_vram_gib": 0.0,
        "size_gib": 1.77,
        "summary": "1.77 GiB · ~103 tok/s GPU / fast CPU",
    },
    "3b-ptq2": {
        "preset": "3b-ptq2",
        "alias": "aithercore-3b-ptq2",
        "gguf": "AitherCore-3B-Hadamard-PTQ2_A32.gguf",
        "min_vram_gib": 0.0,
        "size_gib": 1.20,
        "summary": "1.20 GiB · pure H_128 PTQ2_A32",
    },
    "8b": {
        "preset": "8b",
        "alias": "aithercore-8b-mixed",
        "gguf": "AitherCore-8B-Hadamard-Mixed.gguf",
        "min_vram_gib": 6.0,
        "size_gib": 3.98,
        "summary": "3.98 GiB · 0.6397 AitherBench · ~46 tok/s GPU",
    },
    "8b-ptq2": {
        "preset": "8b-ptq2",
        "alias": "aithercore-8b-ptq2",
        "gguf": "AitherCore-8B-Hadamard-PTQ2_A32.gguf",
        "min_vram_gib": 4.5,
        "size_gib": 2.99,
        "summary": "2.99 GiB · pure H_128 PTQ2_A32",
    },
    "14b": {
        "preset": "14b",
        "alias": "aithercore-14b-spine-v2.1-mixed",
        "gguf": "AitherCore-14B-Spine-v2.1-Hadamard-Mixed.gguf",
        "router_gguf": "AitherCore-14B-Spine-v2.1-5Expert-MoLoRA-Router.gguf",
        "min_vram_gib": 10.0,
        "size_gib": 6.04,
        "summary": "6.04 GiB · Spine v2.1 flagship (effort 96.7%, doctrine 100%, 0 unjudged, ~31.6 tok/s GPU)",
    },
    "14b-v1": {
        "preset": "14b-v1",
        "alias": "aithercore-14b-mixed",
        "gguf": "AitherCore-14B-Hadamard-Mixed.gguf",
        "min_vram_gib": 10.0,
        "size_gib": 6.04,
        "summary": "6.04 GiB · Spine v1 fallback (0.6823 5E MoLoRA AitherBench · ~31 tok/s GPU)",
    },
    "14b-ptq2": {
        "preset": "14b-ptq2",
        "alias": "aithercore-14b-ptq2",
        "gguf": "AitherCore-14B-Hadamard-PTQ2_A32.gguf",
        "min_vram_gib": 7.5,
        "size_gib": 4.57,
        "summary": "4.57 GiB · pure H_128 PTQ2_A32",
    },
    "aitherbits-4b-omni": {
        "preset": "aitherbits-4b-omni",
        "alias": "aitherbits-4b-v3-omni",
        "gguf": "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf",
        "min_vram_gib": 0.0,
        "size_gib": 1.40,
        "summary": "1.40 GiB · AitherBits-4B-v3-Omni Hadamard PTQ2_A32 (native voice + vision)",
    },
    "aitherbits-4b": {
        "preset": "aitherbits-4b",
        "alias": "aitherbits-4b-v2",
        "gguf": "AitherBits-4B-v2-Qwen35-PTQ1_0.gguf",
        "min_vram_gib": 0.0,
        "size_gib": 2.39,
        "summary": "2.39 GiB · AitherBits-4B-v2 Qwen3.5 Ternary PTQ1_0",
    },
    "aitherzeal-35b-lb2": {
        "preset": "aitherzeal-35b-lb2",
        "alias": "aitherzeal-35b-lb2",
        "gguf": "AitherZeal-35B-v2-LB2-v2.gguf",
        "min_vram_gib": 8.0,
        "size_gib": 5.21,
        "summary": "5.21 GiB · AitherZeal-35B LB2 sub-1-bit MoE (8 GB+ GPU)",
    },
    "aitherzeal-35b-128e": {
        "preset": "aitherzeal-35b-128e",
        "alias": "aitherzeal-35b-128e",
        "gguf": "AitherZeal-35B-v2-128E-PTQ1_0-MoTE.gguf",
        "min_vram_gib": 12.0,
        "size_gib": 18.61,
        "summary": "~5.5 GiB VRAM via PLE · AitherZeal-35B 128E MoTE (12 GB+ GPU)",
    },
    "aitherzeal-35b": {
        "preset": "aitherzeal-35b",
        "alias": "aitherzeal-35b-v2.1",
        "gguf": "AitherZeal-35B-v2.1-PTQ1_0-MoTE.gguf",
        "min_vram_gib": 16.0,
        "size_gib": 21.93,
        "summary": "~8.8 GiB VRAM via PLE · AitherZeal-35B v2.1 256E MoTE (16 GB+ GPU)",
    },
    "aitherzeal-35b-engineer": {
        "preset": "aitherzeal-35b-engineer",
        "alias": "aitherzeal-35b-engineer",
        "gguf": "AitherZeal-35B-Engineer-v1-Mixed.gguf",
        "min_vram_gib": 24.0,
        "size_gib": 27.43,
        "summary": "~14.3 GiB VRAM body · AitherZeal-35B Engineer v1 Mixed (24 GB+ GPU)",
    },
}

PRESET_ALIASES: Dict[str, str] = {
    "aithercore-3b": "3b",
    "aithercore-8b": "8b",
    "aithercore-14b": "14b",
    "bits": "aitherbits-4b-omni",
    "aither-bits-omni": "aitherbits-4b-omni",
    "aitherbits-4b-v3-omni": "aitherbits-4b-omni",
    "skydive-4b-omni": "aitherbits-4b-omni",
    "zeal": "aitherzeal-35b",
    "zeal-lb2": "aitherzeal-35b-lb2",
    "zeal-128e": "aitherzeal-35b-128e",
    "zeal-engineer": "aitherzeal-35b-engineer",
}


def container_name() -> str:
    prefix = os.environ.get("AITHER_LOCAL_NAME_PREFIX", "aither").strip() or "aither"
    return os.environ.get("AITHER_AITHERCORE_CONTAINER", f"{prefix}-aithercore-local")


def detect_container_runtime() -> Optional[str]:
    """Return 'docker' or 'podman' if installed and responsive, else None."""
    for rt in ("docker", "podman"):
        if not shutil.which(rt):
            continue
        try:
            r = subprocess.run([rt, "info"], capture_output=True, text=True, timeout=6)
            if r.returncode == 0:
                return rt
        except Exception:
            continue
    return None


def detect_nvidia_vram_gib() -> float:
    """Return total VRAM (GiB) of GPU 0 via nvidia-smi, or 0.0 when no NVIDIA GPU is present."""
    if not shutil.which("nvidia-smi"):
        return 0.0
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode != 0:
            return 0.0
        first = (r.stdout or "").strip().splitlines()[0].strip()
        return round(float(first) / 1024.0, 2)
    except Exception:
        return 0.0


def select_aithercore_tier(vram_gib: float, requested: str = "auto", *, force_cpu: bool = False) -> Dict[str, Any]:
    """Select the best AitherCore preset for local VRAM or validate an explicit preset."""
    req = (requested or "auto").strip().lower()
    req = PRESET_ALIASES.get(req, req)
    if req != "auto":
        if req not in TIERS:
            valid = ", ".join(sorted(TIERS.keys()))
            raise ValueError(f"Unsupported AitherCore model {requested!r}. Choose auto or one of: {valid}")
        return dict(TIERS[req])
    if force_cpu or vram_gib < 6.0:
        return dict(TIERS["3b"])
    if vram_gib >= 10.0:
        return dict(TIERS["14b"])
    return dict(TIERS["8b"])


def build_container_run_cmd(
    runtime: str,
    tier: Dict[str, Any],
    *,
    use_gpu: bool,
    port: int = DEFAULT_PORT,
    ctx: int = 4096,
    volume: str = DEFAULT_VOLUME,
    name: Optional[str] = None,
) -> List[str]:
    """Build the exact docker/podman run command for ghcr.io/aitherium/aithercore."""
    cname = name or container_name()
    image = GHCR_IMAGE_CUDA if use_gpu else GHCR_IMAGE_CPU
    cmd: List[str] = [
        runtime,
        "run",
        "-d",
        "--name",
        cname,
        "--restart",
        "unless-stopped",
        "-p",
        f"127.0.0.1:{int(port)}:8000",
        "-v",
        f"{volume}:/models",
        "-e",
        f"MODEL={tier['preset']}",
        "-e",
        f"CTX={int(ctx)}",
    ]
    if use_gpu:
        if runtime == "podman":
            cmd.extend(["--device", "nvidia.com/gpu=all"])
        else:
            cmd.extend(["--gpus", "all"])
    else:
        cmd.extend(["-e", "FORCE_CPU=1"])
    cmd.append(image)
    return cmd


def probe_health(port: int = DEFAULT_PORT, timeout: float = 3.0) -> Optional[Dict[str, Any]]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/health", timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return None


def smoke_test_completion(port: int = DEFAULT_PORT, model_alias: str = "aithercore-8b-mixed", timeout: float = 90.0) -> bool:
    payload = json.dumps({
        "model": model_alias,
        "messages": [{"role": "user", "content": "Reply with ONLY the word OK."}],
        "max_tokens": 8,
        "temperature": 0.0,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{int(port)}/v1/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            body = json.loads(resp.read().decode("utf-8"))
            choices = body.get("choices") or []
            return bool(choices and (choices[0].get("message") or {}).get("content"))
    except Exception:
        return False


def wire_awsh_and_adk_config(
    endpoint_v1: str,
    model_alias: str,
    *,
    aither_dir: Optional[Path] = None,
) -> Dict[str, str]:
    """Persist local AitherCore endpoint for both `adk` (~/.aither/config.json) and `awsh`."""
    root = aither_dir or (Path.home() / ".aither")
    root.mkdir(parents=True, exist_ok=True)

    cfg_path = root / "config.json"
    cfg: Dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except Exception:
            cfg = {}
    cfg.update({
        "setup_backend": "aithercore",
        "default_backend": "aithercore",
        "default_model": model_alias,
        "inference_url": endpoint_v1,
        "inference_model": model_alias,
    })
    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    env_path = root / "awsh-llm-resolved.env"
    env_lines = [
        "# Auto-generated by `adk aithercore up` — local sovereign AitherCore endpoint",
        f"OPENAI_BASE_URL={endpoint_v1}",
        "OPENAI_API_KEY=local",
        f"AITHER_LOCAL_MODEL={model_alias}",
        f"AITHER_INFERENCE_URL={endpoint_v1}",
    ]
    env_path.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    return {"config_json": str(cfg_path), "awsh_env": str(env_path)}


def start_aithercore_local(
    *,
    model: str = "auto",
    port: int = DEFAULT_PORT,
    ctx: int = 4096,
    force_cpu: bool = False,
    dry_run: bool = False,
    wait_s: int = 300,
) -> Dict[str, Any]:
    """Pull & start `ghcr.io/aitherium/aithercore`, verify live chat, and wire `awdk` + `awsh`."""
    rt = detect_container_runtime()
    if rt is None and not dry_run:
        return {
            "ok": False,
            "error": (
                "Neither Docker nor Podman is running. Install Docker Desktop (https://docker.com) "
                "or Podman, then re-run `adk aithercore up`."
            ),
        }
    rt_eff = rt or "docker"
    vram_gib = 0.0 if force_cpu else detect_nvidia_vram_gib()
    use_gpu = (not force_cpu) and (vram_gib >= 4.0)
    tier = select_aithercore_tier(vram_gib, model, force_cpu=not use_gpu)
    image = GHCR_IMAGE_CUDA if use_gpu else GHCR_IMAGE_CPU
    cname = container_name()
    run_cmd = build_container_run_cmd(rt_eff, tier, use_gpu=use_gpu, port=port, ctx=ctx, name=cname)
    endpoint = f"http://127.0.0.1:{int(port)}/v1"

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "runtime": rt_eff,
            "image": image,
            "vram_gib": vram_gib,
            "use_gpu": use_gpu,
            "tier": tier,
            "endpoint": endpoint,
            "pull_cmd": [rt_eff, "pull", image],
            "run_cmd": run_cmd,
        }

    print(f"  [1/4] Hardware: VRAM={vram_gib:.1f} GiB -> model={tier['preset']} ({tier['summary']})", flush=True)
    print(f"  [2/4] Pulling public image {image} via {rt_eff} (no login required)...", flush=True)
    pull_r = subprocess.run([rt_eff, "pull", image], check=False)
    if pull_r.returncode != 0:
        return {"ok": False, "error": f"`{rt_eff} pull {image}` failed (exit {pull_r.returncode})"}

    # Replace any stale container with the same managed name
    subprocess.run([rt_eff, "rm", "-f", cname], capture_output=True, text=True, check=False)

    print(f"  [3/4] Starting container `{cname}` on {endpoint} (downloading GGUF on first run)...", flush=True)
    start_r = subprocess.run(run_cmd, capture_output=True, text=True, check=False)
    if start_r.returncode != 0:
        return {"ok": False, "error": (start_r.stderr or start_r.stdout or "container start failed").strip()}

    print("  [4/4] Waiting for /health and live completion check...", flush=True)
    deadline = time.monotonic() + max(30, int(wait_s))
    health = None
    while time.monotonic() < deadline:
        health = probe_health(port=port)
        if health and health.get("ok"):
            break
        time.sleep(2)
    if not health or not health.get("ok"):
        return {
            "ok": False,
            "error": f"Container `{cname}` did not become healthy on :{port} within {wait_s}s. Check `{rt_eff} logs {cname}`.",
        }

    if not smoke_test_completion(port=port, model_alias=tier["alias"]):
        return {
            "ok": False,
            "error": f"Container `{cname}` passed /health but failed /v1/chat/completions smoke test.",
        }

    wired = wire_awsh_and_adk_config(endpoint, tier["alias"])
    return {
        "ok": True,
        "runtime": rt_eff,
        "container": cname,
        "image": image,
        "vram_gib": vram_gib,
        "use_gpu": use_gpu,
        "tier": tier,
        "endpoint": endpoint,
        "model": tier["alias"],
        "health": health,
        "wired": wired,
    }


def _launch_awsh(endpoint_v1: str, model_alias: str) -> int:
    awsh_bin = shutil.which("awsh")
    if not awsh_bin:
        print(
            "  `awsh` is not on PATH yet. Install with: curl -fsSL https://aitherium.com/install.sh | sh",
            file=sys.stderr,
        )
        return 1
    env = dict(os.environ)
    env["OPENAI_BASE_URL"] = endpoint_v1
    env["OPENAI_API_KEY"] = env.get("OPENAI_API_KEY") or "local"
    env["AITHER_LOCAL_MODEL"] = model_alias
    return subprocess.call([awsh_bin, "-m", model_alias], env=env)


def register_aithercore_subparsers(sub: argparse._SubParsersAction) -> None:
    """Register `adk aithercore` (and alias `adk local`) on the root `adk` parser."""
    p = sub.add_parser(
        "aithercore",
        aliases=["local"],
        help="Auto-setup & run AitherCore (3B/8B/14B) locally via Docker/Podman and drive it with awsh",
    )
    ac_sub = p.add_subparsers(dest="aithercore_cmd")

    up_p = ac_sub.add_parser("up", help="Pull ghcr.io/aitherium/aithercore, auto-pick 3B/8B/14B by VRAM, verify & wire awsh")
    up_p.add_argument("--model", default="auto", choices=["auto", *sorted(TIERS.keys())], help="AitherCore preset (default: auto by VRAM)")
    up_p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Localhost port (default: {DEFAULT_PORT})")
    up_p.add_argument("--ctx", type=int, default=4096, help="Context length (default: 4096)")
    up_p.add_argument("--cpu", action="store_true", help="Force CPU-only image (ghcr.io/aitherium/aithercore:cpu)")
    up_p.add_argument("--dry-run", action="store_true", help="Show detected hardware, image & commands without executing")
    up_p.add_argument("--chat", action="store_true", help="Drop straight into `awsh` once the model is healthy")
    up_p.add_argument("--json", action="store_true", help="Output JSON receipt")

    st_p = ac_sub.add_parser("status", help="Show local AitherCore container & /health status")
    st_p.add_argument("--port", type=int, default=DEFAULT_PORT)
    st_p.add_argument("--json", action="store_true")

    ac_sub.add_parser("down", help="Stop and remove the managed local AitherCore container")

    ch_p = ac_sub.add_parser("chat", help="Ensure local AitherCore is up and launch `awsh` wired to it")
    ch_p.add_argument("--model", default="auto", choices=["auto", *sorted(TIERS.keys())])
    ch_p.add_argument("--port", type=int, default=DEFAULT_PORT)
    ch_p.add_argument("--cpu", action="store_true")

    cart_p = ac_sub.add_parser("cartridge", help="List, resolve, or mount signed FP16 AitherCore LoRA cartridges")
    cart_sub = cart_p.add_subparsers(dest="cartridge_cmd")
    cl_p = cart_sub.add_parser("list", help="Show registered LoRA cartridges and local install status")
    cl_p.add_argument("--tier", default="14b", choices=["14b", "8b"])
    cl_p.add_argument("--json", action="store_true")
    cm_p = cart_sub.add_parser("mount", help="Register a cartridge in ~/.aither/aithercore-cartridges.json for awzeal/awsh")
    cm_p.add_argument("cartridge_id", choices=sorted(CARTRIDGE_CATALOG.keys()))
    cm_p.add_argument("--tier", default="14b", choices=["14b", "8b"])
    cm_p.add_argument("--json", action="store_true")
    cf_p = cart_sub.add_parser("for-pack", help="Resolve the matching LoRA cartridge for an adk pack or bundle")
    cf_p.add_argument("pack_id")

    pull_p = ac_sub.add_parser(
        "pull",
        help="Pull, verify (SHA-256 + awseal Ed25519), and register a tenant LoRA cartridge",
    )
    pull_p.add_argument("target", help="Cartridge target in <tenant>/<expert> format")
    pull_p.add_argument(
        "--spine",
        default=None,
        choices=["14b", "8b", "3b"],
        help="Optional Spine tier selector/filter",
    )
    pull_p.add_argument(
        "--mount",
        action="store_true",
        help="Mount cartridge in ~/.aither/aithercore-cartridges.json after verification",
    )
    pull_p.add_argument("--json", action="store_true", help="Output JSON receipt")
    pull_p.add_argument("--genesis-url", default=None, help="Genesis base URL override")
    pull_p.add_argument(
        "--out-dir",
        default=None,
        help=f"Cartridge storage root (default: {DEFAULT_CARTRIDGE_DIR})",
    )
    pull_p.add_argument(
        "--public-key",
        default=None,
        help="Expected Ed25519 public key hex (overrides AITHER_CARTRIDGE_PUBLIC_KEY)",
    )


def cmd_aithercore(args: argparse.Namespace) -> int:
    action = getattr(args, "aithercore_cmd", None) or "up"

    if action == "pull":
        try:
            out_dir = Path(args.out_dir) if getattr(args, "out_dir", None) else None
            res_p = pull_cartridge(
                args.target,
                spine=getattr(args, "spine", None),
                mount=bool(getattr(args, "mount", False)),
                genesis_url=getattr(args, "genesis_url", None),
                out_dir=out_dir,
                expect_public_key=getattr(args, "public_key", None),
            )
        except Exception as exc:
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        if getattr(args, "json", False):
            print(json.dumps(res_p, indent=2))
        else:
            mounted_tag = " [mounted]" if res_p.get("mounted") else ""
            print(f"Pulled & verified {res_p['target']} -> {res_p['path']}{mounted_tag}")
        return 0

    if action == "cartridge":
        sub_c = getattr(args, "cartridge_cmd", None) or "list"
        if sub_c == "for-pack":
            cid = cartridge_for_pack(args.pack_id)
            if cid:
                print(json.dumps({"pack_id": args.pack_id, "cartridge_id": cid, **CARTRIDGE_CATALOG[cid]}, indent=2))
                return 0
            print(f"No mapped LoRA cartridge for pack {args.pack_id!r}.")
            return 1
        if sub_c == "mount":
            res_m = register_mounted_cartridge(args.cartridge_id, tier=getattr(args, "tier", "14b"))
            if getattr(args, "json", False):
                print(json.dumps(res_m, indent=2))
            else:
                e = res_m["entry"]
                state = "INSTALLED" if e["installed"] else "PENDING_DOWNLOAD"
                print(f"Mounted {args.cartridge_id} ({e['alias']}) [{state}] -> {e['path']}")
            return 0
        rows = list_cartridge_status(tier=getattr(args, "tier", "14b"))
        if getattr(args, "json", False):
            print(json.dumps(rows, indent=2))
        else:
            for r in rows:
                st = f"INSTALLED ({r['bytes'] / (1024 * 1024):.1f} MiB)" if r["installed"] else "not installed"
                print(f"{r['id']:14s}  {r['alias']:24s}  {st:22s}  bundles={','.join(r['bundles'])}")
        return 0

    if action == "down":
        rt = detect_container_runtime()
        if not rt:
            print("No Docker/Podman runtime detected.")
            return 0
        cname = container_name()
        r = subprocess.run([rt, "rm", "-f", cname], capture_output=True, text=True, check=False)
        if r.returncode == 0:
            print(f"Stopped & removed `{cname}` (cached weights kept in volume `{DEFAULT_VOLUME}`).")
        else:
            print(f"Container `{cname}` was not running.")
        return 0

    if action == "status":
        port = getattr(args, "port", DEFAULT_PORT)
        h = probe_health(port=port)
        out = {
            "running": bool(h and h.get("ok")),
            "endpoint": f"http://127.0.0.1:{port}/v1",
            "health": h,
        }
        if getattr(args, "json", False):
            print(json.dumps(out, indent=2))
        elif out["running"]:
            print(f"AitherCore UP at {out['endpoint']} | model={h.get('model')} | gguf={h.get('gguf')}")
        else:
            print(f"AitherCore not responding on :{port}. Start with: adk aithercore up")
        return 0 if out["running"] else 1

    if action == "chat":
        port = getattr(args, "port", DEFAULT_PORT)
        h = probe_health(port=port)
        if h and h.get("ok"):
            model_alias = str(h.get("model") or "aithercore-8b-mixed")
            endpoint = f"http://127.0.0.1:{port}/v1"
            wire_awsh_and_adk_config(endpoint, model_alias)
            return _launch_awsh(endpoint, model_alias)
        res = start_aithercore_local(
            model=getattr(args, "model", "auto"),
            port=port,
            force_cpu=bool(getattr(args, "cpu", False)),
        )
        if not res.get("ok"):
            print(f"ERROR: {res.get('error')}", file=sys.stderr)
            return 1
        return _launch_awsh(res["endpoint"], res["model"])

    # action == "up"
    res = start_aithercore_local(
        model=getattr(args, "model", "auto"),
        port=getattr(args, "port", DEFAULT_PORT),
        ctx=getattr(args, "ctx", 4096),
        force_cpu=bool(getattr(args, "cpu", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if not res.get("ok"):
        print(f"ERROR: {res.get('error')}", file=sys.stderr)
        return 1

    if res.get("dry_run"):
        print(f"[DRY] Runtime:  {res['runtime']} (GPU={res['use_gpu']}, VRAM={res['vram_gib']:.1f} GiB)")
        print(f"[DRY] Image:    {res['image']}")
        print(f"[DRY] Model:    {res['tier']['preset']} -> {res['tier']['alias']} ({res['tier']['summary']})")
        print(f"[DRY] Pull cmd: {' '.join(res['pull_cmd'])}")
        print(f"[DRY] Run cmd:  {' '.join(res['run_cmd'])}")
        return 0

    print()
    print("=" * 64)
    print(f"  AitherCore Ready! ({res['model']} via {res['runtime']})")
    print("=" * 64)
    print(f"  OpenAI API:  {res['endpoint']}")
    print(f"  Image:       {res['image']}")
    print(f"  Wired:       {res['wired']['config_json']} & {res['wired']['awsh_env']}")
    print()
    print("  Drive it now with awsh:")
    print("    adk aithercore chat")
    print()

    if getattr(args, "chat", False):
        return _launch_awsh(res["endpoint"], res["model"])
    return 0
