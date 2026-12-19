"""One-command node provisioning and customer delivery verification for awnix/AitherOS.

CLI surface (wired under ``adk node``):
  adk node provision --role fleet --hostname <name> [--dry-run] [--json]
  adk node provision --role customer --user <customer> --hostname <name> [--support-user wzns] [--dry-run] [--json]
  adk node verify --delivery --user <customer> [--support-user wzns] [--hostname <name>] [--json]

Design:
  * ``--role fleet``: own infrastructure/workstations — sets hostname, ensures ``adk login``,
    joins AitherMesh (Headscale/Tailscale via ``adk mesh join``), and enables ``awnix-rc``.
  * ``--role customer``: client deliveries (e.g. ``garg0``) — sets hostname, points
    ``greetd`` auto-login at ``--user``, enables systemd linger for ``--support-user``,
    syncs icons/avatars & valid GTK icon theme (``Papirus``) + ``awnix-waybar-bottom.service``,
    keeps the machine OFF the private Headscale tailnet, and enables ``awnix-rc`` (``a30.link``)
    for identity-scoped remote support.
  * ``adk node verify --delivery``: fails loudly (exit 1) on any ship-blocker (DELIV001-DELIV007).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

DEFAULT_HEADSCALE_URL = os.getenv("AITHER_HEADSCALE_URL", "https://hs.aitherium.com")
DEFAULT_HOSTNAMES = {"localhost", "localhost.localdomain", "awnix-laptop", "awnix", "fedora"}
HOSTNAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _default_tenants_dirs() -> List[Path]:
    dirs: List[Path] = []
    env_dir = os.getenv("AWNIX_TENANTS_DIR")
    if env_dir:
        dirs.append(Path(env_dir))
    dirs.append(Path("/usr/share/awnix/tenants"))
    repo_root = Path(__file__).resolve().parents[2]
    dirs.append(repo_root / ".DEPLOYMENT" / "standalone" / "bootc" / "tenants")
    return dirs


def load_tenant_manifest(slug: str, tenants_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load a flat declarative tenant kit manifest (tenants/<slug>.yaml) with zero external deps."""
    if not SLUG_RE.match(slug):
        raise ValueError(f"invalid tenant slug {slug!r}")
    search = [tenants_dir] if tenants_dir else _default_tenants_dirs()
    path: Optional[Path] = None
    for d in search:
        cand = d / f"{slug}.yaml"
        if cand.is_file():
            path = cand
            break
    if path is None:
        raise FileNotFoundError(f"tenant manifest '{slug}.yaml' not found in {[str(d) for d in search]}")
    out: Dict[str, Any] = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        k, _, v = line.partition(":")
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if v.lower() == "true":
            out[k] = True
        elif v.lower() == "false":
            out[k] = False
        else:
            out[k] = v
    return out

WAYBAR_BOTTOM_UNIT = """[Unit]
Description=AitherOS Bottom Window Taskbar (All Monitors)
After=graphical-session.target
PartOf=graphical-session.target

[Service]
Type=simple
ExecStart=/usr/bin/waybar -c /usr/share/awnix/desktop/waybar-taskbar.jsonc -s %h/.config/awnix/theme/waybar-taskbar.css
Restart=always
RestartSec=2

[Install]
WantedBy=graphical-session.target
"""


@dataclass
class CheckResult:
    id: str
    title: str
    ok: bool
    detail: str
    remediation: str = ""


@dataclass
class ProvisionStep:
    id: str
    description: str
    command: List[str]
    status: str = "planned"  # planned | ok | skipped | failed
    detail: str = ""


def _default_run(argv: Sequence[str], timeout: int = 60) -> Tuple[int, str]:
    try:
        p = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, f"{type(exc).__name__}: {exc}"


