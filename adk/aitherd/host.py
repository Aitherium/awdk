"""``aitherd host`` -- unprivileged host control plane (HTTPS :9443 + scheduler).

Runs as the unprivileged ``aitherd`` system user (``ProtectSystem=strict``,
``ProtectHome=yes``, ``NoNewPrivileges=yes``, empty ``CapabilityBoundingSet``):
  * Loads its TLS private key via systemd ``LoadCredential=tls-key``
    (``$CREDENTIALS_DIRECTORY/tls-key``), initialized on first boot by
    ``aitherd-console-tls-init.service`` (``aitherd host tls-init``).
  * Binds ``127.0.0.1:9443`` in airgap, desktop, and cloud environments, and
    ``0.0.0.0:9443`` on installed appliance media.
  * Delegates ALL privileged host mutations and privileged status reads to
    ``aitherd-broker`` over ``/run/aitherd/broker.sock`` (AF_UNIX NDJSON).
  * Hosts the unified airgap-aware ``HostScheduler``.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import hmac
import http.server
import ipaddress
import json
import os
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

from adk.aitherd.broker import BROKER_VERBS, DEFAULT_BROKER_SOCK, BrokerClient
from adk.aitherd.feeds_policy import (
    DEFAULT_FEEDS_STATE_FILE,
    FeedHealthStore,
    build_awwall_policy,
)
from adk.aitherd.fleet import (
    DEFAULT_AGENT_ENV,
    DEFAULT_ENDPOINT_ENV,
    DEFAULT_FLEET_ACTIVE_FILE,
    HostFleetManager,
)
from adk.aitherd.scheduler import (
    DEFAULT_ACTIVE_FILE,
    DEFAULT_PROFILE_FILE,
    HostScheduler,
    detect_airgap,
)

VERSION = "1.0.0"
DEFAULT_PORT = 9443
DEFAULT_TLS_DIR = "/var/lib/awnix-console/tls"
DEFAULT_SETUP_CODE = "/run/aitherd-host/setup-code"
DEFAULT_CONSOLE_TOKEN = "/run/aitherd-host/token"
DEFAULT_STATIC_DIR = "/usr/share/awnix-console"
TLS_KEY_CREDENTIAL = "tls-key"

# Unambiguous human-readable alphabet (no 0/O, 1/I/L; 31^10 ~= 8.2e14 codes).
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LEN = 10

STATIC_MIME_TYPES: Dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".map": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}

_FALLBACK_INDEX_HTML = (
    b"<!doctype html><html lang='en'><head><meta charset='utf-8'>"
    b"<title>aitherd host</title></head><body><h1>aitherd host</h1>"
    b"<p>Control plane API available at <code>/api/</code>.</p></body></html>"
)

MAX_BODY = 64 * 1024
HANDSHAKE_TIMEOUT = 10.0
REQUEST_TIMEOUT = 30.0
MAX_CONNECTIONS = 64
MAX_CONNECTIONS_PER_CLIENT = 8
COOKIE_NAME = "aitherd_host"
SESSION_TTL = 12 * 3600
MAX_SESSIONS = 64
LOCK_AFTER = 5
LOCK_SECONDS = 60
LOCK_MAX_SECONDS = 900

CSP = (
    "default-src 'self'; img-src 'self' data:; object-src 'none'; "
    "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)

# Cloud-init datasources representing installed physical/appliance media (LAN bind allowed).
LAN_DATASOURCES = frozenset({"", "nocloud", "none", "nocloud-net", "fallback"})
DESKTOP_VARIANT_MARKERS = ("desktop", "hypr", "gaming", "phone")

# Maps legacy kebab-case console action slugs to canonical dot-separated broker verbs.
LEGACY_ACTION_MAP: Dict[str, Tuple[str, Optional[str]]] = {
    "update-check": ("update.check", None),
    "update-apply": ("update.apply", None),
    "update-rollback": ("update.rollback", None),
    "update-channel": ("update.channel", None),
    "update-auto-apply": ("update.auto_apply", None),
    "update-offline-scan": ("update.offline_scan", None),
    "update-offline-stage": ("update.offline_stage", None),
    "license-import": ("license.import", "license"),
    "license-refresh": ("license.refresh", None),
    "license-evaluate": ("license.evaluate", None),
    "component-install": ("component.install", None),
    "component-remove": ("component.remove", None),
    "component-rollback": ("component.rollback", None),
    "awpack-sync": ("awpack.sync", None),
    "mesh-join": ("mesh.join", "token"),
    "mesh-leave": ("mesh.leave", None),
    "mesh-retry": ("mesh.retry", None),
    "enroll-reconcile": ("enroll.reconcile", None),
    "beacon-refresh": ("beacon.refresh", None),
    "endpoints-probe": ("endpoints.probe", None),
    "setup-rerun": ("setup.rerun", None),
    "setup-apply-step": ("setup.apply_step", "payload"),
    "eula-accept": ("eula.accept", None),
    "console-prepare-net": ("console.prepare_net", None),
    "console-refresh-issue": ("console.refresh_issue", None),
    "selfheal-nic-tune": ("selfheal.nic_tune", None),
    "selfheal-restart-service": ("selfheal.restart_service", None),
    "fleet-restart-lane": ("fleet.restart_lane", None),
    "fleet-converge": ("fleet.converge", None),
    "desktop-timezone": ("desktop.timezone", None),
}

LEGACY_DESKTOP_UX_MAP: Dict[str, str] = {
    "desktop-scroll": "scroll",
    "desktop-voice": "voice",
    "desktop-voice-speed": "voice",
    "desktop-voice-exaggeration": "voice",
    "desktop-posture": "posture",
    "desktop-display": "display",
}


@dataclasses.dataclass
class HostSettings:
    """Paths and bind configuration for ``aitherd host``."""

    broker_socket: str = DEFAULT_BROKER_SOCK
    tls_dir: str = DEFAULT_TLS_DIR
    tls_cert: str = ""
    tls_key: str = ""
    tls: bool = True
    bind: str = "auto"
    port: int = DEFAULT_PORT
    profile_file: str = DEFAULT_PROFILE_FILE
    cloud_id: str = "/run/cloud-init/cloud-id"
    release_env: str = "/usr/lib/awnix/release.env"
    setup_marker: str = "/etc/awnix/setup.json"
    setup_code: str = DEFAULT_SETUP_CODE
    console_token: str = DEFAULT_CONSOLE_TOKEN
    scheduler_active_file: str = DEFAULT_ACTIVE_FILE
    agent_env: str = DEFAULT_AGENT_ENV
    endpoint_env: str = DEFAULT_ENDPOINT_ENV
    fleet_active_file: str = ""
    feeds_state_file: str = DEFAULT_FEEDS_STATE_FILE
    feeds_allow_operator_only: bool = False
    static_dir: str = DEFAULT_STATIC_DIR
    enable_scheduler: bool = True
    enable_fleet: bool = True
    enable_endpoint: bool = True
    auto_provision_codes: bool = True

    def resolved_fleet_active_file(self) -> str:
        if self.fleet_active_file:
            return self.fleet_active_file
        if self.scheduler_active_file and self.scheduler_active_file != DEFAULT_ACTIVE_FILE:
            parent = os.path.dirname(self.scheduler_active_file)
            if parent:
                return os.path.join(parent, "fleet.active")
        return DEFAULT_FLEET_ACTIVE_FILE

    def resolved_setup_code(self) -> str:
        if self.setup_code and self.setup_code != DEFAULT_SETUP_CODE:
            return self.setup_code
        if self.console_token and self.console_token != DEFAULT_CONSOLE_TOKEN:
            parent = os.path.dirname(self.console_token)
            if parent:
                return os.path.join(parent, "setup-code")
        if self.scheduler_active_file and self.scheduler_active_file != DEFAULT_ACTIVE_FILE:
            parent = os.path.dirname(self.scheduler_active_file)
            if parent:
                return os.path.join(parent, "setup-code")
        return DEFAULT_SETUP_CODE

    def resolved_console_token(self) -> str:
        if self.console_token and self.console_token != DEFAULT_CONSOLE_TOKEN:
            return self.console_token
        if self.setup_code and self.setup_code != DEFAULT_SETUP_CODE:
            parent = os.path.dirname(self.setup_code)
            if parent:
                return os.path.join(parent, "token")
        if self.scheduler_active_file and self.scheduler_active_file != DEFAULT_ACTIVE_FILE:
            parent = os.path.dirname(self.scheduler_active_file)
            if parent:
                return os.path.join(parent, "token")
        return DEFAULT_CONSOLE_TOKEN

    def mode(self) -> str:
        return "console" if os.path.isfile(self.setup_marker) else "setup"

    def code_path(self) -> str:
        if self.mode() == "setup":
            target = self.resolved_setup_code()
            if os.path.isfile(target):
                return target
            legacy = "/run/awnix/setup-code"
            return legacy if os.path.isfile(legacy) else target
        target = self.resolved_console_token()
        if os.path.isfile(target):
            return target
        legacy = "/run/awnix-console/token"
        return legacy if os.path.isfile(legacy) else target


def generate_login_code(length: int = CODE_LEN) -> str:
    """Generate a CSPRNG human-readable login code."""
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(max(8, int(length))))


def ensure_login_code(path: str, *, length: int = CODE_LEN) -> Tuple[str, bool]:
    """Ensure a mode-``0600`` login code file exists at ``path`` without overwriting."""
    if not path or not path.strip():
        raise ValueError("login code path must not be empty")
    target = path.strip()
    if os.path.islink(target):
        raise ValueError(f"refusing symlink at login code path: {target}")
    existing = _read_secret(target)
    if existing:
        with suppress(OSError):
            if os.stat(target).st_uid == os.geteuid():
                os.chmod(target, 0o600)
        return existing, False

    parent = os.path.dirname(target)
    if parent:
        existed = os.path.isdir(parent)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        if not existed:
            with suppress(OSError):
                if os.stat(parent).st_uid == os.geteuid():
                    os.chmod(parent, 0o700)

    code = generate_login_code(length=length)
    tmp = f"{target}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, (code + "\n").encode("ascii"))
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)
    return code, True


def ensure_host_auth_codes(settings: HostSettings) -> Dict[str, Tuple[str, bool]]:
    """Provision ``setup-code`` and ``token`` (mode ``0600``) on startup if absent."""
    setup_path = settings.resolved_setup_code()
    token_path = settings.resolved_console_token()
    _, token_created = ensure_login_code(token_path)
    _, setup_created = ensure_login_code(setup_path)
    return {
        "setup_code": (setup_path, setup_created),
        "console_token": (token_path, token_created),
    }


def _parse_env_file(path: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def resolve_host_bind(
    settings: HostSettings,
    *,
    environ: Optional[Dict[str, str]] = None,
) -> str:
    """Resolve bind address:
      - ``127.0.0.1`` in airgap profile, desktop variants, and cloud VMs;
      - ``0.0.0.0`` on installed appliance media;
      - explicit ``settings.bind`` when set (still clamped to ``127.0.0.1`` in airgap).
    """
    env = os.environ if environ is None else environ
    airgap, _ = detect_airgap(profile_file=settings.profile_file, environ=env)
    if airgap:
        return "127.0.0.1"

    explicit = (settings.bind or "auto").strip()
    if explicit and explicit != "auto":
        return explicit

    # Cloud VM detection via cloud-init datasource id.
    try:
        ds = Path(settings.cloud_id).read_text(encoding="utf-8").strip().lower()
    except OSError:
        ds = ""
    if ds not in LAN_DATASOURCES:
        return "127.0.0.1"

    # Desktop variant detection via /usr/lib/awnix/release.env.
    rel = _parse_env_file(settings.release_env)
    variant = rel.get("AWNIX_VARIANT", "").strip().lower()
    if variant and any(m in variant for m in DESKTOP_VARIANT_MARKERS):
        return "127.0.0.1"

    return "0.0.0.0"


# --------------------------------------------------------------------------- TLS


def fingerprint_pem(pem_text: str) -> str:
    der = ssl.PEM_cert_to_DER_cert(pem_text)
    return hashlib.sha256(der).hexdigest()


def _san_host(name: str) -> str:
    safe = "".join(c for c in name if c.isalnum() or c in "-.")
    return safe or "awnix"


def init_tls_cert(
    tls_dir: str = DEFAULT_TLS_DIR,
    *,
    hostname: Optional[str] = None,
    openssl: Optional[str] = None,
    timeout: int = 60,
) -> Tuple[str, str, str]:
    """Idempotently mint the console's ECDSA P-256 certificate and fingerprint.

    Invoked by ``aitherd-console-tls-init.service`` before ``aitherd-host.service``
    so systemd's ``LoadCredential=tls-key:/var/lib/awnix-console/tls/key.pem``
    exists on first boot.
    """
    cert = os.path.join(tls_dir, "cert.pem")
    key = os.path.join(tls_dir, "key.pem")
    fp_path = os.path.join(tls_dir, "cert.fp")

    if os.path.isfile(cert) and os.path.isfile(key):
        # Always enforce directory and file modes even under UMask=0077 so
        # unprivileged User=aitherd can traverse tls_dir and read cert.pem/cert.fp.
        os.chmod(tls_dir, 0o755)
        os.chmod(cert, 0o644)
        os.chmod(key, 0o600)
        fp = fingerprint_pem(Path(cert).read_text(encoding="ascii"))
        if not os.path.isfile(fp_path) or Path(fp_path).read_text(encoding="ascii").strip() != fp:
            _write_fp(fp_path, fp)
        else:
            os.chmod(fp_path, 0o644)
        return cert, key, fp

    exe = openssl or shutil.which("openssl")
    if not exe:
        raise RuntimeError("openssl not found; cannot initialize console TLS keypair")

    os.makedirs(tls_dir, mode=0o755, exist_ok=True)
    # POSIX umask (e.g. systemd UMask=0077) strips mode bits passed to os.makedirs.
    # Explicitly chmod to 0755 so User=aitherd can read cert.pem while key.pem stays 0600.
    os.chmod(tls_dir, 0o755)
    host = _san_host(hostname or socket.gethostname())
    tmp_key = key + f".new.{os.getpid()}"
    tmp_cert = cert + f".new.{os.getpid()}"
    argv = [
        exe,
        "req",
        "-x509",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-nodes",
        "-keyout",
        tmp_key,
        "-out",
        tmp_cert,
        "-days",
        "3650",
        "-subj",
        f"/CN={host}",
        "-addext",
        f"subjectAltName=DNS:{host},DNS:localhost,IP:127.0.0.1",
        "-addext",
        "basicConstraints=critical,CA:FALSE",
        "-addext",
        "extendedKeyUsage=serverAuth",
    ]
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    proc = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        shell=False,
        check=False,
    )
    if proc.returncode != 0 or not os.path.isfile(tmp_cert) or not os.path.isfile(tmp_key):
        raise RuntimeError(f"openssl req failed ({proc.returncode}): {proc.stderr.strip()[-300:]}")

    os.chmod(tmp_key, 0o600)
    os.chmod(tmp_cert, 0o644)
    os.replace(tmp_key, key)
    os.replace(tmp_cert, cert)

    fp = fingerprint_pem(Path(cert).read_text(encoding="ascii"))
    _write_fp(fp_path, fp)
    return cert, key, fp


def _write_fp(fp_path: str, fp: str) -> None:
    tmp = f"{fp_path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="ascii") as fh:
        fh.write(fp + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, fp_path)


def resolve_tls_paths(
    settings: HostSettings,
    *,
    environ: Optional[Dict[str, str]] = None,
) -> Tuple[str, str]:
    """Resolve ``(cert_path, key_path)``, preferring systemd ``LoadCredential=tls-key``."""
    env = os.environ if environ is None else environ
    cert_path = settings.tls_cert or os.path.join(settings.tls_dir, "cert.pem")

    if settings.tls_key:
        return cert_path, settings.tls_key

    cred_dir = env.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir:
        cred_key = os.path.join(cred_dir, TLS_KEY_CREDENTIAL)
        if os.path.isfile(cred_key):
            return cert_path, cred_key

    return cert_path, os.path.join(settings.tls_dir, "key.pem")


def build_ssl_context(cert_path: str, key_path: str) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
    return ctx


# --------------------------------------------------------------------------- Auth


def _is_loopback(addr: str) -> bool:
    return addr in ("127.0.0.1", "::1") or addr.startswith("127.") or addr == "::ffff:127.0.0.1"


def _client_key(addr: str) -> str:
    if _is_loopback(addr):
        return "loopback"
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return addr
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(ip) >> 64 << 64, 64)))
    return str(ip)


def _read_secret(path: str) -> Optional[str]:
    try:
        val = Path(path).read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return val or None


class _Sessions:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._s: Dict[str, Tuple[float, str]] = {}
        self._lock = threading.Lock()

    def create(self, mode: str) -> str:
        tok = secrets.token_urlsafe(32)
        with self._lock:
            now = self._clock()
            self._s = {k: v for k, v in self._s.items() if v[0] > now}
            if len(self._s) >= MAX_SESSIONS:
                oldest = min(self._s.items(), key=lambda kv: kv[1][0])[0]
                self._s.pop(oldest, None)
            self._s[tok] = (now + SESSION_TTL, mode)
        return tok

    def valid(self, tok: Optional[str], mode: str) -> bool:
        if not tok:
            return False
        with self._lock:
            ent = self._s.get(tok)
            if not ent:
                return False
            exp, smode = ent
            if exp <= self._clock() or smode != mode:
                self._s.pop(tok, None)
                return False
            return True

    def revoke(self, tok: Optional[str]) -> None:
        if tok:
            with self._lock:
                self._s.pop(tok, None)


class _CodeGuard:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._clients: Dict[str, List[float]] = {}

    def check(self, path: str, supplied: str, client: str) -> Tuple[str, int]:
        with self._lock:
            now = self._clock()
            ent = self._clients.setdefault(client, [0.0, 0.0, 0.0])
            if now < ent[1]:
                return "locked", int(ent[1] - now) + 1
            expected = _read_secret(path)
            if not expected:
                return "unavailable", 0
            if (
                supplied
                and len(supplied) <= 128
                and hmac.compare_digest(
                    supplied.strip().upper().encode("utf-8", "replace"),
                    expected.upper().encode("utf-8", "replace"),
                )
            ):
                ent[0] = 0.0
                ent[2] = 0.0
                return "ok", 0
            ent[0] += 1.0
            if ent[0] >= LOCK_AFTER:
                ent[0] = 0.0
                ent[2] += 1.0
                secs = min(LOCK_SECONDS * (2 ** int(ent[2] - 1)), LOCK_MAX_SECONDS)
                ent[1] = now + secs
                return "locked", int(secs)
            return "bad", 0


# --------------------------------------------------------------------------- Action mapping


def translate_console_action(
    raw_verb: str,
    body: Dict[str, Any],
) -> Tuple[str, Dict[str, Any], Optional[str]]:
    """Map an HTTP console action route to ``(broker_verb, params, stdin_str)``.

    Ensures secret fields are routed strictly into ``stdin``, never ``params``.
    """
    if raw_verb in LEGACY_DESKTOP_UX_MAP:
        ux_action = LEGACY_DESKTOP_UX_MAP[raw_verb]
        stdin_json = json.dumps(body or {}, separators=(",", ":"))
        return "desktop.ux_forward", {"action": ux_action}, stdin_json

    if raw_verb in LEGACY_ACTION_MAP:
        broker_verb, secret_field = LEGACY_ACTION_MAP[raw_verb]
        params = dict(body or {})
        stdin_val: Optional[str] = None
        if secret_field is not None:
            raw_secret = params.pop(secret_field, None)
            if raw_secret is not None:
                stdin_val = (
                    raw_secret
                    if isinstance(raw_secret, str)
                    else json.dumps(raw_secret, separators=(",", ":"))
                )
        return broker_verb, params, stdin_val

    if raw_verb in BROKER_VERBS:
        params = dict(body or {})
        stdin_raw = params.pop("stdin", None)
        stdin_val = None
        if stdin_raw is not None:
            stdin_val = (
                stdin_raw
                if isinstance(stdin_raw, str)
                else json.dumps(stdin_raw, separators=(",", ":"))
            )
        return raw_verb, params, stdin_val

    return raw_verb, dict(body or {}), None


# --------------------------------------------------------------------------- HTTP(S) server


class _HostHandler(http.server.BaseHTTPRequestHandler):
    server: "HostServer"  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(
        self,
        status: int,
        body: Dict[str, Any],
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        raw = (json.dumps(body, separators=(",", ":")) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def _read_json_body(self) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[int, str]]]:
        cl_raw = self.headers.get("Content-Length", "0").strip()
        if not cl_raw.isdigit():
            return None, (400, "invalid Content-Length")
        cl = int(cl_raw)
        if cl > MAX_BODY:
            return None, (413, f"request body exceeds {MAX_BODY} bytes")
        if cl == 0:
            return {}, None
        raw = self.rfile.read(cl)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None, (400, "invalid JSON body")
        if not isinstance(obj, dict):
            return None, (400, "request body must be a JSON object")
        return obj, None

    def _cookie_token(self) -> Optional[str]:
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE_NAME and v:
                return v.strip()
        return None

    def _is_authenticated(self) -> Tuple[bool, str]:
        mode = self.server.settings.mode()
        tok = self._cookie_token()
        if tok and self.server.sessions.valid(tok, mode):
            return True, "cookie"

        # Loopback Bearer token auth (matching awnix-console contract).
        peer_ip = self.client_address[0]
        auth_hdr = self.headers.get("Authorization", "").strip()
        if _is_loopback(peer_ip) and auth_hdr.startswith("Bearer "):
            supplied = auth_hdr[7:].strip()
            expected = _read_secret(self.server.settings.code_path())
            if expected and hmac.compare_digest(
                supplied.encode("utf-8", "replace"),
                expected.encode("utf-8", "replace"),
            ):
                return True, "bearer"
        return False, "none"

    def _check_csrf(self, auth_kind: str) -> Optional[Tuple[int, str]]:
        if self.headers.get("X-Awnix-Console", "").strip() != "1":
            return 403, "missing X-Awnix-Console: 1 header"
        origin = self.headers.get("Origin", "").strip()
        if auth_kind == "cookie" and not origin:
            return 403, "Origin header required for cookie-authenticated POST"
        if origin:
            parsed = urlsplit(origin)
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            origin_netloc = (parsed.netloc or "").strip().lower()
            if not origin_netloc or origin_netloc != host_hdr:
                return 403, "cross-origin request refused"
        return None

    def _send_static_bytes(
        self,
        data: bytes,
        content_type: str,
        *,
        cache_control: str = "no-cache",
    ) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _serve_static_file(self, file_path: Path) -> None:
        ext = file_path.suffix.lower()
        ctype = STATIC_MIME_TYPES.get(ext, "application/octet-stream")
        cache = "no-cache" if ext in (".html", ".htm", ".json") else "public, max-age=3600"
        try:
            data = file_path.read_bytes()
        except OSError:
            self._send_json(404, {"ok": False, "detail": "not found"})
            return
        self._send_static_bytes(data, ctype, cache_control=cache)

    def _serve_static(self, raw_path: str) -> None:
        """Serve real static console assets from ``static_dir`` with traversal containment."""
        decoded = unquote(raw_path)
        if "\x00" in decoded or "\\" in decoded:
            self._send_json(404, {"ok": False, "detail": "not found"})
            return
        rel = decoded.lstrip("/")
        segments = [seg for seg in rel.split("/") if seg]
        if any(seg == ".." for seg in segments):
            self._send_json(404, {"ok": False, "detail": "not found"})
            return
        if not rel or rel.endswith("/"):
            rel += "index.html"

        static_dir = (self.server.settings.static_dir or "").strip()
        root: Optional[Path] = None
        if static_dir:
            try:
                cand_root = Path(static_dir).resolve()
                if cand_root.is_dir():
                    root = cand_root
            except OSError:
                root = None

        if root is not None:
            try:
                candidate = (root / rel).resolve()
            except OSError:
                candidate = None
            if (
                candidate is not None
                and candidate.is_relative_to(root)
                and candidate.is_file()
            ):
                self._serve_static_file(candidate)
                return

            # SPA fallback for extensionless client-side routes and root/index.html.
            if rel == "index.html" or "." not in os.path.basename(rel):
                try:
                    index = (root / "index.html").resolve()
                except OSError:
                    index = None
                if index is not None and index.is_relative_to(root) and index.is_file():
                    self._serve_static_file(index)
                    return

        # Fall back to minimal built-in HTML ONLY when static_dir/index.html is absent.
        if rel == "index.html" or "." not in os.path.basename(rel):
            self._send_static_bytes(
                _FALLBACK_INDEX_HTML,
                STATIC_MIME_TYPES[".html"],
                cache_control="no-cache",
            )
            return

        self._send_json(404, {"ok": False, "detail": "not found"})

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        path = urlsplit(self.path).path

        if path == "/api/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "aitherd-host",
                    "version": VERSION,
                    "mode": self.server.settings.mode(),
                    "airgap": self.server.airgap,
                    "scheduler_active": bool(
                        self.server.scheduler and self.server.scheduler.running
                    ),
                    "fleet_active": bool(
                        self.server.fleet_manager and self.server.fleet_manager.running
                    ),
                    "static_installed": os.path.isfile(
                        os.path.join(self.server.settings.static_dir, "index.html")
                    ),
                    "bind": self.server.server_address[0],
                    "port": self.server.server_address[1],
                },
            )
            return

        if path == "/api/session":
            authed, _ = self._is_authenticated()
            self._send_json(
                200,
                {
                    "mode": self.server.settings.mode(),
                    "authenticated": authed,
                    "airgap": self.server.airgap,
                },
            )
            return

        if path == "/api/scheduler/status":
            authed, _ = self._is_authenticated()
            if not authed:
                self._send_json(401, {"ok": False, "detail": "authentication required"})
                return
            sched_status = (
                self.server.scheduler.status()
                if self.server.scheduler is not None
                else {"active": False, "airgap": self.server.airgap, "jobs": []}
            )
            self._send_json(200, sched_status)
            return

        if path == "/api/fleet/status":
            authed, _ = self._is_authenticated()
            if not authed:
                self._send_json(401, {"ok": False, "detail": "authentication required"})
                return
            fleet_status = (
                self.server.fleet_manager.status()
                if self.server.fleet_manager is not None
                else {
                    "active": False,
                    "airgap": self.server.airgap,
                    "placement": {"active": False, "inert": True},
                    "endpoint": {"active": False},
                }
            )
            self._send_json(200, fleet_status)
            return

        if path == "/api/feeds/health":
            authed, _ = self._is_authenticated()
            if not authed:
                self._send_json(401, {"ok": False, "detail": "authentication required"})
                return
            include_op = bool(self.server.settings.feeds_allow_operator_only)
            store = FeedHealthStore(state_path=self.server.settings.feeds_state_file)
            report = store.evaluate_health(include_operator_only=include_op)
            report["airgap"] = self.server.airgap
            report["outbound_sync_enabled"] = not self.server.airgap
            report["awwall"] = build_awwall_policy(include_operator_only=include_op)
            self._send_json(200, report)
            return

        if path == "/api/feeds/awwall":
            authed, _ = self._is_authenticated()
            if not authed:
                self._send_json(401, {"ok": False, "detail": "authentication required"})
                return
            include_op = bool(self.server.settings.feeds_allow_operator_only)
            self._send_json(200, build_awwall_policy(include_operator_only=include_op))
            return

        if path.startswith("/api/appliance/"):
            authed, _ = self._is_authenticated()
            if not authed:
                self._send_json(401, {"ok": False, "detail": "authentication required"})
                return
            section = path[len("/api/appliance/") :].strip("/")
            if not section or "/" in section:
                self._send_json(404, {"ok": False, "detail": "unknown section"})
                return
            resp = self.server.broker.call("read.status", {"section": section})
            self._send_json(int(resp.get("status", 500)), resp)
            return

        if path == "/api" or path.startswith("/api/"):
            self._send_json(404, {"ok": False, "detail": "not found"})
            return

        self._serve_static(path)

    def do_POST(self) -> None:
        path = urlsplit(self.path).path

        if path == "/api/login":
            body, err = self._read_json_body()
            if err is not None:
                self._send_json(err[0], {"ok": False, "detail": err[1]})
                return
            assert body is not None
            code = str(body.get("code") or "")
            verdict, retry = self.server.guard.check(
                self.server.settings.code_path(),
                code,
                _client_key(self.client_address[0]),
            )
            if verdict == "locked":
                self._send_json(
                    423,
                    {"ok": False, "detail": "too many failed attempts", "retry_after": retry},
                    {"Retry-After": str(retry)},
                )
                return
            if verdict == "unavailable":
                self._send_json(503, {"ok": False, "detail": "login code unavailable"})
                return
            if verdict != "ok":
                self._send_json(401, {"ok": False, "detail": "invalid code"})
                return
            tok = self.server.sessions.create(self.server.settings.mode())
            cookie = f"{COOKIE_NAME}={tok}; Path=/; HttpOnly; SameSite=Strict"
            if self.server.settings.tls:
                cookie += "; Secure"
            self._send_json(
                200,
                {"ok": True, "mode": self.server.settings.mode()},
                {"Set-Cookie": cookie},
            )
            return

        if path == "/api/logout":
            self.server.sessions.revoke(self._cookie_token())
            self._send_json(
                200,
                {"ok": True},
                {"Set-Cookie": f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"},
            )
            return

        if path.startswith("/api/appliance/actions/"):
            authed, auth_kind = self._is_authenticated()
            if not authed:
                self._send_json(401, {"ok": False, "detail": "authentication required"})
                return
            csrf_err = self._check_csrf(auth_kind)
            if csrf_err is not None:
                self._send_json(csrf_err[0], {"ok": False, "detail": csrf_err[1]})
                return
            raw_verb = path[len("/api/appliance/actions/") :].strip("/")
            if not raw_verb or "/" in raw_verb:
                self._send_json(404, {"ok": False, "detail": "unknown action"})
                return
            body, err = self._read_json_body()
            if err is not None:
                self._send_json(err[0], {"ok": False, "detail": err[1]})
                return
            assert body is not None
            broker_verb, params, stdin_val = translate_console_action(raw_verb, body)
            resp = self.server.broker.call(broker_verb, params, stdin=stdin_val)
            self._send_json(int(resp.get("status", 500)), resp)
            return

        self._send_json(404, {"ok": False, "detail": "not found"})


class HostServer(http.server.ThreadingHTTPServer):
    """Unprivileged HTTPS host control server delegating mutations to ``aitherd-broker``."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        addr: Tuple[str, int],
        settings: HostSettings,
        *,
        broker: Optional[BrokerClient] = None,
        scheduler: Optional[HostScheduler] = None,
        fleet_manager: Optional[HostFleetManager] = None,
        environ: Optional[Dict[str, str]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.broker = broker or BrokerClient(settings.broker_socket)
        self.scheduler = scheduler
        self.fleet_manager = fleet_manager
        self.airgap, self.airgap_source = detect_airgap(
            profile_file=settings.profile_file,
            environ=environ,
        )
        self.sessions = _Sessions(clock=clock)
        self.guard = _CodeGuard(clock=clock)
        self.ssl_ctx: Optional[ssl.SSLContext] = None
        self._conn_lock = threading.Lock()
        self._conns: Dict[str, int] = {}
        self._conn_total = 0
        super().__init__(addr, _HostHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ssl.SSLError, ConnectionError, TimeoutError)):
            return
        sys.stderr.write(f"aitherd-host: error serving {client_address[0]}: {exc!r}\n")

    def process_request(self, request: Any, client_address: Any) -> None:
        key = _client_key(client_address[0])
        with self._conn_lock:
            per = self._conns.get(key, 0)
            if self._conn_total >= MAX_CONNECTIONS or (
                key != "loopback" and per >= MAX_CONNECTIONS_PER_CLIENT
            ):
                admitted = False
            else:
                admitted = True
                self._conns[key] = per + 1
                self._conn_total += 1
        if not admitted:
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._release(key)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(_client_key(client_address[0]))

    def finish_request(self, request: Any, client_address: Any) -> None:
        if self.ssl_ctx is not None:
            request.settimeout(HANDSHAKE_TIMEOUT)
            request = self.ssl_ctx.wrap_socket(request, server_side=True)
        request.settimeout(REQUEST_TIMEOUT)
        super().finish_request(request, client_address)

    def _release(self, key: str) -> None:
        with self._conn_lock:
            n = self._conns.get(key, 0) - 1
            if n > 0:
                self._conns[key] = n
            else:
                self._conns.pop(key, None)
            self._conn_total = max(0, self._conn_total - 1)


