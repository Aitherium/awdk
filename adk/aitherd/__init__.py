"""Unified AitherOS control-plane daemon (`aitherd`).

Public-safe daemon package using an inverted-verb plugin hook:
  - Built-in verbs in ``awdk``: ``broker``, ``host``, ``agent`` (and optional
    ``user`` when present in ``adk.aitherd.user``).
  - Downstream extensions plug additional verbs into ``build_parser(extra=...)``
    or via the ``aitherd.plugins`` entry-point group without coupling ``awdk``
    to downstream trees.

All exports are resolved lazily so ``python -m adk.aitherd.cli`` and
``python -m adk.aitherd.broker`` execute without ``runpy`` double-import
warnings, and top-level imports never eagerly pull ML or web frameworks.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "VERSION",
    "SubcommandRegistrar",
    "build_parser",
    "main",
    "resolve_host",
    "resolve_port",
]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from adk.aitherd import cli  # noqa: PLC0415

        return getattr(cli, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
