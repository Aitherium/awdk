"""Compatibility forwarding shim — delegates cleanly to ``adk.packs.awsh.integrate``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from adk.packs.awsh.integrate import (
    ORCHESTRATOR_DISABLED_PLUGINS,
    ORCHESTRATOR_DISABLED_TOOLSETS,
    ORCHESTRATOR_SOUL_MD,
    _default_awsh_home,
    install_awsh_orchestrator,
)


def install_hermes_orchestrator(
    *,
    hermes_home: Path | str | None = None,
    tui_home: Path | str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Backward-compatible wrapper delegating to ``install_awsh_orchestrator``."""
    return install_awsh_orchestrator(tui_home=tui_home or hermes_home, **kwargs)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Configure awsh / Aither TUI as a thin AitherOS orchestrator.")
    ap.add_argument("--tui-home", "--hermes-home", dest="tui_home", default=None, help="Aither TUI home directory (default: ~/.aither/tui)")
    ap.add_argument("--provider", default="google-ai-ultra")
    ap.add_argument("--model", default="gemini-4-neon")
    ap.add_argument("--base-url", default="http://127.0.0.1:8126/v1")
    ap.add_argument("--router-url", default="https://127.0.0.1:8150/v1")
    ap.add_argument("--skills-dir", action="append", default=None)
    ap.add_argument("--orchestrator", action="store_true", default=True)
    ap.add_argument("--keep-builtins", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    res = install_awsh_orchestrator(
        tui_home=args.tui_home,
        provider=args.provider,
        model=args.model,
        base_url=args.base_url,
        router_url=args.router_url,
        skill_dirs=args.skills_dir,
        orchestrator=not args.keep_builtins,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, indent=2))
    return 0


__all__ = [
    "ORCHESTRATOR_DISABLED_PLUGINS",
    "ORCHESTRATOR_DISABLED_TOOLSETS",
    "ORCHESTRATOR_SOUL_MD",
    "_default_awsh_home",
    "install_awsh_orchestrator",
    "install_hermes_orchestrator",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main())