def build_host_server(
    settings: HostSettings,
    *,
    broker: Optional[BrokerClient] = None,
    scheduler: Optional[HostScheduler] = None,
    fleet_manager: Optional[HostFleetManager] = None,
    environ: Optional[Dict[str, str]] = None,
    clock: Callable[[], float] = time.monotonic,
) -> HostServer:
    """Construct ``HostServer``, loading TLS keypair via ``LoadCredential=tls-key`` when enabled."""
    bind_host = resolve_host_bind(settings, environ=environ)
    if not settings.tls and not _is_loopback(bind_host):
        raise ValueError("refusing plain HTTP on a non-loopback bind address")

    srv = HostServer(
        (bind_host, settings.port),
        settings,
        broker=broker,
        scheduler=scheduler,
        fleet_manager=fleet_manager,
        environ=environ,
        clock=clock,
    )
    if settings.tls:
        cert_path, key_path = resolve_tls_paths(settings, environ=environ)
        srv.ssl_ctx = build_ssl_context(cert_path, key_path)
    if settings.auto_provision_codes:
        ensure_host_auth_codes(settings)
    return srv


# --------------------------------------------------------------------------- CLI


def serve_host(
    settings: HostSettings,
    *,
    environ: Optional[Dict[str, str]] = None,
    install_signal_handlers: bool = True,
) -> int:
    """Bind HostServer first, then start scheduler & fleet manager with clean SIGTERM shutdown."""
    broker = BrokerClient(settings.broker_socket)
    scheduler: Optional[HostScheduler] = None
    if settings.enable_scheduler:
        scheduler = HostScheduler(
            broker,
            profile_file=settings.profile_file,
            active_file=settings.scheduler_active_file,
            environ=environ,
        )

    fleet_manager: Optional[HostFleetManager] = None
    if settings.enable_fleet or settings.enable_endpoint:
        fleet_manager = HostFleetManager(
            broker,
            agent_env_path=settings.agent_env,
            endpoint_env_path=settings.endpoint_env,
            profile_file=settings.profile_file,
            active_file=settings.resolved_fleet_active_file(),
            enable_fleet=settings.enable_fleet,
            enable_endpoint=settings.enable_endpoint,
            environ=environ,
        )

    # Bind and load TLS BEFORE starting scheduler/fleet so bind/TLS errors never
    # leave orphaned /run/aitherd/*.active markers behind.
    srv = build_host_server(
        settings,
        broker=broker,
        scheduler=scheduler,
        fleet_manager=fleet_manager,
        environ=environ,
    )

    prev_sigterm = None
    if install_signal_handlers and threading.current_thread() is threading.main_thread():
        def _on_sigterm(_signum: int, _frame: Any) -> None:
            threading.Thread(target=srv.shutdown, daemon=True).start()

        prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)

    try:
        if scheduler is not None:
            scheduler.start()
        if fleet_manager is not None:
            fleet_manager.start()
        with suppress(KeyboardInterrupt):
            srv.serve_forever()
    finally:
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        srv.server_close()
        if fleet_manager is not None:
            fleet_manager.stop()
        if scheduler is not None:
            scheduler.stop()
    return 0


