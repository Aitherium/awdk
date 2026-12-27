"""Unified ``aitherd`` CLI with inverted-verb plugin registration.

Plugin contract (shared across built-in and downstream extension verbs):

    def register_subcommand(subparsers: Any) -> None:
        p = subparsers.add_parser("myverb", help="...")
        ...
        p.set_defaults(func=_cmd_myverb)  # (argparse.Namespace) -> int

``build_parser(extra=...)`` attaches:
  1. Built-in host/agent verbs: ``broker``, ``host``, ``agent``.
  2. Optional peer verb ``user`` if ``adk.aitherd.user`` is installed.
  3. Optional external plugins discovered via the ``aitherd.plugins``
     ``importlib.metadata`` entry-point group (when ``load_entry_points=True``).
  4. Explicit ``extra`` registrar callback (or sequence of callbacks) passed by
     a downstream entry point (inverted-verb pattern).
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import os
import sys
from typing import Any, Callable, Iterable, Sequence

VERSION = "1.0.0"

SubcommandRegistrar = Callable[[Any], None]

_BUILTIN_MODULES = (
    "adk.aitherd.broker",
    "adk.aitherd.host",
    "adk.aitherd.fleet",
    "adk.aitherd.feeds_policy",
    "adk.aitherd.agent",
)
_OPTIONAL_PEER_MODULES = (
    "adk.aitherd.user",
)
_ENTRY_POINT_GROUP = "aitherd.plugins"


def resolve_host(explicit: str = "", default: str = "127.0.0.1") -> str:
    """Resolve bind host: explicit flag -> AITHER_HOST -> loopback default."""
    if explicit and explicit.strip():
        return explicit.strip()
    env = os.environ.get("AITHER_HOST", "").strip()
    return env or default


def resolve_port(explicit: int = 0, default: int = 0) -> int:
    """Resolve listen port: explicit flag -> AITHER_PORT -> caller default."""
    if explicit:
        return int(explicit)
    env = os.environ.get("AITHER_PORT", "").strip()
    if env.isdigit():
        return int(env)
    return int(default)


def _iter_entry_point_registrars() -> list[SubcommandRegistrar]:
    """Load optional ``aitherd.plugins`` entry-point registrars (Python 3.10+)."""
    registrars: list[SubcommandRegistrar] = []
    try:
        eps = importlib.metadata.entry_points(group=_ENTRY_POINT_GROUP)
    except TypeError:
        # Defensive fallback for older importlib.metadata shims.
        all_eps = importlib.metadata.entry_points()
        eps = all_eps.get(_ENTRY_POINT_GROUP, ())  # type: ignore[assignment]
    except Exception:
        return registrars

    for ep in eps:
        try:
            loaded = ep.load()
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"aitherd: skipping plugin entry point {ep.name!r}: {exc}\n")
            continue
        if callable(loaded):
            registrars.append(loaded)
        elif hasattr(loaded, "register_subcommand") and callable(loaded.register_subcommand):
            registrars.append(loaded.register_subcommand)
    return registrars


def _normalize_extra(
    extra: SubcommandRegistrar | Iterable[SubcommandRegistrar] | None,
) -> list[SubcommandRegistrar]:
    if extra is None:
        return []
    if callable(extra):
        return [extra]
    out: list[SubcommandRegistrar] = []
    for item in extra:
        if not callable(item):
            raise TypeError(f"aitherd plugin registrar must be callable, got {type(item).__name__}")
        out.append(item)
    return out


def build_parser(
    extra: SubcommandRegistrar | Iterable[SubcommandRegistrar] | None = None,
    *,
    load_entry_points: bool = True,
) -> argparse.ArgumentParser:
    """Build the unified ``aitherd`` argument parser."""
    ap = argparse.ArgumentParser(
        prog="aitherd",
        description="AitherOS unified control-plane daemon.",
    )
    ap.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    for mod_name in _BUILTIN_MODULES:
        mod = importlib.import_module(mod_name)
        mod.register_subcommand(sub)

    for mod_name in _OPTIONAL_PEER_MODULES:
        try:
            mod = importlib.import_module(mod_name)
        except ModuleNotFoundError as exc:
            if exc.name == mod_name:
                continue
            raise
        reg = getattr(mod, "register_subcommand", None)
        if callable(reg):
            reg(sub)

    if load_entry_points:
        for reg in _iter_entry_point_registrars():
            reg(sub)

    for reg in _normalize_extra(extra):
        reg(sub)

    return ap


def main(
    argv: Sequence[str] | None = None,
    extra: SubcommandRegistrar | Iterable[SubcommandRegistrar] | None = None,
    *,
    load_entry_points: bool = True,
) -> int:
    """CLI entry point for ``aitherd``."""
    parser = build_parser(extra=extra, load_entry_points=load_entry_points)
    parsed = parser.parse_args(list(argv) if argv is not None else sys.argv[1:])
    handler = getattr(parsed, "func", None)
    if not callable(handler):
        parser.print_help(sys.stderr)
        return 2
    rc = handler(parsed)
    return int(rc) if isinstance(rc, int) else 0


if __name__ == "__main__":
    sys.exit(main())
