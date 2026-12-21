"""Discovery sources. Each returns ``(cards, receipt)`` and never raises.

A receipt is ``{"ok": bool, "count": int, "error": str, "ms": int, "sig": str}``.
``ok`` False with an ``error`` is how a dead source shows up: the index records it and
``adk discover check`` (CD004) reports it, so a source that silently returns nothing is
distinguishable from one that genuinely has nothing.

``sig`` is a cheap fingerprint (file count and newest mtime of what the source read),
recorded so a stale index can be explained. File sources cost milliseconds and are
re-read on every build; network and probe sources are reused until their
``NETWORK_TTL_S`` runs out, unless the previous run failed.

Sources are split into two PARTS:

* ``user`` -- the same for every working directory: ``~/.claude`` skills and agents,
  Claude Code plugins, aw* CLIs, user packs, the pack catalog, gateway tools and agents.
* ``cwd`` -- depends on the directory: ``<cwd>/.claude`` skills/commands/agents, a
  checkout's ``awskills/skills`` and ``awpack/packs``, and the ``lanes:`` of its
  credential recipes (jobs that need no new secret).
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from adk.discovery import clis, scope

_DEFAULT_GATEWAY_URL = "http://127.0.0.1:8182"
CLOUD_GATEWAY_URL = "https://mcp.aitherium.com"
GATEWAY_URL = os.environ.get("AITHER_GATEWAY_URL", _DEFAULT_GATEWAY_URL).rstrip("/")
NET_TIMEOUT = 8.0
ONE_LINE = 200

Card = dict
Receipt = dict
SourceFn = Callable[..., "tuple[list, dict]"]


def _home() -> Path:
    return Path(os.environ.get("AITHER_HOME_OVERRIDE", "") or Path.home())


def _receipt(ok: bool, count: int, t0: float, error: str = "", sig: str = "",
             **extra: Any) -> Receipt:
    rec = {"ok": ok, "count": count, "error": error, "ms": int((time.monotonic() - t0) * 1000),
           "sig": sig}
    rec.update(extra)
    return rec


def _sig(paths: list) -> str:
    newest = 0.0
    n = 0
    for p in paths:
        try:
            st = Path(p).stat()
        except OSError:
            continue
        n += 1
        newest = max(newest, st.st_mtime)
    return f"{n}:{newest:.0f}"


def _one_line(text: str) -> str:
    return " ".join(str(text or "").split())[:ONE_LINE]


def _card(domain: str, name: str, one_line: str, source: str, hosting: str,
          how: str, **extra: Any) -> Card:
    card = {"domain": domain, "name": name, "one_line": _one_line(one_line),
            "source": source, "hosting": hosting, "how_to_invoke": how,
            "tags": [], "license": "", "license_flag": ""}
    card.update(extra)
    return card


def _read_frontmatter(path: Path) -> "tuple[dict, str]":
    from adk.harnesses.skills_local import split_frontmatter
    try:
        return split_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return {}, ""


def _describe(meta: dict, body: str) -> str:
    if meta.get("description"):
        return meta["description"]
    for line in body.splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line
    return ""


def _yaml(path: Path) -> Any:
    try:
        import yaml  # awdk depends on PyYAML
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("PyYAML missing") from exc
    return yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))


# ── skills ──────────────────────────────────────────────────────────────────

def _skill_cards(root: Path, source: str, prefix: str = "") -> list:
    cards: list = []
    for md in sorted((root / "skills").glob("*/SKILL.md")):
        meta, body = _read_frontmatter(md)
        name = prefix + (meta.get("name") or md.parent.name)
        cards.append(_card("skills", name, _describe(meta, body), source, "local",
                           f"Skill tool: {name}", path=str(md)))
    for md in sorted((root / "commands").glob("*.md")):
        meta, body = _read_frontmatter(md)
        name = prefix + md.stem
        cards.append(_card("skills", name, _describe(meta, body), source, "local",
                           f"/{name}", kind="command", path=str(md)))
    return cards


def _skill_files(root: Path) -> list:
    return list((root / "skills").glob("*/SKILL.md")) + list((root / "commands").glob("*.md"))


def cwd_skills(cwd: Path) -> "tuple[list, dict]":
    t0 = time.monotonic()
    root = cwd / ".claude"
    files = _skill_files(root)
    try:
        cards = _skill_cards(root, "project-skill")
    except Exception as exc:  # noqa: BLE001
        return [], _receipt(False, 0, t0, f"{type(exc).__name__}: {exc}")
    return cards, _receipt(True, len(cards), t0, sig=_sig(files))


def user_skills(_cwd: Path = Path(".")) -> "tuple[list, dict]":
    t0 = time.monotonic()
    root = _home() / ".claude"
    files = _skill_files(root)
    try:
        cards = _skill_cards(root, "user-skill")
    except Exception as exc:  # noqa: BLE001
        return [], _receipt(False, 0, t0, f"{type(exc).__name__}: {exc}")
    return cards, _receipt(True, len(cards), t0, sig=_sig(files))


def _plugin_roots(cwd: Path) -> list:
    """(plugin name, install path) for every plugin installed for this user or cwd.

    ``installed_plugins.json`` names the ONE version in use; globbing the cache would
    also return every superseded version still on disk.
    """
    base = _home() / ".claude" / "plugins"
    out: list = []
    try:
        doc = json.loads((base / "installed_plugins.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = None
    plugins = (doc or {}).get("plugins") if isinstance(doc, dict) else None
    if isinstance(plugins, dict):
        here = str(cwd.resolve()).lower()
        for key, installs in plugins.items():
            for inst in installs if isinstance(installs, list) else []:
                if not isinstance(inst, dict) or not inst.get("installPath"):
                    continue
                proj = str(inst.get("projectPath") or "")
                if inst.get("scope") == "project" and proj.lower() != here:
                    continue
                out.append((key.split("@", 1)[0], Path(inst["installPath"])))
        return out
    # No registry: newest version directory of each cached plugin.
    for plugin_dir in sorted((base / "cache").glob("*/*")):
        versions = sorted((v for v in plugin_dir.iterdir() if v.is_dir()),
                          key=lambda v: v.stat().st_mtime)
        if versions:
            out.append((plugin_dir.name, versions[-1]))
    return out


def plugin_skills(cwd: Path) -> "tuple[list, dict]":
    t0 = time.monotonic()
    try:
        roots = _plugin_roots(cwd)
        cards: list = []
        files: list = [_home() / ".claude" / "plugins" / "installed_plugins.json"]
        for name, root in roots:
            files += _skill_files(root)
            cards += _skill_cards(root, "plugin-skill", prefix=f"{name}:")
    except Exception as exc:  # noqa: BLE001
        return [], _receipt(False, 0, t0, f"{type(exc).__name__}: {exc}")
    return cards, _receipt(True, len(cards), t0, sig=_sig(files), plugins=len(roots))


def awskills(cwd: Path) -> "tuple[list, dict]":
    """A checkout's ``awskills/skills/*.md`` -- the skill sources the plugin is built from."""
    t0 = time.monotonic()
    d = cwd / "awskills" / "skills"
    if not d.is_dir():
        return [], _receipt(True, 0, t0, sig="absent")
    files = sorted(d.glob("*.md"))
    cards: list = []
    for md in files:
        if md.name.lower() == "readme.md":
            continue
        meta, body = _read_frontmatter(md)
        name = meta.get("name") or md.stem
        cards.append(_card("skills", name, _describe(meta, body), "awskills", "local",
                           f"Skill tool: awsh:{name} (awskills source)", path=str(md)))
    return cards, _receipt(True, len(cards), t0, sig=_sig(files))


