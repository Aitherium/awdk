"""Autonomous Host Disk Hygiene (Plane-3 Ops) for the AitherShell harness daemon.

Runs natively on the host inside ``adk.harnesses.daemon`` (``127.0.0.1:8362``) so it
has direct Podman and host-filesystem visibility while remaining decoupled from the
GPU inference plane and from any container that can crash on ``ENOSPC``.

Routes mounted onto the daemon:

* ``GET  /ops/hygiene/status``   (authenticated) — live disk posture, active-build
  check, Buildah orphan / dangling counts, active policy, and last sweep receipt.
* ``GET  /ops/hygiene/settings`` (authenticated) — portable thresholds from
  ``~/.aither/hygiene.json`` (also managed by ``awsettings --domain hygiene``).
* ``PUT  /ops/hygiene/settings`` (owner-only)    — validate and persist thresholds.
* ``POST /ops/hygiene/sweep``    (owner-only)    — execute a build-safe sweep; returns
  HTTP ``200`` when root ``/`` usage is below ``critical_pct``, or fail-closed HTTP
  ``503`` when root ``/`` remains at or above ``critical_pct`` so ``awrise --executor
  http`` escalates with a Decision Card and ``#decisions`` alert.
"""

from __future__ import annotations

__all__ = [
    "DEFAULT_SETTINGS",
    "SETTINGS_KEYS",
    "DEV_CACHE_CATALOG",
    "hygiene_settings_path",
    "hygiene_receipt_path",
    "load_settings",
    "validate_settings",
    "save_settings",
    "parse_podman_created_at",
    "detect_active_builds",
    "has_symlink_below_home",
    "scan_dev_caches",
    "clean_dev_caches",
    "collect_status",
    "run_sweep",
    "mount",
]

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Optional

log = logging.getLogger("adk.harnesses.host_hygiene")

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "warn_pct": 85,
    "critical_pct": 90,
    "orphan_buildah_hours": 2,
    "prune_dangling_hours": 2,
    "keep_rollbacks": 1,
    "clean_veil_staging": True,
    "worktree_prune": True,
    "clean_dev_caches": False,
}

# Exact-root Linux developer cache catalog (allowlist-inside-denylist for .cargo/.gradle,
# preferring tool-native cleaners over plain rmtree and fail-closed live-daemon guards).
DEV_CACHE_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "id": "uv", "label": "uv cache", "rel_path": ".cache/uv",
        "mode": "tool", "cmd": ["uv", "cache", "clean"],
        "guard_markers": ("uv sync", "uv pip", "uv build"),
    },
    {
        "id": "pip", "label": "pip cache", "rel_path": ".cache/pip",
        "mode": "unlink", "guard_markers": ("pip install", "pip wheel"),
    },
    {
        "id": "poetry", "label": "Poetry cache", "rel_path": ".cache/pypoetry",
        "mode": "unlink", "guard_markers": ("poetry install", "poetry build"),
    },
    {
        "id": "npm", "label": "npm cache", "rel_path": ".npm/_cacache",
        "mode": "unlink", "guard_markers": ("npm install", "npm ci"),
    },
    {
        "id": "pnpm", "label": "pnpm store", "rel_path": ".local/share/pnpm/store",
        "mode": "unlink", "guard_markers": ("pnpm install",),
    },
    {
        "id": "bun", "label": "Bun cache", "rel_path": ".bun/install/cache",
        "mode": "unlink", "guard_markers": ("bun install",),
    },
    # Cargo: strictly these four cache roots — NEVER ~/.cargo/bin or ~/.cargo/config.toml.
    {
        "id": "cargo-registry-cache", "label": "Cargo registry cache",
        "rel_path": ".cargo/registry/cache", "mode": "unlink",
        "guard_markers": ("cargo build", "cargo test", "cargo install"),
    },
    {
        "id": "cargo-registry-index", "label": "Cargo registry index",
        "rel_path": ".cargo/registry/index", "mode": "unlink",
        "guard_markers": ("cargo build", "cargo test", "cargo install"),
    },
    {
        "id": "cargo-git-db", "label": "Cargo git db",
        "rel_path": ".cargo/git/db", "mode": "unlink",
        "guard_markers": ("cargo build", "cargo test", "cargo install"),
    },
    {
        "id": "cargo-git-checkouts", "label": "Cargo git checkouts",
        "rel_path": ".cargo/git/checkouts", "mode": "unlink",
        "guard_markers": ("cargo build", "cargo test", "cargo install"),
    },
    {
        "id": "go-build", "label": "Go build cache", "rel_path": ".cache/go-build",
        "mode": "tool", "cmd": ["go", "clean", "-cache"],
        "guard_markers": ("go build", "go test"),
    },
    # Go modcache contains read-only files; only cleaned via `go clean -modcache`.
    {
        "id": "go-modcache", "label": "Go module cache", "rel_path": "go/pkg/mod",
        "mode": "tool_only", "cmd": ["go", "clean", "-modcache"],
        "guard_markers": ("go build", "go test", "go mod"),
    },
    {
        "id": "gradle-caches", "label": "Gradle caches", "rel_path": ".gradle/caches",
        "mode": "unlink",
        "guard_markers": (
            "GradleDaemon", "GradleWrapperMain",
            "GradleWorkerMain", "org.gradle.launcher.GradleMain",
        ),
    },
    {
        "id": "ms-playwright", "label": "Playwright browsers",
        "rel_path": ".cache/ms-playwright", "mode": "unlink",
        "guard_markers": ("playwright",),
    },
    {
        "id": "flatpak-unused", "label": "Unused Flatpak runtimes", "rel_path": None,
        "mode": "tool_only",
        "cmd": ["flatpak", "uninstall", "--user", "--unused", "-y", "--noninteractive"],
        "guard_markers": ("flatpak install", "flatpak update"),
    },
)

