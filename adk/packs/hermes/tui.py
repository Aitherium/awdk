"""Compatibility forwarding shim — delegates cleanly to ``adk.packs.awsh.tui``.

Never executes legacy ``hermes`` binaries, ``hermes_cli``, ``~/.hermes/tools/python``,
or retired ``~/.local/share/awsh-tui`` checkouts.
"""

from __future__ import annotations

from adk.packs.awsh.tui import (
    ensure_aither_tui_configured,
    find_awsh_binary,
    main,
)

__all__ = [
    "ensure_aither_tui_configured",
    "find_awsh_binary",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main())
