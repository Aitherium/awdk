"""One resolver for every add-on: awpack packs, Library packs, awnode extensions, awskills.

The bricks already exist and each owns its own install; this module only FRONTS them, so
every surface (``adk pack``, ``adk skills``, the agent ``install_pack`` tool, awsh
``/packs`` and ``/skills``, the desk Install button) resolves an id the same way and
writes the same record (:mod:`adk.addon_lock`).

Resolution order for a bare id (the first source that has it wins):

1. **awpack** -- first-party agent packs on the awpack shelf (``awpack install``, then
   ``awpack verify``, whose content hash is what gets recorded).
2. **library** -- marketplace tool/agent packs (``adk pack install``'s download path) and
   packs bundled with adk.
3. **awnode-ext** -- local-gateway extensions (``awnode ext install``).

Skills are never guessed from a bare id: ``skill:<name>`` (or ``adk skills install``)
copies one awskills ``.md`` into a harness skills dir. Third-party skills come from the
same two places Hermes Agent reads, fetched as one ``SKILL.md`` and recorded the same way:

- ``hermes:<owner>/<repo>/<skill>`` -- a Hermes skills TAP (``<repo>/skills/<skill>/``).
- ``agentskills:<owner>/<repo>/<path>`` -- any GitHub folder in the agentskills.io layout
  (``<path>/SKILL.md``), or ``agentskills:https://.../SKILL.md``.

Those are ``community`` trust unless the owner is Aitherium: the CLI needs
``--allow-community`` and the agent tool asks the owner first. A ``<kind>:`` prefix
(``awpack:``, ``library:``, ``ext:``, ``skill:``) pins the source; ``community:<listing>``
is a Library community listing.

Bricks are driven through their CLIs with ``--json`` (exit 0 ok, 1 refused, 2 cannot
judge), so a brick upgrade never has to keep a Python API stable for us.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger("adk.addons")

__all__ = ["Addon", "Result", "search", "resolve", "install", "remove", "trust_of",
           "skill_targets", "find_skills_shelf", "SOURCES", "install_skill", "remove_skill",
           "install_remote_skill", "remote_skill_url", "is_remote_skill"]

SOURCES = ("awpack", "library", "awnode-ext")
_PREFIX = {"awpack": "awpack", "library": "library", "ext": "awnode-ext",
           "awnode-ext": "awnode-ext", "skill": "skill"}
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_BRICK_MODULES = {"awpack": "awpack.cli", "awnode": "awnode.cli"}
_BRICK_TIMEOUT_S = 600
_TRUST_FROM_PROVENANCE = {"first-party": "official", "community": "community"}


@dataclass
class Addon:
    """One installable thing, as a source reports it."""

    kind: str
    id: str
    version: str = ""
    summary: str = ""
    trust: str = "community"
    source: str = ""
    installed: bool = False
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("extra", None)
        return d


@dataclass
class Result:
    """What an install/remove did. ``record`` is the lock row written, if any."""

    ok: bool
    kind: str
    id: str
    detail: str = ""
    record: "dict | None" = None
    next: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# ── brick plumbing ──────────────────────────────────────────────────────────────────


def _brick(name: str, argv: "list[str]", timeout: int = _BRICK_TIMEOUT_S
           ) -> "tuple[int, str, str]":
    """Run brick *name* with *argv*: (exit code, stdout, stderr). 127 = not installed."""
    exe = shutil.which(name)
    if exe:
        cmd = [exe, *argv]
    else:
        mod = _BRICK_MODULES.get(name, "")
        try:
            import importlib.util
            found = bool(mod) and importlib.util.find_spec(mod.split(".")[0]) is not None
        except (ImportError, ValueError):
            found = False
        if not found:
            if name == "awpack":
                return (
                    127,
                    "",
                    "awpack CLI is not installed (use `adk pack repo` or clone https://github.com/Aitherium/awpack)",
                )
            return 127, "", f"{name} is not installed (pip install {name})"
        cmd = [sys.executable, "-m", mod, *argv]
    kw: "dict[str, Any]" = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",  # noqa: S603
                           errors="replace", timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        return 124, "", f"{name} {' '.join(argv[:2])} timed out after {timeout}s"
    except OSError as exc:
        return 127, "", f"cannot run {name}: {exc}"
    return p.returncode, p.stdout or "", p.stderr or ""


def _json_out(stdout: str) -> dict:
    """The one JSON object a ``--json`` brick prints (last JSON line wins)."""
    for line in reversed((stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                return obj
    return {}


_CACHE: "dict[str, tuple[float, Any]]" = {}
_CACHE_TTL_S = 60.0


def _cached(key: str, fn):
    hit = _CACHE.get(key)
    if hit and time.monotonic() - hit[0] < _CACHE_TTL_S:
        return hit[1]
    val = fn()
    _CACHE[key] = (time.monotonic(), val)
    return val


def clear_cache() -> None:
    """Forget cached source listings (after an install, or in tests)."""
    _CACHE.clear()


# ── sources ─────────────────────────────────────────────────────────────────────────


def _signed_awpack_manager():
    """Return an ``AwpackManager`` bound to the current env/home signed repos."""
    from adk.pack_manager import AwpackManager

    return AwpackManager(
        user_config=Path.home() / ".config" / "aither" / "awpack.yaml",
        state_dir=(
            Path(os.environ["AWPACK_STATE_DIR"])
            if os.environ.get("AWPACK_STATE_DIR", "").strip()
            else Path.home() / ".local" / "state" / "aither" / "awpack"
        ),
    )


def _signed_awpack_trust(row: dict) -> str:
    """Resolve fail-closed trust tier for a signed ``pack_manager`` entry.

    ``community`` provenance (or community repo / marketplace listing) ALWAYS
    yields ``"community"`` so agent approval gates and ``--allow-community``
    are enforced.
    """
    meta = row.get("metadata") or {}
    prov = str(meta.get("provenance") or "").strip().lower()
    repo_id = str(row.get("repo_id") or "").strip().lower()
    if prov == "community" or "community" in repo_id or meta.get("marketplace_listing_id"):
        return "community"
    if prov in ("first-party", "official") or repo_id in ("aitherium-official", "official"):
        return "official"
    return "community"


def _signed_awpack_list() -> "list[Addon]":
    """Discover cryptographically verified packages from synced ``adk.pack_manager`` repos."""
    try:
        from adk.addon_lock import lookup
        from adk.pack_manager import _version_key

        mgr = _signed_awpack_manager()
        raw_rows = mgr.list_packages()
    except Exception as exc:  # noqa: BLE001 -- never break legacy brick discovery
        logger.debug("signed awpack repo listing skipped: %s", exc)
        return []

    if not raw_rows:
        return []

    # Group by package name: prefer highest non-yanked version; if all versions are
    # yanked, retain the highest yanked entry so resolve/install refuses explicitly.
    best_clean: "dict[str, dict]" = {}
    best_any: "dict[str, dict]" = {}
    for row in raw_rows:
        pid = str(row.get("name") or "").strip()
        if not pid:
            continue
        ver = str(row.get("version") or "")
        prev_any = best_any.get(pid)
        if prev_any is None or _version_key(ver) > _version_key(str(prev_any.get("version") or "")):
            best_any[pid] = row
        if not row.get("yanked"):
            prev_clean = best_clean.get(pid)
            prev_ver = str(prev_clean.get("version") or "") if prev_clean is not None else ""
            if prev_clean is None or _version_key(ver) > _version_key(prev_ver):
                best_clean[pid] = row

    addons_out: "list[Addon]" = []
    for pid in sorted(best_any.keys()):
        row = best_clean.get(pid) or best_any[pid]
        meta = dict(row.get("metadata") or {})
        trust = _signed_awpack_trust(row)
        default_prov = "first-party" if trust == "official" else "community"
        prov = str(meta.get("provenance") or default_prov)
        repo_id = str(row.get("repo_id") or "signed")
        addons_out.append(
            Addon(
                kind="awpack",
                id=pid,
                version=str(row.get("version") or ""),
                summary=str(row.get("summary") or ""),
                trust=trust,
                source=f"awpack-repo:{repo_id}",
                installed=bool(row.get("installed_version")) or (lookup(pid, "awpack") is not None),
                extra={
                    "backend": "pack_manager",
                    "repo_id": repo_id,
                    "pack_kind": str(row.get("kind") or ""),
                    "provenance": prov,
                    "sha256": str(row.get("sha256") or ""),
                    "artifact": str(row.get("artifact") or ""),
                    "requires_entitlement": bool(row.get("requires_entitlement", False)),
                    "yanked": bool(row.get("yanked", False)),
                    "yank_reason": str(row.get("yank_reason") or ""),
                    "tags": list(meta.get("tags") or []),
                    "metadata": meta,
                },
            )
        )
    return addons_out


def _awpack_list() -> "tuple[list[Addon], str]":
    signed_rows = _signed_awpack_list()
    rc, out, err = _brick("awpack", ["list", "--json"], timeout=60)
    obj = _json_out(out)
    legacy_rows: "list[Addon]" = []
    why = ""
    if rc != 0 or not obj.get("ok"):
        why = obj.get("detail") or err.strip() or f"awpack list exited {rc}"
    else:
        from adk.addon_lock import lookup

        for p in obj.get("packs") or []:
            pid = str(p.get("id") or "")
            if not pid:
                continue
            legacy_rows.append(
                Addon(
                    kind="awpack",
                    id=pid,
                    version=str(p.get("version") or ""),
                    summary=str(p.get("summary") or ""),
                    trust=_TRUST_FROM_PROVENANCE.get(str(p.get("provenance")), "local"),
                    source="awpack",
                    installed=lookup(pid, "awpack") is not None,
                    extra={"provenance": p.get("provenance")},
                )
            )

    if signed_rows:
        seen = {a.id for a in signed_rows}
        merged = list(signed_rows) + [a for a in legacy_rows if a.id not in seen]
        return merged, ""
    if legacy_rows:
        return legacy_rows, ""
    return [], why


def _library_list() -> "tuple[list[Addon], str]":
    from adk import cli
    rows: "dict[str, Addon]" = {}
    try:
        catalog = cli._load_pack_catalog(cli._get_genesis_url())
    except Exception as exc:  # noqa: BLE001 - the local half still answers
        catalog, why = [], f"{type(exc).__name__}: {exc}"
    else:
        why = ""
    local = cli._local_pack_manifests()
    for p in catalog:
        pid = str(p.get("id") or "")
        if pid:
            rows[pid] = Addon(kind="library", id=pid, version=str(p.get("version") or ""),
                              summary=str(p.get("description") or p.get("name") or ""),
                              trust="official", source="catalog", installed=pid in local,
                              extra={"type": p.get("type"), "tier": p.get("tier"),
                                     "tags": list(p.get("tags") or [])})
    installed_root = (Path.home() / ".aitheros" / "packs").resolve()
    for pid, m in local.items():
        if pid in rows:
            continue
        try:
            bundled = installed_root not in Path(m.path).resolve().parents
        except OSError:
            bundled = False
        from adk.addon_lock import lookup
        row = lookup(pid, "library")
        trust = "official" if bundled else (row or {}).get("trust", "local")
        rows[pid] = Addon(kind="library", id=pid, version=m.version or "",
                          summary=m.description or m.name, trust=trust,
                          source="bundled" if bundled else "installed", installed=True,
                          extra={"tags": list(getattr(m, "tags", []) or [])})
    return list(rows.values()), why


def _awnode_list() -> "tuple[list[Addon], str]":
    rc, out, err = _brick("awnode", ["ext", "list", "--json"], timeout=60)
    obj = _json_out(out)
    if rc != 0 or not obj.get("ok"):
        return [], (err.strip().splitlines()[-1] if err.strip() else f"awnode ext list "
                    f"exited {rc}")
    rows = []
    for e in obj.get("extensions") or []:
        eid = str(e.get("id") or "")
        if eid:
            rows.append(Addon(kind="awnode-ext", id=eid, version=str(e.get("version") or ""),
                              summary=str(e.get("description") or e.get("name") or ""),
                              trust="local" if e.get("custom") else "official",
                              source="awnode", installed=str(e.get("status")) in (
                                  "installed", "running", "stopped"),
                              extra={"manifest": e}))
    return rows, ""


def _registry_list(url: str | None = None, public_key_hex: str | None = None) -> "tuple[list[Addon], str]":
    """Signed remote pack registry (developer.aitherium.com/api/packs/registry.json)."""
    from adk.addon_lock import lookup
    from adk.remote_pack_registry import RegistryError, search_registry

    try:
        entries = search_registry("", url=url, public_key_hex=public_key_hex)
    except RegistryError as exc:
        return [], exc.message
    except Exception as exc:  # noqa: BLE001
        return [], f"{type(exc).__name__}: {exc}"

    rows: list[Addon] = []
    for entry in entries:
        slug = str(entry.get("slug") or "")
        pid = str(entry.get("id") or "")
        if not slug or not pid:
            continue
        rows.append(
            Addon(
                kind="registry",
                id=slug,
                version=str(entry.get("version") or ""),
                summary=str(entry.get("summary") or entry.get("name") or ""),
                trust=str(entry.get("trust") or "community"),
                source="registry",
                installed=lookup(pid, "library") is not None,
                extra={
                    "id": pid,
                    "org": entry.get("org"),
                    "license": entry.get("license"),
                    "tags": list(entry.get("tags") or []),
                    "tools": list(entry.get("tools") or []),
                    "sha256": entry.get("sha256"),
                    "download_url": entry.get("download_url"),
                },
            )
        )
    return rows, ""


_LISTERS = {"awpack": _awpack_list, "library": _library_list, "awnode-ext": _awnode_list}


def _source(kind: str) -> "tuple[list[Addon], str]":
    return _cached(f"list:{kind}", _LISTERS[kind])


def _matches(a: Addon, q: str) -> bool:
    tags = [str(t) for t in a.extra.get("tags", []) or []]
    tools = [str(t) for t in a.extra.get("tools", []) or []]
    bare_id = str(a.extra.get("id") or "")
    return any(q in h.lower() for h in (a.id, bare_id, a.summary, *tags, *tools))


def search(
    query: str,
    kinds: "tuple[str, ...]" = SOURCES,
    *,
    registry_url: str | None = None,
    public_key_hex: str | None = None,
) -> "tuple[list[Addon], dict]":
    """Every add-on whose id/summary/tags contain *query*, across *kinds*.

    Returns (hits, {kind: why-unavailable}) -- a source that could not answer is named,
    never silently empty.
    """
    q = (query or "").strip().lower()
    hits: "list[Addon]" = []
    down: "dict[str, str]" = {}
    for kind in kinds:
        if kind == "skill":
            rows, why = _skills_list()
        elif kind == "registry":
            rows, why = _registry_list(url=registry_url, public_key_hex=public_key_hex)
        else:
            rows, why = _source(kind)
        if why and not rows:
            down[kind] = why
        hits.extend(a for a in rows if not a.extra.get("yanked") and (not q or _matches(a, q)))
    if "registry" not in kinds and "library" in kinds:
        reg_rows, reg_why = _registry_list(url=registry_url, public_key_hex=public_key_hex)
        if reg_rows:
            seen_slugs = {a.id for a in hits}
            for a in reg_rows:
                if a.id not in seen_slugs and (not q or _matches(a, q)):
                    hits.append(a)
                    seen_slugs.add(a.id)
        elif reg_why and (registry_url or os.environ.get("AITHER_PACK_REGISTRY_URL") or not hits):
            down["registry"] = reg_why
    return hits, down


def _split(ref: str) -> "tuple[str | None, str]":
    ref = (ref or "").strip()
    head, sep, tail = ref.partition(":")
    if sep and head in _PREFIX:
        return _PREFIX[head], tail
    return None, ref


def resolve(ref: str) -> "tuple[Addon | None, dict]":
    """Find *ref* (``id`` or ``<kind>:id``) in awpack, then Library, then awnode ext."""
    from adk.pack_index import pack_id_candidates

    kind, aid = _split(ref)
    if ref.startswith("community:"):
        return Addon(kind="library", id=ref, trust="community", source="community"), {}
    candidates = set(pack_id_candidates(aid))
    if kind == "skill":
        rows, why = _skills_list()
        hit = next((a for a in rows if a.id in candidates), None)
        return hit, ({} if hit or not why else {"skill": why})
    down: "dict[str, str]" = {}
    for k in ((kind,) if kind else SOURCES):
        rows, why = _source(k)
        hit = next((a for a in rows if a.id in candidates), None)
        if hit:
            return hit, down
        if why:
            down[k] = why
    return None, down


def trust_of(ref: str) -> str:
    """The trust tier of *ref*; anything unresolvable is ``community`` (fail closed)."""
    if is_remote_skill(ref):
        try:
            return "official" if remote_skill_url(ref)[1] in _FIRST_PARTY_OWNERS else "community"
        except ValueError:
            return "community"
    kind, aid = _split(ref)
    if ref.startswith("community:"):
        return "community"
    if not _ID.match(aid or ""):
        return "community"
    from adk.addon_lock import lookup
    row = lookup(aid, kind)
    if row:
        return str(row.get("trust") or "community")
    hit, _ = resolve(ref)
    return hit.trust if hit else "community"


# ── install / remove per kind ───────────────────────────────────────────────────────


def _install_awpack_signed(a: Addon, *, replace: bool, allow_community: bool) -> Result:
    """Install a package from a cryptographically verified ``adk.pack_manager`` repository."""
    from adk.addon_lock import record_install
    from adk.pack_manager import AwpackError, EntitlementError

    if a.extra.get("yanked"):
        reason = a.extra.get("yank_reason") or "revoked"
        return Result(
            False,
            "awpack",
            a.id,
            f"refusing to install yanked package {a.id}@{a.version} ({reason})",
        )

    if a.trust != "official" and not allow_community:
        return Result(
            False,
            "awpack",
            a.id,
            f"{a.id} is a community package "
            f"(provenance={a.extra.get('provenance') or 'community'}); "
            "pass --allow-community (or approve) to install",
            next=f"adk pack install {a.id} --allow-community",
        )

    mgr = _signed_awpack_manager()
    meta = a.extra.get("metadata") or {}
    listing_id = str(meta.get("marketplace_listing_id") or a.id)
    try:
        up = mgr.upgrade(
            package=a.id,
            force_apply=True,
            use_executors=True,
            allow_unsubscribed=True,
            force_reinstall=replace,
        )
    except EntitlementError as exc:
        return Result(
            False,
            "awpack",
            a.id,
            str(exc),
            next=f"adk pack buy {exc.listing_id or listing_id}",
        )
    except AwpackError as exc:
        return Result(False, "awpack", a.id, str(exc))

    results = up.get("results") or []
    item = next((r for r in results if r.get("name") == a.id), results[-1] if results else None)
    if not item:
        return Result(False, "awpack", a.id, f"{a.id} not found in synced signed repositories")

    outcome = str(item.get("outcome") or "")
    if outcome in ("yanked", "incompatible_hardware", "held", "error", "skipped"):
        return Result(
            False,
            "awpack",
            a.id,
            str(item.get("error") or item.get("reason") or f"awpack upgrade outcome: {outcome}"),
        )

    exec_info = item.get("exec") or {}
    sha = str(exec_info.get("sha256") or item.get("sha256") or a.extra.get("sha256") or "")
    dest = str(
        exec_info.get("dest")
        or exec_info.get("bundle_path")
        or exec_info.get("artifact_path")
        or ""
    )
    if not sha and dest and Path(dest).is_dir():
        sha = _tree_sha256(Path(dest))
    if not sha:
        sha_seed = f"{a.id}:{item.get('target_version') or a.version}".encode("utf-8")
        sha = hashlib.sha256(sha_seed).hexdigest()

    repo_id = str(item.get("repo_id") or a.extra.get("repo_id") or "signed")
    version = str(item.get("target_version") or a.version or "unknown")
    row = record_install(
        "awpack",
        a.id,
        version=version,
        source=f"awpack-repo:{repo_id}",
        sha256=sha,
        trust=a.trust,
        hash_of="tarball" if exec_info.get("artifact_path") else "content",
        signature="verified",
        dest=dest,
        extra={
            "repo_id": repo_id,
            "pack_kind": str(item.get("kind") or a.extra.get("pack_kind") or ""),
            "provenance": str(a.extra.get("provenance") or a.trust),
            "facets": exec_info.get("facets") or {},
        },
    )
    detail = (
        f"already installed ({a.id}@{version})"
        if outcome == "up-to-date"
        else f"installed {a.id}@{version} from signed repo {repo_id}"
        + (f" to {dest}" if dest else "")
    )
    return Result(True, "awpack", a.id, detail, row)


def _install_awpack(a: Addon, *, replace: bool, allow_community: bool) -> Result:
    if a.extra.get("backend") == "pack_manager":
        return _install_awpack_signed(a, replace=replace, allow_community=allow_community)
    from adk.addon_lock import record_install
    argv = ["install", a.id, "--json"]
    if replace:
        argv.append("--replace")
    if allow_community:
        argv.append("--allow-community")
    rc, out, err = _brick("awpack", argv)
    obj = _json_out(out)
    if rc != 0 or not obj.get("ok"):
        return Result(False, "awpack", a.id, obj.get("detail") or err.strip()
                      or f"awpack install exited {rc}")
    rc, vout, verr = _brick("awpack", ["verify", a.id, "--json"], timeout=60)
    vobj = _json_out(vout)
    if rc != 0 or not vobj.get("ok"):
        return Result(False, "awpack", a.id, "installed but `awpack verify` refused it: "
                      + (vobj.get("detail") or verr.strip() or f"exit {rc}"))
    sha = str(vobj.get("sha256") or obj.get("sha256") or "")
    dest = str(obj.get("dest") or vobj.get("dest") or "")
    if not sha and dest:
        sha = _tree_sha256(Path(dest))
    row = record_install("awpack", a.id, version=str(obj.get("version") or a.version),
                         source=f"awpack:{obj.get('provenance') or 'shelf'}", sha256=sha,
                         trust=_TRUST_FROM_PROVENANCE.get(str(obj.get("provenance")),
                                                          a.trust),
                         hash_of="content", dest=dest)
    return Result(True, "awpack", a.id, f"installed to {dest} (awpack verify ok)", row,
                  next=str(obj.get("next") or ""))


def _install_library(a: Addon) -> Result:
    from adk import cli
    from adk.addon_lock import lookup, record_install
    if a.source == "bundled":
        m = cli._local_pack_manifests().get(a.id)
        if m is None:
            return Result(False, "library", a.id, "bundled pack vanished")
        row = record_install("library", a.id, version=m.version or "bundled",
                             source="bundled:adk", sha256=_tree_sha256(Path(m.path)),
                             trust="official", hash_of="content", dest=str(m.path))
        return Result(True, "library", a.id, "ships with adk; nothing to download", row)
    import types
    rc = cli._cmd_pack(types.SimpleNamespace(pack_command="install", pack_id=a.id,
                                             library_only=True))
    if rc:
        return Result(False, "library", a.id, f"library install exited {rc}")
    local_id = a.id
    if a.id.startswith("community:"):
        rows = [r for r in _lock_rows("library") if r.get("source") == a.id]
        local_id = rows[-1]["id"] if rows else a.id
    return Result(True, "library", local_id, "installed", lookup(local_id, "library"))


def _install_awnode(a: Addon) -> Result:
    from adk.addon_lock import record_install
    rc, out, err = _brick("awnode", ["ext", "install", a.id, "--json"])
    obj = _json_out(out)
    if rc != 0 or obj.get("ok") is False:
        return Result(False, "awnode-ext", a.id, obj.get("error") or err.strip()
                      or f"awnode ext install exited {rc}", next=str(obj.get("hint") or ""))
    manifest = a.extra.get("manifest") or {"id": a.id}
    sha = hashlib.sha256(json.dumps(manifest, sort_keys=True, default=str)
                         .encode("utf-8")).hexdigest()
    row = record_install("awnode-ext", a.id, version=a.version or "unknown",
                         source="awnode:ext", sha256=sha, trust=a.trust,
                         hash_of="manifest")
    return Result(True, "awnode-ext", a.id, "installed; start it with `adk pack enable "
                  f"{a.id}` or `awnode ext start {a.id}`", row)


REMOTE_SKILL_PREFIXES = ("hermes:", "agentskills:")
_FIRST_PARTY_OWNERS = {"aitherium"}
_SEG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def is_remote_skill(ref: str) -> bool:
    return (ref or "").startswith(REMOTE_SKILL_PREFIXES)


def remote_skill_url(ref: str) -> "tuple[str, str]":
    """(raw SKILL.md URL, GitHub owner or host) for a ``hermes:``/``agentskills:`` ref.

    Raises:
        ValueError: a ref that does not name exactly one skill folder.
    """
    scheme, _, rest = ref.partition(":")
    if scheme == "agentskills" and rest.startswith("https://"):
        if not rest.endswith("SKILL.md"):
            raise ValueError("an agentskills URL must end in SKILL.md")
        host = rest.split("/")[2].lower()
        if host == "raw.githubusercontent.com":
            return rest, rest.split("/")[3].lower()
        return rest, host
    parts = [p for p in rest.strip("/").split("/") if p]
    if len(parts) < 3 or not all(_SEG.match(p) for p in parts) or ".." in parts:
        raise ValueError(f"{scheme}: wants <owner>/<repo>/<skill>, got {rest!r}")
    owner, repo, path = parts[0], parts[1], parts[2:]
    if scheme == "hermes":
        if len(path) != 1:
            raise ValueError(f"hermes: wants <owner>/<repo>/<skill>, got {rest!r}")
        path = ["skills", path[0]]  # a tap's default path
    return (f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/"
            f"{'/'.join(path)}/SKILL.md"), owner.lower()


def _http_get(url: str) -> bytes:
    """GET *url* (a GITHUB_TOKEN, when set, reaches private taps). Raises on non-200."""
    import httpx
    headers = {"User-Agent": "awdk-addons"}
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if tok and url.startswith("https://raw.githubusercontent.com/"):
        headers["Authorization"] = f"Bearer {tok}"
    with httpx.Client(timeout=30.0, follow_redirects=True) as c:
        r = c.get(url, headers=headers)
    if r.status_code != 200:
        raise OSError(f"GET {url} -> HTTP {r.status_code}")
    if len(r.content) > 512 * 1024:
        raise OSError(f"{url}: {len(r.content)} bytes is not a SKILL.md")
    return r.content


def install_remote_skill(ref: str, *, target: str = "claude", replace: bool = False,
                         allow_community: bool = False, cwd: "Path | None" = None) -> Result:
    """Fetch one third-party ``SKILL.md`` (Hermes tap / agentskills.io) and install it.

    The skill's own frontmatter ``name`` names the folder; it must be a valid id. Only
    SKILL.md is fetched (a skill's ``references/`` are not). Recorded with its source
    URL and the sha256 of the bytes written.
    """
    from adk.addon_lock import lookup, record_install
    try:
        url, owner = remote_skill_url(ref)
    except ValueError as exc:
        return Result(False, "skill", ref, str(exc))
    trust = "official" if owner in _FIRST_PARTY_OWNERS else "community"
    if trust != "official" and not allow_community:
        return Result(False, "skill", ref, f"{ref} is a third-party skill nobody at Aitherium "
                      "reviewed; read it first, then re-run with --allow-community", next=url)
    try:
        data = _http_get(url)
    except Exception as exc:  # noqa: BLE001 - a fetch failure is the answer, not a crash
        return Result(False, "skill", ref, f"fetch failed: {exc}")
    text = data.decode("utf-8", errors="replace")
    m = _FRONT.match(text)
    name = ""
    if m:
        try:
            import yaml
            name = str((yaml.safe_load(m.group(1)) or {}).get("name") or "")
        except Exception:  # noqa: BLE001 - unparseable frontmatter = no name
            name = ""
    if not _ID.match(name):
        return Result(False, "skill", ref, f"SKILL.md at {url} has no valid frontmatter name")
    targets = skill_targets(cwd)
    if target not in targets:
        return Result(False, "skill", name, f"unknown target {target!r}")
    dest = targets[target] / name / "SKILL.md"
    prior = lookup(name, "skill")
    if dest.exists():
        if prior is None or Path(prior.get("dest", "")) != dest:
            return Result(False, "skill", name, f"{dest} exists and was not installed by "
                          "adk; not overwriting it")
        if not replace:
            return Result(False, "skill", name, f"already installed at {dest}; use update")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".md.installing")
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    digest = hashlib.sha256(data).hexdigest()
    row = record_install("skill", name, version=digest[:12], source=ref, sha256=digest,
                         trust=trust, hash_of="file", dest=str(dest))
    return Result(True, "skill", name, f"installed to {dest} from {url}", row)


_AWPACK_ARCHIVE_URL = "https://codeload.github.com/Aitherium/awpack/tar.gz/refs/heads/main"
_AWPACK_MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
_AWPACK_MAX_EXTRACTED_BYTES = 256 * 1024 * 1024
_AWPACK_MAX_FILES = 5000
_PACK_MANIFEST_NAMES = (".toolpack.yaml", "pack.yaml", "pack.aither.yaml", "brain_pack.yaml")
# Only fall through past the signed registry when a pack is genuinely absent or
# the registry is offline/unreachable. Any signature, digest, seal, validation,
# or consent error MUST fail closed immediately.
_FALLTHROUGH_REGISTRY_CODES = frozenset({
    "not_found",
    "network_error",
    "http_404",
    "http_500",
    "http_502",
    "http_503",
    "http_504",
})


def _copy_pack_tree_safe(src: Path, dst: Path) -> None:
    """Copy a pack directory tree without following symlinks or escaping *src*."""
    src_resolved = src.resolve()
    dst.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.rglob("*")):
        if item.is_symlink():
            raise ValueError(f"pack contains forbidden symlink: {item.relative_to(src)}")
        resolved_item = item.resolve()
        try:
            rel = resolved_item.relative_to(src_resolved)
        except ValueError as exc:
            raise ValueError(f"pack entry escapes source directory: {item}") from exc
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif item.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)


def _extract_version_from_dir(pack_dir: Path) -> str:
    for mname in _PACK_MANIFEST_NAMES:
        mf = pack_dir / mname
        if mf.is_file():
            try:
                import yaml

                data = yaml.safe_load(mf.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("version"):
                    return str(data["version"])
            except Exception as exc:
                logger.debug("could not parse version from %s: %s", mf, exc)
    return "0.1.0"


def _install_from_local_pack_index(
    aid: str,
    *,
    dest_dir: str | Path | None = None,
    replace: bool = False,
) -> Result | None:
    """Step B: install a bare pack ID from bundled/local ``adk.pack_index`` if available."""
    try:
        from adk.pack_index import resolve_pack
    except Exception:
        return None
    try:
        entry = resolve_pack(aid)
    except Exception:
        return None
    if not entry:
        return None
    raw_path = entry.get("path") if isinstance(entry, dict) else getattr(entry, "path", None)
    if not raw_path:
        return None
    src = Path(raw_path)
    if not src.is_dir():
        return None
    if not any((src / m).is_file() for m in _PACK_MANIFEST_NAMES):
        return None

    dest_root = Path(dest_dir).expanduser() if dest_dir else (Path.home() / ".aitheros" / "packs")
    target = dest_root / aid
    if target.exists() and not replace:
        return Result(
            False,
            "library",
            aid,
            f"pack {aid!r} is already installed at {target}; pass --replace to overwrite",
        )
    import tempfile

    dest_root.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".{aid}.", dir=str(dest_root)))
    try:
        _copy_pack_tree_safe(src, tmp_dir)
        if target.exists():
            shutil.rmtree(target)
        os.replace(tmp_dir, target)
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return Result(False, "library", aid, f"local pack install failed: {exc}")

    from adk.addon_lock import record_install

    digest = _tree_sha256(target)
    version = _extract_version_from_dir(target)
    row = record_install(
        "library",
        aid,
        version=version,
        source=f"bundled:{src.name}",
        sha256=digest,
        trust="official",
        hash_of="content",
        dest=str(target),
    )
    clear_cache()
    return Result(
        True,
        "library",
        aid,
        f"installed {aid} v{version} to {target}",
        row,
        next=f"adk pack enable {aid}",
    )


def _install_from_awpack_archive(
    aid: str,
    *,
    dest_dir: str | Path | None = None,
    replace: bool = False,
) -> Result | None:
    """Step C: fetch ``packs/<aid>/`` from the public ``Aitherium/awpack`` archive.

    Honors ``AITHER_AWPACK_ARCHIVE_URL`` (supports ``https://`` and ``file://``
    for offline/unit testing). Strictly rejects path traversal, absolute paths,
    symlinks, hardlinks, special device members, insecure redirects, and bombs.
    """
    import io
    import tarfile
    import tempfile
    import urllib.parse
    import urllib.request

    if not isinstance(aid, str) or not _ID.match(aid) or aid in (".", ".."):
        return Result(False, "awpack", str(aid), f"invalid pack id: {aid!r}")

    dest_root = Path(dest_dir).expanduser() if dest_dir else (Path.home() / ".aitheros" / "packs")
    target = dest_root / aid
    if target.resolve().parent != dest_root.resolve():
        return Result(False, "awpack", aid, f"unsafe pack install path for {aid!r}")

    raw_url = os.environ.get("AITHER_AWPACK_ARCHIVE_URL")
    url = (_AWPACK_ARCHIVE_URL if raw_url is None else raw_url).strip()
    if not url:
        return None
    is_file_url = url.startswith("file://")
    if not (url.startswith("https://") or is_file_url):
        return Result(False, "awpack", aid, f"refusing insecure awpack archive URL: {url!r}")

    max_archive_bytes = _AWPACK_MAX_ARCHIVE_BYTES
    max_extracted_bytes = _AWPACK_MAX_EXTRACTED_BYTES
    max_files = _AWPACK_MAX_FILES

    class _InsecureRedirectError(ValueError):
        pass

    class _StrictSchemeRedirectHandler(urllib.request.HTTPRedirectHandler):
        def __init__(self, *, allow_file_only: bool) -> None:
            self._allow_file_only = allow_file_only

        def _check_target(self, target_url: str) -> None:
            if self._allow_file_only:
                raise _InsecureRedirectError(
                    f"refusing redirect out of file:// scheme: {target_url!r}"
                )
            if not target_url.lower().startswith("https://"):
                raise _InsecureRedirectError(
                    f"refusing insecure redirect URL: {target_url!r}"
                )

        def http_error_302(self, req, fp, code, msg, headers):
            loc = headers.get("location") or headers.get("uri") or ""
            if loc:
                self._check_target(urllib.parse.urljoin(req.full_url, str(loc).strip()))
            return super().http_error_302(req, fp, code, msg, headers)

        http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            self._check_target(str(newurl or "").strip())
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "awdk"})
        opener = urllib.request.build_opener(
            _StrictSchemeRedirectHandler(allow_file_only=is_file_url)
        )
        with opener.open(req, timeout=20) as resp:
            final_url = str(resp.geturl() or "").strip()
            if is_file_url:
                if not final_url.startswith("file://"):
                    return Result(
                        False,
                        "awpack",
                        aid,
                        f"refusing redirect out of file:// scheme: {final_url!r}",
                    )
            elif not final_url.startswith("https://"):
                return Result(
                    False,
                    "awpack",
                    aid,
                    f"refusing insecure redirect URL: {final_url!r}",
                )
            archive_bytes = resp.read(max_archive_bytes + 1)
    except _InsecureRedirectError as exc:
        return Result(False, "awpack", aid, str(exc))
    except Exception as exc:
        logger.debug("awpack archive fetch failed for %s (%s): %s", aid, url, exc)
        return None

    if len(archive_bytes) > max_archive_bytes:
        return Result(
            False,
            "awpack",
            aid,
            f"awpack archive exceeds maximum download size ({max_archive_bytes} bytes)",
        )

    if target.exists() and not replace:
        return Result(
            False,
            "awpack",
            aid,
            f"pack {aid!r} is already installed at {target}; pass --replace to overwrite",
        )

    dest_root.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".{aid}.", dir=str(dest_root)))
    extracted_entries = 0
    extracted_files = 0
    extracted_bytes = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tf:
            for member in tf.getmembers():
                raw_name = member.name.replace("\\", "/")
                parts = [p for p in raw_name.split("/") if p]
                # Reject absolute paths or traversal segments anywhere in the path
                if raw_name.startswith("/") or ".." in parts:
                    raise ValueError(f"unsafe archive path: {member.name!r}")
                # Match either <repo-root>/packs/<aid>/... or packs/<aid>/...
                rel_parts: list[str] | None = None
                if len(parts) >= 3 and parts[1] == "packs" and parts[2] == aid:
                    rel_parts = parts[3:]
                elif len(parts) >= 2 and parts[0] == "packs" and parts[1] == aid:
                    rel_parts = parts[2:]
                if rel_parts is None:
                    continue
                if member.issym() or member.islnk():
                    raise ValueError(f"archive member is a forbidden link: {member.name!r}")
                if not (member.isfile() or member.isdir()):
                    raise ValueError(f"archive member is not a regular file/dir: {member.name!r}")
                if not rel_parts:
                    continue
                out_path = (tmp_dir / Path(*rel_parts)).resolve()
                tmp_resolved = tmp_dir.resolve()
                try:
                    out_path.relative_to(tmp_resolved)
                except ValueError as exc:
                    raise ValueError(f"archive path escapes target dir: {member.name!r}") from exc
                if extracted_entries >= max_files:
                    raise ValueError(
                        f"awpack archive exceeds maximum file count ({max_files})"
                    )
                if member.isdir():
                    out_path.mkdir(parents=True, exist_ok=True)
                    extracted_entries += 1
                else:
                    remaining = max_extracted_bytes - extracted_bytes
                    if member.size < 0 or member.size > remaining:
                        raise ValueError(
                            f"awpack archive exceeds maximum extracted size "
                            f"({max_extracted_bytes} bytes)"
                        )
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    fobj = tf.extractfile(member)
                    if fobj is None:
                        continue
                    data = fobj.read(remaining + 1)
                    if len(data) > remaining:
                        raise ValueError(
                            f"awpack archive exceeds maximum extracted size "
                            f"({max_extracted_bytes} bytes)"
                        )
                    out_path.write_bytes(data)
                    extracted_bytes += len(data)
                    extracted_files += 1
                    extracted_entries += 1

        if extracted_files == 0:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return None

        if not any((tmp_dir / m).is_file() for m in _PACK_MANIFEST_NAMES):
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return Result(
                False,
                "awpack",
                aid,
                f"archive entry packs/{aid} has no valid pack manifest",
            )

        if (tmp_dir / ".toolpack.yaml").is_file():
            try:
                from adk.pack_author import validate as _validate_pack

                rep = _validate_pack(tmp_dir, community=False)
                if not rep.ok:
                    details = "; ".join(str(f) for f in rep.findings[:3])
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    return Result(
                        False,
                        "awpack",
                        aid,
                        f"pack validation failed for {aid}: {details}",
                    )
            except ImportError as exc:
                logger.debug("pack_author unavailable during awpack validation: %s", exc)

        if target.exists():
            shutil.rmtree(target)
        os.replace(tmp_dir, target)
    except ValueError as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return Result(False, "awpack", aid, f"refused unsafe pack archive: {exc}")
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return Result(False, "awpack", aid, f"failed extracting {aid} from awpack archive: {exc}")

    from adk.addon_lock import record_install

    digest = _tree_sha256(target)
    version = _extract_version_from_dir(target)
    row = record_install(
        "awpack",
        aid,
        version=version,
        source=f"github:Aitherium/awpack/packs/{aid}",
        sha256=digest,
        trust="official",
        hash_of="content",
        dest=str(target),
    )
    clear_cache()
    return Result(
        True,
        "awpack",
        aid,
        f"installed {aid} v{version} from Aitherium/awpack to {target}",
        row,
        next=f"adk pack enable {aid}",
    )


def install(
    ref: str,
    *,
    replace: bool = False,
    allow_community: bool = False,
    registry_url: str | None = None,
    public_key_hex: str | None = None,
    dest_dir: str | Path | None = None,
) -> Result:
    """Resolve *ref* and install it through its own brick; records the lock row.

    Remote signed registry slugs (``<org>/<pack>``, e.g. ``aitherium/smb-invoicing``)
    and bare first-party pack IDs (e.g. ``smb-invoicing``, ``openaw``, ``app-factory``)
    are resolved cleanly without requiring a local git checkout.

    A community add-on (nobody here reviewed it) needs ``allow_community`` -- an explicit
    ``community:<listing>`` id is that consent.
    """
    if is_remote_skill(ref):
        return install_remote_skill(ref, replace=replace, allow_community=allow_community)
    from adk.remote_pack_registry import RegistryError, install_remote_pack, is_remote_slug
    if is_remote_slug(ref):
        try:
            info = install_remote_pack(
                ref,
                dest_dir=dest_dir,
                url=registry_url,
                public_key_hex=public_key_hex,
                replace=replace,
                allow_community=allow_community,
            )
        except RegistryError as exc:
            return Result(False, "library", ref, exc.message)
        clear_cache()
        return Result(
            True,
            "library",
            info["id"],
            f"installed {info['slug']} v{info['version']} to {info['dest']} (awseal verified)",
            info.get("record"),
            next=f"adk pack enable {info['id']}",
        )
    kind, aid = _split(ref)
    if kind == "skill":
        return install_skill(aid, replace=replace)
    if not ref.startswith("community:") and not _ID.match(aid or ""):
        return Result(False, kind or "", ref, f"invalid add-on id {ref!r}")
    hit, down = resolve(ref)
    clear_cache()
    if hit is None and kind in (None, "awpack", "library") and _ID.match(aid or ""):
        # Step A: Signed first-party remote registry (`aitherium/<id>`).
        try:
            info = install_remote_pack(
                f"aitherium/{aid}",
                dest_dir=dest_dir,
                url=registry_url,
                public_key_hex=public_key_hex,
                replace=replace,
                allow_community=allow_community,
            )
            clear_cache()
            return Result(
                True,
                "library",
                info["id"],
                f"installed {info['slug']} v{info['version']} to {info['dest']} (awseal verified)",
                info.get("record"),
                next=f"adk pack enable {info['id']}",
            )
        except RegistryError as exc:
            if exc.code not in _FALLTHROUGH_REGISTRY_CODES:
                return Result(False, "library", aid, exc.message)
            logger.debug("Signed registry lookup for aitherium/%s fell through (%s)", aid, exc.code)

        # Step B: Bundled / local shelf via adk.pack_index.
        local_res = _install_from_local_pack_index(aid, dest_dir=dest_dir, replace=replace)
        if local_res is not None:
            return local_res

        # Step C: Public Aitherium/awpack GitHub archive fallback (e.g. app-factory).
        gh_res = _install_from_awpack_archive(aid, dest_dir=dest_dir, replace=replace)
        if gh_res is not None:
            return gh_res

    if hit is None and kind in (None, "library"):
        # Step D: Legacy Genesis direct path.
        res = _install_library(Addon(kind="library", id=aid, source="genesis"))
        if res.ok:
            return res
    if hit is None:
        why = "; ".join(f"{k}: {v}" for k, v in down.items())
        return Result(False, kind or "", aid, f"{aid!r} is not in "
                      f"{', '.join((kind,) if kind else SOURCES)}" + (f" ({why})" if why else ""))
    if hit.kind == "awpack":
        return _install_awpack(hit, replace=replace,
                               allow_community=allow_community)
    if hit.kind == "library":
        return _install_library(hit)
    return _install_awnode(hit)


_SAFE_ADDON_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _is_safe_addon_id(aid: str) -> bool:
    if not aid or aid in (".", "..") or "/" in aid or "\\" in aid or "\x00" in aid:
        return False
    return bool(_SAFE_ADDON_ID_RE.fullmatch(aid))


def remove(ref: str) -> Result:
    """Remove an installed add-on through its own brick and drop its lock row."""
    from adk.addon_lock import forget_install, lookup
    kind, aid = _split(ref)
    if not _is_safe_addon_id(aid):
        return Result(False, kind or "library", aid, f"invalid pack id: {aid!r}")
    if kind == "skill":
        return remove_skill(aid)
    row = lookup(aid, kind)
    k = (row or {}).get("kind") or kind or "library"
    if k == "awpack":
        if str((row or {}).get("source") or "").startswith("awpack-repo:"):
            try:
                _signed_awpack_manager().rollback(aid, use_executors=True)
            except Exception as exc:  # noqa: BLE001 -- best-effort rollback on remove
                logger.debug("signed awpack rollback during remove skipped for %s: %s", aid, exc)
        else:
            rc, out, err = _brick("awpack", ["remove", aid, "--json"])
            obj = _json_out(out)
            if rc != 0 or not obj.get("ok"):
                return Result(False, k, aid, obj.get("detail") or err.strip() or f"exit {rc}")
    elif k == "awnode-ext":
        _brick("awnode", ["ext", "stop", aid], timeout=120)  # no `ext remove` verb yet
    else:
        import types

        from adk import cli
        rc = cli._cmd_pack(types.SimpleNamespace(pack_command="remove", pack_id=aid,
                                                 library_only=True))
        if rc:
            return Result(False, "library", aid, f"library remove exited {rc}")
    forget_install(k, aid)
    clear_cache()
    return Result(True, k, aid, "removed")


# ── skills (awskills .md -> a harness skills dir) ──────────────────────────────────

_FRONT = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)


def skill_targets(cwd: "Path | None" = None) -> "dict[str, Path]":
    """Where a skill can go. ``claude`` is also what awsh's harness daemon reads."""
    return {"claude": Path.home() / ".claude" / "skills",
            "project": (cwd or Path.cwd()) / ".claude" / "skills",
            "adk": Path.home() / ".aither" / "skills"}


#: The public skill shelf. ``adk skills install`` used to need a hand-made clone of
#: it plus ``AWSKILLS_DIR`` (measured 2026-11-12: `adk skills install local-research`
#: failed until the tester did both); it is public, so the kit fetches it itself.
AWSKILLS_REPO = "Aitherium/awskills"
AWSKILLS_TARBALL = f"https://codeload.github.com/{AWSKILLS_REPO}/tar.gz/refs/heads/main"
SHELF_MARKER = ".adk-fetched.json"
SHELF_REFRESH_S = 24 * 3600.0
_SHELF_MAX_BYTES = 30 * 1024 * 1024
_SHELF_MAX_FILE = 512 * 1024


def _fetched_shelf_root() -> Path:
    return Path.home() / ".aither" / "awskills"


def _local_skills_shelf() -> "Path | None":
    env = os.environ.get("AWSKILLS_DIR", "").strip()
    cands: "list[Path]" = []
    if env:
        cands += [Path(env).expanduser() / "skills", Path(env).expanduser()]
    for base in (Path.cwd(), Path(__file__).resolve()):
        for parent in [base, *base.parents][:6]:
            cands.append(parent / "awskills" / "skills")
    cands.append(_fetched_shelf_root() / "skills")
    for c in cands:
        if c.is_dir() and any(c.glob("*.md")):
            return c
    return None


def shelf_age_s(shelf: "Path | None") -> "float | None":
    """Seconds since the kit fetched *shelf*, or None for a shelf it did not fetch
    (``$AWSKILLS_DIR`` or a checkout: the owner keeps those current, not the kit)."""
    if shelf is None:
        return None
    try:
        doc = json.loads((shelf.parent / SHELF_MARKER).read_text(encoding="utf-8"))
        return max(0.0, time.time() - float(doc.get("fetched_at") or 0))
    except (OSError, ValueError, TypeError):
        return None


def _download_shelf(url: str) -> bytes:
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "aither-adk"})
    with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - fixed https URL
        data = resp.read(_SHELF_MAX_BYTES + 1)
    if len(data) > _SHELF_MAX_BYTES:
        raise ValueError("the awskills archive is larger than the fetch limit")
    return data


