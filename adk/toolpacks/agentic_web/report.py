"""One-page agent-readiness report: before/after per check, the plan, the gated items."""
from __future__ import annotations

import html
from typing import Any, Dict, List, Optional

from .gates import INSTRUCTIONS, NEVER_EXECUTE

_GROUP_ORDER = ("discoverability", "contentAccessibility", "botAccessControl", "discovery",
                "commerce")


def _checks(scan: Optional[Dict[str, Any]]) -> Dict[str, str]:
    if not scan:
        return {}
    if isinstance(scan.get("checks"), dict):
        return dict(scan["checks"])
    return {k: v for k, v in scan.items() if "." in k and isinstance(v, str)}


def _plan_dict(plan: Any) -> Dict[str, Any]:
    if plan is None:
        return {}
    return plan.to_dict() if hasattr(plan, "to_dict") else dict(plan)


def _order(ids: List[str]) -> List[str]:
    def key(c: str):
        g = c.split(".", 1)[0]
        return (_GROUP_ORDER.index(g) if g in _GROUP_ORDER else 99, c)
    return sorted(ids, key=key)


def rows(before: Optional[Dict[str, Any]], after: Optional[Dict[str, Any]] = None
         ) -> List[Dict[str, str]]:
    b, a = _checks(before), _checks(after)
    out = []
    for cid in _order(list(set(b) | set(a))):
        bv, av = b.get(cid, "-"), a.get(cid, "-") if after is not None else "-"
        change = ""
        if after is not None and bv != av:
            change = "fixed" if av == "pass" else ("regressed" if bv == "pass" else "changed")
        out.append({"check": cid, "before": bv, "after": av, "change": change})
    return out


def _gate_lines(p: Dict[str, Any]) -> List[str]:
    out = []
    for g in p.get("gates") or []:
        note = (" -- never executed by the pack: " + INSTRUCTIONS[g["kind"]]
                if g["kind"] in NEVER_EXECUTE else " -- needs an approved decision")
        out.append(f"{g['kind']}: {g.get('summary', '')}{note}")
    return out


def render(before: Optional[Dict[str, Any]], plan: Any = None,
           after: Optional[Dict[str, Any]] = None, fmt: str = "md",
           title: str = "") -> str:
    p = _plan_dict(plan)
    site = (before or {}).get("site") or p.get("domain") or ""
    title = title or f"Agent readiness: {site}".strip()
    rs = rows(before, after)
    passed_b = sum(1 for r in rs if r["before"] == "pass")
    passed_a = sum(1 for r in rs if r["after"] == "pass")
    changes = p.get("changes") or []
    gl = _gate_lines(p)
    if fmt == "html":
        return _html(title, rs, passed_b, passed_a, after is not None, changes, gl, p)
    if fmt != "md":
        raise ValueError("fmt must be md or html")
    lines = [f"# {title}", ""]
    summary = f"Before: {passed_b}/{len(rs)} passing"
    if after is not None:
        summary += f" -- After: {passed_a}/{len(rs)} passing"
    lines += [summary, "", "| Check | Before | After | |", "|---|---|---|---|"]
    lines += [f"| {r['check']} | {r['before']} | {r['after']} | {r['change']} |" for r in rs]
    lines += ["", f"## Plan {p.get('id', '')} ({(p.get('target') or {}).get('type', '-')})", ""]
    lines += [f"- {c.get('path_or_record')} ({c.get('kind')})" for c in changes] or ["- none"]
    lines += ["", "## Gated (owner decision)", ""]
    lines += [f"- {g}" for g in gl] or ["- none"]
    return "\n".join(lines) + "\n"


def _html(title: str, rs: List[Dict[str, str]], pb: int, pa: int, has_after: bool,
          changes: List[Dict[str, Any]], gl: List[str], p: Dict[str, Any]) -> str:
    e = html.escape
    trs = "".join(
        f"<tr><td>{e(r['check'])}</td><td class='{e(r['before'])}'>{e(r['before'])}</td>"
        f"<td class='{e(r['after'])}'>{e(r['after'])}</td><td>{e(r['change'])}</td></tr>"
        for r in rs)
    ch = "".join(f"<li><code>{e(str(c.get('path_or_record')))}</code> "
                 f"({e(str(c.get('kind')))})</li>" for c in changes) or "<li>none</li>"
    gates = "".join(f"<li>{e(g)}</li>" for g in gl) or "<li>none</li>"
    after = f" &middot; After: {pa}/{len(rs)} passing" if has_after else ""
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{e(title)}</title><style>"
        ":root{--bg:#fff;--fg:#111;--pass:#0a7d33;--fail:#b3261e;--neutral:#666}"
        "@media (prefers-color-scheme:dark){:root{--bg:#111;--fg:#eee;--pass:#5fd38a;"
        "--fail:#ff8a80;--neutral:#aaa}}"
        "body{background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif;"
        "max-width:900px;margin:0 auto;padding:16px}"
        "table{border-collapse:collapse;width:100%}td,th{padding:4px 8px;"
        "border-bottom:1px solid #8884;text-align:left}.pass{color:var(--pass)}"
        ".fail{color:var(--fail)}.neutral{color:var(--neutral)}</style></head><body>"
        f"<h1>{e(title)}</h1><p>Before: {pb}/{len(rs)} passing{after}</p>"
        "<table><thead><tr><th>Check</th><th>Before</th><th>After</th><th></th></tr>"
        f"</thead><tbody>{trs}</tbody></table>"
        f"<h2>Plan {e(str(p.get('id', '')))}</h2><ul>{ch}</ul>"
        f"<h2>Gated (owner decision)</h2><ul>{gates}</ul></body></html>\n")
