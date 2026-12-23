"""Real PTY sessions — an actual terminal, not a fake one.

The terminal app shipped in the Living OS desktop today
(``AitherVeil/src/components/os/apps/terminal.tsx``) is a 142-line ``switch``
over hardcoded strings; only its ``node`` command touches the network. This
module is the replacement substrate: a genuine pseudo-terminal with a real
shell behind it, job control, colours, curses apps, the lot.

Two flavours, one implementation
--------------------------------
- **local**   a shell on this host (pwsh/bash), for driving the machine.
- **sandbox** ``docker exec -it <container> /bin/bash`` — a real Linux TTY
  inside a dev-workspace container. The container is allocated a genuine PTY by
  Docker, so ``top``, ``vim`` and ``less`` behave. This is what makes "linux in
  a terminal" true rather than a shell-shaped chat box.

Both are the same class with different argv, because the only thing that
differs is what is on the other end of the pty.

Platform reality
----------------
``pty`` is POSIX-only; Windows needs ConPTY via ``pywinpty``. Both are wrapped
behind :class:`_PtyBackend`. If neither is importable the session FAILS LOUDLY
at start with an install hint — it never silently degrades to a pipe, because a
pipe-backed "terminal" is precisely the fake terminal this replaces: it looks
right until you run something interactive.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from adk.connectors import ConnectorEnvError
from adk.harnesses.events import EventKind, HarnessEvent, error, notice
from adk.harnesses.models import MANAGED_VARS
from adk.harnesses.registry import resolve_binary
from adk.harnesses.session import HarnessSession, SessionState

#: How much to read per pty read() call.
_READ_SIZE = 65536

#: Pause between typing a submitted line and pressing Enter, so a TUI's paste detection
#: sees two events (text, then a key) rather than one burst. See ``submit``.
SUBMIT_ENTER_DELAY_S = float(os.environ.get("AITHER_PTY_SUBMIT_ENTER_DELAY", "0.15"))


class PtyUnavailableError(RuntimeError):
    """No pty backend on this platform. Raised loudly, never worked around."""


class _PtyBackend:
    """Thin uniform wrapper over pywinpty (Windows) and ptyprocess/pty (POSIX)."""

    def __init__(self, proc: Any, kind: str) -> None:
        self._proc = proc
        self.kind = kind

    @classmethod
    def spawn(
        cls,
        argv: list[str],
        *,
        cwd: str,
        env: dict[str, str],
        rows: int,
        cols: int,
    ) -> "_PtyBackend":
        if sys.platform == "win32":
            try:
                from winpty import PtyProcess  # type: ignore[import-not-found]
            except ImportError as exc:
                raise PtyUnavailableError(
                    "pywinpty is required for terminal sessions on Windows: "
                    "pip install pywinpty"
                ) from exc
            proc = PtyProcess.spawn(
                argv, cwd=cwd or None, env=env, dimensions=(rows, cols)
            )
            return cls(proc, "winpty")

        try:
            from ptyprocess import PtyProcessUnicode  # type: ignore[import-not-found]
        except ImportError as exc:
            raise PtyUnavailableError(
                "ptyprocess is required for terminal sessions: pip install ptyprocess"
            ) from exc
        proc = PtyProcessUnicode.spawn(
            argv, cwd=cwd or None, env=env, dimensions=(rows, cols)
        )
        return cls(proc, "ptyprocess")

    def read(self, size: int = _READ_SIZE) -> str:
        return self._proc.read(size)

    def write(self, data: str) -> int:
        return self._proc.write(data)

    def isalive(self) -> bool:
        return bool(self._proc.isalive())

    def setwinsize(self, rows: int, cols: int) -> None:
        setter = getattr(self._proc, "setwinsize", None)
        if setter is not None:
            setter(rows, cols)

    def terminate(self, force: bool = False) -> None:
        self._proc.terminate(force)

    @property
    def exitstatus(self) -> Optional[int]:
        return getattr(self._proc, "exitstatus", None)


_DESKTOP_ENV_KEYS = (
    "WAYLAND_DISPLAY",
    "DISPLAY",
    "HYPRLAND_INSTANCE_SIGNATURE",
    "XDG_CURRENT_DESKTOP",
    "XDG_SESSION_TYPE",
    "BROWSER",
)


def _read_systemd_user_env() -> dict[str, str]:
    """Read live desktop session variables from systemd --user (fail-soft, bounded)."""
    if not shutil.which("systemctl"):
        return {}
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=0.5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k in _DESKTOP_ENV_KEYS and v:
            out[k] = v
    return out


def _hydrate_linux_desktop_env(
    env: dict[str, str],
    *,
    runtime_dir: Optional[Path] = None,
    x11_dir: Optional[Path] = None,
    systemd_env: Optional[dict[str, str]] = None,
) -> dict[str, str]:
    """Backfill live Wayland/X11/BROWSER env for PTYs spawned by early-boot systemd daemons.

    ``adk-harness.service`` often starts at ``default.target`` before the Wayland compositor
    imports ``WAYLAND_DISPLAY`` / ``DISPLAY`` into systemd; without this backfill, browsers
    launched from terminal tabs fail to connect to Wayland.
    """
    if not sys.platform.startswith("linux"):
        return env
    if env.get("SSH_CONNECTION") or env.get("SSH_TTY"):
        return env

    rt = runtime_dir
    if rt is None:
        raw_rt = (env.get("XDG_RUNTIME_DIR") or "").strip()
        if raw_rt:
            rt = Path(raw_rt)
        elif hasattr(os, "getuid"):
            rt = Path(f"/run/user/{os.getuid()}")
    xdir = x11_dir if x11_dir is not None else Path("/tmp/.X11-unix")

    wd = (env.get("WAYLAND_DISPLAY") or "").strip()
    wd_valid = bool(wd and rt is not None and (rt / wd).exists())
    disp = (env.get("DISPLAY") or "").strip()
    sig = (env.get("HYPRLAND_INSTANCE_SIGNATURE") or "").strip()
    sig_valid = bool(sig and rt is not None and (rt / "hypr" / sig / ".socket.sock").exists())

    sd = systemd_env if systemd_env is not None else _read_systemd_user_env()

    if not wd_valid:
        sd_wd = sd.get("WAYLAND_DISPLAY", "").strip()
        if sd_wd and (rt is None or (rt / sd_wd).exists()):
            env["WAYLAND_DISPLAY"] = sd_wd
            wd_valid = True
    if not wd_valid and rt is not None and rt.is_dir():
        try:
            cands = sorted(
                (p for p in rt.glob("wayland-*") if not p.name.endswith(".lock") and p.is_socket()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            cands = []
        if cands:
            env["WAYLAND_DISPLAY"] = cands[0].name

    if not disp:
        sd_disp = sd.get("DISPLAY", "").strip()
        if sd_disp:
            env["DISPLAY"] = sd_disp
        elif xdir.is_dir():
            try:
                xcands = sorted(
                    (p for p in xdir.glob("X*") if p.name[1:].isdigit()),
                    key=lambda p: int(p.name[1:]),
                )
            except OSError:
                xcands = []
            if xcands:
                env["DISPLAY"] = f":{xcands[0].name[1:]}"

    if not sig_valid:
        sd_sig = sd.get("HYPRLAND_INSTANCE_SIGNATURE", "").strip()
        if sd_sig and (rt is None or (rt / "hypr" / sd_sig / ".socket.sock").exists()):
            env["HYPRLAND_INSTANCE_SIGNATURE"] = sd_sig
        elif rt is not None and (rt / "hypr").is_dir():
            try:
                hcands = sorted(
                    (rt / "hypr").iterdir(),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
            except OSError:
                hcands = []
            for cand in hcands:
                if (cand / ".socket.sock").exists():
                    env["HYPRLAND_INSTANCE_SIGNATURE"] = cand.name
                    break

    for key in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE"):
        if not env.get(key) and sd.get(key):
            env[key] = sd[key]

    sd_browser = sd.get("BROWSER", "").strip()
    if sd_browser:
        env["BROWSER"] = sd_browser

    return env


def default_shell_argv() -> list[str]:
    """The best interactive shell available on this host."""
    if sys.platform == "win32":
        for candidate in ("pwsh.exe", "powershell.exe", "cmd.exe"):
            found = shutil.which(candidate)
            if found:
                return [found]
        return ["cmd.exe"]
    for candidate in (os.environ.get("SHELL", ""), "bash", "sh"):
        if candidate:
            found = shutil.which(candidate)
            if found:
                return [found, "-l"] if candidate != "sh" else [found]
    return ["/bin/sh"]


class PtyHarnessSession(HarnessSession):
    """A :class:`HarnessSession` whose child is behind a real pseudo-terminal.

    Output is emitted as ``TEXT_DELTA`` events carrying raw bytes-as-text with
    ANSI sequences INTACT. xterm.js on the front-end renders them directly; a
    consumer that wants plain text can strip escapes itself. Stripping here
    would throw away exactly the information that makes a terminal a terminal.
    """

    def __init__(self, *args: Any, rows: int = 30, cols: int = 100, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.rows = rows
        self.cols = cols
        self._pty: Optional[_PtyBackend] = None

    # ── lifecycle ───────────────────────────────────────────────────────────

    def start(self) -> None:
        self._emit(
            HarnessEvent(
                kind=EventKind.SESSION_STARTING,
                text=self.spec.label,
                data={
                    "harness": self.spec.id,
                    "transport": self.spec.transport.value,
                    "cwd": self.config.cwd,
                    "rows": self.rows,
                    "cols": self.cols,
                },
            )
        )
        argv = self._resolve_argv()
        if argv is None:
            return

        try:
            env = self._scrub_program_env(self._child_env())
        except ConnectorEnvError as exc:
            self.state = SessionState.FAILED
            self._emit(error(f"terminal not started: {exc}", connector_env=True))
            self._emit(HarnessEvent(kind=EventKind.SESSION_EXITED, data={"exit_code": None}))
            return
        # A pty session IS a terminal; advertise one so curses apps behave.
        env = _hydrate_linux_desktop_env(env)
        env.setdefault("TERM", "xterm-256color")
        env.setdefault("COLORTERM", "truecolor")
        env["COLUMNS"] = str(self.cols)
        env["LINES"] = str(self.rows)

        try:
            self._pty = _PtyBackend.spawn(
                argv,
                cwd=self.config.cwd or os.getcwd(),
                env=env,
                rows=self.rows,
                cols=self.cols,
            )
        except PtyUnavailableError as exc:
            self.state = SessionState.FAILED
            self._emit(error(str(exc), install_hint="pip install pywinpty ptyprocess"))
            self._emit(HarnessEvent(kind=EventKind.SESSION_EXITED, data={"exit_code": None}))
            return
        except (OSError, ValueError) as exc:
            self.state = SessionState.FAILED
            self._emit(error(f"failed to open terminal: {exc}", argv=argv[:3]))
            self._emit(HarnessEvent(kind=EventKind.SESSION_EXITED, data={"exit_code": None}))
            return

        self.state = SessionState.READY
        self._emit(
            HarnessEvent(
                kind=EventKind.SESSION_READY,
                text=" ".join(argv[:3]),
                data={
                    "pty": self._pty.kind,
                    "argv": argv,
                    "rows": self.rows,
                    "cols": self.cols,
                },
            )
        )
        thread = threading.Thread(target=self._pump_pty, name=f"pty-{self.id}", daemon=True)
        thread.start()
        self._threads.append(thread)

    def _scrub_program_env(self, env: dict[str, str]) -> dict[str, str]:
        """A PROGRAM harness (claude-tty) never inherits the daemon's model wiring.

        ``_child_env`` copies ``os.environ`` verbatim. The daemon may itself be running
        under a bridge profile (ANTHROPIC_BASE_URL at a fleet model); a shell session
        inheriting that is the owner's business, but a Claude Code tab spawned here
        would silently run its brain on a 32k window that cannot hold the repo's
        always-on prompt. Scrubbed for the harnesses that declare no model binding
        AND build their own argv -- i.e. the program harnesses, not the shells.
        """
        if self.spec.build_argv is None or self.spec.supports_model_binding:
            return env
        for var in MANAGED_VARS:
            env.pop(var, None)
        return env

    def _resolve_argv(self) -> Optional[list[str]]:
        """Build argv for this terminal flavour, or fail loudly."""
        if self.spec.id == "sandbox":
            container = (self.config.target or "").strip()
            if not container:
                self.state = SessionState.FAILED
                self._emit(error("sandbox terminal requires a target container"))
                self._emit(
                    HarnessEvent(kind=EventKind.SESSION_EXITED, data={"exit_code": None})
                )
                return None
            docker = shutil.which("docker")
            if not docker:
                self.state = SessionState.FAILED
                self._emit(error("docker is not installed on this host"))
                self._emit(
                    HarnessEvent(kind=EventKind.SESSION_EXITED, data={"exit_code": None})
                )
                return None
            shell = self.config.extra_args[0] if self.config.extra_args else "/bin/bash"
            return [docker, "exec", "-it", container, shell]

        if self.spec.build_argv is not None:
            # A pty harness that is a PROGRAM (claude-tty), not a shell: the spec builds
            # argv exactly as the structured harnesses do, and argv[0] goes through
            # resolve_binary so the npm .cmd shim becomes the real .exe -- ConPTY then
            # runs the program itself, and an interrupt reaches it, not a cmd.exe wrapper.
            path = resolve_binary(self.spec)
            if not path:
                self.state = SessionState.FAILED
                self._emit(
                    error(
                        f"{self.spec.label} is not installed on this host.",
                        harness=self.spec.id,
                        install_hint=self.spec.install_hint,
                    )
                )
                self._emit(
                    HarnessEvent(kind=EventKind.SESSION_EXITED, data={"exit_code": None})
                )
                return None
            launch = self._launch_spec()
            if launch.resume_session_id:
                # Resuming: the program's id IS the one we were handed.
                self.harness_session_id = launch.resume_session_id
            elif self.spec.supports_resume:
                # ONE id for one Claude Code. Minted here, handed to the program as
                # --session-id, so the daemon row and the transcript the program writes
                # under its own state dir share it and the session directory folds them
                # (session_directory.py) instead of listing the same tab twice with two
                # steer capabilities.
                self.harness_session_id = str(uuid.uuid4())
                launch.session_id = self.harness_session_id
            launch.title = self.config.title
            argv = self.spec.argv(launch)
            argv[0] = path
            return argv

        if self.config.extra_args:
            return list(self.config.extra_args)
        return default_shell_argv()

    # ── I/O ─────────────────────────────────────────────────────────────────

    def _pump_pty(self) -> None:
        pty = self._pty
        if pty is None:
            return
        while True:
            try:
                chunk = pty.read(_READ_SIZE)
            except EOFError:
                break
            except (OSError, ValueError) as exc:
                self._emit(error(f"terminal read failed: {exc}"))
                break
            if not chunk:
                if not pty.isalive():
                    break
                time.sleep(0.02)
                continue
            chunk = self._answer_conpty_handshake(pty, chunk)
            if chunk:
                self._emit(HarnessEvent(kind=EventKind.TEXT_DELTA, text=chunk))
        code = pty.exitstatus
        self.exit_code = code
        self.state = SessionState.EXITED
        self._emit(
            HarnessEvent(
                kind=EventKind.SESSION_EXITED, text=f"exit {code}", data={"exit_code": code}
            )
        )
        self._closed.set()

    #: ConPTY's startup Device Attributes query, and the VT100 reply it waits for.
    _DA1_QUERY = "[c"
    _DA1_REPLY = "[?1;0c"
    #: Startup bytes within which the DA1 query is the handshake, not program output.
    _HANDSHAKE_WINDOW = 4096

    def _answer_conpty_handshake(self, pty: Any, chunk: str) -> str:
        """Answer ConPTY's startup DA1 query here, and drop it from the stream.

        WHY (measured 2026-10-10, pywinpty 3.0.5, Windows 11): ConPTY opens with
        ``ESC[c`` and holds ALL further output until the terminal answers. Nothing
        answered unless an xterm.js happened to be attached at that instant, so a
        terminal opened from the OS IDE (or any headless client) printed
        "PowerShell 7.6.6" and then nothing, ever. The daemon is the terminal's
        owner, so it answers; the query is stripped so a renderer that attaches
        later does not answer a second time into the shell's input.
        """
        if getattr(pty, "kind", "") != "winpty" or getattr(self, "_da1_done", False):
            return chunk
        seen = getattr(self, "_handshake_seen", 0)
        if seen > self._HANDSHAKE_WINDOW:
            self._da1_done = True
            return chunk
        self._handshake_seen = seen + len(chunk)
        if self._DA1_QUERY not in chunk:
            return chunk
        self._da1_done = True
        try:
            pty.write(self._DA1_REPLY)
        except (OSError, ValueError) as exc:
            self._emit(notice(f"terminal handshake reply failed: {exc}"))
            return chunk
        return chunk.replace(self._DA1_QUERY, "", 1)

    def send(self, text: str) -> bool:
        """Write raw input to the terminal. No newline is added.

        A terminal takes KEYSTROKES, not messages: the caller decides whether a
        payload ends in ``\\r``. Appending one here would make it impossible to
        send a bare Ctrl-C or answer a single-key prompt.
        """
        pty = self._pty
        if pty is None or not pty.isalive():
            self._emit(error("terminal is not running"))
            return False
        try:
            pty.write(text)
        except (OSError, ValueError) as exc:
            self._emit(error(f"terminal write failed: {exc}"))
            return False
        return True

    def submit(self, text: str) -> bool:
        """Type ``text`` as ONE line and press Enter.

        ``send`` stays raw (a bare Ctrl-C, a single-key answer, the awsh pty attach
        forwarding keystrokes verbatim all depend on it). This is the message-shaped
        sibling a dispatcher wants: newline runs collapse to one space because the one
        shape known to submit in Claude Code's input box is a single line ending in
        ``\r`` -- what a multi-line paste does there is unmeasured, and a steer that
        half-submits is worse than one that arrives as a long line. Whitespace-only
        text is refused (there is nothing to submit) rather than sending a bare Enter,
        which would answer whatever prompt happened to be open.
        """
        line = " ".join(part.strip() for part in text.splitlines() if part.strip())
        if not line:
            return False
        # The Enter is its OWN keystroke, after a beat. Measured 2026-09-19 against
        # Claude Code 2.1.278: ``line + "\r"`` in ONE write submitted a 50-character
        # prompt and left an 83-character one sitting in the input box forever -- a burst
        # that size is read as a PASTE, and the trailing CR becomes part of the pasted
        # text instead of the key that submits it. The receipt said "the agent has it
        # now" over an unsubmitted line, which is the exact lie submit() exists to end.
        if not self.send(line):
            return False
        time.sleep(SUBMIT_ENTER_DELAY_S)
        return self.send("\r")

    def resize(self, rows: int, cols: int) -> bool:
        pty = self._pty
        if pty is None:
            return False
        self.rows, self.cols = max(1, rows), max(1, cols)
        try:
            pty.setwinsize(self.rows, self.cols)
        except (OSError, ValueError) as exc:
            self._emit(notice(f"resize failed: {exc}"))
            return False
        return True

    def interrupt(self) -> bool:
        """Ctrl-C into the terminal — the real thing, not a process kill."""
        return self.send("\x03")

    def stop(self, timeout: float = 8.0) -> None:
        pty = self._pty
        if pty is None:
            self.state = SessionState.EXITED
            self._emit(HarnessEvent(kind=EventKind.SESSION_EXITED, data={"exit_code": None}))
            self._closed.set()
            return
        if pty.isalive():
            try:
                pty.terminate(True)
            except (OSError, ValueError) as exc:
                sys.stderr.write(f"[pty {self.id}] terminate failed: {exc}\n")
        if not self._closed.wait(timeout=min(timeout, 5.0)):
            self.state = SessionState.EXITED
            self._emit(
                HarnessEvent(
                    kind=EventKind.SESSION_EXITED,
                    data={"exit_code": pty.exitstatus, "note": "recorded by stop()"},
                )
            )
            self._closed.set()

    def info(self) -> dict[str, Any]:
        data = super().info()
        data.update({"rows": self.rows, "cols": self.cols, "pty": True})
        return data


def pty_available() -> tuple[bool, str]:
    """(available, detail) — used by ``detect`` so the UI never offers a lie."""
    if sys.platform == "win32":
        try:
            import winpty  # noqa: F401
        except ImportError:
            return (False, "pip install pywinpty")
        return (True, "conpty")
    try:
        import ptyprocess  # noqa: F401
    except ImportError:
        return (False, "pip install ptyprocess")
    return (True, "posix pty")
