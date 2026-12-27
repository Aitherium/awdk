"""Native Home-Lab Hub for AitherOS (`adk homelab`).

Runs a self-contained, zero-cloud, private-LAN-only hub on the primary machine:
  - Persistent hub keypair stored at ``~/.aither/homelab/hub_key.json`` (mode 0600)
    with a short 16-hex SHA-256 public-key fingerprint.
  - Serves ``/health`` and the standard ``/v1/nodes/...`` enrollment, heartbeat,
    list, and revoke endpoints on private RFC1918 / loopback addresses ONLY
    (public source IPs are rejected with HTTP 403).
  - Strictly disables remote command execution (``remote_exec = False``).
  - Mints one-time, 15-minute (configurable TTL) join codes encoded as compact
    ``ahlab1:<base64url(json)>`` tokens pinning ``(hub_url, fingerprint, code)``.
  - Rate-limits failed join attempts per client IP (10 wrong tries -> 60s block)
    without disrupting already-joined devices.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import ipaddress
import json
import logging
import os
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger("adk.homelab_hub")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 47940
DEFAULT_MODEL_URL = "http://127.0.0.1:8090/v1"
DEFAULT_INVITE_TTL = 900
ONLINE_WINDOW_SECONDS = 150
RATE_LIMIT_MAX_FAILS = 10
RATE_LIMIT_WINDOW_SECONDS = 60.0
RATE_LIMIT_BLOCK_SECONDS = 60.0
JOIN_TOKEN_PREFIX = "ahlab1:"
REMOTE_EXEC_ENABLED = False

_PRIVATE_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


class HubFingerprintMismatchError(RuntimeError):
    """Raised when a hub's reported fingerprint does not match the pinned key."""


def homelab_dir(base_dir: Optional[Path] = None) -> Path:
    """Return the Home-Lab state directory (``~/.aither/homelab`` or ``$AITHER_HOMELAB_DIR``)."""
    if base_dir is not None:
        return Path(base_dir)
    override = (os.environ.get("AITHER_HOMELAB_DIR") or "").strip()
    if override:
        return Path(override)
    return Path.home() / ".aither" / "homelab"


