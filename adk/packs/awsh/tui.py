"""Aither TUI delegator (``awsh-tui`` + Aitherium Obsidian skin + aitheros plugin).

Delegates cleanly to the installed ``awsh-tui`` binary (``~/.local/share/uv/tools/awsh-tui/bin/awsh``
or ``shutil.which("awsh")``). ``awdk`` does NOT ship a colliding ``aither-tui`` console
script — ``awsh-tui`` owns ``aither``, ``awsh``, and ``aither-tui`` exclusively.

Usage:
    python3 -m adk.packs.awsh.tui [args...]
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from adk.packs.awsh.integrate import _default_awsh_home, install_awsh_orchestrator


def _is_valid_awsh_binary(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
    except OSError:
        return False
    # Never resolve into retired ~/.local/share/awsh-tui clones or this awdk venv itself.
    raw = str(path)
    if "/.local/share/awsh-tui/" in raw or "\\.local\\share\\awsh-tui\\" in raw:
        return False
    try:
        resolved = str(path.resolve())
        if "/.local/share/awsh-tui/" in resolved or "\\.local\\share\\awsh-tui\\" in resolved:
            return False
        if "/uv/tools/awdk/" in resolved or "\\uv\\tools\\awdk\\" in resolved:
            return False
    except OSError:
        pass
    return True


def find_awsh_binary() -> str | None:
    """Locate the installed ``awsh-tui`` executable (never legacy shims or stale clones)."""
    for env_key in ("AWSH_BIN", "AITHER_TUI_BIN"):
        env_bin = (os.environ.get(env_key) or "").strip()
        if env_bin and _is_valid_awsh_binary(Path(env_bin)):
            return env_bin

    candidates: list[Path] = []
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            uv_scripts = Path(local_app) / "uv" / "tools" / "awsh-tui" / "Scripts"
            candidates.extend([
                uv_scripts / "awsh.exe",
                uv_scripts / "aither.exe",
                uv_scripts / "aither-tui.exe",
            ])
    else:
        uv_bin = Path.home() / ".local" / "share" / "uv" / "tools" / "awsh-tui" / "bin"
        candidates.extend([
            uv_bin / "awsh",
            uv_bin / "aither",
            uv_bin / "aither-tui",
        ])

    for cand in candidates:
        if _is_valid_awsh_binary(cand):
            return str(cand)

    for cmd_name in ("awsh", "aither"):
        which = shutil.which(cmd_name)
        if which and _is_valid_awsh_binary(Path(which)):
            return which

    if sys.platform != "win32":
        for cand in (
            Path.home() / ".local" / "bin" / "awsh",
            Path.home() / ".local" / "bin" / "aither",
            Path("/root/.local/bin/awsh"),
        ):
            if _is_valid_awsh_binary(cand):
                return str(cand)

    return None


def ensure_aither_tui_configured(tui_home: Path | None = None) -> Path:
    home = tui_home or _default_awsh_home()
    plugin_ok = (home / "plugins" / "aitheros" / "plugin.yaml").is_file()
    skin_ok = (home / "skins" / "aither.yaml").is_file()
    if not (plugin_ok and skin_ok):
        install_awsh_orchestrator(tui_home=home, orchestrator=True, dry_run=False)
    return home


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--reconfigure" in args:
        args.remove("--reconfigure")
        install_awsh_orchestrator(orchestrator=True, dry_run=False)
    else:
        ensure_aither_tui_configured()

    awsh_bin = find_awsh_binary()
    if not awsh_bin:
        print(
            "Aither TUI (`awsh-tui`) is not installed on PATH.\n"
            "Install `awsh-tui` via uv, then run `awsh` or `aither-tui`:\n"
            "  uv tool install awsh-tui",
            file=sys.stderr,
        )
        return 1

    cmd = [awsh_bin, *args]
    if sys.platform != "win32":
        os.execv(awsh_bin, cmd)
        return 0
    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
