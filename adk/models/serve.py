"""Where model files live, and how `adk models use` serves one.

THE LAYOUT IS THE BONSAI INSTALLER'S, not a new one. ``install-bonsai.sh`` puts
``bin/llama-server`` and ``models/*.gguf`` under ``~/.aitherium/bonsai``;
``install-bonsai.ps1`` uses ``%LOCALAPPDATA%\\Aitherium\\bonsai``. Both record the server
they started in ``server.pid`` as ``"<pid> <port>"``, serve chat on 127.0.0.1:8080 under
the alias ``bonsai-selfhost``, and point adk at it with ``adk backend set vllm``. ``adk
models pull`` writes into that ``models/`` and ``adk models use`` restarts that server on
a different GGUF with the installer's own arguments, so the browser dock, the installer
and adk keep agreeing about one server.

AN EMBEDDER IS NOT A CHAT MODEL. It is served separately (``--embedding``, its own port
and pid file) and only the embedding endpoint is configured; the chat backend is left
exactly as it was.

LOOPBACK ONLY, as the installer: 0.0.0.0 would publish an unauthenticated inference
server to the whole network.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import warnings
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

CHAT_PORT = 8080
CHAT_ALIAS = "bonsai-selfhost"
DEFAULT_AITHER_MODEL = "aitherbits-4b-v3-omni"
DEFAULT_KV_QUANT = "fp16"
DEFAULT_OMNI_CTX = 131072
AWZEAL_CORE_REPO_URL = "https://github.com/Aitherium/awzeal-core"
#: Pinned awzeal-core v1.8.0 commit carrying binding tool_choice & response_format
#: JSON Schema constrained decoding, Prefix-KV pool eviction on -103, deterministic FP32
#: prefill, streamed [ARGS] / unoffered tool filtering, and prebuilt Windows x64 DLLs.
AWZEAL_CORE_RELEASE_TAG = "v1.8.0"
AWZEAL_CORE_PINNED_COMMIT = "1038a38433a2a44026702bee2964f071409becd0"
AWZEAL_CORE_BUILD_STAMP = ".awzeal_built_commit"
AWZEAL_CORE_DEFAULT_CTX = 8192
_AWZEAL_ID_PREFIXES = (
    "aithercore-",
    "aitherbits-",
    "aitherzeal-",
    "aithergale-",
    "aitherapex-",
)
_AWZEAL_STRICT_MARKERS = ("hadamard", "ptq2_a32", "mote")
#: The port ``adk.embeddings`` probes on this machine in the aither-code-embed space.
EMBED_PORT = 8229
#: Single loopback port for unified ``--omni`` serving (replaces the dual-PID 8080 + 8229 split).
OMNI_PORT = CHAT_PORT
Say = Callable[[str], None]


class ServeError(RuntimeError):
    """The model could not be served; the message says what to do."""


def install_root() -> Path:
    """The Bonsai installer's directory on this OS (``AITHER_BONSAI_ROOT`` overrides)."""
    override = os.environ.get("AITHER_BONSAI_ROOT", "").strip()
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Aitherium" / "bonsai"
    return Path.home() / ".aitherium" / "bonsai"


def models_dir(root: Optional[Path] = None) -> Path:
    return (root or install_root()) / "models"


def model_search_dirs(root: Optional[Path] = None) -> List[Path]:
    """Candidate model weight directories checked during GGUF auto-discovery."""
    from . import catalogue

    dirs: List[Path] = []
    if root is not None:
        dirs.append(models_dir(root))
    for d in catalogue.default_model_dirs():
        if d not in dirs:
            dirs.append(d)
    default_d = models_dir(None)
    if default_d not in dirs:
        dirs.append(default_d)
    return dirs


def find_model_file(
    filename_or_id: str,
    *,
    root: Optional[Path] = None,
    extra_dirs: Optional[List[Path]] = None,
) -> Optional[Path]:
    """Locate a local GGUF across awnix, ``~/.aither/models``, ``/models``, and *root*."""
    cand_dirs: List[Path] = []
    for d in (extra_dirs or []):
        p = Path(d).expanduser()
        if p not in cand_dirs:
            cand_dirs.append(p)
    for d in model_search_dirs(root):
        if d not in cand_dirs:
            cand_dirs.append(d)
    name = str(filename_or_id or "").strip()
    if not name:
        return None
    direct = Path(name).expanduser()
    if direct.is_file():
        return direct
    for d in cand_dirs:
        hit = d / name
        if hit.is_file():
            return hit
        if d.is_dir():
            for match in sorted(d.rglob(name)):
                if match.is_file():
                    return match
    return None


def _server_binary_names() -> Tuple[str, ...]:
    """Candidate executable names for ``llama-server`` on this OS."""
    if sys.platform == "win32":
        return ("llama-server.exe", "llama-server")
    return ("llama-server",)


def _find_server_in_dir(base: Path, names: Tuple[str, ...]) -> Optional[Path]:
    """Search one candidate root for ``llama-server`` in ``bin/``, root, or ``prism-*``."""
    for nm in names:
        for direct in (base / "bin" / nm, base / nm):
            if direct.is_file():
                return direct
    for nm in names:
        for pattern in (
            f"prism-*/llama-prism-*/{nm}",
            f"prism-*/{nm}",
            f"*/{nm}",
        ):
            hits = sorted(base.glob(pattern), reverse=True)
            for hit in hits:
                if hit.is_file():
                    return hit
    return None


def server_binary(
    root: Optional[Path] = None,
    *,
    search_fallbacks: Optional[bool] = None,
) -> Path:
    """Locate ``llama-server`` across *root*, Bonsai/llama.cpp install dirs, and ``PATH``.

    Checks ``root`` (or :func:`install_root`) first, then falls back through
    ``~/.aither/bonsai``, ``~/.aitherium/bonsai``, ``~/.aither/llamacpp``, and
    ``shutil.which("llama-server")`` when *search_fallbacks* is enabled (default:
    True whenever *root* is None and ``AITHER_BONSAI_ROOT`` is not isolating the path).
    Supports both ``llama-server.exe`` and ``llama-server`` on Windows.
    """
    names = _server_binary_names()
    primary_name = names[0]
    base = root or install_root()
    primary = base / "bin" / primary_name

    found = _find_server_in_dir(base, names)
    if found is not None:
        return found

    if search_fallbacks is None:
        search_fallbacks = root is None and not os.environ.get("AITHER_BONSAI_ROOT", "").strip()

    if search_fallbacks:
        home = Path.home()
        fallback_roots = [
            home / ".aither" / "bonsai",
            home / ".aitherium" / "bonsai",
            home / ".aither" / "llamacpp",
        ]
        if sys.platform == "win32":
            local_app = os.environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
            fallback_roots.append(Path(local_app) / "Aitherium" / "bonsai")
        seen = {str(base)}
        for cand in fallback_roots:
            key = str(cand)
            if key in seen:
                continue
            seen.add(key)
            hit = _find_server_in_dir(cand, names)
            if hit is not None:
                return hit
        for nm in names:
            which_hit = shutil.which(nm)
            if which_hit:
                p = Path(which_hit)
                if p.is_file():
                    return p
    return primary


def server_args(model: Dict[str, Any], gguf: Path, port: int) -> List[str]:
    """llama-server arguments for this model.

    Chat models get the installer's exact string (``--reasoning-budget 2048`` is not
    optional: without it the thinking block never closes and ``content`` comes back
    empty). ``-ngl 99`` is always passed; a CPU build ignores it.
    """
    base = ["--model", str(gguf), "--host", "127.0.0.1", "--port", str(port)]
    if model.get("role") == "embedding":
        return base + ["--embedding", "--alias", str(model["id"]), "-ngl", "99"]
    return base + ["--ctx-size", "16384", "--reasoning-budget", "2048",
                   "--alias", CHAT_ALIAS, "-fa", "on",
                   "--temp", "1.0", "--top-p", "0.95", "--top-k", "20", "-ngl", "99"]


def _pidfile(root: Path, role: str) -> Path:
    return root / ("embed.pid" if role == "embedding" else "server.pid")


def _answers(port: int, path: str = "/health", timeout: float = 2.0) -> bool:
    """Is anything answering HTTP on 127.0.0.1:port?"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True  # a 404/503 is still somebody listening
    except (urllib.error.URLError, OSError):
        return False


def _healthy(port: int) -> bool:
    """/health answers 200. llama-server answers 503 while the model is still loading."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3):
            return True
    except (urllib.error.URLError, OSError):
        return False


def _terminate_pid(pid: int) -> bool:
    """Terminate a recorded server PID across POSIX and Windows (R7)."""
    if sys.platform == "win32":
        res = subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        return res.returncode == 0
    import signal

    os.kill(pid, signal.SIGTERM)
    return True