def _write_private_json(path: Path, data: Dict[str, Any]) -> None:
    """Atomically write JSON with owner-only permissions (0600 on POSIX)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path.parent, 0o700)
        except OSError as exc:
            log.debug("could not chmod 0700 on %s: %s", path.parent, exc)
    payload = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp = path.with_suffix(f"{path.suffix}.{os.getpid()}.{threading.get_ident()}.tmp")
    if os.name != "nt":
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, payload)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError as exc:
            log.debug("could not chmod 0600 on %s: %s", path, exc)
    else:
        tmp.write_bytes(payload)
        os.replace(tmp, path)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _generate_keypair() -> Tuple[str, bytes, bytes]:
    """Generate an Ed25519 keypair, falling back to HMAC-SHA256 if cryptography is absent."""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import (
            Encoding,
            NoEncryption,
            PrivateFormat,
            PublicFormat,
        )

        priv = Ed25519PrivateKey.generate()
        priv_bytes = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        pub_bytes = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        return "ed25519", pub_bytes, priv_bytes
    except ImportError:
        priv_bytes = secrets.token_bytes(32)
        pub_bytes = hashlib.sha256(b"aither-homelab-pub:" + priv_bytes).digest()
        return "hmac-sha256", pub_bytes, priv_bytes


def compute_fingerprint(pubkey_bytes: bytes) -> str:
    """Return the short 16-hex SHA-256 public-key fingerprint."""
    return hashlib.sha256(pubkey_bytes).hexdigest()[:16]


def load_or_create_hub_identity(base_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load or create ``hub_key.json`` (mode 0600) with keypair, fingerprint, and owner token."""
    key_path = homelab_dir(base_dir) / "hub_key.json"
    if key_path.is_file():
        try:
            data = json.loads(key_path.read_text(encoding="utf-8"))
            if (
                isinstance(data, dict)
                and data.get("public_key")
                and data.get("fingerprint")
                and data.get("owner_token")
            ):
                return data
        except (OSError, ValueError) as exc:
            log.warning("Could not parse existing hub_key.json; regenerating: %s", exc)

    alg, pub_bytes, priv_bytes = _generate_keypair()
    identity = {
        "alg": alg,
        "public_key": _b64u_encode(pub_bytes),
        "private_key": _b64u_encode(priv_bytes),
        "fingerprint": compute_fingerprint(pub_bytes),
        "owner_token": secrets.token_hex(32),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _write_private_json(key_path, identity)
    return identity


def load_owner_token(base_dir: Optional[Path] = None) -> str:
    """Return the local Home-Lab Hub owner token if ``hub_key.json`` exists, else ''."""
    key_path = homelab_dir(base_dir) / "hub_key.json"
    if not key_path.is_file():
        return ""
    try:
        data = json.loads(key_path.read_text(encoding="utf-8"))
        return str(data.get("owner_token") or "").strip() if isinstance(data, dict) else ""
    except (OSError, ValueError):
        return ""


def is_private_client_ip(addr: str) -> bool:
    """True iff *addr* is a loopback, RFC1918 private, link-local, or IPv6 ULA host."""
    raw = (addr or "").strip()
    if not raw:
        return False
    if raw.startswith("[") and "]" in raw:
        raw = raw[1 : raw.index("]")]
    elif raw.count(":") == 1 and "." in raw:
        raw = raw.split(":", 1)[0]
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_unspecified or ip.is_multicast:
        return False
    return any(ip in net for net in _PRIVATE_NETWORKS)


def is_allowed_bind_host(host: str) -> bool:
    """True for localhost, unspecified LAN bind (0.0.0.0 / ::), or private LAN IPs."""
    raw = (host or "").strip()
    if raw.lower() in ("localhost", "0.0.0.0", "::"):
        return True
    return is_private_client_ip(raw)


def _detect_lan_ip() -> str:
    """Best-effort private IPv4 address for advertising a 0.0.0.0-bound hub."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("192.0.2.1", 9))
            candidate = sock.getsockname()[0]
        finally:
            sock.close()
        if is_private_client_ip(candidate):
            return candidate
    except OSError as exc:
        log.debug("LAN IP detection fell back to loopback: %s", exc)
    return "127.0.0.1"


def is_join_token(value: str) -> bool:
    """True when *value* is an ``ahlab1:...`` pinned Home-Lab join token."""
    return (value or "").strip().startswith(JOIN_TOKEN_PREFIX)


def encode_join_token(hub_url: str, fingerprint: str, code: str) -> str:
    """Encode ``(hub_url, fingerprint, one_time_code)`` into an ``ahlab1:...`` string."""
    clean_url = (hub_url or "").strip().rstrip("/")
    clean_fp = (fingerprint or "").strip().lower()
    clean_code = (code or "").strip()
    if not clean_url or not clean_fp or not clean_code:
        raise ValueError("hub_url, fingerprint, and code are all required")
    body = json.dumps(
        {"u": clean_url, "fp": clean_fp, "c": clean_code},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return JOIN_TOKEN_PREFIX + _b64u_encode(body)


def decode_join_token(token: str) -> Dict[str, str]:
    """Decode an ``ahlab1:...`` join token into ``{hub_url, fingerprint, code}``."""
    raw = (token or "").strip()
    if not raw.startswith(JOIN_TOKEN_PREFIX):
        raise ValueError("Join token must start with 'ahlab1:'")
    encoded = raw[len(JOIN_TOKEN_PREFIX) :]
    try:
        data = json.loads(_b64u_decode(encoded).decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Malformed Home-Lab join token: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("Malformed Home-Lab join token payload")
    hub_url = str(data.get("u") or "").strip().rstrip("/")
    fp = str(data.get("fp") or "").strip().lower()
    code = str(data.get("c") or "").strip()
    if not hub_url or not fp or not code:
        raise ValueError("Home-Lab join token missing hub_url, fingerprint, or code")
    parsed = urllib.parse.urlparse(hub_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid hub URL in join token: {hub_url!r}")
    return {"hub_url": hub_url, "fingerprint": fp, "code": code}


def verify_hub_fingerprint(
    hub_url: str,
    expected_fingerprint: str,
    *,
    timeout: float = 10.0,
) -> Dict[str, Any]:
    """Fetch ``GET {hub_url}/health`` and verify its pinned public-key fingerprint.

    Raises:
        HubFingerprintMismatchError: if the hub reports a different or missing key.
        RuntimeError: if the hub could not be reached or answered non-200.
    """
    expected = (expected_fingerprint or "").strip().lower()
    if not expected:
        raise ValueError("expected_fingerprint must be non-empty")
    health_url = f"{hub_url.rstrip('/')}/health"
    req = urllib.request.Request(health_url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"Hub health check failed with HTTP {exc.code} at {health_url}"
        ) from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise ConnectionError(f"Could not reach hub at {health_url}: {exc}") from exc

    if status != 200:
        raise RuntimeError(f"Hub health check returned HTTP {status} at {health_url}")
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise HubFingerprintMismatchError(
            f"Hub at {health_url} returned non-JSON health response; refusing to send join code"
        ) from exc
    if not isinstance(data, dict):
        raise HubFingerprintMismatchError(
            f"Hub at {health_url} returned invalid health payload; refusing to send join code"
        )
    actual = str(data.get("fingerprint") or "").strip().lower()
    if not actual or not hmac.compare_digest(actual, expected):
        raise HubFingerprintMismatchError(
            f"Hub fingerprint mismatch at {hub_url} "
            f"(expected {expected}, got {actual or 'none'}) — "
            "refusing to send join code (possible impostor or MITM hub)"
        )
    return data


def _extract_bearer(headers: Any) -> str:
    auth = str(headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class HomeLabStore:
    """Thread-safe persistent store for Home-Lab Hub devices, invites, and revocations."""

    def __init__(
        self,
        base_dir: Optional[Path] = None,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        model_url: str = DEFAULT_MODEL_URL,
    ) -> None:
        self.base_dir = homelab_dir(base_dir)
        self.state_path = self.base_dir / "state.json"
        self.identity = load_or_create_hub_identity(self.base_dir)
        self.host = host
        self.port = int(port)
        self.model_url = (model_url or DEFAULT_MODEL_URL).rstrip("/")
        self.remote_exec = REMOTE_EXEC_ENABLED
        self._lock = threading.RLock()
        self._state_mtime: float = 0.0
        self._devices: Dict[str, Dict[str, Any]] = {}
        self._invites: Dict[str, Dict[str, Any]] = {}
        self._revoked: Dict[str, str] = {}
        self._fails: Dict[str, List[float]] = {}
        self._blocked_until: Dict[str, float] = {}
        self._load_state(initial=True)

    @property
    def fingerprint(self) -> str:
        return str(self.identity["fingerprint"])

    @property
    def owner_token(self) -> str:
        return str(self.identity["owner_token"])

    @property
    def hub_url(self) -> str:
        adv_host = _detect_lan_ip() if self.host in ("0.0.0.0", "::", "") else self.host
        return f"http://{adv_host}:{self.port}"

    def _load_state(self, *, initial: bool = False) -> None:
        with self._lock:
            if not self.state_path.is_file():
                if initial:
                    self._save_state()
                return
            try:
                mtime = self.state_path.stat().st_mtime
                if not initial and mtime <= self._state_mtime:
                    return
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                log.warning("Could not read Home-Lab state.json: %s", exc)
                return
            if not isinstance(raw, dict):
                return
            self._devices = dict(raw.get("devices") or {})
            self._invites = dict(raw.get("invites") or {})
            self._revoked = dict(raw.get("revoked_tokens") or {})
            if initial:
                if raw.get("host") and self.host == DEFAULT_HOST:
                    self.host = str(raw["host"])
                if raw.get("port") and self.port == DEFAULT_PORT:
                    self.port = int(raw["port"])
                if raw.get("model_url") and self.model_url == DEFAULT_MODEL_URL:
                    self.model_url = str(raw["model_url"]).rstrip("/")
            self._state_mtime = mtime

    def _save_state(self) -> None:
        with self._lock:
            payload = {
                "version": 1,
                "host": self.host,
                "port": self.port,
                "hub_url": self.hub_url,
                "model_url": self.model_url,
                "fingerprint": self.fingerprint,
                "remote_exec": False,
                "devices": self._devices,
                "invites": self._invites,
                "revoked_tokens": self._revoked,
            }
            _write_private_json(self.state_path, payload)
            try:
                self._state_mtime = self.state_path.stat().st_mtime
            except OSError:
                self._state_mtime = time.time()

    def set_runtime_endpoint(self, host: str, port: int, model_url: str) -> None:
        """Persist the active bind address/port/model_url when starting ``serve``."""
        with self._lock:
            self._load_state()
            self.host = host
            self.port = int(port)
            self.model_url = (model_url or DEFAULT_MODEL_URL).rstrip("/")
            self._save_state()

    def health_payload(self) -> Dict[str, Any]:
        with self._lock:
            self._load_state()
            return {
                "status": "ok",
                "service": "aither-homelab-hub",
                "fingerprint": self.fingerprint,
                "pubkey_alg": str(self.identity.get("alg") or "ed25519"),
                "public_key": str(self.identity.get("public_key") or ""),
                "hub_url": self.hub_url,
                "model_url": self.model_url,
                "remote_exec": False,
                "device_count": len(self._devices),
            }

    def is_owner(self, token: str) -> bool:
        return bool(token) and hmac.compare_digest(token, self.owner_token)

    def authenticate_device(self, token: str) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Return ``(device_record_or_None, was_revoked)`` for a bearer token."""
        if not token:
            return None, False
        thash = _sha256_hex(token)
        with self._lock:
            self._load_state()
            if thash in self._revoked:
                return None, True
            for dev in self._devices.values():
                if hmac.compare_digest(str(dev.get("token_hash") or ""), thash):
                    return dict(dev), False
            return None, False

    def is_rate_limited(self, client_ip: str, now: Optional[float] = None) -> Tuple[bool, int]:
        """Check whether *client_ip* is currently blocked from join attempts."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            until = self._blocked_until.get(client_ip, 0.0)
            if until > ts:
                return True, max(1, int(until - ts + 0.999))
            if until:
                self._blocked_until.pop(client_ip, None)
            recent = [
                t for t in self._fails.get(client_ip, [])
                if (ts - t) <= RATE_LIMIT_WINDOW_SECONDS
            ]
            if recent:
                self._fails[client_ip] = recent
            else:
                self._fails.pop(client_ip, None)
            return False, 0

    def record_join_failure(self, client_ip: str, now: Optional[float] = None) -> bool:
        """Record one failed join attempt. Returns True if the IP is now blocked."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            recent = [
                t for t in self._fails.get(client_ip, [])
                if (ts - t) <= RATE_LIMIT_WINDOW_SECONDS
            ]
            recent.append(ts)
            self._fails[client_ip] = recent
            if len(recent) >= RATE_LIMIT_MAX_FAILS:
                self._blocked_until[client_ip] = ts + RATE_LIMIT_BLOCK_SECONDS
                return True
            return False

    def mint_invite(
        self,
        *,
        ttl: int = DEFAULT_INVITE_TTL,
        hub_url_override: str = "",
    ) -> Dict[str, Any]:
        """Mint a one-time join code and its pinned ``ahlab1:...`` token."""
        ttl_s = max(30, int(ttl or DEFAULT_INVITE_TTL))
        code = secrets.token_urlsafe(12)
        code_hash = _sha256_hex(code.lower())
        now_epoch = time.time()
        expires_at = now_epoch + ttl_s
        target_url = (hub_url_override or self.hub_url).rstrip("/")
        join_token = encode_join_token(target_url, self.fingerprint, code)
        with self._lock:
            self._load_state()
            self._prune_invites(now_epoch)
            self._invites[code_hash] = {
                "created_at": _utc_now(),
                "expires_epoch": expires_at,
                "used": False,
                "hub_url": target_url,
            }
            self._save_state()
        return {
            "code": code,
            "join_token": join_token,
            "hub_url": target_url,
            "fingerprint": self.fingerprint,
            "ttl": ttl_s,
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires_at)),
        }

    def _prune_invites(self, now_epoch: float) -> None:
        stale = [
            key
            for key, inv in self._invites.items()
            if inv.get("used") or float(inv.get("expires_epoch") or 0) < now_epoch
        ]
        for key in stale:
            self._invites.pop(key, None)

    def claim_join(
        self,
        payload: Dict[str, Any],
        client_ip: str,
    ) -> Tuple[int, Dict[str, Any]]:
        """Consume a one-time join code and register a device."""
        blocked, retry_after = self.is_rate_limited(client_ip)
        if blocked:
            return 429, {
                "detail": f"Too many failed join attempts; wait {retry_after}s",
                "retry_after": retry_after,
            }

        raw_code = str(payload.get("code") or payload.get("join_token") or "").strip()
        if is_join_token(raw_code):
            try:
                decoded = decode_join_token(raw_code)
                if not hmac.compare_digest(decoded["fingerprint"], self.fingerprint):
                    self.record_join_failure(client_ip)
                    return 403, {"detail": "Join token is pinned to a different hub fingerprint"}
                raw_code = decoded["code"]
            except ValueError as exc:
                self.record_join_failure(client_ip)
                return 400, {"detail": str(exc)}

        if not raw_code:
            self.record_join_failure(client_ip)
            return 400, {"detail": "Join code is required"}

        code_hash = _sha256_hex(raw_code.lower())
        now_epoch = time.time()
        with self._lock:
            self._load_state()
            inv = self._invites.get(code_hash)
            if (
                inv is None
                or inv.get("used")
                or float(inv.get("expires_epoch") or 0) < now_epoch
            ):
                self.record_join_failure(client_ip)
                return 400, {
                    "detail": "Join code is invalid, expired, or already used; "
                    "mint a fresh one with `adk homelab add`"
                }

            # Mark consumed atomically so replays fail immediately.
            inv["used"] = True
            self._invites.pop(code_hash, None)

            node_id = str(payload.get("node_id") or "").strip() or f"homelab-{secrets.token_hex(6)}"
            hostname = str(payload.get("hostname") or payload.get("name") or node_id).strip()[:80]
            node_class = str(payload.get("node_class") or "laptop").strip()[:32]
            platform_name = str(payload.get("platform") or "").strip()[:32]
            device_token = secrets.token_hex(32)
            now_iso = _utc_now()

            prev = self._devices.get(node_id)
            if prev and prev.get("token_hash"):
                self._revoked[str(prev["token_hash"])] = now_iso

            self._devices[node_id] = {
                "node_id": node_id,
                "hostname": hostname,
                "display_name": str(payload.get("display_name") or "").strip()[:80],
                "node_class": node_class,
                "platform": platform_name,
                "status": "online",
                "joined_at": now_iso,
                "last_seen": now_iso,
                "last_seen_epoch": now_epoch,
                "last_ip": client_ip,
                "inference_url": str(payload.get("inference_url") or ""),
                "inference_kind": str(payload.get("inference_kind") or "none"),
                "inference_ready": bool(payload.get("inference_ready", False)),
                "available_models": list(payload.get("available_models") or []),
                "gpu_vram_mb": int(payload.get("gpu_vram_mb") or 0),
                "remote_exec": False,
                "token_hash": _sha256_hex(device_token),
            }
            self._save_state()

        return 200, {
            "status": "registered",
            "node_id": node_id,
            "tenant_id": "homelab",
            "bearer_token": device_token,
            "public_url": "",
            "hub_fingerprint": self.fingerprint,
            "model_url": self.model_url,
            "remote_exec": False,
            "workspace": {"workspace_id": "homelab", "name": "Aither Home-Lab"},
            "mtls": {
                "issued": False,
                "reason": "Home-Lab Hub authenticates with pinned fingerprint + device bearer",
            },
        }

    def record_heartbeat(
        self,
        device: Dict[str, Any],
        payload: Dict[str, Any],
        client_ip: str,
    ) -> Tuple[int, Dict[str, Any]]:
        """Update device heartbeat metadata. Never dispatches remote commands."""
        node_id = str(device["node_id"])
        now_epoch = time.time()
        now_iso = _utc_now()
        with self._lock:
            self._load_state()
            cur = self._devices.get(node_id)
            if cur is None:
                return 401, {"status": "revoked", "detail": "Device was removed from Home-Lab Hub"}
            cur["last_seen"] = now_iso
            cur["last_seen_epoch"] = now_epoch
            cur["status"] = "online"
            cur["last_ip"] = client_ip
            if "inference_ready" in payload:
                cur["inference_ready"] = bool(payload["inference_ready"])
            if "available_models" in payload and isinstance(payload["available_models"], list):
                cur["available_models"] = [str(m) for m in payload["available_models"][:32]]
            if "inference_url" in payload:
                cur["inference_url"] = str(payload["inference_url"] or "")
            if "inference_kind" in payload:
                cur["inference_kind"] = str(payload["inference_kind"] or "none")
            if "gpu_vram_mb" in payload:
                try:
                    cur["gpu_vram_mb"] = int(payload["gpu_vram_mb"] or 0)
                except (TypeError, ValueError):
                    log.debug("ignoring non-integer gpu_vram_mb in heartbeat")
            if payload.get("node_class"):
                cur["node_class"] = str(payload["node_class"])[:32]
            cur["remote_exec"] = False
            self._save_state()
        return 200, {
            "status": "ok",
            "node_id": node_id,
            "remote_exec": False,
            "commands": [],
        }

    def _public_device_view(self, dev: Dict[str, Any], now_epoch: float) -> Dict[str, Any]:
        last_epoch = float(dev.get("last_seen_epoch") or 0.0)
        is_online = (now_epoch - last_epoch) <= ONLINE_WINDOW_SECONDS
        out = {
            k: v for k, v in dev.items()
            if k not in ("token_hash", "last_seen_epoch")
        }
        out["status"] = "online" if is_online else "offline"
        out["remote_exec"] = False
        return out

    def list_devices(self) -> Dict[str, Any]:
        now_epoch = time.time()
        with self._lock:
            self._load_state()
            endpoints = [
                self._public_device_view(d, now_epoch)
                for d in sorted(
                    self._devices.values(),
                    key=lambda item: str(item.get("joined_at") or ""),
                )
            ]
        online = sum(1 for e in endpoints if e.get("status") == "online")
        inf_ready = sum(1 for e in endpoints if e.get("inference_ready"))
        return {
            "endpoints": endpoints,
            "online": online,
            "inference_ready": inf_ready,
            "remote_exec": False,
        }

    def get_device(self, identifier: str) -> Optional[Dict[str, Any]]:
        now_epoch = time.time()
        with self._lock:
            self._load_state()
            node_id = self._resolve_device_id(identifier)
            if not node_id:
                return None
            return self._public_device_view(self._devices[node_id], now_epoch)

    def _resolve_device_id(self, identifier: str) -> Optional[str]:
        target = (identifier or "").strip()
        if not target:
            return None
        if target in self._devices:
            return target
        lowered = target.lower()
        for nid, dev in self._devices.items():
            if (
                str(dev.get("hostname") or "").lower() == lowered
                or str(dev.get("display_name") or "").lower() == lowered
            ):
                return nid
        return None

    def remove_device(self, identifier: str) -> Optional[str]:
        """Remove a device by node_id or hostname and revoke its bearer token immediately."""
        with self._lock:
            self._load_state()
            node_id = self._resolve_device_id(identifier)
            if not node_id:
                return None
            dev = self._devices.pop(node_id)
            thash = str(dev.get("token_hash") or "")
            if thash:
                self._revoked[thash] = _utc_now()
            self._save_state()
            return node_id


