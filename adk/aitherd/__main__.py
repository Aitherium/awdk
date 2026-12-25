"""Module entrypoint for ``python -m adk.aitherd``."""

from __future__ import annotations

import sys

from adk.aitherd.cli import main

if __name__ == "__main__":
    sys.exit(main())
