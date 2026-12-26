"""adk.mesh_ssh — repeatable N×N SSH trust & config sync for AitherMesh endpoints.

Discovers every online endpoint in your AitherMesh namespace (via ``tailscale
status --json`` on the host or the local ``aitheros-mesh-subnet-router``
container), ensures each SSH-capable peer has an ed25519 keypair, distributes
the deduplicated union of mesh public keys into ``~/.ssh/authorized_keys``
(0600) on every peer, writes a managed ``# BEGIN AITHERMESH SSH CONFIG`` block
into ``~/.ssh/config`` so every box can ``ssh <hostname>`` by Tailnet IP with
the right user, and verifies live N×N SSH connectivity.

Security boundaries:
  * Namespace-isolated by default: only peers matching ``Self.UserID`` (e.g.
    ``aither``) are included; external tenant peers are excluded unless
    explicitly requested via ``--namespace``.
  * Non-destructive: existing ``authorized_keys`` entries and user-authored
    ``~/.ssh/config`` sections outside the managed markers are preserved.
  * Never prints private keys; only public keys (``ssh-ed25519 ...``) are
    exchanged.
"""

from __future__ import annotations

import base64
import getpass
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

CONFIG_BEGIN = "# BEGIN AITHERMESH SSH CONFIG (managed by `adk mesh ssh-sync`)"
CONFIG_END = "# END AITHERMESH SSH CONFIG"
AUTH_KEYS_BEGIN = "# BEGIN AITHERMESH AUTHORIZED KEYS"
AUTH_KEYS_END = "# END AITHERMESH AUTHORIZED KEYS"

DEFAULT_MESH_CORE_URLS = ("https://127.0.0.1:8125",)

DEFAULT_CANDIDATE_USERS = ("aither", "ubuntu", "root")
_VALID_PUBKEY_RE = re.compile(
    r"^(ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp(?:256|384|521)|sk-ssh-ed25519@openssh\.com)\s+[A-Za-z0-9+/=]+"
)


@dataclass
class MeshPeer:
    hostname: str
    ip: str
    namespace: str
    online: bool
    is_self: bool = False
    os_name: str = "linux"
    ssh_port_open: bool = False
    ssh_user: str = ""
    ssh_identity: str = ""
    pubkeys: list[str] = field(default_factory=list)
    status: str = "discovered"  # ok | no-sshd | offline | needs-bootstrap | error
    detail: str = ""

    def aliases(self) -> list[str]:
        """Short convenience SSH Host aliases for this peer."""
        names = [self.hostname]
        low = self.hostname.lower()
        # e.g. rtx5070-awnix0 -> awnix0, dgx-spark -> spark
        if "-" in low:
            tail = low.rsplit("-", 1)[-1]
            if len(tail) >= 4 and tail not in names and tail not in ("core", "node", "host", "subnet"):
                names.append(tail)
        return names

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run(cmd: list[str], *, input_text: str | None = None, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _read_tailscale_status_json() -> dict[str, Any]:
    """Read `tailscale status --json` from host CLI or local subnet-router container."""
    candidates: list[list[str]] = []
    if shutil.which("tailscale"):
        candidates.append(["tailscale", "status", "--json"])
    if shutil.which("podman"):
        candidates.append(["podman", "exec", "aitheros-mesh-subnet-router", "tailscale", "status", "--json"])
    if shutil.which("docker"):
        candidates.append(["docker", "exec", "aitheros-mesh-subnet-router", "tailscale", "status", "--json"])

    errors: list[str] = []
    for cmd in candidates:
        try:
            proc = _run(cmd, timeout=10.0)
            if proc.returncode == 0 and proc.stdout.strip():
                return json.loads(proc.stdout)
            errors.append(f"{' '.join(cmd)}: rc={proc.returncode} {proc.stderr.strip()[:120]}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{' '.join(cmd)}: {exc}")
    raise RuntimeError("Could not read tailscale status --json (" + "; ".join(errors) + ")")


def parse_tailscale_peers(
    status_json: dict[str, Any],
    *,
    namespace: str | None = None,
    include_offline: bool = False,
    peer_filter: set[str] | None = None,
) -> tuple[MeshPeer, list[MeshPeer]]:
    """Parse Tailscale status JSON into (self_peer, filtered_peers)."""
    users_map = status_json.get("User") or {}

    def _login_for(uid: Any) -> str:
        entry = users_map.get(str(uid)) or users_map.get(uid) or {}
        return str(entry.get("LoginName") or entry.get("DisplayName") or uid or "")

    def _ipv4(ips: Iterable[str]) -> str:
        for ip in ips or ():
            if "." in ip and ":" not in ip:
                return ip
        return ""

    self_raw = status_json.get("Self") or {}
    self_ns = _login_for(self_raw.get("UserID"))
    target_ns = namespace or self_ns
    self_peer = MeshPeer(
        hostname=str(self_raw.get("HostName") or socket.gethostname()),
        ip=_ipv4(self_raw.get("TailscaleIPs") or ()),
        namespace=self_ns,
        online=True,
        is_self=True,
        os_name=str(self_raw.get("OS") or "linux"),
        ssh_port_open=True,
        ssh_user=getpass.getuser(),
        status="ok",
    )

    peers: list[MeshPeer] = []
    for p in (status_json.get("Peer") or {}).values():
        p_ns = _login_for(p.get("UserID"))
        if target_ns and target_ns != "*" and p_ns != target_ns:
            continue
        hostname = str(p.get("HostName") or "").strip()
        ip = _ipv4(p.get("TailscaleIPs") or ())
        if not hostname or not ip:
            continue
        if peer_filter and hostname not in peer_filter and ip not in peer_filter:
            continue
        online = bool(p.get("Online", False))
        if not online and not include_offline:
            continue
        peers.append(
            MeshPeer(
                hostname=hostname,
                ip=ip,
                namespace=p_ns,
                online=online,
                is_self=False,
                os_name=str(p.get("OS") or "linux"),
                status="discovered" if online else "offline",
            )
        )

    peers.sort(key=lambda x: x.ip)
    return self_peer, peers


def probe_ssh_port(ip: str, port: int = 22, timeout: float = 1.5) -> bool:
    """Fast TCP probe to distinguish SSH-capable hosts from container-only routers."""
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def _pubkey_from_private(priv_path: Path) -> str:
    pub_path = Path(str(priv_path) + ".pub")
    if pub_path.is_file():
        line = pub_path.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
        if line and _VALID_PUBKEY_RE.match(line[0].strip()):
            return line[0].strip()
    if priv_path.is_file() and shutil.which("ssh-keygen"):
        proc = _run(["ssh-keygen", "-y", "-f", str(priv_path)], timeout=5.0)
        if proc.returncode == 0:
            raw = proc.stdout.strip().splitlines()
            if raw and _VALID_PUBKEY_RE.match(raw[0].strip()):
                comment = f"{getpass.getuser()}@{socket.gethostname()}:{priv_path.name}"
                parts = raw[0].strip().split()
                return f"{parts[0]} {parts[1]} {comment}" if len(parts) == 2 else raw[0].strip()
    return ""


def collect_local_identities(
    explicit_identity: str = "",
    *,
    ssh_dir: Path | None = None,
    ensure_keypair: bool = True,
) -> tuple[list[Path], list[str]]:
    """Return (private_key_paths, public_key_lines) for this host.

    Ensures ``~/.ssh/id_ed25519`` exists when ``ensure_keypair=True`` so this
    host always has a stable ed25519 identity for outbound mesh SSH.
    """
    sdir = ssh_dir or (Path.home() / ".ssh")
    sdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(sdir, 0o700)
    except OSError:
        pass

    default_ed = sdir / "id_ed25519"
    if ensure_keypair and not default_ed.exists() and shutil.which("ssh-keygen"):
        comment = f"{getpass.getuser()}@{socket.gethostname()}"
        _run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(default_ed)],
            timeout=10.0,
        )

    candidates: list[Path] = []
    if explicit_identity:
        p = Path(explicit_identity).expanduser()
        if p.is_file():
            candidates.append(p)

    for name in ("id_ed25519", "id_aithermesh", "id_dgx", "id_fleet", "id_rsa"):
        p = sdir / name
        if p.is_file() and p not in candidates:
            candidates.append(p)

    pubkeys: list[str] = []
    seen_core: set[str] = set()
    for priv in candidates:
        pk = _pubkey_from_private(priv)
        if pk:
            core = _pubkey_fingerprint_core(pk)
            if core not in seen_core:
                seen_core.add(core)
                pubkeys.append(pk)

    return candidates, pubkeys