# ── agents ──────────────────────────────────────────────────────────────────

def _agent_cards(d: Path, source: str) -> "tuple[list, list]":
    files = sorted(p for p in d.glob("*.md") if p.name.lower() != "readme.md")
    cards = []
    for md in files:
        meta, body = _read_frontmatter(md)
        name = meta.get("name") or md.stem
        cards.append(_card("agents", name, _describe(meta, body), source, "local",
                           f"Task(subagent_type={name!r})", path=str(md)))
    return cards, files


def cwd_agents(cwd: Path) -> "tuple[list, dict]":
    t0 = time.monotonic()
    cards, files = _agent_cards(cwd / ".claude" / "agents", "project-agent")
    return cards, _receipt(True, len(cards), t0, sig=_sig(files))


def user_agents(_cwd: Path = Path(".")) -> "tuple[list, dict]":
    t0 = time.monotonic()
    cards, files = _agent_cards(_home() / ".claude" / "agents", "user-agent")
    return cards, _receipt(True, len(cards), t0, sig=_sig(files))


# ── aw* CLIs ────────────────────────────────────────────────────────────────

def cli_tools(_cwd: Path = Path("."), probe: Optional[clis.ProbeFn] = None) -> "tuple[list, dict]":
    """One tools card per WORKING aw* CLI; the broken ones are in the receipt."""
    t0 = time.monotonic()
    results = clis.probe_all(probe or clis.static_probe)
    cards = []
    broken = {}
    for name, (status, detail) in results.items():
        if status != clis.OK:
            broken[name] = detail
            continue
        cards.append(_card("tools", name, clis.TOOL_PURPOSE.get(name, name), "cli", "local",
                           clis.TOOL_VERBS[name], tags=["cli"]))
    return cards, _receipt(True, len(cards), t0, sig="probe", broken=broken)


