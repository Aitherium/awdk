"""Publish to, and install from, the Aitherium community marketplace.

``adk pack publish <dir>`` = ``adk pack build`` -> community submit -> bundle upload.
``adk pack install community:<listing-id>`` = purchase-gated download -> sha256 and
signature check -> safe extract into ``~/.aitheros/packs``.

Both talk to the Genesis community plane (``/v1/marketplace/community/*``): it holds
publisher approval, the bundle security scan, platform signing, Stripe checkout and
payouts. Every non-2xx answer is a :class:`CommunityError`, so a caller can never
report a publish that did not happen (``aither publish`` used to print PUBLISHED
after a 404 from a route that did not exist).

Pure functions over an ``httpx.Client`` so tests run them against a mock transport.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger("adk.community_publish")

COMMUNITY_PREFIX = "community:"
_SAFE_ID = re.compile(r"[^A-Za-z0-9._-]+")


class CommunityError(Exception):
    """A community-marketplace call did not succeed. ``status`` is the HTTP code
    (0 when the server was never reached)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class PublishResult:
    listing_id: str
    sha256: str
    signed: bool
    scan_decision: str
    status: str


@dataclass
class Download:
    data: bytes
    sha256: str
    signature: Optional[str]
    version: str


def _detail(resp: Any) -> str:
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 -- a non-JSON error page
        return (resp.text or "")[:300]
    if isinstance(body, dict):
        d = body.get("detail", body.get("error", body))
        if isinstance(d, dict):
            return str(d.get("message") or d.get("error") or d)
        return str(d)
    return str(body)[:300]


def _check(resp: Any, what: str) -> Dict[str, Any]:
    if resp.status_code < 200 or resp.status_code >= 300:
        raise CommunityError(resp.status_code,
                             f"{what} failed ({resp.status_code}): {_detail(resp)}")
    try:
        body = resp.json()
    except Exception as exc:  # noqa: BLE001
        raise CommunityError(resp.status_code, f"{what}: response was not JSON") from exc
    return body if isinstance(body, dict) else {}


def _json_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    out = dict(headers)
    out["Content-Type"] = "application/json"
    return out


def _multipart_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    # httpx sets the multipart boundary itself; a JSON Content-Type would break it.
    return {k: v for k, v in headers.items() if k.lower() != "content-type"}


def publish_bundle(
    client: Any,
    genesis_url: str,
    headers: Mapping[str, str],
    *,
    bundle: Path,
    kind: str,
    name: str,
    summary: str,
    description: str = "",
    version: str = "0.1.0",
    one_time_cents: int = 0,
    subscription_cents: int = 0,
    tags: Optional[list] = None,
) -> PublishResult:
    """Submit a listing, then upload its bundle. Raises CommunityError on any non-2xx.

    The listing starts ``pending``: a moderator approves it before it is visible.
    Prices are whatever the publisher passed; nothing here picks one.
    """
    genesis_url = genesis_url.rstrip("/")
    submit = client.post(
        f"{genesis_url}/v1/marketplace/community/submit",
        json={
            "kind": kind, "name": name, "summary": summary, "description": description,
            "version": version, "tags": list(tags or []),
            "one_time_cents": int(one_time_cents), "subscription_cents": int(subscription_cents),
        },
        headers=_json_headers(headers),
    )
    body = _check(submit, "submit")
    listing_id = str((body.get("listing") or {}).get("id") or "")
    if not listing_id:
        raise CommunityError(submit.status_code, "submit returned no listing id")
    with open(bundle, "rb") as fh:
        up = client.post(
            f"{genesis_url}/v1/marketplace/community/{listing_id}/upload",
            files={"file": (bundle.name, fh, "application/octet-stream")},
            headers=_multipart_headers(headers),
        )
    ub = _check(up, f"upload of {bundle.name} to listing {listing_id}")
    local = hashlib.sha256(bundle.read_bytes()).hexdigest()
    if ub.get("sha256") and ub["sha256"] != local:
        raise CommunityError(up.status_code,
                             f"server stored sha256 {ub['sha256']} but the bundle is {local}")
    listing = ub.get("listing") or {}
    return PublishResult(
        listing_id=listing_id,
        sha256=local,
        signed=bool(ub.get("signed")),
        scan_decision=str((ub.get("scan") or {}).get("decision") or "needs_review"),
        status=str(listing.get("status") or "pending"),
    )


