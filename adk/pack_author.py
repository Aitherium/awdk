"""Pack authoring: scaffold, validate, load-test and bundle a tool pack.

The consumer half of packs (``adk pack install|list|update|remove``) has existed for
a long time; the AUTHOR half did not, so a community developer had to copy an
in-tree pack by hand and learn its manifest from the loader's source. This module
is that missing half, as four verbs:

    adk pack new <id>          scaffold a working pack (manifest, one tool, test, README)
    adk pack validate <dir>    static checks -- nothing is imported or executed
    adk pack dev <dir>         load it through the REAL loader into a REAL ToolRegistry
    adk pack build <dir>       a reproducible .tar.gz + .sha256 ready to publish
    adk pack keygen            an ed25519 signing keypair (private key mode 600)
    adk pack sign <dir|tgz>    build if needed, then write the .sig sidecar
    adk pack verify <tgz>      check a bundle against its .sig before you install it

``validate`` never imports the pack: a manifest check that runs the code under test
is a check an author cannot safely run on someone else's pack. ``dev`` is the one
verb that executes it, and says so.

``build`` produced a hash, and a hash cannot tell you who made the bytes -- anyone
can rebuild and re-hash. ``sign`` is what lets a machine that has never met the
publisher decide whether to run their code, and it is the same ed25519 format
``adk pack install`` already verifies.

Every verb exits 0 clean, 1 on a finding, 2 when it could not judge.
"""
from __future__ import annotations

import ast
import gzip
import hashlib
import io
import json
import logging
import os
import re
import tarfile
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

MANIFEST = ".toolpack.yaml"
PACK_V2_MANIFEST = "pack.yaml"
PACK_V2_SCHEMA = "aither.pack/v2"
SCAFFOLD_KINDS = ("toolpack", "skillpack", "agent", "app", "bundle")
VALID_PACK_V2_KINDS = ("toolpack", "tools", "skillpack", "agent", "ui", "app", "bundle")

VALID_EXTENSION_ROLES = ("app", "utility", "hud", "panel", "service")
VALID_EXTENSION_RUNTIMES = ("web", "web-host", "electron-pane", "gtk4", "binary", "webapp")
EXT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}$")
SAFE_APP_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{2,128}$")
SAFE_CAP_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")
_BARE_LOCALHOST_APP_RE = re.compile(
    r"^chrome-(?:127\.0\.0\.1|localhost|\[::1\]|::1|0\.0\.0\.0)(?:_[0-9]+)?__?(?:-default)?$",
    re.IGNORECASE,
)
_FORBIDDEN_GENERIC_APP_IDS = frozenset({
    "chromium", "chromium-browser", "google-chrome", "brave-browser",
    "firefox", "desk", "electron", "kitty", "alacritty", "foot", "ghostty", "*", ".*",
})
_DANGEROUS_URL_SCHEMES = frozenset({"javascript", "data", "vbscript", "file", "about", "blob"})
_SHELL_INJECTION_TOKENS = (";", "&&", "||", "|", "`", "$(", "\n", "\r", "\x00")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---(?:\s*\n|\s*\Z)", re.S)

#: Lowercase, starts with a letter, 3-64 chars of [a-z0-9._-].
ID_RE = re.compile(r"^[a-z][a-z0-9._-]{2,63}$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")

#: First-party namespaces. A community pack claiming one would shadow or impersonate
#: a pack the platform ships, and discovery is first-dir-wins.
RESERVED_PREFIXES = ("aither", "aitherium", "adk", "awdk")

KNOWN_TIERS = ("community", "free", "builder", "professional", "enterprise")

