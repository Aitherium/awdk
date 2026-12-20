"""Standalone service-endpoint resolution for the public ADK.

This is the standalone replacement for the monorepo's internal port resolver
(which reads a server-side service registry).  The public ADK has no such
registry and must not depend on AitherOS internals, so endpoints are resolved
from environment variables with sensible localhost defaults:

* ``AITHER_<NAME>_URL`` — full base URL for a service (wins if set)
* ``AITHER_<NAME>_PORT`` — port override
* ``AITHER_SERVICE_HOST`` — host for the localhost-default URLs (default ``localhost``)

An agent built with this kit connects to a *running* AitherOS instance over the
network (or the public gateway); it never imports monorepo code.
"""

from __future__ import annotations

import os

# Conventional local ports for AitherOS services an ADK agent may connect to.
# These are defaults only — env vars always win, and callers may pass their own
# default.  Kept here so the kit works out-of-the-box against a localhost stack.
_DEFAULT_PORTS: dict[str, int] = {
    "Node": 8090,
    "Mind": 8088,
    "Pulse": 8081,
    "Sense": 8096,
    "TimeSense": 8141,
    "Flow": 8164,
    "AitherFlow": 8164,
    "Cortex": 8139,
    "Harvest": 8108,
    "Judge": 8089,
    "Trainer": 8107,
    "Evolution": 8133,
    "Reasoning": 8093,
    "A2A": 8127,
    "LlamaCpp": 8080,
}


def _env_key(name: str) -> str:
    return name.upper().replace("-", "_").replace(" ", "_")


def get_port(name: str, default: int | None = None) -> int:
    """Resolve a service port from ``AITHER_<NAME>_PORT`` env, *default*, or convention."""
    env = os.getenv(f"AITHER_{_env_key(name)}_PORT")
    if env:
        try:
            return int(env)
        except ValueError:
            pass
    if default is not None:
        return int(default)
    return int(_DEFAULT_PORTS.get(name, 8080))


def get_service_url(name: str, default_port: int | None = None) -> str:
    """Resolve a service base URL.

    ``AITHER_<NAME>_URL`` wins; otherwise build ``http://<host>:<port>`` from
    ``AITHER_SERVICE_HOST`` (default ``localhost``) and the resolved port.
    """
    url = os.getenv(f"AITHER_{_env_key(name)}_URL")
    if url:
        return url.rstrip("/")
    host = os.getenv("AITHER_SERVICE_HOST", "localhost")
    return f"http://{host}:{get_port(name, default_port)}"


# Documented stable port range scanned/used by awdk local services. Third-party
# local tools (e.g. Wesyn) can safely bind outside ADK_PORT_SCAN_RANGE and
# ADK_RESERVED_PORTS (e.g. 8211–8280 or 3200–3299) without colliding with awdk.
ADK_PORT_SCAN_RANGE: tuple[int, int] = (8080, 8099)
ADK_RESERVED_PORTS: frozenset[int] = frozenset({
    8000, 8001, 8080, 8081, 8088, 8089, 8090, 8092, 8093, 8096,
    8107, 8108, 8120, 8127, 8133, 8139, 8141, 8150, 8164, 8199,
    8200, 8201, 8202, 8203, 8209, 8287, 8362, 8369, 8889, 9001,
})


ADK_SAFE_EXTERNAL_PORT_RANGE: tuple[int, int] = (3000, 7999)
ADK_SCAN_PORTS: frozenset[int] = ADK_RESERVED_PORTS | frozenset({47931})


def llamacpp_url() -> str:
    """Resolve the local llama-server base URL (``AITHER_LLAMACPP_URL``, default :8200)."""
    return (os.getenv("AITHER_LLAMACPP_URL") or "http://127.0.0.1:8200").rstrip("/")


__all__ = [
    "ADK_PORT_SCAN_RANGE",
    "ADK_RESERVED_PORTS",
    "ADK_SAFE_EXTERNAL_PORT_RANGE",
    "ADK_SCAN_PORTS",
    "get_port",
    "get_service_url",
    "llamacpp_url",
]