SETTINGS_KEYS: frozenset[str] = frozenset(DEFAULT_SETTINGS.keys())

_GO_TS_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})\s+"
    r"(?P<time>\d{2}:\d{2}:\d{2})(?:\.\d+)?"
    r"\s+(?P<offset>[+-]\d{4})\b"
)
_ACTIVE_BUILD_RE = re.compile(
    r"\b(?:podman\s+(?:build|farm\s+build)|buildah\s+(?:bud|build|commit)|"
    r"bootc\s+image|docker\s+(?:build|buildx\s+build))\b",
    re.IGNORECASE,
)
_VEIL_BUILD_RE = re.compile(r"veil|aitherveil", re.IGNORECASE)

_SWEEP_LOCK = threading.Lock()


def hygiene_settings_path() -> Path:
    """Resolve ``~/.aither/hygiene.json`` (matching ``awsettings`` ``hygiene`` domain)."""
    override = (os.environ.get("AW_HYGIENE_SETTINGS") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".aither" / "hygiene.json"


def hygiene_receipt_path() -> Path:
    """Resolve ``~/.aither/hygiene-last.json``."""
    override = (os.environ.get("AW_HYGIENE_RECEIPT") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".aither" / "hygiene-last.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("host_hygiene: ignoring unreadable JSON %s: %s", path, exc)
        return {}
    return raw if isinstance(raw, dict) else {}


def validate_settings(candidate: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    """Validate and normalize host hygiene policy thresholds."""
    if not isinstance(candidate, dict):
        raise ValueError("settings must be a JSON object")

    unknown = sorted(set(candidate.keys()) - SETTINGS_KEYS)
    if unknown:
        raise ValueError(f"unsupported hygiene setting(s): {', '.join(unknown)}")

    merged = dict(DEFAULT_SETTINGS)
    if partial:
        merged.update(candidate)
    else:
        merged.update(candidate)

    for bkey in ("enabled", "clean_veil_staging", "worktree_prune", "clean_dev_caches"):
        val = merged[bkey]
        if not isinstance(val, bool):
            raise ValueError(f"{bkey} must be a boolean")

    def _int_range(key: str, lo: int, hi: int) -> int:
        val = merged[key]
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValueError(f"{key} must be an integer between {lo} and {hi}")
        if val < lo or val > hi:
            raise ValueError(f"{key} must be between {lo} and {hi} (got {val})")
        return val

    def _num_range(key: str, lo: float, hi: float) -> float | int:
        val = merged[key]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"{key} must be a number between {lo} and {hi}")
        if val < lo or val > hi:
            raise ValueError(f"{key} must be between {lo} and {hi} (got {val})")
        return int(val) if float(val).is_integer() else round(float(val), 2)

    warn_pct = _int_range("warn_pct", 50, 98)
    critical_pct = _int_range("critical_pct", 55, 99)
    if critical_pct < warn_pct:
        raise ValueError(f"critical_pct ({critical_pct}) must be >= warn_pct ({warn_pct})")

    merged["warn_pct"] = warn_pct
    merged["critical_pct"] = critical_pct
    merged["orphan_buildah_hours"] = _num_range("orphan_buildah_hours", 1, 168)
    merged["prune_dangling_hours"] = _num_range("prune_dangling_hours", 1, 168)
    merged["keep_rollbacks"] = _int_range("keep_rollbacks", 0, 10)
    return merged


def load_settings(path: Optional[Path] = None) -> dict[str, Any]:
    """Load merged defaults + persisted settings from ``hygiene.json``."""
    target = path or hygiene_settings_path()
    stored = _read_json_dict(target)
    filtered = {k: v for k, v in stored.items() if k in SETTINGS_KEYS}
    try:
        return validate_settings(filtered, partial=True)
    except ValueError as exc:
        log.warning("host_hygiene: invalid settings in %s (%s); falling back to defaults", target, exc)
        return dict(DEFAULT_SETTINGS)


def save_settings(patch: dict[str, Any], path: Optional[Path] = None) -> dict[str, Any]:
    """Validate and atomically persist updated policy settings."""
    if not isinstance(patch, dict):
        raise ValueError("settings body must be a JSON object")
    unknown = sorted(set(patch.keys()) - SETTINGS_KEYS)
    if unknown:
        raise ValueError(f"unsupported hygiene setting(s): {', '.join(unknown)}")
    target = path or hygiene_settings_path()
    current = load_settings(target)
    current.update(patch)
    validated = validate_settings(current, partial=False)
    _atomic_write_json(target, validated)
    return validated


def parse_podman_created_at(raw: str) -> Optional[datetime]:
    """Parse Podman's Go ``time.Time`` string (including nanoseconds) into UTC datetime."""
    text = (raw or "").strip()
    if not text:
        return None
    match = _GO_TS_RE.match(text)
    if match:
        stamp = f"{match.group('date')} {match.group('time')} {match.group('offset')}"
        try:
            return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S %z").astimezone(timezone.utc)
        except ValueError:
            return None
    # ISO-8601 fallback (e.g., 2026-12-02T23:32:15.123456789Z)
    iso = re.sub(r"\.\d+", "", text)
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _default_run_cmd(argv: list[str], timeout: int = 60) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"command not found: {argv[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s: {' '.join(argv[:3])}"
    except OSError as exc:
        return 1, "", str(exc)


def _default_disk_usage(mount_path: str) -> Optional[dict[str, Any]]:
    try:
        usage = shutil.disk_usage(mount_path)
    except OSError:
        return None
    if usage.total <= 0:
        return None
    used_pct = round((usage.used / usage.total) * 100.0, 2)
    return {
        "mount": mount_path,
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "total_gb": round(usage.total / (1024 ** 3), 2),
        "used_gb": round(usage.used / (1024 ** 3), 2),
        "free_gb": round(usage.free / (1024 ** 3), 2),
        "used_pct": used_pct,
    }


def _collect_mounts(
    disk_usage_fn: Callable[[str], Optional[dict[str, Any]]] = _default_disk_usage,
) -> dict[str, dict[str, Any]]:
    mounts: dict[str, dict[str, Any]] = {}
    root_info = disk_usage_fn("/")
    if root_info:
        mounts["/"] = root_info
    for extra in ("/var/mnt/c", "/var/mnt/d", "/var/mnt/e"):
        if os.path.isdir(extra):
            info = disk_usage_fn(extra)
            if info:
                mounts[extra] = info
    return mounts


def detect_active_builds(
    run_cmd: Callable[[list[str], int], tuple[int, str, str]] = _default_run_cmd,
) -> list[str]:
    """Return active build process command lines (podman build / buildah / bootc)."""
    if os.name == "nt":
        return []
    rc, out, _ = run_cmd(["ps", "-eo", "pid,args"], 10)
    if rc != 0:
        return []
    my_pid = str(os.getpid())
    active: list[str] = []
    for line in out.splitlines()[1:]:
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        pid_str, args = parts
        if pid_str == my_pid:
            continue
        if _ACTIVE_BUILD_RE.search(args):
            active.append(f"{pid_str}: {args[:160]}")
            if len(active) >= 10:
                break
    return active


def _running_image_refs(
    run_cmd: Callable[[list[str], int], tuple[int, str, str]],
) -> tuple[set[str], set[str]]:
    """Return ``(image_ids, image_names)`` currently used by running containers."""
    rc, out, _ = run_cmd(["podman", "ps", "--format", "{{.ImageID}}\t{{.Image}}"], 20)
    if rc != 0:
        return set(), set()
    ids: set[str] = set()
    names: set[str] = set()
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 1 and parts[0].strip():
            ids.add(parts[0].strip()[:12])
            ids.add(parts[0].strip())
        if len(parts) >= 2 and parts[1].strip():
            names.add(parts[1].strip())
    return ids, names


def _find_orphan_buildah_containers(
    *,
    now: datetime,
    min_age_hours: float,
    run_cmd: Callable[[list[str], int], tuple[int, str, str]],
) -> tuple[list[dict[str, Any]], int, Optional[str]]:
    """Find orphaned Buildah ``Storage`` working containers older than ``min_age_hours``."""
    rc, out, err = run_cmd(
        ["podman", "ps", "-a", "--external", "--format", "{{.ID}}\t{{.Status}}\t{{.Names}}\t{{.CreatedAt}}"],
        30,
    )
    if rc != 0:
        return [], 0, err.strip() or f"podman ps failed (rc={rc})"

    total_storage = 0
    eligible: list[dict[str, Any]] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        cid, status, names, created_raw = [p.strip() for p in parts[:4]]
        if not cid:
            continue
        is_buildah_storage = status == "Storage" or "-working-container" in names
        if not is_buildah_storage:
            continue
        if status.lower().startswith("up"):
            continue
        total_storage += 1
        created_dt = parse_podman_created_at(created_raw)
        if created_dt is None:
            # Fail-safe: never delete a container whose age we cannot verify.
            continue
        age_hours = (now - created_dt).total_seconds() / 3600.0
        if age_hours >= float(min_age_hours):
            eligible.append({
                "id": cid,
                "name": names,
                "status": status,
                "age_hours": round(age_hours, 2),
            })
    return eligible, total_storage, None


def _find_prunable_tags(
    *,
    now: datetime,
    min_age_hours: float,
    keep_rollbacks: int,
    running_ids: set[str],
    running_names: set[str],
    run_cmd: Callable[[list[str], int], tuple[int, str, str]],
) -> tuple[list[dict[str, Any]], int, Optional[str]]:
    """Identify stale ``:staging-*`` tags, excess ``:rollback-*`` tags, and dangling count."""
    rc, out, err = run_cmd(
        ["podman", "images", "--format", "{{.Repository}}\t{{.Tag}}\t{{.ID}}\t{{.CreatedAt}}"],
        30,
    )
    if rc != 0:
        return [], 0, err.strip() or f"podman images failed (rc={rc})"

    dangling_count = 0
    staging_candidates: list[dict[str, Any]] = []
    rollbacks_by_repo: dict[str, list[tuple[datetime, dict[str, Any]]]] = {}

    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        repo, tag, img_id, created_raw = [p.strip() for p in parts[:4]]
        if repo == "<none>" or tag == "<none>":
            dangling_count += 1
            continue
        ref = f"{repo}:{tag}"
        if img_id in running_ids or img_id[:12] in running_ids or ref in running_names:
            continue
        created_dt = parse_podman_created_at(created_raw)
        if created_dt is None:
            continue
        age_hours = (now - created_dt).total_seconds() / 3600.0
        entry = {
            "ref": ref,
            "id": img_id,
            "age_hours": round(age_hours, 2),
        }
        if tag.startswith("staging-") and age_hours >= float(min_age_hours):
            entry["kind"] = "staging"
            staging_candidates.append(entry)
        elif tag.startswith("rollback-"):
            entry["kind"] = "rollback"
            rollbacks_by_repo.setdefault(repo, []).append((created_dt, entry))

    prunable: list[dict[str, Any]] = list(staging_candidates)
    for _repo, items in sorted(rollbacks_by_repo.items()):
        items.sort(key=lambda pair: pair[0], reverse=True)
        for _dt, entry in items[max(0, int(keep_rollbacks)):]:
            if entry["age_hours"] >= float(min_age_hours):
                prunable.append(entry)

    return prunable, dangling_count, None


def _find_stale_veil_dirs(
    *,
    cache_dir: Path,
    now_ts: float,
    min_age_hours: float,
) -> list[Path]:
    if not cache_dir.is_dir():
        return []
    cutoff = now_ts - float(min_age_hours) * 3600.0
    stale: list[Path] = []
    try:
        for child in sorted(cache_dir.iterdir()):
            if not child.name.startswith("veil-build-"):
                continue
            if not child.is_dir() or child.is_symlink():
                continue
            try:
                mtime = child.stat().st_mtime
            except OSError:
                continue
            if mtime <= cutoff:
                stale.append(child)
    except OSError:
        return []
    return stale


_BUILDAH_TMP_RE = re.compile(r"^(?:buildah\d+|libpod_builder\d+)$")


def _find_stale_buildah_tmp_dirs(
    *,
    tmp_dir: Path,
    now_ts: float,
    min_age_hours: float,
) -> list[Path]:
    """Find abandoned /var/tmp/buildah<digits> & libpod_builder<digits> dirs older than threshold."""
    if not tmp_dir.is_dir():
        return []
    cutoff = now_ts - float(min_age_hours) * 3600.0
    stale: list[Path] = []
    try:
        for child in sorted(tmp_dir.iterdir()):
            if not _BUILDAH_TMP_RE.match(child.name):
                continue
            if not child.is_dir() or child.is_symlink():
                continue
            try:
                mtime = child.stat().st_mtime
            except OSError:
                continue
            if mtime <= cutoff:
                stale.append(child)
    except OSError:
        return []
    return stale


def has_symlink_below_home(target: Path, home: Path) -> bool:
    """Return True if target or any parent strictly below home is a symlink (lstat).

    Uses ``os.path.abspath`` (never resolving symlinks) so Fedora bootc's ``/home -> /var/home``
    never causes false positives while any symlink trap under ``home`` fails closed.
    """
    home_abs = Path(os.path.abspath(str(home)))
    cur = Path(os.path.abspath(str(target)))
    try:
        cur.relative_to(home_abs)
    except ValueError:
        return True
    while cur != home_abs:
        try:
            if os.path.islink(cur):
                return True
        except OSError:
            return True
        parent = cur.parent
        if parent == cur:
            return True
        cur = parent
    return False


def _dir_size_bytes_nosymlink(root: Path) -> int:
    if not root.exists() or root.is_symlink():
        return 0
    total = 0
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _ps_command_lines(
    run_cmd: Callable[[list[str], int], tuple[int, str, str]],
) -> Optional[list[str]]:
    """Read running command lines; return None on failure so callers fail closed."""
    if os.name == "nt":
        return []
    rc, out, _ = run_cmd(["ps", "-eo", "args"], 10)
    if rc != 0:
        return None
    return [ln.strip() for ln in out.splitlines()[1:] if ln.strip()]


def scan_dev_caches(
    *,
    home_dir: Optional[Path] = None,
    run_cmd: Callable[[list[str], int], tuple[int, str, str]] = _default_run_cmd,
) -> list[dict[str, Any]]:
    """Measure exact-root developer caches and note fail-closed active-process guards."""
    home = home_dir or Path.home()
    ps_lines = _ps_command_lines(run_cmd)
    rows: list[dict[str, Any]] = []
    for spec in DEV_CACHE_CATALOG:
        rel = spec.get("rel_path")
        markers = spec.get("guard_markers") or ()
        if ps_lines is None:
            guarded_by = "process-list-unavailable"
        else:
            guarded_by = next((m for m in markers if any(m in ln for ln in ps_lines)), None)
        if rel is None:
            tool_bin = (spec.get("cmd") or [""])[0]
            if not tool_bin or not shutil.which(tool_bin):
                continue
            rows.append({
                "id": spec["id"],
                "label": spec["label"],
                "path": None,
                "mode": spec["mode"],
                "size_bytes": 0,
                "size_mb": 0.0,
                "skipped_reason": guarded_by,
            })
            continue
        target = home / rel
        if not target.exists() and not target.is_symlink():
            continue
        symlink_bad = has_symlink_below_home(target, home)
        size_b = 0 if symlink_bad else _dir_size_bytes_nosymlink(target)
        rows.append({
            "id": spec["id"],
            "label": spec["label"],
            "path": str(target),
            "mode": spec["mode"],
            "size_bytes": size_b,
            "size_mb": round(size_b / (1024 * 1024), 2),
            "skipped_reason": "symlink-below-home" if symlink_bad else guarded_by,
        })
    return rows


def clean_dev_caches(
    *,
    dry_run: bool = False,
    home_dir: Optional[Path] = None,
    run_cmd: Callable[[list[str], int], tuple[int, str, str]] = _default_run_cmd,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
) -> dict[str, Any]:
    """Clean exact-root developer caches using tool-native commands and fail-closed guards."""
    home = home_dir or Path.home()
    ps_lines = _ps_command_lines(run_cmd)
    cleaned: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[str] = []
    reclaimed_bytes = 0

    for spec in DEV_CACHE_CATALOG:
        rel = spec.get("rel_path")
        mode = str(spec["mode"])
        markers = spec.get("guard_markers") or ()
        cmd = list(spec.get("cmd") or [])

        if rel is not None:
            target = home / rel
            if not target.exists() and not target.is_symlink():
                continue
            if has_symlink_below_home(target, home):
                skipped.append({"id": spec["id"], "reason": "symlink-below-home"})
                continue
            size_before = _dir_size_bytes_nosymlink(target)
        else:
            target = None
            size_before = 0

        if ps_lines is None:
            skipped.append({"id": spec["id"], "reason": "process-list-unavailable"})
            continue
        hit_marker = next((m for m in markers if any(m in ln for ln in ps_lines)), None)
        if hit_marker:
            skipped.append({"id": spec["id"], "reason": f"active:{hit_marker}"})
            continue

        if dry_run:
            cleaned.append({
                "id": spec["id"], "mode": mode,
                "size_bytes": size_before, "dry_run": True,
            })
            reclaimed_bytes += size_before
            continue

        if mode in ("tool", "tool_only"):
            tool_path = which_fn(cmd[0]) if cmd else None
            if tool_path:
                rc, _, err = run_cmd([tool_path, *cmd[1:]], 180)
                if rc == 0:
                    after = _dir_size_bytes_nosymlink(target) if target is not None else 0
                    freed = max(0, size_before - after)
                    reclaimed_bytes += freed
                    cleaned.append({"id": spec["id"], "mode": "tool", "size_bytes": freed})
                else:
                    errors.append(f"{spec['id']}: {err.strip()[:120] or f'rc={rc}'}")
                continue
            if mode == "tool_only":
                missing_name = cmd[0] if cmd else ""
                skipped.append({"id": spec["id"], "reason": f"missing-tool:{missing_name}"})
                continue

        # Final TOCTOU lstat re-check right before unlink.
        if target is not None:
            if has_symlink_below_home(target, home):
                skipped.append({"id": spec["id"], "reason": "symlink-race"})
                continue
            try:
                shutil.rmtree(target)
                reclaimed_bytes += size_before
                cleaned.append({"id": spec["id"], "mode": "unlink", "size_bytes": size_before})
            except OSError as exc:
                errors.append(f"{spec['id']}: {exc}")

    return {
        "cleaned": cleaned,
        "skipped": skipped,
        "errors": errors,
        "reclaimed_bytes": reclaimed_bytes,
    }


def _severity_for(used_pct: float, settings: dict[str, Any]) -> str:
    if used_pct >= settings["critical_pct"]:
        return "critical"
    if used_pct >= settings["warn_pct"]:
        return "warn"
    return "ok"


def collect_status(
    *,
    settings_path: Optional[Path] = None,
    receipt_path: Optional[Path] = None,
    cache_dir: Optional[Path] = None,
    run_cmd: Callable[[list[str], int], tuple[int, str, str]] = _default_run_cmd,
    disk_usage_fn: Callable[[str], Optional[dict[str, Any]]] = _default_disk_usage,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict[str, Any]:
    """Return read-only live host disk hygiene posture and last sweep receipt."""
    now = now_fn()
    settings = load_settings(settings_path)
    mounts = _collect_mounts(disk_usage_fn)
    root = mounts.get("/") or {}
    active_builds = detect_active_builds(run_cmd)
    running_ids, running_names = _running_image_refs(run_cmd)
    orphans, total_storage, ps_err = _find_orphan_buildah_containers(
        now=now,
        min_age_hours=settings["orphan_buildah_hours"],
        run_cmd=run_cmd,
    )
    stale_tags, dangling_count, img_err = _find_prunable_tags(
        now=now,
        min_age_hours=settings["orphan_buildah_hours"],
        keep_rollbacks=settings["keep_rollbacks"],
        running_ids=running_ids,
        running_names=running_names,
        run_cmd=run_cmd,
    )
    stale_veil = _find_stale_veil_dirs(
        cache_dir=cache_dir or Path("/var/cache"),
        now_ts=now.timestamp(),
        min_age_hours=settings["orphan_buildah_hours"],
    )
    dev_caches = scan_dev_caches(run_cmd=run_cmd)
    last_receipt = _read_json_dict(receipt_path or hygiene_receipt_path())
    root_pct = float(root.get("used_pct", 0.0))
    severity = _severity_for(root_pct, settings) if root else "unknown"
    errors = [e for e in (ps_err, img_err) if e]
    return {
        "ok": severity != "critical",
        "severity": severity,
        "checked_at": now.isoformat(),
        "settings": settings,
        "settings_path": str(settings_path or hygiene_settings_path()),
        "mounts": mounts,
        "root": root,
        "active_builds": active_builds,
        "candidates": {
            "buildah_storage_total": total_storage,
            "buildah_orphans_eligible": len(orphans),
            "dangling_images": dangling_count,
            "stale_tags_eligible": len(stale_tags),
            "stale_veil_dirs_eligible": len(stale_veil),
            "dev_caches": dev_caches,
            "dev_caches_total_mb": round(
                sum(c["size_bytes"] for c in dev_caches) / (1024 * 1024), 2
            ),
        },
        "errors": errors,
        "last_sweep": last_receipt or None,
    }


def _run_podman_rm_batches(
    cids: list[str],
    run_cmd: Callable[[list[str], int], tuple[int, str, str]],
) -> tuple[int, list[str]]:
    """Remove containers in batches of 20 with per-ID fallback on dependent-child errors."""
    removed = 0
    failed: list[str] = []
    batch_size = 20
    for idx in range(0, len(cids), batch_size):
        batch = cids[idx:idx + batch_size]
        rc, _, _ = run_cmd(["podman", "rm", "-f", *batch], 60)
        if rc == 0:
            removed += len(batch)
            continue
        for cid in batch:
            irc, _, ierr = run_cmd(["podman", "rm", "-f", cid], 20)
            if irc == 0:
                removed += 1
            else:
                failed.append(f"{cid}: {ierr.strip()[:120]}")
    return removed, failed


def run_sweep(
    *,
    dry_run: bool = False,
    force: bool = False,
    settings_path: Optional[Path] = None,
    receipt_path: Optional[Path] = None,
    cache_dir: Optional[Path] = None,
    tmp_dir: Optional[Path] = None,
    run_cmd: Callable[[list[str], int], tuple[int, str, str]] = _default_run_cmd,
    disk_usage_fn: Callable[[str], Optional[dict[str, Any]]] = _default_disk_usage,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict[str, Any]:
    """Execute a deterministic, build-safe host disk hygiene sweep.

    Returns a receipt dictionary including ``http_status`` (``200`` when healthy or
    disabled; ``503`` fail-closed when root ``/`` remains ``>= critical_pct`` after
    sweeping; ``409`` if another sweep is already running).
    """
    if not _SWEEP_LOCK.acquire(blocking=False):
        return {
            "ok": False,
            "http_status": 409,
            "error": "sweep_already_running",
            "exit_code": 1,
        }
    try:
        started = now_fn()
        settings = load_settings(settings_path)
        root_before = disk_usage_fn("/") or {}

        if not settings["enabled"] and not force:
            return {
                "ok": True,
                "http_status": 200,
                "skipped": "disabled",
                "dry_run": dry_run,
                "started_at": started.isoformat(),
                "finished_at": now_fn().isoformat(),
                "settings": settings,
                "root_before": root_before,
                "root_after": root_before,
                "exit_code": 0,
            }

        active_builds = detect_active_builds(run_cmd)
        veil_build_active = any(_VEIL_BUILD_RE.search(line) for line in active_builds)
        running_ids, running_names = _running_image_refs(run_cmd)

        errors: list[str] = []
        actions: dict[str, Any] = {
            "buildah_orphans_found": 0,
            "buildah_orphans_removed": 0,
            "buildah_tmp_found": 0,
            "buildah_tmp_removed": 0,
            "stale_tags_found": 0,
            "stale_tags_removed": 0,
            "dangling_prune_ran": False,
            "dangling_prune_summary": "",
            "unused_image_prune_ran": False,
            "unused_image_prune_summary": "",
            "veil_dirs_found": 0,
            "veil_dirs_removed": 0,
            "worktree_prune_ran": False,
        }

        # 1. Reap orphaned Buildah Storage working containers strictly older than threshold.
        orphans, _total_storage, ps_err = _find_orphan_buildah_containers(
            now=started,
            min_age_hours=settings["orphan_buildah_hours"],
            run_cmd=run_cmd,
        )
        if ps_err:
            errors.append(ps_err)
        actions["buildah_orphans_found"] = len(orphans)
        if orphans and not dry_run:
            removed, rm_errors = _run_podman_rm_batches([o["id"] for o in orphans], run_cmd)
            actions["buildah_orphans_removed"] = removed
            errors.extend(rm_errors[:10])

        # 1b. Reap abandoned /var/tmp/buildah* & libpod_builder* temp directories when no build is active.
        if not active_builds:
            stale_tmp = _find_stale_buildah_tmp_dirs(
                tmp_dir=tmp_dir or Path("/var/tmp"),
                now_ts=started.timestamp(),
                min_age_hours=settings["orphan_buildah_hours"],
            )
            actions["buildah_tmp_found"] = len(stale_tmp)
            if stale_tmp and not dry_run:
                removed_tmp = 0
                for dpath in stale_tmp:
                    try:
                        shutil.rmtree(dpath)
                        removed_tmp += 1
                    except OSError as exc:
                        errors.append(f"rmtree {dpath}: {exc}")
                actions["buildah_tmp_removed"] = removed_tmp
        else:
            actions["buildah_tmp_skipped"] = "active_build"

        # 2. Trim stale :staging-* tags and excess :rollback-* tags (keeping newest N).
        stale_tags, _dangling_before, img_err = _find_prunable_tags(
            now=started,
            min_age_hours=settings["orphan_buildah_hours"],
            keep_rollbacks=settings["keep_rollbacks"],
            running_ids=running_ids,
            running_names=running_names,
            run_cmd=run_cmd,
        )
        if img_err:
            errors.append(img_err)
        actions["stale_tags_found"] = len(stale_tags)
        if stale_tags and not dry_run:
            untagged = 0
            for item in stale_tags:
                rc, _, rerr = run_cmd(["podman", "rmi", item["ref"]], 30)
                if rc == 0:
                    untagged += 1
                else:
                    errors.append(f"rmi {item['ref']}: {rerr.strip()[:120]}")
            actions["stale_tags_removed"] = untagged

        # 3. Prune unpinned dangling <none>:<none> layers strictly older than prune_dangling_hours.
        if not dry_run:
            until_arg = f"until={settings['prune_dangling_hours']}h"
            rc, pout, perr = run_cmd(["podman", "image", "prune", "-f", "--filter", until_arg], 120)
            actions["dangling_prune_ran"] = rc == 0
            if rc == 0:
                lines = [ln.strip() for ln in pout.splitlines() if ln.strip()]
                actions["dangling_prune_summary"] = lines[-1][:200] if lines else "pruned"
            else:
                errors.append(f"podman image prune failed: {perr.strip()[:160]}")

            # 3b. Under disk pressure (>= warn_pct) with no active builds, also prune
            #     unreferenced tagged images older than max(6, prune_dangling_hours)h.
            #     Never touches images referenced by any running/stopped container.
            if not active_builds and float(root_before.get("used_pct", 0.0)) >= settings["warn_pct"]:
                unused_hours = max(6, int(settings["prune_dangling_hours"]))
                rc_u, pout_u, perr_u = run_cmd(
                    ["podman", "image", "prune", "-af", "--filter", f"until={unused_hours}h"],
                    180,
                )
                actions["unused_image_prune_ran"] = rc_u == 0
                if rc_u == 0:
                    ulines = [ln.strip() for ln in pout_u.splitlines() if ln.strip()]
                    actions["unused_image_prune_summary"] = ulines[-1][:200] if ulines else "pruned"
                else:
                    errors.append(f"podman unused image prune failed: {perr_u.strip()[:160]}")

        # 4. Clean stale /var/cache/veil-build-* staging directories when no Veil build is running.
        if settings["clean_veil_staging"] and not veil_build_active:
            stale_veil = _find_stale_veil_dirs(
                cache_dir=cache_dir or Path("/var/cache"),
                now_ts=started.timestamp(),
                min_age_hours=settings["orphan_buildah_hours"],
            )
            actions["veil_dirs_found"] = len(stale_veil)
            if stale_veil and not dry_run:
                removed_dirs = 0
                for dpath in stale_veil:
                    try:
                        shutil.rmtree(dpath)
                        removed_dirs += 1
                    except OSError as exc:
                        errors.append(f"rmtree {dpath}: {exc}")
                actions["veil_dirs_removed"] = removed_dirs
        elif veil_build_active:
            actions["veil_dirs_skipped"] = "active_veil_build"

        # 5. Optional safe worktree metadata prune on explicit Linux-native repos only
        #    (never touches /var/mnt/* 9p DrvFS and never deletes dirty worktrees).
        if settings["worktree_prune"] and not dry_run:
            raw_repos = (os.environ.get("AW_HYGIENE_REPOS") or "").strip()
            repos = [p.strip() for p in raw_repos.split(os.pathsep) if p.strip()]
            pruned_repos = 0
            for repo in repos:
                if repo.startswith("/var/mnt/") or repo.startswith("/mnt/"):
                    continue
                if not Path(repo, ".git").exists():
                    continue
                rc, _, _ = run_cmd(["git", "-C", repo, "worktree", "prune"], 20)
                if rc == 0:
                    pruned_repos += 1
            actions["worktree_prune_ran"] = pruned_repos > 0
            actions["worktree_repos_pruned"] = pruned_repos

        # 6. Optional opt-in Linux dev-tool cache cleanup (tool-native + fail-closed guards).
        if settings.get("clean_dev_caches"):
            dev_res = clean_dev_caches(dry_run=dry_run, run_cmd=run_cmd)
            actions["dev_caches_cleaned"] = len(dev_res["cleaned"])
            actions["dev_caches_skipped"] = dev_res["skipped"]
            actions["dev_caches_reclaimed_bytes"] = dev_res["reclaimed_bytes"]
            errors.extend(dev_res["errors"][:10])

        finished = now_fn()
        root_after = disk_usage_fn("/") or root_before
        before_free = int(root_before.get("free_bytes", 0))
        after_free = int(root_after.get("free_bytes", 0))
        reclaimed_bytes = max(0, after_free - before_free)
        root_pct = float(root_after.get("used_pct", 0.0))
        severity = _severity_for(root_pct, settings) if root_after else "unknown"
        ok = severity != "critical"
        http_status = 200 if ok else 503

        receipt: dict[str, Any] = {
            "ok": ok,
            "http_status": http_status,
            "severity": severity,
            "dry_run": dry_run,
            "started_at": started.isoformat(),
            "finished_at": finished.isoformat(),
            "duration_s": round(max(0.0, (finished - started).total_seconds()), 2),
            "active_builds": active_builds,
            "settings": settings,
            "root_before": root_before,
            "root_after": root_after,
            "reclaimed_bytes": reclaimed_bytes,
            "reclaimed_gb": round(reclaimed_bytes / (1024 ** 3), 2),
            "actions": actions,
            "errors": errors,
            "exit_code": 0 if ok else 1,
        }
        if not ok:
            receipt["alert"] = (
                f"Root filesystem '/' remains at {root_pct:.1f}% "
                f"(>= critical_pct {settings['critical_pct']}%) after hygiene sweep; "
                f"free={root_after.get('free_gb', '?')} GB."
            )

        if not dry_run:
            try:
                _atomic_write_json(receipt_path or hygiene_receipt_path(), receipt)
            except OSError as exc:
                log.warning("host_hygiene: failed to write receipt: %s", exc)
        return receipt
    finally:
        _SWEEP_LOCK.release()


def mount(
    app: Any,
    auth: Any,
    require_owner: Any,
    *,
    settings_path: Optional[Path] = None,
    receipt_path: Optional[Path] = None,
    cache_dir: Optional[Path] = None,
    run_cmd: Callable[[list[str], int], tuple[int, str, str]] = _default_run_cmd,
    disk_usage_fn: Callable[[str], Optional[dict[str, Any]]] = _default_disk_usage,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> None:
    """Register ``/ops/hygiene/{status,settings,sweep}`` onto the harness daemon FastAPI app."""
    from fastapi import Body, Depends, HTTPException
    from fastapi.responses import JSONResponse

    @app.get("/ops/hygiene/status", dependencies=[Depends(auth)])
    async def hygiene_status() -> dict[str, Any]:
        return await asyncio.to_thread(
            collect_status,
            settings_path=settings_path,
            receipt_path=receipt_path,
            cache_dir=cache_dir,
            run_cmd=run_cmd,
            disk_usage_fn=disk_usage_fn,
            now_fn=now_fn,
        )

    @app.get("/ops/hygiene/settings", dependencies=[Depends(auth)])
    def hygiene_get_settings() -> dict[str, Any]:
        return {
            "ok": True,
            "settings": load_settings(settings_path),
            "path": str(settings_path or hygiene_settings_path()),
        }

    @app.put("/ops/hygiene/settings", dependencies=[Depends(require_owner)])
    def hygiene_put_settings(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            saved = save_settings(body, settings_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "settings": saved,
            "path": str(settings_path or hygiene_settings_path()),
        }

    @app.post("/ops/hygiene/sweep", dependencies=[Depends(require_owner)])
    async def hygiene_sweep(body: Optional[dict[str, Any]] = Body(default=None)) -> JSONResponse:
        payload = body if isinstance(body, dict) else {}
        dry_run = bool(payload.get("dry_run", False))
        force = bool(payload.get("force", False))
        result = await asyncio.to_thread(
            run_sweep,
            dry_run=dry_run,
            force=force,
            settings_path=settings_path,
            receipt_path=receipt_path,
            cache_dir=cache_dir,
            run_cmd=run_cmd,
            disk_usage_fn=disk_usage_fn,
            now_fn=now_fn,
        )
        return JSONResponse(content=result, status_code=int(result.get("http_status", 200)))
