"""AitherOS unified package manager (`awpack`) core engine.

Manages signed repository indexes, per-endpoint subscriptions & opt-in/opt-out
policies (e.g. customer notify/opt-in vs Aitherium fleet stage/apply), holds,
multi-kind upgrades (`os-image`, `service`, `ui`, `toolpack`), rollback, and
signed index publishing.

Repository index signing uses Ed25519 over canonical JSON matching
`awseal.seal.canonical` (`sort_keys=True, separators=(",", ":"), ensure_ascii=False`)
and verifies strictly fail-closed.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    import pwd
except ImportError:  # pragma: no cover - Windows
    pwd = None  # type: ignore[assignment]

import yaml

logger = logging.getLogger("adk.pack_manager")

SCHEMA_VERSION = 1
VALID_KINDS = (
    "os-image",
    "kernel",
    "engine",
    "model",
    "service",
    "brick",
    "ui",
    "toolpack",
    "skillpack",
    "agent",
    "stack",
    "bundle",
)
ATOMIC_SYMLINK_KINDS = ("model", "skillpack", "agent")
VALID_CHANNELS = ("stable", "beta", "canary", "pinned")
VALID_AUTO_APPLY = ("apply", "stage", "notify", "manual")

DEFAULT_SYSTEM_CONFIG = Path("/etc/aither/awpack.yaml")
DEFAULT_USER_CONFIG = Path.home() / ".config" / "aither" / "awpack.yaml"
DEFAULT_SYSTEM_STATE_DIR = Path("/var/lib/aither/awpack")
DEFAULT_USER_STATE_DIR = Path.home() / ".local" / "state" / "aither" / "awpack"
DEFAULT_COMMUNITY_REPO_ID = "aitherium-community"
DEFAULT_COMMUNITY_REPO_URL = "https://api.aitherium.com/v1/marketplace/community/awpack/repo-index.json"


def _default_user_config() -> Path:
    return Path.home() / ".config" / "aither" / "awpack.yaml"


def _default_user_state_dir() -> Path:
    return Path.home() / ".local" / "state" / "aither" / "awpack"


class AwpackError(RuntimeError):
    """Base error for awpack operations."""


class SignatureVerificationError(AwpackError):
    """Raised when a repo-index.json fails fail-closed Ed25519 verification."""


class DependencyError(AwpackError):
    """Raised when package dependency resolution fails (missing dep or cycle)."""


class EntitlementError(AwpackError):
    """Raised when downloading a paid/entitled artifact fails with HTTP 402/403."""

    def __init__(self, message: str, *, status_code: int = 403, listing_id: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.listing_id = listing_id


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_payload(index_dict: Dict[str, Any]) -> bytes:
    """Return canonical UTF-8 JSON bytes covered by the Ed25519 signature.

    Matches `awseal.seal.canonical`: all top-level fields except `signature`
    and `public_key`, serialized with sorted keys and compact separators.
    """
    payload = {
        k: v for k, v in index_dict.items()
        if k not in ("signature", "public_key")
    }
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def generate_signing_keypair() -> Tuple[str, str]:
    """Generate a fresh Ed25519 keypair as `(private_seed_hex, public_key_hex)`."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    priv_bytes = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_bytes = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return priv_bytes.hex(), pub_bytes.hex()


