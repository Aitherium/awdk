"""Unified Pack Index (``aither.pack/v2``) across all four pack namespaces.

Merges pack discovery across every local and bundled shelf with deterministic
precedence and zero broken legacy catalog IDs:

1. ``local``     — user-installed packs (``~/.aither/packs/``, ``~/.aitheros/packs/``,
                   ``AITHER_PACKS_DIR``)
2. ``awpack``    — first-party public shelf (``awpack/packs/``, ``AITHER_AWPACK_DIR``)
3. ``packs``     — repo toolpacks (``packs/``, ``AITHER_REPO_PACKS_DIR``)
4. ``toolpacks`` — built-in ADK toolpacks & bundled packs (``adk/toolpacks/``, ``adk/packs/``)
5. ``catalog``   — legacy / Genesis marketplace catalog fallback

Each entry synthesizes into one canonical ``aither.pack/v2`` record regardless of
whether the on-disk manifest is ``pack.aither.yaml``, ``pack.yaml``,
``.toolpack.yaml``, or ``brain_pack.yaml`` / ``agent.yaml``.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PACK_V2_API_VERSION = "aither.pack/v2"

#: Deterministic precedence order (lower index wins on canonical ID collision).
NAMESPACE_PRECEDENCE: tuple[str, ...] = (
    "local",
    "awpack",
    "packs",
    "toolpacks",
    "bundled",
    "catalog",
)

#: Canonical hyphenated slug map for cross-repo pack ID compatibility.
CANONICAL_PACK_ALIASES: dict[str, str] = {
    "opencopilot.dev": "opencopilot-dev",
    "opencopilot_dev": "opencopilot-dev",
    "deep_research": "deep-research",
}

#: Known canonical ID aliases so dotted / hyphenated / underscored IDs resolve
#: cleanly and symmetrically across shelves (e.g. ``opencopilot-dev`` <-> ``opencopilot.dev`` <-> ``opencopilot_dev``).
_KNOWN_ALIASES: dict[str, tuple[str, ...]] = {
    "opencopilot-dev": ("opencopilot.dev", "opencopilot_dev"),
    "opencopilot.dev": ("opencopilot-dev", "opencopilot_dev"),
    "opencopilot_dev": ("opencopilot-dev", "opencopilot.dev"),
    "deep-research": ("deep_research",),
    "deep_research": ("deep-research",),
}


def canonical_pack_id(pack_id: str) -> str:
    """Return the canonical hyphenated pack slug for *pack_id*."""
    raw = (pack_id or "").strip()
    if not raw:
        return ""
    return CANONICAL_PACK_ALIASES.get(raw.lower(), raw)


def pack_id_candidates(pack_id: str) -> tuple[str, ...]:
    """Return *pack_id*, its canonical slug, and all known aliases (deduplicated)."""
    raw = (pack_id or "").strip()
    if not raw:
        return ()
    canonical = canonical_pack_id(raw)
    out: list[str] = []
    seen: set[str] = set()
    for item in (canonical, raw, *_KNOWN_ALIASES.get(canonical, ()), *_KNOWN_ALIASES.get(raw, ())):
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return tuple(out)

_SKIP_DIR_NAMES = frozenset({
    "__pycache__",
    ".git",
    "_nvidia_spec",
    "_service_spec",
    "uitestpack",
})


@dataclass
class PackIndexEntry:
    """Canonical ``aither.pack/v2`` view of a discovered pack."""

    id: str
    name: str
    version: str = "0.1.0"
    kind: str = "tool"
    tier: str = "free"
    summary: str = ""
    namespace: str = "catalog"
    source_path: str = ""
    manifest_file: str = ""
    installed: bool = False
    enabled: bool = False
    status: str = "available"
    license: str = ""
    tools: list[str] = field(default_factory=list)
    needs: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    namespaces: list[str] = field(default_factory=list)
    api_version: str = PACK_V2_API_VERSION

    def to_v2_dict(self) -> dict[str, Any]:
        """Return a canonical ``aither.pack/v2`` dictionary."""
        return {
            "apiVersion": self.api_version,
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "kind": self.kind,
            "tier": self.tier,
            "summary": self.summary,
            "namespace": self.namespace,
            "namespaces": list(self.namespaces or [self.namespace]),
            "source_path": self.source_path,
            "manifest_file": self.manifest_file,
            "installed": self.installed,
            "enabled": self.enabled,
            "status": self.status,
            "license": self.license,
            "aliases": list(self.aliases),
            "provides": {
                "tools": list(self.tools),
            },
            "requires": {
                "packs": list(self.needs),
            },
            "tags": list(self.tags),
        }

    def to_catalog_row(self) -> dict[str, Any]:
        """Return a row compatible with ``adk pack list`` consumers."""
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "type": self.kind,
            "kind": self.kind,
            "tier": self.tier,
            "description": self.summary,
            "summary": self.summary,
            "namespace": self.namespace,
            "namespaces": list(self.namespaces or [self.namespace]),
            "source_path": self.source_path,
            "installed": self.installed,
            "enabled": self.enabled,
            "status": "installed" if self.installed else "available",
            "tools": list(self.tools),
            "needs": list(self.needs),
            "tags": list(self.tags),
            "aliases": list(self.aliases),
            "apiVersion": self.api_version,
        }


def _read_yaml_mapping(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        import yaml
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _extract_tools(data: dict[str, Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()

    def _add(item: Any) -> None:
        if isinstance(item, dict):
            val = str(item.get("name") or item.get("id") or "").strip()
        else:
            val = str(item or "").strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)

    for key in ("tools", "mcp_tools"):
        raw = data.get(key)
        if isinstance(raw, (list, tuple)):
            for item in raw:
                _add(item)
    provides = data.get("provides")
    if isinstance(provides, dict):
        raw_tools = provides.get("tools")
        if isinstance(raw_tools, (list, tuple)):
            for item in raw_tools:
                _add(item)
    return out


def _extract_str_list(data: dict[str, Any], *keys: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for key in keys:
        raw = data.get(key)
        if isinstance(raw, (list, tuple)):
            for item in raw:
                val = str(item or "").strip()
                if val and val not in seen:
                    seen.add(val)
                    out.append(val)
        elif isinstance(raw, str) and raw.strip():
            val = raw.strip()
            if val not in seen:
                seen.add(val)
                out.append(val)
    return out


def _infer_kind(
    pack_id: str,
    data: dict[str, Any],
    manifest_name: str,
    tools: list[str],
    needs: list[str],
) -> str:
    explicit = str(data.get("kind") or data.get("type") or "").strip().lower()
    if explicit:
        normalized = explicit.replace("_pack", "").replace("toolpack", "tool")
        if normalized in ("tools", "tool_packs"):
            return "tool"
        return normalized
    if pack_id.startswith("mode-") or needs:
        return "bundle"
    if manifest_name in ("brain_pack.yaml", "agent.yaml"):
        return "agent"
    if tools or data.get("tool_modules") or manifest_name == ".toolpack.yaml":
        return "tool"
    return "app"


def _aliases_for(pack_id: str, dir_name: str, data: dict[str, Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = {pack_id}

    def _add(val: str) -> None:
        clean = val.strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)

    if dir_name and dir_name != pack_id:
        _add(dir_name)
    for item in _extract_str_list(data, "aliases"):
        _add(item)
    for known in _KNOWN_ALIASES.get(pack_id, ()):
        _add(known)
    canonical = canonical_pack_id(pack_id)
    if canonical and canonical != pack_id:
        _add(canonical)
        for known in _KNOWN_ALIASES.get(canonical, ()):
            _add(known)
    return out


def parse_pack_dir(
    pack_dir: Path,
    *,
    namespace: str,
    installed: bool = False,
    enabled_ids: set[str] | None = None,
) -> PackIndexEntry | None:
    """Parse a single pack directory into a :class:`PackIndexEntry`."""
    if not pack_dir.is_dir() or pack_dir.name.startswith(".") or pack_dir.name in _SKIP_DIR_NAMES:
        return None

    manifest_candidates = (
        pack_dir / "pack.aither.yaml",
        pack_dir / "pack.yaml",
        pack_dir / ".toolpack.yaml",
        pack_dir / "brain_pack.yaml",
        pack_dir / "agent.yaml",
    )
    chosen: Path | None = None
    data: dict[str, Any] = {}
    for cand in manifest_candidates:
        if cand.is_file():
            loaded = _read_yaml_mapping(cand)
            if loaded or chosen is None:
                chosen = cand
                data = loaded
                break
    if chosen is None:
        return None

    # Merge secondary manifest metadata when both pack.yaml and .toolpack.yaml exist.
    secondary_data: dict[str, Any] = {}
    if chosen.name == "pack.yaml" and (pack_dir / ".toolpack.yaml").is_file():
        secondary_data = _read_yaml_mapping(pack_dir / ".toolpack.yaml")
    elif chosen.name == ".toolpack.yaml" and (pack_dir / "pack.yaml").is_file():
        secondary_data = _read_yaml_mapping(pack_dir / "pack.yaml")

    merged = dict(secondary_data)
    merged.update({k: v for k, v in data.items() if v not in (None, "", [], {})})

    raw_id = str(merged.get("id") or "").strip()
    if not raw_id:
        raw_name = str(merged.get("name") or "").strip()
        if raw_name and " " not in raw_name and raw_name.lower() == raw_name:
            raw_id = raw_name
        else:
            raw_id = pack_dir.name
    raw_pack_id = raw_id or pack_dir.name
    pack_id = canonical_pack_id(raw_pack_id)

    tools = _extract_tools(merged)
    if not tools and secondary_data:
        tools = _extract_tools(secondary_data)

    requires = merged.get("requires") if isinstance(merged.get("requires"), dict) else {}
    needs = _extract_str_list(merged, "needs", "members", "includes", "packs")
    if not needs and isinstance(requires, dict):
        needs = _extract_str_list(requires, "packs")

    kind = _infer_kind(pack_id, merged, chosen.name, tools, needs)
    name = str(merged.get("name") or pack_id).strip()
    version = str(merged.get("version") or "0.1.0").strip()
    tier = str(merged.get("tier") or merged.get("min_tier") or "free").strip().lower()
    summary = str(merged.get("summary") or merged.get("description") or "").strip()
    license_name = str(merged.get("license") or merged.get("licence") or "").strip()
    tags = _extract_str_list(merged, "tags")
    aliases = _aliases_for(pack_id, pack_dir.name, merged)
    if raw_pack_id and raw_pack_id != pack_id and raw_pack_id not in aliases:
        aliases.append(raw_pack_id)

    enabled_set = enabled_ids or set()
    is_enabled = pack_id in enabled_set or any(a in enabled_set for a in aliases)
    is_installed = installed or namespace in ("local", "toolpacks", "bundled")
    raw_status = str(merged.get("status") or "available").strip().lower()
    status = "installed" if is_installed else raw_status
    if status not in ("installed", "available", "preview", "published"):
        status = "available"

    return PackIndexEntry(
        id=pack_id,
        name=name,
        version=version,
        kind=kind,
        tier=tier,
        summary=summary,
        namespace=namespace,
        source_path=str(pack_dir),
        manifest_file=str(chosen),
        installed=is_installed,
        enabled=is_enabled,
        status="installed" if is_installed else "available",
        license=license_name,
        tools=tools,
        needs=needs,
        tags=tags,
        aliases=aliases,
        namespaces=[namespace],
    )


def _find_checkout_roots() -> list[Path]:
    """Locate candidate repository roots containing ``awpack/packs`` or ``packs``."""
    roots: list[Path] = []
    env_root = os.environ.get("AITHER_REPO_ROOT", "").strip()
    if env_root:
        roots.append(Path(env_root).expanduser())

    # Walk up from this module (editable / checkout installs) and from CWD.
    for start in (Path(__file__).resolve().parent, Path.cwd()):
        for parent in (start, *start.parents):
            if (parent / "awpack" / "packs").is_dir() or (parent / "packs").is_dir():
                roots.append(parent)
                break

    seen: set[str] = set()
    out: list[Path] = []
    for root in roots:
        try:
            key = str(root.resolve())
        except OSError:
            key = str(root)
        if key not in seen and root.is_dir():
            seen.add(key)
            out.append(root)
    return out


def default_namespace_roots(
    *,
    home: Path | None = None,
    repo_root: Path | None = None,
    awpack_dir: Path | None = None,
    repo_packs_dir: Path | None = None,
    toolpacks_dir: Path | None = None,
    bundled_packs_dir: Path | None = None,
) -> list[tuple[str, list[Path]]]:
    """Return ordered ``(namespace, [dirs...])`` roots in deterministic precedence."""
    user_home = home or Path.home()
    checkout_roots = [repo_root] if repo_root is not None else _find_checkout_roots()

    # 1. Local user-installed packs
    local_dirs: list[Path] = []
    env_packs = os.environ.get("AITHER_PACKS_DIR", "").strip()
    if env_packs:
        local_dirs.append(Path(env_packs).expanduser())
    local_dirs.append(user_home / ".aither" / "packs")
    local_dirs.append(user_home / ".aitheros" / "packs")

    # 2. First-party awpack shelf
    awpack_dirs: list[Path] = []
    if awpack_dir is not None:
        awpack_dirs.append(awpack_dir)
    else:
        env_awpack = os.environ.get("AITHER_AWPACK_DIR", "").strip()
        if env_awpack:
            awpack_dirs.append(Path(env_awpack).expanduser())
        for root in checkout_roots:
            cand = root / "awpack" / "packs"
            if cand.is_dir():
                awpack_dirs.append(cand)

    # 3. Repo packs/
    packs_dirs: list[Path] = []
    if repo_packs_dir is not None:
        packs_dirs.append(repo_packs_dir)
    else:
        env_repo_packs = os.environ.get("AITHER_REPO_PACKS_DIR", "").strip()
        if env_repo_packs:
            packs_dirs.append(Path(env_repo_packs).expanduser())
        for root in checkout_roots:
            cand = root / "packs"
            if cand.is_dir():
                packs_dirs.append(cand)

    # 4. Built-in ADK toolpacks & bundled agent packs
    pkg_dir = Path(__file__).resolve().parent
    tp_dirs = [toolpacks_dir] if toolpacks_dir is not None else [pkg_dir / "toolpacks"]
    bundled_dirs = [bundled_packs_dir] if bundled_packs_dir is not None else [pkg_dir / "packs"]

    return [
        ("local", local_dirs),
        ("awpack", awpack_dirs),
        ("packs", packs_dirs),
        ("toolpacks", tp_dirs),
        ("bundled", bundled_dirs),
    ]


def _load_enabled_pack_ids(home: Path | None = None) -> set[str]:
    user_home = home or Path.home()
    for name in ("config.yaml", "config.json"):
        cfg_path = user_home / ".aither" / name
        if not cfg_path.is_file():
            continue
        data = _read_yaml_mapping(cfg_path)
        req = data.get("required_packs")
        if isinstance(req, list):
            return {str(x).strip() for x in req if str(x).strip()}
    return set()


def _merge_entry(existing: PackIndexEntry, incoming: PackIndexEntry) -> None:
    """Merge lower-precedence metadata into an already-discovered entry."""
    if incoming.namespace not in existing.namespaces:
        existing.namespaces.append(incoming.namespace)
    if incoming.installed:
        existing.installed = True
        existing.status = "installed"
    if incoming.enabled:
        existing.enabled = True
    if not existing.summary and incoming.summary:
        existing.summary = incoming.summary
    if not existing.license and incoming.license:
        existing.license = incoming.license
    if existing.version in ("", "local", "0.0.0") and incoming.version not in (
        "",
        "local",
        "0.0.0",
    ):
        existing.version = incoming.version
    for tool in incoming.tools:
        if tool not in existing.tools:
            existing.tools.append(tool)
    for need in incoming.needs:
        if need not in existing.needs:
            existing.needs.append(need)
    for tag in incoming.tags:
        if tag not in existing.tags:
            existing.tags.append(tag)
    for alias in (incoming.id, *incoming.aliases):
        if alias and alias != existing.id and alias not in existing.aliases:
            existing.aliases.append(alias)


def discover_unified_packs(
    *,
    catalog_entries: list[dict[str, Any]] | None = None,
    home: Path | None = None,
    repo_root: Path | None = None,
    awpack_dir: Path | None = None,
    repo_packs_dir: Path | None = None,
    toolpacks_dir: Path | None = None,
    bundled_packs_dir: Path | None = None,
) -> list[PackIndexEntry]:
    """Discover and unify packs across all 4 namespaces + catalog.

    Precedence order:
    ``local`` > ``awpack`` > ``packs`` > ``toolpacks`` > ``bundled`` > ``catalog``.
    """
    enabled_ids = _load_enabled_pack_ids(home=home)
    by_id: dict[str, PackIndexEntry] = {}
    alias_to_id: dict[str, str] = {}

    def _register(entry: PackIndexEntry) -> None:
        # Match by canonical ID or known alias only when colliding across namespaces.
        target_id = entry.id if entry.id in by_id else None
        if target_id is None and entry.id in alias_to_id:
            target_id = alias_to_id[entry.id]
        if target_id is None:
            for alias in entry.aliases:
                if alias in by_id:
                    target_id = alias
                    break

        if target_id is not None:
            _merge_entry(by_id[target_id], entry)
            for alias in (entry.id, *entry.aliases):
                if alias and alias != target_id:
                    alias_to_id.setdefault(alias, target_id)
            return

        by_id[entry.id] = entry
        for alias in entry.aliases:
            if alias and alias != entry.id:
                alias_to_id.setdefault(alias, entry.id)

    ns_roots = default_namespace_roots(
        home=home,
        repo_root=repo_root,
        awpack_dir=awpack_dir,
        repo_packs_dir=repo_packs_dir,
        toolpacks_dir=toolpacks_dir,
        bundled_packs_dir=bundled_packs_dir,
    )
    for namespace, dirs in ns_roots:
        seen_dirs: set[str] = set()
        for base in dirs:
            if not base.is_dir():
                continue
            try:
                key = str(base.resolve())
            except OSError:
                key = str(base)
            if key in seen_dirs:
                continue
            seen_dirs.add(key)
            for child in sorted(base.iterdir(), key=lambda p: p.name):
                entry = parse_pack_dir(
                    child,
                    namespace=namespace,
                    installed=(namespace in ("local", "toolpacks", "bundled")),
                    enabled_ids=enabled_ids,
                )
                if entry is not None:
                    _register(entry)

    for raw in catalog_entries or []:
        if not isinstance(raw, dict):
            continue
        pid = str(raw.get("id") or "").strip()
        if not pid:
            continue
        is_inst = bool(raw.get("installed", False))
        raw_kind = str(raw.get("type") or raw.get("kind") or "tool").strip()
        cat_entry = PackIndexEntry(
            id=pid,
            name=str(raw.get("name") or pid).strip(),
            version=str(raw.get("version") or "1.0.0").strip(),
            kind=raw_kind.replace("_pack", "").replace("_", " "),
            tier=str(raw.get("tier") or "free").strip().lower(),
            summary=str(raw.get("description") or raw.get("summary") or "").strip(),
            namespace="catalog",
            source_path="",
            manifest_file="",
            installed=is_inst,
            enabled=(pid in enabled_ids),
            status="installed" if is_inst else "available",
            tools=_extract_tools(raw),
            needs=_extract_str_list(raw, "needs", "packs"),
            tags=_extract_str_list(raw, "tags"),
            aliases=_aliases_for(pid, "", raw),
            namespaces=["catalog"],
        )
        _register(cat_entry)

    precedence_rank = {ns: idx for idx, ns in enumerate(NAMESPACE_PRECEDENCE)}
    return sorted(
        by_id.values(),
        key=lambda e: (precedence_rank.get(e.namespace, 99), e.id.lower()),
    )


def resolve_pack(
    pack_ref: str,
    *,
    catalog_entries: list[dict[str, Any]] | None = None,
    home: Path | None = None,
    repo_root: Path | None = None,
    awpack_dir: Path | None = None,
    repo_packs_dir: Path | None = None,
    toolpacks_dir: Path | None = None,
    bundled_packs_dir: Path | None = None,
) -> PackIndexEntry | None:
    """Resolve a pack by canonical ID, alias, or directory path."""
    ref = (pack_ref or "").strip()
    if not ref:
        return None
    candidate = Path(ref).expanduser()
    if candidate.is_dir():
        parsed = parse_pack_dir(candidate, namespace="local", installed=True)
        if parsed is not None:
            return parsed
    elif candidate.is_file() and candidate.name in (
        "pack.aither.yaml",
        "pack.yaml",
        ".toolpack.yaml",
        "brain_pack.yaml",
        "agent.yaml",
    ):
        parsed = parse_pack_dir(candidate.parent, namespace="local", installed=True)
        if parsed is not None:
            return parsed

    entries = discover_unified_packs(
        catalog_entries=catalog_entries,
        home=home,
        repo_root=repo_root,
        awpack_dir=awpack_dir,
        repo_packs_dir=repo_packs_dir,
        toolpacks_dir=toolpacks_dir,
        bundled_packs_dir=bundled_packs_dir,
    )
    for entry in entries:
        if entry.id == ref:
            return entry
    ref_lower = ref.lower()
    for entry in entries:
        if entry.id.lower() == ref_lower or ref_lower in {a.lower() for a in entry.aliases}:
            return entry
    return None


def format_pack_show(entry: PackIndexEntry, *, as_json: bool = False) -> str:
    """Format a :class:`PackIndexEntry` for ``adk pack show``."""
    v2 = entry.to_v2_dict()
    if as_json:
        return json.dumps(v2, indent=2)
    lines = [
        f"apiVersion: {v2['apiVersion']}",
        f"id:         {v2['id']}",
        f"name:       {v2['name']}",
        f"kind:       {v2['kind']}",
        f"version:    {v2['version']}",
        f"tier:       {v2['tier']}",
        f"namespace:  {v2['namespace']} (sources: {', '.join(v2['namespaces'])})",
        f"status:     {'installed' if v2['installed'] else 'available'}"
        + (" [enabled]" if v2["enabled"] else ""),
    ]
    if v2["aliases"]:
        lines.append(f"aliases:    {', '.join(v2['aliases'])}")
    if v2["summary"]:
        lines.append(f"summary:    {v2['summary']}")
    if v2["source_path"]:
        lines.append(f"source:     {v2['source_path']}")
    tools = v2["provides"]["tools"]
    if tools:
        preview = ", ".join(tools[:12])
        suffix = f" (+{len(tools) - 12} more)" if len(tools) > 12 else ""
        lines.append(f"tools ({len(tools)}): {preview}{suffix}")
    needs = v2["requires"]["packs"]
    if needs:
        lines.append(f"needs:      {', '.join(needs)}")
    return "\n".join(lines)