def _auth_signed_in(auth_path: Path) -> Tuple[bool, str]:
    node_auth_path = auth_path.parent / "node_auth.json"
    if auth_path.is_file():
        try:
            data = json.loads(auth_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return False, f"unreadable {auth_path}: {exc}"
        if not isinstance(data, dict):
            return False, f"invalid JSON object in {auth_path}"
        if data.get("access_token") or data.get("token"):
            return True, "signed in (top-level token)"
        active = data.get("active_profile")
        profiles = data.get("profiles")
        if isinstance(profiles, dict) and profiles:
            prof = profiles.get(active) if active and active in profiles else next(iter(profiles.values()))
            if isinstance(prof, dict) and (prof.get("access_token") or prof.get("refresh_token") or prof.get("token")):
                return True, f"signed in (profile={active or 'default'})"
    if node_auth_path.is_file():
        try:
            ndata = json.loads(node_auth_path.read_text(encoding="utf-8"))
            if isinstance(ndata, dict) and ndata.get("enrolled_via") == "pairing-code" and ndata.get("bearer_token"):
                return True, f"paired node ({ndata.get('node_id') or 'pairing-code'})"
        except (OSError, ValueError):
            pass
    if not auth_path.is_file():
        return False, f"missing {auth_path}"
    return False, f"no active token in {auth_path}"


def _parse_greetd_initial_user(greetd_cfg: Path) -> Optional[str]:
    if not greetd_cfg.is_file():
        return None
    in_initial = False
    for raw in greetd_cfg.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            in_initial = line.lower() == "[initial_session]"
            continue
        if in_initial and line.startswith("user"):
            m = re.match(r'^user\s*=\s*"([^"]+)"', line)
            if m:
                return m.group(1)
    return None


def _parse_gtk_icon_theme(settings_ini: Path) -> Optional[str]:
    if not settings_ini.is_file():
        return None
    for raw in settings_ini.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("gtk-icon-theme-name="):
            return line.split("=", 1)[1].strip()
    return None


def resolve_installed_icon_theme(
    preferred: str = "Papirus",
    icon_roots: Sequence[Path] = (Path("/usr/share/icons"),),
) -> Optional[str]:
    candidates = [preferred, "Papirus-Dark", "Papirus", "Adwaita"]
    for name in candidates:
        if not name:
            continue
        for root in icon_roots:
            if (root / name).is_dir():
                return name
    return None


def verify_delivery(
    *,
    customer_user: str,
    support_user: str = "wzns",
    expected_hostname: str = "",
    home_root: Path = Path("/home"),
    etc_root: Path = Path("/etc"),
    usr_share_root: Path = Path("/usr/share"),
    hostname_fn: Optional[Callable[[], str]] = None,
    run_fn: Callable[[Sequence[str], int], Tuple[int, str]] = _default_run,
) -> Tuple[int, List[CheckResult]]:
    """Run pre-delivery checks (DELIV001-DELIV007). Exit 0 clean, 1 blocker."""
    checks: List[CheckResult] = []
    cust_home = home_root / customer_user
    supp_home = home_root / support_user if support_user else None

    # DELIV001: hostname
    host = (hostname_fn() if hostname_fn else socket.gethostname()).strip()
    if expected_hostname:
        ok_host = host == expected_hostname
        detail_host = f"hostname={host!r} (expected {expected_hostname!r})"
    else:
        ok_host = bool(host) and host.lower() not in DEFAULT_HOSTNAMES
        detail_host = f"hostname={host!r}"
    checks.append(CheckResult(
        id="DELIV001",
        title="Hostname configured",
        ok=ok_host,
        detail=detail_host,
        remediation=f"sudo hostnamectl set-hostname {expected_hostname or '<node-name>'}",
    ))

    # DELIV002: greetd auto-login points at customer_user
    greetd_cfg = etc_root / "greetd" / "config.toml"
    initial_user = _parse_greetd_initial_user(greetd_cfg)
    ok_greetd = initial_user == customer_user
    checks.append(CheckResult(
        id="DELIV002",
        title="greetd initial_session targets customer user",
        ok=ok_greetd,
        detail=f"initial_session.user={initial_user!r} (expected {customer_user!r})",
        remediation=f"Set [initial_session] user = \"{customer_user}\" in {greetd_cfg}",
    ))

    # DELIV003: support user linger enabled (if support_user configured)
    if support_user:
        rc, out = run_fn(["loginctl", "show-user", support_user, "-p", "Linger"], 15)
        ok_linger = rc == 0 and "Linger=yes" in out
        checks.append(CheckResult(
            id="DELIV003",
            title=f"Support account ({support_user}) linger enabled",
            ok=ok_linger,
            detail=out or f"rc={rc}",
            remediation=f"sudo loginctl enable-linger {support_user}",
        ))

    # DELIV004: customer GTK icon theme resolves to an installed icon directory
    gtk3 = cust_home / ".config" / "gtk-3.0" / "settings.ini"
    theme_name = _parse_gtk_icon_theme(gtk3)
    icon_roots = (usr_share_root / "icons", cust_home / ".local" / "share" / "icons")
    ok_icon_theme = bool(theme_name) and any((r / theme_name).is_dir() for r in icon_roots)
    checks.append(CheckResult(
        id="DELIV004",
        title="Customer GTK icon theme exists on disk",
        ok=ok_icon_theme,
        detail=f"gtk-icon-theme-name={theme_name!r}",
        remediation="Set gtk-icon-theme-name=Papirus in gtk-3.0/settings.ini and gtk-4.0/settings.ini",
    ))

    # DELIV005: custom awnix SVG icons present (system or customer home)
    sys_icons = usr_share_root / "awnix" / "icons"
    user_icons = cust_home / ".local" / "share" / "awnix" / "icons"
    svg_count = 0
    if sys_icons.is_dir():
        svg_count = max(svg_count, len(list(sys_icons.glob("*.svg"))))
    if user_icons.is_dir():
        svg_count = max(svg_count, len(list(user_icons.glob("*.svg"))))
    checks.append(CheckResult(
        id="DELIV005",
        title="Awnix desktop SVG icons installed for customer",
        ok=svg_count >= 5,
        detail=f"found {svg_count} SVG icon(s) in {sys_icons} / {user_icons}",
        remediation="Run adk node provision --role customer to sync ~/.local/share/awnix/icons",
    ))

    # DELIV006: no failed or crash-looping user systemd units
    rc_u, out_u = run_fn(
        ["systemctl", "--user", "list-units", "--state=failed,activating", "--no-pager", "--no-legend"],
        15,
    )
    bad_units = [
        line.split()[0]
        for line in (out_u or "").splitlines()
        if line.strip() and not line.strip().startswith("0 ")
    ]
    checks.append(CheckResult(
        id="DELIV006",
        title="No failed or crash-looping user services",
        ok=(rc_u == 0 and not bad_units),
        detail="clean" if (rc_u == 0 and not bad_units) else f"rc={rc_u} units={bad_units}",
        remediation="Inspect with: systemctl --user list-units --state=failed,activating",
    ))

    # DELIV007: remote support (awnix-rc) signed in and active
    rc_auth_home = supp_home if supp_home and supp_home.is_dir() else cust_home
    signed_ok, signed_detail = _auth_signed_in(rc_auth_home / ".aither" / "auth.json")
    rc_svc, out_svc = run_fn(["systemctl", "--user", "is-active", "awnix-rc.service"], 15)
    svc_active = rc_svc == 0 and out_svc.strip() == "active"
    checks.append(CheckResult(
        id="DELIV007",
        title="Remote support (awnix-rc) signed in and active",
        ok=(signed_ok and svc_active),
        detail=f"auth=({signed_detail}), service={out_svc.strip() or f'rc={rc_svc}'}",
        remediation="Run: adk login && systemctl --user restart awnix-rc.service",
    ))

    # DELIV008: awdesk Connect this computer first-run nag suppressed
    connect_marker = cust_home / ".config" / "Desk" / "device" / "connect-shown"
    checks.append(CheckResult(
        id="DELIV008",
        title="awdesk 'Connect this computer' wizard suppressed for customer",
        ok=connect_marker.is_file(),
        detail=f"marker={connect_marker} ({'present' if connect_marker.is_file() else 'missing'})",
        remediation=f"mkdir -p {connect_marker.parent} && date +%s000 > {connect_marker}",
    ))

    code = 0 if all(c.ok for c in checks) else 1
    return code, checks


def build_provision_plan(
    *,
    role: str,
    hostname: str = "",
    customer_user: str = "",
    support_user: str = "wzns",
    headscale_url: str = DEFAULT_HEADSCALE_URL,
    brand: str = "",
    tenant_id: str = "",
    theme: str = "",
    skip_connect_wizard: bool = True,
) -> List[ProvisionStep]:
    """Construct the ordered provisioning plan for ``fleet`` or ``customer``."""
    if role not in ("fleet", "customer"):
        raise ValueError(f"role must be 'fleet' or 'customer', got {role!r}")
    if hostname and not HOSTNAME_RE.match(hostname):
        raise ValueError(f"invalid hostname {hostname!r} (lowercase alphanumeric and hyphens only)")
    if role == "customer" and not customer_user:
        raise ValueError("--user is required for --role customer")
    if customer_user and not USER_RE.match(customer_user):
        raise ValueError(f"invalid customer_user {customer_user!r}")
    if support_user and not USER_RE.match(support_user):
        raise ValueError(f"invalid support_user {support_user!r}")

    steps: List[ProvisionStep] = []
    if hostname:
        steps.append(ProvisionStep(
            id="hostname",
            description=f"Set system hostname to {hostname}",
            command=["sudo", "hostnamectl", "set-hostname", hostname],
        ))

    if role == "fleet":
        steps.append(ProvisionStep(
            id="mesh-join",
            description=f"Join AitherMesh Headscale ({headscale_url}) for 100.64.0.x + MagicDNS",
            command=["adk", "mesh", "join", "--headscale-url", headscale_url],
        ))
        steps.append(ProvisionStep(
            id="awnix-rc",
            description="Enable and start awnix-rc.service (a30.link remote control)",
            command=["systemctl", "--user", "enable", "--now", "awnix-rc.service"],
        ))
    else:
        steps.append(ProvisionStep(
            id="greetd-user",
            description=f"Point /etc/greetd/config.toml [initial_session] user to {customer_user}",
            command=["internal:set-greetd-user", customer_user],
        ))
        if support_user:
            steps.append(ProvisionStep(
                id="support-linger",
                description=f"Enable systemd linger for support account {support_user}",
                command=["sudo", "loginctl", "enable-linger", support_user],
            ))
        steps.append(ProvisionStep(
            id="sync-desktop",
            description=f"Sync icons, Papirus GTK theme, branding, and awnix-waybar-bottom.service to {customer_user}",
            command=[
                "internal:sync-customer-desktop",
                customer_user,
                support_user,
                brand or "AitherOS",
                tenant_id or "platform",
                theme or "aither-dark",
                "1" if skip_connect_wizard else "0",
            ],
        ))
        steps.append(ProvisionStep(
            id="awnix-rc",
            description="Enable and start awnix-rc.service (identity-scoped remote support, no private VPN)",
            command=["systemctl", "--user", "enable", "--now", "awnix-rc.service"],
        ))
    return steps


def _apply_greetd_user(customer_user: str, etc_root: Path = Path("/etc")) -> Tuple[int, str]:
    cfg = etc_root / "greetd" / "config.toml"
    if not cfg.is_file():
        return 1, f"{cfg} not found"
    text = cfg.read_text(encoding="utf-8", errors="replace")
    out_lines: List[str] = []
    in_initial = False
    replaced = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("["):
            in_initial = s.lower() == "[initial_session]"
        if in_initial and re.match(r'^user\s*=\s*"[^"]+"', s):
            out_lines.append(f'user = "{customer_user}"')
            replaced = True
        else:
            out_lines.append(line)
    if not replaced:
        return 1, f"no [initial_session] user entry found in {cfg}"
    cfg.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    return 0, f"set [initial_session] user = {customer_user!r}"


def _sync_customer_desktop(
    customer_user: str,
    support_user: str,
    brand: str = "AitherOS",
    tenant_id: str = "platform",
    theme_name: str = "aither-dark",
    skip_connect_wizard: bool = True,
    home_root: Path = Path("/home"),
    usr_share_root: Path = Path("/usr/share"),
) -> Tuple[int, str]:
    cust_home = home_root / customer_user
    if not cust_home.is_dir():
        return 1, f"customer home not found: {cust_home}"
    notes: List[str] = []

    # 1. Resolve an actually installed icon theme and write GTK3/GTK4 settings.ini
    theme = resolve_installed_icon_theme("Papirus", (usr_share_root / "icons",)) or "Adwaita"
    for gtk_dir in ("gtk-3.0", "gtk-4.0"):
        ini = cust_home / ".config" / gtk_dir / "settings.ini"
        ini.parent.mkdir(parents=True, exist_ok=True)
        if ini.is_file():
            txt = ini.read_text(encoding="utf-8", errors="replace")
            if "gtk-icon-theme-name=" in txt:
                txt = re.sub(r"gtk-icon-theme-name=.*", f"gtk-icon-theme-name={theme}", txt)
            else:
                txt = txt.rstrip() + f"\ngtk-icon-theme-name={theme}\n"
            ini.write_text(txt, encoding="utf-8")
        else:
            ini.write_text(
                f"[Settings]\ngtk-theme-name=Adwaita-dark\ngtk-icon-theme-name={theme}\n"
                "gtk-font-name=Noto Sans 11\ngtk-application-prefer-dark-theme=true\n",
                encoding="utf-8",
            )
    notes.append(f"gtk-icon-theme={theme}")

    # 2. Stamp declarative tenant desktop.json (brand + tenant_id + theme)
    desk_json = cust_home / ".config" / "awnix" / "desktop.json"
    desk_json.parent.mkdir(parents=True, exist_ok=True)
    desk_json.write_text(
        json.dumps({"brand": brand, "tenant": tenant_id, "theme": theme_name, "bottom_dock": False}, indent=2) + "\n",
        encoding="utf-8",
    )
    notes.append(f"brand={brand}/{theme_name}")

    # 3. Suppress awdesk 'Connect this computer' nag box on first customer boot
    if skip_connect_wizard:
        marker = cust_home / ".config" / "Desk" / "device" / "connect-shown"
        marker.parent.mkdir(parents=True, exist_ok=True)
        if not marker.is_file():
            marker.write_text("1796510000000\n", encoding="utf-8")
        notes.append("connect-shown=set")

    # 4. Ensure reboot-safe awnix-waybar-bottom.service exists & is enabled
    udir = cust_home / ".config" / "systemd" / "user"
    wants = udir / "graphical-session.target.wants"
    wants.mkdir(parents=True, exist_ok=True)
    unit_file = udir / "awnix-waybar-bottom.service"
    unit_file.write_text(WAYBAR_BOTTOM_UNIT, encoding="utf-8")
    link = wants / "awnix-waybar-bottom.service"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to("../awnix-waybar-bottom.service")
    notes.append("waybar-bottom.service enabled")

    # 5. Copy custom SVG icons/avatars from support_user if customer is missing them
    if support_user:
        src_share = home_root / support_user / ".local" / "share" / "awnix"
        dst_share = cust_home / ".local" / "share" / "awnix"
        for sub in ("icons", "avatars"):
            if (src_share / sub).is_dir() and not (dst_share / sub).is_dir():
                dst_share.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src_share / sub, dst_share / sub)
                notes.append(f"copied {sub}")

    return 0, ", ".join(notes)


