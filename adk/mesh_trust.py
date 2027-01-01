#!/usr/bin/env python3
"""Repeatable CLI for Two-Sovereign-Mesh One-Way Trust & Per-User Headscale RBAC.

Exposes first-party declarative commands under ``adk mesh``:

    adk mesh trust plan --customer acme \\
        --mesh-a-cidr 100.64.0.0/16 --mesh-a-domain aither.mesh \\
        --mesh-b-cidr 100.65.0.0/16 --mesh-b-domain acme.mesh \\
        [--ports 22,8199,10001] [--output-dir /etc/awnix/mesh-trust/acme] [--json]

    adk mesh trust keygen --key-path /etc/awnix/mesh-trust/breakglass.key
    adk mesh trust ticket-issue --customer acme --operator alice \
        --reason "incident #42" --ttl 3600 --key-path ... --out ticket.json
    adk mesh trust ticket-verify --ticket ticket.json [--pubkey <hex>]
    adk mesh trust on|off|status --customer acme ... [--state-dir ...] [--ticket ...] [--apply]

    adk mesh user-rbac apply --login jdoe \\
        --allow-ips 100.64.0.10,100.64.0.6 \\
        --ports 22,5900,47984-48010,8199,8138,9443,9449,10001 \\
        --deny-ips 100.64.0.7,100.64.0.1,100.64.0.2,100.64.0.3,100.64.0.4,100.64.0.5 \\
        --tag-node 10:tag:tenant-tnt-acme,tag:user-jdoe \\
        [--headscale-url https://hs.aitherium.com] [--token-file /tmp/hs_tok.txt] [--apply]

Zero hardcoded customer/user names; zero secret printing.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence


def _ensure_aitheros_on_path() -> None:
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "AitherOS"
        if cand.is_dir():
            for p in (
                cand,
                cand / "packages" / "awseal",
                cand / "packages" / "awdit",
            ):
                s = str(p)
                if p.is_dir() and s not in sys.path:
                    sys.path.insert(0, s)
            break


def _import_trust_lib():
    _ensure_aitheros_on_path()
    try:
        from lib.mesh import two_mesh_trust as tmt  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "adk mesh trust requires the AitherOS monorepo (lib.mesh.two_mesh_trust) "
            "on PYTHONPATH"
        ) from exc

    return tmt


def _import_headscale_lib():
    _ensure_aitheros_on_path()
    try:
        from lib.compute import headscale_tenant_keys as htk  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "adk mesh user-rbac requires the AitherOS monorepo "
            "(lib.compute.headscale_tenant_keys) on PYTHONPATH"
        ) from exc

    return htk


def _parse_csv(raw: str) -> List[str]:
    return [tok.strip() for tok in (raw or "").split(",") if tok.strip()]


def _parse_node_tags(entries: Sequence[str]) -> Dict[str, List[str]]:
    """Parse ``--tag-node <id>:<tag1>,<tag2>`` arguments."""
    out: Dict[str, List[str]] = {}
    for entry in entries or ():
        if ":" not in entry:
            raise ValueError(f"invalid --tag-node {entry!r}: expected '<node_id>:<tag1>,<tag2>'")
        node_id, raw_tags = entry.split(":", 1)
        nid = node_id.strip()
        tags = _parse_csv(raw_tags)
        if not nid or not tags:
            raise ValueError(f"invalid --tag-node {entry!r}: node_id and tags required")
        out[nid] = tags
    return out


def _read_token_file(path: str) -> str:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"token file not found: {path}")
    return p.read_text(encoding="utf-8").strip()


def _spec_from_args(args: argparse.Namespace):
    tmt = _import_trust_lib()
    ports = _parse_csv(getattr(args, "ports", "") or "")
    return tmt.build_trust_spec(
        customer_slug=args.customer,
        mesh_a_cidr=args.mesh_a_cidr,
        mesh_a_domain=args.mesh_a_domain,
        mesh_b_cidr=args.mesh_b_cidr,
        mesh_b_domain=args.mesh_b_domain,
        mesh_a_slug=getattr(args, "mesh_a_slug", "aither") or "aither",
        mesh_a_url=getattr(args, "mesh_a_url", "https://hs.aitherium.com")
        or "https://hs.aitherium.com",
        mesh_b_url=getattr(args, "mesh_b_url", "") or "",
        allowed_ports=ports,
        bridge_dns_ip=getattr(args, "bridge_dns_ip", "") or "",
        mesh_b_dns_ip=getattr(args, "mesh_b_dns_ip", "") or "",
        max_breakglass_ttl_s=int(getattr(args, "max_ttl", 86400) or 86400),
    )


def _add_spec_arguments(parser: argparse.ArgumentParser, *, required: bool = True) -> None:
    parser.add_argument("--customer", required=required, help="Customer/tenant slug (e.g. acme)")
    parser.add_argument(
        "--mesh-a-cidr",
        default="100.64.0.0/16",
        help="Operator sovereign mesh CIDR (default: 100.64.0.0/16)",
    )
    parser.add_argument(
        "--mesh-a-domain",
        default="aither.mesh",
        help="Operator mesh DNS domain (default: aither.mesh)",
    )
    parser.add_argument(
        "--mesh-b-cidr",
        required=required,
        help="Customer sovereign mesh CIDR (must not overlap Mesh A, e.g. 100.65.0.0/16)",
    )
    parser.add_argument(
        "--mesh-b-domain",
        required=required,
        help="Customer mesh DNS domain (e.g. acme.mesh)",
    )
    parser.add_argument(
        "--mesh-a-slug", default="aither", help="Operator mesh slug (default: aither)"
    )
    parser.add_argument(
        "--mesh-a-url", default="https://hs.aitherium.com", help="Mesh A Headscale URL"
    )
    parser.add_argument("--mesh-b-url", default="", help="Mesh B Headscale URL")
    parser.add_argument(
        "--ports",
        default="",
        help="Optional comma-separated allowed ports/ranges (e.g. 22,8199,47984-48010)",
    )
    parser.add_argument("--bridge-dns-ip", default="", help="Mesh A bridge DNS listener IP")
    parser.add_argument("--mesh-b-dns-ip", default="", help="Mesh B upstream DNS resolver IP")


def add_trust_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="trust_action")

    # plan
    p_plan = sub.add_parser(
        "plan", help="Compile deterministic one-way nftables + split-DNS bundle"
    )
    _add_spec_arguments(p_plan, required=True)
    p_plan.add_argument("--disabled", action="store_true", help="Compile in kill-switch OFF mode")
    p_plan.add_argument(
        "--output-dir", default="", help="Optional directory to write generated configs"
    )
    p_plan.add_argument("--json", action="store_true", help="Emit full JSON bundle")

    # keygen
    p_kg = sub.add_parser("keygen", help="Generate Ed25519 awseal-compatible break-glass keypair")
    p_kg.add_argument("--key-path", required=True, help="Output path for private key (mode 600)")
    p_kg.add_argument("--json", action="store_true")

    # ticket-issue
    p_ti = sub.add_parser(
        "ticket-issue", help="Issue a time-boxed Ed25519 awseal-signed break-glass ticket"
    )
    _add_spec_arguments(p_ti, required=True)
    p_ti.add_argument(
        "--operator", required=True, help="Operator identity requesting break-glass access"
    )
    p_ti.add_argument("--reason", required=True, help="Auditable reason/incident reference")
    p_ti.add_argument("--ttl", type=int, default=3600, help="Ticket TTL in seconds (default: 3600)")
    p_ti.add_argument("--key-path", required=True, help="Ed25519 private key path (no default key)")
    p_ti.add_argument("--out", default="", help="Write signed ticket JSON to file")
    p_ti.add_argument("--json", action="store_true")

    # ticket-verify
    p_tv = sub.add_parser("ticket-verify", help="Verify an awseal-signed break-glass ticket")
    p_tv.add_argument("--ticket", required=True, help="Path to ticket JSON file")
    p_tv.add_argument("--pubkey", default="", help="Expected hex Ed25519 public key (optional pin)")
    p_tv.add_argument("--json", action="store_true")

    # on / off / status
    for act, help_txt in (
        ("on", "Enable one-way trust (requires valid awseal break-glass ticket)"),
        ("off", "Customer 1-command kill-switch OFF (drops ALL cross-mesh traffic + awdit)"),
        ("status", "Inspect kill-switch state, ticket expiry, and awdit chain health"),
    ):
        p = sub.add_parser(act, help=help_txt)
        _add_spec_arguments(p, required=(act != "status"))
        p.add_argument(
            "--state-dir",
            default=os.getenv("AWNIX_MESH_TRUST_STATE_DIR", "/var/lib/awnix/mesh-trust"),
            help="State & awdit directory",
        )
        p.add_argument(
            "--actor", default=os.getenv("USER", "customer"), help="Actor recorded in awdit"
        )
        if act == "on":
            p.add_argument(
                "--ticket", required=True, help="Path to awseal-signed break-glass ticket JSON"
            )
            p.add_argument("--pubkey", default="", help="Pinned Ed25519 public key hex")
            p.add_argument(
                "--apply", action="store_true", help="Apply nftables rules to kernel (nft -f)"
            )
        elif act == "off":
            p.add_argument("--reason", default="customer_killswitch_off", help="Audit reason")
            p.add_argument(
                "--apply", action="store_true", help="Apply nftables drop rules to kernel (nft -f)"
            )
        p.add_argument("--json", action="store_true")


def add_user_rbac_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="user_rbac_action")
    p_apply = sub.add_parser(
        "apply",
        help="Declaratively compile & apply parameterized tag:user-<login> Headscale RBAC + tests",
    )
    p_apply.add_argument(
        "--login", required=True, help="User login slug (becomes tag:user-<login>)"
    )
    p_apply.add_argument("--allow-ips", required=True, help="Comma-separated allowed node IPs")
    p_apply.add_argument(
        "--ports",
        required=True,
        help=(
            "Comma-separated allowed ports/ranges "
            "(e.g. 22,5900,47984-48010,8199,8138,9443,9449,10001)"
        ),
    )
    p_apply.add_argument(
        "--deny-ips",
        default="",
        help="Comma-separated explicitly denied node IPs for Headscale tests",
    )
    p_apply.add_argument(
        "--deny-ports",
        default="50052",
        help="Comma-separated ports explicitly denied even on allowed nodes (default: 50052)",
    )
    p_apply.add_argument(
        "--tag-owner",
        default="aither-tag-admin@",
        help="Headscale tagOwner principal (default: aither-tag-admin@)",
    )
    p_apply.add_argument(
        "--operator-principals",
        default="aither@,aither-nodes@,ci-runners@",
        help="Operator principals preserving access to tag:user-<login>:*",
    )
    p_apply.add_argument(
        "--narrow-tenant-tag",
        default="",
        help=(
            "Optional tag:tenant-<id> scoped to --tenant-infra-ips "
            "so dual-tagged user nodes stay locked"
        ),
    )
    p_apply.add_argument(
        "--tenant-infra-ips",
        default="",
        help=(
            "Comma-separated sibling tenant server IPs keeping full "
            "intra-tenant access when --narrow-tenant-tag is set"
        ),
    )
    p_apply.add_argument(
        "--tag-node",
        action="append",
        default=[],
        help="Set node tags after policy apply: <node_id>:<tag1>,<tag2> (repeatable)",
    )
    p_apply.add_argument(
        "--headscale-url",
        default=os.getenv("AITHER_HEADSCALE_INTERNAL_URL", "https://hs.aitherium.com"),
        help="Headscale control plane URL",
    )
    p_apply.add_argument(
        "--token-file",
        default="",
        help="Mode-600 file containing HEADSCALE_API_KEY (never printed)",
    )
    p_apply.add_argument(
        "--apply", action="store_true", help="Write live policy & node tags (default: dry-run)"
    )
    p_apply.add_argument("--json", action="store_true", help="Emit JSON result")


def run_trust_cli(args: argparse.Namespace) -> int:
    tmt = _import_trust_lib()
    act = getattr(args, "trust_action", None)
    if not act:
        print(
            "Usage: adk mesh trust [plan|keygen|ticket-issue|ticket-verify|on|off|status]",
            file=sys.stderr,
        )
        return 2

    try:
        if act == "plan":
            spec = _spec_from_args(args)
            bundle = tmt.compile_one_way_trust_bundle(
                spec, enabled=not getattr(args, "disabled", False)
            )
            written = None
            if getattr(args, "output_dir", ""):
                written = tmt.write_trust_bundle_to_dir(
                    spec, args.output_dir, enabled=not getattr(args, "disabled", False)
                )
                bundle["written_files"] = written
            if getattr(args, "json", False):
                print(json.dumps(bundle, indent=2, sort_keys=True))
            else:
                print(
                    f"Trust: {bundle['trust_id']} "
                    f"({bundle['mesh_a']['cidr']} -> {bundle['mesh_b']['cidr']})"
                )
                print(
                    f"Split-DNS: Mesh A resolves *.{bundle['mesh_b']['dns_domain']} "
                    f"via {bundle['split_dns']['bridge_dns_ip']}; "
                    "Mesh B visibility="
                    f"{bundle['split_dns']['mesh_b_visibility_into_mesh_a']}"
                )
                print(f"Kill-switch: {bundle['killswitch_commands']['off']}")
                if written:
                    print(f"Wrote: {', '.join(written.values())}")
            return 0

        if act == "keygen":
            rep = tmt.generate_break_glass_keypair(args.key_path)
            if getattr(args, "json", False):
                print(json.dumps(rep, indent=2))
            else:
                print(f"Keypair generated: {rep['private_key_path']} (pubkey={rep['public_key']})")
            return 0

        if act == "ticket-issue":
            spec = _spec_from_args(args)
            ticket = tmt.issue_break_glass_ticket(
                spec,
                operator=args.operator,
                reason=args.reason,
                ttl_seconds=args.ttl,
                key_path=args.key_path,
            )
            doc = ticket.to_dict()
            if getattr(args, "out", ""):
                Path(args.out).write_text(
                    json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
                )
            print(json.dumps(doc, indent=2, sort_keys=True))
            return 0

        if act == "ticket-verify":
            raw = json.loads(Path(args.ticket).read_text(encoding="utf-8"))
            rep = tmt.verify_break_glass_ticket(
                raw, expected_public_key=getattr(args, "pubkey", "") or ""
            )
            print(json.dumps(rep, indent=2, sort_keys=True))
            return 0 if rep.get("ok") else 1

        if act == "off":
            spec = _spec_from_args(args)
            rep = tmt.killswitch_off(
                spec,
                state_dir=args.state_dir,
                actor=args.actor,
                reason=args.reason,
                apply_nft=bool(args.apply),
            )
            print(json.dumps(rep, indent=2, sort_keys=True))
            return 0 if rep.get("ok") else 1

        if act == "on":
            spec = _spec_from_args(args)
            raw_ticket = json.loads(Path(args.ticket).read_text(encoding="utf-8"))
            rep = tmt.killswitch_on(
                spec,
                state_dir=args.state_dir,
                ticket=raw_ticket,
                expected_public_key=getattr(args, "pubkey", "") or "",
                require_ticket=True,
                actor=args.actor,
                apply_nft=bool(args.apply),
            )
            print(json.dumps(rep, indent=2, sort_keys=True))
            return 0 if rep.get("ok") else 1

        if act == "status":
            spec = None
            if (
                getattr(args, "customer", "")
                and getattr(args, "mesh_b_cidr", "")
                and getattr(args, "mesh_b_domain", "")
            ):
                spec = _spec_from_args(args)
            rep = tmt.killswitch_status(spec, state_dir=args.state_dir)
            print(json.dumps(rep, indent=2, sort_keys=True))
            return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1
    return 1


def run_user_rbac_cli(args: argparse.Namespace) -> int:
    htk = _import_headscale_lib()
    act = getattr(args, "user_rbac_action", None)
    if act != "apply":
        print(
            "Usage: adk mesh user-rbac apply --login <slug> --allow-ips ... --ports ...",
            file=sys.stderr,
        )
        return 2
    try:
        allow_ips = _parse_csv(args.allow_ips)
        ports = _parse_csv(args.ports)
        deny_ips = _parse_csv(getattr(args, "deny_ips", "") or "")
        deny_ports = [int(p) for p in _parse_csv(getattr(args, "deny_ports", "50052") or "")]
        operators = tuple(_parse_csv(getattr(args, "operator_principals", "") or ""))
        node_tags = _parse_node_tags(getattr(args, "tag_node", []) or [])

        patch = htk.build_user_rbac_policy_patch(
            args.login,
            allow_ips,
            ports,
            deny_ips=deny_ips,
            deny_ports=tuple(deny_ports),
            tag_owner=args.tag_owner,
            operator_principals=operators or ("aither@", "aither-nodes@", "ci-runners@"),
            narrow_tenant_tag=getattr(args, "narrow_tenant_tag", "") or "",
            tenant_infra_ips=_parse_csv(getattr(args, "tenant_infra_ips", "") or ""),
        )
        api_key = _read_token_file(args.token_file) if getattr(args, "token_file", "") else None
        rep = htk.apply_user_rbac_policy(
            patch,
            node_tags=node_tags or None,
            dry_run=not bool(args.apply),
            base_url=args.headscale_url,
            api_key=api_key,
        )
        print(json.dumps(rep, indent=2, sort_keys=True))
        return 0 if rep.get("ok") else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="AitherMesh Two-Sovereign-Mesh Trust & Per-User RBAC CLI"
    )
    sub = parser.add_subparsers(dest="mode")
    p_trust = sub.add_parser("trust", help="Two-Sovereign-Mesh One-Way Trust Bridge")
    add_trust_arguments(p_trust)
    p_rbac = sub.add_parser(
        "user-rbac", help="Parameterized per-user Headscale RBAC (tag:user-<login>)"
    )
    add_user_rbac_arguments(p_rbac)
    args = parser.parse_args(argv)
    if args.mode == "trust":
        return run_trust_cli(args)
    if args.mode == "user-rbac":
        return run_user_rbac_cli(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