# ── lanes: jobs that need NO new secret ─────────────────────────────────────

def credential_lanes(cwd: Path) -> "tuple[list, dict]":
    """The credential recipes file's ``lanes:``: what to do instead of asking for a secret.

    An agent about to ask the owner for a token searches first; a lane card ("mirror
    a model -> awrtifact mirror on the gh login") is the answer that needs no ask.
    No recipes file here is an empty source, not a dead one.
    """
    t0 = time.monotonic()
    try:
        from adk.decisions import recipes
    except ImportError as exc:
        return [], _receipt(False, 0, t0, f"ImportError: {exc}")
    path = recipes.recipes_path(start=cwd)
    if path is None or not path.is_file():
        return [], _receipt(True, 0, t0, sig="absent")
    try:
        lanes = recipes.load_lanes(path)
    except recipes.RecipeError as exc:
        return [], _receipt(False, 0, t0, str(exc)[:200], sig=_sig([path]))
    cards: list = []
    for lane_id, lane in sorted(lanes.items()):
        words = [str(w) for group in lane.get("intent") or [] if isinstance(group, list)
                 for w in group]
        cards.append(_card("lanes", lane_id, recipes.lane_line(lane), "credential-lanes",
                           "local", str(lane.get("use") or ""), tags=words[:24],
                           path=str(path)))
    return cards, _receipt(True, len(cards), t0, sig=_sig([path]))


# ── packs ───────────────────────────────────────────────────────────────────

def awpack_shelf(cwd: Path) -> "tuple[list, dict]":
    t0 = time.monotonic()
    d = cwd / "awpack" / "packs"
    if not d.is_dir():
        return [], _receipt(True, 0, t0, sig="absent")
    files = sorted(d.glob("*/pack.yaml"))
    cards: list = []
    errors = []
    for py in files:
        try:
            doc = _yaml(py) or {}
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{py.parent.name}: {type(exc).__name__}")
            continue
        name = str(doc.get("name") or doc.get("id") or py.parent.name)
        lic = str(doc.get("license") or "")
        cards.append(_card("packs", name, str(doc.get("description") or doc.get("summary") or ""),
                           "awpack", "local", f"awpack install {name}",
                           tags=[str(t) for t in doc.get("tags") or []][:8],
                           license=lic, license_flag=scope.license_flag(lic),
                           min_tier=str(doc.get("min_tier") or "")))
    return cards, _receipt(not errors or bool(cards), len(cards), t0, "; ".join(errors),
                           sig=_sig(files))