def fetch_skills_shelf(download=None) -> "tuple[Path | None, str]":
    """Fetch the public awskills shelf into ``~/.aither/awskills/skills``.

    Only top-level ``skills/<name>.md`` files are written (names validated, each
    capped), into a staging dir that replaces the previous fetched copy at the end,
    so a failed fetch leaves the old shelf in place. Returns ``(shelf, why)``:
    ``why`` is "" on success and the reason otherwise. ``AWSKILLS_NO_FETCH=1``
    refuses the network and says so.
    """
    import io
    import shutil
    import tarfile
    if os.environ.get("AWSKILLS_NO_FETCH", "").strip().lower() in ("1", "true", "yes"):
        return None, "fetching is disabled (AWSKILLS_NO_FETCH is set)"
    root = _fetched_shelf_root()
    if (root / ".git").exists():
        return None, f"{root} is a git checkout; update it with `git -C {root} pull`"
    try:
        blob = (download or _download_shelf)(AWSKILLS_TARBALL)
    except Exception as exc:  # noqa: BLE001 - reported to the person, old shelf kept
        return None, f"could not fetch {AWSKILLS_TARBALL}: {type(exc).__name__}: {exc}"
    staging = root.with_name(root.name + ".fetching")
    shutil.rmtree(staging, ignore_errors=True)
    (staging / "skills").mkdir(parents=True)
    count = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            for member in tar:
                parts = Path(member.name).parts
                if (not member.isfile() or len(parts) != 3 or parts[1] != "skills"
                        or not parts[2].endswith(".md") or member.size > _SHELF_MAX_FILE
                        or not _ID.match(parts[2][:-3])):
                    continue
                fh = tar.extractfile(member)
                if fh is None:
                    continue
                (staging / "skills" / parts[2]).write_bytes(fh.read())
                count += 1
    except (tarfile.TarError, OSError) as exc:
        shutil.rmtree(staging, ignore_errors=True)
        return None, f"the awskills archive could not be read: {type(exc).__name__}: {exc}"
    if not count:
        shutil.rmtree(staging, ignore_errors=True)
        return None, "the awskills archive held no skills/*.md files"
    (staging / SHELF_MARKER).write_text(json.dumps(
        {"fetched_at": time.time(), "source": AWSKILLS_TARBALL, "skills": count}),
        encoding="utf-8")
    shutil.rmtree(root, ignore_errors=True)
    os.replace(staging, root)
    return root / "skills", ""


