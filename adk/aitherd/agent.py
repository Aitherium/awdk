"""``aitherd agent`` -- AFRL-hardened local ADK agent server wrapper.

Wraps ``adk.server:main`` with loopback-by-default host/port resolution and
systemd ``LoadCredential=audit-signing-key`` propagation (AFRL G2/G10).
Keeps ``adk.server`` import strictly lazy so CLI parsing stays lightweight.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, List, Optional

from adk.aitherd.cli import resolve_host, resolve_port

DEFAULT_AGENT_PORT = 9001
AUDIT_CREDENTIAL_NAME = "audit-signing-key"


def resolve_audit_signing_key_path(
    explicit: str = "",
    environ: Optional[dict[str, str]] = None,
) -> Optional[str]:
    """Locate the audit signing key from flag, env, or systemd CREDENTIALS_DIRECTORY."""
    env = os.environ if environ is None else environ
    if explicit and explicit.strip():
        return explicit.strip()
    from_env = env.get("AITHER_AUDIT_SIGNING_KEY_FILE", "").strip()
    if from_env:
        return from_env
    cred_dir = env.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir:
        candidate = Path(cred_dir) / AUDIT_CREDENTIAL_NAME
        if candidate.is_file():
            return str(candidate)
    return None


def build_server_argv(args: argparse.Namespace) -> List[str]:
    """Translate ``aitherd agent`` flags into ``adk.server`` argv."""
    rest = list(getattr(args, "rest", None) or [])
    if rest and rest[0] == "--":
        rest = rest[1:]

    argv: List[str] = []
    has_host = any(tok == "--host" or tok.startswith("--host=") for tok in rest)
    has_port = any(tok == "--port" or tok.startswith("--port=") for tok in rest)

    if not has_host:
        argv.extend(["--host", resolve_host(getattr(args, "host", ""), default="127.0.0.1")])
    if not has_port:
        argv.extend(
            ["--port", str(resolve_port(getattr(args, "port", 0), default=DEFAULT_AGENT_PORT))]
        )
    argv.extend(rest)
    return argv


def propagate_audit_signing_key(
    explicit: str = "",
    environ: Optional[dict[str, str]] = None,
) -> Optional[str]:
    """Propagate ``LoadCredential=audit-signing-key`` into ``AITHER_AUDIT_SIGNING_KEY``.

    ``adk.compliance.air_gap`` and ``adk.compliance.attestation`` read the key
    material from ``AITHER_AUDIT_SIGNING_KEY``. Loads the stripped credential
    contents without ever logging the secret, while also recording
    ``AITHER_AUDIT_SIGNING_KEY_FILE``.
    """
    env = os.environ if environ is None else environ
    key_path = resolve_audit_signing_key_path(explicit, environ=env)
    if not key_path:
        return None
    env["AITHER_AUDIT_SIGNING_KEY_FILE"] = key_path
    if not env.get("AITHER_AUDIT_SIGNING_KEY", "").strip():
        try:
            key_material = Path(key_path).read_text(encoding="utf-8").strip()
        except OSError:
            return key_path
        if key_material:
            env["AITHER_AUDIT_SIGNING_KEY"] = key_material
    return key_path


def _cmd_agent(args: argparse.Namespace) -> int:
    propagate_audit_signing_key(getattr(args, "audit_key_file", ""), environ=os.environ)

    from adk.server import main as server_main  # noqa: PLC0415

    server_argv = build_server_argv(args)
    prev_argv = sys.argv
    try:
        sys.argv = ["aitherd-agent"] + server_argv
        result = server_main()
    finally:
        sys.argv = prev_argv
    return int(result) if isinstance(result, int) else 0


def register_subcommand(subparsers: Any) -> None:
    """Register the ``agent`` verb on ``aitherd``."""
    p = subparsers.add_parser(
        "agent",
        help="Run the loopback-only local ADK agent server (wraps adk.server)",
    )
    p.add_argument(
        "--host",
        default="",
        help="Bind address (default: AITHER_HOST or 127.0.0.1)",
    )
    p.add_argument(
        "--port",
        type=int,
        default=0,
        help=f"Listen port (default: AITHER_PORT or {DEFAULT_AGENT_PORT})",
    )
    p.add_argument(
        "--audit-key-file",
        default="",
        help="Path to audit signing key (default: $CREDENTIALS_DIRECTORY/audit-signing-key)",
    )
    p.add_argument(
        "rest",
        nargs=argparse.REMAINDER,
        help="Additional arguments forwarded verbatim to adk.server",
    )
    p.set_defaults(func=_cmd_agent)
