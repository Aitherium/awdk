"""CLI entry point for `awpack` and `adk pack`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, List, Optional

from .pack_manager import (
    DEFAULT_COMMUNITY_REPO_ID,
    DEFAULT_COMMUNITY_REPO_URL,
    VALID_AUTO_APPLY,
    VALID_CHANNELS,
    VALID_KINDS,
    AwpackError,
    AwpackManager,
    PackageEntry,
    build_ui_bundle,
    detect_host_hardware,
    generate_signing_keypair,
    publish_package,
    sha256_file,
)

CLI_VERBS = (
    "repo",
    "subscribe",
    "unsubscribe",
    "list",
    "check",
    "upgrade",
    "hold",
    "unhold",
    "rollback",
    "publish",
    "build-ui",
    "keygen",
)


def _add_hw_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--arch", default=None, help="Override target CPU arch (e.g. x86_64, aarch64)")
    p.add_argument("--cuda-arch", default=None, help="Override target CUDA compute arch (e.g. sm_120, sm_121)")
    p.add_argument("--vram-gb", type=float, default=None, help="Override available GPU VRAM in GB")
    p.add_argument("--os-family", default=None, help="Override OS family (e.g. linux, bootc, wsl2)")


def build_parser(prog: str = "awpack") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog,
        description=(
            "AitherOS unified package manager "
            "(os-image, kernel, engine, model, service, brick, ui, "
            "toolpack, skillpack, agent, stack, bundle)"
        ),
    )
    p.add_argument("--config", type=Path, default=None, help="Override awpack.yaml path")
    p.add_argument("--state-dir", type=Path, default=None, help="Override awpack state/cache directory")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")

    sub = p.add_subparsers(dest="subcommand", required=True)

    # repo
    repo_p = sub.add_parser("repo", help="Manage signed package repositories")
    repo_sub = repo_p.add_subparsers(dest="repo_cmd", required=True)

    ra = repo_sub.add_parser("add", help="Add or update a trusted repository")
    ra.add_argument("repo_id", help="Repository identifier (e.g. aitherium-official)")
    ra.add_argument("url", help="Index URL or file:// path to repo-index.json")
    ra.add_argument("--public-key", required=True, help="Trusted 64-hex Ed25519 public key")
    ra.add_argument("--priority", type=int, default=100, help="Repository priority (higher wins)")
    ra.add_argument("--disabled", action="store_true", help="Add repository in disabled state")
    ra.add_argument("--auth", default="", help="Optional repo auth mode (e.g. 'aither')")
    ra.add_argument(
        "--auth-header", default="", help="Optional auth header name (or 'Header: value')"
    )

    rac = repo_sub.add_parser(
        "add-community",
        help="Add the authenticated Aitherium Community AWPACK repository",
    )
    rac.add_argument(
        "--repo-id",
        default=DEFAULT_COMMUNITY_REPO_ID,
        help=f"Repository id (default: {DEFAULT_COMMUNITY_REPO_ID})",
    )
    rac.add_argument(
        "--url",
        default=DEFAULT_COMMUNITY_REPO_URL,
        help=f"Community repo-index.json URL (default: {DEFAULT_COMMUNITY_REPO_URL})",
    )
    rac.add_argument(
        "--public-key",
        default="",
        help="Trusted 64-hex Ed25519 public key (fetches sibling /pubkey if omitted)",
    )
    rac.add_argument("--auth", default="aither", help="Auth mode (default: aither)")
    rac.add_argument("--auth-header", default="", help="Optional custom auth header")
    rac.add_argument("--priority", type=int, default=90, help="Repository priority (default: 90)")
    rac.add_argument("--disabled", action="store_true", help="Add repository in disabled state")

    repo_sub.add_parser("list", help="List configured repositories")

    rs = repo_sub.add_parser("sync", help="Fetch and Ed25519-verify repository indexes")
    rs.add_argument("repo_id", nargs="?", default=None, help="Optional single repo ID to sync")

    # subscribe / unsubscribe
    sub_p = sub.add_parser("subscribe", help="Subscribe to a package name, kind:<kind>, or '*'")
    sub_p.add_argument("selector", help="Package name, 'kind:<kind>', or '*'")
    sub_p.add_argument("--channel", choices=VALID_CHANNELS, default=None)
    sub_p.add_argument("--auto-apply", choices=VALID_AUTO_APPLY, default=None)

    unsub_p = sub.add_parser("unsubscribe", help="Unsubscribe / opt out of a package or kind")
    unsub_p.add_argument("selector", help="Package name or 'kind:<kind>'")

    # list
    list_p = sub.add_parser("list", help="List packages from synced verified repositories")
    list_p.add_argument("--kind", choices=VALID_KINDS, default=None)
    list_p.add_argument("--subscribed", action="store_true", help="Show only subscribed packages")

    # check
    chk_p = sub.add_parser("check", help="Check available updates for subscribed packages")
    chk_p.add_argument("--package", default=None, help="Filter by package name")
    chk_p.add_argument("--kind", choices=VALID_KINDS, default=None)
    _add_hw_args(chk_p)

    # upgrade
    upg_p = sub.add_parser("upgrade", help="Plan or execute upgrades according to subscription policy")
    upg_p.add_argument("--package", default=None, help="Upgrade a specific package")
    upg_p.add_argument("--kind", choices=VALID_KINDS, default=None)
    upg_p.add_argument("--dry-run", action="store_true", help="Print upgrade plan without mutating state")
    upg_p.add_argument("--apply", action="store_true", dest="force_apply", help="Explicitly pull/apply even if policy is notify/manual")
    upg_p.add_argument("--execute", action="store_true", dest="use_executors", help="Invoke real per-kind install executors (bootc/podman/pip/adk-pack/bundle-swap)")
    upg_p.add_argument("--continue-on-error", action="store_true", help="Continue upgrading remaining packages if one package executor fails")
    upg_p.add_argument("--only-apply", action="store_true", help="Only execute packages whose effective auto_apply policy is 'apply'")
    _add_hw_args(upg_p)

    # hold / unhold
    hold_p = sub.add_parser("hold", help="Pin/hold a package so upgrades skip it")
    hold_p.add_argument("package", help="Package name")
    hold_p.add_argument("--version", default="*", help="Pinned version label (default: *)")

    unhold_p = sub.add_parser("unhold", help="Remove hold on a package")
    unhold_p.add_argument("package", help="Package name")

    # rollback
    rb_p = sub.add_parser("rollback", help="Roll back an installed package to its previous version")
    rb_p.add_argument("package", help="Package name")
    rb_p.add_argument("--dry-run", action="store_true")
    rb_p.add_argument("--execute", action="store_true", dest="use_executors", help="Restore files from rollback snapshot and reload affected services")

    # publish
    pub_p = sub.add_parser("publish", help="Add/update a package entry and sign repo-index.json with Ed25519")
    pub_p.add_argument("--index", type=Path, required=True, help="Path to repo-index.json")
    pub_p.add_argument("--repo-id", default="aitherium-official")
    pub_p.add_argument("--name", required=True)
    pub_p.add_argument("--kind", choices=VALID_KINDS, required=True)
    pub_p.add_argument("--version", required=True)
    pub_p.add_argument("--channel", choices=VALID_CHANNELS, default="stable")
    pub_p.add_argument(
        "--artifact",
        default="",
        help="OCI ref, URL, or local path (optional when --yank updates an entry)",
    )
    pub_p.add_argument("--sha256", default="", help="Artifact sha256 (auto-computed if --artifact-file is given)")
    pub_p.add_argument("--artifact-file", type=Path, default=None, help="Optional local file to hash")
    pub_p.add_argument("--summary", default="")
    pub_p.add_argument("--mirror", action="append", default=[], help="Preferred mirror URL (repeatable)")
    pub_p.add_argument("--requires", action="append", default=[], help="Dependency 'kind:name' or 'name' (repeatable)")
    pub_p.add_argument("--arch", action="append", default=[], help="Required arch constraint (repeatable)")
    pub_p.add_argument("--cuda-arch", action="append", default=[], help="Required CUDA arch constraint (repeatable)")
    pub_p.add_argument("--min-vram-gb", type=float, default=None, help="Minimum VRAM GB constraint")
    pub_p.add_argument("--os-family", action="append", default=[], help="Required OS family constraint (repeatable)")
    pub_p.add_argument("--metadata-json", default="", help="Optional JSON object merged into package metadata")
    pub_p.add_argument(
        "--requires-entitlement",
        action="store_true",
        help="Mark entry as requiring purchase/entitlement auth",
    )
    pub_p.add_argument(
        "--yank",
        action="store_true",
        help="Mark this package version as yanked/revoked in the signed index",
    )
    pub_p.add_argument(
        "--yank-reason",
        default="",
        help="Human-readable revocation reason when --yank is set",
    )
    pub_p.add_argument("--key-file", type=Path, default=None, help="File containing 64-hex Ed25519 private seed")
    pub_p.add_argument("--key-hex", default="", help="64-hex Ed25519 private seed")

    # build-ui
    bui_p = sub.add_parser("build-ui", help="Build a reproducible LF-normalized kind:ui desktop bundle (.tar.gz + .sha256 + optional .sig/index)")
    bui_p.add_argument("--source", type=Path, required=True, help="Path to aitheros-ui repo root or desktop/linux dir")
    bui_p.add_argument("--out", "-o", type=Path, required=True, help="Output directory for tarball and sidecars")
    bui_p.add_argument("--name", default="aitheros-ui", help="UI package name (default: aitheros-ui)")
    bui_p.add_argument("--version", required=True, help="Bundle version (e.g. 2026.12.09.1)")
    bui_p.add_argument("--git-rev", default="", help="Optional git commit SHA embedded in bundle-manifest.json")
    bui_p.add_argument("--key-file", type=Path, default=None, help="Optional file containing 64-hex Ed25519 private seed")
    bui_p.add_argument("--key-hex", default="", help="Optional 64-hex Ed25519 private seed")
    bui_p.add_argument("--index", type=Path, default=None, help="Optional repo-index.json to upsert and sign")
    bui_p.add_argument("--repo-id", default="aitherium-official")
    bui_p.add_argument("--channel", choices=VALID_CHANNELS, default="stable")
    bui_p.add_argument("--artifact-url", default="", help="HTTPS artifact URL recorded in repo-index.json (defaults to file:// tarball)")
    bui_p.add_argument("--summary", default="awnix Linux desktop bundle (taskbar, waybar, hyprland, voice, mission control)")

    # keygen
    kg_p = sub.add_parser("keygen", help="Generate a new Ed25519 signing keypair")
    kg_p.add_argument("--out", type=Path, default=None, help="Write private seed hex to file (0600)")

    return p


def _emit_security_warnings(rows: Any, *, as_json: bool) -> None:
    if as_json:
        return
    if isinstance(rows, dict):
        items = rows.get("results", [])
    elif isinstance(rows, list):
        items = rows
    else:
        items = []
    seen: set[str] = set()
    for row in items:
        if isinstance(row, dict):
            warn = str(row.get("security_warning") or "").strip()
            if warn and warn not in seen:
                seen.add(warn)
                print(warn, file=sys.stderr)


def _emit(obj: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, indent=2, sort_keys=True))
    elif isinstance(obj, list):
        if not obj:
            print("(none)")
            return
        for row in obj:
            if isinstance(row, dict):
                _skip_cols = ("metadata", "artifact", "sha256", "security_warning")
                parts = [f"{k}={v}" for k, v in row.items() if k not in _skip_cols]
                print("  " + "  ".join(parts))
            else:
                print(row)
        _emit_security_warnings(obj, as_json=False)
    elif isinstance(obj, dict):
        print(json.dumps(obj, indent=2, sort_keys=True))
        _emit_security_warnings(obj, as_json=False)
    else:
        print(obj)


def main(argv: Optional[List[str]] = None, *, prog: str = "awpack") -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--list-verbs" in raw_argv:
        for verb in CLI_VERBS:
            print(verb)
        return 0
    parser = build_parser(prog=prog)
    args = parser.parse_args(raw_argv)
    mgr = AwpackManager(config_path=args.config, state_dir=args.state_dir)

    try:
        if args.subcommand == "repo":
            if args.repo_cmd == "add":
                entry = mgr.repo_add(
                    args.repo_id,
                    args.url,
                    args.public_key,
                    enabled=not args.disabled,
                    priority=args.priority,
                    auth=args.auth,
                    auth_header=args.auth_header,
                )
                _emit(entry.to_public_dict(), as_json=args.as_json)
                return 0
            if args.repo_cmd == "add-community":
                entry = mgr.repo_add_community(
                    repo_id=args.repo_id,
                    url=args.url,
                    public_key=args.public_key,
                    auth=args.auth,
                    auth_header=args.auth_header,
                    enabled=not args.disabled,
                    priority=args.priority,
                )
                _emit(entry.to_public_dict(), as_json=args.as_json)
                return 0
            if args.repo_cmd == "list":
                _emit(mgr.repo_list(), as_json=args.as_json)
                return 0
            if args.repo_cmd == "sync":
                _emit(mgr.repo_sync(args.repo_id), as_json=args.as_json)
                return 0

        if args.subcommand == "subscribe":
            cfg = mgr.subscribe(args.selector, channel=args.channel, auto_apply=args.auto_apply)
            _emit(cfg.to_dict()["subscriptions"], as_json=args.as_json)
            return 0

        if args.subcommand == "unsubscribe":
            cfg = mgr.unsubscribe(args.selector)
            _emit(cfg.to_dict()["subscriptions"], as_json=args.as_json)
            return 0

        if args.subcommand == "list":
            _emit(mgr.list_packages(kind=args.kind, subscribed_only=args.subscribed), as_json=args.as_json)
            return 0

        if args.subcommand == "check":
            hw = detect_host_hardware(
                arch=args.arch,
                cuda_arch=args.cuda_arch,
                vram_gb=args.vram_gb,
                os_family=args.os_family,
            )
            _emit(mgr.check(package=args.package, kind=args.kind, hardware=hw), as_json=args.as_json)
            return 0

        if args.subcommand == "upgrade":
            hw = detect_host_hardware(
                arch=args.arch,
                cuda_arch=args.cuda_arch,
                vram_gb=args.vram_gb,
                os_family=args.os_family,
            )
            res = mgr.upgrade(
                package=args.package,
                kind=args.kind,
                dry_run=args.dry_run,
                force_apply=args.force_apply,
                hardware=hw,
                use_executors=args.use_executors,
                continue_on_error=args.continue_on_error,
                only_apply=args.only_apply,
            )
            _emit(res, as_json=args.as_json)
            return 0

        if args.subcommand == "hold":
            cfg = mgr.hold(args.package, args.version)
            _emit(cfg.holds, as_json=args.as_json)
            return 0

        if args.subcommand == "unhold":
            cfg = mgr.unhold(args.package)
            _emit(cfg.holds, as_json=args.as_json)
            return 0

        if args.subcommand == "rollback":
            res = mgr.rollback(
                args.package,
                dry_run=args.dry_run,
                use_executors=args.use_executors,
            )
            _emit(res, as_json=args.as_json)
            return 0

        if args.subcommand == "build-ui":
            key_hex = args.key_hex.strip()
            if not key_hex and args.key_file:
                key_hex = args.key_file.read_text(encoding="utf-8").strip()
            built = build_ui_bundle(
                args.source,
                args.out,
                name=args.name,
                version=args.version,
                git_rev=args.git_rev,
                signing_key_hex=key_hex,
            )
            if args.index is not None:
                if not key_hex:
                    raise AwpackError("--index requires --key-file or --key-hex to sign repo-index.json")
                art_url = args.artifact_url.strip() or Path(built["tarball_path"]).as_uri()
                pkg = PackageEntry(
                    name=args.name,
                    kind="ui",
                    version=args.version,
                    channel=args.channel,
                    artifact=art_url,
                    sha256=built["sha256"],
                    size_bytes=int(built["size_bytes"]),
                    summary=args.summary,
                    constraints={"os_family": "linux"},
                    metadata={
                        "unit": "aither-desktop.service",
                        "restart_units": list(built["restart_units"]),
                        "target_path": "~/.local/bin",
                        "dev_override_marker": ".dev-override",
                        "git_rev": built["git_rev"],
                    },
                )
                signed = publish_package(args.index, pkg, key_hex, repo_id=args.repo_id)
                built["repo_index"] = {
                    "path": str(args.index),
                    "repo_id": signed["repo_id"],
                    "public_key": signed["public_key"],
                    "packages": len(signed["packages"]),
                }
            _emit(built, as_json=args.as_json)
            return 0

        if args.subcommand == "publish":
            key_hex = args.key_hex.strip()
            if not key_hex and args.key_file:
                key_hex = args.key_file.read_text(encoding="utf-8").strip()
            if not key_hex:
                raise AwpackError("provide --key-file or --key-hex to sign repo-index.json")
            digest = args.sha256.strip()
            size = 0
            if args.artifact_file and args.artifact_file.is_file():
                digest = digest or sha256_file(args.artifact_file)
                size = args.artifact_file.stat().st_size
            constraints = {}
            if args.arch:
                constraints["arch"] = list(args.arch)
            if args.cuda_arch:
                constraints["cuda_arch"] = list(args.cuda_arch)
            if args.min_vram_gb is not None:
                constraints["min_vram_gb"] = float(args.min_vram_gb)
            if args.os_family:
                constraints["os_family"] = list(args.os_family)
            metadata = {}
            if args.metadata_json.strip():
                parsed_meta = json.loads(args.metadata_json)
                if not isinstance(parsed_meta, dict):
                    raise AwpackError("--metadata-json must be a JSON object")
                metadata = parsed_meta
            pkg = PackageEntry(
                name=args.name,
                kind=args.kind,
                version=args.version,
                channel=args.channel,
                artifact=args.artifact,
                sha256=digest,
                size_bytes=size,
                summary=args.summary,
                requires=list(args.requires),
                mirrors=list(args.mirror),
                constraints=constraints,
                metadata=metadata,
                requires_entitlement=bool(args.requires_entitlement),
                yanked=bool(args.yank),
                yank_reason=str(args.yank_reason or "").strip(),
            )
            signed = publish_package(
                args.index,
                pkg,
                key_hex,
                repo_id=args.repo_id,
                yanked=True if args.yank else None,
                yank_reason=args.yank_reason if args.yank_reason else None,
            )
            _emit(
                {
                    "index": str(args.index),
                    "repo_id": signed["repo_id"],
                    "public_key": signed["public_key"],
                    "packages": len(signed["packages"]),
                    "yanked": bool(args.yank),
                },
                as_json=args.as_json,
            )
            return 0

        if args.subcommand == "keygen":
            priv_hex, pub_hex = generate_signing_keypair()
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(priv_hex + "\n", encoding="utf-8")
                args.out.chmod(0o600)
                _emit({"private_key_file": str(args.out), "public_key": pub_hex}, as_json=args.as_json)
            else:
                _emit({"private_key": priv_hex, "public_key": pub_hex}, as_json=args.as_json)
            return 0

    except AwpackError as exc:
        print(f"awpack error: {exc}", file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