def toolpacks(_cwd: Path = Path(".")) -> "tuple[list, dict]":
    """awdk toolpacks; a pack that fails its entitlement check is marked not entitled."""
    t0 = time.monotonic()
    try:
        from adk.tool_pack_loader import ToolPackLoader
        loader = ToolPackLoader(enforce_entitlements=False)
        manifests = loader.discover()
        files = [m.path for m in manifests.values()]
        cards = []
        for m in manifests.values():
            if m.deprecated:
                continue
            try:
                entitled, _why = loader.check_license(m)
            except Exception:  # noqa: BLE001 - cannot judge = not entitled (fail closed)
                entitled = False
            cards.append(_card("packs", m.id, m.description or m.name, "toolpack", "local",
                               f"adk pack enable {m.id}", tags=list(m.tags)[:8],
                               entitled=bool(entitled), min_tier=m.min_tier or "",
                               mcp_tools=list(m.mcp_tools)[:12]))
    except Exception as exc:  # noqa: BLE001
        return [], _receipt(False, 0, t0, f"{type(exc).__name__}: {exc}")
    return cards, _receipt(True, len(cards), t0, sig=_sig(files))


def brain_packs(_cwd: Path = Path(".")) -> "tuple[list, dict]":
    t0 = time.monotonic()
    try:
        from adk.pack_discovery import list_available_packs
        packs = list_available_packs()
    except Exception as exc:  # noqa: BLE001
        return [], _receipt(False, 0, t0, f"{type(exc).__name__}: {exc}")
    cards = [_card("packs", str(p.get("name")), str(p.get("description") or p.get("source") or
                                                   "brain pack"),
                   "brain-pack", "local", f"AGENT_BRAIN_PACK={p.get('dir')} adk-workspace")
             for p in packs if p.get("name")]
    return cards, _receipt(True, len(cards), t0, sig=f"{len(cards)}")


def catalog_source(_cwd: Path = Path(".")) -> "tuple[list, dict]":
    """The unified catalog (`adk.catalog`): packs, apps, brain packs, awpacks, agents.

    This is the LOCAL reader over files on disk, so a card here is entitled to
    say ``hosting: local`` and to omit ``fetched_for`` -- the source name
    ``catalog-local`` is deliberately NOT in ``CALLER_SCOPED_SOURCES`` so an
    anonymous session still sees what is installed beside it. The price tier is
    carried as ``min_tier`` in the scope ladder's spelling, so the scope filter
    refuses a paid card to a free caller instead of this source guessing.
    """
    t0 = time.monotonic()
    try:
        from adk.catalog import _SCOPE_TIER, load_catalog
        items = load_catalog()
    except Exception as exc:  # noqa: BLE001
        return [], _receipt(False, 0, t0, f"{type(exc).__name__}: {exc}")
    domain_of = {"agent_pack": "packs", "skill_pack": "skills", "tool_pack": "tools",
                 "mcp_pack": "tools", "application": "packs", "bundle": "packs",
                 "brain_pack": "packs", "awpack": "packs", "company": "packs",
                 "agent": "agents", "extension": "tools", "plugin": "tools"}
    cards: list = []
    for item in items:
        domain = domain_of.get(item["kind"])
        if domain is None:
            continue
        if item.get("status") in ("blocked", "internal"):
            continue
        tier = (item.get("pricing") or {}).get("tier") or "free"
        min_tier = _SCOPE_TIER.get(str(tier).lower(), "enterprise")
        lic = ((item.get("trust") or {}).get("license")) or ""
        text = item.get("what_it_does") or item.get("summary") or ""
        if item.get("blockers"):
            text = f"{text} ({item['blockers'][0]})"
        # Name by ID, not display name: `pack_catalog` and `toolpacks` already key
        # on the id, and `index._dedupe` compares (domain, name) -- using the
        # display name here would list every pack twice under two spellings.
        short = str(item["id"]).split(":", 1)[-1]
        cards.append(_card(domain, short, text, "catalog-local", "local",
                           (item.get("install") or {}).get("command")
                           or f"adk catalog get {item['id']}",
                           tags=[str(t) for t in item.get("tags") or []][:8],
                           catalog_id=item["id"], kind=item["kind"],
                           display_name=str(item["name"]),
                           min_tier="" if min_tier == "free" else min_tier,
                           license=lic, license_flag=scope.license_flag(lic)))
    return cards, _receipt(True, len(cards), t0, sig=f"catalog:{len(cards)}")


