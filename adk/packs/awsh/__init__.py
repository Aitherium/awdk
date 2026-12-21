"""Canonical Aither TUI (`awsh`) thin-orchestrator pack & delegation helpers."""

from __future__ import annotations

from adk.packs.awsh.integrate import (
    ORCHESTRATOR_DISABLED_PLUGINS,
    ORCHESTRATOR_DISABLED_TOOLSETS,
    ORCHESTRATOR_SOUL_MD,
    _default_awsh_home,
    install_awsh_orchestrator,
)
from adk.packs.awsh.tui import (
    ensure_aither_tui_configured,
    find_awsh_binary,
    main,
)

__all__ = [
    "ORCHESTRATOR_DISABLED_PLUGINS",
    "ORCHESTRATOR_DISABLED_TOOLSETS",
    "ORCHESTRATOR_SOUL_MD",
    "_default_awsh_home",
    "ensure_aither_tui_configured",
    "find_awsh_binary",
    "install_awsh_orchestrator",
    "main",
]