def download_listing(
    client: Any, genesis_url: str, headers: Mapping[str, str], listing_id: str,
) -> Download:
    """Fetch a purchased listing's bundle and prove it is the published bytes.

    The sha256 is checked against BOTH the response header and the listing record
    (fetched separately); the Ed25519 signature follows the same policy as
    ``adk pack install`` (``adk.pack_verifier``).
    """
    genesis_url = genesis_url.rstrip("/")
    resp = client.get(f"{genesis_url}/v1/marketplace/community/{listing_id}/download",
                      headers=dict(headers))
    if resp.status_code == 403:
        raise CommunityError(403, f"you have not bought {listing_id}: {_detail(resp)}")
    if resp.status_code < 200 or resp.status_code >= 300:
        raise CommunityError(resp.status_code,
                             f"download failed ({resp.status_code}): {_detail(resp)}")
    data = resp.content
    actual = hashlib.sha256(data).hexdigest()
    header_sha = resp.headers.get("X-Pack-SHA256", "")
    if not header_sha or header_sha != actual:
        raise CommunityError(resp.status_code,
                             f"sha256 mismatch: header {header_sha or '<none>'} vs bytes {actual}")
    detail = client.get(f"{genesis_url}/v1/marketplace/community/listings/{listing_id}",
                        headers=dict(headers))
    record = _check(detail, "listing lookup")
    if record.get("artifact_sha256") and record["artifact_sha256"] != actual:
        raise CommunityError(resp.status_code,
                             f"sha256 mismatch: listing records {record['artifact_sha256']}")
    signature = resp.headers.get("X-Aither-Pack-Signature") or None
    try:
        from adk.pack_verifier import verify_pack_tarball
    except ImportError:  # pragma: no cover -- verifier ships with adk
        verify_pack_tarball = None
    if verify_pack_tarball is not None:
        ok, msg = verify_pack_tarball(data, signature)
        if not ok:
            raise CommunityError(resp.status_code, f"signature check failed: {msg}")
    return Download(data=data, sha256=actual, signature=signature,
                    version=(resp.headers.get("X-Pack-Version", "")
                             or str(record.get("version") or "")))


def _safe_members_tar(tf: tarfile.TarFile) -> None:
    for m in tf.getmembers():
        if (
            m.name.startswith(("/", "\\"))
            or "\\" in m.name
            or ".." in Path(m.name).parts
            or m.issym()
            or m.islnk()
            or m.isdev()
            or m.isfifo()
        ):
            raise CommunityError(0, f"unsafe path in bundle: {m.name}")


def _extract(data: bytes, dest: Path) -> None:
    buf = io.BytesIO(data)
    if tarfile.is_tarfile(buf):
        buf.seek(0)
        with tarfile.open(fileobj=buf, mode="r:*") as tf:
            _safe_members_tar(tf)
            try:  # 3.12+: the data filter refuses device files and odd modes too
                tf.extractall(dest, filter="data")
            except TypeError:  # 3.10/3.11 without the backport: members vetted above
                tf.extractall(dest)  # noqa: S202
        return
    buf.seek(0)
    if zipfile.is_zipfile(buf):
        with zipfile.ZipFile(buf) as zf:
            for info in zf.infolist():
                n = info.filename
                mode = info.external_attr >> 16
                if (
                    stat.S_ISLNK(mode)
                    or n.startswith(("/", "\\"))
                    or "\\" in n
                    or ".." in Path(n).parts
                ):
                    raise CommunityError(0, f"unsafe path in bundle: {n}")
            zf.extractall(dest)
        return
    raise CommunityError(0, "bundle is neither a tar nor a zip archive")


#: Marker written into every community install: the listing id it came from.
_INSTALL_MARKER = ".community-listing"
_FACETS_RECEIPT = ".community-facets.json"
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.S)


def _manifest_name(pid: object) -> Optional[str]:
    """A folder name from a manifest ``id``, or None when it is unusable.

    The id is publisher-controlled bytes: ``..`` survives ``_SAFE_ID`` (dots are
    allowed) and made ``packs_dir/..`` the target of an ``rmtree``. Anything empty,
    dot-led, or not a single plain path component is refused.
    """
    raw = str(pid or "").strip()
    if not raw or "/" in raw or "\\" in raw:
        return None
    name = _SAFE_ID.sub("-", raw).strip("-")
    if not name or name.startswith(".") or name in (".", ".."):
        return None
    return name