def _pid_is_ours(pid: int, root: Path, recorded_cmd: str = "") -> bool:
    """True when ``pid`` belongs to a server started by ``adk models use`` (R7)."""
    from adk.home.bonsai2 import _cmdline

    ours = str(server_binary(root)).replace("\\", "/").lower()
    cmdline = _cmdline(pid).replace("\\", "/").lower()
    markers = (
        "llama-server",
        "awzeal_serve.py",
        "awzeal_qwen4_v2_serve.py",
        "awzeal_superintelligence_serve.py",
        ours,
    )
    if cmdline:
        return any(m and m in cmdline for m in markers)
    if sys.platform == "win32":
        # Windows lacks /proc; check tasklist for the recorded PID and verify it is
        # llama-server.exe or python.exe (or matches our recorded binary marker).
        try:
            tl = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
            out = (tl.stdout or "").lower()
            if str(pid) in out and (
                "llama-server" in out
                or "python" in out
                or "awzeal" in out
                or (recorded_cmd and recorded_cmd.lower() in out)
            ):
                return True
        except OSError as exc:
            logger.debug("tasklist probe for pid %d failed: %s", pid, exc)
    return False


def stop_ours(root: Path, role: str, say: Say) -> bool:
    """Stop the server the pid file records, only if it still runs OUR binary (R7).

    A reused pid, or anyone else's server, is left alone. Returns True if a server
    was stopped.
    """
    pidfile = _pidfile(root, role)
    try:
        parts = pidfile.read_text(encoding="utf-8").split()
        pid = int(parts[0])
        recorded_cmd = parts[2] if len(parts) > 2 else ""
    except (OSError, ValueError, IndexError):
        return False
    stopped = False
    if _pid_is_ours(pid, root, recorded_cmd):
        try:
            _terminate_pid(pid)
            stopped = True
            say(f"  stopped the previous server (pid {pid})")
        except OSError as exc:
            say(f"  could not stop the previous server (pid {pid}): {exc}")
    pidfile.unlink(missing_ok=True)
    return stopped


def stop_all_ours(root: Optional[Path] = None, say: Say = print) -> int:
    """Stop any running chat/embedding servers recorded by ``adk models use`` (R7)."""
    target = root or install_root()
    count = 0
    for role in ("chat", "embedding"):
        if stop_ours(target, role, say):
            count += 1
    return count


def default_cpu_threads() -> int:
    """Auto-size CPU threads to available cores (N49; never oversubscribe 4-core CPUs)."""
    env_raw = os.environ.get("AWZEAL_THREADS", "").strip()
    if env_raw:
        try:
            val = int(env_raw)
            if val > 0:
                return max(1, min(val, 64))
        except ValueError as exc:
            logger.debug("ignoring invalid AWZEAL_THREADS=%r: %s", env_raw, exc)
    avail = 0
    if hasattr(os, "sched_getaffinity"):
        try:
            avail = len(os.sched_getaffinity(0))
        except OSError:
            avail = 0
    if avail <= 0:
        avail = int(os.cpu_count() or 1)
    return max(1, min(avail, 8))


