"""OpenCopilot Dev Env Pack (`opencopilot.dev`) — awdk tool pack entry point."""

from __future__ import annotations

from .tools import (
    opencopilot_dev_bootstrap_plan,
    opencopilot_dev_configure,
    opencopilot_dev_escalate,
    opencopilot_dev_preset,
    opencopilot_dev_status,
)

__all__ = [
    "register",
    "opencopilot_dev_status",
    "opencopilot_dev_configure",
    "opencopilot_dev_preset",
    "opencopilot_dev_escalate",
    "opencopilot_dev_bootstrap_plan",
]


def register(registry) -> int:
    """Register all OpenCopilot Dev Env Pack tools on the awdk registry."""
    tools = [
        opencopilot_dev_status,
        opencopilot_dev_configure,
        opencopilot_dev_preset,
        opencopilot_dev_escalate,
        opencopilot_dev_bootstrap_plan,
    ]
    count = 0
    for fn in tools:
        try:
            if hasattr(registry, "register"):
                registry.register(fn)
            elif hasattr(registry, "add"):
                registry.add(fn)
            count += 1
        except Exception:
            continue
    return count