def _cmd_host_serve(args: argparse.Namespace) -> int:
    settings = HostSettings(
        broker_socket=args.broker_sock,
        tls_dir=args.tls_dir,
        tls_cert=args.tls_cert,
        tls_key=args.tls_key,
        tls=not bool(args.no_tls),
        bind=args.bind,
        port=int(args.port),
        profile_file=args.profile_file,
        setup_code=args.setup_code,
        console_token=args.console_token,
        scheduler_active_file=args.scheduler_active_file,
        agent_env=args.agent_env,
        endpoint_env=args.endpoint_env,
        fleet_active_file=args.fleet_active_file,
        feeds_state_file=args.feeds_state_file,
        static_dir=args.static_dir,
        enable_scheduler=not bool(args.no_scheduler),
        enable_fleet=not bool(args.no_fleet),
        enable_endpoint=not bool(args.no_endpoint),
    )
    return serve_host(settings)


def _cmd_host_tls_init(args: argparse.Namespace) -> int:
    cert, key, fp = init_tls_cert(args.tls_dir, hostname=args.hostname or None)
    if args.json:
        print(json.dumps({"cert": cert, "key": key, "fingerprint": fp}, sort_keys=True))
    else:
        print(f"aitherd-host tls-init: cert={cert} fp={fp[:12]}")
    return 0