def find_skills_shelf(fetch: bool = True) -> "Path | None":
    """The awskills ``skills/`` dir: ``$AWSKILLS_DIR``, a checkout above cwd or adk,
    then ``~/.aither/awskills`` -- which the kit fetches itself when nothing else is
    there, and refreshes when its own copy is older than a day."""
    shelf = _local_skills_shelf()
    if not fetch:
        return shelf
    age = shelf_age_s(shelf)
    if shelf is None or (age is not None and age > SHELF_REFRESH_S):
        fetched, why = fetch_skills_shelf()
        if fetched is not None:
            return fetched
        logger.info("awskills shelf not refreshed: %s", why)
        _SHELF_NOTE["why"] = why
    return shelf


#: Why the last shelf fetch did not happen (shown instead of a bare "not found").
_SHELF_NOTE: "dict[str, str]" = {}


def _shelf_source(shelf: Path) -> str:
    """``awskills:<dir>`` plus the fetched copy's age, so a listing says how fresh
    its shelf is."""
    age = shelf_age_s(shelf)
    if age is None:
        return f"awskills:{shelf}"
    return f"awskills:{shelf} (fetched {int(age // 3600)}h ago from github.com/{AWSKILLS_REPO})"


def _describe(path: Path) -> "tuple[str, str]":
    text = path.read_text(encoding="utf-8", errors="replace")
    m = _FRONT.match(text)
    desc = ""
    if m:
        try:
            import yaml
            data = yaml.safe_load(m.group(1)) or {}
            desc = str(data.get("description") or "")
        except Exception:  # noqa: BLE001 - a bad frontmatter still lists by name
            desc = ""
    return path.stem, " ".join(desc.split())


