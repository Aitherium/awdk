"""Narrow freeze & inverted-verb extension hook for ``aitherd``.

Mirrors ``daemon_entry.py`` so downstream bundles can reach into ``awdk`` and
plug in extra verbs (such as ``core`` or ``saga``) via ``build_parser(extra=...)``
and ``main(argv, extra=...)`` while keeping ``awdk`` strictly public-safe.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Iterable, Sequence

# When imported as a bare module from awdk/packaging, ensure the sibling
# package root (containing `adk/`) is importable in source checkouts.
_AWDK_ROOT = Path(__file__).resolve().parent.parent
if (_AWDK_ROOT / "adk").is_dir() and str(_AWDK_ROOT) not in sys.path:
    sys.path.insert(0, str(_AWDK_ROOT))

from adk.aitherd.cli import (  # noqa: E402
    VERSION,
    SubcommandRegistrar,
    resolve_host,
    resolve_port,
)
from adk.aitherd.cli import (  # noqa: E402
    build_parser as _cli_build_parser,
)
from adk.aitherd.cli import (  # noqa: E402
    main as _cli_main,
)

# Compatibility aliases matching daemon_entry._host / daemon_entry._port.
_host = resolve_host
_port = resolve_port


def build_parser(
    extra: SubcommandRegistrar | Iterable[SubcommandRegistrar] | None = None,
    *,
    load_entry_points: bool = True,
):
    return _cli_build_parser(extra=extra, load_entry_points=load_entry_points)


def main(
    argv: Sequence[str] | None = None,
    extra: SubcommandRegistrar | Iterable[SubcommandRegistrar] | None = None,
    *,
    load_entry_points: bool = True,
) -> int:
    return _cli_main(argv=argv, extra=extra, load_entry_points=load_entry_points)


__all__ = [
    "VERSION",
    "SubcommandRegistrar",
    "build_parser",
    "main",
    "resolve_host",
    "resolve_port",
    "_host",
    "_port",
]


if __name__ == "__main__":
    sys.exit(main())
