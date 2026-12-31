"""The harness registry — what AitherShell knows how to drive.

A *harness* is any interactive coding agent that can be driven from outside:
Claude Code, Gemini CLI, an ACP-speaking editor agent, a raw shell inside a dev
sandbox container, or AitherOS's own Genesis chat. Each is described by a
:class:`HarnessSpec` declaring how to launch it, how to feed it a turn, and
which adapter normalizes its output.

Adding a harness is meant to be a data change, not a code change — a spec plus
(if its output is novel) one adapter function.

Detection is honest by construction: :func:`detect` reports ``installed=False``
with an install hint rather than pretending a missing binary will work. A shell
that offers a harness it cannot start is worse than one that says so.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional

from adk.harnesses.adapters import ADAPTERS
from adk.harnesses.events import HarnessEvent


class Transport(str, Enum):
    """How a session exchanges turns with its harness."""

    #: One long-lived process; JSON lines in on stdin, JSON lines out on stdout.
    #: The only transport that keeps model context warm across turns for free.
    STRUCTURED_BIDI = "structured-bidi"
    #: One process PER TURN; the prompt goes in argv/stdin, output streams back.
    #: Continuity depends on the harness's own --resume.
    ONESHOT_PER_TURN = "oneshot-per-turn"
    #: No local process — turns are relayed to an HTTP service (Genesis/adk).
    HTTP_STREAM = "http-stream"
    #: A real pseudo-terminal: raw bytes both ways, ANSI intact, resizable.
    #: This is what makes a terminal a TERMINAL rather than a shell-shaped chat
    #: box — job control, curses apps and colours all depend on it.
    PTY_STREAM = "pty-stream"


@dataclass
class LaunchSpec:
    """Everything a session needs to start one harness process."""

    cwd: str = ""
    model: str = ""
    #: Resolved per-session model binding (Claude Code only, today).
    setting_sources: str = ""
    permission_mode: str = ""
    resume_session_id: str = ""
    system_prompt_append: str = ""
    add_dirs: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=list)
    mcp_config: str = ""
    #: For ONESHOT_PER_TURN: the prompt for THIS turn.
    prompt: str = ""
    #: For ONESHOT_PER_TURN with ``prompt_via_file=True``: path to a private
    #: (0600) temp file holding the prompt so prompt text never rides in argv.
    prompt_file: str = ""
    #: For RAW_STREAM/exec: target container or host.
    target: str = ""
    extra_args: list[str] = field(default_factory=list)
    #: For a PTY program harness (claude-tty): the id the daemon MINTED for this
    #: session, handed to the program so the daemon row and the program's own state
    #: files share one identity. Empty when resuming (resume_session_id wins).
    session_id: str = ""
    #: The session's display title, for harnesses that can carry one (`--name`).
    title: str = ""
    #: Optional multi-account selector for Antigravity (`agy-swap-rs --use-account`).
    account: str = ""


@dataclass
class HarnessSpec:
    """A harness AitherShell knows how to drive."""

    id: str
    label: str
    description: str
    transport: Transport
    #: Executable name looked up on PATH. Empty for HTTP_STREAM harnesses.
    binary: str = ""
    version_argv: list[str] = field(default_factory=list)
    install_hint: str = ""
    #: Key into :data:`adk.harnesses.adapters.ADAPTERS`.
    adapter: str = "text"
    #: Per-session model profiles (AitherOS claude_profiles.yaml) are supported.
    supports_model_binding: bool = False
    #: The harness can resume its own prior session by id.
    supports_resume: bool = False
    #: Output is line-delimited JSON (vs. plain text).
    json_lines: bool = False
    #: The harness has no system-prompt flag, so ``system_prompt_append`` (doctrine,
    #: skills, recalled memory) rides at the top of the turn prompt instead of being
    #: silently dropped by ``build_argv``.
    prompt_carries_context: bool = False
    #: ONESHOT_PER_TURN only: the turn prompt is written to the child's stdin (then
    #: closed) instead of riding in argv. argv is readable by every local process
    #: (/proc/<pid>/cmdline, `ps`); stdin is not. ``build_argv`` must then leave
    #: ``launch.prompt`` out.
    prompt_on_stdin: bool = False
    #: ONESHOT_PER_TURN only: the turn prompt is written to a private (0600)
    #: per-turn file passed via ``launch.prompt_file`` and unlinked on turn exit,
    #: for CLIs that accept a file flag (``aider --message-file``, ``opencode run
    #: --file``) rather than reading the prompt from stdin.
    prompt_via_file: bool = False
    #: Builds argv for a launch. Receives the spec itself for defaults.
    build_argv: Optional[Callable[["HarnessSpec", LaunchSpec], list[str]]] = None
    #: Encodes a user turn for STRUCTURED_BIDI stdin. Returns a line WITHOUT "\n".
    encode_input: Optional[Callable[[str], str]] = None
    #: Entitlement a caller must hold to SEE or START this harness. Empty = free
    #: to anyone the daemon authenticates, which is every harness shipped today.
    #:
    #: This is the missing half of licensing. `requires_plan:` has sat in every
    #: addon manifest unread because the daemon had one shared bearer and so no
    #: subject to check a plan against; per-client identity supplied the caller,
    #: and this supplies the thing being licensed. It lives on the spec rather
    #: than in a side table so a harness cannot be added without the question
    #: "who may drive this" having an answer -- even when the answer is "anyone".
    #:
    #: Deliberately an ENTITLEMENT, not a plan tier. A tier is a billing
    #: arrangement that gets renamed; "may this caller drive Atlas" is what the
    #: daemon actually has to decide, and it survives the renames.
    requires_entitlement: str = ""
    #: An agent sandbox (the operator's agent_sandbox tool) this harness runs inside.
    #: When its container is up, the harness binary is ``wsl`` (``podman`` on a Linux
    #: fleet host) and ``build_argv`` execs into the container; when it is down the
    #: harness falls back to ``binary`` on this host, or is not installed.
    sandbox: str = ""
    #: Install locations to try when ``binary`` is not on PATH (an installer that edits
    #: the user PATH does not reach processes started before it ran).
    fallback_paths: list[str] = field(default_factory=list)
    #: Adjusts the child env in place after the session has scrubbed it (an auth
    #: profile, a config home). Never puts a secret VALUE in the env itself.
    child_env: Optional[Callable[[dict[str, str]], None]] = None
    #: Optional custom binary resolver (e.g. credential-gated or cross-OS WSL2 interop).
    #: Runs after explicit AITHER_HARNESS_<ID>_BIN overrides and sandbox checks.
    binary_resolver: Optional[Callable[["HarnessSpec"], Optional[str]]] = None

    def translate(self, obj: Any) -> list[HarnessEvent]:
        return ADAPTERS[self.adapter](obj)

    def argv(self, launch: LaunchSpec) -> list[str]:
        if self.build_argv is None:
            raise RuntimeError(f"harness '{self.id}' has no build_argv")
        return self.build_argv(self, launch)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "transport": self.transport.value,
            "binary": self.binary,
            "sandbox": self.sandbox,
            "install_hint": self.install_hint,
            "supports_model_binding": self.supports_model_binding,
            "supports_resume": self.supports_resume,
            # Surfaced so a client can explain WHY a harness it once saw is gone,
            # rather than showing a list that silently shrank.
            "requires_entitlement": self.requires_entitlement,
        }


# ─────────────────────────────────────────────────────────────────────────────
# argv builders
# ─────────────────────────────────────────────────────────────────────────────

def _claude_argv(spec: HarnessSpec, launch: LaunchSpec) -> list[str]:
    """Claude Code in bidirectional stream-json mode.

    ``--setting-sources`` is load-bearing: when a per-session model binding is
    active it must exclude ``user``, or the global profile in
    ``~/.claude/settings.json`` overrides our process env and the session
    silently runs the wrong model. See adk.harnesses.models.
    """
    argv = [
        spec.binary,
        "-p",
        "--output-format", "stream-json",
        "--input-format", "stream-json",
        "--verbose",
    ]
    if launch.setting_sources:
        argv += ["--setting-sources", launch.setting_sources]
    if launch.model:
        argv += ["--model", launch.model]
    if launch.permission_mode:
        argv += ["--permission-mode", launch.permission_mode]
    if launch.resume_session_id:
        argv += ["--resume", launch.resume_session_id]
    if launch.system_prompt_append:
        argv += ["--append-system-prompt", launch.system_prompt_append]
    for directory in launch.add_dirs:
        argv += ["--add-dir", directory]
    if launch.allowed_tools:
        argv += ["--allowed-tools", ",".join(launch.allowed_tools)]
    if launch.mcp_config:
        argv += ["--mcp-config", launch.mcp_config]
    argv += launch.extra_args
    return argv


def _claude_encode(text: str) -> str:
    import json as _json

    return _json.dumps(
        {
            "type": "user",
            "message": {"role": "user", "content": [{"type": "text", "text": text}]},
        }
    )


def _resolve_aither_tui_bin(spec: HarnessSpec) -> Optional[str]:
    """Prefer dedicated awsh-tui v3 binaries over any legacy ``aither`` CLI shim."""
    candidates = [
        *spec.fallback_paths,
        shutil.which("aither-tui") or "",
        shutil.which("awsh-tui") or "",
        shutil.which(spec.binary) or "",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _aither_tui_argv(spec: HarnessSpec, launch: LaunchSpec) -> list[str]:
    """Interactive Aither TUI (awsh-tui v3) behind a daemon-owned pseudo-terminal."""
    argv = [spec.binary]
    if launch.model:
        argv += ["-m", launch.model]
    argv += launch.extra_args
    return argv


def _claude_tty_argv(spec: HarnessSpec, launch: LaunchSpec) -> list[str]:
    """Claude Code, the REAL interactive TUI, behind a daemon-owned pseudo-terminal.

    Deliberately NO ``-p`` / ``--output-format`` / ``--input-format``: those make the
    ``claude`` harness above headless. This one is the screen the owner already
    knows -- permission prompts, the input box, Ctrl-C -- with one difference: the
    daemon holds the keyboard, so a steer addressed to this session lands NOW
    (``steer_dispatch`` tier 1) instead of at the next turn boundary. Measured
    2026-09-19: every interactive Claude Code tab on this box was ``origin=discovered``
    and tier 1 never once fired; this harness is what makes a tab managed.

    ``--session-id`` is minted by the daemon (``PtyHarnessSession._resolve_argv``) so
    the row the daemon lists and the transcript Claude writes under
    ``~/.claude/projects`` carry ONE id and the session directory folds them.
    """
    argv = [spec.binary]
    if launch.resume_session_id:
        argv += ["--resume", launch.resume_session_id]
    elif launch.session_id:
        argv += ["--session-id", launch.session_id]
    if launch.title:
        argv += ["--name", launch.title]
    if launch.model:
        argv += ["--model", launch.model]
    if launch.permission_mode:
        argv += ["--permission-mode", launch.permission_mode]
    for directory in launch.add_dirs:
        argv += ["--add-dir", directory]
    if launch.mcp_config:
        argv += ["--mcp-config", launch.mcp_config]
    argv += launch.extra_args
    return argv


def gemini_home() -> Path:
    """The harness's own Gemini CLI home (``AITHER_GEMINI_HOME`` overrides).

    Google retired Gemini CLI on personal OAuth ("no longer supported for Gemini
    Code Assist for individuals", measured on 0.70.0, 2026-11-23) while API-key auth
    keeps working. The user's ``~/.gemini`` stays on OAuth for the Antigravity IDE;
    this home holds ``.gemini/settings.json`` (selectedType gemini-api-key) and
    ``.gemini/.env`` (the key), so the harness never inherits the dead profile.
    """
    raw = os.environ.get("AITHER_GEMINI_HOME", "").strip()
    return Path(raw) if raw else Path.home() / ".aither" / "harness-homes" / "gemini"


def _gemini_env(env: dict[str, str]) -> None:
    if env.get("GEMINI_CLI_HOME") or env.get("GEMINI_API_KEY"):
        return  # the caller chose an auth path; respect it
    home = gemini_home()
    if (home / ".gemini" / "settings.json").is_file():
        env["GEMINI_CLI_HOME"] = str(home)


def prompt_on_argv_forced() -> bool:
    """Legacy opt-out: force oneshot harnesses to pass prompts via argv.

    Default is False so user prompts, recalled memory and potential credentials
    travel over stdin or a 0600 temp file rather than appearing in ``ps`` /
    ``/proc/<pid>/cmdline``.
    """
    return (os.environ.get("AITHER_HARNESS_PROMPT_ON_ARGV") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _gemini_argv(spec: HarnessSpec, launch: LaunchSpec) -> list[str]:
    # --skip-trust: headless runs exit 55 in any folder not trusted interactively.
    # Default pipes the prompt on stdin (`-p ""`) so it never appears in argv/ps.
    prompt_arg = launch.prompt if prompt_on_argv_forced() else ""
    argv = [spec.binary, "--skip-trust", "-o", "stream-json", "-p", prompt_arg]
    if launch.model:
        argv += ["-m", launch.model]
    if launch.resume_session_id:
        argv += ["-r", launch.resume_session_id]
    if launch.allowed_tools:
        argv += ["--allowed-tools", *launch.allowed_tools]
    argv += launch.extra_args
    return argv


_AG_SESSION_CTX_RE = re.compile(r"<session-context>.*?</session-context>", re.S)
_AG_BOILERPLATE_RE = re.compile(
    r"(?:"
    r"\[local-first[^\]]*\]\s*"
    r"|IMPORTANT:\s*(?:Use\s+)?shell_exec\s+[^.\n]*\.\s*"
    r"|Use\s+shell_exec\s+[^.\n]*\.\s*"
    r"|Never\s+call\s+[^.\n]*:\s*"
    r"|Work\s+in\s+/\S+\.\s*"
    r")",
    re.IGNORECASE,
)


def derive_antigravity_title(prompt: str, title: str = "", *, max_len: int = 96) -> str:
    """Return a clean, scannable Antigravity conversation title.

    Strips injected ``<session-context>`` doctrine blocks and ``shell_exec``
    preamble boilerplate so automated sessions never surface as
    "Six Pillars Reasoning Framework Guidelines".
    """
    raw_title = " ".join(_AG_SESSION_CTX_RE.sub("", title or "").split()).strip()
    if raw_title and not raw_title.lower().startswith("## how to reason"):
        return raw_title[:max_len]
    body = _AG_SESSION_CTX_RE.sub("", prompt or "")
    body = " ".join(body.split()).strip()
    for _ in range(4):
        nxt = _AG_BOILERPLATE_RE.sub("", body, count=1).strip()
        if nxt == body:
            break
        body = nxt
    if not body:
        return ""
    return body if len(body) <= max_len else body[: max_len - 1].rstrip() + "…"


def resolve_agentapi_binary() -> Optional[str]:
    """Locate the Antigravity ``agentapi`` CLI binary, or None when absent."""
    for env_key in ("AITHER_ANTIGRAVITY_AGENTAPI", "AITHER_HARNESS_ANTIGRAVITY_BIN"):
        override = os.environ.get(env_key, "").strip()
        if override:
            if os.path.isfile(override):
                return override
            found_override = shutil.which(override)
            if found_override:
                return found_override
    found = shutil.which("agentapi")
    if found:
        return found
    default_bin = Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi"
    try:
        if default_bin.is_file():
            return str(default_bin)
    except OSError:
        return None
    return None


def _pid_is_alive(pid: int) -> bool:
    """Return True if *pid* appears to be a live process on this host."""
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
    try:
        import psutil

        return bool(psutil.pid_exists(pid))
    except ImportError:
        return True


def resolve_antigravity_hub_env(
    base_env: Optional[dict[str, str]] = None,
) -> dict[str, str]:
    """Resolve ``ANTIGRAVITY_LS_ADDRESS`` + ``ANTIGRAVITY_CSRF_TOKEN`` for ``agentapi``.

    The ``awsh`` harness daemon runs under systemd with no Antigravity session
    env vars, while ``agentapi`` refuses to talk to the language server unless
    both ``ANTIGRAVITY_LS_ADDRESS`` and ``ANTIGRAVITY_CSRF_TOKEN`` are set.
    Respects values already present in *base_env* / ``os.environ``, and
    otherwise reads the newest live ``hub_*.json`` descriptor under
    ``~/.gemini/antigravity/daemon`` (overridable via
    ``AITHER_ANTIGRAVITY_DAEMON_DIR``).
    """
    src = os.environ if base_env is None else base_env
    addr = str(src.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    csrf = str(src.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if addr and csrf:
        return {"ANTIGRAVITY_LS_ADDRESS": addr, "ANTIGRAVITY_CSRF_TOKEN": csrf}

    import json as _json

    daemon_override = str(src.get("AITHER_ANTIGRAVITY_DAEMON_DIR") or "").strip()
    if daemon_override:
        daemon_dir = Path(daemon_override).expanduser()
    else:
        app_data = str(src.get("ANTIGRAVITY_APP_DATA_DIR") or "").strip()
        daemon_dir = (
            Path(app_data).expanduser() / "daemon"
            if app_data
            else Path.home() / ".gemini" / "antigravity" / "daemon"
        )
    if not daemon_dir.is_dir():
        return {}
    try:
        candidates = sorted(
            daemon_dir.glob("hub_*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return {}
    for fp in candidates:
        try:
            data = _json.loads(fp.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        try:
            pid = int(data.get("pid") or 0)
            port = int(data.get("httpPort") or 0)
        except (TypeError, ValueError):
            continue
        token = str(data.get("csrfToken") or "").strip()
        if pid > 0 and port > 0 and token and _pid_is_alive(pid):
            return {
                "ANTIGRAVITY_LS_ADDRESS": f"localhost:{port}",
                "ANTIGRAVITY_CSRF_TOKEN": token,
            }
    return {}


def _antigravity_env(env: dict[str, str]) -> None:
    """Populate Antigravity hub address + CSRF token when absent from *env*."""
    if env.get("ANTIGRAVITY_LS_ADDRESS") and env.get("ANTIGRAVITY_CSRF_TOKEN"):
        return
    resolved = resolve_antigravity_hub_env(env)
    for key, val in resolved.items():
        if val and not env.get(key):
            env[key] = val


def _antigravity_argv(spec: HarnessSpec, launch: LaunchSpec) -> list[str]:
    """Drive Google Antigravity via ``agentapi``, ``agy``, or isolated ``agy-swap-rs``.

    When ``launch.account`` is set (``<slot|alias|email>``), wraps ``agy`` through
    ``agy-swap-rs run --use-account <account>`` so concurrent sessions get isolated
    overlay ``HOME`` directories without mutating ``~/.gemini``.

    When ``resume_session_id`` is set under ``agentapi``, sends the turn to the
    existing conversation via ``send-message``; otherwise opens a new conversation
    via ``new-conversation``. When pointed at ``agy``, runs ``agy -p <prompt>``.
    """
    if launch.account:
        from adk.harnesses.agy_swap import build_isolated_argv

        agy_args = ["-p", launch.prompt]
        if launch.model:
            agy_args += ["--model", launch.model]
        agy_args += launch.extra_args
        return build_isolated_argv(
            launch.account,
            agy_args,
            dir_path=launch.cwd,
        )
    exe = os.path.basename(spec.binary or "").lower()
    if exe.startswith("agy"):
        argv = [spec.binary, "-p", launch.prompt]
        if launch.model:
            argv += ["--model", launch.model]
        argv += launch.extra_args
        return argv
    effective_title = derive_antigravity_title(launch.prompt, launch.title) if (
        launch.title or "<session-context>" in (launch.prompt or "")
    ) else ""
    if launch.resume_session_id:
        argv = [spec.binary, "send-message"]
        if effective_title:
            argv += [f"--title={effective_title}"]
        argv += [launch.resume_session_id, launch.prompt]
        argv += launch.extra_args
        return argv
    argv = [spec.binary, "new-conversation"]
    if launch.model:
        argv += [f"--model={launch.model}"]
    if effective_title:
        argv += [f"--title={effective_title}"]
    argv += [launch.prompt]
    argv += launch.extra_args
    return argv


# ─────────────────────────────────────────────────────────────────────────────
# The registry
# ─────────────────────────────────────────────────────────────────────────────

SPECS: dict[str, HarnessSpec] = {}


def register(spec: HarnessSpec) -> HarnessSpec:
    SPECS[spec.id] = spec
    return spec


register(
    HarnessSpec(
        id="claude",
        label="Claude Code",
        description="Anthropic Claude Code — bidirectional stream-json, full tool use",
        transport=Transport.STRUCTURED_BIDI,
        binary="claude",
        version_argv=["--version"],
        install_hint="npm i -g @anthropic-ai/claude-code",
        adapter="claude",
        supports_model_binding=True,
        supports_resume=True,
        json_lines=True,
        build_argv=_claude_argv,
        encode_input=_claude_encode,
    )
)

register(
    HarnessSpec(
        id="claude-tty",
        label="Claude Code (terminal)",
        description=(
            "Anthropic Claude Code, the real interactive TUI behind a pseudo-terminal "
            "the daemon owns -- steerable immediately, resumable, one id"
        ),
        transport=Transport.PTY_STREAM,
        binary="claude",
        version_argv=["--version"],
        install_hint="npm i -g @anthropic-ai/claude-code",
        adapter="text",
        # The brain stays a frontier model: no per-session model binding, and
        # PtyHarnessSession scrubs MANAGED_VARS from the child env so a bridge
        # profile in the daemon's own environment can never become this tab's brain
        # (the ~26k-token always-on prompt floor does not fit a fleet window).
        supports_model_binding=False,
        supports_resume=True,
        build_argv=_claude_tty_argv,
    )
)

register(
    HarnessSpec(
        id="gemini",
        prompt_carries_context=True,
        prompt_on_stdin=True,
        label="Gemini CLI",
        description="Google Gemini CLI — one process per turn, stream-json output",
        transport=Transport.ONESHOT_PER_TURN,
        binary="gemini",
        version_argv=["--version"],
        install_hint="npm i -g @google/gemini-cli",
        adapter="gemini",
        supports_resume=True,
        json_lines=True,
        build_argv=_gemini_argv,
        child_env=_gemini_env,
    )
)

register(
    HarnessSpec(
        id="antigravity",
        prompt_carries_context=True,
        label="Google Antigravity",
        description="Google Antigravity 2.0 / CLI — spawns or messages conversations via agentapi / agy",
        transport=Transport.ONESHOT_PER_TURN,
        binary="agentapi",
        version_argv=["--help"],
        install_hint="Install Google Antigravity 2.0 (agentapi in ~/.gemini/antigravity/bin) or agy CLI",
        adapter="antigravity",
        supports_resume=True,
        build_argv=_antigravity_argv,
        child_env=_antigravity_env,
        fallback_paths=[
            os.path.expanduser("~/.gemini/antigravity/bin/agentapi"),
            os.path.expanduser("~/.local/bin/agy"),
        ],
    )
)

register(
    HarnessSpec(
        id="aither-tui",
        label="Aither TUI (awsh v4)",
        description=(
            "AitherOS interactive TUI (awsh-tui v4) behind a daemon-owned "
            "pseudo-terminal — steerable from desktop, AitherVeil, the Fairies, and the Aither Android mobile app"
        ),
        transport=Transport.PTY_STREAM,
        binary="aither",
        version_argv=["--version"],
        install_hint="uv tool install awsh-tui (or curl -fsSL https://a30.sh/awsh | sh)",
        adapter="text",
        supports_model_binding=False,
        supports_resume=False,
        build_argv=_aither_tui_argv,
        binary_resolver=_resolve_aither_tui_bin,
        fallback_paths=[
            os.path.expanduser("~/.local/share/uv/tools/awsh-tui/bin/awsh"),
            os.path.expanduser("~/.local/share/uv/tools/awsh-tui/bin/aither"),
            os.path.expanduser("~/.local/share/uv/tools/awsh-tui/bin/aither-tui"),
            os.path.expanduser("~/.local/bin/awsh"),
            os.path.expanduser("~/.local/bin/aither"),
            os.path.expanduser("~/.local/bin/aither-tui"),
            os.path.join(
                os.environ.get("LOCALAPPDATA", ""),
                "uv",
                "tools",
                "awsh-tui",
                "Scripts",
                "awsh.exe",
            ),
            os.path.join(
                os.environ.get("LOCALAPPDATA", ""),
                "uv",
                "tools",
                "awsh-tui",
                "Scripts",
                "aither.exe",
            ),
        ],
    )
)

register(
    HarnessSpec(
        id="awsh",
        label="awsh (Aither TUI v4)",
        description=(
            "Alias for Aither TUI (awsh-tui v4) behind a daemon-owned pseudo-terminal — "
            "steerable from desktop, AitherVeil, the Fairies, and the Aither Android mobile app"
        ),
        transport=Transport.PTY_STREAM,
        binary="awsh",
        version_argv=["--version"],
        install_hint="uv tool install awsh-tui (or curl -fsSL https://a30.sh/awsh | sh)",
        adapter="text",
        supports_model_binding=False,
        supports_resume=False,
        build_argv=_aither_tui_argv,
        binary_resolver=_resolve_aither_tui_bin,
        fallback_paths=[
            os.path.expanduser("~/.local/bin/awsh"),
            os.path.expanduser("~/.local/bin/aither"),
            os.path.expanduser("~/.local/share/uv/tools/awsh-tui/bin/awsh"),
            os.path.expanduser("~/.local/share/uv/tools/awsh-tui/bin/aither"),
            os.path.expanduser("~/.local/bin/aither-tui"),
        ],
    )
)

register(
    HarnessSpec(
        id="terminal",
        label="Terminal",
        description="A real shell on this host behind a pseudo-terminal (pwsh/bash)",
        transport=Transport.PTY_STREAM,
        binary="",
        adapter="text",
    )
)

register(
    HarnessSpec(
        id="sandbox",
        label="Dev Sandbox (Linux)",
        description="A real Linux TTY inside a dev-workspace container (docker exec -it)",
        transport=Transport.PTY_STREAM,
        binary="docker",
        version_argv=["--version"],
        install_hint="Install Docker Desktop",
        adapter="text",
    )
)

register(
    HarnessSpec(
        id="aither",
        label="Aither (sovereign agent)",
        description="An AitherOS agent (Aither/Atlas/Lyra/Aeon…) relayed over Genesis SSE",
        transport=Transport.HTTP_STREAM,
        binary="",
        adapter="text",
        supports_resume=True,
    )
)

register(
    HarnessSpec(
        id="awdk",
        label="awdk (local agent loop)",
        description=(
            "A sovereign agent run by THIS host's awdk loop (adk serve, default "
            "127.0.0.1:9001): local tools, the model you chose, no fleet needed. "
            "Same wire as `aither`, different brain -- the one the daily driver measures."
        ),
        transport=Transport.HTTP_STREAM,
        binary="",
        adapter="text",
        supports_resume=True,
    )
)

register(
    HarnessSpec(
        id="group",
        label="Group Chat",
        description="Several sovereign agents in one room, answering concurrently",
        transport=Transport.HTTP_STREAM,
        binary="",
        adapter="text",
    )
)


def _opencode_format_argv() -> list[str]:
    """``--format json`` unless AITHER_HARNESS_OPENCODE_FORMAT says ``default``."""
    fmt = (os.environ.get("AITHER_HARNESS_OPENCODE_FORMAT") or "json").strip().lower()
    return [] if fmt == "default" else ["--format", "json"]


def _openclaw_argv(spec: HarnessSpec, launch: LaunchSpec) -> list[str]:
    """``openclaw agent --local -m <prompt>`` (read from OpenClaw 2026.7.1 ``agent --help``).

    ``--local`` runs the embedded agent in this process tree; without it the turn goes
    through OpenClaw's Gateway daemon, which most boxes are not running. Set
    AITHER_HARNESS_OPENCLAW_GATEWAY=1 to route through the Gateway instead.

    Upstream CLI note (verified 2026-11-26 against OpenClaw docs & ``agent --help``):
    ``openclaw agent`` only accepts ``--message`` / ``-m`` (no stdin sentinel or
    message-file flag exists upstream). When ``sandbox="openclaw"`` is running, the
    argv lives inside the isolated ``sbx-openclaw-openclaw`` podman container namespace.
    """
    gateway = (os.environ.get("AITHER_HARNESS_OPENCLAW_GATEWAY") or "").strip().lower()
    argv = [spec.binary, "agent"]
    if gateway not in ("1", "true", "yes", "on"):
        argv.append("--local")
    if launch.model:
        argv += ["--model", launch.model]
    # `agent` refuses to run without a session selector ("Pass --to, --session-key,
    # --session-id, or --agent"): give every turn the same session so it keeps context.
    session = (launch.resume_session_id
               or os.environ.get("AITHER_HARNESS_OPENCLAW_SESSION") or "aither-harness")
    argv += ["--session-id", session]
    argv = [*argv, "--message", launch.prompt]
    if uses_sandbox(spec):
        # The sandbox's OpenClaw is configured for the fleet model; --model would fight it.
        if "--model" in argv:
            i = argv.index("--model")
            del argv[i:i + 2]
        return sandbox_exec_argv(spec.sandbox, "openclaw", *argv[1:])
    return argv


_SANDBOX_SEEN: dict[str, tuple[float, bool]] = {}
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _sandbox_prefix() -> list[str]:
    """argv that reaches the fleet's podman: through WSL on Windows, directly on Linux."""
    if sys.platform == "win32" or shutil.which("wsl"):
        distro = os.environ.get("AITHER_FLEET_DISTRO", "awnix")
        return ["wsl", "-d", distro, "-u", "root", "podman"]
    return ["podman"]


def sandbox_container(name: str) -> str:
    """The agent container agent_sandbox.py names for sandbox ``name``."""
    return f"sbx-{name}-{name}"


def sandbox_up(name: str, ttl: float = 30.0) -> bool:
    """Whether sandbox ``name``'s agent container is running (cached for ``ttl`` seconds)."""
    import time

    now = time.monotonic()
    hit = _SANDBOX_SEEN.get(name)
    if hit and now - hit[0] < ttl:
        return hit[1]
    prefix = _sandbox_prefix()
    up = False
    if shutil.which(prefix[0]):
        try:
            proc = subprocess.run(
                [*prefix, "container", "inspect", "-f", "{{.State.Running}}",
                 sandbox_container(name)],
                capture_output=True, timeout=15, creationflags=_NO_WINDOW)
            up = proc.returncode == 0 and proc.stdout.strip() == b"true"
        except (OSError, subprocess.SubprocessError):
            up = False
    _SANDBOX_SEEN[name] = (now, up)
    return up


def _bin_override_env(spec: HarnessSpec) -> Optional[str]:
    """Explicit binary override env var, normalizing hyphens to POSIX underscores."""
    norm = spec.id.upper().replace("-", "_")
    return os.environ.get(f"AITHER_HARNESS_{norm}_BIN") or os.environ.get(
        f"AITHER_HARNESS_{spec.id.upper()}_BIN"
    )


def uses_sandbox(spec: HarnessSpec) -> bool:
    """Whether this launch goes into the spec's sandbox. An explicit
    AITHER_HARNESS_<ID>_BIN override wins, so resolve_binary and build_argv agree."""
    return bool(spec.sandbox) and not _bin_override_env(spec) and sandbox_up(spec.sandbox)


def sandbox_exec_argv(name: str, *argv: str) -> list[str]:
    """argv that runs ``argv`` inside sandbox ``name`` with /work as the cwd."""
    return [*_sandbox_prefix(), "exec", "-i", "-w", "/work", sandbox_container(name), *argv]


def _hades_argv(spec: HarnessSpec, launch: LaunchSpec) -> list[str]:
    """``hades turn <prompt>`` inside the hades agent sandbox (Landlock cage on).

    Hades is Linux-only, so it only ever runs in its sandbox. The guarded policy asks a
    person before the shell runs; set AITHER_HARNESS_HADES_POLICY=open to let the cage
    alone bound it.
    """
    session = (launch.resume_session_id
               or os.environ.get("AITHER_HARNESS_HADES_SESSION") or "aither-harness")
    policy = os.environ.get("AITHER_HARNESS_HADES_POLICY") or "guarded"
    return sandbox_exec_argv(
        spec.sandbox, "hades", "turn", "--session", session, launch.prompt,
        "--model", launch.model or "aitherzeal-35b", "--root", "/work",
        "--policy", policy, "--cage", "on")


_WSL_USERS_ROOTS: tuple[str, ...] = ("/var/mnt/c/Users", "/mnt/c/Users")
_HERMES_ULTRA_PREFIX = "google-ai-ultra:"


def _resolve_hermes_ultra_binary(spec: HarnessSpec) -> Optional[str]:
    """Locate a Hermes binary that actually has a Google AI Ultra account signed in.

    Checks native Hermes home first (``HERMES_HOME`` or ``~/.hermes``), then native
    Windows ``%LOCALAPPDATA%\\hermes``, then WSL2 Windows interop mounts so a WSL
    daemon can drive a signed-in Windows Hermes install without copying single-use
    DPoP refresh tokens across OS boundaries.
    """
    home_raw = os.environ.get("HERMES_HOME", "").strip()
    native_home = Path(home_raw).expanduser() if home_raw else Path.home() / ".hermes"
    if (native_home / "credentials" / "google_accounts.json").is_file():
        found = shutil.which("hermes")
        if found:
            return found
        local_bin = Path.home() / ".local" / "bin" / "hermes"
        if local_bin.is_file():
            return str(local_bin)

    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        win_root = Path(local_appdata) / "hermes"
        win_exe = win_root / "bin" / "hermes.exe"
        if (win_root / "credentials" / "google_accounts.json").is_file() and win_exe.is_file():
            return str(win_exe)

    for users_root in _WSL_USERS_ROOTS:
        root_path = Path(users_root)
        if not root_path.is_dir():
            continue
        try:
            entries = sorted(root_path.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for user_dir in entries:
            if not user_dir.is_dir():
                continue
            win_root = user_dir / "AppData" / "Local" / "hermes"
            win_exe = win_root / "bin" / "hermes.exe"
            if (win_root / "credentials" / "google_accounts.json").is_file() and win_exe.is_file():
                return str(win_exe)

    return None


def _hermes_argv(spec: HarnessSpec, launch: LaunchSpec) -> list[str]:
    """``hermes chat --query-file -`` reads the prompt from stdin (never argv).

    Bare ``hermes`` opens its interactive TUI, which a one-shot turn cannot drive.
    Nous Research ``hermes-agent`` documents ``--query-file -`` to read verbatim
    from stdin (mutually exclusive with ``-q``). Set ``AITHER_HARNESS_PROMPT_ON_ARGV=1``
    to fall back to legacy ``-q <prompt>``.
    """
    model = (launch.model or "").strip()
    if model.startswith(_HERMES_ULTRA_PREFIX):
        ultra_model = model[len(_HERMES_ULTRA_PREFIX):].strip() or "gemini-4-neon"
        argv = [spec.binary, "--provider", "google-ai-ultra", "--model", ultra_model, "chat"]
    else:
        argv = [spec.binary, "chat"]
        if model:
            argv += ["--model", model]
    if prompt_on_argv_forced():
        return [*argv, "-q", launch.prompt]
    return [*argv, "--query-file", "-"]


def _hermes_ultra_argv(spec: HarnessSpec, launch: LaunchSpec) -> list[str]:
    """Hermes Agent pinned to the personal Google AI Ultra OAuth allowance."""
    model = (launch.model or "gemini-4-neon").strip()
    if model.startswith(_HERMES_ULTRA_PREFIX):
        model = model[len(_HERMES_ULTRA_PREFIX):].strip() or "gemini-4-neon"
    argv = [spec.binary, "--provider", "google-ai-ultra", "--model", model, "chat"]
    if prompt_on_argv_forced():
        return [*argv, "-q", launch.prompt]
    return [*argv, "--query-file", "-"]


def _codex_argv(spec: HarnessSpec, launch: LaunchSpec) -> list[str]:
    """``codex exec --json -`` reads the turn prompt from stdin (never argv)."""
    prompt_arg = launch.prompt if prompt_on_argv_forced() else "-"
    return [spec.binary, "exec", "--json", prompt_arg]


def _aider_argv(spec: HarnessSpec, launch: LaunchSpec) -> list[str]:
    """``aider --message-file <0600-tmp>`` keeps the prompt out of argv/ps."""
    if launch.prompt_file and not prompt_on_argv_forced():
        return [spec.binary, "--no-pretty", "--yes", "--message-file", launch.prompt_file]
    return [spec.binary, "--no-pretty", "--yes", "--message", launch.prompt]


def _opencode_argv(spec: HarnessSpec, launch: LaunchSpec) -> list[str]:
    """``opencode run --file <0600-tmp>`` keeps the prompt text out of argv/ps."""
    base = [spec.binary, "run", *_opencode_format_argv()]
    if launch.prompt_file and not prompt_on_argv_forced():
        return [
            *base,
            "--file",
            launch.prompt_file,
            "Follow the instructions in the attached prompt file.",
        ]
    return [*base, launch.prompt]


# Harnesses declared but not installed on every box. Declaring them means
# `harness list` tells you what AitherShell COULD drive and how to get it,
# instead of silently pretending the world is Claude-only.
for _late in (
    HarnessSpec(
        id="codex",
        prompt_carries_context=True,
        prompt_on_stdin=True,
        label="OpenAI Codex CLI",
        description="OpenAI Codex CLI — one process per turn (codex exec --json)",
        transport=Transport.ONESHOT_PER_TURN,
        binary="codex",
        version_argv=["--version"],
        install_hint="npm i -g @openai/codex",
        # thread/turn/item events -> tool.call/tool.result (adapters.translate_codex);
        # under "text" every JSON line fell through to RAW and no call was harvestable
        adapter="codex",
        json_lines=True,
        build_argv=_codex_argv,
    ),
    HarnessSpec(
        id="aider",
        prompt_carries_context=True,
        prompt_via_file=True,
        label="Aider",
        description="Aider — pair-programming CLI (one process per turn)",
        transport=Transport.ONESHOT_PER_TURN,
        binary="aider",
        version_argv=["--version"],
        install_hint="pip install aider-install && aider-install",
        adapter="text",
        build_argv=_aider_argv,
    ),
    HarnessSpec(
        id="opencode",
        prompt_carries_context=True,
        prompt_via_file=True,
        label="OpenCode",
        description="OpenCode — open-source coding agent (one process per turn)",
        transport=Transport.ONESHOT_PER_TURN,
        binary="opencode",
        version_argv=["--version"],
        install_hint="npm i -g opencode-ai",
        # `run --format json` emits tool_use/text/step events (translate_opencode); a
        # non-JSON line is still assistant text, so AITHER_HARNESS_OPENCODE_FORMAT=default
        # (an old binary without --format) degrades to the previous plain-text session
        adapter="opencode",
        build_argv=_opencode_argv,
    ),
    HarnessSpec(
        id="openclaw",
        prompt_carries_context=True,
        label="OpenClaw",
        description="OpenClaw — local-first personal assistant (one agent turn per process)",
        transport=Transport.ONESHOT_PER_TURN,
        binary="openclaw",
        version_argv=["--version"],
        # OpenClaw 2026.7 refuses Node 25 below 25.9 (and 23, 24 below 24.15); point
        # AITHER_HARNESS_OPENCLAW_BIN at a wrapper on a supported Node if the PATH one is old.
        install_hint="npm install -g openclaw@latest (needs Node >=22.22.3, >=24.15 or >=25.9)",
        adapter="text",
        build_argv=_openclaw_argv,
        # Preferred when up: `agent_sandbox.py up openclaw` (internal network only).
        sandbox="openclaw",
    ),
    HarnessSpec(
        id="hades",
        prompt_carries_context=True,
        label="Hades",
        description="Hades (GuideboardLabs) — governed Rust agent, one caged turn per process, "
                    "run inside its awnix sandbox",
        transport=Transport.ONESHOT_PER_TURN,
        binary="",
        install_hint=("start the hades sandbox: agent_sandbox.py up hades "
                      "--binary /opt/aither-sandbox/hades/bin/hades"),
        adapter="text",
        build_argv=_hades_argv,
        sandbox="hades",
    ),
    HarnessSpec(
        id="hermes",
        prompt_carries_context=True,
        prompt_on_stdin=True,
        label="Hermes Agent",
        description="Nous Research Hermes agent — one non-interactive query per turn",
        transport=Transport.ONESHOT_PER_TURN,
        binary="hermes",
        version_argv=["--version"],
        # Upstream installs through its own script (it bundles uv, Python 3.11 and Node),
        # not a package manager -- so AitherShell names it rather than running it.
        install_hint=(
            "iex (irm https://hermes-agent.nousresearch.com/install.ps1) on Windows, "
            "or curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash"
        ),
        adapter="text",
        build_argv=_hermes_argv,
        fallback_paths=[
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "hermes", "bin", "hermes.exe"),
            os.path.expanduser("~/.local/bin/hermes"),
        ],
    ),
    HarnessSpec(
        id="hermes-ultra",
        # Mechanical IP boundary: Google AI Ultra pilot runs under Gemini API Unpaid
        # Services Terms, so never inject private AitherOS doctrine or recalled awm
        # memory into <session-context> on this harness.
        prompt_carries_context=False,
        prompt_on_stdin=True,
        label="Hermes Agent (Google AI Ultra)",
        description=(
            "Nous Research Hermes pinned to Google AI Ultra OAuth (Gemini 4 Hydrogen/Neon/Carbon; "
            "Unpaid Services Terms — public/OSS/benchmark work only, no AitherOS context injection)"
        ),
        transport=Transport.ONESHOT_PER_TURN,
        binary="hermes",
        version_argv=["--version"],
        install_hint=(
            "hermes auth add google-ai-ultra (personal Google AI Ultra plan; "
            "WSL2 auto-discovers signed-in Windows Hermes)"
        ),
        adapter="text",
        build_argv=_hermes_ultra_argv,
        binary_resolver=_resolve_hermes_ultra_binary,
    ),
    HarnessSpec(
        id="harness2",
        prompt_carries_context=True,
        label="Harness² (recursive harness refinement)",
        description=(
            "Google's Harness² (Apache-2.0, pin 1cfe254e) on LOCAL models through "
            "MicroScheduler -- one executor turn per prompt; refinement runs are "
            "AitherBench-graded and live on the fleet host, never Vertex"
        ),
        transport=Transport.ONESHOT_PER_TURN,
        # A wrapper, not upstream's `harness2` CLI: upstream's sweep CLI reaches its
        # models through Vertex. The wrapper runs the bench adapter in harness2's
        # own Python 3.12 -- a SUBPROCESS, because harness2 cannot be imported
        # into this py3.10 package.
        binary="harness2-aither",
        install_hint=(
            "Install the harness2-aither wrapper on PATH, or point "
            "AITHER_HARNESS_HARNESS2_BIN at a wrapper that runs aither_bench_adapter.py"
        ),
        adapter="text",
        # The prompt goes on stdin (`turn --prompt-stdin`), never argv: the wrapper is
        # ours, so there is no CLI reason to expose it to every local process.
        prompt_on_stdin=True,
        build_argv=lambda spec, launch: [
            spec.binary,
            *(["--executor-model", launch.model] if launch.model else []),
            "turn", "--prompt-stdin",
        ],
        # Third-party research code that executes model-written edits: licensed per
        # caller, not free to every principal the daemon authenticates.
        requires_entitlement="harness2",
    ),
):
    register(_late)


def get(harness_id: str) -> HarnessSpec:
    if harness_id not in SPECS:
        known = ", ".join(sorted(SPECS))
        raise KeyError(f"Unknown harness '{harness_id}'. Known: {known}")
    return SPECS[harness_id]


def exe_from_cmd_shim(cmd_path: str, text: Optional[str] = None) -> Optional[str]:
    """The .exe an npm ``.cmd`` shim launches, or None. Pure when ``text`` is given.

    npm's Windows shim is one line -- ``"%dp0%\\node_modules\\...\\bin\\claude.exe" %*``.
    Spawning the shim itself puts a ``cmd.exe`` between the pty and the program, so an
    interrupt or a kill reaches the wrapper, not Claude. Follow it to the executable.
    Same recipe the desk uses (``command-agent.cjs`` ``exeFromCmdShim``).
    """
    try:
        body = text if text is not None else io.open(cmd_path, encoding="utf-8").read()
    except OSError:
        return None
    m = re.search(r'"%dp0%\\([^"]+\.exe)"', body, re.IGNORECASE) or re.search(
        r'"%~dp0\\([^"]+\.exe)"', body, re.IGNORECASE
    )
    if not m:
        return None
    candidate = os.path.join(os.path.dirname(cmd_path), m.group(1))
    if text is not None or os.path.exists(candidate):
        return candidate
    return None


def resolve_binary(spec: HarnessSpec) -> Optional[str]:
    """Absolute path to the harness binary, or None when not installed.

    On Windows an npm-installed CLI resolves to its ``.cmd`` shim; when that shim
    names a real ``.exe`` next to it, answer the ``.exe`` (see ``exe_from_cmd_shim``).
    """
    override = _bin_override_env(spec)
    if override:
        return override if os.path.exists(override) else shutil.which(override)
    if uses_sandbox(spec):
        return shutil.which(_sandbox_prefix()[0])
    if spec.binary_resolver is not None:
        return spec.binary_resolver(spec)
    if not spec.binary:
        return None
    found = shutil.which(spec.binary)
    if found and sys.platform == "win32" and found.lower().endswith(".cmd"):
        return exe_from_cmd_shim(found) or found
    if not found:
        found = next((p for p in spec.fallback_paths if p and os.path.isfile(p)), None)
    return found


def probe_version(spec: HarnessSpec, timeout: float = 12.0) -> str:
    """Best-effort version string. Empty when it cannot be determined."""
    path = resolve_binary(spec)
    if not path or not spec.version_argv:
        return ""
    try:
        proc = subprocess.run(
            [path, *spec.version_argv],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (proc.stdout or proc.stderr or "").strip().splitlines()[0][:120] if (
        proc.stdout or proc.stderr
    ) else ""


def detect(*, with_version: bool = False) -> list[dict[str, Any]]:
    """Report every known harness and whether this box can actually run it."""
    # Imported lazily: pty_session imports session, which imports this module.
    from adk.harnesses.pty_session import pty_available

    pty_ok, pty_detail = pty_available()
    out: list[dict[str, Any]] = []
    for spec in SPECS.values():
        entry = spec.to_dict()
        if spec.transport == Transport.HTTP_STREAM:
            # No binary to find; availability is a service question answered by
            # the caller, so report it as available-by-configuration.
            entry["installed"] = True
            entry["path"] = ""
        elif spec.transport == Transport.PTY_STREAM:
            # A pty harness needs BOTH a pty backend and (for sandbox) docker.
            # Reporting it installed on the strength of one of those is how a
            # UI ends up offering a terminal that cannot open.
            path = resolve_binary(spec) if spec.binary else ""
            entry["installed"] = pty_ok and (bool(path) or not spec.binary)
            entry["path"] = path or ""
            entry["pty_backend"] = pty_detail
            if not pty_ok:
                entry["install_hint"] = pty_detail
        else:
            path = resolve_binary(spec)
            entry["installed"] = bool(path)
            entry["path"] = path or ""
        entry["version"] = probe_version(spec) if (with_version and entry["installed"]) else ""
        out.append(entry)
    return out