def _cmd_host_status(args: argparse.Namespace) -> int:
    settings = HostSettings(
        broker_socket=args.broker_sock,
        tls_dir=args.tls_dir,
        bind=args.bind,
        port=int(args.port),
        profile_file=args.profile_file,
        scheduler_active_file=args.scheduler_active_file,
        fleet_active_file=args.fleet_active_file,
    )
    bind = resolve_host_bind(settings)
    airgap, source = detect_airgap(profile_file=settings.profile_file)
    probe_host = "127.0.0.1" if bind in ("0.0.0.0", "") else bind
    listening = False
    try:
        with socket.create_connection((probe_host, settings.port), timeout=2.0):
            listening = True
    except OSError:
        listening = False
    st = {
        "version": VERSION,
        "mode": settings.mode(),
        "bind": bind,
        "port": settings.port,
        "airgap": airgap,
        "airgap_source": source,
        "listening": listening,
        "scheduler_active": os.path.isfile(settings.scheduler_active_file),
        "fleet_active": os.path.isfile(settings.resolved_fleet_active_file()),
        "static_installed": os.path.isfile(os.path.join(settings.static_dir, "index.html")),
        "broker_socket_present": os.path.exists(settings.broker_socket),
    }
    if args.json:
        print(json.dumps(st, indent=2, sort_keys=True))
    else:
        for k in sorted(st):
            print(f"{k:22} {st[k]}")
    return 0 if listening else 1


