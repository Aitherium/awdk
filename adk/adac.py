"""ADAC-style Platform Administration & Script Generator for awdk + Genesis.

Inspired by Windows Server Active Directory Administrative Center (ADAC): every
administrative query or mutation across AitherDirectory (LDAP/DIT), Sovereign
Appliances (awnix bootc twins), Workspace Invites, and Genesis Workflows maps
1:1 to a copyable CLI command, PowerShell 7 ``Invoke-RestMethod`` script,
``curl`` request, and deterministic ``awflow`` pipeline — with bearer tokens
referenced via environment variables so secrets never leak into terminal logs
or shared scripts.
"""

from __future__ import annotations

import json
import os
import shlex
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_PORTAL_URL = "https://portal.aitherium.com"
DEFAULT_GENESIS_URL = "http://localhost:8001"


ADAC_RECIPES: list[dict[str, Any]] = [
    {
        "id": "directory-stats",
        "category": "directory",
        "title": "Inspect Enterprise Directory (DIT) Health & Object Counts",
        "rbac": "admin | super_admin",
        "explain": (
            "Queries AitherDirectory (:8214 / /api/directory/stats) for live LDAP/DIT object "
            "counts across users, groups, roles, tenants, services, and enrolled devices."
        ),
        "method": "GET",
        "endpoint": "/api/directory/stats",
        "adk_cli": "adk admin directory stats",
        "body": None,
        "awflow_stage": "directory-health-gate",
    },
    {
        "id": "directory-search-users",
        "category": "directory",
        "title": "Search Directory Users & OIDC Identities",
        "rbac": "admin | super_admin",
        "explain": (
            "Searches ou=users,dc=aither,dc=os for matching uid, cn, mail, or tenant attributes "
            "and returns normalized LDAP/DIT entries without password hashes or secret keys."
        ),
        "method": "POST",
        "endpoint": "/api/directory/search",
        "adk_cli": 'adk admin directory search --query "david" --type users',
        "body": {"query": "david", "object_class": "users", "limit": 25},
        "awflow_stage": "directory-principal-lookup",
    },
    {
        "id": "directory-sync",
        "category": "directory",
        "title": "Reconcile & Sync Directory Tree from Declarative Sources",
        "rbac": "super_admin",
        "explain": (
            "Triggers an idempotent reconciliation pass on AitherDirectory so declarative roles, "
            "service principals, and OIDC/LDAP entries converge and record a changelog entry."
        ),
        "method": "POST",
        "endpoint": "/api/directory/sync/all",
        "adk_cli": "adk admin directory sync",
        "body": {"mode": "reconcile"},
        "awflow_stage": "directory-reconcile",
    },
    {
        "id": "appliance-twins-list",
        "category": "appliances",
        "title": "List Sovereign awnix Appliance Twins & Presence",
        "rbac": "tenant_member | admin",
        "explain": (
            "Lists all Sovereign Appliance twins bound to your authenticated tenant on Genesis "
            "(/v1/appliance/twins), including online heartbeats, SKU profile, and tunnel health."
        ),
        "method": "GET",
        "endpoint": "/api/genesis/v1/appliance/twins",
        "adk_cli": "adk admin appliances list",
        "body": None,
        "awflow_stage": "appliance-fleet-inventory",
    },
    {
        "id": "appliance-provision",
        "category": "appliances",
        "title": "Provision Self-Serve Sovereign awnix Appliance Twin",
        "rbac": "tenant_admin",
        "explain": (
            "Starts a fail-closed Sovereign Appliance provision on Genesis (/v1/appliance/provision) "
            "binding an awnix bootc node or managed twin to your authenticated tenant."
        ),
        "method": "POST",
        "endpoint": "/api/genesis/v1/appliance/provision",
        "adk_cli": "adk admin appliances provision --product aitheros --backend own-node --plan pro",
        "body": {"product": "aitheros", "front": "managed", "backend": "own-node", "plan": "pro"},
        "awflow_stage": "appliance-provision",
    },
    {
        "id": "fleet-enroll-node",
        "category": "fleet",
        "title": "Mint Mesh Enrollment Token for Remote Workstation / DGX Node",
        "rbac": "platform_admin",
        "explain": (
            "Creates a scoped AitherMesh + MCP node enrollment token on Genesis so a remote "
            "Linux/WSL2/DGX host can join your fleet with `adk connect`."
        ),
        "method": "POST",
        "endpoint": "/admin/nodes/create",
        "adk_cli": "adk admin create-token --name dgx-spark-01",
        "body": {"node_name": "dgx-spark-01", "capabilities": ["mcp", "inference"]},
        "awflow_stage": "fleet-node-enroll",
    },
    {
        "id": "workspace-invite-create",
        "category": "rbac",
        "title": "Mint Scoped Workspace Collaborator Invite",
        "rbac": "workspace_admin",
        "explain": (
            "Creates a role-scoped collaborator invite on Genesis (/workspace/invites) with "
            "automatic expiry and audit-trail attribution."
        ),
        "method": "POST",
        "endpoint": "/api/genesis/workspace/invites",
        "adk_cli": "adk admin invites create --role admin --expires-days 14",
        "body": {"role": "admin", "expires_in_days": 14},
        "awflow_stage": "workspace-collaborator-invite",
    },
    {
        "id": "awflow-governance-audit",
        "category": "workflows",
        "title": "Run Multi-Seat awflow Enterprise Governance Audit",
        "rbac": "authenticated",
        "explain": (
            "Executes a 3-seat deterministic awflow governance pipeline (Directory Auditor, "
            "Zero-Trust Network Verifier, Appliance Release Gate) on Genesis and emits a "
            "replayable .awflow/*.jsonl journal."
        ),
        "method": "POST",
        "endpoint": "/api/genesis/adac/awflow/run",
        "adk_cli": "adk admin workflows audit --workflow directory_hygiene_audit",
        "body": {"workflow": "directory_hygiene_audit", "target": "dc=aither,dc=os"},
        "awflow_stage": "enterprise-governance-panel",
    },
]


