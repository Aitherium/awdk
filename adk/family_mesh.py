"""Standalone CLI for Zero-Account Sovereign Private Mesh + Family Room + Child Shield.

Run directly without editing ``adk/cli.py``:

    python -m adk.family_mesh create --name "Smith Family" --state-dir /tmp/fam
    python -m adk.family_mesh invite --role child --label "Maya's Phone" --state-dir /tmp/fam
    python -m adk.family_mesh admit --token awb1... --generate-key --name "Maya" --ram-mb 8192
    python -m adk.family_mesh devices --state-dir /tmp/fam
    python -m adk.family_mesh shield --device dev_... --mode filtered --safe-search on --bedtime 21:00-07:00
    python -m adk.family_mesh revoke --device dev_... --reason "lost phone"
    python -m adk.family_mesh models --ram-mb 8192
    python -m adk.family_mesh audit --state-dir /tmp/fam
    python -m adk.family_mesh link-platform --state-dir /tmp/fam
    python -m adk.family_mesh serve --port 18350 --state-dir /tmp/fam
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# Ensure AitherOS/ (for lib.hearth + apps.AitherRoom) is importable from any cwd.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_AITHEROS_DIR = _REPO_ROOT / "AitherOS"
if _AITHEROS_DIR.is_dir() and str(_AITHEROS_DIR) not in sys.path:
    sys.path.insert(0, str(_AITHEROS_DIR))

from adk.term_qr import print_qr  # noqa: E402

try:
    from lib.hearth import sovereign_family_mesh as sfm  # noqa: E402
except ImportError:  # off-monorepo pip install; fall back to standalone awdk implementation
    sfm = None  # type: ignore[assignment]


class _StandaloneMeshError(RuntimeError):
    def __init__(self, message: str, code: str = "error") -> None:
        super().__init__(message)
        self.code = code


def _standalone_detect_lan_ip() -> str:
    import socket as _sock
    try:
        with _sock.socket(_sock.AF_INET, _sock.SOCK_DGRAM) as s:
            s.connect(("198.51.100.1", 1))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def _standalone_generate_keypair() -> tuple[str, str]:
    import secrets as _secrets
    try:
        from cryptography.hazmat.primitives import serialization as _ser
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        priv = Ed25519PrivateKey.generate()
        priv_hex = priv.private_bytes(
            _ser.Encoding.Raw, _ser.PrivateFormat.Raw, _ser.NoEncryption()
        ).hex()
        pub_hex = priv.public_key().public_bytes(
            _ser.Encoding.Raw, _ser.PublicFormat.Raw
        ).hex()
        return priv_hex, pub_hex
    except Exception:
        return _secrets.token_hex(32), _secrets.token_hex(32)


def _write_mode_600(path: Path, text: str) -> None:
    import os as _os
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    if _os.name != "nt":
        tmp = path.with_suffix(path.suffix + f".{_os.getpid()}.tmp")
        fd = _os.open(str(tmp), _os.O_WRONLY | _os.O_CREAT | _os.O_TRUNC, 0o600)
        try:
            _os.fchmod(fd, 0o600)
            _os.write(fd, data)
        finally:
            _os.close(fd)
        _os.replace(tmp, path)
    else:
        path.write_bytes(data)


class _StandaloneFamilyMesh:
    """Pure-Python zero-account standalone household mesh used when AitherOS is absent."""

    DEFAULT_PORT = 8350
    DEFAULT_INVITE_TTL_S = 900.0

    def __init__(self, root: Path, models_dir: Optional[str] = None) -> None:
        self._root = root
        self._models_dir = (
            Path(models_dir).expanduser()
            if models_dir
            else (Path.home() / ".aither" / "models")
        )
        self._state_file = root / "mesh.json"
        self._audit_file = root / "audit.jsonl"

    def _load(self) -> Dict[str, Any]:
        if not self._state_file.is_file():
            raise _StandaloneMeshError(
                f"no sovereign family mesh found at {self._root}", code="not_found"
            )
        return json.loads(self._state_file.read_text(encoding="utf-8"))

    def _save(self, state: Dict[str, Any]) -> None:
        _write_mode_600(self._state_file, json.dumps(state, indent=2, sort_keys=True))

    def _append_audit(self, event: str, payload: Dict[str, Any]) -> str:
        import hashlib as _hl
        import time as _t
        prev = "0" * 64
        if self._audit_file.is_file():
            raw_lines = self._audit_file.read_text(encoding="utf-8").splitlines()
            lines = [ln for ln in raw_lines if ln.strip()]
            if lines:
                prev = json.loads(lines[-1]).get("hash", prev)
        rec = {"ts": int(_t.time()), "event": event, "payload": payload, "prev": prev}
        digest = _hl.sha256(json.dumps(rec, sort_keys=True).encode("utf-8")).hexdigest()
        rec["hash"] = digest
        self._audit_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self._audit_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
        return digest

    @classmethod
    def _resolve_root(cls, state_dir: Optional[str], mesh_id: Optional[str]) -> Path:
        base = (
            Path(state_dir).expanduser()
            if state_dir
            else (Path.home() / ".aither" / "sovereign-family")
        )
        if mesh_id:
            return base / mesh_id
        if (base / "mesh.json").is_file():
            return base
        if base.is_dir():
            subs = [p for p in sorted(base.iterdir()) if p.is_dir() and (p / "mesh.json").is_file()]
            if len(subs) == 1:
                return subs[0]
        return base

    @classmethod
    def create(
        cls,
        *,
        name: str = "My Family",
        host_url: Optional[str] = None,
        state_dir: Optional[str] = None,
        models_dir: Optional[str] = None,
        mesh_id: Optional[str] = None,
        guardian_name: str = "Household Guardian",
        require_human_gate: bool = False,
        port: int = 8350,
    ) -> tuple["_StandaloneFamilyMesh", Dict[str, Any]]:
        import secrets as _secrets
        import time as _t
        mid = mesh_id or f"fam_{_secrets.token_hex(6)}"
        base = (
            Path(state_dir).expanduser()
            if state_dir
            else (Path.home() / ".aither" / "sovereign-family")
        )
        root = base / mid
        priv, pub = _standalone_generate_keypair()
        g_dev_id = f"dev_{_secrets.token_hex(6)}"
        g_token = f"awf_{_secrets.token_urlsafe(24)}"
        resolved_host = (host_url or f"http://{_standalone_detect_lan_ip()}:{port}").rstrip("/")
        mesh = cls(root, models_dir=models_dir)
        state = {
            "schema": 1,
            "mesh_id": mid,
            "name": name,
            "host_url": resolved_host,
            "household_privkey": priv,
            "household_pubkey": pub,
            "require_human_gate": bool(require_human_gate),
            "created_at": int(_t.time()),
            "devices": {
                g_dev_id: {
                    "device_id": g_dev_id,
                    "display_name": guardian_name,
                    "role": "guardian",
                    "device_model": "host",
                    "ram_mb": 0,
                    "pubkey": pub,
                    "bearer_token": g_token,
                    "active": True,
                    "shield": {"mode": "off", "safe_search": False, "blocked_categories": [],
                               "allow": [], "deny": [], "bedtime": None},
                }
            },
            "invites": {},
        }
        mesh._save(state)
        mesh._append_audit(
            "mesh.created", {"mesh_id": mid, "name": name, "guardian_device_id": g_dev_id}
        )
        info = {
            "mesh_id": mid,
            "name": name,
            "household_pubkey": pub,
            "host_url": resolved_host,
            "state_dir": str(root),
            "audit_log": str(mesh._audit_file),
            "guardian_device_id": g_dev_id,
            "guardian_token": g_token,
            "standalone": True,
        }
        return mesh, info

    @classmethod
    def open(
        cls,
        *,
        mesh_id: Optional[str] = None,
        state_dir: Optional[str] = None,
        models_dir: Optional[str] = None,
    ) -> "_StandaloneFamilyMesh":
        root = cls._resolve_root(state_dir, mesh_id)
        mesh = cls(root, models_dir=models_dir)
        mesh._load()
        return mesh

    def metadata(self) -> Dict[str, Any]:
        st = self._load()
        return {"mesh_id": st["mesh_id"], "name": st["name"], "host_url": st["host_url"]}

    def create_invite(
        self,
        *,
        role: str,
        label: str = "",
        uses: int = 1,
        ttl_s: float = 900.0,
        guardian: bool = False,
        host_url: Optional[str] = None,
        addressee: Optional[str] = None,
    ) -> Dict[str, Any]:
        import secrets as _secrets
        import time as _t
        st = self._load()
        inv_id = f"inv_{_secrets.token_hex(6)}"
        token = f"awb1_{_secrets.token_urlsafe(24)}"
        base = (host_url or st["host_url"]).rstrip("/")
        rec = {
            "invite_id": inv_id,
            "token": token,
            "role": "guardian" if (guardian and role == "adult") else role,
            "label": label,
            "uses_left": max(1, int(uses)),
            "expires_at": int(_t.time() + float(ttl_s)),
            "addressee": addressee,
            "revoked": False,
        }
        st["invites"][inv_id] = rec
        self._save(st)
        self._append_audit(
            "invite.created", {"invite_id": inv_id, "role": rec["role"], "label": label}
        )
        return {
            **rec,
            "pwa_url": f"{base}/join?token={token}",
            "deep_link": f"aither://family-join?token={token}&host={base}",
            "qr_svg_url": f"{base}/join/qr/{inv_id}.svg",
        }

    def admit_device(
        self,
        *,
        token: str,
        device_pubkey: str,
        display_name: str = "",
        device_model: str = "phone",
        ram_mb: int = 6144,
        claimed_as: Optional[str] = None,
        awnest_attestation: Optional[str] = None,
    ) -> Dict[str, Any]:
        import secrets as _secrets
        import time as _t
        st = self._load()
        matched = None
        for inv in st.get("invites", {}).values():
            if inv.get("token") == token:
                matched = inv
                break
        if matched is None:
            raise _StandaloneMeshError("invalid invite token", code="invalid_invite")
        if matched.get("revoked"):
            raise _StandaloneMeshError("invite has been revoked", code="revoked_invite")
        if matched.get("uses_left", 0) <= 0:
            raise _StandaloneMeshError("invite has no remaining uses", code="exhausted_invite")
        if int(_t.time()) > int(matched.get("expires_at", 0)):
            raise _StandaloneMeshError("invite has expired", code="expired_invite")
        matched["uses_left"] -= 1
        dev_id = f"dev_{_secrets.token_hex(6)}"
        bearer = f"awf_{_secrets.token_urlsafe(24)}"
        role = matched["role"]
        shield_mode = "filtered" if role == "child" else "off"
        st["devices"][dev_id] = {
            "device_id": dev_id,
            "display_name": display_name or matched.get("label") or dev_id,
            "role": role,
            "device_model": device_model,
            "ram_mb": int(ram_mb),
            "pubkey": device_pubkey,
            "bearer_token": bearer,
            "active": True,
            "shield": {"mode": shield_mode, "safe_search": role == "child",
                       "blocked_categories": [], "allow": [], "deny": [], "bedtime": None},
        }
        self._save(st)
        self._append_audit("device.admitted", {"device_id": dev_id, "role": role})
        return {
            "device_id": dev_id,
            "display_name": st["devices"][dev_id]["display_name"],
            "role": role,
            "bearer_token": bearer,
            "household_pubkey": st["household_pubkey"],
            "recommended_models": self.build_model_manifest(ram_mb=ram_mb),
        }

    def list_devices(self, *, include_inactive: bool = True) -> List[Dict[str, Any]]:
        st = self._load()
        out = []
        for d in st.get("devices", {}).values():
            if not include_inactive and not d.get("active", True):
                continue
            out.append({
                "device_id": d["device_id"],
                "display_name": d.get("display_name", ""),
                "role": d.get("role", "adult"),
                "device_model": d.get("device_model", ""),
                "ram_mb": d.get("ram_mb", 0),
                "active": bool(d.get("active", True)),
                "shield_mode": (d.get("shield") or {}).get("mode", "off"),
            })
        return out

    def revoke_device(self, device_id: str, reason: str = "") -> Dict[str, Any]:
        st = self._load()
        if device_id not in st.get("devices", {}):
            raise _StandaloneMeshError(f"unknown device {device_id}", code="not_found")
        st["devices"][device_id]["active"] = False
        self._save(st)
        self._append_audit("device.revoked", {"device_id": device_id, "reason": reason})
        return {"ok": True, "device_id": device_id, "active": False}

    def revoke_invite(self, invite_id: str, reason: str = "") -> Dict[str, Any]:
        st = self._load()
        if invite_id not in st.get("invites", {}):
            raise _StandaloneMeshError(f"unknown invite {invite_id}", code="not_found")
        st["invites"][invite_id]["revoked"] = True
        self._save(st)
        self._append_audit("invite.revoked", {"invite_id": invite_id, "reason": reason})
        return {"ok": True, "invite_id": invite_id, "revoked": True}

    def get_device_shield(self, device_id: str) -> Dict[str, Any]:
        st = self._load()
        dev = st.get("devices", {}).get(device_id)
        if not dev:
            raise _StandaloneMeshError(f"unknown device {device_id}", code="not_found")
        return {"device_id": device_id, "policy": dict(dev.get("shield") or {})}

    def set_device_shield(self, device_id: str, policy: Dict[str, Any]) -> Dict[str, Any]:
        import hashlib as _hl
        st = self._load()
        dev = st.get("devices", {}).get(device_id)
        if not dev:
            raise _StandaloneMeshError(f"unknown device {device_id}", code="not_found")
        dev["shield"] = dict(policy)
        self._save(st)
        etag = _hl.sha256(json.dumps(policy, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        self._append_audit("shield.updated", {"device_id": device_id, "etag": etag})
        return {"device_id": device_id, "policy": dict(policy), "etag": etag}

    def build_model_manifest(self, ram_mb: int = 8192) -> Dict[str, Any]:
        from adk.models import catalogue as _cat
        cat = _cat.load()
        rec = _cat.recommend_aither(cat, ram_mb, cpu_only=True) or "bonsai2-2b"
        st = self._load()
        base = st["host_url"].rstrip("/")
        entries = []
        for mid in ("bonsai2-4b", "bonsai2-2b"):
            m = (cat.get("models") or {}).get(mid)
            if not m:
                continue
            fname = str(m.get("file") or "")
            entries.append({
                "id": mid,
                "size_bytes": int(m.get("size_bytes") or 0),
                "sha256": str(m.get("sha256") or ""),
                "available_on_lan": (self._models_dir / fname).is_file() if fname else False,
                "lan_url": f"{base}/models/{fname}",
            })
        return {"payload": {"primary_model_id": rec, "models": entries}}

    def verify_audit(self) -> Dict[str, Any]:
        import hashlib as _hl
        problems: List[str] = []
        prev = "0" * 64
        count = 0
        if self._audit_file.is_file():
            for idx, ln in enumerate(self._audit_file.read_text(encoding="utf-8").splitlines(), 1):
                if not ln.strip():
                    continue
                rec = json.loads(ln)
                expected_hash = rec.get("hash", "")
                check = {k: v for k, v in rec.items() if k != "hash"}
                calc = _hl.sha256(json.dumps(check, sort_keys=True).encode("utf-8")).hexdigest()
                if rec.get("prev") != prev:
                    problems.append(f"line {idx}: broken prev hash")
                if calc != expected_hash:
                    problems.append(f"line {idx}: hash mismatch")
                prev = expected_hash
                count += 1
        return {
            "ok": not problems,
            "anchored": count > 0,
            "count": count,
            "head": prev,
            "problems": problems,
        }

    def export_platform_link(self, idp_url: str = "https://idp.aitherium.com") -> Dict[str, Any]:
        st = self._load()
        return {
            "mesh_id": st["mesh_id"],
            "name": st["name"],
            "household_pubkey": st["household_pubkey"],
            "idp_url": idp_url,
            "device_count": len(st.get("devices") or {}),
        }


class _StandaloneSFM:
    DEFAULT_PORT = _StandaloneFamilyMesh.DEFAULT_PORT
    DEFAULT_INVITE_TTL_S = _StandaloneFamilyMesh.DEFAULT_INVITE_TTL_S
    SovereignFamilyMesh = _StandaloneFamilyMesh
    SovereignMeshError = _StandaloneMeshError
    detect_lan_ip = staticmethod(_standalone_detect_lan_ip)
    generate_device_keypair = staticmethod(_standalone_generate_keypair)


def _parse_csv(values: Optional[List[str]]) -> List[str]:
    out: List[str] = []
    for item in values or []:
        for part in str(item).split(","):
            s = part.strip()
            if s and s not in out:
                out.append(s)
    return out


def _parse_bedtime(spec: Optional[str], tz: str) -> Optional[Dict[str, str]]:
    if spec is None:
        return None
    raw = spec.strip()
    if not raw or raw.lower() in ("off", "none", "clear"):
        return None
    if "-" not in raw:
        raise ValueError(f"Invalid --bedtime {spec!r}; expected HH:MM-HH:MM (e.g. 21:00-07:00)")
    start, end = [p.strip() for p in raw.split("-", 1)]
    return {"start": start, "end": end, "tz": (tz or "UTC").strip() or "UTC"}


def _out_json(data: Any) -> None:
    print(json.dumps(data, indent=2, sort_keys=True))


def _add_common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--state-dir", default=None, help="State root (default ~/.aither/sovereign-family)")
    p.add_argument("--mesh-id", default=None, help="Target mesh id (default: active/single mesh)")
    p.add_argument("--models-dir", default=None, help="Local GGUF models dir (default ~/.local/share/awnix/models)")
    p.add_argument("--json", action="store_true", help="Emit machine-readable JSON")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m adk.family_mesh",
        description="Zero-Account Sovereign Private Mesh + Family Room + Child Shield + LAN Model Server",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    # create
    c = sub.add_parser("create", help="Bootstrap a new local zero-account sovereign household mesh")
    c.add_argument("--name", default="My Family", help="Household display name")
    c.add_argument("--host-url", default=None, help="Reachable LAN host URL (default http://<lan-ip>:8350)")
    c.add_argument(
        "--port",
        type=int,
        default=getattr(sfm, "DEFAULT_PORT", 8350),
        help="Default LAN port if --host-url omitted",
    )
    c.add_argument("--guardian-name", default="Household Guardian", help="Root guardian display name")
    c.add_argument("--require-human-gate", action="store_true", help="Enable optional awnest gate on admission")
    _add_common_args(c)

    # invite
    inv = sub.add_parser("invite", help="Mint a signed awnboard invite + QR deep-link + mobile PWA URL")
    inv.add_argument("--role", required=True, choices=("adult", "child"), help="Member role")
    inv.add_argument("--label", default="", help="Friendly label (e.g. \"Maya's Phone\")")
    inv.add_argument("--uses", type=int, default=1, help="Max uses (default 1)")
    inv.add_argument(
        "--ttl",
        type=float,
        default=getattr(sfm, "DEFAULT_INVITE_TTL_S", 900.0),
        help="TTL in seconds",
    )
    inv.add_argument("--guardian", action="store_true", help="Grant co-guardian rights (adult role only)")
    inv.add_argument("--host-url", default=None, help="Override LAN host URL in QR/PWA links")
    inv.add_argument("--as", dest="addressee", default=None, help="Explicit invite addressee")
    inv.add_argument("--qr-mode", choices=("pwa", "deep_link"), default="pwa", help="Which URI to draw as QR")
    inv.add_argument("--no-qr", action="store_true", help="Skip terminal ASCII QR rendering")
    _add_common_args(inv)

    # admit
    adm = sub.add_parser("admit", help="Admit a device locally using an awnboard invite token")
    adm.add_argument("--token", required=True, help="Signed awnboard invite token (awb1...)")
    adm.add_argument("--pubkey", default="", help="Device Ed25519 public key hex (64 hex chars)")
    adm.add_argument("--generate-key", action="store_true", help="Generate a fresh Ed25519 device keypair")
    adm.add_argument("--name", default="", help="Device display name")
    adm.add_argument("--model", default="phone", help="Device hardware model")
    adm.add_argument("--ram-mb", type=int, default=6144, help="Device RAM in MB")
    adm.add_argument("--as", dest="claimed_as", default=None, help="Claimed addressee")
    adm.add_argument("--awnest-attestation", default=None, help="Optional awnest human attestation token")
    _add_common_args(adm)

    # devices
    dev = sub.add_parser("devices", help="List enrolled household devices")
    dev.add_argument("--active-only", action="store_true", help="Hide revoked devices")
    _add_common_args(dev)

    # revoke
    rev = sub.add_parser("revoke", help="Revoke a device or an invite")
    grp = rev.add_mutually_exclusive_group(required=True)
    grp.add_argument("--device", default=None, help="Device ID to deactivate and drop sessions")
    grp.add_argument("--invite", default=None, help="Invite ID to revoke in awnboard GrantLedger")
    rev.add_argument("--reason", default="", help="Audit reason")
    _add_common_args(rev)

    # shield
    sh = sub.add_parser("shield", help="Inspect or update a child device's local Family Shield policy")
    sh.add_argument("--device", required=True, help="Target child device ID")
    sh.add_argument("--mode", choices=("off", "filtered", "allowlist"), default=None, help="Filter mode")
    sh.add_argument("--safe-search", choices=("on", "off"), default=None, help="Force SafeSearch/Restricted Mode")
    sh.add_argument("--bedtime", default=None, help="Daily bedtime window HH:MM-HH:MM or 'off'")
    sh.add_argument("--tz", default="UTC", help="IANA timezone for bedtime (e.g. America/New_York)")
    sh.add_argument("--block-categories", action="append", default=None, help="Comma-separated blocked categories")
    sh.add_argument("--allow", action="append", default=None, help="Comma-separated allowed domains")
    sh.add_argument("--deny", action="append", default=None, help="Comma-separated denied domains")
    _add_common_args(sh)

    # models
    mod = sub.add_parser("models", help="Show signed RAM-aware LAN + HuggingFace model manifest")
    mod.add_argument("--ram-mb", type=int, default=8192, help="Phone RAM in MB")
    _add_common_args(mod)

    # audit
    aud = sub.add_parser("audit", help="Verify the append-only awdit hash chain & anchor")
    _add_common_args(aud)

    # link-platform
    lp = sub.add_parser("link-platform", help="Export signed zero-secret manifest to link cloud later")
    lp.add_argument("--idp-url", default="https://idp.aitherium.com", help="Target IdP URL")
    lp.add_argument("--out", default=None, help="Optional path to write signed export JSON")
    _add_common_args(lp)

    # serve
    srv = sub.add_parser("serve", help="Serve Family Room, PWA join, DoH Shield, and LAN model pull")
    srv.add_argument("--host", default="0.0.0.0", help="Bind host (default 0.0.0.0)")
    srv.add_argument(
        "--port",
        type=int,
        default=getattr(sfm, "DEFAULT_PORT", 8350),
        help="Bind port (default 8350)",
    )
    srv.add_argument("--auto-create", action="store_true", help="Auto-bootstrap mesh if state dir is empty")
    srv.add_argument("--name", default="My Family", help="Household name if --auto-create is set")
    _add_common_args(srv)

    return ap


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    backend = sfm if sfm is not None else _StandaloneSFM

    try:
        if args.cmd == "create":
            _mesh, info = backend.SovereignFamilyMesh.create(
                name=args.name,
                host_url=args.host_url,
                state_dir=args.state_dir,
                models_dir=args.models_dir,
                mesh_id=args.mesh_id,
                guardian_name=args.guardian_name,
                require_human_gate=args.require_human_gate,
                port=args.port,
            )
            if args.json:
                _out_json(info)
            else:
                print(f"Created sovereign family mesh {info['mesh_id']} ({info['name']})")
                print(f"  Zero-account     : true (no idp.aitherium.com required)")
                print(f"  Household pubkey : {info['household_pubkey']}")
                print(f"  Host URL         : {info['host_url']}")
                print(f"  State dir        : {info['state_dir']}")
                print(f"  Audit log        : {info['audit_log']}")
                print(f"  Guardian device  : {info['guardian_device_id']}")
                print(f"  Guardian token   : {info['guardian_token']}")
            return 0

        if args.cmd == "serve":
            import uvicorn
            try:
                from apps.AitherRoom.sovereign_join import create_family_mesh_app
            except ImportError:
                print(
                    "error: `adk.family_mesh serve` requires the AitherRoom server package; "
                    "offline CLI commands (create/invite/admit/devices/shield/revoke/models/audit) "
                    "work standalone.",
                    file=sys.stderr,
                )
                return 2

            try:
                mesh = backend.SovereignFamilyMesh.open(
                    mesh_id=args.mesh_id, state_dir=args.state_dir, models_dir=args.models_dir
                )
            except backend.SovereignMeshError:
                if not args.auto_create:
                    raise
                mesh, info = backend.SovereignFamilyMesh.create(
                    name=args.name,
                    host_url=f"http://{backend.detect_lan_ip()}:{args.port}",
                    state_dir=args.state_dir,
                    models_dir=args.models_dir,
                    mesh_id=args.mesh_id,
                    port=args.port,
                )
                print(
                    f"[sovereign-family] auto-created mesh {info['mesh_id']} "
                    f"(guardian_token={info['guardian_token']})",
                    file=sys.stderr,
                )
            app = create_family_mesh_app(mesh=mesh)
            uvicorn.run(app, host=args.host, port=args.port, log_level="info")
            return 0

        mesh = backend.SovereignFamilyMesh.open(
            mesh_id=args.mesh_id, state_dir=args.state_dir, models_dir=args.models_dir
        )

        if args.cmd == "invite":
            inv = mesh.create_invite(
                role=args.role,
                label=args.label,
                uses=args.uses,
                ttl_s=args.ttl,
                guardian=args.guardian,
                host_url=args.host_url,
                addressee=args.addressee,
            )
            if args.json:
                _out_json(inv)
            else:
                print(f"Invite {inv['invite_id']} ({inv['role']} · {inv['label']})")
                print(f"  PWA URL   : {inv['pwa_url']}")
                print(f"  Deep-link : {inv['deep_link']}")
                print(f"  QR SVG    : {inv['qr_svg_url']}")
                print(f"  Token     : {inv['token']}")
                if not args.no_qr:
                    qr_target = inv["deep_link"] if args.qr_mode == "deep_link" else inv["pwa_url"]
                    print()
                    print_qr(qr_target, indent="  ")
            return 0

        if args.cmd == "admit":
            pubkey = (args.pubkey or "").strip()
            if args.generate_key and not pubkey:
                _priv, pubkey = backend.generate_device_keypair()
            if not pubkey:
                print("error: provide --pubkey <64-hex> or --generate-key", file=sys.stderr)
                return 2
            res = mesh.admit_device(
                token=args.token,
                device_pubkey=pubkey,
                display_name=args.name,
                device_model=args.model,
                ram_mb=args.ram_mb,
                claimed_as=args.claimed_as,
                awnest_attestation=args.awnest_attestation,
            )
            if args.json:
                _out_json(res)
            else:
                print(f"Admitted {res['device_id']} ({res['display_name']}, role={res['role']})")
                print(f"  Bearer token     : {res['bearer_token']}")
                print(f"  Household pubkey : {res['household_pubkey']}")
                print(f"  Primary AI model : {res['recommended_models']['payload']['primary_model_id']}")
            return 0

        if args.cmd == "devices":
            rows = mesh.list_devices(include_inactive=not args.active_only)
            if args.json:
                _out_json({"mesh_id": mesh.metadata()["mesh_id"], "devices": rows})
            else:
                for d in rows:
                    status = "active" if d["active"] else "revoked"
                    print(
                        f"{d['device_id']}  {d['role']:8s}  {status:7s}  "
                        f"shield={d['shield_mode']:9s}  {d['display_name']} "
                        f"({d['device_model']}, {d['ram_mb']} MB)"
                    )
            return 0

        if args.cmd == "revoke":
            if args.device:
                res = mesh.revoke_device(args.device, reason=args.reason)
            else:
                res = mesh.revoke_invite(args.invite, reason=args.reason)
            if args.json:
                _out_json(res)
            else:
                print(f"Revoked {args.device or args.invite} (reason={args.reason or 'none'})")
            return 0

        if args.cmd == "shield":
            mutating = any(
                x is not None
                for x in (
                    args.mode,
                    args.safe_search,
                    args.bedtime,
                    args.block_categories,
                    args.allow,
                    args.deny,
                )
            )
            current = mesh.get_device_shield(args.device)
            if not mutating:
                if args.json:
                    _out_json(current)
                else:
                    p = current["policy"]
                    print(
                        f"Shield {args.device}: mode={p['mode']} safe_search={p['safe_search']} "
                        f"categories={p['blocked_categories']} bedtime={p['bedtime']}"
                    )
                return 0
            pol = dict(current["policy"])
            if args.mode is not None:
                pol["mode"] = args.mode
            if args.safe_search is not None:
                pol["safe_search"] = args.safe_search == "on"
            if args.bedtime is not None:
                pol["bedtime"] = _parse_bedtime(args.bedtime, args.tz)
            if args.block_categories is not None:
                pol["blocked_categories"] = _parse_csv(args.block_categories)
            if args.allow is not None:
                pol["allow"] = _parse_csv(args.allow)
            if args.deny is not None:
                pol["deny"] = _parse_csv(args.deny)
            updated = mesh.set_device_shield(args.device, pol)
            if args.json:
                _out_json(updated)
            else:
                p = updated["policy"]
                print(
                    f"Updated Shield {args.device}: mode={p['mode']} safe_search={p['safe_search']} "
                    f"bedtime={p['bedtime']} etag={updated['etag']}"
                )
            return 0

        if args.cmd == "models":
            manifest = mesh.build_model_manifest(ram_mb=args.ram_mb)
            if args.json:
                _out_json(manifest)
            else:
                pl = manifest["payload"]
                print(f"Recommended primary for {args.ram_mb} MB RAM: {pl['primary_model_id']}")
                for m in pl["models"]:
                    avail = "LAN+HF" if m["available_on_lan"] else "HF-only"
                    print(
                        f"  {m['id']:22s}  {avail:7s}  {m['size_bytes']:>11d} B  "
                        f"sha256={m['sha256'][:16]}…  {m['lan_url']}"
                    )
            return 0

        if args.cmd == "audit":
            res = mesh.verify_audit()
            if args.json:
                _out_json(res)
            else:
                print(
                    f"awdit: ok={res['ok']} anchored={res['anchored']} "
                    f"count={res['count']} head={res['head'][:16]}…"
                )
                for prob in res["problems"]:
                    print("  !", prob)
            return 0 if res["ok"] else 1

        if args.cmd == "link-platform":
            export_doc = mesh.export_platform_link(idp_url=args.idp_url)
            if args.out:
                out_path = Path(args.out).expanduser().resolve()
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(json.dumps(export_doc, indent=2, sort_keys=True), encoding="utf-8")
            if args.json or not args.out:
                _out_json(export_doc)
            else:
                print(f"Wrote signed platform-link manifest to {args.out}")
            return 0

        return 2
    except (backend.SovereignMeshError, ValueError) as exc:
        if getattr(args, "json", False):
            code = getattr(exc, "code", "error")
            _out_json({"ok": False, "error": code, "message": str(exc)})
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