def has_nvidia_gpu() -> bool:
    """True when an NVIDIA GPU is present and reachable via nvidia-smi."""
    if os.environ.get("AWZEAL_CPU_ONLY", "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    exe = shutil.which("nvidia-smi")
    if not exe:
        return False
    try:
        r = subprocess.run(
            [exe, "-L"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return r.returncode == 0 and "GPU" in (r.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return False


def is_qwen4_v2_model(model: Dict[str, Any], gguf: Optional[Path] = None) -> bool:
    """True when ``model`` requires the MoTE ``awzeal_qwen4_v2_serve.py`` server (R4)."""
    runtime = str(model.get("runtime") or "").strip().lower()
    if runtime == "awzeal-qwen4-v2":
        return True
    mid = str(model.get("id") or "").strip().lower()
    fname = (gguf.name if gguf is not None else str(model.get("file") or "")).lower()
    blob = f"{mid} {fname}"
    return "aitherzeal-35b" in blob or "qwen4-35b" in blob or "mote" in blob


def sync_tui_config(model_alias: str, inference_url: str) -> None:
    """Keep ~/.aither/tui/config.yaml aligned with ``adk models use`` (N54)."""
    aither_home = Path(os.environ.get("AITHER_HOME") or str(Path.home() / ".aither")).expanduser()
    tui_cfg = aither_home / "tui" / "config.yaml"
    if not tui_cfg.parent.is_dir():
        return
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        return
    data: Dict[str, Any] = {}
    if tui_cfg.is_file():
        try:
            loaded = yaml.safe_load(tui_cfg.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            return
    model_sec = data.get("model")
    if not isinstance(model_sec, dict):
        model_sec = {}
        data["model"] = model_sec
    model_sec["default"] = model_alias
    model_sec["provider"] = "custom"
    model_sec["base_url"] = inference_url
    try:
        tui_cfg.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    except OSError as exc:
        logger.debug("could not sync TUI config %s: %s", tui_cfg, exc)


def requires_awzeal_core(
    model: Dict[str, Any],
    gguf: Optional[Path] = None,
) -> bool:
    """True when ``model`` requires the native ``awzeal-core`` engine, never ``llama-server``.

    Hadamard / ggml type-145 / mixed-precision / MoTE weights (``aithercore-*``,
    ``aitherbits-*``, ``aitherzeal-*``, ``aithergale-*``, ``aitherapex-*``, and
    non-Prism ``PTQ1_0`` builds) crash stock/Bonsai ``llama-server`` with
    ``invalid ggml type 145`` or emit garbled output.
    """
    role = str(model.get("role") or "chat").strip().lower()
    if role != "chat":
        return False
    runtime = str(model.get("runtime") or "").strip().lower()
    if runtime.startswith("awzeal"):
        return True
    mid = str(model.get("id") or "").strip().lower()
    if mid.startswith(_AWZEAL_ID_PREFIXES):
        return True
    fname = (gguf.name if gguf is not None else str(model.get("file") or "")).lower()
    quant = str(model.get("quant") or "").lower()
    blob = f"{mid} {fname} {quant}"
    if any(marker in blob for marker in _AWZEAL_STRICT_MARKERS):
        return True
    if (
        "ptq1_0" in blob
        and runtime != "prism-llama.cpp"
        and not mid.startswith("bonsai2-")
    ):
        return True
    return False


def awzeal_core_build_instructions(target_dir: Optional[Path] = None) -> str:
    """Exact build instructions for the native ``awzeal-core`` engine (POSIX & Windows)."""
    if sys.platform == "win32":
        dest = "%USERPROFILE%\\.aither\\awzeal-core" if target_dir is None else str(target_dir)
        return (
            f"  git clone --depth 1 {AWZEAL_CORE_REPO_URL} {dest}\n"
            f"  powershell -ExecutionPolicy Bypass -File {dest}\\tools\\build_windows.ps1"
        )
    dest = "~/.aither/awzeal-core" if target_dir is None else str(target_dir)
    return (
        f"  git clone --depth 1 {AWZEAL_CORE_REPO_URL} {dest}\n"
        f"  make -C {dest} cpu"
    )


def awzeal_core_search_dirs(core_dir: Optional[Path] = None) -> List[Path]:
    """Candidate directories containing an ``awzeal-core`` checkout/build."""
    raw: List[Path] = []
    if core_dir is not None:
        raw.append(Path(core_dir).expanduser())
    env_dir = os.environ.get("AITHER_AWZEAL_CORE_DIR", "").strip()
    if env_dir:
        raw.append(Path(env_dir).expanduser())
    home = Path.home()
    raw.append(home / ".aither" / "awzeal-core")
    raw.append(home / "awzeal-core")
    out: List[Path] = []
    seen: set[str] = set()
    for d in raw:
        key = str(d)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _awzeal_build_subdirs(base: Path) -> Tuple[Path, ...]:
    """Build directories where Linux/macOS (build/) and Windows (build-win/) write libs (R2)."""
    if sys.platform == "win32":
        return (base / "build-win", base / "build", base)
    return (base / "build", base / "build-win", base)


def find_awzeal_core(
    core_dir: Optional[Path] = None,
) -> Optional[Tuple[Path, Path]]:
    """Locate ``(awzeal_serve.py, libawzeal_bonsai.{so,dylib,dll})`` if already built (R2)."""
    lib_names = (
        (
            "libawzeal_bonsai.dll", "awzeal_bonsai.dll",
            "libawzeal_bonsai.so", "libawzeal_bonsai.dylib",
        )
        if sys.platform == "win32"
        else (
            "libawzeal_bonsai.so", "libawzeal_bonsai.dylib",
            "libawzeal_bonsai.dll", "awzeal_bonsai.dll",
        )
    )
    for base in awzeal_core_search_dirs(core_dir):
        serve_candidates = (
            base / "python" / "awzeal_serve.py",
            base / "awzeal_serve.py",
        )
        serve_script = next((p for p in serve_candidates if p.is_file()), None)
        if serve_script is None:
            continue
        for bdir in _awzeal_build_subdirs(base):
            lib_path = next((bdir / name for name in lib_names if (bdir / name).is_file()), None)
            if lib_path is not None:
                return serve_script, lib_path
    return None


def find_awzeal_cuda_lib(core_dir: Optional[Path] = None) -> Optional[Path]:
    """Locate ``libawzeal_cuda.{dll,so}`` in build-win/ or build/ (R2/R3)."""
    lib_names = (
        ("libawzeal_cuda.dll", "awzeal_cuda.dll", "libawzeal_cuda.so")
        if sys.platform == "win32"
        else ("libawzeal_cuda.so", "libawzeal_cuda.dll")
    )
    for base in awzeal_core_search_dirs(core_dir):
        for bdir in _awzeal_build_subdirs(base):
            for name in lib_names:
                cand = bdir / name
                if cand.is_file():
                    return cand
    return None


def find_awzeal_qwen4_v2(
    core_dir: Optional[Path] = None,
) -> Optional[Tuple[Path, Path]]:
    """Locate ``(awzeal_qwen4_v2_serve.py, libawzeal_qwen4_v2.{dll,so})`` for AitherZeal (R4)."""
    lib_names = (
        ("libawzeal_qwen4_v2.dll", "awzeal_qwen4_v2.dll", "libawzeal_qwen4_v2.so")
        if sys.platform == "win32"
        else ("libawzeal_qwen4_v2.so", "libawzeal_qwen4_v2.dll")
    )
    for base in awzeal_core_search_dirs(core_dir):
        serve_candidates = (
            base / "python" / "awzeal_qwen4_v2_serve.py",
            base / "awzeal_qwen4_v2_serve.py",
        )
        serve_script = next((p for p in serve_candidates if p.is_file()), None)
        if serve_script is None:
            continue
        for bdir in _awzeal_build_subdirs(base):
            lib_path = next((bdir / name for name in lib_names if (bdir / name).is_file()), None)
            if lib_path is not None:
                return serve_script, lib_path
    return None


def _awzeal_core_base_dir(serve_script: Path) -> Path:
    """Resolve the awzeal-core repo root from a discovered serve script path."""
    parent = serve_script.parent
    return parent.parent if parent.name == "python" else parent


def _sha_matches(installed: str, pinned: str) -> bool:
    """Return True when two git commit SHAs refer to the same commit."""
    a = (installed or "").strip().lower()
    b = (pinned or "").strip().lower()
    if len(a) < 7 or len(b) < 7:
        return False
    return a == b or a.startswith(b) or b.startswith(a)


def _is_hex_sha(value: str) -> bool:
    s = (value or "").strip().lower()
    return 7 <= len(s) <= 40 and all(ch in "0123456789abcdef" for ch in s)


def awzeal_core_installed_commit(base: Path) -> Optional[str]:
    """Return the installed git commit SHA for an ``awzeal-core`` checkout, or None."""
    if (base / ".git").exists():
        try:
            res = subprocess.run(
                ["git", "-C", str(base), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
            if res.returncode == 0:
                sha = (res.stdout or "").strip().lower()
                if _is_hex_sha(sha):
                    return sha
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("git rev-parse HEAD failed for %s: %s", base, exc)
    stamp = base / AWZEAL_CORE_BUILD_STAMP
    if stamp.is_file():
        try:
            sha = stamp.read_text(encoding="utf-8").strip().lower()
            if _is_hex_sha(sha):
                return sha
        except OSError as exc:
            logger.debug("reading %s failed: %s", stamp, exc)
    return None


def _awzeal_commit_is_ancestor(base: Path, ancestor: str) -> bool:
    """Return True when ``ancestor`` is already an ancestor of HEAD in ``base``."""
    if not (base / ".git").exists():
        return False
    try:
        res = subprocess.run(
            ["git", "-C", str(base), "merge-base", "--is-ancestor", ancestor, "HEAD"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("git merge-base check failed for %s: %s", base, exc)
        return False


def is_awzeal_core_stale(
    base: Path,
    *,
    pinned: str = AWZEAL_CORE_PINNED_COMMIT,
) -> Tuple[bool, Optional[str]]:
    """Detect whether an existing ``awzeal-core`` checkout/build predates ``pinned``.

    Returns ``(is_stale, installed_commit)``. Unmanaged non-git directories with no
    build stamp return ``(False, None)``. Checkouts whose HEAD already contains
    ``pinned`` as an ancestor are treated as up-to-date unless their build stamp
    indicates binaries were compiled from an older commit.
    """
    installed = awzeal_core_installed_commit(base)
    if installed is None:
        return False, None

    built_stamp = ""
    stamp_file = base / AWZEAL_CORE_BUILD_STAMP
    if stamp_file.is_file():
        try:
            raw = stamp_file.read_text(encoding="utf-8").strip().lower()
            if _is_hex_sha(raw):
                built_stamp = raw
        except OSError as exc:
            logger.debug("reading %s failed: %s", stamp_file, exc)

    if _sha_matches(installed, pinned):
        if built_stamp and not _sha_matches(built_stamp, pinned):
            return True, built_stamp
        return False, installed

    if _awzeal_commit_is_ancestor(base, pinned):
        if built_stamp and not (
            _sha_matches(built_stamp, installed) or _sha_matches(built_stamp, pinned)
        ):
            return True, built_stamp
        return False, installed

    return True, installed


def _awzeal_update_instructions(target: Path, pinned: str = AWZEAL_CORE_PINNED_COMMIT) -> str:
    if sys.platform == "win32":
        return (
            f"  git -C {target} fetch --depth 1 origin {pinned}\n"
            f"  git -C {target} checkout --detach {pinned}\n"
            f"  powershell -ExecutionPolicy Bypass -File {target}\\tools\\build_windows.ps1"
        )
    return (
        f"  git -C {target} fetch --depth 1 origin {pinned}\n"
        f"  git -C {target} checkout --detach {pinned}\n"
        f"  make -C {target} cpu"
    )


def _write_awzeal_build_stamp(target: Path, commit: str) -> None:
    try:
        (target / AWZEAL_CORE_BUILD_STAMP).write_text(f"{commit.strip()}\n", encoding="utf-8")
    except OSError as exc:
        logger.debug("could not write %s: %s", target / AWZEAL_CORE_BUILD_STAMP, exc)


def _download_prebuilt_windows_dlls(
    target: Path,
    *,
    release_tag: str = AWZEAL_CORE_RELEASE_TAG,
    say: Say = print,
    timeout: int = 180,
) -> bool:
    """Download and SHA-256 verify prebuilt Windows x64 DLLs from the pinned GitHub Release.

    Extracts ``*.dll`` directly into ``target / "build-win"`` so Windows workstations do not
    need local MinGW/MSVC/CUDA toolchains. Returns True on verified success, False to allow
    falling back to ``tools/build_windows.ps1``.
    """
    if sys.platform != "win32" or not release_tag:
        return False
    if os.environ.get("AITHER_OFFLINE", "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    _from_src = os.environ.get("AITHER_AWZEAL_BUILD_FROM_SOURCE", "").strip().lower()
    if _from_src in ("1", "true", "yes", "on"):
        return False

    zip_name = f"awzeal-win64-dlls-{release_tag}.zip"
    sums_name = f"awzeal-win64-dlls-{release_tag}.SHA256SUMS.txt"
    base_url = f"{AWZEAL_CORE_REPO_URL.rstrip('/')}/releases/download/{release_tag}"
    zip_url = f"{base_url}/{zip_name}"
    sums_url = f"{base_url}/{sums_name}"

    try:
        say(f"  downloading prebuilt Windows engine DLLs ({release_tag}) ...")
        req_sums = urllib.request.Request(sums_url, headers={"User-Agent": "awdk/4.2.23"})
        with urllib.request.urlopen(req_sums, timeout=30) as r:
            sums_text = r.read().decode("utf-8", errors="replace")
        expected_sha: Optional[str] = None
        for line in sums_text.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[-1].lstrip("*").endswith(zip_name):
                expected_sha = parts[0].strip().lower()
                break
        if not expected_sha or len(expected_sha) != 64:
            logger.warning("SHA256SUMS.txt for %s missing entry for %s", release_tag, zip_name)
            return False

        req_zip = urllib.request.Request(zip_url, headers={"User-Agent": "awdk/4.2.23"})
        with urllib.request.urlopen(req_zip, timeout=timeout) as r:
            zip_bytes = r.read()

        actual_sha = hashlib.sha256(zip_bytes).hexdigest().lower()
        if actual_sha != expected_sha:
            logger.warning(
                "SHA-256 mismatch for %s: expected %s got %s",
                zip_name,
                expected_sha[:16],
                actual_sha[:16],
            )
            return False

        out_dir = target / "build-win"
        out_dir.mkdir(parents=True, exist_ok=True)
        extracted = 0
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                fname = Path(info.filename).name
                if not fname.lower().endswith(".dll"):
                    continue
                dest = out_dir / fname
                tmp_dest = out_dir / f".{fname}.tmp"
                tmp_dest.write_bytes(zf.read(info))
                os.replace(tmp_dest, dest)
                extracted += 1
        if extracted == 0 or not (out_dir / "libawzeal_bonsai.dll").is_file():
            logger.warning("prebuilt archive %s contained no libawzeal_bonsai.dll", zip_name)
            return False
        say(f"  installed {extracted} verified Windows DLLs ({release_tag}) into {out_dir}")
        return True
    except (OSError, urllib.error.URLError, zipfile.BadZipFile, ValueError) as exc:
        logger.info(
            "prebuilt Windows DLL download unavailable (%s); falling back to source build", exc
        )
        return False


def _build_awzeal_core(
    target: Path,
    *,
    instructions: str,
    say: Say,
    pinned: str = AWZEAL_CORE_PINNED_COMMIT,
) -> None:
    """Compile the native awzeal-core CPU/Windows engine and record the built commit."""
    if sys.platform == "win32":
        if _sha_matches(pinned, AWZEAL_CORE_PINNED_COMMIT) and _download_prebuilt_windows_dlls(
            target, release_tag=AWZEAL_CORE_RELEASE_TAG, say=say
        ):
            built_sha = awzeal_core_installed_commit(target) or pinned
            _write_awzeal_build_stamp(target, built_sha)
            return
        ps_exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        build_ps1 = target / "tools" / "build_windows.ps1"
        if not build_ps1.is_file():
            raise ServeError(
                f"awzeal-core Windows build script not found at {build_ps1}.\n"
                f"{instructions}"
            )
        say(f"  building awzeal-core Windows engine in {target} (build_windows.ps1) ...")
        make_res = subprocess.run(
            [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(build_ps1)],
            cwd=str(target),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
            check=False,
        )
    else:
        say(f"  building awzeal-core CPU engine in {target} (make cpu) ...")
        make_res = subprocess.run(
            ["make", "-C", str(target), "cpu"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            check=False,
        )
    if make_res.returncode != 0:
        detail = (make_res.stderr or make_res.stdout or "").strip()
        raise ServeError(
            f"failed to build awzeal-core CPU engine "
            f"({detail or f'exit {make_res.returncode}'}).\n"
            "Build awzeal-core manually:\n"
            f"{instructions}"
        )
    built_sha = awzeal_core_installed_commit(target) or pinned
    _write_awzeal_build_stamp(target, built_sha)


def _check_awzeal_build_tools(*, needs_git: bool, instructions: str, reason: str) -> None:
    if sys.platform == "win32":
        missing_win: List[str] = []
        if needs_git and not shutil.which("git"):
            missing_win.append("git")
        if not (shutil.which("pwsh") or shutil.which("powershell")):
            missing_win.append("powershell")
        if missing_win:
            raise ServeError(
                f"{reason} and required tools are missing ({', '.join(missing_win)}). "
                "This model requires awzeal-core.\n"
                "Build awzeal-core manually:\n"
                f"{instructions}"
            )
    else:
        missing: List[str] = []
        if needs_git and not shutil.which("git"):
            missing.append("git")
        if not shutil.which("make"):
            missing.append("make")
        if not (shutil.which("gcc") or shutil.which("cc")):
            missing.append("gcc/cc")
        if missing:
            raise ServeError(
                f"{reason} and required build tools are missing ({', '.join(missing)}). "
                "This model requires awzeal-core and cannot run on stock/Bonsai llama-server.\n"
                "Install the missing tools and run:\n"
                f"{instructions}"
            )


def _update_stale_awzeal_core(
    target: Path,
    *,
    installed: str,
    pinned: str = AWZEAL_CORE_PINNED_COMMIT,
    say: Say = print,
    allow_rebuild: bool = True,
) -> None:
    """Upgrade a stale ``awzeal-core`` checkout to ``pinned`` or refuse silent carry-over."""
    update_cmds = _awzeal_update_instructions(target, pinned)
    stale_msg = (
        f"awzeal-core at {target} is stale (installed {installed[:10]}, "
        f"required {pinned[:10]})"
    )
    logger.warning(stale_msg)
    say(f"  {stale_msg}; updating ...")

    allow_stale = os.environ.get("AITHER_AWZEAL_ALLOW_STALE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    if allow_stale:
        override_msg = (
            f"{stale_msg}. Continuing with stale engine ONLY because "
            "AITHER_AWZEAL_ALLOW_STALE=1 is set."
        )
        logger.warning(override_msg)
        warnings.warn(override_msg, UserWarning, stacklevel=3)
        say(f"  WARNING: {override_msg}")
        return

    offline = os.environ.get("AITHER_OFFLINE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    if offline:
        raise ServeError(
            f"{stale_msg} and AITHER_OFFLINE=1 disables auto-update. Refusing to "
            "silently run an outdated engine.\n"
            "Update and rebuild awzeal-core manually:\n"
            f"{update_cmds}\n"
            "(Set AITHER_AWZEAL_ALLOW_STALE=1 only to explicitly override.)"
        )

    if not allow_rebuild:
        raise ServeError(
            f"{stale_msg}. Refusing to silently run an outdated engine.\n"
            "Update and rebuild awzeal-core manually:\n"
            f"{update_cmds}\n"
            "(Set AITHER_AWZEAL_ALLOW_STALE=1 only to explicitly override.)"
        )

    if not (target / ".git").exists():
        raise ServeError(
            f"{stale_msg}, and {target} is not a git checkout so auto-update cannot run. "
            "Refusing to silently run an outdated engine.\n"
            "Re-clone and rebuild awzeal-core:\n"
            f"{awzeal_core_build_instructions(target)}\n"
            "(Set AITHER_AWZEAL_ALLOW_STALE=1 only to explicitly override.)"
        )

    _check_awzeal_build_tools(
        needs_git=True,
        instructions=update_cmds,
        reason=f"{stale_msg} (refusing silent stale carry-over)",
    )

    fetch_res = subprocess.run(
        ["git", "-C", str(target), "fetch", "--depth", "1", "origin", pinned],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    if fetch_res.returncode != 0:
        detail = (fetch_res.stderr or fetch_res.stdout or "").strip()
        raise ServeError(
            f"{stale_msg}: failed to fetch {pinned[:10]} "
            f"({detail or f'exit {fetch_res.returncode}'}). Refusing silent stale carry-over.\n"
            "Update and rebuild awzeal-core manually:\n"
            f"{update_cmds}"
        )

    co_res = subprocess.run(
        ["git", "-C", str(target), "checkout", "--detach", pinned],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if co_res.returncode != 0:
        detail = (co_res.stderr or co_res.stdout or "").strip()
        raise ServeError(
            f"{stale_msg}: failed to checkout {pinned[:10]} "
            f"({detail or f'exit {co_res.returncode}'}). Refusing silent stale carry-over.\n"
            "Update and rebuild awzeal-core manually:\n"
            f"{update_cmds}"
        )

    _build_awzeal_core(target, instructions=update_cmds, say=say, pinned=pinned)
    now_stale, now_sha = is_awzeal_core_stale(target, pinned=pinned)
    if now_stale:
        raise ServeError(
            f"awzeal-core at {target} is still at {(now_sha or 'unknown')[:10]} "
            f"after update (expected {pinned[:10]}). Refusing silent stale carry-over.\n"
            "Update and rebuild awzeal-core manually:\n"
            f"{update_cmds}"
        )
    say(f"  updated awzeal-core to {pinned[:10]}")


def ensure_awzeal_core(
    *,
    core_dir: Optional[Path] = None,
    say: Say = print,
) -> Tuple[Path, Path]:
    """Find, verify freshness of, or bootstrap the native ``awzeal-core`` engine.

    Never falls back to ``llama-server`` and never silently carries over a stale
    ``awzeal-core`` checkout whose commit predates ``AWZEAL_CORE_PINNED_COMMIT``.
    Raises :class:`ServeError` with exact update/build instructions when offline
    or when build tools are absent.
    """
    found = find_awzeal_core(core_dir)
    if found is not None:
        base = _awzeal_core_base_dir(found[0])
        stale, installed = is_awzeal_core_stale(base)
        if not stale:
            return found
        _update_stale_awzeal_core(base, installed=installed or "unknown", say=say)
        refreshed = find_awzeal_core(base)
        if refreshed is None:
            raise ServeError(
                f"awzeal-core update finished in {base}, but python/awzeal_serve.py or "
                "build/libawzeal_bonsai.so was not found.\n"
                "Build awzeal-core manually:\n"
                f"{_awzeal_update_instructions(base)}"
            )
        return refreshed

    default_target = Path.home() / ".aither" / "awzeal-core"
    env_dir = os.environ.get("AITHER_AWZEAL_CORE_DIR", "").strip()
    if core_dir is not None:
        target = Path(core_dir).expanduser()
    elif env_dir:
        target = Path(env_dir).expanduser()
    else:
        target = default_target

    hint_dir = None if target == default_target else target
    instructions = awzeal_core_build_instructions(hint_dir)

    offline = os.environ.get("AITHER_OFFLINE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    if offline:
        raise ServeError(
            "awzeal-core CPU engine is not built and AITHER_OFFLINE=1 disables "
            "auto-bootstrap. This model requires awzeal-core and cannot run on "
            "stock/Bonsai llama-server.\n"
            "Build awzeal-core manually:\n"
            f"{instructions}"
        )

    needs_clone = not (target / "Makefile").is_file()
    _check_awzeal_build_tools(
        needs_git=needs_clone,
        instructions=instructions,
        reason="awzeal-core CPU engine is not built",
    )

    if needs_clone:
        say(f"  bootstrapping awzeal-core ({AWZEAL_CORE_PINNED_COMMIT[:10]}) into {target} ...")
        target.parent.mkdir(parents=True, exist_ok=True)
        clone_res = subprocess.run(
            ["git", "clone", "--depth", "1", AWZEAL_CORE_REPO_URL, str(target)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        if clone_res.returncode != 0:
            detail = (clone_res.stderr or clone_res.stdout or "").strip()
            raise ServeError(
                f"failed to clone awzeal-core ({detail or f'exit {clone_res.returncode}'}).\n"
                "Build awzeal-core manually:\n"
                f"{instructions}"
            )
        # N50: pin checkout to AWZEAL_CORE_PINNED_COMMIT (N49 thread cap, R6 CUDA DLLs, N52 alias).
        fetch_res = subprocess.run(
            [
                "git", "-C", str(target), "fetch", "--depth", "1",
                "origin", AWZEAL_CORE_PINNED_COMMIT,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )
        co_res = subprocess.run(
            ["git", "-C", str(target), "checkout", "--detach", AWZEAL_CORE_PINNED_COMMIT],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
        if fetch_res.returncode != 0 or co_res.returncode != 0:
            logger.warning(
                "could not pin fresh awzeal-core checkout to %s (fetch=%s checkout=%s)",
                AWZEAL_CORE_PINNED_COMMIT[:10],
                fetch_res.returncode,
                co_res.returncode,
            )
    else:
        stale, installed = is_awzeal_core_stale(target)
        if stale:
            _update_stale_awzeal_core(target, installed=installed or "unknown", say=say)

    _build_awzeal_core(target, instructions=instructions, say=say)

    found = find_awzeal_core(target)
    if found is None:
        raise ServeError(
            f"awzeal-core build finished in {target}, but python/awzeal_serve.py or "
            "build/libawzeal_bonsai.so was not found.\n"
            "Build awzeal-core manually:\n"
            f"{instructions}"
        )
    say(f"  awzeal-core CPU engine ready ({found[1]})")
    return found


def awzeal_core_args(
    model: Dict[str, Any],
    gguf: Path,
    lib_so: Path,
    port: int,
    *,
    ctx_size: int = AWZEAL_CORE_DEFAULT_CTX,
    kv_quant: str = "fp16",
    threads: Optional[int] = None,
    cuda_lib: Optional[Path] = None,
    slots: Optional[int] = None,
) -> List[str]:
    """CLI arguments for ``awzeal-core/python/awzeal_serve.py`` on loopback.

    Defaults to ``--kv-quant fp16`` (G1), ``--slots 1`` for single-workstation VRAM
    headroom (fits 32K FP16 KV on 14B models inside 16 GB GPUs), auto-sized CPU
    threads (N49), and attaches ``--cuda-lib`` whenever a CUDA library is available
    on a GPU host (R3).
    """
    alias = str(model.get("alias") or model.get("id") or gguf.stem).strip()
    eff_kv = str(kv_quant or "fp16").strip() or "fp16"
    eff_threads = int(threads) if threads and int(threads) > 0 else default_cpu_threads()
    eff_slots = max(1, int(slots)) if slots is not None and int(slots) > 0 else 1
    argv = [
        "--model",
        str(gguf),
        "--lib",
        str(lib_so),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--ctx",
        str(int(ctx_size)),
        "--slots",
        str(eff_slots),
        "--kv-quant",
        eff_kv,
        "--threads",
        str(eff_threads),
        "--alias",
        alias,
    ]
    if cuda_lib is not None and Path(cuda_lib).is_file():
        argv.extend(["--cuda-lib", str(cuda_lib)])
    return argv


def awzeal_qwen4_v2_args(
    model: Dict[str, Any],
    gguf: Path,
    lib_path: Path,
    port: int,
    *,
    ctx_size: Optional[int] = None,
    kv_quant: str = "fp16",
    ple_file: Optional[Path] = None,
    n_slots: Optional[int] = None,
) -> List[str]:
    """CLI arguments for ``awzeal-core/python/awzeal_qwen4_v2_serve.py`` (R4)."""
    alias = str(model.get("alias") or model.get("id") or gguf.stem).strip()
    eff_kv = str(kv_quant or "fp16").strip() or "fp16"
    argv = [
        "--gguf",
        str(gguf),
        "--lib",
        str(lib_path),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--kv-quant",
        eff_kv,
        "--ple-mode",
        "auto",
        "--model-id",
        alias,
    ]
    if ctx_size is not None and int(ctx_size) > 0:
        argv.extend(["--max-ctx", str(int(ctx_size))])
    if n_slots is not None and int(n_slots) > 0:
        argv.extend(["--n-slots", str(max(1, int(n_slots)))])
    if ple_file is not None and Path(ple_file).is_file():
        argv.extend(["--ple-file", str(ple_file)])
    return argv


def is_superintelligence_model(model: Dict[str, Any], gguf: Optional[Path] = None) -> bool:
    """True when ``model`` uses the native AitherCore-Nano ``superintelligence`` engine."""
    runtime = str(model.get("runtime") or "").strip().lower()
    if runtime == "awzeal-superintelligence":
        return True
    mid = str(model.get("id") or "").strip().lower()
    fname = (gguf.name if gguf is not None else str(model.get("file") or "")).lower()
    blob = f"{mid} {fname}"
    return "superintelligence-" in blob or "aithercore-nano" in blob


def find_awzeal_superintelligence(
    core_dir: Optional[Path] = None,
) -> Optional[Tuple[Path, Path]]:
    """Locate ``(awzeal_superintelligence_serve.py, libawzeal_superintelligence)``."""
    lib_names = (
        (
            "libawzeal_superintelligence.dll",
            "awzeal_superintelligence.dll",
            "libawzeal_superintelligence.so",
            "libawzeal_superintelligence.dylib",
        )
        if sys.platform == "win32"
        else (
            "libawzeal_superintelligence.so",
            "libawzeal_superintelligence.dylib",
            "libawzeal_superintelligence.dll",
            "awzeal_superintelligence.dll",
        )
    )
    for base in awzeal_core_search_dirs(core_dir):
        serve_candidates = (
            base / "python" / "awzeal_superintelligence_serve.py",
            base / "awzeal_superintelligence_serve.py",
        )
        serve_script = next((p for p in serve_candidates if p.is_file()), None)
        if serve_script is None:
            continue
        for bdir in (*_awzeal_build_subdirs(base), Path("/opt/awzeal/out-bonsai")):
            lib_path = next((bdir / name for name in lib_names if (bdir / name).is_file()), None)
            if lib_path is not None:
                return serve_script, lib_path
    return None


def awzeal_superintelligence_args(
    model: Dict[str, Any],
    gguf: Path,
    lib_path: Path,
    port: int,
    *,
    ctx_size: int = 2048,
    threads: Optional[int] = None,
) -> List[str]:
    """CLI arguments for ``awzeal-core/python/awzeal_superintelligence_serve.py``."""
    alias = str(model.get("alias") or model.get("id") or gguf.stem).strip()
    eff_threads = int(threads) if threads and int(threads) > 0 else default_cpu_threads()
    eff_ctx = min(int(ctx_size or 2048), int(model.get("max_ctx") or 2048))
    return [
        "--model",
        str(gguf),
        "--lib",
        str(lib_path),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--ctx",
        str(eff_ctx),
        "--threads",
        str(eff_threads),
        "--alias",
        alias,
    ]


def start_awzeal_core(
    model: Dict[str, Any],
    gguf: Path,
    port: int,
    *,
    root: Optional[Path] = None,
    say: Say = print,
    wait_s: float = 300.0,
    core_dir: Optional[Path] = None,
    ctx_size: int = AWZEAL_CORE_DEFAULT_CTX,
    kv_quant: str = "fp16",
    threads: Optional[int] = None,
) -> int:
    """Serve ``gguf`` via the native ``awzeal-core`` engine (CUDA GPU or CPU) -> pid."""
    use_si = is_superintelligence_model(model, gguf)
    use_qwen4 = is_qwen4_v2_model(model, gguf)
    if use_si:
        si = find_awzeal_superintelligence(core_dir=core_dir)
        if si is not None:
            si_base = _awzeal_core_base_dir(si[0])
            stale, installed = is_awzeal_core_stale(si_base)
            if stale:
                _update_stale_awzeal_core(si_base, installed=installed or "unknown", say=say)
                si = find_awzeal_superintelligence(core_dir=si_base)
        if si is None:
            ensure_awzeal_core(core_dir=core_dir, say=say)
            si = find_awzeal_superintelligence(core_dir=core_dir)
        if si is None:
            instructions = awzeal_core_build_instructions(core_dir)
            raise ServeError(
                f"{gguf.name} requires libawzeal_superintelligence + "
                "python/awzeal_superintelligence_serve.py from awzeal-core.\n"
                "Build awzeal-core:\n"
                f"{instructions}"
            )
        serve_script, si_lib = si
        cmd = [
            sys.executable,
            str(serve_script),
            *awzeal_superintelligence_args(
                model, gguf, si_lib, port, ctx_size=ctx_size, threads=threads,
            ),
        ]
        server_tag = "awzeal_superintelligence_serve.py"
    elif use_qwen4:
        q4 = find_awzeal_qwen4_v2(core_dir=core_dir)
        if q4 is not None:
            q4_base = _awzeal_core_base_dir(q4[0])
            stale, installed = is_awzeal_core_stale(q4_base)
            if stale:
                _update_stale_awzeal_core(
                    q4_base,
                    installed=installed or "unknown",
                    say=say,
                    allow_rebuild=False,
                )
        if q4 is None:
            instructions = awzeal_core_build_instructions(core_dir)
            raise ServeError(
                f"{gguf.name} is an AitherZeal MoTE model that requires "
                "awzeal_qwen4_v2_serve.py + libawzeal_qwen4_v2.{dll,so} on a CUDA GPU.\n"
                "Build awzeal-core CUDA libraries:\n"
                f"{instructions}"
            )
        serve_script, q4_lib = q4
        ple_cand: Optional[Path] = None
        for pat in ("*PLE*.gguf", "*ple*.gguf"):
            matches = sorted(gguf.parent.glob(pat))
            if matches:
                ple_cand = matches[0]
                break
        cmd = [
            sys.executable,
            str(serve_script),
            *awzeal_qwen4_v2_args(
                model,
                gguf,
                q4_lib,
                port,
                ctx_size=ctx_size,
                kv_quant=kv_quant,
                ple_file=ple_cand,
            ),
        ]
        server_tag = "awzeal_qwen4_v2_serve.py"
    else:
        serve_script, lib_so = ensure_awzeal_core(core_dir=core_dir, say=say)
        cuda_lib = find_awzeal_cuda_lib(core_dir=core_dir) if has_nvidia_gpu() else None
        cmd = [
            sys.executable,
            str(serve_script),
            *awzeal_core_args(
                model, gguf, lib_so, port,
                ctx_size=ctx_size, kv_quant=kv_quant, threads=threads, cuda_lib=cuda_lib,
            ),
        ]
        server_tag = "awzeal_serve.py"

    root = root or install_root()
    role = str(model.get("role") or "chat")
    stop_ours(root, role, say)
    deadline = time.monotonic() + 15
    while _answers(port) and time.monotonic() < deadline:
        time.sleep(0.5)
    if _answers(port):
        raise ServeError(
            f"127.0.0.1:{port} is in use by a program this did not start; "
            "it was left running. Run `adk models stop` or pass --port."
        )

    root.mkdir(parents=True, exist_ok=True)
    log = root / "server.log"
    kw: Dict[str, Any] = {}
    if sys.platform == "win32":
        kw["creationflags"] = (
            subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
            | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kw["start_new_session"] = True
    with open(log, "ab") as logf:
        proc = subprocess.Popen(
            cmd,
            cwd=str(serve_script.parent),
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=logf,
            **kw,
        )
    _pidfile(root, role).write_text(f"{proc.pid} {port} {server_tag}\n", encoding="utf-8")
    say(f"  started awzeal-core pid {proc.pid} on 127.0.0.1:{port}; loading {gguf.name}")
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            _pidfile(root, role).unlink(missing_ok=True)
            raise ServeError(
                f"awzeal-core exited {proc.returncode} while loading "
                f"{gguf.name}. The log is at {log}"
            )
        if _healthy(port):
            return proc.pid
        time.sleep(1)
    raise ServeError(
        f"awzeal-core did not become healthy in {wait_s:.0f}s; it is still "
        f"running as pid {proc.pid}. The log is at {log}"
    )


def _start_via_awzeal_systemd(
    model: Dict[str, Any],
    gguf: Path,
    say: Say,
    wait_s: float,
) -> Optional[int]:
    """Use the host's universal ``awzeal-local-gpu.service`` (:10000) when available.

    Returns the running server PID on success, or None if this host does not have
    ``awzeal-local-gpu.service`` installed.
    """
    import shutil

    if not shutil.which("systemctl"):
        return None
    check = subprocess.run(
        ["systemctl", "--user", "cat", "awzeal-local-gpu.service"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=3,
        check=False,
    )
    if check.returncode != 0:
        return None

    alias = str(model.get("alias") or model.get("id") or gguf.stem).strip()
    kv_quant = str(model.get("kv_quant") or DEFAULT_KV_QUANT).strip()
    aither_dir = Path(os.environ.get("AITHER_HOME") or str(Path.home() / ".aither")).expanduser()
    aither_dir.mkdir(parents=True, exist_ok=True)
    env_path = aither_dir / "awzeal-gpu.env"
    env_path.write_text(
        f"AWZEAL_GPU_MODEL={gguf}\n"
        f"AWZEAL_GPU_ALIAS={alias}\n"
        f"AWZEAL_GPU_CTX=auto\n"
        f"AWZEAL_GPU_KV_QUANT={kv_quant}\n",
        encoding="utf-8",
    )
    # Best-effort drain existing :10000 GPU server before switching.
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:10000/v1/gpu/drain",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.0):
            pass
    except Exception as exc:  # noqa: BLE001
        logger.debug("best-effort GPU drain skipped: %s", exc)

    res = subprocess.run(
        ["systemctl", "--user", "restart", "awzeal-local-gpu.service"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if res.returncode != 0:
        raise ServeError(
            f"awzeal-local-gpu.service failed to start for {gguf.name}: "
            f"{(res.stderr or res.stdout or '').strip()}"
        )
    say(f"  started awzeal-local-gpu.service on 127.0.0.1:10000; loading {gguf.name}")
    deadline = time.monotonic() + min(wait_s, 180.0)
    while time.monotonic() < deadline:
        if _healthy(10000):
            pid_res = subprocess.run(
                [
                    "systemctl",
                    "--user",
                    "show",
                    "-p",
                    "MainPID",
                    "--value",
                    "awzeal-local-gpu.service",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
                check=False,
            )
            try:
                pid = int((pid_res.stdout or "").strip() or "0")
                if pid > 0:
                    return pid
            except ValueError as exc:
                logger.debug("unexpected MainPID from systemctl: %s", exc)
            return 1
        time.sleep(0.5)
    limit = min(wait_s, 180.0)
    raise ServeError(
        f"awzeal-local-gpu.service did not become healthy in {limit:.0f}s for {gguf.name}"
    )


def start(
    model: Dict[str, Any],
    gguf: Path,
    port: int,
    root: Optional[Path] = None,
    say: Say = print,
    wait_s: float = 300.0,
    *,
    kv_quant: str = DEFAULT_KV_QUANT,
    ctx_size: int = AWZEAL_CORE_DEFAULT_CTX,
    threads: Optional[int] = None,
) -> int:
    """Serve ``gguf`` on loopback via ``awzeal``/``awzeal-core``, or ``llama-server`` -> pid.

    Raises:
        ServeError: No installed server, the port belongs to another program, or the
            server exited / never became healthy (the log path is named).
    """
    role = str(model.get("role") or "chat")
    # Prefer native awzeal-local-gpu.service for chat models on hosts that ship it.
    if role == "chat" and root is None and not os.environ.get("AITHER_BONSAI_ROOT", "").strip():
        az_pid = _start_via_awzeal_systemd(model, gguf, say, wait_s)
        if az_pid is not None:
            return az_pid

    # Hadamard / type-145 / awzeal models MUST NEVER be handed to stock/Bonsai llama-server.
    if requires_awzeal_core(model, gguf):
        return start_awzeal_core(
            model, gguf, port, root=root, say=say, wait_s=wait_s,
            ctx_size=ctx_size, kv_quant=kv_quant, threads=threads,
        )

    # N39 / G2: resolve server_binary BEFORE overwriting `root` so default calls
    # (root=None) search ~/.aither/bonsai, ~/.aitherium/bonsai, ~/.aither/llamacpp,
    # and PATH instead of being trapped inside an empty install_root().
    server = server_binary(root)
    root = root or install_root()
    if not server.is_file():
        raise ServeError(
            f"no awzeal inference engine found (checked awzeal-local-gpu.service and {server}). "
            "Install awzeal (aithercore) or run `adk doctor` to inspect local inference runtimes."
        )
    root.mkdir(parents=True, exist_ok=True)
    stop_ours(root, role, say)
    deadline = time.monotonic() + 15
    while _answers(port) and time.monotonic() < deadline:
        time.sleep(0.5)
    if _answers(port):
        raise ServeError(f"127.0.0.1:{port} is in use by a program this did not start; "
                         "it was left running. Pass --port to use another port.")
    from adk.home.bonsai2 import _server_env

    log = root / ("embed.log" if role == "embedding" else "server.log")
    kw: Dict[str, Any] = {}
    if sys.platform == "win32":
        kw["creationflags"] = (subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
                               | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
                               | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        kw["start_new_session"] = True
    with open(log, "ab") as logf:
        proc = subprocess.Popen([str(server)] + server_args(model, gguf, port),
                                cwd=str(server.parent), env=_server_env(server),
                                stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, **kw)
    _pidfile(root, role).write_text(f"{proc.pid} {port} llama-server\n", encoding="utf-8")
    say(f"  started llama-server pid {proc.pid} on 127.0.0.1:{port}; loading {gguf.name}")
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            _pidfile(root, role).unlink(missing_ok=True)
            raise ServeError(f"llama-server exited {proc.returncode} while loading "
                             f"{gguf.name}. The log is at {log}")
        if _healthy(port):
            return proc.pid
        time.sleep(1)
    raise ServeError(f"llama-server did not become healthy in {wait_s:.0f}s; it is still "
                     f"running as pid {proc.pid}. The log is at {log}")


def active_model_state_path() -> Path:
    """Path to the unified active-model.json read by awnix-model-serve and awnix-console."""
    override = os.environ.get("AWNIX_ACTIVE_MODEL_JSON", "").strip()
    if override:
        return Path(override)
    if os.environ.get("AITHER_BONSAI_ROOT", "").strip():
        return install_root() / "active-model.json"
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".local" / "state")
    return base / "awnix" / "active-model.json"


def write_active_model_state(
    model: Dict[str, Any],
    gguf: Path,
    *,
    ple_file: Optional[Path] = None,
    mmproj: Optional[Path] = None,
    drafter_file: Optional[Path] = None,
    state_path: Optional[Path] = None,
    kv_quant: Optional[str] = None,
    ctx_size: Optional[int] = None,
) -> Optional[Path]:
    """Persist the active cartridge pointer to ``active-model.json`` (best-effort)."""
    target = state_path or active_model_state_path()
    eff_kv = str(kv_quant or model.get("kv_quant") or DEFAULT_KV_QUANT)
    eff_ctx = int(
        ctx_size or model.get("recommended_ctx") or model.get("max_ctx") or DEFAULT_OMNI_CTX
    )
    payload = {
        "schema": 1,
        "id": str(model.get("id") or ""),
        "runtime": str(model.get("runtime") or "llama.cpp"),
        "file": str(gguf),
        "ple_file": str(ple_file) if ple_file else "",
        "mmproj": str(mmproj) if mmproj else "",
        "drafter_file": str(drafter_file) if drafter_file else "",
        "kv_quant": eff_kv,
        "max_ctx": eff_ctx,
        "ctx_size": eff_ctx,
        "updated_at": int(time.time()),
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return target
    except OSError:
        return None


def bench_live(
    port: int,
    *,
    model_id: str = DEFAULT_AITHER_MODEL,
    max_tokens: int = 64,
    prompt: str = (
        "Write a concise 4-line Python function that checks whether a string is a palindrome."
    ),
    timeout: float = 120.0,
) -> Dict[str, Any]:
    """Measure real single-agent batch=1 TTFT (ms) and decode tok/s against loopback /v1."""
    url = f"http://127.0.0.1:{port}/v1/chat/completions"
    body = json.dumps({
        "model": model_id,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": int(max_tokens),
        "temperature": 0.0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "X-Priority": "critical"},
        method="POST",
    )
    t0 = time.perf_counter()
    first_tok_t: Optional[float] = None
    chunks = 0
    completion_tokens = 0
    resolved_model = model_id
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data_s = line[5:].strip()
                if data_s == "[DONE]":
                    break
                try:
                    ev = json.loads(data_s)
                except ValueError:
                    continue
                if isinstance(ev.get("model"), str) and ev["model"]:
                    resolved_model = ev["model"]
                usage = ev.get("usage")
                if isinstance(usage, dict) and isinstance(usage.get("completion_tokens"), int):
                    completion_tokens = int(usage["completion_tokens"])
                choices = ev.get("choices") or []
                if choices:
                    delta = (choices[0] or {}).get("delta") or {}
                    text = (delta.get("content") or "") + (delta.get("reasoning_content") or "")
                    if text:
                        if first_tok_t is None:
                            first_tok_t = time.perf_counter()
                        chunks += 1
    except (urllib.error.URLError, OSError) as exc:
        raise ServeError(f"bench failed against {url}: {exc}") from exc

    t1 = time.perf_counter()
    tok_count = completion_tokens or chunks
    ttft_ms = ((first_tok_t - t0) * 1000.0) if first_tok_t is not None else ((t1 - t0) * 1000.0)
    decode_s = max((t1 - (first_tok_t or t0)), 1e-6)
    tps = (max(tok_count - 1, 1) / decode_s) if tok_count > 1 else (tok_count / max(t1 - t0, 1e-6))
    return {
        "endpoint": f"http://127.0.0.1:{port}/v1",
        "model": resolved_model,
        "batch": 1,
        "tokens": tok_count,
        "ttft_ms": round(ttft_ms, 1),
        "decode_tps": round(tps, 2),
        "total_s": round(t1 - t0, 3),
    }


def backend_config(model: Dict[str, Any], port: int) -> Dict[str, str]:
    """The saved-config keys that point adk at this served model.

    Chat: ``awzeal-core`` models save their own model id as ``default_model`` (matching
    ``awzeal_serve.py --alias <model_id>``); standard ``llama-server`` models write the
    installer's ``bonsai-selfhost`` alias. Embedding: ONLY the embedding keys -- an
    embedder must never become the chat backend.
    """
    url = f"http://127.0.0.1:{port}/v1"
    if model.get("role") == "embedding":
        return {"embeddings_url": url, "embeddings_model": str(model["id"]),
                "embed_space": str(model["id"])}
    alias = (
        str(model.get("alias") or model["id"])
        if requires_awzeal_core(model)
        else CHAT_ALIAS
    )
    return {"default_backend": "vllm", "inference_url": url,
            "default_model": alias, "local_model_id": str(model["id"])}


# ---------------------------------------------------------------------------
# Unified single-process Omni serving (--omni)
# ---------------------------------------------------------------------------


def _normalize_loopback_base(base_url: str) -> str:
    clean = (base_url or "").strip().rstrip("/")
    if clean.endswith("/v1"):
        clean = clean[:-3].rstrip("/")
    return clean


def discover_omni_companions(
    models_root: Path,
    extra_dirs: Optional[List[Path]] = None,
) -> Dict[str, Optional[Path]]:
    """Auto-discover vision ``mmproj``, Whisper STT, and embedding weights for ``--omni``."""
    search_dirs: List[Path] = []
    seen_dirs: set[str] = set()
    for d in [models_root, *(extra_dirs or [])]:
        try:
            key = str(d.resolve())
        except OSError:
            key = str(d)
        if key not in seen_dirs and d.is_dir():
            seen_dirs.add(key)
            search_dirs.append(d)

    mmproj_candidates: List[Path] = []
    whisper_candidates: List[Path] = []
    embed_candidates: List[Path] = []

    for d in search_dirs:
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        for p in entries:
            if not p.is_file():
                continue
            low = p.name.lower()
            if low.endswith(".part") or low.endswith(".tmp"):
                continue
            if low.endswith(".gguf") and "mmproj" in low:
                mmproj_candidates.append(p)
            elif (low.endswith(".gguf") or low.endswith(".bin")) and "whisper" in low:
                whisper_candidates.append(p)
            elif low.endswith(".gguf") and "embed" in low and "mmproj" not in low:
                embed_candidates.append(p)

    def _newest(paths: List[Path]) -> Optional[Path]:
        if not paths:
            return None
        return max(paths, key=lambda x: x.stat().st_mtime)

    return {
        "mmproj": _newest(mmproj_candidates),
        "whisper_model": _newest(whisper_candidates),
        "embed_model": _newest(embed_candidates),
    }


def omni_server_args(
    gguf: Path,
    port: int = OMNI_PORT,
    *,
    mmproj: Optional[Path] = None,
    whisper_model: Optional[Path] = None,
    embed_model: Optional[Path] = None,
    alias: str = DEFAULT_AITHER_MODEL,
    ctx_size: int = DEFAULT_OMNI_CTX,
    engine: str = "awzeal",
    kv_quant: str = DEFAULT_KV_QUANT,
) -> List[str]:
    """Build single-process Omni server arguments on ONE loopback port.

    Replaces the dual-PID ``8080`` (chat) + ``8229`` (embed) split with one process
    serving chat + ``--mmproj`` vision + ``--whisper-model`` STT + ``--embed-model``
    embeddings on ``127.0.0.1:<port>``.
    """
    if engine == "awzeal":
        argv = [
            "--omni",
            "--model", str(gguf),
            "--alias", alias,
            "--host", "127.0.0.1",
            "--port", str(port),
            "--ctx", str(ctx_size),
        ]
        if kv_quant:
            argv.extend(["--kv-quant", str(kv_quant)])
    else:
        argv = [
            "--model", str(gguf),
            "--host", "127.0.0.1",
            "--port", str(port),
            "--ctx-size", str(ctx_size),
            "--reasoning-budget", "2048",
            "--alias", alias,
            "-fa", "on",
            "--temp", "1.0",
            "--top-p", "0.95",
            "--top-k", "20",
            "-ngl", "99",
            "--embedding",
        ]
    if mmproj is not None:
        argv.extend(["--mmproj", str(mmproj)])
    if whisper_model is not None:
        argv.extend(["--whisper-model", str(whisper_model)])
    if embed_model is not None:
        argv.extend(["--embed-model", str(embed_model)])
    return argv


def omni_server_command(
    gguf: Path,
    port: int = OMNI_PORT,
    *,
    mmproj: Optional[Path] = None,
    whisper_model: Optional[Path] = None,
    embed_model: Optional[Path] = None,
    root: Optional[Path] = None,
    alias: str = DEFAULT_AITHER_MODEL,
    ctx_size: int = DEFAULT_OMNI_CTX,
    awzeal_root: Optional[Path] = None,
    kv_quant: str = DEFAULT_KV_QUANT,
) -> List[str]:
    """Resolve the full argv for the unified Omni process (prefers ``awzeal_serve.py``)."""
    az_root = awzeal_root or Path("/opt/awzeal")
    az_serve = az_root / "awzeal_serve.py"
    if az_serve.is_file():
        return [
            sys.executable,
            str(az_serve),
            *omni_server_args(
                gguf,
                port,
                mmproj=mmproj,
                whisper_model=whisper_model,
                embed_model=embed_model,
                alias=alias,
                ctx_size=ctx_size,
                engine="awzeal",
                kv_quant=kv_quant,
            ),
        ]
    server = server_binary(root)
    return [
        str(server),
        *omni_server_args(
            gguf,
            port,
            mmproj=mmproj,
            whisper_model=whisper_model,
            embed_model=embed_model,
            alias=alias,
            ctx_size=ctx_size,
            engine="llama-server",
            kv_quant=kv_quant,
        ),
    ]


def omni_env_overrides(
    port: int = OMNI_PORT,
    host: str = "127.0.0.1",
    *,
    embed_model: Optional[str] = None,
) -> Dict[str, str]:
    """Environment overrides that auto-point voice STT and embeddings at the Omni loopback URL."""
    base = f"http://{host}:{port}"
    out: Dict[str, str] = {
        "AITHER_OMNI_URL": base,
        "AITHER_INFERENCE_URL": f"{base}/v1",
        "AITHER_EMBEDDINGS_URL": base,
        "AITHER_VOICE_URL": base,
        "AITHER_AWZEAL_AUDIO_URL": base,
        "AITHER_VOICE_BACKEND": "service",
    }
    if embed_model:
        out["AITHER_EMBED_MODEL"] = embed_model
    return out


def apply_omni_env(
    base_url: str,
    *,
    embed_model: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Apply unified Omni loopback URL overrides to ``env`` (default ``os.environ``)."""
    clean = _normalize_loopback_base(base_url)
    target = os.environ if env is None else env
    applied: Dict[str, str] = {
        "AITHER_OMNI_URL": clean,
        "AITHER_INFERENCE_URL": f"{clean}/v1",
        "AITHER_EMBEDDINGS_URL": clean,
        "AITHER_VOICE_URL": clean,
        "AITHER_AWZEAL_AUDIO_URL": clean,
        "AITHER_VOICE_BACKEND": "service",
    }
    if embed_model:
        applied["AITHER_EMBED_MODEL"] = embed_model
    target.update(applied)
    # Also wire voice_http's live STT target when updating the process environment.
    if env is None:
        try:
            from adk.voice_http import configure_omni_stt

            configure_omni_stt(clean)
        except Exception as exc:  # noqa: BLE001
            logger.debug("configure_omni_stt skipped: %s", exc)
    return applied


def omni_backend_config(
    model_id: str,
    port: int = OMNI_PORT,
    *,
    embed_model_id: str = "aither-code-embed",
    kv_quant: str = DEFAULT_KV_QUANT,
    ctx_size: int = DEFAULT_OMNI_CTX,
) -> Dict[str, Any]:
    """Saved-config keys pointing chat, embeddings, and voice STT at ONE Omni loopback port."""
    base = f"http://127.0.0.1:{port}"
    v1 = f"{base}/v1"
    return {
        "omni": True,
        "omni_url": base,
        "default_backend": "vllm",
        "inference_url": v1,
        "default_model": str(model_id or DEFAULT_AITHER_MODEL),
        "local_model_id": str(model_id),
        "kv_quant": str(kv_quant or DEFAULT_KV_QUANT),
        "context_length": int(ctx_size or DEFAULT_OMNI_CTX),
        "embeddings_url": v1,
        "embeddings_model": str(embed_model_id),
        "embed_space": str(embed_model_id),
        "voice_url": base,
        "stt_url": f"{v1}/audio/transcriptions",
    }


def start_omni(
    model: Dict[str, Any],
    gguf: Path,
    port: int = OMNI_PORT,
    *,
    mmproj: Optional[Path] = None,
    whisper_model: Optional[Path] = None,
    embed_model: Optional[Path] = None,
    root: Optional[Path] = None,
    say: Say = print,
    wait_s: float = 300.0,
    awzeal_root: Optional[Path] = None,
) -> int:
    """Serve chat + vision + STT + embeddings in ONE loopback Omni process. -> pid.

    Stops any previously managed chat (``server.pid``) AND embedding (``embed.pid``)
    processes so the legacy dual-PID ``8080`` + ``8229`` split collapses into one PID.
    """
    root = root or install_root()
    az_root = awzeal_root or Path("/opt/awzeal")
    az_serve = az_root / "awzeal_serve.py"
    using_awzeal = az_serve.is_file()
    server = az_serve if using_awzeal else server_binary(root)
    if not server.is_file():
        from adk.home.models import bonsai_install_hint

        raise ServeError(
            f"no Omni server at {server}. Install /opt/awzeal or run the Bonsai installer: "
            f"{bonsai_install_hint()}"
        )

    # Collapse legacy dual-PID split (8080 chat + 8229 embed) into a single Omni process.
    stop_ours(root, "chat", say)
    stop_ours(root, "embedding", say)

    deadline = time.monotonic() + 15
    while _answers(port) and time.monotonic() < deadline:
        time.sleep(0.5)
    if _answers(port):
        raise ServeError(
            f"127.0.0.1:{port} is in use by a program this did not start; "
            "it was left running. Pass --port to use another port."
        )

    companions = discover_omni_companions(gguf.parent, extra_dirs=model_search_dirs(root))
    resolved_mmproj = mmproj if mmproj is not None else companions["mmproj"]
    resolved_whisper = whisper_model if whisper_model is not None else companions["whisper_model"]
    resolved_embed = embed_model if embed_model is not None else companions["embed_model"]

    cmd = omni_server_command(
        gguf,
        port,
        mmproj=resolved_mmproj,
        whisper_model=resolved_whisper,
        embed_model=resolved_embed,
        root=root,
        alias=str(model.get("alias") or model.get("id") or DEFAULT_AITHER_MODEL),
        ctx_size=int(model.get("recommended_ctx") or model.get("max_ctx") or DEFAULT_OMNI_CTX),
        awzeal_root=az_root,
        kv_quant=str(model.get("kv_quant") or DEFAULT_KV_QUANT),
    )

    from adk.home.bonsai2 import _server_env

    log = root / "omni.log"
    root.mkdir(parents=True, exist_ok=True)
    kw: Dict[str, Any] = {}
    if sys.platform == "win32":
        kw["creationflags"] = (
            subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
            | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kw["start_new_session"] = True
    env = os.environ.copy() if using_awzeal else _server_env(server)
    with open(log, "ab") as logf:
        proc = subprocess.Popen(
            cmd,
            cwd=str(server.parent),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=logf,
            **kw,
        )
    _pidfile(root, "chat").write_text(f"{proc.pid} {port}\n", encoding="utf-8")
    say(f"  started unified Omni server pid {proc.pid} on 127.0.0.1:{port}; loading {gguf.name}")
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            _pidfile(root, "chat").unlink(missing_ok=True)
            raise ServeError(
                f"Omni server exited {proc.returncode} while loading {gguf.name}. "
                f"The log is at {log}"
            )
        if _healthy(port):
            apply_omni_env(f"http://127.0.0.1:{port}")
            return proc.pid
        time.sleep(1)
    raise ServeError(
        f"Omni server did not become healthy in {wait_s:.0f}s; it is still "
        f"running as pid {proc.pid}. The log is at {log}"
    )
