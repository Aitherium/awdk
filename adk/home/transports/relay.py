"""Relay DM transport for Hearth (``adk home serve --channels relay``).

Re-exports :class:`adk.home.serve.OwnerRelayClient` as :class:`RelayTransport` so
lazy transport discovery in ``adk.home.cli`` resolves ``adk.home.transports.relay``
consistently with the other channel modules.
"""

from __future__ import annotations

from ..serve import OwnerRelayClient as RelayTransport

__all__ = ["RelayTransport"]