def register_subcommand(subparsers: Any) -> None:
    """Register the ``host`` subcommand group on ``aitherd``."""
    p = subparsers.add_parser(
        "host",
        help="Unprivileged host control plane (HTTPS :9443 console + airgap-aware scheduler)",
    )
    hsub = p.add_subparsers(dest="host_cmd", required=True)

    serve = hsub.add_parser("serve", help="Run the unprivileged HTTPS console and scheduler")
    serve.add_argument("--bind", default="auto", help="Bind address (default: auto)")
    serve.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help=f"Port (default: {DEFAULT_PORT})"
    )
    serve.add_argument(
        "--broker-sock", default=DEFAULT_BROKER_SOCK, help="aitherd-broker AF_UNIX socket"
    )
    serve.add_argument(
        "--tls-dir", default=DEFAULT_TLS_DIR, help="TLS directory (cert.pem/key.pem/cert.fp)"
    )
    serve.add_argument("--tls-cert", default="", help="Explicit TLS cert path")
    serve.add_argument(
        "--tls-key",
        default="",
        help="Explicit TLS key path (default: $CREDENTIALS_DIRECTORY/tls-key)",
    )
    serve.add_argument("--no-tls", action="store_true", help="Disable TLS (loopback only)")
    serve.add_argument(
        "--profile-file",
        default=DEFAULT_PROFILE_FILE,
        help="Profile file for airgap detection",
    )
    serve.add_argument(
        "--scheduler-active-file",
        default=DEFAULT_ACTIVE_FILE,
        help="Scheduler active marker file",
    )
    serve.add_argument(
        "--agent-env",
        default=DEFAULT_AGENT_ENV,
        help="Fleet placement agent.env path",
    )
    serve.add_argument(
        "--endpoint-env",
        default=DEFAULT_ENDPOINT_ENV,
        help="Endpoint heartbeat environment file path",
    )
    serve.add_argument(
        "--fleet-active-file",
        default="",
        help=f"Fleet active marker file (default: {DEFAULT_FLEET_ACTIVE_FILE})",
    )
    serve.add_argument(
        "--feeds-state-file",
        default=DEFAULT_FEEDS_STATE_FILE,
        help=f"Feed freshness-SLA health state file (default: {DEFAULT_FEEDS_STATE_FILE})",
    )
    serve.add_argument(
        "--setup-code",
        default=DEFAULT_SETUP_CODE,
        help=f"Setup mode login code path (default: {DEFAULT_SETUP_CODE})",
    )
    serve.add_argument(
        "--console-token",
        default=DEFAULT_CONSOLE_TOKEN,
        help=f"Console mode login token path (default: {DEFAULT_CONSOLE_TOKEN})",
    )
    serve.add_argument(
        "--static-dir",
        default=DEFAULT_STATIC_DIR,
        help=f"Static console UI asset directory (default: {DEFAULT_STATIC_DIR})",
    )
    serve.add_argument("--no-scheduler", action="store_true", help="Disable internal HostScheduler")
    serve.add_argument(
        "--no-fleet", action="store_true", help="Disable absorbed fleet placement module"
    )
    serve.add_argument(
        "--no-endpoint", action="store_true", help="Disable absorbed endpoint heartbeat module"
    )
    serve.set_defaults(func=_cmd_host_serve)

    tls_init = hsub.add_parser("tls-init", help="Generate initial console TLS keypair (idempotent)")
    tls_init.add_argument("--tls-dir", default=DEFAULT_TLS_DIR, help="Target TLS directory")
    tls_init.add_argument("--hostname", default="", help="Hostname for SAN/CN")
    tls_init.add_argument("--json", action="store_true", help="Emit JSON output")
    tls_init.set_defaults(func=_cmd_host_tls_init)

    status = hsub.add_parser("status", help="Inspect aitherd-host bind, airgap, and listener state")
    status.add_argument("--bind", default="auto")
    status.add_argument("--port", type=int, default=DEFAULT_PORT)
    status.add_argument("--broker-sock", default=DEFAULT_BROKER_SOCK)
    status.add_argument("--tls-dir", default=DEFAULT_TLS_DIR)
    status.add_argument("--profile-file", default=DEFAULT_PROFILE_FILE)
    status.add_argument("--scheduler-active-file", default=DEFAULT_ACTIVE_FILE)
    status.add_argument("--fleet-active-file", default="")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=_cmd_host_status)