def resolve_adac_auth(explicit_url: str = "", explicit_token: str = "") -> tuple[str, str]:
    """Resolve (base_url, bearer_token) from CLI args, env, or ~/.aither/auth.json."""
    token = (
        explicit_token.strip()
        or os.environ.get("AITHER_TOKEN", "").strip()
        or os.environ.get("AITHER_API_KEY", "").strip()
    )
    url = explicit_url.strip() or os.environ.get("AITHER_PORTAL_URL", "").strip()

    auth_file = Path.home() / ".aither" / "auth.json"
    if auth_file.is_file():
        try:
            raw = json.loads(auth_file.read_text(encoding="utf-8"))
            prof_name = raw.get("active_profile") or "default"
            prof = (raw.get("profiles") or {}).get(prof_name) or {}
            if not token:
                token = str(prof.get("access_token") or prof.get("token") or "").strip()
            if not url:
                url = str(prof.get("endpoint") or prof.get("genesis_url") or "").strip()
        except (OSError, json.JSONDecodeError):
            pass

    if not url:
        url = DEFAULT_PORTAL_URL
    return url.rstrip("/"), token


def _scrub_body(body: Any) -> Any:
    """Mask secret-looking keys before rendering copyable scripts."""
    if isinstance(body, dict):
        out: dict[str, Any] = {}
        for k, v in body.items():
            kl = str(k).lower()
            if any(s in kl for s in ("secret", "password", "token", "api_key", "private_key")):
                out[k] = "<REDACTED_SECRET>"
            else:
                out[k] = _scrub_body(v)
        return out
    if isinstance(body, list):
        return [_scrub_body(x) for x in body]
    return body


