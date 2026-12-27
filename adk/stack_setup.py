"""Unified cross-platform AitherOS local stack setup, sync, and status engine.

Backs ``adk stack up|sync|status`` so keeping ``awdk + awsh + awdesk + awnode +
awconnect + awvoice + antigravity`` aligned takes one native, idempotent command
on both Windows and Linux/WSL2 — with zero standalone wrapper scripts.

Stdlib-only at top level and Python 3.10+ compatible. Every filesystem,
subprocess, HTTP, module, and platform probe is injectable via
:class:`StackRuntime` for deterministic unit testing.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import os
import platform
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

STATUS_OK = "OK"
STATUS_FIXED = "FIXED"
STATUS_WARN = "WARN"
STATUS_FAIL = "FAIL"

VALID_MODES = ("up", "sync", "status")

DEFAULT_WINDOWS_REPO = os.environ.get("AITHER_WINDOWS_REPO") or str(Path.home() / "AitherOS")
DEFAULT_WSL_REPOS: tuple[str, ...] = tuple(
    p
    for p in (
        os.environ.get("AITHER_WSL_REPO", "").strip(),
        os.environ.get("AITHEROS_ROOT", "").strip(),
        os.environ.get("AITHEROS_REPO", "").strip(),
        str(Path.home() / "AitherOS"),
    )
    if p
)

# Service probe registry: (name, url, uses_internal_ca, auto_start_key)
SERVICE_SPECS: tuple[tuple[str, str, bool, Optional[str]], ...] = (
    ("awsh-daemon", "http://127.0.0.1:8362/health", False, "awsh-daemon"),
    ("awnode", "http://127.0.0.1:8090/health", False, "awnode"),
    ("hookd", "http://127.0.0.1:8369/health", False, None),
    ("awdesk", "http://127.0.0.1:47931/health", False, None),
    ("awdesk-brain", "http://127.0.0.1:48931/health", False, None),
    ("aithervoice", "https://127.0.0.1:8084/health", True, None),
    ("microscheduler", "https://127.0.0.1:8150/health", True, None),
    ("mcp-gateway", "http://127.0.0.1:8182/health", False, None),
)


@dataclass
class StepResult:
    """Outcome of a single stack setup/sync/status check."""

    name: str
    status: str  # OK | FIXED | WARN | FAIL
    detail: str
    action: Optional[str] = None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
        }
        if self.action:
            out["action"] = self.action
        if self.meta:
            out["meta"] = self.meta
        return out


@dataclass
class PlatformInfo:
    """Normalized host platform details used for cross-OS safety guards."""

    os_name: str  # "win32" | "linux" | "darwin" | ...
    arch: str  # "x64" | "arm64" | ...
    is_windows: bool
    is_wsl: bool
    esbuild_platform: str
    python: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "os": self.os_name,
            "arch": self.arch,
            "is_windows": self.is_windows,
            "is_wsl": self.is_wsl,
            "esbuild_platform": self.esbuild_platform,
            "python": self.python,
        }

    def label(self) -> str:
        tag = self.esbuild_platform
        if self.is_wsl:
            return f"{tag} / WSL2"
        return tag


def _default_is_wsl(sys_platform: str, env: Mapping[str, str]) -> bool:
    if not sys_platform.startswith("linux"):
        return False
    if env.get("WSL_DISTRO_NAME") or env.get("WSL_INTEROP"):
        return True
    try:
        ver = Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
        return "microsoft" in ver or "wsl" in ver
    except OSError:
        return False


def _normalize_arch(machine: str) -> str:
    m = (machine or "").strip().lower()
    if m in ("x86_64", "amd64", "x64"):
        return "x64"
    if m in ("aarch64", "arm64"):
        return "arm64"
    if m in ("i386", "i686", "x86"):
        return "ia32"
    return m or "unknown"


def _normalize_os(sys_platform: str, is_windows: bool) -> str:
    if is_windows or sys_platform.startswith("win"):
        return "win32"
    if sys_platform == "darwin":
        return "darwin"
    if sys_platform.startswith("linux"):
        return "linux"
    return sys_platform or "unknown"


def _default_locate_module(module_name: str) -> Optional[Path]:
    try:
        spec = importlib.util.find_spec(module_name)
    except (ImportError, ValueError, ModuleNotFoundError):
        return None
    if spec is None:
        return None
    if spec.origin and spec.origin not in ("built-in", "frozen"):
        return Path(spec.origin)
    locs = getattr(spec, "submodule_search_locations", None)
    if locs:
        for loc in locs:
            if loc:
                return Path(loc)
    return None


def _default_http_request(
    method: str,
    url: str,
    headers: Optional[dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = 2.5,
    ssl_context: Optional[ssl.SSLContext] = None,
) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        data=body,
        method=method.upper(),
        headers=headers or {},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context) as resp:
            raw = resp.read(65536)
            return int(resp.status), raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            err_text = exc.read(4096).decode("utf-8", errors="replace")
        except Exception:
            err_text = str(exc)
        return int(exc.code), err_text


def _default_spawn_detached(argv: Sequence[str], log_path: Path, is_windows: bool) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if is_windows:
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        kwargs["creationflags"] = detached | new_group | no_win
    else:
        kwargs["start_new_session"] = True

    with open(log_path, "ab") as log_fh:
        proc = subprocess.Popen(
            list(argv),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            **kwargs,
        )
    return int(proc.pid)


def _default_is_cross_os_ntfs(path: Path, is_wsl: bool, is_windows: bool) -> bool:
    """Return True when a Linux/WSL process targets a Windows NTFS/9p mount."""
    if is_windows:
        return False
    norm = str(path).replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    # Standard WSL / Fedora-WSL mounts: /mnt/<drive>/... or /var/mnt/<drive>/...
    if len(parts) >= 2 and parts[0] == "mnt" and len(parts[1]) == 1 and parts[1].isalpha():
        return True
    if (
        len(parts) >= 3
        and parts[0] == "var"
        and parts[1] == "mnt"
        and len(parts[2]) == 1
        and parts[2].isalpha()
    ):
        return True
    if not is_wsl:
        return False
    # Check /proc/mounts for 9p / drvfs / ntfs / fuseblk on the longest matching mount point.
    try:
        mounts_raw = Path("/proc/mounts").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = norm
    best_len = -1
    best_fs = ""
    for line in mounts_raw.splitlines():
        cols = line.split()
        if len(cols) < 3:
            continue
        mnt_point, fs_type = cols[1], cols[2].lower()
        if resolved == mnt_point or resolved.startswith(mnt_point.rstrip("/") + "/"):
            if len(mnt_point) > best_len:
                best_len = len(mnt_point)
                best_fs = fs_type
    return best_fs in ("9p", "drvfs", "ntfs", "ntfs3", "fuseblk")


def _to_windows_display_path(path: Path) -> str:
    """Convert ``/var/mnt/c/Foo`` or ``/mnt/c/Foo`` into ``C:\\Foo`` for hints."""
    norm = str(path).replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if len(parts) >= 3 and parts[0] == "var" and parts[1] == "mnt" and len(parts[2]) == 1:
        drive = parts[2].upper()
        tail = "\\".join(parts[3:])
        return f"{drive}:\\{tail}" if tail else f"{drive}:\\"
    if len(parts) >= 2 and parts[0] == "mnt" and len(parts[1]) == 1:
        drive = parts[1].upper()
        tail = "\\".join(parts[2:])
        return f"{drive}:\\{tail}" if tail else f"{drive}:\\"
    return str(path)


@dataclass
class StackRuntime:
    """Injectable environment & side-effect hooks for :func:`run_stack`."""

    cwd: Callable[[], Path] = Path.cwd
    home: Callable[[], Path] = Path.home
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)
    python_exe: str = sys.executable
    is_windows: bool = field(default_factory=lambda: os.name == "nt" or sys.platform == "win32")
    sys_platform: str = sys.platform
    machine: str = field(default_factory=platform.machine)
    is_wsl: Optional[bool] = None
    locate_module: Callable[[str], Optional[Path]] = _default_locate_module
    run_cmd: Callable[..., Any] = subprocess.run
    spawn_detached: Optional[Callable[[Sequence[str], Path], int]] = None
    http_request: Callable[..., tuple[int, str]] = _default_http_request
    which: Callable[[str], Optional[str]] = shutil.which
    setup_antigravity_fn: Optional[Callable[[Path, Path], dict[str, Any]]] = None
    is_cross_os_ntfs_fn: Optional[Callable[[Path], bool]] = None
    sleep_fn: Callable[[float], None] = time.sleep
    reprobe_attempts: int = 8
    reprobe_interval: float = 0.5
    git_midx_timeout: float = 8.0

    def platform_info(self) -> PlatformInfo:
        wsl = (
            self.is_wsl if self.is_wsl is not None else _default_is_wsl(self.sys_platform, self.env)
        )
        os_name = _normalize_os(self.sys_platform, self.is_windows)
        arch = _normalize_arch(self.machine)
        return PlatformInfo(
            os_name=os_name,
            arch=arch,
            is_windows=self.is_windows,
            is_wsl=wsl,
            esbuild_platform=f"{os_name}-{arch}",
            python=self.python_exe,
        )

    def aither_home(self) -> Path:
        override = (self.env.get("AITHER_HOME") or "").strip()
        if override:
            return Path(override).expanduser()
        return self.home() / ".aither"

    def antigravity_config_dir(self) -> Path:
        override = (self.env.get("ANTIGRAVITY_CONFIG_DIR") or "").strip()
        if override:
            return Path(override).expanduser()
        return self.home() / ".gemini" / "config"

    def is_cross_os_ntfs(self, path: Path) -> bool:
        if self.is_cross_os_ntfs_fn is not None:
            return bool(self.is_cross_os_ntfs_fn(path))
        pinfo = self.platform_info()
        return _default_is_cross_os_ntfs(path, pinfo.is_wsl, pinfo.is_windows)

    def spawn_service(self, argv: Sequence[str], log_path: Path) -> int:
        if self.spawn_detached is not None:
            return int(self.spawn_detached(argv, log_path))
        return _default_spawn_detached(argv, log_path, self.is_windows)


# ------------------------------------------------------------------ Discovery


def _looks_like_aitheros_repo(candidate: Path) -> bool:
    if not candidate.is_dir():
        return False
    has_awdk = (candidate / "awdk" / "adk").is_dir()
    has_sibling = (
        (candidate / "awnode").is_dir()
        or (candidate / ".PRODUCTS" / ".AITHERSHELL").is_dir()
        or (candidate / "AitherOS").is_dir()
    )
    return has_awdk and has_sibling


def discover_repo_root(
    explicit_repo: Optional[str] = None,
    rt: Optional[StackRuntime] = None,
) -> Path:
    """Resolve the AitherOS monorepo root.

    Precedence:
      1. ``--repo PATH``
      2. ``$AITHEROS_REPO`` / ``$AITHEROS_ROOT``
      3. Walk upward from ``cwd`` looking for AitherOS / AitherZero markers
      4. Platform default: ``$AITHER_WINDOWS_REPO`` / ``~/AitherOS`` (Windows) or
         ``$AITHER_WSL_REPO`` / ``~/AitherOS`` / ``~/AitherZero`` (WSL/Linux)
      5. Package-relative parent (if running from an editable checkout)
      6. Discovered candidate roots (``adk.shell._repo_roots``) / ``~/AitherOS``
    """
    runtime = rt or StackRuntime()
    if explicit_repo and str(explicit_repo).strip():
        return Path(str(explicit_repo).strip()).expanduser()

    for env_key in ("AITHEROS_REPO", "AITHEROS_ROOT"):
        env_repo = (runtime.env.get(env_key) or "").strip()
        if env_repo:
            return Path(env_repo).expanduser()

    # Walk upward from cwd
    try:
        cur = runtime.cwd().resolve()
    except OSError:
        cur = runtime.cwd()
    for candidate in (cur, *cur.parents):
        if _looks_like_aitheros_repo(candidate):
            return candidate

    # Platform defaults
    if runtime.is_windows:
        win_default = Path(DEFAULT_WINDOWS_REPO)
        if win_default.is_dir():
            return win_default
    else:
        for wsl_path in (*DEFAULT_WSL_REPOS, str(Path.home() / "AitherOS"), str(Path.home() / "AitherZero")):
            p = Path(wsl_path)
            if p.is_dir():
                return p

    # Package-relative checkout fallback
    pkg_parent = Path(__file__).resolve().parents[2]
    if _looks_like_aitheros_repo(pkg_parent):
        return pkg_parent

    # Generic candidate roots (never hardcoded author drive paths)
    try:
        from adk.shell._repo_roots import candidate_repo_roots

        for cand in candidate_repo_roots():
            if _looks_like_aitheros_repo(cand):
                return cand
    except Exception as exc:
        logger.debug("candidate_repo_roots lookup failed: %s", exc)

    if runtime.is_windows:
        return Path(DEFAULT_WINDOWS_REPO)
    return Path(DEFAULT_WSL_REPOS[0]) if DEFAULT_WSL_REPOS else (Path.home() / "AitherOS")


# ------------------------------------------------------------------ Helpers


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child_r = child.resolve()
        parent_r = parent.resolve()
    except OSError:
        child_r = child
        parent_r = parent
    try:
        child_r.relative_to(parent_r)
        return True
    except ValueError:
        return False


def _newest_mtime(
    root: Path,
    *,
    extensions: Optional[tuple[str, ...]] = None,
    skip_dirs: frozenset[str] = frozenset({"node_modules", ".git", "__pycache__", ".vite"}),
) -> tuple[float, int]:
    """Return ``(max_mtime, file_count)`` for files under ``root``."""
    if not root.is_dir():
        return 0.0, 0
    max_m = 0.0
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fname in filenames:
            if extensions and not fname.endswith(extensions):
                continue
            fpath = Path(dirpath) / fname
            try:
                st = fpath.stat()
            except OSError:
                continue
            count += 1
            if st.st_mtime > max_m:
                max_m = st.st_mtime
    return max_m, count


def _find_ca_bundle(rt: StackRuntime) -> Optional[Path]:
    explicit = (rt.env.get("AITHER_CA_BUNDLE") or "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return p
    aither_home = rt.aither_home()
    candidates = [
        aither_home / "aithernet-ca-bundle.pem",
        rt.home() / ".aither" / "aithernet-ca-bundle.pem",
        Path("/app/AitherOS/Library/Data/tls/combined-ca-bundle.pem"),
        Path("/certs/ca-chain.pem"),
    ]
    for c in candidates:
        if c.is_file():
            return c
    return None


def _build_internal_ssl_context(rt: StackRuntime) -> ssl.SSLContext:
    flag = (rt.env.get("AITHER_TLS_VERIFY") or "true").strip().lower()
    if flag in ("false", "0", "no", "off"):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    ca = _find_ca_bundle(rt)
    if ca is not None:
        return ssl.create_default_context(cafile=str(ca))
    return ssl.create_default_context()


def _resolve_awvoice_dir(repo: Path) -> Path:
    nested = repo / "AitherOS" / "packages" / "awvoice"
    if nested.is_dir():
        return nested
    top = repo / "awvoice"
    if top.is_dir():
        return top
    return nested


def _find_global_awsh_dir(rt: StackRuntime) -> Optional[Path]:
    # 1. `npm root -g`
    npm_bin = rt.which("npm")
    if npm_bin:
        try:
            proc = rt.run_cmd(
                [npm_bin, "root", "-g"],
                capture_output=True,
                text=True,
                timeout=6,
                check=False,
            )
            if getattr(proc, "returncode", 1) == 0:
                root_str = (getattr(proc, "stdout", "") or "").strip().splitlines()
                if root_str:
                    cand = Path(root_str[-1].strip()) / "@aitherium" / "awsh"
                    if cand.is_dir():
                        return cand
        except Exception as exc:
            logger.debug("npm root -g lookup for awsh failed: %s", exc)

    # 2. Resolve `awsh` shim symlink on PATH
    awsh_bin = rt.which("awsh")
    if awsh_bin:
        try:
            resolved = Path(awsh_bin).resolve()
            # Typically .../node_modules/@aitherium/awsh/dist/main.js
            for parent in resolved.parents:
                if (parent / "package.json").is_file() and parent.name == "awsh":
                    return parent
        except OSError as exc:
            logger.debug("could not resolve the awsh shim %s: %s", awsh_bin, exc)

    # 3. Standard platform locations
    candidates: list[Path] = []
    if rt.is_windows:
        appdata = (rt.env.get("APPDATA") or "").strip()
        if appdata:
            candidates.append(Path(appdata) / "npm" / "node_modules" / "@aitherium" / "awsh")
    else:
        candidates.extend(
            [
                Path("/usr/local/lib/node_modules/@aitherium/awsh"),
                Path("/usr/lib/node_modules/@aitherium/awsh"),
            ]
        )
    for cand in candidates:
        if cand.is_dir():
            return cand
    return None


def _dir_needs_sync(src_dist: Path, dst_dist: Path) -> tuple[bool, list[str]]:
    """Compare ``src_dist`` vs ``dst_dist`` without ever touching node_modules."""
    if not src_dist.is_dir():
        return False, []
    if not dst_dist.is_dir():
        return True, ["dist/"]
    changed: list[str] = []
    for dirpath, _, filenames in os.walk(src_dist):
        rel_dir = Path(dirpath).relative_to(src_dist)
        for fname in filenames:
            src_f = Path(dirpath) / fname
            rel_f = rel_dir / fname
            dst_f = dst_dist / rel_f
            if not dst_f.is_file():
                changed.append(str(rel_f))
                continue
            try:
                s_stat = src_f.stat()
                d_stat = dst_f.stat()
            except OSError:
                changed.append(str(rel_f))
                continue
            if s_stat.st_size != d_stat.st_size:
                changed.append(str(rel_f))
                continue
            if s_stat.st_mtime > d_stat.st_mtime + 1.0:
                try:
                    if src_f.read_bytes() != dst_f.read_bytes():
                        changed.append(str(rel_f))
                except OSError:
                    changed.append(str(rel_f))
    return bool(changed), changed


def _file_differs(src: Path, dst: Path) -> bool:
    if not src.is_file():
        return False
    if not dst.is_file():
        return True
    try:
        return src.read_bytes() != dst.read_bytes()
    except OSError:
        return True


def _sync_awsh_dist_only(repo_cli: Path, global_awsh: Path) -> list[str]:
    """Copy ONLY ``dist/`` plus ``package.json`` / ``commands.json`` (never node_modules!)."""
    synced: list[str] = []
    src_dist = repo_cli / "dist"
    dst_dist = global_awsh / "dist"
    if src_dist.is_dir():
        dst_dist.mkdir(parents=True, exist_ok=True)
        for dirpath, dirnames, filenames in os.walk(src_dist):
            # Defensive: never copy anything named node_modules even if somehow nested
            dirnames[:] = [d for d in dirnames if d != "node_modules"]
            rel_dir = Path(dirpath).relative_to(src_dist)
            target_dir = dst_dist / rel_dir
            target_dir.mkdir(parents=True, exist_ok=True)
            for fname in filenames:
                src_f = Path(dirpath) / fname
                dst_f = target_dir / fname
                shutil.copy2(src_f, dst_f)
                synced.append(str(Path("dist") / rel_dir / fname))
    for meta_name in ("package.json", "commands.json"):
        src_meta = repo_cli / meta_name
        if src_meta.is_file():
            shutil.copy2(src_meta, global_awsh / meta_name)
            synced.append(meta_name)
    return synced


def _installed_esbuild_platforms(app_dir: Path, repo: Path) -> list[str]:
    found: list[str] = []
    search_dirs = [
        app_dir / "node_modules" / "@esbuild",
        repo / "AitherOS" / "apps" / "node_modules" / "@esbuild",
    ]
    for es_dir in search_dirs:
        if not es_dir.is_dir():
            continue
        try:
            for child in sorted(es_dir.iterdir()):
                if child.is_dir() and child.name not in found:
                    found.append(child.name)
        except OSError:
            continue
    return found


def _npm_command(rt: StackRuntime) -> Optional[str]:
    if rt.is_windows:
        return rt.which("npm.cmd") or rt.which("npm")
    return rt.which("npm")


# ------------------------------------------------------------------ 7 Steps


def step_python_editable(
    repo: Path,
    *,
    mutate: bool,
    rt: StackRuntime,
) -> StepResult:
    """Step 1: Verify (and optionally repair) editable installs for awdk, awnode, awvoice."""
    targets = [
        ("awdk", "adk", repo / "awdk"),
        ("awnode", "awnode", repo / "awnode"),
        ("awvoice", "awvoice", _resolve_awvoice_dir(repo)),
    ]

    ok_pkgs: list[str] = []
    fixed_pkgs: list[str] = []
    stale_pkgs: list[str] = []
    missing_dirs: list[str] = []
    failed_pkgs: list[str] = []
    actions: list[str] = []

    for pkg_name, mod_name, pkg_dir in targets:
        if not pkg_dir.is_dir():
            missing_dirs.append(f"{pkg_name} ({pkg_dir})")
            continue
        origin = rt.locate_module(mod_name)
        if origin is not None and _is_within(origin, pkg_dir):
            ok_pkgs.append(pkg_name)
            continue

        where = str(origin) if origin is not None else "not installed"
        if not mutate:
            stale_pkgs.append(f"{pkg_name} ({where})")
            actions.append(f"{rt.python_exe} -m pip install --no-deps -e {pkg_dir}")
            continue

        cmd = [rt.python_exe, "-m", "pip", "install", "--no-deps", "-e", str(pkg_dir)]
        try:
            proc = rt.run_cmd(cmd, capture_output=True, text=True, timeout=120, check=False)
            rc = getattr(proc, "returncode", 1)
            err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
        except Exception as exc:
            rc = 1
            err = str(exc)

        if rc == 0:
            fixed_pkgs.append(pkg_name)
        else:
            failed_pkgs.append(f"{pkg_name} (rc={rc}: {err[:120]})")

    meta = {
        "ok": ok_pkgs,
        "fixed": fixed_pkgs,
        "stale": stale_pkgs,
        "missing_dirs": missing_dirs,
        "failed": failed_pkgs,
    }
    if failed_pkgs:
        return StepResult(
            name="python-editable",
            status=STATUS_FAIL,
            detail=f"pip editable install failed: {', '.join(failed_pkgs)}",
            action="Re-run with verbose pip output or check Python environment permissions",
            meta=meta,
        )
    if fixed_pkgs:
        parts = [f"installed editable: {', '.join(fixed_pkgs)}"]
        if ok_pkgs:
            parts.append(f"already editable: {', '.join(ok_pkgs)}")
        if missing_dirs:
            parts.append(f"missing in repo: {', '.join(missing_dirs)}")
        return StepResult(
            name="python-editable",
            status=STATUS_FIXED,
            detail="; ".join(parts),
            meta=meta,
        )
    if stale_pkgs or missing_dirs:
        parts = []
        if stale_pkgs:
            parts.append(f"not editable in repo: {', '.join(stale_pkgs)}")
        if missing_dirs:
            parts.append(f"missing in repo: {', '.join(missing_dirs)}")
        if ok_pkgs:
            parts.append(f"editable: {', '.join(ok_pkgs)}")
        return StepResult(
            name="python-editable",
            status=STATUS_WARN,
            detail="; ".join(parts),
            action="; ".join(actions) if actions else None,
            meta=meta,
        )
    return StepResult(
        name="python-editable",
        status=STATUS_OK,
        detail=f"all editable inside repo ({', '.join(ok_pkgs)})",
        meta=meta,
    )


def step_awsh_sync(
    repo: Path,
    *,
    mutate: bool,
    rt: StackRuntime,
) -> StepResult:
    """Step 2: Check/build repo awsh CLI and sync dist/ + metadata to global install."""
    repo_cli = repo / ".PRODUCTS" / ".AITHERSHELL" / "cli"
    if not repo_cli.is_dir():
        return StepResult(
            name="awsh-sync",
            status=STATUS_WARN,
            detail=f"awsh CLI source not found at {repo_cli}",
        )

    src_dir = repo_cli / "src"
    dist_dir = repo_cli / "dist"
    src_mtime, src_count = _newest_mtime(src_dir, extensions=(".ts", ".tsx", ".mts", ".json"))
    dist_mtime, dist_count = _newest_mtime(dist_dir, extensions=(".js", ".mjs", ".cjs"))
    src_stale = (dist_count == 0) or (src_count > 0 and src_mtime > dist_mtime + 1.0)

    global_awsh = _find_global_awsh_dir(rt)
    built = False
    synced_files: list[str] = []

    if src_stale and mutate:
        npm_bin = _npm_command(rt)
        if not npm_bin:
            return StepResult(
                name="awsh-sync",
                status=STATUS_WARN,
                detail="awsh src/ is newer than dist/, but npm is not on PATH",
                action=f"Install Node/npm and run 'npm run build' in {repo_cli}",
            )
        try:
            proc = rt.run_cmd(
                [npm_bin, "run", "build"],
                cwd=str(repo_cli),
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            rc = getattr(proc, "returncode", 1)
            err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
        except Exception as exc:
            rc = 1
            err = str(exc)
        if rc != 0:
            return StepResult(
                name="awsh-sync",
                status=STATUS_FAIL,
                detail=f"awsh build failed (rc={rc}): {err[:160]}",
                action=f"Inspect build error in {repo_cli}",
            )
        built = True
        src_stale = False

    if global_awsh is None:
        detail_parts = ["global @aitherium/awsh not found"]
        if built:
            detail_parts.insert(0, "rebuilt repo dist/")
        elif src_stale:
            detail_parts.append("repo src/ newer than dist/")
        return StepResult(
            name="awsh-sync",
            status=STATUS_FIXED if built else STATUS_WARN,
            detail="; ".join(detail_parts),
            action=(
                "Install @aitherium/awsh globally (npm install -g @aitherium/awsh)"
                " or run from repo"
            ),
        )

    dist_needs_sync, changed_dist = _dir_needs_sync(dist_dir, global_awsh / "dist")
    meta_needs_sync = any(
        _file_differs(repo_cli / m, global_awsh / m) for m in ("package.json", "commands.json")
    )
    needs_sync = dist_needs_sync or meta_needs_sync

    if not mutate:
        notes: list[str] = []
        if src_stale:
            notes.append("repo src/ newer than dist/")
        if needs_sync:
            notes.append(
                f"repo dist/metadata differs from {global_awsh} ({len(changed_dist)} dist file(s))"
            )
        if notes:
            return StepResult(
                name="awsh-sync",
                status=STATUS_WARN,
                detail="; ".join(notes),
                action="Run 'adk stack sync' to build/sync dist/ (preserving global node_modules)",
                meta={
                    "global_dir": str(global_awsh),
                    "src_stale": src_stale,
                    "needs_sync": needs_sync,
                },
            )
        return StepResult(
            name="awsh-sync",
            status=STATUS_OK,
            detail=f"dist/ in sync with {global_awsh} (node_modules untouched)",
            meta={"global_dir": str(global_awsh)},
        )

    if needs_sync:
        try:
            synced_files = _sync_awsh_dist_only(repo_cli, global_awsh)
        except OSError as exc:
            return StepResult(
                name="awsh-sync",
                status=STATUS_FAIL,
                detail=f"failed syncing dist/ to {global_awsh}: {exc}",
                action="Check write permissions on global node_modules/@aitherium/awsh",
            )

    if built or synced_files:
        parts = []
        if built:
            parts.append("rebuilt repo dist/")
        if synced_files:
            parts.append(
                f"synced {len(synced_files)} file(s) to {global_awsh} (node_modules preserved)"
            )
        return StepResult(
            name="awsh-sync",
            status=STATUS_FIXED,
            detail="; ".join(parts),
            meta={
                "global_dir": str(global_awsh),
                "built": built,
                "synced_count": len(synced_files),
            },
        )

    return StepResult(
        name="awsh-sync",
        status=STATUS_OK,
        detail=f"dist/ in sync with {global_awsh} (node_modules untouched)",
        meta={"global_dir": str(global_awsh)},
    )


def step_awconnect_build(
    repo: Path,
    *,
    mutate: bool,
    rt: StackRuntime,
) -> StepResult:
    """Step 3: Check awconnect-next build freshness with cross-OS esbuild safety."""
    app_dir = repo / "AitherOS" / "apps" / "awconnect-next"
    if not app_dir.is_dir():
        return StepResult(
            name="awconnect-build",
            status=STATUS_WARN,
            detail=f"awconnect-next not found at {app_dir}",
        )

    src_mtime, src_count = _newest_mtime(app_dir / "src")
    dist_mtime, dist_count = _newest_mtime(app_dir / "dist")
    stale = (dist_count == 0) or (src_count > 0 and src_mtime > dist_mtime + 1.0)

    pinfo = rt.platform_info()
    esbuild_plats = _installed_esbuild_platforms(app_dir, repo)
    native_esbuild_ok = pinfo.esbuild_platform in esbuild_plats

    meta = {
        "stale": stale,
        "installed_esbuild": esbuild_plats,
        "current_platform": pinfo.esbuild_platform,
        "native_esbuild_ok": native_esbuild_ok,
    }

    if not stale:
        extra = ""
        if esbuild_plats and not native_esbuild_ok:
            extra = f" (cross-OS node_modules: {', '.join(esbuild_plats)})"
        return StepResult(
            name="awconnect-build",
            status=STATUS_OK,
            detail=f"dist/ up to date ({dist_count} files){extra}",
            meta=meta,
        )

    # Stale — enforce cross-OS esbuild safety before ever attempting a build!
    if not native_esbuild_ok:
        found_str = ", ".join(esbuild_plats) if esbuild_plats else "none"
        return StepResult(
            name="awconnect-build",
            status=STATUS_WARN,
            detail=(
                f"skipped (cross-OS node_modules — run on host; "
                f"installed esbuild: [{found_str}], current: {pinfo.esbuild_platform})"
            ),
            action=f"Run 'npm run build' in {app_dir} on the native host OS",
            meta=meta,
        )

    if not mutate:
        return StepResult(
            name="awconnect-build",
            status=STATUS_WARN,
            detail=f"dist/ is stale relative to src/ (esbuild {pinfo.esbuild_platform} ready)",
            action="Run 'adk stack sync' to rebuild awconnect-next",
            meta=meta,
        )

    npm_bin = _npm_command(rt)
    if not npm_bin:
        return StepResult(
            name="awconnect-build",
            status=STATUS_WARN,
            detail="dist/ is stale, but npm is not on PATH",
            action=f"Run 'npm run build' in {app_dir}",
            meta=meta,
        )

    try:
        proc = rt.run_cmd(
            [npm_bin, "run", "build"],
            cwd=str(app_dir),
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        rc = getattr(proc, "returncode", 1)
        err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
    except Exception as exc:
        rc = 1
        err = str(exc)

    if rc != 0:
        return StepResult(
            name="awconnect-build",
            status=STATUS_FAIL,
            detail=f"awconnect-next build failed (rc={rc}): {err[:160]}",
            action=f"Inspect Vite/tsc build output in {app_dir}",
            meta=meta,
        )

    return StepResult(
        name="awconnect-build",
        status=STATUS_FIXED,
        detail=f"rebuilt awconnect-next dist/ on {pinfo.esbuild_platform}",
        meta=meta,
    )


def _check_json_file(path: Path) -> tuple[bool, Optional[Any], str]:
    if not path.is_file():
        return False, None, "missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return True, data, "ok"
    except (OSError, ValueError) as exc:
        return False, None, f"invalid JSON: {exc}"


def _hooks_registers_antigravity_bridge(hooks_doc: Any) -> bool:
    if not isinstance(hooks_doc, dict) or not hooks_doc:
        return False
    blob = json.dumps(hooks_doc)
    return "antigravity_hooks" in blob


def step_hooks_parity(
    repo: Path,
    *,
    mutate: bool,
    rt: StackRuntime,
) -> StepResult:
    """Step 4: Verify Antigravity & Claude hooks parity; invoke adk.antigravity_setup if missing."""
    ag_cfg = rt.antigravity_config_dir()
    pdir = ag_cfg / "plugins" / "aitheros"
    ag_hooks_path = pdir / "hooks.json"
    ag_manifest_path = pdir / "plugin.json"
    ag_mcp_path = pdir / "mcp_config.json"

    hooks_ok, hooks_doc, hooks_msg = _check_json_file(ag_hooks_path)
    manifest_ok, _, manifest_msg = _check_json_file(ag_manifest_path)
    mcp_ok, _, mcp_msg = _check_json_file(ag_mcp_path)
    bridge_registered = hooks_ok and _hooks_registers_antigravity_bridge(hooks_doc)

    ag_issues: list[str] = []
    if not manifest_ok:
        ag_issues.append(f"plugin.json {manifest_msg}")
    if not mcp_ok:
        ag_issues.append(f"mcp_config.json {mcp_msg}")
    if not hooks_ok:
        ag_issues.append(f"hooks.json {hooks_msg}")
    elif not bridge_registered:
        ag_issues.append("hooks.json missing antigravity_hooks.py registration")

    # Claude hooks check (project .claude/settings.json and optional ~/.claude/settings.json)
    claude_notes: list[str] = []
    claude_issues: list[str] = []
    repo_claude = repo / ".claude" / "settings.json"
    user_claude = rt.home() / ".claude" / "settings.json"
    if repo_claude.is_file():
        c_ok, c_doc, c_msg = _check_json_file(repo_claude)
        if c_ok and isinstance(c_doc, dict):
            h_cnt = len(c_doc.get("hooks") or {}) if isinstance(c_doc.get("hooks"), dict) else 0
            claude_notes.append(f"repo .claude/settings.json ({h_cnt} hook groups)")
        else:
            claude_issues.append(f"repo .claude/settings.json {c_msg}")
    elif user_claude.is_file():
        c_ok, c_doc, c_msg = _check_json_file(user_claude)
        if c_ok and isinstance(c_doc, dict):
            claude_notes.append("~/.claude/settings.json OK")
        else:
            claude_issues.append(f"~/.claude/settings.json {c_msg}")
    else:
        claude_notes.append("no .claude/settings.json detected")

    if ag_issues:
        if not mutate:
            return StepResult(
                name="hooks-parity",
                status=STATUS_WARN,
                detail=(
                    f"Antigravity plugin incomplete ({', '.join(ag_issues)}); "
                    f"{'; '.join(claude_notes)}"
                ),
                action=f"Run 'adk antigravity setup --repo {repo}' (or 'adk stack sync')",
                meta={
                    "ag_plugin_dir": str(pdir),
                    "ag_issues": ag_issues,
                    "claude_issues": claude_issues,
                },
            )
        try:
            if rt.setup_antigravity_fn is not None:
                res = rt.setup_antigravity_fn(ag_cfg, repo)
            else:
                from adk.antigravity_setup import setup_antigravity

                res = setup_antigravity(ag_cfg, repo_root=repo)
            if isinstance(res, dict) and res.get("ok") is False:
                return StepResult(
                    name="hooks-parity",
                    status=STATUS_FAIL,
                    detail=f"antigravity setup reported failure: {res}",
                    action=f"Run 'adk antigravity doctor' to inspect {pdir}",
                )
        except Exception as exc:
            return StepResult(
                name="hooks-parity",
                status=STATUS_FAIL,
                detail=f"antigravity setup failed: {exc}",
                action=f"Run 'adk antigravity setup --repo {repo}' manually",
            )
        return StepResult(
            name="hooks-parity",
            status=STATUS_FIXED,
            detail=(
                f"installed Antigravity plugin & hooks.json at {pdir}; "
                f"{'; '.join(claude_notes)}"
            ),
            meta={"ag_plugin_dir": str(pdir)},
        )

    if claude_issues:
        return StepResult(
            name="hooks-parity",
            status=STATUS_WARN,
            detail=f"Antigravity hooks.json OK; Claude issue: {', '.join(claude_issues)}",
            action="Run 'adk claude doctor' to inspect Claude hooks",
            meta={"ag_plugin_dir": str(pdir), "claude_issues": claude_issues},
        )

    return StepResult(
        name="hooks-parity",
        status=STATUS_OK,
        detail=f"Antigravity hooks.json (antigravity_hooks.py) OK; {'; '.join(claude_notes)}",
        meta={"ag_plugin_dir": str(pdir)},
    )


def _probe_service(
    url: str,
    *,
    uses_internal_ca: bool,
    rt: StackRuntime,
    ssl_ctx: Optional[ssl.SSLContext],
) -> tuple[bool, str]:
    try:
        status, _body = rt.http_request(
            "GET",
            url,
            headers={"Accept": "application/json"},
            body=None,
            timeout=2.0,
            ssl_context=ssl_ctx if uses_internal_ca else None,
        )
        if 200 <= status < 400:
            return True, f"HTTP {status}"
        return False, f"HTTP {status}"
    except Exception as exc:
        from adk._router_probe import alternate_router_scheme_url, should_retry_alternate_scheme

        alt = alternate_router_scheme_url(url)
        if alt and should_retry_alternate_scheme(url, exc):
            try:
                status, _body = rt.http_request(
                    "GET",
                    alt,
                    headers={"Accept": "application/json"},
                    body=None,
                    timeout=2.0,
                    ssl_context=ssl_ctx if alt.startswith("https://") and uses_internal_ca else None,
                )
                return (200 <= status < 400), f"HTTP {status}"
            except Exception as alt_exc:
                exc = alt_exc
        msg = str(exc)
        if len(msg) > 80:
            msg = msg[:77] + "..."
        return False, msg


def _daemon_launch_spec(service_name: str, rt: StackRuntime) -> tuple[list[str], Path]:
    logs_dir = rt.aither_home() / "logs"
    if service_name == "awsh-daemon":
        return (
            [rt.python_exe, "-m", "adk.harnesses.daemon", "--host", "127.0.0.1", "--port", "8362"],
            logs_dir / "awsh-daemon.log",
        )
    if service_name == "awnode":
        return (
            [rt.python_exe, "-m", "awnode", "start", "--host", "127.0.0.1", "--port", "8090"],
            logs_dir / "awnode.log",
        )
    raise ValueError(f"Unsupported auto-start service: {service_name}")


def step_local_services(
    *,
    can_start: bool,
    rt: StackRuntime,
) -> tuple[StepResult, dict[str, dict[str, Any]]]:
    """Step 5: Probe all local AitherOS stack services and optionally start :8362/:8090."""
    ssl_ctx = _build_internal_ssl_context(rt)
    svc_map: dict[str, dict[str, Any]] = {}
    started: list[str] = []
    start_failed: list[str] = []

    for name, url, uses_ca, auto_key in SERVICE_SPECS:
        up, info = _probe_service(url, uses_internal_ca=uses_ca, rt=rt, ssl_ctx=ssl_ctx)
        entry: dict[str, Any] = {"url": url, "up": up, "info": info}

        if not up and can_start and auto_key is not None:
            argv, log_path = _daemon_launch_spec(auto_key, rt)
            try:
                pid = rt.spawn_service(argv, log_path)
                entry["started_pid"] = pid
                entry["log"] = str(log_path)
            except Exception as exc:
                entry["start_error"] = str(exc)
                start_failed.append(f"{name} (spawn failed: {exc})")
                svc_map[name] = entry
                continue

            came_up = False
            last_info = info
            attempts = max(1, int(rt.reprobe_attempts))
            for _ in range(attempts):
                rt.sleep_fn(rt.reprobe_interval)
                came_up, last_info = _probe_service(
                    url, uses_internal_ca=uses_ca, rt=rt, ssl_ctx=ssl_ctx
                )
                if came_up:
                    break
            entry["up"] = came_up
            entry["info"] = last_info
            if came_up:
                started.append(f"{name} (pid={entry['started_pid']})")
            else:
                start_failed.append(f"{name} (still down after start; see {log_path})")

        svc_map[name] = entry

    up_names = [n for n, v in svc_map.items() if v["up"]]
    down_names = [n for n, v in svc_map.items() if not v["up"]]
    meta = {"services": svc_map, "up": up_names, "down": down_names}

    if start_failed:
        return (
            StepResult(
                name="local-services",
                status=STATUS_FAIL,
                detail=(
                    f"{len(up_names)}/{len(SERVICE_SPECS)} up; "
                    f"failed to start: {', '.join(start_failed)}"
                ),
                action=f"Check logs under {rt.aither_home() / 'logs'}",
                meta=meta,
            ),
            svc_map,
        )

    if started:
        detail = f"{len(up_names)}/{len(SERVICE_SPECS)} up; started: {', '.join(started)}"
        if down_names:
            detail += f"; down: {', '.join(down_names)}"
        return (
            StepResult(
                name="local-services",
                status=STATUS_FIXED,
                detail=detail,
                meta=meta,
            ),
            svc_map,
        )

    if down_names:
        startable_down = [n for n in down_names if n in ("awsh-daemon", "awnode")]
        action = None
        if startable_down:
            action = f"Run 'adk stack up' to auto-start {', '.join(startable_down)}"
        return (
            StepResult(
                name="local-services",
                status=STATUS_WARN,
                detail=(
                    f"{len(up_names)}/{len(SERVICE_SPECS)} up "
                    f"(up: {', '.join(up_names) or 'none'}; down: {', '.join(down_names)})"
                ),
                action=action,
                meta=meta,
            ),
            svc_map,
        )

    return (
        StepResult(
            name="local-services",
            status=STATUS_OK,
            detail=f"all {len(SERVICE_SPECS)}/{len(SERVICE_SPECS)} local services healthy",
            meta=meta,
        ),
        svc_map,
    )


def _format_assignments_summary(payload: dict[str, Any]) -> str:
    status_obj = payload.get("status") if isinstance(payload.get("status"), dict) else payload
    assignments = status_obj.get("assignments")
    summary = status_obj.get("summary") if isinstance(status_obj.get("summary"), dict) else {}

    pairs: list[str] = []
    if isinstance(assignments, dict):
        for persona, info in sorted(assignments.items()):
            if isinstance(info, dict):
                dev = info.get("device_id") or info.get("home_device") or info.get("device") or "?"
                pairs.append(f"{persona}->{dev}")
            else:
                pairs.append(f"{persona}->{info}")
    elif isinstance(assignments, list):
        for item in assignments:
            if isinstance(item, dict):
                p = item.get("persona") or item.get("persona_id") or "?"
                d = item.get("device_id") or item.get("home_device") or "?"
                pairs.append(f"{p}->{d}")

    if pairs:
        shown = ", ".join(pairs[:6])
        if len(pairs) > 6:
            shown += f", +{len(pairs) - 6} more"
        return f"{len(pairs)} assigned ({shown})"

    total = summary.get("total_assigned", 0)
    healthy = summary.get("healthy_devices", 0)
    return f"{total} assigned across {healthy} healthy device(s)"


def step_persona_rebalance(
    *,
    daemon_up: bool,
    trigger_rebalance: bool,
    rt: StackRuntime,
) -> StepResult:
    """Step 6: Probe or trigger live persona auto-rebalance on :8362."""
    if not daemon_up:
        return StepResult(
            name="persona-rebalance",
            status=STATUS_WARN,
            detail="awsh daemon (:8362) is down; skipping persona rebalance",
            action="Start awsh daemon with 'adk stack up'",
        )

    token_path = rt.aither_home() / "harness_token"
    try:
        token = token_path.read_text(encoding="utf-8").strip() if token_path.is_file() else ""
    except OSError:
        token = ""
    if not token:
        return StepResult(
            name="persona-rebalance",
            status=STATUS_WARN,
            detail=f"harness token missing at {token_path}; skipping persona rebalance",
            action="Start awsh daemon once to mint ~/.aither/harness_token",
        )

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    if not trigger_rebalance:
        try:
            code, body = rt.http_request(
                "GET",
                "http://127.0.0.1:8362/personas/homes",
                headers=headers,
                body=None,
                timeout=3.0,
                ssl_context=None,
            )
        except Exception as exc:
            return StepResult(
                name="persona-rebalance",
                status=STATUS_WARN,
                detail=f"unable to query /personas/homes: {exc}",
            )
        if code == 404:
            return StepResult(
                name="persona-rebalance",
                status=STATUS_WARN,
                detail="persona placement routes not mounted on :8362",
            )
        if code >= 400:
            return StepResult(
                name="persona-rebalance",
                status=STATUS_WARN,
                detail=f"GET /personas/homes returned HTTP {code}",
            )
        try:
            data = json.loads(body or "{}")
        except ValueError:
            data = {}
        return StepResult(
            name="persona-rebalance",
            status=STATUS_OK,
            detail=f"read-only: {_format_assignments_summary(data)}",
            action="Run 'adk stack up' to trigger live auto-rebalance",
        )

    # Active rebalance on `adk stack up`
    try:
        code, body = rt.http_request(
            "POST",
            "http://127.0.0.1:8362/personas/auto-rebalance",
            headers=headers,
            body=b"{}",
            timeout=10.0,
            ssl_context=None,
        )
    except Exception as exc:
        return StepResult(
            name="persona-rebalance",
            status=STATUS_FAIL,
            detail=f"POST /personas/auto-rebalance failed: {exc}",
        )

    if code == 404:
        return StepResult(
            name="persona-rebalance",
            status=STATUS_WARN,
            detail=(
                "POST /personas/auto-rebalance not mounted on :8362"
                " (restart daemon to pick up latest awdk)"
            ),
        )
    if code >= 400:
        return StepResult(
            name="persona-rebalance",
            status=STATUS_FAIL,
            detail=f"POST /personas/auto-rebalance returned HTTP {code}: {body[:120]}",
        )
    try:
        data = json.loads(body or "{}")
    except ValueError:
        data = {}

    summary_txt = _format_assignments_summary(data)
    migrations = 0
    plan = data.get("plan")
    if isinstance(plan, dict) and isinstance(plan.get("migrations"), list):
        migrations = len(plan["migrations"])
    return StepResult(
        name="persona-rebalance",
        status=STATUS_FIXED if migrations > 0 else STATUS_OK,
        detail=f"rebalanced: {summary_txt}",
        meta={"migrations": migrations},
    )


def _extract_timeout_output(exc: subprocess.TimeoutExpired) -> str:
    parts: list[str] = []
    for chunk in (getattr(exc, "stderr", None), getattr(exc, "stdout", None)):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode("utf-8", errors="replace"))
        elif isinstance(chunk, str):
            parts.append(chunk)
    return "\n".join(p.strip() for p in parts if p and p.strip())


def step_git_midx(
    repo: Path,
    *,
    repair: bool,
    mutate: bool,
    rt: StackRuntime,
) -> StepResult:
    """Step 7: Read-only git multi-pack-index verify with native-OS-only opt-in repair."""
    git_dir = repo / ".git"
    if not git_dir.exists():
        return StepResult(
            name="git-midx",
            status=STATUS_OK,
            detail="no .git directory at repo root",
        )

    midx_file = git_dir / "objects" / "pack" / "multi-pack-index"
    if not midx_file.is_file():
        return StepResult(
            name="git-midx",
            status=STATUS_OK,
            detail="no multi-pack-index present (clean)",
        )

    git_bin = rt.which("git")
    if not git_bin:
        return StepResult(
            name="git-midx",
            status=STATUS_WARN,
            detail="git binary not on PATH; cannot verify multi-pack-index",
        )

    cross_os = rt.is_cross_os_ntfs(repo)
    native_repo_str = _to_windows_display_path(repo) if cross_os else str(repo)
    safe_fix_cmd = f"git -C {native_repo_str} multi-pack-index write"

    corrupt = False
    verify_detail = ""
    timed_out = False
    try:
        proc = rt.run_cmd(
            [git_bin, "-C", str(repo), "multi-pack-index", "verify", "--no-progress"],
            capture_output=True,
            text=True,
            timeout=rt.git_midx_timeout,
            check=False,
        )
        rc = getattr(proc, "returncode", 1)
        out_txt = (
            (getattr(proc, "stderr", "") or "") + "\n" + (getattr(proc, "stdout", "") or "")
        ).strip()
        if rc == 0:
            return StepResult(
                name="git-midx",
                status=STATUS_OK,
                detail="git multi-pack-index verify passed",
            )
        corrupt = True
        verify_detail = out_txt.splitlines()[0] if out_txt else f"exit code {rc}"
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        partial = _extract_timeout_output(exc)
        low = partial.lower()
        if any(
            tok in low for tok in ("incorrect checksum", "corrupt", "missing", "error:", "fatal:")
        ):
            corrupt = True
            verify_detail = partial.splitlines()[0]
        else:
            verify_detail = f"timed out after {rt.git_midx_timeout:.0f}s"

    if not repair:
        if timed_out and not corrupt:
            return StepResult(
                name="git-midx",
                status=STATUS_WARN,
                detail=f"git multi-pack-index verify {verify_detail} (read-only)",
                action=f"Run on native OS: {safe_fix_cmd}",
                meta={"cross_os_ntfs": cross_os},
            )
        return StepResult(
            name="git-midx",
            status=STATUS_WARN,
            detail=f"multi-pack-index verification failed: {verify_detail}",
            action=f"Safe fix on native OS: {safe_fix_cmd} (or pass --repair-git-midx natively)",
            meta={"cross_os_ntfs": cross_os},
        )

    # --repair-git-midx was explicitly requested
    if cross_os:
        return StepResult(
            name="git-midx",
            status=STATUS_FAIL,
            detail=(
                "Refused cross-OS WSL->NTFS .git/ mutation "
                f"(repo {repo} is on a Windows mount; verification: {verify_detail})"
            ),
            action=f"Run natively on Windows: {safe_fix_cmd}",
            meta={"cross_os_ntfs": True, "refused": True},
        )

    if not mutate:
        return StepResult(
            name="git-midx",
            status=STATUS_WARN,
            detail=f"would repair multi-pack-index ({verify_detail})",
            action=safe_fix_cmd,
            meta={"cross_os_ntfs": False},
        )

    try:
        wproc = rt.run_cmd(
            [git_bin, "-C", str(repo), "multi-pack-index", "write"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        wrc = getattr(wproc, "returncode", 1)
        werr = (getattr(wproc, "stderr", "") or getattr(wproc, "stdout", "") or "").strip()
    except Exception as exc:
        wrc = 1
        werr = str(exc)

    if wrc != 0:
        return StepResult(
            name="git-midx",
            status=STATUS_FAIL,
            detail=f"git multi-pack-index write failed (rc={wrc}): {werr[:140]}",
            action=safe_fix_cmd,
        )

    return StepResult(
        name="git-midx",
        status=STATUS_FIXED,
        detail="rebuilt git multi-pack-index cleanly on native OS",
    )


# ------------------------------------------------------------------ Runner


def run_stack(
    mode: str = "status",
    *,
    repo: Optional[str] = None,
    dry_run: bool = False,
    no_start: bool = False,
    repair_git_midx: bool = False,
    sync_only: bool = False,
    rt: Optional[StackRuntime] = None,
) -> dict[str, Any]:
    """Execute the 7-step AitherOS stack pipeline and return structured JSON payload."""
    if mode not in VALID_MODES:
        raise ValueError(f"Unsupported stack mode {mode!r}; expected one of {VALID_MODES}")

    runtime = rt or StackRuntime()
    pinfo = runtime.platform_info()
    repo_path = discover_repo_root(repo, rt=runtime)

    if not repo_path.is_dir():
        steps = [
            StepResult(
                name="repo-root",
                status=STATUS_FAIL,
                detail=f"AitherOS repo not found at {repo_path}",
                action="Pass --repo PATH or set AITHEROS_REPO",
            )
        ]
        return {
            "ok": False,
            "mode": mode,
            "dry_run": dry_run,
            "repo": str(repo_path),
            "platform": pinfo.to_dict(),
            "steps": [s.to_dict() for s in steps],
        }

    mutate = (mode in ("up", "sync")) and (not dry_run)
    can_start = (mode == "up") and (not no_start) and (not dry_run) and (not sync_only)
    trigger_rebalance = (mode == "up") and (not dry_run) and (not sync_only)

    steps: list[StepResult] = []
    steps.append(step_python_editable(repo_path, mutate=mutate, rt=runtime))
    steps.append(step_awsh_sync(repo_path, mutate=mutate, rt=runtime))
    steps.append(step_awconnect_build(repo_path, mutate=mutate, rt=runtime))
    steps.append(step_hooks_parity(repo_path, mutate=mutate, rt=runtime))

    svc_step, svc_map = step_local_services(can_start=can_start, rt=runtime)
    steps.append(svc_step)

    daemon_up = bool(svc_map.get("awsh-daemon", {}).get("up"))
    steps.append(
        step_persona_rebalance(
            daemon_up=daemon_up,
            trigger_rebalance=trigger_rebalance,
            rt=runtime,
        )
    )
    steps.append(
        step_git_midx(
            repo_path,
            repair=repair_git_midx,
            mutate=mutate,
            rt=runtime,
        )
    )

    ok = all(s.status != STATUS_FAIL for s in steps)
    return {
        "ok": ok,
        "mode": mode,
        "dry_run": dry_run,
        "repo": str(repo_path),
        "platform": pinfo.to_dict(),
        "steps": [s.to_dict() for s in steps],
    }


def format_report_table(report: dict[str, Any]) -> str:
    """Render a clean, cross-platform ASCII-safe traffic-light summary table."""
    plat = report.get("platform") or {}
    plat_tag = plat.get("esbuild_platform", "unknown")
    if plat.get("is_wsl"):
        plat_tag = f"{plat_tag} / WSL2"

    mode = report.get("mode", "status")
    mode_tag = f"{mode} --dry-run" if report.get("dry_run") else str(mode)
    header = f"AitherOS Stack ({mode_tag}) -- {report.get('repo', '?')} [{plat_tag}]"
    rule = "-" * max(72, min(100, len(header)))

    lines = [
        header,
        rule,
        f"{'STATUS':<7} {'STEP':<19} DETAIL",
        rule,
    ]
    counts = {STATUS_OK: 0, STATUS_FIXED: 0, STATUS_WARN: 0, STATUS_FAIL: 0}
    for step in report.get("steps") or []:
        st = str(step.get("status", STATUS_WARN))
        if st in counts:
            counts[st] += 1
        name = str(step.get("name", ""))
        detail = str(step.get("detail", ""))
        lines.append(f"{st:<7} {name:<19} {detail}")
        action = step.get("action")
        if action:
            lines.append(f"{'':<7} {'':<19} -> {action}")

    lines.append(rule)
    lines.append(
        f"Summary: {counts[STATUS_OK]} OK, {counts[STATUS_FIXED]} FIXED, "
        f"{counts[STATUS_WARN]} WARN, {counts[STATUS_FAIL]} FAIL"
    )
    return "\n".join(lines)


# ------------------------------------------------------------------ CLI wiring


def _add_common_stack_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo",
        default="",
        help=(
            "Path to AitherOS monorepo"
            " (default: $AITHEROS_REPO, upward walk, or platform default)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect and report planned actions without mutating packages, files, or daemons",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit structured JSON output ({ok, repo, platform, steps})",
    )
    parser.add_argument(
        "--no-start",
        action="store_true",
        help="Skip auto-starting local daemons (:8362 awsh-daemon, :8090 awnode)",
    )
    parser.add_argument(
        "--repair-git-midx",
        action="store_true",
        help=(
            "Explicitly rebuild a corrupt git multi-pack-index"
            " (native OS only; refuses WSL->NTFS)"
        ),
    )


def add_stack_subparsers(stack_p: argparse.ArgumentParser) -> None:
    """Attach ``up``, ``sync``, ``status`` (plus legacy ``qdrant``/``default``) subparsers."""
    stack_sub = stack_p.add_subparsers(dest="stack_command")

    up_p = stack_sub.add_parser(
        "up",
        help="Sync packages/CLI/hooks, start local daemons (:8362/:8090), and rebalance personas",
    )
    _add_common_stack_flags(up_p)

    sync_p = stack_sub.add_parser(
        "sync",
        help=(
            "Sync editable Python packages, awsh dist/, awconnect check,"
            " and hooks (no daemon start)"
        ),
    )
    _add_common_stack_flags(sync_p)

    status_p = stack_sub.add_parser(
        "status",
        help="Read-only health & parity table across the full local AitherOS stack",
    )
    _add_common_stack_flags(status_p)

    # Legacy consumer-stack subcommands preserved for backwards compatibility
    qdrant_p = stack_sub.add_parser(
        "qdrant",
        help="Provision local Qdrant for graph memory (requires Docker)",
    )
    qdrant_p.add_argument(
        "--interval",
        type=int,
        default=10,
        help="Health check interval in seconds (default: 10)",
    )
    qdrant_p.add_argument(
        "--no-sync",
        action="store_true",
        help="Skip the license-driven pack sync before starting",
    )

    default_p = stack_sub.add_parser(
        "default",
        help="Supervise the consumer stack (AitherRoom + local llama.cpp)",
    )
    default_p.add_argument(
        "--interval",
        type=int,
        default=10,
        help="Health check interval in seconds (default: 10)",
    )
    default_p.add_argument(
        "--no-sync",
        action="store_true",
        help="Skip the license-driven pack sync before starting",
    )


def cmd_stack_setup(args: Any, rt: Optional[StackRuntime] = None) -> int:
    """CLI handler for ``adk stack up|sync|status``."""
    mode = str(getattr(args, "stack_command", "") or "status").strip().lower()
    if mode not in VALID_MODES:
        print(f"Unknown stack mode: {mode!r} (expected up|sync|status)", file=sys.stderr)
        return 2

    report = run_stack(
        mode=mode,
        repo=getattr(args, "repo", "") or None,
        dry_run=bool(getattr(args, "dry_run", False)),
        no_start=bool(getattr(args, "no_start", False)),
        repair_git_midx=bool(getattr(args, "repair_git_midx", False)),
        sync_only=(mode == "sync"),
        rt=rt,
    )

    if getattr(args, "json_output", False):
        print(json.dumps(report, indent=2))
    else:
        print(format_report_table(report))

    return 0 if report.get("ok") else 1