def _skills_list() -> "tuple[list[Addon], str]":
    shelf = find_skills_shelf()
    if shelf is None:
        return [], ("no awskills shelf, and fetching it failed ("
                    + (_SHELF_NOTE.get("why") or "unknown reason")
                    + "). Needed: network access to github.com, or set AWSKILLS_DIR "
                    f"to a copy of https://github.com/{AWSKILLS_REPO}")
    from adk.addon_lock import lookup
    rows = []
    for md in sorted(shelf.glob("*.md")):
        if md.name.lower() == "readme.md":
            continue
        name, desc = _describe(md)
        rows.append(Addon(kind="skill", id=name, summary=desc, trust="official",
                          source=_shelf_source(shelf), installed=lookup(name, "skill")
                          is not None, extra={"path": str(md)}))
    return rows, ""


def install_skill(name: str, *, target: str = "claude", replace: bool = False,
                  cwd: "Path | None" = None) -> Result:
    """Copy awskills ``<name>.md`` to ``<target>/<name>/SKILL.md`` and record it.

    Refuses to overwrite a skill it did not install (a hand-written skill of the same
    name), and replaces its own only with ``replace``.
    """
    from adk.addon_lock import lookup, record_install
    if not _ID.match(name or ""):
        return Result(False, "skill", name, f"invalid skill name {name!r}")
    targets = skill_targets(cwd)
    if target not in targets:
        return Result(False, "skill", name, f"unknown target {target!r}; one of "
                      f"{', '.join(targets)}")
    rows, why = _skills_list()
    hit = next((a for a in rows if a.id == name), None)
    if hit is None:
        return Result(False, "skill", name, why or f"no skill {name!r} in awskills")
    src = Path(hit.extra["path"])
    dest = targets[target] / name / "SKILL.md"
    prior = lookup(name, "skill")
    if dest.exists():
        ours = prior is not None and Path(prior.get("dest", "")) == dest
        if not ours:
            return Result(False, "skill", name, f"{dest} exists and was not installed by "
                          "adk; not overwriting it")
        if not replace:
            return Result(False, "skill", name, f"already installed at {dest}; use update")
    data = src.read_bytes()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".md.installing")
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    row = record_install("skill", name, version=hashlib.sha256(data).hexdigest()[:12],
                         source=hit.source, sha256=hashlib.sha256(data).hexdigest(),
                         trust="official", hash_of="file", dest=str(dest))
    return Result(True, "skill", name, f"installed to {dest}", row,
                  next=skill_usage_note(name, target))


