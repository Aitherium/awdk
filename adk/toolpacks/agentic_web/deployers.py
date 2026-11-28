"""Deploy a SiteProfile's artifacts to a target: plan first, apply second.

``plan(profile, target)`` computes every change (before, after, unified diff) and
the hard gates it touches, and writes NOTHING. ``apply(plan, ...)`` executes the
reversible changes and enforces the gates (see :mod:`gates`).

Targets (``target`` is a name or a dict with ``type`` plus options):

* ``static_dir``    ``{"root": dir}``: write files under a directory.
* ``pages_repo_pr`` ``{"repo": dir, "subdir": "", "base": "main"}``: commit on a NEW
  branch and open a pull request through the injected ``git``; never pushes the
  default branch.
* ``veil_public``   same as ``pages_repo_pr`` with ``subdir`` naming the web app's
  public directory; without ``git`` it behaves like ``static_dir``.
* ``cf_worker``     ``{"name", "zone"}``: one Worker that serves the generated
  documents with the right Content-Type and passes everything else through.
* ``cf_dns``        ``{"zone"}``: DNS-AID SVCB/HTTPS records. DNSSEC and the
  registrar DS are gated instructions, never API calls.

Cloudflare is reached only through injected ``cf_*`` callables
(``cf_dns_list``, ``cf_dns_upsert``, ``cf_worker_routes``, ``cf_worker_deploy``);
credentials are vault NAMES resolved by whoever built that ``cf`` object.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import gates as _gates
from .generators import Artifact, generate_all
from .profile import SiteProfile, coerce_profile

TARGETS = ("static_dir", "pages_repo_pr", "veil_public", "cf_worker", "cf_dns")
_TEMPLATE = Path(__file__).resolve().parent.parent / "agent_ready" / "edge_worker.js"


@dataclass
class Plan:
    id: str
    target: Dict[str, Any]
    domain: str
    changes: List[Dict[str, Any]] = field(default_factory=list)
    gates: List[Dict[str, Any]] = field(default_factory=list)
    worker_script: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Plan":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})  # type: ignore

    @property
    def gated(self) -> bool:
        return bool(self.gates)


def _norm_target(target: Any) -> Dict[str, Any]:
    t = dict(target) if isinstance(target, dict) else {"type": str(target)}
    if t.get("type") not in TARGETS:
        raise ValueError(f"unknown target {t.get('type')!r}; one of {TARGETS}")
    return t


def _diff(before: Optional[str], after: Optional[str], name: str) -> str:
    return "".join(difflib.unified_diff(
        (before or "").splitlines(keepends=True), (after or "").splitlines(keepends=True),
        fromfile=f"a{name}" if before is not None else "/dev/null",
        tofile=f"b{name}" if after is not None else "/dev/null"))


def _text(b: bytes) -> str:
    return b.decode("utf-8", "replace")


def _cf(cf: Any, name: str):
    fn = cf.get(name) if isinstance(cf, dict) else getattr(cf, name, None)
    if not callable(fn):
        raise ValueError(f"cf object has no {name}()")
    return fn


def _file_artifacts(arts: Dict[str, Artifact]) -> List[Artifact]:
    return [a for a in arts.values() if a.kind == "file"]


def _rel(path: str, subdir: str = "") -> str:
    rel = path.lstrip("/")
    return f"{subdir.strip('/')}/{rel}" if subdir.strip("/") else rel


def _file_changes(profile: SiteProfile, t: Dict[str, Any], arts: Dict[str, Artifact],
                  current: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    root = t.get("root") or t.get("repo")
    subdir = t.get("subdir", "")
    out = []
    for a in _file_artifacts(arts):
        rel = _rel(a.path, subdir)
        if current is not None:
            before = current.get(a.path, current.get(rel))
            before = _text(before) if isinstance(before, bytes) else before
        elif root and (Path(root) / rel).is_file():
            before = (Path(root) / rel).read_text(encoding="utf-8", errors="replace")
        else:
            before = None
        after = _text(a.content)
        if before == after:
            continue
        out.append({"target": t["type"], "path_or_record": a.path, "file": rel,
                    "before": before, "after": after, "diff": _diff(before, after, a.path),
                    "content_type": a.content_type, "kind": "file", "check": a.check,
                    "domain": profile.domain})
    return out


def _template_content_types() -> Dict[str, str]:
    try:
        src = _TEMPLATE.read_text(encoding="utf-8")
    except OSError:
        return {}
    m = re.search(r"CONTENT_TYPES\s*=\s*\{(.*?)\};", src, re.S)
    return dict(re.findall(r"'([^']+)'\s*:\s*'([^']+)'", m.group(1))) if m else {}


def worker_script(arts: Dict[str, Artifact]) -> str:
    """A Worker serving each document with its Content-Type; anything else passes through."""
    docs = {a.path: {"ct": a.content_type, "body": _text(a.content)}
            for a in _file_artifacts(arts)}
    types = _template_content_types()
    types.update({p: d["ct"] for p, d in docs.items()})
    return (
        "// Generated by adk agentic_web. Serves agent-discovery documents; every other\n"
        "// request is a passthrough, and any error falls back to passthrough.\n"
        f"export const DOCS = {json.dumps(docs, indent=1)};\n"
        f"export const CONTENT_TYPES = {json.dumps(types, indent=1)};\n"
        "export default {\n"
        "  async fetch(request) {\n"
        "    try {\n"
        "      const path = new URL(request.url).pathname;\n"
        "      const doc = DOCS[path];\n"
        "      if (doc && (request.method === 'GET' || request.method === 'HEAD')) {\n"
        "        return new Response(request.method === 'HEAD' ? null : doc.body, {\n"
        "          headers: { 'content-type': doc.ct, 'access-control-allow-origin': '*',\n"
        "                     'cache-control': 'public, max-age=300' } });\n"
        "      }\n"
        "      const res = await fetch(request);\n"
        "      if (CONTENT_TYPES[path] && res.ok) {\n"
        "        const h = new Headers(res.headers);\n"
        "        h.set('content-type', CONTENT_TYPES[path]);\n"
        "        return new Response(res.body, { status: res.status, headers: h });\n"
        "      }\n"
        "      return res;\n"
        "    } catch (err) {\n"
        "      return fetch(request);\n"
        "    }\n"
        "  },\n"
        "};\n")


def _routes(profile: SiteProfile, arts: Dict[str, Artifact]) -> List[str]:
    host = re.sub(r"^https?://", "", profile.apex).rstrip("/")
    return sorted({f"{host}{a.path}" for a in _file_artifacts(arts)})


def _worker_changes(profile: SiteProfile, t: Dict[str, Any], arts: Dict[str, Artifact],
                    cf: Any, current: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    owners: Dict[str, str] = {}
    if current is not None:
        owners = dict(current.get("routes") or {})
    elif cf is not None:
        res = _cf(cf, "cf_worker_routes")(zone=t.get("zone") or profile.domain)
        owners = {r.get("pattern"): r.get("worker") for r in (res.get("routes") or [])}
    name = t.get("name") or "agentic-web-" + profile.domain.replace(".", "-")
    out = []
    for pattern in _routes(profile, arts):
        before = owners.get(pattern)
        if before == name:
            continue
        out.append({"target": "cf_worker", "path_or_record": f"route:{pattern}",
                    "before": before, "after": name, "diff": f"- {before}\n+ {name}\n",
                    "kind": "route", "domain": profile.domain,
                    "conflict": bool(before) and before != name})
    return out


def _dns_changes(profile: SiteProfile, t: Dict[str, Any], arts: Dict[str, Artifact],
                 cf: Any, current: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    dns = [a for a in arts.values() if a.kind == "dns"]
    if not dns:
        return []
    existing: Dict[str, str] = {}
    if current is not None:
        existing = dict(current.get("records") or {})
    elif cf is not None:
        res = _cf(cf, "cf_dns_list")(zone=t.get("zone") or profile.domain)
        for r in res.get("records") or []:
            existing[f"{r.get('type')} {str(r.get('name', '')).rstrip('.')}."] = \
                str(r.get("content") or "")
    out = []
    for r in dns[0].records:
        key = f"{r['type']} {r['name']}"
        before = existing.get(key)
        if before == r["data"]:
            continue
        out.append({"target": "cf_dns", "path_or_record": key, "record": r,
                    "before": before, "after": r["data"],
                    "diff": (f"- {key} {before}\n" if before else "") + f"+ {key} {r['data']}\n",
                    "kind": "dns", "domain": profile.domain})
    if not t.get("dnssec_validated"):
        for kind in (_gates.DNSSEC_ENABLE, _gates.REGISTRAR_DS):
            prefix = "dnssec" if kind == _gates.DNSSEC_ENABLE else "ds"
            out.append({"target": "cf_dns", "path_or_record": f"{prefix}:{profile.domain}",
                        "before": None, "after": "enabled",
                        "diff": _gates.INSTRUCTIONS[kind], "kind": kind,
                        "domain": profile.domain})
    return out


def plan(profile: Any, target: Any, current: Optional[Dict[str, Any]] = None,
         cf: Any = None, artifacts: Optional[Dict[str, Artifact]] = None) -> Plan:
    """Compute the changes and gates for one target. Writes nothing."""
    prof = coerce_profile(profile)
    t = _norm_target(target)
    arts = artifacts if artifacts is not None else generate_all(prof)
    kind = t["type"]
    script = ""
    if kind in ("static_dir", "pages_repo_pr", "veil_public"):
        changes = _file_changes(prof, t, arts, current)
    elif kind == "cf_worker":
        changes = _worker_changes(prof, t, arts, cf, current)
        script = worker_script(arts)
    else:
        changes = _dns_changes(prof, t, arts, cf, current)
    if prof.customer:
        for c in changes:
            c.setdefault("meta", {})["customer"] = True
    found: Dict[str, Dict[str, Any]] = {}
    for c in changes:
        g = _gates.classify(c)
        c["gate"] = g
        if g:
            found.setdefault(g, {"kind": g, "changes": [], "summary": ""})["changes"].append(
                c["path_or_record"])
    for g in found.values():
        g["summary"] = f"{prof.domain}: {len(g['changes'])} change(s) via {kind}"
    digest = hashlib.sha256(json.dumps([t, changes], sort_keys=True, default=str)
                            .encode()).hexdigest()[:16]
    return Plan(id=f"aw-{digest}", target=t, domain=prof.domain, changes=changes,
                gates=list(found.values()), worker_script=script)


# ---------------------------------------------------------------- persistence
def _state_dir() -> Path:
    d = Path(os.environ.get("AGENTIC_WEB_STATE") or Path.home() / ".aither" / "agentic_web")
    (d / "plans").mkdir(parents=True, exist_ok=True)
    return d / "plans"


def save_plan(p: Plan) -> str:
    path = _state_dir() / f"{p.id}.json"
    path.write_text(json.dumps(p.to_dict(), indent=2, default=str), encoding="utf-8")
    return str(path)


def load_plan(plan_id: str) -> Plan:
    if not re.match(r"^aw-[0-9a-f]{16}$", plan_id or ""):
        raise ValueError(f"not a plan id: {plan_id!r}")
    return Plan.from_dict(json.loads((_state_dir() / f"{plan_id}.json").read_text("utf-8")))


# ---------------------------------------------------------------- apply
class SubprocessGit:
    """The real ``git`` for pages_repo_pr: git + gh CLIs in one checkout."""

    def __init__(self, repo: str):
        self.repo = repo

    def _run(self, *args: str) -> str:
        kw: Dict[str, Any] = {}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run(list(args), cwd=self.repo, capture_output=True, text=True,
                           encoding="utf-8", check=True, **kw)
        return r.stdout.strip()

    def default_branch(self) -> str:
        ref = self._run("git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        return ref.split("/", 1)[-1]

    def create_branch(self, name: str, base: str) -> None:
        self._run("git", "fetch", "origin", base)
        self._run("git", "checkout", "-b", name, f"origin/{base}")

    def write_file(self, rel: str, data: bytes) -> None:
        p = Path(self.repo) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def commit(self, message: str, paths: List[str]) -> None:
        self._run("git", "add", "--", *paths)
        self._run("git", "commit", "-m", message, "--", *paths)

    def push(self, branch: str) -> None:
        self._run("git", "push", "-u", "origin", branch)

    def open_pr(self, head: str, base: str, title: str, body: str) -> str:
        return self._run("gh", "pr", "create", "--head", head, "--base", base,
                         "--title", title, "--body", body)


def _enforce(p: Plan, decision_id: str, decisions: Any) -> Dict[str, Any]:
    cards, instructions = [], []
    for g in p.gates:
        kind = g["kind"]
        if kind in _gates.NEVER_EXECUTE:
            cards.append(_gates.raise_card(kind, g["summary"], http=decisions))
            instructions.append({"kind": kind, "instructions": _gates.INSTRUCTIONS[kind]})
            continue
        if not _gates.decision_approved(decision_id or "", decisions):
            card = _gates.raise_card(kind, g["summary"], http=decisions) \
                if not decision_id else {}
            raise _gates.GateRequired(kind, g["summary"], card)
    return {"cards": cards, "instructions": instructions}


def apply(plan_obj: Any, decision_id: Optional[str] = None, cf: Any = None, git: Any = None,
          decisions: Any = None) -> Dict[str, Any]:
    """Execute a plan's reversible changes. Raises GateRequired on an unapproved gate."""
    p = plan_obj if isinstance(plan_obj, Plan) else (
        load_plan(plan_obj) if isinstance(plan_obj, str) else Plan.from_dict(plan_obj))
    gate_out = _enforce(p, decision_id or "", decisions)
    run = [c for c in p.changes if c.get("kind") not in _gates.NEVER_EXECUTE]
    t = p.target
    kind = t["type"]
    result: Dict[str, Any] = {"plan_id": p.id, "target": kind, "applied": [], **gate_out}
    if not run:
        return result
    if kind in ("pages_repo_pr", "veil_public") and git is not None:
        result.update(_apply_pr(p, run, git))
    elif kind in ("static_dir", "veil_public"):
        root = t.get("root")
        if not root:
            raise ValueError(f"{kind} needs target.root")
        for c in run:
            dest = Path(root) / c["file"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(c["after"], encoding="utf-8", newline="\n")
            result["applied"].append(c["path_or_record"])
    elif kind == "pages_repo_pr":
        raise ValueError("pages_repo_pr needs a git object")
    elif kind == "cf_worker":
        if cf is None:
            raise ValueError("cf_worker needs a cf object")
        conflicts = [c["path_or_record"] for c in run if c.get("conflict")]
        if conflicts:
            raise ValueError(f"routes owned by another Worker: {conflicts}")
        name = t.get("name") or "agentic-web-" + p.domain.replace(".", "-")
        out_dir = Path(t.get("out_dir") or tempfile.mkdtemp(prefix="agentic-web-"))
        out_dir.mkdir(parents=True, exist_ok=True)
        script = out_dir / f"{name}.js"
        script.write_text(p.worker_script, encoding="utf-8", newline="\n")
        routes = ",".join(c["path_or_record"].split(":", 1)[1] for c in run)
        result["deploy"] = _cf(cf, "cf_worker_deploy")(name=name, script_path=str(script),
                                                       routes=routes)
        result["applied"] = [c["path_or_record"] for c in run]
    elif kind == "cf_dns":
        if cf is None:
            raise ValueError("cf_dns needs a cf object")
        upsert = _cf(cf, "cf_dns_upsert")
        for c in run:
            r = c["record"]
            res = upsert(name=r["name"].rstrip("."), type=r["type"], content=r["data"],
                         proxied=False, zone=t.get("zone") or p.domain)
            result.setdefault("responses", []).append(res)
            result["applied"].append(c["path_or_record"])
    return result


def _apply_pr(p: Plan, run: List[Dict[str, Any]], git: Any) -> Dict[str, Any]:
    t = p.target
    default = git.default_branch()
    base = t.get("base") or default
    branch = t.get("branch") or f"agentic-web/{p.id}"
    if branch in (default, base):
        raise ValueError(f"refusing to push to {branch!r}: changes land on a new branch")
    git.create_branch(branch, base)
    paths = []
    for c in run:
        git.write_file(c["file"], c["after"].encode("utf-8"))
        paths.append(c["file"])
    git.commit(f"agentic-web: publish {len(paths)} agent-discovery document(s) for "
               f"{p.domain}", paths)
    git.push(branch)
    body = "\n".join(f"- `{c['path_or_record']}` ({c.get('check') or c['kind']})" for c in run)
    url = git.open_pr(branch, base, f"agentic-web: agent-discovery documents for {p.domain}",
                      f"Plan `{p.id}`.\n\n{body}\n")
    return {"applied": [c["path_or_record"] for c in run], "branch": branch, "pr": url}
