"""``adk enterprise`` -- turnkey self-hosted openAW + OccupySaaS stack helper.

Provides an interactive (and flag-driven ``--non-interactive``) setup, launch,
diagnostics, and atomic backup CLI for the sovereign private enterprise stack:

    adk enterprise init     Generate 0600 .env.enterprise + choose BYO or Docker Postgres
    adk enterprise up       Launch docker compose with matching profiles & wait for /healthz
    adk enterprise down     Stop the enterprise compose stack cleanly
    adk enterprise doctor   Check Docker, 0600 env hygiene, Postgres reachability & /healthz
    adk enterprise backup   Run atomic SQLite VACUUM INTO backup

Zero standalone shell wrappers required: ships natively with ``awdk`` via
``brew tap aitherium/tap && brew install awdk`` or ``pip install awdk``.
"""

from __future__ import annotations

import base64
import datetime as _dt
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

COMPOSE_FILENAME = "docker-compose.enterprise.yml"
CADDYFILE_FILENAME = "Caddyfile.enterprise"
ENV_FILENAME = ".env.enterprise"

PLACEHOLDER_PREFIX = "REPLACE_WITH_"
REQUIRED_SECRETS = (
    "ZEROAUTHY_DB_PASSWORD",
    "SIGNXLINE_DB_PASSWORD",
    "GIDORA_DB_PASSWORD",
    "SALESCOMPEL_OPERATOR_PASSWORD",
    "SALESCOMPEL_RECORDS_PASSWORD",
    "SALESCOMPEL_IDENTITY_PASSWORD",
    "ZEROAUTHY_MASTER_KEY",
    "SIGNXLINE_MASTER_KEY",
    "SESSION_SECRET",
    "GTM_WEBHOOK_SEAL_KEY",
    "SALESCOMPEL_ADMIN_PASSWORD",
)

BASE64_32_KEYS = ("ZEROAUTHY_MASTER_KEY", "SIGNXLINE_MASTER_KEY")
HEX_64_KEYS = ("SESSION_SECRET", "GTM_WEBHOOK_SEAL_KEY")


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return slug or "org"


def _url_safe_token(nbytes: int = 24) -> str:
    """Generate a URL/DSN-safe random secret ([A-Za-z0-9_-] only)."""
    return secrets.token_urlsafe(nbytes)


def _base64_32_key() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode("ascii")


def _hex_32_key() -> str:
    return secrets.token_hex(32)


def _find_openaw_source_dir(
    env: Optional[Dict[str, str]] = None,
    here: Optional[Path] = None,
    cwd: Optional[Path] = None,
) -> Optional[Path]:
    """Locate ``cloudflare/openaw-app`` in the local AitherOS checkout if present."""
    e = os.environ if env is None else env
    h = (here or Path(__file__)).resolve()
    rel = Path("cloudflare") / "openaw-app"
    cands: List[Path] = []
    if e.get("AITHEROS_ROOT"):
        cands.append(Path(e["AITHEROS_ROOT"]))
    cands += [h.parents[i] for i in range(2, min(6, len(h.parents)))]
    cands.append((cwd or Path.cwd()).resolve())
    try:
        from adk.shell._repo_roots import candidate_repo_roots

        cands += candidate_repo_roots(include_cwd=False)
    except Exception as exc:  # noqa: BLE001
        print(f"note: repo discovery skipped: {exc}", file=sys.stderr)
    for root in cands:
        cand = root / rel
        if (cand / COMPOSE_FILENAME).is_file():
            return cand
        if (root / COMPOSE_FILENAME).is_file():
            return root
    return None


def _resolve_target_dir(dir_arg: Optional[str], cwd: Optional[Path] = None) -> Path:
    base = (cwd or Path.cwd()).resolve()
    if dir_arg:
        p = Path(dir_arg).expanduser()
        return p if p.is_absolute() else (base / p).resolve()
    if (base / COMPOSE_FILENAME).is_file() or (base / ENV_FILENAME).is_file():
        return base
    return (base / "openaw-enterprise").resolve()