class _HomeLabHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], store: HomeLabStore) -> None:
        self.store = store
        super().__init__(server_address, _HomeLabRequestHandler)


class _HomeLabRequestHandler(http.server.BaseHTTPRequestHandler):
    server: _HomeLabHTTPServer  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("homelab-hub %s - " + fmt, self.address_string(), *args)

    def _client_ip(self) -> str:
        peer = str(self.client_address[0] if self.client_address else "")
        xff = str(self.headers.get("X-Forwarded-For") or "").strip()
        if xff:
            first = xff.split(",", 1)[0].strip()
            if first and not is_private_client_ip(first):
                return first
        return peer

    def _guard_private(self) -> Optional[str]:
        ip = self._client_ip()
        if not is_private_client_ip(ip):
            self._send_json(
                403,
                {
                    "detail": "Home-Lab Hub only accepts private RFC1918 or loopback connections",
                    "client_ip": ip,
                },
            )
            return None
        return ip

    def _send_json(self, status: int, body: Dict[str, Any]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> Optional[Dict[str, Any]]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"detail": "Invalid Content-Length header"})
            return None
        if length < 0 or length > (1 << 20):
            self._send_json(413, {"detail": "Request payload too large"})
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except ValueError:
            self._send_json(400, {"detail": "Request body must be valid JSON"})
            return None
        if not isinstance(parsed, dict):
            self._send_json(400, {"detail": "Request JSON must be an object"})
            return None
        return parsed

    def _route_path(self) -> str:
        return urllib.parse.urlparse(self.path).path.rstrip("/") or "/"

    def _authorize_read(self) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        token = _extract_bearer(self.headers)
        if not token:
            self._send_json(401, {"detail": "Authorization Bearer token required"})
            return None, None
        if self.server.store.is_owner(token):
            return "owner", None
        dev, revoked = self.server.store.authenticate_device(token)
        if revoked:
            self._send_json(401, {"status": "revoked", "detail": "Device token has been revoked"})
            return None, None
        if dev is None:
            self._send_json(401, {"detail": "Invalid bearer token"})
            return None, None
        return "device", dev

    def do_GET(self) -> None:  # noqa: N802
        ip = self._guard_private()
        if ip is None:
            return
        path = self._route_path()
        if path == "/health":
            self._send_json(200, self.server.store.health_payload())
            return
        if "/commands" in path:
            self._send_json(
                403,
                {
                    "detail": (
                        "Remote command execution is disabled on Home-Lab Hub "
                        "(remote_exec=false)"
                    )
                },
            )
            return
        if path == "/v1/nodes":
            role, _ = self._authorize_read()
            if role is None:
                return
            self._send_json(200, self.server.store.list_devices())
            return
        if path.startswith("/v1/nodes/"):
            role, _ = self._authorize_read()
            if role is None:
                return
            node_id = urllib.parse.unquote(path[len("/v1/nodes/") :])
            dev = self.server.store.get_device(node_id)
            if dev is None:
                self._send_json(404, {"detail": f"Device not found: {node_id}"})
                return
            self._send_json(200, dev)
            return
        self._send_json(404, {"detail": f"Unknown route: {path}"})

    def do_POST(self) -> None:  # noqa: N802
        ip = self._guard_private()
        if ip is None:
            return
        path = self._route_path()
        if "/commands" in path:
            self._send_json(
                403,
                {
                    "detail": (
                        "Remote command execution is disabled on Home-Lab Hub "
                        "(remote_exec=false)"
                    )
                },
            )
            return
        if path in ("/v1/nodes/pair/claim", "/v1/nodes/pairing/confirm"):
            body = self._read_json()
            if body is None:
                return
            status, resp = self.server.store.claim_join(body, ip)
            self._send_json(status, resp)
            return
        if path in ("/v1/nodes/heartbeat", "/v1/nodes/device/heartbeat"):
            token = _extract_bearer(self.headers)
            if not token:
                self._send_json(401, {"detail": "Device bearer token required"})
                return
            body = self._read_json()
            if body is None:
                return
            dev, revoked = self.server.store.authenticate_device(token)
            if revoked:
                self._send_json(
                    401,
                    {"status": "revoked", "detail": "Device token has been revoked"},
                )
                return
            if dev is None:
                self._send_json(401, {"detail": "Unknown or invalid device bearer token"})
                return
            status, resp = self.server.store.record_heartbeat(dev, body, ip)
            self._send_json(status, resp)
            return
        if path == "/v1/homelab/invites":
            token = _extract_bearer(self.headers)
            if not self.server.store.is_owner(token):
                self._send_json(401, {"detail": "Owner token required to mint join codes"})
                return
            body = self._read_json()
            if body is None:
                return
            ttl = int(body.get("ttl") or DEFAULT_INVITE_TTL)
            hub_url_override = str(body.get("hub_url") or "")
            inv = self.server.store.mint_invite(ttl=ttl, hub_url_override=hub_url_override)
            self._send_json(200, inv)
            return
        self._send_json(404, {"detail": f"Unknown route: {path}"})

    def do_DELETE(self) -> None:  # noqa: N802
        ip = self._guard_private()
        if ip is None:
            return
        path = self._route_path()
        if not path.startswith("/v1/nodes/"):
            self._send_json(404, {"detail": f"Unknown route: {path}"})
            return
        target = urllib.parse.unquote(path[len("/v1/nodes/") :])
        role, dev = self._authorize_read()
        if role is None:
            return
        if role == "device" and dev is not None and dev.get("node_id") != target:
            self._send_json(403, {"detail": "Only the hub owner can remove another device"})
            return
        removed_id = self.server.store.remove_device(target)
        if not removed_id:
            self._send_json(404, {"detail": f"Device not found: {target}"})
            return
        self._send_json(200, {"removed": True, "node_id": removed_id})