def _pubkey_fingerprint_core(pubkey_line: str) -> str:
    parts = pubkey_line.strip().split()
    if len(parts) >= 2:
        return f"{parts[0]} {parts[1]}"
    return pubkey_line.strip()


def merge_authorized_keys(existing_text: str, new_keys: Iterable[str]) -> tuple[str, int]:
    """Idempotently merge ``new_keys`` into fenced ``authorized_keys`` text.

    Mesh-managed keys are fenced between ``# BEGIN AITHERMESH AUTHORIZED KEYS``
    and ``# END AITHERMESH AUTHORIZED KEYS`` so removed/offboarded peers are
    automatically pruned on the next sync while preserving all human-authored
    keys and comments outside the markers. Deduplicates by ``<keytype> <base64>``.
    Returns ``(merged_text, added_count)``.
    """
    outside_lines: list[str] = []
    outside_cores: set[str] = set()
    prev_managed_cores: set[str] = set()

    in_fence = False
    for raw_ln in existing_text.splitlines():
        ln = raw_ln.rstrip("\r\n")
        stripped = ln.strip()
        if stripped == AUTH_KEYS_BEGIN:
            in_fence = True
            continue
        if in_fence:
            if stripped == AUTH_KEYS_END:
                in_fence = False
                continue
            if stripped and not stripped.startswith("#") and _VALID_PUBKEY_RE.match(stripped):
                prev_managed_cores.add(_pubkey_fingerprint_core(stripped))
            continue
        outside_lines.append(ln)
        if stripped and not stripped.startswith("#") and _VALID_PUBKEY_RE.match(stripped):
            outside_cores.add(_pubkey_fingerprint_core(stripped))

    managed_keys: list[str] = []
    seen_managed: set[str] = set()
    added = 0
    for key in new_keys:
        k = key.strip()
        if not k or not _VALID_PUBKEY_RE.match(k):
            continue
        core = _pubkey_fingerprint_core(k)
        if core in outside_cores or core in seen_managed:
            continue
        seen_managed.add(core)
        managed_keys.append(k)
        if core not in prev_managed_cores:
            added += 1

    out_lines = list(outside_lines)
    if managed_keys:
        out_lines.append(AUTH_KEYS_BEGIN)
        out_lines.extend(managed_keys)
        out_lines.append(AUTH_KEYS_END)

    out = "\n".join(out_lines).rstrip("\n") + ("\n" if out_lines else "")
    return out, added


def _mesh_core_candidate_urls(mesh_core_urls: Iterable[str] | None = None) -> list[str]:
    urls: list[str] = []
    if mesh_core_urls is not None:
        for u in mesh_core_urls:
            s = str(u or "").strip().rstrip("/")
            if s and s not in urls:
                urls.append(s)
        return urls
    env_url = (os.getenv("AITHER_MESH_CORE_URL") or "").strip().rstrip("/")
    if env_url:
        urls.append(env_url)
    env_urls = (os.getenv("AITHER_MESH_CORE_URLS") or "").strip()
    if env_urls:
        for raw_u in env_urls.split(","):
            s = raw_u.strip().rstrip("/")
            if s and s not in urls:
                urls.append(s)
    for u in DEFAULT_MESH_CORE_URLS:
        if u not in urls:
            urls.append(u)
    return urls


_INTERNAL_ENV_CANDIDATES = (
    Path("/etc/aither/aitheros-mesh-core.env"),
    Path("/etc/aither/internal.env"),
)


def _read_env_file_secret(
    paths: Iterable[Path] = _INTERNAL_ENV_CANDIDATES,
    key_names: tuple[str, ...] = ("AITHER_INTERNAL_SECRET", "AITHER_MASTER_KEY"),
) -> str:
    """Best-effort read of an internal secret from host root-only env files."""
    for env_path in paths:
        try:
            if not env_path.is_file():
                continue
            for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                ln = raw.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                if k.strip() in key_names:
                    val = v.strip().strip('"').strip("'")
                    if val:
                        return val
        except OSError:
            continue
    return ""