def skill_usage_note(name: str, target: str) -> str:
    """Who can use a skill installed to *target*, said in the install output.

    A kit agent reads skills through its ``skill_search`` / ``skill_load`` tools,
    which scan ``adk.pack_activation._skill_search_dirs`` -- every install target
    is on that list, so the note is true for all three.
    """
    where = {"claude": "Claude Code in every project (`/" + name + "`)",
             "project": "Claude Code in this project (`/" + name + "`)",
             "adk": "kit agents only (Claude Code does not read ~/.aither/skills)"}[target]
    return (f"usable by: {where}\n"
            f"kit agents: skill_search(\"{name}\") then skill_load(\"{name}\")"
            + ("" if target != "project" else " when started in this directory"))


def remove_skill(name: str) -> Result:
    """Delete a skill adk installed (never one it did not) and drop its row."""
    from adk.addon_lock import forget_install, lookup
    row = lookup(name, "skill")
    if row is None:
        return Result(False, "skill", name, f"skill {name!r} was not installed by adk")
    dest = Path(row.get("dest", ""))
    if dest.name == "SKILL.md" and dest.is_file():
        dest.unlink()
        try:
            dest.parent.rmdir()
        except OSError:
            logger.debug("left %s: not empty", dest.parent)
    forget_install("skill", name)
    return Result(True, "skill", name, f"removed {dest}")


# ── helpers ─────────────────────────────────────────────────────────────────────────


def _lock_rows(kind: str) -> "list[dict]":
    from adk.addon_lock import installs
    return installs(kind)


def _tree_sha256(root: Path) -> str:
    """sha256 over every file under *root* (sorted relative paths + bytes)."""
    h = hashlib.sha256()
    for f in sorted(p for p in root.rglob("*") if p.is_file()):
        if "__pycache__" in f.parts:
            continue
        h.update(f.relative_to(root).as_posix().encode("utf-8"))
        h.update(f.read_bytes())
    return h.hexdigest()