class HomeLabHub:
    """In-process or CLI-hosted Home-Lab Hub server."""

    def __init__(
        self,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        model_url: str = DEFAULT_MODEL_URL,
        base_dir: Optional[Path] = None,
    ) -> None:
        if not is_allowed_bind_host(host):
            raise ValueError(
                f"Home-Lab Hub refuses public bind host {host!r}; "
                "use 127.0.0.1, 0.0.0.0, or a private RFC1918 LAN address"
            )
        self.store = HomeLabStore(
            base_dir=base_dir,
            host=host,
            port=port,
            model_url=model_url,
        )
        self._httpd: Optional[_HomeLabHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self.store.port

    @property
    def hub_url(self) -> str:
        return self.store.hub_url

    @property
    def fingerprint(self) -> str:
        return self.store.fingerprint

    @property
    def owner_token(self) -> str:
        return self.store.owner_token

    def start_background(self) -> str:
        """Bind and start serving in a background daemon thread; return ``hub_url``."""
        self._httpd = _HomeLabHTTPServer((self.store.host, self.store.port), self.store)
        actual_port = int(self._httpd.server_address[1])
        self.store.set_runtime_endpoint(self.store.host, actual_port, self.store.model_url)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="aither-homelab-hub",
            daemon=True,
        )
        self._thread.start()
        return self.store.hub_url

    def serve_forever(self) -> None:
        """Bind and serve until interrupted."""
        self._httpd = _HomeLabHTTPServer((self.store.host, self.store.port), self.store)
        actual_port = int(self._httpd.server_address[1])
        self.store.set_runtime_endpoint(self.store.host, actual_port, self.store.model_url)
        try:
            self._httpd.serve_forever(poll_interval=0.5)
        finally:
            self.stop()

    def stop(self) -> None:
        """Stop the HTTP server cleanly."""
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None