def render_adac_bundle(
    *,
    title: str,
    explain: str,
    method: str,
    endpoint: str,
    adk_cli: str,
    body: Any = None,
    base_url: str = DEFAULT_PORTAL_URL,
    rbac: str = "authenticated",
    awflow_stage: str = "platform-admin-step",
) -> dict[str, Any]:
    """Render a Windows ADAC-style 4-format script bundle with zero raw secrets."""
    method_u = (method or "GET").upper()
    clean_base = (base_url or DEFAULT_PORTAL_URL).rstrip("/")
    ep = endpoint if endpoint.startswith("/") else f"/{endpoint}"
    full_url = f"{clean_base}{ep}"
    safe_body = _scrub_body(body) if body is not None else None

    # 1. PowerShell 7 (Windows ADAC style — reads token from env or ~/.aither/auth.json)
    ps_lines = [
        "# AitherOS ADAC PowerShell 7 Script — generated from live platform action",
        f"# Action: {title} (RBAC: {rbac})",
        '$Token = if ($env:AITHER_TOKEN) { $env:AITHER_TOKEN } else {',
        '  $Auth = Get-Content "$HOME/.aither/auth.json" | ConvertFrom-Json',
        '  $Prof = $Auth.active_profile; $Auth.profiles.$Prof.access_token',
        "}",
        '$Headers = @{ Authorization = "Bearer $Token"; Accept = "application/json" }',
    ]
    if safe_body is not None:
        body_json_ps = json.dumps(safe_body, indent=2)
        ps_lines.append(f"$Body = @'\n{body_json_ps}\n'@")
        ps_lines.append(
            f'Invoke-RestMethod -Method {method_u} -Uri "{full_url}" '
            '-Headers $Headers -ContentType "application/json" -Body $Body'
        )
    else:
        ps_lines.append(f'Invoke-RestMethod -Method {method_u} -Uri "{full_url}" -Headers $Headers')
    powershell = "\n".join(ps_lines)

    # 2. POSIX curl
    curl_parts = [
        f"# {title}",
        'AITHER_TOKEN="${AITHER_TOKEN:-$(python3 -c \'import json,pathlib; '
        'd=json.loads((pathlib.Path.home()/".aither/auth.json").read_text()); '
        'print(d["profiles"][d["active_profile"]]["access_token"])\')}"',
        f"curl -fsSL -X {shlex.quote(method_u)} {shlex.quote(full_url)} \\",
        '  -H "Authorization: Bearer ${AITHER_TOKEN}" \\',
        '  -H "Accept: application/json"',
    ]
    if safe_body is not None:
        curl_parts[-1] = curl_parts[-1] + " \\"
        curl_parts.append('  -H "Content-Type: application/json" \\')
        curl_parts.append(f"  -d {shlex.quote(json.dumps(safe_body))}")
    curl_cmd = "\n".join(curl_parts)

    # 3. Deterministic awflow YAML
    payload_comment = json.dumps(safe_body) if safe_body is not None else "{}"
    awflow_yaml = "\n".join([
        f"# awflow deterministic platform runbook — {title}",
        f"name: {awflow_stage}",
        "budget:",
        "  max_tokens: 4000",
        "  fail_closed: true",
        "stages:",
        f"  - id: {awflow_stage}",
        "    executor: adk",
        f"    command: {json.dumps(adk_cli)}",
        f"    http_fallback: {json.dumps(f'{method_u} {ep}')}",
        f"    payload: {payload_comment}",
        "  - id: verify-audit-trail",
        "    executor: agent",
        "    role: Ignis",
        '    prompt: "Verify status=200, RBAC scope, and Directory/Genesis audit log entry."',
    ])

    return {
        "title": title,
        "rbac": rbac,
        "explain": explain,
        "method": method_u,
        "endpoint": ep,
        "url": full_url,
        "adk_cli": adk_cli,
        "powershell": powershell,
        "curl": curl_cmd,
        "awflow_yaml": awflow_yaml,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _print_bundle(bundle: dict[str, Any], emit: str, as_json: bool = False) -> None:
    if as_json and emit != "none":
        print(json.dumps({"adac": bundle}, indent=2))
        return
    if emit == "none":
        return
    print()
    print(f"  [ADAC] {bundle['title']}  (RBAC: {bundle['rbac']})")
    print(f"  Why:   {bundle['explain']}")
    if emit in ("all", "adk"):
        print("\n  --- adk CLI ---")
        print(f"  {bundle['adk_cli']}")
    if emit in ("all", "pwsh"):
        print("\n  --- PowerShell 7 (Windows ADAC style) ---")
        for ln in bundle["powershell"].splitlines():
            print(f"  {ln}")
    if emit in ("all", "curl"):
        print("\n  --- curl / REST ---")
        for ln in bundle["curl"].splitlines():
            print(f"  {ln}")
    if emit in ("all", "awflow"):
        print("\n  --- awflow YAML ---")
        for ln in bundle["awflow_yaml"].splitlines():
            print(f"  {ln}")
    print()


def _execute_http(
    method: str,
    base_url: str,
    endpoint: str,
    token: str,
    body: Any = None,
) -> tuple[int, Any]:
    import httpx

    ep = endpoint if endpoint.startswith("/") else f"/{endpoint}"
    headers: dict[str, str] = {"Accept": "application/json", "User-Agent": "awdk-adac/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with httpx.Client(timeout=25.0, follow_redirects=True) as client:
        resp = client.request(method.upper(), f"{base_url.rstrip('/')}{ep}", headers=headers, json=body)
        try:
            data = resp.json()
        except ValueError:
            data = {"raw": resp.text[:1000]}
        return resp.status_code, data


def _add_common_adac_flags(p: Any) -> None:
    p.add_argument(
        "--emit",
        choices=("none", "all", "adk", "pwsh", "curl", "awflow"),
        default="none",
        help="Print copyable ADAC script (adk, pwsh, curl, awflow, or all)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Render ADAC scripts & explanation without sending the HTTP request",
    )
    p.add_argument("--url", default="", help="Portal or Genesis base URL override")
    p.add_argument("--token", default="", help="Bearer token override (prefer `adk login`)")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")


def register_admin_adac_subparsers(admin_sub: Any) -> None:
    """Register ADAC subcommands under `adk admin`."""
    # 1. adk admin recipes
    rec_p = admin_sub.add_parser(
        "recipes",
        help="List or render Windows ADAC-style platform scripts (adk, PowerShell, curl, awflow)",
    )
    rec_p.add_argument(
        "--category",
        choices=("all", "directory", "appliances", "fleet", "rbac", "workflows"),
        default="all",
        help="Filter recipes by platform domain",
    )
    rec_p.add_argument("--id", default="", dest="recipe_id", help="Render a specific recipe ID")
    _add_common_adac_flags(rec_p)

    # 2. adk admin directory
    dir_p = admin_sub.add_parser(
        "directory",
        help="Enterprise Directory (LDAP/DIT) queries, user/role/tenant lookups, and sync",
    )
    dir_p.add_argument(
        "dir_action",
        choices=(
            "stats", "tree", "search", "users", "groups",
            "roles", "tenants", "services", "devices", "changelog", "sync",
        ),
        help="Directory operation to execute or script",
    )
    dir_p.add_argument("--query", default="", help="Search filter for `search`")
    dir_p.add_argument("--type", default="users", dest="object_type", help="Object class filter")
    dir_p.add_argument("--dn", default="dc=aither,dc=os", help="Base DN for `tree`")
    dir_p.add_argument("--limit", type=int, default=50, help="Max entries to return")
    _add_common_adac_flags(dir_p)

    # 3. adk admin appliances
    app_p = admin_sub.add_parser(
        "appliances",
        help="Sovereign awnix Appliance twins: list, provision, or dispatch a managed turn",
    )
    app_p.add_argument(
        "appliance_action",
        choices=("list", "provision", "dispatch"),
        help="Appliance control-plane operation",
    )
    app_p.add_argument("--product", default="aitheros", help="Product slug for provision")
    app_p.add_argument(
        "--backend",
        default="own-node",
        choices=("own-node", "rented-gpu", "managed-twin"),
        help="Execution backend for sovereign appliance",
    )
    app_p.add_argument("--plan", default="pro", help="Appliance plan/tier slug")
    app_p.add_argument("--tenant-slug", default="", help="Optional tenant slug")
    app_p.add_argument("--node-id", default="", help="Target twin node ID for `dispatch`")
    app_p.add_argument("--prompt", default="", help="Prompt/task to dispatch to twin")
    _add_common_adac_flags(app_p)

    # 4. adk admin workflows
    wf_p = admin_sub.add_parser(
        "workflows",
        help="Genesis workflows & multi-seat awflow governance audits",
    )
    wf_p.add_argument(
        "workflow_action",
        choices=("list", "run", "audit"),
        help="List workflows, execute a Genesis workflow, or run an awflow governance audit",
    )
    wf_p.add_argument(
        "--workflow",
        default="directory_hygiene_audit",
        help="Workflow ID or governance audit preset",
    )
    wf_p.add_argument("--target", default="dc=aither,dc=os", help="Audit target DN, node, or slug")
    _add_common_adac_flags(wf_p)

    # 5. adk admin invites
    inv_p = admin_sub.add_parser(
        "invites",
        help="List or mint role-scoped workspace collaborator invites on Genesis",
    )
    inv_p.add_argument("invite_action", choices=("list", "create"), help="Invite operation")
    inv_p.add_argument("--email", default="", help="Optional invitee email")
    inv_p.add_argument("--role", default="member", choices=("member", "admin", "viewer"), help="Role")
    inv_p.add_argument("--expires-days", type=int, default=14, help="Invite expiry in days")
    _add_common_adac_flags(inv_p)


def _run_or_dry(
    args: Any,
    *,
    title: str,
    explain: str,
    method: str,
    endpoint: str,
    adk_cli: str,
    body: Any = None,
    rbac: str = "authenticated",
    awflow_stage: str = "platform-admin-step",
) -> int:
    base_url, token = resolve_adac_auth(getattr(args, "url", ""), getattr(args, "token", ""))
    emit = getattr(args, "emit", "none")
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "as_json", False))
    if dry_run and emit == "none":
        emit = "all"

    bundle = render_adac_bundle(
        title=title,
        explain=explain,
        method=method,
        endpoint=endpoint,
        adk_cli=adk_cli,
        body=body,
        base_url=base_url,
        rbac=rbac,
        awflow_stage=awflow_stage,
    )

    if dry_run:
        _print_bundle(bundle, emit, as_json=as_json)
        return 0

    if emit != "none" and not as_json:
        _print_bundle(bundle, emit, as_json=False)

    try:
        status, data = _execute_http(method, base_url, endpoint, token, body=body)
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc), "adac": bundle}, indent=2))
        else:
            print(f"  [!!] Request failed ({base_url}{endpoint}): {exc}")
            if emit == "none":
                _print_bundle(bundle, "adk", as_json=False)
        return 1

    ok = 200 <= status < 300
    if as_json:
        out: dict[str, Any] = {"ok": ok, "status": status, "data": data}
        if emit != "none":
            out["adac"] = bundle
        print(json.dumps(out, indent=2))
    else:
        tag = "[OK]" if ok else f"[HTTP {status}]"
        print(f"  {tag} {title} ({method.upper()} {endpoint})")
        preview = json.dumps(data, indent=2)
        for ln in preview.splitlines()[:40]:
            print(f"    {ln}")
        if len(preview.splitlines()) > 40:
            print("    ... (pass --json for full payload)")
    return 0 if ok else 1