def _read_aither_auth_bearer(
    auth_file: Path | None = None,
    session_bearer_file: Path | None = None,
) -> str:
    """Best-effort read of the active bearer token from ``~/.aither/auth.json`` or ``session-bearer``."""
    path = auth_file or (Path.home() / ".aither" / "auth.json")
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                active = str(data.get("active_profile") or "").strip()
                profiles = data.get("profiles")
                if active and isinstance(profiles, dict):
                    prof = profiles.get(active)
                    if isinstance(prof, dict):
                        tok = str(prof.get("access_token") or prof.get("token") or "").strip()
                        if tok:
                            return tok
                tok = str(data.get("access_token") or data.get("token") or "").strip()
                if tok:
                    return tok
    except Exception:  # noqa: BLE001
        pass
    sb = session_bearer_file or (Path.home() / ".aither" / "session-bearer")
    try:
        if sb.is_file():
            tok = sb.read_text(encoding="utf-8", errors="ignore").strip()
            if tok:
                return tok
    except OSError:
        pass
    return ""


def _parse_iso_utc(raw: str) -> float | None:
    from datetime import datetime, timezone

    s = (raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _attempt_bearer_refresh(issuer_url: str, current_token: str, *, timeout: float = 4.0) -> dict[str, Any] | None:
    """Best-effort refresh of an expiring Identity bearer token. Never raises."""
    base = (issuer_url or "").strip().rstrip("/")
    if not base or not current_token:
        return None
    for path in ("/auth/refresh", "/api/identity/auth/refresh"):
        try:
            resp = _mesh_core_http_json(
                "POST",
                f"{base}{path}",
                payload={},
                headers={"Authorization": f"Bearer {current_token}", "Accept": "application/json"},
                timeout=timeout,
            )
            if isinstance(resp, dict) and (resp.get("access_token") or resp.get("token")):
                return resp
        except Exception:  # noqa: BLE001
            continue
    return None


def check_and_refresh_auth_token(
    *,
    auth_file: Path | None = None,
    session_bearer_file: Path | None = None,
    refresh_within_seconds: int = 7 * 86400,
    dry_run: bool = False,
    now_ts: float | None = None,
    refresh_fn: Any = None,
) -> dict[str, Any]:
    """Fail-soft bearer freshness check, ``session-bearer`` drift alignment, and refresh hook.

    Prevents newly joined mesh nodes from silently drifting on stale or expiring
    ``~/.aither/auth.json`` / ``~/.aither/session-bearer`` copies used by
    ``awrelay`` and ``mesh-core`` ``/v1/mesh/ssh-keys``. Never raises.
    """
    import time

    a_path = auth_file or (Path.home() / ".aither" / "auth.json")
    sb_path = session_bearer_file or (Path.home() / ".aither" / "session-bearer")
    now = float(now_ts) if now_ts is not None else time.time()

    if not a_path.is_file():
        return {
            "ok": False,
            "status": "missing",
            "needs_reauth": True,
            "session_bearer_synced": False,
            "remediation": "Run `adk login` to create ~/.aither/auth.json",
        }

    try:
        data = json.loads(a_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "status": "corrupt",
            "needs_reauth": True,
            "session_bearer_synced": False,
            "detail": str(exc),
        }

    active = str(data.get("active_profile") or "").strip() if isinstance(data, dict) else ""
    profiles = data.get("profiles") if isinstance(data, dict) else None
    prof = profiles.get(active) if (active and isinstance(profiles, dict) and isinstance(profiles.get(active), dict)) else None
    target = prof if prof is not None else (data if isinstance(data, dict) else {})

    token = str(target.get("access_token") or target.get("token") or "").strip()
    if not token:
        return {
            "ok": False,
            "status": "missing_token",
            "needs_reauth": True,
            "session_bearer_synced": False,
            "remediation": "Run `adk login` to populate ~/.aither/auth.json",
        }

    exp_ts = _parse_iso_utc(str(target.get("expires_at") or ""))
    seconds_remaining = (exp_ts - now) if exp_ts is not None else None
    expired = seconds_remaining is not None and seconds_remaining <= 0
    expiring_soon = (
        seconds_remaining is not None
        and not expired
        and seconds_remaining <= float(refresh_within_seconds)
    )

    refreshed = False
    if (expired or expiring_soon) and not dry_run:
        issuer = str(target.get("issuer") or target.get("endpoint") or "https://api.aitherium.com").strip()
        fn = refresh_fn or _attempt_bearer_refresh
        try:
            ref = fn(issuer, token)
        except Exception:  # noqa: BLE001
            ref = None
        if isinstance(ref, dict):
            new_tok = str(ref.get("access_token") or ref.get("token") or "").strip()
            if new_tok:
                token = new_tok
                target["access_token"] = new_tok
                if ref.get("expires_at"):
                    target["expires_at"] = str(ref["expires_at"])
                    exp_ts = _parse_iso_utc(target["expires_at"])
                    seconds_remaining = (exp_ts - now) if exp_ts is not None else seconds_remaining
                try:
                    a_path.parent.mkdir(parents=True, exist_ok=True)
                    a_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
                    os.chmod(a_path, 0o600)
                except OSError:
                    pass
                refreshed = True
                expired = seconds_remaining is not None and seconds_remaining <= 0
                expiring_soon = (
                    seconds_remaining is not None
                    and not expired
                    and seconds_remaining <= float(refresh_within_seconds)
                )

    # Keep ~/.aither/session-bearer aligned with auth.json (awrelay reads session-bearer directly)
    sb_synced = False
    if not dry_run and not expired:
        try:
            existing_sb = sb_path.read_text(encoding="utf-8", errors="ignore").strip() if sb_path.is_file() else ""
            if existing_sb != token:
                sb_path.parent.mkdir(parents=True, exist_ok=True)
                sb_path.write_text(token + "\n", encoding="utf-8")
                os.chmod(sb_path, 0o600)
                sb_synced = True
        except OSError:
            pass

    if expired:
        status = "expired"
    elif expiring_soon:
        status = "expiring_soon"
    elif refreshed:
        status = "refreshed"
    else:
        status = "fresh"

    return {
        "ok": not expired,
        "status": status,
        "refreshed": refreshed,
        "session_bearer_synced": sb_synced,
        "seconds_remaining": int(seconds_remaining) if seconds_remaining is not None else None,
        "needs_reauth": bool(expired or (expiring_soon and not refreshed)),
        "remediation": (
            "Run `adk login` to refresh ~/.aither/auth.json"
            if (expired or (expiring_soon and not refreshed))
            else ""
        ),
    }


def _mesh_core_auth_headers() -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    internal_key = (
        os.getenv("AITHER_INTERNAL_SECRET")
        or os.getenv("AITHER_MASTER_KEY")
        or _read_env_file_secret()
    ).strip()
    if internal_key:
        headers["X-Internal-Key"] = internal_key
        headers["X-Caller-Type"] = "platform"
    bearer = (
        os.getenv("AITHER_AUTH_TOKEN")
        or os.getenv("AITHER_MESH_SSH_TOKEN")
        or _read_aither_auth_bearer()
    ).strip()
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    return headers


_MESH_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _mesh_core_ssl_context(url: str) -> ssl.SSLContext | None:
    """Return an SSLContext for mesh-core HTTPS requests.

    Enforces strict certificate and hostname verification for all remote/public
    hosts, spoofed hostnames, and IPv4-mapped IPv6 addresses. Relaxes TLS only
    for strictly parsed loopback or Tailscale/AitherMesh CGNAT IPv4 addresses
    when no explicit CA bundle is configured.
    """
    try:
        parsed = urllib.parse.urlparse(url)
        _ = parsed.port
    except ValueError:
        return ssl.create_default_context()
    if (parsed.scheme or "").lower() != "https":
        return None

    explicit_ca = (os.getenv("AITHER_CA_BUNDLE") or "").strip()
    if explicit_ca and os.path.isfile(explicit_ca):
        return ssl.create_default_context(cafile=explicit_ca)

    try:
        from adk._tls import tls_verify

        verify = tls_verify()
        if isinstance(verify, str) and os.path.isfile(verify):
            return ssl.create_default_context(cafile=verify)
    except Exception:  # noqa: BLE001
        pass

    host = (parsed.hostname or "").strip().lower()
    is_local_or_tailnet = host in ("127.0.0.1", "localhost", "::1")
    if not is_local_or_tailnet and host:
        try:
            ip = ipaddress.ip_address(host)
            is_local_or_tailnet = (
                (isinstance(ip, ipaddress.IPv4Address) and (ip.is_loopback or ip in _MESH_CGNAT_NET))
                or (isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is None and ip.is_loopback)
            )
        except ValueError:
            is_local_or_tailnet = False

    if is_local_or_tailnet:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


def _mesh_core_http_json(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    req_headers = dict(headers or {})
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    ctx = _mesh_core_ssl_context(url)
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:  # noqa: S310
        raw = resp.read().decode("utf-8", errors="ignore")
        return json.loads(raw) if raw.strip() else {}


def publish_mesh_ssh_keys(
    namespace: str,
    hostname: str,
    pubkeys: list[str],
    *,
    ip: str = "",
    os_name: str = "linux",
    ssh_user: str = "",
    mesh_core_urls: Iterable[str] | None = None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Publish local SSH public keys to mesh-core (fail-soft when unreachable)."""
    ns = (namespace or "").strip()
    host = (hostname or "").strip()
    valid_keys = [k.strip() for k in pubkeys if k and _VALID_PUBKEY_RE.match(k.strip())]
    if not ns or not host or not valid_keys:
        return {"ok": False, "skipped": True, "detail": "missing namespace, hostname, or valid pubkeys"}

    headers = _mesh_core_auth_headers()
    payload = {
        "namespace": ns,
        "hostname": host,
        "ip": ip,
        "os_name": os_name,
        "ssh_user": ssh_user,
        "pubkeys": valid_keys,
    }
    errors: list[str] = []
    for base in _mesh_core_candidate_urls(mesh_core_urls):
        endpoint = f"{base}/v1/mesh/ssh-keys/publish"
        try:
            resp = _mesh_core_http_json("POST", endpoint, payload=payload, headers=headers, timeout=timeout)
            return {
                "ok": True,
                "url": base,
                "keys_published": int(resp.get("keys_published", len(valid_keys))),
            }
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{base}: {exc}")
    return {"ok": False, "detail": "; ".join(errors) or "no mesh-core URLs configured"}


def pull_mesh_ssh_keys(
    namespace: str,
    *,
    mesh_core_urls: Iterable[str] | None = None,
    timeout: float = 3.0,
) -> tuple[list[str], dict[str, Any]]:
    """Pull namespace-scoped SSH public keys from mesh-core (fail-soft when unreachable)."""
    ns = (namespace or "").strip()
    if not ns:
        return [], {"ok": False, "skipped": True, "detail": "missing namespace"}

    headers = _mesh_core_auth_headers()
    query = urllib.parse.urlencode({"namespace": ns})
    errors: list[str] = []
    for base in _mesh_core_candidate_urls(mesh_core_urls):
        endpoint = f"{base}/v1/mesh/ssh-keys?{query}"
        try:
            resp = _mesh_core_http_json("GET", endpoint, headers=headers, timeout=timeout)
            raw_keys = resp.get("pubkeys") if isinstance(resp, dict) else []
            keys: list[str] = []
            seen: set[str] = set()
            for item in raw_keys or []:
                if not isinstance(item, str):
                    continue
                k = item.strip()
                if not k or not _VALID_PUBKEY_RE.match(k):
                    continue
                core = _pubkey_fingerprint_core(k)
                if core not in seen:
                    seen.add(core)
                    keys.append(k)
            return keys, {"ok": True, "url": base, "keys_pulled": len(keys)}
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{base}: {exc}")
    return [], {"ok": False, "detail": "; ".join(errors) or "no mesh-core URLs configured"}


def _is_windows_peer(peer: MeshPeer) -> bool:
    return (peer.os_name or "").strip().lower().startswith("win")


def _ps_encoded_cmd(script: str) -> str:
    """Wrap a PowerShell script in ``-EncodedCommand`` so it works over cmd.exe or PowerShell SSH shells."""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return f"powershell -NoProfile -NonInteractive -EncodedCommand {encoded}"


def render_ssh_config_block(
    peers: list[MeshPeer],
    *,
    identity_file: str = "~/.ssh/id_ed25519",
    exclude_hostname: str = "",
) -> str:
    """Render the managed AitherMesh `~/.ssh/config` block."""
    body: list[str] = [CONFIG_BEGIN]
    for p in peers:
        if p.hostname == exclude_hostname or not p.ip or not p.ssh_user:
            continue
        host_patterns = " ".join(p.aliases())
        body.append(f"Host {host_patterns}")
        body.append(f"    HostName {p.ip}")
        body.append(f"    User {p.ssh_user}")
        body.append(f"    IdentityFile {identity_file}")
        body.append("    IdentitiesOnly yes")
        body.append("    StrictHostKeyChecking accept-new")
        body.append("    ServerAliveInterval 30")
    body.append(CONFIG_END)
    return "\n".join(body) + "\n"


def update_ssh_config_text(existing_text: str, managed_block: str) -> str:
    """Replace or prepend the managed AitherMesh block in `~/.ssh/config`.

    OpenSSH uses first-match-wins, so prepending ensures live Tailnet IPs
    override stale LAN entries while preserving user-authored blocks below.
    """
    pattern = re.compile(
        re.escape(CONFIG_BEGIN) + r".*?" + re.escape(CONFIG_END) + r"\n?",
        re.DOTALL,
    )
    if pattern.search(existing_text):
        return pattern.sub(managed_block, existing_text, count=1)
    if not existing_text.strip():
        return managed_block
    return managed_block + "\n" + existing_text.lstrip("\n")


def _ssh_base_args(identity: Path | None, *, port: int = 22, timeout: int = 6) -> list[str]:
    args = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={timeout}",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "LogLevel=ERROR",
        "-p", str(port),
    ]
    if identity is not None:
        args += ["-i", str(identity), "-o", "IdentitiesOnly=yes"]
    return args


def _probe_remote_ssh(
    ip: str,
    identities: list[Path],
    candidate_users: list[str],
    *,
    port: int = 22,
) -> tuple[str, Path | None, str]:
    """Find a working ``(user, identity, remote_whoami)`` for ``ip``.

    Passes all candidate identities in a SINGLE SSH connection per user so
    OpenSSH 9.8+ ``PerSourcePenalties`` is not tripped by rapid multi-connection
    probing.
    """
    for user in candidate_users:
        args = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=4",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "LogLevel=ERROR",
            "-p", str(port),
        ]
        if identities:
            args += ["-o", "IdentitiesOnly=yes"]
            for ident in identities:
                args += ["-i", str(ident)]
        try:
            proc = _run(args + [f"{user}@{ip}", "whoami"], timeout=8.0)
            if proc.returncode == 0 and proc.stdout.strip():
                who = proc.stdout.strip().splitlines()[-1]
                # Identify which specific key succeeded (or None if default worked)
                matched = identities[0] if len(identities) == 1 else None
                if matched is None and identities:
                    for ident in identities:
                        p2 = _run(_ssh_base_args(ident, port=port, timeout=4) + [f"{user}@{ip}", "true"], timeout=6.0)
                        if p2.returncode == 0:
                            matched = ident
                            break
                return user, matched, who
        except Exception:  # noqa: BLE001
            continue
    return "", None, ""


def _remote_ensure_and_fetch_pubkeys(
    peer: MeshPeer,
    *,
    ensure_peer_key: bool = True,
    port: int = 22,
) -> list[str]:
    """Ensure the remote peer has ``~/.ssh/id_ed25519`` and return its public keys."""
    ident = Path(peer.ssh_identity) if peer.ssh_identity else None
    if _is_windows_peer(peer):
        gen_ps = (
            "$keyPath = Join-Path $sshDir 'id_ed25519'; "
            "if (-not (Test-Path $keyPath)) { "
            "ssh-keygen -t ed25519 -N '\"\"' -C \"$env:USERNAME@$env:COMPUTERNAME\" -f $keyPath | Out-Null "
            "}; "
            if ensure_peer_key
            else ""
        )
        ps_script = (
            "$sshDir = Join-Path $env:USERPROFILE '.ssh'; "
            "New-Item -ItemType Directory -Force -Path $sshDir | Out-Null; "
            + gen_ps
            + "Get-ChildItem -Path $sshDir -Filter '*.pub' -ErrorAction SilentlyContinue "
            "| ForEach-Object { Get-Content -Path $_.FullName }"
        )
        remote_cmd = _ps_encoded_cmd(ps_script)
    else:
        gen_snippet = (
            'if [ ! -f "$HOME/.ssh/id_ed25519" ]; then '
            'ssh-keygen -t ed25519 -N "" -C "$(whoami)@$(hostname -s)" -f "$HOME/.ssh/id_ed25519" >/dev/null 2>&1; '
            "fi; "
            if ensure_peer_key
            else ""
        )
        remote_cmd = (
            'mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"; '
            + gen_snippet
            + 'cat "$HOME/.ssh/"*.pub 2>/dev/null || true'
        )
    proc = _run(
        _ssh_base_args(ident, port=port) + [f"{peer.ssh_user}@{peer.ip}", remote_cmd],
        timeout=15.0,
    )
    if proc.returncode != 0:
        return []
    keys: list[str] = []
    for ln in proc.stdout.splitlines():
        s = ln.strip()
        if s and _VALID_PUBKEY_RE.match(s):
            keys.append(s)
    return keys


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _remote_install_authorized_keys_windows(
    peer: MeshPeer,
    keys: list[str],
    *,
    port: int = 22,
) -> tuple[bool, int, str]:
    """Install fenced ``authorized_keys`` on a Windows OpenSSH peer via PowerShell.

    Updates ``%USERPROFILE%\\.ssh\\authorized_keys`` and, when the remote user
    is a Windows Administrator, also updates
    ``C:\\ProgramData\\ssh\\administrators_authorized_keys`` with strict ACLs.
    """
    ident = Path(peer.ssh_identity) if peer.ssh_identity else None
    read_user_ps = (
        "$p = Join-Path $env:USERPROFILE '.ssh\\authorized_keys'; "
        "if (Test-Path $p) { Get-Content -Raw -Path $p }"
    )
    read_proc = _run(
        _ssh_base_args(ident, port=port) + [f"{peer.ssh_user}@{peer.ip}", _ps_encoded_cmd(read_user_ps)],
        timeout=12.0,
    )
    if read_proc.returncode != 0:
        return False, 0, read_proc.stderr.strip()[:160]

    existing_user = _normalize_newlines(read_proc.stdout)
    merged_user, added_user = merge_authorized_keys(existing_user, keys)
    user_changed = merged_user != existing_user
    if user_changed:
        write_user_ps = (
            "$sshDir = Join-Path $env:USERPROFILE '.ssh'; "
            "New-Item -ItemType Directory -Force -Path $sshDir | Out-Null; "
            "$content = [Console]::In.ReadToEnd(); "
            "$tmp = Join-Path $sshDir 'authorized_keys.aithermesh.tmp'; "
            "$dst = Join-Path $sshDir 'authorized_keys'; "
            "[System.IO.File]::WriteAllText($tmp, $content, (New-Object System.Text.UTF8Encoding($false))); "
            "Move-Item -Force -Path $tmp -Destination $dst"
        )
        w_proc = _run(
            _ssh_base_args(ident, port=port) + [f"{peer.ssh_user}@{peer.ip}", _ps_encoded_cmd(write_user_ps)],
            input_text=merged_user,
            timeout=12.0,
        )
        if w_proc.returncode != 0:
            return False, 0, w_proc.stderr.strip()[:160]

    # Check if remote user is a Windows Administrator; if so, also manage administrators_authorized_keys
    admin_check_ps = (
        "$isAdmin = ([Security.Principal.WindowsPrincipal]"
        "[Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole("
        "[Security.Principal.WindowsBuiltInRole]::Administrator); "
        "if ($isAdmin) { "
        "Write-Output 'AITHER_WIN_ADMIN=1'; "
        "$ap = 'C:\\ProgramData\\ssh\\administrators_authorized_keys'; "
        "if (Test-Path $ap) { Get-Content -Raw -Path $ap } "
        "} else { Write-Output 'AITHER_WIN_ADMIN=0' }"
    )
    admin_proc = _run(
        _ssh_base_args(ident, port=port) + [f"{peer.ssh_user}@{peer.ip}", _ps_encoded_cmd(admin_check_ps)],
        timeout=12.0,
    )
    admin_changed = False
    added_admin = 0
    if admin_proc.returncode == 0:
        norm_out = _normalize_newlines(admin_proc.stdout)
        lines = norm_out.splitlines()
        if lines and lines[0].strip() == "AITHER_WIN_ADMIN=1":
            existing_admin = "\n".join(lines[1:]) + ("\n" if len(lines) > 1 else "")
            merged_admin, added_admin = merge_authorized_keys(existing_admin, keys)
            admin_changed = merged_admin != existing_admin
            if admin_changed:
                write_admin_ps = (
                    "$sshDir = 'C:\\ProgramData\\ssh'; "
                    "New-Item -ItemType Directory -Force -Path $sshDir | Out-Null; "
                    "$content = [Console]::In.ReadToEnd(); "
                    "$tmp = Join-Path $sshDir 'administrators_authorized_keys.aithermesh.tmp'; "
                    "$dst = Join-Path $sshDir 'administrators_authorized_keys'; "
                    "[System.IO.File]::WriteAllText($tmp, $content, (New-Object System.Text.UTF8Encoding($false))); "
                    "Move-Item -Force -Path $tmp -Destination $dst; "
                    "icacls $dst /inheritance:r /grant 'Administrators:F' /grant 'SYSTEM:F' | Out-Null"
                )
                aw_proc = _run(
                    _ssh_base_args(ident, port=port)
                    + [f"{peer.ssh_user}@{peer.ip}", _ps_encoded_cmd(write_admin_ps)],
                    input_text=merged_admin,
                    timeout=12.0,
                )
                if aw_proc.returncode != 0:
                    return False, added_user, aw_proc.stderr.strip()[:160]

    total_added = max(added_user, added_admin)
    if not user_changed and not admin_changed:
        return True, 0, "already up to date"
    if total_added == 0:
        return True, 0, "pruned revoked key(s)"
    return True, total_added, f"added {total_added} key(s)"


def _remote_install_authorized_keys(
    peer: MeshPeer,
    keys: list[str],
    *,
    port: int = 22,
) -> tuple[bool, int, str]:
    """Idempotently merge ``keys`` into ``authorized_keys`` on ``peer``."""
    if _is_windows_peer(peer):
        return _remote_install_authorized_keys_windows(peer, keys, port=port)

    ident = Path(peer.ssh_identity) if peer.ssh_identity else None
    read_proc = _run(
        _ssh_base_args(ident, port=port)
        + [f"{peer.ssh_user}@{peer.ip}", 'cat "$HOME/.ssh/authorized_keys" 2>/dev/null || true'],
        timeout=12.0,
    )
    if read_proc.returncode != 0:
        return False, 0, read_proc.stderr.strip()[:160]
    existing_norm = _normalize_newlines(read_proc.stdout)
    merged, added = merge_authorized_keys(existing_norm, keys)
    if merged == existing_norm:
        return True, 0, "already up to date"
    write_cmd = (
        'mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh" && '
        'cat > "$HOME/.ssh/authorized_keys.aithermesh.tmp" && '
        'chmod 600 "$HOME/.ssh/authorized_keys.aithermesh.tmp" && '
        'mv "$HOME/.ssh/authorized_keys.aithermesh.tmp" "$HOME/.ssh/authorized_keys"'
    )
    w_proc = _run(
        _ssh_base_args(ident, port=port) + [f"{peer.ssh_user}@{peer.ip}", write_cmd],
        input_text=merged,
        timeout=12.0,
    )
    if w_proc.returncode != 0:
        return False, 0, w_proc.stderr.strip()[:160]
    if added == 0:
        return True, 0, "pruned revoked key(s)"
    return True, added, f"added {added} key(s)"


def _remote_install_ssh_config(
    peer: MeshPeer,
    managed_block: str,
    *,
    port: int = 22,
) -> tuple[bool, str]:
    """Update the managed AitherMesh block in ``~/.ssh/config`` on ``peer``."""
    ident = Path(peer.ssh_identity) if peer.ssh_identity else None
    if _is_windows_peer(peer):
        read_ps = (
            "$p = Join-Path $env:USERPROFILE '.ssh\\config'; "
            "if (Test-Path $p) { Get-Content -Raw -Path $p }"
        )
        read_proc = _run(
            _ssh_base_args(ident, port=port) + [f"{peer.ssh_user}@{peer.ip}", _ps_encoded_cmd(read_ps)],
            timeout=12.0,
        )
        if read_proc.returncode != 0:
            return False, read_proc.stderr.strip()[:160]
        existing_norm = _normalize_newlines(read_proc.stdout)
        updated = update_ssh_config_text(existing_norm, managed_block)
        if updated == existing_norm:
            return True, "unchanged"
        write_ps = (
            "$sshDir = Join-Path $env:USERPROFILE '.ssh'; "
            "New-Item -ItemType Directory -Force -Path $sshDir | Out-Null; "
            "$content = [Console]::In.ReadToEnd(); "
            "$tmp = Join-Path $sshDir 'config.aithermesh.tmp'; "
            "$dst = Join-Path $sshDir 'config'; "
            "[System.IO.File]::WriteAllText($tmp, $content, (New-Object System.Text.UTF8Encoding($false))); "
            "Move-Item -Force -Path $tmp -Destination $dst"
        )
        w_proc = _run(
            _ssh_base_args(ident, port=port) + [f"{peer.ssh_user}@{peer.ip}", _ps_encoded_cmd(write_ps)],
            input_text=updated,
            timeout=12.0,
        )
        if w_proc.returncode != 0:
            return False, w_proc.stderr.strip()[:160]
        return True, "updated"

    read_proc = _run(
        _ssh_base_args(ident, port=port)
        + [f"{peer.ssh_user}@{peer.ip}", 'cat "$HOME/.ssh/config" 2>/dev/null || true'],
        timeout=12.0,
    )
    if read_proc.returncode != 0:
        return False, read_proc.stderr.strip()[:160]
    updated = update_ssh_config_text(read_proc.stdout, managed_block)
    if updated == read_proc.stdout:
        return True, "unchanged"
    write_cmd = (
        'mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh" && '
        'cat > "$HOME/.ssh/config.aithermesh.tmp" && '
        'chmod 600 "$HOME/.ssh/config.aithermesh.tmp" && '
        'mv "$HOME/.ssh/config.aithermesh.tmp" "$HOME/.ssh/config"'
    )
    w_proc = _run(
        _ssh_base_args(ident, port=port) + [f"{peer.ssh_user}@{peer.ip}", write_cmd],
        input_text=updated,
        timeout=12.0,
    )
    if w_proc.returncode != 0:
        return False, w_proc.stderr.strip()[:160]
    return True, "updated"


def _verify_pair(src: MeshPeer, dst: MeshPeer, *, port: int = 22) -> dict[str, Any]:
    """Verify live SSH from ``src`` to ``dst`` using the managed host alias."""
    if src.is_self:
        cmd = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=5",
            "-o", "StrictHostKeyChecking=accept-new",
            dst.hostname,
            "whoami && hostname",
        ]
    else:
        ident = Path(src.ssh_identity) if src.ssh_identity else None
        if _is_windows_peer(src):
            inner = (
                f'ssh -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new '
                f'{dst.hostname} "whoami && hostname"'
            )
        else:
            inner = (
                f"ssh -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new "
                f"{shlex.quote(dst.hostname)} 'whoami && hostname'"
            )
        cmd = _ssh_base_args(ident, port=port) + [f"{src.ssh_user}@{src.ip}", inner]

    try:
        proc = _run(cmd, timeout=15.0)
        ok = proc.returncode == 0
        out = " / ".join(ln.strip() for ln in proc.stdout.splitlines() if ln.strip())
        err = proc.stderr.strip()[:120]
        return {
            "from": src.hostname,
            "to": dst.hostname,
            "ok": ok,
            "detail": out if ok else (err or f"rc={proc.returncode}"),
        }
    except Exception as exc:  # noqa: BLE001
        return {"from": src.hostname, "to": dst.hostname, "ok": False, "detail": str(exc)}


def sync_mesh_ssh(
    *,
    namespace: str | None = None,
    peers_only: list[str] | None = None,
    extra_users: list[str] | None = None,
    explicit_identity: str = "",
    add_keys: list[str] | None = None,
    ensure_peer_keys: bool = True,
    write_config: bool = True,
    verify: bool = True,
    verify_ssh: bool | None = None,
    dry_run: bool = False,
    port: int = 22,
    mesh_core_urls: list[str] | None = None,
) -> dict[str, Any]:
    """Run full-mesh N×N SSH key & config synchronization across AitherMesh."""
    status_json = _read_tailscale_status_json()
    peer_filter = set(peers_only) if peers_only else None
    self_peer, peers = parse_tailscale_peers(
        status_json,
        namespace=namespace,
        include_offline=False,
        peer_filter=peer_filter,
    )

    identities, local_pubkeys = collect_local_identities(
        explicit_identity=explicit_identity,
        ensure_keypair=not dry_run,
    )
    self_peer.pubkeys = list(local_pubkeys)
    self_peer.ssh_identity = str(identities[0]) if identities else ""

    candidate_users: list[str] = []
    cur_user = getpass.getuser()
    # Try explicit --user first, then non-root current user, then fleet defaults (non-root before root)
    ordered_users = list(extra_users or [])
    if cur_user and cur_user != "root":
        ordered_users.append(cur_user)
    ordered_users.extend(DEFAULT_CANDIDATE_USERS)
    if cur_user:
        ordered_users.append(cur_user)
    for u in ordered_users:
        if u and u not in candidate_users:
            candidate_users.append(u)

    # 1. Probe SSH port + auth for every peer
    reachable: list[MeshPeer] = [self_peer]
    needs_bootstrap: list[MeshPeer] = []
    for p in peers:
        p.ssh_port_open = probe_ssh_port(p.ip, port=port)
        if not p.ssh_port_open:
            p.status = "no-sshd"
            p.detail = f"TCP :{port} closed (container/router or sshd stopped)"
            continue
        user, ident, who = _probe_remote_ssh(p.ip, identities, candidate_users, port=port)
        if not user:
            p.status = "needs-bootstrap"
            p.detail = f"SSH open on :{port} but no local key accepted (tried users: {', '.join(candidate_users)})"
            needs_bootstrap.append(p)
            continue
        p.ssh_user = who or user
        p.ssh_identity = str(ident) if ident else ""
        p.status = "ok"
        if not dry_run:
            p.pubkeys = _remote_ensure_and_fetch_pubkeys(p, ensure_peer_key=ensure_peer_keys, port=port)
        reachable.append(p)

    # 2. Fail-soft bearer freshness & session-bearer drift check (prevents awrelay/mesh-core drift)
    auth_health = check_and_refresh_auth_token(dry_run=dry_run)

    # 2b. Zero-touch cold-start key exchange via mesh-core (fail-soft when unreachable)
    target_ns = namespace or self_peer.namespace
    if not dry_run and target_ns and local_pubkeys:
        mesh_core_publish = publish_mesh_ssh_keys(
            target_ns,
            self_peer.hostname,
            local_pubkeys,
            ip=self_peer.ip,
            os_name=self_peer.os_name,
            ssh_user=self_peer.ssh_user,
            mesh_core_urls=mesh_core_urls,
        )
    else:
        mesh_core_publish = {"ok": False, "skipped": True}

    pulled_keys, mesh_core_pull = pull_mesh_ssh_keys(
        target_ns,
        mesh_core_urls=mesh_core_urls,
    )

    # 3. Build union of all mesh public keys
    all_keys: list[str] = []
    seen_core: set[str] = set()
    for key in list(add_keys or []) + pulled_keys + [k for node in reachable for k in node.pubkeys]:
        k = key.strip()
        if not k or not _VALID_PUBKEY_RE.match(k):
            continue
        core = _pubkey_fingerprint_core(k)
        if core not in seen_core:
            seen_core.add(core)
            all_keys.append(k)

    # 3. Distribute authorized_keys + managed ~/.ssh/config to self + every reachable peer
    sync_results: list[dict[str, Any]] = []
    if not dry_run:
        # Local self
        local_ak = Path.home() / ".ssh" / "authorized_keys"
        existing_ak = local_ak.read_text(encoding="utf-8", errors="ignore") if local_ak.is_file() else ""
        merged_ak, added_local = merge_authorized_keys(existing_ak, all_keys)
        local_ak.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        local_ak.write_text(merged_ak, encoding="utf-8")
        os.chmod(local_ak, 0o600)

        cfg_status = "skipped"
        if write_config:
            local_cfg = Path.home() / ".ssh" / "config"
            existing_cfg = local_cfg.read_text(encoding="utf-8", errors="ignore") if local_cfg.is_file() else ""
            # Prefer ~/.ssh/id_ed25519 for self now that it's authorized everywhere
            block = render_ssh_config_block(
                reachable,
                identity_file="~/.ssh/id_ed25519",
                exclude_hostname=self_peer.hostname,
            )
            updated_cfg = update_ssh_config_text(existing_cfg, block)
            local_cfg.write_text(updated_cfg, encoding="utf-8")
            os.chmod(local_cfg, 0o600)
            cfg_status = "updated" if updated_cfg != existing_cfg else "unchanged"

        sync_results.append({
            "hostname": self_peer.hostname,
            "ip": self_peer.ip,
            "user": self_peer.ssh_user,
            "ok": True,
            "keys_added": added_local,
            "config": cfg_status,
        })

        # Remote reachable peers
        for p in reachable:
            if p.is_self:
                continue
            ok_ak, added_ak, ak_detail = _remote_install_authorized_keys(p, all_keys, port=port)
            cfg_st = "skipped"
            if ok_ak and write_config:
                block = render_ssh_config_block(
                    reachable,
                    identity_file="~/.ssh/id_ed25519",
                    exclude_hostname=p.hostname,
                )
                ok_cfg, cfg_st = _remote_install_ssh_config(p, block, port=port)
                if not ok_cfg:
                    ok_ak = False
            sync_results.append({
                "hostname": p.hostname,
                "ip": p.ip,
                "user": p.ssh_user,
                "ok": ok_ak,
                "keys_added": added_ak,
                "config": cfg_st,
                "detail": ak_detail,
            })

    # 4. Verify live N×N SSH matrix
    matrix: list[dict[str, Any]] = []
    do_verify = verify if verify_ssh is None else verify_ssh
    if do_verify and not dry_run and len(reachable) >= 2:
        for src in reachable:
            for dst in reachable:
                if src.hostname == dst.hostname:
                    continue
                matrix.append(_verify_pair(src, dst, port=port))

    # 5. Bootstrap one-liner for any un-bootstrapped peers
    primary_pub = local_pubkeys[0] if local_pubkeys else ""
    bootstrap_cmd = (
        f"mkdir -p ~/.ssh && chmod 700 ~/.ssh && printf '%s\\n' {shlex.quote(primary_pub)} "
        f">> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
        if primary_pub
        else ""
    )

    all_matrix_ok = all(m["ok"] for m in matrix) if matrix else True
    all_sync_ok = all(r["ok"] for r in sync_results) if sync_results else True

    return {
        "ok": all_sync_ok and all_matrix_ok and not needs_bootstrap,
        "dry_run": dry_run,
        "namespace": namespace or self_peer.namespace,
        "self": self_peer.to_dict(),
        "peers": [p.to_dict() for p in peers],
        "reachable_count": len(reachable),
        "keys_in_mesh": len(all_keys),
        "sync": sync_results,
        "verify_matrix": matrix,
        "needs_bootstrap": [p.to_dict() for p in needs_bootstrap],
        "bootstrap_command": bootstrap_cmd if needs_bootstrap else "",
        "mesh_core": {
            "publish": mesh_core_publish,
            "pull": mesh_core_pull,
        },
        "auth_health": auth_health,
    }


def receipt_path() -> Path:
    return Path.home() / ".aither" / "mesh_ssh_sync.json"


def _save_receipt(report: dict[str, Any]) -> None:
    from datetime import datetime, timezone

    try:
        p = receipt_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(report)
        payload["recorded_at"] = datetime.now(timezone.utc).isoformat()
        p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def load_receipt() -> dict[str, Any]:
    p = receipt_path()
    if not p.is_file():
        return {"ok": False, "detail": "no mesh ssh-sync receipt yet"}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"corrupt receipt: {exc}"}


def mount(app: Any, auth: Any, require_owner: Any) -> None:
    """Mount Plane-3 Ops routes ``/ops/mesh/ssh-{status,sync}`` onto the harness daemon.

    Called by ``awrise --executor http`` on a schedule so mesh SSH trust and
    ``~/.ssh/config`` stay converged automatically across all endpoints without
    manual runs. Returns HTTP 200 when converged, or fail-closed HTTP 503 when
    a new peer needs one-time bootstrap or N×N verification fails.
    """
    import asyncio

    from fastapi import Body, Depends
    from fastapi.responses import JSONResponse

    @app.get("/ops/mesh/ssh-status", dependencies=[Depends(auth)])
    def mesh_ssh_status() -> dict[str, Any]:
        return {"ok": True, "receipt": load_receipt(), "path": str(receipt_path())}

    @app.post("/ops/mesh/ssh-sync", dependencies=[Depends(require_owner)])
    async def mesh_ssh_sync_route(body: dict[str, Any] | None = Body(default=None)) -> JSONResponse:
        payload = body if isinstance(body, dict) else {}
        try:
            rep = await asyncio.to_thread(
                sync_mesh_ssh,
                namespace=(str(payload.get("namespace") or "").strip() or None),
                peers_only=payload.get("peers_only") or None,
                verify=bool(payload.get("verify", True)),
                dry_run=bool(payload.get("dry_run", False)),
            )
            if not payload.get("dry_run", False):
                _save_receipt(rep)
            status_code = 200 if rep.get("ok") else 503
            return JSONResponse(content=rep, status_code=status_code)
        except Exception as exc:  # noqa: BLE001
            err = {"ok": False, "error": str(exc)}
            _save_receipt(err)
            return JSONResponse(content=err, status_code=503)