def _hub_request(
    url: str,
    *,
    method: str = "GET",
    token: str = "",
    body: Optional[Dict[str, Any]] = None,
    timeout: float = 3.0,
) -> Optional[Tuple[int, Dict[str, Any]]]:
    """Call a running local Home-Lab Hub, returning ``(status, json_dict)`` or ``None``."""
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            parsed = json.loads(resp.read().decode("utf-8") or "{}")
            return status, parsed if isinstance(parsed, dict) else {}
    except urllib.error.HTTPError as exc:
        try:
            parsed = json.loads(exc.read().decode("utf-8") or "{}")
        except ValueError:
            parsed = {"detail": str(exc)}
        return int(exc.code), parsed if isinstance(parsed, dict) else {}
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return None


def _cmd_serve(args: Any) -> int:
    host = str(getattr(args, "host", DEFAULT_HOST) or DEFAULT_HOST)
    port = int(getattr(args, "port", DEFAULT_PORT) or DEFAULT_PORT)
    model_url = str(getattr(args, "model_url", DEFAULT_MODEL_URL) or DEFAULT_MODEL_URL)
    try:
        hub = HomeLabHub(host=host, port=port, model_url=model_url)
    except ValueError as exc:
        print(f"x {exc}")
        return 2
    print("Aither Home-Lab Hub starting")
    print(f"  Address:     {hub.hub_url} (bind {host}:{port})")
    print(f"  Fingerprint: {hub.fingerprint}")
    print(f"  Model URL:   {hub.store.model_url}")
    print("  Remote exec: OFF (disabled)")
    print("  Access:      private RFC1918 / loopback only")
    print("  Mint a join code in another terminal: adk homelab add")
    try:
        hub.serve_forever()
    except KeyboardInterrupt:
        print("\nHome-Lab Hub stopped.")
    return 0