def execute_provision_plan(
    steps: Sequence[ProvisionStep],
    *,
    dry_run: bool = False,
    run_fn: Callable[[Sequence[str], int], Tuple[int, str]] = _default_run,
    home_root: Path = Path("/home"),
    etc_root: Path = Path("/etc"),
    usr_share_root: Path = Path("/usr/share"),
) -> Tuple[int, List[ProvisionStep]]:
    results: List[ProvisionStep] = []
    any_failed = False
    for step in steps:
        s = ProvisionStep(step.id, step.description, list(step.command))
        if dry_run:
            s.status = "skipped"
            s.detail = "dry-run"
            results.append(s)
            continue
        if s.command and s.command[0] == "internal:set-greetd-user":
            rc, out = _apply_greetd_user(s.command[1], etc_root=etc_root)
        elif s.command and s.command[0] == "internal:sync-customer-desktop":
            rc, out = _sync_customer_desktop(
                s.command[1],
                s.command[2],
                brand=s.command[3] if len(s.command) > 3 else "AitherOS",
                tenant_id=s.command[4] if len(s.command) > 4 else "platform",
                theme_name=s.command[5] if len(s.command) > 5 else "aither-dark",
                skip_connect_wizard=(s.command[6] != "0") if len(s.command) > 6 else True,
                home_root=home_root,
                usr_share_root=usr_share_root,
            )
        else:
            rc, out = run_fn(s.command, 120)
        s.status = "ok" if rc == 0 else "failed"
        s.detail = out[:300]
        if rc != 0:
            any_failed = True
        results.append(s)
    return (1 if any_failed else 0), results


