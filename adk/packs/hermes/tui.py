"""Aither TUI launcher (Hermes v1.0 TUI + Aitherium Obsidian skin + aitheros plugin).

Replaces the legacy ``adk-shell`` / ``awsh`` interactive TUI frontend while keeping
``awsh`` (:8362) as the headless background daemon (sessions, swarms, harnesses,
``awrise`` wakes, ``awdecide`` cards) and ``awdk`` + Fusion as the coding engine.

Usage:
    aither-tui [args...]
    python3.11 -m adk.packs.hermes.tui [args...]
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from adk.packs.hermes.integrate import _default_hermes_home, install_hermes_orchestrator


def find_hermes_binary() -> str | None:
    env_bin = os.environ.get("HERMES_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    which = shutil.which("hermes")
    if which:
        return which
    candidates: list[Path] = []
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "hermes" / "bin" / "hermes.exe")
            candidates.append(Path(local_app) / "hermes" / "bin" / "hermes.cmd")
    else:
        candidates.extend([
            Path.home() / ".local" / "bin" / "hermes",
            Path("/root/.local/bin/hermes"),
        ])
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def ensure_aither_tui_configured(hermes_home: Path | None = None) -> Path:
    home = hermes_home or _default_hermes_home()
    plugin_ok = (home / "plugins" / "aitheros" / "plugin.yaml").is_file()
    skin_ok = (home / "skins" / "aither.yaml").is_file()
    if not (plugin_ok and skin_ok):
        install_hermes_orchestrator(hermes_home=home, orchestrator=True, dry_run=False)
    return home


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--reconfigure" in args:
        args.remove("--reconfigure")
        install_hermes_orchestrator(orchestrator=True, dry_run=False)
    else:
        ensure_aither_tui_configured()

    hermes_bin = find_hermes_binary()
    if not hermes_bin:
        print(
            "Aither TUI requires Hermes Agent v1.0+ on PATH.\n"
            "Install upstream Hermes (keeps Google AI Ultra / Gemini OAuth intact), then re-run `aither-tui`:\n"
            "  https://github.com/NousResearch/hermes-agent",
            file=sys.stderr,
        )
        return 1

    cmd = [hermes_bin, *args]
    if sys.platform != "win32":
        os.execv(hermes_bin, cmd)
    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