def parse_env_file(path: Path) -> Dict[str, str]:
    """Parse a dotenv-style ``.env.enterprise`` file into key -> value."""
    out: Dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        out[key] = val
    return out


def _write_env_0600(path: Path, content: str) -> None:
    """Write ``.env.enterprise`` with mode 0600 on POSIX without leaking to logs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(str(path), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
    except Exception:
        try:
            os.close(fd)
        except OSError as close_exc:
            print(f"warn: failed closing env fd: {close_exc}", file=sys.stderr)
        raise
    if os.name == "posix":
        os.chmod(path, 0o600)


def _prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        ans = input(f"  {label}{suffix}: ").strip()
    except EOFError:
        return default
    return ans or default


def _prompt_bool(label: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    ans = _prompt(f"{label} ({hint})", "").lower()
    if not ans:
        return default
    return ans in ("y", "yes", "1", "true")


def _default_tls_for_domain(domain: str) -> str:
    low = (domain or "").strip().lower()
    if low.endswith((".localhost", ".local", ".internal", ".lan")) or low == "localhost":
        return "internal"
    return f"ops@{low}"


def render_enterprise_env(cfg: Dict[str, Any]) -> str:
    """Render a complete, secret-populated ``.env.enterprise`` document."""
    org_name = str(cfg["org_name"]).replace('"', "'")
    domain = str(cfg["domain"]).strip().lower()
    tenant_slug = _slugify(cfg.get("tenant_slug") or org_name.split()[0])
    pg_mode = str(cfg["postgres_mode"]).strip().lower()
    pg_host = str(cfg["postgres_host"]).strip()
    pg_port = int(cfg["postgres_port"])
    pg_user = str(cfg["postgres_user"]).strip()
    pg_pass = str(cfg["postgres_password"])
    pg_ssl = str(cfg["postgres_sslmode"]).strip()
    pg_skip_init = "1" if cfg.get("postgres_skip_init") else "0"
    caddy_tls = str(cfg["caddy_tls"]).strip()
    admin_email = str(cfg["admin_email"]).strip()
    company_brain = "1" if cfg.get("company_brain") else "0"

    lines = [
        "# Generated by `adk enterprise init` (mode 0600 — NEVER commit this file)",
        f"# Org: {org_name} | Postgres mode: {pg_mode} ({pg_host}:{pg_port})",
        "",
        f"POSTGRES_MODE={pg_mode}",
        f"POSTGRES_HOST={pg_host}",
        f"POSTGRES_PORT={pg_port}",
        f"POSTGRES_USER={pg_user}",
        f"POSTGRES_PASSWORD={pg_pass}",
        f"POSTGRES_SSLMODE={pg_ssl}",
        f"POSTGRES_SKIP_INIT={pg_skip_init}",
        f"ENABLE_COMPANY_BRAIN={company_brain}",
        "",
        f"CADDY_TLS={caddy_tls}",
        "CADDY_HTTP_PORT=80",
        "CADDY_HTTPS_PORT=443",
        "TRUSTED_PROXY_CIDRS=172.16.0.0/12,10.0.0.0/8,192.168.0.0/16",
        "",
        f'OPENAW_ORG_NAME="{org_name}"',
        f"OPENAW_DOMAIN=hub.{domain}",
        f"OPENAW_PUBLIC_URL=https://hub.{domain}",
        "",
        f"ZEROAUTHY_BASE_DOMAIN=auth.{domain}",
        f"ZEROAUTHY_SYSTEM_HOST=system.auth.{domain}",
        f"ZEROAUTHY_TENANT_HOST={tenant_slug}.auth.{domain}",
        f"ZEROAUTHY_TENANT_ISSUER_URL=https://{tenant_slug}.auth.{domain}/",
        "",
        f"SALESCOMPEL_DOMAIN=crm.{domain}",
        f"SALESCOMPEL_PUBLIC_URL=https://crm.{domain}",
        "",
        f"SIGNXLINE_DOMAIN=signx.{domain}",
        f"SIGNXLINE_PUBLIC_URL=https://signx.{domain}",
        "",
        f"GIDORA_DOMAIN=gidora.{domain}",
        f"GIDORA_PUBLIC_URL=https://gidora.{domain}",
        "",
        f"ZEROAUTHY_DB_PASSWORD={cfg['zeroauthy_db_password']}",
        f"SIGNXLINE_DB_PASSWORD={cfg['signxline_db_password']}",
        f"GIDORA_DB_PASSWORD={cfg['gidora_db_password']}",
        f"SALESCOMPEL_OPERATOR_PASSWORD={cfg['salescompel_operator_password']}",
        f"SALESCOMPEL_RECORDS_PASSWORD={cfg['salescompel_records_password']}",
        f"SALESCOMPEL_IDENTITY_PASSWORD={cfg['salescompel_identity_password']}",
        "",
        f"ZEROAUTHY_MASTER_KEY={cfg['zeroauthy_master_key']}",
        f"SIGNXLINE_MASTER_KEY={cfg['signxline_master_key']}",
        f"SESSION_SECRET={cfg['session_secret']}",
        f"GTM_WEBHOOK_SEAL_KEY={cfg['gtm_webhook_seal_key']}",
        "",
        "SALESCOMPEL_TENANT=default",
        f"SALESCOMPEL_ADMIN_USERNAME={admin_email}",
        f"SALESCOMPEL_ADMIN_PASSWORD={cfg['salescompel_admin_password']}",
        "",
        "OPENAW_OIDC_CLIENT_ID=openaw",
        "OPENAW_OIDC_CLIENT_SECRET=",
        "SALESCOMPEL_OIDC_CLIENT_SECRET=",
        "GIDORA_OIDC_CLIENT_ID=",
        "GIDORA_OIDC_CLIENT_SECRET=",
        'GIDORA_OIDC_NAME="ZeroAuthy SSO"',
        "SIGNX_WEBHOOK_SECRET=",
        "GIDORA_WEBHOOK_SECRET=",
        "",
    ]
    return "\n".join(lines)


def _infer_postgres_mode(env_map: Dict[str, str]) -> str:
    explicit = (env_map.get("POSTGRES_MODE") or "").strip().lower()
    if explicit in ("embedded", "external"):
        return explicit
    host = (env_map.get("POSTGRES_HOST") or "postgres").strip().lower()
    return "embedded" if host in ("", "postgres") else "external"


def build_compose_argv(
    target_dir: Path,
    env_map: Dict[str, str],
    subargs: List[str],
    *,
    company_brain_override: bool = False,
) -> Tuple[List[str], List[str]]:
    """Build exact ``docker compose`` argv and list of active Compose profiles."""
    compose_path = target_dir / COMPOSE_FILENAME
    env_path = target_dir / ENV_FILENAME
    profiles: List[str] = []
    if _infer_postgres_mode(env_map) == "embedded":
        profiles.append("embedded-db")
    if company_brain_override or env_map.get("ENABLE_COMPANY_BRAIN") in ("1", "true", "yes"):
        profiles.append("company-brain")
    argv = [
        "docker",
        "compose",
        "-f",
        str(compose_path),
        "--env-file",
        str(env_path),
    ]
    for prof in profiles:
        argv += ["--profile", prof]
    argv += subargs
    return argv, profiles


def _copy_stack_templates(target_dir: Path) -> List[str]:
    """Copy compose + Caddyfile templates from local checkout when absent."""
    copied: List[str] = []
    src = _find_openaw_source_dir()
    if src is None or src.resolve() == target_dir.resolve():
        return copied
    for name in (COMPOSE_FILENAME, CADDYFILE_FILENAME):
        src_file = src / name
        dst_file = target_dir / name
        if src_file.is_file() and not dst_file.exists():
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            copied.append(name)
    return copied


def _cmd_init(args: Any) -> int:
    target_dir = _resolve_target_dir(getattr(args, "dir", None))
    env_path = target_dir / ENV_FILENAME
    if env_path.exists() and not getattr(args, "force", False):
        print(
            f"{env_path} already exists. Pass --force to regenerate secrets.",
            file=sys.stderr,
        )
        return 1

    interactive = not getattr(args, "non_interactive", False) and sys.stdin.isatty()
    org_name = getattr(args, "org", None) or "Acme Private Hub"
    domain = getattr(args, "domain", None) or "enterprise.localhost"

    pg_mode = getattr(args, "postgres_mode", None)
    if not pg_mode:
        pg_mode = "external" if getattr(args, "postgres_host", None) else "embedded"
    pg_host = getattr(args, "postgres_host", None) or (
        "postgres" if pg_mode == "embedded" else ""
    )
    pg_port = int(getattr(args, "postgres_port", None) or 5432)
    pg_user = getattr(args, "postgres_user", None) or "postgres"
    pg_pass = getattr(args, "postgres_password", None) or ""
    pg_ssl = getattr(args, "postgres_sslmode", None) or (
        "require" if pg_mode == "external" else "disable"
    )
    pg_skip_init = bool(getattr(args, "postgres_skip_init", False))
    company_brain = bool(getattr(args, "company_brain", False))
    caddy_tls = getattr(args, "caddy_tls", None) or ""
    admin_email = getattr(args, "admin_email", None) or ""

    if interactive:
        print("openAW Enterprise Interactive Setup")
        print("  Replaces Slack, Teams, Notion, Confluence, Salesforce, DocuSign, Jira & Okta.")
        org_name = _prompt("Organization name", org_name)
        domain = _prompt("Base domain (e.g. enterprise.localhost or acme.internal)", domain)
        use_ext = _prompt_bool(
            "Bring your own external PostgreSQL server? (No = local Docker Postgres 17)",
            default=(pg_mode == "external"),
        )
        pg_mode = "external" if use_ext else "embedded"
        if pg_mode == "external":
            pg_host = _prompt("External PostgreSQL host", pg_host or "db.internal")
            pg_port = int(_prompt("External PostgreSQL port", str(pg_port)))
            pg_user = _prompt("External PostgreSQL admin user", pg_user)
            pg_ssl = _prompt("PostgreSQL sslmode (require|verify-full|disable)", pg_ssl)
            pg_skip_init = _prompt_bool(
                "Skip automatic DB/role creation (databases already provisioned)?",
                default=pg_skip_init,
            )
            if not pg_pass and not pg_skip_init:
                import getpass

                pg_pass = getpass.getpass("  External PostgreSQL admin password: ").strip()
        else:
            pg_host = "postgres"
            pg_ssl = "disable"
        caddy_tls = _prompt("Caddy TLS ('internal' or ACME email)", _default_tls_for_domain(domain))
        admin_email = _prompt("Initial admin email", admin_email or f"admin@{domain}")
        company_brain = _prompt_bool(
            "Enable optional AitherOS Company Brain profile (Nexus + Auto-Ontology)?",
            default=company_brain,
        )

    if pg_mode == "external" and not pg_host:
        print(
            "External PostgreSQL mode requires --postgres-host (e.g. db.corp.internal).",
            file=sys.stderr,
        )
        return 2

    if not pg_pass:
        pg_pass = _url_safe_token(24)
    if not caddy_tls:
        caddy_tls = _default_tls_for_domain(domain)
    if not admin_email:
        admin_email = f"admin@{domain}"

    cfg = {
        "org_name": org_name,
        "domain": domain,
        "postgres_mode": pg_mode,
        "postgres_host": pg_host,
        "postgres_port": pg_port,
        "postgres_user": pg_user,
        "postgres_password": pg_pass,
        "postgres_sslmode": pg_ssl,
        "postgres_skip_init": pg_skip_init,
        "caddy_tls": caddy_tls,
        "admin_email": admin_email,
        "company_brain": company_brain,
        "zeroauthy_db_password": _url_safe_token(24),
        "signxline_db_password": _url_safe_token(24),
        "gidora_db_password": _url_safe_token(24),
        "salescompel_operator_password": _url_safe_token(24),
        "salescompel_records_password": _url_safe_token(24),
        "salescompel_identity_password": _url_safe_token(24),
        "zeroauthy_master_key": _base64_32_key(),
        "signxline_master_key": _base64_32_key(),
        "session_secret": _hex_32_key(),
        "gtm_webhook_seal_key": _hex_32_key(),
        "salescompel_admin_password": _url_safe_token(18),
    }

    _write_env_0600(env_path, render_enterprise_env(cfg))
    copied = _copy_stack_templates(target_dir)

    summary = {
        "ok": True,
        "dir": str(target_dir),
        "env_file": str(env_path),
        "env_mode": "0600",
        "org_name": org_name,
        "domain": domain,
        "postgres_mode": pg_mode,
        "postgres_host": pg_host,
        "postgres_port": pg_port,
        "postgres_sslmode": pg_ssl,
        "postgres_skip_init": pg_skip_init,
        "company_brain": company_brain,
        "templates_copied": copied,
        "compose_present": (target_dir / COMPOSE_FILENAME).is_file(),
        "next_command": f"adk enterprise up --dir {target_dir}",
    }
    if getattr(args, "json", False):
        print(json.dumps(summary, indent=2))
    else:
        print(f"Wrote {env_path} (mode 0600, all cryptographic secrets generated locally).")
        print(f"  Org          : {org_name}")
        print(f"  Hub URL      : https://hub.{domain}")
        print(f"  Postgres     : {pg_mode} ({pg_host}:{pg_port}, sslmode={pg_ssl})")
        if copied:
            print(f"  Templates    : copied {', '.join(copied)} into {target_dir}")
        elif not summary["compose_present"]:
            print(
                f"  Note         : copy {COMPOSE_FILENAME} + {CADDYFILE_FILENAME} "
                f"into {target_dir} before running up."
            )
        print(f"\nNext step:\n  adk enterprise up --dir {target_dir}")
    return 0


def _validate_env_secrets(env_map: Dict[str, str]) -> List[str]:
    """Return list of secret/placeholder issues without printing any secret value."""
    issues: List[str] = []
    if _infer_postgres_mode(env_map) == "embedded" or env_map.get("POSTGRES_SKIP_INIT") != "1":
        pw = env_map.get("POSTGRES_PASSWORD", "")
        if not pw or PLACEHOLDER_PREFIX in pw:
            issues.append("POSTGRES_PASSWORD is missing or still a placeholder")
    for key in REQUIRED_SECRETS:
        val = env_map.get(key, "")
        if not val or PLACEHOLDER_PREFIX in val:
            issues.append(f"{key} is missing or still a placeholder")
    for key in BASE64_32_KEYS:
        val = env_map.get(key, "")
        if val and PLACEHOLDER_PREFIX not in val:
            try:
                raw = base64.b64decode(val, validate=True)
                if len(raw) != 32:
                    issues.append(f"{key} must decode to exactly 32 bytes")
            except Exception:  # noqa: BLE001
                issues.append(f"{key} is not valid base64")
    for key in HEX_64_KEYS:
        val = env_map.get(key, "")
        if val and PLACEHOLDER_PREFIX not in val and len(val) < 32:
            issues.append(f"{key} is shorter than 32 characters")
    return issues


def _probe_healthz(url: str, timeout: float = 3.0) -> Tuple[bool, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "awdk-enterprise/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            body = resp.read(2048).decode("utf-8", errors="replace")
            return (resp.status == 200, f"HTTP {resp.status} {body[:160]}")
    except Exception as exc:  # noqa: BLE001
        return (False, str(exc))


def _cmd_up(args: Any) -> int:
    target_dir = _resolve_target_dir(getattr(args, "dir", None))
    env_path = target_dir / ENV_FILENAME
    compose_path = target_dir / COMPOSE_FILENAME
    if not env_path.is_file():
        print(
            f"Missing {env_path}. Run `adk enterprise init --dir {target_dir}` first.",
            file=sys.stderr,
        )
        return 1
    if not compose_path.is_file():
        print(f"Missing {compose_path}.", file=sys.stderr)
        return 1

    env_map = parse_env_file(env_path)
    issues = _validate_env_secrets(env_map)
    if issues:
        print("Refusing to start with invalid secrets in .env.enterprise:", file=sys.stderr)
        for item in issues:
            print(f"  - {item}", file=sys.stderr)
        return 1

    subargs = ["up", "-d"]
    if getattr(args, "build", False):
        subargs.append("--build")
    argv, profiles = build_compose_argv(
        target_dir,
        env_map,
        subargs,
        company_brain_override=bool(getattr(args, "company_brain", False)),
    )

    if getattr(args, "dry_run", False):
        payload = {
            "ok": True,
            "dry_run": True,
            "postgres_mode": _infer_postgres_mode(env_map),
            "profiles": profiles,
            "command": argv,
        }
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2))
        else:
            print(f"[dry-run] postgres_mode={payload['postgres_mode']} profiles={profiles}")
            print("  " + " ".join(argv))
        return 0

    if not shutil.which("docker"):
        print("docker CLI not found on PATH.", file=sys.stderr)
        return 1

    res = subprocess.run(argv, cwd=str(target_dir), check=False)
    if res.returncode != 0:
        return res.returncode

    if getattr(args, "no_wait", False):
        return 0

    deadline = time.monotonic() + float(getattr(args, "timeout", 45))
    health_url = "http://127.0.0.1:8787/healthz"
    last_detail = "not polled"
    while time.monotonic() < deadline:
        ok, last_detail = _probe_healthz(health_url, timeout=2.0)
        if ok:
            print(f"openAW Enterprise is healthy: {last_detail}")
            return 0
        time.sleep(2.0)
    print(
        f"Stack started, but {health_url} did not return 200 within timeout "
        f"(last: {last_detail}). Run `adk enterprise doctor --dir {target_dir}`.",
        file=sys.stderr,
    )
    return 0


def _cmd_down(args: Any) -> int:
    target_dir = _resolve_target_dir(getattr(args, "dir", None))
    env_map = parse_env_file(target_dir / ENV_FILENAME)
    argv, profiles = build_compose_argv(
        target_dir,
        env_map,
        ["down"],
        company_brain_override=bool(getattr(args, "company_brain", False)),
    )
    if getattr(args, "dry_run", False):
        print(f"[dry-run] profiles={profiles} -> {' '.join(argv)}")
        return 0
    if not shutil.which("docker"):
        print("docker CLI not found on PATH.", file=sys.stderr)
        return 1
    return subprocess.run(argv, cwd=str(target_dir), check=False).returncode


def _cmd_doctor(args: Any) -> int:
    target_dir = _resolve_target_dir(getattr(args, "dir", None))
    env_path = target_dir / ENV_FILENAME
    compose_path = target_dir / COMPOSE_FILENAME
    checks: List[Dict[str, Any]] = []

    docker_bin = shutil.which("docker")
    checks.append({
        "name": "docker_cli",
        "ok": bool(docker_bin),
        "detail": docker_bin or "docker not found on PATH",
        "required": False,
    })
    checks.append({
        "name": "compose_file",
        "ok": compose_path.is_file(),
        "detail": str(compose_path),
        "required": True,
    })

    env_exists = env_path.is_file()
    checks.append({
        "name": "env_file",
        "ok": env_exists,
        "detail": str(env_path),
        "required": True,
    })

    env_map: Dict[str, str] = {}
    if env_exists:
        if os.name == "posix":
            mode = stat.S_IMODE(env_path.stat().st_mode)
            checks.append({
                "name": "env_permissions",
                "ok": (mode & 0o077) == 0,
                "detail": f"0{mode:o} (must be 0600)",
                "required": True,
            })
        env_map = parse_env_file(env_path)
        issues = _validate_env_secrets(env_map)
        checks.append({
            "name": "secret_hygiene",
            "ok": len(issues) == 0,
            "detail": "all required secrets populated & formatted"
            if not issues
            else "; ".join(issues),
            "required": True,
        })

        pg_mode = _infer_postgres_mode(env_map)
        pg_host = env_map.get("POSTGRES_HOST", "postgres")
        pg_port = int(env_map.get("POSTGRES_PORT", "5432") or 5432)
        if pg_mode == "external":
            try:
                with socket.create_connection((pg_host, pg_port), timeout=3.0):
                    pg_ok, pg_detail = True, f"TCP reachable at {pg_host}:{pg_port}"
            except OSError as exc:
                pg_ok, pg_detail = False, f"Cannot reach {pg_host}:{pg_port}: {exc}"
            checks.append({
                "name": "external_postgres_tcp",
                "ok": pg_ok,
                "detail": pg_detail,
                "required": True,
            })
        else:
            checks.append({
                "name": "postgres_mode",
                "ok": True,
                "detail": "embedded Docker PostgreSQL 17 (--profile embedded-db)",
                "required": False,
            })

    hz_ok, hz_detail = _probe_healthz("http://127.0.0.1:8787/healthz", timeout=1.5)
    checks.append({
        "name": "live_healthz",
        "ok": hz_ok,
        "detail": hz_detail,
        "required": False,
    })

    all_required_ok = all(c["ok"] for c in checks if c["required"])
    if getattr(args, "json", False):
        print(json.dumps({"ok": all_required_ok, "checks": checks}, indent=2))
    else:
        for c in checks:
            tag = "PASS" if c["ok"] else ("FAIL" if c["required"] else "INFO")
            print(f"[{tag}] {c['name']}: {c['detail']}")
    return 0 if all_required_ok else 1


def _cmd_backup(args: Any) -> int:
    target_dir = _resolve_target_dir(getattr(args, "dir", None))
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    out_arg = getattr(args, "out", None) or f"openaw-backup-{stamp}.sqlite"
    out_path = Path(out_arg).expanduser().resolve()

    local_entry = target_dir / "src" / "selfhost-server.mjs"
    if getattr(args, "local", False) and local_entry.is_file():
        argv = ["node", str(local_entry), "--backup", str(out_path)]
    else:
        env_map = parse_env_file(target_dir / ENV_FILENAME)
        container_target = f"/data/backup-{stamp}.sqlite"
        argv, _ = build_compose_argv(
            target_dir,
            env_map,
            [
                "exec",
                "-T",
                "openaw-enterprise",
                "node",
                "src/selfhost-server.mjs",
                "--backup",
                container_target,
            ],
        )

    if getattr(args, "dry_run", False):
        payload = {"ok": True, "dry_run": True, "out": str(out_path), "command": argv}
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2))
        else:
            print("[dry-run] " + " ".join(argv))
        return 0

    res = subprocess.run(argv, cwd=str(target_dir), check=False)
    return res.returncode


def cmd_enterprise(args: Any) -> int:
    verb = getattr(args, "enterprise_command", None)
    if verb == "init":
        return _cmd_init(args)
    if verb == "up":
        return _cmd_up(args)
    if verb == "down":
        return _cmd_down(args)
    if verb == "doctor":
        return _cmd_doctor(args)
    if verb == "backup":
        return _cmd_backup(args)
    print("Usage: adk enterprise [init|up|down|doctor|backup] --help", file=sys.stderr)
    return 1


def register_parser(sub: Any) -> None:
    """Register ``adk enterprise`` subcommands on the top-level parser."""
    p = sub.add_parser(
        "enterprise",
        help="Turnkey self-hosted openAW + OccupySaaS installer (init, up, down, doctor, backup)",
    )
    esub = p.add_subparsers(dest="enterprise_command")

    p_init = esub.add_parser(
        "init",
        help="Interactive setup: generate 0600 .env.enterprise (BYO or Docker Postgres)",
    )
    p_init.add_argument("--dir", help="Target directory for .env.enterprise and compose files")
    p_init.add_argument("--org", help="Organization display name")
    p_init.add_argument("--domain", help="Base domain (e.g. enterprise.localhost or acme.internal)")
    p_init.add_argument(
        "--postgres-mode",
        choices=["embedded", "external"],
        help="Use embedded Docker Postgres 17 or external BYO PostgreSQL",
    )
    p_init.add_argument("--postgres-host", help="External PostgreSQL hostname or IP")
    p_init.add_argument("--postgres-port", type=int, default=5432, help="PostgreSQL port")
    p_init.add_argument("--postgres-user", default="postgres", help="PostgreSQL admin user")
    p_init.add_argument("--postgres-password", help="External PostgreSQL password")
    p_init.add_argument(
        "--postgres-sslmode",
        help="PostgreSQL sslmode (default: require for external, disable for embedded)",
    )
    p_init.add_argument(
        "--postgres-skip-init",
        action="store_true",
        help="Skip automatic role/database provisioning on pre-provisioned external Postgres",
    )
    p_init.add_argument("--caddy-tls", help="Caddy TLS ('internal' or ACME contact email)")
    p_init.add_argument("--admin-email", help="Initial SalesCompel/Hub admin email")
    p_init.add_argument(
        "--company-brain",
        action="store_true",
        help="Enable optional AitherOS Company Brain profile",
    )
    p_init.add_argument(
        "-y",
        "--non-interactive",
        action="store_true",
        help="Run without interactive prompts",
    )
    p_init.add_argument("--force", action="store_true", help="Overwrite existing .env.enterprise")
    p_init.add_argument("--json", action="store_true", help="Emit JSON summary (zero secrets)")

    p_up = esub.add_parser("up", help="Start enterprise stack with matching Postgres/AI profiles")
    p_up.add_argument("--dir", help="Enterprise stack directory")
    p_up.add_argument("--company-brain", action="store_true", help="Also enable company-brain")
    p_up.add_argument("--build", action="store_true", help="Rebuild openaw-enterprise image")
    p_up.add_argument(
        "--dry-run", action="store_true", help="Print compose command without running"
    )
    p_up.add_argument("--no-wait", action="store_true", help="Return immediately after compose up")
    p_up.add_argument("--timeout", type=int, default=45, help="Healthz wait timeout in seconds")
    p_up.add_argument("--json", action="store_true")

    p_down = esub.add_parser("down", help="Stop enterprise compose stack")
    p_down.add_argument("--dir", help="Enterprise stack directory")
    p_down.add_argument("--company-brain", action="store_true")
    p_down.add_argument("--dry-run", action="store_true")

    p_doc = esub.add_parser(
        "doctor",
        help="Verify Docker, 0600 env, secret hygiene, Postgres reachability & /healthz",
    )
    p_doc.add_argument("--dir", help="Enterprise stack directory")
    p_doc.add_argument("--json", action="store_true")

    p_bak = esub.add_parser("backup", help="Run atomic SQLite VACUUM INTO backup")
    p_bak.add_argument("--dir", help="Enterprise stack directory")
    p_bak.add_argument("--out", help="Destination backup .sqlite path")
    p_bak.add_argument("--local", action="store_true", help="Run local node selfhost-server.mjs")
    p_bak.add_argument("--dry-run", action="store_true")
    p_bak.add_argument("--json", action="store_true")