#: Secret shapes that must never ship inside a pack. Matches are reported by file
#: and line only; the value is never echoed.
SECRET_RES = (
    re.compile(r"sk-ant-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bsk-[A-Za-z0-9]{32,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:sk|pk)_live_[A-Za-z0-9]{16,}"),
    re.compile(r"\bxox[bpas]-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)

#: Never bundled: build output, caches, VCS metadata, local env files.
EXCLUDE_DIRS = {"__pycache__", ".git", ".pytest_cache", ".ruff_cache", ".venv", "dist"}
EXCLUDE_SUFFIXES = (".pyc", ".pyo")
EXCLUDE_NAMES = {".env", ".DS_Store"}


@dataclass
class Finding:
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.code} {self.message}"


@dataclass
class Report:
    pack_dir: Path
    manifest: dict = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    judged: bool = True

    @property
    def ok(self) -> bool:
        return self.judged and not self.findings

    @property
    def exit_code(self) -> int:
        if not self.judged:
            return 2
        return 1 if self.findings else 0

    def add(self, code: str, message: str) -> None:
        self.findings.append(Finding(code, message))


# ── validate ─────────────────────────────────────────────────────────────────────


def _load_yaml(path: Path) -> dict:
    import yaml

    data = yaml.safe_load(path.read_text("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("manifest is not a mapping")
    return data


def _defines_register(init: Path) -> bool:
    """True when __init__.py defines a top-level ``register`` -- by AST, never import."""
    try:
        tree = ast.parse(init.read_text("utf-8"), filename=str(init))
    except (SyntaxError, UnicodeDecodeError):
        return False
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "register":
            return True
        if isinstance(node, ast.ImportFrom):
            if any((a.asname or a.name) == "register" for a in node.names):
                return True
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "register" for t in node.targets):
                return True
    return False


def iter_pack_files(pack_dir: Path):
    """Every file that belongs in the bundle, sorted, relative to pack_dir."""
    out = []
    for root, dirs, files in os.walk(pack_dir):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDE_DIRS)
        for name in files:
            if name in EXCLUDE_NAMES or name.endswith(EXCLUDE_SUFFIXES):
                continue
            out.append(Path(root, name).relative_to(pack_dir))
    return sorted(out, key=lambda p: p.as_posix())


def _safe_rel_path(pack_dir: Path, rel: str) -> Path | None:
    """Resolve *rel* strictly inside *pack_dir*, or None on traversal / absolute paths."""
    raw = str(rel or "").strip().replace("\\", "/")
    if not raw or raw.startswith(("/", "~")) or "\x00" in raw:
        return None
    parts = raw.split("/")
    if any(p in ("", "..") for p in parts):
        return None
    root = pack_dir.resolve()
    cand = (root / raw).resolve()
    try:
        cand.relative_to(root)
    except ValueError:
        return None
    return cand


def detect_pack_kind(pack_dir: str | Path) -> str:
    """Return canonical pack kind (toolpack|skillpack|agent|ui|bundle) without running code."""
    d = Path(pack_dir)
    pf = d / PACK_V2_MANIFEST
    if pf.is_file():
        try:
            data = _load_yaml(pf)
            k = str(data.get("kind") or "").strip().lower()
            if k == "app":
                return "ui"
            if k == "tools":
                return "toolpack"
            if k:
                return k
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not read %s: %s", pf, exc)
    if (d / MANIFEST).is_file():
        return "toolpack"
    if (d / "extension.json").is_file():
        return "ui"
    if (d / "agent.yaml").is_file():
        return "agent"
    if (d / "SKILL.md").is_file():
        return "skillpack"
    return "toolpack"


def marketplace_kind_for(pack_kind: str) -> str:
    """Map an author/AWPACK kind to a Genesis community marketplace listing kind."""
    mapping = {
        "toolpack": "tool",
        "tools": "tool",
        "tool": "tool",
        "skillpack": "skill",
        "skill": "skill",
        "agent": "agent",
        "ui": "app",
        "app": "app",
        "bundle": "bundle",
    }
    return mapping.get(str(pack_kind or "").strip().lower(), "tool")


def validate_skill_md(path: Path, rep: Report, *, rel_label: str = "SKILL.md") -> dict:
    """Statically validate SKILL.md YAML frontmatter (requires name and description)."""
    if not path.is_file():
        rep.add("PKA011", f"skill file {rel_label!r} does not exist")
        return {}
    try:
        text = path.read_text("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        rep.add("PKA011", f"skill file {rel_label!r} is unreadable: {exc}")
        return {}
    m = _FRONTMATTER_RE.match(text)
    if not m:
        rep.add("PKA011", f"{rel_label} must start with YAML frontmatter (--- ... ---)")
        return {}
    try:
        import yaml

        fm = yaml.safe_load(m.group(1))
    except ImportError:
        rep.judged = False
        rep.add("PKA000", "PyYAML is not installed; cannot parse skill frontmatter")
        return {}
    except Exception as exc:  # noqa: BLE001
        rep.add("PKA011", f"{rel_label} frontmatter does not parse: {type(exc).__name__}: {exc}")
        return {}
    if not isinstance(fm, dict):
        rep.add("PKA011", f"{rel_label} frontmatter must be a YAML mapping")
        return {}
    for key in ("name", "description"):
        if not str(fm.get(key) or "").strip():
            rep.add("PKA011", f"{rel_label} frontmatter missing required `{key}`")
    return fm


def validate_agent_yaml(
    path: Path,
    rep: Report,
    *,
    pack_dir: Path,
    rel_label: str = "agent.yaml",
    require_soul: bool = False,
) -> dict:
    """Statically validate an ``agent.yaml`` manifest + referenced soul/brain_pack files."""
    if not path.is_file():
        rep.add("PKA012", f"agent manifest {rel_label!r} does not exist")
        return {}
    try:
        data = _load_yaml(path)
    except ImportError:
        rep.judged = False
        rep.add("PKA000", "PyYAML is not installed; cannot read agent.yaml")
        return {}
    except Exception as exc:  # noqa: BLE001
        rep.add("PKA012", f"{rel_label} does not parse: {type(exc).__name__}: {exc}")
        return {}
    for key in ("name", "description"):
        if not str(data.get(key) or "").strip():
            rep.add("PKA012", f"{rel_label} missing required `{key}`")
    ver = str(data.get("version") or "").strip()
    if not ver or not SEMVER_RE.match(ver):
        rep.add("PKA012", f"{rel_label} version {ver!r} must be semver (e.g. 0.1.0)")

    soul_ref = str(data.get("soul") or ("SOUL.md" if require_soul else "")).strip()
    if soul_ref:
        soul_path = _safe_rel_path(pack_dir, soul_ref)
        if soul_path is None or not soul_path.is_file():
            rep.add("PKA012", f"{rel_label} references missing soul file {soul_ref!r}")
        elif not soul_path.read_text("utf-8", errors="replace").strip():
            rep.add("PKA012", f"soul file {soul_ref!r} is empty")

    bp_ref = str(data.get("brain_pack") or "").strip()
    bp_path = None
    if bp_ref and bp_ref.endswith((".yaml", ".yml")):
        bp_path = _safe_rel_path(pack_dir, bp_ref)
        if bp_path is None or not bp_path.is_file():
            rep.add("PKA012", f"{rel_label} references missing brain_pack {bp_ref!r}")
            bp_path = None
    elif (pack_dir / "brain_pack.yaml").is_file():
        bp_path = pack_dir / "brain_pack.yaml"
    if bp_path is not None:
        try:
            _load_yaml(bp_path)
        except Exception as exc:  # noqa: BLE001
            rep.add("PKA012", f"{bp_path.name} does not parse: {type(exc).__name__}: {exc}")
    return data


def validate_extension_json(
    path: Path,
    rep: Report,
    *,
    pack_dir: Path,
    rel_label: str = "extension.json",
) -> dict:
    """Statically validate an AitherOS schema v1 ``extension.json`` manifest."""
    if not path.is_file():
        rep.add("PKA013", f"extension manifest {rel_label!r} does not exist")
        return {}
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        rep.add("PKA013", f"{rel_label} is not valid JSON: {exc}")
        return {}
    if not isinstance(data, dict):
        rep.add("PKA013", f"{rel_label} must be a JSON object")
        return {}

    schema = data.get("schema")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema != 1:
        rep.add("PKA013", f"{rel_label} `schema` must be integer 1")

    ext_id = data.get("id")
    if not isinstance(ext_id, str) or not EXT_ID_RE.match(ext_id):
        rep.add("PKA013", f"{rel_label} `id` {ext_id!r} must match {EXT_ID_RE.pattern}")

    name = data.get("name")
    if (
        not isinstance(name, str)
        or not name.strip()
        or len(name.strip()) > 120
        or any(ch in name for ch in ("\n", "\r", "\x00"))
    ):
        rep.add(
            "PKA013",
            f"{rel_label} `name` must be a non-empty single-line string (<= 120 chars)",
        )

    role = data.get("role")
    if not isinstance(role, str) or role not in VALID_EXTENSION_ROLES:
        rep.add("PKA013", f"{rel_label} `role` must be one of {', '.join(VALID_EXTENSION_ROLES)}")

    runtime = data.get("runtime")
    if not isinstance(runtime, str) or runtime not in VALID_EXTENSION_RUNTIMES:
        rep.add(
            "PKA013",
            f"{rel_label} `runtime` must be one of {', '.join(VALID_EXTENSION_RUNTIMES)}",
        )

    entry = data.get("entry")
    if not isinstance(entry, str) or not entry.strip():
        rep.add("PKA013", f"{rel_label} `entry` must be a non-empty string")
    else:
        ev = entry.strip()
        if any(tok in ev for tok in _SHELL_INJECTION_TOKENS):
            rep.add("PKA013", f"{rel_label} `entry` contains disallowed shell/control characters")
        elif "://" in ev:
            scheme = ev.split("://", 1)[0].lower()
            if scheme in _DANGEROUS_URL_SCHEMES or scheme not in ("http", "https"):
                rep.add("PKA013", f"{rel_label} `entry` URL has disallowed scheme {scheme!r}")
        elif (
            ":" in ev
            and not ev.startswith(("/", "~", "./"))
            and ev.split(":", 1)[0].lower() in _DANGEROUS_URL_SCHEMES
        ):
            rep.add("PKA013", f"{rel_label} `entry` has disallowed URI scheme")
        elif ".." in ev.replace("\\", "/").split("/"):
            rep.add("PKA013", f"{rel_label} `entry` contains unsafe path traversal ('..')")
        elif runtime in ("web", "web-host") and not ev.startswith(("/", "~")):
            target = _safe_rel_path(pack_dir, ev)
            if target is None or not target.exists():
                rep.add("PKA013", f"{rel_label} `entry` {ev!r} does not exist in pack")

    app_id = data.get("app_id")
    if not isinstance(app_id, str) or not app_id.strip():
        rep.add("PKA013", f"{rel_label} `app_id` must be a non-empty string")
    else:
        aid = app_id.strip()
        if _BARE_LOCALHOST_APP_RE.match(aid):
            rep.add("PKA013", f"{rel_label} `app_id` {aid!r} collides with bare localhost class")
        elif aid.lower() in _FORBIDDEN_GENERIC_APP_IDS:
            rep.add("PKA013", f"{rel_label} `app_id` {aid!r} is a reserved generic window class")
        elif ".." in aid or not SAFE_APP_ID_RE.match(aid):
            rep.add("PKA013", f"{rel_label} `app_id` {aid!r} contains invalid characters")

    caps = data.get("capabilities")
    if not isinstance(caps, list):
        rep.add("PKA013", f"{rel_label} `capabilities` must be a list of strings")
    else:
        for idx, cap in enumerate(caps):
            if not isinstance(cap, str) or not SAFE_CAP_RE.match(cap.strip()):
                rep.add(
                    "PKA013",
                    f"{rel_label} `capabilities[{idx}]` is not a valid capability token",
                )

    return data


def _validate_toolpack_facet(pack_dir: Path, data: dict, rep: Report) -> None:
    """Validate toolpack-specific entry points (PKA005) and asset refs (PKA006)."""
    modules = data.get("tool_modules") or []
    mcp_server = data.get("mcp_server") or {}
    init = pack_dir / "__init__.py"
    if not modules:
        if init.is_file():
            if not _defines_register(init):
                rep.add("PKA005", "__init__.py does not define register(registry) -> int")
        elif not mcp_server:
            rep.add("PKA005", "no entry point: add __init__.py with register(registry), "
                              "list tool_modules, or declare an mcp_server")

    for key in ("persona_fragments",):
        for rel in data.get(key) or []:
            rel = str(rel)
            if rel.endswith((".md", ".txt")) and not (pack_dir / rel).is_file():
                rep.add("PKA006", f"{key} names {rel!r}, which does not exist")
    ui = data.get("ui") or {}
    if isinstance(ui, dict) and ui.get("assets_dir"):
        if not (pack_dir / str(ui["assets_dir"])).is_dir():
            rep.add("PKA006", f"ui.assets_dir {ui['assets_dir']!r} does not exist")


def validate_pack_hygiene(pack_dir: Path, rep: Report) -> None:
    """Check symlink prohibition (PKA007) and secret-shaped strings (PKA008)."""
    for root, dirs, files in os.walk(pack_dir):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
        for name in dirs + files:
            p = Path(root, name)
            if p.is_symlink():
                rep.add("PKA007", f"symlink not allowed in a pack: {p.relative_to(pack_dir)}")

    for rel in iter_pack_files(pack_dir):
        p = pack_dir / rel
        if p.is_symlink():
            continue
        try:
            text = p.read_text("utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if any(r.search(line) for r in SECRET_RES):
                rep.add("PKA008", f"secret-shaped string at {rel.as_posix()}:{lineno} "
                                  f"(value not shown) -- move it to the vault or env")


def validate(pack_dir: str | Path, *, community: bool = True) -> Report:
    """Static validation for all 5 pack kinds. Imports nothing, executes nothing.

    PKA001 manifest present and parses        PKA009 tier is a known tier
    PKA002 id shape                           PKA010 pack.yaml schema/kind valid
    PKA003 id not in a reserved namespace     PKA011 SKILL.md frontmatter valid
    PKA004 version is semver, name+desc set   PKA012 agent.yaml + SOUL.md valid
    PKA005 entry point exposes register()     PKA013 extension.json schema v1 valid
    PKA006 ui/persona files exist             PKA014 bundle provides facets valid
    PKA007 no symlinks
    PKA008 no secret-shaped strings
    """
    pack_dir = Path(pack_dir)
    rep = Report(pack_dir=pack_dir)
    if not pack_dir.is_dir():
        rep.judged = False
        rep.add("PKA000", f"not a directory: {pack_dir}")
        return rep

    pack_mf = pack_dir / PACK_V2_MANIFEST
    tool_mf = pack_dir / MANIFEST
    is_v2 = pack_mf.is_file()
    mf = pack_mf if is_v2 else tool_mf

    if not mf.is_file():
        rep.add("PKA001", f"{MANIFEST} (or {PACK_V2_MANIFEST}) not found in {pack_dir}")
        return rep
    try:
        data = _load_yaml(mf)
    except ImportError:
        rep.judged = False
        rep.add("PKA000", "PyYAML is not installed; cannot read the manifest")
        return rep
    except Exception as exc:  # noqa: BLE001 -- any parse failure is the finding
        rep.add("PKA001", f"{mf.name} does not parse: {type(exc).__name__}: {exc}")
        return rep

    # First-party awpack shelf packages ship a legacy v1 shelf `pack.yaml`
    # (id/version/summary/runtime/tools, no `schema`/`apiVersion`) alongside
    # `.toolpack.yaml`. When `.toolpack.yaml` is present and `pack.yaml` does
    # not declare a v2 schema, validate `.toolpack.yaml` as a v1 toolpack.
    if (
        is_v2
        and tool_mf.is_file()
        and not str(data.get("schema") or data.get("apiVersion") or "").strip()
    ):
        is_v2 = False
        mf = tool_mf
        try:
            data = _load_yaml(mf)
        except Exception as exc:  # noqa: BLE001 -- any parse failure is the finding
            rep.add("PKA001", f"{mf.name} does not parse: {type(exc).__name__}: {exc}")
            return rep
    rep.manifest = data

    kind = "toolpack"
    if is_v2:
        schema = str(data.get("schema") or data.get("apiVersion") or "").strip()
        if schema != PACK_V2_SCHEMA:
            rep.add(
                "PKA010",
                f"{PACK_V2_MANIFEST} `schema` must be {PACK_V2_SCHEMA!r}, got {schema!r}",
            )
        raw_kind = str(data.get("kind") or "").strip().lower()
        if raw_kind not in VALID_PACK_V2_KINDS:
            rep.add(
                "PKA010",
                f"{PACK_V2_MANIFEST} `kind` {raw_kind!r} must be one of "
                f"{', '.join(VALID_PACK_V2_KINDS)}",
            )
            kind = raw_kind
        else:
            kind = "toolpack" if raw_kind == "tools" else ("ui" if raw_kind == "app" else raw_kind)

    pid = str(data.get("id") or "").strip()
    if not pid:
        rep.add("PKA002", "manifest has no `id`")
    elif not ID_RE.match(pid):
        rep.add("PKA002", f"id {pid!r} must match {ID_RE.pattern}")
    elif community and pid.split(".")[0].split("-")[0] in RESERVED_PREFIXES:
        rep.add("PKA003", f"id {pid!r} uses a reserved first-party namespace "
                          f"({', '.join(RESERVED_PREFIXES)}); prefix it with your handle, "
                          f"e.g. yourname.{pid.split('.')[-1]}")

    version = str(data.get("version") or "").strip()
    if not SEMVER_RE.match(version):
        rep.add("PKA004", f"version {version!r} is not semver (e.g. 0.1.0)")
    for key in ("name", "description"):
        if not str(data.get(key) or "").strip():
            rep.add("PKA004", f"manifest has no `{key}`")

    tier = str(data.get("tier") or "free").lower()
    if tier not in KNOWN_TIERS:
        rep.add("PKA009", f"tier {tier!r} is not one of {', '.join(KNOWN_TIERS)}")

    provides = data.get("provides") if isinstance(data.get("provides"), dict) else {}

    if kind == "toolpack":
        _validate_toolpack_facet(pack_dir, data, rep)
    elif kind == "skillpack":
        raw_skills = provides.get("skills")
        skill_refs = raw_skills if isinstance(raw_skills, list) and raw_skills else ["SKILL.md"]
        for rel in skill_refs:
            rel_s = str(rel or "").strip()
            target = _safe_rel_path(pack_dir, rel_s)
            if target is None:
                rep.add("PKA011", f"unsafe skill path in provides.skills: {rel_s!r}")
                continue
            validate_skill_md(target, rep, rel_label=rel_s)
    elif kind == "agent":
        raw_agents = provides.get("agents")
        agent_refs = (
            raw_agents if isinstance(raw_agents, list) and raw_agents else ["agent.yaml"]
        )
        for rel in agent_refs:
            rel_s = str(rel or "").strip()
            target = _safe_rel_path(pack_dir, rel_s)
            if target is None:
                rep.add("PKA012", f"unsafe agent manifest path: {rel_s!r}")
                continue
            validate_agent_yaml(target, rep, pack_dir=pack_dir, rel_label=rel_s, require_soul=True)
        # Validate any bundled skills inside skills/
        skills_dir = pack_dir / "skills"
        if skills_dir.is_dir():
            for sk in sorted(skills_dir.rglob("SKILL.md")):
                validate_skill_md(sk, rep, rel_label=sk.relative_to(pack_dir).as_posix())
    elif kind == "ui":
        raw_exts = provides.get("ui_extensions")
        ext_refs = (
            raw_exts if isinstance(raw_exts, list) and raw_exts else ["extension.json"]
        )
        for rel in ext_refs:
            rel_s = str(rel or "").strip()
            target = _safe_rel_path(pack_dir, rel_s)
            if target is None:
                rep.add("PKA013", f"unsafe extension manifest path: {rel_s!r}")
                continue
            validate_extension_json(target, rep, pack_dir=pack_dir, rel_label=rel_s)
    elif kind == "bundle":
        if not isinstance(data.get("provides"), dict) or not any(
            bool(data["provides"].get(k)) for k in ("tools", "skills", "agents", "ui_extensions")
        ):
            rep.add(
                "PKA014",
                "bundle `provides` must declare at least one of "
                "tools, skills, agents, ui_extensions",
            )
        else:
            tool_refs = provides.get("tools") or []
            if isinstance(tool_refs, list) and tool_refs:
                if tool_mf.is_file():
                    try:
                        tp_data = _load_yaml(tool_mf)
                        _validate_toolpack_facet(pack_dir, tp_data, rep)
                    except Exception as exc:  # noqa: BLE001
                        rep.add("PKA001", f"{MANIFEST} does not parse: {type(exc).__name__}: {exc}")
                else:
                    rep.add(
                        "PKA014",
                        "bundle declares provides.tools but .toolpack.yaml is missing",
                    )
            elif tool_mf.is_file():
                try:
                    _validate_toolpack_facet(pack_dir, _load_yaml(tool_mf), rep)
                except Exception as exc:  # noqa: BLE001
                    rep.add("PKA001", f"{MANIFEST} does not parse: {type(exc).__name__}: {exc}")

            skill_refs = provides.get("skills") or []
            if isinstance(skill_refs, list):
                for rel in skill_refs:
                    rel_s = str(rel or "").strip()
                    target = _safe_rel_path(pack_dir, rel_s)
                    if target is None:
                        rep.add("PKA011", f"unsafe skill path in provides.skills: {rel_s!r}")
                    else:
                        validate_skill_md(target, rep, rel_label=rel_s)
            elif (pack_dir / "SKILL.md").is_file():
                validate_skill_md(pack_dir / "SKILL.md", rep, rel_label="SKILL.md")

            agent_refs = provides.get("agents") or []
            if isinstance(agent_refs, list):
                for rel in agent_refs:
                    rel_s = str(rel or "").strip()
                    target = _safe_rel_path(pack_dir, rel_s)
                    if target is None:
                        rep.add("PKA012", f"unsafe agent path in provides.agents: {rel_s!r}")
                    else:
                        validate_agent_yaml(
                            target, rep, pack_dir=pack_dir, rel_label=rel_s, require_soul=True
                        )
            elif (pack_dir / "agent.yaml").is_file():
                validate_agent_yaml(
                    pack_dir / "agent.yaml", rep, pack_dir=pack_dir, require_soul=True
                )

            ext_refs = provides.get("ui_extensions") or []
            if isinstance(ext_refs, list):
                for rel in ext_refs:
                    rel_s = str(rel or "").strip()
                    target = _safe_rel_path(pack_dir, rel_s)
                    if target is None:
                        rep.add("PKA013", f"unsafe ui_extension path: {rel_s!r}")
                    else:
                        validate_extension_json(target, rep, pack_dir=pack_dir, rel_label=rel_s)
            elif (pack_dir / "extension.json").is_file():
                validate_extension_json(pack_dir / "extension.json", rep, pack_dir=pack_dir)

    # Defense-in-depth: if an extra extension.json is shipped inside any non-UI/non-bundle
    # pack, statically validate it too so no malformed/traversal extension.json passes.
    if kind not in ("ui", "bundle") and (pack_dir / "extension.json").is_file():
        validate_extension_json(pack_dir / "extension.json", rep, pack_dir=pack_dir)

    validate_pack_hygiene(pack_dir, rep)
    return rep


# ── new ──────────────────────────────────────────────────────────────────────────

_MANIFEST_TMPL = """\
id: {pid}
name: {title}
version: 0.1.0
description: >-
  {title} -- a community tool pack for awdk agents. Replace this line with one
  sentence that says what an agent can do once the pack is installed.
category: tool_packs
tier: community
author: {author}
tags: [community]

# Empty -> the loader file-loads __init__.py and calls register(registry).
tool_modules: []

# Tools that need a key read it at call time (env, ~/.aither/provider_keys.json or
# the vault) and fail soft with guidance. Never put a key in this folder.
entitlements: []
"""

_INIT_TMPL = '''\
"""{title} -- awdk tool pack.

The loader calls ``register(registry)`` and expects the number of tools registered.
One bad tool must never sink the pack, so each registration is guarded.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

TOOL_NAMES = ["{fn}"]


def register(registry) -> int:
    from . import tools

    n = 0
    for name in TOOL_NAMES:
        fn = getattr(tools, name, None)
        if not callable(fn):
            continue
        try:
            registry.register(fn)
            n += 1
        except Exception as exc:  # noqa: BLE001 -- one bad tool != a dead pack
            logger.debug("{pid}: skip %s: %s", name, exc)
    return n
'''

_TOOLS_TMPL = '''\
"""Tools exposed by {pid}. The docstring and type hints ARE the tool schema the
agent sees, so write them for the model: say what the tool returns and when to
use it."""
from __future__ import annotations


def {fn}(text: str) -> str:
    """Echo `text` back, reversed. Replace this with your first real tool."""
    return text[::-1]
'''

_TEST_TMPL = '''\
"""Runs the pack through the same loader and registry an agent uses."""
from pathlib import Path

from adk.pack_author import dev_load


def test_pack_registers_its_tools():
    res = dev_load(Path(__file__).resolve().parent.parent)
    assert res.ok, res.error
    assert "{fn}" in res.tool_names
'''

_README_TMPL = """\
# {title}

A community tool pack for [awdk](https://pypi.org/project/awdk/) agents.

```bash
adk pack validate .     # static checks -- imports nothing
adk pack dev .          # load through the real loader, list the tools
adk pack build .        # {pid}-0.1.0.tar.gz + .sha256
```

Install it on any awnix box or awdk install by copying the folder into
`~/.aitheros/packs/`, or point `AITHER_TOOLPACK_DIRS` at its parent while developing.

License: Apache-2.0 (change it if you prefer).
"""


_SKILL_PACK_YAML_TMPL = """\
schema: aither.pack/v2
kind: skillpack
id: {pid}
name: {title}
version: 0.1.0
description: >-
  {title} -- a community skill pack for awdk agents.
tier: community
author: {author}
tags: [community, skill]
provides:
  skills:
    - SKILL.md
"""

_SKILL_MD_TMPL = """\
---
name: {slug}
description: {title} -- reusable workflow guidance for awdk agents.
---

# {title}

Use this skill when performing tasks related to {title}.

## Steps
1. Inspect the workspace and gather required inputs.
2. Execute the workflow carefully and verify all outputs.
"""

_SKILL_TEST_TMPL = '''\
"""Static validation test for skill pack {pid}."""
from pathlib import Path

from adk.pack_author import validate


def test_skill_pack_validates():
    root = Path(__file__).resolve().parent.parent
    rep = validate(root)
    assert rep.ok, rep.findings
    text = (root / "SKILL.md").read_text(encoding="utf-8")
    assert "name:" in text and "description:" in text
'''

_AGENT_PACK_YAML_TMPL = """\
schema: aither.pack/v2
kind: agent
id: {pid}
name: {title}
version: 0.1.0
description: >-
  {title} -- a community agent persona and capability pack for awdk.
tier: community
author: {author}
tags: [community, agent]
provides:
  agents:
    - agent.yaml
  skills:
    - skills/{slug}/SKILL.md
"""

_AGENT_YAML_TMPL = """\
id: {pid}
name: {slug}
identity: {slug}
version: "0.1.0"
description: "{title} -- specialist community agent pack."
brain_pack: brain_pack.yaml
soul: SOUL.md
capabilities:
  - LLM_INFERENCE
  - FILE_IO
skills:
  - {slug}
"""

_SOUL_MD_TMPL = """\
# {title}

## Identity
You are {title} (`{pid}`), a focused specialist agent.

## Principles
- Verify workspace state before making changes.
- Keep answers concise, accurate, and reproducible.
"""

_BRAIN_PACK_YAML_TMPL = """\
app_name: {title}
identity: {slug}
system_prompt: |
  You are {title}, a focused specialist agent.
welcome_message: "{title} is online."
tools: []
"""

_AGENT_TEST_TMPL = '''\
"""Static validation test for agent pack {pid}."""
from pathlib import Path
import yaml

from adk.pack_author import validate


def test_agent_pack_validates():
    root = Path(__file__).resolve().parent.parent
    rep = validate(root)
    assert rep.ok, rep.findings
    agent_cfg = yaml.safe_load((root / "agent.yaml").read_text(encoding="utf-8"))
    assert agent_cfg["name"] and agent_cfg["version"]
    assert (root / "SOUL.md").is_file()
    assert (root / "brain_pack.yaml").is_file()
'''

_APP_PACK_YAML_TMPL = """\
schema: aither.pack/v2
kind: ui
id: {pid}
name: {title}
version: 0.1.0
description: >-
  {title} -- a community AitherOS UI extension app.
tier: community
author: {author}
tags: [community, ui, app]
provides:
  ui_extensions:
    - extension.json
"""

_UI_HTML_TMPL = """\
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>{title}</title>
  <style>
    body {{
      margin: 0;
      font-family: system-ui, sans-serif;
      background: #0b0d12;
      color: #f1f5f9;
      display: grid;
      place-items: center;
      min-height: 100vh;
    }}
    main {{
      background: #141821;
      border: 1px solid rgba(255, 255, 255, 0.12);
      border-radius: 12px;
      padding: 24px 28px;
      max-width: 520px;
    }}
  </style>
</head>
<body>
  <main>
    <h1>{title}</h1>
    <p>AitherOS UI Extension (<code>{slug}</code>)</p>
  </main>
</body>
</html>
"""

_APP_TEST_TMPL = '''\
"""Static validation test for UI extension pack {pid}."""
import json
from pathlib import Path

from adk.pack_author import validate


def test_app_pack_validates():
    root = Path(__file__).resolve().parent.parent
    rep = validate(root)
    assert rep.ok, rep.findings
    ext = json.loads((root / "extension.json").read_text(encoding="utf-8"))
    assert ext["schema"] == 1
    assert ext["runtime"] == "web"
    assert (root / ext["entry"]).is_file()
'''

_BUNDLE_PACK_YAML_TMPL = """\
schema: aither.pack/v2
kind: bundle
id: {pid}
name: {title}
version: 0.1.0
description: >-
  {title} -- composite bundle providing tools, skills, agent persona, and UI extension.
tier: community
author: {author}
tags: [community, bundle]
provides:
  tools:
    - .toolpack.yaml
  skills:
    - SKILL.md
  agents:
    - agent.yaml
  ui_extensions:
    - extension.json
"""

_BUNDLE_TOOLPACK_TMPL = """\
id: {pid}
name: {title}
version: 0.1.0
description: >-
  {title} -- tool facet of composite bundle {pid}.
category: tool_packs
tier: community
author: {author}
tags: [community, bundle]
tool_modules: []
skills:
  - SKILL.md
entitlements: []
"""

_BUNDLE_TEST_TMPL = '''\
"""End-to-end validation test for composite bundle {pid}."""
import json
from pathlib import Path

from adk.pack_author import dev_load, validate


def test_bundle_validates_and_loads_tools():
    root = Path(__file__).resolve().parent.parent
    rep = validate(root)
    assert rep.ok, rep.findings
    res = dev_load(root)
    assert res.ok, res.error
    assert "{fn}" in res.tool_names
    ext = json.loads((root / "extension.json").read_text(encoding="utf-8"))
    assert ext["schema"] == 1
    assert (root / "SKILL.md").is_file()
    assert (root / "agent.yaml").is_file()
    assert (root / "SOUL.md").is_file()
'''

_GENERIC_README_TMPL = """\
# {title}

A community `{kind}` pack for [awdk](https://pypi.org/project/awdk/) and AitherOS.

```bash
adk pack validate .     # static checks -- imports nothing
adk pack build .        # {pid}-0.1.0.tar.gz + .sha256
```

License: Apache-2.0 (change it if you prefer).
"""


def _ext_slug(pack_id: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", pack_id.lower()).strip("-")
    if not slug or not slug[0].isalnum():
        slug = "ext-" + slug
    if len(slug) < 2:
        slug = f"{slug}-app"
    return slug[:48].rstrip("-") or "ext-app"


def _extension_json_text(slug: str, title: str) -> str:
    payload = {
        "schema": 1,
        "id": slug,
        "name": title,
        "role": "app",
        "runtime": "web",
        "entry": "ui/index.html",
        "app_id": f"chrome-127.0.0.1__ext_{slug}-Default",
        "capabilities": ["theme", "notify"],
    }
    return json.dumps(payload, indent=2) + "\n"


def scaffold(
    pack_id: str, dest: str | Path = ".", *, author: str = "", kind: str = "toolpack"
) -> Path:
    """Write a working pack to ``dest/<pack_id>``. Refuses to overwrite.

    Supports 5 kinds: ``toolpack`` (default, backward-compatible), ``skillpack``,
    ``agent``, ``app`` (alias ``ui``), and ``bundle``.
    """
    norm_kind = str(kind or "toolpack").strip().lower()
    if norm_kind == "ui":
        norm_kind = "app"
    if norm_kind not in SCAFFOLD_KINDS:
        raise ValueError(f"unknown pack kind {kind!r}; expected one of {', '.join(SCAFFOLD_KINDS)}")
    if not ID_RE.match(pack_id):
        raise ValueError(f"pack id {pack_id!r} must match {ID_RE.pattern}")
    if pack_id.split(".")[0].split("-")[0] in RESERVED_PREFIXES:
        raise ValueError(f"{pack_id!r} uses a reserved namespace; prefix it with your handle")
    target = Path(dest) / pack_id
    if target.exists():
        raise FileExistsError(f"{target} already exists")
    short = re.sub(r"[^a-z0-9]+", "_", pack_id.split(".")[-1]).strip("_") or "pack"
    slug = _ext_slug(pack_id)
    fn = f"{short}_echo"
    title = pack_id.split(".")[-1].replace("-", " ").replace("_", " ").title()
    author = author or os.environ.get("USER") or os.environ.get("USERNAME") or "you"
    ctx = {
        "pid": pack_id,
        "title": title,
        "fn": fn,
        "author": author,
        "slug": slug,
        "kind": norm_kind,
    }

    if norm_kind == "toolpack":
        files: dict[str, str] = {
            MANIFEST: _MANIFEST_TMPL.format(**ctx),
            "__init__.py": _INIT_TMPL.format(**ctx),
            "tools.py": _TOOLS_TMPL.format(**ctx),
            "tests/test_pack.py": _TEST_TMPL.format(**ctx),
            "README.md": _README_TMPL.format(**ctx),
        }
    elif norm_kind == "skillpack":
        files = {
            PACK_V2_MANIFEST: _SKILL_PACK_YAML_TMPL.format(**ctx),
            "SKILL.md": _SKILL_MD_TMPL.format(**ctx),
            "tests/test_skill.py": _SKILL_TEST_TMPL.format(**ctx),
            "README.md": _GENERIC_README_TMPL.format(**ctx),
        }
    elif norm_kind == "agent":
        files = {
            PACK_V2_MANIFEST: _AGENT_PACK_YAML_TMPL.format(**ctx),
            "agent.yaml": _AGENT_YAML_TMPL.format(**ctx),
            "SOUL.md": _SOUL_MD_TMPL.format(**ctx),
            "brain_pack.yaml": _BRAIN_PACK_YAML_TMPL.format(**ctx),
            f"skills/{slug}/SKILL.md": _SKILL_MD_TMPL.format(**ctx),
            "tests/test_agent.py": _AGENT_TEST_TMPL.format(**ctx),
            "README.md": _GENERIC_README_TMPL.format(**ctx),
        }
    elif norm_kind == "app":
        files = {
            PACK_V2_MANIFEST: _APP_PACK_YAML_TMPL.format(**ctx),
            "extension.json": _extension_json_text(slug, title),
            "ui/index.html": _UI_HTML_TMPL.format(**ctx),
            "tests/test_app.py": _APP_TEST_TMPL.format(**ctx),
            "README.md": _GENERIC_README_TMPL.format(**ctx),
        }
    else:  # bundle
        files = {
            PACK_V2_MANIFEST: _BUNDLE_PACK_YAML_TMPL.format(**ctx),
            MANIFEST: _BUNDLE_TOOLPACK_TMPL.format(**ctx),
            "__init__.py": _INIT_TMPL.format(**ctx),
            "tools.py": _TOOLS_TMPL.format(**ctx),
            "SKILL.md": _SKILL_MD_TMPL.format(**ctx),
            "agent.yaml": _AGENT_YAML_TMPL.format(**ctx),
            "SOUL.md": _SOUL_MD_TMPL.format(**ctx),
            "brain_pack.yaml": _BRAIN_PACK_YAML_TMPL.format(**ctx),
            "extension.json": _extension_json_text(slug, title),
            "ui/index.html": _UI_HTML_TMPL.format(**ctx),
            "tests/test_bundle.py": _BUNDLE_TEST_TMPL.format(**ctx),
            "README.md": _GENERIC_README_TMPL.format(**ctx),
        }

    for rel, content in files.items():
        out_path = target / rel
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(content, encoding="utf-8", newline="\n")
    return target


# ── dev ──────────────────────────────────────────────────────────────────────────


@dataclass
class DevResult:
    ok: bool
    pack_id: str = ""
    registered: int = 0
    tool_names: list[str] = field(default_factory=list)
    error: str = ""


def dev_load(pack_dir: str | Path) -> DevResult:
    """Load the pack exactly as an agent would: ToolPackLoader discovery over the
    pack's parent directory, then register() into a fresh ToolRegistry. This EXECUTES
    the pack's code."""
    from adk.tool_pack_loader import ToolPackLoader
    from adk.tools import ToolRegistry

    pack_dir = Path(pack_dir).resolve()
    rep = validate(pack_dir)
    if not rep.judged:
        return DevResult(False, error="; ".join(map(str, rep.findings)))
    pid = str(rep.manifest.get("id") or pack_dir.name)
    loader = ToolPackLoader(extra_dirs=[pack_dir.parent], enforce_entitlements=False)
    # Only the pack under test: other dirs may hold a same-id pack that would win.
    loader.dirs = [pack_dir.parent]
    manifests = loader.discover()
    m = manifests.get(pid)
    if m is None or m.path.resolve() != pack_dir:
        return DevResult(False, pid, error=f"loader did not discover {pid!r} at {pack_dir}")

    class _Agent:
        pass

    agent = _Agent()
    agent._tools = ToolRegistry()
    n = loader.register_on_adk_agent(m, agent)
    names = sorted(getattr(agent._tools, "_tools", {}).keys())
    if n <= 0:
        return DevResult(False, pid, n, names,
                         error="register() returned 0 tools (see the log for why)")
    return DevResult(True, pid, n, names)


# ── build ────────────────────────────────────────────────────────────────────────


@dataclass
class BuildResult:
    tarball: Path
    sha256: str
    files: int
    size: int


def build(
    pack_dir: str | Path,
    out_dir: str | Path | None = None,
    *,
    community: bool = True,
) -> BuildResult:
    """A reproducible bundle: sorted entries, zeroed mtimes/owners, fixed gzip header.
    The same source tree yields the same bytes, so the published sha256 is checkable
    by anyone who rebuilds from the tag. Refuses a pack that does not validate."""
    pack_dir = Path(pack_dir).resolve()
    rep = validate(pack_dir, community=community)
    if not rep.ok:
        raise ValueError("pack does not validate:\n  " + "\n  ".join(map(str, rep.findings)))
    pid = str(rep.manifest["id"])
    version = str(rep.manifest["version"])
    out = Path(out_dir) if out_dir else pack_dir / "dist"
    out.mkdir(parents=True, exist_ok=True)
    name = f"{pid}-{version}"
    tar_path = out / f"{name}.tar.gz"

    raw = io.BytesIO()
    files = iter_pack_files(pack_dir)
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for rel in files:
            data = (pack_dir / rel).read_bytes()
            info = tarfile.TarInfo(f"{name}/{rel.as_posix()}")
            info.size = len(data)
            info.mtime = 0
            info.mode = 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tf.addfile(info, io.BytesIO(data))
    gz = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=gz, mtime=0, compresslevel=9) as g:
        g.write(raw.getvalue())
    blob = gz.getvalue()
    tar_path.write_bytes(blob)
    digest = hashlib.sha256(blob).hexdigest()
    (out / f"{name}.tar.gz.sha256").write_text(f"{digest}  {tar_path.name}\n", encoding="utf-8",
                                               newline="\n")
    return BuildResult(tar_path, digest, len(files), len(blob))


# ── install a local bundle ───────────────────────────────────────────────────────

#: Marker written into a pack installed from a local bundle: the bundle it came from.
LOCAL_MARKER = ".local-install"


def is_local_pack_dir(arg: str | Path) -> bool:
    """True when *arg* is a local directory containing ``pack.yaml`` or ``.toolpack.yaml``."""
    p = Path(arg).expanduser()
    return p.is_dir() and ((p / PACK_V2_MANIFEST).is_file() or (p / MANIFEST).is_file())


def is_local_bundle(arg: str | Path) -> bool:
    """True when ``adk pack install <arg>`` names a local pack bundle or pack directory."""
    p = Path(arg).expanduser()
    if p.is_file() and p.name.endswith((".tar.gz", ".tgz", ".awpack")):
        return True
    return is_local_pack_dir(p)


def install_local(bundle: str | Path, packs_dir: str | Path | None = None) -> Path:
    """Install a local pack bundle or pack directory into ``~/.aitheros/packs/<id>``.

    The same gates as a marketplace install, minus the download: the ``.sha256`` sidecar
    (when present) must match; a ``.sig`` sidecar is verified, and an absent one follows
    the signing policy (``adk.pack_verifier``: refused when signing is required); the
    extracted pack must validate; members are path-checked before extraction. An existing
    folder is replaced only when it is a previous LOCAL install of the same pack id --
    never a marketplace or community pack.
    """
    from adk.community_publish import CommunityError, _extract, _manifest_name
    from adk.pack_verifier import verify_pack_tarball

    bundle = Path(bundle).expanduser().resolve()
    if bundle.is_dir():
        if not ((bundle / PACK_V2_MANIFEST).is_file() or (bundle / MANIFEST).is_file()):
            raise ValueError(
                f"{bundle} is a directory without {PACK_V2_MANIFEST} or {MANIFEST}"
            )
        import tempfile

        with tempfile.TemporaryDirectory(prefix="adk-pack-dir-") as build_tmp:
            built = build(bundle, out_dir=build_tmp, community=False)
            return install_local(built.tarball, packs_dir=packs_dir)
    data = bundle.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    side = bundle.with_name(bundle.name + ".sha256")
    if side.is_file():
        words = side.read_text("utf-8").split()
        want = words[0].lower() if words else ""
        if want != digest:
            raise ValueError(f"sha256 mismatch: {side.name} says {want[:16]}..., "
                             f"bundle is {digest[:16]}...")
    sig_path = bundle.with_name(bundle.name + ".sig")
    sig = sig_path.read_text("utf-8").strip() if sig_path.is_file() else None
    ok, why = verify_pack_tarball(data, sig)
    if not ok:
        raise ValueError(f"signature check failed: {why}")
    root = Path(packs_dir) if packs_dir else Path.home() / ".aitheros" / "packs"
    root.mkdir(parents=True, exist_ok=True)
    import tempfile

    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp) / "x"
        stage.mkdir()
        try:
            _extract(data, stage)
        except CommunityError as exc:
            raise ValueError(exc.message) from exc
        entries = list(stage.iterdir())
        src = entries[0] if len(entries) == 1 and entries[0].is_dir() else stage
        rep = validate(src, community=False)
        if not rep.ok:
            raise ValueError("bundle does not validate:\n  " + "\n  ".join(
                map(str, rep.findings)))
        name = _manifest_name(rep.manifest.get("id"))
        if not name:
            raise ValueError(f"unusable pack id {rep.manifest.get('id')!r}")
        target = (root / name).resolve()
        if target.parent != root.resolve():
            raise ValueError(f"refusing to install outside {root}: {name}")
        if target.exists():
            if not (target / LOCAL_MARKER).is_file():
                raise ValueError(f"{target} holds a pack that was not installed from a local "
                                 "bundle; remove it first (adk pack remove)")
            import shutil

            shutil.rmtree(target)
        import shutil

        shutil.move(str(src), str(target))
        (target / LOCAL_MARKER).write_text(f"{bundle.name} sha256={digest}\n", encoding="utf-8")
    return target


# ── signing: ed25519, the exact format adk.pack_verifier already checks ─────────
#
# `build` produced a hash. A hash proves the bytes are unchanged; it proves nothing
# about who made them, because anyone can rebuild and re-hash. A signature is what
# lets a machine that has never met you decide whether to install your code, which
# is the difference between "a good OS" and "a platform with an ecosystem".
#
# The verifier side is `adk.pack_verifier.verify_pack_tarball`, which `adk pack
# install <bundle>` already calls on a `.sig` sidecar. Nothing here changes what it
# accepts: hex ed25519 over the tarball bytes.


@dataclass
class KeyPair:
    private_path: Path
    public_path: Path
    public_key_hex: str
    fingerprint: str


def fingerprint(public_key_hex: str) -> str:
    """Sixteen hex characters of the key's own hash, grouped: what an operator reads out.

    A full public key is 64 characters nobody will compare by eye. This is short enough
    to say on a call and long enough that two keys cannot be confused.
    """
    raw = bytes.fromhex(public_key_hex)
    digest = hashlib.sha256(raw).hexdigest()[:16]
    return ":".join(digest[i:i + 4] for i in range(0, 16, 4))


def keygen(out_dir: str | Path | None = None) -> KeyPair:
    """Create an ed25519 signing keypair. The private key is written mode 600.

    Refuses to overwrite an existing key: regenerating one silently invalidates every
    signature already published under the old key, and the failure shows up at the
    customer's install, not here.
    """
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as exc:
        raise ImportError(
            "signing needs the `cryptography` package: pip install cryptography"
        ) from exc

    out = Path(out_dir).expanduser() if out_dir else Path.home() / ".aither"
    out.mkdir(parents=True, exist_ok=True)
    private_path = out / "pack-signing.key"
    public_path = out / "pack-signing.pub"
    for path in (private_path, public_path):
        if path.exists():
            raise FileExistsError(f"{path} exists; refusing to replace a signing key")

    key = Ed25519PrivateKey.generate()
    seed_hex = key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    ).hex()
    public_hex = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()

    private_path.write_text(seed_hex + "\n", encoding="utf-8", newline="\n")
    if os.name == "posix":
        os.chmod(private_path, 0o600)
    public_path.write_text(public_hex + "\n", encoding="utf-8", newline="\n")
    return KeyPair(private_path, public_path, public_hex, fingerprint(public_hex))


@dataclass
class SignResult:
    tarball: Path
    signature_path: Path
    fingerprint: str


def sign(pack_dir_or_bundle: str | Path, *, key_path: str | Path | None = None,
         out_dir: str | Path | None = None) -> SignResult:
    """Sign a bundle, writing the ``.sig`` sidecar installation verifies.

    Given a directory it BUILDS first, so a signature can never describe bytes that
    differ from what a rebuild would produce -- signing a stale tarball is the one
    mistake that makes the whole mechanism a lie.
    """
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as exc:
        raise ImportError(
            "signing needs the `cryptography` package: pip install cryptography"
        ) from exc

    target = Path(pack_dir_or_bundle).expanduser().resolve()
    if target.is_dir():
        bundle = build(target, out_dir).tarball
    elif target.name.endswith((".tar.gz", ".tgz", ".awpack")):
        # Signing bytes that are not a bundle produces a valid signature over garbage,
        # which verifies perfectly and installs nothing. Cheap to refuse here.
        try:
            with tarfile.open(target) as tf:
                tf.getmembers()
        except (tarfile.TarError, OSError) as exc:
            raise ValueError(f"{target.name} is not a readable tar.gz: {exc}") from exc
        bundle = target
    else:
        raise ValueError("expected a pack directory or a .tar.gz bundle")

    key_file = (Path(key_path).expanduser() if key_path
                else Path.home() / ".aither" / "pack-signing.key")
    if not key_file.is_file():
        raise ValueError(f"no signing key at {key_file}; run `adk pack keygen` first")
    seed_hex = key_file.read_text(encoding="utf-8").strip()
    try:
        key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(seed_hex))
    except ValueError as exc:
        raise ValueError(f"{key_file} is not a hex ed25519 private key") from exc

    signature = key.sign(bundle.read_bytes()).hex()
    sig_path = bundle.with_name(bundle.name + ".sig")
    try:
        sig_path.write_text(signature + "\n", encoding="utf-8", newline="\n")
    except OSError as exc:
        # A read-only dist directory is the common case. The CLI catches ValueError and
        # reports it; an OSError would escape as a traceback and read as a crash.
        raise ValueError(f"cannot write the signature to {sig_path}: {exc}") from exc
    public_hex = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()
    return SignResult(bundle, sig_path, fingerprint(public_hex))