def dispatch_admin_adac(args: Any) -> int:
    """Execute `adk admin <recipes|directory|appliances|workflows|invites>`."""
    sub = getattr(args, "admin_command", None)
    base_url, _ = resolve_adac_auth(getattr(args, "url", ""), getattr(args, "token", ""))

    if sub == "recipes":
        cat = getattr(args, "category", "all")
        rid = getattr(args, "recipe_id", "").strip()
        emit = getattr(args, "emit", "none")
        as_json = bool(getattr(args, "as_json", False))
        items = [
            r for r in ADAC_RECIPES
            if (cat == "all" or r["category"] == cat) and (not rid or r["id"] == rid)
        ]
        if not items:
            print("  No matching ADAC recipes found.")
            return 1
        rendered = [
            {
                "id": r["id"],
                "category": r["category"],
                **render_adac_bundle(
                    title=r["title"],
                    explain=r["explain"],
                    method=r["method"],
                    endpoint=r["endpoint"],
                    adk_cli=r["adk_cli"],
                    body=r["body"],
                    base_url=base_url,
                    rbac=r["rbac"],
                    awflow_stage=r["awflow_stage"],
                ),
            }
            for r in items
        ]
        if as_json:
            print(json.dumps({"recipes": rendered}, indent=2))
            return 0
        if rid or emit != "none":
            eff_emit = "all" if emit == "none" else emit
            for b in rendered:
                _print_bundle(b, eff_emit, as_json=False)
            return 0
        print("\n  AitherOS Platform ADAC Recipes (Windows ADAC-style CLI + Script Catalog)")
        print("  ========================================================================")
        for b in rendered:
            print(f"  • [{b['category']}] {b['id']}")
            print(f"      {b['title']}")
            print(f"      CLI: {b['adk_cli']}")
        print("\n  Tip: run `adk admin recipes --id <id> --emit all` for PowerShell/curl/awflow.\n")
        return 0

    if sub == "directory":
        act = args.dir_action
        if act == "stats":
            return _run_or_dry(
                args,
                title="Inspect Enterprise Directory (DIT) Stats",
                explain="Fetches live object counts from AitherDirectory (:8214).",
                method="GET",
                endpoint="/api/directory/stats",
                adk_cli="adk admin directory stats",
                rbac="admin | super_admin",
                awflow_stage="directory-stats",
            )
        if act == "tree":
            dn = args.dn
            return _run_or_dry(
                args,
                title=f"Browse DIT Subtree ({dn})",
                explain="Reads parent + immediate child LDAP/DIT entries under the given DN.",
                method="GET",
                endpoint=f"/api/directory/tree?dn={dn}",
                adk_cli=f"adk admin directory tree --dn {shlex.quote(dn)}",
                rbac="admin | super_admin",
                awflow_stage="directory-tree",
            )
        if act == "search":
            q = args.query or "*"
            ot = args.object_type
            return _run_or_dry(
                args,
                title=f"Search Directory ({ot}: {q})",
                explain="Queries AitherDirectory entries matching filter & objectClass.",
                method="POST",
                endpoint="/api/directory/search",
                adk_cli=(
                    f"adk admin directory search --query {shlex.quote(q)} "
                    f"--type {shlex.quote(ot)} --limit {args.limit}"
                ),
                body={"query": q, "object_class": ot, "limit": args.limit},
                rbac="admin | super_admin",
                awflow_stage="directory-search",
            )
        if act == "sync":
            return _run_or_dry(
                args,
                title="Reconcile & Sync Enterprise Directory",
                explain="Runs idempotent config-to-DIT sync on AitherDirectory.",
                method="POST",
                endpoint="/api/directory/sync/all",
                adk_cli="adk admin directory sync",
                body={"mode": "reconcile"},
                rbac="super_admin",
                awflow_stage="directory-sync",
            )
        if act == "changelog":
            return _run_or_dry(
                args,
                title="Read Directory Audit Changelog",
                explain="Returns recent DN additions, modifications, and actor attributions.",
                method="GET",
                endpoint=f"/api/directory/changelog?limit={args.limit}",
                adk_cli=f"adk admin directory changelog --limit {args.limit}",
                rbac="admin | super_admin",
                awflow_stage="directory-changelog",
            )
        return _run_or_dry(
            args,
            title=f"List Directory {act.capitalize()}",
            explain=f"Lists {act} entries from AitherDirectory with attributes.",
            method="GET",
            endpoint=f"/api/directory/{act}?limit={args.limit}",
            adk_cli=f"adk admin directory {act} --limit {args.limit}",
            rbac="admin | super_admin",
            awflow_stage=f"directory-list-{act}",
        )

    if sub == "appliances":
        act = args.appliance_action
        if act == "list":
            return _run_or_dry(
                args,
                title="List Sovereign awnix Appliance Twins",
                explain="Lists tenant-scoped Sovereign Appliance twins and online presence.",
                method="GET",
                endpoint="/api/genesis/adac/appliances",
                adk_cli="adk admin appliances list",
                rbac="tenant_member | admin",
                awflow_stage="appliance-list",
            )
        if act == "provision":
            body: dict[str, Any] = {
                "product": args.product,
                "front": "managed",
                "backend": args.backend,
                "plan": args.plan,
            }
            if args.tenant_slug:
                body["tenant_slug"] = args.tenant_slug
            return _run_or_dry(
                args,
                title=f"Provision Sovereign Appliance ({args.product} / {args.backend})",
                explain="Starts a tenant-scoped Sovereign Appliance provision on Genesis.",
                method="POST",
                endpoint="/api/genesis/adac/appliances/provision",
                adk_cli=(
                    f"adk admin appliances provision --product {shlex.quote(args.product)} "
                    f"--backend {shlex.quote(args.backend)} --plan {shlex.quote(args.plan)}"
                ),
                body=body,
                rbac="tenant_admin",
                awflow_stage="appliance-provision",
            )
        if act == "dispatch":
            nid = args.node_id or "node-primary"
            prompt = args.prompt or "Run health & posture check"
            return _run_or_dry(
                args,
                title=f"Dispatch Managed Turn to Appliance Twin ({nid})",
                explain="Sends an owner-authorized task onto an online Sovereign Appliance twin.",
                method="POST",
                endpoint=f"/api/genesis/adac/appliances/{nid}/dispatch",
                adk_cli=(
                    f"adk admin appliances dispatch --node-id {shlex.quote(nid)} "
                    f"--prompt {shlex.quote(prompt)}"
                ),
                body={"prompt": prompt},
                rbac="tenant_owner",
                awflow_stage="appliance-dispatch",
            )

    if sub == "workflows":
        act = args.workflow_action
        wf = args.workflow
        if act == "list":
            return _run_or_dry(
                args,
                title="List Genesis Workflows & ADAC Governance Pipelines",
                explain="Lists registered workflows and deterministic awflow governance presets.",
                method="GET",
                endpoint="/api/genesis/adac/catalog",
                adk_cli="adk admin workflows list",
                rbac="authenticated",
                awflow_stage="workflows-list",
            )
        if act == "run":
            return _run_or_dry(
                args,
                title=f"Execute Genesis Workflow ({wf})",
                explain="Triggers a tracked Genesis workflow run with stage replay support.",
                method="POST",
                endpoint=f"/api/genesis/adac/workflows/{wf}/execute",
                adk_cli=f"adk admin workflows run --workflow {shlex.quote(wf)}",
                body={"variables": {"target": args.target}},
                rbac="authenticated",
                awflow_stage=f"workflow-run-{wf}",
            )
        return _run_or_dry(
            args,
            title=f"Run Multi-Seat awflow Governance Audit ({wf})",
            explain=(
                "Runs a 3-seat deterministic awflow governance pipeline on Genesis and returns "
                "seat verdicts plus a replayable .awflow/*.jsonl journal."
            ),
            method="POST",
            endpoint="/api/genesis/adac/awflow/run",
            adk_cli=(
                f"adk admin workflows audit --workflow {shlex.quote(wf)} "
                f"--target {shlex.quote(args.target)}"
            ),
            body={"workflow": wf, "target": args.target},
            rbac="authenticated",
            awflow_stage=f"awflow-audit-{wf}",
        )

    if sub == "invites":
        act = args.invite_action
        if act == "list":
            return _run_or_dry(
                args,
                title="List Workspace Collaborator Invites",
                explain="Lists active and pending collaborator invites for your workspace.",
                method="GET",
                endpoint="/api/genesis/workspace/invites",
                adk_cli="adk admin invites list",
                rbac="workspace_admin",
                awflow_stage="invites-list",
            )
        body_inv: dict[str, Any] = {
            "role": args.role,
            "expires_in_days": args.expires_days,
        }
        if args.email:
            body_inv["email"] = args.email
        cli_str = f"adk admin invites create --role {args.role} --expires-days {args.expires_days}"
        if args.email:
            cli_str += f" --email {shlex.quote(args.email)}"
        return _run_or_dry(
            args,
            title=f"Create Workspace Collaborator Invite ({args.role})",
            explain="Mints a scoped workspace collaborator invite link on Genesis.",
            method="POST",
            endpoint="/api/genesis/workspace/invites",
            adk_cli=cli_str,
            body=body_inv,
            rbac="workspace_admin",
            awflow_stage="invites-create",
        )

    print(
        "  Usage: adk admin {recipes|directory|appliances|workflows|invites|create-token} ...\n"
        "  Try:   adk admin recipes\n"
        "         adk admin directory stats --dry-run --emit all"
    )
    return 1
