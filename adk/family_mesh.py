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
except ImportError:  # off-monorepo pip install; required only when invoking CLI commands
    sfm = None  # type: ignore[assignment]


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
    if sfm is None:
        print(
            "error: adk.family_mesh requires AitherOS (lib.hearth.sovereign_family_mesh)",
            file=sys.stderr,
        )
        return 2

    try:
        if args.cmd == "create":
            _mesh, info = sfm.SovereignFamilyMesh.create(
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
            from apps.AitherRoom.sovereign_join import create_family_mesh_app

            try:
                mesh = sfm.SovereignFamilyMesh.open(
                    mesh_id=args.mesh_id, state_dir=args.state_dir, models_dir=args.models_dir
                )
            except sfm.SovereignMeshError:
                if not args.auto_create:
                    raise
                mesh, info = sfm.SovereignFamilyMesh.create(
                    name=args.name,
                    host_url=f"http://{sfm.detect_lan_ip()}:{args.port}",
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

        mesh = sfm.SovereignFamilyMesh.open(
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
                _priv, pubkey = sfm.generate_device_keypair()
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
    except (sfm.SovereignMeshError, ValueError) as exc:
        if getattr(args, "json", False):
            code = getattr(exc, "code", "error")
            _out_json({"ok": False, "error": code, "message": str(exc)})
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