def pack_catalog(_cwd: Path = Path("."), fetch: Optional[Callable] = None) -> "tuple[list, dict]":
    """The pack catalog: a hosted catalog (``AITHER_CATALOG_URL``) when one is
    configured and answers, else the catalog snapshot bundled in the wheel. Packs are
    installed from a hosted marketplace, so every catalog card is ``hosting: hosted``."""
    t0 = time.monotonic()
    packs: list = []
    origin = "bundled"
    url = os.environ.get("AITHER_CATALOG_URL", "").rstrip("/")
    if url:
        try:
            doc = (fetch or _get_json)(f"{url}/api/v1/catalog/packs", bearer=_bearer())
            packs = list((doc or {}).get("packs") or [])
            origin = url
        except Exception:  # noqa: BLE001 - fall through to the bundled snapshot
            packs = []
    if not packs:
        try:
            bundled = Path(__file__).resolve().parents[1] / "data" / "packs_catalog.json"
            packs = json.loads(bundled.read_text(encoding="utf-8")).get("packs", [])
        except (OSError, ValueError) as exc:
            return [], _receipt(False, 0, t0, f"no catalog: {exc}")
    cards = []
    for p in packs:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        lic = str(p.get("license") or "")
        cards.append(_card("packs", str(p["id"]),
                           f"{p.get('name') or ''}: {p.get('description') or ''}", "catalog",
                           "hosted", f"adk pack install {p['id']}",
                           tags=[str(t) for t in p.get("tags") or []][:8],
                           min_tier=str(p.get("tier") or ""), license=lic,
                           license_flag=scope.license_flag(lic)))
    return cards, _receipt(True, len(cards), t0, sig=f"{origin}:{len(cards)}", origin=origin)


# ── gateway ─────────────────────────────────────────────────────────────────