def add_arguments(node_p: argparse.ArgumentParser) -> None:
    node_sub = node_p.add_subparsers(dest="node_command")

    prov = node_sub.add_parser(
        "provision",
        help="Provision an awnix/AitherOS node (--tenant <slug> or --role fleet|customer)",
    )
    prov.add_argument(
        "--tenant",
        default="",
        help="Declarative tenant kit slug (e.g. customer, aitherium)",
    )
    prov.add_argument("--role", choices=("fleet", "customer"), default="",
                      help="fleet (personal Headscale mesh) or customer (isolated + awnix-rc)")
    prov.add_argument("--hostname", default="", help="Target system hostname (e.g. node0)")
    prov.add_argument("--user", dest="customer_user", default="",
                      help="Customer login username (required with --role customer)")
    prov.add_argument("--support-user", default="wzns",
                      help="Background support username (default: wzns; '' to disable)")
    prov.add_argument("--headscale-url", default=DEFAULT_HEADSCALE_URL,
                      help="Headscale URL for --role fleet")
    prov.add_argument("--dry-run", action="store_true", help="Print plan without modifying the host")
    prov.add_argument("--json", action="store_true", help="Emit structured JSON output")

    ver = node_sub.add_parser(
        "verify",
        help="Run pre-delivery readiness checks (DELIV001-DELIV008)",
    )
    ver.add_argument("--delivery", action="store_true", default=True,
                     help="Verify customer delivery readiness (default)")
    ver.add_argument("--tenant", default="", help="Declarative tenant kit slug (e.g. customer)")
    ver.add_argument("--user", dest="customer_user", default="",
                     help="Customer login username to verify (e.g. operator)")
    ver.add_argument("--support-user", default="wzns",
                     help="Support account username (default: wzns; '' to skip linger check)")
    ver.add_argument("--hostname", default="", help="Expected hostname (optional)")
    ver.add_argument("--json", action="store_true", help="Emit structured JSON output")