def _cmd_add(args: Any) -> int:
    ttl = int(getattr(args, "ttl", DEFAULT_INVITE_TTL) or DEFAULT_INVITE_TTL)
    hub_url_override = str(getattr(args, "hub_url", "") or "").strip().rstrip("/")
    store = HomeLabStore()
    live = _hub_request(
        f"{store.hub_url}/v1/homelab/invites",
        method="POST",
        token=store.owner_token,
        body={"ttl": ttl, "hub_url": hub_url_override},
    )
    if live is not None and live[0] == 200:
        inv = live[1]
    else:
        inv = store.mint_invite(ttl=ttl, hub_url_override=hub_url_override)

    if getattr(args, "json", False):
        print(json.dumps(inv, indent=2))
        return 0
    print("Home-Lab one-time join code minted")
    print(f"  Hub:         {inv['hub_url']}")
    print(f"  Fingerprint: {inv['fingerprint']}")
    print(f"  Expires:     {inv['expires_at']} ({inv['ttl']}s, single use)")
    print()
    print("  Run on the joining device:")
    print(f"    AITHER_ENROLL_BASE={inv['hub_url']} adk pair --join {inv['join_token']}")
    return 0


def _cmd_list(args: Any) -> int:
    store = HomeLabStore()
    live = _hub_request(f"{store.hub_url}/v1/nodes", token=store.owner_token)
    data = live[1] if (live is not None and live[0] == 200) else store.list_devices()
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2))
        return 0
    endpoints = data.get("endpoints") or []
    if not endpoints:
        print("No devices joined to this Home-Lab Hub.")
        print("  adk homelab add   # mint a 15-minute pinned join code")
        return 0
    print(f"{'NODE ID':<24} {'HOSTNAME':<20} {'CLASS':<10} {'STATUS':<10} {'LAST HEARTBEAT'}")
    for dev in endpoints:
        print(
            f"{str(dev.get('node_id', '-')):<24} "
            f"{str(dev.get('hostname', '-')):<20} "
            f"{str(dev.get('node_class', '-')):<10} "
            f"{str(dev.get('status', '-')):<10} "
            f"{str(dev.get('last_seen', '-'))}"
        )
    print(f"\n{len(endpoints)} device(s); online {data.get('online', 0)}")
    return 0