def _read_json_dict(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _extract_auth_profile(doc: dict) -> dict:
    """Return the active non-local profile dict from ``auth.json``, or flat ``doc``."""
    profiles = doc.get("profiles")
    if isinstance(profiles, dict):
        active = str(doc.get("active_profile") or "").strip()
        if active and active != "local" and isinstance(profiles.get(active), dict):
            return profiles[active]
        if not active or active == "local":
            non_local = [
                p for k, p in profiles.items()
                if k != "local" and isinstance(p, dict)
            ]
            if len(non_local) == 1:
                return non_local[0]
        return {}
    return doc


def _normalize_gateway_url(raw: str) -> str:
    url = str(raw or "").strip().rstrip("/")
    if not url:
        return ""
    changed = True
    while changed:
        changed = False
        for suffix in ("/mcp", "/v1"):
            if url.endswith(suffix):
                url = url[: -len(suffix)].rstrip("/")
                changed = True
    return url


def _is_local_agent_daemon_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.port == 10001


def _local_gateway_listening(host: str = "127.0.0.1", port: int = 8182, timeout: float = 0.15) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _gateway_url() -> str:
    """Resolve the active MCP gateway root URL cleanly without hitting :10001."""
    env = (
        os.environ.get("AITHER_GATEWAY_URL", "").strip()
        or os.environ.get("AITHER_MCP_GATEWAY_URL", "").strip()
    )
    if env:
        return _normalize_gateway_url(env)
    if GATEWAY_URL != _DEFAULT_GATEWAY_URL:
        return _normalize_gateway_url(GATEWAY_URL)
    if not os.environ.get("AITHER_HOME_OVERRIDE", "").strip() and _local_gateway_listening():
        return _DEFAULT_GATEWAY_URL

    cfg = _read_json_dict(_home() / ".aither" / "config.json")
    for key in ("gateway_api_url", "mcp_url", "api_url"):
        cand = _normalize_gateway_url(str(cfg.get(key) or ""))
        if cand.startswith(("http://", "https://")) and not _is_local_agent_daemon_url(cand):
            return cand

    auth_doc = _read_json_dict(_home() / ".aither" / "auth.json")
    profile = _extract_auth_profile(auth_doc)
    for container in (profile, auth_doc):
        if not isinstance(container, dict):
            continue
        for key in ("gateway_api_url", "mcp_url", "api_url", "base_url"):
            cand = _normalize_gateway_url(str(container.get(key) or ""))
            if cand.startswith(("http://", "https://")) and not _is_local_agent_daemon_url(cand):
                return cand

    return CLOUD_GATEWAY_URL


def _usable_bearer_value(raw: Any) -> str:
    tok = str(raw or "").strip()
    if not tok or tok.startswith("aither_root_local"):
        return ""
    return tok


def _profile_expired(profile: dict) -> bool:
    exp_raw = profile.get("expires_at")
    if exp_raw in (None, ""):
        return False
    try:
        from adk.credentials import _now, _parse_time
        exp = _parse_time(exp_raw)
        return exp is not None and exp <= _now()
    except Exception:  # noqa: BLE001
        return False


def _bearer() -> str:
    env = _usable_bearer_value(os.environ.get("AITHER_SESSION_BEARER", ""))
    if env:
        return env

    home = _home()
    auth_path = home / ".aither" / "auth.json"
    bearer_path = home / ".aither" / "session-bearer"

    try:
        from adk.credentials import user_bearer
        tok = _usable_bearer_value(user_bearer(auth_path=auth_path, bearer_path=bearer_path, refresh=False))
        if tok:
            return tok
    except Exception:  # noqa: BLE001
        pass

    auth_doc = _read_json_dict(auth_path)
    profile = _extract_auth_profile(auth_doc)
    if profile and not _profile_expired(profile):
        for key in ("access_token", "token", "api_key"):
            tok = _usable_bearer_value(profile.get(key))
            if tok:
                return tok

    cfg = _read_json_dict(home / ".aither" / "config.json")
    for key in ("access_token", "api_key"):
        tok = _usable_bearer_value(cfg.get(key))
        if tok:
            return tok

    # Preserve fail-closed tenant isolation when a versioned auth store rejected an active profile.
    has_active_versioned = (
        isinstance(auth_doc, dict)
        and auth_doc.get("version") == 1
        and bool(str(auth_doc.get("active_profile") or "").strip())
        and str(auth_doc.get("active_profile") or "").strip() != "local"
    )
    if not has_active_versioned:
        try:
            tok = _usable_bearer_value(bearer_path.read_text(encoding="utf-8"))
            if tok:
                return tok
        except OSError:
            pass
    return ""


def fingerprint_of(bearer: str) -> str:
    """12 hex of sha256(bearer); "" for no bearer. Never the bearer itself."""
    b = (bearer or "").strip()
    return hashlib.sha256(b.encode("utf-8")).hexdigest()[:12] if b else ""


def bearer_fingerprint() -> str:
    """This process's caller key, computed locally (no network): which bearer the
    session would present. The index's user part and every gateway card are keyed
    by it, so a session with another bearer never reads this one's cards."""
    return fingerprint_of(_bearer())


def _get_json(url: str, bearer: str = "", timeout: float = NET_TIMEOUT) -> Any:
    """GET a JSON body. TLS is VERIFIED (default context); an http:// loopback URL has
    no TLS to verify."""
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "awdk-discovery/1.0",
        },
    )
    if bearer:
        req.add_header("Authorization", f"Bearer {bearer}")
    ctx = ssl.create_default_context() if url.startswith("https://") else None
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8", "replace"))


