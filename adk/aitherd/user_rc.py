"""Opt-in Remote Control manager (``user_rc``) inside ``aitherd-user``.

Absorbs ``awnix-rc.service`` and wires cleanly to ``GET /rc/status`` and
``POST /rc/off``:
  - Starts ONLY when ``AITHER_OFFLINE != 1`` AND ``~/.aither/auth.json`` exists
    and is non-empty (strict opt-in; zero outbound frames in offline/airgap mode
    or on unsigned-in boxes).
  - ``GET /rc/status`` is readable by the owner harness bearer, a scoped
    ``awconnect`` token (``GET /rc/status`` in ``AWCONNECT_PATHS``), or verified
    ``user.sock`` (``0600`` + ``SO_PEERCRED``).
  - ``POST /rc/off`` is **owner-only** (owner harness bearer or ``user.sock``;
    scoped ``awconnect`` tokens are refused with ``403``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger("adk.aitherd.user_rc")


def is_offline_env(env: Optional[Mapping[str, str]] = None) -> bool:
    src = os.environ if env is None else env
    return (src.get("AITHER_OFFLINE") or "").strip().lower() in ("1", "true", "yes", "on")


def resolve_auth_json_path(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    src = os.environ if env is None else env
    aither_home = (src.get("AITHER_HOME") or "").strip()
    if aither_home:
        return Path(aither_home).expanduser() / "auth.json"
    base = Path(home) if home is not None else Path.home()
    return base / ".aither" / "auth.json"


def default_rc_argv(
    harness_url: str,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Tuple[str, ...]]:
    src = os.environ if env is None else env
    path_env = src.get("PATH")
    for cand in (
        (src.get("AWNIX_RC_SYSTEM_ADK") or "").strip(),
        "/usr/local/bin/adk",
        "/usr/bin/adk",
        shutil.which("adk", path=path_env) or "",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return (cand, "rc", "--harness-url", harness_url)
    return None


class UserRCManager:
    """Managed opt-in Remote Control child process for ``aitherd-user``."""

    def __init__(
        self,
        *,
        home: Optional[Path] = None,
        env: Optional[Mapping[str, str]] = None,
        harness_url: str = "",
        command: Optional[Sequence[str]] = None,
        enabled: bool = True,
        on_state_change: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> None:
        self._env = dict(os.environ if env is None else env)
        self._home = Path(home) if home is not None else Path.home()
        self.auth_json_path = resolve_auth_json_path(home=self._home, env=self._env)
        user_port = (self._env.get("AWNIX_USER_PORT") or "").strip()
        legacy_harness_port = (self._env.get("AWNIX_HARNESS_PORT") or "").strip()
        if user_port:
            default_url = f"http://127.0.0.1:{user_port}/harness"
        elif legacy_harness_port:
            default_url = f"http://127.0.0.1:{legacy_harness_port}"
        else:
            default_url = "http://127.0.0.1:10001/harness"
        self.harness_url = (
            harness_url.strip()
            or (self._env.get("AITHER_HARNESS_URL") or "").strip()
            or default_url
        )
        self._command: Optional[Tuple[str, ...]] = tuple(command) if command else None
        self.enabled = bool(enabled)
        self._on_state_change = on_state_change

        self._process: Optional[asyncio.subprocess.Process] = None
        self._reap_task: Optional[asyncio.Task[Any]] = None
        self.reason: str = "idle"
        self.started_at: Optional[float] = None
        self.stopped_at: Optional[float] = None
        self.start_attempts: int = 0

    @property
    def offline(self) -> bool:
        return is_offline_env(self._env)

    @property
    def signed_in(self) -> bool:
        try:
            if not self.auth_json_path.is_file():
                return False
            return bool(self.auth_json_path.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeDecodeError):
            return False

    @property
    def active(self) -> bool:
        return self._process is not None and self._process.returncode is None

    def can_start(self) -> Tuple[bool, str]:
        """Strict opt-in gate: NEVER start offline or without non-empty ``auth.json``."""
        if not self.enabled:
            return False, "disabled"
        if self.offline:
            return False, "offline_mode"
        if not self.signed_in:
            return False, "not_signed_in"
        argv = self._command or default_rc_argv(self.harness_url, env=self._env)
        if not argv:
            return False, "adk_missing"
        return True, "eligible"

    async def maybe_start(self) -> bool:
        """Start managed RC subprocess iff strictly eligible (never crashes on OSError)."""
        ok, why = self.can_start()
        if not ok:
            self.reason = why
            return False
        if self.active:
            return True

        argv = self._command or default_rc_argv(self.harness_url, env=self._env)
        assert argv is not None
        child_env = dict(self._env)
        child_env["PYTHONUSERBASE"] = "/nonexistent"
        child_env["AITHER_HARNESS_URL"] = self.harness_url

        self.start_attempts += 1
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=child_env,
                start_new_session=True,
            )
        except OSError as exc:
            self._process = None
            self.reason = "spawn_failed"
            logger.warning("user_rc spawn failed for %s: %s", argv[0], exc)
            if self._on_state_change is not None:
                self._on_state_change(self.status())
            return False
        self._process = proc
        self._reap_task = asyncio.create_task(
            self._watch_exit(proc),
            name="aitherd-user-rc-reap",
        )
        self.started_at = time.time()
        self.stopped_at = None
        self.reason = "running"
        if self._on_state_change is not None:
            self._on_state_change(self.status())
        return True

    async def _watch_exit(self, proc: asyncio.subprocess.Process) -> None:
        try:
            await proc.wait()
        except asyncio.CancelledError:
            raise
        if self._process is proc and self.reason == "running":
            self.reason = "exited"

    async def turn_off(self, *, reason: str = "stopped_by_operator") -> Dict[str, Any]:
        """Stop the managed RC subprocess cleanly (wired to ``POST /rc/off``)."""
        was_active = self.active
        if self._reap_task is not None:
            self._reap_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._reap_task
            self._reap_task = None
        proc = self._process
        self._process = None
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        self.stopped_at = time.time()
        self.reason = reason
        snap = self.status()
        snap["was_active"] = was_active
        if self._on_state_change is not None:
            self._on_state_change(snap)
        return snap

    def status(self) -> Dict[str, Any]:
        """Return ``GET /rc/status`` JSON snapshot."""
        is_running = self.active
        if not is_running and self.reason == "running":
            self.reason = "exited"
        return {
            "ok": True,
            "active": is_running,
            "pid": self._process.pid if is_running and self._process is not None else None,
            "reason": self.reason,
            "offline": self.offline,
            "signed_in": self.signed_in,
            "harness_url": self.harness_url,
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
        }
