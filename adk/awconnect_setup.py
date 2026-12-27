"""``adk awconnect install|status|path`` -- put the Awconnect browser extension on
this machine with one command, and say whether a browser actually loaded it.

Awconnect is a Chrome MV3 extension. Most owners should install it from the Chrome
Web Store (``STORE_URL``; the only true one-click install, and it auto-updates).
This command is for an UNPACKED load (a dev build, an enterprise variant, a
browser without store access), and three facts bound what any installer can do:

* stable Chrome ignores ``--load-extension`` (removed for branded builds in 137);
* off-store force-install policy (``ExtensionInstallForcelist``) only works on a
  managed (domain-joined / MDM) machine;
* ``chrome://extensions`` cannot be driven by automation.

So the best guided flow is: keep a STABLE folder the browser loads from
(``~/.aither/awconnect/current``), open ``chrome://extensions`` in the browser the
owner has, put the folder path on the clipboard, name the two clicks that remain
(Developer mode, Load unpacked -> paste), then WATCH the browser's own profile
files until the extension shows up. ``status`` reads those files read-only, which
is also how "it silently disappeared from Chrome" becomes visible instead of a
mystery.

Layout::

    ~/.aither/awconnect/<version>/      one immutable copy per version (rollback)
    ~/.aither/awconnect/current/        what the browser loads; refreshed IN PLACE
    ~/.aither/awconnect/current/.awconnect-install.json   {version, source, sha256}

``current`` is a real directory, not a symlink: a Windows symlink needs admin or
Developer Mode, and a browser that loaded ``current`` keeps loading it after
``--update`` rewrites its contents -- the owner clicks the extension's reload
arrow and runs the new version.

Sources, in order: the latest ``connect-v*`` GitHub release's ``*-<variant>-v<ver>.zip`` asset
(default variant ``unpacked`` -- the one build-connect.yml publishes WITH the manifest
key) with its ``.sha256`` VERIFIED (a mismatch or a missing checksum is a refusal,
never a warning), else a monorepo checkout's 4.x source
``AitherOS/apps/awconnect-next`` -- its built ``dist/`` when that matches the source
version, else BUILT from tracked files at a ref (``git archive`` of the app and its
``packages/awkit`` dependency into a temp dir, ``npm ci && npm run build`` there;
never built in the live shared tree) when node is on PATH -- else an explicit
``--from DIR``.
When the checkout is strictly newer than the newest release, the checkout wins --
installing an older release over a newer tree would be a downgrade the owner did
not ask for. The legacy ``awconnect/`` tree is never a source: it is the 3.x
extension, and staging it is how the 2026-10-05 installs silently ran a product
a major version behind the store.

The repo-root ``awconnect/`` folder is the RETIRED v3 tree (``awconnect/RETIRED.md``):
it used to be this fallback, so anyone without an authenticated gh CLI (the release
lookup reads a private repo) was handed v3. A checkout that cannot be staged (no
npm and no usable dist, offline) is a refusal that points at the Chrome Web Store
listing, not a silent v3 install.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: Where release metadata is read. Public releases are published on
#: Aitherium/awcopilot as v* tags (while legacy monorepo connect-v* tags remain
#: accepted for backwards compatibility). The fetch below prefers the
#: authenticated gh CLI when present and degrades cleanly to urllib on public
#: repos and in CI.
DEFAULT_RELEASES_API = "https://api.github.com/repos/Aitherium/awcopilot/releases?per_page=50"
RELEASE_TAG_PREFIX = "v"
RELEASE_TAG_PREFIXES = (RELEASE_TAG_PREFIX, "connect-v")
#: The default release variant. build-connect.yml publishes exactly two zips per
#: release tag, ``-public-`` (keyless, for the store) and ``-unpacked-`` (keeps
#: the manifest key, so the pinned id). The old default ``enterprise`` was never
#: built, so every default install fell through the chain -- name what exists.
DEFAULT_VARIANT = "unpacked"
VARIANTS = ("unpacked", "enterprise", "public")
#: Where a human finds the releases and the store listing when no source works.
RELEASES_PAGE = "https://github.com/Aitherium/awcopilot/releases"
WEBSTORE_URL = (
    "https://chromewebstore.google.com/detail/awcopilot/peeojgjhjficedkncdejbfnacooodbak"
)
#: The 4.x extension source inside a monorepo checkout.
NEXT_REL = Path("AitherOS") / "apps" / "awconnect-next"
#: npm ci + vite build of the 4.x tree on a cold cache takes minutes, not seconds.
BUILD_TIMEOUT_S = 900
#: Name markers that identify the extension in a manifest (display name varies:
#: "awcopilot — AI Sidepanel", "awconnect — AI Chat & Knowledge Assistant", older "AitherConnect").
NAME_MARKERS = ("awcopilot", "awconnect", "aitherconnect", "aither connect")
MARKER_FILE = ".awconnect-install.json"
#: Never shipped in the loadable folder (mirrors Build-Distributions.ps1's denylist).
EXCLUDE_NAMES = frozenset(
    {
        "web-ext-artifacts",
        "node_modules",
        ".git",
        ".gitignore",
        ".DS_Store",
        "tests",
        "spike",
        "docs",
        "_connect_temp",
    }
)
EXCLUDE_SUFFIXES = (".zip", ".crx", ".pem")
#: The 4.x extension inside a monorepo checkout, and the package it consumes from
#: source (``file:../packages/awkit``) -- the two trees a checkout build needs.
APP_REL = "AitherOS/apps/awconnect-next"
AWKIT_REL = "AitherOS/apps/packages/awkit"
#: The install path for anyone who does not need an unpacked build.
STORE_URL = WEBSTORE_URL
#: Never exported into the temp build tree: build outputs and installed deps of
#: the shared checkout would mask what ``npm ci`` / the build produce.
_BUILD_SKIP = frozenset({"node_modules", "dist", ".git"})
DEFAULT_WAIT_S = 120
POLL_EVERY_S = 3.0

FetchBytes = Callable[[str], bytes]


class AwconnectError(RuntimeError):
    """A refusal the CLI reports verbatim (exit 1)."""


class ChecksumMismatchError(AwconnectError):
    """A downloaded release asset does not hash to its published .sha256."""


# ── paths ────────────────────────────────────────────────────────────────────


def aither_home(env: Optional[Dict[str, str]] = None) -> Path:
    env = os.environ if env is None else env
    base = env.get("AITHER_HOME")
    return Path(base) if base else Path.home() / ".aither"


def install_root(env: Optional[Dict[str, str]] = None) -> Path:
    env = os.environ if env is None else env
    override = env.get("AITHER_AWCONNECT_HOME")
    return Path(override) if override else aither_home(env) / "awconnect"


def current_dir(env: Optional[Dict[str, str]] = None) -> Path:
    return install_root(env) / "current"


# Chrome's own manifest "version" rule: 1-4 dot-separated integers. Anything
# else is refused before it becomes a directory name under the install root --
# a manifest version of "../x" or an absolute path would otherwise make stage()
# rmtree and overwrite a directory outside it.
_VERSION_RE = re.compile(r"^\d{1,5}(\.\d{1,5}){0,3}$")


def safe_version_dir(root: Path, version: str) -> Path:
    """``root / version`` for a Chrome-valid version that stays inside ``root``."""
    v = str(version or "")
    if not _VERSION_RE.match(v):
        raise AwconnectError(
            f"refusing manifest version {v!r}: not a Chrome version (1-4 dotted integers)"
        )
    versioned = root / v
    if versioned.resolve().parent != root.resolve():
        raise AwconnectError(f"refusing manifest version {v!r}: resolves outside {root}")
    return versioned


def version_tuple(v: str) -> Tuple[int, ...]:
    """'3.8.0' -> (3, 8, 0). Non-numeric parts sort as 0 so junk never wins."""
    out: List[int] = []
    for part in str(v or "").strip().lstrip("v").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out) or (0,)


def read_marker(folder: Path) -> Dict[str, Any]:
    try:
        return json.loads((folder / MARKER_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def manifest_of(folder: Path) -> Dict[str, Any]:
    try:
        return json.loads((folder / "manifest.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def _norm(p: str) -> str:
    """Comparable form of a path as a browser wrote it (case-folded on Windows)."""
    s = os.path.normpath(str(p or "")).rstrip("\\/")
    return s.lower() if os.name == "nt" or ":\\" in s else s


# ── sources ──────────────────────────────────────────────────────────────────


@dataclass
class Candidate:
    kind: str  # "release" | "checkout" | "dir"
    version: str
    location: str  # asset URL, repo root, or folder
    sha256_url: str = ""
    ref: str = "HEAD"
    meta: Dict[str, Any] = field(default_factory=dict)


_ASSET_URL_RE = re.compile(
    r"https://github\.com/([^/]+)/([^/]+)/releases/download/([^/]+)/(.+)$")


def _gh_fetch(url: str) -> Optional[bytes]:
    """Read a GitHub URL through the authenticated ``gh`` CLI, or None.

    None means "no gh, not authenticated, or it failed" -- every caller falls
    back to the anonymous urllib path, so public-repo and CI behaviour cannot
    change. WHY (measured 2026-10-05): this repo is private, so the anonymous
    releases probe answered 404, ``latest_release`` returned None (its designed
    "no release source"), and ``adk awconnect install`` silently staged the
    LEGACY ``awconnect/`` checkout while the product shipped as ``connect-v4.x``
    release assets -- v4 could only be installed by hand. gh reads both the API
    and the assets.
    """
    if not shutil.which("gh"):
        return None
    try:
        if url.startswith("https://api.github.com/"):
            out = subprocess.run(
                ["gh", "api", url[len("https://api.github.com/"):]],
                capture_output=True, timeout=60,
            )
            return out.stdout if out.returncode == 0 and out.stdout else None
        match = _ASSET_URL_RE.match(url)
        if match:
            owner, repo, tag, name = match.groups()
            jq = subprocess.run(
                ["gh", "api", f"repos/{owner}/{repo}/releases/tags/{tag}",
                 "--jq", f'.assets[] | select(.name == "{name}") | .id'],
                capture_output=True, text=True, encoding="utf-8", timeout=60,
            )
            asset_id = (jq.stdout or "").strip().splitlines()[:1]
            if jq.returncode != 0 or not asset_id:
                return None
            blob = subprocess.run(
                ["gh", "api", f"repos/{owner}/{repo}/releases/assets/{asset_id[0]}",
                 "-H", "Accept: application/octet-stream"],
                capture_output=True, timeout=120,
            )
            return blob.stdout if blob.returncode == 0 and blob.stdout else None
    except Exception:  # noqa: BLE001 -- any gh failure degrades to urllib
        return None
    return None


def _default_fetch(url: str) -> bytes:
    via_gh = _gh_fetch(url)
    if via_gh is not None:
        return via_gh
    import urllib.request

    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json, application/octet-stream;q=0.9, */*;q=0.5",
            "User-Agent": "awdk-awconnect-setup",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 -- https URLs we build
        return resp.read()


def latest_release(
    fetch: FetchBytes, api_url: str = DEFAULT_RELEASES_API, variant: str = DEFAULT_VARIANT
) -> Optional[Candidate]:
    """The newest ``v*`` (public ``Aitherium/awcopilot``) or legacy ``connect-v*`` release
    that carries the zip AND its checksum.

    Returns None when the API cannot be read (private repo -> 404, offline) --
    that is "no release source", not an error.
    """
    try:
        releases = json.loads(fetch(api_url).decode("utf-8"))
    except Exception:  # noqa: BLE001 -- unreadable metadata == no release source
        return None
    if not isinstance(releases, list):
        return None
    best: Optional[Candidate] = None
    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
            continue
        tag = str(rel.get("tag_name") or "")
        version = ""
        for prefix in RELEASE_TAG_PREFIXES:
            if tag.startswith(prefix):
                cand_ver = tag[len(prefix) :]
                if cand_ver and cand_ver[0].isdigit():
                    version = cand_ver
                    break
        if not version:
            continue
        assets = {
            str(a.get("name")): str(a.get("browser_download_url") or "")
            for a in rel.get("assets") or []
            if isinstance(a, dict)
        }
        chain = (variant,) if variant == "public" else (variant, "unpacked", "public")
        for var in dict.fromkeys(chain):
            # "unpacked" before "public": the browser loads current/ as an
            # unpacked extension, so its id must come from the manifest "key"
            # (the pinned id both manifests share, already accepted by the
            # identity service and the local daemon). The PUBLIC zip is built
            # WITHOUT a key for the store to assign its own id -- staged here
            # it would get a PATH-derived id (measured 2026-10-06: 4.1.x was
            # staged keyless and sign-in answered "Invalid redirect_uri").
            # Matched by suffix, not a hardcoded stem: the build names the zip
            # after the product, and a rename must not silently drop the source.
            suffix = f"-{var}-v{version}.zip"
            name = next(
                (n for n in sorted(assets) if n.endswith(suffix) and f"{n}.sha256" in assets), ""
            )
            if name:
                cand = Candidate(
                    "release",
                    version,
                    assets[name],
                    sha256_url=assets[f"{name}.sha256"],
                    meta={"tag": tag, "asset": name},
                )
                if best is None or version_tuple(version) > version_tuple(best.version):
                    best = cand
                break
    return best


def no_source_hint() -> str:
    """The places a human can get the extension when this machine cannot stage it."""
    return (
        f"install it publicly from the Chrome Web Store ({WEBSTORE_URL}), "
        f"download a release from GitHub ({RELEASES_PAGE}), "
        "or pass a local unpacked extension directory via --from <unzipped folder>"
    )


def _next_source(cand: Path) -> Optional[Path]:
    """``cand``'s 4.x extension source dir, or None.

    Accepts the monorepo root, its ``AitherOS/`` subdir, or the awconnect-next
    dir itself (AITHER_AWCONNECT_REPO may name any of the three)."""
    for d in (cand / NEXT_REL, cand / "apps" / "awconnect-next", cand):
        if not (d / "package.json").is_file():
            continue
        name = str(manifest_of(d / "public").get("name") or "").lower()
        if any(m in name for m in NAME_MARKERS):
            return d
    return None


def find_checkout(
    env: Optional[Dict[str, str]] = None, start: Optional[Path] = None
) -> Optional[Path]:
    """The 4.x source dir (``AitherOS/apps/awconnect-next``) of a checkout, or None.

    Never the legacy ``awconnect/`` tree: that is the 3.x extension."""
    env = os.environ if env is None else env
    seeds: List[Path] = []
    for key in ("AITHER_AWCONNECT_REPO", "AITHEROS_ROOT", "AITHER_REPO"):
        if env.get(key):
            seeds.append(Path(env[key]))
    if start is not None:
        seeds.append(start)
    seeds.append(Path(__file__).resolve().parent)
    for seed in seeds:
        for cand in [seed, *seed.parents]:
            found = _next_source(cand)
            if found is not None:
                return found
    return None


def checkout_candidate(root: Path, ref: str = "HEAD") -> Optional[Candidate]:
    """``root`` is the awconnect-next dir find_checkout returned."""
    ver = str(manifest_of(root / "public").get("version") or "")
    if not ver:
        return None
    return Candidate("checkout", ver, str(root), ref=ref)


def choose_source(
    release: Optional[Candidate], checkout: Optional[Candidate], prefer: str = "auto"
) -> Optional[Candidate]:
    """Release first; a strictly newer checkout wins (never a silent downgrade)."""
    if prefer == "release":
        return release
    if prefer == "checkout":
        return checkout
    if release and checkout:
        if version_tuple(checkout.version) > version_tuple(release.version):
            return checkout
        return release
    return release or checkout


# ── staging ──────────────────────────────────────────────────────────────────


def _excluded(rel_parts: Iterable[str]) -> bool:
    parts = list(rel_parts)
    if any(p in EXCLUDE_NAMES for p in parts):
        return True
    return bool(parts) and parts[-1].lower().endswith(EXCLUDE_SUFFIXES)


def _safe_target(dest: Path, rel: str) -> Optional[Path]:
    """Refuse absolute paths and ``..`` escapes (zip-slip)."""
    rel = rel.replace("\\", "/").lstrip("/")
    if not rel or rel.endswith("/"):
        return None
    target = (dest / rel).resolve()
    if dest.resolve() not in target.parents:
        raise AwconnectError(f"refusing archive entry outside the target: {rel}")
    return target


def verify_sha256(blob: bytes, sha_text: str) -> str:
    """Return the digest, or raise ChecksumMismatchError. ``sha_text`` is ``<hex>  <name>``."""
    expected = (sha_text.strip().split() or [""])[0].lower()
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise ChecksumMismatchError("the release's .sha256 file holds no SHA-256 digest")
    actual = hashlib.sha256(blob).hexdigest()
    if actual != expected:
        raise ChecksumMismatchError(
            f"checksum mismatch: asset hashes to {actual[:16]}…, release says {expected[:16]}… "
            "-- refusing to install it"
        )
    return actual


def stage_release(cand: Candidate, dest: Path, fetch: FetchBytes) -> Dict[str, Any]:
    if not cand.sha256_url:
        raise ChecksumMismatchError(
            "release asset has no .sha256 -- refusing an unverifiable install"
        )
    sha_text = fetch(cand.sha256_url).decode("utf-8", "replace")
    blob = fetch(cand.location)
    digest = verify_sha256(blob, sha_text)
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        for info in zf.infolist():
            target = _safe_target(dest, info.filename)
            if target is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
    return {"sha256": digest}


def _tail(text: Any, lines: int = 8) -> str:
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return "\n".join(str(text or "").strip().splitlines()[-lines:])


def _export_build_tree(
    root: Path, ref: str, work: Path, run: Callable[..., Any] = subprocess.run
) -> str:
    """Put APP_REL + AWKIT_REL at ``ref`` under ``work`` -- tracked files only.

    Falls back to a copy of the working tree (minus node_modules/dist) when git is
    unavailable, e.g. a source tarball with no .git. Returns the method used.
    """
    try:
        proc = run(
            ["git", "-C", str(root), "archive", "--format=tar", ref, APP_REL, AWKIT_REL],
            capture_output=True,
            timeout=120,
            check=False,
        )
        blob = proc.stdout if proc.returncode == 0 else b""
    except (OSError, subprocess.SubprocessError):
        blob = b""
    if blob:
        with tarfile.open(fileobj=io.BytesIO(blob)) as tf:
            for member in tf.getmembers():
                if not member.isfile() or _BUILD_SKIP.intersection(member.name.split("/")):
                    continue
                target = _safe_target(work, member.name)
                src = tf.extractfile(member)
                if target is None or src is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
        return "git-archive"
    for rel in (APP_REL, AWKIT_REL):
        src_root = root / rel
        for path in src_root.rglob("*"):
            rel_parts = path.relative_to(src_root).parts
            if path.is_dir() or _BUILD_SKIP.intersection(rel_parts):
                continue
            target = work.joinpath(*Path(rel).parts, *rel_parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
    return "copy"


def _monorepo_root(src: Path) -> Optional[Path]:
    """The monorepo root above an ``APP_REL`` dir, or None for a stand-alone tree."""
    tail = Path(APP_REL).parts
    if len(src.parts) > len(tail) and tuple(src.parts[-len(tail):]) == tail:
        return src.parents[len(tail) - 1]
    return None


def _build_in_temp(
    cand: Candidate, src: Path, dest: Path, npm: str, run: Callable[..., Any]
) -> Dict[str, Any]:
    """Export the app (+ awkit) at ``cand.ref`` to a temp dir, build, stage its dist/.

    ``dist/manifest.json`` keeps the manifest ``key`` (vite copies public/ as is),
    so the staged folder loads with the fixed first-party id, exactly like the
    release's unpacked zip. Any failure is a refusal naming the store/releases."""
    root = _monorepo_root(src)
    with tempfile.TemporaryDirectory(prefix="awconnect-build-") as td:
        work = Path(td)
        if root is not None:
            method = _export_build_tree(root, cand.ref, work, run)
            app = work / APP_REL
        else:
            # A stand-alone awconnect-next dir (AITHER_AWCONNECT_REPO): copy it alone.
            app = work / "awconnect-next"
            for path in src.rglob("*"):
                rel_parts = path.relative_to(src).parts
                if path.is_dir() or _BUILD_SKIP.intersection(rel_parts):
                    continue
                target = app.joinpath(*rel_parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
            method = "copy"
        if not (app / "package.json").is_file():
            raise AwconnectError(
                f"{APP_REL} has no package.json at {cand.ref} -- cannot build it; "
                + no_source_hint()
            )
        for args in (["ci"], ["run", "build"]):
            label = "npm " + " ".join(args)
            try:
                proc = run(
                    [npm, *args],
                    cwd=str(app),
                    capture_output=True,
                    timeout=BUILD_TIMEOUT_S,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise AwconnectError(
                    f"`{label}` could not run in {src}: {exc} -- {no_source_hint()}"
                ) from exc
            code = getattr(proc, "returncode", 1)
            if code != 0:
                out = getattr(proc, "stderr", b"") or getattr(proc, "stdout", b"")
                raise AwconnectError(
                    f"`{label}` failed in {src} (exit {code}):\n{_tail(out)}\n"
                    f"-- {no_source_hint()}"
                )
        dist = app / "dist"
        built = str(manifest_of(dist).get("version") or "")
        if not built:
            raise AwconnectError(
                f"`npm run build` succeeded but {dist} has no manifest.json -- "
                + no_source_hint()
            )
        _copy_dist(dist, dest)
    return {
        "method": f"{method}+npm-build",
        "source_version": cand.version,
        "dist_version": built,
        "ref": cand.ref,
    }


def _copy_dist(dist: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for path in dist.rglob("*"):
        rel_parts = path.relative_to(dist).parts
        if path.is_dir() or _excluded(rel_parts):
            continue
        target = dest.joinpath(*rel_parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def stage_checkout(
    cand: Candidate,
    dest: Path,
    run: Callable[..., Any] = subprocess.run,
    which: Optional[Callable[[str], Optional[str]]] = None,
    min_version: str = "",
) -> Dict[str, Any]:
    """Stage the 4.x tree's built ``dist/`` -- building it first when needed.

    The source tree is TypeScript + vite, so nothing in it is loadable until it is
    built. A ``dist/`` whose manifest version matches the source is used as is;
    otherwise, with node + npm on PATH, ``npm ci && npm run build`` produces it
    (dist/ and node_modules/ are gitignored, so the tracked tree is untouched).
    Without node a stale dist/ still beats nothing (stage() records the dist's own
    manifest version, so nothing is mislabelled) -- UNLESS it is older than
    ``min_version`` (the release install() would otherwise have used): choose_source
    picked this checkout for its SOURCE version, and staging an older dist in its
    place would be exactly the silent downgrade the release-first rule forbids, so
    that is a refusal install() answers by staging the release. No dist/ at all is
    a refusal naming where to get a built copy.
    """
    # Resolved per call, not bound at import, so install()'s callers (and tests)
    # see the PATH as it is now.
    which = which or shutil.which
    src = Path(cand.location)
    dist = src / "dist"
    built = str(manifest_of(dist).get("version") or "")
    method = "dist"
    if built != cand.version:
        npm = which("npm")
        if npm and which("node"):
            # Built in a temp tree from tracked files at cand.ref, never in the live
            # shared checkout (its node_modules/dist belong to whoever works there).
            return _build_in_temp(cand, src, dest, npm, run)
        elif not built:
            raise AwconnectError(
                f"{src} has no built dist/ and node/npm is not on PATH to build it -- "
                + no_source_hint()
            )
        elif min_version and version_tuple(built) < version_tuple(min_version):
            raise AwconnectError(
                f"{dist} is {built}, older than release {min_version}, and node/npm is "
                "not on PATH to rebuild it -- refusing to stage a downgrade"
            )
        else:
            method = "dist-stale"
    _copy_dist(dist, dest)
    return {"method": method, "source_version": cand.version, "dist_version": built}


def _replace_contents(folder: Path, source: Path) -> None:
    """Make ``folder`` hold exactly ``source``'s files WITHOUT removing ``folder``
    itself -- the browser holds that path; deleting and recreating it is fine on
    POSIX but races an open handle on Windows."""
    folder.mkdir(parents=True, exist_ok=True)
    for child in folder.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    for child in source.iterdir():
        if child.is_dir():
            shutil.copytree(child, folder / child.name)
        else:
            shutil.copy2(child, folder / child.name)


def stage(
    cand: Candidate,
    env: Optional[Dict[str, str]] = None,
    fetch: FetchBytes = _default_fetch,
    run: Callable[..., Any] = subprocess.run,
    min_version: str = "",
) -> Dict[str, Any]:
    """Materialize ``cand`` as ``<root>/<version>/`` and refresh ``current/`` in place.

    ``min_version`` floors a checkout's stale-dist fallback (see stage_checkout)."""
    root = install_root(env)
    root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".staging-", dir=str(root)))
    try:
        if cand.kind == "release":
            meta = stage_release(cand, tmp, fetch)
        elif cand.kind == "checkout":
            meta = stage_checkout(cand, tmp, run, min_version=min_version)
        elif cand.kind == "dir":
            src = Path(cand.location)
            for path in src.rglob("*"):
                rel_parts = path.relative_to(src).parts
                if path.is_file() and not _excluded(rel_parts):
                    target = tmp.joinpath(*rel_parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, target)
            meta = {"method": "copy"}
        else:  # pragma: no cover -- programming error
            raise AwconnectError(f"unknown source kind {cand.kind!r}")
        man = manifest_of(tmp)
        if not man.get("manifest_version"):
            raise AwconnectError("the staged copy has no valid manifest.json -- refusing it")
        version = str(man.get("version") or cand.version)
        versioned = safe_version_dir(root, version)
        marker = {
            "version": version,
            "source": cand.kind,
            "location": cand.location,
            "installed_at": int(time.time()),
            **meta,
        }
        (tmp / MARKER_FILE).write_text(json.dumps(marker, indent=2), encoding="utf-8")
        if versioned.exists():
            shutil.rmtree(versioned)
        shutil.copytree(tmp, versioned)
        _replace_contents(root / "current", tmp)
        # The browser loads current/ unpacked. A keyed manifest (the -unpacked-
        # release zip, awconnect-next's dist/) pins the id to the key's -- the
        # first-party id the daemon already trusts; a keyless one gets an id
        # fixed by the path. Either way allow exactly that id on the local
        # daemon's /identity/whoami, and report the id the browser will show.
        from adk.extension_id import (
            allow_extension_id,
            key_extension_id,
            unpacked_extension_id,
        )
        try:
            ext_id = key_extension_id(man["key"]) if man.get("key") else ""
        except ValueError:
            ext_id = ""
        ext_id = ext_id or unpacked_extension_id(root / "current")
        allow_extension_id(ext_id, aither_home(env) / "awconnect" / "allowed_extension_ids")
        return {
            "version": version,
            "path": str(root / "current"),
            "extension_id": ext_id,
            "versioned_path": str(versioned),
            **marker,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── browsers ─────────────────────────────────────────────────────────────────


@dataclass
class Browser:
    id: str
    name: str
    exe: Optional[str]
    user_data: Optional[Path]
    extensions_url: str = "chrome://extensions"


def _browser_table(
    platform: str, env: Dict[str, str], home: Path
) -> List[Tuple[str, str, List[str], List[Path], str]]:
    if platform == "win32":
        pf = [
            env.get("ProgramFiles", r"C:\Program Files"),
            env.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ]
        local = env.get("LOCALAPPDATA", str(home / "AppData" / "Local"))
        return [
            (
                "chrome",
                "Google Chrome",
                [str(Path(b) / "Google/Chrome/Application/chrome.exe") for b in (*pf, local)],
                [Path(local) / "Google/Chrome/User Data"],
                "chrome://extensions",
            ),
            (
                "edge",
                "Microsoft Edge",
                [str(Path(b) / "Microsoft/Edge/Application/msedge.exe") for b in (*pf, local)],
                [Path(local) / "Microsoft/Edge/User Data"],
                "edge://extensions",
            ),
            (
                "brave",
                "Brave",
                [
                    str(Path(b) / "BraveSoftware/Brave-Browser/Application/brave.exe")
                    for b in (*pf, local)
                ],
                [Path(local) / "BraveSoftware/Brave-Browser/User Data"],
                "brave://extensions",
            ),
        ]
    if platform == "darwin":
        sup = home / "Library/Application Support"
        return [
            (
                "chrome",
                "Google Chrome",
                [
                    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                    str(home / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                ],
                [sup / "Google/Chrome"],
                "chrome://extensions",
            ),
            (
                "edge",
                "Microsoft Edge",
                ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"],
                [sup / "Microsoft Edge"],
                "edge://extensions",
            ),
            (
                "brave",
                "Brave",
                ["/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"],
                [sup / "BraveSoftware/Brave-Browser"],
                "brave://extensions",
            ),
        ]
    cfg = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    return [
        (
            "chrome",
            "Google Chrome",
            ["google-chrome", "google-chrome-stable"],
            [cfg / "google-chrome"],
            "chrome://extensions",
        ),
        (
            "chromium",
            "Chromium",
            ["chromium", "chromium-browser"],
            [cfg / "chromium"],
            "chrome://extensions",
        ),
        (
            "edge",
            "Microsoft Edge",
            ["microsoft-edge", "microsoft-edge-stable"],
            [cfg / "microsoft-edge"],
            "edge://extensions",
        ),
        (
            "brave",
            "Brave",
            ["brave-browser", "brave"],
            [cfg / "BraveSoftware/Brave-Browser"],
            "brave://extensions",
        ),
    ]


def detect_browsers(
    platform: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    home: Optional[Path] = None,
    exists: Callable[[str], bool] = os.path.exists,
    which: Callable[[str], Optional[str]] = shutil.which,
) -> List[Browser]:
    """Installed Chromium-family browsers, preference order Chrome > Edge > Brave.

    A browser counts when its executable OR its profile directory exists -- the
    profile alone is enough for ``status``; ``install`` needs the executable.
    """
    platform = platform or sys.platform
    env = dict(os.environ) if env is None else env
    home = home or Path.home()
    found: List[Browser] = []
    for bid, name, exes, datas, ext_url in _browser_table(platform, env, home):
        exe = None
        for cand in exes:
            if os.sep in cand or "/" in cand or "\\" in cand:
                if exists(cand):
                    exe = cand
                    break
            else:
                hit = which(cand)
                if hit:
                    exe = hit
                    break
        data = next((d for d in datas if exists(str(d))), None)
        if exe or data:
            found.append(Browser(bid, name, exe, data, ext_url))
    return found


# ── status ───────────────────────────────────────────────────────────────────


def _profiles(user_data: Path) -> List[Path]:
    out: List[Path] = []
    try:
        for child in sorted(user_data.iterdir()):
            if child.is_dir() and (child.name == "Default" or child.name.startswith("Profile ")):
                out.append(child)
    except OSError as exc:
        # An unreadable profile dir is "no profiles here", said out loud.
        logger.debug("awconnect: cannot list %s: %s", user_data, exc)
    return out


def _ext_settings(profile: Path) -> Dict[str, Dict[str, Any]]:
    """extensions.settings merged from Preferences and Secure Preferences.

    Chrome moved unpacked extensions into Secure Preferences (MAC-protected); an
    older build or Edge may keep them in Preferences. Read both, never write.
    """
    merged: Dict[str, Dict[str, Any]] = {}
    for fname in ("Preferences", "Secure Preferences"):
        try:
            data = json.loads((profile / fname).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        settings = (data.get("extensions") or {}).get("settings") or {}
        for ext_id, entry in settings.items():
            if isinstance(entry, dict):
                merged.setdefault(ext_id, {}).update(entry)
    return merged


def _is_enabled(entry: Dict[str, Any]) -> bool:
    reasons = entry.get("disable_reasons")
    if reasons not in (None, 0, [], {}):
        return False
    return entry.get("state", 1) != 0


def _entry_matches(
    entry: Dict[str, Any], known_paths: Iterable[str]
) -> Tuple[bool, Dict[str, Any]]:
    path = str(entry.get("path") or "")
    man = entry.get("manifest") if isinstance(entry.get("manifest"), dict) else {}
    if not man and path and os.path.isabs(path):
        man = manifest_of(Path(path))
    npath = _norm(path) if path else ""
    if npath and npath in {_norm(p) for p in known_paths}:
        return True, man
    name = str(man.get("name") or "").lower()
    if any(m in name for m in NAME_MARKERS):
        return True, man
    return False, man


def _swarm_status_snapshot(env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Read-only local Swarm + awsh harness readiness advertised in ``awconnect status``."""
    e = os.environ if env is None else env
    harness_url = (e.get("AITHER_HARNESS_URL") or "http://127.0.0.1:8362").strip().rstrip("/")
    genesis_url = (e.get("AITHER_SWARM_API_URL") or e.get("AITHER_GENESIS_URL") or "").strip().rstrip("/")
    if not genesis_url:
        try:
            from adk.control_plane import genesis_data_base  # noqa: PLC0415

            genesis_url = genesis_data_base().rstrip("/")
        except Exception:  # noqa: BLE001
            genesis_url = "https://api.aitherium.com/api/bridge/genesis"
    ui_url = (e.get("AITHER_SWARM_UI_URL") or "https://app.aitherium.com/swarm").strip()
    harnesses: List[str] = []
    try:
        from adk.harnesses.registry import detect as _detect_harness

        for hid in ("claude", "codex", "gemini", "aither", "awdk"):
            if _detect_harness(hid).get("available"):
                harnesses.append(hid)
    except Exception:  # noqa: BLE001
        harnesses = []
    return {
        "ui_url": ui_url,
        "swarms_endpoint": f"{genesis_url}/swarms",
        "harness_url": harness_url,
        "local_harnesses": harnesses,
        "swarm_ready": bool(harnesses),
    }


def status(
    env: Optional[Dict[str, str]] = None, browsers: Optional[List[Browser]] = None
) -> Dict[str, Any]:
    """What every browser profile says about Awconnect. Read-only."""
    root = install_root(env)
    cur = root / "current"
    latest = read_marker(cur)
    latest_version = str(latest.get("version") or manifest_of(cur).get("version") or "")
    known = [str(cur)]
    try:
        known += [str(p) for p in root.iterdir() if p.is_dir()]
    except OSError as exc:
        # No install root yet: only a manifest-name match can find the extension.
        logger.debug("awconnect: no install root %s: %s", root, exc)
    browsers = detect_browsers(env=env) if browsers is None else browsers
    hits: List[Dict[str, Any]] = []
    for br in browsers:
        if not br.user_data:
            continue
        for prof in _profiles(br.user_data):
            for ext_id, entry in _ext_settings(prof).items():
                ok, man = _entry_matches(entry, known)
                if not ok:
                    continue
                path = str(entry.get("path") or "")
                ver = str(man.get("version") or "")
                stale = bool(
                    latest_version and ver and version_tuple(ver) < version_tuple(latest_version)
                )
                hits.append(
                    {
                        "browser": br.id,
                        "browser_name": br.name,
                        "profile": prof.name,
                        "extension_id": ext_id,
                        "version": ver,
                        "path": path,
                        "unpacked": entry.get("location") == 4,
                        "enabled": _is_enabled(entry),
                        "uses_current": bool(path) and _norm(path) == _norm(str(cur)),
                        "stale": stale,
                    }
                )
    enabled = [h for h in hits if h["enabled"]]
    if not hits:
        state = "not_installed"
    elif not enabled:
        state = "disabled"
    elif any(h["stale"] for h in enabled):
        state = "stale"
    else:
        state = "installed"
    return {
        "state": state,
        "installed": bool(enabled),
        "hits": hits,
        "latest": {
            "version": latest_version,
            "path": str(cur),
            "present": (cur / "manifest.json").is_file(),
            "source": latest.get("source", ""),
        },
        "browsers": [
            {
                "id": b.id,
                "name": b.name,
                "exe": b.exe,
                "user_data": str(b.user_data) if b.user_data else None,
            }
            for b in browsers
        ],
        "swarm": _swarm_status_snapshot(env),
    }


def status_line(st: Dict[str, Any]) -> str:
    """One human line, shared by the CLI, awsh and the awdesk tray."""
    state = st.get("state")
    hits = st.get("hits") or []
    live = next((h for h in hits if h.get("enabled")), None) or (hits[0] if hits else None)
    where = f"{live['browser_name']} / {live['profile']}" if live else ""
    latest = (st.get("latest") or {}).get("version") or "?"
    if state == "installed":
        return f"Awconnect {live['version'] or ''} installed ({where})".replace("  ", " ")
    if state == "stale":
        return f"Awconnect {live['version']} is stale ({where}); {latest} is ready -- reload it"
    if state == "disabled":
        return f"Awconnect is installed but disabled ({where})"
    return "Awconnect is not installed in any browser profile"


# ── install ──────────────────────────────────────────────────────────────────


def copy_to_clipboard(
    text: str, platform: Optional[str] = None, run: Callable[..., Any] = subprocess.run
) -> bool:
    platform = platform or sys.platform
    if platform == "win32":
        cmds = [["clip"]]
    elif platform == "darwin":
        cmds = [["pbcopy"]]
    else:
        cmds = [
            ["wl-copy"],
            ["xclip", "-selection", "clipboard"],
            ["xsel", "--clipboard", "--input"],
        ]
    for cmd in cmds:
        try:
            proc = run(cmd, input=text.encode("utf-8"), timeout=10, check=False)
            if getattr(proc, "returncode", 1) == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def open_extensions_page(br: Browser, popen: Callable[..., Any] = subprocess.Popen) -> bool:
    """Start the browser exe with its extensions URL.

    ``webbrowser.open`` / ``start`` refuse chrome:// URLs; the browser binary
    given the URL as an argument opens it (in the running instance if any).
    """
    if not br.exe:
        return False
    try:
        popen(
            [br.exe, br.extensions_url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            **({"close_fds": True} if os.name != "nt" else {}),
        )
        return True
    except OSError:
        return False


def next_steps(br: Optional[Browser], folder: str, copied: bool) -> List[str]:
    page = br.extensions_url if br else "chrome://extensions"
    return [
        f"In {br.name if br else 'your browser'} ({page}): turn on Developer mode (top right).",
        "Click Load unpacked and paste the folder path"
        + (" (it is on your clipboard)" if copied else "")
        + f": {folder}",
    ]


def pick_browser(browsers: List[Browser], want: str = "") -> Optional[Browser]:
    usable = [b for b in browsers if b.exe]
    if want:
        return next((b for b in usable if b.id == want), None)
    return usable[0] if usable else None


def wait_for_install(
    env: Optional[Dict[str, str]],
    seconds: float,
    browsers: Optional[List[Browser]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    deadline = clock() + seconds
    st = status(env, browsers)
    while not (st["installed"] and any(h["uses_current"] for h in st["hits"] if h["enabled"])):
        if clock() >= deadline:
            break
        sleep(POLL_EVERY_S)
        st = status(env, browsers)
    return st


def install(
    *,
    env: Optional[Dict[str, str]] = None,
    prefer: str = "auto",
    from_dir: str = "",
    ref: str = "HEAD",
    variant: str = DEFAULT_VARIANT,
    browser: str = "",
    wait: float = DEFAULT_WAIT_S,
    open_browser: bool = True,
    fetch: FetchBytes = _default_fetch,
    run: Callable[..., Any] = subprocess.run,
    popen: Callable[..., Any] = subprocess.Popen,
    browsers: Optional[List[Browser]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    log: Callable[[str], None] = print,
    update_only: bool = False,
) -> Dict[str, Any]:
    env = dict(os.environ) if env is None else env
    rel: Optional[Candidate] = None
    if from_dir:
        src = Path(from_dir)
        man = manifest_of(src)
        if not man:
            raise AwconnectError(f"{from_dir} has no manifest.json")
        cand: Optional[Candidate] = Candidate("dir", str(man.get("version") or ""), str(src))
    else:
        api = env.get("AITHER_AWCONNECT_RELEASES_API", DEFAULT_RELEASES_API)
        rel = latest_release(fetch, api, variant) if prefer in ("auto", "release") else None
        root = find_checkout(env) if prefer in ("auto", "checkout") else None
        chk = checkout_candidate(root, ref) if root else None
        cand = choose_source(rel, chk, prefer)
    if cand is None:
        raise AwconnectError(
            "no Awconnect source: no readable v*/connect-v* release "
            "and no AitherOS/apps/awconnect-next checkout found (set AITHEROS_ROOT) -- "
            + no_source_hint()
        )
    log(f"  source: {cand.kind} {cand.version} ({cand.location})")
    if cand.kind == "checkout" and rel is not None:
        # The checkout won on its SOURCE version (normal on develop right after a
        # version bump), but turning source into a loadable dist/ can still fail:
        # no node and an older dist, or a build that does not pass on a WIP tree.
        # The release was a good answer all along, so a failed checkout falls back
        # to it rather than leaving the user with nothing staged.
        try:
            staged = stage(cand, env, fetch=fetch, run=run, min_version=rel.version)
        except AwconnectError as exc:
            log(f"  checkout {cand.version} could not be staged ({exc});")
            log(f"  falling back to release {rel.version} ({rel.location})")
            cand = rel
            staged = stage(cand, env, fetch=fetch, run=run)
    else:
        staged = stage(cand, env, fetch=fetch, run=run)
    log(
        f"  staged: {staged['path']}  (version {staged['version']}; "
        f"copy kept at {staged['versioned_path']})"
    )
    before = status(env, browsers)
    result: Dict[str, Any] = {"staged": staged, "source": cand.kind}
    already = [h for h in before["hits"] if h["enabled"] and h["uses_current"]]
    if already or update_only:
        if already:
            log(
                "  already loaded from this folder -- click the reload arrow on the Awconnect card"
                " in chrome://extensions (or restart the browser) to run the new copy."
            )
        result["status"] = before
        result["steps"] = []
        return result
    browsers_list = detect_browsers(env=env) if browsers is None else browsers
    br = pick_browser(browsers_list, browser)
    if browser and br is None:
        raise AwconnectError(f"browser {browser!r} is not installed here")
    copied = copy_to_clipboard(staged["path"], run=run)
    opened = open_extensions_page(br, popen) if (br and open_browser) else False
    steps = next_steps(br, staged["path"], copied)
    result.update(
        {"browser": br.id if br else None, "opened": opened, "clipboard": copied, "steps": steps}
    )
    if br is None:
        log(
            "  no Chrome, Edge or Brave executable found -- "
            "open your browser's extensions page yourself."
        )
    elif opened:
        log(f"  opened {br.extensions_url} in {br.name}.")
    log("  two clicks left:")
    for i, step in enumerate(steps, 1):
        log(f"    {i}. {step}")
    if wait > 0:
        log(f"  watching the browser profile for up to {int(wait)}s…")
        st = wait_for_install(env, wait, browsers, sleep=sleep, clock=clock)
        result["status"] = st
        log(
            "  "
            + (
                status_line(st)
                if st["installed"]
                else "not seen yet -- run `adk awconnect status` after you click Load unpacked."
            )
        )
    return result


# ── CLI ──────────────────────────────────────────────────────────────────────


def register_parser(sub: Any) -> None:
    p = sub.add_parser("awconnect", help="Install / check the Awconnect browser extension")
    asub = p.add_subparsers(dest="awconnect_action")
    ins = asub.add_parser(
        "install",
        help="Stage the extension, open the browser's extensions page, "
        "copy the folder path, and watch for the load",
    )
    ins.add_argument(
        "--update",
        action="store_true",
        help="Refresh the folder in place only (no browser, no wait)",
    )
    ins.add_argument("--source", choices=["auto", "release", "checkout"], default="auto")
    ins.add_argument(
        "--from", dest="from_dir", default="",
        help="Install from this folder (an unzipped release, or awconnect-next/dist)"
    )
    ins.add_argument(
        "--ref", default="HEAD",
        help="Git ref a checkout source is built from (tracked files, in a temp tree)",
    )
    ins.add_argument(
        "--variant",
        choices=list(VARIANTS),
        default=DEFAULT_VARIANT,
        help="Release asset variant (default unpacked: keeps the manifest key, so the "
        "pinned id); any choice falls back unpacked -> public "
        "(public is keyless and would stage a path-derived extension id)",
    )
    ins.add_argument("--browser", default="", help="chrome | edge | brave | chromium")
    ins.add_argument(
        "--wait",
        type=float,
        default=DEFAULT_WAIT_S,
        help=f"Seconds to watch for the load (default {DEFAULT_WAIT_S}; 0 = do not wait)",
    )
    ins.add_argument("--no-open", action="store_true", help="Do not open the browser")
    ins.add_argument("--json", action="store_true")
    st = asub.add_parser("status", help="Is Awconnect loaded, enabled and current in any browser?")
    st.add_argument("--json", action="store_true")
    asub.add_parser("path", help="Print the folder to Load unpacked")
    pr = asub.add_parser(
        "pair",
        help="Pair the Awconnect extension with this machine's daemon: approve a "
             "code it shows, list pending requests, or revoke every paired token",
    )
    pr.add_argument("pair_action", nargs="?", default="pending",
                    choices=["pending", "approve", "revoke"],
                    help="pending (default), approve <code>, revoke")
    pr.add_argument("code", nargs="?", default="", help="the 6-digit code the extension shows")
    nh = asub.add_parser(
        "native-host",
        help="Run the Chromium Native Messaging host stdio bridge (or --install-manifest)",
    )
    nh.add_argument(
        "--install-manifest",
        action="store_true",
        help="Write com.aitherium.awconnect.json into Chromium/Chrome NativeMessagingHosts",
    )
    nh.add_argument(
        "--dir",
        dest="manifest_dir",
        default="",
        help="Target NativeMessagingHosts directory (defaults to Chromium/Chrome user dirs)",
    )
    nh.add_argument(
        "--host-path",
        default="",
        help="Executable path for the native host (defaults to resolved adk-awconnect-host)",
    )
    nh.add_argument("--json", action="store_true")
    hu = asub.add_parser(
        "handoff-url",
        help="Upgrade an aitherium.com URL via local daemon SSO handoff (fail-soft)",
    )
    hu.add_argument("--url", required=True, help="Target URL to open")
    hu.add_argument(
        "--timeout",
        type=float,
        default=1.5,
        help="Local daemon timeout in seconds (default 1.5)",
    )
    from adk.lan_discovery import register_awconnect_actions

    register_awconnect_actions(asub)


def _pair_daemon_request(
    path: str,
    method: str = "GET",
    body: Optional[Dict[str, Any]] = None,
    timeout: float = 30.0,
) -> Tuple[int, Any]:
    """Call the local daemon's extension-pair door AS THE OWNER.

    The owner credential is ``~/.aither/daemon-token`` (adk.local_auth) -- mode
    0600, readable only by the user the daemon runs as, which is exactly why the
    browser cannot approve its own pairing and this CLI can. Prefers the
    validated per-UID ``aitherd user`` Unix socket (``user.sock``, mode ``0600``)
    when ``ADK_DAEMON_URL`` is not explicitly overridden, falling back cleanly
    to loopback HTTP. Returns ``(status, payload)``; status 0 means unreachable."""
    import urllib.error
    import urllib.request

    from adk import local_auth
    from adk.aitherd.client import (
        UserDaemonClient,
        default_user_sock_path,
        is_unsafe_sock_reason,
        validate_user_sock,
    )
    from adk.daemon_endpoint import resolve_daemon_url

    token = local_auth.read_token()
    uds_not_found_result: Optional[Tuple[int, Any]] = None
    if not (os.environ.get("ADK_DAEMON_URL") or "").strip():
        sock_path = default_user_sock_path()
        valid, reason = validate_user_sock(sock_path)
        if is_unsafe_sock_reason(reason):
            return 0, f"refusing unsafe user.sock {sock_path}: {reason}"
        if valid:
            hdrs: Dict[str, str] = {}
            if token:
                hdrs[local_auth.HEADER] = token
            try:
                resp = UserDaemonClient(
                    socket_path=sock_path,
                    allow_tcp_fallback=False,
                    timeout=timeout,
                ).request(method, path, json_body=body, headers=hdrs, timeout=timeout)
                if 200 <= resp.status < 300:
                    return resp.status, resp.json()
                detail = resp.text
                try:
                    parsed = json.loads(detail)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict) and parsed.get("detail"):
                    detail = str(parsed["detail"])
                if (
                    resp.status == 404
                    and isinstance(parsed, dict)
                    and parsed.get("error") == "not_found"
                ):
                    # Route not mounted on aitherd-user (e.g. legacy /local/extension-pair/*);
                    # try the loopback agent daemon fallback cleanly before returning 404.
                    uds_not_found_result = (resp.status, detail)
                else:
                    return resp.status, detail
            except (ConnectionError, OSError) as _uds_exc:
                # Stale socket; fall back cleanly to loopback HTTP.
                _ = _uds_exc

    url = resolve_daemon_url() + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, method=method, data=data)
    if token:
        req.add_header(local_auth.HEADER, token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        # A FastAPI refusal is {"detail": "..."}; anything else is shown as it came.
        try:
            parsed = json.loads(detail)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and parsed.get("detail"):
            detail = str(parsed["detail"])
        return exc.code, detail
    except urllib.error.URLError as exc:
        if uds_not_found_result is not None:
            return uds_not_found_result
        return 0, f"cannot reach the local daemon at {url}: {exc.reason}"


def cmd_awconnect_pair(args: Any) -> int:
    """`adk awconnect pair [pending|approve <code>|revoke]`."""
    from adk.extension_pair import PAIR_TTL_S

    action = getattr(args, "pair_action", "") or "pending"
    if action == "approve":
        code = (getattr(args, "code", "") or "").strip()
        if not code:
            print("usage: adk awconnect pair approve <code>", file=sys.stderr)
            return 2
        status, payload = _pair_daemon_request(
            "/local/extension-pair/approve", "POST", {"code": code})
        if status == 0:
            print(payload, file=sys.stderr)
            print("Start the daemon with:  adk serve", file=sys.stderr)
            return 2
        if status == 404:
            print(f"{payload} (codes expire after {int(PAIR_TTL_S)} s)", file=sys.stderr)
            return 1
        if status != 200:
            print(f"HTTP {status}: {payload}", file=sys.stderr)
            return 1
        print(f"approved the pairing requested by {payload.get('origin', '?')}")
        print("the extension picks up its token on its next poll")
        return 0
    if action == "revoke":
        status, payload = _pair_daemon_request("/local/extension-pair/revoke", "POST", {})
        if status == 0:
            print(payload, file=sys.stderr)
            print("Start the daemon with:  adk serve", file=sys.stderr)
            return 2
        if status != 200:
            print(f"HTTP {status}: {payload}", file=sys.stderr)
            return 1
        print(f"revoked {payload.get('revoked', 0)} paired extension token(s)")
        return 0
    status, payload = _pair_daemon_request("/local/extension-pair/pending")
    if status == 0:
        print(payload, file=sys.stderr)
        print("Start the daemon with:  adk serve", file=sys.stderr)
        return 2
    if status != 200:
        print(f"HTTP {status}: {payload}", file=sys.stderr)
        return 1
    pending = (payload or {}).get("pending") or []
    if not pending:
        print("no pending pairings")
        return 0
    for row in pending:
        origin = str(row.get("origin") or "?")
        if row.get("status") == "pending":
            print(f"  {row.get('code', '?')}  {origin}  ({row.get('expires_in', 0)}s left)"
                  "   approve: adk awconnect pair approve " + str(row.get("code", "")))
        else:
            print(f"  {row.get('code', '?')}  {origin}  ({row.get('status')})")
    print("Approve a code ONLY if you started that pairing in your own browser. An "
          "unexpected request may be another local user asking for your daemon.")
    return 0


NATIVE_HOST_NAME = "com.aitherium.awconnect"
_MAX_NATIVE_MSG_BYTES = 1024 * 1024
_NATIVE_HANDOFF_ORIGIN_RE = re.compile(r"^https://([a-z0-9][a-z0-9-]*\.)?aitherium\.com$")
_NATIVE_LOCAL_DEV_ORIGINS = frozenset({
    "https://www.openaw.org",
    "https://openaw.org",
    "https://opencopilot.dev",
    "https://www.opencopilot.dev",
    "https://aionyn.com",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
})


def _valid_native_target_origin(origin: str) -> bool:
    return bool(
        origin and (origin in _NATIVE_LOCAL_DEV_ORIGINS or _NATIVE_HANDOFF_ORIGIN_RE.match(origin))
    )


def _resolve_native_host_executable(explicit: str = "") -> str:
    if explicit:
        return explicit
    found = shutil.which("adk-awconnect-host")
    if found:
        return found
    sibling = Path(sys.executable).resolve().parent / "adk-awconnect-host"
    if sibling.exists():
        return str(sibling)
    return "adk-awconnect-host"


def build_native_host_manifest(host_path: str = "") -> Dict[str, Any]:
    from adk.extension_id import FIRST_PARTY_EXTENSION_IDS

    return {
        "name": NATIVE_HOST_NAME,
        "description": "Awconnect local daemon pairing and SSO handoff bridge",
        "path": _resolve_native_host_executable(host_path),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{eid}/" for eid in FIRST_PARTY_EXTENSION_IDS],
    }


def _default_native_host_dirs(
    platform: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    home: Optional[Path] = None,
) -> List[Path]:
    plat = platform or sys.platform
    e = os.environ if env is None else env
    h = home or Path.home()
    if plat == "darwin":
        sup = h / "Library" / "Application Support"
        return [
            sup / "Google" / "Chrome" / "NativeMessagingHosts",
            sup / "Chromium" / "NativeMessagingHosts",
            sup / "BraveSoftware" / "Brave-Browser" / "NativeMessagingHosts",
            sup / "Microsoft Edge" / "NativeMessagingHosts",
        ]
    if plat == "win32":
        raw_local = (e.get("LOCALAPPDATA") or "").strip()
        if raw_local:
            if os.name != "nt":
                raw_local = raw_local.replace("\\", "/")
            local_app = Path(raw_local)
        else:
            local_app = h / "AppData" / "Local"
        return [
            local_app / "Aitherium" / "NativeMessagingHosts",
        ]
    return [
        h / ".config" / "chromium" / "NativeMessagingHosts",
        h / ".config" / "google-chrome" / "NativeMessagingHosts",
        h / ".config" / "BraveSoftware" / "Brave-Browser" / "NativeMessagingHosts",
        h / ".config" / "microsoft-edge" / "NativeMessagingHosts",
    ]


def install_native_host_manifest(
    target_dir: str = "", host_path: str = ""
) -> List[Path]:
    manifest = build_native_host_manifest(host_path=host_path)
    dirs = [Path(target_dir)] if target_dir else _default_native_host_dirs()
    written: List[Path] = []
    payload = json.dumps(manifest, indent=2) + "\n"
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
        out = d / f"{NATIVE_HOST_NAME}.json"
        out.write_text(payload, encoding="utf-8", newline="\n")
        written.append(out)
    if not target_dir and sys.platform == "win32" and written:
        try:
            import winreg  # type: ignore[import-not-found]

            reg_paths = (
                rf"Software\Google\Chrome\NativeMessagingHosts\{NATIVE_HOST_NAME}",
                rf"Software\Microsoft\Edge\NativeMessagingHosts\{NATIVE_HOST_NAME}",
                rf"Software\BraveSoftware\Brave-Browser\NativeMessagingHosts\{NATIVE_HOST_NAME}",
                rf"Software\Chromium\NativeMessagingHosts\{NATIVE_HOST_NAME}",
            )
            for reg_path in reg_paths:
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
                    winreg.SetValueEx(key, "", 0, winreg.REG_SZ, str(written[0]))
        except (ImportError, OSError):
            pass
    return written


def handle_native_host_message(msg: Any) -> Dict[str, Any]:
    """Process one Chrome Native Messaging JSON request dict."""
    if not isinstance(msg, dict):
        return {"ok": False, "error": "invalid request payload"}
    op = str(msg.get("op") or "").strip().lower()
    if op == "ping":
        from adk.daemon_endpoint import resolve_daemon_url, resolve_user_socket

        sock = resolve_user_socket(strict=False)
        return {
            "ok": True,
            "daemon_url": resolve_daemon_url(),
            "host": NATIVE_HOST_NAME,
            "user_sock": str(sock) if sock is not None else "",
            "transport": "uds" if sock is not None else "tcp",
        }
    if op == "pair":
        from adk import extension_pair
        from adk.extension_id import allowed_extension_origins

        origin = str(msg.get("origin") or "").strip().rstrip("/")
        if origin not in allowed_extension_origins():
            return {"ok": False, "error": "untrusted extension origin"}
        token, ttl_s = extension_pair.issue(origin)
        return {"ok": True, "token": token, "expires_in": ttl_s, "origin": origin}
    if op == "whoami":
        status, payload = _pair_daemon_request("/identity/whoami", "GET")
        if status == 200 and isinstance(payload, dict):
            return {"ok": True, **payload}
        return {"ok": False, "status": status, "error": str(payload)}
    if op == "handoff":
        target_origin = str(msg.get("target_origin") or "https://aitherium.com").strip()
        if not _valid_native_target_origin(target_origin):
            return {"ok": False, "error": "target_origin not allowed"}
        status, payload = _pair_daemon_request(
            "/identity/handoff", "POST", {"target_origin": target_origin}
        )
        if status == 200 and isinstance(payload, dict):
            return {"ok": True, **payload}
        return {"ok": False, "status": status, "error": str(payload)}
    return {"ok": False, "error": f"unsupported op: {op or 'missing'}"}


def native_host_main(stdin: Any = None, stdout: Any = None) -> int:
    """Chrome Native Messaging stdio loop (4-byte LE uint32 length prefix + JSON)."""
    inp = stdin if stdin is not None else sys.stdin.buffer
    out = stdout if stdout is not None else sys.stdout.buffer
    while True:
        raw_len = inp.read(4)
        if not raw_len or len(raw_len) < 4:
            return 0
        (msg_len,) = struct.unpack("<I", raw_len)
        if msg_len == 0 or msg_len > _MAX_NATIVE_MSG_BYTES:
            return 1
        raw_body = inp.read(msg_len)
        if len(raw_body) < msg_len:
            return 1
        try:
            req = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            resp = {"ok": False, "error": "invalid JSON"}
        else:
            resp = handle_native_host_message(req)
        encoded = json.dumps(resp).encode("utf-8")
        out.write(struct.pack("<I", len(encoded)))
        out.write(encoded)
        out.flush()


def build_handoff_url(target_url: str, *, timeout: float = 1.5) -> str:
    """Upgrade a first-party aitherium.com URL via local daemon SSO handoff (fail-soft)."""
    import urllib.parse

    raw = (target_url or "").strip()
    if not raw:
        return target_url
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return target_url
    if parsed.scheme != "https" or not parsed.netloc:
        return target_url
    origin = f"https://{parsed.netloc.lower()}"
    if not _NATIVE_HANDOFF_ORIGIN_RE.match(origin):
        return target_url
    try:
        status_code, payload = _pair_daemon_request(
            "/identity/handoff",
            "POST",
            {"target_origin": origin},
            timeout=timeout,
        )
    except Exception:  # noqa: BLE001 -- fail-soft launcher helper
        return target_url
    if status_code != 200 or not isinstance(payload, dict):
        return target_url
    ticket = payload.get("ticket")
    if not isinstance(ticket, str) or not ticket.strip():
        return target_url
    q_ticket = urllib.parse.quote(ticket.strip(), safe="")
    q_ret = urllib.parse.quote(raw, safe="")
    return f"https://api.aitherium.com/api/auth/local-handoff?ticket={q_ticket}&return={q_ret}"


def cmd_awconnect_handoff_url(args: Any) -> int:
    target = getattr(args, "url", "") or ""
    timeout = float(getattr(args, "timeout", 1.5) or 1.5)
    print(build_handoff_url(target, timeout=timeout))
    return 0


def cmd_awconnect_native_host(args: Any) -> int:
    if bool(getattr(args, "install_manifest", False)):
        target_dir = getattr(args, "manifest_dir", "") or ""
        host_path = getattr(args, "host_path", "") or ""
        written = install_native_host_manifest(target_dir=target_dir, host_path=host_path)
        if bool(getattr(args, "json", False)):
            print(json.dumps({"ok": True, "files": [str(p) for p in written]}, indent=2))
        else:
            for p in written:
                print(f"wrote {p}")
        return 0
    return native_host_main()


def cmd_awconnect(args: Any) -> int:
    action = getattr(args, "awconnect_action", None) or "status"
    as_json = bool(getattr(args, "json", False))
    if action == "scan":
        from adk.lan_discovery import cmd_scan

        return cmd_scan(args)
    if action == "beacon":
        from adk.lan_discovery import cmd_beacon

        return cmd_beacon(args)
    if action == "handoff-url":
        return cmd_awconnect_handoff_url(args)
    if action == "native-host":
        return cmd_awconnect_native_host(args)
    if action == "pair":
        return cmd_awconnect_pair(args)
    if action == "path":
        print(current_dir())
        return 0
    if action == "status":
        st = status()
        if as_json:
            print(json.dumps(st, indent=2))
        else:
            print(status_line(st))
            for h in st["hits"]:
                flag = "enabled" if h["enabled"] else "DISABLED"
                print(
                    f"  {h['browser_name']} / {h['profile']}: {h['version'] or '?'} {flag}"
                    f"{' (stale)' if h['stale'] else ''} -- {h['path'] or h['extension_id']}"
                )
            if not st["latest"]["present"]:
                print("  no staged copy yet -- run `adk awconnect install`")
        return 0 if st["installed"] else 1
    if action == "install":
        logs: List[str] = []
        log: Callable[[str], None] = logs.append if as_json else print
        try:
            res = install(
                prefer=args.source,
                from_dir=args.from_dir,
                ref=args.ref,
                variant=args.variant,
                browser=args.browser,
                wait=0 if args.update else args.wait,
                open_browser=not args.no_open,
                update_only=args.update,
                log=log,
            )
        except AwconnectError as exc:
            if as_json:
                print(json.dumps({"ok": False, "error": str(exc), "log": logs}))
            else:
                print(f"  [x] {exc}")
            return 1
        if as_json:
            print(json.dumps({"ok": True, **res, "log": logs}, indent=2, default=str))
        return 0
    print("Usage: adk awconnect [install|status|path|pair]")
    return 2