def gateway_caller(fetch: Optional[Callable] = None) -> "tuple[scope.Caller, str]":
    """(caller, error). The caller carries the bearer fingerprint it was resolved with;
    an unrecognised tier is ranked lowest and named in the error."""
    bearer = _bearer()
    fp = fingerprint_of(bearer)
    if not bearer:
        return scope.Caller(), "no session bearer"
    gw_url = _gateway_url()
    try:
        doc = (fetch or _get_json)(f"{gw_url}/v1/auth/me", bearer=bearer)
    except Exception as exc:  # noqa: BLE001
        return scope.Caller(fingerprint=fp), f"{type(exc).__name__}: {exc}"
    caller = scope.caller_from_me(doc, fingerprint=fp)
    return caller, caller.tier_error


def gateway_tools(_cwd: Path = Path("."), fetch: Optional[Callable] = None) -> "tuple[list, dict]":
    """The gateway's entitled tool list (``/tools/manifest`` filters by the bearer)."""
    t0 = time.monotonic()
    bearer = _bearer()
    if not bearer:
        return [], _receipt(False, 0, t0, "no session bearer (~/.aither/auth.json or ~/.aither/session-bearer)")
    gw_url = _gateway_url()
    try:
        doc = (fetch or _get_json)(f"{gw_url}/tools/manifest", bearer=bearer)
    except Exception as exc:  # noqa: BLE001
        return [], _receipt(False, 0, t0, f"{gw_url}/tools/manifest: "
                            f"{type(exc).__name__}: {exc}")
    tools = (doc or {}).get("tools") if isinstance(doc, dict) else None
    if not isinstance(tools, list):
        return [], _receipt(False, 0, t0, "manifest has no tools list")
    cards = []
    for t in tools:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        name = str(t["name"])
        cards.append(_card("tools", name, str(t.get("description") or ""), "gateway",
                           scope.tool_hosting(name), f"MCP tool mcp__aitheros__{name}",
                           tags=[str(t.get("module") or "").replace("mcp_", "")],
                           tier=str(t.get("tier_label") or "")))
    return cards, _receipt(True, len(cards), t0, sig=f"{len(cards)}")


def gateway_agents(_cwd: Path = Path("."), fetch: Optional[Callable] = None) -> "tuple[list, dict]":
    t0 = time.monotonic()
    bearer = _bearer()
    if not bearer:
        return [], _receipt(False, 0, t0, "no session bearer")
    gw_url = _gateway_url()
    try:
        doc = (fetch or _get_json)(f"{gw_url}/v1/agents", bearer=bearer)
    except Exception as exc:  # noqa: BLE001
        return [], _receipt(False, 0, t0, f"{type(exc).__name__}: {exc}")
    agents = (doc or {}).get("agents") if isinstance(doc, dict) else None
    cards = []
    for a in agents if isinstance(agents, list) else []:
        if not isinstance(a, dict) or not (a.get("key") or a.get("name")):
            continue
        key = str(a.get("key") or a.get("name")).lower()
        skills = [str(s) for s in a.get("skills") or []][:8]
        cards.append(_card("agents", key, f"{a.get('role') or ''}: {a.get('description') or ''}",
                           "gateway-agent", "fleet",
                           f"MCP ask_agent / delegate_to_agent agent={key}", tags=skills))
    return cards, _receipt(True, len(cards), t0, sig=f"{len(cards)}")