def _cmd_remove(args: Any) -> int:
    target = str(getattr(args, "node_id", "") or "").strip()
    if not target:
        print("x usage: adk homelab remove <node_id_or_name>")
        return 2
    store = HomeLabStore()
    live = _hub_request(
        f"{store.hub_url}/v1/nodes/{urllib.parse.quote(target, safe='')}",
        method="DELETE",
        token=store.owner_token,
    )
    if live is not None:
        status, body = live
        if status == 200:
            removed_id = body.get("node_id", target)
            if getattr(args, "json", False):
                print(json.dumps(body, indent=2))
            else:
                print(f"Removed {removed_id} (device token revoked immediately)")
            return 0
        if status == 404:
            print(f"x Device not found: {target}")
            return 1
    removed_id = store.remove_device(target)
    if not removed_id:
        print(f"x Device not found: {target}")
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"removed": True, "node_id": removed_id}, indent=2))
    else:
        print(f"Removed {removed_id} (device token revoked immediately)")
    return 0


def _cmd_status(args: Any) -> int:
    store = HomeLabStore()
    live = _hub_request(f"{store.hub_url}/health")
    running = live is not None and live[0] == 200
    health = live[1] if running else store.health_payload()
    summary = {
        "running": running,
        "hub_url": health.get("hub_url", store.hub_url),
        "fingerprint": health.get("fingerprint", store.fingerprint),
        "model_url": health.get("model_url", store.model_url),
        "remote_exec": False,
        "device_count": int(health.get("device_count", len(store.list_devices()["endpoints"]))),
    }
    if getattr(args, "json", False):
        print(json.dumps(summary, indent=2))
        return 0
    state_label = "running" if running else "stopped"
    print(f"Aither Home-Lab Hub ({state_label})")
    print(f"  Address:     {summary['hub_url']}")
    print(f"  Fingerprint: {summary['fingerprint']}")
    print(f"  Model URL:   {summary['model_url']}")
    print(f"  Devices:     {summary['device_count']}")
    print("  Remote exec: OFF")
    return 0


