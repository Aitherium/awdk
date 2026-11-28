"""agentic_web_* tools: scan, plan, apply, verify and generate agent-web readiness.

Every tool fails soft (an ``error`` field, never an exception into the agent loop),
except that a gated apply refuses with ``gate_required`` and the card it raised.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Union

from . import deployers, generators, scanner
from .gates import GateRequired
from .profile import ProfileError, coerce_profile


def _expect_list(expect: Union[str, List[str], None]) -> List[str]:
    if isinstance(expect, list):
        return [str(x).strip() for x in expect if str(x).strip()]
    s = (expect or "").strip()
    if s.startswith("["):
        return [str(x) for x in json.loads(s)]
    return [x.strip() for x in s.split(",") if x.strip()]


def _cf_default() -> Any:
    from ..cloudflare import tools as cf  # resolves its token by vault name itself
    return cf


def agentic_web_scan(url: str, mode: str = "remote") -> dict:
    """Scan a site's agent readiness: remote (isitagentready.com), local (offline) or both.

    Returns per-check pass/fail/neutral keyed by the public scanner's ids
    (e.g. discovery.a2aAgentCard, commerce.acp, discoverability.dnsAid).
    """
    try:
        return scanner.scan(url, mode)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def agentic_web_generate(profile: str, check: str = "all") -> dict:
    """Generate the agent-discovery documents a SiteProfile describes (no writes).

    profile: a path to a profile YAML/JSON, or the profile as a JSON string.
    check: 'all' or one generator name (a2a_card, acp, ucp, dns_aid_records, ...).
    """
    try:
        prof = coerce_profile(profile)
        arts = generators.generate_all(prof) if check == "all" else \
            generators.generate(prof, check)
    except (ProfileError, OSError, ValueError) as exc:
        return {"error": str(exc)}
    return {"domain": prof.domain, "artifacts": {
        p: {"content_type": a.content_type, "origin": a.origin, "kind": a.kind,
            "check": a.check, "sha256": a.sha256, "content": a.content.decode("utf-8"),
            **({"records": a.records} if a.records else {})}
        for p, a in arts.items()}}


def agentic_web_plan(profile: str = "", profile_path: str = "", target: str = "static_dir",
                     target_options: str = "") -> dict:
    """Plan publishing a SiteProfile to a target; writes nothing, returns a plan_id.

    target: static_dir | pages_repo_pr | veil_public | cf_worker | cf_dns
    target_options: JSON object, e.g. {"root": "public"} or {"zone": "example.com"}.
    """
    try:
        prof = coerce_profile(profile or profile_path)
        t: Dict[str, Any] = {"type": target}
        if target_options:
            t.update(json.loads(target_options))
        cf = _cf_default() if target in ("cf_dns", "cf_worker") else None
        p = deployers.plan(prof, t, cf=cf)
        deployers.save_plan(p)
    except (ProfileError, OSError, ValueError) as exc:
        return {"error": str(exc)}
    return {"plan_id": p.id, "target": p.target, "domain": p.domain,
            "changes": [{k: c.get(k) for k in ("path_or_record", "kind", "diff", "gate")}
                        for c in p.changes],
            "gates": p.gates,
            "next": "agentic_web_apply(plan_id" + (", decision_id)" if p.gates else ")")}


def agentic_web_apply(plan_id: str, decision_id: str = "") -> dict:
    """Apply a saved plan. A gated plan refuses without an approved decision_id.

    DNSSEC and registrar DS items are never executed: they come back as instructions.
    """
    try:
        p = deployers.load_plan(plan_id)
        kind = p.target.get("type")
        cf = _cf_default() if kind in ("cf_dns", "cf_worker") else None
        git = None
        if kind in ("pages_repo_pr", "veil_public") and p.target.get("repo"):
            git = deployers.SubprocessGit(p.target["repo"])
        return deployers.apply(p, decision_id=decision_id or None, cf=cf, git=git)
    except GateRequired as g:
        return {"error": "gate_required", "gate": g.kind, "summary": g.summary,
                "card": g.card, "next": "answer the card 'approve', then re-run with decision_id"}
    except (OSError, ValueError) as exc:
        return {"error": str(exc)}


def agentic_web_verify(url: str, expect: str = "", mode: str = "remote") -> dict:
    """Re-scan a site and assert the expected check ids pass (comma-separated or JSON list)."""
    res = agentic_web_scan(url, mode)
    if res.get("error") and not res.get("checks"):
        return {"ok": False, "error": res["error"]}
    out = scanner.verify(res, _expect_list(expect))
    out["site"] = res.get("site")
    return out


TOOLS = [agentic_web_scan, agentic_web_plan, agentic_web_apply, agentic_web_verify,
         agentic_web_generate]