def gateway_skills(_cwd: Path = Path("."), fetch: Optional[Callable] = None) -> "tuple[list, dict]":
    """Hosted/fleet skills exposed by the gateway (``GET /v1/skills``)."""
    t0 = time.monotonic()
    bearer = _bearer()
    if not bearer:
        return [], _receipt(False, 0, t0, "no session bearer (~/.aither/auth.json or ~/.aither/session-bearer)")
    gw_url = _gateway_url()
    try:
        doc = (fetch or _get_json)(f"{gw_url}/v1/skills", bearer=bearer)
    except Exception as exc:  # noqa: BLE001
        return [], _receipt(False, 0, t0, f"{gw_url}/v1/skills: {type(exc).__name__}: {exc}")
    skills = (doc or {}).get("skills") if isinstance(doc, dict) else None
    if not isinstance(skills, list):
        return [], _receipt(False, 0, t0, "gateway /v1/skills has no skills list")
    cards = []
    for s in skills:
        if isinstance(s, str):
            name = s.strip()
            desc = ""
            tags: list[str] = []
        elif isinstance(s, dict):
            name = str(s.get("name") or s.get("id") or "").strip()
            desc = str(s.get("description") or s.get("summary") or "")
            tags = [str(t) for t in (s.get("tags") or [])][:8]
        else:
            continue
        if not name:
            continue
        cards.append(_card("skills", name, desc, "gateway", "hosted",
                           f"GET /v1/skills/{name}", tags=tags))
    return cards, _receipt(True, len(cards), t0, sig=f"{len(cards)}")


def gateway_search(task: str, k: int = 8, timeout: float = 3.0,
                   fetch: Optional[Callable] = None) -> "tuple[list, str]":
    """Live ToolGraph search. (ordered tool names, error). Bounded by ``timeout``."""
    from urllib.parse import quote
    bearer = _bearer()
    if not bearer:
        return [], "no session bearer"
    gw_url = _gateway_url()
    url = f"{gw_url}/v1/tools/search?query={quote(task)}&top_k={max(1, min(k, 50))}"
    try:
        if fetch is not None:
            doc = fetch(url, bearer=bearer)
        else:
            doc = _get_json(url, bearer=bearer, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return [], f"{type(exc).__name__}: {exc}"
    rows = (doc or {}).get("results") if isinstance(doc, dict) else None
    names = [str(r.get("name")) for r in rows or [] if isinstance(r, dict) and r.get("name")]
    return names, ""


#: part -> [(source id, function)]. Network sources carry a TTL; file sources a sig.
USER_SOURCES: list = [
    ("user_skills", user_skills), ("plugin_skills", plugin_skills),
    ("user_agents", user_agents), ("cli_tools", cli_tools), ("toolpacks", toolpacks),
    ("brain_packs", brain_packs), ("pack_catalog", pack_catalog),
    ("gateway_tools", gateway_tools), ("gateway_agents", gateway_agents),
    ("gateway_skills", gateway_skills),
]
#: Rides in BOTH parts: the catalog is local files, so a cwd part built for a
#: checkout knows the catalog too. Appended AFTER the specific sources so a
#: pack already described by `pack_catalog`/`toolpacks` wins the dedupe.
CATALOG_SOURCES: list = [("catalog_source", catalog_source)]
CWD_SOURCES: list = [
    ("cwd_skills", cwd_skills), ("awskills", awskills), ("cwd_agents", cwd_agents),
    ("awpack_shelf", awpack_shelf), ("credential_lanes", credential_lanes),
]
#: Sources that cannot be fingerprinted by mtime: re-run when older than this.
NETWORK_TTL_S = {"gateway_tools": 3600.0, "gateway_agents": 3600.0, "gateway_skills": 3600.0,
                 "pack_catalog": 6 * 3600.0,
                 "cli_tools": 3600.0, "brain_packs": 3600.0, "toolpacks": 3600.0}
#: Sources whose death makes the index unfit (CD004 exits 1).
CRITICAL = {"tools": ("gateway_tools",), "skills": ("cwd_skills", "user_skills", "plugin_skills")}

#: Sources whose answer depends on the bearer: each card is stamped ``fetched_for``
#: and a cached receipt is reused only for the same bearer fingerprint.
CALLER_SCOPED = frozenset({"gateway_tools", "gateway_agents", "gateway_skills", "pack_catalog"})

__all__ = ["CALLER_SCOPED", "CATALOG_SOURCES", "CLOUD_GATEWAY_URL", "CRITICAL", "CWD_SOURCES",
           "GATEWAY_URL", "NETWORK_TTL_S", "USER_SOURCES", "bearer_fingerprint",
           "fingerprint_of", "gateway_caller", "gateway_search", "gateway_skills"]