def register_homelab_parser(sub: Any) -> None:
    """Register ``adk homelab {serve,add,list,remove,status}`` on the CLI subparsers."""
    hl_p = sub.add_parser(
        "homelab",
        help="Run a zero-cloud private-LAN Home-Lab Hub (serve, add, list, remove, status)",
    )
    hl_sub = hl_p.add_subparsers(dest="homelab_command")

    serve_p = hl_sub.add_parser("serve", help="Start the private-LAN Home-Lab Hub server")
    serve_p.add_argument("--host", default=DEFAULT_HOST, help="Bind host (default: 127.0.0.1)")
    serve_p.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help="Bind port (default: 47940)"
    )
    serve_p.add_argument(
        "--model-url",
        default=DEFAULT_MODEL_URL,
        help="Local OpenAI-compatible model URL (default: http://127.0.0.1:8090/v1)",
    )

    add_p = hl_sub.add_parser("add", help="Mint a one-time pinned join code for a new device")
    add_p.add_argument(
        "--ttl",
        type=int,
        default=DEFAULT_INVITE_TTL,
        help="Join code lifetime in seconds (default: 900 = 15 minutes)",
    )
    add_p.add_argument("--hub-url", default="", help="Override advertised hub URL in join token")
    add_p.add_argument("--json", action="store_true", help="Output JSON")

    list_p = hl_sub.add_parser("list", help="List joined Home-Lab devices")
    list_p.add_argument("--json", action="store_true", help="Output JSON")

    rm_p = hl_sub.add_parser("remove", help="Remove a device and revoke its token immediately")
    rm_p.add_argument("node_id", help="Device node_id or hostname to remove")
    rm_p.add_argument("--json", action="store_true", help="Output JSON")

    st_p = hl_sub.add_parser("status", help="Show Home-Lab Hub address, fingerprint, and count")
    st_p.add_argument("--json", action="store_true", help="Output JSON")


def cmd_homelab(args: Any) -> int:
    """Dispatch ``adk homelab <serve|add|list|remove|status>``."""
    sub = getattr(args, "homelab_command", None) or "status"
    handlers = {
        "serve": _cmd_serve,
        "add": _cmd_add,
        "list": _cmd_list,
        "remove": _cmd_remove,
        "status": _cmd_status,
    }
    handler = handlers.get(sub)
    if handler is None:
        print("usage: adk homelab {serve,add,list,remove,status} ...")
        return 2
    return handler(args)
