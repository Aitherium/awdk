"""CLI commands for AitherTrain (`adk forge`), AitherBench (`adk bench`), and Sovereign Off-Ramp (`adk eject`)."""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional


def _default_genesis_url() -> str:
    return (
        os.environ.get("AITHER_GENESIS_URL")
        or os.environ.get("AITHER_GATEWAY_URL")
        or "https://api.aitherium.com"
    ).rstrip("/")


def _parse_iso_dt(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    raw = str(value).strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _is_profile_expired(prof: Dict[str, Any]) -> bool:
    dt = _parse_iso_dt(prof.get("expires_at"))
    if dt is None:
        return False
    return dt <= datetime.now(timezone.utc)


def _extract_profile_token(prof: Dict[str, Any]) -> str:
    if not isinstance(prof, dict):
        return ""
    kind = str(prof.get("kind") or "").strip().lower()
    ttype = str(prof.get("token_type") or "").strip().lower()
    if kind == "local" or ttype == "local":
        return ""
    tok = str(prof.get("access_token") or prof.get("token") or "").strip()
    if not tok or tok == "aither_root_local" or tok.startswith("aither_root_local"):
        return ""
    if _is_profile_expired(prof):
        return ""
    return tok


def _match_tenant_helpers():
    try:
        from adk.credentials import profile_matches_tenant, profile_tenant

        return profile_matches_tenant, profile_tenant
    except ImportError:
        def _pt(p: Dict[str, Any]):
            user = p.get("user") if isinstance(p.get("user"), dict) else {}
            return (
                str(p.get("tenant_id") or user.get("tenant_id") or "").strip(),
                str(p.get("tenant_slug") or user.get("tenant_slug") or "").strip(),
            )

        def _pm(p: Dict[str, Any], exp: str) -> bool:
            want = str(exp or "").strip().lower()
            if not want:
                return True
            tid, slug = _pt(p)
            cands = {c.lower() for c in (tid, slug) if c}
            if not cands:
                return False
            return (
                want in cands
                or f"tnt_{want}" in cands
                or (want.startswith("tnt_") and want[4:] in cands)
            )

        return _pm, _pt


def resolve_genesis_token(
    token: Optional[str] = None,
    *,
    tenant: str = "",
    aither_dir: Optional[Path] = None,
) -> str:
    """Resolve Genesis bearer token: explicit -> AITHER_TOKEN -> AITHER_API_KEY -> auth.json."""
    explicit = (token or "").strip()
    if explicit:
        return explicit

    env_tok = (os.environ.get("AITHER_TOKEN") or "").strip()
    if env_tok:
        return env_tok

    env_key = (os.environ.get("AITHER_API_KEY") or "").strip()
    if env_key:
        return env_key

    aroot = Path(aither_dir).expanduser() if aither_dir is not None else (Path.home() / ".aither")
    auth_path = aroot / "auth.json"
    if not auth_path.is_file():
        return ""
    try:
        data = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""

    want_tenant = (tenant or "").strip()
    profile_matches_tenant, profile_tenant = _match_tenant_helpers()

    profiles = data.get("profiles")
    if isinstance(profiles, dict):
        active_name = str(data.get("active_profile") or "").strip()
        active_prof = profiles.get(active_name) if active_name else None

        if want_tenant:
            if (
                active_name
                and active_name != "local"
                and isinstance(active_prof, dict)
                and profile_matches_tenant(active_prof, want_tenant)
            ):
                tok = _extract_profile_token(active_prof)
                if tok:
                    return tok

            candidates = []
            for pname, prof in profiles.items():
                if pname == "local" or not isinstance(prof, dict):
                    continue
                if profile_matches_tenant(prof, want_tenant):
                    tok = _extract_profile_token(prof)
                    if tok:
                        candidates.append((str(prof.get("issued_at") or ""), tok))
            if candidates:
                candidates.sort(key=lambda item: item[0], reverse=True)
                return candidates[0][1]

            # Fail closed if active_profile explicitly carries another tenant;
            # only allow an un-tenanted legacy non-local active profile.
            if active_name and active_name != "local" and isinstance(active_prof, dict):
                tid, slug = profile_tenant(active_prof)
                if not tid and not slug:
                    return _extract_profile_token(active_prof)
            return ""

        if active_name and active_name != "local" and isinstance(active_prof, dict):
            tok = _extract_profile_token(active_prof)
            if tok:
                return tok

        valid_tokens = []
        for pname, prof in profiles.items():
            if pname == "local" or not isinstance(prof, dict):
                continue
            tok = _extract_profile_token(prof)
            if tok:
                valid_tokens.append(tok)
        if len(valid_tokens) == 1:
            return valid_tokens[0]
        return ""

    # Flat legacy auth.json dict
    if want_tenant:
        tid, slug = profile_tenant(data)
        if (tid or slug) and not profile_matches_tenant(data, want_tenant):
            return ""
    return _extract_profile_token(data)


def _auth_headers(
    token: Optional[str] = None,
    *,
    tenant: str = "",
    aither_dir: Optional[Path] = None,
) -> Dict[str, str]:
    tok = resolve_genesis_token(token, tenant=tenant, aither_dir=aither_dir)
    headers = {"Accept": "application/json"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    return headers


def _http_json(
    method: str,
    url: str,
    *,
    payload: Optional[Dict[str, Any]] = None,
    token: Optional[str] = None,
    timeout: float = 120.0,
) -> Dict[str, Any]:
    headers = _auth_headers(token)
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"HTTP {exc.code} from {url}: {body}") from exc


def register_forge_bench_subparsers(sub: argparse._SubParsersAction) -> None:
    """Register ModelForge (`forge`/`modelforge`), AitherBench (`bench`/`aitherbench`), and `eject` on an adk parser.

    When registered alongside existing Genesis `forge` or local `bench` subparsers on the
    main `adk` CLI, automatically binds `modelforge` (`model-forge`) and `aitherbench`
    (`bench-saas`) to avoid Python 3.14 argparse duplicate-subparser collisions while keeping
    standalone parser calls (`forge`, `bench`, `eject`) 100% compatible.
    """
    existing = getattr(sub, "choices", None) or {}
    # --- adk forge / modelforge ---
    forge_name = "modelforge" if "forge" in existing else "forge"
    forge_aliases = ["model-forge"] if forge_name == "modelforge" else []
    forge_p = sub.add_parser(
        forge_name,
        aliases=forge_aliases,
        help="AitherTrain / ModelForge: list AitherCore presets or launch BF16->PTQ2_A32/Mixed/LoRA/MoLoRA builds",
    )
    forge_sub = forge_p.add_subparsers(dest="forge_command")

    fp = forge_sub.add_parser("presets", help="List verified AitherCore dense family presets + SHA-256 receipts")
    fp.add_argument("--url", default=None, help="Genesis base URL")
    fp.add_argument("--json", action="store_true", dest="as_json")

    fb = forge_sub.add_parser("build", help="Launch a ModelForge compression / LoRA / MoLoRA build")
    fb.add_argument("--repo", required=True, help="Source Hugging Face repo ID")
    fb.add_argument(
        "--profile",
        default="ptq2_a32",
        choices=("ptq2_a32", "mixed_q8_attn", "mixed_v3_hadamard", "ptq1_0", "both", "none"),
    )
    fb.add_argument("--lora-mode", default="bf16_pre_hadamard", choices=("bf16_pre_hadamard", "standard"))
    fb.add_argument("--lora-dataset", default=None, help="Optional JSONL training dataset path")
    fb.add_argument("--molora-router", action="store_true", help="Graft Token-Level MoLoRA router (aithercore/auto)")
    fb.add_argument("--aitherbench-gate", action="store_true", help="Run post-forge AitherBench release gate")
    fb.add_argument("--lane", default="hosted_maas", choices=("hosted_maas", "sovereign_local"))
    fb.add_argument("--url", default=None, help="Genesis base URL")
    fb.add_argument("--token", default=None)

    # --- adk bench / aitherbench ---
    bench_name = "aitherbench" if "bench" in existing else "bench"
    bench_aliases = ["bench-saas"] if bench_name == "aitherbench" else []
    bench_p = sub.add_parser(
        bench_name,
        aliases=bench_aliases,
        help="AitherBench SaaS: run 14-dim hard-oracle + batch=1 silicon benchmarks and fetch signed scorecards",
    )
    bench_sub = bench_p.add_subparsers(dest="bench_command")

    bs = bench_sub.add_parser("suites", help="List available AitherBench suites and Hosted Credits pricing")
    bs.add_argument("--url", default=None)

    br = bench_sub.add_parser("run", help="Run AitherBench against an OpenAI-compatible model endpoint")
    br.add_argument("--model", required=True, help="Served model alias")
    br.add_argument("--endpoint", required=True, help="Target OpenAI-compatible endpoint URL")
    br.add_argument(
        "--suite",
        default="aitherbench_founding",
        choices=("silicon_b1", "aitherbench_founding", "aitherbench_full"),
    )
    br.add_argument("--billing-mode", default="self_hosted", choices=("self_hosted", "hosted_metered"))
    br.add_argument("--gguf", default=None, help="Optional local GGUF path for Law #2 byte+SHA-256 verification")
    br.add_argument("--expected-sha256", default=None)
    br.add_argument("--min-overall", type=float, default=None)
    br.add_argument("--min-decode-tps", type=float, default=None)
    br.add_argument("--url", default=None, help="Genesis base URL")
    br.add_argument("--token", default=None)

    bsc = bench_sub.add_parser("scorecard", help="Fetch signed JSON + Markdown scorecard for a run ID")
    bsc.add_argument("run_id")
    bsc.add_argument("--markdown", action="store_true", help="Print rendered Markdown scorecard only")
    bsc.add_argument("--url", default=None)
    bsc.add_argument("--token", default=None)

    bc = bench_sub.add_parser("compare", help="Compare 2+ AitherBench runs head-to-head")
    bc.add_argument("run_ids", nargs="+")
    bc.add_argument("--url", default=None)
    bc.add_argument("--token", default=None)

    # --- adk eject ---
    eject_p = sub.add_parser(
        "eject",
        help="1-Click Sovereign Off-Ramp: export verifiable weights manifest, scorecards, awzeal unit & offline bundle",
    )
    eject_p.add_argument("--tenant", required=True, help="Workspace / tenant slug")
    eject_p.add_argument(
        "--preset",
        default="aithercore-14b-ptq2",
        choices=("aithercore-3b-ptq2", "aithercore-3b-mixed", "aithercore-8b-ptq2", "aithercore-14b-ptq2"),
    )
    eject_p.add_argument("--lora", default=None, help="Optional FP16 LoRA cartridge filename")
    eject_p.add_argument("--bench-runs", default="", help="Comma-separated AitherBench run IDs to embed")
    eject_p.add_argument("--profile", default="chat-minimal")
    eject_p.add_argument("--manifest-only", action="store_true", help="Print signed manifest JSON without tarball download")
    eject_p.add_argument("--out", default=None, help="Output .tar.gz path")
    eject_p.add_argument("--url", default=None, help="Genesis base URL")
    eject_p.add_argument("--token", default=None)


def cmd_forge_bench_eject(args: argparse.Namespace) -> int:
    base = (getattr(args, "url", None) or _default_genesis_url()).rstrip("/")
    token = getattr(args, "token", None)
    try:
        if args.command in ("forge", "modelforge", "model-forge"):
            if args.forge_command == "presets":
                data = _http_json("GET", f"{base}/model-forge/aithercore-presets", token=token)
                print(json.dumps(data, indent=2))
                return 0
            if args.forge_command == "build":
                body: Dict[str, Any] = {
                    "repo_id": args.repo,
                    "profile": args.profile,
                    "lora_mode": args.lora_mode,
                    "molora_router": bool(args.molora_router),
                    "aitherbench_gate": bool(args.aitherbench_gate),
                    "lane": args.lane,
                }
                if args.lora_dataset:
                    body["lora_source"] = "jsonl"
                    body["lora_dataset_path"] = args.lora_dataset
                data = _http_json("POST", f"{base}/model-forge/build", payload=body, token=token)
                print(json.dumps(data, indent=2))
                return 0
            print("Usage: adk forge {presets|build} ...", file=sys.stderr)
            return 2

        if args.command in ("bench", "aitherbench", "bench-saas"):
            if args.bench_command == "suites":
                data = _http_json("GET", f"{base}/aitherbench/suites", token=token)
                print(json.dumps(data, indent=2))
                return 0
            if args.bench_command == "run":
                body = {
                    "model": args.model,
                    "endpoint_url": args.endpoint,
                    "suite": args.suite,
                    "billing_mode": args.billing_mode,
                }
                if args.gguf:
                    body["gguf_path"] = args.gguf
                if args.expected_sha256:
                    body["expected_sha256"] = args.expected_sha256
                if args.min_overall is not None:
                    body["min_overall"] = args.min_overall
                if args.min_decode_tps is not None:
                    body["min_decode_tps"] = args.min_decode_tps
                data = _http_json("POST", f"{base}/aitherbench/runs", payload=body, token=token, timeout=600.0)
                print(json.dumps(data, indent=2))
                return 0 if (data.get("release_gate") or {}).get("passed") else 1
            if args.bench_command == "scorecard":
                data = _http_json("GET", f"{base}/aitherbench/runs/{args.run_id}/scorecard", token=token)
                if args.markdown:
                    print(data.get("markdown", ""))
                else:
                    print(json.dumps(data, indent=2))
                return 0
            if args.bench_command == "compare":
                data = _http_json(
                    "POST", f"{base}/aitherbench/compare", payload={"run_ids": args.run_ids}, token=token
                )
                print(json.dumps(data, indent=2))
                return 0
            print("Usage: adk bench {suites|run|scorecard|compare} ...", file=sys.stderr)
            return 2

        if args.command == "eject":
            qs = urllib.parse.urlencode(
                {
                    k: v
                    for k, v in {
                        "profile": args.profile,
                        "include_models": "true",
                        "aithercore_preset": args.preset,
                        "lora_adapter": args.lora,
                        "bench_run_ids": args.bench_runs,
                    }.items()
                    if v
                }
            )
            slug = urllib.parse.quote(args.tenant, safe="")
            if args.manifest_only:
                data = _http_json("GET", f"{base}/api/tenants/{slug}/bundle/manifest?{qs}", token=token)
                print(json.dumps(data, indent=2))
                return 0
            out_path = Path(args.out or f"aitheros-sovereign-{args.tenant}-{args.preset}.tar.gz")
            req = urllib.request.Request(
                f"{base}/api/tenants/{slug}/bundle.tar.gz?{qs}",
                headers=_auth_headers(token),
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=180.0) as resp:
                raw = resp.read()
            out_path.write_bytes(raw)
            print(f"Wrote Sovereign Off-Ramp bundle: {out_path} ({len(raw):,} bytes)")
            return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 2