def verify(bundle: str | Path, *, public_key: str | None = None) -> tuple[bool, str]:
    """Check a bundle against its ``.sig`` sidecar. ``(ok, why)``; never raises."""
    from adk.pack_verifier import verify_pack_tarball

    path = Path(bundle).expanduser().resolve()
    if not path.is_file():
        return False, f"no bundle at {path}"
    sig_path = path.with_name(path.name + ".sig")
    sig = None
    if sig_path.is_file():
        try:
            sig = sig_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            # "never raises" is a contract, so an unreadable sidecar is a verdict, not a
            # crash: the caller gets (False, why) and can say so.
            return False, f"cannot read {sig_path}: {exc}"
    try:
        data = path.read_bytes()
    except OSError as exc:
        return False, f"cannot read {path}: {exc}"
    return verify_pack_tarball(data, sig, public_key)


# ── CLI glue (called from adk.cli._cmd_pack) ─────────────────────────────────────


def cli(sub: str, args) -> int:
    """Dispatch ``adk pack new|validate|dev|build``. Returns an exit code."""
    try:
        if sub == "new":
            kind = getattr(args, "kind", "toolpack") or "toolpack"
            path = scaffold(args.pack_id, getattr(args, "dest", ".") or ".",
                            author=getattr(args, "author", "") or "", kind=kind)
            print(f"created {path} (kind={kind})")
            if kind in ("toolpack", "bundle"):
                print(f"  next: adk pack validate {path}  &&  adk pack dev {path}")
            else:
                print(f"  next: adk pack validate {path}  &&  adk pack build {path}")
            return 0
        if sub == "validate":
            rep = validate(args.pack_dir, community=not getattr(args, "first_party", False))
            for f in rep.findings:
                print(f"  {f}")
            if rep.ok:
                print(f"OK {rep.manifest.get('id')} {rep.manifest.get('version')}: "
                      f"manifest, entry point, files, secrets -- all clean")
            elif not rep.judged:
                print("NOT JUDGED")
            return rep.exit_code
        if sub == "dev":
            print("loading through the real ToolPackLoader (this runs the pack's code)")
            res = dev_load(args.pack_dir)
            if not res.ok:
                print(f"FAIL {res.pack_id}: {res.error}")
                return 1
            print(f"OK {res.pack_id}: {res.registered} tool(s) registered")
            for n in res.tool_names:
                print(f"  - {n}")
            return 0
        if sub == "build":
            res = build(args.pack_dir, getattr(args, "output", None))
            print(f"built {res.tarball} ({res.files} files, {res.size} bytes)")
            print(f"sha256 {res.sha256}")
            return 0
        if sub == "keygen":
            kp = keygen(getattr(args, "output", None))
            print(f"created {kp.private_path} (private, mode 600) and {kp.public_path}")
            print(f"fingerprint {kp.fingerprint}")
            print("read the fingerprint to the machine's operator; never send the .key file")
            return 0
        if sub == "sign":
            res = sign(args.pack_dir, key_path=getattr(args, "key", None),
                       out_dir=getattr(args, "output", None))
            print(f"signed {res.tarball.name} -> {res.signature_path.name}")
            print(f"key fingerprint {res.fingerprint}")
            print("ship the .tar.gz, the .sha256 and the .sig together; install checks all three")
            return 0
        if sub == "verify":
            ok, why = verify(args.bundle, public_key=getattr(args, "public_key", None))
            print(("OK " if ok else "FAIL ") + why)
            return 0 if ok else 1
    except (ValueError, FileExistsError) as exc:
        print(f"error: {exc}")
        return 1
    except ImportError as exc:
        print(f"cannot judge: {exc}")
        return 2
    print(f"unknown pack verb: {sub}")
    return 2