def run_cli(args: argparse.Namespace) -> int:
    sub = getattr(args, "node_command", None)
    if sub == "provision":
        manifest: Dict[str, Any] = {}
        if getattr(args, "tenant", ""):
            try:
                manifest = load_tenant_manifest(args.tenant)
            except (ValueError, FileNotFoundError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
        role = args.role or str(manifest.get("role") or "")
        customer_user = args.customer_user or str(manifest.get("customer_user") or "")
        support_user = args.support_user if args.support_user != "wzns" else str(manifest.get("support_user", "wzns"))
        headscale_url = args.headscale_url or str(manifest.get("headscale_url") or DEFAULT_HEADSCALE_URL)
        try:
            plan = build_provision_plan(
                role=role,
                hostname=args.hostname,
                customer_user=customer_user,
                support_user=support_user,
                headscale_url=headscale_url,
                brand=str(manifest.get("brand") or ""),
                tenant_id=str(manifest.get("tenant_id") or ""),
                theme=str(manifest.get("theme") or ""),
                skip_connect_wizard=bool(manifest.get("skip_connect_wizard", True)),
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        rc, results = execute_provision_plan(plan, dry_run=args.dry_run)
        if args.json:
            print(json.dumps({"ok": rc == 0, "role": role, "tenant": args.tenant or None, "steps": [asdict(r) for r in results]}, indent=2))
        else:
            for r in results:
                print(f"[{r.status.upper():7s}] {r.id}: {r.description}" + (f" ({r.detail})" if r.detail else ""))
        return rc

    if sub == "verify":
        manifest = {}
        if getattr(args, "tenant", ""):
            try:
                manifest = load_tenant_manifest(args.tenant)
            except (ValueError, FileNotFoundError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
        customer_user = args.customer_user or str(manifest.get("customer_user") or "")
        if not customer_user:
            print("error: --user or --tenant is required", file=sys.stderr)
            return 2
        support_user = args.support_user if args.support_user != "wzns" else str(manifest.get("support_user", "wzns"))
        rc, checks = verify_delivery(
            customer_user=customer_user,
            support_user=support_user,
            expected_hostname=args.hostname,
        )
        if args.json:
            print(json.dumps({"ok": rc == 0, "checks": [asdict(c) for c in checks]}, indent=2))
        else:
            for c in checks:
                mark = "PASS" if c.ok else "FAIL"
                print(f"{c.id} {mark:4s} {c.title}: {c.detail}")
                if not c.ok and c.remediation:
                    print(f"         fix: {c.remediation}")
            print(f"delivery-verify: {'READY' if rc == 0 else 'NOT READY'}")
        return rc

    print("usage: adk node {provision|verify} --help", file=sys.stderr)
    return 2
