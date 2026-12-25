"""``aitherd agent`` -- AFRL-hardened local ADK agent server wrapper.

Wraps ``adk.server:main`` with loopback-by-default host/port resolution and
systemd ``LoadCredential=audit-signing-key`` propagation (AFRL G2/G10).
Keeps ``adk.server`` import strictly lazy so CLI parsing stays lightweight.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any, List, Optional, Tuple

from adk.aitherd.cli import resolve_host, resolve_port

DEFAULT_AGENT_PORT = 9001
AUDIT_CREDENTIAL_NAME = "audit-signing-key"
DEFAULT_AUDIT_SIGNING_KEY = "/etc/aither/audit-signing.key"


def init_audit_signing_key(
    key_path: str = DEFAULT_AUDIT_SIGNING_KEY,
    *,
    num_bytes: int = 32,
) -> Tuple[str, bool]:
    """Idempotently provision a CSPRNG audit signing key (mode ``0600``).

    Invoked on first boot by ``aitherd-agent-key-init.service`` before
    ``aitherd-agent.service`` loads ``LoadCredential=audit-signing-key``.
    Returns ``(key_path, created)``. Never overwrites an existing non-empty key
    and refuses symlinks.
    """
    if not key_path or not key_path.strip():
        raise ValueError("audit signing key path must not be empty")
    target = key_path.strip()
    if os.path.islink(target):
        raise ValueError(f"refusing symlink at audit signing key path: {target}")
    if os.path.isfile(target):
        try:
            existing = Path(target).read_text(encoding="utf-8").strip()
        except OSError:
            existing = ""
        if existing:
            with suppress(OSError):
                os.chmod(target, 0o600)
            return target, False

    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, mode=0o755, exist_ok=True)
        with suppress(OSError):
            if os.stat(parent).st_uid == os.geteuid():
                os.chmod(parent, 0o755)

    material = secrets.token_hex(max(32, int(num_bytes)))
    tmp = f"{target}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, (material + "\n").encode("ascii"))
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)
    return target, True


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
    if getattr(args, "init_key", False):
        key_target = (
            (getattr(args, "audit_key_file", "") or "").strip() or DEFAULT_AUDIT_SIGNING_KEY
        )
        path, created = init_audit_signing_key(key_target)
        state = "created" if created else "existing"
        print(f"aitherd-agent key-init: {state} ({path})")
        return 0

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
        "--init-key",
        action="store_true",
        help="Idempotently provision a 32-byte CSPRNG audit signing key (0600) and exit",
    )
    p.add_argument(
        "rest",
        nargs=argparse.REMAINDER,
        help="Additional arguments forwarded verbatim to adk.server",
    )
    p.set_defaults(func=_cmd_agent)