def _installed_listing(target: Path) -> Optional[str]:
    try:
        return (target / _INSTALL_MARKER).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _read_yaml_dict(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    import yaml

    loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return loaded if isinstance(loaded, dict) else {}


def _resolve_inside(root: Path, rel: str) -> Optional[Path]:
    s = str(rel or "").strip()
    if not s or "\\" in s:
        return None
    p = Path(s)
    if p.is_absolute() or ".." in p.parts:
        return None
    root_res = root.resolve()
    cand = (root_res / p).resolve()
    if cand != root_res and root_res not in cand.parents:
        return None
    return cand


def _skill_frontmatter_name(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return ""
    try:
        import yaml

        doc = yaml.safe_load(m.group(1)) or {}
        if isinstance(doc, dict):
            return str(doc.get("name") or "").strip()
    except Exception:
        return ""
    return ""


def _copy_tree_safe(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(src):
        rp = Path(root)
        rel_root = rp.relative_to(src)
        dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", ".git", ".pytest_cache"))
        for d in dirs:
            dp = rp / d
            if dp.is_symlink():
                raise CommunityError(0, f"refusing symlink in bundle: {dp.name}")
            (dst / rel_root / d).mkdir(parents=True, exist_ok=True)
        for f in sorted(files):
            fp = rp / f
            if fp.is_symlink():
                raise CommunityError(0, f"refusing symlink in bundle: {fp.name}")
            if f.endswith((".pyc", ".pyo")):
                continue
            out = dst / rel_root / f
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(fp, out)


def _check_facet_ownership(target: Path, listing_id: str, base_dir: Path) -> None:
    base_res = base_dir.resolve()
    target_res = target.resolve()
    if target_res.parent != base_res:
        raise CommunityError(0, f"refusing to install outside {base_res}: {target.name}")
    if target.exists():
        owner = _installed_listing(target)
        if owner != listing_id:
            raise CommunityError(
                0,
                f"{target} already holds a different facet"
                f"{f' (listing {owner})' if owner else ''}; not overwriting it",
            )


def _wire_community_facets(
    target: Path,
    *,
    listing_id: str,
    pack_id: str,
    pack_doc: Dict[str, Any],
    skills_dir: Optional[Path] = None,
    agents_dir: Optional[Path] = None,
    extensions_dir: Optional[Path] = None,
) -> Dict[str, List[str]]:
    """Wire any skills, agents, and UI extension facets present in ``target``."""
    provides = pack_doc.get("provides") if isinstance(pack_doc.get("provides"), dict) else {}
    wired: Dict[str, List[str]] = {"tools": [], "skills": [], "agents": [], "ui_extensions": []}

    if (
        (target / ".toolpack.yaml").is_file()
        or (target / "tools.py").is_file()
        or provides.get("tools")
    ):
        wired["tools"].append(str(target))

    # 1. Skills facet (SKILL.md / skills/*.md / skills/*/SKILL.md / provides.skills)
    skill_sources: List[Tuple[str, Path]] = []
    seen_skills: set[Path] = set()

    def _add_skill(src: Path, explicit_id: str = "") -> None:
        if not src.is_file():
            return
        res = src.resolve()
        if res in seen_skills:
            return
        seen_skills.add(res)
        fm = _skill_frontmatter_name(src)
        fallback = pack_id if src.parent.resolve() == target.resolve() else (
            src.parent.name if src.name.upper() == "SKILL.MD" else src.stem
        )
        sid = (
            _manifest_name(explicit_id)
            or _manifest_name(fm)
            or _manifest_name(fallback)
            or pack_id
        )
        skill_sources.append((sid, src))

    p_skills = provides.get("skills")
    for entry in (p_skills if isinstance(p_skills, list) else ([p_skills] if p_skills else [])):
        if isinstance(entry, str):
            cand = _resolve_inside(target, entry)
            if cand is None:
                raise CommunityError(0, f"unsafe path in pack.yaml provides.skills: {entry!r}")
            if cand.is_file():
                _add_skill(cand)
            elif cand.is_dir():
                if (cand / "SKILL.md").is_file():
                    _add_skill(cand / "SKILL.md")
                for sub in sorted(cand.glob("*.md")):
                    if sub.name.lower() != "readme.md":
                        _add_skill(sub)
        elif isinstance(entry, dict):
            epath = str(entry.get("path") or entry.get("file") or "").strip()
            if epath:
                cand = _resolve_inside(target, epath)
                if cand is None:
                    raise CommunityError(0, f"unsafe path in pack.yaml provides.skills: {epath!r}")
                if cand.is_file():
                    _add_skill(cand, explicit_id=str(entry.get("id") or entry.get("name") or ""))

    if (target / "SKILL.md").is_file():
        _add_skill(target / "SKILL.md")
    if (target / "skills").is_dir():
        for child in sorted((target / "skills").iterdir(), key=lambda p: p.name):
            if (
                child.is_file()
                and child.suffix.lower() == ".md"
                and child.name.lower() != "readme.md"
            ):
                _add_skill(child)
            elif child.is_dir() and (child / "SKILL.md").is_file():
                _add_skill(child / "SKILL.md")

    if skill_sources:
        s_root = (
            Path(skills_dir) if skills_dir is not None else (Path.home() / ".aither" / "skills")
        )
        s_root.mkdir(parents=True, exist_ok=True)
        for sid, src_md in skill_sources:
            skill_folder = (s_root / sid).resolve()
            _check_facet_ownership(skill_folder, listing_id, s_root)
            if skill_folder.exists():
                shutil.rmtree(skill_folder)
            skill_folder.mkdir(parents=True, exist_ok=True)
            dest_md = skill_folder / "SKILL.md"
            tmp_md = skill_folder / ".SKILL.md.tmp"
            tmp_md.write_bytes(src_md.read_bytes())
            os.replace(tmp_md, dest_md)
            (skill_folder / _INSTALL_MARKER).write_text(f"{listing_id}\n", encoding="utf-8")
            wired["skills"].append(str(dest_md))

    # 2. Agents facet (agent.yaml / SOUL.md / brain_pack.yaml / agents/* / provides.agents)
    agent_sources: List[Tuple[str, Path, bool]] = []
    seen_agents: set[str] = set()

    def _resolve_agent_id(root: Path, explicit_id: str = "") -> str:
        if explicit_id:
            s = _manifest_name(explicit_id)
            if s:
                return s
        ay = root / "agent.yaml"
        if ay.is_file():
            try:
                doc = _read_yaml_dict(ay)
                for k in ("id", "name"):
                    s = _manifest_name(doc.get(k))
                    if s:
                        return s
            except Exception as exc:
                logger.debug("could not parse %s: %s", mf, exc)
        return _manifest_name(root.name) if root.resolve() != target.resolve() else pack_id

    p_agents = provides.get("agents")
    for entry in (p_agents if isinstance(p_agents, list) else ([p_agents] if p_agents else [])):
        if isinstance(entry, str):
            cand = _resolve_inside(target, entry)
            if cand is None:
                raise CommunityError(0, f"unsafe path in pack.yaml provides.agents: {entry!r}")
            sdir = cand.parent if cand.is_file() else cand
            aid = _resolve_agent_id(sdir)
            if aid not in seen_agents:
                seen_agents.add(aid)
                agent_sources.append((aid, sdir, sdir.resolve() != target.resolve()))
        elif isinstance(entry, dict):
            epath = str(
                entry.get("path") or entry.get("manifest") or entry.get("dir") or ""
            ).strip()
            if epath:
                cand = _resolve_inside(target, epath)
                if cand is None:
                    raise CommunityError(0, f"unsafe path in pack.yaml provides.agents: {epath!r}")
            else:
                cand = target
            sdir = cand.parent if cand.is_file() else cand
            aid = _resolve_agent_id(
                sdir, explicit_id=str(entry.get("id") or entry.get("name") or "")
            )
            if aid not in seen_agents:
                seen_agents.add(aid)
                agent_sources.append((aid, sdir, sdir.resolve() != target.resolve()))

    if any((target / fn).is_file() for fn in ("agent.yaml", "SOUL.md", "brain_pack.yaml")):
        aid = _resolve_agent_id(target)
        if aid not in seen_agents:
            seen_agents.add(aid)
            agent_sources.append((aid, target, False))
    if (target / "agents").is_dir():
        for child in sorted((target / "agents").iterdir(), key=lambda p: p.name):
            _agent_markers = ("agent.yaml", "SOUL.md", "brain_pack.yaml")
            if child.is_dir() and any((child / fn).is_file() for fn in _agent_markers):
                aid = _resolve_agent_id(child)
                if aid not in seen_agents:
                    seen_agents.add(aid)
                    agent_sources.append((aid, child, True))

    if agent_sources:
        a_root = (
            Path(agents_dir) if agents_dir is not None else (Path.home() / ".aither" / "agents")
        )
        a_root.mkdir(parents=True, exist_ok=True)
        for aid, sdir, is_subdir in agent_sources:
            agent_folder = (a_root / aid).resolve()
            _check_facet_ownership(agent_folder, listing_id, a_root)
            stage = Path(tempfile.mkdtemp(prefix=f".{aid}.stage.", dir=str(a_root)))
            try:
                if is_subdir:
                    _copy_tree_safe(sdir, stage)
                else:
                    _agent_files = (
                        "agent.yaml", "SOUL.md", "brain_pack.yaml", "pack.yaml", "README.md"
                    )
                    for fn in _agent_files:
                        fp = sdir / fn
                        if fp.is_file() and not fp.is_symlink():
                            shutil.copy2(fp, stage / fn)
                    for dn in ("skills", "prompts", "identities", "config"):
                        dp = sdir / dn
                        if dp.is_dir() and not dp.is_symlink():
                            _copy_tree_safe(dp, stage / dn)
                (stage / _INSTALL_MARKER).write_text(f"{listing_id}\n", encoding="utf-8")
                if agent_folder.exists():
                    shutil.rmtree(agent_folder)
                os.replace(stage, agent_folder)
            except Exception:
                shutil.rmtree(stage, ignore_errors=True)
                raise
            wired["agents"].append(str(agent_folder))

    # 3. UI extensions facet (extension.json + ui/ / provides.ui_extensions)
    ext_sources: List[Tuple[str, Path, Dict[str, Any]]] = []
    seen_exts: set[Path] = set()

    def _add_ext(ej: Path, explicit_id: str = "") -> None:
        if not ej.is_file():
            return
        res = ej.resolve()
        if res in seen_exts:
            return
        seen_exts.add(res)
        try:
            doc = json.loads(ej.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CommunityError(0, f"invalid extension.json in {listing_id}: {exc}") from exc
        if not isinstance(doc, dict):
            raise CommunityError(0, f"extension.json in {listing_id} must be a JSON object")
        raw_doc_id = doc.get("id")
        if (
            raw_doc_id is not None
            and str(raw_doc_id).strip()
            and _manifest_name(raw_doc_id) is None
        ):
            raise CommunityError(0, f"unsafe extension id in extension.json: {raw_doc_id!r}")
        if explicit_id and _manifest_name(explicit_id) is None:
            raise CommunityError(0, f"unsafe extension id in pack.yaml: {explicit_id!r}")
        eid = _manifest_name(explicit_id) or _manifest_name(raw_doc_id) or pack_id
        ext_sources.append((eid, ej, doc))

    p_ext = provides.get("ui_extensions")
    for entry in (p_ext if isinstance(p_ext, list) else ([p_ext] if p_ext else [])):
        if isinstance(entry, str):
            cand = _resolve_inside(target, entry)
            if cand is None:
                raise CommunityError(
                    0, f"unsafe path in pack.yaml provides.ui_extensions: {entry!r}"
                )
            if cand.is_file() and cand.name == "extension.json":
                _add_ext(cand)
            elif cand.is_dir() and (cand / "extension.json").is_file():
                _add_ext(cand / "extension.json")
        elif isinstance(entry, dict):
            epath = str(entry.get("manifest") or entry.get("path") or "extension.json").strip()
            cand = _resolve_inside(target, epath)
            if cand is None:
                raise CommunityError(
                    0, f"unsafe path in pack.yaml provides.ui_extensions: {epath!r}"
                )
            if cand.is_file():
                _add_ext(cand, explicit_id=str(entry.get("id") or ""))
            elif cand.is_dir() and (cand / "extension.json").is_file():
                _add_ext(cand / "extension.json", explicit_id=str(entry.get("id") or ""))

    for rel in ("extension.json", "ui/extension.json"):
        if (target / rel).is_file():
            _add_ext(target / rel)
    if (target / "extensions").is_dir():
        for child in sorted((target / "extensions").iterdir(), key=lambda p: p.name):
            if child.is_dir() and (child / "extension.json").is_file():
                _add_ext(child / "extension.json")

    if ext_sources:
        e_root = (
            Path(extensions_dir)
            if extensions_dir is not None
            else (Path.home() / ".local" / "share" / "awnix" / "extensions")
        )
        e_root.mkdir(parents=True, exist_ok=True)
        for eid, ej_path, ej_doc in ext_sources:
            ext_folder = (e_root / eid).resolve()
            _check_facet_ownership(ext_folder, listing_id, e_root)
            stage = Path(tempfile.mkdtemp(prefix=f".{eid}.stage.", dir=str(e_root)))
            try:
                shutil.copy2(ej_path, stage / "extension.json")
                ext_parent = ej_path.parent
                for dn in ("ui", "assets", "icons", "static", "dist", "public"):
                    dp = ext_parent / dn
                    if dp.is_dir() and not dp.is_symlink():
                        _copy_tree_safe(dp, stage / dn)
                if ext_parent.resolve() != target.resolve():
                    for child in sorted(ext_parent.iterdir(), key=lambda p: p.name):
                        if child.name == "extension.json" or child.name.startswith("."):
                            continue
                        if child.is_symlink():
                            raise CommunityError(
                                0, f"refusing symlink in UI extension: {child.name}"
                            )
                        out_c = stage / child.name
                        if child.is_file() and not out_c.exists():
                            shutil.copy2(child, out_c)
                        elif child.is_dir() and not out_c.exists():
                            _copy_tree_safe(child, out_c)
                entry_raw = str(ej_doc.get("entry") or "").strip()
                if entry_raw and not entry_raw.startswith(("http://", "https://", "/")):
                    src_entry = _resolve_inside(ext_parent, entry_raw)
                    if src_entry is not None and src_entry.is_file():
                        rel_entry = src_entry.relative_to(ext_parent.resolve())
                        out_entry = stage / rel_entry
                        if not out_entry.exists():
                            out_entry.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(src_entry, out_entry)
                (stage / _INSTALL_MARKER).write_text(f"{listing_id}\n", encoding="utf-8")
                if ext_folder.exists():
                    shutil.rmtree(ext_folder)
                os.replace(stage, ext_folder)
            except Exception:
                shutil.rmtree(stage, ignore_errors=True)
                raise
            wired["ui_extensions"].append(str(ext_folder))

    if pack_doc or wired["skills"] or wired["agents"] or wired["ui_extensions"]:
        (target / _FACETS_RECEIPT).write_text(
            json.dumps(
                {
                    "listing_id": listing_id,
                    "pack_id": pack_id,
                    "schema": str(pack_doc.get("schema") or ""),
                    "kind": str(pack_doc.get("kind") or "toolpack"),
                    "facets": wired,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    return wired


def install_bundle(
    download: Download,
    listing_id: str,
    packs_dir: Path,
    *,
    skills_dir: Optional[Path] = None,
    agents_dir: Optional[Path] = None,
    extensions_dir: Optional[Path] = None,
) -> Path:
    """Extract into ``packs_dir/<name>`` (unwrapping a single top-level folder) and wire all facets.

    Reads BOTH ``pack.yaml`` (``aither.pack/v2``) and ``.toolpack.yaml`` to determine
    the pack id and wire present facets (tools, skills, agents, ``extension.json`` UI app),
    while remaining 100% backward-compatible with ``.toolpack.yaml`` callers.

    An existing folder is replaced ONLY when it is a previous install of this same
    listing (its ``.community-listing`` marker, or the listing-derived name itself);
    anything else -- a first-party pack, another listing -- is refused, never overwritten.
    """
    packs_dir.mkdir(parents=True, exist_ok=True)
    packs_root = packs_dir.resolve()
    default_name = f"community-{_SAFE_ID.sub('-', listing_id).strip('.')}"
    with tempfile.TemporaryDirectory(dir=packs_dir) as tmp:
        stage = Path(tmp) / "x"
        stage.mkdir()
        _extract(download.data, stage)
        entries = [p for p in stage.iterdir() if p.name != "__MACOSX"]
        root = entries[0] if len(entries) == 1 and entries[0].is_dir() else stage
        name = default_name
        pack_doc: Dict[str, Any] = {}

        pack_manifest = root / "pack.yaml"
        if pack_manifest.is_file():
            try:
                pack_doc = _read_yaml_dict(pack_manifest)
                pid = pack_doc.get("id")
                if pid:
                    safe = _manifest_name(pid)
                    if safe:
                        name = safe
                    else:
                        logger.warning("unsafe pack id %r in %s; installing as %s",
                                       pid, listing_id, name)
            except Exception as exc:  # noqa: BLE001 -- keep fallback name
                logger.warning("unreadable pack.yaml in %s (%s); installing as %s",
                               listing_id, exc, name)

        manifest = root / ".toolpack.yaml"
        if name == default_name and manifest.is_file():
            try:
                pid = _read_yaml_dict(manifest).get("id")
                if pid:
                    safe = _manifest_name(pid)
                    if safe:
                        name = safe
                    else:
                        logger.warning("unsafe pack id %r in %s; installing as %s",
                                       pid, listing_id, name)
            except Exception as exc:  # noqa: BLE001 -- keep the listing-derived name
                logger.warning("unreadable .toolpack.yaml in %s (%s); installing as %s",
                               listing_id, exc, name)

        target = (packs_dir / name).resolve()
        if target.parent != packs_root:
            raise CommunityError(0, f"refusing to install outside {packs_root}: {name}")
        backup_dir: Optional[Path] = None
        if target.exists():
            owner = _installed_listing(target)
            if owner != listing_id and not (owner is None and name == default_name):
                raise CommunityError(
                    0, f"{target} already holds a different pack"
                       f"{f' (listing {owner})' if owner else ''}; not overwriting it")
            backup_dir = Path(tmp) / "prev_target"
            shutil.move(str(target), str(backup_dir))
        shutil.move(str(root), str(target))
        (target / _INSTALL_MARKER).write_text(f"{listing_id}{chr(10)}", encoding="utf-8")
        try:
            _wire_community_facets(
                target,
                listing_id=listing_id,
                pack_id=name,
                pack_doc=pack_doc,
                skills_dir=skills_dir,
                agents_dir=agents_dir,
                extensions_dir=extensions_dir,
            )
        except Exception:
            shutil.rmtree(target, ignore_errors=True)
            if backup_dir is not None and backup_dir.exists():
                shutil.move(str(backup_dir), str(target))
            raise
    return target


def get_payout_status(
    client: Any,
    genesis_url: str,
    headers: Mapping[str, str],
) -> Dict[str, Any]:
    """Fetch the creator's Stripe Connect payout account status from Genesis."""
    base = genesis_url.rstrip("/")
    resp = client.get(
        f"{base}/v1/marketplace/community/payout/connect/status",
        headers=dict(headers),
    )
    return _check(resp, "payout status")


def start_payout_connect(
    client: Any,
    genesis_url: str,
    headers: Mapping[str, str],
    return_url: str = "",
    refresh_url: str = "",
    *,
    email: str = "",
    country: str = "US",
) -> Dict[str, Any]:
    """Start or resume Stripe Connect creator payout onboarding on Genesis."""
    base = genesis_url.rstrip("/")
    payload: Dict[str, Any] = {}
    if return_url:
        payload["return_url"] = return_url
    if refresh_url:
        payload["refresh_url"] = refresh_url
    if email:
        payload["email"] = email
    if country:
        payload["country"] = country
    resp = client.post(
        f"{base}/v1/marketplace/community/payout/connect",
        json=payload,
        headers=_json_headers(headers),
    )
    return _check(resp, "payout connect")


def get_creator_earnings(
    client: Any,
    genesis_url: str,
    headers: Mapping[str, str],
) -> Dict[str, Any]:
    """Fetch the creator's sales, pending/paid earnings, and payout history."""
    base = genesis_url.rstrip("/")
    resp = client.get(
        f"{base}/v1/marketplace/community/my/earnings",
        headers=dict(headers),
    )
    return _check(resp, "creator earnings")


__all__ = [
    "COMMUNITY_PREFIX", "CommunityError", "Download", "PublishResult",
    "download_listing", "get_creator_earnings", "get_payout_status",
    "install_bundle", "publish_bundle", "start_payout_connect",
]