def sign_repo_index(index_dict: Dict[str, Any], private_key_hex: str) -> Dict[str, Any]:
    """Sign a repo-index dict with an Ed25519 32-byte raw private seed (hex)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    seed = bytes.fromhex(private_key_hex.strip())
    priv = Ed25519PrivateKey.from_private_bytes(seed)
    pub_hex = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()
    out = {k: v for k, v in index_dict.items() if k not in ("signature", "public_key")}
    sig = priv.sign(canonical_payload(out)).hex()
    out["public_key"] = pub_hex
    out["signature"] = sig
    return out


def verify_repo_index(
    index_dict: Any,
    *,
    trusted_public_keys: Optional[Sequence[str]] = None,
) -> Tuple[bool, str]:
    """Fail-closed Ed25519 verification of a repository index document.

    Never raises; returns `(ok, reason)`.
    """
    if not isinstance(index_dict, dict):
        return False, "index is not a JSON object"
    if index_dict.get("schema_version") != SCHEMA_VERSION:
        return False, f"unsupported schema_version: {index_dict.get('schema_version')!r}"

    pub_hex = str(index_dict.get("public_key") or "").strip().lower()
    sig_hex = str(index_dict.get("signature") or "").strip().lower()
    if not pub_hex or not sig_hex:
        return False, "missing public_key or signature (fail-closed)"

    if trusted_public_keys is not None:
        trusted = {str(k).strip().lower() for k in trusted_public_keys if str(k).strip()}
        if not trusted:
            return False, "no trusted public key configured for repository (fail-closed)"
        if pub_hex not in trusted:
            return False, f"public_key {pub_hex[:16]}... is not in trusted keys"

    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        return False, "cryptography package unavailable (fail-closed)"

    try:
        pub_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_hex))
        sig_bytes = bytes.fromhex(sig_hex)
        pub_key.verify(sig_bytes, canonical_payload(index_dict))
        return True, "verified"
    except InvalidSignature:
        return False, "invalid Ed25519 signature (index tampered or wrong key)"
    except Exception as exc:
        return False, f"signature verification error: {exc}"


def _version_key(version: str) -> Tuple[Any, ...]:
    """Natural comparable sort key for CalVer and SemVer strings."""
    tokens = re.split(r"([0-9]+)", str(version or "").strip())
    key: List[Any] = []
    for tok in tokens:
        if not tok:
            continue
        if tok.isdigit():
            key.append((0, int(tok)))
        else:
            key.append((1, tok.lower()))
    return tuple(key)


@dataclass
class RepoEntry:
    id: str
    url: str
    public_key: str = ""
    enabled: bool = True
    priority: int = 100
    auth: str = ""
    auth_header: str = ""

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "id": self.id,
            "url": self.url,
            "public_key": self.public_key,
            "enabled": bool(self.enabled),
            "priority": int(self.priority),
        }
        if self.auth:
            out["auth"] = self.auth
        if self.auth_header:
            out["auth_header"] = self.auth_header
        return out

    def to_public_dict(self) -> Dict[str, Any]:
        """Serialize for display/logging, redacting any inline header credential."""
        out = self.to_dict()
        if "auth_header" in out and ":" in out["auth_header"]:
            hdr_name = out["auth_header"].split(":", 1)[0].strip()
            out["auth_header"] = f"{hdr_name}: <redacted>"
        return out

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RepoEntry":
        return cls(
            id=str(data.get("id") or "").strip(),
            url=str(data.get("url") or "").strip(),
            public_key=str(data.get("public_key") or "").strip(),
            enabled=bool(data.get("enabled", True)),
            priority=int(data.get("priority", 100)),
            auth=str(data.get("auth") or "").strip(),
            auth_header=str(data.get("auth_header") or "").strip(),
        )


@dataclass
class HostHardware:
    arch: str
    cuda_arch: str = ""
    vram_gb: float = 0.0
    os_family: str = "linux"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "arch": self.arch,
            "cuda_arch": self.cuda_arch,
            "vram_gb": round(float(self.vram_gb), 2),
            "os_family": self.os_family,
        }


def _normalize_arch(raw: str) -> str:
    s = str(raw or "").strip().lower()
    if s in ("amd64", "x64", "x86_64"):
        return "x86_64"
    if s in ("arm64", "aarch64"):
        return "aarch64"
    return s


def _normalize_list(val: Any) -> List[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [val.strip()] if val.strip() else []
    if isinstance(val, (list, tuple, set)):
        return [str(x).strip() for x in val if str(x).strip()]
    return []


def detect_host_hardware(
    *,
    arch: Optional[str] = None,
    cuda_arch: Optional[str] = None,
    vram_gb: Optional[float] = None,
    os_family: Optional[str] = None,
) -> HostHardware:
    """Detect local host hardware (arch, CUDA sm_XX, VRAM GB, os_family) with explicit overrides."""
    det_arch = _normalize_arch(arch or os.environ.get("AWPACK_ARCH") or platform.machine())

    det_os = (os_family or os.environ.get("AWPACK_OS_FAMILY") or "").strip().lower()
    if not det_os:
        if Path("/run/ostree-booted").exists():
            det_os = "bootc"
        else:
            try:
                pv = Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
                det_os = "wsl2" if "microsoft" in pv else platform.system().lower()
            except Exception:
                det_os = platform.system().lower()

    det_cuda = (cuda_arch if cuda_arch is not None else os.environ.get("AWPACK_CUDA_ARCH", "")).strip().lower()
    det_vram: Optional[float] = vram_gb
    if det_vram is None:
        env_vram = os.environ.get("AWPACK_VRAM_GB", "").strip()
        if env_vram:
            try:
                det_vram = float(env_vram)
            except ValueError:
                det_vram = None

    if not det_cuda or det_vram is None:
        try:
            out = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=compute_cap,memory.total", "--format=csv,noheader,nounits"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            ).strip()
            if out:
                first = out.splitlines()[0]
                parts = [p.strip() for p in first.split(",")]
                if len(parts) >= 2:
                    if not det_cuda and parts[0]:
                        cap_digits = parts[0].replace(".", "")
                        if cap_digits.isdigit():
                            det_cuda = f"sm_{cap_digits}"
                    if det_vram is None:
                        det_vram = round(float(parts[1]) / 1024.0, 2)
        except Exception:
            pass

    return HostHardware(
        arch=det_arch,
        cuda_arch=det_cuda,
        vram_gb=float(det_vram or 0.0),
        os_family=det_os or "linux",
    )


def check_hardware_compatibility(pkg: "PackageEntry", hw: HostHardware) -> Tuple[bool, str]:
    """Check whether `pkg.constraints` are satisfied by `hw`."""
    c = pkg.constraints or {}
    if not isinstance(c, dict) or not c:
        return True, "compatible"

    arches = [_normalize_arch(a) for a in _normalize_list(c.get("arch"))]
    if arches and _normalize_arch(hw.arch) not in arches:
        return False, f"arch {hw.arch!r} not in {arches}"

    cuda_arches = [a.lower() for a in _normalize_list(c.get("cuda_arch"))]
    if cuda_arches and "any" not in cuda_arches:
        if not hw.cuda_arch:
            return False, f"requires cuda_arch in {cuda_arches} (no CUDA GPU detected)"
        if hw.cuda_arch.lower() not in cuda_arches:
            return False, f"cuda_arch {hw.cuda_arch!r} not in {cuda_arches}"

    min_vram = c.get("min_vram_gb")
    if min_vram is not None:
        try:
            req_vram = float(min_vram)
        except (TypeError, ValueError):
            req_vram = 0.0
        if req_vram > 0 and float(hw.vram_gb) < req_vram:
            return False, f"vram {hw.vram_gb:.1f}GB < min_vram_gb {req_vram:.1f}GB"

    os_fams = [o.lower() for o in _normalize_list(c.get("os_family"))]
    if os_fams:
        host_os = hw.os_family.lower()
        ok_os = (host_os in os_fams) or ("linux" in os_fams and host_os in ("linux", "bootc", "wsl2"))
        if not ok_os:
            return False, f"os_family {hw.os_family!r} not in {os_fams}"

    return True, "compatible"


def _parse_req(req: str) -> Tuple[Optional[str], str]:
    s = str(req or "").strip()
    if ":" in s:
        k, n = s.split(":", 1)
        if k.strip() in VALID_KINDS:
            return k.strip(), n.strip()
    return None, s


def resolve_dependencies(
    roots: Sequence["PackageEntry"],
    catalog: Dict[str, "PackageEntry"],
) -> List["PackageEntry"]:
    """Resolve `requires` transitively in topological dependency-first order.

    Fails closed (raises `DependencyError`) on missing dependencies, kind
    mismatches, or circular dependency graphs.
    """
    state: Dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=visited
    order: List["PackageEntry"] = []
    stack: List[str] = []

    def _visit(pkg: "PackageEntry") -> None:
        st = state.get(pkg.name, 0)
        if st == 2:
            return
        if st == 1:
            idx = stack.index(pkg.name) if pkg.name in stack else 0
            cycle = stack[idx:] + [pkg.name]
            raise DependencyError(f"circular dependency detected: {' -> '.join(cycle)}")
        state[pkg.name] = 1
        stack.append(pkg.name)
        for req in pkg.requires:
            req_kind, req_name = _parse_req(req)
            dep = catalog.get(req_name)
            if dep is None:
                raise DependencyError(f"missing required dependency {req!r} for {pkg.kind}:{pkg.name}")
            if req_kind and dep.kind != req_kind:
                raise DependencyError(
                    f"dependency {req!r} for {pkg.kind}:{pkg.name} resolved to kind {dep.kind!r}, expected {req_kind!r}"
                )
            _visit(dep)
        stack.pop()
        state[pkg.name] = 2
        order.append(pkg)

    for r in roots:
        _visit(r)
    return order


def atomic_symlink_swap(link_path: Path, target_path: Path) -> None:
    """Atomically point `link_path` symlink to `target_path` via temp link + os.replace."""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}"
    if tmp_link.is_symlink() or tmp_link.exists():
        tmp_link.unlink()
    os.symlink(str(target_path), str(tmp_link))
    os.replace(str(tmp_link), str(link_path))


# ---------------------------------------------------------------------------
# Pluggable Per-Kind Install Executors (P2)
# ---------------------------------------------------------------------------

CommandRunner = Callable[[List[str]], Tuple[int, str]]


def _default_cmd_runner(argv: List[str]) -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=600,
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except FileNotFoundError as exc:
        return 127, f"{argv[0]}: not found ({exc})"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out"


def _normalize_sha256(value: str) -> str:
    s = (value or "").strip().lower()
    if s.startswith("sha256:"):
        s = s[len("sha256:"):]
    return s


def _resolve_aither_bearer_token() -> str:
    """Resolve an Aitherium bearer token from env or ``~/.aither/auth.json``.

    Never logs or returns tokens into persisted state.
    """
    for env_name in ("AITHER_API_KEY", "AITHERIUM_API_KEY"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val

    auth_file = Path.home() / ".aither" / "auth.json"
    if not auth_file.is_file():
        return ""
    try:
        raw = json.loads(auth_file.read_text(encoding="utf-8"))
    except Exception:
        return ""
    if not isinstance(raw, dict):
        return ""

    # Standard AuthStore schema: {"version": 1, "active_profile": "...", "profiles": {...}}
    profiles = raw.get("profiles")
    if isinstance(profiles, dict):
        active = str(raw.get("active_profile") or "").strip()
        order: List[str] = []
        if active and active in profiles:
            order.append(active)
        for pname in profiles:
            if pname not in order:
                order.append(pname)
        for pname in order:
            prof = profiles.get(pname)
            if not isinstance(prof, dict):
                continue
            for key in ("access_token", "token", "api_key"):
                tok = str(prof.get(key) or "").strip()
                if tok:
                    return tok

    # Flat fallback schema: {"access_token": "..."} / {"token": "..."} / {"api_key": "..."}
    for key in ("access_token", "token", "api_key"):
        tok = str(raw.get(key) or "").strip()
        if tok:
            return tok
    return ""


def _build_request_headers(
    url: str,
    *,
    auth: str = "",
    auth_header: str = "",
    requires_entitlement: bool = False,
) -> Dict[str, str]:
    """Build HTTP request headers for a repo index or artifact fetch.

    Enforces HTTPS (or loopback HTTP for local tests) before attaching credentials,
    and never logs credential values.
    """
    headers: Dict[str, str] = {"User-Agent": "awpack/1.0"}
    auth_mode = str(auth or "").strip()
    hdr_cfg = str(auth_header or "").strip()
    needs_auth = bool(auth_mode or hdr_cfg or requires_entitlement)
    if not needs_auth:
        return headers

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return headers

    host = (parsed.hostname or "").lower()
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    if parsed.scheme == "http" and not is_loopback:
        raise AwpackError(
            f"refusing to send authentication credentials over non-HTTPS URL: "
            f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        )

    if hdr_cfg:
        if ":" in hdr_cfg:
            h_name, h_val = hdr_cfg.split(":", 1)
            h_name = h_name.strip()
            h_val = h_val.strip()
            if h_name and h_val:
                headers[h_name] = h_val
            return headers
        tok = _resolve_aither_bearer_token()
        if tok:
            headers[hdr_cfg] = f"Bearer {tok}" if hdr_cfg.lower() == "authorization" else tok
        return headers

    if auth_mode.lower() in ("aither", "bearer") or requires_entitlement:
        tok = _resolve_aither_bearer_token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
    return headers


def _raise_http_fetch_error(exc: urllib.error.HTTPError, *, url: str, listing_id: str = "") -> None:
    """Translate HTTP 401/402/403 into actionable errors without ever leaking tokens."""
    code = int(getattr(exc, "code", 0) or 0)
    parsed = urllib.parse.urlparse(url)
    safe_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}" if parsed.scheme else url
    target_id = str(listing_id or "").strip() or "<listing-id>"
    if code in (402, 403):
        raise EntitlementError(
            f"entitlement required (HTTP {code}) for {target_id}: "
            f"purchase access with `adk pack buy {target_id}` "
            f"(or sign in with `adk login` / set AITHER_API_KEY).",
            status_code=code,
            listing_id=str(listing_id or "").strip(),
        ) from None
    if code == 401:
        raise AwpackError(
            f"authentication required (HTTP 401) for {safe_url}: "
            f"sign in with `adk login` or set AITHER_API_KEY."
        ) from None


def _download_and_verify(
    urls: Sequence[str],
    expected_sha256: str,
    dest_file: Path,
    timeout: float = 120.0,
    *,
    auth: str = "",
    auth_header: str = "",
    requires_entitlement: bool = False,
    listing_id: str = "",
) -> Tuple[Path, str, str]:
    """Download an artifact from the first reachable URL in ``urls`` and verify SHA-256 fail-closed."""
    expected = _normalize_sha256(expected_sha256)
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    errors: List[str] = []

    for url in urls:
        if not url:
            continue
        tmp_file = dest_file.parent / f".{dest_file.name}.tmp.{os.getpid()}"
        try:
            parsed = urllib.parse.urlparse(url)
            hasher = hashlib.sha256()
            if parsed.scheme == "file":
                src = Path(urllib.request.url2pathname(parsed.path))
                if not src.is_file():
                    raise FileNotFoundError(f"local artifact not found: {src}")
                with src.open("rb") as fin, tmp_file.open("wb") as fout:
                    while True:
                        chunk = fin.read(65536)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        fout.write(chunk)
            elif parsed.scheme in ("http", "https"):
                headers = _build_request_headers(
                    url,
                    auth=auth,
                    auth_header=auth_header,
                    requires_entitlement=requires_entitlement,
                )
                req = urllib.request.Request(url, headers=headers)
                try:
                    with (
                        urllib.request.urlopen(req, timeout=timeout) as resp,
                        tmp_file.open("wb") as fout,
                    ):
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            hasher.update(chunk)
                            fout.write(chunk)
                except urllib.error.HTTPError as http_exc:
                    tmp_file.unlink(missing_ok=True)
                    _raise_http_fetch_error(http_exc, url=url, listing_id=listing_id)
                    raise
            else:
                src = Path(url)
                if not src.is_file():
                    raise FileNotFoundError(f"artifact path not found: {src}")
                with src.open("rb") as fin, tmp_file.open("wb") as fout:
                    while True:
                        chunk = fin.read(65536)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        fout.write(chunk)

            actual = hasher.hexdigest()
            if expected and actual != expected:
                tmp_file.unlink(missing_ok=True)
                raise AwpackError(
                    f"sha256 mismatch for {url}: expected {expected}, got {actual}"
                )
            os.replace(str(tmp_file), str(dest_file))
            return dest_file, actual, url
        except AwpackError:
            raise
        except Exception as exc:
            tmp_file.unlink(missing_ok=True)
            errors.append(f"{url}: {exc}")

    raise AwpackError(f"failed to fetch artifact from all URLs: {'; '.join(errors)}")


def _run_checked(cmd_runner: CommandRunner, argv: List[str]) -> Dict[str, Any]:
    rc, output = cmd_runner(argv)
    if rc != 0:
        raise AwpackError(f"command failed (rc={rc}): {' '.join(argv)}: {output.strip()[:300]}")
    return {"argv": argv, "rc": rc, "output": output.strip()[:400]}


def _exec_os_image(
    item: Dict[str, Any],
    mode: str,
    *,
    state_dir: Path,
    cmd_runner: CommandRunner,
    post_verify: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
) -> Dict[str, Any]:
    meta = item.get("metadata") or {}
    if meta.get("use_awnix_update"):
        argv = ["/usr/libexec/awnix/awnix-update", "check", "--force"]
    else:
        argv = ["bootc", "switch", str(item["artifact"])]
    res = _run_checked(cmd_runner, argv)
    return {"executor": "os-image", "commands": [res]}


def _exec_kernel(
    item: Dict[str, Any],
    mode: str,
    *,
    state_dir: Path,
    cmd_runner: CommandRunner,
    post_verify: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
) -> Dict[str, Any]:
    res = _run_checked(cmd_runner, ["bootc", "switch", str(item["artifact"])])
    return {"executor": "kernel", "commands": [res]}


def _exec_service(
    item: Dict[str, Any],
    mode: str,
    *,
    state_dir: Path,
    cmd_runner: CommandRunner,
    post_verify: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
) -> Dict[str, Any]:
    cmds: List[Dict[str, Any]] = []
    cmds.append(_run_checked(cmd_runner, ["podman", "pull", str(item["artifact"])]))
    if mode == "apply":
        meta = item.get("metadata") or {}
        units = list(meta.get("restart_units") or [])
        if not units and meta.get("unit"):
            units = [str(meta["unit"])]
        for unit in units:
            cmds.append(_run_checked(cmd_runner, ["systemctl", "restart", str(unit)]))
    return {"executor": "service", "commands": cmds}


def _exec_brick(
    item: Dict[str, Any],
    mode: str,
    *,
    state_dir: Path,
    cmd_runner: CommandRunner,
    post_verify: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
) -> Dict[str, Any]:
    meta = item.get("metadata") or {}
    if meta.get("installer") == "uv":
        argv = ["uv", "pip", "install", "--upgrade", str(item["artifact"])]
    else:
        argv = [sys.executable, "-m", "pip", "install", "--upgrade", str(item["artifact"])]
    res = _run_checked(cmd_runner, argv)
    return {"executor": "brick", "commands": [res]}


UI_BUNDLE_MANIFEST = "bundle-manifest.json"
UI_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".awpack")
UI_TEXT_SUFFIXES = frozenset({
    "", ".py", ".sh", ".service", ".timer", ".desktop", ".html", ".css",
    ".js", ".svg", ".json", ".jsonc", ".yaml", ".yml", ".md", ".txt",
    ".conf", ".rules", ".link", ".toml", ".ini",
})
UI_GROUP_TARGETS: Dict[str, Tuple[str, int]] = {
    "bin": (".local/bin", 0o755),
    "systemd-user": (".config/systemd/user", 0o644),
    "waybar": (".config/waybar", 0o644),
    "hypr": (".config/hypr", 0o644),
    "hypr-conf.d": (".config/hypr/conf.d", 0o644),
    "environment.d": (".config/environment.d", 0o644),
    "tokens": (".config/awnix/tokens", 0o644),
    "applications": (".local/share/applications", 0o644),
    "aitherone-ui": (".local/share/aitherone/ui", 0o644),
    "config": (".config", 0o644),
}
UI_DEFAULT_RESTART_TRIGGERS: Dict[str, List[str]] = {
    "aither-one.service": ["awnix-aitherone-server", "aither-one.service"],
    "awnix-mission-control.service": [
        "awnix-mission-control-server",
        "awnix-mission-control.service",
        "awnix_studio_native.py",
        "awnix_sso.py",
        "dreams_sense_viewer.py",
        "a2a_mesh.py",
        "cognitive_console.py",
    ],
    "awnix-strata-files.service": ["awnix-strata-server"],
    "aither-nexus.service": ["awnix-nexus-server", "aither-nexus.service"],
    "awnix-fairy-voice.service": ["awnix-fairy-voice", "awnix_vision_predict.py"],
    "aither-desktop.service": [
        "aither-desktop",
        "aither-desktop.service",
        "awnix-bars-sync",
        "awnix-layout-mode",
        "awnix-shell-mode",
        "awnix-window-strip",
        "awnix_sso.py",
        "themes_12.json",
    ],
    "awnix-desktop-canvas.service": ["awnix-desktop-canvas"],
    "aither-execd.service": ["awnix-execd", "aither-execd.service"],
    "awnix-clipboard-images.service": ["awnix-clipboard", "awnix-clipboard-images.service"],
    "awnix-contextd.service": ["awnix-contextd", "awnix-contextd.service", "awnix_vision_predict.py"],
    "awnix-control-center.service": ["awnix-control-center", "awnix-control-center.service"],
    "awnix-gestures.service": ["awnix-gestures", "awnix-gestures.service"],
    "awnix-idle.service": ["awnix-power", "awnix-idle.service"],
    "awnix-power-guard.service": ["awnix-power", "awnix-power-guard.service"],
    "awnix-palette.service": ["awnix-palette", "awnix-palette.service"],
    "awnix-radial.service": ["awnix-radial", "awnix-radial.service"],
    "awnix-right-handle.service": ["awnix-shell-mode", "awnix-right-handle.service"],
    "awnix-snapshot.service": ["awnix-snapshot", "awnix-snapshot.service"],
    "awnix-window-fx.service": ["awnix-window-fx", "awnix-window-fx.service"],
    "awnix-waybar-top.service": [
        "waybar.jsonc",
        "waybar.css",
        "waybar-unified.jsonc",
        "waybar-unified.css",
        "awnix-waybar-top.service",
        "awnix-bars-sync",
        "awnix-shell-mode",
        "themes_12.json",
    ],
    "awnix-taskbar-top.service": [
        "waybar-taskbar.jsonc",
        "waybar-taskbar.css",
        "awnix-taskbar-top.service",
    ],
}
_UI_SYSTEM_ONLY_FILES = frozenset({
    "50-awnix-wol.link",
    "60-awnix-power.conf",
    "60-awnix-sleep.conf",
    "99-awnix-gestures-input.rules",
    "awzeal-v2-5070.service",
})


def _normalize_ui_bytes(data: bytes, path: Path) -> bytes:
    if b"\x00" not in data and path.suffix.lower() in UI_TEXT_SUFFIXES:
        return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return data


def _safe_extract_tar(archive_path: Path, dest_dir: Path) -> None:
    """Fail-closed tar.gz/.awpack extraction refusing symlinks, hardlinks, devices, and traversal."""
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, mode="r:*") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                raise AwpackError(f"refusing symlink/hardlink in archive: {member.name}")
            if member.isdev() or member.isfifo():
                raise AwpackError(f"refusing special device entry in archive: {member.name}")
            if "\\" in member.name or "\x00" in member.name:
                raise AwpackError(f"refusing unsafe path in archive: {member.name}")
            norm = Path(member.name)
            if norm.is_absolute() or ".." in norm.parts:
                raise AwpackError(f"refusing unsafe path in archive: {member.name}")
            target = (dest_resolved / norm).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise AwpackError(f"archive member escapes destination: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    raise AwpackError(f"unreadable file in archive: {member.name}")
                target.write_bytes(src.read())


def _safe_extract_zip(archive_path: Path, dest_dir: Path) -> None:
    """Fail-closed zip extraction refusing symlinks and path traversal."""
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(archive_path, mode="r") as zf:
        for info in zf.infolist():
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise AwpackError(f"refusing symlink in zip archive: {info.filename}")
            if "\\" in info.filename:
                raise AwpackError(f"refusing unsafe path in archive: {info.filename}")
            norm = Path(info.filename)
            if norm.is_absolute() or ".." in norm.parts:
                raise AwpackError(f"refusing unsafe path in archive: {info.filename}")
            target = (dest_resolved / norm).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise AwpackError(f"archive member escapes destination: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(info.filename))


def _safe_extract_archive(archive_path: Path, dest_dir: Path) -> None:
    """Safely extract a tar/tgz/awpack or zip archive into ``dest_dir``."""
    if tarfile.is_tarfile(archive_path):
        _safe_extract_tar(archive_path, dest_dir)
        return
    if zipfile.is_zipfile(archive_path):
        _safe_extract_zip(archive_path, dest_dir)
        return
    raise AwpackError(f"unsupported archive format: {archive_path.name}")


def _atomic_write_owned(
    dest: Path,
    data: bytes,
    mode: int,
    *,
    uid: Optional[int] = None,
    gid: Optional[int] = None,
) -> None:
    """Atomically write ``data`` to ``dest`` with exact mode and optional uid/gid ownership."""
    created_parents: List[Path] = []
    cur = dest.parent
    while not cur.exists() and cur != cur.parent:
        created_parents.append(cur)
        cur = cur.parent
    dest.parent.mkdir(parents=True, exist_ok=True)
    if uid is not None and gid is not None and hasattr(os, "geteuid") and os.geteuid() == 0:
        for p in reversed(created_parents):
            try:
                os.chown(p, uid, gid)
            except OSError:
                pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        if uid is not None and gid is not None and hasattr(os, "geteuid") and os.geteuid() == 0:
            try:
                os.chown(tmp_path, uid, gid)
            except OSError:
                pass
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _collect_ui_source_entries(source_dir: Path) -> List[Tuple[str, str, Path, int]]:
    """Collect ``(group, rel_posix, src_path, mode)`` entries from an ``aitheros-ui`` tree."""
    root = source_dir / "desktop" / "linux" if (source_dir / "desktop" / "linux").is_dir() else source_dir
    if not root.is_dir():
        raise AwpackError(f"UI bundle source directory not found: {root}")

    entries: List[Tuple[str, str, Path, int]] = []
    for p in sorted(root.iterdir(), key=lambda x: x.name):
        name = p.name
        if name.startswith(".") or name in ("tests", "__pycache__"):
            continue
        if p.is_file():
            if name in _UI_SYSTEM_ONLY_FILES or name.endswith((".pyc", ".pyo", ".md")):
                continue
            if name.endswith((".service", ".timer")):
                entries.append(("systemd-user", name, p, 0o644))
            elif name.endswith(".desktop"):
                entries.append(("applications", name, p, 0o644))
            elif name.startswith("waybar") and name.endswith((".jsonc", ".css")):
                entries.append(("waybar", name, p, 0o644))
            elif name == "awnix-user.conf":
                entries.append(("hypr", name, p, 0o644))
            elif name == "chromium-flags.conf":
                entries.append(("config", name, p, 0o644))
            elif p.suffix in ("", ".py", ".sh"):
                entries.append(("bin", name, p, 0o755))
        elif p.is_dir():
            if name == "voice_room":
                for sub in sorted(p.iterdir(), key=lambda x: x.name):
                    if sub.is_file() and not sub.name.startswith(".") and sub.suffix == ".py":
                        entries.append(("bin", f"voice_room/{sub.name}", sub, 0o755))
            elif name in ("hypr-conf.d", "environment.d", "tokens", "aitherone-ui"):
                for sub in sorted(p.rglob("*"), key=lambda x: x.as_posix()):
                    if sub.is_file() and not sub.name.startswith(".") and "__pycache__" not in sub.parts:
                        rel = sub.relative_to(p).as_posix()
                        entries.append((name, rel, sub, 0o644))

    if not entries:
        raise AwpackError(f"no UI deliverables found under {root}")
    return entries


def build_ui_bundle(
    source_dir: Path,
    output_dir: Path,
    *,
    name: str = "aitheros-ui",
    version: str,
    git_rev: str = "",
    signing_key_hex: str = "",
) -> Dict[str, Any]:
    """Build a reproducible, LF-normalized, SHA-256 (+ optional Ed25519) ``kind:ui`` bundle."""
    ver = str(version or "").strip()
    if not ver:
        raise AwpackError("version is required to build a UI bundle")
    src_root = Path(source_dir).expanduser().resolve()
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    collected = _collect_ui_source_entries(src_root)
    top_dir = f"{name}-{ver}"
    tar_path = out_dir / f"{name}-{ver}.tar.gz"

    manifest_files: List[Dict[str, Any]] = []
    archive_blobs: List[Tuple[str, bytes, int]] = []
    for group, rel, src_file, mode in collected:
        raw = _normalize_ui_bytes(src_file.read_bytes(), src_file)
        digest = hashlib.sha256(raw).hexdigest()
        arc = f"{top_dir}/{group}/{rel}"
        archive_blobs.append((arc, raw, mode))
        manifest_files.append({
            "arc": f"{group}/{rel}",
            "group": group,
            "rel": rel,
            "mode": f"{mode:04o}",
            "sha256": digest,
            "size_bytes": len(raw),
        })

    manifest_doc = {
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "kind": "ui",
        "version": ver,
        "git_rev": str(git_rev or "").strip(),
        "files": manifest_files,
        "restart_triggers": UI_DEFAULT_RESTART_TRIGGERS,
    }
    manifest_bytes = (json.dumps(manifest_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
    archive_blobs.insert(0, (f"{top_dir}/{UI_BUNDLE_MANIFEST}", manifest_bytes, 0o644))
    archive_blobs.sort(key=lambda row: row[0])

    # Reproducible gzip + PAX tar (zero mtime/uid/gid)
    buf = io.BytesIO()
    import gzip as _gzip

    with _gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for arc_name, blob, mode in archive_blobs:
                ti = tarfile.TarInfo(name=arc_name)
                ti.size = len(blob)
                ti.mode = mode
                ti.mtime = 0
                ti.uid = 0
                ti.gid = 0
                ti.uname = "root"
                ti.gname = "root"
                tf.addfile(ti, io.BytesIO(blob))

    tar_bytes = buf.getvalue()
    tar_path.write_bytes(tar_bytes)
    tar_sha = hashlib.sha256(tar_bytes).hexdigest()
    sha_path = out_dir / f"{tar_path.name}.sha256"
    sha_path.write_text(f"{tar_sha}  {tar_path.name}\n", encoding="utf-8", newline="\n")

    result: Dict[str, Any] = {
        "ok": True,
        "name": name,
        "kind": "ui",
        "version": ver,
        "git_rev": str(git_rev or "").strip(),
        "tarball_path": str(tar_path),
        "sha256_path": str(sha_path),
        "sha256": tar_sha,
        "size_bytes": len(tar_bytes),
        "files_count": len(manifest_files),
        "restart_units": sorted(UI_DEFAULT_RESTART_TRIGGERS.keys()),
        "bundle_signed": False,
        "public_key": "",
    }

    seed_hex = str(signing_key_hex or "").strip()
    if seed_hex:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        priv = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(seed_hex))
        pub_hex = priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        ).hex()
        sig_hex = priv.sign(tar_bytes).hex()
        sig_path = out_dir / f"{tar_path.name}.sig"
        pub_path = out_dir / f"{tar_path.name}.pub"
        sig_path.write_text(sig_hex + "\n", encoding="utf-8", newline="\n")
        pub_path.write_text(pub_hex + "\n", encoding="utf-8", newline="\n")
        result["bundle_signed"] = True
        result["sig_path"] = str(sig_path)
        result["pub_path"] = str(pub_path)
        result["public_key"] = pub_hex

    return result


def _discover_desktop_homes(meta: Dict[str, Any]) -> List[Tuple[Path, Optional[int], Optional[int], str]]:
    """Return ``(home_path, uid, gid, username)`` targets for a ``kind:ui`` installation."""
    explicit = meta.get("target_homes")
    if isinstance(explicit, (list, tuple)) and explicit:
        out: List[Tuple[Path, Optional[int], Optional[int], str]] = []
        for raw in explicit:
            hp = Path(str(raw)).expanduser()
            uid = gid = None
            uname = hp.name
            if pwd is not None:
                for pw in pwd.getpwall():
                    if Path(pw.pw_dir) == hp:
                        uid, gid, uname = pw.pw_uid, pw.pw_gid, pw.pw_name
                        break
            out.append((hp, uid, gid, uname))
        return out

    env_homes = os.environ.get("AWPACK_UI_HOMES", "").strip()
    if env_homes:
        sep = "," if "," in env_homes else ":"
        return _discover_desktop_homes({"target_homes": [x.strip() for x in env_homes.split(sep) if x.strip()]})

    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    if not is_root:
        hp = Path.home().expanduser()
        uid = os.getuid() if hasattr(os, "getuid") else None
        gid = os.getgid() if hasattr(os, "getgid") else None
        return [(hp, uid, gid, os.environ.get("USER") or hp.name)]

    discovered: List[Tuple[Path, Optional[int], Optional[int], str]] = []
    if pwd is not None:
        for pw in sorted(pwd.getpwall(), key=lambda x: x.pw_uid):
            if pw.pw_uid < 1000 or pw.pw_uid == 65534:
                continue
            hp = Path(pw.pw_dir)
            if not hp.is_dir():
                continue
            if str(hp).startswith("/home/") and ((hp / ".config").is_dir() or (hp / ".local").is_dir()):
                discovered.append((hp, pw.pw_uid, pw.pw_gid, pw.pw_name))
    if discovered:
        return discovered
    hp = Path.home().expanduser()
    return [(hp, 0, 0, "root")]


def _run_user_session_cmd(
    cmd_runner: CommandRunner,
    argv: List[str],
    *,
    uid: Optional[int],
    username: str,
    extra_env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str]:
    """Run a user-session command (``systemctl --user`` / ``hyprctl``), hopping via ``runuser`` if root."""
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    env_pairs: List[str] = []
    if uid is not None:
        runtime_dir = f"/run/user/{uid}"
        env_pairs.append(f"XDG_RUNTIME_DIR={runtime_dir}")
        bus = Path(runtime_dir) / "bus"
        if bus.exists():
            env_pairs.append(f"DBUS_SESSION_BUS_ADDRESS=unix:path={bus}")
    for k, v in (extra_env or {}).items():
        env_pairs.append(f"{k}={v}")

    if is_root and uid is not None and uid != 0 and username:
        full_argv = ["runuser", "-u", username, "--", "env", *env_pairs, *argv]
        return cmd_runner(full_argv)
    if env_pairs:
        return cmd_runner(["env", *env_pairs, *argv])
    return cmd_runner(argv)


def _find_hyprland_sig(uid: Optional[int]) -> str:
    if uid is None:
        return os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    hypr_dir = Path(f"/run/user/{uid}/hypr")
    if not hypr_dir.is_dir():
        return ""
    for child in sorted(hypr_dir.iterdir()):
        if child.is_dir() and (child / ".socket.sock").exists():
            return child.name
    return ""


def _reload_ui_services_for_user(
    cmd_runner: CommandRunner,
    *,
    uid: Optional[int],
    username: str,
    changed_names: set[str],
    systemd_changed: bool,
    hypr_changed: bool,
    restart_triggers: Dict[str, List[str]],
    fallback_units: Sequence[str],
) -> List[str]:
    reloaded: List[str] = []
    if not changed_names and not systemd_changed and not hypr_changed:
        return reloaded

    bus_present = uid is None or Path(f"/run/user/{uid}/bus").exists()
    # Allow injected test cmd_runners to observe commands even without a real /run/user/<uid>/bus
    using_default_runner = cmd_runner is _default_cmd_runner
    if using_default_runner and not bus_present:
        return reloaded

    if systemd_changed:
        rc, _ = _run_user_session_cmd(
            cmd_runner, ["systemctl", "--user", "daemon-reload"], uid=uid, username=username
        )
        if rc == 0:
            reloaded.append("daemon-reload")

    units_to_check: List[str] = []
    for unit_name, triggers in restart_triggers.items():
        if changed_names & set(triggers):
            units_to_check.append(unit_name)
    if not units_to_check and fallback_units:
        units_to_check = [str(u) for u in fallback_units if str(u).strip()]

    for unit_name in dict.fromkeys(units_to_check):
        rc_a, out_a = _run_user_session_cmd(
            cmd_runner, ["systemctl", "--user", "is-active", unit_name], uid=uid, username=username
        )
        if rc_a == 0 and (out_a.strip() == "active" or not using_default_runner):
            rc_r, _ = _run_user_session_cmd(
                cmd_runner, ["systemctl", "--user", "restart", unit_name], uid=uid, username=username
            )
            if rc_r == 0:
                reloaded.append(unit_name)

    if hypr_changed:
        sig = _find_hyprland_sig(uid)
        if sig or not using_default_runner:
            extra = {"HYPRLAND_INSTANCE_SIGNATURE": sig} if sig else None
            rc_h, _ = _run_user_session_cmd(
                cmd_runner, ["hyprctl", "reload"], uid=uid, username=username, extra_env=extra
            )
            if rc_h == 0:
                reloaded.append("hyprctl:reload")

    return reloaded


def _rollback_ui_snapshot(
    snapshot_dir: Path,
    *,
    cmd_runner: CommandRunner,
    restart_triggers: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    """Restore files captured in ``snapshot_dir`` before a ``kind:ui`` upgrade."""
    meta_file = snapshot_dir / "snapshot-meta.json"
    if not meta_file.is_file():
        return {"restored_files": [], "removed_files": [], "reloaded_units": []}
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    restored_files: List[str] = []
    removed_files: List[str] = []
    reloaded_all: List[str] = []
    triggers = restart_triggers or UI_DEFAULT_RESTART_TRIGGERS

    for user_rec in meta.get("users") or []:
        uid = user_rec.get("uid")
        gid = user_rec.get("gid")
        username = str(user_rec.get("username") or "")
        changed_names: set[str] = set()
        systemd_changed = False
        hypr_changed = False

        for frec in user_rec.get("files") or []:
            dst = Path(frec["dst"])
            group = str(frec.get("group") or "")
            if frec.get("existed"):
                backup = snapshot_dir / frec["backup_rel"]
                if backup.is_file():
                    mode = int(frec.get("mode", 0o644))
                    _atomic_write_owned(dst, backup.read_bytes(), mode, uid=uid, gid=gid)
                    restored_files.append(str(dst))
                    changed_names.add(dst.name)
            else:
                if dst.is_file():
                    dst.unlink(missing_ok=True)
                    removed_files.append(str(dst))
                    changed_names.add(dst.name)
            if group == "systemd-user":
                systemd_changed = True
            if group in ("hypr", "hypr-conf.d"):
                hypr_changed = True

        reloaded_all.extend(
            _reload_ui_services_for_user(
                cmd_runner,
                uid=uid,
                username=username,
                changed_names=changed_names,
                systemd_changed=systemd_changed,
                hypr_changed=hypr_changed,
                restart_triggers=triggers,
                fallback_units=[],
            )
        )

    return {
        "restored_files": restored_files,
        "removed_files": removed_files,
        "reloaded_units": reloaded_all,
    }


def _exec_ui(
    item: Dict[str, Any],
    mode: str,
    *,
    state_dir: Path,
    cmd_runner: CommandRunner,
    post_verify: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
) -> Dict[str, Any]:
    """Download, SHA-256 verify, extract, atomically install, and reload a ``kind:ui`` desktop bundle.

    Falls back cleanly to ``_exec_bundle`` for non-archive artifacts so legacy
    symlink-based UI entries remain 100% compatible.
    """
    name = str(item["name"])
    version = str(item["target_version"])
    meta = item.get("metadata") or {}
    marker = str(meta.get("dev_override_marker") or ".dev-override")

    target_str = str(meta.get("symlink_path") or meta.get("target_path") or "").strip()
    target_path = Path(target_str).expanduser() if target_str else None
    if target_path is not None and ((target_path / marker).exists() or (target_path.parent / marker).exists()):
        return {
            "executor": "ui",
            "skipped": True,
            "reason": f"dev-override marker ({marker}) present at {target_path}",
        }

    urls = list(item.get("preferred_urls") or [])
    if not urls and item.get("artifact"):
        urls = [str(item["artifact"])]
    if not urls:
        raise AwpackError(f"ui:{name}@{version} has no artifact URL")

    first_path = urllib.parse.urlparse(urls[0]).path.lower()
    if not first_path.endswith(UI_ARCHIVE_SUFFIXES):
        return _exec_bundle(
            item,
            mode,
            state_dir=state_dir,
            cmd_runner=cmd_runner,
            post_verify=post_verify,
        )

    homes = _discover_desktop_homes(meta)
    active_homes: List[Tuple[Path, Optional[int], Optional[int], str]] = []
    skipped_homes: List[str] = []
    for hp, uid, gid, uname in homes:
        if (hp / ".config" / "awnix" / marker).exists() or (hp / ".local" / "bin" / marker).exists():
            skipped_homes.append(str(hp))
        else:
            active_homes.append((hp, uid, gid, uname))
    if not active_homes:
        return {
            "executor": "ui",
            "skipped": True,
            "reason": f"dev-override marker ({marker}) present in all target homes: {skipped_homes}",
        }

    version_dir = state_dir / "bundles" / "ui" / name / version
    filename = Path(urllib.parse.urlparse(urls[0]).path).name or f"{name}-{version}.tar.gz"
    dest_file = version_dir / filename

    auth_kw = _item_auth_kwargs(item)
    downloaded, actual_sha, used_url = _download_and_verify(
        urls,
        str(item.get("sha256") or ""),
        dest_file,
        **auth_kw,
    )

    out: Dict[str, Any] = {
        "executor": "ui",
        "bundle_path": str(version_dir),
        "artifact_path": str(downloaded),
        "sha256": actual_sha,
        "source_url": used_url,
    }
    if mode != "apply":
        return out

    extract_root = version_dir / "extracted"
    if extract_root.exists():
        shutil.rmtree(extract_root, ignore_errors=True)
    extract_root.mkdir(parents=True, exist_ok=True)
    _safe_extract_archive(downloaded, extract_root)

    bundle_root = _unwrap_archive_root(extract_root)
    manifest_file = bundle_root / UI_BUNDLE_MANIFEST
    if not manifest_file.is_file():
        if _dir_has_pack_manifests(bundle_root):
            return _install_multifacet_from_extracted(
                item,
                bundle_root=bundle_root,
                version_dir=version_dir,
                downloaded=downloaded,
                actual_sha=actual_sha,
                used_url=used_url,
                state_dir=state_dir,
                cmd_runner=cmd_runner,
                post_verify=post_verify,
            )
        return _exec_bundle(
            item,
            mode,
            state_dir=state_dir,
            cmd_runner=cmd_runner,
            post_verify=post_verify,
        )

    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    manifest_files = list(manifest.get("files") or [])
    restart_triggers = dict(manifest.get("restart_triggers") or UI_DEFAULT_RESTART_TRIGGERS)

    snapshot_dir = state_dir / "snapshots" / "ui" / name / version
    if snapshot_dir.exists():
        shutil.rmtree(snapshot_dir, ignore_errors=True)
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    snapshot_meta: Dict[str, Any] = {
        "name": name,
        "version": version,
        "created_at": _utc_now(),
        "users": [],
    }
    installed_summary: List[Dict[str, Any]] = []

    try:
        for hp, uid, gid, uname in active_homes:
            top_bar_mode = "dual"
            desktop_json = hp / ".config" / "awnix" / "desktop.json"
            if desktop_json.is_file():
                try:
                    dj = json.loads(desktop_json.read_text(encoding="utf-8"))
                    if isinstance(dj, dict) and str(dj.get("top_bar_mode") or "").strip().lower() == "single":
                        top_bar_mode = "single"
                except Exception:
                    pass

            user_snap_files: List[Dict[str, Any]] = []
            changed_files: List[str] = []
            changed_names: set[str] = set()
            unchanged_count = 0
            systemd_changed = False
            hypr_changed = False

            for idx_f, frec in enumerate(manifest_files):
                group = str(frec.get("group") or "")
                rel = str(frec.get("rel") or "")
                arc = str(frec.get("arc") or f"{group}/{rel}")
                if group not in UI_GROUP_TARGETS or not rel:
                    continue
                if group == "waybar" and Path(rel).name == "config.jsonc" and top_bar_mode == "single":
                    continue
                rel_p = Path(rel)
                if rel_p.is_absolute() or ".." in rel_p.parts:
                    raise AwpackError(f"unsafe relative path in UI manifest: {rel!r}")
                src = (bundle_root / arc).resolve()
                if not src.is_file() or bundle_root.resolve() not in src.parents:
                    raise AwpackError(f"missing or escaping bundle member: {arc!r}")

                rel_target_dir, default_mode = UI_GROUP_TARGETS[group]
                try:
                    mode_int = int(str(frec.get("mode") or f"{default_mode:04o}"), 8)
                except ValueError:
                    mode_int = default_mode
                dst = hp / rel_target_dir / rel_p
                src_bytes = _normalize_ui_bytes(src.read_bytes(), src)
                src_sha = hashlib.sha256(src_bytes).hexdigest()

                if dst.is_file():
                    try:
                        cur_bytes = dst.read_bytes()
                        cur_mode = dst.stat().st_mode & 0o777
                        if hashlib.sha256(cur_bytes).hexdigest() == src_sha and (
                            group != "bin" or (cur_mode & 0o111) != 0
                        ):
                            unchanged_count += 1
                            continue
                    except OSError:
                        pass

                # Snapshot existing file before overwriting
                existed = dst.is_file()
                backup_rel = ""
                old_mode = mode_int
                if existed:
                    backup_rel = f"{uname}/{idx_f}_{dst.name}"
                    backup_dst = snapshot_dir / backup_rel
                    backup_dst.parent.mkdir(parents=True, exist_ok=True)
                    backup_dst.write_bytes(dst.read_bytes())
                    old_mode = dst.stat().st_mode & 0o777
                user_snap_files.append({
                    "dst": str(dst),
                    "group": group,
                    "existed": existed,
                    "backup_rel": backup_rel,
                    "mode": old_mode,
                })

                _atomic_write_owned(dst, src_bytes, mode_int, uid=uid, gid=gid)
                changed_files.append(f"{group}/{rel}")
                changed_names.add(dst.name)
                if group == "systemd-user":
                    systemd_changed = True
                if group in ("hypr", "hypr-conf.d"):
                    hypr_changed = True

            # Clean legacy environment.d/awconnect.conf when 60-awnix.conf is installed
            env_d = hp / ".config" / "environment.d"
            legacy_env = env_d / "awconnect.conf"
            if legacy_env.is_file() and (env_d / "60-awnix.conf").is_file():
                try:
                    legacy_env.unlink()
                    changed_files.append("environment.d/awconnect.conf(removed)")
                except OSError:
                    pass

            snapshot_meta["users"].append({
                "home": str(hp),
                "uid": uid,
                "gid": gid,
                "username": uname,
                "files": user_snap_files,
            })

            reloaded = _reload_ui_services_for_user(
                cmd_runner,
                uid=uid,
                username=uname,
                changed_names=changed_names,
                systemd_changed=systemd_changed,
                hypr_changed=hypr_changed,
                restart_triggers=restart_triggers,
                fallback_units=list(meta.get("restart_units") or []),
            )
            installed_summary.append({
                "home": str(hp),
                "user": uname,
                "changed_count": len(changed_files),
                "unchanged_count": unchanged_count,
                "changed_files": changed_files,
                "reloaded_units": reloaded,
            })

        (snapshot_dir / "snapshot-meta.json").write_text(
            json.dumps(snapshot_meta, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        verify_ok = True
        if post_verify is not None:
            try:
                verify_ok = bool(post_verify(item, bundle_root))
            except Exception:
                verify_ok = False
        elif meta.get("verify_cmd"):
            vcmd = meta["verify_cmd"]
            vargv = vcmd if isinstance(vcmd, list) else str(vcmd).split()
            rc, _ = cmd_runner(vargv)
            verify_ok = rc == 0

        if not verify_ok:
            _rollback_ui_snapshot(snapshot_dir, cmd_runner=cmd_runner, restart_triggers=restart_triggers)
            raise AwpackError(
                f"post-install verification failed for ui:{name}@{version}; rolled back"
            )
    except AwpackError:
        raise
    except Exception as exc:
        if (snapshot_dir / "snapshot-meta.json").is_file():
            _rollback_ui_snapshot(snapshot_dir, cmd_runner=cmd_runner, restart_triggers=restart_triggers)
        raise AwpackError(f"failed to apply ui:{name}@{version}: {exc}") from exc

    out["snapshot_dir"] = str(snapshot_dir)
    out["users"] = installed_summary
    out["changed_total"] = sum(int(u["changed_count"]) for u in installed_summary)
    out["reloaded_units"] = [u for rec in installed_summary for u in rec["reloaded_units"]]
    return out


_AWPATCH_POLICY_DIR = Path("/etc/aither/microsec-rules")
_MULTIFACET_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar", ".awpack", ".zip")
_SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.S)


def _item_auth_kwargs(item: Dict[str, Any]) -> Dict[str, Any]:
    meta = item.get("metadata") or {}
    listing_id = str(
        meta.get("marketplace_listing_id")
        or meta.get("listing_id")
        or item.get("name")
        or ""
    ).strip()
    return {
        "auth": str(item.get("repo_auth") or "").strip(),
        "auth_header": str(item.get("repo_auth_header") or "").strip(),
        "requires_entitlement": bool(item.get("requires_entitlement", False)),
        "listing_id": listing_id,
    }


def _safe_pack_component(raw: Any) -> Optional[str]:
    s = str(raw or "").strip()
    if not s or s in (".", "..") or s.startswith(".") or "/" in s or "\\" in s:
        return None
    if not _SAFE_COMPONENT_RE.match(s):
        return None
    return s


def _is_archive_path(path: Path) -> bool:
    low = path.name.lower()
    if low.endswith(_MULTIFACET_ARCHIVE_SUFFIXES):
        return True
    try:
        return tarfile.is_tarfile(path) or zipfile.is_zipfile(path)
    except Exception:
        return False


def _unwrap_archive_root(extract_root: Path) -> Path:
    children = [p for p in extract_root.iterdir() if p.name != "__MACOSX"]
    if len(children) == 1 and children[0].is_dir():
        return children[0]
    return extract_root


def _dir_has_pack_manifests(root: Path) -> bool:
    return any(
        (root / fname).is_file()
        for fname in (
            "pack.yaml",
            ".toolpack.yaml",
            "SKILL.md",
            "agent.yaml",
            "SOUL.md",
            "brain_pack.yaml",
            "extension.json",
        )
    ) or (root / "skills").is_dir() or (root / "extensions").is_dir()


def _archive_has_pack_manifests(archive_path: Path) -> bool:
    if not _is_archive_path(archive_path):
        return False
    marker_names = {
        "pack.yaml",
        ".toolpack.yaml",
        "SKILL.md",
        "agent.yaml",
        "SOUL.md",
        "brain_pack.yaml",
        "extension.json",
    }
    try:
        if tarfile.is_tarfile(archive_path):
            with tarfile.open(archive_path, mode="r:*") as tf:
                for m in tf.getmembers():
                    parts = Path(m.name).parts
                    if parts and parts[-1] in marker_names:
                        return True
        elif zipfile.is_zipfile(archive_path):
            with zipfile.ZipFile(archive_path, mode="r") as zf:
                for name in zf.namelist():
                    parts = Path(name).parts
                    if parts and parts[-1] in marker_names:
                        return True
    except Exception:
        return False
    return False


def _parse_frontmatter_name(md_path: Path) -> str:
    try:
        text = md_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return ""
    try:
        doc = yaml.safe_load(m.group(1)) or {}
        if isinstance(doc, dict):
            return str(doc.get("name") or "").strip()
    except Exception:
        return ""
    return ""


def _resolve_inside(root: Path, rel: str) -> Optional[Path]:
    s = str(rel or "").strip()
    if not s or "\\" in s:
        return None
    p = Path(s)
    if p.is_absolute() or ".." in p.parts:
        return None
    root_res = root.resolve()
    cand = (root_res / p).resolve()
    if cand != root_res and root_res not in cand.parents:
        return None
    return cand


def _active_harness_skill_dirs(home: Path, meta: Dict[str, Any]) -> List[Path]:
    dirs: List[Path] = []
    explicit = meta.get("harness_skills_dirs")
    if isinstance(explicit, (list, tuple)):
        for raw in explicit:
            p = Path(str(raw)).expanduser()
            if p not in dirs:
                dirs.append(p)
    for parent_rel, sub_rel in (
        (".claude", ".claude/skills"),
        (".codex", ".codex/skills"),
        (".gemini/antigravity", ".gemini/antigravity/skills"),
    ):
        if (home / parent_rel).is_dir():
            cand = home / sub_rel
            if cand not in dirs:
                dirs.append(cand)
    return dirs


def _maybe_compile_awnix_ext_rules(
    cmd_runner: CommandRunner,
    *,
    extensions_dir: Path,
    force: bool = False,
) -> Dict[str, Any]:
    """Best-effort ``awnix-ext compile-rules`` on Linux hosts with awnix-ext installed."""
    if not force and not sys.platform.startswith("linux"):
        return {"attempted": False, "ok": True, "reason": f"non-linux ({sys.platform})"}
    skip_ext = os.environ.get("AWPACK_SKIP_EXT_COMPILE", "").strip().lower()
    if not force and skip_ext in ("1", "true", "yes"):
        return {"attempted": False, "ok": True, "reason": "skipped by AWPACK_SKIP_EXT_COMPILE"}
    using_default = cmd_runner is _default_cmd_runner
    if using_default and not force:
        if "PYTEST_CURRENT_TEST" in os.environ:
            return {"attempted": False, "ok": True, "reason": "skipped in isolated test run"}
        real_ext_dir = (Path.home() / ".local" / "share" / "awnix" / "extensions").resolve()
        try:
            if extensions_dir.resolve() != real_ext_dir:
                return {"attempted": False, "ok": True, "reason": "isolated extensions_dir"}
        except OSError:
            return {"attempted": False, "ok": True, "reason": "unresolvable extensions_dir"}
        if not shutil.which("awnix-ext"):
            return {"attempted": False, "ok": True, "reason": "awnix-ext not installed"}
    elif (
        not force
        and not shutil.which("awnix-ext")
        and os.environ.get("AWPACK_FORCE_EXT_COMPILE", "") != "1"
    ):
        # With an injected cmd_runner in unit tests, still allow invoking compile-rules
        # when Linux host has awnix-ext OR caller passed a non-default runner.
        pass
    try:
        rc, output = cmd_runner(["awnix-ext", "compile-rules"])
        return {
            "attempted": True,
            "ok": rc == 0,
            "rc": rc,
            "output": (output or "").strip()[:300],
        }
    except Exception as exc:
        return {"attempted": True, "ok": False, "error": str(exc)}


def _copy_tree_no_symlinks(src: Path, dst: Path) -> None:
    """Copy a directory tree into ``dst`` while refusing symlinks."""
    dst.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(src):
        root_p = Path(root)
        rel_root = root_p.relative_to(src)
        dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", ".git", ".pytest_cache"))
        for d in dirs:
            dp = root_p / d
            if dp.is_symlink():
                raise AwpackError(f"refusing symlink in bundle: {dp}")
            (dst / rel_root / d).mkdir(parents=True, exist_ok=True)
        for f in sorted(files):
            fp = root_p / f
            if fp.is_symlink():
                raise AwpackError(f"refusing symlink in bundle: {fp}")
            if f.endswith((".pyc", ".pyo")):
                continue
            out_f = dst / rel_root / f
            out_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(fp, out_f)


def _atomic_install_dir(
    dst: Path,
    populate: Callable[[Path], None],
    *,
    base_dir: Path,
    snapshot_dir: Path,
    op_index: int,
    facet: str,
) -> Dict[str, Any]:
    """Snapshot any existing ``dst`` directory, then atomically swap in the staged directory."""
    base_res = base_dir.resolve()
    dst_res = dst.resolve()
    if dst_res.parent != base_res:
        raise AwpackError(f"refusing to install {facet} outside {base_res}: {dst}")

    created_parents: List[str] = []
    cur = dst.parent
    while not cur.exists() and cur != cur.parent:
        created_parents.append(str(cur))
        cur = cur.parent
    dst.parent.mkdir(parents=True, exist_ok=True)

    existed = dst.exists() or dst.is_symlink()
    backup_rel = ""
    if existed:
        backup_rel = f"backups/{op_index}_{facet}_{dst.name}"
        backup_dst = snapshot_dir / backup_rel
        backup_dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_dir() and not dst.is_symlink():
            shutil.copytree(dst, backup_dst, symlinks=False)
        elif dst.is_file():
            shutil.copy2(dst, backup_dst)

    stage_dir = Path(tempfile.mkdtemp(prefix=f".{dst.name}.stage.", dir=str(dst.parent)))
    try:
        populate(stage_dir)
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.is_dir():
            shutil.rmtree(dst)
        os.replace(stage_dir, dst)
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    return {
        "facet": facet,
        "target": str(dst),
        "is_dir": True,
        "existed": existed,
        "backup_rel": backup_rel,
        "created_parents": created_parents,
    }


def _atomic_install_file(
    dst: Path,
    data: bytes,
    *,
    base_dir: Path,
    snapshot_dir: Path,
    op_index: int,
    facet: str,
    mode: int = 0o644,
) -> Dict[str, Any]:
    """Snapshot any existing ``dst`` file, then atomically write ``data``."""
    base_res = base_dir.resolve()
    dst_res = dst.resolve()
    if base_res not in dst_res.parents:
        raise AwpackError(f"refusing to install {facet} outside {base_res}: {dst}")

    created_parents: List[str] = []
    cur = dst.parent
    while not cur.exists() and cur != cur.parent:
        created_parents.append(str(cur))
        cur = cur.parent
    dst.parent.mkdir(parents=True, exist_ok=True)

    existed = dst.is_file()
    backup_rel = ""
    old_mode = mode
    if existed:
        backup_rel = f"backups/{op_index}_{facet}_{dst.parent.name}_{dst.name}"
        backup_dst = snapshot_dir / backup_rel
        backup_dst.parent.mkdir(parents=True, exist_ok=True)
        backup_dst.write_bytes(dst.read_bytes())
        old_mode = dst.stat().st_mode & 0o777

    _atomic_write_owned(dst, data, mode)
    return {
        "facet": facet,
        "target": str(dst),
        "is_dir": False,
        "existed": existed,
        "backup_rel": backup_rel,
        "mode": old_mode,
        "created_parents": created_parents,
    }


def _rollback_multifacet_snapshot(
    snapshot_dir: Path,
    *,
    cmd_runner: CommandRunner = _default_cmd_runner,
) -> Dict[str, Any]:
    """Revert every facet recorded in ``snapshot_dir/multifacet-rollback.json``."""
    meta_file = snapshot_dir / "multifacet-rollback.json"
    if not meta_file.is_file():
        return {"restored": [], "removed": [], "facets_reverted": 0}
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    restored: List[str] = []
    removed: List[str] = []
    touched_ui_ext = False
    ext_base_dir: Optional[Path] = None

    for op in reversed(list(meta.get("ops") or [])):
        target = Path(op["target"])
        is_dir = bool(op.get("is_dir"))
        existed = bool(op.get("existed"))
        backup_rel = str(op.get("backup_rel") or "")
        if op.get("facet") == "ui_extensions":
            touched_ui_ext = True
            ext_base_dir = target.parent

        if existed and backup_rel:
            backup_src = snapshot_dir / backup_rel
            if is_dir and backup_src.is_dir():
                if target.is_symlink() or target.is_file():
                    target.unlink(missing_ok=True)
                elif target.is_dir():
                    shutil.rmtree(target)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(backup_src, target, symlinks=False)
                restored.append(str(target))
            elif not is_dir and backup_src.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write_owned(target, backup_src.read_bytes(), int(op.get("mode", 0o644)))
                restored.append(str(target))
        else:
            if is_dir:
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target, ignore_errors=True)
                    removed.append(str(target))
                elif target.is_symlink() or target.is_file():
                    target.unlink(missing_ok=True)
                    removed.append(str(target))
            else:
                if target.is_file() or target.is_symlink():
                    target.unlink(missing_ok=True)
                    removed.append(str(target))
            for parent_str in op.get("created_parents") or []:
                p = Path(parent_str)
                try:
                    if p.is_dir() and not any(p.iterdir()):
                        p.rmdir()
                except OSError as exc:
                    logger.debug("could not prune empty dir %s: %s", p, exc)

    compile_res: Dict[str, Any] = {"attempted": False, "ok": True}
    if touched_ui_ext and ext_base_dir is not None:
        compile_res = _maybe_compile_awnix_ext_rules(cmd_runner, extensions_dir=ext_base_dir)

    return {
        "restored": restored,
        "removed": removed,
        "facets_reverted": len(restored) + len(removed),
        "compile_rules": compile_res,
    }


def _collect_skill_sources(
    bundle_root: Path,
    provides_skills: Any,
    default_pack_id: str,
) -> List[Tuple[str, Path]]:
    """Return deduplicated ``(skill_id, src_md_path)`` pairs from a pack tree."""
    found: List[Tuple[str, Path]] = []
    seen_paths: set[Path] = set()

    def _add(src: Path, explicit_id: str = "") -> None:
        if not src.is_file():
            return
        res = src.resolve()
        if res in seen_paths:
            return
        seen_paths.add(res)
        fm_name = _parse_frontmatter_name(src)
        fallback = default_pack_id if src.parent.resolve() == bundle_root.resolve() else (
            src.parent.name if src.name.upper() == "SKILL.MD" else src.stem
        )
        sid = (
            _safe_pack_component(explicit_id)
            or _safe_pack_component(fm_name)
            or _safe_pack_component(fallback)
            or default_pack_id
        )
        found.append((sid, src))

    # 1. Explicit provides.skills entries
    items = (
        provides_skills
        if isinstance(provides_skills, list)
        else ([provides_skills] if provides_skills else [])
    )
    for entry in items:
        if isinstance(entry, str):
            cand = _resolve_inside(bundle_root, entry)
            if cand is None:
                raise AwpackError(f"unsafe path in pack.yaml provides.skills: {entry!r}")
            if cand.is_file():
                _add(cand)
            elif cand.is_dir():
                if (cand / "SKILL.md").is_file():
                    _add(cand / "SKILL.md")
                for sub in sorted(cand.glob("*.md")):
                    if sub.name.lower() != "readme.md":
                        _add(sub)
        elif isinstance(entry, dict):
            eid = str(entry.get("id") or entry.get("name") or "").strip()
            epath = str(entry.get("path") or entry.get("file") or entry.get("entry") or "").strip()
            if epath:
                cand = _resolve_inside(bundle_root, epath)
                if cand is None:
                    raise AwpackError(f"unsafe path in pack.yaml provides.skills: {epath!r}")
                if cand.is_file():
                    _add(cand, explicit_id=eid)

    # 2. Auto-discovered top-level SKILL.md and skills/ directory
    top_skill = bundle_root / "SKILL.md"
    if top_skill.is_file():
        _add(top_skill)
    skills_sub = bundle_root / "skills"
    if skills_sub.is_dir():
        for child in sorted(skills_sub.iterdir(), key=lambda p: p.name):
            if (
                child.is_file()
                and child.suffix.lower() == ".md"
                and child.name.lower() != "readme.md"
            ):
                _add(child)
            elif child.is_dir() and (child / "SKILL.md").is_file():
                _add(child / "SKILL.md")

    return found


def _collect_agent_sources(
    bundle_root: Path,
    provides_agents: Any,
    default_pack_id: str,
) -> List[Tuple[str, Path, bool]]:
    """Return ``(agent_id, source_root, is_subdir)`` specs for agent facets."""
    found: List[Tuple[str, Path, bool]] = []
    seen_ids: set[str] = set()

    def _agent_id_for(root: Path, explicit_id: str = "") -> str:
        if explicit_id:
            s = _safe_pack_component(explicit_id)
            if s:
                return s
        ay = root / "agent.yaml"
        if ay.is_file():
            try:
                doc = yaml.safe_load(ay.read_text(encoding="utf-8")) or {}
                if isinstance(doc, dict):
                    for k in ("id", "name"):
                        s = _safe_pack_component(doc.get(k))
                        if s:
                            return s
            except Exception as exc:
                logger.debug("could not read agent manifest %s: %s", mf, exc)
        return _safe_pack_component(root.name) if root != bundle_root else default_pack_id

    # Explicit provides.agents
    items = (
        provides_agents
        if isinstance(provides_agents, list)
        else ([provides_agents] if provides_agents else [])
    )
    for entry in items:
        if isinstance(entry, str):
            cand = _resolve_inside(bundle_root, entry)
            if cand is None:
                raise AwpackError(f"unsafe path in pack.yaml provides.agents: {entry!r}")
            src_dir = cand.parent if cand.is_file() else cand
            aid = _agent_id_for(src_dir)
            if aid not in seen_ids:
                seen_ids.add(aid)
                found.append((aid, src_dir, src_dir.resolve() != bundle_root.resolve()))
        elif isinstance(entry, dict):
            eid = str(entry.get("id") or entry.get("name") or "").strip()
            epath = str(
                entry.get("path") or entry.get("manifest") or entry.get("dir") or ""
            ).strip()
            if epath:
                cand = _resolve_inside(bundle_root, epath)
                if cand is None:
                    raise AwpackError(f"unsafe path in pack.yaml provides.agents: {epath!r}")
            else:
                cand = bundle_root
            src_dir = cand.parent if cand.is_file() else cand
            aid = _agent_id_for(src_dir, explicit_id=eid)
            if aid not in seen_ids:
                seen_ids.add(aid)
                found.append((aid, src_dir, src_dir.resolve() != bundle_root.resolve()))

    # Root-level agent files
    has_root_agent = any(
        (bundle_root / fn).is_file() for fn in ("agent.yaml", "SOUL.md", "brain_pack.yaml")
    )
    if has_root_agent:
        aid = _agent_id_for(bundle_root)
        if aid not in seen_ids:
            seen_ids.add(aid)
            found.append((aid, bundle_root, False))

    # Nested agents/<id>/ directories
    agents_sub = bundle_root / "agents"
    if agents_sub.is_dir():
        for child in sorted(agents_sub.iterdir(), key=lambda p: p.name):
            if child.is_dir() and any(
                (child / fn).is_file() for fn in ("agent.yaml", "SOUL.md", "brain_pack.yaml")
            ):
                aid = _agent_id_for(child)
                if aid not in seen_ids:
                    seen_ids.add(aid)
                    found.append((aid, child, True))

    return found


def _collect_ui_extension_sources(
    bundle_root: Path,
    provides_ext: Any,
    default_pack_id: str,
) -> List[Tuple[str, Path, Dict[str, Any]]]:
    """Return ``(ext_id, extension_json_path, parsed_manifest)`` specs."""
    found: List[Tuple[str, Path, Dict[str, Any]]] = []
    seen_paths: set[Path] = set()

    def _add(ext_json: Path, explicit_id: str = "") -> None:
        if not ext_json.is_file():
            return
        res = ext_json.resolve()
        if res in seen_paths:
            return
        seen_paths.add(res)
        try:
            doc = json.loads(ext_json.read_text(encoding="utf-8"))
        except Exception as exc:
            raise AwpackError(f"invalid extension.json ({ext_json.name}): {exc}") from exc
        if not isinstance(doc, dict):
            raise AwpackError(f"extension.json must be a JSON object: {ext_json.name}")
        raw_doc_id = doc.get("id")
        if (
            raw_doc_id is not None
            and str(raw_doc_id).strip()
            and _safe_pack_component(raw_doc_id) is None
        ):
            raise AwpackError(f"unsafe extension id in extension.json: {raw_doc_id!r}")
        if explicit_id and _safe_pack_component(explicit_id) is None:
            raise AwpackError(f"unsafe extension id in pack.yaml: {explicit_id!r}")
        eid = (
            _safe_pack_component(explicit_id)
            or _safe_pack_component(raw_doc_id)
            or default_pack_id
        )
        found.append((eid, ext_json, doc))

    items = (
        provides_ext
        if isinstance(provides_ext, list)
        else ([provides_ext] if provides_ext else [])
    )
    for entry in items:
        if isinstance(entry, str):
            cand = _resolve_inside(bundle_root, entry)
            if cand is None:
                raise AwpackError(f"unsafe path in pack.yaml provides.ui_extensions: {entry!r}")
            if cand.is_file() and cand.name == "extension.json":
                _add(cand)
            elif cand.is_dir() and (cand / "extension.json").is_file():
                _add(cand / "extension.json")
        elif isinstance(entry, dict):
            eid = str(entry.get("id") or "").strip()
            epath = str(entry.get("manifest") or entry.get("path") or "extension.json").strip()
            cand = _resolve_inside(bundle_root, epath)
            if cand is None:
                raise AwpackError(f"unsafe path in pack.yaml provides.ui_extensions: {epath!r}")
            if cand.is_file():
                _add(cand, explicit_id=eid)
            elif cand.is_dir() and (cand / "extension.json").is_file():
                _add(cand / "extension.json", explicit_id=eid)

    for rel in ("extension.json", "ui/extension.json"):
        cand = bundle_root / rel
        if cand.is_file():
            _add(cand)

    ext_sub = bundle_root / "extensions"
    if ext_sub.is_dir():
        for child in sorted(ext_sub.iterdir(), key=lambda p: p.name):
            if child.is_dir() and (child / "extension.json").is_file():
                _add(child / "extension.json")

    return found


def _populate_agent_dir(src_root: Path, dst_dir: Path, *, is_subdir: bool) -> None:
    if is_subdir:
        _copy_tree_no_symlinks(src_root, dst_dir)
        return
    dst_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("agent.yaml", "SOUL.md", "brain_pack.yaml", "pack.yaml", "README.md"):
        fp = src_root / fname
        if fp.is_file() and not fp.is_symlink():
            shutil.copy2(fp, dst_dir / fname)
    for dname in ("skills", "prompts", "identities", "config"):
        dp = src_root / dname
        if dp.is_dir() and not dp.is_symlink():
            _copy_tree_no_symlinks(dp, dst_dir / dname)


def _populate_ui_extension_dir(
    ext_json_path: Path,
    ext_doc: Dict[str, Any],
    bundle_root: Path,
    dst_dir: Path,
) -> None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    ext_parent = ext_json_path.parent
    shutil.copy2(ext_json_path, dst_dir / "extension.json")

    copied_any_dir = False
    for dname in ("ui", "assets", "icons", "static", "dist", "public"):
        cand = ext_parent / dname
        if cand.is_dir() and not cand.is_symlink():
            _copy_tree_no_symlinks(cand, dst_dir / dname)
            copied_any_dir = True

    # If extension.json sits inside a subfolder (e.g. extensions/<id>/), copy sibling files
    if ext_parent.resolve() != bundle_root.resolve():
        for child in sorted(ext_parent.iterdir(), key=lambda p: p.name):
            if child.name == "extension.json" or child.name.startswith("."):
                continue
            if child.is_symlink():
                raise AwpackError(f"refusing symlink in UI extension: {child.name}")
            out_child = dst_dir / child.name
            if child.is_file() and not out_child.exists():
                shutil.copy2(child, out_child)
            elif child.is_dir() and not out_child.exists():
                _copy_tree_no_symlinks(child, out_child)

    # Ensure relative `entry` asset referenced by extension.json is copied if present
    entry_raw = str(ext_doc.get("entry") or "").strip()
    if entry_raw and not entry_raw.startswith(("http://", "https://", "/")):
        src_entry = _resolve_inside(ext_parent, entry_raw)
        if src_entry is not None and src_entry.is_file():
            rel_entry = src_entry.relative_to(ext_parent.resolve())
            out_entry = dst_dir / rel_entry
            if not out_entry.exists():
                out_entry.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_entry, out_entry)
        elif not copied_any_dir and (bundle_root / "ui").is_dir():
            _copy_tree_no_symlinks(bundle_root / "ui", dst_dir / "ui")


def _install_multifacet_from_extracted(
    item: Dict[str, Any],
    *,
    bundle_root: Path,
    version_dir: Path,
    downloaded: Path,
    actual_sha: str,
    used_url: str,
    state_dir: Path,
    cmd_runner: CommandRunner,
    post_verify: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
) -> Dict[str, Any]:
    """Atomically wire all facets in an extracted aither.pack/v2 or .toolpack.yaml tree."""
    name = str(item["name"])
    kind = str(item.get("kind") or "bundle")
    version = str(item.get("target_version") or "0.0.0")
    meta = item.get("metadata") or {}

    pack_doc: Dict[str, Any] = {}
    pack_yaml = bundle_root / "pack.yaml"
    if pack_yaml.is_file():
        try:
            loaded = yaml.safe_load(pack_yaml.read_text(encoding="utf-8")) or {}
            if isinstance(loaded, dict):
                pack_doc = loaded
        except Exception as exc:
            raise AwpackError(f"invalid pack.yaml in {name}@{version}: {exc}") from exc

    tp_doc: Dict[str, Any] = {}
    tp_yaml = bundle_root / ".toolpack.yaml"
    if tp_yaml.is_file():
        try:
            loaded = yaml.safe_load(tp_yaml.read_text(encoding="utf-8")) or {}
            if isinstance(loaded, dict):
                tp_doc = loaded
        except Exception as exc:
            raise AwpackError(f"invalid .toolpack.yaml in {name}@{version}: {exc}") from exc

    pack_id = (
        _safe_pack_component(pack_doc.get("id"))
        or _safe_pack_component(tp_doc.get("id"))
        or _safe_pack_component(name)
    )
    if not pack_id:
        raise AwpackError(f"cannot determine safe pack id for {name!r}")

    provides = pack_doc.get("provides") if isinstance(pack_doc.get("provides"), dict) else {}

    home = Path(meta.get("target_home") or Path.home()).expanduser()
    packs_dir = Path(meta.get("packs_dir") or (home / ".aitheros" / "packs")).expanduser()
    skills_dir = Path(meta.get("skills_dir") or (home / ".aither" / "skills")).expanduser()
    agents_dir = Path(meta.get("agents_dir") or (home / ".aither" / "agents")).expanduser()
    extensions_dir = Path(
        meta.get("extensions_dir") or (home / ".local" / "share" / "awnix" / "extensions")
    ).expanduser()

    skill_sources = _collect_skill_sources(bundle_root, provides.get("skills"), pack_id)
    agent_sources = _collect_agent_sources(bundle_root, provides.get("agents"), pack_id)
    ui_ext_sources = _collect_ui_extension_sources(
        bundle_root, provides.get("ui_extensions"), pack_id
    )
    has_tools = bool(
        tp_yaml.is_file()
        or (bundle_root / "tools.py").is_file()
        or provides.get("tools")
        or (kind == "toolpack" and not skill_sources and not agent_sources and not ui_ext_sources)
    )

    snapshot_dir = state_dir / "snapshots" / "multifacet" / name / version
    if snapshot_dir.exists():
        shutil.rmtree(snapshot_dir, ignore_errors=True)
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    ops: List[Dict[str, Any]] = []
    facets_installed: Dict[str, List[str]] = {
        "tools": [],
        "skills": [],
        "agents": [],
        "ui_extensions": [],
    }
    compile_rules: Dict[str, Any] = {"attempted": False, "ok": True}

    def _write_snapshot_meta() -> None:
        (snapshot_dir / "multifacet-rollback.json").write_text(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "name": name,
                    "kind": kind,
                    "version": version,
                    "pack_id": pack_id,
                    "created_at": _utc_now(),
                    "ops": ops,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

    rolled_back = False
    try:
        # 1. Tools facet -> ~/.aitheros/packs/<id>
        if has_tools:
            tool_dst = packs_dir / pack_id
            op = _atomic_install_dir(
                tool_dst,
                lambda st: _copy_tree_no_symlinks(bundle_root, st),
                base_dir=packs_dir,
                snapshot_dir=snapshot_dir,
                op_index=len(ops),
                facet="tools",
            )
            ops.append(op)
            facets_installed["tools"].append(str(tool_dst))
            _write_snapshot_meta()

        # 2. Skills facet -> ~/.aither/skills/<id>/SKILL.md + active harness skill targets
        if skill_sources:
            harness_dirs = _active_harness_skill_dirs(home, meta)
            all_skill_bases: List[Path] = [skills_dir]
            for hd in harness_dirs:
                if hd.resolve() != skills_dir.resolve() and hd not in all_skill_bases:
                    all_skill_bases.append(hd)
            for skill_id, src_md in skill_sources:
                raw_md = src_md.read_bytes()
                for sbase in all_skill_bases:
                    skill_dst = sbase / skill_id / "SKILL.md"
                    op = _atomic_install_file(
                        skill_dst,
                        raw_md,
                        base_dir=sbase,
                        snapshot_dir=snapshot_dir,
                        op_index=len(ops),
                        facet="skills",
                    )
                    ops.append(op)
                    facets_installed["skills"].append(str(skill_dst))
                    _write_snapshot_meta()

        # 3. Agents facet -> ~/.aither/agents/<id>
        for agent_id, src_agent_root, is_subdir in agent_sources:
            agent_dst = agents_dir / agent_id
            op = _atomic_install_dir(
                agent_dst,
                lambda st, sr=src_agent_root, sd=is_subdir: _populate_agent_dir(
                    sr, st, is_subdir=sd
                ),
                base_dir=agents_dir,
                snapshot_dir=snapshot_dir,
                op_index=len(ops),
                facet="agents",
            )
            ops.append(op)
            facets_installed["agents"].append(str(agent_dst))
            _write_snapshot_meta()

        # 4. UI extensions facet -> ~/.local/share/awnix/extensions/<ext_id>/
        for ext_id, ext_json_path, ext_doc in ui_ext_sources:
            ext_dst = extensions_dir / ext_id
            op = _atomic_install_dir(
                ext_dst,
                lambda st, ej=ext_json_path, ed=ext_doc: _populate_ui_extension_dir(
                    ej, ed, bundle_root, st
                ),
                base_dir=extensions_dir,
                snapshot_dir=snapshot_dir,
                op_index=len(ops),
                facet="ui_extensions",
            )
            ops.append(op)
            facets_installed["ui_extensions"].append(str(ext_dst))
            _write_snapshot_meta()

        if ui_ext_sources:
            compile_rules = _maybe_compile_awnix_ext_rules(
                cmd_runner, extensions_dir=extensions_dir
            )

        _write_snapshot_meta()

        verify_ok = True
        if post_verify is not None:
            try:
                verify_ok = bool(post_verify(item, bundle_root))
            except Exception:
                verify_ok = False
        elif meta.get("verify_cmd"):
            vcmd = meta["verify_cmd"]
            vargv = vcmd if isinstance(vcmd, list) else str(vcmd).split()
            rc, _ = cmd_runner(vargv)
            verify_ok = rc == 0

        if not verify_ok:
            _rollback_multifacet_snapshot(snapshot_dir, cmd_runner=cmd_runner)
            rolled_back = True
            raise AwpackError(
                f"post-install verification failed for {kind}:{name}@{version}; rolled back"
            )
    except AwpackError:
        if not rolled_back and (snapshot_dir / "multifacet-rollback.json").is_file() and ops:
            _rollback_multifacet_snapshot(snapshot_dir, cmd_runner=cmd_runner)
        raise
    except Exception as exc:
        if not rolled_back and (snapshot_dir / "multifacet-rollback.json").is_file() and ops:
            _rollback_multifacet_snapshot(snapshot_dir, cmd_runner=cmd_runner)
        raise AwpackError(f"failed to install multi-facet {kind}:{name}@{version}: {exc}") from exc

    installed_paths = [p for plist in facets_installed.values() for p in plist]
    primary_dest = (
        (facets_installed["tools"][0] if facets_installed["tools"] else "")
        or (facets_installed["agents"][0] if facets_installed["agents"] else "")
        or (facets_installed["skills"][0] if facets_installed["skills"] else "")
        or (facets_installed["ui_extensions"][0] if facets_installed["ui_extensions"] else "")
        or str(version_dir)
    )
    return {
        "executor": "multifacet",
        "pack_id": pack_id,
        "kind": kind,
        "dest": primary_dest,
        "bundle_path": str(version_dir),
        "artifact_path": str(downloaded),
        "sha256": actual_sha,
        "source_url": used_url,
        "snapshot_dir": str(snapshot_dir),
        "facets": facets_installed,
        "installed_paths": installed_paths,
        "compile_rules": compile_rules,
    }


def _install_multifacet_archive(
    item: Dict[str, Any],
    *,
    downloaded: Path,
    version_dir: Path,
    actual_sha: str,
    used_url: str,
    state_dir: Path,
    cmd_runner: CommandRunner,
    post_verify: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
) -> Dict[str, Any]:
    extract_root = version_dir / "extracted"
    if extract_root.exists():
        shutil.rmtree(extract_root, ignore_errors=True)
    extract_root.mkdir(parents=True, exist_ok=True)
    _safe_extract_archive(downloaded, extract_root)
    bundle_root = _unwrap_archive_root(extract_root)
    return _install_multifacet_from_extracted(
        item,
        bundle_root=bundle_root,
        version_dir=version_dir,
        downloaded=downloaded,
        actual_sha=actual_sha,
        used_url=used_url,
        state_dir=state_dir,
        cmd_runner=cmd_runner,
        post_verify=post_verify,
    )


def _exec_multifacet(
    item: Dict[str, Any],
    mode: str,
    *,
    state_dir: Path,
    cmd_runner: CommandRunner,
    post_verify: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
) -> Dict[str, Any]:
    """Download, SHA-256 verify, and atomically wire a multi-facet ``aither.pack/v2`` bundle."""
    kind = str(item.get("kind") or "bundle")
    name = str(item["name"])
    version = str(item.get("target_version") or "0.0.0")
    urls = list(item.get("preferred_urls") or [])
    if not urls and item.get("artifact"):
        urls = [str(item["artifact"])]
    if not urls:
        raise AwpackError(f"{kind}:{name}@{version} has no artifact URL")

    version_dir = state_dir / "bundles" / kind / name / version
    filename = Path(urllib.parse.urlparse(urls[0]).path).name or f"{name}-{version}.tar.gz"
    dest_file = version_dir / filename

    downloaded, actual_sha, used_url = _download_and_verify(
        urls,
        str(item.get("sha256") or ""),
        dest_file,
        **_item_auth_kwargs(item),
    )

    if mode != "apply":
        return {
            "executor": "multifacet",
            "kind": kind,
            "bundle_path": str(version_dir),
            "artifact_path": str(downloaded),
            "sha256": actual_sha,
            "source_url": used_url,
        }

    return _install_multifacet_archive(
        item,
        downloaded=downloaded,
        version_dir=version_dir,
        actual_sha=actual_sha,
        used_url=used_url,
        state_dir=state_dir,
        cmd_runner=cmd_runner,
        post_verify=post_verify,
    )


def _awpatch_mode_candidates(policy_dir: Path = _AWPATCH_POLICY_DIR) -> Tuple[Path, ...]:
    parent = policy_dir.parent
    name = policy_dir.name
    return (
        parent / f".{name}.awpatch-state.json",
        parent / f"{name}-mode.json",
        parent / f"{name}.mode.json",
    )


def _exec_toolpack(
    item: Dict[str, Any],
    mode: str,
    *,
    state_dir: Path,
    cmd_runner: CommandRunner,
    post_verify: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
) -> Dict[str, Any]:
    name = str(item["name"])
    version = str(item.get("target_version") or "0.0.0")
    meta = item.get("metadata") or {}
    target = str(item.get("artifact") or name)
    cmds: List[Dict[str, Any]] = []
    downloaded_path: Optional[Path] = None

    parsed = urllib.parse.urlparse(target)
    if parsed.scheme in ("http", "https", "file") or target.endswith(_MULTIFACET_ARCHIVE_SUFFIXES):
        urls = list(item.get("preferred_urls") or [])
        if not urls:
            urls = [target]
        version_dir = state_dir / "bundles" / "toolpack" / name / version
        filename = Path(urllib.parse.urlparse(urls[0]).path).name or f"{name}-{version}.awpack"
        downloaded_path, actual_sha, used_url = _download_and_verify(
            urls,
            str(item.get("sha256") or ""),
            version_dir / filename,
            **_item_auth_kwargs(item),
        )
        target = str(downloaded_path)
    else:
        actual_sha = str(item.get("sha256") or "")
        used_url = target

    is_awpatch = bool(meta.get("awpatch_bundle_id")) or name.startswith("awpatch")
    if is_awpatch and downloaded_path is not None:
        awpatch_cmd = (
            ["awpatch"]
            if (cmd_runner is not _default_cmd_runner or shutil.which("awpatch"))
            else [sys.executable, "-m", "awpatch.cli"]
        )
        v_argv = [*awpatch_cmd, "verify", str(downloaded_path)]
        inner_key = str(meta.get("inner_awseal_public_key") or "").strip()
        if inner_key:
            v_argv.extend(["--expect-key", inner_key])
        cmds.append(_run_checked(cmd_runner, v_argv))
        if mode == "apply":
            ap_mode = str(meta.get("awpatch_mode") or "").strip().lower()
            pol_dir_raw = str(meta.get("policy_dir") or "").strip()
            pol_dir = Path(pol_dir_raw).expanduser() if pol_dir_raw else _AWPATCH_POLICY_DIR
            existing_mode = ""
            for pol_meta in _awpatch_mode_candidates(pol_dir):
                if pol_meta.is_file():
                    try:
                        cur_m = str(json.loads(pol_meta.read_text(encoding="utf-8")).get("mode") or "").strip().lower()
                        if cur_m in ("audit", "enforce"):
                            existing_mode = cur_m
                            break
                    except Exception:
                        pass
            if not ap_mode:
                ap_mode = existing_mode or "audit"
            elif ap_mode == "audit" and existing_mode == "enforce":
                # Never silently downgrade an active 'enforce' host back to 'audit'
                ap_mode = "enforce"
            cmds.append(
                _run_checked(
                    cmd_runner,
                    [*awpatch_cmd, "apply", "--local-only", "--mode", ap_mode, "--bundle", str(downloaded_path)],
                )
            )
        return {
            "executor": "toolpack:awpatch",
            "artifact_path": str(downloaded_path),
            "sha256": actual_sha,
            "source_url": used_url,
            "commands": cmds,
        }

    if (
        mode == "apply"
        and downloaded_path is not None
        and _archive_has_pack_manifests(downloaded_path)
    ):
        return _install_multifacet_archive(
            item,
            downloaded=downloaded_path,
            version_dir=downloaded_path.parent,
            actual_sha=actual_sha,
            used_url=used_url,
            state_dir=state_dir,
            cmd_runner=cmd_runner,
            post_verify=post_verify,
        )

    if mode == "apply":
        cmds.append(_run_checked(cmd_runner, ["adk", "pack", "install", target]))
    out_tp: Dict[str, Any] = {"executor": "toolpack", "commands": cmds}
    if downloaded_path is not None:
        out_tp["artifact_path"] = str(downloaded_path)
        out_tp["sha256"] = actual_sha
        out_tp["source_url"] = used_url
    return out_tp


def _exec_bundle(
    item: Dict[str, Any],
    mode: str,
    *,
    state_dir: Path,
    cmd_runner: CommandRunner,
    post_verify: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
) -> Dict[str, Any]:
    """Download, SHA-256 verify, atomic-symlink swap (or multi-facet wire), and auto-rollback."""
    kind = str(item["kind"])
    name = str(item["name"])
    version = str(item["target_version"])
    meta = item.get("metadata") or {}

    target_str = str(meta.get("symlink_path") or meta.get("target_path") or "").strip()
    target_path = Path(target_str).expanduser() if target_str else None

    # Respect .dev-override protection on UI bundles
    if kind == "ui" and target_path is not None:
        marker = str(meta.get("dev_override_marker") or ".dev-override")
        if (target_path / marker).exists() or (target_path.parent / marker).exists():
            return {
                "executor": kind,
                "skipped": True,
                "reason": f"dev-override marker ({marker}) present at {target_path}",
            }

    urls = list(item.get("preferred_urls") or [])
    if not urls and item.get("artifact"):
        urls = [str(item["artifact"])]

    version_dir = state_dir / "bundles" / kind / name / version
    filename = Path(urllib.parse.urlparse(urls[0]).path).name or f"{name}-{version}.bin"
    dest_file = version_dir / filename

    downloaded, actual_sha, used_url = _download_and_verify(
        urls,
        str(item.get("sha256") or ""),
        dest_file,
        **_item_auth_kwargs(item),
    )

    if (
        mode == "apply"
        and target_path is None
        and kind in ("skillpack", "agent", "bundle", "ui")
        and _archive_has_pack_manifests(downloaded)
    ):
        return _install_multifacet_archive(
            item,
            downloaded=downloaded,
            version_dir=version_dir,
            actual_sha=actual_sha,
            used_url=used_url,
            state_dir=state_dir,
            cmd_runner=cmd_runner,
            post_verify=post_verify,
        )

    out: Dict[str, Any] = {
        "executor": kind,
        "bundle_path": str(version_dir),
        "artifact_path": str(downloaded),
        "sha256": actual_sha,
        "source_url": used_url,
    }

    if mode == "apply" and target_path is not None:
        prev_target: Optional[Path] = None
        had_symlink = target_path.is_symlink()
        if had_symlink:
            prev_target = Path(os.readlink(str(target_path)))

        atomic_symlink_swap(target_path, version_dir)
        out["symlink_path"] = str(target_path)

        verify_ok = True
        if post_verify is not None:
            try:
                verify_ok = bool(post_verify(item, version_dir))
            except Exception:
                verify_ok = False
        elif meta.get("verify_cmd"):
            vcmd = meta["verify_cmd"]
            vargv = vcmd if isinstance(vcmd, list) else str(vcmd).split()
            rc, _ = cmd_runner(vargv)
            verify_ok = rc == 0

        if not verify_ok:
            # Automatic rollback of the symlink to the previous verified bundle
            if had_symlink and prev_target is not None:
                atomic_symlink_swap(target_path, prev_target)
            elif target_path.is_symlink():
                target_path.unlink(missing_ok=True)
            raise AwpackError(
                f"post-install verification failed for {kind}:{name}@{version}; rolled back"
            )

    return out


def _exec_stack(
    item: Dict[str, Any],
    mode: str,
    *,
    state_dir: Path,
    cmd_runner: CommandRunner,
    post_verify: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
) -> Dict[str, Any]:
    artifact = str(item.get("artifact") or "")
    if artifact and not artifact.startswith("meta://stack/"):
        raise AwpackError(f"invalid stack metapackage artifact: {artifact!r}")
    return {"executor": "stack", "metapackage": True, "artifact": artifact}


EXECUTORS: Dict[str, Callable[..., Dict[str, Any]]] = {
    "os-image": _exec_os_image,
    "kernel": _exec_kernel,
    "engine": _exec_bundle,
    "model": _exec_bundle,
    "service": _exec_service,
    "brick": _exec_brick,
    "ui": _exec_ui,
    "toolpack": _exec_toolpack,
    "skillpack": _exec_bundle,
    "agent": _exec_bundle,
    "stack": _exec_stack,
    "bundle": _exec_multifacet,
}


def make_kind_executor(
    *,
    state_dir: Path,
    cmd_runner: Optional[CommandRunner] = None,
    post_verify: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
    executors: Optional[Dict[str, Callable[..., Dict[str, Any]]]] = None,
) -> Callable[[Dict[str, Any], str], Dict[str, Any]]:
    """Build a pluggable per-kind ``executor(item, mode)`` callback for ``AwpackManager.upgrade``."""
    registry = dict(EXECUTORS)
    if executors:
        registry.update(executors)
    runner = cmd_runner or _default_cmd_runner

    def _dispatch(item: Dict[str, Any], mode: str) -> Dict[str, Any]:
        kind = str(item.get("kind") or "")
        fn = registry.get(kind)
        if fn is None:
            raise AwpackError(f"no executor registered for package kind {kind!r}")
        return fn(
            item,
            mode,
            state_dir=state_dir,
            cmd_runner=runner,
            post_verify=post_verify,
        )

    return _dispatch


@dataclass
class PackageEntry:
    name: str
    kind: str
    version: str
    channel: str
    artifact: str
    sha256: str = ""
    size_bytes: int = 0
    released_at: str = ""
    summary: str = ""
    requires: List[str] = field(default_factory=list)
    mirrors: List[str] = field(default_factory=list)
    constraints: Dict[str, Any] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)
    repo_id: str = ""
    requires_entitlement: bool = False
    yanked: bool = False
    yank_reason: str = ""
    yanked_at: str = ""

    def preferred_urls(self) -> List[str]:
        urls: List[str] = []
        for u in list(self.mirrors) + ([self.artifact] if self.artifact else []):
            s = str(u or "").strip()
            if s and s not in urls:
                urls.append(s)
        return urls

    def to_dict(self, *, include_repo: bool = False) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "name": self.name,
            "kind": self.kind,
            "version": self.version,
            "channel": self.channel,
            "artifact": self.artifact,
            "sha256": self.sha256,
            "size_bytes": int(self.size_bytes),
            "released_at": self.released_at,
            "summary": self.summary,
            "requires": list(self.requires),
            "mirrors": list(self.mirrors),
            "constraints": dict(self.constraints),
            "metadata": dict(self.metadata),
        }
        if self.requires_entitlement:
            out["requires_entitlement"] = True
        if self.yanked:
            out["yanked"] = True
            if self.yank_reason:
                out["yank_reason"] = self.yank_reason
            if self.yanked_at:
                out["yanked_at"] = self.yanked_at
        if include_repo and self.repo_id:
            out["repo_id"] = self.repo_id
        return out

    @classmethod
    def from_dict(cls, data: Dict[str, Any], *, repo_id: str = "") -> "PackageEntry":
        kind = str(data.get("kind") or "").strip()
        channel = str(data.get("channel") or "stable").strip()
        meta = dict(data.get("metadata") or {})
        for extra_key in (
            "provenance",
            "marketplace_listing_id",
            "publisher_id",
            "one_time_cents",
            "subscription_cents",
        ):
            if extra_key in data and extra_key not in meta:
                meta[extra_key] = data[extra_key]
        req_ent = bool(data.get("requires_entitlement", meta.get("requires_entitlement", False)))
        return cls(
            name=str(data.get("name") or "").strip(),
            kind=kind,
            version=str(data.get("version") or "").strip(),
            channel=channel,
            artifact=str(data.get("artifact") or "").strip(),
            sha256=str(data.get("sha256") or "").strip(),
            size_bytes=int(data.get("size_bytes") or 0),
            released_at=str(data.get("released_at") or "").strip(),
            summary=str(data.get("summary") or "").strip(),
            requires=[str(r) for r in (data.get("requires") or [])],
            mirrors=[str(m) for m in (data.get("mirrors") or []) if str(m).strip()],
            constraints=dict(data.get("constraints") or {}),
            metadata=meta,
            repo_id=repo_id or str(data.get("repo_id") or "").strip(),
            requires_entitlement=req_ent,
            yanked=bool(data.get("yanked", False)),
            yank_reason=str(data.get("yank_reason") or "").strip(),
            yanked_at=str(data.get("yanked_at") or "").strip(),
        )


@dataclass
class AwpackConfig:
    schema_version: int = SCHEMA_VERSION
    profile: str = "aitherium-fleet"
    default_channel: str = "stable"
    auto_apply: str = "stage"
    repos: List[RepoEntry] = field(default_factory=list)
    include: List[str] = field(default_factory=lambda: ["*"])
    exclude: List[str] = field(default_factory=list)
    overrides: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    holds: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "profile": self.profile,
            "default_channel": self.default_channel,
            "auto_apply": self.auto_apply,
            "repos": [r.to_dict() for r in self.repos],
            "subscriptions": {
                "include": list(self.include),
                "exclude": list(self.exclude),
                "overrides": {k: dict(v) for k, v in self.overrides.items()},
            },
            "holds": dict(self.holds),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AwpackConfig":
        subs = data.get("subscriptions") or {}
        if not isinstance(subs, dict):
            subs = {}
        profile = str(data.get("profile") or "aitherium-fleet").strip()
        is_fleet = profile in ("aitherium-fleet", "fleet", "")
        default_auto = "stage" if is_fleet else "notify"
        default_inc = ["*"] if is_fleet else []
        inc = subs.get("include")
        if inc is None:
            inc = list(default_inc)
        exc = subs.get("exclude") or []
        overrides_raw = subs.get("overrides") or {}
        repos = [
            RepoEntry.from_dict(r)
            for r in (data.get("repos") or [])
            if isinstance(r, dict) and r.get("id")
        ]
        holds = {
            str(k): str(v)
            for k, v in (data.get("holds") or {}).items()
            if str(k).strip()
        }
        return cls(
            schema_version=int(data.get("schema_version") or SCHEMA_VERSION),
            profile=profile,
            default_channel=str(data.get("default_channel") or "stable").strip(),
            auto_apply=str(data.get("auto_apply") or default_auto).strip(),
            repos=repos,
            include=[str(x) for x in inc],
            exclude=[str(x) for x in exc],
            overrides={
                str(k): dict(v)
                for k, v in overrides_raw.items()
                if isinstance(v, dict)
            },
            holds=holds,
        )


def _merge_config_dicts(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for key in ("schema_version", "profile", "default_channel", "auto_apply"):
        if key in overlay and overlay[key] is not None:
            merged[key] = overlay[key]

    # Merge repos by id
    repo_map: Dict[str, Dict[str, Any]] = {}
    for r in base.get("repos") or []:
        if isinstance(r, dict) and r.get("id"):
            repo_map[str(r["id"])] = dict(r)
    for r in overlay.get("repos") or []:
        if isinstance(r, dict) and r.get("id"):
            rid = str(r["id"])
            if rid in repo_map:
                repo_map[rid].update(r)
            else:
                repo_map[rid] = dict(r)
    merged["repos"] = list(repo_map.values())

    base_subs = base.get("subscriptions") or {}
    ov_subs = overlay.get("subscriptions") or {}
    merged_subs: Dict[str, Any] = {
        "include": list(ov_subs["include"]) if "include" in ov_subs else list(base_subs.get("include") or ["*"]),
        "exclude": list(dict.fromkeys(list(base_subs.get("exclude") or []) + list(ov_subs.get("exclude") or []))),
        "overrides": {
            **{k: dict(v) for k, v in (base_subs.get("overrides") or {}).items() if isinstance(v, dict)},
            **{k: dict(v) for k, v in (ov_subs.get("overrides") or {}).items() if isinstance(v, dict)},
        },
    }
    merged["subscriptions"] = merged_subs

    merged_holds = dict(base.get("holds") or {})
    merged_holds.update(overlay.get("holds") or {})
    merged["holds"] = merged_holds
    return merged


def load_config(
    *,
    config_path: Optional[Path] = None,
    system_path: Path = DEFAULT_SYSTEM_CONFIG,
    user_path: Optional[Path] = None,
) -> AwpackConfig:
    """Load merged awpack.yaml config (explicit/env path, or system + user overlay)."""
    env_cfg = os.environ.get("AWPACK_CONFIG", "").strip()
    resolved_user = Path(user_path) if user_path is not None else _default_user_config()
    if config_path is not None:
        paths = [Path(config_path)]
    elif env_cfg:
        paths = [Path(env_cfg)]
    else:
        paths = [system_path, resolved_user]

    merged: Dict[str, Any] = {}
    for p in paths:
        if p.is_file():
            raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            if isinstance(raw, dict):
                merged = _merge_config_dicts(merged, raw) if merged else raw
    return AwpackConfig.from_dict(merged)


def save_config(cfg: AwpackConfig, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        yaml.safe_dump(cfg.to_dict(), sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _selector_matches(selector: str, pkg: PackageEntry) -> bool:
    sel = str(selector or "").strip()
    if not sel:
        return False
    if sel == "*":
        return True
    if sel.startswith("kind:"):
        return pkg.kind == sel.split(":", 1)[1].strip()
    if ":" in sel:
        k, n = sel.split(":", 1)
        if k.strip() in VALID_KINDS:
            return pkg.kind == k.strip() and pkg.name == n.strip()
    return pkg.name == sel


def effective_channel(pkg: PackageEntry, cfg: AwpackConfig) -> str:
    for key in (f"{pkg.kind}:{pkg.name}", pkg.name, f"kind:{pkg.kind}"):
        ov = cfg.overrides.get(key)
        if ov and ov.get("channel"):
            return str(ov["channel"]).strip()
    return cfg.default_channel


def effective_auto_apply(pkg: PackageEntry, cfg: AwpackConfig) -> str:
    for key in (f"{pkg.kind}:{pkg.name}", pkg.name, f"kind:{pkg.kind}"):
        ov = cfg.overrides.get(key)
        if ov and ov.get("auto_apply"):
            return str(ov["auto_apply"]).strip()
    return cfg.auto_apply


def is_subscribed(pkg: PackageEntry, cfg: AwpackConfig) -> Tuple[bool, str]:
    """Evaluate opt-in / opt-out subscription + channel matching for a package."""
    for sel in cfg.exclude:
        if _selector_matches(sel, pkg):
            return False, f"excluded by {sel!r}"
    matched_inc = any(_selector_matches(sel, pkg) for sel in cfg.include)
    if not matched_inc:
        return False, "not matched by subscriptions.include"
    want_ch = effective_channel(pkg, cfg)
    if pkg.channel != want_ch:
        return False, f"channel {pkg.channel!r} != subscribed {want_ch!r}"
    return True, f"subscribed ({want_ch})"


def _resolve_state_dir(state_dir: Optional[Path] = None) -> Path:
    if state_dir is not None:
        return Path(state_dir)
    env_dir = os.environ.get("AWPACK_STATE_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return DEFAULT_SYSTEM_STATE_DIR
    return _default_user_state_dir()


def _fetch_url_bytes(
    url: str,
    timeout: float = 15.0,
    *,
    auth: str = "",
    auth_header: str = "",
) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme in ("", "file"):
        p = Path(urllib.request.url2pathname(parsed.path)) if parsed.scheme == "file" else Path(url)
        return p.read_bytes()
    headers = _build_request_headers(url, auth=auth, auth_header=auth_header)
    req = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as http_exc:
        _raise_http_fetch_error(http_exc, url=url)
        raise


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class AwpackManager:
    """Stateful package manager operating on an endpoint's config + state dir."""

    def __init__(
        self,
        *,
        config_path: Optional[Path] = None,
        state_dir: Optional[Path] = None,
        system_config: Path = DEFAULT_SYSTEM_CONFIG,
        user_config: Optional[Path] = None,
    ) -> None:
        self.config_path = Path(config_path) if config_path is not None else None
        self.system_config = system_config
        self._explicit_user_config = Path(user_config) if user_config is not None else None
        self.state_dir = _resolve_state_dir(state_dir)
        self.cache_dir = self.state_dir / "cache"
        self.state_file = self.state_dir / "state.json"

    @property
    def user_config(self) -> Path:
        if self._explicit_user_config is not None:
            return self._explicit_user_config
        return _default_user_config()

    def _writable_config_path(self) -> Path:
        if self.config_path is not None:
            return self.config_path
        env_cfg = os.environ.get("AWPACK_CONFIG", "").strip()
        if env_cfg:
            return Path(env_cfg)
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            return self.system_config
        return self.user_config

    def load_config(self) -> AwpackConfig:
        return load_config(
            config_path=self.config_path,
            system_path=self.system_config,
            user_path=self.user_config,
        )

    def save_config(self, cfg: AwpackConfig) -> Path:
        target = self._writable_config_path()
        save_config(cfg, target)
        return target

    def load_state(self) -> Dict[str, Any]:
        if self.state_file.is_file():
            try:
                raw = json.loads(self.state_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    raw.setdefault("installed", {})
                    raw.setdefault("staged", {})
                    raw.setdefault("pending_notifications", {})
                    return raw
            except Exception:
                pass
        return {"schema_version": SCHEMA_VERSION, "installed": {}, "staged": {}, "pending_notifications": {}}

    def save_state(self, state: Dict[str, Any]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_file)

    # --- Repository management ---

    def repo_add(
        self,
        repo_id: str,
        url: str,
        public_key: str,
        *,
        enabled: bool = True,
        priority: int = 100,
        auth: str = "",
        auth_header: str = "",
    ) -> RepoEntry:
        if not repo_id.strip() or not url.strip():
            raise AwpackError("repo_id and url are required")
        if not public_key.strip():
            raise AwpackError("public_key is required (fail-closed repo trust)")
        cfg = self.load_config()
        entry = RepoEntry(
            id=repo_id.strip(),
            url=url.strip(),
            public_key=public_key.strip().lower(),
            enabled=enabled,
            priority=priority,
            auth=str(auth or "").strip(),
            auth_header=str(auth_header or "").strip(),
        )
        cfg.repos = [r for r in cfg.repos if r.id != entry.id] + [entry]
        self.save_config(cfg)
        return entry

    def repo_add_community(
        self,
        *,
        repo_id: str = DEFAULT_COMMUNITY_REPO_ID,
        url: str = DEFAULT_COMMUNITY_REPO_URL,
        public_key: str = "",
        auth: str = "aither",
        auth_header: str = "",
        enabled: bool = True,
        priority: int = 90,
    ) -> RepoEntry:
        """Add or update the Aitherium Community AWPACK repository (Ed25519-verified)."""
        env_key = os.environ.get("AITHER_COMMUNITY_AWPACK_PUBLIC_KEY", "").strip()
        key = str(public_key or "").strip() or env_key
        if not key:
            # Attempt to fetch sibling /pubkey endpoint for the community repo
            pubkey_url = ""
            if url.endswith("/repo-index.json"):
                pubkey_url = url[: -len("/repo-index.json")] + "/pubkey"
            if pubkey_url:
                try:
                    raw = _fetch_url_bytes(pubkey_url, auth=auth, auth_header=auth_header)
                    doc = json.loads(raw.decode("utf-8"))
                    if isinstance(doc, dict):
                        key = str(doc.get("public_key_hex") or doc.get("public_key") or "").strip()
                except Exception as exc:
                    raise AwpackError(
                        f"could not fetch community public key from {pubkey_url}: {exc}; "
                        "pass --public-key explicitly"
                    ) from exc
        if not key:
            raise AwpackError(
                "public_key is required for community repo "
                "(pass --public-key or set AITHER_COMMUNITY_AWPACK_PUBLIC_KEY)"
            )
        return self.repo_add(
            repo_id,
            url,
            key,
            enabled=enabled,
            priority=priority,
            auth=auth,
            auth_header=auth_header,
        )

    def repo_list(self) -> List[Dict[str, Any]]:
        cfg = self.load_config()
        out = []
        for r in sorted(cfg.repos, key=lambda x: (-x.priority, x.id)):
            cached = self.cache_dir / f"{r.id}.json"
            d = r.to_public_dict()
            d["synced"] = cached.is_file()
            out.append(d)
        return out

    def repo_sync(self, repo_id: Optional[str] = None) -> List[Dict[str, Any]]:
        cfg = self.load_config()
        targets = [
            r for r in cfg.repos
            if r.enabled and (repo_id is None or r.id == repo_id)
        ]
        if repo_id and not targets:
            raise AwpackError(f"repository not found or disabled: {repo_id}")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        results: List[Dict[str, Any]] = []
        for repo in targets:
            raw_bytes = _fetch_url_bytes(
                repo.url,
                auth=repo.auth,
                auth_header=repo.auth_header,
            )
            try:
                index_dict = json.loads(raw_bytes.decode("utf-8"))
            except Exception as exc:
                raise SignatureVerificationError(f"repo {repo.id}: invalid JSON: {exc}") from exc

            ok, reason = verify_repo_index(
                index_dict,
                trusted_public_keys=[repo.public_key] if repo.public_key else [],
            )
            if not ok:
                raise SignatureVerificationError(f"repo {repo.id}: {reason}")

            cache_path = self.cache_dir / f"{repo.id}.json"
            tmp = cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(index_dict, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, cache_path)
            results.append({
                "repo_id": repo.id,
                "verified": True,
                "packages": len(index_dict.get("packages") or []),
                "generated_at": index_dict.get("generated_at", ""),
            })
        return results

    def _load_verified_packages(self, cfg: AwpackConfig) -> List[PackageEntry]:
        pkgs: List[PackageEntry] = []
        for repo in sorted(cfg.repos, key=lambda x: (-x.priority, x.id)):
            if not repo.enabled:
                continue
            cache_path = self.cache_dir / f"{repo.id}.json"
            if not cache_path.is_file():
                continue
            try:
                index_dict = json.loads(cache_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            ok, _ = verify_repo_index(
                index_dict,
                trusted_public_keys=[repo.public_key] if repo.public_key else [],
            )
            if not ok:
                continue
            for item in index_dict.get("packages") or []:
                if isinstance(item, dict) and item.get("name"):
                    pkgs.append(PackageEntry.from_dict(item, repo_id=repo.id))
        return pkgs

    # --- Subscription & hold management ---

    def subscribe(
        self,
        selector: str,
        *,
        channel: Optional[str] = None,
        auto_apply: Optional[str] = None,
    ) -> AwpackConfig:
        sel = selector.strip()
        if not sel:
            raise AwpackError("selector cannot be empty")
        if channel is not None and channel not in VALID_CHANNELS:
            raise AwpackError(f"invalid channel {channel!r}; expected one of {VALID_CHANNELS}")
        if auto_apply is not None and auto_apply not in VALID_AUTO_APPLY:
            raise AwpackError(f"invalid auto_apply {auto_apply!r}; expected one of {VALID_AUTO_APPLY}")
        cfg = self.load_config()
        cfg.exclude = [x for x in cfg.exclude if x != sel]
        if sel not in cfg.include:
            cfg.include.append(sel)
        if channel is not None or auto_apply is not None:
            ov = dict(cfg.overrides.get(sel) or {})
            if channel is not None:
                ov["channel"] = channel
            if auto_apply is not None:
                ov["auto_apply"] = auto_apply
            cfg.overrides[sel] = ov
        self.save_config(cfg)
        return cfg

    def unsubscribe(self, selector: str) -> AwpackConfig:
        sel = selector.strip()
        if not sel:
            raise AwpackError("selector cannot be empty")
        cfg = self.load_config()
        cfg.include = [x for x in cfg.include if x != sel]
        if sel not in cfg.exclude and sel != "*":
            cfg.exclude.append(sel)
        self.save_config(cfg)
        return cfg

    def hold(self, pkg_name: str, version: str = "*") -> AwpackConfig:
        name = pkg_name.strip()
        if not name:
            raise AwpackError("package name required")
        cfg = self.load_config()
        cfg.holds[name] = str(version or "*").strip()
        self.save_config(cfg)
        return cfg

    def unhold(self, pkg_name: str) -> AwpackConfig:
        name = pkg_name.strip()
        cfg = self.load_config()
        cfg.holds.pop(name, None)
        self.save_config(cfg)
        return cfg

    # --- Discovery, check, upgrade, rollback ---

    def list_packages(
        self,
        *,
        kind: Optional[str] = None,
        subscribed_only: bool = False,
    ) -> List[Dict[str, Any]]:
        cfg = self.load_config()
        state = self.load_state()
        installed = state.get("installed") or {}
        staged = state.get("staged") or {}
        all_pkgs = self._load_verified_packages(cfg)

        # Map (name, version) -> yank_reason for quick installed-yank warnings
        yanked_map: Dict[Tuple[str, str], str] = {}
        for p in all_pkgs:
            if p.yanked:
                yanked_map[(p.name, p.version)] = p.yank_reason or "revoked"

        rows: List[Dict[str, Any]] = []
        for pkg in all_pkgs:
            if kind and pkg.kind != kind:
                continue
            sub_ok, sub_reason = is_subscribed(pkg, cfg)
            if subscribed_only and not sub_ok:
                continue
            inst = installed.get(pkg.name) or {}
            stg = staged.get(pkg.name) or {}
            inst_ver = inst.get("version")
            inst_yank_reason = yanked_map.get((pkg.name, str(inst_ver))) if inst_ver else None
            security_warning = ""
            if inst_yank_reason is not None:
                security_warning = (
                    f"SECURITY WARNING: installed {pkg.name}@{inst_ver} has been yanked "
                    f"({inst_yank_reason}); run `awpack rollback {pkg.name}` to revert."
                )
            rows.append({
                "name": pkg.name,
                "kind": pkg.kind,
                "version": pkg.version,
                "channel": pkg.channel,
                "repo_id": pkg.repo_id,
                "subscribed": sub_ok,
                "subscription_reason": sub_reason,
                "auto_apply": effective_auto_apply(pkg, cfg),
                "held": pkg.name in cfg.holds,
                "installed_version": inst_ver,
                "staged_version": stg.get("version"),
                "requires_entitlement": pkg.requires_entitlement,
                "yanked": pkg.yanked,
                "yank_reason": pkg.yank_reason,
                "installed_yanked": inst_yank_reason is not None,
                "security_warning": security_warning,
                "artifact": pkg.artifact,
                "sha256": pkg.sha256,
                "summary": pkg.summary,
                "metadata": dict(pkg.metadata),
            })
        return rows

    def check(
        self,
        *,
        package: Optional[str] = None,
        kind: Optional[str] = None,
        hardware: Optional[HostHardware] = None,
        allow_unsubscribed: bool = False,
        force_reinstall: bool = False,
    ) -> List[Dict[str, Any]]:
        cfg = self.load_config()
        state = self.load_state()
        installed = state.get("installed") or {}
        hw = hardware if hardware is not None else detect_host_hardware()
        repo_by_id = {r.id: r for r in cfg.repos}
        all_pkgs = self._load_verified_packages(cfg)

        # Track yanked versions for installed security warnings & best-version filtering
        yanked_by_ver: Dict[Tuple[str, str], PackageEntry] = {}
        best_clean_catalog: Dict[str, PackageEntry] = {}
        best_any_catalog: Dict[str, PackageEntry] = {}
        best_clean_roots: Dict[str, PackageEntry] = {}
        best_any_roots: Dict[str, PackageEntry] = {}

        for pkg in all_pkgs:
            if pkg.yanked:
                yanked_by_ver[(pkg.name, pkg.version)] = pkg

            want_ch = effective_channel(pkg, cfg)
            if pkg.channel == want_ch or (allow_unsubscribed and package and pkg.name == package):
                prev_any = best_any_catalog.get(pkg.name)
                if prev_any is None or _version_key(pkg.version) > _version_key(prev_any.version):
                    best_any_catalog[pkg.name] = pkg
                if not pkg.yanked:
                    prev_clean = best_clean_catalog.get(pkg.name)
                    if (
                        prev_clean is None
                        or _version_key(pkg.version) > _version_key(prev_clean.version)
                    ):
                        best_clean_catalog[pkg.name] = pkg

            if package and pkg.name != package:
                continue
            if kind and pkg.kind != kind:
                continue
            sub_ok, _ = is_subscribed(pkg, cfg)
            if not sub_ok and not allow_unsubscribed:
                continue
            prev_r_any = best_any_roots.get(pkg.name)
            if prev_r_any is None or _version_key(pkg.version) > _version_key(prev_r_any.version):
                best_any_roots[pkg.name] = pkg
            if not pkg.yanked:
                prev_r_clean = best_clean_roots.get(pkg.name)
                if (
                    prev_r_clean is None
                    or _version_key(pkg.version) > _version_key(prev_r_clean.version)
                ):
                    best_clean_roots[pkg.name] = pkg

        # Build effective catalog and root selection (prefer highest non-yanked; fall back
        # to yanked entry when only yanked versions exist or when the only newer release is yanked).
        best_catalog: Dict[str, PackageEntry] = {}
        for pname, any_pkg in best_any_catalog.items():
            best_catalog[pname] = best_clean_catalog.get(pname) or any_pkg

        best_roots: Dict[str, PackageEntry] = {}
        for pname, any_pkg in best_any_roots.items():
            clean_pkg = best_clean_roots.get(pname)
            cur_ver = (installed.get(pname) or {}).get("version")
            if clean_pkg is None:
                best_roots[pname] = any_pkg
            elif (
                any_pkg.yanked
                and cur_ver
                and _version_key(clean_pkg.version) <= _version_key(cur_ver)
                and _version_key(any_pkg.version) > _version_key(cur_ver)
            ):
                # The only newer release than installed is yanked -> surface refusal explicitly
                best_roots[pname] = any_pkg
            else:
                best_roots[pname] = clean_pkg

        # Deterministic root order before topological sort
        ordered_roots = [best_roots[n] for n in sorted(best_roots.keys())]
        resolved = resolve_dependencies(ordered_roots, best_catalog)

        # Evaluate hardware compatibility & yanked status (propagating to dependents)
        hw_status: Dict[str, Tuple[bool, str]] = {}
        yank_dep_reason: Dict[str, str] = {}
        for pkg in resolved:
            ok_hw, hw_reason = check_hardware_compatibility(pkg, hw)
            dep_yank = ""
            for req in pkg.requires:
                _, dep_name = _parse_req(req)
                if ok_hw:
                    dep_ok, dep_reason = hw_status.get(dep_name, (True, ""))
                    if not dep_ok:
                        ok_hw = False
                        hw_reason = f"dependency {dep_name!r} incompatible: {dep_reason}"
                if not dep_yank:
                    dep_pkg = best_catalog.get(dep_name)
                    if dep_pkg is not None and dep_pkg.yanked:
                        dep_yank = f"dependency {dep_name!r}@{dep_pkg.version} is yanked" + (
                            f": {dep_pkg.yank_reason}" if dep_pkg.yank_reason else ""
                        )
                    elif yank_dep_reason.get(dep_name):
                        dep_yank = f"dependency {dep_name!r} blocked: {yank_dep_reason[dep_name]}"
            hw_status[pkg.name] = (ok_hw, hw_reason)
            if dep_yank:
                yank_dep_reason[pkg.name] = dep_yank

        plan: List[Dict[str, Any]] = []
        for pkg in resolved:
            name = pkg.name
            inst = installed.get(name) or {}
            cur_ver = inst.get("version")
            policy = effective_auto_apply(pkg, cfg)
            held_pin = cfg.holds.get(name)
            ok_hw, hw_reason = hw_status[name]
            is_dep_pulled = name not in best_roots
            repo = repo_by_id.get(pkg.repo_id)

            inst_yank_entry = yanked_by_ver.get((name, str(cur_ver))) if cur_ver else None
            installed_yanked = inst_yank_entry is not None
            installed_yank_reason = (
                (inst_yank_entry.yank_reason or "revoked") if inst_yank_entry else ""
            )
            security_warning = ""
            if installed_yanked:
                security_warning = (
                    f"SECURITY WARNING: installed {name}@{cur_ver} has been yanked "
                    f"({installed_yank_reason}); run `awpack rollback {name}` to revert."
                )

            if pkg.yanked:
                action = "yanked"
                y_detail = pkg.yank_reason or "revoked"
                if installed_yanked and cur_ver == pkg.version:
                    reason = security_warning
                elif cur_ver:
                    reason = (
                        f"refusing upgrade to yanked version {pkg.version} ({y_detail}); "
                        f"keep {cur_ver} or run `awpack rollback {name}`"
                    )
                else:
                    reason = f"refusing yanked version {pkg.version} ({y_detail})"
            elif name in yank_dep_reason:
                action = "yanked"
                reason = f"refusing install: {yank_dep_reason[name]}"
            elif not ok_hw:
                action = "incompatible_hardware"
                reason = hw_reason
            elif held_pin is not None:
                action = "held"
                reason = f"pinned/held ({held_pin})"
            elif (
                cur_ver
                and _version_key(pkg.version) <= _version_key(cur_ver)
                and not force_reinstall
            ):
                if installed_yanked:
                    action = "yanked"
                    reason = security_warning
                else:
                    action = "up-to-date"
                    reason = f"installed {cur_ver} >= {pkg.version}"
            else:
                if policy == "apply":
                    action = "upgrade" if cur_ver else "install"
                elif policy == "stage":
                    action = "stage"
                elif policy == "notify":
                    action = "notify"
                else:
                    action = "manual"
                reason = f"{cur_ver or 'none'} -> {pkg.version} (policy={policy})"
                if is_dep_pulled:
                    reason += " [dependency]"

            plan.append({
                "name": pkg.name,
                "kind": pkg.kind,
                "repo_id": pkg.repo_id,
                "channel": pkg.channel,
                "installed_version": cur_ver,
                "target_version": pkg.version,
                "action": action,
                "auto_apply": policy,
                "held": held_pin is not None,
                "hardware_compatible": ok_hw,
                "dependency": is_dep_pulled,
                "requires": list(pkg.requires),
                "mirrors": list(pkg.mirrors),
                "preferred_urls": pkg.preferred_urls(),
                "constraints": dict(pkg.constraints),
                "atomic_symlink": bool(pkg.metadata.get("atomic_symlink", pkg.kind in ATOMIC_SYMLINK_KINDS)),
                "requires_entitlement": pkg.requires_entitlement,
                "repo_auth": repo.auth if repo is not None else "",
                "yanked": pkg.yanked or (name in yank_dep_reason),
                "yank_reason": pkg.yank_reason or yank_dep_reason.get(name, ""),
                "installed_yanked": installed_yanked,
                "installed_yank_reason": installed_yank_reason,
                "security_warning": security_warning,
                "reason": reason,
                "artifact": pkg.artifact,
                "sha256": pkg.sha256,
                "metadata": dict(pkg.metadata),
            })
        return plan

    def upgrade(
        self,
        *,
        package: Optional[str] = None,
        kind: Optional[str] = None,
        dry_run: bool = False,
        force_apply: bool = False,
        hardware: Optional[HostHardware] = None,
        executor: Optional[Callable[[Dict[str, Any], str], Dict[str, Any]]] = None,
        use_executors: bool = False,
        cmd_runner: Optional[CommandRunner] = None,
        post_verify: Optional[Callable[[Dict[str, Any], Path], bool]] = None,
        continue_on_error: bool = False,
        only_apply: bool = False,
        allow_unsubscribed: bool = False,
        force_reinstall: bool = False,
    ) -> Dict[str, Any]:
        if executor is None and (use_executors or cmd_runner is not None or post_verify is not None):
            executor = make_kind_executor(
                state_dir=self.state_dir,
                cmd_runner=cmd_runner,
                post_verify=post_verify,
            )
        cfg = self.load_config()
        repo_by_id = {r.id: r for r in cfg.repos}
        plan = self.check(
            package=package,
            kind=kind,
            hardware=hardware,
            allow_unsubscribed=allow_unsubscribed,
            force_reinstall=force_reinstall,
        )
        state = self.load_state()
        installed = state.setdefault("installed", {})
        staged = state.setdefault("staged", {})
        notified = state.setdefault("pending_notifications", {})

        results: List[Dict[str, Any]] = []
        mutated = False

        for item in plan:
            act = item["action"]
            name = item["name"]
            if act in ("up-to-date", "held", "incompatible_hardware", "yanked"):
                results.append({**item, "executed": False, "outcome": act})
                continue

            effective_mode = "apply" if force_apply else (
                "apply" if act in ("install", "upgrade") else act
            )

            if only_apply and effective_mode != "apply":
                results.append({**item, "executed": False, "outcome": f"skipped:{effective_mode}"})
                continue

            if dry_run:
                results.append({**item, "executed": False, "outcome": f"dry-run:{effective_mode}"})
                continue

            if effective_mode in ("notify", "manual"):
                notified[name] = {
                    "kind": item["kind"],
                    "repo_id": item["repo_id"],
                    "installed_version": item["installed_version"],
                    "available_version": item["target_version"],
                    "artifact": item["artifact"],
                    "mirrors": item["mirrors"],
                    "sha256": item["sha256"],
                    "notified_at": _utc_now(),
                }
                mutated = True
                results.append({**item, "executed": False, "outcome": effective_mode})
                continue

            exec_info: Dict[str, Any] = {}
            if executor is not None:
                repo = repo_by_id.get(item.get("repo_id", ""))
                exec_item = item
                if repo is not None and repo.auth_header:
                    # Pass transient auth_header only to the live executor, never into results/state
                    exec_item = {**item, "repo_auth_header": repo.auth_header}
                try:
                    exec_info = executor(exec_item, effective_mode) or {}
                except AwpackError as exc:
                    if not continue_on_error:
                        raise
                    results.append({
                        **item,
                        "executed": False,
                        "outcome": "error",
                        "error": str(exc),
                    })
                    continue
                if exec_info.get("skipped"):
                    results.append({
                        **item,
                        "executed": False,
                        "outcome": "skipped",
                        "reason": str(exec_info.get("reason") or "skipped by executor"),
                        "exec": exec_info,
                    })
                    continue

            if effective_mode == "stage":
                staged[name] = {
                    "kind": item["kind"],
                    "version": item["target_version"],
                    "repo_id": item["repo_id"],
                    "channel": item["channel"],
                    "artifact": item["artifact"],
                    "mirrors": item["mirrors"],
                    "sha256": item["sha256"],
                    "staged_at": _utc_now(),
                    "metadata": item["metadata"],
                }
                mutated = True
                results.append({**item, "executed": True, "outcome": "staged", "exec": exec_info})
                continue

            # effective_mode == "apply"
            # Perform atomic symlink swap if configured via metadata or executor
            symlink_path_str = str(exec_info.get("symlink_path") or item["metadata"].get("symlink_path") or "").strip()
            bundle_path_str = str(exec_info.get("bundle_path") or item["metadata"].get("bundle_path") or "").strip()
            snapshot_dir_str = str(exec_info.get("snapshot_dir") or "").strip()
            raw_facets = exec_info.get("facets")
            facets_record = dict(raw_facets) if isinstance(raw_facets, dict) else {}
            if item.get("atomic_symlink") and symlink_path_str and bundle_path_str:
                atomic_symlink_swap(Path(symlink_path_str).expanduser(), Path(bundle_path_str).expanduser())

            prev = installed.get(name)
            history = list((prev or {}).get("history") or [])
            if prev and prev.get("version"):
                history.append({
                    "version": prev["version"],
                    "kind": prev.get("kind", item["kind"]),
                    "repo_id": prev.get("repo_id", ""),
                    "channel": prev.get("channel", ""),
                    "artifact": prev.get("artifact", ""),
                    "mirrors": list(prev.get("mirrors") or []),
                    "sha256": prev.get("sha256", ""),
                    "installed_at": prev.get("installed_at", ""),
                    "symlink_path": prev.get("symlink_path", ""),
                    "bundle_path": prev.get("bundle_path", ""),
                    "snapshot_dir": prev.get("snapshot_dir", ""),
                    "facets": dict(prev.get("facets") or {}),
                    "metadata": dict(prev.get("metadata") or {}),
                })
            installed[name] = {
                "kind": item["kind"],
                "version": item["target_version"],
                "repo_id": item["repo_id"],
                "channel": item["channel"],
                "artifact": item["artifact"],
                "mirrors": item["mirrors"],
                "sha256": item["sha256"],
                "installed_at": _utc_now(),
                "symlink_path": symlink_path_str,
                "bundle_path": bundle_path_str,
                "snapshot_dir": snapshot_dir_str,
                "facets": facets_record,
                "metadata": item["metadata"],
                "history": history[-10:],
            }
            staged.pop(name, None)
            notified.pop(name, None)
            mutated = True
            results.append({**item, "executed": True, "outcome": "applied", "exec": exec_info})

        if mutated and not dry_run:
            self.save_state(state)

        return {
            "dry_run": dry_run,
            "count": len(results),
            "results": results,
        }

    def rollback(
        self,
        pkg_name: str,
        *,
        dry_run: bool = False,
        executor: Optional[Callable[[Dict[str, Any], str], Dict[str, Any]]] = None,
        use_executors: bool = False,
        cmd_runner: Optional[CommandRunner] = None,
    ) -> Dict[str, Any]:
        state = self.load_state()
        installed = state.setdefault("installed", {})
        cur = installed.get(pkg_name)
        if not cur:
            raise AwpackError(f"package {pkg_name!r} is not installed")
        history = list(cur.get("history") or [])
        snap_str = str(cur.get("snapshot_dir") or "").strip()
        snap_path = Path(snap_str).expanduser() if snap_str else None
        has_multifacet_snap = bool(snap_path and (snap_path / "multifacet-rollback.json").is_file())

        if not history and not has_multifacet_snap:
            raise AwpackError(f"package {pkg_name!r} has no previous version to roll back to")

        target = history[-1] if history else None
        out = {
            "name": pkg_name,
            "kind": (target or cur).get("kind", cur.get("kind", "")),
            "from_version": cur.get("version"),
            "to_version": target.get("version") if target else None,
            "artifact": target.get("artifact", "") if target else "",
            "sha256": target.get("sha256", "") if target else "",
            "symlink_path": target.get("symlink_path", "") if target else "",
            "bundle_path": target.get("bundle_path", "") if target else "",
            "snapshot_dir": snap_str,
            "facets": dict(cur.get("facets") or {}),
            "dry_run": dry_run,
        }
        if dry_run:
            return out

        exec_info: Dict[str, Any] = {}
        if executor is not None:
            exec_info = executor(out, "rollback") or {}
        elif has_multifacet_snap and snap_path is not None:
            exec_info = _rollback_multifacet_snapshot(
                snap_path,
                cmd_runner=cmd_runner or _default_cmd_runner,
            )
        elif use_executors and out["kind"] == "ui" and snap_path is not None and snap_path.is_dir():
            exec_info = _rollback_ui_snapshot(
                snap_path,
                cmd_runner=cmd_runner or _default_cmd_runner,
            )

        if out["symlink_path"] and out["bundle_path"]:
            atomic_symlink_swap(Path(out["symlink_path"]).expanduser(), Path(out["bundle_path"]).expanduser())

        if target is not None:
            restored = dict(target)
            restored["history"] = history[:-1]
            restored["rolled_back_at"] = _utc_now()
            installed[pkg_name] = restored
        else:
            installed.pop(pkg_name, None)
        self.save_state(state)
        out["exec"] = exec_info
        return out


def publish_package(
    index_path: Path,
    package: PackageEntry,
    private_key_hex: str,
    *,
    repo_id: str = "aitherium-official",
    yanked: Optional[bool] = None,
    yank_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Upsert a package entry into a repo-index.json and sign it with Ed25519.

    Supports signed revocation via ``yanked=True`` / ``yank_reason="..."`` (or on
    ``package.yanked``); when yanking an already-published entry without providing
    ``package.artifact``, the existing entry's artifact/sha256/metadata are preserved.
    """
    if yanked is not None:
        package.yanked = bool(yanked)
    if yank_reason is not None:
        package.yank_reason = str(yank_reason).strip()

    if package.kind not in VALID_KINDS:
        raise AwpackError(f"invalid kind {package.kind!r}; expected one of {VALID_KINDS}")
    if package.channel not in VALID_CHANNELS:
        raise AwpackError(f"invalid channel {package.channel!r}; expected one of {VALID_CHANNELS}")
    if package.kind == "stack" and not package.artifact and package.name:
        package.artifact = f"meta://stack/{package.name}"

    if index_path.is_file():
        existing = json.loads(index_path.read_text(encoding="utf-8"))
        packages_raw = list(existing.get("packages") or [])
        repo_id = str(existing.get("repo_id") or repo_id)
    else:
        packages_raw = []

    prior_entry: Optional[Dict[str, Any]] = None
    for p in packages_raw:
        if (
            p.get("name") == package.name
            and p.get("version") == package.version
            and p.get("channel") == package.channel
        ):
            prior_entry = p
            break

    if package.yanked and not package.artifact and prior_entry is not None:
        merged = PackageEntry.from_dict(prior_entry)
        merged.yanked = True
        merged.yank_reason = package.yank_reason or merged.yank_reason
        merged.yanked_at = package.yanked_at or _utc_now()
        package = merged

    if not package.name or not package.version or not package.artifact:
        raise AwpackError("package name, version, and artifact are required")

    if not package.released_at:
        package.released_at = _utc_now()
    if package.yanked and not package.yanked_at:
        package.yanked_at = _utc_now()

    entry_dict = package.to_dict(include_repo=False)
    packages_raw = [
        p for p in packages_raw
        if not (
            p.get("name") == package.name
            and p.get("version") == package.version
            and p.get("channel") == package.channel
        )
    ]
    packages_raw.append(entry_dict)
    packages_raw.sort(key=lambda p: (str(p.get("kind", "")), str(p.get("name", "")), str(p.get("version", ""))))

    unsigned = {
        "schema_version": SCHEMA_VERSION,
        "repo_id": repo_id,
        "generated_at": _utc_now(),
        "channels": list(VALID_CHANNELS),
        "packages": packages_raw,
    }
    signed = sign_repo_index(unsigned, private_key_hex)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = index_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(signed, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, index_path)
    return signed


publish_entry = publish_package
